# SPDX-License-Identifier: MIT
"""W1052: opt-in concurrent messages per application, a per-application timeout, and in-progress messages kept owned.

The real-Redis tests need a disposable Redis: DATA_BUS_TEST_REDIS_URL, or KDCUBE_TEST_REDIS_URL as exported by the
source test runner (each test flushes its database). The others run anywhere.
"""
from __future__ import annotations

import asyncio
import functools
import os
from collections import Counter
from urllib.parse import urlsplit, urlunsplit

import pytest

from kdcube_ai_app.apps.chat.sdk.runtime.data_bus import stream as stream_module
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus import worker as worker_module
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.stream import DataBusClaim, RedisDataBusStream
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.types import (
    DataBusHandlerSpec,
    DataBusMessage,
    application_handler_timeout,
    validate_handler_runtime_values,
)
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.worker import DataBusBundleWorker
from kdcube_ai_app.infra.plugin.bundle_loader import DATA_BUS_HANDLER_ATTR, data_bus_handler

REDIS_URL = os.getenv("DATA_BUS_TEST_REDIS_URL", "") or os.getenv("KDCUBE_TEST_REDIS_URL", "")
needs_redis = pytest.mark.skipif(not REDIS_URL, reason="requires a disposable Redis (DATA_BUS_TEST_REDIS_URL)")


def _message(n: int, subject: str = "work.run") -> DataBusMessage:
    return DataBusMessage(message_id=f"m{n}", tenant="t", project="p", bundle_id="b@1", subject=subject, payload={})


def _worker(stream, *specs: DataBusHandlerSpec, consumer: str = "c") -> DataBusBundleWorker:
    worker = object.__new__(DataBusBundleWorker)
    worker.stream = stream
    worker.handler_specs = {spec.subject: spec for spec in specs}
    worker.tenant, worker.project, worker.bundle_id = "t", "p", "b@1"
    worker.consumer_name = consumer
    worker._stop_event = asyncio.Event()
    return worker


class _QueueStream:
    """A stream stand-in: hands out queued claims, records acks; keep_claim always succeeds."""

    def __init__(self, messages: list[DataBusMessage]) -> None:
        self.queue = [DataBusClaim("messages", f"{i}-0", m, {}, "c") for i, m in enumerate(messages, 1)]
        self.acked: list[str] = []
        self.kept: Counter[str] = Counter()

    async def ensure_group(self) -> None:
        return None

    async def claim_next(self, **_kwargs):
        if self.queue:
            return self.queue.pop(0)
        await asyncio.sleep(0.01)
        return None

    async def keep_claim(self, claim) -> bool:
        self.kept[claim.stream_id] += 1
        return True

    async def ack(self, claim) -> None:
        self.acked.append(claim.stream_id)


class _Handler:
    """A _process_claim stand-in that records how many run at once, per subject too, and waits on a gate."""

    def __init__(self, stream) -> None:
        self.stream = stream
        self.active: Counter[str] = Counter()
        self.peak: Counter[str] = Counter()
        self.total_active = 0
        self.total_peak = 0
        self.gate = asyncio.Event()

    async def __call__(self, claim) -> None:
        subject = claim.message.subject
        self.active[subject] += 1
        self.total_active += 1
        self.peak[subject] = max(self.peak[subject], self.active[subject])
        self.total_peak = max(self.total_peak, self.total_active)
        try:
            await self.gate.wait()
            await self.stream.ack(claim)
        finally:
            self.active[subject] -= 1
            self.total_active -= 1


async def _until(predicate, timeout: float = 3.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.01)


# ---------------------------------------------------------------- settings


def test_the_decorator_carries_max_concurrency_and_checks_it():
    @data_bus_handler(subject="work.run", max_concurrency=4)
    async def handle(self, ctx, message):
        return None

    assert getattr(handle, DATA_BUS_HANDLER_ATTR).max_concurrency == 4

    @data_bus_handler(subject="work.default")
    async def default(self, ctx, message):
        return None

    assert getattr(default, DATA_BUS_HANDLER_ATTR).max_concurrency == 1  # today's behaviour unless asked
    for bad in (0, 65, True, "4"):
        with pytest.raises(ValueError):
            validate_handler_runtime_values(max_concurrency=bad)
    with pytest.raises(TypeError):
        data_bus_handler(subject="work.run", timeout_seconds=900)  # the timeout is per application, not per handler


def test_the_application_timeout_property_is_read_and_checked():
    """The operator: "then lets have the bus timeout configureable per app"."""

    read = worker_module._application_handler_timeout
    assert read("b@1", {"data_bus": {"handler_timeout_seconds": 900}}) == 900.0
    assert read("b@1", {"data_bus": {"handler_timeout_seconds": "1800"}}) == 1800.0  # descriptor text
    assert read("b@1", {}) is None and read("b@1", None) is None  # no property: the platform default
    for bad in (0, -5, "soon", True, 90000):
        assert application_handler_timeout(bad) is None
        assert read("b@1", {"data_bus": {"handler_timeout_seconds": bad}}) is None  # logged, default applies


