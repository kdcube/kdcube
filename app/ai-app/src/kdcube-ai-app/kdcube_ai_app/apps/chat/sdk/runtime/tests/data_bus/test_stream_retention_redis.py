"""Data Bus retention never drops unread or pending work, on a real disposable Redis.

Only the message stream changed: results and DLQ keep their count caps (the DLQ size and age bounds are
in test_dlq_bounds_redis.py). Set DATA_BUS_TEST_REDIS_URL to a
disposable Redis (never a running KDCube Redis: each test flushes its own
database). The script computes the acknowledged boundary on every version; run it on Redis 7, 8.4 and the live
8.x (XTRIM's own ACKED option removed nothing with "~ ... LIMIT" on 8.4.0). Old entries get explicit stream IDs far in the past, so no test sleeps. The fixture sets
stream-node-max-entries to 1 so the approximate (``~``) trim the stream uses removes exactly the eligible
entries; the default node size only makes it trim less, never more.
"""
from __future__ import annotations

import asyncio
import os

import pytest

from kdcube_ai_app.apps.chat.sdk.runtime.data_bus import stream as stream_module
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.stream import RedisDataBusStream
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.types import DataBusMessage

REDIS_URL = os.getenv("DATA_BUS_TEST_REDIS_URL", "")
pytestmark = pytest.mark.skipif(not REDIS_URL, reason="requires a disposable Redis (DATA_BUS_TEST_REDIS_URL)")

OLD = 1_000_000  # 1970: always outside any retention window


@pytest.fixture
async def redis():
    from redis.asyncio import Redis

    client = Redis.from_url(REDIS_URL)
    await client.flushdb()
    await client.config_set("stream-node-max-entries", 1)
    stream_module._LAST_TRIM.clear()
    stream_module._GROUP_READY.clear()
    try:
        yield client
    finally:
        await client.flushdb()
        await client.config_set("stream-node-max-entries", 100)
        await client.aclose()


def _stream(redis, **kwargs):
    kwargs.setdefault("message_retention_seconds", 21600)   # the trim by age; the default has its own tests below
    return RedisDataBusStream(redis, tenant="t", project="p", bundle_id="b@1", trim_interval_seconds=0, **kwargs)


MESSAGE = DataBusMessage(message_id="m", tenant="t", project="p", bundle_id="b@1", subject="s", payload={})


async def _old(redis, key, count, *, start=1):
    return [await redis.xadd(key, {"json": MESSAGE.to_json()}, id=f"{OLD}-{n}") for n in range(start, start + count)]


async def _ids(redis, key):
    return [entry_id.decode() for entry_id, _ in await redis.xrange(key)]


async def _read(redis, stream, group, count):
    response = await redis.xreadgroup(group, "c1", {stream.messages_key: ">"}, count=count)
    return [entry_id.decode() for entry_id, _ in response[0][1]] if response else []


async def _trim(stream):
    return await stream.trim(force=True)


@pytest.mark.asyncio
async def test_a_pending_entry_past_the_window_is_kept_and_acknowledged_ones_before_it_go(redis):
    stream = _stream(redis)
    await stream.ensure_group()
    old = await _old(redis, stream.messages_key, 5)
    assert await _read(redis, stream, stream.group_name, 5) == [i.decode() for i in old]
    for entry_id in old[:3]:
        await redis.xack(stream.messages_key, stream.group_name, entry_id)

    await _trim(stream)

    assert await _ids(redis, stream.messages_key) == [f"{OLD}-4", f"{OLD}-5"]
    pending = await redis.xpending(stream.messages_key, stream.group_name)
    assert pending["pending"] == 2


@pytest.mark.asyncio
async def test_unread_entries_with_no_pending_are_never_trimmed(redis):
    stream = _stream(redis)
    await stream.ensure_group()
    await _old(redis, stream.messages_key, 4)

    await _trim(stream)

    assert len(await _ids(redis, stream.messages_key)) == 4


