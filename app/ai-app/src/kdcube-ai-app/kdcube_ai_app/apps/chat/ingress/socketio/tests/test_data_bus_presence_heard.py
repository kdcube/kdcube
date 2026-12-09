"""P13 and P14 (unit half): the board hears which relays are online from batches, stored nowhere.

When the app sets ``data_bus.presence_heard: true`` and the transient gate
(``platform.services.ingress.service.data_bus_transient.enabled``) is on, each
ingress replica publishes, every ``heard_seconds``
(``platform.services.ingress.service.data_bus_presence.heard_seconds``,
default 5), one ``data_bus.presence.heard`` ``{principals: [...], at}`` per
opted-in app on ``kdcube:data-bus:{tenant}:{project}:{bundle}:live``. A batch
names every delegated principal whose socket on that replica is healthy now:
its lease is held (``DataBusSocketLeases``) and its last pong is within the
ping interval plus 1 s. Silence means gone: there is no goodbye event and no
sweep.

The replica's loop is ``DataBusSocketLeases.run_heard(redis=...)`` and one
pass of it is ``DataBusSocketLeases.publish_heard(redis=...)``. Engine.IO
records no pong time: it sets ``last_ping`` when it sends a ping and clears it
when the pong arrives, so these checks move ``last_ping`` back. The hard kill
of a real replica is the ``stack`` placeholder in ``test_two_lanes_stack.py``.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from kdcube_ai_app.apps.chat.ingress.socketio import live_lease
from kdcube_ai_app.apps.chat.ingress.socketio.live_lease import DataBusSocketLeases
from kdcube_ai_app.apps.chat.ingress.socketio.tests.test_data_bus_publish import FakeRedis
from kdcube_ai_app.apps.chat.sdk import config_scopes
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.live_sessions import DataBusLiveSession
from kdcube_ai_app.apps.chat.sdk.runtime.tests.data_bus.two_lanes_support import (  # noqa: F401
    app_props,
    descriptor,
    live_channel,
    merge,
    presence_events,
    services,
)

TENANT, PROJECT, APP, OTHER = "tenant-a", "project-a", "task-tracker@1-0", "notes@1-0"
PING = 10
GATE_ON = services(ingress={"data_bus_transient": {"enabled": True}})
EVERY_SECOND = merge(GATE_ON, services(ingress={"data_bus_presence": {"heard_seconds": 1}}))
HEARD_ON = {"data_bus": {"presence_heard": True}}


class PublishingRedis(FakeRedis):
    def __init__(self):
        super().__init__()
        self.published: list[tuple[str, str]] = []

    async def publish(self, channel, value):
        self.published.append((channel, value))
        return 1


class Replica:
    """One ingress replica's lease tasks over Engine.IO sockets it holds (ping 10 s and 10 s)."""

    def __init__(self, redis: PublishingRedis):
        self.sockets: dict[str, SimpleNamespace] = {}
        self.sio = SimpleNamespace(
            manager=SimpleNamespace(is_connected=lambda sid, namespace="/": sid in self.sockets,
                                    eio_sid_from_sid=lambda sid, namespace="/": f"eio-{sid}"),
            eio=SimpleNamespace(ping_interval=PING, ping_timeout=PING, sockets={}),
            disconnect=AsyncMock())
        self.leases = DataBusSocketLeases(self.sio)
        self.registry = SimpleNamespace(renew=AsyncMock(return_value=True), unregister=AsyncMock(), redis=redis)

    async def connect(self, principal: str, bundle_id: str = APP) -> SimpleNamespace:
        sid = f"sid-{uuid.uuid4().hex[:8]}"
        socket = SimpleNamespace(connected=True, closed=False, closing=False, last_ping=None,
                                 check_ping_timeout=AsyncMock(return_value=True))
        self.sockets[sid] = socket
        self.sio.eio.sockets[f"eio-{sid}"] = socket
        session = DataBusLiveSession(principal, f"session-{sid}", sid, int(time.time()) + 3600, f"reg-{sid}")
        await self.leases.start(registry=self.registry, session=session, tenant=TENANT, project=PROJECT,
                                bundle_id=bundle_id)
        return socket


def _batches(redis: PublishingRedis, bundle_id: str = APP, since: int = 0) -> list[dict]:
    return presence_events(redis.published[since:], live_channel(TENANT, PROJECT, bundle_id))