# ---------------------------------------------------------------- concurrency


@pytest.mark.asyncio
async def test_default_one_runs_messages_one_at_a_time():
    stream = _QueueStream([_message(n) for n in range(3)])
    worker = _worker(stream, DataBusHandlerSpec(method_name="h", subject="work.run"))
    handler = _Handler(stream)
    worker._process_claim = handler
    assert worker.capacity == 1
    task = asyncio.create_task(worker.run())
    await _until(lambda: handler.total_active == 1)
    await asyncio.sleep(0.1)
    assert handler.total_active == 1 and len(stream.queue) == 2  # the next is not claimed while one runs
    handler.gate.set()
    await _until(lambda: len(stream.acked) == 3)
    worker.stop()
    await asyncio.wait_for(task, 3)
    assert handler.total_peak == 1


@pytest.mark.asyncio
async def test_up_to_n_messages_run_at_once_and_the_next_is_claimed_only_when_one_ends():
    stream = _QueueStream([_message(n) for n in range(5)])
    worker = _worker(stream, DataBusHandlerSpec(method_name="h", subject="work.run", max_concurrency=3))
    handler = _Handler(stream)
    worker._process_claim = handler
    task = asyncio.create_task(worker.run())
    await _until(lambda: handler.total_active == 3)
    await asyncio.sleep(0.1)
    assert handler.total_active == 3 and len(stream.queue) == 2
    handler.gate.set()
    await _until(lambda: len(stream.acked) == 5)
    worker.stop()
    await asyncio.wait_for(task, 3)
    assert handler.total_peak == 3


@pytest.mark.asyncio
async def test_each_handler_keeps_to_its_own_max_concurrency():
    # The application's capacity is the largest (3); a handler that asked for 1 still runs one at a time.
    stream = _QueueStream([_message(n, "work.serial") for n in range(3)] + [_message(9, "work.wide")])
    worker = _worker(stream, DataBusHandlerSpec(method_name="a", subject="work.wide", max_concurrency=3),
                     DataBusHandlerSpec(method_name="b", subject="work.serial"))
    handler = _Handler(stream)
    worker._process_claim = handler
    task = asyncio.create_task(worker.run())
    await asyncio.sleep(0.3)
    assert handler.peak["work.serial"] == 1
    handler.gate.set()
    await _until(lambda: len(stream.acked) == 4)
    worker.stop()
    await asyncio.wait_for(task, 3)
    assert handler.peak["work.serial"] == 1


@pytest.mark.asyncio
async def test_on_stop_in_flight_messages_finish_and_on_cancel_they_are_cancelled_unacked(monkeypatch):
    monkeypatch.setattr(worker_module, "DATA_BUS_DRAIN_SECONDS", 2.0)
    stream = _QueueStream([_message(n) for n in range(2)])
    worker = _worker(stream, DataBusHandlerSpec(method_name="h", subject="work.run", max_concurrency=2))
    handler = _Handler(stream)
    worker._process_claim = handler
    task = asyncio.create_task(worker.run())
    await _until(lambda: handler.total_active == 2)
    worker.stop()
    await asyncio.sleep(0.1)
    assert not task.done()  # draining
    handler.gate.set()
    await asyncio.wait_for(task, 3)
    assert sorted(stream.acked) == ["1-0", "2-0"]

    stream = _QueueStream([_message(n) for n in range(2)])
    worker = _worker(stream, DataBusHandlerSpec(method_name="h", subject="work.run", max_concurrency=2))
    handler = _Handler(stream)
    worker._process_claim = handler
    task = asyncio.create_task(worker.run())
    await _until(lambda: handler.total_active == 2)
    task.cancel()  # a reload or shutdown
    await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)
    assert stream.acked == [] and handler.total_active == 0  # left pending for reclaim


# ---------------------------------------------------------------- per-application timeout


@pytest.mark.asyncio
async def test_the_applications_timeout_is_honoured(monkeypatch):
    class Comm:
        def service_event(self, **kwargs):
            return None

    class Bundle:
        async def slow(self, ctx, value):
            await asyncio.sleep(1.0)
            return {"status": "ok"}

        async def quick(self, ctx, value):
            await asyncio.sleep(0.05)
            return {"status": "ok"}

    async def workflow(*args, **kwargs):
        return Bundle(), None

    async def nothing(**kwargs):
        return None

    async def pool():
        return None

    monkeypatch.setattr(worker_module, "get_workflow_instance_async", workflow)
    monkeypatch.setattr(worker_module, "_refresh_bundle_props", nothing)
    monkeypatch.setattr(worker_module, "_make_reply_comm", lambda **kwargs: Comm())
    for name in ("make_local_bundle_operation_caller", "make_local_bundle_operation_stream_caller",
                 "make_local_bundle_named_service_caller"):
        monkeypatch.setattr(worker_module, name, lambda **kwargs: object())
    monkeypatch.setattr("kdcube_ai_app.apps.chat.ingress.resolvers.get_pg_pool", pool)
    worker = object.__new__(DataBusBundleWorker)
    worker.bundle_spec, worker.bundle_config, worker.bundle_id = object(), object(), "b@1"
    worker.redis, worker.relay = object(), None
    claim = DataBusClaim("messages", "1-0", _message(1), {}, "c")

    worker.handler_timeout_seconds = 0.2  # the application's data_bus.handler_timeout_seconds
    with pytest.raises(asyncio.TimeoutError):
        await worker._invoke_handler(claim, DataBusHandlerSpec(method_name="slow", subject="work.run"))
    worker.handler_timeout_seconds = None  # no property: the platform default (120 s) applies
    result, _ = await worker._invoke_handler(claim, DataBusHandlerSpec(method_name="slow", subject="work.run"))
    assert result.status == "ok"


