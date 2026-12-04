# SPDX-License-Identifier: MIT
import logging

import pytest
from redis.exceptions import ConnectionError

from kdcube_ai_app.infra.redis.factory import RedisClientFactory
from kdcube_ai_app.infra.redis.observed_client import ObservedRedis


@pytest.mark.asyncio
async def test_pool_exhaustion_logs_capacity_and_in_use_without_command_data(monkeypatch, caplog):
    factory = RedisClientFactory()
    client = factory.client(factory.request(
        "redis://localhost:6379/0", max_connections=1, decode_responses=True, shared=False,
    ))
    assert isinstance(client, ObservedRedis)
    pool = client.connection_pool
    pool.timeout = 0.01

    async def connected(connection):
        pass

    monkeypatch.setattr(pool, "ensure_connection", connected)
    held = await pool.get_connection()
    try:
        with caplog.at_level(logging.ERROR, logger="kdcube_ai_app.infra.redis.observed_client"):
            with pytest.raises(ConnectionError, match="No connection available"):
                await client.set("private-key-sentinel", "private-value-sentinel")
        assert "pool_max=1 in_use=1 available=0 total=1" in caplog.text
        assert "decode_responses=True" in caplog.text
        assert "private-key-sentinel" not in caplog.text
        assert "private-value-sentinel" not in caplog.text
    finally:
        await pool.release(held)
        await client.aclose()
