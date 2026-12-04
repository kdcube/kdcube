# SPDX-License-Identifier: MIT
"""Logical-clock lease tests; no Redis service or elapsed-TTL sleeps."""
from __future__ import annotations

import asyncio
import unittest
from unittest.mock import patch

from kdcube_ai_app.storage import redis_lease


class FakeRedis:
    def __init__(self):
        self.value = "owner"
        self.now = 0
        self.expires = 3
        self.renewed = asyncio.Queue()
        self.failure = None
        self.hang = False
        self.failures_remaining = 0
        self.eval_calls = 0

    async def eval(self, script, count, key, value, ttl):
        assert "get" in script and "expire" in script
        assert count == 1 and key == "lease"
        self.eval_calls += 1
        if self.failures_remaining:
            self.failures_remaining -= 1
            raise ConnectionError("transient outage")
        if self.failure:
            raise self.failure
        if self.hang:
            await asyncio.Event().wait()
        if self.now >= self.expires or self.value != value:
            return 0
        self.expires = self.now + ttl
        self.renewed.put_nowait(self.now)
        return 1

    def competing_acquire(self):
        if self.now < self.expires:
            return False
        self.value = "other"
        self.expires = self.now + 3
        return True


class RedisLeaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = FakeRedis()
        self.ticks = asyncio.Queue()

        async def tick(seconds):
            await self.ticks.get()
            self.client.now += seconds

        replacement = patch.object(redis_lease, "_sleep", tick)
        replacement.start()
        self.addCleanup(replacement.stop)

    def lease(self, *, ttl=3):
        self.client.expires = ttl
        return redis_lease.renew_redis_lease(
            client=self.client, key="lease", value="owner", ttl_seconds=ttl,
        )

    def assert_no_renewer(self):
        self.assertFalse(any(task.get_name() == "redis-lease-renewal" for task in asyncio.all_tasks()))

    async def test_renewal_blocks_a_second_owner_past_the_original_expiry(self):
        async with self.lease():
            for _ in range(5):
                self.ticks.put_nowait(None)
                await asyncio.wait_for(self.client.renewed.get(), timeout=1)
                self.assertFalse(self.client.competing_acquire())
            self.assertGreater(self.client.now, 3)
            self.assertEqual(self.client.value, "owner")
        self.assert_no_renewer()

    async def test_changed_owner_cancels_the_operation_without_extending_other_lease(self):
        with self.assertRaises(redis_lease.RedisLeaseLost):
            async with self.lease():
                self.client.value = "other"
                self.client.expires = 20
                self.ticks.put_nowait(None)
                await asyncio.wait_for(asyncio.Event().wait(), timeout=1)
                self.fail("work continued after losing the lease")
        self.assertEqual(self.client.value, "other")
        self.assertEqual(self.client.expires, 20)
        self.assertEqual(self.client.eval_calls, 1)
        self.assert_no_renewer()

    async def test_one_transient_rpc_failure_retries_without_cancelling_work(self):
        self.client.failures_remaining = 1
        async with self.lease():
            self.ticks.put_nowait(None)
            await asyncio.wait_for(self.client.renewed.get(), timeout=1)
            self.assertEqual(self.client.eval_calls, 2)
            self.assertEqual(asyncio.current_task().cancelling(), 0)
        self.assert_no_renewer()

    async def test_handled_lease_loss_clears_its_cancellation_before_structured_work(self):
        owner = asyncio.current_task()
        before = owner.cancelling()
        self.client.failure = ConnectionError("unavailable")
        with self.assertRaises(redis_lease.RedisLeaseLost):
            async with self.lease():
                self.ticks.put_nowait(None)
                await asyncio.Event().wait()
        self.assertEqual(owner.cancelling(), before)
        async with asyncio.timeout(1):
            async with asyncio.TaskGroup() as group:
                child = group.create_task(asyncio.sleep(0, result="continued"))
        self.assertEqual(child.result(), "continued")
        self.assertEqual(self.client.eval_calls, 2)
        self.assert_no_renewer()

    async def test_redis_failure_cancels_the_operation(self):
        self.client.failure = ConnectionError("unavailable")
        with self.assertRaises(redis_lease.RedisLeaseLost):
            async with self.lease():
                self.ticks.put_nowait(None)
                await asyncio.wait_for(asyncio.Event().wait(), timeout=1)
        self.assertLess(self.client.now, self.client.expires)
        self.assert_no_renewer()

    async def test_hung_renewal_is_bounded_and_stops_work_before_expiry(self):
        self.client.hang = True
        with self.assertRaises(redis_lease.RedisLeaseLost):
            async with self.lease(ttl=1):
                self.ticks.put_nowait(None)
                await asyncio.wait_for(asyncio.Event().wait(), timeout=1)
        self.assert_no_renewer()

    async def test_external_cancellation_is_preserved(self):
        entered = asyncio.Event()

        async def operation():
            async with self.lease():
                entered.set()
                await asyncio.Event().wait()

        operation_task = asyncio.create_task(operation())
        await asyncio.wait_for(entered.wait(), timeout=1)
        operation_task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await operation_task
        self.assert_no_renewer()

    async def test_body_failure_stops_the_renewer(self):
        with self.assertRaisesRegex(ValueError, "body failure"):
            async with self.lease():
                raise ValueError("body failure")
        self.assert_no_renewer()

    async def test_invalid_ttl_is_rejected(self):
        for ttl in (0, -1, float("inf")):
            with self.subTest(ttl=ttl), self.assertRaises(ValueError):
                async with self.lease(ttl=ttl):
                    self.fail("invalid TTL accepted")
        self.assert_no_renewer()
