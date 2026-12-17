# SPDX-License-Identifier: MIT
"""A claim cancelled while it runs (an application reload) runs again as soon as the next worker is ready.

A reload cancels the application's worker. Its in-flight message stays pending for the consumer name the next
worker keeps, and before this only the autoclaim sweep took it again, after DATA_BUS_AUTOCLAIM_IDLE_MS (60 s) and
the sweep: the caller waited a minute or more for an answer. Now a cancelled claim is remembered like a claim
deferred while the application was not ready, and taken back as soon as it is. The real-Redis tests need a
disposable Redis: DATA_BUS_TEST_REDIS_URL, or KDCUBE_TEST_REDIS_URL as exported by the source test runner (each
test flushes its database). The others run anywhere.
"""
from __future__ import annotations

import asyncio
import os
from collections import Counter
from urllib.parse import urlsplit, urlunsplit

import pytest

from kdcube_ai_app.apps.chat.sdk.runtime.data_bus import stream as stream_module
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus import worker as worker_module
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.stream import DataBusClaim, RedisDataBusStream
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.types import DataBusHandlerSpec, DataBusMessage
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.worker import DataBusBundleWorker, deferred_claims
from kdcube_ai_app.infra.plugin.app_readiness import (
    ApplicationLifecycleState,
    DesiredApplicationState,
    application_readiness_registry,
)

REDIS_URL = os.getenv("DATA_BUS_TEST_REDIS_URL", "") or os.getenv("KDCUBE_TEST_REDIS_URL", "")
needs_redis = pytest.mark.skipif(not REDIS_URL, reason="requires a disposable Redis (DATA_BUS_TEST_REDIS_URL)")

TENANT, PROJECT, GENERATION = "t-reload", "p-reload", "g1"
APP = "b@1"


def _message(n: int) -> DataBusMessage:
    return DataBusMessage(message_id=f"{APP}-m{n}", tenant=TENANT, project=PROJECT, bundle_id=APP,
                          subject="work.run", payload={})


@pytest.fixture
def ready_app():
    """The application registered and ready (a reload keeps it ready here: only its worker restarts)."""
    application_readiness_registry.replace_desired(
        tenant=TENANT, project=PROJECT, applications={APP: DesiredApplicationState(generation=GENERATION)})
    assert application_readiness_registry.transition(tenant=TENANT, project=PROJECT, application_id=APP,
                                                     generation=GENERATION, state=ApplicationLifecycleState.READY)
    try:
        yield
    finally:
        application_readiness_registry.deactivate_scope(tenant=TENANT, project=PROJECT, clear=True)
        deferred_claims.clear((TENANT, PROJECT, APP))


def _remembered() -> int:
    return deferred_claims.count((TENANT, PROJECT, APP))


def _worker(stream, runs: Counter, *, hang_first: bool, consumer: str = "proc:b", capacity: int = 1):
    """A worker with the real claim loop; the handler's first run hangs when ``hang_first`` (cancelled by the
    reload), and every run is counted."""
    worker = object.__new__(DataBusBundleWorker)
    worker.stream = stream
    worker.handler_specs = {"work.run": DataBusHandlerSpec(method_name="h", subject="work.run",
                                                           max_concurrency=capacity)}
    worker.tenant, worker.project, worker.bundle_id = TENANT, PROJECT, APP
    worker.consumer_name = consumer
    worker._stop_event = asyncio.Event()

    async def admit(message, handler_spec):
        runs[message.message_id] += 1
        if hang_first:
            await asyncio.Event().wait()
        return message, object(), None  # treated as a terminal result below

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


async def _reload(worker: DataBusBundleWorker, task: asyncio.Task) -> None:
    """What the worker manager does on a reload: stop and cancel at once."""
    worker.stop()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


# ---------------------------------------------------------------- without Redis


@pytest.mark.asyncio
async def test_a_claim_cancelled_while_running_is_remembered_for_the_next_worker(ready_app):
    worker = _worker(object(), Counter(), hang_first=True)
    started = asyncio.Event()

    async def process(claim):
        started.set()
        await asyncio.Event().wait()
    worker._process_claim = process
    worker._keep_claim_owned = lambda claim: asyncio.Event().wait()
    claim = DataBusClaim("messages", "1-0", _message(1), {}, "proc:b")
    task = asyncio.create_task(worker._process_owned_claim(claim))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert _remembered() == 1
    assert worker._in_progress_ids == set()


@pytest.mark.asyncio
async def test_a_claim_that_finished_is_not_remembered(ready_app):
    worker = _worker(object(), Counter(), hang_first=False)

    async def process(claim):
        return None
    worker._process_claim = process
    worker._keep_claim_owned = lambda claim: asyncio.Event().wait()
    await worker._process_owned_claim(DataBusClaim("messages", "1-0", _message(1), {}, "proc:b"))
    assert _remembered() == 0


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
@pytest.mark.parametrize("capacity", [1, 2])
async def test_a_message_cancelled_by_a_reload_runs_again_within_seconds_not_after_the_autoclaim_idle(
        redis, ready_app, fast_loop, capacity):
    assert stream_module.DATA_BUS_AUTOCLAIM_IDLE_MS >= 60000  # the sweep alone would take a minute or more
    stream, runs = RedisDataBusStream(redis, tenant=TENANT, project=PROJECT, bundle_id=APP), Counter()
    await stream.publish(_message(1))
    first = _worker(stream, runs, hang_first=True, capacity=capacity)
    first_task = asyncio.create_task(first.run())
    second = second_task = None
    try:
        await _until(lambda: runs[f"{APP}-m1"] == 1)  # in flight, the handler hangs
        assert await _pending(redis, stream) == ["proc:b"]
        await _reload(first, first_task)
        assert await _pending(redis, stream) == ["proc:b"]  # cancelled, still pending, never acknowledged
        # The reload's next worker runs under the same consumer name.
        second = _worker(stream, runs, hang_first=False, capacity=capacity)
        second_task = asyncio.create_task(second.run())
        elapsed = await _until(lambda: runs[f"{APP}-m1"] == 2, timeout=5.0)
        assert elapsed < 2.0, elapsed
        await _until(lambda: _remembered() == 0)
        await asyncio.sleep(0.3)
        assert runs[f"{APP}-m1"] == 2  # once by the cancelled worker, once by the next one
        assert await _pending(redis, stream) == []  # acknowledged
    finally:
        if second is not None:
            await _reload(second, second_task)
        if not first_task.done():
            await _reload(first, first_task)
