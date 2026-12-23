# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""One Amazon client per process (and event loop) for each service and account.

Building a client loads the service model and a TLS context: tens of
milliseconds of processor time during which the event loop runs nothing else.
A client is made to be kept, so callers take it from here instead of building
one per call. Only the client is kept: no answer, object or secret.

* ``shared_client`` gives a boto3 client. boto3 clients are thread-safe.
* ``shared_async_client`` gives an ``async with`` handle on an aioboto3 client.
  Such a client belongs to the event loop that opened it, so each loop has its
  own; leaving the ``async with`` block keeps it open.
* ``close_shared_async_clients`` closes the running loop's clients; a service
  calls it when it stops.

The credentials given in ``session_kwargs`` are part of the key: two accounts
never share a client. Role credentials are renewed by the client itself. A
client made while the process has no credentials would never look for them
again, so that one serves its caller and isn't kept.

Whoever reads a response body closes it, also when it stops halfway: the kept
client doesn't end with the call, so nothing else gives the connection back.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from typing import Any

logger = logging.getLogger(__name__)

# botocore's default is 10 for each client. One client serves the whole process here, and an async caller beyond the
# limit waits: slow downloads must not hold up every other file.
_MAX_POOL_CONNECTIONS = 1000

_Key = tuple[str, tuple[tuple[str, Any], ...]]


class _LoopClients:
    """The clients of one event loop."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self.opening: dict[_Key, asyncio.Task] = {}


_sync_lock = threading.Lock()
_sync_clients: dict[_Key, Any] = {}
_loops_lock = threading.Lock()
_loops: dict[int, _LoopClients] = {}


def _key(service: str, session_kwargs: dict[str, Any]) -> _Key:
    return service, tuple(sorted((name, value) for name, value in session_kwargs.items() if value))


def shared_client(service: str, **session_kwargs: Any) -> Any:
    """The process's boto3 client for ``service`` with these session arguments."""
    key = _key(service, session_kwargs)
    client = _sync_clients.get(key)
    if client is not None:
        return client
    with _sync_lock:
        client = _sync_clients.get(key)
        if client is None:
            import boto3
            from botocore.config import Config

            session = boto3.Session(**dict(key[1]))
            # Asked before the client is made: the session looks again after finding none, the client doesn't.
            has_credentials = session.get_credentials() is not None
            client = session.client(service, config=Config(max_pool_connections=_MAX_POOL_CONNECTIONS))
            if has_credentials:
                _sync_clients[key] = client
        return client


def _clients_of(loop: asyncio.AbstractEventLoop) -> _LoopClients:
    with _loops_lock:
        # A loop that ended without closing its clients takes them with it.
        for ident in [ident for ident, held in _loops.items() if held.loop.is_closed()]:
            del _loops[ident]
        held = _loops.get(id(loop))
        if held is None:
            held = _loops[id(loop)] = _LoopClients(loop)
        return held


def _context(key: _Key) -> tuple[Any, Any]:
    import aioboto3
    from aiobotocore.config import AioConfig

    session = aioboto3.Session(**dict(key[1]))
    return session, session.client(key[0], config=AioConfig(max_pool_connections=_MAX_POOL_CONNECTIONS))


async def _open(key: _Key) -> tuple[Any, Any] | None:
    """An opened client to keep, or None while the process has no credentials."""
    session, context = _context(key)
    if await session.get_credentials() is None:
        return None
    return context, await context.__aenter__()


class _SharedAsyncClient:
    """``async with`` over the running loop's client; leaving the block doesn't close it."""

    def __init__(self, key: _Key) -> None:
        self._key = key
        self._own: Any = None

    async def __aenter__(self) -> Any:
        held = _clients_of(asyncio.get_running_loop())
        task = held.opening.get(self._key)
        if task is None:
            # First users that arrive together wait for the same client.
            task = held.opening[self._key] = held.loop.create_task(_open(self._key))
            task.add_done_callback(lambda done: self._settle(held, done))
        # One caller's cancellation must not take the client from the others.
        kept = await asyncio.shield(task)
        if kept is not None:
            return kept[1]
        _session, self._own = _context(self._key)
        return await self._own.__aenter__()

    def _settle(self, held: _LoopClients, done: asyncio.Task) -> None:
        """Keep only a client that opened with credentials; after anything else the next caller tries again."""
        if (done.cancelled() or done.exception() is not None or done.result() is None) \
                and held.opening.get(self._key) is done:
            del held.opening[self._key]

    async def __aexit__(self, *exc: Any) -> bool:
        own, self._own = self._own, None
        if own is not None:
            await own.__aexit__(*exc)
        return False


def shared_async_client(service: str, **session_kwargs: Any) -> _SharedAsyncClient:
    """``async with shared_async_client("s3") as s3:`` on the running loop's kept client."""
    return _SharedAsyncClient(_key(service, session_kwargs))


async def close_shared_async_clients() -> None:
    """Close the running loop's clients. A later caller opens a new one."""
    with _loops_lock:
        held = _loops.pop(id(asyncio.get_running_loop()), None)
    for task in list(held.opening.values()) if held is not None else ():
        try:
            kept = await task
            if kept is not None:
                await kept[0].__aexit__(None, None, None)
        except Exception:
            logger.debug("Closing a shared Amazon client failed", exc_info=True)


def _forget_all() -> None:
    """A forked child must not use its parent's connections."""
    global _sync_lock, _loops_lock
    _sync_lock, _loops_lock = threading.Lock(), threading.Lock()
    _sync_clients.clear()
    _loops.clear()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_forget_all)
