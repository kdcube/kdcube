# SPDX-License-Identifier: MIT
import logging

import pytest
from redis.asyncio import ConnectionPool
from redis.exceptions import ConnectionError

from kdcube_ai_app.infra.redis.observed_client import ObservedRedis


@pytest.mark.asyncio
async def test_pool_exhaustion_logs_capacity_and_in_use_without_command_data(monkeypatch, caplog):
    pool = ConnectionPool(max_connections=1, decode_responses=True)

    async def connected(connection):
        pass

    monkeypatch.setattr(pool, "ensure_connection", connected)
    client = ObservedRedis(connection_pool=pool)
    held = await pool.get_connection()
    try:
        with caplog.at_level(logging.ERROR, logger="kdcube_ai_app.infra.redis.observed_client"):
            with pytest.raises(ConnectionError, match="Too many connections"):
                await client.set("private-key-sentinel", "private-value-sentinel")
        assert "pool_max=1 in_use=1 available=0 total=1" in caplog.text
        assert "decode_responses=True" in caplog.text
        assert "private-key-sentinel" not in caplog.text
        assert "private-value-sentinel" not in caplog.text
    finally:
        await pool.release(held)
        await pool.disconnect()
