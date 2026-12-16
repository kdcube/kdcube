"""A session id alone never opens that session's event stream.

Socket.IO connect and ``/sse/stream`` take the session to follow from the client
(``user_session_id``). Session ids are not secrets, so each path follows one only
for the caller the connection's own credentials prove: the same user for a session
with a user, and for an anonymous session only the caller it already is.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from kdcube_ai_app.apps.chat.ingress import ingress_core
from kdcube_ai_app.apps.chat.ingress.ingress_core import owned_stream_session
from kdcube_ai_app.apps.chat.ingress.socketio import chat as socket_chat
from kdcube_ai_app.apps.chat.ingress.sse import chat as sse_chat
from kdcube_ai_app.auth.sessions import UserSession, UserType


def _registered(session_id: str, user_id: str) -> UserSession:
    return UserSession(session_id=session_id, user_type=UserType.REGISTERED, fingerprint="fp-" + user_id, user_id=user_id)


def _anonymous(session_id: str) -> UserSession:
    return UserSession(session_id=session_id, user_type=UserType.ANONYMOUS, fingerprint="fp-" + session_id)


ALICE = _registered("alice-session", "alice")
MALLORY = _registered("mallory-session", "mallory")
ANON_A = _anonymous("anon-a")
ANON_B = _anonymous("anon-b")
SESSIONS = {s.session_id: s for s in (ALICE, MALLORY, ANON_A, ANON_B)}
TOKENS = {"alice-token": ALICE, "mallory-token": MALLORY}
# An anonymous caller is its client address and user agent, as for HTTP.
ANONYMOUS_BY_CLIENT = {("10.0.0.1", "ua-a"): ANON_A, ("10.0.0.2", "ua-b"): ANON_B}


@pytest.mark.parametrize(
    ("requested", "caller", "expected"),
    [
        (ALICE, ALICE, ALICE),
        (ALICE, _registered("alice-other-tab", "alice"), ALICE),
        (ALICE, MALLORY, None),
        (ALICE, ANON_A, None),
        (ANON_A, ANON_A, ANON_A),
        (ANON_A, ANON_B, None),
        (ANON_A, ALICE, ALICE),
    ],
    ids=[
        "own-registered", "same-user", "another-user", "anonymous-takes-registered",
        "own-anonymous", "another-anonymous", "signed-in-names-anonymous-follows-own",
    ],
)
def test_owned_stream_session(requested, caller, expected) -> None:
    assert owned_stream_session(requested=requested, caller=caller) is expected


# ---------- Socket.IO connect, through the real handler ----------


class _SessionManager:
    async def get_session_by_id(self, session_id):
        return SESSIONS.get(session_id)


class _Resolver:
    """Stands in for the gateway's request-auth resolver: bearer, else anonymous by client."""

    def __init__(self):
        self.seen_authorization: list[str | None] = []

    async def resolve_session(self, request, context):
        authorization = request.headers.get("authorization")
        self.seen_authorization.append(authorization)
        if authorization:
            return TOKENS.get(authorization.removeprefix("Bearer "), ANON_B)
        return ANONYMOUS_BY_CLIENT[(request.client.host, request.headers.get("user-agent", ""))]


class _SocketServer:
    def __init__(self):
        self.saved = {}
        self.rooms = []

    async def save_session(self, sid, data):
        self.saved[sid] = data

    async def enter_room(self, sid, room):
        self.rooms.append((sid, room))

    async def emit(self, *args, **kwargs):
        return None


class _Comm:
    async def acquire_session_channel(self, session_id, callback, tenant, project):
        return None

    async def release_session_channel(self, session_id, tenant, project):
        return None


async def _noop(*args, **kwargs):
    return None


