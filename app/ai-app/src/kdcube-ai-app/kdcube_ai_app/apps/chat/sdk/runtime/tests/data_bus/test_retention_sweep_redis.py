"""The retention sweep holds every Data Bus stream to its age rule with no request touching it, on a real Redis.

Set DATA_BUS_TEST_REDIS_URL to a disposable Redis (never a running KDCube Redis: each test flushes its database).
Old entries get explicit stream IDs far in the past, so no test sleeps; stream-node-max-entries is 1 so an
approximate trim removes exactly the eligible entries.
"""
from __future__ import annotations

import os

import pytest

from kdcube_ai_app.apps.chat.sdk.runtime.data_bus import stream as stream_module
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.retention_sweep import (
    deletes_allowed,
    next_previous,
    sweep_data_bus_streams,
    sweep_marker_key,
)
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.stream import RedisDataBusStream
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.types import DataBusMessage, DataBusResult

REDIS_URL = os.getenv("DATA_BUS_TEST_REDIS_URL", "")
pytestmark = pytest.mark.skipif(not REDIS_URL, reason="requires a disposable Redis (DATA_BUS_TEST_REDIS_URL)")

OLD = 1_000_000  # 1970: outside every window
MESSAGE = DataBusMessage(message_id="m", tenant="t", project="p", bundle_id="b@1", subject="s", payload={})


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


def _stream(redis, bundle_id="b@1"):
    return RedisDataBusStream(redis, tenant="t", project="p", bundle_id=bundle_id, trim_interval_seconds=0)


async def _old(redis, key, count):
    for n in range(1, count + 1):
        await redis.xadd(key, {"json": MESSAGE.to_json()}, id=f"{OLD}-{n}")


async def _sweep(redis, deployed=("b@1",), **kwargs):
    kwargs.setdefault("message_retention_seconds", 0)
    return await sweep_data_bus_streams(redis, tenant="t", project="p", deployed_bundle_ids=deployed, force=True,
                                        **kwargs)


@pytest.mark.asyncio
async def test_an_idle_stream_of_an_app_no_longer_deployed_is_deleted_with_its_group(redis):
    gone = _stream(redis, "gone@1")
    await _old(redis, gone.messages_key, 3)
    await redis.xgroup_create(gone.messages_key, "g", id="0")

    report = await _sweep(redis, deployed=("b@1",))

    assert not await redis.exists(gone.messages_key)
    assert report.deleted == 1


@pytest.mark.asyncio
async def test_an_idle_stream_nobody_consumes_is_deleted_even_for_a_deployed_app(redis):
    """No consumer group: nothing reads it (on one runtime, a news app's 8,000 entries)."""
    stream = _stream(redis)
    await _old(redis, stream.messages_key, 5)

    await _sweep(redis)

    assert not await redis.exists(stream.messages_key)


@pytest.mark.asyncio
async def test_a_deployed_apps_consumed_stream_is_never_deleted_and_keeps_unread_work(redis):
    stream = _stream(redis)
    await _old(redis, stream.messages_key, 4)
    await redis.xgroup_create(stream.messages_key, stream.group_name, id="0")   # nothing read yet

    report = await _sweep(redis)

    assert await redis.xlen(stream.messages_key) == 4, "unread entries of a deployed app stay"
    assert report.deleted == 0


@pytest.mark.asyncio
async def test_a_deployed_apps_acknowledged_entries_leave_without_a_request(redis):
    stream = _stream(redis)
    await _old(redis, stream.messages_key, 3)
    await redis.xgroup_create(stream.messages_key, stream.group_name, id="0")
    read = await redis.xreadgroup(stream.group_name, "c1", {stream.messages_key: ">"}, count=2)
    await redis.xack(stream.messages_key, stream.group_name, *[entry_id for entry_id, _ in read[0][1]])

    report = await _sweep(redis)

    remaining = [entry_id.decode() for entry_id, _ in await redis.xrange(stream.messages_key)]
    assert remaining[-1] == f"{OLD}-3", "the unread entry stays"
    assert f"{OLD}-1" not in remaining
    assert report.trimmed_entries["messages"] >= 1


@pytest.mark.asyncio
async def test_a_recent_stream_of_an_app_no_longer_deployed_is_trimmed_not_deleted(redis):
    gone = _stream(redis, "gone@1")
    await _old(redis, gone.results_key, 3)
    young = await redis.xadd(gone.results_key, {"json": "{}"})

    await _sweep(redis, deployed=())

    assert [entry_id for entry_id, _ in await redis.xrange(gone.results_key)] == [young], \
        "written lately, so kept; results no caller can wait for removed"


