# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

from __future__ import annotations

import asyncio
import json
import multiprocessing
import os
import signal
import socket
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
import redis.asyncio as redis_async
import socketio
import uvicorn
from redis.exceptions import ConnectionError

from connection_hub.delegated_credentials.change_signal import AuthorityChangeReader
from kdcube_ai_app.apps.chat.ingress.socketio import connection_rights
from kdcube_ai_app.apps.chat.ingress.socketio.card_passes import CardPasses
from kdcube_ai_app.apps.chat.ingress.socketio.live_lease import DataBusSocketLeases
from kdcube_ai_app.apps.chat.sdk.config_scopes import SocketIOConfig
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus import connection_rights as rights_sdk
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.connection_rights import (
    CAPABILITY,
    CONFIRM_EVENT,
    ENDED_EVENT,
    RECEIPT_SECONDS,
    ConnectionRightChange,
    ConnectionRightsContinuityPending,
    ConnectionRightsPublisher,
)
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.connection_rights_store import continuity_key
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.live_sessions import DataBusLiveSessionRegistry


class Transport:
    def __init__(self, *, reply: str = "confirm") -> None:
        self.reply = reply
        self.frames: list[tuple[str, dict]] = []
        self.closed: list[str] = []
        self.broker: connection_rights.ConnectionRightSockets

    async def emit(self, event, data, *, to, ignore_queue):
        assert event == ENDED_EVENT and ignore_queue
        if self.reply == "lost":
            raise ConnectionError("test transport dropped the frame")
        self.frames.append((to, data))
        if self.reply == "wrong_socket":
            to = "different-socket"
        if self.reply in {"confirm", "wrong_socket", "refuse"}:
            self.broker.confirm(to, {"id": data["id"], "done": self.reply != "refuse"})

    async def disconnect(self, sid, *, ignore_queue):
        assert ignore_queue
        self.closed.append(sid)
        self.broker.disconnected(sid)


async def until(check, timeout=4):
    async with asyncio.timeout(timeout):
        while not (value := await check()):
            await asyncio.sleep(.01)
    return value


async def terminal(publisher, change, registration, *, card="card-1"):
    found = await publisher.outcomes(card=card, change_id=change.id)
    return (found or {}).get(registration)


async def known_new_scope(redis, scope):
    """The test owns this unused scope and knows there are no old sockets."""
    await redis.hsetnx(continuity_key(*scope), "state", json.dumps({
        "run": (await redis.info("server"))["run_id"], "generation": uuid.uuid4().hex, "ready_at": 0,
    }))


async def register(redis, scope, sid, broker=None, *, bundle="app@1", card="card-1", session_id=None, lease_seconds=75):
    registry = DataBusLiveSessionRegistry(redis, seen_ttl_seconds=600, lease_seconds=lease_seconds)

    async def on_registering(session):
        ready = await broker.connected(sid, registration=session.registration_id, scope=scope, bundle=bundle, card=card)
        return 45 if ready else None

    return await registry.register(
        tenant=scope[0], project=scope[1], bundle_id=bundle, principal=f"card:{card}",
        session_id=session_id or sid, socket_id=sid, expires_at=int(datetime.now(timezone.utc).timestamp()) + 600,
        authorization_scope={
            "credential_kind": "delegated_card", "access_id": card, "client_id": "test-client",
            "resource": f"{scope[0]}/{scope[1]}/{bundle}", "grantor_user_id": "test-owner", "delegate_identity": "test-agent",
        },
        on_registering=on_registering if broker is not None else None,
    )


@pytest_asyncio.fixture
async def redis_connection():
    url = os.getenv("KDCUBE_TEST_REDIS_URL")
    if not url:
        pytest.skip("KDCUBE_TEST_REDIS_URL is required for the connection-rights stream")
    redis = redis_async.from_url(url)
    await redis.ping()
    try:
        yield redis
    finally:
        await redis.aclose()