# ---------------------------------------------------------------- claim ownership (real Redis)


@pytest.fixture
async def redis():
    from redis.asyncio import Redis

    # Each xdist worker flushes only its own database (gw0 -> 1, gw1 -> 2, ...), so parallel runs never collide.
    # The database goes in the URL path: redis-py lets a database in the URL override a db= argument.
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


def _stream(redis) -> RedisDataBusStream:
    return RedisDataBusStream(redis, tenant="t", project="p", bundle_id="b@1")


async def _owner(redis, stream, stream_id: str) -> str:
    [entry] = await redis.xpending_range(stream.messages_key, stream.group_name, stream_id, stream_id, 1)
    name = entry["consumer"]
    return name.decode() if isinstance(name, bytes) else str(name)


@needs_redis
@pytest.mark.asyncio
async def test_keep_claim_resets_the_idle_time_and_never_takes_a_message_back(redis):
    stream = _stream(redis)
    await stream.publish(_message(1))
    claim = await stream.claim_next(consumer_name="a", block_ms=10)
    assert claim is not None
    await asyncio.sleep(1.1)
    assert await stream.keep_claim(claim) is True  # still ours: idle time reset
    assert await stream.claim_next(consumer_name="b", block_ms=10, autoclaim_idle_ms=1000) is None
    await asyncio.sleep(1.1)  # nobody keeps it now: worker a really stopped
    taken = await stream.claim_next(consumer_name="b", block_ms=10, autoclaim_idle_ms=1000)
    assert taken is not None and taken.stream_id == claim.stream_id
    assert await stream.keep_claim(claim) is False  # a's late refresh does not take it back
    assert await _owner(redis, stream, claim.stream_id) == "b"
    await stream.ack(taken)
    assert await stream.keep_claim(taken) is False  # acknowledged: nothing to keep


async def _two_workers_one_long_message(redis, monkeypatch, *, keep: bool) -> Counter:
    """A handler running 2.5 s against a 1 s autoclaim idle time, with a second worker polling the same group."""
    monkeypatch.setattr(worker_module, "DATA_BUS_CLAIM_BLOCK_MS", 100)
    monkeypatch.setattr(worker_module, "DATA_BUS_CLAIM_KEEP_INTERVAL_SECONDS", 0.3)
    if not keep:  # the behaviour before W1052: nothing refreshes a running message's idle time
        async def never(self, claim):
            await asyncio.Event().wait()
        monkeypatch.setattr(DataBusBundleWorker, "_keep_claim_owned", never)
    runs: Counter = Counter()
    first_started = asyncio.Event()

    def make(consumer: str) -> DataBusBundleWorker:
        stream = _stream(redis)
        stream.claim_next = functools.partial(stream.claim_next, autoclaim_idle_ms=1000)
        worker = _worker(stream, DataBusHandlerSpec(method_name="h", subject="work.run"), consumer=consumer)

        async def handle(claim):
            runs[claim.stream_id] += 1
            first_started.set()
            await asyncio.sleep(2.5)
            await stream.ack(claim)
        worker._process_claim = handle
        return worker

    await _stream(redis).publish(_message(1))
    a, b = make("worker-a"), make("worker-b")
    task_a = asyncio.create_task(a.run())
    await asyncio.wait_for(first_started.wait(), 3)
    task_b = asyncio.create_task(b.run())
    await asyncio.sleep(4.5)
    for worker in (a, b):
        worker.stop()
    await asyncio.wait_for(asyncio.gather(task_a, task_b), 6)
    return runs


@needs_redis
@pytest.mark.asyncio
async def test_before_the_fix_a_handler_running_past_the_autoclaim_idle_time_runs_twice(redis, monkeypatch):
    runs = await _two_workers_one_long_message(redis, monkeypatch, keep=False)
    assert list(runs.values()) == [2], runs  # the double run W1052 fixes


@needs_redis
@pytest.mark.asyncio
async def test_a_message_kept_owned_runs_once_even_past_the_autoclaim_idle_time(redis, monkeypatch):
    runs = await _two_workers_one_long_message(redis, monkeypatch, keep=True)
    assert list(runs.values()) == [1], runs
