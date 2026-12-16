# SPDX-License-Identifier: MIT
"""The registered build files' budget: per subject and deployment-wide, atomic, finite, fail closed.

The admission tests run the real script against a disposable Redis (KDCUBE_TEST_REDIS_URL). The
gateway tests run ``Gateway.process_request`` with stub layers, to show that the asset budget is
never skipped and never falls back to the main budget.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from types import SimpleNamespace

import pytest

from kdcube_ai_app.auth.sessions import UserType
from kdcube_ai_app.infra.gateway.asset_routes import parse_asset_routes
from kdcube_ai_app.infra.gateway.gateway import RequestGateway
from kdcube_ai_app.infra.gateway.rate_limiter import (
    AssetBudgetUnavailableError,
    RateLimitConfig,
    RateLimitError,
    RateLimiter,
)

needs_redis = pytest.mark.skipif(
    not os.getenv("KDCUBE_TEST_REDIS_URL"), reason="requires a disposable Redis (KDCUBE_TEST_REDIS_URL)"
)
ENDPOINT = "/api/integrations/sites/project-board/assets/index.js"


def _settings(*, subject_burst=5, subject_hourly=100, aggregate_burst=1000, aggregate_hourly=10000, roles=None):
    roles = roles or ("anonymous", "external", "registered", "paid", "privileged")
    limits = {role: {"burst": subject_burst, "hourly": subject_hourly} for role in roles}
    limits["aggregate"] = {"burst": aggregate_burst, "hourly": aggregate_hourly}
    return parse_asset_routes({
        "targets": [{"kind": "site", "site": "project-board"}],
        "limits": limits,
        "max_in_flight_per_process": 4,
    })


class _Monitor:
    def __init__(self) -> None:
        self.events: list[dict] = []

    async def record_throttling_event(self, **values):
        self.events.append(values)


def _limiter(settings, *, redis_url=None) -> RateLimiter:
    import redis.asyncio as aioredis

    limiter = RateLimiter.__new__(RateLimiter)
    limiter.redis_url = redis_url or os.environ["KDCUBE_TEST_REDIS_URL"]
    limiter.redis = aioredis.from_url(limiter.redis_url)
    limiter.gateway_config = SimpleNamespace(
        redis=SimpleNamespace(rate_limit_key_ttl=3600),
        profile=SimpleNamespace(value="test"),
        asset_routes=settings,
    )
    limiter.monitor = _Monitor()
    limiter.RATE_LIMIT_PREFIX = f"test:rate-asset:{uuid.uuid4().hex}"
    limiter.limits = {UserType.REGISTERED: RateLimitConfig(requests_per_hour=100, burst_limit=3, burst_window=60)}
    return limiter


def _session(user_type=UserType.REGISTERED) -> SimpleNamespace:
    return SimpleNamespace(session_id=f"session-{uuid.uuid4().hex}", rate_limit_subject="", user_type=user_type)


async def _asset(limiter, session) -> bool:
    try:
        await limiter.check_and_record_asset(session, SimpleNamespace(), ENDPOINT)
        return True
    except RateLimitError:
        return False


async def _main(limiter, session) -> bool:
    try:
        await limiter.check_and_record(session, SimpleNamespace(), "/api/integrations/bundles/x/operations/y")
        return True
    except RateLimitError:
        return False


async def _keys(limiter) -> dict[str, int]:
    found = {}
    async for key in limiter.redis.scan_iter(match=f"{limiter.RATE_LIMIT_PREFIX}:*"):
        name = key.decode()
        found[name] = (
            await limiter.redis.zcard(name) if name.endswith(":burst") else int(await limiter.redis.get(name) or 0)
        )
    return found


@needs_redis
def test_the_subject_limit_admits_exactly_its_burst_and_refusals_record_nothing():
    async def run():
        limiter = _limiter(_settings(subject_burst=5))
        session = _session()
        assert [await _asset(limiter, session) for _ in range(5)] == [True] * 5
        assert [await _asset(limiter, session) for _ in range(10)] == [False] * 10
        keys = await _keys(limiter)
        assert keys[f"{limiter.RATE_LIMIT_PREFIX}:{session.session_id}:asset:burst"] == 5
        assert keys[f"{limiter.RATE_LIMIT_PREFIX}:asset:aggregate:burst"] == 5
        assert all(event["additional_data"]["rate_limit_stats"]["refused_by"] == "burst"
                   for event in limiter.monitor.events)
        await limiter.redis.aclose()

    asyncio.run(run())


@needs_redis
def test_an_aggregate_denial_allocates_nothing_in_any_bucket():
    async def run():
        limiter = _limiter(_settings(subject_burst=50, aggregate_burst=3))
        first, second = _session(UserType.ANONYMOUS), _session(UserType.ANONYMOUS)
        assert [await _asset(limiter, first) for _ in range(3)] == [True] * 3
        before = await _keys(limiter)
        # The second subject has its whole budget left, but the deployment's aggregate is full.
        assert [await _asset(limiter, second) for _ in range(5)] == [False] * 5
        assert await _keys(limiter) == before
        assert not any(second.session_id in key for key in before)
        assert limiter.monitor.events[-1]["additional_data"]["rate_limit_stats"]["refused_by"] == "aggregate_burst"
        await limiter.redis.aclose()

    asyncio.run(run())


@needs_redis
def test_the_aggregate_caps_many_anonymous_fingerprints_together():
    async def run():
        limiter = _limiter(_settings(subject_burst=60, aggregate_burst=20))
        # One request each from 30 different anonymous subjects (a client rotating its user agent).
        results = [await _asset(limiter, _session(UserType.ANONYMOUS)) for _ in range(30)]
        assert results.count(True) == 20 and results[20:] == [False] * 10
        await limiter.redis.aclose()

    asyncio.run(run())


@needs_redis
def test_the_hourly_limits_are_finite_for_every_role():
    async def run():
        limiter = _limiter(_settings(subject_burst=50, subject_hourly=4))
        for user_type in (UserType.ANONYMOUS, UserType.REGISTERED, UserType.PAID, UserType.PRIVILEGED):
            session = _session(user_type)
            assert [await _asset(limiter, session) for _ in range(6)] == [True] * 4 + [False] * 2
        await limiter.redis.aclose()

    asyncio.run(run())


@needs_redis
def test_the_asset_and_main_budgets_are_independent():
    async def run():
        limiter = _limiter(_settings(subject_burst=3))
        session = _session()
        assert [await _asset(limiter, session) for _ in range(4)] == [True, True, True, False]
        # The asset budget is spent; operations are still admitted on the main budget.
        assert [await _main(limiter, session) for _ in range(4)] == [True, True, True, False]
        other = _session()
        assert [await _main(limiter, other) for _ in range(4)] == [True, True, True, False]
        # The main budget is spent; files are still admitted on the asset budget.
        assert await _asset(limiter, other) is True
        await limiter.redis.aclose()

    asyncio.run(run())


@needs_redis
def test_a_user_type_without_an_asset_limit_is_refused_and_records_nothing():
    async def run():
        limiter = _limiter(_settings())
        limiter.gateway_config.asset_routes.limits.pop("paid")
        with pytest.raises(AssetBudgetUnavailableError) as exc_info:
            await limiter.check_and_record_asset(_session(UserType.PAID), SimpleNamespace(), ENDPOINT)
        assert exc_info.value.code == 503 and exc_info.value.retry_after
        assert await _keys(limiter) == {}
        await limiter.redis.aclose()

    asyncio.run(run())


def test_a_failing_store_refuses_with_503_never_admits():
    async def run():
        # Nothing listens on port 1: every call fails at connect.
        limiter = _limiter(_settings(), redis_url="redis://127.0.0.1:1/0")
        with pytest.raises(AssetBudgetUnavailableError) as exc_info:
            await limiter.check_and_record_asset(_session(), SimpleNamespace(), ENDPOINT)
        assert exc_info.value.code == 503
        await limiter.redis.aclose()

    asyncio.run(run())


class _Circuit:
    async def check_request_allowed(self, session):
        return None

    async def record_success(self):
        return None

    async def record_failure(self, reason):
        return None


def _gateway(record: list[str], *, fail_asset: Exception | None = None) -> RequestGateway:
    async def _asset_check(session, context, endpoint):
        record.append("asset")
        if fail_asset is not None:
            raise fail_asset

    async def _main_check(session, context, endpoint):
        record.append("main")

    async def _capacity(user_type, session, context, endpoint):
        record.append("backpressure")

    async def _noop(*args, **kwargs):
        return None

    gateway = RequestGateway.__new__(RequestGateway)
    gateway.circuit_manager = SimpleNamespace(get_circuit_breaker=lambda name, cfg=None: _Circuit())
    gateway.rate_limiter = SimpleNamespace(check_and_record_asset=_asset_check, check_and_record=_main_check)
    gateway.backpressure_manager = SimpleNamespace(check_capacity=_capacity)
    gateway.throttling_monitor = SimpleNamespace(record_request=_noop)
    return gateway


@pytest.mark.parametrize("user_type", [UserType.ANONYMOUS, UserType.REGISTERED, UserType.PRIVILEGED])
def test_the_gateway_counts_an_asset_request_on_the_asset_budget_even_with_every_bypass(user_type):
    async def run():
        record: list[str] = []
        session = SimpleNamespace(user_type=user_type, session_id="s")
        await _gateway(record).process_request(
            SimpleNamespace(), [], ENDPOINT, bypass_throttling=True, bypass_gate=True,
            bypass_backpressure=False, preauthenticated_session=session, rate_budget="asset",
        )
        assert record == ["asset", "backpressure"]

        record.clear()
        await _gateway(record).process_request(
            SimpleNamespace(), [], ENDPOINT, preauthenticated_session=session,
        )
        assert record == ["main", "backpressure"]

    asyncio.run(run())


def test_the_gateway_lets_an_asset_budget_failure_refuse_the_request():
    async def run():
        record: list[str] = []
        session = SimpleNamespace(user_type=UserType.REGISTERED, session_id="s")
        with pytest.raises(AssetBudgetUnavailableError):
            await _gateway(record, fail_asset=AssetBudgetUnavailableError("down")).process_request(
                SimpleNamespace(), [], ENDPOINT, preauthenticated_session=session, rate_budget="asset",
            )
        assert record == ["asset"]

    asyncio.run(run())