@pytest_asyncio.fixture
async def rights(redis_connection, monkeypatch):
    monkeypatch.setattr(connection_rights, "_READ_BLOCK_MS", 10)
    monkeypatch.setattr(connection_rights, "_RETRY_SECONDS", .01)
    scope = ("test-rights-" + uuid.uuid4().hex, "test")
    await known_new_scope(redis_connection, scope)
    publisher = ConnectionRightsPublisher(redis_connection, tenant=scope[0], project=scope[1], bundle_id="app@1")
    brokers = []

    def start(reply="confirm", **options):
        transport = Transport(reply=reply)
        broker = connection_rights.ConnectionRightSockets(
            transport, options.pop("redis", lambda: redis_connection), **options,
        )
        transport.broker = broker
        brokers.append(broker)
        return broker, transport

    try:
        yield scope, publisher, start
    finally:
        for broker in brokers:
            await broker.stop()


def test_descriptor_is_default_off_and_sets_confirmation_time():
    """The descriptor opts in and controls the confirmation deadline."""
    assert SocketIOConfig().connection_rights.enabled is False
    assert SocketIOConfig().connection_rights.confirm_within_seconds == 5
    assert SocketIOConfig().connection_rights.max_client_silence_seconds == 45
    configured = SocketIOConfig.model_validate({"connection_rights": {"enabled": True, "confirm_within_seconds": 8}})
    assert configured.connection_rights.enabled and configured.connection_rights.confirm_within_seconds == 8
    with pytest.raises(ValueError):
        SocketIOConfig.model_validate({"connection_rights": {"confirm_within_seconds": 0}})


def test_change_uses_one_exact_number_and_limits_opaque_names():
    """A durable announcement round-trips the application number and ID."""
    value = ConnectionRightChange.new(["r1", "r2"], (1 << 53) - 1)
    assert ConnectionRightChange(**value.record()) == value
    for names in (["r1"] * 2, [f"r{i}" for i in range(101)], ["name with spaces"], "r1"):
        with pytest.raises(ValueError):
            ConnectionRightChange.new(names, 1)


@pytest.mark.asyncio
async def test_announcement_snapshots_only_the_card_and_bundle_capable_lines(rights):
    """The trusted registry scopes by bundle, Card and advertised support."""
    scope, publisher, start = rights
    left, first = start()
    right, second = start()
    assert not await publisher.has_live_line(card="card-1")
    await register(publisher.redis, scope, "unaware")
    assert not await publisher.has_live_line(card="card-1")
    before = ConnectionRightChange.new(["read"], 9)
    await publisher.announce(card="card-1", change=before)
    assert await publisher.outcomes(card="card-1", change_id=before.id) == {}
    a = await register(publisher.redis, scope, "left", left)
    b = await register(publisher.redis, scope, "right", right)
    await register(publisher.redis, scope, "other-card", right, card="card-2")
    await register(publisher.redis, scope, "other-app", right, bundle="other@1")
    assert await publisher.has_live_line(card="card-1")

    change = ConnectionRightChange.new(["read", "write"], 10)
    await publisher.announce(card="card-1", change=change)
    assert (await until(lambda: terminal(publisher, change, a.registration_id)))["status"] == "confirmed"
    assert (await until(lambda: terminal(publisher, change, b.registration_id)))["status"] == "confirmed"
    expected = {"id": change.id, "rights": ["read", "write"], "number": 10, "confirm_within": 5}
    assert first.frames == [("left", expected)]
    assert second.frames == [("right", expected)]
    assert set(await publisher.outcomes(card="card-1", change_id=change.id)) == {a.registration_id, b.registration_id}


