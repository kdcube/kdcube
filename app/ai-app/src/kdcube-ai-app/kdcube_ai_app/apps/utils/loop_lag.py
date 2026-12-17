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

The service's ``log.loop_lag_warn_sec`` in ``assembly.yaml`` sets the
threshold (default 0.5 s); zero turns the sampler off.
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Optional

DEFAULT_THRESHOLD_SEC = 0.5
DEFAULT_INTERVAL_SEC = 0.25

logger = logging.getLogger("kdcube.loop_lag")


def loop_lag_threshold() -> float:
    """This service's ``log.loop_lag_warn_sec``; the default when it can't be read."""
    try:
        from kdcube_ai_app.apps.chat.sdk.config import get_settings

        return float(get_settings().PLATFORM.LOG.LOOP_LAG_WARN_SEC)
    except Exception:  # noqa: BLE001 - diagnostics fall back to the default
        logger.warning(
            "log.loop_lag_warn_sec could not be read; using %ss", DEFAULT_THRESHOLD_SEC, exc_info=True)
        return DEFAULT_THRESHOLD_SEC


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


def start_loop_lag_watch(
    component: str, threshold: Optional[float] = None
) -> Optional["asyncio.Task[None]"]:
    """Start the sampler on the running loop, or return None when it is off."""
    if threshold is None:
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
