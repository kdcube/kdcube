# SPDX-License-Identifier: MIT
"""What a person presses is answered when background reads have used up the ordinary budget.

Real: proc's gateway middleware, ``GatewayPolicyResolver``, ``FastAPIGatewayAdapter``,
``RequestGateway.process_request`` and ``RateLimiter`` against a disposable Redis
(KDCUBE_TEST_REDIS_URL). Stubbed: who the caller is, and the app behind the gateway, which answers 200.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from types import SimpleNamespace
from urllib.parse import unquote

import httpx
import pytest
from fastapi import FastAPI

from kdcube_ai_app.apps.chat.ingress.monitoring import monitoring
from kdcube_ai_app.apps.chat.proc import web_app
from kdcube_ai_app.apps.middleware.gateway import FastAPIGatewayAdapter
from kdcube_ai_app.apps.middleware.gateway_policy import GatewayPolicyResolver
from kdcube_ai_app.auth.sessions import UserType
from kdcube_ai_app.infra.gateway import rate_limiter as rate_limiter_module
from kdcube_ai_app.infra.gateway.gateway import RequestGateway
from kdcube_ai_app.infra.gateway.pressed_routes import parse_pressed_routes
from kdcube_ai_app.infra.gateway.rate_limiter import RateLimitConfig, RateLimiter, _try_again

needs_redis = pytest.mark.skipif(
    not os.getenv("KDCUBE_TEST_REDIS_URL"), reason="requires a disposable Redis (KDCUBE_TEST_REDIS_URL)"
)

APP = "/api/integrations/bundles/t/p/shop@1-0"
READ = f"{APP}/operations/list_orders"
PRESS = f"{APP}/public/consent/decision"
CONFIRM = f"{APP}/operations/confirm_order"
HOUR = 1_800_000_000.0 // 3600 * 3600


def _block(burst=2, hourly=100):
    return {
        "routes": [
            {"bundle": "shop@1-0", "public": "consent/decision", "method": "POST"},
            {"bundle": "shop@1-0", "operation": "confirm_order"},
        ],
        "limits": {"registered": {"burst": burst, "hourly": hourly}},
    }


class _Circuit:
    async def check_request_allowed(self, session): ...

    async def record_success(self): ...

    async def record_failure(self, reason): ...


class _Auth:
    async def resolve_session(self, request, context, allow_connection_hub=True):
        name = request.headers.get("x-test-user", "")
        return SimpleNamespace(
            session_id=f"session-{name or 'visitor'}", user_id=name or None, rate_limit_subject="",
            user_type=UserType.REGISTERED if name else UserType.ANONYMOUS,
        )


class _Proc:
    """Proc's gateway in front of an app that always answers."""

    def __init__(self, monkeypatch, *, block=None, burst=3, hourly=100):
        import redis.asyncio as aioredis

        self.now = HOUR + 100.0
        monkeypatch.setattr(rate_limiter_module.time, "time", lambda: self.now)
        self.capacity_checks: list[str] = []
        self.events: list[dict] = []
        config = SimpleNamespace(
            tenant_id="t", project_id="p", asset_routes=None, pressed_routes=parse_pressed_routes(block),
            redis=SimpleNamespace(rate_limit_key_ttl=3600), profile=SimpleNamespace(value="test"),
        )
        limiter = RateLimiter.__new__(RateLimiter)
        limiter.redis_url = os.environ["KDCUBE_TEST_REDIS_URL"]
        limiter.redis = aioredis.from_url(limiter.redis_url)
        limiter.gateway_config = config
        limiter.RATE_LIMIT_PREFIX = f"test:pressed:{uuid.uuid4().hex}"
        limits = RateLimitConfig(requests_per_hour=hourly, burst_limit=burst, burst_window=60)
        limiter.limits = {UserType.REGISTERED: limits, UserType.ANONYMOUS: limits}

        async def _event(**values):
            self.events.append(values)

        async def _capacity(user_type, session, context, endpoint):
            self.capacity_checks.append(endpoint)

        async def _nothing(*args, **kwargs): ...

        limiter.monitor = SimpleNamespace(record_throttling_event=_event)
        gateway = RequestGateway.__new__(RequestGateway)
        gateway.gateway_config = config
        gateway.circuit_manager = SimpleNamespace(get_circuit_breaker=lambda name, cfg=None: _Circuit())
        gateway.rate_limiter = limiter
        gateway.backpressure_manager = SimpleNamespace(check_capacity=_capacity)
        gateway.throttling_monitor = SimpleNamespace(record_request=_nothing)
        policy = GatewayPolicyResolver()
        policy._component = "proc"
        adapter = FastAPIGatewayAdapter(gateway, policy)
        adapter.request_auth_resolver = _Auth()
        for name, value in (("gateway_adapter", adapter), ("draining", False)):
            monkeypatch.setitem(web_app.app.state._state, name, value)
        self.limiter = limiter

        app = FastAPI()
        app.middleware("http")(web_app.gateway_middleware)

        @app.api_route("/{path:path}", methods=["GET", "POST"])
        async def answer(path: str):
            return {"ok": True}

        self.app = app
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")

    async def call(self, method, path, user="alice"):
        return await self.client.request(method, path, headers={"x-test-user": user} if user else {})

    async def use_up(self, count, user="alice"):
        for _ in range(count):
            assert (await self.call("POST", READ, user)).status_code == 200
        assert (await self.call("POST", READ, user)).status_code == 429

    async def keys(self) -> set[str]:
        prefix = self.limiter.RATE_LIMIT_PREFIX + ":"
        return {key.decode()[len(prefix):] async for key in self.limiter.redis.scan_iter(f"{prefix}*")}


