"""A delegated Card renews its credential on the live socket, and an open terminal loses nothing.

Origin (13 Dec 2026): the relay renewed a Card's credential by dropping its
Data Bus socket and reconnecting with the new one, so an open terminal went
away for about 10 s once an hour and the keys typed meanwhile were refused
(12:46Z: 21.5 s, keys lost). ``data_bus.credential.renew`` renews on the live
socket instead.

These run on the disposable Redis of the rooms suite
(``test_data_bus_rooms_redis.py``: ``W812_LEASE_TEST_REDIS_PORT``, database
15, skipped without it), with two real ingress replicas and real Socket.IO
clients. Only the bearer's admission (Connection Hub) and the credential
session store are doubles; the registration, its Lua scripts, the room grant
and its binding are the real ones.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

import kdcube_ai_app.apps.chat.ingress.socketio.credential_renewal as renewal
import kdcube_ai_app.auth.session_authority_runtime as session_runtime
from kdcube_ai_app.apps.chat.ingress.socketio.delegated_data_bus_auth import DelegatedDataBusAdmission
from kdcube_ai_app.apps.chat.ingress.socketio.tests import test_data_bus_rooms_redis as rooms_suite
from kdcube_ai_app.apps.chat.ingress.socketio.tests.test_data_bus_rooms_redis import (
    BUNDLE, CARD, PROJECT, ROOMS_ON, World, _paced, _until,
)
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.live_sessions import DataBusLiveSessionRegistry
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.live_session_lease import renew_credential_lease
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.rooms import DataBusRoomError, DataBusRoomPage, card_socket_key
from kdcube_ai_app.apps.chat.sdk.runtime.tests.data_bus.two_lanes_support import (  # noqa: F401
    descriptor,
    redis_db,
)
from kdcube_ai_app.auth.bundle.session_store import BundleSessionValidationState
from kdcube_ai_app.auth.sessions import UserSession, UserType

RENEW = "data_bus.credential.renew"
NEW_SESSION = "bsn-relay-2"


@pytest.fixture
def credentials(monkeypatch):
    """Connection Hub and the credential-session store, as doubles: which bearers and sessions are live."""
    control = SimpleNamespace(active={CARD["credential_session_id"], NEW_SESSION}, card=True, admitted=[])
    now = int(time.time())

    async def read(session_id):
        if session_id not in control.active:
            return None
        return BundleSessionValidationState(
            session={"session_id": session_id, "sub": CARD["delegate_identity"], "version": 1, "active": True},
            session_state="active", idle_expires_at=now + 7200, hard_expires_at=now + 7200,
            user={"sub": CARD["delegate_identity"], "disabled": False}, user_state="active",
            user_disabled=False, version=1)

    async def live(self, **kwargs):
        return control.card

    async def admit(*, tenant, project, bundle_id, resource, bearer_token, **_):
        """Bearer ``fresh`` is the same Card with a new credential session; ``fresh:<field>=<value>`` differs."""
        control.admitted.append(bearer_token)
        if resource != CARD["resource"]:
            raise ValueError("delegated_resource does not belong to tenant/project/bundle_id")
        if bearer_token == "revoked":
            raise PermissionError("delegated Card bearer was not accepted for this resource")
        if bearer_token == "expired":
            raise PermissionError("delegated credential is expired")
        scope = {**CARD, "tenant": tenant, "project": project, "bundle_id": bundle_id,
                 "credential_session_id": NEW_SESSION, "expires_at": int(time.time()) + 7200}
        principal, session_id = "card:relay-a", "card-session"
        if ":" in bearer_token:
            name, value = bearer_token.split(":", 1)[1].split("=", 1)
            if name == "principal":
                principal = value
            elif name == "session_id":
                session_id = value
            else:
                scope[name] = value
        session = UserSession(
            session_id=session_id, user_type=UserType.REGISTERED, fingerprint="fp", user_id=principal,
            username=None, email=None, roles=[], permissions=[], timezone="UTC", rate_limit_subject=principal)
        return DelegatedDataBusAdmission(session=session, scope=scope)

    monkeypatch.setattr(session_runtime, "bundle_session_store_for",
                        lambda **kwargs: SimpleNamespace(get_validation_state=read))
    monkeypatch.setattr(DataBusLiveSessionRegistry, "_card_authority", live)
    monkeypatch.setattr(renewal, "admit_delegated_data_bus_bearer", admit)
    return control


class LeasedReplica(rooms_suite.Replica):
    """The rooms suite's replica, plus the Card socket's lease task, as ``_handle_connect`` starts it."""

    async def _connect(self, sid, environ, auth):
        accepted = await super()._connect(sid, environ, auth)
        live = self.registrations.get(sid)
        if live is not None:
            await self.handler._live_leases.start(
                registry=DataBusLiveSessionRegistry(self.redis, lease_seconds=self.handler._live_leases.lease_seconds),
                session=live, tenant=self.tenant, project=PROJECT, bundle_id=BUNDLE)
        return accepted


class RenewalWorld(World):
    async def replica(self):
        made = await LeasedReplica(redis=self.redis, tenant=self.tenant).start()
        self.replicas.append(made)
        return made


@pytest.fixture
async def world(redis_db, descriptor, credentials):
    descriptor(ROOMS_ON, component="ingress")
    redis, tags = redis_db
    made = RenewalWorld(redis, tags)
    try:
        yield made
    finally:
        await made.close()


OPENED_BY = pytest.mark.parametrize("opened_by", ["principal", "route"])
"""Both ways a room is opened: ``open_for_principal`` declares the Card at epoch 0 and the
Card's join binds it at epoch 1; ``open(card=route)`` declares the exact route at epoch 1 and
the join writes no binding, so a renewal is the first binding, at the declaration's epoch.
Reported on #583 by the peer-ready patch's author (13 Dec 2026): only the first was tested."""


