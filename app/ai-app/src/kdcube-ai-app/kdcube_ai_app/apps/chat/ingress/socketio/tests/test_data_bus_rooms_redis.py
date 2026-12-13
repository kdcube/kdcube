"""Rooms on a disposable Redis with two real ingress replicas and real Socket.IO clients (P1, P3b, P12).

Each replica is the real ``SocketIOChatHandler`` wiring (its Socket.IO server
from ``_create_socketio_server``, its event handlers, its relay listener and
its disconnect path), with only credential admission at connect replaced by
what ``_handle_connect`` saves for an admitted socket: the socket metadata
(with its Origin), the session room, the session channel subscription and,
for the Card socket, its live registration. Card and credential-session
authority are doubles; the page's session comes from a session-manager
double. Redis is ``W812_LEASE_TEST_REDIS_PORT``, database 15, and these tests
skip without it, as the live-session Redis suite does.
"""

from __future__ import annotations

import asyncio
import socket
import time
import uuid
from types import SimpleNamespace

import pytest
from redis.asyncio import Redis

import kdcube_ai_app.auth.session_authority_runtime as session_runtime
from kdcube_ai_app.apps.chat.emitters import ChatRelayCommunicator
from kdcube_ai_app.apps.chat.ingress.socketio.chat import SocketIOChatHandler
from kdcube_ai_app.apps.chat.ingress.socketio.live_lease import DataBusSocketLeases
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.live_sessions import DataBusLiveSessionRegistry
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.rooms import (
    DataBusRoomPage, DataBusRoomRegistry, card_socket_key, page_socket_key, room_key,
)
from kdcube_ai_app.apps.chat.sdk.runtime.tests.data_bus.two_lanes_support import (  # noqa: F401
    contains,
    descriptor,
    dump_redis,
    redis_db,
    redis_url,
    services,
)
from kdcube_ai_app.auth.bundle.session_store import BundleSessionValidationState
from kdcube_ai_app.auth.sessions import UserSession, UserType

PROJECT, BUNDLE = "project-a", "terminal@1-0"
ORIGIN = "https://board.example"
MARKER = "private-room-redis-marker-91c2"
ROOMS_ON = services(ingress={"data_bus_rooms_enabled": True, "data_bus_room_allowed_origins": [ORIGIN]},
                    proc={"data_bus_rooms_enabled": True})
CARD = dict(credential_kind="delegated_card", access_id="relay-a", client_id="client-a",
            resource="https://example.test/mcp", grantor_user_id="owner-a",
            delegate_identity="integration:relay-a", credential_session_id="bsn-relay")


class _Sessions:
    async def get_session_by_id(self, session_id):
        return SimpleNamespace(session_id=session_id, user_id="person-a", platform_session_id=None)


@pytest.fixture
def authority(monkeypatch):
    """The Card is live and its credential session active until a test says otherwise."""
    control = SimpleNamespace(card=True)
    now = int(time.time())
    state = BundleSessionValidationState(
        session={"session_id": CARD["credential_session_id"], "sub": CARD["delegate_identity"],
                 "version": 1, "active": True},
        session_state="active", idle_expires_at=now + 3600, hard_expires_at=now + 3600,
        user={"sub": CARD["delegate_identity"], "disabled": False}, user_state="active",
        user_disabled=False, version=1)

    async def read(session_id):
        return state

    async def live(self, **kwargs):
        return control.card

    monkeypatch.setattr(session_runtime, "bundle_session_store_for",
                        lambda **kwargs: SimpleNamespace(get_validation_state=read))
    monkeypatch.setattr(DataBusLiveSessionRegistry, "_card_authority", live)
    return control


