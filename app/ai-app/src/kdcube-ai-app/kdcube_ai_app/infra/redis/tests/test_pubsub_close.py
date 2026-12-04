# SPDX-License-Identifier: MIT
from __future__ import annotations

import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from kdcube_ai_app.infra.redis.pubsub import close_pubsub


class PubSubCloseTests(unittest.IsolatedAsyncioTestCase):
    async def test_hung_async_close_has_a_deadline(self):
        release = asyncio.Event()

        async def close():
            await release.wait()

        with patch("kdcube_ai_app.infra.redis.pubsub.PUBSUB_CLOSE_TIMEOUT_SEC", 0.01):
            with self.assertLogs("kdcube_ai_app.infra.redis.pubsub", level="WARNING") as records:
                task = asyncio.create_task(close_pubsub(SimpleNamespace(aclose=close)))
                try:
                    done, _ = await asyncio.wait({task}, timeout=0.5)
                    self.assertIn(task, done, "hung close exceeded its cleanup deadline")
                    with self.assertRaises(TimeoutError):
                        await task
                finally:
                    release.set()
                    await asyncio.gather(task, return_exceptions=True)
        self.assertIn("error_type=TimeoutError", " ".join(records.output))

    async def test_close_releases_the_transport_without_a_network_unsubscribe(self):
        state = dict(held=True, unsubscribed=False)

        async def unsubscribe():
            state["unsubscribed"] = True
            raise ConnectionError("transport unavailable")

        async def close():
            state["held"] = False

        await close_pubsub(SimpleNamespace(unsubscribe=unsubscribe, close=close))
        self.assertFalse(state["held"])
        self.assertFalse(state["unsubscribed"])

    async def test_cancellation_waits_until_the_owned_connection_is_released(self):
        entered, release = asyncio.Event(), asyncio.Event()
        state = dict(held=True)

        async def close():
            entered.set()
            await release.wait()
            state["held"] = False

        task = asyncio.create_task(close_pubsub(SimpleNamespace(aclose=close)))
        try:
            await asyncio.wait_for(entered.wait(), timeout=1)
            task.cancel()
            await asyncio.sleep(0)
            self.assertFalse(task.done())
            task.cancel()
            await asyncio.sleep(0)
            self.assertFalse(task.done())
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertFalse(state["held"])
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)

    async def test_close_error_logs_only_numeric_pool_state_and_error_type(self):
        async def close():
            raise ValueError("private payload sentinel")

        pool = SimpleNamespace(max_connections=2, _in_use_connections={1, 2}, _available_connections=[])
        with self.assertLogs("kdcube_ai_app.infra.redis.pubsub", level="WARNING") as records:
            with self.assertRaises(ValueError):
                await close_pubsub(SimpleNamespace(aclose=close, connection_pool=pool))
        text = " ".join(records.output)
        self.assertIn("pool_max=2 in_use=2 available=0", text)
        self.assertNotIn("private payload sentinel", text)
