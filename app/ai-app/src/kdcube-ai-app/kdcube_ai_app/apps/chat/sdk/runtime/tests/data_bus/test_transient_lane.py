"""P7 (declaration half): an app declares a transient subject, and proc refuses a mismatch.

A transient subject is a light signal that is never stored: the app lists it
in its ``data_bus.transient_subjects`` property and declares its handler with
``@data_bus_handler(..., delivery="transient")``. Every other handler stays
``durable`` (today's stream, result record, retry and DLQ). A property naming
a durable handler, or a transient handler the property does not list, leaves
that subject inactive on the transient lane when proc loads the app; the app's
durable handlers keep running.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.sdk.runtime.data_bus import worker as workers
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.types import DataBusHandlerSpec
from kdcube_ai_app.apps.chat.sdk.runtime.tests.data_bus.two_lanes_support import (  # noqa: F401
    app_props,
    descriptor,
    services,
)
from kdcube_ai_app.infra.plugin.bundle_loader import (
    bundle_entrypoint,
    data_bus_handler,
    discover_bundle_interface_manifest,
)

BUNDLE = "signals@1-0"


def test_p7_a_handler_declares_transient_delivery_and_the_manifest_keeps_it():
    """P7: the app author writes delivery="transient" on a handler; others stay durable."""

    @bundle_entrypoint(name="Signals")
    class Signals:
        @data_bus_handler(subject="signals.cursor", delivery="transient")
        async def on_cursor(self, ctx, message):
            return None

        @data_bus_handler(subject="signals.save")
        async def on_save(self, ctx, message):
            return {"status": "ok"}

    manifest = discover_bundle_interface_manifest(Signals, bundle_id=BUNDLE)
    by_subject = {spec.subject: spec for spec in manifest.data_bus_handlers}
    assert by_subject["signals.cursor"].delivery == "transient"
    assert by_subject["signals.save"].delivery == "durable"
    assert DataBusHandlerSpec(method_name="m", subject="s").delivery == "durable"


@pytest.mark.parametrize("value", ["", "stream", "Transient", None, 1])
def test_p7_an_unknown_delivery_is_refused_at_declaration(value):
    """P7: a typo in ``delivery`` fails when the app is loaded, never silently falls back to a lane."""
    data_bus_handler(subject="signals.cursor", delivery="transient")   # the keyword itself is known
    with pytest.raises(ValueError):
        data_bus_handler(subject="signals.cursor", delivery=value)


def _reconcile_world(monkeypatch, *, specs, props):
    from kdcube_ai_app.apps.chat.sdk.runtime import bundle_scheduler
    from kdcube_ai_app.infra.plugin import app_readiness

    started = []
    active = []

    class _Worker:
        def __init__(self, **kwargs):
            started.append(kwargs["bundle_id"])
            active.append(kwargs.get("transient_subjects"))

        async def run(self):
            return None

        def stop(self):
            return None

    manifest = SimpleNamespace(data_bus_handlers=tuple(specs), allowed_roles=())
    monkeypatch.setattr(app_readiness.application_readiness_registry, "require_ready", lambda **kwargs: None)
    monkeypatch.setattr(workers, "pinned_snapshot_path", lambda *args, **kwargs: None)
    monkeypatch.setattr(workers, "load_bundle_manifest", lambda spec, bundle_id=None: manifest)
    monkeypatch.setattr(workers, "apply_bundle_overrides", lambda value, props: value)
    monkeypatch.setattr(workers, "DataBusBundleWorker", _Worker)
    monkeypatch.setattr(bundle_scheduler, "_make_headless_config", lambda **kwargs: object())
    app_props(monkeypatch, {BUNDLE: props})
    registry = SimpleNamespace(bundles={BUNDLE: SimpleNamespace(path="/bundles/signals", module="entrypoint",
                                                                singleton=False)})
    manager = workers.DataBusRuntimeManager(redis=object(), redis_url=None, tenant="t", project="p",
                                            instance_id="i")
    manager.active_transient = active
    return manager, registry, started


def _spec(subject, delivery="durable"):
    return DataBusHandlerSpec(method_name=subject.replace(".", "_"), subject=subject, delivery=delivery)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["property_names_a_durable_handler", "transient_handler_not_listed"])
async def test_p7_a_mismatch_between_property_and_handler_is_refused_when_proc_loads_the_app(
        monkeypatch, descriptor, case):
    """P7: a mismatched subject is never transient, and the app's durable handlers are never stopped for it.

    A listed subject whose handler is durable stays durable (the worker runs, with no transient subject); a
    transient handler the property omits is not subscribed (here it is the app's only handler, so no worker).
    """
    descriptor(services(proc={"data_bus_transient": {"enabled": True}}), component="proc")
    if case == "property_names_a_durable_handler":
        specs, props = [_spec("signals.cursor")], {"data_bus": {"transient_subjects": ["signals.cursor"]}}
    else:
        specs, props = [_spec("signals.cursor", "transient")], {}
    manager, registry, started = _reconcile_world(monkeypatch, specs=specs, props=props)
    await manager.reconcile(registry)
    if case == "property_names_a_durable_handler":
        assert started == [BUNDLE] and manager.active_transient == [frozenset()]
    else:
        assert started == []
    await manager.shutdown()


@pytest.mark.asyncio
async def test_p7_a_matching_declaration_starts_the_worker(monkeypatch, descriptor):
    descriptor(services(proc={"data_bus_transient": {"enabled": True}}), component="proc")
    manager, registry, started = _reconcile_world(
        monkeypatch,
        specs=[_spec("signals.cursor", "transient"), _spec("signals.save")],
        props={"data_bus": {"transient_subjects": ["signals.cursor"]}},
    )
    await manager.reconcile(registry)
    assert started == [BUNDLE]
    assert manager.active_transient == [frozenset({"signals.cursor"})]
    await manager.shutdown()
