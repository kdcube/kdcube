# SPDX-License-Identifier: MIT
"""Open long-lived connections outside the context of the call that happens to need them first.

An event loop copies the current context into a connection's reader and keeps it for as long as the connection is
open. A pooled connection opened during a request would therefore keep that request's context variables, and every
object they lead to, long after the request has ended: an application's replaced code, for instance, could never be
freed.
"""
from __future__ import annotations

import asyncio
from contextvars import Context
from typing import Any, Awaitable, Callable


async def in_empty_context(open_connection: Callable[..., Awaitable[Any]], *args: Any, **kwargs: Any) -> Any:
    """Await ``open_connection(...)`` in an empty context. Its result, error and cancellation are the caller's."""

    async def opening() -> Any:
        return await open_connection(*args, **kwargs)

    return await asyncio.create_task(opening(), context=Context())


async def connect_asyncpg(*args: Any, **kwargs: Any) -> Any:
    """For ``asyncpg.create_pool(connect=...)``: every connection of the pool, also one opened later."""
    import asyncpg

    return await in_empty_context(asyncpg.connect, *args, **kwargs)
