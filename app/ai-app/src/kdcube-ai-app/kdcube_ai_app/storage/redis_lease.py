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
    its total RPC budget each use one third of the lease, leaving a third to
    stop work before expiry. Transient RPC errors get one retry within that
    same budget; an ownership mismatch stops immediately. The caller must
    propagate cancellation and stop subprocesses before releasing other locks.
    """
    if not math.isfinite(ttl_seconds) or ttl_seconds <= 0:
        raise ValueError("Redis lease TTL must be positive and finite")
    interval = ttl_seconds / 3
    owner = asyncio.current_task()
    assert owner is not None
    lost: RedisLeaseLost | None = None
    renewal_cancel_requested = False

    async def renew() -> bool:
        deadline = asyncio.get_running_loop().time() + interval
        for attempt in range(2):
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return False
            try:
                # Reserve half the first RPC budget for a transient-error retry.
                # A false Lua result is ownership loss and must never be retried.
                return bool(await asyncio.wait_for(
                    client.eval(_RENEW, 1, key, value, ttl_seconds),
                    timeout=remaining / (2 - attempt),
                ))
            except asyncio.CancelledError:
                raise
            except Exception:
                continue
        return False

    async def maintain() -> None:
        nonlocal lost, renewal_cancel_requested
        while True:
            await _sleep(interval)
            if await renew():
                continue
            lost = RedisLeaseLost(f"Redis lease renewal failed: {key}")
            renewal_cancel_requested = owner.cancel()
            return

    def consume_renewal_cancel() -> bool:
        nonlocal renewal_cancel_requested
        if renewal_cancel_requested:
            owner.uncancel()
            renewal_cancel_requested = False
        return owner.cancelling() == 0

    renewal = asyncio.create_task(maintain(), name="redis-lease-renewal")
    try:
        try:
            yield
        finally:
            renewal.cancel()
            await asyncio.gather(renewal, return_exceptions=True)
    except asyncio.CancelledError:
        if lost is not None and consume_renewal_cancel():
            raise lost from None
        raise
    if lost is not None:
        if not consume_renewal_cancel():
            raise asyncio.CancelledError
        raise lost
