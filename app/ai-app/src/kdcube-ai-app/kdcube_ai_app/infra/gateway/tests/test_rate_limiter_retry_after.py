# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Retry-After on a 429 is the exact wait until the request would be admitted.

The burst limit used to answer with the whole window and the hourly cap with
3600 seconds, whatever the state of the window, so a client told "rate-limited
until ..." was told the wrong time. These tests run the real admission script
against a disposable Redis (KDCUBE_TEST_REDIS_URL) under a fake clock.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from types import SimpleNamespace

import pytest

from kdcube_ai_app.auth.sessions import UserType
from kdcube_ai_app.infra.gateway import rate_limiter as rate_limiter_module
from kdcube_ai_app.infra.gateway.rate_limiter import (
    RateLimitConfig,
    RateLimitError,
    RateLimiter,
    burst_retry_after,
    hourly_retry_after,
)

needs_redis = pytest.mark.skipif(
    not os.getenv("KDCUBE_TEST_REDIS_URL"), reason="requires a disposable Redis (KDCUBE_TEST_REDIS_URL)"
)

# An instant 100 s into a clock hour, far from the hour's end.
HOUR_START = 1_765_000_800.0
T0 = HOUR_START + 100.0


class _Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def time(self) -> float:
        return self.now


class _Monitor:
    def __init__(self) -> None:
        self.events: list[dict] = []

    async def record_throttling_event(self, **values):
        self.events.append(values)


def _limiter(burst: int, hourly: int, window: int = 60):
    import redis.asyncio as aioredis

    limiter = RateLimiter.__new__(RateLimiter)
    limiter.redis_url = os.environ["KDCUBE_TEST_REDIS_URL"]
    limiter.redis = aioredis.from_url(limiter.redis_url)
    limiter.gateway_config = SimpleNamespace(
        redis=SimpleNamespace(rate_limit_key_ttl=3600),
        profile=SimpleNamespace(value="test"),
    )
    monitor = _Monitor()
    limiter.monitor = monitor
    limiter.RATE_LIMIT_PREFIX = f"test:rate-retry-after:{uuid.uuid4().hex}"
    limiter.limits = {
        UserType.REGISTERED: RateLimitConfig(requests_per_hour=hourly, burst_limit=burst, burst_window=window)
    }
    return limiter, monitor


def _session() -> SimpleNamespace:
    return SimpleNamespace(
        session_id=f"session-{uuid.uuid4().hex}", rate_limit_subject="", user_type=UserType.REGISTERED,
    )


async def _attempt(limiter, session):
    """None when admitted, else the refusal's retry_after."""
    try:
        await limiter.check_and_record(session, SimpleNamespace(), "/api/x")
        return None
    except RateLimitError as exc:
        return exc.retry_after


@pytest.fixture
def clock(monkeypatch):
    fake = _Clock(T0)
    monkeypatch.setattr(rate_limiter_module.time, "time", fake.time)
    return fake


def test_helpers_round_up_and_never_answer_zero():
    assert burst_retry_after("100.0", 60, 100.0) == 60
    assert burst_retry_after("100.0", 60, 159.2) == 1  # 0.8 s left rounds up to 1
    assert burst_retry_after("100.0", 60, 160.5) == 1  # already free: still at least 1
    assert burst_retry_after(b"bad", 60, 0.0) == 60
    assert burst_retry_after("", 60, 0.0) == 60  # no score: the whole window
    assert hourly_retry_after(HOUR_START + 100.0) == 3500
    assert hourly_retry_after(HOUR_START + 3599.4) == 1
    assert hourly_retry_after(HOUR_START) == 3600


@needs_redis
def test_burst_retry_after_is_the_time_until_the_oldest_request_leaves(clock):
    async def run():
        limiter, monitor = _limiter(burst=3, hourly=1000)
        session = _session()
        # Requests at T0, T0+10 and T0+25 fill the window of 60 s.
        for offset in (0.0, 10.0, 25.0):
            clock.now = T0 + offset
            assert await _attempt(limiter, session) is None
        # At T0+30 the oldest (T0) leaves at T0+60: 30 s, not the whole window.
        clock.now = T0 + 30.0
        assert await _attempt(limiter, session) == 30
        assert monitor.events[-1]["retry_after"] == 30
        # A fraction of a second still to wait is rounded up.
        clock.now = T0 + 59.4
        assert await _attempt(limiter, session) == 1
        # Once T0 has left, a slot is free; the next refusal waits for T0+10.
        clock.now = T0 + 60.0
        assert await _attempt(limiter, session) is None
        clock.now = T0 + 61.0
        assert await _attempt(limiter, session) == 9
        await limiter.redis.aclose()

    asyncio.run(run())


@needs_redis
def test_burst_retry_after_waits_for_enough_departures_when_the_window_is_over_the_limit(clock):
    async def run():
        # Four requests were admitted under a limit of 4; the limit is now 2,
        # so three of them must leave before one more fits: the third oldest.
        limiter, _ = _limiter(burst=4, hourly=1000)
        session = _session()
        for offset in (0.0, 5.0, 20.0, 40.0):
            clock.now = T0 + offset
            assert await _attempt(limiter, session) is None
        limiter.limits[UserType.REGISTERED] = RateLimitConfig(requests_per_hour=1000, burst_limit=2, burst_window=60)
        clock.now = T0 + 45.0
        assert await _attempt(limiter, session) == 35  # T0+20 leaves at T0+80
        await limiter.redis.aclose()

    asyncio.run(run())


@needs_redis
def test_hourly_retry_after_is_the_time_until_the_hour_ends(clock):
    async def run():
        limiter, monitor = _limiter(burst=100, hourly=2)
        session = _session()
        assert await _attempt(limiter, session) is None
        assert await _attempt(limiter, session) is None
        clock.now = HOUR_START + 3000.0
        assert await _attempt(limiter, session) == 600
        assert monitor.events[-1]["retry_after"] == 600
        await limiter.redis.aclose()

    asyncio.run(run())


@needs_redis
def test_when_both_limits_refuse_the_later_moment_wins(clock):
    async def run():
        limiter, _ = _limiter(burst=2, hourly=2)
        session = _session()
        assert await _attempt(limiter, session) is None
        assert await _attempt(limiter, session) is None
        # Burst frees at T0+60 (10 s away), the hour at HOUR_START+3600.
        clock.now = T0 + 50.0
        assert await _attempt(limiter, session) == int(HOUR_START + 3600 - (T0 + 50.0))
        await limiter.redis.aclose()

    asyncio.run(run())


@needs_redis
def test_an_admitted_request_makes_one_redis_call(clock):
    async def run():
        limiter, _ = _limiter(burst=5, hourly=100)
        calls = []
        original = limiter.redis.eval

        async def counting_eval(*args, **kwargs):
            calls.append(args[0][:20])
            return await original(*args, **kwargs)

        limiter.redis.eval = counting_eval
        assert await _attempt(limiter, _session()) is None
        assert len(calls) == 1
        await limiter.redis.aclose()

    asyncio.run(run())
