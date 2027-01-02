"""Being busy is no reason to refuse: the gateway counts every process that is there and takes work.

The heartbeats are written by the real heartbeat manager, at a given load. The tests of the admission script itself
need a disposable Redis (DATA_BUS_TEST_REDIS_URL; each test flushes its database).
"""
from __future__ import annotations

import json
import os
import time

import pytest

from kdcube_ai_app.auth.sessions import UserType
from kdcube_ai_app.infra.availability.health_and_heartbeat import (
    MultiprocessDistributedMiddleware, ProcessHeartbeatManager, takes_work)
from kdcube_ai_app.infra.gateway import backpressure
from kdcube_ai_app.infra.gateway.backpressure import AtomicBackpressureManager
from kdcube_ai_app.infra.gateway.definitions import DynamicCapacityCalculator
from kdcube_ai_app.infra.gateway.tests.test_queue_depths import _gateway_config
from kdcube_ai_app.infra.metrics.system_monitoring import _build_actual_processes_data

ONE = 9 + 30   # what a process with 10 places adds: 10 less the buffer of 10 %, and a queue of three times 10
ACCEPTING = {"processor": {"draining": False, "host_draining": False, "accepting_new_tasks": True}}
HOST_DRAINING = {"processor": {"draining": False, "host_draining": True, "accepting_new_tasks": False}}
STOPPING = {"processor": {"draining": True, "host_draining": False, "accepting_new_tasks": False}}


class _Store:
    """The few Redis commands a heartbeat and its reader use."""

    def __init__(self):
        self.values, self.index = {}, {}

    async def setex(self, key, _ttl, value):
        self.values[key] = value

    async def get(self, key):
        return self.values.get(key)

    async def keys(self, _pattern):
        return [key for key in self.values if ":process:" in key]

    async def expire(self, *_args):
        return True

    async def sadd(self, *_args):
        return 1

    async def zadd(self, key, members):
        self.index.setdefault(key, {}).update(members)

    async def zrange(self, key, _start, _end):
        return list(self.index.get(key, {}))

    async def zrem(self, key, member):
        self.index.get(key, {}).pop(member, None)

    async def zremrangebyscore(self, key, _low, high):
        for member, score in list(self.index.get(key, {}).items()):
            if score <= high:
                del self.index[key][member]


async def _heartbeat(redis, pid, load, metadata=ACCEPTING, *, service="proc", age=0):
    middleware = MultiprocessDistributedMiddleware("redis://example", "tenant-a", "project-a", "instance-1")
    middleware.redis = redis
    manager = ProcessHeartbeatManager(middleware, "chat", service, process_id=pid, max_capacity=10)
    manager.set_load(load)
    await middleware.send_process_heartbeat("chat", service, pid, manager.current_load, manager.max_capacity, None,
                                            manager.health_status, metadata)
    if age:
        key = f"{middleware.PROCESS_HEARTBEAT_PREFIX}:instance-1:chat:{service}:{pid}"
        old = time.time() - age
        await redis.setex(key, 60, json.dumps({**json.loads(await redis.get(key)), "last_heartbeat": old}))


