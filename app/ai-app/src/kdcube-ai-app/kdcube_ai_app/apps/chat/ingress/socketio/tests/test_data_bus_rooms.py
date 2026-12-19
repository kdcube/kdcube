"""Rooms acceptance (P2 to P6, P3b, P8): what a person at a terminal page and its relay notice.

A room joins one delegated-Card socket (``card``) and one signed-in person's
page socket (``page``) through ingress. These checks run the real
``DataBusRoomRegistry`` and ``DataBusRoomIngress`` on two ingress replicas
joined by a relay double with Redis Pub/Sub's semantics (a guarded envelope
reaches only the replicas subscribed to the target session's channel, and the
count is those replicas). Configuration comes from a real descriptor file
(``data_bus_rooms_enabled``, ``data_bus_room_allowed_origins``) and the
constants are the defaults (45 s, 16 KiB, 5 s, 64 a second with a burst of
256). Card and page authority are doubles. The real Redis and Socket.IO runs
(P1, P3b, P12) are ``test_data_bus_rooms_redis.py``; the stack runs are
``test_two_lanes_stack.py``.

What the draft's own ``test_rooms.py`` covers (join refusal codes, origin
allowlist, token hash, open caps) is not repeated here.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from types import SimpleNamespace

import pytest

import kdcube_ai_app.apps.chat.ingress.socketio.rooms as ingress_rooms
import kdcube_ai_app.apps.chat.sdk.runtime.data_bus.rooms as rooms
from kdcube_ai_app.apps.chat.ingress.socketio import chat as socket_chat
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.exact_route import DataBusExactRoute, DataBusExactRouteError
from kdcube_ai_app.apps.chat.sdk.runtime.tests.data_bus.two_lanes_support import descriptor, services  # noqa: F401

TENANT, PROJECT, BUNDLE = "tenant-a", "project-a", "terminal@1-0"
ORIGIN = "https://board.example"
MARKER = "private-room-marker-7f3a"
MESSAGE, CLOSED = "data_bus.room.message", "data_bus.room.closed"
ROOMS_ON = services(ingress={"data_bus_rooms_enabled": True, "data_bus_room_allowed_origins": [ORIGIN]},
                    proc={"data_bus_rooms_enabled": True})


def _route(**overrides) -> DataBusExactRoute:
    now = int(time.time())
    values = dict(tenant=TENANT, project=PROJECT, bundle_id=BUNDLE, principal="card:relay-a",
                  session_id="card-session", socket_id="card-sid", registration_id="reg-1",
                  credential_session_id="bsn-1", access_id="relay-a", client_id="client-a",
                  resource="https://example.test/mcp", grantor_user_id="owner-a",
                  delegate_identity="integration:relay-a", expires_at=now + 3600, lease_expires_at=now + 75)
    values.update(overrides)
    return DataBusExactRoute(**values)


PAGE = rooms.DataBusRoomPage(session_id="page-session", user_id="person-a")


class FakeRedis:
    """GET/SET (PX, NX, XX)/DELETE with expiry: the commands rooms use."""

    def __init__(self) -> None:
        self.values: dict[str, tuple[str, float]] = {}

    async def get(self, key):
        value = self.values.get(key)
        if value is None or value[1] <= time.time():
            return None
        return value[0]

    async def set(self, key, value, px=None, nx=False, xx=False):
        exists = await self.get(key) is not None
        if (nx and exists) or (xx and not exists):
            return None
        self.values[key] = (value, time.time() + (px or 10**9) / 1000)
        return True

    async def delete(self, key):
        return 1 if self.values.pop(key, None) is not None else 0

    async def mget(self, *keys):
        return [await self.get(key) for key in keys]

    async def eval(self, script, numkeys, grant_key, key, *args):
        assert numkeys == 2
        if await self.get(grant_key) is None:
            return -1
        if script == rooms._RENEW_CARD:
            value, ttl_ms = args
            expires_at = time.time() + int(ttl_ms) / 1000
            self.values[grant_key] = (value, expires_at)
            if await self.get(key) is not None:
                self.values[key] = (self.values[key][0], expires_at)
            return 1
        assert script == rooms._BIND_CARD
        expected, value = args
        if (await self.get(key) or "") != expected:
            return 0
        self.values[key] = (value, self.values[grant_key][1])
        return 1



class FakeLive:
    """One live Card registration, as ingress recorded it at connect: socket, registration, session, principal."""

    def __init__(self) -> None:
        self.refuse: str | None = None
        self.registrations = {"card-sid": ("reg-1", "card-session", "card:relay-a")}

    async def validate_exact(self, route, **_):
        if self.refuse:
            raise DataBusExactRouteError(self.refuse)
        return route

    async def validate_room_card_authority(self, route):
        if self.refuse:
            raise DataBusExactRouteError(self.refuse)

    async def exact_route(self, *, tenant, project, bundle_id, principal, session_id, socket_id, registration_id):
        if self.registrations.get(socket_id) != (registration_id, session_id, principal):
            raise DataBusExactRouteError("exact_registration_mismatch")
        return await self.validate_exact(_route(session_id=session_id, socket_id=socket_id,
                                                registration_id=registration_id))

    async def exact_registered(self, route):
        return True  # the relay's socket stays connected here; P12 (the Redis suite) covers a restart


class FakeSessions:
    def __init__(self) -> None:
        self.active = True

    async def get_session_by_id(self, session_id):
        if not self.active:
            return None
        return SimpleNamespace(session_id=session_id, user_id="person-a", platform_session_id=None)


class FakeSio:
    def __init__(self) -> None:
        self.emitted: list[tuple[str, dict, str]] = []

    async def emit(self, event, data, room=None, ignore_queue=False, **_):
        self.emitted.append((event, data, room))

    def to(self, sid: str, event: str) -> list[dict]:
        return [data for name, data, room in self.emitted if name == event and room == sid]


class Relay:
    """Redis Pub/Sub on a session channel: only replicas subscribed to it receive, and they are the count."""

    def __init__(self) -> None:
        self.replicas: list = []

    async def publish_guarded(self, *, session_id, tenant, project, message):
        json.dumps(message)  # crosses Redis as JSON
        subscribed = [replica for replica in self.replicas if session_id in replica.handler.held_sessions]
        for replica in subscribed:
            replica.submit(message)
        return len(subscribed)


@pytest.fixture
def world(descriptor):
    descriptor(ROOMS_ON, component="ingress")
    redis, live, sessions, relay = FakeRedis(), FakeLive(), FakeSessions(), Relay()

    def replica(**kwargs):
        handler = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(redis_async=redis)),
                                  gateway_adapter=SimpleNamespace(gateway=SimpleNamespace(session_manager=sessions)),
                                  sio=FakeSio(), _comm=relay, held_sessions=set())
        made = ingress_rooms.DataBusRoomIngress(handler, live_registry=live, **kwargs)
        relay.replicas.append(made)
        return made

    registry = rooms.DataBusRoomRegistry(redis, live_registry=live, session_manager=sessions)
    return SimpleNamespace(redis=redis, live=live, sessions=sessions, relay=relay, replica=replica,
                           registry=registry)


def _card_meta(**changes):
    meta = {"tenant": TENANT, "project": PROJECT, "bundle_id": BUNDLE, "data_bus_registration_id": "reg-1",
            "data_bus_scope": {"credential_kind": "delegated_card"}, "user_session": {"session_id": "card-session"}}
    meta.update(changes)
    return meta


def _page_meta(session_id="page-session", user_id="person-a"):
    return {"tenant": TENANT, "project": PROJECT, "bundle_id": BUNDLE, "origin": ORIGIN, "data_bus_scope": None,
            "user_session": {"session_id": session_id, "user_id": user_id}}


async def _settle():
    for _ in range(20):
        await asyncio.sleep(0)


async def _joined_pair(world, *, registry=None):
    """A room with the card on one replica and the page on another, both joined."""
    opened = await (registry or world.registry).open(card=_route(), page=PAGE)
    card_side, page_side = world.replica(), world.replica()
    card_side.handler.held_sessions.add("card-session")
    page_side.handler.held_sessions.add("page-session")
    card = await card_side.join(sid="card-sid", socket_session=_card_meta(), data={"room_id": opened.grant.room_id})
    page = await page_side.join(sid="page-sid", socket_session=_page_meta(),
                                data={"room_id": opened.grant.room_id, "token": opened.page_token})
    assert card["ok"] is True and page["ok"] is True, (card, page)
    return opened, card_side, page_side


def _send(replica, sid, room_id, data, n=None):
    return replica.send(sid=sid, data={"room_id": room_id, "n": n, "data": data})


# ---------- wiring ----------

def test_p2_the_room_events_are_wired_on_the_ingress_socketio_server():
    """P2/P8: the real ingress registers the two client events, next to data_bus.publish."""
    handlers = {}

    class _Sio:
        def on(self, event, handler=None, namespace=None):
            def register(fn):
                handlers[event] = fn
                return fn
            return register(handler) if handler is not None else register

    handler = socket_chat.SocketIOChatHandler.__new__(socket_chat.SocketIOChatHandler)
    handler.sio = _Sio()
    handler.app = SimpleNamespace(state=SimpleNamespace())
    handler._setup_event_handlers()
    assert {"data_bus.room.join", "data_bus.room.send", "data_bus.publish"} <= set(handlers)


# ---------- P2 ----------

@pytest.mark.asyncio
async def test_p2_only_the_two_members_receive_and_strangers_get_nothing(world):
    """P2: a third socket, on either replica, is refused, cannot send, and receives none of the room's messages."""
    opened, card_side, page_side = await _joined_pair(world)
    room_id = opened.grant.room_id
    page_side.handler.held_sessions.add("other-session")
    card_side.handler.held_sessions.add("card-session")
    strangers = [
        (page_side, "other-page-sid", _page_meta(session_id="other-session"), {"token": opened.page_token}),
        (page_side, "same-session-other-sid", _page_meta(), {"token": "not-the-token"}),
        (card_side, "other-card-sid", _card_meta(), {}),
        (card_side, "other-registration-sid", _card_meta(data_bus_registration_id="reg-2"), {}),
    ]
    for replica, sid, meta, extra in strangers:
        refused = await replica.join(sid=sid, socket_session=meta, data={"room_id": room_id, **extra})
        assert refused["ok"] is False and refused["error"] in {"room_member_mismatch", "room_token_invalid"}, refused
        assert await _send(replica, sid, room_id, {"keys": MARKER}) == {"ok": False, "error": "room_not_joined"}
    for n in range(3):
        assert await _send(page_side, "page-sid", room_id, {"keys": f"{MARKER}-{n}"}, n) == {"ok": True}
        assert await _send(card_side, "card-sid", room_id, {"screen": f"{MARKER}-{n}"}, n) == {"ok": True}
    await _settle()
    assert [m["n"] for m in card_side.handler.sio.to("card-sid", MESSAGE)] == [0, 1, 2]
    assert [m["n"] for m in page_side.handler.sio.to("page-sid", MESSAGE)] == [0, 1, 2]
    for replica, sid, _, _ in strangers:
        assert replica.handler.sio.to(sid, MESSAGE) == []
    for replica in (card_side, page_side):
        assert {room for _, _, room in replica.handler.sio.emitted} <= {"card-sid", "page-sid"}