def _socket_handler():
    resolver = _Resolver()
    adapter = SimpleNamespace(
        gateway=SimpleNamespace(session_manager=_SessionManager()),
        request_auth_resolver=resolver,
        _extract_context=lambda request: SimpleNamespace(),
    )
    handler = socket_chat.SocketIOChatHandler.__new__(socket_chat.SocketIOChatHandler)
    handler.app = SimpleNamespace(state=SimpleNamespace(redis_async=None, gateway_adapter=adapter))
    handler.gateway_adapter = adapter
    handler.allowed_origins = None
    handler.sio = _SocketServer()
    handler._comm = _Comm()
    handler._sid_to_session_id = {}
    handler._sid_to_tenant_project = {}
    handler._session_refcounts = {}
    handler._live_leases = SimpleNamespace(
        lease_seconds=75, start=_noop, stop=_noop, registration_id=lambda sid: None,
    )
    return handler, resolver


def _environ(client=("10.0.0.2", "ua-b"), cookie: str | None = None) -> dict:
    ip, agent = client
    headers = [(b"user-agent", agent.encode())]
    if cookie:
        headers.append((b"cookie", cookie.encode()))
    scope = {
        "type": "http", "method": "GET", "path": "/socket.io/", "raw_path": b"/socket.io/",
        "query_string": b"EIO=4&transport=polling", "headers": headers,
        "client": (ip, 40000), "server": ("chat", 8010), "scheme": "http", "http_version": "1.1",
    }
    environ = {"REMOTE_ADDR": ip, "HTTP_USER_AGENT": agent, "asgi.scope": scope}
    if cookie:
        environ["HTTP_COOKIE"] = cookie
    return environ


def _auth(session_id: str, **extra) -> dict:
    return {"user_session_id": session_id, "tenant": "tenant-a", "project": "project-a", **extra}


async def _connect(environ, auth):
    handler, resolver = _socket_handler()
    ok = await handler._handle_connect("sid-1", environ, auth)
    return ok, handler, resolver


@pytest.mark.asyncio
async def test_socket_a_session_id_alone_does_not_open_a_registered_stream() -> None:
    ok, handler, _ = await _connect(_environ(), _auth("alice-session"))

    assert ok is False
    assert handler.sio.rooms == [] and handler.sio.saved == {}


@pytest.mark.asyncio
async def test_socket_another_users_token_does_not_open_the_stream() -> None:
    ok, handler, resolver = await _connect(_environ(), _auth("alice-session", bearer_token="mallory-token"))

    assert ok is False
    assert handler.sio.rooms == []
    assert resolver.seen_authorization == ["Bearer mallory-token"]


@pytest.mark.asyncio
async def test_socket_an_anonymous_caller_cannot_take_another_anonymous_stream() -> None:
    ok, handler, _ = await _connect(_environ(client=("10.0.0.2", "ua-b")), _auth("anon-a"))

    assert ok is False
    assert handler.sio.rooms == []


@pytest.mark.asyncio
async def test_socket_the_owner_opens_its_own_stream() -> None:
    ok, handler, _ = await _connect(_environ(), _auth("alice-session", bearer_token="alice-token"))

    assert ok is True
    assert handler.sio.rooms == [("sid-1", "alice-session")]
    assert handler.sio.saved["sid-1"]["user_session"]["user_id"] == "alice"


@pytest.mark.asyncio
async def test_socket_an_anonymous_caller_opens_its_own_stream() -> None:
    ok, handler, _ = await _connect(_environ(client=("10.0.0.1", "ua-a")), _auth("anon-a"))

    assert ok is True
    assert handler.sio.rooms == [("sid-1", "anon-a")]


@pytest.mark.asyncio
async def test_socket_a_signed_in_caller_naming_an_anonymous_session_follows_its_own() -> None:
    ok, handler, _ = await _connect(_environ(), _auth("anon-a", bearer_token="alice-token"))

    assert ok is True
    assert handler.sio.rooms == [("sid-1", "alice-session")]