async def _open_by_route(world, card):
    registered = await _record(world, card.sid)
    route = await world.registry.live.exact_route(
        tenant=world.tenant, project=PROJECT, bundle_id=BUNDLE, principal="card:relay-a",
        session_id="card-session", socket_id=card.sid, registration_id=registered["registration_id"])
    return await world.registry.open(card=route, page=DataBusRoomPage(session_id="page-session", user_id="person-a"))


async def _joined(world, opened_by="principal"):
    page_replica, card_replica = await world.replica(), await world.replica()
    page = await world.client("page", "page-session", page_replica)
    card = await world.client("card", "card-session", card_replica)
    opened = await (world.open() if opened_by == "principal" else _open_by_route(world, card))
    assert (await card.join(opened.grant.room_id))["ok"] is True
    assert (await page.join(opened.grant.room_id, opened.page_token))["ok"] is True
    return opened, page, card


async def _record(world, sid):
    raw = await world.redis.get(f"kdcube:data-bus-live:socket:{sid}")
    return json.loads(raw)


async def _binding(world, room_id):
    raw = await world.redis.get(card_socket_key(world.tenant, PROJECT, room_id))
    return json.loads(raw)


async def _card_epoch(world, room_id):
    """The epoch the room holds its Card at: the binding's, else the declaration's (an ``open()`` room)."""
    return (await world.registry.read(tenant=world.tenant, project=PROJECT, room_id=room_id)).card_epoch


async def _renew(card, bearer="fresh", resource=None):
    return await card.sio.call(RENEW, {"delegated_bearer_token": bearer,
                                       "delegated_resource": resource or CARD["resource"]}, timeout=10)


