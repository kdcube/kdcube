"""The SDK's Postgres pools are bounded, lazy and counted: each is created through create_sdk_pool, reported by the
process heartbeat, and summed into the pool aggregate the DB connection estimate reads."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from kdcube_ai_app.infra.metrics import pool_stats
from kdcube_ai_app.infra.metrics.system_monitoring import _aggregate_pool_stats_from_processes
from kdcube_ai_app.infra.relational.psql import sdk_pools


class FakePool:
    def __init__(self, min_size, max_size, size=0, idle=0):
        self._minsize, self._maxsize = min_size, max_size
        self._size, self._idle, self._closed = size, idle, False

    def get_size(self):
        return self._size

    def get_idle_size(self):
        return self._idle

    def is_closing(self):
        return self._closed


@pytest.fixture(autouse=True)
def clean_registry(monkeypatch):
    sdk_pools._reset_for_tests()
    created = []

    async def fake_create_pool(**kwargs):
        created.append(kwargs)
        return FakePool(kwargs["min_size"], kwargs["max_size"])

    monkeypatch.setattr(sdk_pools.asyncpg, "create_pool", fake_create_pool)
    yield created
    sdk_pools._reset_for_tests()


def gateway(sdk_max=None, gateway_max=8):
    return lambda: SimpleNamespace(pools=SimpleNamespace(pg_pool_min_size=0, pg_pool_max_size=gateway_max,
                                                         pg_sdk_pool_max_size=sdk_max))


def test_an_sdk_pool_is_lazy_and_small_by_default(clean_registry, monkeypatch):
    monkeypatch.setattr("kdcube_ai_app.infra.gateway.config.get_gateway_config", gateway())
    monkeypatch.setenv("GATEWAY_COMPONENT", "proc")
    asyncio.run(sdk_pools.create_sdk_pool("context.memory", host="h", database="d"))
    assert clean_registry == [{"host": "h", "database": "d", "min_size": 0, "max_size": 2,
                               "server_settings": {"application_name": "kdcube-proc-sdk-context.memory"},
                               "connect": sdk_pools.connect_asyncpg}]


def test_pg_sdk_pool_max_size_bounds_every_sdk_pool_and_a_caller_may_still_choose(clean_registry, monkeypatch):
    # the gateway's own pool size (8 here) never sizes an SDK pool: a process opens several of them
    monkeypatch.setattr("kdcube_ai_app.infra.gateway.config.get_gateway_config", gateway(sdk_max=3))
    asyncio.run(sdk_pools.create_sdk_pool("a"))
    asyncio.run(sdk_pools.create_sdk_pool("b", max_size=8))
    asyncio.run(sdk_pools.create_sdk_pool("c", min_size=6, max_size=3))   # a min above the max is lowered
    assert [(c["min_size"], c["max_size"]) for c in clean_registry] == [(0, 3), (0, 8), (3, 3)]


def test_open_pools_are_reported_by_name_and_closed_ones_drop_out(monkeypatch):
    monkeypatch.setattr("kdcube_ai_app.infra.gateway.config.get_gateway_config", gateway())
    memory = asyncio.run(sdk_pools.create_sdk_pool("context.memory"))
    budget = asyncio.run(sdk_pools.create_sdk_pool("economics.user_budget"))
    memory._size, memory._idle = 2, 1
    budget._closed = True
    assert sdk_pools.sdk_pool_stats() == [{"name": "context.memory", "min_size": 0, "max_size": 2,
                                           "size": 2, "available": 1, "in_use": 1}]
    metadata = pool_stats.build_pool_metadata(pg_pool=None)
    assert [p["name"] for p in metadata["pools"]["postgres_sdk"]] == ["context.memory"]


def test_the_aggregate_counts_every_sdk_pool_beside_the_gateway_pool():
    def proc(gateway_pool, *sdk):
        return {"metadata": {"pools": {"postgres": gateway_pool, "postgres_sdk": list(sdk)}}}

    gw = {"max_size": 5, "size": 1, "available": 1, "in_use": 0}
    mem = {"name": "context.memory", "max_size": 2, "size": 2, "available": 0, "in_use": 2}
    bud = {"name": "economics.user_budget", "max_size": 2, "size": 0, "available": 0, "in_use": 0}
    agg = _aggregate_pool_stats_from_processes([proc(gw, mem, bud), proc(gw, mem)])

    assert agg["postgres"]["max_total"] == 10                  # the gateway pools, as before
    assert agg["postgres_sdk"]["pools"] == 3 and agg["postgres_sdk"]["max_total"] == 6
    assert agg["postgres_sdk"]["in_use_total"] == 4 and agg["postgres_sdk"]["utilization_percent"] == 66.7
    assert agg["postgres_sdk"]["by_name"] == {
        "context.memory": {"pools": 2, "max_total": 4, "size_total": 4},
        "economics.user_budget": {"pools": 1, "max_total": 2, "size_total": 0},
    }
    assert agg["postgres_connections"] == {"max_total": 16, "open_total": 6}


def test_a_process_with_no_sdk_pools_still_aggregates():
    agg = _aggregate_pool_stats_from_processes([{"metadata": {"pools": {"postgres": {"max_size": 5, "size": 0}}}}])
    assert agg["postgres_sdk"]["pools"] == 0 and agg["postgres_connections"] == {"max_total": 5, "open_total": 0}
