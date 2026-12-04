# SPDX-License-Identifier: MIT
"""Return an owned PubSub transport's connection during teardown."""
from __future__ import annotations

import asyncio
import inspect
import logging
from typing import Any

from kdcube_ai_app.infra.metrics.pool_stats import redis_pool_stats

logger = logging.getLogger(__name__)
PUBSUB_CLOSE_TIMEOUT_SEC = 10.0


async def close_pubsub(pubsub: Any) -> None:
    """Close the whole transport, completing cleanup before cancellation exits.

    Closing the socket removes its server subscriptions. Teardown therefore
    needs no preceding network UNSUBSCRIBE, whose failure could skip the close.
    Partial channel releases still belong to the subscription owner.
    """
    if pubsub is None:
        return
    close = getattr(pubsub, "aclose", None) or getattr(pubsub, "close", None)
    if not callable(close):
        return

    async def finish() -> None:
        try:
            result = close()
            if inspect.isawaitable(result):
                # Bound cooperative async close so shutdown can complete even
                # when a custom transport never finishes its normal close.
                await asyncio.wait_for(result, timeout=PUBSUB_CLOSE_TIMEOUT_SEC)
        except Exception as error:
            stats = redis_pool_stats(pubsub) or {}
            logger.warning(
                "Redis PubSub close failed error_type=%s pool_max=%s in_use=%s available=%s",
                type(error).__name__, stats.get("max_connections"),
                stats.get("in_use"), stats.get("available"),
            )
            raise

    cleanup = asyncio.create_task(finish(), name="redis-pubsub-close")
    try:
        await asyncio.shield(cleanup)
    except asyncio.CancelledError:
        # A second shutdown cancellation must not cancel the cleanup task.
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not cleanup.cancelled():
            cleanup.exception()  # retrieve a failure; the caller's cancellation wins
        raise