@pytest.mark.asyncio
async def test_a_lagging_second_group_keeps_what_the_first_group_acknowledged(redis):
    stream = _stream(redis)
    await stream.ensure_group()
    await redis.xgroup_create(stream.messages_key, "lagging", id="0-0")
    old = await _old(redis, stream.messages_key, 3)
    await _read(redis, stream, stream.group_name, 3)
    for entry_id in old:
        await redis.xack(stream.messages_key, stream.group_name, entry_id)

    await _trim(stream)

    assert len(await _ids(redis, stream.messages_key)) == 3


@pytest.mark.asyncio
async def test_a_stream_without_any_group_is_kept(redis):
    stream = _stream(redis)
    await _old(redis, stream.messages_key, 3)

    assert await _trim(stream) == -1
    assert len(await _ids(redis, stream.messages_key)) == 3


@pytest.mark.asyncio
async def test_acknowledged_entries_inside_the_window_stay(redis):
    stream = _stream(redis)
    await stream.ensure_group()
    old = await _old(redis, stream.messages_key, 2)
    young = [await redis.xadd(stream.messages_key, {"json": "{}"}) for _ in range(2)]
    await _read(redis, stream, stream.group_name, 4)
    for entry_id in old + young:
        await redis.xack(stream.messages_key, stream.group_name, entry_id)

    await _trim(stream)

    assert await _ids(redis, stream.messages_key) == [i.decode() for i in young]


@pytest.mark.asyncio
async def test_the_terminal_ack_path_trims_and_keeps_what_is_still_pending(redis):
    """Through the public API: publish, claim two, ack one; the ack's trim removes only the acked old entry."""
    stream = _stream(redis)
    await stream.ensure_group()
    await _old(redis, stream.messages_key, 2)
    first = await stream.claim_next(consumer_name="c1", block_ms=1)
    second = await stream.claim_next(consumer_name="c1", block_ms=1)
    assert (first.stream_id, second.stream_id) == (f"{OLD}-1", f"{OLD}-2")

    await stream.ack(first)

    assert await _ids(redis, stream.messages_key) == [f"{OLD}-2"]


@pytest.mark.asyncio
async def test_publish_creates_the_handler_group_before_the_first_entry(redis):
    stream = _stream(redis)
    await stream.publish(MESSAGE)

    groups = await redis.xinfo_groups(stream.messages_key)
    assert [g["name"].decode() for g in groups] == [stream.group_name]
    assert len(await _ids(redis, stream.messages_key)) == 1


@pytest.mark.asyncio
async def test_publish_never_trims_by_count(redis):
    stream = _stream(redis)
    for _ in range(300):
        await stream.publish(MESSAGE)

    assert await redis.xlen(stream.messages_key) == 300


@pytest.mark.asyncio
async def test_results_are_kept_by_key_and_the_streams_keep_their_count_caps(redis):
    """The DLQ has no consumer group; its count cap is unchanged. Results are kept per caller, by key; their stream
    copy, kept for one release for callers of the earlier version, keeps its count cap."""
    from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.types import DataBusResult

    stream = _stream(redis, result_stream_maxlen=128, dlq_stream_maxlen=128)
    for n in range(400):
        await stream.write_result(DataBusResult(message_id=f"m{n}", status="ok", subject="s"), wait_ms=1_000)
        await stream.write_dlq(MESSAGE, reason="r")
    assert len(await redis.keys("*:result:m*")) == 400
    assert 128 <= await redis.xlen(stream.results_key) < 400
    assert 128 <= await redis.xlen(stream.dlq_key) < 400


@pytest.mark.asyncio
async def test_one_trim_removes_at_most_its_limit(redis):
    stream = _stream(redis, trim_limit=10)
    await stream.ensure_group()
    old = await _old(redis, stream.messages_key, 50)
    await _read(redis, stream, stream.group_name, 50)
    await redis.xack(stream.messages_key, stream.group_name, *old)

    removed = await _trim(stream)

    assert 0 < removed <= 10
    assert await redis.xlen(stream.messages_key) == 50 - removed


