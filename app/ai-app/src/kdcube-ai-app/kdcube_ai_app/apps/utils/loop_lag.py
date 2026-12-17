# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Elena Viter

# kdcube_ai_app/apps/utils/loop_lag.py
"""Event-loop lag sampler: say when the loop could not run a timer on time.

A web worker that serves requests on one event loop cannot start a new
request while a callback holds the loop (CPU work, a blocking call). The
client sees that wait, but no request log does, because the request has not
started yet. This sampler sleeps for a short interval and measures how late it
wakes; when the lateness passes a threshold it logs one warning. Comparing the
warnings with the proxy's request times tells a busy loop from a slow handler.

``KDCUBE_LOOP_LAG_WARN_SEC`` sets the threshold (default 0.5 s); zero or a
negative value turns the sampler off.
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Optional

LOOP_LAG_ENV = "KDCUBE_LOOP_LAG_WARN_SEC"
DEFAULT_THRESHOLD_SEC = 0.5
DEFAULT_INTERVAL_SEC = 0.25

logger = logging.getLogger("kdcube.loop_lag")


def loop_lag_threshold() -> float:
    """The warning threshold in seconds from the environment; 0 means off."""
    raw = (os.environ.get(LOOP_LAG_ENV) or "").strip()
    if not raw:
        return DEFAULT_THRESHOLD_SEC
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_THRESHOLD_SEC
    return value if value > 0 else 0.0


async def watch_loop_lag(
    *,
    threshold: float,
    interval: float = DEFAULT_INTERVAL_SEC,
    log: logging.Logger = logger,
) -> None:
    """Log a warning each time the loop wakes this task ``threshold`` or more late."""
    loop = asyncio.get_running_loop()
    while True:
        expected = loop.time() + interval
        await asyncio.sleep(interval)
        lag = loop.time() - expected
        if lag >= threshold:
            log.warning("Event loop lag: woke %.3fs late (interval %.2fs)", lag, interval)


def start_loop_lag_watch(component: str) -> Optional["asyncio.Task[None]"]:
    """Start the sampler on the running loop, or return None when it is off."""
    threshold = loop_lag_threshold()
    if threshold <= 0:
        return None
    logger.info(
        "Event loop lag sampler started: component=%s pid=%s threshold=%.2fs",
        component, os.getpid(), threshold,
    )
    return asyncio.get_running_loop().create_task(
        watch_loop_lag(threshold=threshold), name=f"loop-lag-{component}"
    )
