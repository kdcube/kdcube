"""P7 (end to end): a transient subject stores nothing and its handler runs once, across three proc replicas.

Three ``DataBusBundleWorker`` instances (three proc replicas of one app)
subscribe to the app's live channel; real ingress publishes 100 transient
messages; the handlers run 100 times in total (the ``SET NX EX 60`` dedupe per
message id lets one replica run each), with no stream entry, no result record
and no key holding a payload. A durable subject of the same app still writes
its stream entry and its result record as today. The app's handler code is a
double; the worker's real invocation path runs it. Redis is
``W812_LEASE_TEST_REDIS_PORT``, database 15, skipped without it.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.ingress.socketio.data_bus import publish as pub
from kdcube_ai_app.apps.chat.ingress.socketio.data_bus.publish import DataBusSocketIOIngress
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus import worker as workers
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.policy import DataBusPublishLimit, DataBusSettings
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.types import DataBusHandlerSpec, data_bus_stream_key
from kdcube_ai_app.apps.chat.sdk.runtime.tests.data_bus.two_lanes_support import (  # noqa: F401
    app_props,
    contains,
    descriptor,
    dump_redis,
    live_channel,
    merge,
    redis_db,
    redis_url,
    services,
)
from kdcube_ai_app.infra.plugin.bundle_registry import BundleSpec

PROJECT, BUNDLE = "project-a", "signals@1-0"
MARKER = "private-transient-redis-marker-5d1e"
GATES_ON = merge(services(ingress={"data_bus_transient": {"enabled": True}}),
                 services(proc={"data_bus_transient": {"enabled": True}}))


class _App:
    def __init__(self):
        self.cursor: list[str] = []
        self.saves: list[str] = []

    async def on_cursor(self, ctx, message):
        self.cursor.append(message.message_id)
        return None

    async def on_save(self, ctx, message):
        self.saves.append(message.message_id)
        return {"status": "ok"}


def _patch_invocation(monkeypatch, app):
    async def workflow(*args, **kwargs):
        return app, None

    async def nothing(*args, **kwargs):
        return None

    monkeypatch.setattr(workers, "get_workflow_instance_async", workflow)
    monkeypatch.setattr(workers, "_refresh_bundle_props", nothing)
    monkeypatch.setattr(workers, "_make_reply_comm", lambda **kwargs: SimpleNamespace(service_event=nothing))
    for name in ("make_local_bundle_operation_caller", "make_local_bundle_operation_stream_caller",
                 "make_local_bundle_named_service_caller"):
        monkeypatch.setattr(workers, name, lambda **kwargs: object())
    monkeypatch.setattr("kdcube_ai_app.apps.chat.ingress.resolvers.get_pg_pool", nothing)
    monkeypatch.setattr(workers.application_readiness_registry, "require_ready", lambda **kwargs: None)


def _ingress(monkeypatch, redis):
    async def load_registry(_redis, tenant, project):
        return SimpleNamespace(bundles={BUNDLE: SimpleNamespace(path="/bundles/signals", module="entrypoint",
                                                                singleton=True)})

    monkeypatch.setattr(pub, "load_registry", load_registry)
    unlimited = DataBusSettings(publish_limits={"registered": DataBusPublishLimit(enabled=False,
                                                                                 max_messages_per_package=0)})
    gateway = SimpleNamespace(gateway=SimpleNamespace(gateway_config=SimpleNamespace(data_bus=unlimited)))
    return DataBusSocketIOIngress(app=SimpleNamespace(state=SimpleNamespace(redis_async=redis,
                                                                            gateway_adapter=gateway)))


def _socket_session(tenant):
    return {"tenant": tenant, "project": PROJECT, "user_session": {
        "session_id": "session-1", "user_type": "registered", "fingerprint": "fp", "user_id": "user-1",
        "roles": [], "permissions": [], "timezone": "UTC"}}


async def _until(predicate, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await predicate():
            return True
        await asyncio.sleep(0.05)
    return await predicate()


@pytest.mark.asyncio
async def test_p7_three_replicas_run_each_transient_message_once_and_store_nothing(
        redis_db, descriptor, monkeypatch, caplog):
    """P7: 100 cursor moves give 100 handler runs across three proc replicas, and Redis keeps none of them;
    a save on the same app still goes through the durable stream."""
    caplog.set_level(logging.DEBUG)
    redis, tags = redis_db
    tag = uuid.uuid4().hex
    tags.append(tag)
    tenant = f"t-{tag}"
    descriptor(GATES_ON, component="proc")
    app_props(monkeypatch, {BUNDLE: {"data_bus": {"transient_subjects": ["signals.cursor"]}}})
    app = _App()
    _patch_invocation(monkeypatch, app)
    specs = {"signals.cursor": DataBusHandlerSpec(method_name="on_cursor", subject="signals.cursor",
                                                  delivery="transient"),
             "signals.save": DataBusHandlerSpec(method_name="on_save", subject="signals.save")}
    replicas = [workers.DataBusBundleWorker(
        redis=redis, redis_url=redis_url(), tenant=tenant, project=PROJECT, bundle_id=BUNDLE,
        bundle_spec=BundleSpec(id=BUNDLE, path="/bundles/signals", module="entrypoint"),
        bundle_config=object(), handler_specs=specs, instance_id=f"proc-{n}") for n in range(3)]
    tasks = [asyncio.create_task(replica.run()) for replica in replicas]
    channel = live_channel(tenant, PROJECT, BUNDLE)
    messages_key = data_bus_stream_key(tenant=tenant, project=PROJECT, bundle_id=BUNDLE, kind="messages")
    results_key = data_bus_stream_key(tenant=tenant, project=PROJECT, bundle_id=BUNDLE, kind="results")
    try:
        async def subscribed():
            return dict(await redis.pubsub_numsub(channel)).get(channel.encode(), 0) >= 3

        assert await _until(subscribed, 10), "each proc replica subscribes once to the app's live channel"
        ingress = _ingress(monkeypatch, redis)
        sent = []
        for package in range(10):
            items = [{"message_id": f"cursor-{tag}-{package}-{n}", "subject": "signals.cursor",
                      "payload": {"x": n, "secret": MARKER}} for n in range(10)]
            ack = await ingress.handle_publish(sid="socket-1", socket_session=_socket_session(tenant),
                                               data={"bundle_id": BUNDLE, "messages": items})
            assert ack["status"] == "accepted", ack
            assert all(item["subscribers"] == 3 for item in ack["accepted"])
            sent.extend(item["message_id"] for item in items)

        async def all_ran():
            return len(app.cursor) >= 100

        assert await _until(all_ran, 10)
        await asyncio.sleep(0.5)                       # a duplicate run would arrive by now
        assert sorted(app.cursor) == sorted(sent), "100 transient messages, 100 handler runs in total"
        assert await redis.xlen(messages_key) == 0, "no stream entry for a transient subject"
        assert not await redis.exists(results_key) or await redis.xlen(results_key) == 0, "no result record"
        everything = await dump_redis(redis, f"*{tag}*")
        assert not contains(everything, MARKER), "no key holds a transient payload"
        for message_id in sent[:5]:
            for key in [k for k in everything if message_id in k]:
                assert 0 < await redis.ttl(key) <= 60, f"the dedupe key {key} lasts at most 60 s"
        assert MARKER not in caplog.text, "no payload in a proc or ingress log line"

        ack = await ingress.handle_publish(sid="socket-1", socket_session=_socket_session(tenant), data={
            "bundle_id": BUNDLE, "messages": [{"message_id": f"save-{tag}", "subject": "signals.save",
                                               "payload": {"doc": 1}, "trace": {"result_wait_ms": 86_000_000}}]})
        assert ack["status"] == "accepted" and ack["accepted"][0].get("stream_id"), ack

        async def saved():
            return app.saves == [f"save-{tag}"] and await redis.xlen(messages_key) == 0

        assert await _until(saved, 10), "a durable subject goes through the stream and leaves it when finished"
        assert (await redis.xinfo_stream(messages_key))["entries-added"] == 1
        assert not await redis.exists(results_key), "a client cannot have its result stored"
    finally:
        for replica in replicas:
            replica.stop()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
