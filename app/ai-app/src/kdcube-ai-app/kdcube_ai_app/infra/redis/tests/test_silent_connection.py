# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A Redis connection nobody acknowledges any more ends after seconds; one that is only slow stays."""

from __future__ import annotations

import asyncio
import contextlib
import socket

import pytest

from kdcube_ai_app.infra.redis import factory as redis_factory

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    not hasattr(socket, "TCP_USER_TIMEOUT"), reason="this system has no such limit")]


@contextlib.asynccontextmanager
async def _server(*, silent_for: float = 0.0):
    """Answers each command of the handshake at once, and BLPOP only after a while, as an empty queue does."""
    async def serve(reader, writer):
        with contextlib.suppress(asyncio.IncompleteReadError, ConnectionError):
            while True:
                count = int((await reader.readuntil(b"\r\n"))[1:])
                words = []
                for _ in range(count):
                    length = int((await reader.readuntil(b"\r\n"))[1:])
                    words.append((await reader.readexactly(length + 2))[:-2])
                if words[0].upper() == b"BLPOP":
                    await asyncio.sleep(silent_for)
                    writer.write(b"*2\r\n$1\r\nq\r\n$1\r\nx\r\n")
                else:
                    writer.write(b"+PONG\r\n" if words[0].upper() == b"PING" else b"+OK\r\n")
                await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    try:
        yield f"redis://127.0.0.1:{server.sockets[0].getsockname()[1]}/0"
    finally:
        server.close()


async def test_the_open_socket_has_the_limits():
    factory = redis_factory.RedisClientFactory()
    async with _server() as url:
        client = factory.client(factory.request(url, shared=False))
        connection = await client.connection_pool.get_connection()
        try:
            opened = connection._writer.transport.get_extra_info("socket")
            read = lambda name: opened.getsockopt(socket.IPPROTO_TCP, getattr(socket, name))  # noqa: E731
            limit = redis_factory.DEFAULT_REDIS_SILENCE_LIMIT_SEC
            assert read("TCP_USER_TIMEOUT") == limit * 1000
            assert read("TCP_KEEPIDLE") + read("TCP_KEEPINTVL") * read("TCP_KEEPCNT") <= limit
        finally:
            await client.connection_pool.release(connection)
            await client.aclose()


async def test_a_command_that_waits_longer_than_the_limit_is_answered(monkeypatch):
    monkeypatch.setattr(redis_factory, "DEFAULT_REDIS_SILENCE_LIMIT_SEC", 1)
    factory = redis_factory.RedisClientFactory()
    async with _server(silent_for=3.5) as url:
        client = factory.client(factory.request(url, shared=False))
        try:
            assert await client.blpop(["q"], timeout=10) in ((b"q", b"x"), [b"q", b"x"])
        finally:
            await client.aclose()


async def test_a_caller_can_set_its_own_limits_or_none():
    factory = redis_factory.RedisClientFactory()
    own = factory._client_options(factory.request("redis://h/0", socket_keepalive_options={1: 2}))
    assert own["socket_keepalive_options"] == {1: 2}
    assert "socket_keepalive_options" not in factory._client_options(factory.request("redis://h/0", socket_keepalive=False))