@pytest.mark.asyncio
async def test_old_dlq_entries_leave_by_the_dlqs_own_window(redis):
    stream = _stream(redis)
    await _old(redis, stream.dlq_key, 2)
    young = await redis.xadd(stream.dlq_key, {"json": "{}"})

    await _sweep(redis)

    assert [entry_id for entry_id, _ in await redis.xrange(stream.dlq_key)] == [young]


@pytest.mark.asyncio
async def test_one_replica_sweeps_per_interval_and_other_scopes_are_untouched(redis):
    other = RedisDataBusStream(redis, tenant="t2", project="p", bundle_id="x@1")
    await _old(redis, other.messages_key, 2)
    await _old(redis, _stream(redis, "gone@1").messages_key, 2)

    first = await sweep_data_bus_streams(redis, tenant="t", project="p", deployed_bundle_ids=("b@1",),
                                         interval_seconds=60)
    second = await sweep_data_bus_streams(redis, tenant="t", project="p", deployed_bundle_ids=("b@1",),
                                          interval_seconds=60)

    assert first.ran and first.deleted == 1
    assert not second.ran, "the marker holds the next replica off for the interval"
    assert 0 < await redis.ttl(sweep_marker_key(tenant="t", project="p")) <= 60
    assert await redis.xlen(other.messages_key) == 2, "another tenant's streams are not this sweep's"


@pytest.mark.asyncio
async def test_result_keys_and_other_data_bus_keys_are_left_alone(redis):
    stream = _stream(redis)
    await stream.write_result(DataBusResult(message_id="r1", subject="s", data={"ok": True}), wait_ms=1_000)
    await redis.set("kdcube:data-bus:t:p:b@1:live-run:x", "1", ex=60)

    report = await _sweep(redis)

    assert await redis.exists(f"{stream.results_key[:-len(':results')]}:result:r1")
    assert await redis.exists("kdcube:data-bus:t:p:b@1:live-run:x")
    assert report.streams == 1, "only the results stream (its one-release copy) is a stream"


@pytest.mark.asyncio
@pytest.mark.parametrize("deployed, previous", [((), None), ((), ("b@1",)), (("b@1",), ("b@1", "other@1"))])
async def test_an_empty_or_shrunk_deployed_set_deletes_nothing_and_still_trims(redis, deployed, previous):
    """A reconcile that read an empty or partial registry would make every app look undeployed."""
    stream = _stream(redis)
    gone = _stream(redis, "gone@1")
    await _old(redis, stream.messages_key, 2)
    await redis.xgroup_create(stream.messages_key, stream.group_name, id="0")
    await _old(redis, gone.messages_key, 2)
    await _old(redis, stream.dlq_key, 2)
    young = await redis.xadd(stream.dlq_key, {"json": "{}"})

    report = await _sweep(redis, deployed=deployed, previous_deployed_bundle_ids=previous)

    assert not report.deletes_allowed and report.deleted == 0
    assert await redis.xlen(stream.messages_key) == 2 and await redis.xlen(gone.messages_key) == 2
    assert [entry_id for entry_id, _ in await redis.xrange(stream.dlq_key)] == [young], "it still trims"


@pytest.mark.asyncio
async def test_a_removal_is_deleted_once_the_smaller_set_has_held_for_a_sweep(redis):
    gone = _stream(redis, "gone@1")
    await _old(redis, gone.messages_key, 2)
    await redis.xgroup_create(gone.messages_key, "g", id="0")

    shrunk = await _sweep(redis, deployed=("b@1",), previous_deployed_bundle_ids=("b@1", "gone@1"))
    assert shrunk.deleted == 0 and await redis.exists(gone.messages_key)

    held = await _sweep(redis, deployed=("b@1",), previous_deployed_bundle_ids=("b@1",))
    assert held.deleted == 1 and not await redis.exists(gone.messages_key)


def test_an_empty_read_then_a_partial_one_still_counts_as_a_shrink():
    full = {"a@1", "b@1"}
    previous = next_previous(None, full)
    previous = next_previous(previous, set())          # a transient empty read: delete nothing, keep the full set
    assert previous == full
    assert not deletes_allowed({"a@1"}, previous), "the partial read after it is a shrink"
    assert deletes_allowed(full, previous)


@pytest.mark.asyncio
async def test_each_deleted_stream_is_logged_by_its_kind_and_app_never_its_content(redis, caplog):
    gone = _stream(redis, "gone@1")
    await _old(redis, gone.messages_key, 2)

    with caplog.at_level("INFO", logger="kdcube.data_bus.retention_sweep"):
        report = await _sweep(redis, deployed=("b@1",))

    assert report.deleted == 1
    lines = [r.getMessage() for r in caplog.records if "deleted idle stream" in r.getMessage()]
    assert lines == ["[data_bus.sweep] deleted idle stream key_kind=messages bundle=gone@1 deployed=False"]
