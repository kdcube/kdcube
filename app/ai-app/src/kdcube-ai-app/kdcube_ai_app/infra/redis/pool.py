# SPDX-License-Identifier: MIT
"""Construct capped asynchronous Redis pools with bounded backpressure."""
from __future__ import annotations

from typing import Any

from redis.asyncio import BlockingConnectionPool

from kdcube_ai_app.infra.redis.observed_client import ObservedRedis

DEFAULT_REDIS_POOL_WAIT_TIMEOUT_SEC = 5.0


def open_async_redis_client(url: str, **options: Any) -> ObservedRedis:
    """Queue at an explicit factory cap, keeping client ownership of the pool.

    Waiting uses redis-py's asynchronous condition. A cancelled waiter borrows
    no slot, and a wait deadline fails through the normal ConnectionError path.
    Requests without a cap retain redis-py's ordinary pool construction.
    """
    wait_timeout = options.pop("pool_wait_timeout_sec", DEFAULT_REDIS_POOL_WAIT_TIMEOUT_SEC)
    if options.get("max_connections") is None:
        return ObservedRedis.from_url(url, **options)
    pool = BlockingConnectionPool.from_url(
        url, timeout=wait_timeout, **options,
    )
    return ObservedRedis.from_pool(pool)