def _run(test, monkeypatch, **options):
    async def run():
        proc = _Proc(monkeypatch, **options)
        try:
            await test(proc)
        finally:
            await proc.client.aclose()
            await proc.limiter.redis.aclose()

    asyncio.run(run())


@needs_redis
def test_without_the_block_background_reads_refuse_the_press(monkeypatch):
    async def test(proc):
        await proc.use_up(3)
        refused = await proc.call("POST", PRESS)
        assert refused.status_code == 429
        assert refused.json() == {"detail": "Burst limit exceeded (4/3)"}

    _run(test, monkeypatch)


@needs_redis
@pytest.mark.parametrize("limits", [{"burst": 3, "hourly": 100}, {"burst": 100, "hourly": 3}], ids=["minute", "hour"])
def test_with_the_ordinary_budget_used_up_a_press_is_still_answered(monkeypatch, limits):
    async def test(proc):
        await proc.use_up(3)
        assert (await proc.call("POST", PRESS)).status_code == 200
        assert (await proc.call("POST", READ)).status_code == 429  # a read never uses the reserve
        assert proc.capacity_checks.count(PRESS) == 1  # the overload check still holds

    _run(test, monkeypatch, block=_block(), **limits)


@needs_redis
def test_an_operation_gets_through_with_its_csrf_read_and_with_an_encoded_app_id(monkeypatch):
    async def test(proc):
        await proc.use_up(3)
        confirm = CONFIRM.replace("@", "%40")
        assert (await proc.call("GET", f"{confirm}/csrf")).status_code == 200
        assert (await proc.call("POST", confirm)).status_code == 200

    _run(test, monkeypatch, block=_block())


@needs_redis
def test_the_ordinary_budget_comes_first_so_an_idle_reserve_leaves_nothing_behind(monkeypatch):
    async def test(proc):
        for _ in range(3):
            assert (await proc.call("POST", PRESS)).status_code == 200
        assert not [key for key in await proc.keys() if "pressed" in key]
        assert [(await proc.call("POST", PRESS)).status_code for _ in range(4)] == [200, 200, 429, 429]

    _run(test, monkeypatch, block=_block(burst=2))