class Replica:
    """One ingress process: the real handler wiring on a real port."""

    def __init__(self, *, redis, tenant):
        self.redis, self.tenant = redis, tenant
        self.registrations: dict[str, object] = {}

    async def start(self):
        import socketio
        import uvicorn

        handler = SocketIOChatHandler.__new__(SocketIOChatHandler)
        gateway = SimpleNamespace(gateway=SimpleNamespace(session_manager=_Sessions()))
        handler.app = SimpleNamespace(state=SimpleNamespace(redis_async=self.redis, gateway_adapter=gateway))
        handler.gateway_adapter = gateway
        handler.chat_queue_manager = None
        handler.allowed_origins = [ORIGIN]
        handler.instance_id = uuid.uuid4().hex
        handler.redis_url = redis_url()
        handler._comm = ChatRelayCommunicator(redis_url=redis_url(), channel="chat.events")
        # The process-shared client outlives each test's event loop; this replica gets its own.
        self.own_redis = Redis.from_url(redis_url())
        handler._comm._comm._aioredis = self.own_redis
        handler._listener_started = handler._exact_delivery_stopped = handler._stopping = False
        handler._session_refcounts, handler._sid_to_session_id, handler._sid_to_tenant_project = {}, {}, {}
        handler.sio = handler._create_socketio_server()
        assert handler.sio is not None
        handler._live_leases = DataBusSocketLeases(handler.sio)
        handler._setup_event_handlers()
        handler.sio.on("connect", self._connect)
        self.handler = handler
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}"
        self.server = uvicorn.Server(uvicorn.Config(socketio.ASGIApp(handler.sio), log_level="warning",
                                                    lifespan="off"))
        self.serving = asyncio.create_task(self.server.serve(sockets=[self.sock]))
        async with asyncio.timeout(10):
            while not self.server.started:
                await asyncio.sleep(0.01)
        return self

    async def _connect(self, sid, environ, auth):
        """What ``_handle_connect`` stores for an admitted socket (credential admission itself is not under test)."""
        handler, card = self.handler, auth.get("member") == "card"
        session = UserSession(
            session_id=auth["session_id"], user_type=UserType.REGISTERED, fingerprint="fp",
            user_id="card:relay-a" if card else "person-a", username=None, email=None, roles=[], permissions=[],
            timezone="UTC", rate_limit_subject="card:relay-a" if card else None)
        scope = ({**CARD, "tenant": self.tenant, "project": PROJECT, "bundle_id": BUNDLE,
                  "expires_at": int(time.time()) + 3600} if card else None)
        meta = {"user_session": session.serialize_to_dict(), "authenticated": True, "tenant": self.tenant,
                "project": PROJECT, "client_role": "service" if card else "user", "bundle_id": BUNDLE,
                "federated_claims": None, "data_bus_scope": scope, "origin": str(environ.get("HTTP_ORIGIN") or "")}
        await handler.sio.save_session(sid, meta)
        await handler.sio.enter_room(sid, session.session_id)
        handler._sid_to_session_id[sid] = session.session_id
        handler._sid_to_tenant_project[sid] = {"tenant": self.tenant, "project": PROJECT}
        await handler._comm.acquire_session_channel(session.session_id, callback=handler._on_pubsub_message,
                                                    tenant=self.tenant, project=PROJECT)
        if card:
            live = await DataBusLiveSessionRegistry(self.redis).register(
                tenant=self.tenant, project=PROJECT, bundle_id=BUNDLE, principal="card:relay-a",
                session_id=session.session_id, socket_id=sid, expires_at=scope["expires_at"],
                authorization_scope=scope)
            meta["data_bus_registration_id"] = live.registration_id
            await handler.sio.save_session(sid, meta)
            self.registrations[sid] = live
        return True

    async def stop(self):
        self.server.should_exit = True
        await asyncio.wait_for(self.serving, 10)
        rooms = getattr(self.handler, "_rooms", None)
        for task in list(getattr(rooms, "_tasks", {}).values()):
            task.cancel()
        await self.handler.sio.shutdown()
        manager = self.handler.sio.manager
        task = getattr(manager, "thread", None)
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        for name in ("pubsub", "redis"):
            resource = getattr(manager, name, None)
            if resource is not None:
                await resource.aclose()
        await self.handler._comm._comm.stop_listener()
        await self.own_redis.aclose()
        self.sock.close()