# ---------- every page message is checked ----------

@pytest.mark.asyncio
@pytest.mark.parametrize("ended", ["card", "sign_in"])
async def test_the_next_page_message_is_refused_once_access_ended(world, ended):
    """What a page sends acts on the Card's machine: no wait for the 5 s bound, for the Card or the sign-in."""
    opened, card_side, page_side = await _joined_pair(world)
    room_id = opened.grant.room_id
    assert await _send(page_side, "page-sid", room_id, {"keys": "a"}) == {"ok": True}
    if ended == "card":
        world.live.refuse = "exact_card_authority_refused"
    else:
        world.sessions.active = False
    assert (await _send(page_side, "page-sid", room_id, {"keys": MARKER}))["ok"] is False
    await _settle()
    assert not any(MARKER in json.dumps(m) for m in card_side.handler.sio.to("card-sid", MESSAGE))
    assert card_side.handler.sio.to("card-sid", CLOSED), "the relay is told the room closed"


@pytest.mark.asyncio
async def test_a_page_message_reads_the_authority_once_and_card_output_stays_on_the_bound(world, monkeypatch):
    opened, card_side, page_side = await _joined_pair(world)
    room_id, reads = opened.grant.room_id, []
    for name in ("validate_room_card_authority", "validate_exact"):
        def counted(*args, _real=getattr(world.live, name), **kwargs):
            reads.append(1)
            return _real(*args, **kwargs)
        monkeypatch.setattr(world.live, name, counted)
    for n in range(4):
        assert await _send(page_side, "page-sid", room_id, {"keys": "a"}, n) == {"ok": True}
    await _settle()
    assert len(reads) == 4, "one read for each typed message, none again at its delivery"
    for n in range(4):
        assert await _send(card_side, "card-sid", room_id, {"screen": "a"}, n) == {"ok": True}
    await _settle()
    assert len(reads) == 4


