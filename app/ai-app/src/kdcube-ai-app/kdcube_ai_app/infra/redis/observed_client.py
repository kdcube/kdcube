# SPDX-License-Identifier: MIT
"""Redis command failures carry numeric client-pool diagnostics."""
from __future__ import annotations

import logging
import os

from redis.asyncio import Redis
from redis.exceptions import ConnectionError

from kdcube_ai_app.infra.metrics.pool_stats import redis_pool_stats
from kdcube_ai_app.infra.redis.errors import RedisPoolAcquisitionTimeout

logger = logging.getLogger(__name__)


class ObservedRedis(Redis):
    async def execute_command(self, *args, **options):
        try:
            return await super().execute_command(*args, **options)
        except RedisPoolAcquisitionTimeout:
            # The pool already recorded the numeric acquisition diagnostic.
            raise
        except ConnectionError as error:
            stats = redis_pool_stats(self) or {}
            pool = getattr(self, "connection_pool", None)
            pool_options = getattr(pool, "connection_kwargs", {})
            logger.error(
                "Redis command connection failure error_type=%s pid=%s decode_responses=%s "
                "pool_max=%s in_use=%s available=%s total=%s",
                type(error).__name__, os.getpid(), bool(pool_options.get("decode_responses", False)),
                stats.get("max_connections"), stats.get("in_use"),
                stats.get("available"), stats.get("total"),
            )
            # Command arguments, keys, URLs and exception text are never logged here.
            raise
