# SPDX-License-Identifier: MIT
import asyncio
from unittest.mock import AsyncMock

import pytest
from redis.asyncio import BlockingConnectionPool, ConnectionPool
from redis.exceptions import ConnectionError

from kdcube_ai_app.infra.redis.factory import RedisClientFactory


def client_for_pool(monkeypatch, cap):
    factory = RedisClientFactory()
    client = factory.client(factory.request(
        'redis://localhost:6379/0', max_connections=cap, shared=False,
    ))

    async def connected(connection):
        pass

    monkeypatch.setattr(client.connection_pool, 'ensure_connection', connected)
    return client


@pytest.mark.asyncio
async def test_capped_factory_pool_queues_and_cancelled_waiter_borrows_nothing(monkeypatch):
    client = client_for_pool(monkeypatch, 1)
    pool = client.connection_pool
    assert isinstance(pool, BlockingConnectionPool)
    held = await pool.get_connection()
    cancelled = asyncio.create_task(pool.get_connection())
    waiting = asyncio.create_task(pool.get_connection())
    try:
        await asyncio.sleep(0)
        assert not cancelled.done() and not waiting.done()
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        assert len(pool._in_use_connections) == 1
        await pool.release(held)
        held = None
        borrowed = await asyncio.wait_for(waiting, timeout=1)
        await pool.release(borrowed)
        assert not pool._in_use_connections
        assert len(pool._available_connections) == 1
    finally:
        cancelled.cancel()
        waiting.cancel()
        await asyncio.gather(cancelled, waiting, return_exceptions=True)
        if held is not None:
            await pool.release(held)
        await client.aclose()


@pytest.mark.asyncio
async def test_pool_wait_has_a_deadline_without_allocating_past_cap(monkeypatch):
    client = client_for_pool(monkeypatch, 1)
    pool = client.connection_pool
    pool.timeout = 0.01
    held = await pool.get_connection()
    try:
        with pytest.raises(ConnectionError, match='No connection available'):
            await pool.get_connection()
        assert len(pool._in_use_connections) == 1
        assert not pool._available_connections
    finally:
        await pool.release(held)
        await client.aclose()


@pytest.mark.asyncio
async def test_factory_client_owns_its_pool_and_uncapped_requests_keep_standard_pool(monkeypatch):
    for cap in (None, 2):
        client = client_for_pool(monkeypatch, cap)
        pool = client.connection_pool
        assert type(pool) is (ConnectionPool if cap is None else BlockingConnectionPool)
        monkeypatch.setattr(pool, 'disconnect', AsyncMock())
        await client.aclose()
        pool.disconnect.assert_awaited_once()
