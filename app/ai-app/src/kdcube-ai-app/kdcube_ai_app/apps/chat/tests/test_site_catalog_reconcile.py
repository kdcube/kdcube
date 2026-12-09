"""App readiness and the periodic reconcile refresh the site catalog.

A catalog published last by an older peer stays until some process refreshes
it; readiness and the periodic loop are the refresh points.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat import processor as processor_module
from kdcube_ai_app.apps.chat.processor import EnhancedChatRequestProcessor
from kdcube_ai_app.apps.chat.sdk.solutions import sites


@pytest.fixture
def catalog_refreshes(monkeypatch):
    refreshes: list[dict] = []

    async def _refresh(redis, **kwargs):
        refreshes.append({"redis": redis, **kwargs})

    monkeypatch.setattr(sites, "refresh_application_site_catalog", _refresh)
    monkeypatch.setattr(
        processor_module,
        "get_settings",
        lambda: SimpleNamespace(TENANT="tenant-a", PROJECT="project-a", plain=lambda key, default=None: None),
    )
    return refreshes


def _processor() -> EnhancedChatRequestProcessor:
    instance = object.__new__(EnhancedChatRequestProcessor)
    instance.redis = object()
    instance.scheduler_reasons = []

    async def _scheduler_reconcile(reason):
        instance.scheduler_reasons.append(reason)

    instance._reconcile_bundle_scheduler_from_authority = _scheduler_reconcile
    return instance


@pytest.mark.asyncio
async def test_application_ready_refreshes_the_site_catalog(catalog_refreshes) -> None:
    processor = _processor()

    await processor.reconcile_application_runtime("application-ready:landing@1")

    assert processor.scheduler_reasons == ["application-ready:landing@1"]
    assert len(catalog_refreshes) == 1
    refresh = catalog_refreshes[0]
    assert refresh["redis"] is processor.redis
    assert (refresh["tenant"], refresh["project"]) == ("tenant-a", "project-a")
    assert refresh["runtime"] is sites.application_site_catalog_runtime


@pytest.mark.asyncio
async def test_periodic_reconcile_refreshes_the_site_catalog(monkeypatch, catalog_refreshes) -> None:
    processor = _processor()
    processor._SITE_CATALOG_RECONCILE_INTERVAL_SEC = 0.0
    processor._stop_event = asyncio.Event()
    reasons: list[str] = []

    async def _refresh(reason):
        reasons.append(reason)
        if len(reasons) >= 2:
            processor._stop_event.set()

    processor._reconcile_site_catalog = _refresh

    await asyncio.wait_for(processor._site_catalog_reconcile_loop(), timeout=5)

    assert reasons == ["periodic", "periodic"]
    assert processor.scheduler_reasons == []  # the scheduler catch-up is a separate loop


@pytest.mark.asyncio
async def test_the_site_catalog_repair_runs_when_the_scheduler_catch_up_is_off(catalog_refreshes) -> None:
    """pb, 4 Dec 2026: bundle_scheduler_reconcile_interval_seconds is 0 there (and in the default install), which
    stopped the only periodic catalog refresh, so a catalog a lagging peer published with no sites stayed for days."""
    processor = _processor()
    processor._bundle_scheduler_reconcile_interval_sec = 0.0
    processor._scheduler_reconcile_task = None
    processor._site_catalog_reconcile_task = None
    processor._stop_event = asyncio.Event()
    started = asyncio.Event()

    async def _loop():
        started.set()
        await processor._stop_event.wait()

    processor._site_catalog_reconcile_loop = _loop

    processor._start_periodic_reconcile_tasks()

    assert processor._scheduler_reconcile_task is None
    assert processor._site_catalog_reconcile_task is not None
    await asyncio.wait_for(started.wait(), timeout=5)
    processor._stop_event.set()
    await asyncio.wait_for(processor._site_catalog_reconcile_task, timeout=5)


@pytest.mark.asyncio
async def test_catalog_reconcile_failure_does_not_break_readiness(monkeypatch, catalog_refreshes) -> None:
    async def _fail(redis, **kwargs):
        raise RuntimeError("redis unavailable")

    monkeypatch.setattr(sites, "refresh_application_site_catalog", _fail)
    processor = _processor()

    await processor.reconcile_application_runtime("application-ready:landing@1")

    assert processor.scheduler_reasons == ["application-ready:landing@1"]


@pytest.mark.asyncio
async def test_application_ready_refreshes_the_catalog_when_the_scheduler_fails(catalog_refreshes) -> None:
    processor = _processor()

    async def _scheduler_fails(reason):
        raise RuntimeError("scheduler reconcile failed")

    processor._reconcile_bundle_scheduler_from_authority = _scheduler_fails

    with pytest.raises(RuntimeError, match="scheduler reconcile failed"):
        await processor.reconcile_application_runtime("application-ready:landing@1")

    assert len(catalog_refreshes) == 1


@pytest.mark.asyncio
async def test_application_ready_cancellation_skips_the_catalog_refresh(catalog_refreshes) -> None:
    processor = _processor()

    async def _cancelled(reason):
        raise asyncio.CancelledError()

    processor._reconcile_bundle_scheduler_from_authority = _cancelled

    with pytest.raises(asyncio.CancelledError):
        await processor.reconcile_application_runtime("application-ready:landing@1")

    assert catalog_refreshes == []


@pytest.mark.asyncio
async def test_the_scheduler_catch_up_survives_its_own_failure(catalog_refreshes) -> None:
    processor = _processor()
    processor._bundle_scheduler_reconcile_interval_sec = 0.0
    processor._stop_event = asyncio.Event()
    attempts: list[str] = []

    async def _scheduler_fails(reason):
        attempts.append(reason)
        if len(attempts) >= 2:
            processor._stop_event.set()
        raise RuntimeError("scheduler reconcile failed")

    processor._reconcile_bundle_scheduler_from_authority = _scheduler_fails

    await asyncio.wait_for(processor._bundle_scheduler_reconcile_loop(), timeout=5)

    assert attempts == ["periodic", "periodic"]


@pytest.mark.asyncio
async def test_a_failed_periodic_catalog_refresh_keeps_the_loop_running() -> None:
    processor = _processor()
    processor._SITE_CATALOG_RECONCILE_INTERVAL_SEC = 0.0
    processor._stop_event = asyncio.Event()
    attempts: list[str] = []

    async def _fails(reason):
        attempts.append(reason)
        if len(attempts) >= 2:
            processor._stop_event.set()
        raise RuntimeError("redis unavailable")

    processor._reconcile_site_catalog = _fails

    await asyncio.wait_for(processor._site_catalog_reconcile_loop(), timeout=5)

    assert attempts == ["periodic", "periodic"]