class Client:
    def __init__(self, *, member: str, session_id: str):
        import socketio

        self.member, self.session_id = member, session_id
        self.sio = socketio.AsyncClient(logger=False, engineio_logger=False, reconnection=False)
        self.messages: list[dict] = []
        self.closed: list[dict] = []
        self.ready_peers: list[dict] = []
        self.sio.on("data_bus.room.message", self._message)
        self.sio.on("data_bus.room.closed", self._closed)
        self.sio.on("data_bus.room.peer_ready", self._peer_ready)

    async def _message(self, data):
        self.messages.append(data)

    async def _closed(self, data):
        self.closed.append(data)

    async def _peer_ready(self, data):
        self.ready_peers.append(data)

    async def connect(self, replica: Replica):
        await self.sio.connect(replica.url, transports=["websocket"], headers={"Origin": ORIGIN},
                               auth={"member": self.member, "session_id": self.session_id})
        self.replica = replica
        return self

    @property
    def sid(self) -> str:
        return self.sio.get_sid()

    async def join(self, room_id, token=None):
        data = {"room_id": room_id, **({"token": token} if token else {})}
        return await self.sio.call("data_bus.room.join", data, timeout=10)

    async def send(self, room_id, data, n=None):
        return await self.sio.call("data_bus.room.send", {"room_id": room_id, "n": n, "data": data}, timeout=10)


class World:
    def __init__(self, redis, tags):
        tag = uuid.uuid4().hex
        tags.append(tag)
        self.redis, self.tenant = redis, f"t-{tag}"
        self.replicas: list[Replica] = []
        self.clients: list[Client] = []
        self.registry = DataBusRoomRegistry(redis, session_manager=_Sessions())

    async def replica(self) -> Replica:
        made = await Replica(redis=self.redis, tenant=self.tenant).start()
        self.replicas.append(made)
        return made

    async def client(self, member, session_id, replica) -> Client:
        made = await Client(member=member, session_id=session_id).connect(replica)
        self.clients.append(made)
        return made

    async def open(self):
        return await self.registry.open_for_principal(
            tenant=self.tenant, project=PROJECT, bundle_id=BUNDLE, principal="card:relay-a",
            page=DataBusRoomPage(session_id="page-session", user_id="person-a"))

    def relay(self) -> ChatRelayCommunicator:
        relay = ChatRelayCommunicator(redis_url=redis_url(), channel="chat.events")
        relay._comm._aioredis = self.redis  # this test's own client, on this event loop
        return relay

    async def close(self):
        for client in self.clients:
            if client.sio.connected:
                await client.sio.disconnect()
        for replica in self.replicas:
            if not replica.serving.done():
                await replica.stop()


@pytest.fixture
async def world(redis_db, descriptor, authority):
    descriptor(ROOMS_ON, component="ingress")
    redis, tags = redis_db
    made = World(redis, tags)
    try:
        yield made
    finally:
        await made.close()