def _serve_replica(listener, redis_url, scope, session_id, *, lease_seconds=75, ping_interval=25):
    redis = redis_async.from_url(redis_url)
    sio = socketio.AsyncServer(async_mode="asgi", cors_allowed_origins=[], ping_interval=ping_interval)
    broker = connection_rights.ConnectionRightSockets(sio, lambda: redis)
    leases = DataBusSocketLeases(sio)
    sessions = {}

    @sio.event
    async def connect(sid, environ, auth):
        session = sessions[sid] = await register(
            redis, scope, sid, broker, session_id=session_id, lease_seconds=lease_seconds,
        )
        await leases.start(
            registry=DataBusLiveSessionRegistry(redis, lease_seconds=lease_seconds),
            session=session, tenant=scope[0], project=scope[1], bundle_id="app@1",
        )
        await sio.emit("session_info", {"capabilities": [CAPABILITY] if broker.capable(sid) else []}, to=sid)

    @sio.event
    async def disconnect(sid, reason):
        broker.disconnected(sid)
        await leases.stop(sid)
        session = sessions.pop(sid, None)
        if session is not None:
            await DataBusLiveSessionRegistry(redis).unregister(socket_id=sid, registration_id=session.registration_id)

    @sio.on(CONFIRM_EVENT)
    async def confirm(sid, data):
        broker.confirm(sid, data)

    async def serve():
        try:
            server = uvicorn.Server(uvicorn.Config(socketio.ASGIApp(sio), log_level="error", lifespan="off"))
            await server.serve(sockets=[listener])
        finally:
            await leases.stop_all()
            await broker.stop()
            await redis.aclose()

    asyncio.run(serve())


@pytest.mark.asyncio
async def test_two_socketio_processes_report_to_the_same_application(rights):
    """Two OS processes receive one Redis change and report two socket outcomes."""
    scope, publisher, _ = rights
    url = os.environ["KDCUBE_TEST_REDIS_URL"]
    async with (
        socket_replica(url, scope, session_id="confirming-session") as (left_port, _),
        socket_replica(url, scope, session_id="silent-session") as (right_port, _),
        socket_client(left_port, confirm=True) as (left, _, left_frames),
        socket_client(right_port) as (right, right_disconnected, right_frames),
    ):
        left_registration = (await redis_lease(publisher.redis, left))["registration_id"]
        right_registration = (await redis_lease(publisher.redis, right))["registration_id"]
        change = ConnectionRightChange.new(["read"], 10)
        await publisher.announce(card="card-1", change=change)
        assert (await until(lambda: terminal(publisher, change, left_registration), timeout=8))["status"] == "confirmed"
        assert (await until(lambda: terminal(publisher, change, right_registration), timeout=8))["status"] == "closed"
        await asyncio.wait_for(right_disconnected.wait(), timeout=3)
        assert left.connected and not right.connected
        expected = {"id": change.id, "rights": ["read"], "number": 10, "confirm_within": 5}
        assert left_frames == right_frames == [expected]


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ["silent", "lost", "wrong_socket", "refuse"])
async def test_connection_closes_if_notification_cannot_be_confirmed(rights, reply):
    """A dropped frame, silence or an invalid confirmation closes the line."""
    scope, publisher, start = rights
    broker, transport = start(reply, confirm_within=1)
    session = await register(publisher.redis, scope, "socket", broker)
    change = ConnectionRightChange.new(["read"], 3)
    await publisher.announce(card="card-1", change=change)
    outcome = await until(lambda: terminal(publisher, change, session.registration_id))
    assert outcome["status"] == "closed" and outcome["at"].endswith("Z")
    assert transport.closed == ["socket"]
    assert len(transport.frames) == (0 if reply == "lost" else 1)


@pytest.mark.asyncio
async def test_duplicate_change_and_equal_all_number(rights):
    """A replay keeps one delivery, and all carries the original number."""
    scope, publisher, start = rights
    broker, transport = start()
    session = await register(publisher.redis, scope, "socket", broker)
    change = ConnectionRightChange.new(["read"], 10)
    entry = await publisher.announce(card="card-1", change=change)
    assert await publisher.announce(card="card-1", change=change) == entry
    raw = (await publisher.redis.xrange(publisher.stream, min=entry, max=entry))[0][1]
    await publisher.redis.xadd(publisher.stream, raw)
    all_change = ConnectionRightChange.new("all", 10)
    await publisher.announce(card="card-1", change=all_change)
    assert (await until(lambda: terminal(publisher, all_change, session.registration_id)))["status"] == "confirmed"
    assert (await terminal(publisher, change, session.registration_id))["status"] == "confirmed"
    assert [(payload["rights"], payload["number"]) for _, payload in transport.frames] == [(["read"], 10), ("all", 10)]


