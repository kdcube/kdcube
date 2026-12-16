# SPDX-License-Identifier: MIT
"""A claim deferred while its application is not ready runs as soon as the application is ready.

Before, a deferred claim stayed pending until the autoclaim sweep took it after DATA_BUS_AUTOCLAIM_IDLE_MS (60 s),
as long as a client waits for the outcome. The real-Redis tests need a disposable Redis: DATA_BUS_TEST_REDIS_URL, or
KDCUBE_TEST_REDIS_URL as exported by the source test runner (each test flushes its database). The others run anywhere.
"""
from __future__ import annotations

import asyncio
import logging
import os
from collections import Counter
from urllib.parse import urlsplit, urlunsplit

import pytest

from kdcube_ai_app.apps.chat.sdk.runtime.data_bus import stream as stream_module
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus import worker as worker_module
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.stream import DataBusClaim, RedisDataBusStream
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.types import DataBusHandlerSpec, DataBusMessage
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.worker import (
    DataBusBundleWorker,
    DeferredClaim,
    DeferredClaims,
    deferred_claims,
)
from kdcube_ai_app.infra.plugin.app_readiness import (
    ApplicationLifecycleState,
    DesiredApplicationState,
    application_readiness_registry,
)

REDIS_URL = os.getenv("DATA_BUS_TEST_REDIS_URL", "") or os.getenv("KDCUBE_TEST_REDIS_URL", "")
needs_redis = pytest.mark.skipif(not REDIS_URL, reason="requires a disposable Redis (DATA_BUS_TEST_REDIS_URL)")

TENANT, PROJECT, GENERATION = "t-w302", "p-w302", "g1"
APP_B, APP_C = "b@1", "c@1"


def _message(n: int, app: str = APP_B, payload: dict | None = None) -> DataBusMessage:
    return DataBusMessage(message_id=f"{app}-m{n}", tenant=TENANT, project=PROJECT, bundle_id=app,
                          subject="work.run", payload=dict(payload or {}))


@pytest.fixture
def readiness():
    """Both applications registered and not ready yet (as during a reload); cleared afterwards."""
    application_readiness_registry.replace_desired(
        tenant=TENANT,
        project=PROJECT,
        applications={app: DesiredApplicationState(generation=GENERATION) for app in (APP_B, APP_C)},
    )
    try:
        yield
    finally:
        application_readiness_registry.deactivate_scope(tenant=TENANT, project=PROJECT, clear=True)
        for app in (APP_B, APP_C):
            deferred_claims.clear((TENANT, PROJECT, app))


def _ready(app: str) -> None:
    assert application_readiness_registry.transition(tenant=TENANT, project=PROJECT, application_id=app,
                                                     generation=GENERATION, state=ApplicationLifecycleState.READY)


def _remembered(app: str) -> int:
    return deferred_claims.count((TENANT, PROJECT, app))


def _worker(stream, runs: Counter, *, app: str = APP_B, consumer: str = "c", capacity: int = 1):
    """A worker with the real claim loop, readiness check and deferral; what runs after readiness is recorded."""
    worker = object.__new__(DataBusBundleWorker)
    worker.stream = stream
    worker.handler_specs = {"work.run": DataBusHandlerSpec(method_name="h", subject="work.run",
                                                           max_concurrency=capacity)}
    worker.tenant, worker.project, worker.bundle_id = TENANT, PROJECT, app
    worker.consumer_name = consumer
    worker._stop_event = asyncio.Event()

    async def admit(message, handler_spec):
        runs[message.message_id] += 1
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


async def _stop(worker: DataBusBundleWorker, task: asyncio.Task) -> None:
    worker.stop()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


# ---------------------------------------------------------------- without Redis


def test_the_remembered_list_is_bounded_and_cleared_when_taken():
    claims = DeferredClaims(limit=2)
    app = (TENANT, PROJECT, APP_B)
    for n in (1, 2, 3):
        claims.record(app, DeferredClaim("s", "g", "c", f"{n}-0", f"m{n}"))
    assert claims.count(app) == 2  # the third waits for the autoclaim sweep
    assert [item.stream_id for item in claims.take(app)] == ["1-0", "2-0"]
    assert claims.count(app) == 0 and claims.take(app) == []
    assert claims.record(app, DeferredClaim("s", "g", "c", "4-0", "m4")) is True


@pytest.mark.asyncio
async def test_the_deferral_log_names_the_operation_never_the_payload(readiness, caplog):
    worker = _worker(object(), Counter())
    claim = DataBusClaim("messages", "1-0", _message(1, payload={"operation": "control.pull", "token": "s3cr3t"}),
                         {}, "c")
    with caplog.at_level(logging.INFO, logger="kdcube.data_bus.worker"):
        await worker._process_claim(claim)
    [line] = [r.getMessage() for r in caplog.records if "Deferring claim" in r.getMessage()]
    assert "operation=control.pull" in line and "rerun_on_ready=True" in line
    assert "s3cr3t" not in line and "token" not in line
    assert _remembered(APP_B) == 1


@pytest.mark.asyncio
async def test_a_claim_already_running_here_is_not_started_twice(readiness):
    worker = _worker(object(), Counter())
    started = Counter()

    async def process(claim):
        started[claim.stream_id] += 1
    worker._process_claim = process
    worker._keep_claim_owned = lambda claim: asyncio.Event().wait()
    claim = DataBusClaim("messages", "1-0", _message(1), {}, "c")
    worker._in_progress_ids.add("1-0")  # the autoclaim sweep handed it over and it is running
    await worker._process_owned_claim(claim)
    assert started == Counter()
    worker._in_progress_ids.clear()
    await worker._process_owned_claim(claim)
    assert started == Counter({"1-0": 1})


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