def _nothing_stored(redis: PublishingRedis) -> None:
    assert not any(redis.streams.values()), "no stream entry holds a presence batch"
    assert not any("card:relay" in str(value) for value in redis.values.values()), "no key holds it"


async def _until(predicate, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return predicate()


@pytest.fixture
async def replicas():
    made: list[Replica] = []
    tasks: list[asyncio.Task] = []
    yield made, tasks
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    for replica in made:
        await replica.leases.stop_all()


def test_p13_the_period_is_the_descriptor_setting_and_defaults_to_5_s(descriptor):
    """P13: the batch period comes from the ingress descriptor, 5 s unless an environment sets it."""
    assert descriptor({}, component="ingress").PLATFORM.SERVICE.DATA_BUS_PRESENCE.heard_seconds == 5
    configured = descriptor(services(ingress={"data_bus_presence": {"heard_seconds": 2}}), component="ingress")
    assert configured.PLATFORM.SERVICE.DATA_BUS_PRESENCE.heard_seconds == 2
    for malformed in (0, -1, "5"):
        with pytest.raises(ValueError):
            config_scopes.DataBusPresenceConfig.model_validate({"heard_seconds": malformed})


@pytest.mark.asyncio
async def test_p13_a_healthy_principal_is_heard_in_every_batch(monkeypatch, descriptor, replicas):
    """P13: every period, one batch per opted-in app names each healthy relay; another app hears nothing."""
    descriptor(EVERY_SECOND, component="ingress")
    app_props(monkeypatch, {APP: HEARD_ON, OTHER: {}})
    redis = PublishingRedis()
    replica = Replica(redis)
    replicas[0].append(replica)
    await replica.connect("card:relay-a")
    await replica.connect("card:relay-b")
    await replica.connect("card:relay-c", OTHER)
    before = int(time.time())
    replicas[1].append(asyncio.create_task(replica.leases.run_heard(redis=redis)))
    await asyncio.sleep(3.5)
    batches = _batches(redis)
    assert 3 <= len(batches) <= 4, f"one batch per second for 3.5 s, not one per principal: {len(batches)}"
    for batch in batches:
        assert sorted(batch["principals"]) == ["card:relay-a", "card:relay-b"], batch
        assert type(batch["at"]) is int and before <= batch["at"] <= int(time.time())
    assert _batches(redis, OTHER) == [], "an app without the property hears nothing"
    _nothing_stored(redis)


@pytest.mark.asyncio
async def test_p13_a_socket_whose_last_pong_is_stale_leaves_the_batches(monkeypatch, descriptor, replicas):
    """P13: a relay whose network is cut stops being heard once its last pong is older than the ping interval
    plus 1 s, before Engine.IO's own timeout (held healthy here) would notice."""
    descriptor(GATE_ON, component="ingress")
    app_props(monkeypatch, {APP: HEARD_ON})
    redis = PublishingRedis()
    replica = Replica(redis)
    replicas[0].append(replica)
    await replica.connect("card:relay-a")
    cut = await replica.connect("card:relay-b")
    await replica.leases.publish_heard(redis=redis)
    assert sorted(_batches(redis)[-1]["principals"]) == ["card:relay-a", "card:relay-b"]
    cut.last_ping = time.time() - (PING + 2)      # a ping went out 12 s ago and no pong came back
    await replica.leases.publish_heard(redis=redis)
    assert _batches(redis)[-1]["principals"] == ["card:relay-a"]
    _nothing_stored(redis)


@pytest.mark.asyncio
async def test_p13_an_opted_in_app_with_no_healthy_socket_still_gets_an_empty_batch_every_period(
        monkeypatch, descriptor, replicas):
    """P13: each period, every opted-in app of the replica's tenant and project gets a batch, ``principals: []``
    when none of its sockets on this replica is healthy. The board uses the batches as its clock, so the last
    relay leaving shows as an empty batch rather than as silence."""
    for name in ("TENANT_ID", "PROJECT_ID"):
        monkeypatch.delenv(name, raising=False)
    descriptor(merge(EVERY_SECOND, {"context": {"tenant": TENANT, "project": PROJECT}}), component="ingress")
    app_props(monkeypatch, {APP: HEARD_ON, OTHER: {}})

    async def registered_apps(_redis, tenant, project):
        assert (tenant, project) == (TENANT, PROJECT)
        return SimpleNamespace(bundles={APP: object(), OTHER: object()})

    monkeypatch.setattr(live_lease, "load_registry", registered_apps)
    redis = PublishingRedis()
    replica = Replica(redis)
    replicas[0].append(replica)
    replicas[1].append(asyncio.create_task(replica.leases.run_heard(redis=redis)))
    await asyncio.sleep(2.5)
    batches = _batches(redis)
    assert 2 <= len(batches) <= 3, f"one batch per second with no socket at all: {len(batches)}"
    assert all(batch["principals"] == [] for batch in batches), batches
    assert _batches(redis, OTHER) == [], "an app without the property hears nothing, empty or not"

    cut = await replica.connect("card:relay-a")
    mark = len(redis.published)
    assert await _until(lambda: any(b["principals"] == ["card:relay-a"] for b in _batches(redis, since=mark)), 1.5)
    cut.last_ping = time.time() - (PING + 2)      # the last relay goes quiet
    mark = len(redis.published)
    assert await _until(lambda: any(b["principals"] == [] for b in _batches(redis, since=mark)), 1.5), \
        "the last relay leaving arrives as an empty batch"
    _nothing_stored(redis)


@pytest.mark.asyncio
@pytest.mark.parametrize("props,tree", [({}, GATE_ON), (HEARD_ON, {})], ids=["property_absent", "transient_gate_off"])
async def test_p13_nothing_is_published_without_the_property_and_the_gate(monkeypatch, descriptor, replicas, props, tree):
    descriptor(tree, component="ingress")
    app_props(monkeypatch, {APP: props})
    redis = PublishingRedis()
    replica = Replica(redis)
    replicas[0].append(replica)
    await replica.connect("card:relay-a")
    await replica.leases.publish_heard(redis=redis)
    assert redis.published == []


@pytest.mark.asyncio
async def test_p14_a_replica_killed_hard_falls_silent_and_the_relay_is_heard_where_it_reconnects(
        monkeypatch, descriptor, replicas):
    """P14: a replica that dies sends no goodbye; its relays simply stop being heard, and a relay that reconnects
    to another replica is in that replica's next batch."""
    descriptor(EVERY_SECOND, component="ingress")
    app_props(monkeypatch, {APP: HEARD_ON})
    redis = PublishingRedis()
    first, second = Replica(redis), Replica(redis)
    replicas[0].extend([first, second])
    await first.connect("card:relay-a")
    killed = asyncio.create_task(first.leases.run_heard(redis=redis))
    replicas[1].extend([killed, asyncio.create_task(second.leases.run_heard(redis=redis))])
    assert await _until(lambda: any("card:relay-a" in b["principals"] for b in _batches(redis)), 1.5)

    killed.cancel()                                # the process is gone: no goodbye, no cleanup
    await asyncio.gather(killed, return_exceptions=True)
    mark = len(redis.published)
    await asyncio.sleep(2.2)
    assert not any("card:relay-a" in b["principals"] for b in _batches(redis, since=mark)), \
        "after the kill nobody hears the relay"

    mark = len(redis.published)
    reconnected = time.monotonic()
    await second.connect("card:relay-a")
    assert await _until(lambda: any("card:relay-a" in b["principals"] for b in _batches(redis, since=mark)), 1.5), \
        "the relay is in the surviving replica's next batch"
    assert time.monotonic() - reconnected <= 1.5
    _nothing_stored(redis)


@pytest.mark.asyncio
async def test_the_socketio_handler_runs_the_heard_loop_between_start_and_stop(descriptor):
    """The ingress handler starts this replica's presence loop on start and cancels it on stop."""
    from kdcube_ai_app.apps.chat.ingress.socketio.chat import SocketIOChatHandler

    descriptor({}, component="ingress")
    redis = PublishingRedis()
    leases = DataBusSocketLeases(SimpleNamespace(eio=SimpleNamespace(ping_interval=PING, ping_timeout=PING)))
    holder = SimpleNamespace(sio=object(), app=SimpleNamespace(state=SimpleNamespace(redis_async=redis)),
                             _live_leases=leases, _listener_started=False, _stopping=False,
                             _exact_delivery_stopped=False, _exact_live_delivery=None)
    await SocketIOChatHandler.start(holder)
    task = holder._presence_heard_task
    assert not task.done()
    await SocketIOChatHandler.start(holder)
    assert holder._presence_heard_task is task, "a second start does not run a second loop"
    await SocketIOChatHandler.stop(holder)
    assert task.cancelled() and holder._presence_heard_task is None
    assert redis.published == [], "the transient gate is off in a stock descriptor"