def _in_flight(redis, **kwargs):
    return _stream(redis, message_retention_seconds=0, **kwargs)


@pytest.mark.asyncio
async def test_a_finished_message_leaves_the_stream_at_once_and_one_in_flight_stays(redis):
    stream = _in_flight(redis)
    for _ in range(3):
        await stream.publish(MESSAGE)
    hanging = await stream.claim_next(consumer_name="c1", block_ms=1)
    finished = await stream.claim_next(consumer_name="c1", block_ms=1)

    await stream.ack(finished)

    left = await _ids(redis, stream.messages_key)
    assert len(left) == 2 and hanging.stream_id in left and finished.stream_id not in left
    assert (await redis.xpending(stream.messages_key, stream.group_name))["pending"] == 1
    await stream.ack(await stream.claim_next(consumer_name="c1", block_ms=1))   # the hanging one holds nobody back
    assert await _ids(redis, stream.messages_key) == [hanging.stream_id]


@pytest.mark.asyncio
async def test_a_message_whose_worker_died_is_taken_by_another_worker(redis):
    stream = _in_flight(redis)
    await stream.publish(MESSAGE)
    lost = await stream.claim_next(consumer_name="dead", block_ms=1)

    taken = await stream.claim_next(consumer_name="alive", block_ms=1, autoclaim_idle_ms=0)

    assert taken.stream_id == lost.stream_id and taken.message.message_id == MESSAGE.message_id


@pytest.mark.asyncio
async def test_a_finished_message_stays_while_a_second_group_needs_it(redis):
    stream = _in_flight(redis)
    await stream.publish(MESSAGE)
    await redis.xgroup_create(stream.messages_key, "second", id="0-0")
    claim = await stream.claim_next(consumer_name="c1", block_ms=1)

    await stream.ack(claim)
    assert await _ids(redis, stream.messages_key) == [claim.stream_id]

    await _read(redis, stream, "second", 1)
    await redis.xack(stream.messages_key, "second", claim.stream_id)
    await stream.publish(MESSAGE)
    await _read(redis, stream, "second", 1)
    await asyncio.sleep(0.01)   # as below: past the millisecond of the entries
    await stream.ack(await stream.claim_next(consumer_name="c1", block_ms=1))
    assert claim.stream_id not in await _ids(redis, stream.messages_key)


@pytest.mark.asyncio
async def test_messages_kept_by_an_earlier_window_are_removed(redis):
    kept = _stream(redis)
    for _ in range(4):
        await kept.publish(MESSAGE)
        await kept.ack(await kept.claim_next(consumer_name="c1", block_ms=1))
    assert len(await _ids(redis, kept.messages_key)) == 4
    stream = _in_flight(redis)
    await asyncio.sleep(0.01)   # the trim keeps entries of the current millisecond; the next trim removes them

    await stream.publish(MESSAGE)
    await stream.ack(await stream.claim_next(consumer_name="c1", block_ms=1))

    assert await _ids(redis, stream.messages_key) == []


@pytest.mark.asyncio
async def test_a_result_is_stored_only_for_a_publisher_that_waits(redis):
    from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.types import DataBusResult

    stream = _in_flight(redis)
    large = DataBusResult(message_id="m", status="ok", subject="s", data={"rows": "x" * 50_000})

    assert await stream.write_result(large) == ""
    assert await redis.keys("*result*") == []
    assert await stream.write_result(large, wait_ms=0)      # a wait of zero is still declared
    assert len(await redis.keys("*result*")) == 3           # the result's key, its body and (one release) the stream


@pytest.mark.asyncio
async def test_results_no_publisher_can_still_wait_for_are_removed(redis):
    stream = _in_flight(redis)
    await _old(redis, stream.results_key, 3)
    young = await redis.xadd(stream.results_key, {"json": "{}"})

    await stream.publish(MESSAGE)
    await stream.ack(await stream.claim_next(consumer_name="c1", block_ms=1))

    assert await _ids(redis, stream.results_key) == [young.decode()]