@pytest.mark.asyncio
@OPENED_BY
async def test_case1_renewal_on_the_live_socket_keeps_the_room_and_every_key(world, opened_by):
    """Keys typed while the Card renews all arrive, in order, once; the socket, its room and epoch stay."""
    opened, page, card = await _joined(world, opened_by)
    room_id = opened.grant.room_id
    sid, before = card.sid, await _record(world, card.sid)
    epoch_before = await _card_epoch(world, room_id)

    typing = asyncio.create_task(_paced(page, room_id, 300, "keys"))
    await _until(lambda: len(card.messages) >= 100, 10)
    started = time.monotonic()
    ack = await _renew(card)
    renewal_seconds = time.monotonic() - started
    await typing
    assert await _until(lambda: len(card.messages) >= 300, 10)

    assert ack["ok"] is True, ack
    assert ack["expires_at"] > before["expires_at"]
    assert [m["n"] for m in card.messages] == list(range(300)), "no key lost, none twice, in order"
    assert card.sio.connected and card.sid == sid and not card.closed and not page.closed
    after = await _record(world, sid)
    assert after["registration_id"] == before["registration_id"]
    assert after["authorization"]["credential_session_id"] == NEW_SESSION
    assert after["expires_at"] == ack["expires_at"]
    binding = await _binding(world, room_id)
    assert binding["epoch"] == epoch_before, "the same join holds the room: in-flight keys stay deliverable"
    assert binding["card"]["credential_session_id"] == NEW_SESSION
    assert await card.send(room_id, {"screen": "after"}, 0) == {"ok": True}
    assert await _until(lambda: page.messages, 5)
    assert renewal_seconds < 0.4, f"the switch costs no input gap above 400 ms (took {renewal_seconds:.3f} s)"


@pytest.mark.asyncio
@OPENED_BY
async def test_case1_after_the_old_session_is_retired_the_room_still_holds(world, credentials, opened_by):
    opened, page, card = await _joined(world, opened_by)
    room_id = opened.grant.room_id
    assert (await _renew(card))["ok"] is True
    credentials.active.discard(CARD["credential_session_id"])   # the Hub retires the old credential session
    for replica in world.replicas:
        for members in getattr(getattr(replica.handler, "_rooms", None), "members", {}).values():
            for member in members.values():
                member.checked_at = 0.0                           # force the authority re-check now
    assert await page.send(room_id, {"keys": "x"}, 0) == {"ok": True}
    assert await card.send(room_id, {"screen": "y"}, 0) == {"ok": True}
    assert await _until(lambda: card.messages and page.messages, 5)
    assert not card.closed and not page.closed


@pytest.mark.asyncio
async def test_case3_an_open_room_refuses_a_binding_for_another_registration_at_its_own_epoch(world):
    """The equal-epoch binding an ``open()`` room accepts is only its declared registration, renewed."""
    opened, page, card = await _joined(world, "route")
    grant, room_id = opened.grant, opened.grant.room_id
    other = replace(grant.card, registration_id="another-registration")
    await world.redis.set(card_socket_key(world.tenant, PROJECT, room_id),
                          json.dumps({"card": other.to_dict(), "epoch": grant.card_epoch}))
    with pytest.raises(DataBusRoomError, match="room_grant_invalid"):
        await world.registry.read(tenant=world.tenant, project=PROJECT, room_id=room_id)


