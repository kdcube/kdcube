import pytest

from kdcube_ai_app.apps.chat.ingress.socketio.origin import socket_origin_allowed


GATEWAY = {"HTTP_HOST": "chat.example:8443", "HTTP_X_FORWARDED_PROTO": "https"}
SAME_ORIGIN = "https://chat.example:8443"
APP_ORIGIN = "https://app.example"


@pytest.mark.parametrize("configured", [None, [], ["*"], [APP_ORIGIN, "*"]])
def test_default_allows_only_the_public_gateway_origin(configured):
    assert socket_origin_allowed(SAME_ORIGIN, GATEWAY, configured)
    assert not socket_origin_allowed(APP_ORIGIN, GATEWAY, configured)
    assert not socket_origin_allowed("null", GATEWAY, configured)


def test_explicit_origins_replace_the_gateway_default():
    assert socket_origin_allowed(APP_ORIGIN, GATEWAY, [APP_ORIGIN])
    assert not socket_origin_allowed(SAME_ORIGIN, GATEWAY, [APP_ORIGIN])


@pytest.mark.parametrize("configured", [None, ["*"], [APP_ORIGIN]])
def test_handshake_without_origin_can_continue_to_authentication(configured):
    assert socket_origin_allowed(None, GATEWAY, configured)


def test_direct_tls_uses_the_websocket_scheme():
    environ = {"HTTP_HOST": "chat.example:8443", "asgi.scope": {"scheme": "wss"}}
    assert socket_origin_allowed(SAME_ORIGIN, environ, [])


def test_public_origin_requires_the_gateway_host():
    assert not socket_origin_allowed(SAME_ORIGIN, {"HTTP_X_FORWARDED_PROTO": "https"}, [])


@pytest.mark.parametrize("configured", [None, [], ["*"], [APP_ORIGIN]])
def test_engineio_handshake_and_connect_share_the_policy(configured):
    import engineio
    from kdcube_ai_app.apps.chat.ingress.socketio.chat import SocketIOChatHandler

    handler = SocketIOChatHandler.__new__(SocketIOChatHandler)
    handler.allowed_origins = configured
    transport = engineio.AsyncServer(cors_allowed_origins=handler._origin_allowed)
    for origin in (SAME_ORIGIN, APP_ORIGIN, "https://evil.example", "null"):
        environ = dict(GATEWAY, HTTP_ORIGIN=origin)
        assert (origin in transport._cors_allowed_origins(environ)) == handler._origin_allowed(origin, environ)


@pytest.mark.asyncio
async def test_connect_rejects_cross_site_before_authentication(monkeypatch):
    from kdcube_ai_app.apps.chat.ingress.socketio.chat import SocketIOChatHandler

    handler = SocketIOChatHandler.__new__(SocketIOChatHandler)
    handler.allowed_origins = ["*"]

    def authentication_started(*args):
        raise RuntimeError("authentication started")

    from kdcube_ai_app.apps.chat.ingress.socketio import chat
    monkeypatch.setattr(chat, "build_ws_connect_request_context", authentication_started)
    assert await handler._handle_connect("sid", dict(GATEWAY, HTTP_ORIGIN=APP_ORIGIN), None) is False
    with pytest.raises(RuntimeError, match="authentication started"):
        await handler._handle_connect("sid", dict(GATEWAY, HTTP_ORIGIN=SAME_ORIGIN), None)


def test_forwarded_host_cannot_change_the_gateway_origin():
    environ = dict(GATEWAY, HTTP_X_FORWARDED_HOST="evil.example")
    assert not socket_origin_allowed("https://evil.example", environ, None)
