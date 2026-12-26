# SPDX-License-Identifier: MIT
"""A connection keeps nothing of the call that opened it, and its callers keep their own context."""
from __future__ import annotations

import ast
import asyncio
import gc
import weakref
from contextvars import ContextVar
from pathlib import Path

import pytest

from kdcube_ai_app.infra.connection_context import connect_asyncpg, in_empty_context
from kdcube_ai_app.infra.redis.pool import open_async_redis_client

WHO: ContextVar[object] = ContextVar("who", default="nobody")


class Note:
    """Stands for an object of an application's code."""


async def _server():
    async def serve(reader, writer):
        try:
            while line := await reader.readline():
                for _ in range(int(line[1:])):
                    await reader.readline()
                    word = (await reader.readline()).strip().upper()
                    if word == b"QUIT":
                        return
                writer.write(b"+OK\r\n")
                await writer.drain()
        except (ConnectionError, ValueError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


async def _call(client) -> weakref.ref:
    note = Note()
    WHO.set(note)
    await client.execute_command("PING")
    assert WHO.get() is note   # the caller goes on in its own context
    return weakref.ref(note)


@pytest.mark.parametrize("cap", [None, 2])
def test_an_open_redis_connection_keeps_nothing_of_its_first_call(cap):
    async def run():
        server, port = await _server()
        client = open_async_redis_client(f"redis://127.0.0.1:{port}/0", max_connections=cap, socket_connect_timeout=2)
        try:
            for _ in range(2):   # the first opening, then a reconnect of the same connection
                kept = await asyncio.create_task(_call(client))
                await asyncio.sleep(0)
                gc.collect()
                assert kept() is None
                connection = client.connection_pool._available_connections[0]
                assert connection.is_connected
                await connection.disconnect()
        finally:
            await client.aclose()
            server.close()

    asyncio.run(run())


def test_a_refused_connection_is_the_callers_error():
    async def refuse():
        raise OSError("refused")

    with pytest.raises(OSError, match="refused"):
        asyncio.run(in_empty_context(refuse))


def test_a_cancelled_caller_cancels_the_opening():
    async def run():
        ended = asyncio.Event()

        async def hang():
            try:
                await asyncio.sleep(60)
            finally:
                ended.set()

        task = asyncio.create_task(in_empty_context(hang))
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert ended.is_set()

    asyncio.run(run())


def test_asyncpg_opens_every_connection_in_an_empty_context(monkeypatch):
    import asyncpg

    seen = []

    async def connect(*args, **kwargs):
        seen.append((WHO.get(), args, kwargs))
        return "connection"

    monkeypatch.setattr(asyncpg, "connect", connect)

    async def run():
        WHO.set("a caller")
        assert await connect_asyncpg("dsn", timeout=3) == "connection"
        assert WHO.get() == "a caller"

    asyncio.run(run())
    assert seen == [("nobody", ("dsn",), {"timeout": 3})]


# Pools that may open in the context of a call, and why.
MAY_KEEP_A_CONTEXT = {
    "apps/chat/sdk/infra/economics/profile_user_economics.py": "a command that ends after one report",
    "ops/authority_cutover/runtime.py": "a command that ends after its work",
    "infra/secrets/runtime_aws_service.py": "a service of its own that loads no application",
}


def test_every_pool_of_the_platform_opens_in_an_empty_context():
    """A pool that asks asyncpg itself names ``connect``, or stands above with its reason."""
    package = Path(__file__).parents[3]
    without = set()
    for file in package.rglob("*.py"):
        text = file.read_text(encoding="utf-8")
        if "create_pool" not in text or "tests" in file.parts:
            continue
        for call in ast.walk(ast.parse(text)):
            if not (isinstance(call, ast.Call) and getattr(call.func, "attr", "") == "create_pool"):
                continue
            named = {keyword.arg for keyword in call.keywords}
            if "connect" not in named and 'kwargs.setdefault("connect", connect_asyncpg)' not in text:
                without.add(file.relative_to(package).as_posix())
    assert without == set(MAY_KEEP_A_CONTEXT)