@pytest.mark.asyncio
async def test_new_line_hears_revocation_while_old_registration_still_looks_live(rights):
    """An in-flight grant on the new line receives the notice despite the stale lease."""
    scope, publisher, start = rights
    old, old_transport = start()
    new, new_transport = start()
    gone = await register(publisher.redis, scope, "old", old)
    old.disconnected("old")  # The old process observed closure but its shared lease outlived it.
    current = await register(publisher.redis, scope, "new", new)
    assert await publisher.has_live_line(card="card-1")
    change = ConnectionRightChange.new(["read"], 17)
    await publisher.announce(card="card-1", change=change)
    assert (await until(lambda: terminal(publisher, change, current.registration_id)))["status"] == "confirmed"
    assert (await until(lambda: terminal(publisher, change, gone.registration_id)))["status"] == "closed"
    assert not old_transport.frames
    assert [payload["number"] for _, payload in new_transport.frames] == [17]


@pytest.mark.asyncio
async def test_gone_without_a_close_receipt_uses_first_verified_missing_time(rights, monkeypatch):
    """An unobserved disappearance stays pending and preserves the first missing time."""
    monkeypatch.setattr(rights_sdk, "CONTINUITY_WAIT_MS", 150)
    scope, publisher, start = rights
    broker, _ = start("silent")
    session = await register(publisher.redis, scope, "old", broker)
    change = ConnectionRightChange.new(["read"], 9)
    entry = await publisher.announce(card="card-1", change=change)
    assert await terminal(publisher, change, session.registration_id) is None
    await broker.stop()
    await asyncio.sleep(.025)
    await publisher.redis.delete(DataBusLiveSessionRegistry._socket_key("old"))
    before_first_poll = time.time_ns() // 1_000_000
    assert await terminal(publisher, change, session.registration_id) is None
    after_first_poll = time.time_ns() // 1_000_000
    result = await until(lambda: terminal(publisher, change, session.registration_id))
    assert result["status"] == "closed"
    ended = round(datetime.fromisoformat(result["at"]).timestamp() * 1000)
    assert int(entry.split("-")[0]) < before_first_poll <= ended <= after_first_poll
    assert await terminal(publisher, change, session.registration_id) == result
    assert RECEIPT_SECONDS - 2 <= await publisher.redis.ttl(publisher._announcement_key("card-1", change.id)) <= RECEIPT_SECONDS


@pytest.mark.asyncio
async def test_refused_authority_keeps_a_transport_in_the_snapshot(rights, monkeypatch):
    """Routing refuses an invalid grant and the physically open line still hears the change."""
    scope, publisher, start = rights
    broker, transport = start()
    session = await register(publisher.redis, scope, "open", broker)
    registry = DataBusLiveSessionRegistry(publisher.redis)
    monkeypatch.setattr(registry, "_live_authority", AsyncMock(return_value=False))
    assert await registry.sessions(tenant=scope[0], project=scope[1], bundle_id="app@1", principal="card:card-1") == ()
    assert not await publisher.has_live_line(card="card-1")
    assert transport.closed == []
    change = ConnectionRightChange.new(["read"], 11)
    await publisher.announce(card="card-1", change=change)
    assert (await until(lambda: terminal(publisher, change, session.registration_id)))["status"] == "confirmed"
    assert [payload["id"] for _, payload in transport.frames] == [change.id]


@pytest.mark.asyncio
async def test_receipt_uses_redis_clock_with_an_ingress_clock_behind(rights, monkeypatch):
    """An ingress clock running behind cannot shorten the client's silence wait."""
    scope, publisher, start = rights
    monkeypatch.setattr(connection_rights, "time", SimpleNamespace(time_ns=lambda: 0))
    broker, _ = start("silent", confirm_within=1)
    session = await register(publisher.redis, scope, "socket", broker)
    change = ConnectionRightChange.new(["read"], 11)
    entry = await publisher.announce(card="card-1", change=change)
    receipt = await until(lambda: terminal(publisher, change, session.registration_id))
    assert receipt["status"] == "closed"
    assert int(datetime.fromisoformat(receipt["at"]).timestamp() * 1000) >= int(entry.split("-")[0]) + 1000