async def _capacity(redis):
    config = _gateway_config()
    manager = AtomicBackpressureManager("redis://example", config, monitor=None)
    manager.redis = redis
    return await backpressure._get_capacity_from_process_index(
        redis=redis, capacity_prefix=manager.CAPACITY_PREFIX, service_type="chat", service_name="proc",
        heartbeat_timeout_seconds=30, capacity_buffer=0.1, queue_depth_multiplier=3.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("load", [0, 7, 8, 9, 10])
async def test_the_load_never_hides_a_process(load):
    redis = _Store()
    for pid in (1, 2):
        await _heartbeat(redis, pid, load)
    assert await _capacity(redis) == (2, 2 * ONE)


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", [HOST_DRAINING, STOPPING])
async def test_an_ending_process_does_not_count_beside_one_that_takes_work(ending):
    redis = _Store()
    await _heartbeat(redis, 1, 9)
    await _heartbeat(redis, 2, 0, ending)
    assert await _capacity(redis) == (1, ONE)


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", [HOST_DRAINING, STOPPING])
async def test_ending_processes_alone_give_no_capacity(ending):
    redis = _Store()
    for pid in (1, 2):
        await _heartbeat(redis, pid, 0, ending)
    assert await _capacity(redis) == (0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("places", [0, -10, None, "many"])
async def test_a_process_without_a_usable_number_of_places_changes_nothing(places):
    redis = _Store()
    await _heartbeat(redis, 1, 9)
    await _heartbeat(redis, 2, 0)
    key = next(key for key in redis.values if key.endswith(":2"))
    redis.values[key] = json.dumps({**json.loads(redis.values[key]), "max_capacity": places})
    assert await _capacity(redis) == (1, ONE)


@pytest.mark.asyncio
async def test_a_stale_process_and_another_service_count_for_nothing():
    redis = _Store()
    await _heartbeat(redis, 1, 0, age=31)
    await _heartbeat(redis, 2, 0, service="rest")
    assert await _capacity(redis) == (0, 0)


@pytest.mark.parametrize("metadata", [None, {}, {"processor": None}, {"processor": {}}, {"sse": {}}])
def test_a_heartbeat_that_does_not_say_counts(metadata):
    assert takes_work({"health_status": "ServiceHealth.DEGRADED", "metadata": metadata}, 10)


@pytest.mark.asyncio
async def test_the_capacity_view_counts_alike_and_still_shows_how_full_a_process_is():
    redis = _Store()
    for pid, load, metadata in ((1, 8, ACCEPTING), (2, 10, ACCEPTING), (3, 0, HOST_DRAINING)):
        await _heartbeat(redis, pid, load, metadata)
    (info,), = (await DynamicCapacityCalculator(_gateway_config(), redis).get_actual_process_info()).values()
    assert (info.process_count, info.healthy_processes) == (3, 2)
    assert [(p["status"], p["healthy"]) for p in info.process_details] == [
        ("degraded", True), ("unhealthy", True), ("healthy", False)]


def test_the_monitoring_view_counts_alike():
    processes = [{"capacity": 10, "status": status, "metadata": metadata} for status, metadata in
                 (("degraded", ACCEPTING), ("healthy", HOST_DRAINING), ("stale", ACCEPTING))]
    (info,), = _build_actual_processes_data({"instance-1": {"chat_proc": processes}}).values()
    assert (info.process_count, info.healthy_processes) == (3, 1)


# ── The real admission script ───────────────────────────────────────────────

REDIS_URL = os.getenv("DATA_BUS_TEST_REDIS_URL", "")
with_redis = pytest.mark.skipif(not REDIS_URL, reason="requires a disposable Redis (DATA_BUS_TEST_REDIS_URL)")


async def _ask(load, waiting, user_type, **heartbeat):
    from redis.asyncio import Redis

    client = Redis.from_url(REDIS_URL)
    await client.flushdb()
    try:
        for pid in (1, 2):
            await _heartbeat(client, pid, load, **heartbeat)
        manager = AtomicBackpressureManager(REDIS_URL, _gateway_config(), monitor=None)
        manager.redis = client
        if waiting:
            await client.rpush(f"{manager.QUEUE_PREFIX}:registered", *range(waiting))
        admitted, reason, _ = await manager._atomic_capacity_check(user_type)
        return admitted, reason
    finally:
        await client.flushdb()
        await client.aclose()


@with_redis
@pytest.mark.asyncio
@pytest.mark.parametrize("load", [8, 9, 10])
@pytest.mark.parametrize("user_type", [UserType.ANONYMOUS, UserType.REGISTERED, UserType.PAID, UserType.PRIVILEGED])
async def test_busy_processes_let_everybody_in_while_the_queue_has_room(load, user_type):
    assert await _ask(load, 0, user_type) == (True, "admitted")


@with_redis
@pytest.mark.asyncio
@pytest.mark.parametrize("user_type,limit,reason", [   # of 78: 60 %, 90 %, 90 % and 98 %
    (UserType.ANONYMOUS, 46, "anonymous_threshold_exceeded"),
    (UserType.REGISTERED, 70, "registered_threshold_exceeded"),
    (UserType.PAID, 70, "paid_threshold_exceeded"),
    (UserType.PRIVILEGED, 76, "hard_limit_exceeded"),
])
async def test_the_queue_limits_still_refuse_when_they_are_reached(user_type, limit, reason):
    assert await _ask(9, limit - 1, user_type) == (True, "admitted")
    assert await _ask(9, limit, user_type) == (False, reason)


@with_redis
@pytest.mark.asyncio
@pytest.mark.parametrize("heartbeat", [{"age": 31}, {"metadata": HOST_DRAINING}, {"metadata": STOPPING}])
async def test_everybody_is_refused_when_no_process_takes_work(heartbeat):
    assert await _ask(0, 0, UserType.PRIVILEGED, **heartbeat) == (False, "no_healthy_processes")