async def _until(predicate, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return predicate()


async def _paced(client: Client, room_id: str, count: int, label: str):
    """Send ``count`` messages, resending one the platform refused with room_rate_limited (never silently)."""
    n = 0
    while n < count:
        ack = await client.send(room_id, {label: f"{MARKER}-{n}"}, n)
        if ack == {"ok": True}:
            n += 1
        elif ack.get("error") == "room_rate_limited":
            await asyncio.sleep(0.05)
        else:
            raise AssertionError(ack)


async def _joined(world):
    page_replica, card_replica = await world.replica(), await world.replica()
    page = await world.client("page", "page-session", page_replica)
    card = await world.client("card", "card-session", card_replica)
    opened = await world.open()
    assert (await card.join(opened.grant.room_id))["ok"] is True
    assert (await page.join(opened.grant.room_id, opened.page_token))["ok"] is True
    return opened, page, card


@pytest.mark.asyncio
async def test_p1_a_thousand_room_messages_cross_replicas_and_nothing_is_stored(world):
    """P1: keystrokes and screens reach the other member across two replicas; Redis holds no stream entry and
    no key with any of their bytes. The grant and both socket bindings have a TTL."""
    opened, page, card = await _joined(world)
    room_id = opened.grant.room_id
    await asyncio.gather(_paced(page, room_id, 500, "keys"), _paced(card, room_id, 500, "screen"))
    assert await _until(lambda: len(card.messages) >= 500 and len(page.messages) >= 500, 20)
    assert [m["n"] for m in card.messages] == list(range(500)), "each in order, once"
    assert [m["n"] for m in page.messages] == list(range(500))
    assert all(m["from"] == "page" for m in card.messages) and all(m["from"] == "card" for m in page.messages)

    everything = await dump_redis(world.redis, "*")
    assert not contains(everything, MARKER), "no Redis key holds any payload byte"
    streams = [key for key, (kind, _) in everything.items() if kind == "stream" and world.tenant in key]
    assert streams == [], "a room writes no Data Bus stream entry"
    for key in (room_key(world.tenant, PROJECT, room_id), page_socket_key(world.tenant, PROJECT, room_id),
                card_socket_key(world.tenant, PROJECT, room_id)):
        assert await world.redis.ttl(key) > 0, f"{key} carries a TTL"


@pytest.mark.asyncio
async def test_p3b_closing_with_the_relay_stops_both_replicas_within_1_s(world):
    """P3b: the app closes the room; within 1 s both members are told and a send either way is refused."""
    opened, page, card = await _joined(world)
    room_id = opened.grant.room_id
    started = time.monotonic()
    await world.registry.close(tenant=world.tenant, project=PROJECT, room_id=room_id, code="room_revoked",
                               relay=world.relay())
    assert await _until(lambda: page.closed and card.closed, 1.0), (page.closed, card.closed)
    assert (await card.send(room_id, {"screen": MARKER}))["ok"] is False
    assert (await page.send(room_id, {"keys": MARKER}))["ok"] is False
    assert time.monotonic() - started < 1.0


@pytest.mark.asyncio
async def test_p12_the_room_comes_back_after_an_ingress_restart_without_a_person(world):
    """P12: a new Card registration binds the existing room after an ingress restart."""
    opened, page, card = await _joined(world)
    room_id = opened.grant.room_id
    assert (await page.send(room_id, {"keys": "before"}, 0)) == {"ok": True}
    assert await _until(lambda: card.messages, 5)

    await card.replica.stop()                          # the relay's ingress restarts
    assert await _until(lambda: not card.sio.connected, 5)
    restarted = await world.replica()
    card2 = await world.client("card", "card-session", restarted)   # the relay reconnects: a new registration
    absent = await page.send(room_id, {"keys": MARKER}, 1)
    assert absent == {"ok": False, "error": "room_peer_absent"}, "the old room's peer is gone; the page is told"

    regranted_at = time.monotonic()
    await world.registry.renew(tenant=world.tenant, project=PROJECT, room_id=room_id,
                               generation=opened.grant.generation)
    assert (await card2.join(room_id))["ok"] is True
    assert await page.send(room_id, {"keys": "after"}, 0) == {"ok": True}
    assert await card2.send(room_id, {"screen": "after"}, 0) == {"ok": True}
    assert await _until(lambda: card2.messages and len(page.messages) >= 1, 10)
    assert time.monotonic() - regranted_at < 10
    assert not any(MARKER in str(m) for m in card2.messages), "nothing sent to the absent peer arrives later"


@pytest.mark.asyncio
@pytest.mark.parametrize("card_first", [False, True])
async def test_owner_browser_gets_peer_readiness_from_post_join_card_send_across_replicas(world, card_first):
    browser = await world.client("page", "page-one", await world.replica())
    card = await world.client("card", "card-session", await world.replica())
    page = DataBusRoomPage(session_id="page-one", user_id="person-a")
    grant = (await world.registry.open_for_principal(
        tenant=world.tenant, project=PROJECT, bundle_id=BUNDLE, principal="card:relay-a",
        page=page, owner_clients=True,
    )).grant
    token = "browser" * 10
    await world.registry.add_owner_client(grant=grant, page=page, member_id="one", token=token)
    if card_first:
        assert (await card.join(grant.room_id))["ok"]
        await card.send(grant.room_id, {"screen": MARKER}, 1)

    reply = await browser.sio.call("data_bus.room.join", {
        "room_id": grant.room_id, "member_id": "one", "token": token,
    })
    assert reply["peer_readiness"] is True
    if card_first:
        assert reply["card_ready_epoch"] == 1
    else:
        assert "card_ready_epoch" not in reply
        assert (await card.join(grant.room_id))["ok"]
        # A browser can join after the Card socket joins, before the application finishes adopting that join.
        assert not browser.ready_peers
        again = await browser.sio.call("data_bus.room.join", {
            "room_id": grant.room_id, "member_id": "one", "token": token,
        })
        assert "card_ready_epoch" not in again
        reply = again
        assert (await card.send(grant.room_id, {"screen": MARKER}, 1))["ok"]
        assert await _until(lambda: browser.ready_peers, 5)
        assert browser.ready_peers == [{
            "room_id": grant.room_id, "generation": grant.generation, "card_epoch": 1,
            "member_id": "one", "member_generation": reply["member_generation"],
        }]
    assert browser.messages == [], "a waiting page receives only readiness until its targeted screen"
    await card.send(grant.room_id, {"screen": MARKER}, 2)

    request = {
        "room_id": grant.room_id, "owner_client_control": "snapshot_request",
        "card_epoch": 1, "member_generation": reply["member_generation"], "data": {"screen": "requested"},
    }
    revoked = await browser.sio.call("data_bus.room.send", {**request, "card_epoch": 2})
    assert revoked == {"ok": False, "error": "room_peer_absent"}
    moved = await browser.sio.call("data_bus.room.send", {**request, "member_generation": "outdated"})
    assert moved == {"ok": False, "error": "room_member_moved"}
    assert (await browser.sio.call("data_bus.room.send", request))["ok"]
    assert await _until(lambda: card.messages, 5)
    assert [message["data"] for message in card.messages] == [request["data"]]
    assert (await card.sio.call("data_bus.room.send", {
        "room_id": grant.room_id, "n": 3, "data": {"screen": MARKER},
        "snapshot_member": "one", "snapshot_generation": reply["member_generation"],
    }))["ok"]
    assert await _until(lambda: browser.messages, 5)
    assert browser.messages[0]["card_epoch"] == 1
    assert len(browser.ready_peers) == (0 if card_first else 1)


@pytest.mark.asyncio
async def test_ready_owner_browser_rebaselines_on_card_replacement_across_replicas(world):
    page_replica = await world.replica()
    browser = await world.client("page", "page-one", page_replica)
    legacy = await world.client("page", "page-two", page_replica)
    card_replica = await world.replica()
    card = await world.client("card", "card-session", card_replica)
    page = DataBusRoomPage(session_id="page-one", user_id="person-a")
    grant = (await world.registry.open_for_principal(
        tenant=world.tenant, project=PROJECT, bundle_id=BUNDLE, principal="card:relay-a",
        page=page, owner_clients=True,
    )).grant
    room_id, token = grant.room_id, "browser" * 10
    await world.registry.add_owner_client(grant=grant, page=page, member_id="one", token=token)
    await world.registry.add_owner_client(
        grant=grant, page=DataBusRoomPage(session_id="page-two", user_id="person-a"),
        member_id="two", token=token,
    )
    reply = await browser.sio.call("data_bus.room.join", {
        "room_id": room_id, "member_id": "one", "token": token, "peer_epoch": True,
    })
    assert reply["ok"]
    member = reply["member_generation"]
    legacy_reply = await legacy.sio.call("data_bus.room.join", {"room_id": room_id, "member_id": "two", "token": token})
    assert legacy_reply["ok"] and "peer_epoch" not in legacy_reply
    binding = {"room_id": room_id, "card_epoch": 1, "member_generation": member}
    assert (await card.join(room_id))["ok"]
    assert (await card.send(room_id, {"screen": MARKER}, 1))["ok"]
    assert await _until(lambda: len(browser.ready_peers) == 1, 5)
    assert (await card.sio.call("data_bus.room.send", {
        "room_id": room_id, "n": 20, "data": {"screen": "old"},
        "snapshot_member": "one", "snapshot_generation": member,
    }))["ok"]
    assert await _until(lambda: len(browser.messages) == 1, 5)
    assert (await browser.sio.call("data_bus.room.send", {
        **binding, "n": 20, "owner_client_control": "ready",
    }))["ok"]
    assert (await card.sio.call("data_bus.room.send", {
        "room_id": room_id, "n": 21, "data": {"screen": "legacy baseline"},
        "snapshot_member": "two", "snapshot_generation": legacy_reply["member_generation"],
    }))["ok"]
    assert await _until(lambda: len(legacy.messages) == 1, 5)
    assert (await legacy.sio.call("data_bus.room.send", {
        "room_id": room_id, "n": 21, "owner_client_control": "ready",
    }))["ok"]

    incumbent = await world.registry.read(tenant=world.tenant, project=PROJECT, room_id=room_id)
    await card.sio.disconnect()
    async with asyncio.timeout(5):
        while await world.registry.live.exact_registered(incumbent.card):
            await asyncio.sleep(0.01)
    replacement = await world.client("card", "card-session-two", card_replica)
    assert (await replacement.join(room_id))["ok"]
    key = {**binding, "n": 1, "data": {"key": "fixture"}}
    assert await browser.sio.call("data_bus.room.send", key) == {"ok": False, "error": "room_peer_absent"}

    assert (await replacement.send(room_id, {"screen": "new without baseline"}, 1))["ok"]
    assert await _until(lambda: len(browser.ready_peers) == 2, 5)
    assert browser.ready_peers[-1]["card_epoch"] == 2
    assert browser.ready_peers[-1]["member_generation"] == member
    new_binding = {**binding, "card_epoch": 2}
    assert await browser.sio.call("data_bus.room.send", {**key, **new_binding}) == {
        "ok": False, "error": "room_snapshot_required",
    }
    assert await browser.sio.call("data_bus.room.send", {
        **binding, "n": 20, "owner_client_control": "ready",
    }) == {"ok": False, "error": "room_peer_absent"}
    assert (await browser.sio.call("data_bus.room.send", {
        **new_binding, "owner_client_control": "snapshot_request", "data": {"screen": "requested"},
    }))["ok"]
    assert await _until(lambda: len(replacement.messages) == 1, 5)
    assert (await replacement.sio.call("data_bus.room.send", {
        "room_id": room_id, "n": 2, "data": {"screen": "replacement"},
        "snapshot_member": "one", "snapshot_generation": member,
    }))["ok"]
    assert await _until(lambda: len(browser.messages) == 2, 5)
    assert [message["data"]["screen"] for message in browser.messages] == ["old", "replacement"]
    assert (await browser.sio.call("data_bus.room.send", {
        **new_binding, "n": 2, "owner_client_control": "ready",
    }))["ok"]
    assert (await browser.sio.call("data_bus.room.send", {**key, **new_binding}))["ok"]
    assert await _until(lambda: len(replacement.messages) == 2, 5)
    assert replacement.messages[-1]["data"] == key["data"]
    assert (await replacement.send(room_id, {"screen": "new after baseline"}, 22))["ok"]
    assert await _until(lambda: len(legacy.messages) == 2, 5)
    assert len(legacy.ready_peers) == 1
    assert len(browser.ready_peers) == 2


@pytest.mark.asyncio
async def test_two_owner_browser_members_receive_one_stream_across_replicas(world):
    page_replica, card_replica = await world.replica(), await world.replica()
    one = await world.client("page", "page-one", page_replica)
    two = await world.client("page", "page-two", card_replica)
    card = await world.client("card", "card-session", card_replica)
    opened = await world.registry.open_for_principal(
        tenant=world.tenant, project=PROJECT, bundle_id=BUNDLE, principal="card:relay-a",
        page=DataBusRoomPage(session_id="page-one", user_id="person-a"), owner_clients=True,
    )
    grant = opened.grant
    room_id = grant.room_id
    assert (await card.join(room_id))["ok"]

    for browser, member_id, session_id in ((one, "one", "page-one"), (two, "two", "page-two")):
        token = member_id * 32
        await world.registry.add_owner_client(
            grant=grant, page=DataBusRoomPage(session_id=session_id, user_id="person-a"),
            member_id=member_id, token=token,
        )
        reply = await browser.sio.call("data_bus.room.join", {
            "room_id": room_id, "member_id": member_id, "token": token,
        })
        assert reply["ok"]
        assert (await card.sio.call("data_bus.room.send", {
            "room_id": room_id, "n": 0, "data": {"screen": MARKER},
            "snapshot_member": member_id, "snapshot_generation": reply["member_generation"],
        }))["ok"]
        assert await _until(lambda: len(browser.messages) == 1, 5)
        assert (await browser.sio.call("data_bus.room.send", {
            "room_id": room_id, "n": 0, "owner_client_control": "ready",
        }))["ok"]

    assert (await card.send(room_id, {"screen": MARKER}, 1))["ok"]
    assert await _until(lambda: len(one.messages) == len(two.messages) == 2, 5)
    assert (await two.send(room_id, {"key": "x"}))["ok"]
    assert await _until(lambda: len(card.messages) == 1, 5)
    assert (await one.sio.call("data_bus.room.send", {
        "room_id": room_id, "owner_client_control": "leave",
    }))["ok"]
    assert (await card.send(room_id, {"screen": MARKER}, 2))["ok"]
    assert await _until(lambda: len(two.messages) == 3, 5)
    assert len(one.messages) == 2
    assert not contains(await dump_redis(world.redis, "*"), MARKER)