@needs_redis
def test_the_reserve_is_bounded_and_a_refused_press_is_written_nowhere(monkeypatch):
    async def test(proc):
        await proc.use_up(3)
        assert [(await proc.call("POST", PRESS)).status_code for _ in range(6)] == [200, 200, 429, 429, 429, 429]
        redis, prefix = proc.limiter.redis, f"{proc.limiter.RATE_LIMIT_PREFIX}:session-alice"
        assert await redis.zcard(f"{prefix}:burst") == 3
        assert await redis.zcard(f"{prefix}:pressed:burst") == 2
        assert int(await redis.get(f"{prefix}:pressed:hour:{int(proc.now // 3600)}")) == 2
        assert 0 < await redis.ttl(f"{prefix}:pressed:burst") <= 60
        assert (await proc.call("POST", READ, "bob")).status_code == 200  # another person is not touched

    _run(test, monkeypatch, block=_block(burst=2))


@needs_redis
def test_the_reserve_is_bounded_by_the_hour_too(monkeypatch):
    async def test(proc):
        answers = []
        for _ in range(4):
            proc.now += 61  # a new minute each time: only the hourly counts are left
            answers.append((await proc.call("POST", PRESS)).status_code)
        assert answers == [200, 200, 200, 429]

    _run(test, monkeypatch, block=_block(burst=5, hourly=2), burst=100, hourly=1)


@needs_redis
def test_a_call_the_ordinary_budget_lets_through_never_touches_the_reserve(monkeypatch):
    async def test(proc):
        assert (await proc.call("POST", PRESS)).status_code == 200
        assert (await proc.call("POST", READ)).status_code == 200
        redis, prefix = proc.limiter.redis, f"{proc.limiter.RATE_LIMIT_PREFIX}:session-alice"
        assert await redis.zcard(f"{prefix}:burst") == 2
        assert await redis.exists(f"{prefix}:pressed:burst", f"{prefix}:pressed:hour:{int(proc.now // 3600)}") == 0

    _run(test, monkeypatch, block=_block())


@needs_redis
@pytest.mark.parametrize(
    "path, answered",
    [
        (PRESS.replace("consent/decision", "consent%2Fdecision"), True),  # the router decodes it to the same address
        (PRESS.replace("consent/decision", "consent//decision"), False),
        (PRESS + "/", False),
        (PRESS + "%2F", False),
        (PRESS.replace("/public/", "/public/../public/"), False),
        (PRESS + "%3Fx", False),
        (PRESS + "?draft=1", True),
    ],
)
def test_only_the_address_the_router_sees_whole_has_a_reserve(monkeypatch, path, answered):
    async def test(proc):
        await proc.use_up(3)
        # Sent as a server hands it over: a client would tidy the path first.
        raw, _, query = path.partition("?")
        sent = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            sent.append(message)

        await proc.app({
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
            "path": unquote(raw), "raw_path": raw.encode("ascii"), "query_string": query.encode("ascii"),
            "root_path": "", "headers": [(b"host", b"test"), (b"x-test-user", b"alice")],
            "client": ("127.0.0.1", 1), "server": ("test", 80),
        }, receive, send)
        assert sent[0]["status"] == (200 if answered else 429)

    _run(test, monkeypatch, block=_block())


@needs_redis
def test_the_use_of_the_reserve_is_one_log_line_without_the_session_and_no_throttling_event(monkeypatch, caplog):
    async def test(proc):
        await proc.use_up(3)
        proc.events.clear()
        with caplog.at_level("INFO", logger=rate_limiter_module.__name__):
            caplog.clear()
            assert (await proc.call("POST", PRESS)).status_code == 200
        lines = [r.getMessage() for r in caplog.records if r.name == rate_limiter_module.__name__]
        assert len(lines) == 1 and "reserve_burst=1/2 reserve_hour=1/100" in lines[0]
        assert "session-alice" not in lines[0]
        assert proc.events == []

    _run(test, monkeypatch, block=_block())


@needs_redis
def test_presses_at_the_same_moment_never_pass_the_limits(monkeypatch):
    async def test(proc):
        answers = await asyncio.gather(*(proc.call("POST", PRESS) for _ in range(30)))
        assert sorted(answer.status_code for answer in answers) == [200] * 8 + [429] * 22

    _run(test, monkeypatch, block=_block(burst=5), burst=3)


