"""How late this process's event loop runs, for the heartbeat.

The ingress runs socket.io, the answer fan-out and the REST API on one event loop per process: when that loop is
busy, every socket on it waits. A small task asks to wake every ``interval`` seconds and records how late it woke;
the heartbeat reports the worst lateness of the last ``window`` seconds.

Server cost: none outside the process (one timer per process; the value rides the heartbeat it already sends).
"""
from __future__ import annotations

import asyncio
import time
from collections import deque
from typing import Callable, Deque, Dict, Optional, Tuple


class EventLoopLag:
    def __init__(self, *, interval: float = 0.5, window: float = 60.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.interval = interval
        self.window = window
        self._clock = clock
        self._samples: Deque[Tuple[float, float]] = deque()
        self._task: Optional[asyncio.Task] = None

    def record(self, at: float, lag: float) -> None:
        self._samples.append((at, max(0.0, lag)))
        while self._samples and self._samples[0][0] < at - self.window:
            self._samples.popleft()

    def snapshot(self) -> Dict[str, float]:
        """The worst and the latest lateness, in milliseconds; empty before the first sample."""
        now = self._clock()
        recent = [lag for at, lag in self._samples if at >= now - self.window]
        if not recent:
            return {}
        return {"max_ms": round(max(recent) * 1000, 1), "last_ms": round(recent[-1] * 1000, 1),
                "window_seconds": self.window}

    async def _run(self) -> None:
        while True:
            asked = self._clock()
            await asyncio.sleep(self.interval)
            woke = self._clock()
            self.record(woke, woke - asked - self.interval)

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self._run(), name="event-loop-lag")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
