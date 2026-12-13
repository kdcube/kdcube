# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Data Bus rooms: grants, membership (Card and page), forwarding, revocation, limits.

Transport and authority doubles hold synthetic state; the envelopes cross the
real ingress join/send/submit code and the shared relay dispatch filter.
"""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import pytest

import kdcube_ai_app.apps.chat.ingress.socketio.rooms as ingress_rooms
import kdcube_ai_app.apps.chat.sdk.runtime.data_bus.rooms as rooms
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.exact_route import DataBusExactRoute, DataBusExactRouteError

TENANT, PROJECT, BUNDLE = "tenant-a", "project-a", "example@1-0"
ORIGIN = "https://app.example"
MARKER = "private-room-marker"


def _route(**overrides) -> DataBusExactRoute:
    values = dict(tenant=TENANT, project=PROJECT, bundle_id=BUNDLE, principal="card:access-a",
                  session_id="card-session", socket_id="card-sid", registration_id="reg-1",
                  credential_session_id="bsn-1", access_id="access-a", client_id="client-a",
                  resource="https://example.test/mcp", grantor_user_id="owner-a",
                  delegate_identity="integration:delegate-a",
                  expires_at=int(time.time()) + 3600, lease_expires_at=int(time.time()) + 75)
    values.update(overrides)
    return DataBusExactRoute(**values)


PAGE = rooms.DataBusRoomPage(session_id="page-session", user_id="person-a")


class FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, tuple[str, float]] = {}
        self.published: list[tuple[str, dict]] = []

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
        membership_key = None
        binding_key = None
        if numkeys == 3 and script == rooms._RENEW_CARD:
            membership_key, *args = args
        elif numkeys == 3 and script == rooms._BIND_CARD:
            binding_key, *args = args
        else:
            assert numkeys == 2
        if await self.get(grant_key) is None:
            return -1
        if script == rooms._RENEW_CARD:
            value, ttl_ms = args
            expires_at = time.time() + int(ttl_ms) / 1000
            self.values[grant_key] = (value, expires_at)
            for touched in (key, membership_key):
                if touched is not None and await self.get(touched) is not None:
                    self.values[touched] = (self.values[touched][0], expires_at)
            return 1
        assert script == rooms._BIND_CARD
        if self.before_swap is not None:
            hook, self.before_swap = self.before_swap, None
            await hook()
        expected, value, *binding = args
        if (await self.get(key) or "") != expected:
            return 0
        if binding_key is not None and await self.get(binding_key) != binding[0]:
            return 0
        self.values[key] = (value, self.values[grant_key][1])
        return 1


    before_swap = None


class FakeLive:
    """The live registrations: socket id -> (registration id, session id, principal), as ingress recorded them."""

    def __init__(self) -> None:
        self.refuse: str | None = None
        self.calls = 0
        self.registrations = {"card-sid": ("reg-1", "card-session", "card:access-a")}

    def _current(self, route):
        if self.registrations.get(route.socket_id) != (route.registration_id, route.session_id, route.principal):
            raise DataBusExactRouteError("exact_registration_mismatch")

    async def validate_exact(self, route, **_):
        self.calls += 1
        if self.refuse:
            raise DataBusExactRouteError(self.refuse)
        self._current(route)
        return route

    async def validate_room_card_authority(self, route):
        if self.refuse:
            raise DataBusExactRouteError(self.refuse)

    async def exact_route(self, *, tenant, project, bundle_id, principal, session_id, socket_id, registration_id):
        registration = self.registrations.get(socket_id)
        if registration is None or registration[2] != principal:
            raise DataBusExactRouteError("exact_registration_mismatch")
        route = _route(session_id=session_id, socket_id=socket_id, registration_id=registration_id,
                       principal=principal, access_id=principal.removeprefix("card:"))
        return await self.validate_exact(route)

    async def exact_routes(self, *, tenant, project, bundle_id, principal):
        return tuple(_route(socket_id=sid, registration_id=reg, session_id=session)
                     for sid, (reg, session, owner) in self.registrations.items() if owner == principal)

    async def exact_registered(self, route):
        return await _registered(self, route)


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

    async def emit(self, event, data, room=None, ignore_queue=False):
        assert ignore_queue is True
        self.emitted.append((event, data, room))


class Relay:
    """The shared relay: a guarded envelope reaches only the ingress holding the target socket."""

    def __init__(self) -> None:
        self.ingresses: list = []

    async def publish_guarded(self, *, session_id, tenant, project, message):
        json.dumps(message)  # it crosses Redis as JSON
        count = 0
        for ingress in self.ingresses:
            count += 1
            ingress.submit(message)
        return count


@pytest.fixture
def world(monkeypatch):
    monkeypatch.setattr(rooms, "data_bus_rooms_enabled", lambda: True)
    monkeypatch.setattr(ingress_rooms, "data_bus_rooms_enabled", lambda: True)
    redis, live, sessions, relay = FakeRedis(), FakeLive(), FakeSessions(), Relay()

    def ingress(**kwargs):
        handler = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(redis_async=redis)),
                                  gateway_adapter=SimpleNamespace(gateway=SimpleNamespace(session_manager=sessions)),
                                  sio=FakeSio(), _comm=relay)
        made = ingress_rooms.DataBusRoomIngress(handler, allowed_origins=(ORIGIN,), live_registry=live, **kwargs)
        relay.ingresses.append(made)
        return made

    registry = rooms.DataBusRoomRegistry(redis, live_registry=live, session_manager=sessions)
    return SimpleNamespace(redis=redis, live=live, sessions=sessions, relay=relay, ingress=ingress, registry=registry)


def _card_session():
    return {"tenant": TENANT, "project": PROJECT, "bundle_id": BUNDLE, "data_bus_registration_id": "reg-1",
            "data_bus_scope": {"credential_kind": "delegated_card"}, "user_session": {"session_id": "card-session"}}


def _page_session(origin=ORIGIN, session_id="page-session"):
    return {"tenant": TENANT, "project": PROJECT, "bundle_id": BUNDLE, "origin": origin, "data_bus_scope": None,
            "user_session": {"session_id": session_id, "user_id": "person-a"}}


async def _opened(world, **kwargs):
    if kwargs:
        opened = await world.registry.open(card=_route(**kwargs), page=PAGE)
    else:
        opened = await world.registry.open_for_principal(
            tenant=TENANT, project=PROJECT, bundle_id=BUNDLE, principal="card:access-a", page=PAGE)
    return opened.grant, opened.page_token


@pytest.mark.asyncio
async def test_a_grant_names_two_members_stores_only_the_token_hash_and_never_outlives_either(world):
    grant, token = await _opened(world, expires_at=int(time.time()) + 20)
    stored = json.loads(await world.redis.get(rooms.room_key(TENANT, PROJECT, grant.room_id)))
    assert token not in json.dumps(stored) and stored["token_sha256"] == rooms.token_digest(token)
    assert grant.expires_at <= int(time.time()) + 20          # capped by the Card's credential
    grant2, _ = await _opened(world)
    assert grant2.expires_at <= int(time.time()) + rooms.ROOM_TTL_SECONDS
    world.live.refuse = "exact_credential_session_inactive"
    with pytest.raises(rooms.DataBusRoomError) as refused:
        await world.registry.open(card=_route(), page=PAGE)
    assert refused.value.code == "room_card_exact_credential_session_inactive"
    world.live.refuse = None
    world.sessions.active = False
    with pytest.raises(rooms.DataBusRoomError) as refused:
        await world.registry.open(card=_route(), page=PAGE)
    assert refused.value.code == "room_page_session_inactive"


@pytest.mark.asyncio
async def test_rooms_are_refused_while_the_descriptor_key_is_off(world, monkeypatch):
    monkeypatch.setattr(rooms, "data_bus_rooms_enabled", lambda: False)
    monkeypatch.setattr(ingress_rooms, "data_bus_rooms_enabled", lambda: False)
    with pytest.raises(rooms.DataBusRoomError) as refused:
        await world.registry.open(card=_route(), page=PAGE)
    assert refused.value.code == "room_disabled"
    joined = await world.ingress().join(sid="card-sid", socket_session=_card_session(), data={"room_id": "x"})
    assert joined == {"ok": False, "error": "room_disabled"}


@pytest.mark.asyncio
async def test_the_two_members_exchange_messages_and_nothing_else_receives_them(world):
    grant, token = await _opened(world)
    card_ingress, page_ingress = world.ingress(), world.ingress()
    assert (await card_ingress.join(sid="card-sid", socket_session=_card_session(),
                                    data={"room_id": grant.room_id}))["role"] == "card"
    assert (await page_ingress.join(sid="page-sid", socket_session=_page_session(),
                                    data={"room_id": grant.room_id, "token": token}))["role"] == "page"
    assert await page_ingress.send(sid="page-sid", data={"room_id": grant.room_id, "n": 1,
                                                          "data": {"keys": MARKER}}) == {"ok": True}
    assert await card_ingress.send(sid="card-sid", data={"room_id": grant.room_id, "n": 7,
                                                          "data": {"screen": "x"}}) == {"ok": True}
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert card_ingress.handler.sio.emitted == [(ingress_rooms.ROOM_MESSAGE_EVENT, {
        "room_id": grant.room_id, "generation": 1, "from": "page", "n": 1, "data": {"keys": MARKER}}, "card-sid")]
    assert page_ingress.handler.sio.emitted == [(ingress_rooms.ROOM_MESSAGE_EVENT, {
        "room_id": grant.room_id, "generation": 1, "from": "card", "n": 7, "data": {"screen": "x"}}, "page-sid")]
    # Only the grant and the two expiring socket bindings are stored.
    assert set(world.redis.values) == {rooms.room_key(TENANT, PROJECT, grant.room_id),
                                       rooms.page_socket_key(TENANT, PROJECT, grant.room_id),
                                       rooms.card_socket_key(TENANT, PROJECT, grant.room_id)}
    assert MARKER not in json.dumps({k: v[0] for k, v in world.redis.values.items()})


@pytest.mark.asyncio
async def test_one_socket_is_a_member_of_several_rooms_and_joining_one_never_ends_another(world):
    # A page with two live terminals, and one Card socket serving both: each room keeps its messages and its close.
    first, first_token = await _opened(world)
    second, second_token = await _opened(world)
    card_ingress, page_ingress = world.ingress(), world.ingress()
    for grant, token in ((first, first_token), (second, second_token)):
        assert (await card_ingress.join(sid="card-sid", socket_session=_card_session(),
                                        data={"room_id": grant.room_id}))["ok"] is True
        assert (await page_ingress.join(sid="page-sid", socket_session=_page_session(),
                                        data={"room_id": grant.room_id, "token": token}))["ok"] is True
    for n, grant in enumerate((first, second, first), start=1):
        assert await page_ingress.send(sid="page-sid", data={"room_id": grant.room_id, "n": n,
                                                              "data": {"keys": n}}) == {"ok": True}
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert [(data["room_id"], data["n"]) for _event, data, _sid in card_ingress.handler.sio.emitted] == [
        (first.room_id, 1), (second.room_id, 2), (first.room_id, 3)]
    # closing one room leaves the other on the same sockets
    await world.registry.close(tenant=TENANT, project=PROJECT, room_id=first.room_id, code="room_closed")
    assert (await page_ingress.send(sid="page-sid", data={"room_id": first.room_id, "data": {}}))["ok"] is False
    assert await page_ingress.send(sid="page-sid", data={"room_id": second.room_id, "n": 4,
                                                          "data": {}}) == {"ok": True}
    assert page_ingress.member("page-sid", first.room_id) is None
    assert page_ingress.member("page-sid", second.room_id) is not None
    # a socket's rooms are bounded; leaving the socket drops every room it held
    page_ingress.drop("page-sid")
    assert page_ingress.member("page-sid", second.room_id) is None


@pytest.mark.asyncio
async def test_a_socket_joins_at_most_the_room_limit(world, monkeypatch):
    monkeypatch.setattr(ingress_rooms, "MAX_ROOMS_PER_SOCKET", 2)
    page_ingress = world.ingress()
    opened = [await _opened(world) for _ in range(3)]
    answers = [await page_ingress.join(sid="page-sid", socket_session=_page_session(),
                                       data={"room_id": grant.room_id, "token": token}) for grant, token in opened]
    assert [answer["ok"] for answer in answers] == [True, True, False]
    assert answers[2]["error"] == "room_limit"
    # joining a room it already holds again is not a new room
    grant, token = opened[0]
    assert (await page_ingress.join(sid="page-sid", socket_session=_page_session(),
                                    data={"room_id": grant.room_id, "token": token}))["ok"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("session, data, code", [
    (_page_session(origin=""), {"token": "T"}, "room_origin_missing"),
    (_page_session(origin="https://other.example"), {"token": "T"}, "room_origin_not_allowed"),
    (_page_session(), {}, "room_token_invalid"),
    (_page_session(), {"token": "wrong"}, "room_token_invalid"),
    (_page_session(session_id="another-session"), {"token": "T"}, "room_member_mismatch"),
])
async def test_a_page_joins_only_with_its_token_from_an_allowed_origin(world, session, data, code):
    grant, token = await _opened(world)
    data = {"room_id": grant.room_id, **({"token": token if data["token"] == "T" else data["token"]}
                                         if "token" in data else {})}
    assert await world.ingress().join(sid="page-sid", socket_session=session, data=data) == {"ok": False,
                                                                                              "error": code}


@pytest.mark.asyncio
async def test_a_star_or_empty_origin_allowlist_admits_no_page(world):
    grant, token = await _opened(world)
    for allowed in ((), ("*",)):
        ingress = world.ingress()
        ingress._allowed_origins = allowed
        joined = await ingress.join(sid="page-sid", socket_session=_page_session(),
                                    data={"room_id": grant.room_id, "token": token})
        assert joined == {"ok": False, "error": "room_origin_not_allowed"}


@pytest.mark.asyncio
async def test_a_card_joins_only_as_the_registration_the_grant_names(world):
    grant, _ = await _opened(world)
    for change in ({"data_bus_registration_id": "reg-2"}, {"user_session": {"session_id": "other"}},
                   {"bundle_id": "other@1-0"}):
        joined = await world.ingress().join(sid="card-sid", socket_session={**_card_session(), **change},
                                            data={"room_id": grant.room_id})
        assert joined == {"ok": False, "error": "room_member_mismatch"}
    joined = await world.ingress().join(sid="another-sid", socket_session=_card_session(),
                                        data={"room_id": grant.room_id})
    assert joined == {"ok": False, "error": "room_member_mismatch"}


@pytest.mark.asyncio
async def test_closing_the_room_stops_both_members_at_once(world):
    grant, token = await _opened(world)
    card_ingress, page_ingress = world.ingress(), world.ingress()
    await card_ingress.join(sid="card-sid", socket_session=_card_session(), data={"room_id": grant.room_id})
    await page_ingress.join(sid="page-sid", socket_session=_page_session(), data={"room_id": grant.room_id,
                                                                                    "token": token})
    await world.registry.close(tenant=TENANT, project=PROJECT, room_id=grant.room_id, code="room_revoked",
                               relay=world.relay)
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert (ingress_rooms.ROOM_CLOSED_EVENT, {"room_id": grant.room_id, "code": "room_revoked"},
            "card-sid") in card_ingress.handler.sio.emitted
    assert (ingress_rooms.ROOM_CLOSED_EVENT, {"room_id": grant.room_id, "code": "room_revoked"},
            "page-sid") in page_ingress.handler.sio.emitted
    assert await page_ingress.send(sid="page-sid", data={"room_id": grant.room_id, "data": {}}) == {
        "ok": False, "error": "room_not_joined"}


@pytest.mark.asyncio
async def test_a_card_revoked_elsewhere_ends_the_room_within_the_recheck_bound(world):
    grant, token = await _opened(world)
    card_ingress, page_ingress = world.ingress(recheck_seconds=0.05), world.ingress(recheck_seconds=0.05)
    await card_ingress.join(sid="card-sid", socket_session=_card_session(), data={"room_id": grant.room_id})
    await page_ingress.join(sid="page-sid", socket_session=_page_session(), data={"room_id": grant.room_id,
                                                                                    "token": token})
    world.live.refuse = "exact_credential_session_inactive"   # the Card is revoked in Connection Hub
    assert (await card_ingress.send(sid="card-sid", data={"room_id": grant.room_id, "data": {}}))["ok"] is True
    await asyncio.sleep(0.06)                                  # the bound passes
    refused = await card_ingress.send(sid="card-sid", data={"room_id": grant.room_id, "data": {}})
    assert refused == {"ok": False, "error": "room_card_exact_credential_session_inactive"}
    # the receiving side applies the same bound before it emits to the Card
    await page_ingress.send(sid="page-sid", data={"room_id": grant.room_id, "data": {"keys": MARKER}})
    await asyncio.sleep(0.01)
    assert not any(event == ingress_rooms.ROOM_MESSAGE_EVENT for event, _, _ in card_ingress.handler.sio.emitted)


@pytest.mark.asyncio
async def test_a_sign_out_ends_the_page_member_within_the_recheck_bound(world):
    grant, token = await _opened(world)
    page_ingress = world.ingress(recheck_seconds=0.05)
    await page_ingress.join(sid="page-sid", socket_session=_page_session(), data={"room_id": grant.room_id,
                                                                                    "token": token})
    world.sessions.active = False
    await asyncio.sleep(0.06)
    assert await page_ingress.send(sid="page-sid", data={"room_id": grant.room_id, "data": {}}) == {
        "ok": False, "error": "room_page_session_inactive"}


@pytest.mark.asyncio
async def test_size_and_rate_are_capped_per_member(world):
    grant, token = await _opened(world)
    page_ingress = world.ingress(rate_per_second=0.0001, burst=2)
    assert (await world.ingress().join(sid="card-sid", socket_session=_card_session(),
                                       data={"room_id": grant.room_id}))["ok"] is True
    await page_ingress.join(sid="page-sid", socket_session=_page_session(), data={"room_id": grant.room_id,
                                                                                    "token": token})
    page_ingress.member("page-sid", grant.room_id).tokens = 2
    too_big = {"room_id": grant.room_id, "data": "x" * (rooms.ROOM_MESSAGE_MAX_BYTES + 1)}
    assert await page_ingress.send(sid="page-sid", data=too_big) == {"ok": False, "error": "room_message_too_large"}
    # the refused oversize message spent one token; the second goes through; the third is over the burst
    assert await page_ingress.send(sid="page-sid", data={"room_id": grant.room_id, "data": 1}) == {"ok": True}
    assert await page_ingress.send(sid="page-sid", data={"room_id": grant.room_id, "data": 1}) == {
        "ok": False, "error": "room_rate_limited"}


def test_room_envelopes_reach_only_the_guarded_socket_listener():
    from kdcube_ai_app.apps.chat.emitters import ChatRelayCommunicator, exact_live_delivery_listener

    seen: list[str] = []

    async def ordinary(message):
        seen.append("ordinary")

    @exact_live_delivery_listener
    async def guarded(message):
        seen.append("guarded")

    relay = ChatRelayCommunicator.__new__(ChatRelayCommunicator)
    relay._callbacks = [ordinary, guarded]
    asyncio.run(relay._dispatch({"room_binding": {"target_sid": "s"}, "data": {"keys": MARKER}}))
    assert seen == ["guarded"]


@pytest.mark.asyncio
@pytest.mark.parametrize("store_state, code", [
    ("no_store", "room_page_authority_unavailable"),
    ("signed_out", "room_page_session_inactive"),
    ("user_disabled", "room_page_session_inactive"),
    ("active", None),
])
async def test_a_page_whose_session_names_its_sign_in_is_checked_against_the_authority(monkeypatch, store_state, code):
    import kdcube_ai_app.auth.session_authority_runtime as authority

    now = int(time.time())

    class Store:
        async def get_validation_state(self, session_id):
            return SimpleNamespace(
                session={"active": store_state != "signed_out", "session_id": session_id},
                session_state="active" if store_state != "signed_out" else "revoked",
                user={"disabled": False}, user_state="active", user_disabled=store_state == "user_disabled",
                idle_expires_at=now + 600, hard_expires_at=now + 3600)

    monkeypatch.setattr(authority, "bundle_session_store_for",
                        lambda **_: None if store_state == "no_store" else Store())

    class Sessions:
        async def get_session_by_id(self, session_id):
            return SimpleNamespace(session_id=session_id, user_id="person-a", platform_session_id="bsn-page")

    page = rooms.DataBusRoomPage(session_id="page-session", user_id="person-a")
    if code is None:
        assert await rooms.require_current_page_session(gateway_session_manager=Sessions(), tenant=TENANT,
                                                        project=PROJECT, page=page) == now + 600
    else:
        with pytest.raises(rooms.DataBusRoomError) as refused:
            await rooms.require_current_page_session(gateway_session_manager=Sessions(), tenant=TENANT,
                                                     project=PROJECT, page=page)
        assert refused.value.code == code


# ---------- the Card's own join binds its socket (no guess between the Card's registrations) ----------

def _card_session_on(sid_registration: str, session_id: str = "card-session"):
    return {**_card_session(), "data_bus_registration_id": sid_registration, "user_session": {"session_id": session_id}}


async def _flush():
    for _ in range(3):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_one_card_with_two_live_sockets_the_joining_one_is_admitted_and_nothing_guesses(world):
    # The application opened with the Card's first registration; the Card joins from its second.
    world.live.registrations["card-sid-2"] = ("reg-2", "card-session-2", "card:access-a")
    grant, token = await _opened(world)
    stored = json.loads(await world.redis.get(rooms.room_key(TENANT, PROJECT, grant.room_id)))
    assert grant.card_epoch == 0 and stored["card_epoch"] == 0          # names the Card, bound to no socket
    card_ingress, page_ingress = world.ingress(), world.ingress()
    joined = await card_ingress.join(sid="card-sid-2", socket_session=_card_session_on("reg-2", "card-session-2"),
                                     data={"room_id": grant.room_id})
    assert joined["ok"] is True and joined["role"] == "card"
    bound = await world.registry.read(tenant=TENANT, project=PROJECT, room_id=grant.room_id)
    assert (bound.card.socket_id, bound.card.registration_id, bound.card_epoch) == ("card-sid-2", "reg-2", 1)
    assert (await page_ingress.join(sid="page-sid", socket_session=_page_session(),
                                    data={"room_id": grant.room_id, "token": token}))["ok"] is True
    assert await page_ingress.send(sid="page-sid", data={"room_id": grant.room_id, "n": 1,
                                                          "data": {"keys": "a"}}) == {"ok": True}
    await _flush()
    assert [sid for _event, _data, sid in card_ingress.handler.sio.emitted] == ["card-sid-2"]


@pytest.mark.asyncio
async def test_a_rejoin_from_a_new_socket_moves_the_binding_and_the_old_socket_can_no_longer_send(world):
    world.live.registrations["card-sid-2"] = ("reg-2", "card-session-2", "card:access-a")
    grant, token = await _opened(world)
    old_ingress, new_ingress, page_ingress = world.ingress(), world.ingress(), world.ingress()
    assert (await old_ingress.join(sid="card-sid", socket_session=_card_session(),
                                   data={"room_id": grant.room_id}))["ok"] is True
    assert (await page_ingress.join(sid="page-sid", socket_session=_page_session(),
                                    data={"room_id": grant.room_id, "token": token}))["ok"] is True
    assert await new_ingress.join(sid="card-sid-2", socket_session=_card_session_on("reg-2", "card-session-2"),
                                  data={"room_id": grant.room_id}) == {"ok": False, "error": "room_card_bound"}
    del world.live.registrations["card-sid"]
    # The disconnected registration can now be replaced without changing the page generation.
    assert (await new_ingress.join(sid="card-sid-2", socket_session=_card_session_on("reg-2", "card-session-2"),
                                   data={"room_id": grant.room_id}))["ok"] is True
    moved = await world.registry.read(tenant=TENANT, project=PROJECT, room_id=grant.room_id)
    assert (moved.card.socket_id, moved.card_epoch, moved.generation) == ("card-sid-2", 2, 1)
    assert await old_ingress.send(sid="card-sid", data={"room_id": grant.room_id, "n": 9, "data": {}}) == {
        "ok": False, "error": "room_member_moved"}
    assert old_ingress.member("card-sid", grant.room_id) is None
    assert await page_ingress.send(sid="page-sid", data={"room_id": grant.room_id, "n": 2,
                                                          "data": {"keys": "b"}}) == {"ok": True}
    assert await new_ingress.send(sid="card-sid-2", data={"room_id": grant.room_id, "n": 3,
                                                           "data": {"screen": "y"}}) == {"ok": True}
    await _flush()
    assert [(sid, data["n"]) for _e, data, sid in new_ingress.handler.sio.emitted] == [("card-sid-2", 2)]
    assert [data.get("n") for event, data, _sid in old_ingress.handler.sio.emitted
            if event == ingress_rooms.ROOM_MESSAGE_EVENT] == []
    assert [(sid, data["n"]) for _e, data, sid in page_ingress.handler.sio.emitted] == [("page-sid", 3)]
    # A previous ingress may have queued a frame for the page before the Card rebound.
    page_ingress.submit({"room_binding": {"tenant": TENANT, "project": PROJECT, "room_id": grant.room_id,
                                          "generation": 1, "to_role": "page", "target_sid": "page-sid",
                                          "card_epoch": 1}, "data": {"n": 98}})
    # A stale receiver and a stale envelope can agree with each other, but not with Redis.
    old_ingress.members.setdefault("card-sid", {})[grant.room_id] = ingress_rooms.RoomMember(
        tenant=TENANT, project=PROJECT, room_id=grant.room_id, generation=1, role="card",
        expires_at=moved.expires_at, checked_at=time.monotonic(), card_epoch=1)
    old_ingress.submit({"room_binding": {"tenant": TENANT, "project": PROJECT, "room_id": grant.room_id,
                                         "generation": 1, "to_role": "card", "target_sid": "card-sid",
                                         "card_epoch": 1}, "data": {"n": 99}})
    await _flush()
    assert all(data.get("n") != 98 for _e, data, _sid in page_ingress.handler.sio.emitted)
    assert all(data.get("n") != 99 for _e, data, _sid in old_ingress.handler.sio.emitted)


@pytest.mark.asyncio
async def test_the_page_takes_the_first_frame_of_a_new_binding_at_once_and_never_an_older_one_after(world, monkeypatch):
    world.live.registrations["card-sid-2"] = ("reg-2", "card-session-2", "card:access-a")
    grant, token = await _opened(world)
    old_ingress, new_ingress, page_ingress = world.ingress(), world.ingress(), world.ingress()
    assert (await old_ingress.join(sid="card-sid", socket_session=_card_session(),
                                   data={"room_id": grant.room_id}))["ok"] is True
    assert (await page_ingress.join(sid="page-sid", socket_session=_page_session(),
                                    data={"room_id": grant.room_id, "token": token}))["ok"] is True
    assert page_ingress.member("page-sid", grant.room_id).card_epoch == 1
    del world.live.registrations["card-sid"]
    assert (await new_ingress.join(sid="card-sid-2", socket_session=_card_session_on("reg-2", "card-session-2"),
                                   data={"room_id": grant.room_id}))["ok"] is True
    reads = []
    original_read = rooms.DataBusRoomRegistry.read

    async def counting_read(self, **kwargs):
        reads.append(kwargs["room_id"])
        return await original_read(self, **kwargs)

    monkeypatch.setattr(rooms.DataBusRoomRegistry, "read", counting_read)
    # The first screen after the reconnect: epoch 2, which the page has not seen yet, is shown at once.
    page_ingress.submit({"room_binding": {"tenant": TENANT, "project": PROJECT, "room_id": grant.room_id,
                                          "generation": 1, "to_role": "page", "target_sid": "page-sid",
                                          "card_epoch": 2}, "data": {"n": 1}})
    # A frame queued by the old binding, arriving later, is not.
    page_ingress.submit({"room_binding": {"tenant": TENANT, "project": PROJECT, "room_id": grant.room_id,
                                          "generation": 1, "to_role": "page", "target_sid": "page-sid",
                                          "card_epoch": 1}, "data": {"n": 2}})
    page_ingress.submit({"room_binding": {"tenant": TENANT, "project": PROJECT, "room_id": grant.room_id,
                                          "generation": 1, "to_role": "page", "target_sid": "page-sid",
                                          "card_epoch": 2}, "data": {"n": 3}})
    await _flush()
    assert [data["n"] for event, data, _sid in page_ingress.handler.sio.emitted
            if event == ingress_rooms.ROOM_MESSAGE_EVENT] == [1, 3]
    member = page_ingress.member("page-sid", grant.room_id)
    assert (member.card_epoch, member.generation) == (2, 1)
    # Page output inside the recheck bound reads no grant; Card input always does.
    assert reads == []
    new_ingress.submit({"room_binding": {"tenant": TENANT, "project": PROJECT, "room_id": grant.room_id,
                                         "generation": 1, "to_role": "card", "target_sid": "card-sid-2",
                                         "card_epoch": 2}, "data": {"n": 4}})
    await _flush()
    assert reads == [grant.room_id]
    assert [data["n"] for _e, data, _sid in new_ingress.handler.sio.emitted] == [4]


@pytest.mark.asyncio
async def test_another_cards_socket_or_credential_never_binds_the_room(world):
    world.live.registrations["other-sid"] = ("reg-9", "other-session", "card:access-b")
    grant, _token = await _opened(world)
    ingress = world.ingress()
    # a registration of another Card (its own principal) is not a registration of this grant's Card
    assert await ingress.join(sid="other-sid", socket_session=_card_session_on("reg-9", "other-session"),
                              data={"room_id": grant.room_id}) == {"ok": False, "error": "room_member_mismatch"}
    # a registration id this socket does not hold, or no Card credential at all
    assert await ingress.join(sid="card-sid", socket_session=_card_session_on("reg-forged"),
                              data={"room_id": grant.room_id}) == {"ok": False, "error": "room_member_mismatch"}
    no_card = {**_card_session(), "data_bus_scope": {"credential_kind": "platform_session"}}
    assert await ingress.join(sid="card-sid", socket_session=no_card,
                              data={"room_id": grant.room_id}) == {"ok": False, "error": "room_member_mismatch"}
    still = await world.registry.read(tenant=TENANT, project=PROJECT, room_id=grant.room_id)
    assert still.card_epoch == 0
    # a refused Card authority at join refuses the join and leaves the room for a later join
    world.live.refuse = "exact_card_authority_unavailable"
    assert await ingress.join(sid="card-sid", socket_session=_card_session(), data={"room_id": grant.room_id}) == {
        "ok": False, "error": "room_card_exact_card_authority_unavailable"}
    world.live.refuse = None
    assert (await ingress.join(sid="card-sid", socket_session=_card_session(),
                               data={"room_id": grant.room_id}))["ok"] is True


@pytest.mark.asyncio
async def test_two_joins_racing_bind_once_and_the_loser_may_join_again(world):
    world.live.registrations["card-sid-2"] = ("reg-2", "card-session-2", "card:access-a")
    grant, _token = await _opened(world)
    first, second = world.ingress(), world.ingress()

    async def other_ingress_binds_first():
        assert (await first.join(sid="card-sid", socket_session=_card_session(),
                                 data={"room_id": grant.room_id}))["ok"] is True

    world.redis.before_swap = other_ingress_binds_first
    assert await second.join(sid="card-sid-2", socket_session=_card_session_on("reg-2", "card-session-2"),
                             data={"room_id": grant.room_id}) == {"ok": False, "error": "room_card_rebind_conflict"}
    bound = await world.registry.read(tenant=TENANT, project=PROJECT, room_id=grant.room_id)
    assert (bound.card.socket_id, bound.card_epoch) == ("card-sid", 1)
    del world.live.registrations["card-sid"]
    assert (await second.join(sid="card-sid-2", socket_session=_card_session_on("reg-2", "card-session-2"),
                              data={"room_id": grant.room_id}))["ok"] is True
    assert (await world.registry.read(tenant=TENANT, project=PROJECT, room_id=grant.room_id)).card_epoch == 2


@pytest.mark.asyncio
async def test_a_card_reconnect_keeps_the_room_and_the_page_is_told_the_peer_is_absent(world):
    grant, token = await _opened(world)
    card_ingress, page_ingress = world.ingress(recheck_seconds=0), world.ingress(recheck_seconds=0)
    assert (await card_ingress.join(sid="card-sid", socket_session=_card_session(),
                                    data={"room_id": grant.room_id}))["ok"] is True
    assert (await page_ingress.join(sid="page-sid", socket_session=_page_session(),
                                    data={"room_id": grant.room_id, "token": token}))["ok"] is True
    # the Card's socket drops; its registration is gone
    del world.live.registrations["card-sid"]
    world.live.exact_registered = lambda route: _registered(world.live, route)
    assert await page_ingress.send(sid="page-sid", data={"room_id": grant.room_id, "data": {}}) == {
        "ok": False, "error": "room_peer_absent"}
    assert await card_ingress.send(sid="card-sid", data={"room_id": grant.room_id, "data": {}}) == {
        "ok": False, "error": "room_card_exact_registration_mismatch"}
    assert await world.registry.read(tenant=TENANT, project=PROJECT, room_id=grant.room_id) is not None
    assert page_ingress.member("page-sid", grant.room_id) is not None
    # it reconnects with a new socket and registration, joins, and the room works again
    world.live.registrations["card-sid-3"] = ("reg-3", "card-session", "card:access-a")
    assert (await card_ingress.join(sid="card-sid-3", socket_session=_card_session_on("reg-3"),
                                    data={"room_id": grant.room_id}))["ok"] is True
    assert await page_ingress.send(sid="page-sid", data={"room_id": grant.room_id, "n": 1,
                                                          "data": {"keys": "c"}}) == {"ok": True}
    await _flush()
    assert [sid for _e, _d, sid in card_ingress.handler.sio.emitted if _e == ingress_rooms.ROOM_MESSAGE_EVENT] == [
        "card-sid-3"]


async def _registered(live, route):
    try:
        live._current(route)
    except DataBusExactRouteError:
        return False
    return True


@pytest.mark.asyncio
async def test_before_the_card_joins_a_close_targets_no_card_socket_and_the_page_waits(world):
    grant, token = await _opened(world)
    page_ingress = world.ingress()
    assert (await page_ingress.join(sid="page-sid", socket_session=_page_session(),
                                    data={"room_id": grant.room_id, "token": token}))["ok"] is True
    assert await page_ingress.send(sid="page-sid", data={"room_id": grant.room_id, "data": {}}) == {
        "ok": False, "error": "room_peer_absent"}

    sent = []

    class Recording:
        async def publish_guarded(self, *, session_id, tenant, project, message):
            sent.append(message["room_binding"]["to_role"])
            return 1

    await world.registry.close(tenant=TENANT, project=PROJECT, room_id=grant.room_id, relay=Recording())
    assert sent == ["page"]


@pytest.mark.asyncio
async def test_open_for_principal_names_the_card_without_choosing_a_socket(world):
    world.live.registrations["card-sid-2"] = ("reg-2", "card-session-2", "card:access-a")
    opened = await world.registry.open_for_principal(tenant=TENANT, project=PROJECT, bundle_id=BUNDLE,
                                                     principal="card:access-a", page=PAGE)
    assert opened.grant.card.principal == "card:access-a" and opened.grant.card_epoch == 0
    with pytest.raises(rooms.DataBusRoomError) as refused:
        await world.registry.open_for_principal(tenant=TENANT, project=PROJECT, bundle_id=BUNDLE,
                                                principal="card:access-z", page=PAGE)
    assert refused.value.code == "room_card_absent"


@pytest.mark.asyncio
async def test_room_renewal_does_not_replace_a_concurrent_card_binding(world, monkeypatch):
    grant, _ = await _opened(world)
    route = grant.card
    saved_write = world.registry._write

    async def write_after_join(renewed, *, create):
        assert not create
        bound = await world.registry.bind_card(grant=grant, route=route)
        assert bound.card_epoch == 1
        await saved_write(renewed, create=create)

    monkeypatch.setattr(world.registry, "_write", write_after_join)
    await world.registry.renew(tenant=TENANT, project=PROJECT, room_id=grant.room_id,
                               generation=grant.generation)
    current = await world.registry.read(tenant=TENANT, project=PROJECT, room_id=grant.room_id)
    assert current.card_epoch == 1
    assert current.card.same_binding(route)
    assert current.generation == grant.generation


@pytest.mark.asyncio
async def test_owner_browsers_share_one_room_and_initialize_independently(world, monkeypatch):
    opened = await world.registry.open_for_principal(
        tenant=TENANT, project=PROJECT, bundle_id=BUNDLE, principal="card:access-a",
        page=PAGE, owner_clients=True,
    )
    grant = opened.grant
    card, first, second = world.ingress(), world.ingress(), world.ingress()

    async def join(ingress, member_id, session_id):
        page = rooms.DataBusRoomPage(session_id=session_id, user_id=PAGE.user_id)
        token = member_id * 32
        await world.registry.add_owner_client(grant=grant, page=page, member_id=member_id, token=token)
        await world.registry.add_owner_client(grant=grant, page=page, member_id=member_id, token=token)
        result = await ingress.join(
            sid=member_id, socket_session=_page_session(session_id=session_id),
            data={"room_id": grant.room_id, "member_id": member_id, "token": token},
        )
        assert result["ok"]
        return result["member_generation"]

    assert (await card.join(sid="card-sid", socket_session=_card_session(),
                            data={"room_id": grant.room_id}))["ok"]
    first_generation = await join(first, "one", "session-one")
    second_generation = await join(second, "two", "session-two")
    assert await first.send(sid="one", data={"room_id": grant.room_id, "data": "key"}) == {
        "ok": False, "error": "room_snapshot_required",
    }

    for browser, member_id, generation in (
        (first, "one", first_generation), (second, "two", second_generation),
    ):
        assert (await browser.send(sid=member_id, data={
            "room_id": grant.room_id, "owner_client_control": "snapshot_request",
        }))["ok"]
        await _flush()
        assert card.handler.sio.emitted[-1][1]["member_generation"] == generation
        assert (await card.send(sid="card-sid", data={
            "room_id": grant.room_id, "snapshot_member": member_id,
            "snapshot_generation": generation, "n": 10, "data": "snapshot",
        }))["ok"]
        await _flush()
        assert browser.handler.sio.emitted[-1][1]["snapshot"] is True
        if member_id == "two":
            # The next piece can queue while the browser is applying the snapshot.
            assert (await card.send(sid="card-sid", data={
                "room_id": grant.room_id, "n": 11, "data": "after snapshot",
            }))["ok"]
            await _flush()
            assert [event[1]["n"] for event in browser.handler.sio.emitted[-2:]] == [10, 11]
            assert await browser.send(sid=member_id, data={"room_id": grant.room_id, "data": "key"}) == {
                "ok": False, "error": "room_snapshot_required",
            }
        assert await browser.send(sid=member_id, data={
            "room_id": grant.room_id, "owner_client_control": "ready", "n": 9,
        }) == {"ok": False, "error": "room_snapshot_required"}
        assert (await browser.send(sid=member_id, data={
            "room_id": grant.room_id, "owner_client_control": "ready", "n": 10,
        }))["ok"]
        assert (await browser.send(sid=member_id, data={"room_id": grant.room_id, "data": "key"}))["ok"]

    await _flush()  # Drain the authoritative Card delivery of the last key before counting screen reads.
    reads = []
    read_owner_room = rooms.DataBusRoomRegistry.read_owner_room

    async def counting_read(self, **kwargs):
        reads.append(kwargs["room_id"])
        return await read_owner_room(self, **kwargs)

    monkeypatch.setattr(rooms.DataBusRoomRegistry, "read_owner_room", counting_read)
    assert (await card.send(sid="card-sid", data={"room_id": grant.room_id, "n": 12, "data": "screen"}))["ok"]
    await _flush()
    assert [first.handler.sio.emitted[-1][1]["n"], second.handler.sio.emitted[-1][1]["n"]] == [12, 12]
    assert reads == [grant.room_id]  # One audience read at send; neither browser reads on this frame.
    assert (await first.send(sid="one", data={"room_id": grant.room_id, "owner_client_control": "leave"}))["ok"]
    assert (await card.send(sid="card-sid", data={"room_id": grant.room_id, "n": 13, "data": "screen"}))["ok"]
    await _flush()
    assert second.handler.sio.emitted[-1][1]["n"] == 13
    assert (await second.send(sid="two", data={"room_id": grant.room_id, "owner_client_control": "leave"}))["ok"]
    assert await world.registry.read(tenant=TENANT, project=PROJECT, room_id=grant.room_id) is None


async def _room_with_independent_browser(world):
    signed_out = set()

    async def get_session_by_id(session_id):
        if session_id in signed_out:
            return None
        return SimpleNamespace(session_id=session_id, user_id=PAGE.user_id, platform_session_id=None)

    world.sessions.get_session_by_id = get_session_by_id
    opened = await world.registry.open_for_principal(
        tenant=TENANT, project=PROJECT, bundle_id=BUNDLE, principal="card:access-a",
        page=PAGE, owner_clients=True,
    )
    grant = opened.grant
    card = world.ingress(recheck_seconds=0)
    browser = world.ingress(recheck_seconds=0)
    assert (await card.join(sid="card-sid", socket_session=_card_session(),
                            data={"room_id": grant.room_id}))["ok"]
    page = rooms.DataBusRoomPage(session_id="session-two", user_id=PAGE.user_id)
    await world.registry.add_owner_client(grant=grant, page=page, member_id="two", token="t" * 32)
    assert (await browser.join(sid="two", socket_session=_page_session(session_id=page.session_id),
                               data={"room_id": grant.room_id, "member_id": "two", "token": "t" * 32}))["ok"]
    return grant, browser, signed_out


@pytest.mark.asyncio
async def test_opener_signout_does_not_invalidate_another_browser(world):
    grant, browser, signed_out = await _room_with_independent_browser(world)
    signed_out.add(PAGE.session_id)
    assert await browser.send(sid="two", data={
        "room_id": grant.room_id, "owner_client_control": "snapshot_request",
    }) == {"ok": True}


@pytest.mark.asyncio
async def test_owner_browser_signout_is_refused_at_its_authority_recheck(world):
    grant, browser, signed_out = await _room_with_independent_browser(world)
    signed_out.add("session-two")
    assert await browser.send(sid="two", data={
        "room_id": grant.room_id, "owner_client_control": "snapshot_request",
    }) == {"ok": False, "error": "room_page_session_inactive"}
    assert browser.member("two", grant.room_id) is None


@pytest.mark.asyncio
async def test_removed_browser_stops_receiving_at_recheck_even_if_notice_is_lost(world):
    grant, browser, _ = await _room_with_independent_browser(world)
    member = browser.member("two", grant.room_id)
    member.owner_snapshot = 10
    browser.recheck_seconds = 5
    await world.registry.remove_owner_client(
        grant=grant, member_id="two", generation=member.owner_client_generation,
    )
    queued = {
        "room_binding": {"tenant": TENANT, "project": PROJECT, "room_id": grant.room_id,
                         "generation": grant.generation, "to_role": "page", "target_sid": "two",
                         "card_epoch": member.card_epoch, "owner_client_id": "two",
                         "owner_client_generation": member.owner_client_generation},
        "data": {"n": 11},
    }
    await browser._deliver("two", queued)
    assert browser.handler.sio.emitted[-1][0] == ingress_rooms.ROOM_MESSAGE_EVENT
    member.owner_client_checked_at -= browser.recheck_seconds
    await browser._deliver("two", queued)
    assert browser.handler.sio.emitted[-1][0] == ingress_rooms.ROOM_CLOSED_EVENT
    assert browser.member("two", grant.room_id) is None


@pytest.mark.asyncio
async def test_browser_rejoin_closes_its_prior_socket(world):
    grant, old_browser, _ = await _room_with_independent_browser(world)
    old_generation = old_browser.member("two", grant.room_id).owner_client_generation
    browser = world.ingress()
    joined = await browser.join(
        sid="replacement", socket_session=_page_session(session_id="session-two"),
        data={"room_id": grant.room_id, "member_id": "two", "token": "t" * 32},
    )
    assert joined["ok"]
    assert joined["member_generation"] != old_generation
    await _flush()
    assert old_browser.member("two", grant.room_id) is None
    assert old_browser.handler.sio.emitted[-1][1]["code"] == "room_member_removed"
    with pytest.raises(rooms.DataBusRoomError, match="room_member_moved"):
        await world.registry.remove_owner_client(grant=grant, member_id="two", generation=old_generation)
    assert browser.member("replacement", grant.room_id) is not None


@pytest.mark.asyncio
async def test_recredential_retry_and_delayed_close_preserve_the_new_browser_generation(world, monkeypatch):
    grant, browser, _ = await _room_with_independent_browser(world)
    old = browser.member("two", grant.room_id)
    notices = []

    async def hold_notice(**kwargs):
        notices.append(kwargs["message"])
        return 1

    monkeypatch.setattr(world.relay, "publish_guarded", hold_notice)
    page = rooms.DataBusRoomPage(session_id="replacement-session", user_id=PAGE.user_id)
    kwargs = dict(grant=grant, page=page, member_id="two", token="r" * 32, relay=world.relay,
                  expected_generation=old.owner_client_generation)
    credential = await world.registry.add_owner_client(**kwargs)
    assert credential == await world.registry.add_owner_client(**kwargs)
    with pytest.raises(rooms.DataBusRoomError, match="room_member_moved"):
        await world.registry.add_owner_client(
            grant=grant, page=rooms.DataBusRoomPage(session_id="session-two", user_id=PAGE.user_id),
            member_id="two", token="t" * 32, relay=world.relay,
        )
    assert credential == await world.registry.add_owner_client(**kwargs)
    assert len(notices) == 1
    assert notices[0]["room_binding"]["owner_client_generation"] == old.owner_client_generation
    joined = await browser.join(
        sid="two", socket_session=_page_session(session_id=page.session_id),
        data={"room_id": grant.room_id, "member_id": "two", "token": "r" * 32},
    )
    assert joined["ok"]
    assert joined["member_generation"] != old.owner_client_generation
    await browser._deliver("two", notices[0])
    assert browser.member("two", grant.room_id).owner_client_generation == joined["member_generation"]


@pytest.mark.asyncio
async def test_owner_browser_capacity_preserves_current_members_and_reclaims_expiry(world):
    grant, _, _ = await _room_with_independent_browser(world)
    for index in range(rooms.MAX_OWNER_CLIENTS - 1):
        await world.registry.add_owner_client(
            grant=grant, page=PAGE, member_id=f"client-{index}", token=str(index).zfill(32),
        )
    before = (await world.registry.read_owner_clients(grant))["members"]
    assert len(before) == rooms.MAX_OWNER_CLIENTS
    with pytest.raises(rooms.DataBusRoomError, match="room_client_limit"):
        await world.registry.add_owner_client(grant=grant, page=PAGE, member_id="new", token="n" * 32)
    assert (await world.registry.read_owner_clients(grant))["members"] == before
    await world.registry.update_owner_client(
        grant, member_id="two", generation=before["two"]["generation"], expires_at=int(time.time()) - 1,
    )
    await world.registry.add_owner_client(grant=grant, page=PAGE, member_id="new", token="n" * 32)
    after = (await world.registry.read_owner_clients(grant))["members"]
    assert set(after) == (set(before) - {"two"}) | {"new"}


@pytest.mark.asyncio
async def test_new_leader_recredentials_the_same_page_session(world):
    grant, old_browser, _ = await _room_with_independent_browser(world)
    old = old_browser.member("two", grant.room_id)
    page = rooms.DataBusRoomPage(session_id="session-two", user_id=PAGE.user_id)
    args = dict(grant=grant, page=page, member_id="two", token="l" * 32, relay=world.relay,
                expected_generation=old.owner_client_generation)
    credential = await world.registry.add_owner_client(**args)
    assert credential == await world.registry.add_owner_client(**args)
    assert credential["member_generation"] != old.owner_client_generation
    await _flush()
    assert old_browser.handler.sio.emitted[-1][1]["code"] == "room_member_removed"
    leader = world.ingress()
    join = dict(room_id=grant.room_id, member_id="two")
    assert await leader.join(sid="leader", socket_session=_page_session(session_id=page.session_id),
                             data={**join, "token": "t" * 32}) == {"ok": False, "error": "room_token_invalid"}
    assert (await leader.join(sid="leader", socket_session=_page_session(session_id=page.session_id),
                              data={**join, "token": "l" * 32}))["ok"]


@pytest.mark.asyncio
async def test_remote_removal_notifies_the_browser_and_ends_delivery(world):
    grant, browser, _ = await _room_with_independent_browser(world)
    member = browser.member("two", grant.room_id)
    assert await world.registry.remove_owner_client(
        grant=grant, member_id="two", generation=member.owner_client_generation, relay=world.relay,
    )
    await _flush()
    assert browser.handler.sio.emitted[-1][1]["code"] == "room_member_removed"
    assert browser.member("two", grant.room_id) is None