@pytest.mark.asyncio
async def test_announcement_includes_a_line_cut_five_seconds_before_it(rights):
    """The exact recent close remains in the snapshot without routing delivery to it."""
    scope, publisher, start = rights
    broker, transport = start()
    session = await register(publisher.redis, scope, "old", broker)
    registry = DataBusLiveSessionRegistry(publisher.redis)
    await registry.unregister(socket_id="old", registration_id=session.registration_id)
    broker.disconnected("old")
    assert not await publisher.has_live_line(card="card-1")
    await asyncio.sleep(5)
    change = ConnectionRightChange.new(["read"], 10)
    entry = await publisher.announce(card="card-1", change=change)
    result = await terminal(publisher, change, session.registration_id)
    assert result["status"] == "closed"
    closed = datetime.fromisoformat(result["at"])
    announced = datetime.fromtimestamp(int(entry.split("-")[0]) / 1000, tz=timezone.utc)
    assert 5 <= (announced - closed).total_seconds() < 45
    assert (datetime.now(timezone.utc) - closed).total_seconds() < 45
    assert transport.frames == []


@pytest.mark.asyncio
async def test_lost_card_index_cannot_be_rebuilt_by_its_old_owner(rights, monkeypatch):
    """Individual index loss fences even a first announcement in the same Redis run."""
    monkeypatch.setattr(rights_sdk, "CONTINUITY_WAIT_MS", 1500)
    scope, publisher, start = rights
    broker, _ = start("silent")
    session = await register(publisher.redis, scope, "socket", broker)
    registry = DataBusLiveSessionRegistry(publisher.redis)
    await publisher.redis.delete(publisher._index("card-1"))
    assert not await registry.renew(tenant=scope[0], project=scope[1], bundle_id="app@1", session=session)
    change = ConnectionRightChange.new(["read"], 12)
    with pytest.raises(ConnectionRightsContinuityPending):
        await publisher.announce(card="card-1", change=change)
    await publisher.redis.delete(publisher._index("card-1"))
    with pytest.raises(ConnectionRightsContinuityPending):
        await publisher.announce(card="card-1", change=change)
    assert await publisher.outcomes(card="card-1", change_id=change.id) is None


