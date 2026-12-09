"""P15: an ingress presence batch reaches the app's transient handler once, across two proc replicas.

The real ingress pass (``DataBusSocketLeases.publish_heard``) publishes one
``data_bus.presence.heard`` batch on the app's live channel, with a fresh
``message_id``. Two ``DataBusBundleWorker`` instances (two proc replicas)
subscribe; the app's ``@data_bus_handler(subject="data_bus.presence.heard",
delivery="transient")`` receives a ``DataBusMessage`` with that subject and
the batch's ``payload`` (``principals``, ``at``) exactly once. Nothing is
stored but the 60 s run marker. Redis is ``W812_LEASE_TEST_REDIS_PORT``,
database 15, skipped without it.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from kdcube_ai_app.apps.chat.ingress.socketio.live_lease import DataBusSocketLeases
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus import worker as workers
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.live_sessions import DataBusLiveSession
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.types import DataBusHandlerSpec, data_bus_stream_key
from kdcube_ai_app.apps.chat.sdk.runtime.tests.data_bus.test_transient_lane_redis import _patch_invocation
from kdcube_ai_app.apps.chat.sdk.runtime.tests.data_bus.two_lanes_support import (  # noqa: F401
    app_props,
    descriptor,
    dump_redis,
    live_channel,
    merge,
    redis_db,
    redis_url,
    services,
)
from kdcube_ai_app.infra.plugin.bundle_registry import BundleSpec

PROJECT, BUNDLE = "project-a", "board@1-0"
SUBJECT = "data_bus.presence.heard"
GATES_ON = merge(services(ingress={"data_bus_transient": {"enabled": True}}),
                 services(proc={"data_bus_transient": {"enabled": True}}))


class _App:
    def __init__(self):
        self.heard: list[tuple[str, str, dict]] = []

    async def on_heard(self, ctx, message):
        self.heard.append((message.subject, message.message_id, dict(message.payload)))
        return None


async def _ingress_replica_with(tenant: str, principal: str) -> DataBusSocketLeases:
    """One ingress replica holding one healthy socket for ``principal`` on the app."""
    sid = f"sid-{uuid.uuid4().hex[:8]}"
    socket = SimpleNamespace(connected=True, closed=False, closing=False, last_ping=None,
                             check_ping_timeout=AsyncMock(return_value=True))
    sio = SimpleNamespace(
        manager=SimpleNamespace(is_connected=lambda s, namespace="/": s == sid,
                                eio_sid_from_sid=lambda s, namespace="/": f"eio-{s}"),
        eio=SimpleNamespace(ping_interval=10, ping_timeout=10, sockets={f"eio-{sid}": socket}),
        disconnect=AsyncMock())
    leases = DataBusSocketLeases(sio)
    registry = SimpleNamespace(renew=AsyncMock(return_value=True), unregister=AsyncMock(), redis=None)
    session = DataBusLiveSession(principal, f"session-{sid}", sid, int(time.time()) + 3600, f"reg-{sid}")
    await leases.start(registry=registry, session=session, tenant=tenant, project=PROJECT, bundle_id=BUNDLE)
    return leases


async def _until(predicate, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await predicate():
            return True
        await asyncio.sleep(0.05)
    return await predicate()


@pytest.mark.asyncio
async def test_p15_a_presence_batch_reaches_the_transient_handler_once_across_two_proc_replicas(
        redis_db, descriptor, monkeypatch):
    redis, tags = redis_db
    tag = uuid.uuid4().hex
    tags.append(tag)
    tenant = f"t-{tag}"
    descriptor(GATES_ON, component="proc")
    app_props(monkeypatch, {BUNDLE: {"data_bus": {"presence_heard": True, "transient_subjects": [SUBJECT]}}})
    app = _App()
    _patch_invocation(monkeypatch, app)
    specs = {SUBJECT: DataBusHandlerSpec(method_name="on_heard", subject=SUBJECT, delivery="transient")}
    replicas = [workers.DataBusBundleWorker(
        redis=redis, redis_url=redis_url(), tenant=tenant, project=PROJECT, bundle_id=BUNDLE,
        bundle_spec=BundleSpec(id=BUNDLE, path="/bundles/board", module="entrypoint"),
        bundle_config=object(), handler_specs=specs, instance_id=f"proc-{n}") for n in range(2)]
    tasks = [asyncio.create_task(replica.run()) for replica in replicas]
    channel = live_channel(tenant, PROJECT, BUNDLE)
    leases = None
    try:
        async def subscribed():
            return dict(await redis.pubsub_numsub(channel)).get(channel.encode(), 0) >= 2

        assert await _until(subscribed, 10), "each proc replica subscribes to the app's live channel"
        descriptor(GATES_ON, component="ingress")
        leases = await _ingress_replica_with(tenant, "card:relay-a")
        assert await leases.publish_heard(redis=redis) == 1

        async def ran():
            return len(app.heard) >= 1

        assert await _until(ran, 10)
        await asyncio.sleep(0.5)                       # a second run would arrive by now
        assert len(app.heard) == 1, f"one batch, one handler run across two proc replicas: {app.heard}"
        subject, message_id, payload = app.heard[0]
        assert subject == SUBJECT
        assert message_id.startswith("presence_"), "the batch carries its own message id"
        assert payload["principals"] == ["card:relay-a"]
        assert type(payload["at"]) is int
        messages_key = data_bus_stream_key(tenant=tenant, project=PROJECT, bundle_id=BUNDLE, kind="messages")
        assert await redis.xlen(messages_key) == 0, "no stream entry for a presence batch"
        stored = await dump_redis(redis, f"*{tag}*")
        assert not any("relay-a" in repr(value) for value in stored.values()), "no key holds the batch"
        assert [key for key in stored if key.endswith(f":live-run:{message_id}")], "the run marker exists"
    finally:
        if leases is not None:
            await leases.stop_all()
        for replica in replicas:
            replica.stop()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
