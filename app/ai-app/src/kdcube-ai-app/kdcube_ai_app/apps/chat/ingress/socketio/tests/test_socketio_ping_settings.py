"""P10 (unit half): a half-open relay shows as gone within 30 s once the ping is 10 s and 10 s.

The descriptor ``platform.services.ingress.service.socketio.ping_interval_seconds``
and ``ping_timeout_seconds`` reach ``socketio.AsyncServer``. With 10 s and 10 s,
Engine.IO notices a half-open socket in about 20 s, and even if nothing
unregisters it, its routing lease (three transport cycles) lapses within 30 s,
so ``connected_many`` drops it. The defaults stay Engine.IO's 25 s and 20 s
(a 75 s lease). The network-cut run itself is the ``stack`` placeholder in
``test_two_lanes_stack.py``.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.ingress.socketio import chat as socket_chat
from kdcube_ai_app.apps.chat.ingress.socketio.live_lease import DataBusSocketLeases
from kdcube_ai_app.apps.chat.sdk.runtime.tests.data_bus.two_lanes_support import descriptor, services  # noqa: F401


def _server(monkeypatch):
    built = {}

    class _Server:
        def __init__(self, **kwargs):
            built.update(kwargs)
            self.eio = SimpleNamespace(ping_interval=kwargs.get("ping_interval", 25),
                                       ping_timeout=kwargs.get("ping_timeout", 20))

    monkeypatch.setattr(socket_chat.socketio, "AsyncRedisManager", lambda *args, **kwargs: object())
    monkeypatch.setattr(socket_chat.socketio, "AsyncServer", _Server)
    handler = socket_chat.SocketIOChatHandler.__new__(socket_chat.SocketIOChatHandler)
    handler.redis_url = "redis://127.0.0.1:1/0"
    handler.allowed_origins = ["https://app.example"]
    return handler._create_socketio_server(), built


def test_p10_configured_ping_reaches_the_socketio_server_and_bounds_the_lease(monkeypatch, descriptor):
    """P10: with ping 10 s and 10 s, a half-open socket's routing lease lapses within 30 s."""
    descriptor(services(ingress={"socketio": {"ping_interval_seconds": 10, "ping_timeout_seconds": 10}}),
               component="ingress")
    sio, built = _server(monkeypatch)
    assert sio is not None
    assert built.get("ping_interval") == 10 and built.get("ping_timeout") == 10
    assert DataBusSocketLeases(sio).lease_seconds <= 30


def test_p10_stock_descriptor_keeps_engineio_defaults(monkeypatch, descriptor):
    """P10: nothing changes until an environment's descriptor sets the ping."""
    descriptor({}, component="ingress")
    sio, built = _server(monkeypatch)
    assert built.get("ping_interval", 25) == 25 and built.get("ping_timeout", 20) == 20
    assert DataBusSocketLeases(sio).lease_seconds == 75


def test_p10_the_environment_does_not_set_the_ping(monkeypatch, descriptor):
    for name in ("PING_INTERVAL", "SOCKETIO_PING_INTERVAL", "ENGINEIO_PING_INTERVAL"):
        monkeypatch.setenv(name, "1")
    descriptor(services(ingress={"socketio": {"ping_interval_seconds": 10, "ping_timeout_seconds": 10}}),
               component="ingress")
    _, built = _server(monkeypatch)
    assert built.get("ping_interval") == 10