# ---------- P3 and P3b ----------

@pytest.mark.asyncio
@pytest.mark.parametrize("first_sender", ["card", "page"])
async def test_p3_a_revoked_card_ends_the_room_for_both_within_the_default_5_s(world, first_sender):
    """P3: revoke the relay's Card; after 5 s the next message either way is refused and both members are told."""
    assert rooms.ROOM_AUTHORITY_RECHECK_SECONDS == 5
    opened, card_side, page_side = await _joined_pair(world)
    room_id = opened.grant.room_id
    assert await _send(page_side, "page-sid", room_id, {"keys": "a"}) == {"ok": True}
    world.live.refuse = "exact_card_authority_refused"          # the Card is revoked in Connection Hub
    await asyncio.sleep(5.2)
    sides = {"card": (card_side, "card-sid"), "page": (page_side, "page-sid")}
    replica, sid = sides[first_sender]
    first = await _send(replica, sid, room_id, {"keys": MARKER})
    assert first["ok"] is False, f"the {first_sender}'s first message after the bound is refused: {first}"
    await asyncio.sleep(1.0)
    assert card_side.handler.sio.to("card-sid", CLOSED), "the relay is told the room closed"
    assert page_side.handler.sio.to("page-sid", CLOSED), "the page is told the room closed"
    other_replica, other_sid = sides["page" if first_sender == "card" else "card"]
    assert (await _send(other_replica, other_sid, room_id, {"keys": MARKER}))["ok"] is False
    await _settle()
    delivered = card_side.handler.sio.to("card-sid", MESSAGE) + page_side.handler.sio.to("page-sid", MESSAGE)
    assert not any(MARKER in json.dumps(message) for message in delivered), "nothing reaches a revoked room"


