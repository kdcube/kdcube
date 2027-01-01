# SPDX-License-Identifier: MIT
import asyncio
import logging
from unittest.mock import AsyncMock

import pytest
from redis.asyncio import BlockingConnectionPool
from kdcube_ai_app.infra.redis.pool import EmptyContextConnectionPool, ObservedBlockingConnectionPool
from redis.exceptions import ConnectionError

from kdcube_ai_app.infra.redis.factory import RedisClientFactory
from kdcube_ai_app.infra.redis.errors import RedisPoolAcquisitionTimeout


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
        assert type(pool) is (EmptyContextConnectionPool if cap is None else ObservedBlockingConnectionPool)
        monkeypatch.setattr(pool, 'disconnect', AsyncMock())
        await client.aclose()
        pool.disconnect.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('transport', ['command', 'pipeline', 'pubsub'])
async def test_every_transport_logs_one_numeric_acquisition_timeout(monkeypatch, caplog, transport):
    client = client_for_pool(monkeypatch, 1)
    pool = client.connection_pool
    pool.timeout = 0.01
    held = await pool.get_connection()
    try:
        with caplog.at_level(logging.ERROR):
            with pytest.raises(RedisPoolAcquisitionTimeout):
                if transport == 'command':
                    await client.get('private-key-sentinel')
                elif transport == 'pipeline':
                    async with client.pipeline(transaction=False) as pipeline:
                        await pipeline.get('private-key-sentinel').execute()
                else:
                    async with client.pubsub() as pubsub:
                        await pubsub.subscribe('private-channel-sentinel')
        records = [record for record in caplog.records if record.name == 'kdcube_ai_app.infra.redis.pool']
        assert len(records) == 1
        assert 'pool_max=1 in_use=1 available=0 total=1' in records[0].getMessage()
        assert 'private-' not in caplog.text
        assert len(pool._in_use_connections) == 1
    finally:
        await pool.release(held)
        await client.aclose()


@pytest.mark.asyncio
async def test_connection_establishment_failure_is_preserved_and_slot_released(monkeypatch, caplog):
    client = client_for_pool(monkeypatch, 1)
    failure = ConnectionError('private-connect-failure')

    async def failed(connection):
        raise failure

    monkeypatch.setattr(client.connection_pool, 'ensure_connection', failed)
    caplog.clear()
    try:
        with pytest.raises(ConnectionError) as raised:
            await client.connection_pool.get_connection()
        assert raised.value is failure
        assert not client.connection_pool._in_use_connections
        assert not caplog.records
    finally:
        await client.aclose()