@pytest.mark.asyncio
async def test_owner_room_renewal_preserves_peer_readiness_and_the_applied_snapshot(world, credentials):
    page_replica, card_replica = await world.replica(), await world.replica()
    page = await world.client("page", "page-session", page_replica)
    card = await world.client("card", "card-session", card_replica)
    owner = DataBusRoomPage(session_id="page-session", user_id="person-a")
    grant = (await world.registry.open_for_principal(
        tenant=world.tenant, project=PROJECT, bundle_id=BUNDLE, principal="card:relay-a",
        page=owner, owner_clients=True,
    )).grant
    room_id = grant.room_id
    token = "browser" * 10
    await world.registry.add_owner_client(grant=grant, page=owner, member_id="one", token=token)
    joined = await page.sio.call("data_bus.room.join", {"room_id": room_id, "member_id": "one", "token": token})
    assert joined["ok"]
    assert (await card.join(room_id))["ok"]
    assert (await card.send(room_id, {"screen": "initial"}, 1))["ok"]
    assert await _until(lambda: len(page.ready_peers) == 1, 5)
    initial = await _binding(world, room_id)
    assert initial["ready"] is True
    generation = joined["member_generation"]
    binding = {"room_id": room_id, "card_epoch": initial["epoch"], "member_generation": generation}
    assert (await card.sio.call("data_bus.room.send", {
        "room_id": room_id, "n": 2, "data": {"screen": "baseline"},
        "snapshot_member": "one", "snapshot_generation": generation,
    }))["ok"]
    assert await _until(lambda: page.messages, 5)
    assert (await page.sio.call("data_bus.room.send", {
        **binding, "n": 2, "owner_client_control": "ready",
    }))["ok"]
    assert (await page.send(room_id, {"keys": "before"}, 1))["ok"]

    sid = card.sid
    assert (await _renew(card))["ok"]
    credentials.active.discard(CARD["credential_session_id"])
    renewed = await _binding(world, room_id)
    assert renewed["ready"] is True
    assert renewed["epoch"] == initial["epoch"]
    assert renewed["card"]["credential_session_id"] == NEW_SESSION
    assert card.sid == sid
    assert (await page.send(room_id, {"keys": "after"}, 2))["ok"]
    assert await _until(lambda: len(card.messages) == 2, 5)
    assert [message["n"] for message in card.messages] == [1, 2]
    assert (await card.send(room_id, {"screen": "after"}, 3))["ok"]
    assert await _until(lambda: len(page.messages) == 2, 5)
    assert len(page.ready_peers) == 1

    late = await world.client("page", "page-late", page_replica)
    await world.registry.add_owner_client(
        grant=grant, page=DataBusRoomPage(session_id="page-late", user_id="person-a"),
        member_id="late", token=token,
    )
    late_join = await late.sio.call("data_bus.room.join", {
        "room_id": room_id, "member_id": "late", "token": token,
    })
    assert late_join["card_ready_epoch"] == initial["epoch"]


@pytest.mark.asyncio
@pytest.mark.parametrize("bearer, resource, code", [
    ("fresh:tenant=t-other", None, "renew_scope_mismatch"),
    ("fresh:project=p-other", None, "renew_scope_mismatch"),
    ("fresh:bundle_id=other@1-0", None, "renew_scope_mismatch"),
    ("fresh:access_id=relay-b", None, "renew_scope_mismatch"),
    ("fresh:delegate_identity=integration:relay-b", None, "renew_scope_mismatch"),
    ("fresh:principal=card:relay-b", None, "renew_scope_mismatch"),
    ("fresh", "https://example.test/other", "renew_scope_mismatch"),
    ("fresh:session_id=card-session-2", None, "renew_session_changed"),
    ("revoked", None, "renew_credential_refused"),
    ("expired", None, "renew_credential_expired"),
])
async def test_case2_a_credential_for_another_binding_is_refused_and_the_old_one_stays(world, bearer, resource, code):
    opened, page, card = await _joined(world)
    room_id = opened.grant.room_id
    before = await _record(world, card.sid)
    binding_before = await _binding(world, room_id)

    assert await _renew(card, bearer, resource) == {"ok": False, "code": code}

    assert await _record(world, card.sid) == {**before, "lease_expires_at": (await _record(world, card.sid))[
        "lease_expires_at"]}, "the registration is unchanged but for its liveness lease"
    assert await _binding(world, room_id) == binding_before
    assert await page.send(room_id, {"keys": "still"}, 0) == {"ok": True}, "the old authority stays in force"
    assert await _until(lambda: card.messages, 5) and card.sio.connected