@pytest.mark.asyncio
async def test_p3b_close_with_the_relay_refuses_the_next_send_either_way_within_1_s(world):
    """P3b: the app closes the room; both replicas drop their member when they deliver data_bus.room.closed."""
    opened, card_side, page_side = await _joined_pair(world)
    room_id = opened.grant.room_id
    started = time.monotonic()
    await world.registry.close(tenant=TENANT, project=PROJECT, room_id=room_id, code="room_revoked",
                               relay=world.relay)
    deadline = started + 1.0
    while time.monotonic() < deadline and not (card_side.handler.sio.to("card-sid", CLOSED)
                                               and page_side.handler.sio.to("page-sid", CLOSED)):
        await asyncio.sleep(0.01)
    assert card_side.handler.sio.to("card-sid", CLOSED) == [{"room_id": room_id, "code": "room_revoked"}]
    assert page_side.handler.sio.to("page-sid", CLOSED) == [{"room_id": room_id, "code": "room_revoked"}]
    assert (await _send(card_side, "card-sid", room_id, {"screen": MARKER}))["ok"] is False
    assert (await _send(page_side, "page-sid", room_id, {"keys": MARKER}))["ok"] is False
    assert time.monotonic() - started < 1.0
    await _settle()
    assert card_side.handler.sio.to("card-sid", MESSAGE) == [] and page_side.handler.sio.to("page-sid", MESSAGE) == []


# ---------- P4 ----------

@pytest.mark.asyncio
async def test_p4_a_grant_that_is_not_renewed_ends_on_time(world):
    """P4: without renewal, a message after the expiry plus 5 s is refused either way."""
    short = rooms.DataBusRoomRegistry(world.redis, live_registry=world.live, session_manager=world.sessions,
                                      ttl_seconds=1)
    opened, card_side, page_side = await _joined_pair(world, registry=short)
    room_id = opened.grant.room_id
    await asyncio.sleep(max(0.0, opened.grant.expires_at - time.time()) + 5.2)
    for replica, sid in ((card_side, "card-sid"), (page_side, "page-sid")):
        refused = await _send(replica, sid, room_id, {"keys": MARKER})
        assert refused["ok"] is False and refused["error"] in {"room_closed", "room_expired", "room_not_joined"}


@pytest.mark.asyncio
async def test_p4_a_renewal_keeps_the_room_past_its_first_expiry(world):
    """P4: the board renews in time and the terminal keeps working."""
    short = rooms.DataBusRoomRegistry(world.redis, live_registry=world.live, session_manager=world.sessions,
                                      ttl_seconds=2)
    opened, card_side, page_side = await _joined_pair(world, registry=short)
    first_expiry = opened.grant.expires_at
    await asyncio.sleep(1.2)
    renewed = await short.renew(tenant=TENANT, project=PROJECT, room_id=opened.grant.room_id,
                                generation=opened.grant.generation)
    assert renewed.expires_at > first_expiry
    await asyncio.sleep(max(0.0, first_expiry - time.time()) + 0.5)
    assert await _send(page_side, "page-sid", opened.grant.room_id, {"keys": "a"}) == {"ok": True}
    assert await _send(card_side, "card-sid", opened.grant.room_id, {"screen": "b"}) == {"ok": True}


@pytest.mark.asyncio
async def test_p4_renewing_with_a_stale_generation_or_a_closed_room_is_refused(world):
    opened = await world.registry.open(card=_route(), page=PAGE)
    with pytest.raises(rooms.DataBusRoomError) as stale:
        await world.registry.renew(tenant=TENANT, project=PROJECT, room_id=opened.grant.room_id,
                                   generation=opened.grant.generation + 1)
    assert stale.value.code == "room_generation_stale"
    await world.registry.close(tenant=TENANT, project=PROJECT, room_id=opened.grant.room_id)
    with pytest.raises(rooms.DataBusRoomError) as closed:
        await world.registry.renew(tenant=TENANT, project=PROJECT, room_id=opened.grant.room_id,
                                   generation=opened.grant.generation)
    assert closed.value.code in {"room_closed", "room_expired"}


