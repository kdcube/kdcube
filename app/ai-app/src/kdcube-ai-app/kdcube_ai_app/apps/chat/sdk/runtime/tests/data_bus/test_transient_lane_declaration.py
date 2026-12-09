"""P7 (load half): a transient declaration problem never stops an app's durable lane.

When proc loads an app, only subjects declared in both places (the
``data_bus.transient_subjects`` property and a ``delivery="transient"``
handler) are active on the transient lane. A mismatch leaves just the
mismatched subject inactive, with a warning and a code; every durable handler
keeps running. A props read that fails is never read as empty props: the last
good read is kept, else the read is retried briefly, and while the props stay
unknown only the durable handlers run.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.sdk.runtime.data_bus import worker as workers
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.types import DataBusHandlerSpec, data_bus_stream_key
from kdcube_ai_app.apps.chat.sdk.runtime.tests.data_bus.test_transient_lane_redis import (
    _App,
    _ingress,
    _patch_invocation,
    _socket_session,
)
from kdcube_ai_app.apps.chat.sdk.runtime.tests.data_bus.two_lanes_support import (  # noqa: F401
    app_props,
    descriptor,
    merge,
    redis_db,
    services,
)

PROJECT, BUNDLE = "project-a", "signals@1-0"
GATES_ON = merge(services(ingress={"data_bus_transient": {"enabled": True}}),
                 services(proc={"data_bus_transient": {"enabled": True}}))


def _spec(subject, method, delivery="durable"):
    return DataBusHandlerSpec(method_name=method, subject=subject, delivery=delivery)


def _manager_world(monkeypatch, *, redis, tenant, specs):
    """The real runtime manager over a stub manifest; the app's props come from ``app_props``."""
    from kdcube_ai_app.apps.chat.sdk.runtime import bundle_scheduler

    manifest = SimpleNamespace(data_bus_handlers=tuple(specs), allowed_roles=())
    monkeypatch.setattr(workers, "pinned_snapshot_path", lambda *args, **kwargs: None)
    monkeypatch.setattr(workers, "load_bundle_manifest", lambda spec, bundle_id=None: manifest)
    monkeypatch.setattr(workers, "apply_bundle_overrides", lambda value, props: value)
    monkeypatch.setattr(bundle_scheduler, "_make_headless_config", lambda **kwargs: object())
    registry = SimpleNamespace(bundles={BUNDLE: SimpleNamespace(path="/bundles/signals", module="entrypoint",
                                                                singleton=True)})
    manager = workers.DataBusRuntimeManager(redis=redis, redis_url=None, tenant=tenant, project=PROJECT,
                                            instance_id="proc-0")
    return manager, registry


async def _until(predicate, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await predicate():
            return True
        await asyncio.sleep(0.05)
    return await predicate()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["transient_handler_not_listed", "property_names_a_durable_handler"])
