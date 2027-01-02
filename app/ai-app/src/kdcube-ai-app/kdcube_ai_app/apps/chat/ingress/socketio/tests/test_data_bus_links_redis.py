"""Data Bus links on a disposable Redis with two real ingress replicas and real Socket.IO clients.

The replicas are those of ``test_data_bus_rooms_redis.py``; only the admission at connect differs, since a link can
join two different Cards. The Cards' authority and the sign-ins are doubles that a test can take away. Redis is
``W812_LEASE_TEST_REDIS_PORT``, database 15; the tests skip without it.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import replace
from types import SimpleNamespace

import pytest

import kdcube_ai_app.auth.session_authority_runtime as session_runtime
from kdcube_ai_app.apps.chat.emitters import ChatRelayCommunicator
from kdcube_ai_app.apps.chat.ingress.socketio import links as ingress_links
from kdcube_ai_app.apps.chat.ingress.socketio.tests import test_data_bus_rooms_redis as rooms_suite
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.federated_tokens.data_bus import (
    KNOWS_LINK_TOKENS, issue_federated_data_bus_token,
)
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.links import (
    LINK_TTL_SECONDS, MAX_HELD_LINKS, MAX_HELD_SECONDS, DataBusLinkError, DataBusLinkRegistry,
    authority_changed_channel, link_key,
)
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.live_sessions import DataBusLiveSessionRegistry
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.rooms import DataBusRoomPage
from kdcube_ai_app.apps.chat.sdk.runtime.tests.data_bus.two_lanes_support import (  # noqa: F401
    descriptor, dump_redis, redis_db, redis_url, services,
)
from kdcube_ai_app.auth.bundle.session_store import BundleSessionValidationState
from kdcube_ai_app.auth.sessions import UserSession, UserType

PROJECT, BUNDLE, ORIGIN = rooms_suite.PROJECT, rooms_suite.BUNDLE, rooms_suite.ORIGIN
MARKER = "private-link-marker-5d20"
PAGE = DataBusRoomPage(session_id="page-session", user_id="person-a")


def _on(**extra):
    switches = {"data_bus_links_enabled": True, "data_bus_room_allowed_origins": [ORIGIN], **extra}
    return services(ingress=switches, proc=switches)


@pytest.fixture
def authority(monkeypatch):
    """Every Card is live and every sign-in current until a test says otherwise; ``reads`` counts Card reads."""
    control = SimpleNamespace(cards={}, signed_in=True, reads=0, retired=set())

    async def session_state(session_id):
        now = int(time.time())
        name = session_id.removeprefix("bsn-").split("#")[0]
        state = "revoked" if session_id in control.retired else "active"
        return BundleSessionValidationState(
            session={"session_id": session_id, "sub": f"integration:{name}", "version": 1, "active": state == "active"},
            session_state=state, idle_expires_at=now + 3600, hard_expires_at=now + 3600,
            user={"sub": f"integration:{name}", "disabled": False}, user_state="active", user_disabled=False, version=1)

    async def card(self, *, access_id, **_):
        control.reads += 1
        return control.cards.get(access_id, True)

    async def person(self, session_id):
        return SimpleNamespace(session_id=session_id, user_id="person-a",
                               platform_session_id=None) if control.signed_in else None

    monkeypatch.setattr(session_runtime, "bundle_session_store_for",
                        lambda **_: SimpleNamespace(get_validation_state=session_state))
    monkeypatch.setattr(DataBusLiveSessionRegistry, "_card_authority", card)
    monkeypatch.setattr(rooms_suite._Sessions, "get_session_by_id", person)
    return control


class Replica(rooms_suite.Replica):
    async def _connect(self, sid, environ, auth):
        if "federated_token" in auth:  # an application's token: the real admission
            return await self.handler._handle_connect(sid, environ, auth)
        handler, name = self.handler, auth.get("card") or ""
        session = UserSession(
            session_id=auth["session_id"], user_type=UserType.REGISTERED, fingerprint="fp",
            user_id=f"card:{name}" if name else "person-a", username=None, email=None, roles=[], permissions=[],
            timezone="UTC", rate_limit_subject=None)
        scope = dict(credential_kind="delegated_card", access_id=name, client_id="client-a",
                     resource="https://example.test/mcp", grantor_user_id="owner-a",
                     delegate_identity=f"integration:{name}", credential_session_id=auth.get("credential", f"bsn-{name}"),
                     tenant=self.tenant, project=PROJECT, bundle_id=BUNDLE,
                     expires_at=int(time.time()) + 3600) if name else None
        meta = {"user_session": session.serialize_to_dict(), "authenticated": True, "tenant": self.tenant,
                "project": PROJECT, "bundle_id": BUNDLE, "data_bus_scope": scope,
                "origin": str(environ.get("HTTP_ORIGIN") or "")}
        handler._sid_to_session_id[sid] = session.session_id
        handler._sid_to_tenant_project[sid] = {"tenant": self.tenant, "project": PROJECT}
        await handler._comm.acquire_session_channel(session.session_id, callback=handler._on_pubsub_message,
                                                    tenant=self.tenant, project=PROJECT)
        if name:
            live = await DataBusLiveSessionRegistry(self.redis).register(
                tenant=self.tenant, project=PROJECT, bundle_id=BUNDLE, principal=f"card:{name}",
                session_id=session.session_id, socket_id=sid, expires_at=scope["expires_at"],
                authorization_scope=scope)
            meta["data_bus_registration_id"] = live.registration_id
        await handler.sio.save_session(sid, meta)
        return True

    async def stop(self):
        links = getattr(self.handler, "_links", None)
        if links is not None:
            links.stop()
        if getattr(self.handler, "_changes", None) is not None:
            self.handler._changes.stop()
        await super().stop()


class Client:
    def __init__(self, replica, **auth):
        import socketio

        self.replica, self.auth = replica, auth
        self.sio = socketio.AsyncClient(logger=False, engineio_logger=False, reconnection=False)
        self.heard: list[tuple[str, dict]] = []
        for event in ("message", "peer_joined", "closed"):
            self.sio.on(f"data_bus.link.{event}", self._hear(event))

    def _hear(self, event):
        async def heard(data):
            self.heard.append((event, data))
        return heard

    async def start(self, origin=ORIGIN):
        await self.sio.connect(self.replica.url, transports=["websocket"], headers={"Origin": origin}, auth=self.auth)
        return self

    def of(self, event):
        return [data for name, data in self.heard if name == event]

    async def call(self, event, **data):
        return await self.sio.call(f"data_bus.link.{event}", data, timeout=10)


class World:
    def __init__(self, redis, authority):
        self.redis, self.authority, self.tenant = redis, authority, f"t-{uuid.uuid4().hex}"
        self.replicas, self.clients = [], []
        self.registry = DataBusLinkRegistry(redis, session_manager=rooms_suite._Sessions())
        self.relay = ChatRelayCommunicator(redis_url=redis_url(), channel="chat.events")
        self.relay._comm._aioredis = redis

    async def replica(self):
        self.replicas.append(await Replica(redis=self.redis, tenant=self.tenant).start())
        return self.replicas[-1]

    async def client(self, replica, origin=ORIGIN, **auth):
        self.clients.append(await Client(replica, **auth).start(origin))
        return self.clients[-1]

    async def card(self, name, replica, **auth):
        return await self.client(replica, card=name, session_id=f"session-{name}-{uuid.uuid4().hex[:6]}", **auth)

    @property
    def scope(self):
        return dict(tenant=self.tenant, project=PROJECT)

    async def open(self, **peer):
        return await self.registry.open(**self.scope, bundle_id=BUNDLE, owner="card:owner", purpose="terminal", about="terminal-7",
                                        **(peer or {"peer_page": PAGE}))

    async def announce(self, **payload):
        await self.redis.publish(authority_changed_channel(self.tenant, PROJECT), json.dumps(payload))

    async def stop(self):
        for client in self.clients:
            if client.sio.connected:
                await client.sio.disconnect()
        for replica in self.replicas:
            if not replica.serving.done():
                await replica.stop()


@pytest.fixture
async def world(redis_db, descriptor, authority):
    descriptor(_on(), component="ingress")
    redis, tags = redis_db
    made = World(redis, authority)
    tags.append(made.tenant.removeprefix("t-"))
    try:
        yield made
    finally:
        await made.stop()


until = rooms_suite._until


async def _pair(world, *, machines):
    """An owner and its peer, joined on two replicas."""
    first, second = await world.replica(), await world.replica()
    owner = await world.card("owner", first)
    if machines:
        peer = await world.card("other", second)
        opened = await world.open(peer_card="card:other")
    else:
        peer = await world.client(second, session_id=PAGE.session_id)
        opened = await world.open()
    link_id = opened.link.link_id
    assert (await owner.call("join", link_id=link_id))["role"] == "owner"
    answer = await peer.call("join", link_id=link_id, token=opened.page_token)
    assert (answer["role"], answer["purpose"], answer["about"], answer["peer_joined"]) == (
        "peer", "terminal", "terminal-7", True)
    return link_id, owner, peer


@pytest.mark.asyncio
@pytest.mark.parametrize("machines", [False, True], ids=["page-and-machine", "two-machines"])
async def test_two_members_are_introduced_and_exchange_messages_in_order(world, machines):
    link_id, owner, peer = await _pair(world, machines=machines)
    assert await until(lambda: owner.of("peer_joined") == [{"link_id": link_id}], 2)
    for n in range(40):
        assert await peer.call("send", link_id=link_id, n=n, data={"offer": f"{MARKER}-{n}"}) == {"ok": True}
    assert await owner.call("send", link_id=link_id, n=0, data=f"{MARKER}-answer") == {"ok": True}
    assert await until(lambda: len(owner.of("message")) == 40 and len(peer.of("message")) == 1, 3)
    assert [item["n"] for item in owner.of("message")] == list(range(40))
    assert owner.of("message")[3] == {"link_id": link_id, "from": "peer", "n": 3, "data": {"offer": f"{MARKER}-3"}}
    assert MARKER not in str(await dump_redis(world.redis))


@pytest.mark.asyncio
async def test_a_check_answers_its_own_question_and_only_the_owner_may_ask(world):
    link_id, owner, peer = await _pair(world, machines=True)
    before = world.authority.reads
    answer = await owner.call("check", link_id=link_id, q=7)
    assert answer == {"ok": True, "q": 7, "link_id": link_id, "purpose": "terminal", "about": "terminal-7", "valid_ms": 5000,
                      "expires_at": answer["expires_at"]}
    await owner.call("check", link_id=link_id, q=8)
    assert world.authority.reads - before == 4  # both Cards, for each of the two checks
    assert (await peer.call("check", link_id=link_id, q=1))["error"] == "link_check_owner_only"


@pytest.mark.asyncio
@pytest.mark.parametrize("lost", ["owner", "other", "sign-in"])
async def test_the_next_check_after_an_authority_is_taken_away_is_refused_and_ends_the_link(world, lost):
    link_id, owner, peer = await _pair(world, machines=lost != "sign-in")
    assert (await owner.call("check", link_id=link_id, q=1))["ok"] is True
    if lost == "sign-in":
        world.authority.signed_in = False
    else:
        world.authority.cards[lost] = False
    refused = await owner.call("check", link_id=link_id, q=2)
    assert (refused["ok"], refused["q"]) == (False, 2)
    assert await until(lambda: len(owner.of("closed")) == 1 and len(peer.of("closed")) == 1, 2)
    assert not await world.redis.exists(link_key(world.tenant, PROJECT, link_id))
    world.authority.cards.clear()
    world.authority.signed_in = True
    assert (await owner.call("join", link_id=link_id))["error"] == "link_closed"  # closed is final


@pytest.mark.asyncio
async def test_a_message_of_a_refused_peer_never_reaches_the_owner(world):
    link_id, owner, peer = await _pair(world, machines=True)
    world.authority.cards["other"] = False
    assert (await peer.call("send", link_id=link_id, n=0, data=MARKER))["ok"] is False
    assert await until(lambda: bool(owner.of("closed")), 2)
    assert owner.of("message") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{"access_id": "other"}, {}], ids=["this-card", "any-card"])
async def test_an_announced_change_stops_the_link_without_anybody_asking(world, payload):
    link_id, owner, peer = await _pair(world, machines=True)
    ingress = world.replicas[0].handler._links
    channel = authority_changed_channel(world.tenant, PROJECT)

    async def subscribed():
        return (await world.redis.pubsub_numsub(channel))[0][1] == 1

    async with asyncio.timeout(3):
        while not await subscribed():
            await asyncio.sleep(0.02)
    await world.announce(**payload)  # a change that takes nothing away
    await asyncio.sleep(ingress_links.SPREAD_SECONDS + 0.2)
    assert not owner.of("closed") and ingress.member(owner.sio.get_sid(), link_id) is not None
    world.authority.cards["other"] = False
    await world.announce(**payload)
    assert await until(lambda: bool(owner.of("closed")) and bool(peer.of("closed")), 2)
    assert not await world.redis.exists(link_key(world.tenant, PROJECT, link_id))


@pytest.mark.asyncio
async def test_an_authority_that_does_not_answer_allows_nothing_and_ends_nothing(world):
    link_id, owner, peer = await _pair(world, machines=True)
    world.authority.cards["other"] = None
    refused = await owner.call("check", link_id=link_id, q=1)
    assert refused["ok"] is False and refused["error"].endswith("_unavailable")
    assert (await peer.call("send", link_id=link_id, data="x"))["error"].endswith("_unavailable")
    world.authority.cards.clear()
    assert (await owner.call("check", link_id=link_id, q=2))["ok"] is True
    assert not owner.of("closed") and not owner.of("message")


@pytest.mark.asyncio
async def test_only_the_two_named_members_can_join(world):
    replica = await world.replica()
    owner, other, stranger = [await world.card(name, replica) for name in ("owner", "other", "stranger")]
    page = await world.client(replica, session_id=PAGE.session_id)
    neighbour = await world.client(replica, session_id="another-session")
    with_page, with_card = await world.open(), await world.open(peer_card="card:other")
    ids = with_page.link.link_id, with_card.link.link_id
    for link_id in ids:
        assert (await stranger.call("join", link_id=link_id))["error"] == "link_member_mismatch"
    assert (await other.call("join", link_id=ids[0]))["error"] == "link_member_mismatch"
    assert (await page.call("join", link_id=ids[0], token="wrong"))["error"] == "link_token_invalid"
    assert (await page.call("join", link_id=ids[1], token=with_page.page_token))["error"] == "link_member_mismatch"
    assert (await neighbour.call("join", link_id=ids[0], token=with_page.page_token))["error"] == "link_member_mismatch"
    assert (await stranger.call("send", link_id=ids[0], data="x"))["error"] == "link_not_joined"
    assert (await owner.call("join", link_id=ids[0]))["ok"] is True
    # The server lets no page of another origin connect; a page it did let in still needs an origin named for links.
    replica.handler._links._allowed_origins = ("https://elsewhere.example",)
    assert (await page.call("join", link_id=ids[0], token=with_page.page_token))["error"] == "link_origin_not_allowed"
    assert with_page.page_token not in str(await dump_redis(world.redis))


@pytest.mark.asyncio
async def test_a_member_that_comes_back_takes_over_and_its_old_socket_holds_nothing(world):
    link_id, owner, peer = await _pair(world, machines=True)
    again = await world.card("other", world.replicas[0])
    assert (await again.call("join", link_id=link_id))["ok"] is True
    assert (await peer.call("send", link_id=link_id, data="old"))["error"] == "link_member_moved"
    assert await owner.call("send", link_id=link_id, data="new") == {"ok": True}
    assert await until(lambda: len(again.of("message")) == 1, 2)
    assert peer.of("message") == []
    await peer.sio.disconnect()  # the old socket's leaving does not unbind the new one
    await asyncio.sleep(0.1)
    assert await owner.call("send", link_id=link_id, data="still") == {"ok": True}
    await again.sio.disconnect()
    await asyncio.sleep(0.1)
    assert (await owner.call("send", link_id=link_id, data="nobody"))["error"] == "link_peer_absent"
    assert (await owner.call("check", link_id=link_id, q=1))["ok"] is True  # the Card itself is still allowed


@pytest.mark.asyncio
async def test_a_window_that_closed_is_absent_though_another_window_of_the_same_session_is_open(world):
    link_id, owner, peer = await _pair(world, machines=False)
    await world.client(world.replicas[1], session_id=PAGE.session_id)
    await peer.sio.disconnect()
    await asyncio.sleep(0.1)
    assert (await owner.call("send", link_id=link_id, data="nobody"))["error"] == "link_peer_absent"


@pytest.mark.asyncio
async def test_a_socket_whose_credential_was_retired_is_refused_though_another_socket_of_its_card_is_fine(world):
    link_id, owner, peer = await _pair(world, machines=True)
    await world.card("other", world.replicas[0], credential="bsn-other#2")
    world.authority.retired.add("bsn-other")
    assert (await peer.call("send", link_id=link_id, data=MARKER))["ok"] is False
    assert owner.of("message") == []


@pytest.mark.asyncio
async def test_messages_sent_without_waiting_for_the_answers_arrive_in_order(world, monkeypatch):
    link_id, owner, peer = await _pair(world, machines=True)
    ingress, real = world.replicas[1].handler._links, ingress_links.DataBusLinkIngress._allowed
    first = True

    async def slow_first(self, sid, member):
        nonlocal first
        if self is ingress and first:
            first = False
            await asyncio.sleep(0.3)
        return await real(self, sid, member)

    monkeypatch.setattr(ingress_links.DataBusLinkIngress, "_allowed", slow_first)
    for n in range(40):
        await peer.sio.emit("data_bus.link.send", {"link_id": link_id, "n": n, "data": "x"})
    started = time.monotonic()
    assert await until(lambda: len(owner.of("message")) == 40, 5)
    assert [item["n"] for item in owner.of("message")] == list(range(40))
    assert time.monotonic() - started < 3


@pytest.mark.asyncio
async def test_messages_that_pile_up_behind_a_slow_one_are_bounded(world, monkeypatch):
    link_id, owner, peer = await _pair(world, machines=True)
    monkeypatch.setattr(ingress_links, "MAX_WAITING_SENDS", 5)
    ingress = world.replicas[1].handler._links
    member = ingress.member(peer.sio.get_sid(), link_id)
    async with member.sending:
        calls = [asyncio.create_task(peer.call("send", link_id=link_id, n=n, data="x")) for n in range(8)]
        assert await until(lambda: sum(call.done() for call in calls) == 3, 2)
        # The owner's question never waits for its messages, nor for anybody else's.
        assert (await owner.call("check", link_id=link_id, q=1))["ok"] is True
    answers = await asyncio.gather(*calls)
    assert [answer.get("error") for answer in answers] == [None] * 5 + ["link_rate_limited"] * 3
    assert member.waiting == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("machines", [False, True], ids=["page-and-machine", "two-machines"])
async def test_a_link_that_nobody_renews_is_forgotten_and_both_hear_it(world, machines, monkeypatch):
    monkeypatch.setattr(ingress_links, "EXPIRY_SWEEP_SECONDS", 0.1)
    monkeypatch.setattr("kdcube_ai_app.apps.chat.sdk.runtime.data_bus.links.LINK_TTL_SECONDS", 3)
    link_id, owner, peer = await _pair(world, machines=machines)
    ingresses = [replica.handler._links for replica in world.replicas]
    await world.registry.renew(**world.scope, link_id=link_id)
    await asyncio.sleep(1.2)
    await world.registry.renew(**world.scope, link_id=link_id)  # nobody told ingress; it looks and finds it alive
    await asyncio.sleep(1.9)  # past the time ingress read at the join
    assert not owner.of("closed") and not peer.of("closed")
    expected = [{"link_id": link_id, "code": "link_expired"}]
    assert await until(lambda: owner.of("closed") == expected and peer.of("closed") == expected, 4)
    assert [ingress.members for ingress in ingresses] == [{}, {}]
    assert await until(lambda: all(ingress._sweeper is None for ingress in ingresses), 2)


@pytest.mark.asyncio
async def test_a_credential_that_is_being_replaced_allows_nothing_and_ends_nothing(world):
    link_id, owner, peer = await _pair(world, machines=True)
    world.authority.retired.add("bsn-other")
    refused = {"link_peer_credential_unavailable"}
    assert {(await peer.call("send", link_id=link_id, data=MARKER))["error"],
            (await owner.call("send", link_id=link_id, data=MARKER))["error"],
            (await owner.call("check", link_id=link_id, q=1))["error"]} == refused
    with pytest.raises(DataBusLinkError, match="link_peer_credential_unavailable"):
        await world.registry.renew(**world.scope, link_id=link_id)  # so it ends by itself if this lasts
    assert not owner.of("message") and not peer.of("message") and not owner.of("closed")
    world.authority.retired.clear()
    assert (await owner.call("check", link_id=link_id, q=2))["ok"] is True
    # A Card that was taken away as well is refused as such: the link ends at once.
    world.authority.retired.add("bsn-other")
    world.authority.cards["other"] = False
    assert (await owner.call("check", link_id=link_id, q=3))["error"] == "link_peer_exact_card_authority_refused"
    assert await until(lambda: bool(owner.of("closed")) and bool(peer.of("closed")), 2)


@pytest.mark.asyncio
async def test_a_message_waits_for_the_renewal_of_its_sockets_credential_without_any_room(world):
    link_id, owner, peer = await _pair(world, machines=True)
    rooms, sid = world.replicas[1].handler._rooms, peer.sio.get_sid()
    rooms.begin_renewal(sid)
    world.authority.retired.add("bsn-other")
    sending = asyncio.create_task(peer.call("send", link_id=link_id, data="x"))
    await asyncio.sleep(0.6)  # longer than the one short wait
    assert not sending.done()
    world.authority.retired.clear()
    rooms.end_renewal(sid)
    assert await sending == {"ok": True}


@pytest.mark.asyncio
async def test_close_tells_both_and_renew_keeps_a_link_alive(world):
    link_id, owner, peer = await _pair(world, machines=False)
    key = link_key(world.tenant, PROJECT, link_id)
    await world.redis.pexpire(key, 1500)
    renewed = await world.registry.renew(**world.scope, link_id=link_id)
    assert renewed.expires_at - int(time.time()) >= LINK_TTL_SECONDS - 2
    assert await world.redis.pttl(key) > (LINK_TTL_SECONDS - 3) * 1000
    assert await world.registry.close(**world.scope, link_id=link_id, code="person_left", relay=world.relay) is True
    expected = [{"link_id": link_id, "code": "person_left"}]
    assert await until(lambda: owner.of("closed") == expected and peer.of("closed") == expected, 2)
    with pytest.raises(DataBusLinkError, match="link_closed"):
        await world.registry.renew(**world.scope, link_id=link_id)
    assert (await peer.call("send", link_id=link_id, data="x"))["error"] == "link_not_joined"


@pytest.mark.asyncio
async def test_limits_and_bad_requests_are_refused(world):
    link_id, owner, peer = await _pair(world, machines=False)
    assert (await peer.call("send", link_id=link_id, data="x" * 16384))["error"] == "link_message_too_large"
    assert (await peer.call("send", link_id=link_id, n=-1, data="x"))["error"] == "link_request_invalid"
    assert (await owner.call("check", link_id=link_id))["error"] == "link_request_invalid"
    codes = [(await peer.call("send", link_id=link_id, data="x")).get("error") for _ in range(700)]
    assert "link_rate_limited" in codes
    for request in ({"owner": "card:owner", "peer_card": "card:owner"}, {"owner": "card:owner"}):
        with pytest.raises(DataBusLinkError, match="link_request_invalid"):
            await world.registry.open(**world.scope, bundle_id=BUNDLE, purpose="terminal", **request)
    with pytest.raises(DataBusLinkError, match="link_peer_absent"):
        await world.open(peer_card="card:nobody")


@pytest.mark.asyncio
async def test_switched_off_nothing_opens_and_a_held_link_stops(world, descriptor):
    link_id, owner, peer = await _pair(world, machines=True)
    descriptor({}, component="ingress")
    with pytest.raises(DataBusLinkError, match="link_disabled"):
        await world.open()
    assert (await owner.call("check", link_id=link_id, q=1))["error"] == "link_disabled"
    assert (await peer.call("join", link_id=link_id))["error"] == "link_disabled"


@pytest.mark.asyncio
async def test_a_card_revoked_in_connection_hub_ends_the_link_by_itself(world):
    """The announcement Connection Hub really sends is the one ingress hears."""
    pytest.importorskip("connection_hub.delegated_credentials.change_signal")
    from connection_hub.delegated_credentials.cards.cache import DelegatedCardRuntimeCache

    link_id, owner, peer = await _pair(world, machines=True)
    channel = authority_changed_channel(world.tenant, PROJECT)
    async with asyncio.timeout(3):
        while (await world.redis.pubsub_numsub(channel))[0][1] != 1:
            await asyncio.sleep(0.02)
    world.authority.cards["other"] = False
    cache = DelegatedCardRuntimeCache(world.redis, tenant=world.tenant, project=PROJECT)
    assert await cache.commit_tombstone("other", card_revision=2, mutation_id="m1", ttl_seconds=60)
    assert await until(lambda: bool(owner.of("closed")) and bool(peer.of("closed")), 2)


async def _held(world, *link_ids, owner="card:owner", bundle_id=BUNDLE, allowed=None, seconds=300):
    async def yes(link):
        return True

    answers = await world.registry.renew_held(**world.scope, bundle_id=bundle_id, owner=owner, link_ids=link_ids,
                                              allowed=allowed or yes, seconds=seconds, relay=world.relay)
    assert [answer.link_id for answer in answers] == list(link_ids)
    return [(answer.seconds, answer.code) for answer in answers]


@pytest.mark.asyncio
async def test_one_question_keeps_all_links_of_an_owner_and_reads_each_card_once(world):
    link_id, owner, peer = await _pair(world, machines=True)
    more = [(await world.open(peer_card="card:other")).link.link_id for _ in range(5)]
    asked = []

    async def rule(link):
        asked.append((link.link_id, link.purpose, link.about))
        return True

    world.authority.reads = 0
    answers = await _held(world, link_id, *more, allowed=rule)
    assert all(298 <= seconds <= 300 and not code for seconds, code in answers)
    assert sorted(asked) == sorted((name, "terminal", "terminal-7") for name in (link_id, *more))
    # The joined link is judged by its own socket, the others by the newest registration: here it is the same one.
    assert world.authority.reads == 2
    assert await world.redis.pttl(link_key(world.tenant, PROJECT, link_id)) > 297_000
    world.authority.reads = 0
    await _held(world, link_id)
    assert world.authority.reads == 2  # nothing is kept from one question to the next
    ((seconds, code),) = await _held(world, link_id, seconds=60)  # the application says how long
    assert 58 <= seconds <= 60 and not code


@pytest.mark.asyncio
@pytest.mark.parametrize("lost", ["owner", "other", "rule"])
async def test_what_is_refused_ends_at_once_for_both_and_the_others_go_on(world, lost):
    link_id, owner, peer = await _pair(world, machines=True)
    page = (await world.open()).link.link_id
    code = {"owner": "link_owner_exact_card_authority_refused", "other": "link_peer_exact_card_authority_refused",
            "rule": "link_not_allowed"}[lost]
    world.authority.cards[lost] = False

    async def rule(link):
        return not (lost == "rule" and link.link_id == link_id)

    first, second = await _held(world, link_id, page, allowed=rule)
    assert first == (0, code)
    assert second == (0, code) if lost == "owner" else second[0] > 0 and not second[1]
    expected = [{"link_id": link_id, "code": code}]
    assert await until(lambda: owner.of("closed") == expected and peer.of("closed") == expected, 2)
    assert await world.registry.read(**world.scope, link_id=link_id) is None
    assert await _held(world, link_id) == [(0, "link_closed")]


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", ["store", "message"])
async def test_a_refusal_is_answered_as_one_also_when_closing_fails(world, monkeypatch, broken):
    link_id, owner, peer = await _pair(world, machines=True)

    async def fails(*args, **kwargs):
        raise ConnectionError(MARKER)

    async def no(link):
        return False

    if broken == "store":
        monkeypatch.setattr(world.redis, "delete", fails)
    else:
        monkeypatch.setattr(world.relay, "publish_guarded", fails)
    assert await _held(world, link_id, allowed=no) == [(0, "link_not_allowed")]
    world.authority.cards["other"] = False
    assert await _held(world, link_id) == [
        (0, "link_peer_exact_card_authority_refused" if broken == "store" else "link_closed")]


@pytest.mark.asyncio
async def test_what_does_not_answer_gives_no_new_time_and_ends_nothing(world):
    link_id, owner, peer = await _pair(world, machines=True)
    key = link_key(world.tenant, PROJECT, link_id)
    before = await world.redis.hgetall(key)

    async def broken(link):
        raise RuntimeError(MARKER)

    assert await _held(world, link_id, allowed=broken) == [(0, "link_rule_unavailable")]
    world.authority.cards["other"] = None
    assert await _held(world, link_id) == [(0, "link_peer_exact_card_authority_unavailable")]
    world.authority.cards.clear()
    world.authority.retired.add("bsn-other")
    assert await _held(world, link_id) == [(0, "link_peer_credential_unavailable")]
    asking = asyncio.create_task(_held(world, link_id))
    await asyncio.sleep(0.1)
    world.authority.retired.clear()  # replaced while the question waits: read again, not remembered
    ((seconds, code),) = await asking
    assert seconds > 0 and not code
    assert not owner.of("closed") and not peer.of("closed")
    assert {**before, b"expires_at": b""} == {**await world.redis.hgetall(key), b"expires_at": b""}


@pytest.mark.asyncio
async def test_a_link_of_somebody_else_looks_like_one_that_is_gone_and_stays_untouched(world):
    link_id, owner, peer = await _pair(world, machines=True)
    key = link_key(world.tenant, PROJECT, link_id)
    before = await world.redis.hgetall(key)
    asked = []

    async def rule(link):
        asked.append(link)
        return True

    closed = [(0, "link_closed")]
    assert await _held(world, link_id, owner="card:other", allowed=rule) == closed  # its own peer
    assert await _held(world, link_id, bundle_id="another-app", allowed=rule) == closed
    assert await _held(world, uuid.uuid4().hex, allowed=rule) == closed
    assert not asked and await world.redis.hgetall(key) == before
    assert await _held(world) == []
    for bad in ([""], ["x"] * 2 + [7], [uuid.uuid4().hex for _ in range(MAX_HELD_LINKS + 1)]):
        with pytest.raises(DataBusLinkError, match="link_request_invalid"):
            await _held(world, *bad)
    for bad in (0, -1, True, 1.5, MAX_HELD_SECONDS + 1):
        with pytest.raises(DataBusLinkError, match="link_request_invalid"):
            await _held(world, link_id, seconds=bad)


@pytest.mark.asyncio
async def test_no_answer_lasts_longer_than_a_members_credential(world):
    link_id, owner, peer = await _pair(world, machines=True)
    real = DataBusLiveSessionRegistry.exact_routes

    async def short(self, **scope):
        return [replace(route, expires_at=int(time.time()) + 20) if route.principal == "card:other" else route
                for route in await real(self, **scope)]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(DataBusLiveSessionRegistry, "exact_routes", short)
        ((seconds, code),) = await _held(world, link_id)
    assert 18 <= seconds <= 20 and not code


@pytest.mark.asyncio
async def test_switched_off_no_question_is_answered(world, descriptor):
    link_id, owner, peer = await _pair(world, machines=True)
    descriptor({}, component="ingress")
    with pytest.raises(DataBusLinkError, match="link_disabled"):
        await _held(world, link_id)


READER = UserSession(session_id="reader-session", user_type=UserType.EXTERNAL, fingerprint="fp", user_id="reader-7",
                     username=None, email=None, roles=[], permissions=[], timezone="UTC")


@pytest.fixture
def reader(world, monkeypatch):
    """Makes the application's token for links of one purpose, as its HTTPS answer carries it."""
    if not KNOWS_LINK_TOKENS:
        pytest.skip("the installed Connection Hub package has no tokens for links")
    from kdcube_ai_app.apps.chat.sdk import config as sdk_config

    async def session(self, *_):
        return READER

    async def secret(key, default=None, **_):
        return "test-secret" if key == "platform.services.federated_token.secret" else default

    monkeypatch.setattr(rooms_suite._Sessions, "get_session_by_id", session)
    monkeypatch.setattr(rooms_suite._Sessions, "get_or_create_session", session, raising=False)
    monkeypatch.setattr(sdk_config, "get_secret", secret)

    async def connect(replica, *, purposes=("terminal",), **token):
        grant = await issue_federated_data_bus_token(
            request=SimpleNamespace(headers={}, client=SimpleNamespace(host="127.0.0.1"), app=replica.handler.app),
            **world.scope, bundle_id=BUNDLE, user_id=READER.user_id, user_type="external",
            allowed_transports=("data_bus.link",), link_purposes=purposes, **token)
        return await world.client(replica, **world.scope, bundle_id=BUNDLE, federated_token=grant.token)
    return connect