@pytest.mark.asyncio
async def test_p4_a_renewal_keeps_the_room_and_a_closed_room_admits_no_one(world):
    """P4: a renewal never cuts a live room, so its generation and page token stay; a closed room's
    token stops working, and the next ``open()`` is a new room with its own token."""
    opened = await world.registry.open(card=_route(), page=PAGE)
    renewed = await world.registry.renew(tenant=TENANT, project=PROJECT, room_id=opened.grant.room_id,
                                         generation=opened.grant.generation)
    grant = getattr(renewed, "grant", renewed)
    assert grant.generation == opened.grant.generation
    assert grant.expires_at >= opened.grant.expires_at
    page_side = world.replica()
    joined = await page_side.join(sid="page-sid", socket_session=_page_meta(),
                                  data={"room_id": opened.grant.room_id, "token": opened.page_token})
    assert joined.get("ok") is True
    await world.registry.close(tenant=TENANT, project=PROJECT, room_id=opened.grant.room_id)
    again = await world.registry.open(card=_route(), page=PAGE)
    assert again.grant.room_id != opened.grant.room_id
    assert again.page_token != opened.page_token
    late = world.replica()
    refused = await late.join(sid="page-sid-2", socket_session=_page_meta(),
                              data={"room_id": opened.grant.room_id, "token": opened.page_token})
    assert refused.get("ok") is False


# ---------- P5 ----------

@pytest.mark.asyncio
async def test_p5_16_kib_each_way_at_the_boundary(world):
    """P5: a full screen of 16 KiB passes either way; one byte more is refused, never truncated."""
    opened, card_side, page_side = await _joined_pair(world)
    room_id = opened.grant.room_id
    limit = rooms.ROOM_MESSAGE_MAX_BYTES
    assert limit == 16 * 1024
    fits, over = "x" * (limit - 2), "x" * (limit - 1)   # JSON strings of exactly 16384 and 16385 bytes
    for replica, sid in ((card_side, "card-sid"), (page_side, "page-sid")):
        assert await _send(replica, sid, room_id, fits) == {"ok": True}
        assert await _send(replica, sid, room_id, over) == {"ok": False, "error": "room_message_too_large"}
    await _settle()
    assert [len(m["data"]) for m in page_side.handler.sio.to("page-sid", MESSAGE)] == [limit - 2]
    assert [len(m["data"]) for m in card_side.handler.sio.to("card-sid", MESSAGE)] == [limit - 2]


@pytest.mark.asyncio
async def test_p5_64_a_second_with_a_burst_of_256_and_nothing_dropped_silently(world, monkeypatch):
    """P5: a typing burst of 256 passes, the next is refused with room_rate_limited, and every accepted
    message reaches the other member; after a second about 64 more pass."""
    assert (rooms.ROOM_RATE_PER_SECOND, rooms.ROOM_RATE_BURST) == (64, 256)
    opened, card_side, page_side = await _joined_pair(world)
    room_id = opened.grant.room_id

    async def burst(count, start):
        acks = [await _send(page_side, "page-sid", room_id, {"k": n}, n) for n in range(start, start + count)]
        assert all(ack == {"ok": True} or ack == {"ok": False, "error": "room_rate_limited"} for ack in acks)
        return sum(ack["ok"] for ack in acks)

    # The fake pipeline queues the entire burst before its consumer can run.
    # Advance only the ingress clock so CPU time cannot refill tokens mid-burst.
    now = time.monotonic()
    monkeypatch.setattr(ingress_rooms, "time", SimpleNamespace(time=time.time, monotonic=lambda: now))
    page_side.member("page-sid", room_id).filled_at = now
    first = await burst(300, 0)
    assert first == 256
    await _settle()
    now += 1
    second = await burst(100, 300)
    assert second == 64
    for _ in range(200):
        await asyncio.sleep(0.005)
        if len(card_side.handler.sio.to("card-sid", MESSAGE)) >= first + second:
            break
    assert len(card_side.handler.sio.to("card-sid", MESSAGE)) == first + second, \
        "every accepted message is delivered: nothing is dropped silently"


# ---------- P6 ----------

