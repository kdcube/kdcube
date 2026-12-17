# SPDX-License-Identifier: MIT
"""A message a process held when it shut down runs again as soon as the next process's worker is ready.

A process remembers the claims it cancelled or deferred (DeferredClaims) only in memory, and the next process runs
under another consumer name, so after a restart only the autoclaim sweep took them again, after
DATA_BUS_AUTOCLAIM_IDLE_MS (60 s): a call held across a platform restart waited 60 s or more. Now the worker manager
releases them to their group on a graceful shutdown (their idle time set to the autoclaim threshold), so the next
worker of any process takes them at once. An application removed from the registry has its remembered claims cleared
once its worker has stopped; one that is only not ready (a reload) keeps them.

The real-Redis tests need a disposable Redis: DATA_BUS_TEST_REDIS_URL, or KDCUBE_TEST_REDIS_URL as exported by the
source test runner (each test flushes its database). The others run anywhere.
"""
from __future__ import annotations

import asyncio
import os
from collections import Counter
from types import SimpleNamespace
from urllib.parse import urlsplit, urlunsplit

import pytest

from kdcube_ai_app.apps.chat.sdk.runtime.data_bus import stream as stream_module
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus import worker as worker_module
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.stream import RedisDataBusStream
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.types import DataBusHandlerSpec, DataBusMessage
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.worker import (
    DataBusBundleWorker,
    DataBusRuntimeManager,
    DeferredClaim,
    _DataBusWorkerKey,
    deferred_claims,
)
from kdcube_ai_app.infra.plugin.app_readiness import (
    ApplicationLifecycleState,
    DesiredApplicationState,
    application_readiness_registry,
)

REDIS_URL = os.getenv("DATA_BUS_TEST_REDIS_URL", "") or os.getenv("KDCUBE_TEST_REDIS_URL", "")
needs_redis = pytest.mark.skipif(not REDIS_URL, reason="requires a disposable Redis (DATA_BUS_TEST_REDIS_URL)")

TENANT, PROJECT, GENERATION = "t-restart", "p-restart", "g1"
APP = "b@1"
APP_KEY = (TENANT, PROJECT, APP)


def _message(n: int) -> DataBusMessage:
    return DataBusMessage(message_id=f"{APP}-m{n}", tenant=TENANT, project=PROJECT, bundle_id=APP,
                          subject="work.run", payload={})


def _remembered() -> int:
    return deferred_claims.count(APP_KEY)


@pytest.fixture
def ready_app():
    application_readiness_registry.replace_desired(
        tenant=TENANT, project=PROJECT, applications={APP: DesiredApplicationState(generation=GENERATION)})
    assert application_readiness_registry.transition(tenant=TENANT, project=PROJECT, application_id=APP,
                                                     generation=GENERATION, state=ApplicationLifecycleState.READY)
    try:
        yield
    finally:
        application_readiness_registry.deactivate_scope(tenant=TENANT, project=PROJECT, clear=True)
        deferred_claims.clear(APP_KEY)


@pytest.fixture
def app_not_ready():
    """Registered but not ready: what a reload looks like to the reconcile loop."""
    application_readiness_registry.replace_desired(
        tenant=TENANT, project=PROJECT, applications={APP: DesiredApplicationState(generation=GENERATION)})
    try:
        yield
    finally:
        application_readiness_registry.deactivate_scope(tenant=TENANT, project=PROJECT, clear=True)
        deferred_claims.clear(APP_KEY)


def _manager(redis) -> DataBusRuntimeManager:
    return DataBusRuntimeManager(redis=redis, redis_url=None, tenant=TENANT, project=PROJECT, instance_id="proc")


# ---------------------------------------------------------------- the reconcile loop's removal, without Redis


class _StoppableWorker:
    def stop(self) -> None:
        pass


async def _worker_task_that_remembers_on_cancel() -> None:
    """A worker whose running claim is cancelled and remembered on the way out, as _process_owned_claim does."""
    try:
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        deferred_claims.record(APP_KEY, DeferredClaim(stream_key="messages", group_name="group",
                                                      consumer_name="proc:b", stream_id="1-0", message_id="m1"))
        raise


async def _reconcile_away_the_worker(registry_bundles: dict) -> None:
    manager = _manager(object())
    task = asyncio.create_task(_worker_task_that_remembers_on_cancel())
    await asyncio.sleep(0)
    manager._workers = {_DataBusWorkerKey(bundle_id=APP): (task, "signature", _StoppableWorker())}
    await manager.reconcile(SimpleNamespace(bundles=registry_bundles))
    assert manager._workers == {}
    await asyncio.gather(task, return_exceptions=True)
    await asyncio.sleep(0)  # let the task's done-callbacks run


@pytest.mark.asyncio
async def test_an_application_removed_from_the_registry_has_its_remembered_claims_cleared_after_its_worker_ends():
    try:
        await _reconcile_away_the_worker({})
        assert _remembered() == 0
    finally:
        deferred_claims.clear(APP_KEY)


@pytest.mark.asyncio
async def test_an_application_that_is_only_not_ready_keeps_its_remembered_claims_for_its_next_worker(app_not_ready):
    await _reconcile_away_the_worker({APP: {"path": "/bundles/b"}})
    assert _remembered() == 1


# ---------------------------------------------------------------- real Redis


