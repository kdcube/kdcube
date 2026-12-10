# SPDX-License-Identifier: MIT

"""Background work an application schedules from ``on_bundle_load`` belongs to that load."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest

from kdcube_ai_app.infra.plugin import bundle_loader
from kdcube_ai_app.infra.plugin.bundle_loader import (
    BundleSpec,
    bundle_background_task_count,
    cancel_bundle_background_tasks,
    current_bundle_load_scope,
    evict_bundle_scope,
    start_bundle_background_task,
)


def _context(tenant: str = "t1", project: str = "p1") -> SimpleNamespace:
    return SimpleNamespace(actor=SimpleNamespace(tenant_id=tenant, project_id=project), meta=None)


def _config(bundle_id: str) -> SimpleNamespace:
    return SimpleNamespace(ai_bundle_spec=SimpleNamespace(id=bundle_id), log_level="INFO")


class _App:
    """An application whose on_bundle_load schedules ``work`` and returns at once."""

    def __init__(self, work, *, before_schedule=None) -> None:
        self.work = work
        self.before_schedule = before_schedule
        self.task = "not scheduled"

    async def on_bundle_load(self, **_kwargs) -> None:
        if self.before_schedule is not None:
            await self.before_schedule()
        self.task = start_bundle_background_task(self.work, name="ensure")


async def _load(app: _App, spec: BundleSpec, context: SimpleNamespace) -> None:
    await bundle_loader._run_bundle_on_load_hook(
        instance=app, mod=SimpleNamespace(), spec=spec, config=_config(spec.id),
        comm_context=context, pg_pool=None, redis=None)


@pytest.fixture(autouse=True)
def _clean_loader():
    bundle_loader.clear_bundle_loader_caches()
    yield
    bundle_loader.clear_bundle_loader_caches()


@pytest.mark.asyncio
async def test_on_bundle_load_schedules_without_awaiting_and_a_finished_task_leaves_the_registry(tmp_path) -> None:
    release = asyncio.Event()
    seen: list[bool] = []

    async def work(scope):
        await release.wait()
        seen.append(scope.is_current())

    spec = BundleSpec(id="agent@1-0", path=str(tmp_path / "agent"), module="entrypoint")
    app = _App(work)
    await asyncio.wait_for(_load(app, spec, _context()), timeout=1)  # never waits for the work
    assert isinstance(app.task, asyncio.Task)
    assert bundle_background_task_count() == 1

    release.set()
    await asyncio.wait_for(app.task, timeout=2)
    await asyncio.sleep(0)
    assert seen == [True]
    assert bundle_background_task_count() == 0


@pytest.mark.asyncio
async def test_eviction_cancels_only_the_evicted_applications_tasks(tmp_path) -> None:
    async def work(_scope):
        await asyncio.Event().wait()

    agent = BundleSpec(id="agent@1-0", path=str(tmp_path / "agent"), module="entrypoint")
    other = BundleSpec(id="other@1-0", path=str(tmp_path / "other"), module="entrypoint")
    agent_app, other_app = _App(work), _App(work)
    await _load(agent_app, agent, _context())
    await _load(other_app, other, _context())

    evict_bundle_scope(agent, drop_sys_modules=False)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(agent_app.task, timeout=2)
    assert not other_app.task.done()
    assert bundle_background_task_count() == 1
    other_app.task.cancel()


@pytest.mark.asyncio
async def test_a_task_in_flight_sees_its_scope_go_stale_on_eviction(tmp_path) -> None:
    """Cancellation may land after a call returns: the scope check is what stops the write."""
    inside_call = asyncio.Event()
    writes: list[str] = []

    async def work(scope):
        try:
            inside_call.set()
            await asyncio.sleep(3600)  # the remote call
        except asyncio.CancelledError:
            pass  # a call that swallows the cancellation and returns
        if scope.is_current():
            writes.append("written")

    spec = BundleSpec(id="agent@1-0", path=str(tmp_path / "agent"), module="entrypoint")
    app = _App(work)
    await _load(app, spec, _context())
    await asyncio.wait_for(inside_call.wait(), timeout=2)
    evict_bundle_scope(spec, drop_sys_modules=False)
    await asyncio.wait_for(app.task, timeout=2)
    assert writes == []


@pytest.mark.asyncio
async def test_a_clear_of_every_applications_caches_makes_a_task_in_flight_stale(tmp_path) -> None:
    """A reload of every app clears the loader's caches: the old load's scope stops being current."""
    inside_call = asyncio.Event()
    writes: list[str] = []
    scopes: list = []

    async def work(scope):
        scopes.append(scope)
        try:
            inside_call.set()
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            pass  # a call that swallows the cancellation and returns
        if scope.is_current():
            writes.append("written")

    spec = BundleSpec(id="agent@1-0", path=str(tmp_path / "agent"), module="entrypoint")
    app = _App(work)
    await _load(app, spec, _context())
    await asyncio.wait_for(inside_call.wait(), timeout=2)
    assert scopes[0].is_current()
    bundle_loader.clear_bundle_loader_caches()
    await asyncio.wait_for(app.task, timeout=2)
    assert writes == []
    assert not scopes[0].is_current()

    async def late(_scope):
        writes.append("late")

    assert start_bundle_background_task(late, name="late", scope=scopes[0]) is None
    await asyncio.sleep(0)
    assert writes == []


@pytest.mark.asyncio
async def test_an_eviction_while_on_bundle_load_runs_starts_no_task(tmp_path) -> None:
    started: list[str] = []

    async def work(_scope):
        started.append("started")

    spec = BundleSpec(id="agent@1-0", path=str(tmp_path / "agent"), module="entrypoint")

    async def evicted_meanwhile():
        evict_bundle_scope(spec, drop_sys_modules=False)

    app = _App(work, before_schedule=evicted_meanwhile)
    await _load(app, spec, _context())
    await asyncio.sleep(0)
    assert app.task is None
    assert started == []
    assert bundle_background_task_count() == 0


@pytest.mark.asyncio
async def test_outside_a_load_nothing_starts() -> None:
    async def work(_scope):
        raise AssertionError("must not run")

    assert current_bundle_load_scope() is None
    assert start_bundle_background_task(work, name="stray") is None


@pytest.mark.asyncio
async def test_a_failed_task_is_logged_and_forgotten(tmp_path, caplog) -> None:
    async def work(_scope):
        raise RuntimeError("hub said no")

    spec = BundleSpec(id="agent@1-0", path=str(tmp_path / "agent"), module="entrypoint")
    app = _App(work)
    with caplog.at_level(logging.ERROR, logger="bundle.background"):
        await _load(app, spec, _context())
        with pytest.raises(RuntimeError):
            await asyncio.wait_for(app.task, timeout=2)
        await asyncio.sleep(0)
    assert bundle_background_task_count() == 0
    assert "task failed: name=ensure" in caplog.text and "hub said no" in caplog.text


@pytest.mark.asyncio
async def test_shutdown_cancels_one_tenant_project_and_is_bounded(tmp_path, caplog) -> None:
    async def work(_scope):
        await asyncio.Event().wait()

    async def stubborn(_scope):
        while True:  # ignores cancellation for a while
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                await asyncio.sleep(0.5)
                return

    spec = BundleSpec(id="agent@1-0", path=str(tmp_path / "agent"), module="entrypoint")
    mine, theirs, slow = _App(work), _App(work), _App(stubborn)
    await _load(mine, spec, _context("t1", "p1"))
    await _load(theirs, spec, _context("t2", "p2"))
    slow_spec = BundleSpec(id="slow@1-0", path=str(tmp_path / "slow"), module="entrypoint")
    await _load(slow, slow_spec, _context("t1", "p1"))
    await asyncio.sleep(0)  # every task is inside its work

    with caplog.at_level(logging.WARNING, logger="bundle.background"):
        cancelled = await cancel_bundle_background_tasks(tenant="t1", project="p1", timeout_seconds=0.05)
    assert cancelled == 2
    assert mine.task.cancelled()
    assert not theirs.task.done()
    assert "still running after cancellation: bundle-background:ensure" in caplog.text
    await slow.task
    theirs.task.cancel()