@pytest.mark.asyncio
@OPENED_BY
async def test_case2_a_credential_expiring_earlier_is_refused_and_the_room_holds(world, opened_by):
    """A renewal never shortens the credential in force (reported on #583 by the peer-ready patch's author).

    The renewed route has to stay the same registration (``same_registration``: expiry the same or
    later), which a room opened by exact route checks on every read; a shorter credential was
    committed, and the page's next send closed the room.
    """
    opened, page, card = await _joined(world, opened_by)
    room_id = opened.grant.room_id
    before = await _record(world, card.sid)
    assert (await page.send(room_id, {"keys": "before"}, 0))["ok"]
    earlier = int(time.time()) + 600
    assert earlier < before["expires_at"]

    assert await _renew(card, f"fresh:expires_at={earlier}") == {"ok": False, "code": "renew_credential_earlier"}

    after = await _record(world, card.sid)
    assert (after["expires_at"], after["authorization"]) == (before["expires_at"], before["authorization"])
    assert await page.send(room_id, {"keys": "after"}, 1) == {"ok": True}, "the old authority stays in force"
    assert not page.closed and not card.closed


@pytest.mark.asyncio
async def test_case2_the_lease_script_refuses_an_earlier_expiry_against_the_live_record(world):
    """The same rule, atomically in the lease script: a check that raced the handler's still cannot shorten it."""
    _, _, card = await _joined(world)
    key = f"kdcube:data-bus-live:socket:{card.sid}"
    before = await _record(world, card.sid)
    reason = await renew_credential_lease(
        world.redis, socket_key=key, index_key=before["lease_index_key"], member=before["lease_member"],
        registration_id=before["registration_id"], now=int(time.time()), expires_at=before["expires_at"] - 60,
        authorization=before["authorization"], lease_seconds=60, index_ttl=60)
    assert reason == "expiry_earlier"
    assert (await _record(world, card.sid))["expires_at"] == before["expires_at"]


@pytest.mark.asyncio
async def test_case2_another_registration_on_the_socket_is_refused(world):
    opened, page, card = await _joined(world)
    handler = card.replica.handler
    meta = await handler.sio.get_session(card.sid)
    meta["data_bus_registration_id"] = "reg-of-another-connection"
    await handler.sio.save_session(card.sid, meta)
    assert await _renew(card) == {"ok": False, "code": "renew_registration_mismatch"}


@pytest.mark.asyncio
async def test_case2_a_page_socket_cannot_renew(world):
    opened, page, card = await _joined(world)
    assert await _renew(page) == {"ok": False, "code": "renew_not_supported"}


@pytest.mark.asyncio
async def test_case3_a_genuine_rejoin_fences_the_old_join(world):
    """A link loss is a new socket: the page sees the gap, and nothing addressed to the old join reaches the new."""
    opened, page, card = await _joined(world)
    room_id = opened.grant.room_id
    epoch = (await _binding(world, room_id))["epoch"]
    old_sid = card.sid
    await card.sio.disconnect()
    assert await _until(lambda: not card.sio.connected, 5)
    for _ in range(250):                                   # the server ends the old registration
        if await world.redis.get(f"kdcube:data-bus-live:socket:{old_sid}") is None:
            break
        await asyncio.sleep(0.02)
    absent = await page.send(room_id, {"keys": "lost"}, 1)
    assert absent == {"ok": False, "error": "room_peer_absent"}, "the uncertainty is visible to the page"

    card2 = await world.client("card", "card-session", card.replica)
    assert (await card2.join(room_id))["ok"] is True
    assert (await _binding(world, room_id))["epoch"] == epoch + 1
    # A late message addressed to the old join (its epoch) is fenced from the new socket.
    stale = {"room_binding": {"tenant": world.tenant, "project": PROJECT, "room_id": room_id,
                              "generation": opened.grant.generation, "to_role": "card",
                              "target_sid": card2.sid, "card_epoch": epoch},
             "session_id": "card-session", "target_sid": card2.sid, "event": "data_bus.room.message",
             "data": {"room_id": room_id, "generation": opened.grant.generation, "from": "page", "n": 1,
                      "data": {"keys": "stale"}}}
    await world.relay().publish_guarded(session_id="card-session", tenant=world.tenant, project=PROJECT,
                                        message=stale)
    assert await page.send(room_id, {"keys": "fresh"}, 2) == {"ok": True}
    assert await _until(lambda: card2.messages, 5)
    await asyncio.sleep(0.2)
    assert [m["data"] for m in card2.messages] == [{"keys": "fresh"}]
