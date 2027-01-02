# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A live connection does what its credential names, and a provider's proof of one request opens none."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest
from connection_hub.authenticators.models import AuthenticatedRequest
from socketio.exceptions import ConnectionRefusedError

from kdcube_ai_app.apps.chat.ingress.socketio import chat as socket_chat
from kdcube_ai_app.apps.chat.ingress.socketio.data_bus.publish import DataBusSocketIOIngress
from kdcube_ai_app.apps.chat.ingress.socketio.links import DataBusLinkIngress
from kdcube_ai_app.apps.chat.ingress.socketio.socket_scope import LinkSocketEnds
from kdcube_ai_app.apps.chat.ingress.socketio.tests.test_data_bus_publish import (
    FakeComm, FakeSessionManager, FakeSocketServer, _federated_handler,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.authentication_surface import (
    ConnectionHubAuthenticationSurface, without_request_proofs,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.federated_tokens.data_bus import (
    KNOWS_LINK_TOKENS, FederatedTokenExpired, issue_federated_data_bus_token,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.request_auth import RequestAuthResolver
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.links import DataBusLinkError
from kdcube_ai_app.auth.sessions import RequestContext, UserType

APP, ORIGIN = "task-tracker@1-0", "https://app.example"
link_tokens = pytest.mark.skipif(not KNOWS_LINK_TOKENS, reason="the installed Connection Hub package has no tokens for links")
ENVIRON = {"HTTP_ORIGIN": ORIGIN, "REMOTE_ADDR": "127.0.0.1", "HTTP_USER_AGENT": "t"}


async def _handler(monkeypatch, **token):
    """The real handler, and a token of this use; without one, the wide token of today."""
    handler, grant = await _federated_handler(monkeypatch)
    if token:
        grant = await issue_federated_data_bus_token(
            request=SimpleNamespace(headers={}, client=SimpleNamespace(host="127.0.0.1"), app=handler.app),
            tenant="tenant-a", project="project-a", bundle_id=APP, user_id="reader-1", secret="test-secret",
            **{"allowed_transports": ("data_bus.link",), "link_purposes": ("reading",), **token})

    async def get_session(sid):
        return handler.sio.saved_sessions[sid]
    handler.sio.get_session, handler.sio.gone = get_session, []

    async def disconnect(sid):
        handler.sio.gone.append(sid)
    handler.sio.disconnect = disconnect
    return handler, grant


def test_an_older_connection_hub_package_makes_no_link_token():
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.federated_tokens import data_bus
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(data_bus, "KNOWS_LINK_TOKENS", False)
        with pytest.raises(data_bus.FederatedTokenInvalid):
            asyncio.run(issue_federated_data_bus_token(
                request=None, tenant="t", project="p", bundle_id=APP, user_id="reader-1",
                allowed_transports=("data_bus.link",), link_purposes=("reading",)))


def _connect(handler, token, **other):
    return handler._handle_connect("s1", ENVIRON, {
        "tenant": "tenant-a", "project": "project-a", "bundle_id": APP, "federated_token": token, **other})


@pytest.mark.asyncio
@pytest.mark.parametrize("token", [{}, pytest.param({"link_purposes": ("reading",)}, marks=link_tokens)],
                         ids=["data-bus", "links"])
async def test_an_applications_token_starts_no_chat(monkeypatch, token):
    handler, grant = await _handler(monkeypatch, **token)
    assert await _connect(handler, grant.token) is True

    async def reached(**_):
        raise AssertionError("the chat went on")
    monkeypatch.setattr(socket_chat, "run_gateway_checks", reached)
    monkeypatch.setattr(socket_chat, "get_conversation_status", reached)
    refused = {"ok": False, "status": 403, "error": "transport_not_allowed", "error_type": "transport_not_allowed"}
    event = {"bundle_id": APP, "external_events": [{"type": "user.message", "text": "hi"}]}
    assert await handler._handle_chat_message("s1", event) == refused
    assert await handler._handle_conv_status_subscribe({"conversation_id": "c-1"}, "s1") == refused


@link_tokens
@pytest.mark.asyncio
async def test_a_token_for_links_opens_a_connection_that_hears_and_sends_nothing_else(monkeypatch):
    handler, grant = await _handler(monkeypatch, ttl_seconds=600)
    assert await _connect(handler, grant.token) is True
    meta = handler.sio.saved_sessions["s1"]
    assert (meta["data_bus_scope"]["allowed_transports"], meta["data_bus_scope"]["link_purposes"]) == (
        ["data_bus.link"], ["reading"])
    assert handler.sio.rooms == [] and "data_bus_registration_id" not in meta
    answer = await DataBusSocketIOIngress(app=handler.app).handle_publish(
        sid="s1", socket_session=meta, data={"bundle_id": APP, "messages": [{"subject": "x"}]})
    assert answer["rejected"][0]["error_type"] == "transport_not_allowed"
    await handler._handle_disconnect("s1")
    assert handler._link_ends._waiting == {}

    handler, grant = await _handler(monkeypatch)  # today's token: as before
    assert await _connect(handler, grant.token) is True
    assert handler.sio.rooms and handler.sio.saved_sessions["s1"]["data_bus_registration_id"]


@link_tokens
@pytest.mark.asyncio
async def test_a_refused_token_says_why(monkeypatch):
    handler, grant = await _handler(monkeypatch, ttl_seconds=600)
    with pytest.raises(ConnectionRefusedError) as refused:
        await _connect(handler, grant.token + "x")
    assert refused.value.error_args["message"] == "federated_token_invalid"
    with pytest.raises(ConnectionRefusedError) as refused:
        await _connect(handler, grant.token, bundle_id="another@1-0")
    assert refused.value.error_args["message"] == "federated_token_invalid"
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 700)
    with pytest.raises(ConnectionRefusedError) as refused:
        await _connect(handler, grant.token)
    assert refused.value.error_args["message"] == "federated_token_expired"
    monkeypatch.setattr(time, "time", lambda: now)

    async def away(_session_id):
        raise OSError("the store is away")
    handler.gateway_adapter.gateway.session_manager.get_session_by_id = away
    with pytest.raises(ConnectionRefusedError) as refused:
        await _connect(handler, grant.token)
    assert refused.value.error_args["message"] == "federated_token_unavailable"
    with pytest.raises(FederatedTokenExpired):
        await _handler(monkeypatch, not_after=int(now) - 1)


@pytest.mark.asyncio
async def test_an_idle_connection_ends_with_its_token():
    gone = []

    async def disconnect(sid):
        gone.append(sid)
    ends = LinkSocketEnds(SimpleNamespace(disconnect=disconnect))
    ends.started("over", expires_at=time.time() - 1)
    ends.started("left", expires_at=time.time() - 1)
    ends.stopped("left")
    ends.started("later", expires_at=time.time() + 60)
    await asyncio.sleep(0.05)
    assert gone == ["over"]
    ends.stopped("later")


def _role(*, scope=None, scoped_page=True, purpose="reading", session="session-1", token="right", origin=ORIGIN):
    link = SimpleNamespace(
        tenant="t", project="p", bundle_id=APP, purpose=purpose, scoped_page=scoped_page, card=lambda role: None,
        token_matches=lambda value: value == "right", peer_page=SimpleNamespace(session_id="session-1", user_id="reader-1"))
    ingress = DataBusLinkIngress.__new__(DataBusLinkIngress)
    ingress._allowed_origins = (ORIGIN,)
    return ingress._role({"data_bus_scope": scope, "origin": origin, "bundle_id": APP,
                          "user_session": {"session_id": session, "user_id": "reader-1"}}, link, {"token": token})


def _scope(**other):
    return {"credential_kind": "derived_session", "tenant": "t", "project": "p", "bundle_id": APP,
            "expires_at": int(time.time()) + 60, "allowed_transports": ["data_bus.link"], "link_purposes": ["reading"],
            **other}


def test_the_join_compares_the_token_with_the_link_and_then_the_page_as_ever():
    assert _role(scope=_scope()) == _role(scope=_scope(), scoped_page=False) == _role(scoped_page=False) == "peer"
    for code, how in (
        ("link_purpose_not_allowed", dict(scope=_scope(), purpose="writing")),
        ("link_purpose_not_allowed", dict(scope=_scope(link_purposes=[]))),
        ("federated_token_expired", dict(scope=_scope(expires_at=int(time.time()) - 1))),
        ("link_member_mismatch", dict(scope=_scope(bundle_id="another@1-0"))),
        ("link_member_mismatch", dict(scope=_scope(project="another"))),
        ("link_member_mismatch", dict(scope=_scope(), session="another window's session")),
        ("link_token_invalid", dict(scope=_scope(), token="wrong")),
        ("link_origin_not_allowed", dict(scope=_scope(), origin="https://elsewhere.example")),
        ("link_member_mismatch", dict()),  # an ordinary connection, at a link made for a narrow one
        ("link_member_mismatch", dict(scope=_scope(allowed_transports=["data_bus"]), scoped_page=False)),
    ):
        with pytest.raises(DataBusLinkError) as refused:
            _role(**how)
        assert refused.value.code == code, how


def test_only_the_proof_is_taken_out_of_the_request():
    scope = {"type": "http", "query_string": b"EIO=4",
             "headers": [(b"cookie", b"c=1"), (b"X-Telegram-Init-Data", b"proof"), (b"x-slack-signature", b"s")]}
    left = without_request_proofs(scope)
    assert left == {**scope, "headers": [(b"cookie", b"c=1")]} and len(scope["headers"]) == 3


@pytest.mark.parametrize("name", ["telegram_init_data", "tgWebAppData"])
def test_a_proof_in_an_address_counts_nowhere(name):
    from connection_hub.authenticators.models import RequestEnvelope
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.authentication_surface import (
        _external_auth_summary, _should_attempt_connection_hub,
    )
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.hub.authenticators import _telegram_init_data
    asked = RequestEnvelope.from_dict({"method": "GET", "path": "/", "query": {name: "proof"}})
    assert asked.query[name.lower()] == "proof" and _telegram_init_data(asked) == ""
    assert not _should_attempt_connection_hub(_external_auth_summary(asked))
    sent = RequestEnvelope.from_dict({"method": "GET", "path": "/", "headers": {"X-Telegram-Init-Data": "proof"}})
    assert _telegram_init_data(sent) == "proof" and _should_attempt_connection_hub(_external_auth_summary(sent))


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["header", "address", "auth part"])
async def test_a_providers_proof_opens_no_connection(where):
    sessions, asked = FakeSessionManager(), []
    surface = ConnectionHubAuthenticationSurface(redis=None, pg_pool=None, tenant="t", project="p")

    async def hub(envelope):
        asked.append(envelope)
        return AuthenticatedRequest(
            ok=True, authenticated=True, linked=True, provider="telegram", provider_subject="42",
            actor_user_id="telegram_42", platform_user_id="u-1",
            identity_authority={"actor_user_id": "telegram_42", "platform_user_id": "u-1",
                                "platform_roles": ["kdcube:role:registered"]}).to_dict()

    async def no_card(*_a, **_k):
        return None
    surface._call_connection_hub, surface._try_delegated_platform_bearer = hub, no_card

    async def factory(context, kind, data):
        return await sessions.get_or_create_session(context, kind, data or {"user_id": None})
    resolver = RequestAuthResolver(auth_manager=None, session_factory=factory)
    resolver.install_connection_hub_surface(surface)
    context = RequestContext(client_ip="127.0.0.1", user_agent="t")
    await sessions.get_or_create_session(context, UserType.REGISTERED, {"user_id": "telegram_42"})
    handler = socket_chat.SocketIOChatHandler.__new__(socket_chat.SocketIOChatHandler)
    adapter = SimpleNamespace(gateway=SimpleNamespace(session_manager=sessions), request_auth_resolver=resolver,
                              _extract_context=lambda _request: context)
    handler.app = SimpleNamespace(state=SimpleNamespace(redis_async=None, gateway_adapter=adapter))
    handler.gateway_adapter, handler.allowed_origins = adapter, None
    handler.sio, handler._comm = FakeSocketServer(), FakeComm()
    handler._sid_to_session_id, handler._sid_to_tenant_project = {}, {}
    scope = {"type": "http", "method": "GET", "path": "/socket.io/", "raw_path": b"/socket.io/", "scheme": "http",
             "http_version": "1.1", "client": ("127.0.0.1", 1), "server": ("c", 1),
             "query_string": b"EIO=4" + (b"&telegram_init_data=proof" if where == "address" else b""),
             "headers": [(b"user-agent", b"t"), *([(b"x-telegram-init-data", b"proof")] if where == "header" else [])]}
    auth = {"tenant": "t", "project": "p", "user_session_id": "session-telegram_42",
            **({"telegram_init_data": "proof"} if where == "auth part" else {})}
    assert await handler._handle_connect("s1", {"asgi.scope": scope, "REMOTE_ADDR": "127.0.0.1"}, auth) is False
    assert asked == [] and handler.sio.saved_sessions == {}
