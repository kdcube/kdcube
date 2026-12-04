# SPDX-License-Identifier: MIT
"""Git process lifetime follows cancellation, lease loss and command timeout."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
import signal
import sys
import tempfile
import unittest
from unittest.mock import patch

from kdcube_ai_app.infra.plugin import git_bundle_process
from kdcube_ai_app.infra.plugin.git_bundle_process import run_git_process
from kdcube_ai_app.storage import redis_lease


class GitProcessTests(unittest.IsolatedAsyncioTestCase):
    async def test_result_preserves_output_and_nonzero_status_for_the_caller(self):
        result = await run_git_process(
            [sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr); sys.exit(7)"],
            env=None, timeout=5,
        )
        self.assertEqual(result.returncode, 7)
        self.assertEqual(result.stdout, "out\n")
        self.assertEqual(result.stderr, "err\n")

    @unittest.skipUnless(os.name == "posix", "process-group cancellation is a POSIX contract")
    async def test_cancellation_timeout_and_lease_loss_stop_children_before_returning(self):
        for reason in ("cancel", "timeout", "lease", "creation"):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                ready, orphan_write = root / "ready", root / "orphan-write"
                child = f"import time; from pathlib import Path; time.sleep(1); Path({str(orphan_write)!r}).write_text('continued')"
                parent = (
                    "import os, subprocess, sys, time; from pathlib import Path; "
                    f"subprocess.Popen([sys.executable, '-c', {child!r}]); "
                    f"Path({str(ready)!r}).write_text(str(os.getpid())); time.sleep(30)"
                )
                tick = asyncio.Event()
                return_process = asyncio.Event()
                original_spawn = asyncio.create_subprocess_exec

                async def delayed_spawn(*args, **kwargs):
                    proc = await original_spawn(*args, **kwargs)
                    await return_process.wait()
                    return proc

                async def renewal_tick(seconds):
                    await tick.wait()

                class LostClient:
                    async def eval(self, *args):
                        return 0

                async def operation():
                    args = [sys.executable, "-c", parent]
                    if reason == "lease":
                        async with redis_lease.renew_redis_lease(
                            client=LostClient(), key="lease", value="owner", ttl_seconds=3,
                        ):
                            return await run_git_process(args, env=None, timeout=5)
                    return await run_git_process(args, env=None, timeout=0.5 if reason == "timeout" else 5)

                with patch.object(redis_lease, "_sleep", renewal_tick), patch.object(
                    git_bundle_process.asyncio, "create_subprocess_exec",
                    delayed_spawn if reason == "creation" else original_spawn,
                ):
                    task = asyncio.create_task(operation())
                    try:
                        for _ in range(100):
                            if ready.exists():
                                break
                            await asyncio.sleep(0.01)
                        self.assertTrue(ready.exists(), "child fixture did not start")
                        if reason in ("cancel", "creation"):
                            task.cancel()
                            return_process.set()
                            expected = asyncio.CancelledError
                        elif reason == "lease":
                            tick.set()
                            expected = redis_lease.RedisLeaseLost
                        else:
                            expected = TimeoutError
                        with self.assertRaises(expected):
                            await task
                        await asyncio.sleep(1.1)
                        self.assertFalse(orphan_write.exists(), "a child wrote after its operation stopped")
                    finally:
                        return_process.set()
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                        if ready.exists():
                            try:
                                os.killpg(int(ready.read_text()), signal.SIGKILL)
                            except ProcessLookupError:
                                pass
