"""Exact delivery across the real publisher/Redis-envelope/ingress boundaries.

Transport and authority doubles hold synthetic state. Real Redis Lua and
Socket.IO transport proofs are separate from this deterministic regression.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.emitters import ChatRelayCommunicator
from kdcube_ai_app.apps.chat.ingress.socketio.chat import SocketIOChatHandler
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus import (
    DataBusExactRoute, DataBusExactRouteError, DataBusLiveSessionPublisher,
    DataBusLiveSessionRegistry,
)
from kdcube_ai_app.apps.chat.sdk.runtime.tests.data_bus.test_live_sessions import _Redis
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.exact_route_store import READ_EXACT_ROUTE
from kdcube_ai_app.auth.bundle.session_store import BundleSessionValidationState
from kdcube_ai_app.infra.orchestration.app.communicator import ServiceCommunicator

import kdcube_ai_app.auth.session_authority_runtime as session_runtime
import kdcube_ai_app.apps.chat.sdk.config as sdk_config
import kdcube_ai_app.apps.chat.sdk.runtime.data_bus.live_sessions as live_sessions

SCOPE = dict(tenant="tenant-a", project="project-a", bundle_id="example@1-0",
             principal="card:access-a")
AUTH = dict(credential_kind="delegated_card", access_id="access-a", client_id="client-a",
            resource="https://example.test/api/integrations/bundles/tenant-a/project-a/example@1-0/mcp",
            grantor_user_id="owner-a", delegate_identity="integration:delegate-a",
            credential_session_id="bsn-original")
MARKER = "private-exact-delivery-marker"


class Wire(_Redis):
    def __init__(self):
        super().__init__()
        self.messages = []

    async def zscore(self, key, member):
        return self.sorted.get(key, {}).get(member)

    async def eval(self, script, key_count, *args):
        if script != READ_EXACT_ROUTE:
            return await super().eval(script, key_count, *args)
        socket_key, index, registration, member, now = args
        raw = self.values.get(socket_key)
        if not raw:
            return ["exact_registration_mismatch"]
        record = json.loads(raw)
        if (record.get("registration_id") != registration
                or record.get("lease_index_key") != index or record.get("lease_member") != member):
            return ["exact_registration_mismatch"]
        score = self.sorted.get(index, {}).get(member)
        expiry = record.get("lease_expires_at", 0)
        if score != expiry or not now < expiry <= record.get("expires_at", 0):
            return ["exact_transport_lease_expired"]
        return ["ok", raw]

    async def publish(self, channel, value):
        self.messages.append((channel, json.loads(value)))
        return 2


@pytest.fixture
def authority(monkeypatch):
    settings = sdk_config.get_settings().model_copy(deep=True)
    settings.PLATFORM.SERVICE.DATA_BUS_EXACT_DELIVERY_ENABLED = True
    monkeypatch.setattr(sdk_config, "get_settings", lambda: settings)
    clock = [1000]
    monkeypatch.setattr(live_sessions.time, "time", lambda: clock[0])
    state = BundleSessionValidationState(
        session={"session_id": "bsn-original", "sub": AUTH["delegate_identity"],
                 "version": 1, "active": True},
        session_state="active", idle_expires_at=1200, hard_expires_at=1300,
        user={"sub": AUTH["delegate_identity"], "disabled": False},
        user_state="active", user_disabled=False, version=1,
    )
    control = SimpleNamespace(state=state, card=True, before_read=None, clock=clock,
                              monkeypatch=monkeypatch, settings=settings)

    async def read(session_id):
        assert session_id == "bsn-original"
        if control.before_read:
            await control.before_read()
        return control.state

    def store_for(*, tenant, project):
        assert (tenant, project) == (SCOPE["tenant"], SCOPE["project"])
        return SimpleNamespace(get_validation_state=read)

    async def live(self, **kwargs):
        return control.card

    monkeypatch.setattr(session_runtime, "bundle_session_store_for", store_for)
    monkeypatch.setattr(DataBusLiveSessionRegistry, "_live_authority", live)
    return control


async def register(registry, *, socket="socket-a", session="runtime-a", auth=None):
    live = await registry.register(**SCOPE, session_id=session, socket_id=socket,
                                   expires_at=1200, authorization_scope=auth or AUTH)
    route = await registry.exact_route(**SCOPE, session_id=session, socket_id=socket,
                                       registration_id=live.registration_id)
    return live, route


def publisher(wire):
    transport = ServiceCommunicator(redis_url="redis://synthetic", orchestrator_identity="synthetic")
    transport._aioredis = wire
    relay = ChatRelayCommunicator(comm=transport)
    return DataBusLiveSessionPublisher(redis=wire, relay=relay,
                                      **{k: SCOPE[k] for k in ("tenant", "project", "bundle_id")})


def replica(wire, live=None):
    sent = []

    async def emit(event, data, **options):
        sent.append((event, data, options))

    return SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(redis_async=wire)),
        sio=SimpleNamespace(emit=emit), sent=sent,
        _sid_to_session_id={live.socket_id: live.session_id} if live else {},
        _sid_to_tenant_project={live.socket_id: {
            "tenant": SCOPE["tenant"], "project": SCOPE["project"]}} if live else {},
        _live_leases=SimpleNamespace(registration_id=lambda sid:
            live.registration_id if live and live.socket_id == sid else None),
    )


async def receive(handler, message):
    await SocketIOChatHandler._on_pubsub_message(handler, message)
    queue = getattr(handler, "_exact_live_delivery", None)
    if queue is not None:
        await queue.join()


@pytest.mark.asyncio
@pytest.mark.parametrize("same_session", [False, True])
async def test_two_replicas_and_two_sockets_of_one_card_only_selected_socket_receives(authority, same_session):
    wire = Wire()
    registry = DataBusLiveSessionRegistry(wire)
    first, _ = await register(registry)
    second, route = await register(registry, socket="socket-b",
                                   session="runtime-a" if same_session else "runtime-b")
    a, b = replica(wire, first), replica(wire, second)
    data = {"answer": MARKER}
    await publisher(wire).publish_exact(route=route, event_type="example.answer", data=data)
    data["answer"] = "mutated"
    channel, message = wire.messages.pop()
    assert SCOPE["tenant"] in channel and SCOPE["project"] in channel
    assert message["target_sid"] == second.socket_id
    assert message["session_id"] == second.session_id
    assert message["delivery_binding"] == route.to_dict()
    await receive(a, message)
    await receive(b, message)
    assert not a.sent
    assert len(b.sent) == 1
    _, envelope, options = b.sent[0]
    assert envelope["data"] == {"answer": MARKER}
    assert options == {"room": second.socket_id, "ignore_queue": True}
    assert "delivery_binding" not in envelope


@pytest.mark.asyncio
@pytest.mark.parametrize("change,reason", [
    ("lease", "exact_transport_lease_expired"),
    ("registration", "exact_registration_mismatch"),
    ("credential", "exact_credential_session_inactive"),
    ("version", "exact_credential_session_inactive"),
    ("card", "exact_card_authority_refused"),
    ("unavailable", "exact_card_authority_unavailable"),
])
async def test_changes_after_publish_are_checked_on_holding_replica(authority, caplog, change, reason):
    wire = Wire()
    registry = DataBusLiveSessionRegistry(wire)
    live, route = await register(registry)
    holder = replica(wire, live)
    await publisher(wire).publish_exact(route=route, event_type="example.answer", data={"answer": MARKER})
    message = wire.messages[-1][1]
    if change == "lease":
        authority.clock[0] = 1076
    elif change == "registration":
        await registry.register(**SCOPE, session_id=live.session_id, socket_id=live.socket_id,
                                expires_at=1200, authorization_scope=AUTH)
    elif change == "credential":
        # A reissue can keep access-a and its live Card while retiring bsn-original.
        authority.state = replace(authority.state, session_state="revoked")
    elif change == "version":
        authority.state = replace(authority.state, version=2)
    else:
        authority.card = None if change == "unavailable" else False
    await receive(holder, message)
    assert not holder.sent
    assert reason in caplog.text
    assert MARKER not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("card,reason", [
    (True, ""),
    (False, "exact_card_authority_refused"),
    (None, "exact_card_authority_unavailable"),
])
async def test_one_send_reads_the_card_once_where_the_socket_is(authority, caplog, card, reason):
    wire = Wire()
    live, route = await register(DataBusLiveSessionRegistry(wire))
    holder, other = replica(wire, live), replica(wire)
    reads = []

    async def read_card(self, **kwargs):
        reads.append(kwargs)
        return card

    authority.monkeypatch.setattr(DataBusLiveSessionRegistry, "_live_authority", read_card)
    await publisher(wire).publish_exact(route=route, event_type="example.answer", data={"answer": MARKER})
    assert not reads
    await receive(other, wire.messages[-1][1])
    assert not reads and not other.sent
    await receive(holder, wire.messages[-1][1])
    assert len(reads) == 1
    assert len(holder.sent) == (1 if card else 0)
    assert reason in caplog.text and MARKER not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("coordinate", ["tenant", "project", "bundle_id", "principal"])
async def test_another_scope_cannot_send_to_captured_route(authority, coordinate):
    wire = Wire()
    _, route = await register(DataBusLiveSessionRegistry(wire))
    scope = {k: SCOPE[k] for k in ("tenant", "project", "bundle_id")}
    if coordinate == "principal":
        with pytest.raises(DataBusExactRouteError, match="exact_route_principal_mismatch"):
            replace(route, principal="card:another")
        return
    scope[coordinate] = "another"
    target = DataBusLiveSessionPublisher(redis=wire, relay=object(), **scope)
    with pytest.raises(DataBusExactRouteError, match="exact_route_scope_mismatch"):
        await target.publish_exact(route=route, event_type="example.answer", data={"answer": MARKER})
    assert not wire.messages


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["reconnect", "expiry", "cancel"])
async def test_authority_await_cannot_reuse_a_replaced_or_expired_route(authority, change):
    wire = Wire()
    registry = DataBusLiveSessionRegistry(wire)
    live, route = await register(registry)

    async def during_read():
        if change == "reconnect":
            await registry.register(**SCOPE, session_id=live.session_id, socket_id=live.socket_id,
                                    expires_at=1200, authorization_scope=AUTH)
        elif change == "expiry":
            authority.clock[0] = 1201
        else:
            raise asyncio.CancelledError()

    authority.before_read = during_read
    expected = asyncio.CancelledError if change == "cancel" else DataBusExactRouteError
    with pytest.raises(expected):
        await publisher(wire).publish_exact(route=route, event_type="example.answer", data={"answer": MARKER})
    assert not wire.messages


SESSIONLESS = {k: v for k, v in AUTH.items() if k != "credential_session_id"}


def _no_session_read(authority):
    def store_for(**_):
        raise AssertionError("a Card without a credential session reads no session store")
    authority.monkeypatch.setattr(session_runtime, "bundle_session_store_for", store_for)


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", [SESSIONLESS, {**AUTH, "credential_session_id": ""}])
async def test_card_issued_without_a_credential_session_routes_on_its_live_card(authority, scope):
    # Connection Hub's standard Card issuance mints no session: ingress
    # registers no credential_session_id, and the live Card is the authority.
    _no_session_read(authority)
    wire = Wire()
    registry = DataBusLiveSessionRegistry(wire)
    live, route = await register(registry, auth=scope)
    assert route.credential_session_id == ""
    assert (await registry.exact_routes(**SCOPE)) == (route,)
    assert DataBusExactRoute.from_mapping(route.to_dict()) == route
    holder = replica(wire, live)
    await publisher(wire).publish_exact(route=route, event_type="example.answer", data={"answer": MARKER})
    await receive(holder, wire.messages[-1][1])
    assert len(holder.sent) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("card,reason", [
    (False, "exact_card_authority_refused"),
    (None, "exact_card_authority_unavailable"),
])
async def test_a_sessionless_card_that_is_revoked_or_unknown_is_refused(authority, caplog, card, reason):
    _no_session_read(authority)
    wire = Wire()
    registry = DataBusLiveSessionRegistry(wire)
    live, route = await register(registry, auth=SESSIONLESS)
    holder = replica(wire, live)
    await publisher(wire).publish_exact(route=route, event_type="example.answer", data={"answer": MARKER})
    authority.card = card
    await receive(holder, wire.messages[-1][1])
    assert not holder.sent
    assert reason in caplog.text
    with pytest.raises(DataBusExactRouteError, match=f"^{reason}$"):
        await registry.exact_route(**SCOPE, session_id=live.session_id, socket_id=live.socket_id,
                                   registration_id=live.registration_id)


@pytest.mark.asyncio
async def test_a_registration_that_gains_a_credential_session_is_another_binding(authority):
    wire = Wire()
    registry = DataBusLiveSessionRegistry(wire)
    _, sessionless = await register(registry, auth=SESSIONLESS)
    _, with_session = await register(registry)
    assert not sessionless.same_binding(with_session)
    assert not with_session.same_binding(sessionless)


@pytest.mark.parametrize("value", [" ", " bsn-original", "bsn\noriginal", None, 7])
def test_a_malformed_credential_session_id_is_invalid(value):
    fields = dict(**SCOPE, session_id="runtime-a", socket_id="socket-a", registration_id="reg-a",
                  **{k: v for k, v in AUTH.items() if k != "credential_kind"},
                  expires_at=1200, lease_expires_at=1075)
    with pytest.raises(DataBusExactRouteError, match="exact_route_invalid"):
        DataBusExactRoute(**{**fields, "credential_session_id": value})


@pytest.mark.asyncio
async def test_malformed_guard_fails_closed(authority, caplog):
    wire = Wire()
    registry = DataBusLiveSessionRegistry(wire)
    live = await registry.register(**SCOPE, session_id="runtime-a", socket_id="socket-a",
                                   expires_at=1200, authorization_scope=AUTH)
    holder = replica(wire, live)
    await receive(holder, {
        "delivery_binding": None, "event": "chat_service", "session_id": "runtime-a",
        "target_sid": "socket-a", "data": {"answer": MARKER},
    })
    assert not holder.sent and MARKER not in caplog.text


@pytest.mark.asyncio
async def test_credential_store_unavailable_has_fixed_reason_and_no_payload(authority, monkeypatch):
    wire = Wire()
    _, route = await register(DataBusLiveSessionRegistry(wire))
    monkeypatch.setattr(session_runtime, "bundle_session_store_for", lambda **kw: None)
    with pytest.raises(DataBusExactRouteError, match="^exact_credential_authority_unavailable$"):
        await publisher(wire).publish_exact(route=route, event_type="example.answer", data={"answer": MARKER})
    assert not wire.messages


@pytest.mark.asyncio
async def test_transport_exception_is_not_logged_or_exposed(authority, caplog):
    wire = Wire()
    _, route = await register(DataBusLiveSessionRegistry(wire))

    async def broken(*args):
        raise RuntimeError(MARKER)

    wire.publish = broken
    with pytest.raises(RuntimeError, match="^exact_delivery_transport_unavailable$") as error:
        await publisher(wire).publish_exact(route=route, event_type="example.answer", data={"answer": MARKER})
    assert MARKER not in str(error.value) and MARKER not in caplog.text


def test_route_wire_round_trip_rejects_extra_fields():
    value = dict(**SCOPE, session_id="runtime-a", socket_id="socket-a", registration_id="reg-a",
                 **{k: v for k, v in AUTH.items() if k != "credential_kind"},
                 expires_at=1200, lease_expires_at=1075)
    route = DataBusExactRoute(**value)
    assert DataBusExactRoute.from_mapping(route.to_dict()) == route
    with pytest.raises(DataBusExactRouteError, match="exact_route_invalid"):
        DataBusExactRoute.from_mapping({**route.to_dict(), "payload": MARKER})


def test_normalized_ingress_reply_captures_registration_and_ignores_client_reply():
    from kdcube_ai_app.apps.chat.ingress.socketio.data_bus.publish import DataBusSocketIOIngress

    session = SimpleNamespace(
        session_id="runtime-a", user_type=SimpleNamespace(value="registered"),
        user_id="delegate-a", username=None, email=None, fingerprint="synthetic",
        roles=[], permissions=[], timezone="UTC", identity_authority={},
        rate_limit_subject=SCOPE["principal"],
    )
    ingress = DataBusSocketIOIngress(app=SimpleNamespace())
    message = ingress._normalize_message(
        {"subject": "example.open", "payload": {},
         "reply": {"socket_id": "another", "registration_id": "forged"}},
        index=0, **{k: SCOPE[k] for k in ("tenant", "project", "bundle_id")},
        session=session, sid="socket-a", reply_transport="socketio", registration_id="reg-a",
    )
    assert message.reply == {"transport": "socketio", "session_id": "runtime-a",
                             "socket_id": "socket-a", "registration_id": "reg-a"}


@pytest.mark.asyncio
async def test_ingress_message_binds_only_its_authenticated_session_and_registration(authority):
    wire = Wire()
    registry = DataBusLiveSessionRegistry(wire)
    live, route = await register(registry)
    message = SimpleNamespace(**{k: SCOPE[k] for k in ("tenant", "project", "bundle_id")},
        actor={"rate_limit_subject": SCOPE["principal"], "session_id": live.session_id},
        reply={"transport": "socketio", "session_id": live.session_id,
               "socket_id": live.socket_id, "registration_id": live.registration_id})
    assert await registry.exact_route_for_message(message) == route
    message.actor["session_id"] = "another-session"
    with pytest.raises(DataBusExactRouteError, match="exact_ingress_binding_missing"):
        await registry.exact_route_for_message(message)


@pytest.mark.asyncio
@pytest.mark.parametrize("guard", [{"schema": "kdcube.data_bus.exact_route.v1"}, None])
async def test_sse_stream_id_collision_cannot_receive_an_exact_socketio_event(guard):
    from kdcube_ai_app.apps.chat.ingress.sse.chat import Client, SSEHub

    hub = SSEHub(chat_comm=object(), instance_id="synthetic", process_id=1)
    queue = asyncio.Queue()
    client = Client(tenant=SCOPE["tenant"], project=SCOPE["project"], session_id="runtime-a",
                    stream_id="socket-a", queue=queue)
    hub._by_session[hub._client_key(client)] = [client]
    message = {"delivery_binding": guard, "event": "chat_service", "session_id": "runtime-a",
               "target_sid": "socket-a", "data": {"type": "example.answer", "data": {"answer": MARKER},
                   "service": {"tenant": SCOPE["tenant"], "project": SCOPE["project"]}}}
    await hub._on_relay(message)
    assert queue.empty()
    # The existing SSE addressed-event contract continues to work independently.
    message.pop("delivery_binding")
    await hub._on_relay(message)
    assert MARKER in queue.get_nowait()