@pytest.mark.asyncio
async def test_p6_no_payload_or_token_in_any_log_line(world, caplog):
    """P6: after a session of keystrokes, screens, refusals and a close, no log line holds their bytes."""
    caplog.set_level(logging.DEBUG)
    opened, card_side, page_side = await _joined_pair(world)
    room_id = opened.grant.room_id
    await _send(page_side, "page-sid", room_id, {"keys": MARKER})
    await _send(card_side, "card-sid", room_id, {"screen": MARKER})
    await _send(page_side, "page-sid", room_id, MARKER * 2000)            # too large
    await page_side.join(sid="x-sid", socket_session=_page_meta(), data={"room_id": room_id, "token": MARKER})
    await _send(page_side, "x-sid", room_id, {"keys": MARKER})            # not joined
    await world.registry.close(tenant=TENANT, project=PROJECT, room_id=room_id, relay=world.relay)
    await _settle()
    text = "\n".join(f"{record.getMessage()} {record.args!r}" for record in caplog.records)
    assert MARKER not in text
    assert opened.page_token not in text
    assert rooms.token_digest(opened.page_token) not in text


# ---------- P8 ----------

@pytest.mark.asyncio
async def test_p8_with_stock_descriptors_open_join_and_send_are_refused(descriptor):
    """P8: a platform release with rooms in it changes nothing until the descriptor turns them on."""
    descriptor({}, component="ingress")
    redis, live, sessions = FakeRedis(), FakeLive(), FakeSessions()
    registry = rooms.DataBusRoomRegistry(redis, live_registry=live, session_manager=sessions)
    with pytest.raises(rooms.DataBusRoomError) as refused:
        await registry.open(card=_route(), page=PAGE)
    assert refused.value.code == "room_disabled"
    handler = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(redis_async=redis)),
                              gateway_adapter=SimpleNamespace(gateway=SimpleNamespace(session_manager=sessions)),
                              sio=FakeSio(), _comm=Relay(), held_sessions=set())
    ingress = ingress_rooms.DataBusRoomIngress(handler, live_registry=live)
    assert await ingress.join(sid="card-sid", socket_session=_card_meta(), data={"room_id": "r"}) == {
        "ok": False, "error": "room_disabled"}
    assert redis.values == {}, "nothing is written while rooms are off"


# ---------- room timing ----------

TIMING_ON = services(ingress={"data_bus_rooms_enabled": True, "data_bus_room_allowed_origins": [ORIGIN],
                              "data_bus_room_timing_enabled": True},
                     proc={"data_bus_rooms_enabled": True})
SEND_FIELDS = ["room_id", "from", "result", "send_ms", "renewal_wait_ms", "recheck_ms", "redis_ms", "publish_ms",
               "loop_lag_ms"]
DELIVER_FIELDS = ["room_id", "to", "result", "pubsub_ms", "queue_ms", "deliver_ms", "loop_lag_ms"]


@pytest.fixture
def timed(world, descriptor):
    descriptor(TIMING_ON, component="ingress")
    return world


def _timing_lines(caplog, side: str = "send") -> list[str]:
    head = f"Data Bus room {side} timing "
    return [record.getMessage() for record in caplog.records if record.getMessage().startswith(head)]


def _timing_fields(line: str) -> dict[str, str]:
    return dict(part.split("=", 1) for part in line.split()[5:])


def _stop_probes(*replicas) -> None:
    for replica in replicas:
        replica._loop_lag.stop()


@pytest.mark.asyncio
async def test_w311_off_by_default_no_line_no_stamp_no_probe(world, caplog):
    """Without the descriptor key: no timing line, no publish stamp in the envelope, and no probe task."""
    caplog.set_level(logging.DEBUG)
    opened, card_side, page_side = await _joined_pair(world)
    room_id = opened.grant.room_id
    published = []
    relay_publish = world.relay.publish_guarded

    async def spy(**kwargs):
        published.append(kwargs["message"])
        return await relay_publish(**kwargs)

    world.relay.publish_guarded = spy
    assert await _send(page_side, "page-sid", room_id, {"keys": MARKER}) == {"ok": True}
    assert await _send(card_side, "card-sid", room_id, {"screen": MARKER}) == {"ok": True}
    await _settle()
    assert _timing_lines(caplog, "send") == [] and _timing_lines(caplog, "deliver") == []
    assert published and all(ingress_rooms._SENT_AT not in message for message in published)
    assert card_side._loop_lag._task is None and page_side._loop_lag._task is None
    assert card_side._timing_logged == {} and page_side._timing_logged == {}


@pytest.mark.asyncio
async def test_w311_one_send_line_per_room_per_sample_window(timed, caplog, monkeypatch):
    """At most one send line per room per 10 s, whoever sends; the next window logs again."""
    caplog.set_level(logging.INFO, logger="kdcube.data_bus.rooms")
    opened, card_side, page_side = await _joined_pair(timed)
    room_id = opened.grant.room_id
    assert card_side.timing_sample_seconds == ingress_rooms.ROOM_TIMING_SAMPLE_SECONDS == 10.0
    clock = [time.monotonic()]
    monkeypatch.setattr(ingress_rooms.time, "monotonic", lambda: clock[0])
    for n in range(5):
        assert await _send(page_side, "page-sid", room_id, {"keys": MARKER}, n) == {"ok": True}
        clock[0] += 1.0
    assert len(_timing_lines(caplog)) == 1
    clock[0] += 5.0  # 10 s after the first line
    assert await _send(page_side, "page-sid", room_id, {"keys": MARKER}, 5) == {"ok": True}
    assert await _send(card_side, "card-sid", room_id, {"screen": MARKER}, 0) == {"ok": True}
    lines = _timing_lines(caplog)
    assert len(lines) == 3, lines  # the page's second window and the card's replica's first
    assert [_timing_fields(line)["from"] for line in lines] == ["page", "page", "card"]
    _stop_probes(card_side, page_side)


