# SPDX-License-Identifier: MIT
"""Run Git with a bounded lifetime, including its transport/pack children."""
from __future__ import annotations

import asyncio
import os
import signal
import subprocess
from typing import Optional


async def _stop(proc: asyncio.subprocess.Process) -> None:
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except ProcessLookupError:
        pass
    # Drain the pipes too: waiting without reading can block on a full pipe.
    await proc.communicate()


async def run_git_process(
    args: list[str], *, env: Optional[dict[str, str]], timeout: float,
) -> subprocess.CompletedProcess[str]:
    creation = asyncio.create_task(asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        env=env, start_new_session=os.name == "posix",
    ))
    try:
        proc = await asyncio.shield(creation)
    except asyncio.CancelledError:
        # A lease can be lost while creation is yielding. Retrieve the process
        # before unwinding so its children cannot outlive the cancelled call.
        proc = await creation
        await _stop(proc)
        raise
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError) as error:
        await _stop(proc)
        if isinstance(error, asyncio.CancelledError):
            raise
        raise TimeoutError(f"git command timed out after {timeout}s: {' '.join(args)}") from error
    return subprocess.CompletedProcess(
        args, proc.returncode or 0,
        stdout=stdout.decode("utf-8", errors="replace"),
        stderr=stderr.decode("utf-8", errors="replace"),
    )