def _stream(redis, app: str = APP_B) -> RedisDataBusStream:
    return RedisDataBusStream(redis, tenant=TENANT, project=PROJECT, bundle_id=app)


async def _pending(redis, stream: RedisDataBusStream) -> list[tuple[str, str]]:
    entries = await redis.xpending_range(stream.messages_key, stream.group_name, "-", "+", 100)
    decode = lambda value: value.decode() if isinstance(value, bytes) else str(value)  # noqa: E731
    return [(decode(entry["message_id"]), decode(entry["consumer"])) for entry in entries]


@pytest.fixture
def fast_loop(monkeypatch):
    monkeypatch.setattr(worker_module, "DATA_BUS_CLAIM_BLOCK_MS", 100)


@needs_redis
@pytest.mark.asyncio
async def test_a_deferred_claim_runs_within_a_second_of_ready_not_after_the_autoclaim_idle(
        redis, readiness, fast_loop):
    assert stream_module.DATA_BUS_AUTOCLAIM_IDLE_MS >= 60000  # the sweep alone would take a minute
    stream, runs = _stream(redis), Counter()
    await stream.publish(_message(1))
    worker = _worker(stream, runs)
    task = asyncio.create_task(worker.run())
    try:
        await _until(lambda: _remembered(APP_B) == 1)
        await asyncio.sleep(0.5)
        assert runs == Counter()  # deferred, not run, not acknowledged
        assert await _pending(redis, stream) != []
        _ready(APP_B)
        elapsed = await _until(lambda: runs["b@1-m1"] == 1)
        assert elapsed < 2.0, elapsed
        assert await _pending(redis, stream) == []  # acknowledged
        assert _remembered(APP_B) == 0  # cleared on ready
    finally:
        await _stop(worker, task)


@needs_redis
@pytest.mark.asyncio
async def test_deferred_claims_of_two_applications_run_after_a_worker_restart(redis, readiness, fast_loop):
    runs = Counter()
    streams = {app: _stream(redis, app) for app in (APP_B, APP_C)}
    for app, stream in streams.items():
        for n in (1, 2):
            await stream.publish(_message(n, app))
    workers = {app: _worker(streams[app], runs, app=app, consumer=f"proc:{app}", capacity=2)
               for app in (APP_B, APP_C)}
    tasks = {app: asyncio.create_task(workers[app].run()) for app in workers}
    try:
        await _until(lambda: _remembered(APP_B) == 2 and _remembered(APP_C) == 2)
        # A reload stops the application's worker; the next one runs under the same consumer name.
        await _stop(workers[APP_B], tasks[APP_B])
        workers[APP_B] = _worker(streams[APP_B], runs, app=APP_B, consumer=f"proc:{APP_B}", capacity=2)
        tasks[APP_B] = asyncio.create_task(workers[APP_B].run())
        _ready(APP_B)
        await _until(lambda: runs["b@1-m1"] == 1 and runs["b@1-m2"] == 1, timeout=2.0)
        assert not any(key.startswith("c@1") for key in runs)  # the other application is still not ready
        assert _remembered(APP_C) == 2
        _ready(APP_C)
        await _until(lambda: runs["c@1-m1"] == 1 and runs["c@1-m2"] == 1, timeout=2.0)
        await asyncio.sleep(0.3)
        assert set(runs.values()) == {1}, runs
        for stream in streams.values():
            assert await _pending(redis, stream) == []
    finally:
        for app in workers:
            await _stop(workers[app], tasks[app])


@needs_redis
@pytest.mark.asyncio
async def test_an_application_that_never_becomes_ready_leaves_its_message_to_the_autoclaim_sweep(
        redis, readiness, fast_loop):
    stream, runs = _stream(redis), Counter()
    await stream.publish(_message(1))
    worker = _worker(stream, runs, consumer="c")
    task = asyncio.create_task(worker.run())
    try:
        await _until(lambda: _remembered(APP_B) == 1)
        await asyncio.sleep(1.2)
        assert runs == Counter()
        [(stream_id, owner)] = await _pending(redis, stream)
        assert owner == "c"  # still pending, never acknowledged or dropped
    finally:
        await _stop(worker, task)
    taken = await stream.claim_next(consumer_name="other", block_ms=10, autoclaim_idle_ms=1000)
    assert taken is not None and taken.stream_id == stream_id  # the sweep remains the fallback


@needs_redis
@pytest.mark.asyncio
async def test_a_claim_the_autoclaim_sweep_took_meanwhile_is_not_run_again_on_ready(redis, readiness, fast_loop):
    stream, runs = _stream(redis), Counter()
    await stream.publish(_message(1))
    worker = _worker(stream, runs, consumer="c")
    task = asyncio.create_task(worker.run())
    try:
        await _until(lambda: _remembered(APP_B) == 1)
        await asyncio.sleep(1.1)
        # Another worker's sweep takes it (its idle time passed) and is still running it.
        other = await stream.claim_next(consumer_name="d", block_ms=10, autoclaim_idle_ms=1000)
        assert other is not None
        _ready(APP_B)
        await _until(lambda: _remembered(APP_B) == 0)
        await asyncio.sleep(0.5)
        assert runs == Counter()  # not taken back from d
        assert [owner for _id, owner in await _pending(redis, stream)] == ["d"]
        assert await stream.reclaim_own(consumer_name="c", stream_id=other.stream_id) is None
        await stream.ack(other)  # d finishes it
        assert await stream.reclaim_own(consumer_name="d", stream_id=other.stream_id) is None  # acknowledged
    finally:
        await _stop(worker, task)
