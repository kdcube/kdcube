# SPDX-License-Identifier: MIT
"""Maintain an acquired Redis lease while its asynchronous operation runs."""
from __future__ import annotations

import asyncio
from asyncio import sleep as _sleep
from contextlib import asynccontextmanager
import math
from typing import Any, AsyncIterator


class RedisLeaseLost(RuntimeError):
    """The operation must stop because its Redis lease could not be renewed."""


_RENEW = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('expire', KEYS[1], ARGV[2]) else return 0 end"
)


@asynccontextmanager
async def renew_redis_lease(
    *, client: Any, key: str, value: str, ttl_seconds: int,
) -> AsyncIterator[None]:
    """Renew only the acquired value, cancelling the operation on lease loss.

    The acquiring context still owns compare-and-delete release. Renewal and
    its RPC deadline each use one third of the lease, leaving a third to stop
    work before expiry if Redis fails. The caller must propagate cancellation
    and stop subprocesses before releasing its other locks.
    """
    if not math.isfinite(ttl_seconds) or ttl_seconds <= 0:
        raise ValueError("Redis lease TTL must be positive and finite")
    interval = ttl_seconds / 3
    owner = asyncio.current_task()
    assert owner is not None
    lost: RedisLeaseLost | None = None

    async def maintain() -> None:
        nonlocal lost
        while True:
            await _sleep(interval)
            try:
                renewed = await asyncio.wait_for(
                    client.eval(_RENEW, 1, key, value, ttl_seconds), timeout=interval,
                )
                if renewed:
                    continue
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            lost = RedisLeaseLost(f"Redis lease renewal failed: {key}")
            owner.cancel()
            return

    renewal = asyncio.create_task(maintain(), name="redis-lease-renewal")
    try:
        try:
            yield
        finally:
            renewal.cancel()
            await asyncio.gather(renewal, return_exceptions=True)
    except asyncio.CancelledError:
        if lost is not None:
            raise lost from None
        raise
    if lost is not None:
        raise lost
