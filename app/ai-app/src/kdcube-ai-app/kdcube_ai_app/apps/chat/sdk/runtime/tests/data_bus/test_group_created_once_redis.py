"""A waiting queue reader creates its consumer group once, and restores a group that Redis lost.

On a real disposable Redis: set DATA_BUS_TEST_REDIS_URL (never a running KDCube Redis: each test flushes its
own database).
"""
from __future__ import annotations

import asyncio
import os

import pytest

from kdcube_ai_app.apps.chat.sdk.runtime.data_bus import stream as stream_module
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.stream import RedisDataBusStream
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.types import DataBusMessage
from kdcube_ai_app.infra.jobs.stream import RedisBackgroundJobStream

REDIS_URL = os.getenv("DATA_BUS_TEST_REDIS_URL", "")
pytestmark = pytest.mark.skipif(not REDIS_URL, reason="requires a disposable Redis (DATA_BUS_TEST_REDIS_URL)")


@pytest.fixture
async def redis():
    from redis.asyncio import Redis

    client = Redis.from_url(REDIS_URL)
    await client.flushdb()
    await client.config_resetstat()
    stream_module._GROUP_READY.clear()
    try:
        yield client
    finally:
        await client.flushdb()
        await client.aclose()


async def _group_creations(redis) -> int:
    stats = await redis.info("commandstats")
    return int((stats.get("cmdstat_xgroup|create") or {}).get("calls", 0))


def _bus(redis):
    return RedisDataBusStream(redis, tenant="t", project="p", bundle_id="b@1")


def _message(message_id):
    return DataBusMessage(message_id=message_id, tenant="t", project="p", bundle_id="b@1", subject="s", payload={})


async def test_the_data_bus_creates_the_group_once(redis):
    bus = _bus(redis)
    await bus.ensure_group()
    for number in range(5):
        assert await bus.claim_next(consumer_name="w", block_ms=1) is None
        await bus.publish(_message(f"m{number}"))
        claim = await bus.claim_next(consumer_name="w", block_ms=50)
        assert claim.message.message_id == f"m{number}"
        await bus.ack(claim)
    assert (await redis.xpending(bus.messages_key, bus.group_name))["pending"] == 0
    assert await _group_creations(redis) == 1


@pytest.mark.parametrize("lost", ["stream", "group"])
async def test_the_data_bus_restores_a_lost_group_and_reads_what_waits(redis, lost):
    bus = _bus(redis)
    assert await bus.claim_next(consumer_name="w", block_ms=1) is None
    if lost == "stream":
        await redis.delete(bus.messages_key)
    else:
        await redis.xgroup_destroy(bus.messages_key, bus.group_name)
    await bus.publish(_message("kept"))
    assert await bus.claim_next(consumer_name="w", block_ms=1) is None
    assert (await bus.claim_next(consumer_name="w", block_ms=50)).message.message_id == "kept"


async def test_the_data_bus_restores_a_group_lost_while_it_waits(redis):
    bus = _bus(redis)
    assert await bus.claim_next(consumer_name="w", block_ms=1) is None
    waiting = asyncio.create_task(bus.claim_next(consumer_name="w", block_ms=5000))
    for _ in range(200):
        if (await redis.info("clients"))["blocked_clients"]:
            break
        await asyncio.sleep(0.01)
    await redis.delete(bus.messages_key)
    assert await asyncio.wait_for(waiting, 3) is None
    await bus.publish(_message("after"))
    assert (await bus.claim_next(consumer_name="w", block_ms=50)).message.message_id == "after"


async def test_the_job_queue_creates_each_group_once_and_restores_a_lost_one(redis):
    jobs = RedisBackgroundJobStream(redis, tenant="t", project="p")
    queues = ("registered", "anonymous")

    async def claim():
        return await jobs.claim_next(consumer_name="w", queue_order=queues)

    for number in range(3):
        assert await claim() is None
        await jobs.enqueue(work_kind="k", payload={}, queue_label="registered", job_id=f"j{number}")
        claimed = await claim()
        assert claimed.job.job_id == f"j{number}"
        await jobs.ack(claimed)
    assert await _group_creations(redis) == len(queues)

    await redis.delete(jobs.stream_key("registered"))
    await jobs.enqueue(work_kind="k", payload={}, queue_label="registered", job_id="kept")
    assert await claim() is None
    assert (await claim()).job.job_id == "kept"