@pytest.mark.asyncio
async def test_w311_the_send_line_has_the_fields_and_never_the_data(timed, caplog):
    """The send fields, with numbers; no message data, token or digest anywhere in the log."""
    caplog.set_level(logging.DEBUG)
    opened, card_side, page_side = await _joined_pair(timed)
    room_id = opened.grant.room_id
    assert await _send(page_side, "page-sid", room_id, {"keys": MARKER}) == {"ok": True}
    await _settle()
    (line,) = _timing_lines(caplog)
    fields = _timing_fields(line)
    assert list(fields) == SEND_FIELDS
    assert fields["room_id"] == room_id and fields["from"] == "page" and fields["result"] == "ok"
    timings = {key: float(value) for key, value in fields.items() if key.endswith("_ms")}
    assert all(value >= 0 for value in timings.values())
    assert timings["recheck_ms"] == 0.0  # joined just now: no re-check due
    assert timings["send_ms"] >= timings["redis_ms"] + timings["publish_ms"]
    text = "\n".join(f"{record.getMessage()} {record.args!r}" for record in caplog.records)
    assert MARKER not in text and opened.page_token not in text
    assert rooms.token_digest(opened.page_token) not in text
    assert "data=" not in line and "keys" not in line
    _stop_probes(card_side, page_side)


@pytest.mark.asyncio
async def test_w311_a_refused_message_logs_its_code(timed, caplog):
    """A send refused after the member is known logs the refusal code in its sampled line."""
    caplog.set_level(logging.INFO, logger="kdcube.data_bus.rooms")
    opened, card_side, page_side = await _joined_pair(timed)
    assert await _send(page_side, "page-sid", opened.grant.room_id, MARKER * 2000) == {
        "ok": False, "error": "room_message_too_large"}
    (line,) = _timing_lines(caplog)
    assert _timing_fields(line)["result"] == "room_message_too_large"
    assert MARKER not in line
    _stop_probes(card_side, page_side)


@pytest.mark.asyncio
async def test_w311_a_due_recheck_is_timed_and_a_stranger_logs_no_line(timed, caplog, monkeypatch):
    """The 5 s authority re-check shows in recheck_ms; a socket that is no member logs nothing and keeps no key."""
    caplog.set_level(logging.INFO, logger="kdcube.data_bus.rooms")
    opened, card_side, page_side = await _joined_pair(timed)
    room_id = opened.grant.room_id
    slow = timed.live.validate_room_card_authority

    async def slow_check(route):
        await asyncio.sleep(0.02)
        return await slow(route)

    monkeypatch.setattr(timed.live, "validate_room_card_authority", slow_check)
    page_side.members["page-sid"][room_id].checked_at -= page_side.recheck_seconds
    assert await _send(page_side, "page-sid", room_id, {"keys": MARKER}) == {"ok": True}
    (line,) = _timing_lines(caplog)
    fields = _timing_fields(line)
    assert float(fields["recheck_ms"]) >= 15.0 and float(fields["send_ms"]) >= float(fields["recheck_ms"])
    assert await _send(page_side, "stranger-sid", "made-up-room", {"keys": MARKER}) == {
        "ok": False, "error": "room_not_joined"}
    assert len(_timing_lines(caplog)) == 1
    assert all(key[1] != "made-up-room" for key in page_side._timing_logged)
    _stop_probes(card_side, page_side)