@pytest.fixture
async def redis():
    from redis.asyncio import Redis

    worker = os.getenv("PYTEST_XDIST_WORKER", "")
    database = 1 + int(worker[2:]) if worker.startswith("gw") else 0
    client = Redis.from_url(urlunsplit(urlsplit(REDIS_URL)._replace(path=f"/{database}")))
    await client.flushdb()
    stream_module._LAST_PRUNE.clear()
    stream_module._GROUP_READY.clear()
    try:
        yield client
    finally:
        await client.flushdb()
        await client.aclose()


@pytest.fixture
def fast_loop(monkeypatch):
    monkeypatch.setattr(worker_module, "DATA_BUS_CLAIM_BLOCK_MS", 100)


async def _pending(redis, stream: RedisDataBusStream) -> list[str]:
    entries = await redis.xpending_range(stream.messages_key, stream.group_name, "-", "+", 100)
    return [entry["consumer"].decode() if isinstance(entry["consumer"], bytes) else str(entry["consumer"])
            for entry in entries]


@needs_redis
@pytest.mark.asyncio
async def test_a_released_claim_is_taken_by_another_consumer_at_once_and_only_while_it_is_still_ours(redis):
    assert stream_module.DATA_BUS_AUTOCLAIM_IDLE_MS >= 60000
    stream = RedisDataBusStream(redis, tenant=TENANT, project=PROJECT, bundle_id=APP)
    await stream.publish(_message(1))
    held = await stream.claim_next(consumer_name="proc-1:b", block_ms=50)
    assert held is not None
    # Before the release, another consumer gets nothing: the sweep would wait the full idle time.
    assert await stream.claim_next(consumer_name="proc-2:b", block_ms=50) is None
    assert await stream.release_own(consumer_name="proc-1:b", stream_id=held.stream_id) is True
    taken = await stream.claim_next(consumer_name="proc-2:b", block_ms=50)
    assert taken is not None and taken.stream_id == held.stream_id
    assert await _pending(redis, stream) == ["proc-2:b"]
    # The former owner can no longer release it, and nothing is released once acknowledged.
    assert await stream.release_own(consumer_name="proc-1:b", stream_id=held.stream_id) is False
    await stream.ack(taken)
    assert await stream.release_own(consumer_name="proc-2:b", stream_id=held.stream_id) is False


def _worker(stream, runs: Counter, *, consumer: str, hang: bool, capacity: int):
    """A worker with the real claim loop; a hanging handler is cancelled by the shutdown; every run is counted."""
    worker = object.__new__(DataBusBundleWorker)
    worker.stream = stream
    worker.handler_specs = {"work.run": DataBusHandlerSpec(method_name="h", subject="work.run",
                                                           max_concurrency=capacity)}
    worker.tenant, worker.project, worker.bundle_id = TENANT, PROJECT, APP
    worker.consumer_name = consumer
    worker._stop_event = asyncio.Event()

    async def admit(message, handler_spec):
        runs[message.message_id] += 1
        if hang:
            await asyncio.Event().wait()
        return message, object(), None

    async def complete(claim, result, **_kwargs):
        await stream.ack(claim)

    worker._admit_message = admit
    worker._complete_terminal_result = complete
    return worker


async def _until(predicate, timeout: float = 5.0) -> float:
    loop = asyncio.get_running_loop()
    started = loop.time()
    while not predicate():
        if loop.time() - started > timeout:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.02)
    return loop.time() - started


@needs_redis
@pytest.mark.asyncio
@pytest.mark.parametrize("capacity", [1, 2])
async def test_a_message_running_when_the_process_shut_down_runs_again_in_the_next_process_within_seconds(
        redis, ready_app, fast_loop, capacity):
    assert stream_module.DATA_BUS_AUTOCLAIM_IDLE_MS >= 60000  # the sweep alone would take a minute or more
    stream, runs = RedisDataBusStream(redis, tenant=TENANT, project=PROJECT, bundle_id=APP), Counter()
    await stream.publish(_message(1))
    manager = _manager(redis)
    first = _worker(stream, runs, consumer="proc-1:1:b@1", hang=True, capacity=capacity)
    first_task = asyncio.create_task(first.run())
    manager._workers = {_DataBusWorkerKey(bundle_id=APP): (first_task, "signature", first)}
    second = second_task = None
    try:
        await _until(lambda: runs[f"{APP}-m1"] == 1)  # in flight, the handler hangs
        await manager.shutdown()  # the process stops gracefully
        assert first_task.done()
        assert await _pending(redis, stream) == ["proc-1:1:b@1"]  # cancelled, still pending, never acknowledged
        assert _remembered() == 0  # handed back to the group, not only remembered by the exiting process
        # The next process: another consumer name, and nothing of the exiting process's memory.
        deferred_claims.clear(APP_KEY)
        second = _worker(stream, runs, consumer="proc-2:2:b@1", hang=False, capacity=capacity)
        second_task = asyncio.create_task(second.run())
        elapsed = await _until(lambda: runs[f"{APP}-m1"] == 2, timeout=5.0)
        assert elapsed < 2.0, elapsed
        await asyncio.sleep(0.3)
        assert runs[f"{APP}-m1"] == 2  # once in the process that stopped, once in the next one
        assert await _pending(redis, stream) == []  # acknowledged
    finally:
        if second is not None:
            second.stop()
            second_task.cancel()
            await asyncio.gather(second_task, return_exceptions=True)
        if not first_task.done():
            first_task.cancel()
            await asyncio.gather(first_task, return_exceptions=True)
