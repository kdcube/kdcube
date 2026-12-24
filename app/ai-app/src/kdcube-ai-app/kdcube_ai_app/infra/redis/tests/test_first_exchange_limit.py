# SPDX-License-Identifier: MIT
"""A server that accepts connections and never answers holds no caller for longer than the connect limit."""

import asyncio
import time

import pytest
from redis.exceptions import ConnectionError, TimeoutError

from kdcube_ai_app.infra.redis.factory import RedisClientFactory


class Server:
    """Speaks just enough of the protocol: OK to every command, late when told, or nothing at all."""

    def __init__(self):
        self.silent, self.late, self.open = True, 0.0, []

    async def serve(self, reader, writer):
        self.open.append(writer)
        silent = self.silent
        try:
            while (head := await reader.readline()).startswith(b"*"):
                words = []
                for _ in range(int(head[1:])):
                    size = int((await reader.readline())[1:])
                    words.append((await reader.readexactly(size + 2))[:-2].upper())
                if silent:
                    continue
                if words[0] == b"BLPOP":
                    await asyncio.sleep(self.late)
                writer.write(b"+PONG\r\n" if words[0] == b"PING" else b"+OK\r\n")
        except (ConnectionResetError, asyncio.IncompleteReadError):
            pass

    async def __aenter__(self):
        self.server = await asyncio.start_server(self.serve, "127.0.0.1", 0)
        self.url = f"redis://127.0.0.1:{self.server.sockets[0].getsockname()[1]}/0"
        return self

    async def __aexit__(self, *_):
        self.server.close()
        for writer in self.open:
            writer.close()


@pytest.mark.parametrize("cap", [None, 4])
def test_a_silent_server_ends_each_call_and_a_healthy_one_serves_again(cap):
    async def run():
        factory = RedisClientFactory()
        async with Server() as server:
            client = factory.client(factory.request(server.url, max_connections=cap, socket_connect_timeout=0.2))
            started = time.monotonic()
            answers = await asyncio.wait_for(
                asyncio.gather(*(client.get("a") for _ in range(3)), return_exceptions=True), 10)
            assert all(isinstance(answer, (TimeoutError, ConnectionError)) for answer in answers), answers
            assert time.monotonic() - started < 5
            server.silent = False
            assert await asyncio.wait_for(client.get("a"), 2) == b"OK"
            await factory.close()

    asyncio.run(run())


def test_a_read_that_waits_on_purpose_is_not_cut_off():
    async def run():
        factory = RedisClientFactory()
        async with Server() as server:
            server.silent, server.late = False, 0.6
            client = factory.client(factory.request(server.url, socket_connect_timeout=0.2))
            started = time.monotonic()
            assert await client.execute_command("BLPOP", "queue", 5)
            assert time.monotonic() - started >= 0.6
            await factory.close()

    asyncio.run(run())