@pytest.mark.asyncio
async def test_announcement_includes_a_recent_lease_expiry_without_reviving_it(rights):
    """Lease expiry remains evidence for the announcement and fences renewal."""
    scope, publisher, start = rights
    broker, transport = start("silent")
    session = await register(publisher.redis, scope, "old", broker, lease_seconds=2)
    registry = DataBusLiveSessionRegistry(publisher.redis, seen_ttl_seconds=600)
    record = await publisher.redis.get(registry._socket_key("old"))
    expiry = json.loads(record)["lease_expires_at"]
    await asyncio.sleep(max(0, expiry - datetime.now(timezone.utc).timestamp()) + .1)
    assert not await registry.renew(tenant=scope[0], project=scope[1], bundle_id="app@1", session=session)
    assert not await publisher.has_live_line(card="card-1")
    assert await registry.sessions(tenant=scope[0], project=scope[1], bundle_id="app@1", principal="card:card-1") == ()
    change = ConnectionRightChange.new(["read"], 10)
    await publisher.announce(card="card-1", change=change)
    assert await terminal(publisher, change, session.registration_id) == {
        "status": "closed", "at": datetime.fromtimestamp(expiry, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
    }
    async def notices():
        return transport.frames

    assert [payload["id"] for _, payload in await until(notices)] == [change.id]


@pytest.mark.asyncio
async def test_legacy_reader_treats_the_frame_as_a_single_card_change(rights):
    """The legacy pass reader refreshes one Card and preserves its other passes."""
    scope, publisher, _ = rights
    old_reader = AuthorityChangeReader(publisher.redis, tenant=scope[0], project=scope[1])
    await old_reader.read(block_ms=10)
    await publisher.announce(card="card-1", change=ConnectionRightChange.new(["read"], 5))
    batch = await old_reader.read(block_ms=10)
    assert not batch.close_all and len(batch.changes) == 1
    assert batch.changes[0].card == "card-1" and not batch.changes[0].ended
    pass_reader = CardPasses(object(), lambda: publisher.redis, keys=AsyncMock(return_value=None))
    pass_reader._sockets[scope] = {"matching": "card-1", "unrelated": "card-2"}
    pass_reader._forget_pass = AsyncMock()
    pass_reader._close_quietly = AsyncMock()
    await pass_reader.apply(scope, batch)
    pass_reader._forget_pass.assert_awaited_once_with("matching")
    pass_reader._close_quietly.assert_not_awaited()


class RedisGate:
    def __init__(self, redis):
        self.redis = redis
        self.offline = False
        self.epoch = None
        self.failed = asyncio.Event()
        self.resumed = asyncio.Event()

    async def xread(self, *args, **kwargs):
        if self.offline:
            self.failed.set()
            raise ConnectionError("test reader lost Redis")
        if self.failed.is_set():
            self.resumed.set()
        return await self.redis.xread(*args, **kwargs)

    async def info(self, section):
        reply = await self.redis.info(section)
        return {**reply, "run_id": self.epoch} if self.epoch else reply

    def __getattr__(self, name):
        return getattr(self.redis, name)


@pytest.mark.asyncio
@pytest.mark.parametrize("seconds", [10, 40], ids=["short-outage-replays", "long-outage-closes"])
async def test_redis_outage_holds_or_closes_capable_connections(rights, seconds):
    """The reader resumes a short outage and closes capable sockets in a longer gap."""
    scope, publisher, start = rights
    gate = RedisGate(publisher.redis)
    clock = [0.0]
    broker, transport = start(redis=lambda: gate, clock=lambda: clock[0], spread=lambda: 0)
    session = await register(publisher.redis, scope, "capable", broker)
    await register(publisher.redis, scope, "unaware")
    gate.offline = True
    await asyncio.wait_for(gate.failed.wait(), timeout=2)
    change = ConnectionRightChange.new(["read"], 9)
    await publisher.announce(card="card-1", change=change)
    clock[0] = seconds
    if seconds > 30:
        async def closed():
            return transport.closed

        assert await until(closed) == ["capable"]
        assert await terminal(publisher, change, session.registration_id) is None
    else:
        assert transport.closed == []
    gate.offline = False
    await asyncio.wait_for(gate.resumed.wait(), timeout=2)
    expected = "closed" if seconds > 30 else "confirmed"
    assert (await until(lambda: terminal(publisher, change, session.registration_id)))["status"] == expected
    assert transport.closed == (["capable"] if seconds > 30 else [])


@pytest.mark.asyncio
async def test_reader_closes_old_lines_when_redis_restarts_with_missing_registrations(rights):
    """A new Redis epoch closes old capable sockets even during a short outage."""
    scope, publisher, start = rights
    gate = RedisGate(publisher.redis)
    broker, transport = start(redis=lambda: gate, spread=lambda: 0)
    session = await register(publisher.redis, scope, "capable", broker)
    registry = DataBusLiveSessionRegistry(publisher.redis)
    await registry.unregister(socket_id="capable", registration_id=session.registration_id)
    gate.epoch = "other-redis-run"

    async def closed():
        return transport.closed

    assert await until(closed) == ["capable"]
    assert not await publisher.has_live_line(card="card-1")


@pytest.mark.asyncio
@pytest.mark.parametrize("seconds", [10, 40], ids=["redis-stopped-10s", "redis-stopped-40s"])
async def test_real_redis_paused_on_an_isolated_unix_socket(tmp_path, seconds):
    """A stalled Redis process resumes before the deadline or closes the old line."""
    async with private_redis(tmp_path) as (redis, _, process):
        transport = Transport()
        broker = transport.broker = connection_rights.ConnectionRightSockets(transport, lambda: redis, spread=lambda: 0)
        scope = ("test-outage", "test")
        publisher = ConnectionRightsPublisher(redis, tenant=scope[0], project=scope[1], bundle_id="app@1")
        try:
            await known_new_scope(redis, scope)
            session = await register(redis, scope, "socket", broker)
            assert await publisher.has_live_line(card="card-1")
            process.send_signal(signal.SIGSTOP)
            try:
                await asyncio.sleep(seconds)
                assert transport.closed == (["socket"] if seconds == 40 else [])
            finally:
                process.send_signal(signal.SIGCONT)
            change = ConnectionRightChange.new(["read"], 10)
            await publisher.announce(card="card-1", change=change)
            result = await until(lambda: terminal(publisher, change, session.registration_id))
            assert result["status"] == ("closed" if seconds == 40 else "confirmed")
            assert result["at"].endswith("Z")
        finally:
            await broker.stop()


@asynccontextmanager
async def private_redis(tmp_path):
    binary = os.environ.get("KDCUBE_TEST_REDIS_SERVER")
    if not binary:
        pytest.skip("Set KDCUBE_TEST_REDIS_SERVER to run a private Redis process")
    env = os.environ.copy()
    if library_path := env.get("KDCUBE_TEST_REDIS_LIBRARY_PATH"):
        env["LD_LIBRARY_PATH"] = library_path
    path = tmp_path / "rights.sock"
    process = await asyncio.create_subprocess_exec(
        binary, "--port", "0", "--unixsocket", path.name, "--unixsocketperm", "700",
        "--save", "", "--appendonly", "no", cwd=tmp_path, env=env,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    url = f"unix:{path}"
    redis = redis_async.from_url(url)

    async def ready():
        try:
            return await redis.ping()
        except ConnectionError:
            return False

    try:
        await until(ready)
        yield redis, url, process
    finally:
        if process.returncode is None:
            process.send_signal(signal.SIGCONT)
            process.terminate()
            await process.wait()
        await redis.aclose()


@asynccontextmanager
async def socket_replica(redis_url, scope, *, session_id="holding", lease_seconds=75, ping_interval=25):
    context = multiprocessing.get_context("spawn")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        process = context.Process(
            target=_serve_replica, args=(listener, redis_url, scope, session_id),
            kwargs={"lease_seconds": lease_seconds, "ping_interval": ping_interval},
        )
        process.start()
    try:
        yield port, process
    finally:
        if process.is_alive():
            process.terminate()
        await asyncio.to_thread(process.join, 5)
        if process.is_alive():
            process.kill()
            await asyncio.to_thread(process.join)
        process.close()


@asynccontextmanager
async def socket_client(port, *, confirm=False):
    client = socketio.AsyncClient(reconnection=False, request_timeout=10)
    greeting, disconnected = asyncio.Event(), asyncio.Event()
    received = []

    @client.on("session_info")
    async def session_info(data):
        if data == {"capabilities": [CAPABILITY]}:
            greeting.set()

    @client.on(ENDED_EVENT)
    async def notice(data):
        received.append(data)
        if confirm:
            await client.emit(CONFIRM_EVENT, {"id": data["id"], "done": True})

    @client.event
    async def disconnect(reason):
        disconnected.set()

    async def listening():
        try:
            with socket.socket() as probe:
                probe.setblocking(False)
                await asyncio.get_running_loop().sock_connect(probe, ("127.0.0.1", port))
            return True
        except OSError:
            return False

    try:
        await until(listening)
        await client.connect(f"http://127.0.0.1:{port}", transports=["websocket"], wait_timeout=5)
        await asyncio.wait_for(greeting.wait(), timeout=5)
        yield client, disconnected, received
    finally:
        await client.shutdown()


async def redis_lease(redis, client):
    return json.loads(await redis.get(DataBusLiveSessionRegistry._socket_key(client.get_sid())))


async def after_continuity_wait(publisher, change):
    async def replay():
        try:
            return await publisher.announce(card="card-1", change=change)
        except ConnectionRightsContinuityPending:
            return False

    async with asyncio.timeout(rights_sdk.CONTINUITY_WAIT_MS / 1000 + 10):
        while not await replay():
            await asyncio.sleep(.2)


@pytest.mark.asyncio
async def test_first_announcement_after_flush_replays_to_reconnected_client(tmp_path):
    """A first announcement after a live-store flush waits and reaches the replacement line."""
    scope = ("test-first-after-flush", "test")
    async with private_redis(tmp_path) as (redis, url, _):
        await known_new_scope(redis, scope)
        publisher = ConnectionRightsPublisher(redis, tenant=scope[0], project=scope[1], bundle_id="app@1")
        async with socket_replica(url, scope, ping_interval=1) as (port, owner):
            async with socket_client(port) as (client, disconnected, _):
                old_registration = (await redis_lease(redis, client))["registration_id"]
                run = (await redis.info("server"))["run_id"]
                change = ConnectionRightChange.new(["read"], 18)
                os.kill(owner.pid, signal.SIGSTOP)
                try:
                    await redis.flushdb()
                    assert await redis.dbsize() == 0
                    assert (await redis.info("server"))["run_id"] == run
                    assert client.connected
                    with pytest.raises(ConnectionRightsContinuityPending):
                        await publisher.announce(card="card-1", change=change)
                    assert await publisher.outcomes(card="card-1", change_id=change.id) is None
                finally:
                    os.kill(owner.pid, signal.SIGCONT)
                await asyncio.wait_for(disconnected.wait(), timeout=6)
                old_closed = time.monotonic()
            async with socket_client(port, confirm=True) as (client, _, notices):
                assert time.monotonic() - old_closed < 40
                new_registration = (await redis_lease(redis, client))["registration_id"]
                assert new_registration != old_registration
                assert await publisher.outcomes(card="card-1", change_id=change.id) is None
                assert notices == []
                await after_continuity_wait(publisher, change)
                outcome = await until(lambda: terminal(publisher, change, new_registration))
                assert outcome["status"] == "confirmed"
                assert [notice["id"] for notice in notices] == [change.id]
                assert set(await publisher.outcomes(card="card-1", change_id=change.id)) == {new_registration}


@pytest.mark.asyncio
async def test_outbox_replay_after_redis_restart_and_owner_exit(tmp_path, monkeypatch):
    """An old snapshot disappears with real Redis data loss and the same outbox ID can be replayed."""
    monkeypatch.setattr(rights_sdk, "CONTINUITY_WAIT_MS", 2000)
    scope = ("test-restart-after-owner-exit", "test")
    change = ConnectionRightChange.new("all", 19)
    async with private_redis(tmp_path) as (old_redis, url, _):
        await known_new_scope(old_redis, scope)
        old_run = (await old_redis.info("server"))["run_id"]
        publisher = ConnectionRightsPublisher(old_redis, tenant=scope[0], project=scope[1], bundle_id="app@1")
        async with socket_replica(url, scope) as (port, owner):
            async with socket_client(port) as (client, disconnected, _):
                registration = (await redis_lease(old_redis, client))["registration_id"]
                await publisher.announce(card="card-1", change=change)
                assert await publisher.outcomes(card="card-1", change_id=change.id) == {registration: None}
                owner.kill()
                await asyncio.to_thread(owner.join)
                await asyncio.wait_for(disconnected.wait(), timeout=5)
    async with private_redis(tmp_path) as (redis, _, _):
        assert await redis.dbsize() == 0
        assert (await redis.info("server"))["run_id"] != old_run
        publisher = ConnectionRightsPublisher(redis, tenant=scope[0], project=scope[1], bundle_id="app@1")
        assert await publisher.outcomes(card="card-1", change_id=change.id) is None
        with pytest.raises(ConnectionRightsContinuityPending):
            await publisher.announce(card="card-1", change=change)
        await after_continuity_wait(publisher, change)
        assert await publisher.outcomes(card="card-1", change_id=change.id) == {}


@pytest.mark.asyncio
async def test_transport_stops_by_its_lease_deadline_while_redis_is_stalled(tmp_path):
    """The owner stops a healthy Engine.IO peer before a blocked Redis renewal can return."""
    scope = ("test-local-transport-deadline", "test")
    async with private_redis(tmp_path) as (redis, url, process):
        await known_new_scope(redis, scope)
        async with socket_replica(url, scope, lease_seconds=4, ping_interval=1) as (port, _):
            async with socket_client(port) as (client, disconnected, _):
                lease = await redis_lease(redis, client)
                seconds, micros = await redis.time()
                remaining = lease["lease_expires_at"] - (seconds + micros / 1_000_000)
                assert 1 < remaining <= 4
                process.send_signal(signal.SIGSTOP)
                try:
                    assert client.connected
                    await asyncio.wait_for(disconnected.wait(), timeout=remaining + .25)
                    assert not client.connected
                finally:
                    process.send_signal(signal.SIGCONT)
