"""P10 (unit half): a half-open relay shows as gone within 30 s once the ping is 10 s and 10 s.

The descriptor ``platform.services.ingress.service.socketio.ping_interval_seconds``
and ``ping_timeout_seconds`` reach ``socketio.AsyncServer``. With 10 s and 10 s,
Engine.IO notices a half-open socket in about 20 s, and even if nothing
unregisters it, its routing lease (three transport cycles) lapses within 30 s,
so ``connected_many`` drops it. The defaults stay Engine.IO's 25 s and 20 s
(a 75 s lease). The network-cut run itself is the ``stack`` placeholder in
``test_two_lanes_stack.py``.

Renewal also needs a recent pong: ``DataBusSocketLeases._transport_refusal_reason``
refuses with ``pong_stale`` once the socket's last pong is older than the ping
interval plus 1 s, so the lease task stops renewing and unregisters the socket
well before Engine.IO's own interval-plus-timeout check. Engine.IO records no
pong time; it sets ``last_ping`` when a ping goes out and clears it when the
pong arrives, so these checks move ``last_ping`` back.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from kdcube_ai_app.apps.chat.ingress.socketio import chat as socket_chat
from kdcube_ai_app.apps.chat.ingress.socketio import live_lease
from kdcube_ai_app.apps.chat.ingress.socketio.live_lease import DataBusSocketLeases
from kdcube_ai_app.apps.chat.ingress.socketio.tests.test_live_lease import server
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.live_sessions import DataBusLiveSession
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


def _transport(last_ping):
    """A socket on ping 10 s and 10 s whose Engine.IO timeout check still says healthy."""
    sio, socket = server()
    sio.eio.ping_interval = sio.eio.ping_timeout = 10
    socket.last_ping = last_ping
    return sio, socket


@pytest.mark.asyncio
async def test_p10_a_socket_whose_last_pong_is_stale_is_refused_renewal():
    """P10: renewal is refused 11 s after the last pong (ping interval plus 1 s), not 20 s as Engine.IO allows."""
    for fresh in (None, time.time() - 0.2):       # pong received; a ping just sent
        sio, _ = _transport(fresh)
        assert await DataBusSocketLeases(sio)._transport_refusal_reason("sid") is None, fresh
    sio, _ = _transport(time.time() - 12)          # a ping went out 12 s ago and no pong came back
    assert await DataBusSocketLeases(sio)._transport_refusal_reason("sid") == "pong_stale"


@pytest.mark.asyncio
async def test_p10_a_stale_pong_stops_renewal_and_unregisters_the_socket(monkeypatch):
    """P10: the lease task stops at a stale pong, renews nothing more and removes the routing registration."""
    real_sleep = asyncio.sleep

    async def tick(_seconds):
        await real_sleep(0)

    monkeypatch.setattr(live_lease.asyncio, "sleep", tick)
    sio, _ = _transport(time.time() - 12)
    leases = DataBusSocketLeases(sio)
    registry = SimpleNamespace(renew=AsyncMock(return_value=True), unregister=AsyncMock(), redis=None)
    session = DataBusLiveSession("card:relay", "session", "sid", int(time.time()) + 3600, "reg-1")
    await leases.start(registry=registry, session=session, tenant="tenant", project="project", bundle_id="bundle")
    done, _ = await asyncio.wait({leases._tasks["sid"]}, timeout=1.0)
    if not done:
        await leases.stop_all()
    assert done, "the lease task stops for a socket whose last pong is stale"
    registry.renew.assert_not_awaited()
    registry.unregister.assert_awaited_once_with(socket_id="sid", registration_id="reg-1")