@needs_redis
def test_a_role_without_a_reserve_is_refused_as_before(monkeypatch):
    async def test(proc):
        await proc.use_up(3, user="")
        refused = await proc.call("POST", PRESS, user="")
        assert (refused.status_code, refused.json()) == (429, {"detail": "Burst limit exceeded (4/3)"})

    _run(test, monkeypatch, block=_block())


@needs_redis
def test_the_refusal_says_when_to_try_again_and_that_is_true(monkeypatch):
    async def test(proc):
        await proc.use_up(3)  # at 100 s
        proc.now += 10
        assert (await proc.call("POST", PRESS)).status_code == 200  # the reserve, at 110 s
        proc.now += 10
        refused = await proc.call("POST", PRESS)  # 120 s: the ordinary budget is free again at 160 s, before the reserve
        assert refused.status_code == 429
        assert refused.json() == {"detail": "Burst limit exceeded (4/3). Try again in 40 seconds."}
        assert refused.headers["retry-after"] == "40"
        assert refused.headers["cache-control"] == "no-store"
        assert proc.events[-1]["retry_after"] == 40
        proc.now += 39
        assert (await proc.call("POST", PRESS)).status_code == 429
        proc.now += 1
        assert (await proc.call("POST", PRESS)).status_code == 200

    _run(test, monkeypatch, block=_block(burst=1))


@needs_redis
def test_when_the_ordinary_hour_is_used_up_the_wait_is_the_reserves(monkeypatch):
    async def test(proc):
        await proc.use_up(3)
        assert (await proc.call("POST", PRESS)).status_code == 200
        refused = await proc.call("POST", PRESS)
        assert refused.json() == {"detail": "Hourly limit exceeded (4/3). Try again in 60 seconds."}
        proc.now += 60
        assert (await proc.call("POST", PRESS)).status_code == 200

    _run(test, monkeypatch, block=_block(burst=1), burst=100, hourly=3)


@needs_redis
def test_when_the_reserve_is_used_up_for_the_hour_the_wait_is_the_ordinary_minute(monkeypatch):
    async def test(proc):
        await proc.use_up(3)
        assert [(await proc.call("POST", PRESS)).status_code for _ in range(2)] == [200, 429]
        refused = await proc.call("POST", PRESS)
        assert refused.json() == {"detail": "Burst limit exceeded (4/3). Try again in 60 seconds."}
        proc.now += 60
        assert (await proc.call("POST", PRESS)).status_code == 200

    _run(test, monkeypatch, block=_block(burst=5, hourly=1))


@needs_redis
def test_an_admins_reset_gives_a_person_the_reserve_back(monkeypatch):
    async def test(proc):
        await proc.use_up(3)
        assert [(await proc.call("POST", PRESS)).status_code for _ in range(2)] == [200, 429]
        monkeypatch.setattr(monitoring, "ns_key", lambda base, **_: proc.limiter.RATE_LIMIT_PREFIX)
        monkeypatch.setattr(monitoring, "_get_router_redis", lambda: proc.limiter.redis)
        monkeypatch.setattr(monitoring, "get_settings", lambda: SimpleNamespace(TENANT="t", PROJECT="p"))
        monkeypatch.setattr(monitoring.router, "state", SimpleNamespace(middleware=None), raising=False)
        await monitoring.reset_throttling_state(
            {"session_id": "session-alice", "reset_backpressure": False}, session=SimpleNamespace(session_id="admin"))
        assert await proc.keys() == set()

    _run(test, monkeypatch, block=_block(burst=1))


def test_the_wait_is_said_in_plain_words():
    assert _try_again(1) == "Try again in 1 second."
    assert _try_again(90) == "Try again in 90 seconds."
    assert _try_again(91) == "Try again in 2 minutes."
    assert _try_again(3600) == "Try again in 60 minutes."
