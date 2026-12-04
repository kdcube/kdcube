# SPDX-License-Identifier: MIT
"""Construct capped asynchronous Redis pools with bounded backpressure."""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

from redis.asyncio import BlockingConnectionPool
from redis.exceptions import ConnectionError

from kdcube_ai_app.infra.redis.errors import RedisPoolAcquisitionTimeout
from kdcube_ai_app.infra.redis.observed_client import ObservedRedis

DEFAULT_REDIS_POOL_WAIT_TIMEOUT_SEC = 5.0
logger = logging.getLogger(__name__)


class ObservedBlockingConnectionPool(BlockingConnectionPool):
    """Report bounded acquisition pressure for every Redis transport path."""

    async def get_connection(self, *args, **kwargs):
        try:
            return await super().get_connection(*args, **kwargs)
        except ConnectionError as error:
            # redis-py translates only its condition-wait deadline to this
            # message/cause pair. Preserve connection-establishment failures.
            if str(error) != "No connection available." or not isinstance(error.__cause__, asyncio.TimeoutError):
                raise
            in_use = len(self._in_use_connections)
            available = len(self._available_connections)
            logger.error(
                "Redis pool acquisition timeout error_type=RedisPoolAcquisitionTimeout "
                "pid=%s decode_responses=%s pool_max=%s in_use=%s available=%s total=%s",
                os.getpid(), bool(self.connection_kwargs.get("decode_responses", False)),
                self.max_connections, in_use, available, in_use + available,
            )
            # No command, key, channel, URL or exception payload enters the log.
            raise RedisPoolAcquisitionTimeout("No connection available.") from error


def open_async_redis_client(url: str, **options: Any) -> ObservedRedis:
    """Queue at an explicit factory cap, keeping client ownership of the pool.

    Waiting uses redis-py's asynchronous condition. A cancelled waiter borrows
    no slot, and a wait deadline fails through the normal ConnectionError path.
    Requests without a cap retain redis-py's ordinary pool construction.
    """
    wait_timeout = options.pop("pool_wait_timeout_sec", DEFAULT_REDIS_POOL_WAIT_TIMEOUT_SEC)
    if options.get("max_connections") is None:
        return ObservedRedis.from_url(url, **options)
    pool = ObservedBlockingConnectionPool.from_url(
        url, timeout=wait_timeout, **options,
    )
    return ObservedRedis.from_pool(pool)