@pytest.mark.asyncio
async def test_w311_the_receiving_ingress_logs_pubsub_queue_and_deliver(timed, caplog, monkeypatch):
    """The sender stamps its publish time; the receiver's line gives the hop, the queue and _deliver's own time."""
    caplog.set_level(logging.INFO, logger="kdcube.data_bus.rooms")
    opened, card_side, page_side = await _joined_pair(timed)
    room_id = opened.grant.room_id
    real_publish = timed.relay.publish_guarded

    async def slow_hop(**kwargs):
        await asyncio.sleep(0.03)  # the Pub/Sub hop
        return await real_publish(**kwargs)

    monkeypatch.setattr(timed.relay, "publish_guarded", slow_hop)
    assert await _send(page_side, "page-sid", room_id, {"keys": MARKER}) == {"ok": True}
    await _settle()
    (line,) = _timing_lines(caplog, "deliver")
    fields = _timing_fields(line)
    assert list(fields) == DELIVER_FIELDS
    assert fields["room_id"] == room_id and fields["to"] == "card" and fields["result"] == "ok"
    assert float(fields["pubsub_ms"]) >= 25.0
    assert float(fields["queue_ms"]) >= 0 and float(fields["deliver_ms"]) >= 0
    assert MARKER not in line
    message = card_side.handler.sio.to("card-sid", MESSAGE)[-1]
    assert ingress_rooms._SENT_AT not in message and ingress_rooms._RECEIVED_AT not in message
    assert message["data"] == {"keys": MARKER}
    send_line = _timing_fields(_timing_lines(caplog, "send")[0])
    assert float(send_line["publish_ms"]) >= 25.0  # the sender's publish call includes the hop here
    _stop_probes(card_side, page_side)


@pytest.mark.asyncio
async def test_w311_one_deliver_line_per_room_per_sample_window(timed, caplog):
    """The receiving side has its own 10 s per room bound."""
    caplog.set_level(logging.INFO, logger="kdcube.data_bus.rooms")
    opened, card_side, page_side = await _joined_pair(timed)
    room_id = opened.grant.room_id
    for n in range(4):
        assert await _send(card_side, "card-sid", room_id, {"screen": MARKER}, n) == {"ok": True}
    await _settle()
    assert [m["n"] for m in page_side.handler.sio.to("page-sid", MESSAGE)] == [0, 1, 2, 3]
    lines = _timing_lines(caplog, "deliver")
    assert len(lines) == 1 and _timing_fields(lines[0])["to"] == "page"
    page_side._timing_logged[("deliver", room_id)] -= page_side.timing_sample_seconds
    assert await _send(card_side, "card-sid", room_id, {"screen": MARKER}, 4) == {"ok": True}
    await _settle()
    assert len(_timing_lines(caplog, "deliver")) == 2
    _stop_probes(card_side, page_side)


@pytest.mark.asyncio
async def test_w311_the_sampler_forgets_a_room_when_it_closes_here(timed, caplog):
    """The per-room sampler entries are pruned when no socket on this replica holds the room any more."""
    caplog.set_level(logging.INFO, logger="kdcube.data_bus.rooms")
    opened, card_side, page_side = await _joined_pair(timed)
    room_id = opened.grant.room_id
    assert await _send(page_side, "page-sid", room_id, {"keys": MARKER}) == {"ok": True}
    await _settle()
    assert ("send", room_id) in page_side._timing_logged and ("deliver", room_id) in card_side._timing_logged
    page_side.drop("page-sid")
    assert all(key[1] != room_id for key in page_side._timing_logged)
    assert await _send(card_side, "card-sid", room_id, {"screen": MARKER}) == {"ok": True}
    assert ("send", room_id) in card_side._timing_logged
    await timed.registry.close(tenant=TENANT, project=PROJECT, room_id=room_id, relay=timed.relay)
    assert await _send(card_side, "card-sid", room_id, {"screen": MARKER}) == {"ok": False, "error": "room_closed"}
    assert all(key[1] != room_id for key in card_side._timing_logged)
    _stop_probes(card_side, page_side)


@pytest.mark.asyncio
async def test_w311_the_loop_lag_probe_measures_a_blocked_loop():
    """The probe's overshoot is the loop's lag: a 50 ms block shows as at least about 40 ms."""
    probe = ingress_rooms._LoopLagProbe(interval=0.01)
    probe.ensure_started()
    await asyncio.sleep(0.03)
    time.sleep(0.05)  # block the loop: the probe's due wake-up runs about 40 ms late
    for _ in range(3):
        await asyncio.sleep(0)
    try:
        assert probe.lag_ms >= 40.0, probe.lag_ms
    finally:
        probe.stop()


@pytest.mark.parametrize(("value", "expected"), [(None, False), (False, False), ("true", False), (True, True)])
def test_w311_the_timing_key_is_descriptor_only_and_true_only_when_true(descriptor, monkeypatch, value, expected):
    """Only a YAML ``true`` under the ingress service turns timing on; an environment variable never does."""
    monkeypatch.setenv("DATA_BUS_ROOM_TIMING_ENABLED", "true")
    monkeypatch.setenv("KDCUBE_DATA_BUS_ROOM_TIMING_ENABLED", "true")
    block = {} if value is None else {"data_bus_room_timing_enabled": value}
    settings = descriptor(services(ingress=block), component="ingress")
    assert settings.PLATFORM.SERVICE.DATA_BUS_ROOM_TIMING_ENABLED is expected
    assert ingress_rooms.data_bus_room_timing_enabled() is expected
