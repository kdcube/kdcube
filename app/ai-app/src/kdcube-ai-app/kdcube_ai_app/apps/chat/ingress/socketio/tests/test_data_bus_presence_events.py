"""P13: presence changes reach the app as one transient event, stored nowhere.

When the app sets ``data_bus.presence_events: true`` and the transient gate
(``platform.services.ingress.service.data_bus_transient.enabled``) is on,
ingress publishes exactly one ``data_bus.presence.changed``
``{principal, state, at}`` on ``kdcube:data-bus:{tenant}:{project}:{bundle}:live``:

- ``state: "registered"`` when a delegated-Card live session is registered at
  connect (``SocketIOChatHandler._handle_connect``);
- ``state: "unregistered"`` when that socket's lease task ends
  (``DataBusSocketLeases._renew``'s ``finally``), on a clean stop and on a
  refused renewal alike.

No stream entry or key holds the event. With the property absent, or the gate
off, nothing is published. The 1 s delivery bound across replicas is the
``stack`` placeholder in ``test_two_lanes_stack.py``.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from kdcube_ai_app.apps.chat.ingress.socketio import live_lease
from kdcube_ai_app.apps.chat.ingress.socketio.live_lease import DataBusSocketLeases
from kdcube_ai_app.apps.chat.ingress.socketio.tests.test_data_bus_publish import FakeRedis, _delegated_handler
from kdcube_ai_app.apps.chat.ingress.socketio.tests.test_live_lease import server
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.live_sessions import DataBusLiveSession
from kdcube_ai_app.apps.chat.sdk.runtime.tests.data_bus.two_lanes_support import (  # noqa: F401
    app_props,
    descriptor,
    live_channel,
    presence_events,
    services,
)

GATE_ON = services(ingress={"data_bus_transient": {"enabled": True}})
PRESENCE_ON = {"data_bus": {"presence_events": True}}


class PublishingRedis(FakeRedis):
    def __init__(self):
        super().__init__()
        self.published: list[tuple[str, str]] = []

    async def publish(self, channel, value):
        self.published.append((channel, value))
        return 1

    async def set(self, key, value, **kwargs):
        self.values[key] = value
        return True


async def _card_connect(monkeypatch):
    handler, _ = await _delegated_handler()
    redis = PublishingRedis()
    handler.app.state.redis_async = redis
    resource = ("https://board.example/api/integrations/bundles/tenant-a/project-a/"
                "task-tracker@1-0/public/mcp/problem_board")
    ok = await handler._handle_connect(
        "socket-card-1",
        {"HTTP_ORIGIN": "https://app.example", "REMOTE_ADDR": "127.0.0.1", "HTTP_USER_AGENT": "pytest"},
        {"tenant": "tenant-a", "project": "project-a", "bundle_id": "task-tracker@1-0",
         "delegated_bearer_token": "card-bearer-secret", "delegated_resource": resource,
         "client_role": "service"},
    )
    assert ok is True
    return redis


def _nothing_stored(redis: PublishingRedis) -> None:
    assert not any(redis.streams.values()), "no stream entry holds a presence event"
    assert not any("presence" in str(value) for value in redis.values.values()), "no key holds it"


@pytest.mark.asyncio
async def test_p13_a_card_socket_registering_publishes_one_registered_event(monkeypatch, descriptor):
    """P13: the board learns a relay came online from one live event, not by polling."""
    descriptor(GATE_ON, component="ingress")
    app_props(monkeypatch, {"task-tracker@1-0": PRESENCE_ON})
    before = int(time.time())
    redis = await _card_connect(monkeypatch)
    events = presence_events(redis.published, live_channel("tenant-a", "project-a", "task-tracker@1-0"))
    assert len(events) == 1, redis.published
    assert events[0]["principal"] == "card:worker-card-a"
    assert events[0]["state"] == "registered"
    assert type(events[0]["at"]) is int and before <= events[0]["at"] <= int(time.time())
    _nothing_stored(redis)


@pytest.mark.asyncio
@pytest.mark.parametrize("props,tree", [({}, GATE_ON), (PRESENCE_ON, {})],
                         ids=["property_absent", "transient_gate_off"])
async def test_p13_nothing_is_published_without_the_property_and_the_gate(monkeypatch, descriptor, props, tree):
    descriptor(tree, component="ingress")
    app_props(monkeypatch, {"task-tracker@1-0": props})
    redis = await _card_connect(monkeypatch)
    assert not presence_events(redis.published, live_channel("tenant-a", "project-a", "task-tracker@1-0"))


async def _lease_ends(monkeypatch, *, how: str) -> PublishingRedis:
    async def no_sleep(interval):
        return None

    monkeypatch.setattr(live_lease.asyncio, "sleep", no_sleep)
    sio, socket = server()
    redis = PublishingRedis()
    if how == "clean_stop":
        socket.check_ping_timeout.side_effect = [True, False]
        renewals = [True]
    else:
        socket.check_ping_timeout.side_effect = [True]
        renewals = [False]
    leases = DataBusSocketLeases(sio)
    session = DataBusLiveSession("card:relay", "session", "sid", int(time.time()) + 3600, "generation")
    registry = SimpleNamespace(renew=AsyncMock(side_effect=renewals), unregister=AsyncMock(), redis=redis)
    leases._tasks["sid"] = asyncio.current_task()
    leases._sessions["sid"] = session
    await leases._renew(registry=registry, session=session, tenant="tenant", project="project", bundle_id="bundle")
    return redis


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["clean_stop", "refused_renewal"])
async def test_p13_the_lease_task_ending_publishes_one_unregistered_event(monkeypatch, descriptor, how):
    """P13: the board learns a relay went away when its lease task ends, however it ends."""
    descriptor(GATE_ON, component="ingress")
    app_props(monkeypatch, {"bundle": PRESENCE_ON})
    redis = await _lease_ends(monkeypatch, how=how)
    events = presence_events(redis.published, live_channel("tenant", "project", "bundle"))
    assert len(events) == 1, redis.published
    assert events[0]["principal"] == "card:relay" and events[0]["state"] == "unregistered"
    assert type(events[0]["at"]) is int
    _nothing_stored(redis)


@pytest.mark.asyncio
async def test_p13_the_lease_task_ending_publishes_nothing_without_the_property(monkeypatch, descriptor):
    descriptor(GATE_ON, component="ingress")
    app_props(monkeypatch, {"bundle": {}})
    redis = await _lease_ends(monkeypatch, how="clean_stop")
    assert not presence_events(redis.published, live_channel("tenant", "project", "bundle"))