async def test_p7_a_transient_mismatch_keeps_the_durable_handler_running(redis_db, descriptor, monkeypatch, case):
    """The durable message is handled; the mismatched transient one is neither run nor recorded."""
    redis, tags = redis_db
    tag = uuid.uuid4().hex
    tags.append(tag)
    tenant = f"t-{tag}"
    descriptor(GATES_ON, component="proc")
    if case == "transient_handler_not_listed":
        # The code marks cursor transient, the property (a rolled-back descriptor) does not list it.
        cursor = _spec("signals.cursor", "on_cursor", "transient")
        props = {"data_bus": {"transient_subjects": []}}
    else:
        # The property lists cursor, the code (a rolled-back app) has a durable handler for it.
        cursor = _spec("signals.cursor", "on_cursor")
        props = {"data_bus": {"transient_subjects": ["signals.cursor"]}}
    app_props(monkeypatch, {BUNDLE: props})
    app = _App()
    _patch_invocation(monkeypatch, app)
    manager, registry = _manager_world(monkeypatch, redis=redis, tenant=tenant,
                                       specs=[cursor, _spec("signals.save", "on_save")])
    results_key = data_bus_stream_key(tenant=tenant, project=PROJECT, bundle_id=BUNDLE, kind="results")
    dlq_key = data_bus_stream_key(tenant=tenant, project=PROJECT, bundle_id=BUNDLE, kind="dlq")
    try:
        await manager.reconcile(registry)
        assert len(manager._workers) == 1, "the app's worker runs for its durable handler"
        ingress = _ingress(monkeypatch, redis)
        ack = await ingress.handle_publish(sid="socket-1", socket_session=_socket_session(tenant), data={
            "bundle_id": BUNDLE, "messages": [
                {"message_id": f"cursor-{tag}", "subject": "signals.cursor", "payload": {"x": 1}},
                {"message_id": f"save-{tag}", "subject": "signals.save", "payload": {"doc": 1}}]})
        if case == "property_names_a_durable_handler":
            # Ingress follows the property; no proc replica subscribes for a subject it does not run.
            assert ack["rejected"][0]["error_type"] == "transient_no_subscriber", ack

        async def saved():
            return app.saves == [f"save-{tag}"] and await redis.exists(results_key) and \
                await redis.xlen(results_key) == 1

        assert await _until(saved, 10), "the durable message is handled and recorded"
        await asyncio.sleep(0.5)
        assert app.cursor == [], "the mismatched transient subject is not run"
        recorded = await redis.xrange(results_key)
        assert not any(f"cursor-{tag}".encode() in repr(fields).encode() for _, fields in recorded)
        assert not await redis.exists(dlq_key) or await redis.xlen(dlq_key) == 0, "nothing goes to the DLQ"
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_p7_a_props_read_failure_at_load_keeps_the_durable_lane(monkeypatch, descriptor):
    """Unknown props never validate against ``{}``: durable handlers run, transient ones stay inactive until a
    read succeeds; after one good read, a failed read keeps that read."""
    from kdcube_ai_app.apps.chat.sdk.runtime import bundle_scheduler
    from kdcube_ai_app.infra.plugin import app_readiness, bundle_store

    descriptor(GATES_ON, component="proc")
    started: list[tuple[str, frozenset]] = []

    class _Worker:
        def __init__(self, **kwargs):
            started.append((kwargs["bundle_id"], kwargs.get("transient_subjects")))

        async def run(self):
            return None

        def stop(self):
            return None

    specs = (_spec("signals.cursor", "on_cursor", "transient"), _spec("signals.save", "on_save"))
    manifest = SimpleNamespace(data_bus_handlers=specs, allowed_roles=())
    monkeypatch.setattr(app_readiness.application_readiness_registry, "require_ready", lambda **kwargs: None)
    monkeypatch.setattr(workers, "pinned_snapshot_path", lambda *args, **kwargs: None)
    monkeypatch.setattr(workers, "load_bundle_manifest", lambda spec, bundle_id=None: manifest)
    monkeypatch.setattr(workers, "apply_bundle_overrides", lambda value, props: value)
    monkeypatch.setattr(workers, "DataBusBundleWorker", _Worker)
    monkeypatch.setattr(workers, "DATA_BUS_PROPS_RETRY_DELAYS_SECONDS", (0.01, 0.01))
    monkeypatch.setattr(bundle_scheduler, "_make_headless_config", lambda **kwargs: object())
    reads = {"fail": True, "count": 0}

    async def get_bundle_props(redis, *, tenant, project, bundle_id):
        reads["count"] += 1
        if reads["fail"]:
            raise ConnectionError("redis blip")
        return {"data_bus": {"transient_subjects": ["signals.cursor"]}}

    monkeypatch.setattr(bundle_store, "get_bundle_props", get_bundle_props)
    registry = SimpleNamespace(bundles={BUNDLE: SimpleNamespace(path="/bundles/signals", module="entrypoint",
                                                                singleton=False)})
    manager = workers.DataBusRuntimeManager(redis=object(), redis_url=None, tenant="t", project="p",
                                            instance_id="i")
    try:
        await manager.reconcile(registry)
        assert reads["count"] == 3, "the read is retried, a bounded number of times"
        assert started == [(BUNDLE, frozenset())], "the durable lane runs; the transient handler stays inactive"

        reads["fail"] = False
        await manager.reconcile(registry)
        assert started[-1] == (BUNDLE, frozenset({"signals.cursor"})), "a good read activates the transient lane"

        reads["fail"] = True
        before = (len(started), reads["count"])
        await manager.reconcile(registry)
        assert len(started) == before[0], "a later failed read keeps the last good read: no restart"
        assert reads["count"] == before[1] + 1, "with a good read kept, no retry is needed"
    finally:
        await manager.shutdown()