@pytest.mark.asyncio
async def test_socket_without_a_request_scope_is_refused() -> None:
    environ = _environ()
    del environ["asgi.scope"]
    ok, handler, _ = await _connect(environ, _auth("anon-b"))

    assert ok is False
    assert handler.sio.rooms == []


@pytest.mark.asyncio
async def test_socket_caller_tokens_in_the_auth_payload_reach_the_resolver_as_headers(monkeypatch) -> None:
    seen = {}

    class _Adapter:
        def _extract_context(self, request):
            seen["authorization"] = request.headers.get("authorization")
            return SimpleNamespace()

        request_auth_resolver = SimpleNamespace(resolve_session=lambda request, context: _resolved())

    async def _resolved():
        return ALICE

    caller = await ingress_core.resolve_socket_caller_session(
        gateway_adapter=_Adapter(), environ=_environ(), auth={"bearer_token": "alice-token"},
    )

    assert caller is ALICE
    assert seen["authorization"] == "Bearer alice-token"


# ---------- /sse/stream, through the route's own endpoint ----------


def _sse_stream_endpoint(monkeypatch):
    monkeypatch.setattr(sse_chat, "require_auth", lambda *requirements: (lambda: None))
    adapter = SimpleNamespace(gateway=SimpleNamespace(session_manager=_SessionManager()))
    app = SimpleNamespace(state=SimpleNamespace(sse_hub=SimpleNamespace()))
    router = sse_chat.create_sse_router(
        app=app, gateway_adapter=adapter, chat_queue_manager=None, instance_id="i-1",
        redis_url="redis://127.0.0.1:1/0",
    )
    return next(route.endpoint for route in router.routes if route.path == "/stream")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("caller", "requested"),
    [(MALLORY, "alice-session"), (ANON_B, "alice-session"), (ANON_B, "anon-a")],
    ids=["another-user", "anonymous-takes-registered", "another-anonymous"],
)
async def test_sse_stream_refuses_a_session_that_is_not_the_callers(monkeypatch, caller, requested) -> None:
    stream = _sse_stream_endpoint(monkeypatch)

    with pytest.raises(HTTPException) as exc:
        await stream(request=SimpleNamespace(), stream_id="stream-1", session=caller, user_session_id=requested)

    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_sse_stream_lets_the_owner_past_the_ownership_check(monkeypatch) -> None:
    stream = _sse_stream_endpoint(monkeypatch)

    class _Past(Exception):
        pass

    def _context(request, **kwargs):
        raise _Past(kwargs["session"].session_id)

    monkeypatch.setattr(sse_chat, "build_sse_request_context", _context)
    with pytest.raises(_Past) as exc:
        await stream(request=SimpleNamespace(), stream_id="stream-1", session=ALICE, user_session_id="alice-session")

    assert str(exc.value) == "alice-session"


# ---------- what the /sse/stream dependency already enforced on main ----------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("caller", "requested", "status"),
    [(MALLORY, "alice-session", 403), (ANON_B, "alice-session", 401), (ALICE, "anon-a", 401)],
    ids=["another-user", "anonymous-caller", "anonymous-requested"],
)
async def test_the_gateway_dependency_checks_a_query_session_id(caller, requested, status) -> None:
    # The route's require_auth dependency runs this before the handler, so the
    # handler's own check is a second line for /sse/stream; Socket.IO had none.
    from starlette.requests import Request

    from kdcube_ai_app.apps.middleware.gateway import FastAPIGatewayAdapter

    adapter = FastAPIGatewayAdapter.__new__(FastAPIGatewayAdapter)
    adapter.gateway = SimpleNamespace(session_manager=_SessionManager())
    request = Request({
        "type": "http", "method": "GET", "path": "/sse/stream", "headers": [],
        "query_string": f"stream_id=s&user_session_id={requested}".encode(),
    })

    with pytest.raises(HTTPException) as exc:
        await adapter._enforce_user_session_ownership(request, caller)

    assert exc.value.status_code == status
