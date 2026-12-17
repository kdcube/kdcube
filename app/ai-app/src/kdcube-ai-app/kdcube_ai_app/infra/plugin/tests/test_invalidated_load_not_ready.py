# SPDX-License-Identifier: MIT
"""A request whose app load is invalidated mid-run is told the app is not ready, never a server error.

A reload of an app, or of another app in the same scope, invalidates an on-load hook that requests may be
waiting on. The request paths turn every load error other than ``ApplicationNotReadyError`` into a 500, so
``get_workflow_instance_async`` answers an invalidated load as not ready (503 with Retry-After on every
route); the lifecycle supervisor, which loads without readiness enforcement, still sees
``BundleLoadInvalidatedError`` and retries itself."""

from __future__ import annotations

import asyncio
from types import ModuleType, SimpleNamespace

import pytest

from kdcube_ai_app.infra.plugin import bundle_loader
from kdcube_ai_app.infra.plugin.app_readiness import (
    ApplicationLifecycleState,
    ApplicationNotReadyError,
    ApplicationReadinessMode,
    ApplicationReadinessRegistry,
    DesiredApplicationState,
)
from kdcube_ai_app.infra.plugin.bundle_loader import (
    BundleLoadInvalidatedError,
    BundleSpec,
    _bundle_load_key,
    _bundle_load_tasks,
    clear_bundle_loader_caches,
    get_workflow_instance_async,
)

TENANT, PROJECT, APP = "tenant-a", "project-a", "board@1-0"


def _context():
    return SimpleNamespace(actor=SimpleNamespace(tenant_id=TENANT, project_id=PROJECT))


def _config():
    return SimpleNamespace(log_level="INFO", ai_bundle_spec=SimpleNamespace(id=APP))


@pytest.fixture
def ready_registry(monkeypatch):
    """A scope where the app is ready, so the request is admitted and waits on its on-load hook."""
    registry = ApplicationReadinessRegistry()
    registry.replace_desired(
        tenant=TENANT,
        project=PROJECT,
        applications={APP: DesiredApplicationState(generation="g1", readiness=ApplicationReadinessMode.INDEPENDENT)},
    )
    registry.transition(tenant=TENANT, project=PROJECT, application_id=APP, generation="g1",
                        state=ApplicationLifecycleState.READY, attempt=1)
    monkeypatch.setattr(bundle_loader, "application_readiness_registry", registry)
    return registry


@pytest.fixture
def blocking_bundle(monkeypatch):
    """An app whose on-load hook blocks until the test invalidates it."""
    clear_bundle_loader_caches()
    started = asyncio.Event()

    class Bundle:
        async def on_bundle_load(self):
            started.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(bundle_loader, "get_workflow_instance",
                        lambda spec, config, **kw: (Bundle(), ModuleType("board_entrypoint")))
    yield started
    clear_bundle_loader_caches()


async def _invalidate_while_waiting(started: asyncio.Event, *, enforce: bool):
    spec = BundleSpec(id=APP, path="/tmp/board", module="entrypoint")
    waiter = asyncio.create_task(get_workflow_instance_async(
        spec, _config(), comm_context=_context(), enforce_application_readiness=enforce,
    ))
    await asyncio.wait_for(started.wait(), 1.0)
    # What evicting the app's scope does to a running load: its task is dropped and cancelled.
    _bundle_load_tasks.pop(_bundle_load_key(spec, _context())).cancel()
    return waiter


@pytest.mark.asyncio
async def test_a_request_waiting_on_an_invalidated_load_is_told_the_app_is_not_ready(ready_registry, blocking_bundle):
    waiter = await _invalidate_while_waiting(blocking_bundle, enforce=True)

    with pytest.raises(ApplicationNotReadyError) as raised:
        await waiter

    assert isinstance(raised.value.__cause__, BundleLoadInvalidatedError)
    payload = raised.value.public_payload
    assert payload == {"type": "application_not_ready", "application_id": APP, "state": "preparing", "retryable": True}
    assert raised.value.snapshot.ready is False
    assert raised.value.snapshot.error_code == "load_invalidated"


@pytest.mark.asyncio
async def test_an_unregistered_app_in_an_inactive_scope_is_answered_the_same_way(monkeypatch, blocking_bundle):
    monkeypatch.setattr(bundle_loader, "application_readiness_registry", ApplicationReadinessRegistry())
    waiter = await _invalidate_while_waiting(blocking_bundle, enforce=True)

    with pytest.raises(ApplicationNotReadyError) as raised:
        await waiter

    assert raised.value.public_payload["state"] == "preparing"
    assert raised.value.public_payload["retryable"] is True


@pytest.mark.asyncio
async def test_the_supervisor_still_sees_the_invalidation_and_retries_itself(ready_registry, blocking_bundle):
    waiter = await _invalidate_while_waiting(blocking_bundle, enforce=False)

    with pytest.raises(BundleLoadInvalidatedError):
        await waiter


@pytest.mark.asyncio
async def test_the_answer_leaves_the_registry_unchanged(ready_registry, blocking_bundle):
    waiter = await _invalidate_while_waiting(blocking_bundle, enforce=True)
    with pytest.raises(ApplicationNotReadyError):
        await waiter

    after = ready_registry.snapshot(tenant=TENANT, project=PROJECT, application_id=APP)
    assert after.state is ApplicationLifecycleState.READY
    assert after.error_code is None