READER_PAGE = {"peer_page": DataBusRoomPage(session_id=READER.session_id, user_id=READER.user_id), "scoped_page": True}


@pytest.mark.asyncio
async def test_a_page_with_a_token_for_links_reads_over_its_link_and_does_nothing_else(world, reader):
    first, second = await world.replica(), await world.replica()
    owner, page = await world.card("owner", first), await reader(second)
    opened = await world.open(**READER_PAGE)
    link_id = opened.link.link_id
    assert (await owner.call("join", link_id=link_id))["ok"]
    assert (await page.call("join", link_id=link_id, token=opened.page_token))["role"] == "peer"
    assert (await page.call("send", link_id=link_id, n=1, data="a question"))["ok"]
    assert (await owner.call("send", link_id=link_id, n=1, data="an answer"))["ok"]
    assert await until(lambda: owner.of("message") and page.of("message"), 3)
    for event in ("chat_message", "conv_status.get", "data_bus.room.join"):
        assert (await page.sio.call(event, {}, timeout=10))["error"] == "transport_not_allowed", event
    assert "transport_not_allowed" in str(await page.sio.call("data_bus.publish", {}, timeout=10))

    another = await reader(first, purposes=("files",))
    assert (await another.call("join", link_id=link_id, token=opened.page_token))["error"] == "link_purpose_not_allowed"
    ordinary = await world.client(first, session_id=READER.session_id)
    assert (await ordinary.call("join", link_id=link_id, token=opened.page_token))["error"] == "link_member_mismatch"
    assert (await world.registry.read(**world.scope, link_id=link_id)).scoped_page is True


@pytest.mark.asyncio
async def test_the_tokens_end_closes_the_connection_and_a_new_one_goes_on_with_the_same_link(world, reader):
    replica = await world.replica()
    owner = await world.card("owner", replica)
    page = await reader(replica, not_after=int(time.time()) + 3)
    opened = await world.open(**READER_PAGE)
    link_id = opened.link.link_id
    assert (await owner.call("join", link_id=link_id))["ok"]
    assert (await page.call("join", link_id=link_id, token=opened.page_token))["ok"]
    assert await until(lambda: not page.sio.connected, 5)  # idle, and closed all the same
    again = await reader(replica)
    assert (await again.call("join", link_id=link_id, token=opened.page_token))["role"] == "peer"
    assert (await owner.call("send", link_id=link_id, n=2, data="after the break"))["ok"]
    assert await until(lambda: len(again.of("message")) == 1, 3)
    assert not owner.of("closed")
