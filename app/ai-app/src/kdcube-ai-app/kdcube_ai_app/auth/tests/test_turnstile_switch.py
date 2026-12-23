# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The Turnstile check at sign-in is switched off for a while and on again, live: the next sign-in follows, the change
is recorded, and a missing, expired, malformed or unreadable switch leaves the decision to the descriptor."""

from __future__ import annotations

import asyncio
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from kdcube_ai_app.apps.chat.ingress import platform_session
from kdcube_ai_app.apps.chat.ingress.tests import test_platform_sign_in_page as page_harness
from kdcube_ai_app.apps.chat.ingress.tests.test_platform_sign_in_turnstile import FakeSiteverify, _sign_in, _verifier
from kdcube_ai_app.auth.bundle import turnstile_switch as module
from kdcube_ai_app.auth.bundle.turnstile_switch import (
    HISTORY_LENGTH,
    MAX_MINUTES,
    SECTION,
    TurnstileSwitch,
    TurnstileSwitchRefused,
    read_turnstile_switch,
    set_turnstile_switch,
)
from kdcube_ai_app.infra.platform_settings.updates import PlatformSettingsUpdate, PlatformSettingsUpdateListener

WHERE = {"tenant": "t", "project": "p"}
STATE = "kdcube:config:turnstile-switch:{t:p}"
ADMIN = "kdcube:role:super-admin"


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now


class FakeRedis:
    """Values, one list and the published messages; ``failures`` reads fail before one answers."""

    def __init__(self):
        self.values, self.expiries, self.lists, self.published, self.reads, self.failures = {}, {}, {}, [], 0, 0

    async def get(self, key):
        self.reads += 1
        if self.failures:
            self.failures -= 1
            raise ConnectionError("no redis")
        value = self.values.get(key)
        return value.encode() if isinstance(value, str) else value

    async def lrange(self, key, start, end):
        return [item.encode() for item in self.lists.get(key, [])[start:end + 1]]

    async def publish(self, channel, message):
        self.published.append((channel, json.loads(message)))
        return 2

    def pipeline(self, transaction):
        assert transaction is True
        return FakeBatch(self)


class FakeBatch:
    def __init__(self, redis):
        self.redis, self.steps = redis, []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    def set(self, key, value, ex):
        self.steps.append(lambda: (self.redis.values.__setitem__(key, value), self.redis.expiries.__setitem__(key, ex)))

    def delete(self, key):
        self.steps.append(lambda: self.redis.values.pop(key, None))

    def lpush(self, key, value):
        self.steps.append(lambda: self.redis.lists.setdefault(key, []).insert(0, value))

    def ltrim(self, key, start, end):
        self.steps.append(lambda: self.redis.lists.__setitem__(key, self.redis.lists[key][start:end + 1]))

    async def execute(self):
        for step in self.steps:
            step()


def run(awaitable):
    return asyncio.run(awaitable)


def deliver(redis, switch):
    """The last published notice, through the platform's own listener and its section handlers."""
    listener = PlatformSettingsUpdateListener(redis, **WHERE, handlers={SECTION: switch.handler(redis)})
    assert run(listener.dispatch(PlatformSettingsUpdate.from_payload(redis.published[-1][1]))) is True


@pytest.fixture
def signed(monkeypatch):
    """The sign-in routes with their own default provider, Turnstile configured, and this process's switch."""
    clock, redis, siteverify = Clock(), FakeRedis(), FakeSiteverify()
    switch = TurnstileSwitch(clock=clock, retry_seconds=0)
    monkeypatch.setattr(module, "_SWITCH", switch)
    monkeypatch.setattr(platform_session, "default_verifier", lambda: _verifier(siteverify))
    build = platform_session.create_platform_session_router
    monkeypatch.setattr(page_harness, "create_platform_session_router",
                        lambda **options: build(**{**options, "turnstile": None}))
    client, cognito = page_harness._harness()
    return client, cognito, redis, switch, clock, siteverify


def attempt(client):
    return client.get("/api/platform/session/sign-in", headers={"accept": "application/json"}).json()


def test_off_then_on_the_next_sign_in_follows(signed):
    client, cognito, redis, switch, clock, siteverify = signed
    before = attempt(client)
    assert before["turnstile"]["siteKey"]
    assert _sign_in(client, before["state"]).json()["reason"] == "turnstile_missing"

    run(set_turnstile_switch(redis, **WHERE, off=True, actor="admin", minutes=30, clock=clock))
    deliver(redis, switch)
    off = attempt(client)
    assert "turnstile" not in off
    assert "turnstile" not in client.get("/api/platform/session/status").json()
    page, state = page_harness._open_page(client)
    assert "challenges.cloudflare.com" not in page.headers["content-security-policy"]
    cognito.script["InitiateAuth"] = [page_harness.TOKENS]
    assert _sign_in(client, state).json()["status"] == "signed_in"
    assert siteverify.forms == []

    run(set_turnstile_switch(redis, **WHERE, off=False, actor="admin", clock=clock))
    deliver(redis, switch)
    again = attempt(client)
    assert again["turnstile"]["siteKey"]
    assert _sign_in(client, again["state"]).json()["reason"] == "turnstile_missing"


def test_it_is_on_again_by_itself_when_the_time_is_over(signed):
    client, _cognito, redis, switch, clock, _siteverify = signed
    run(set_turnstile_switch(redis, **WHERE, off=True, actor="admin", minutes=10, clock=clock))
    deliver(redis, switch)
    assert redis.expiries[STATE] == 600
    clock.now += 599
    assert "turnstile" not in attempt(client)
    clock.now += 1
    assert attempt(client)["turnstile"]["siteKey"]


def test_a_sign_in_reads_nothing_for_the_switch(signed):
    client, cognito, redis, switch, clock, _siteverify = signed
    run(set_turnstile_switch(redis, **WHERE, off=True, actor="admin", clock=clock))
    deliver(redis, switch)
    reads = redis.reads
    cognito.script["InitiateAuth"] = [page_harness.TOKENS] * 3
    for _ in range(3):
        assert _sign_in(client, attempt(client)["state"]).json()["status"] == "signed_in"
    assert redis.reads == reads == 1


@pytest.mark.parametrize("stored", [
    None, "", "not json", "[]", "{}", '{"off_until": "soon"}', '{"off_until": true}', '{"off_until": NaN}',
    '{"off_until": 1}', '{"off_until": 9999999999}',
])
def test_a_missing_malformed_or_impossible_switch_leaves_the_check_on(signed, stored):
    client, _cognito, redis, switch, clock, _siteverify = signed
    run(set_turnstile_switch(redis, **WHERE, off=True, actor="admin", clock=clock))
    deliver(redis, switch)
    assert switch.is_off()
    redis.values[STATE] = stored
    run(switch.reload(redis, **WHERE))
    assert attempt(client)["turnstile"]["siteKey"]


def test_an_unreadable_switch_leaves_the_check_on_and_is_read_again(signed):
    client, _cognito, redis, switch, clock, _siteverify = signed
    run(set_turnstile_switch(redis, **WHERE, off=True, actor="admin", clock=clock))
    redis.failures = 2
    deliver(redis, switch)
    assert switch.is_off()

    redis.failures = module.READ_TRIES
    listener = PlatformSettingsUpdateListener(redis, **WHERE, handlers={SECTION: switch.handler(redis)})
    with pytest.raises(ConnectionError):   # run() subscribes again after this, and rereads
        run(listener.catch_up())
    assert attempt(client)["turnstile"]["siteKey"]
    run(listener.catch_up())
    assert "turnstile" not in attempt(client)


def test_who_switched_it_when_until_when_and_why_can_be_read_afterwards(caplog):
    clock, redis = Clock(), FakeRedis()
    run(set_turnstile_switch(redis, **WHERE, off=True, actor="first", minutes=5, reason="Cloudflare is down", clock=clock))
    clock.now += 60
    answer = run(set_turnstile_switch(redis, **WHERE, off=False, actor="second", clock=clock))
    assert answer["workers_told"] == 2
    read = run(read_turnstile_switch(redis, **WHERE, clock=clock))
    assert read["switched_off"] is False
    assert [(row["state"], row["by"]) for row in read["history"]] == [("on", "second"), ("off", "first")]
    first = read["history"][1]
    assert first["reason"] == "Cloudflare is down" and first["at"] < read["history"][0]["at"] < first["until"]
    assert "switched off by first" in caplog.text and "switched on by second" in caplog.text
    channel, notice = redis.published[0]
    assert channel == "kdcube:config:platform-settings:update:t:p"
    assert (notice["section"], notice["actor"]) == (SECTION, "first") and "Cloudflare" not in json.dumps(notice)
    for _ in range(HISTORY_LENGTH + 5):
        run(set_turnstile_switch(redis, **WHERE, off=False, actor="second", clock=clock))
    assert len(redis.lists[STATE + ":history"]) == HISTORY_LENGTH


@pytest.mark.parametrize("change", [
    {"actor": " "}, {"minutes": 0}, {"minutes": MAX_MINUTES + 1}, {"minutes": True}, {"minutes": "60"}, {"minutes": 1.5},
])
def test_a_change_without_a_name_or_with_a_wrong_time_is_refused_and_stores_nothing(change):
    redis = FakeRedis()
    with pytest.raises(TurnstileSwitchRefused):
        run(set_turnstile_switch(redis, **WHERE, **{"off": True, "actor": "admin", **change}))
    assert redis.values == {} and redis.lists == {} and redis.published == []


def test_the_longest_time_holds_although_another_machines_clock_is_behind():
    clock, behind, redis = Clock(), Clock(), FakeRedis()
    behind.now -= 30
    switch = TurnstileSwitch(clock=behind)
    run(set_turnstile_switch(redis, **WHERE, off=True, actor="admin", minutes=MAX_MINUTES, clock=clock))
    run(switch.reload(redis, **WHERE))
    assert switch.is_off()


# ---- the administrators' route -------------------------------------------------------------------------


@pytest.fixture
def admin(monkeypatch):
    from types import SimpleNamespace

    from kdcube_ai_app.apps.chat.ingress.monitoring import monitoring

    redis = FakeRedis()
    monkeypatch.setattr(monitoring, "_get_router_redis", lambda: redis)
    monkeypatch.setattr(monitoring, "get_settings", lambda: SimpleNamespace(TENANT="t", PROJECT="p"))
    monkeypatch.setattr(monitoring, "turnstile_config", lambda: object())
    routes = [route for route in monitoring.router.routes if route.path == "/admin/sign-in/turnstile"]
    app = FastAPI()
    app.include_router(monitoring.router)
    for route in routes:
        for dependency in route.dependant.dependencies:
            app.dependency_overrides[dependency.call] = lambda: SimpleNamespace(username="the-admin", user_id="u1")
    return TestClient(app, base_url="https://app.example.test"), redis, routes


def test_an_administrator_switches_and_reads_it(admin):
    client, _redis, _routes = admin
    path = "/admin/sign-in/turnstile"
    assert client.get(path).json() == {"configured": True, "switched_off": False, "history": []}
    off = client.post(path, json={"state": "off", "minutes": 15, "reason": "outage"}).json()
    assert (off["state"], off["by"], off["reason"]) == ("off", "the-admin", "outage")
    read = client.get(path).json()
    assert read["switched_off"] is True and read["until"] == off["until"]
    assert client.post(path, json={"state": "on"}).json()["state"] == "on"
    assert client.get(path).json()["switched_off"] is False


@pytest.mark.parametrize("body, headers, status", [
    ({"state": "maybe"}, {}, 400), ({}, {}, 400), ({"state": "off", "minutes": 100000}, {}, 400),
    ({"state": "off"}, {"origin": "https://elsewhere.test"}, 403),
])
def test_a_wrong_request_or_another_website_changes_nothing(admin, body, headers, status):
    client, redis, _routes = admin
    assert client.post("/admin/sign-in/turnstile", json=body, headers=headers).status_code == status
    assert redis.values == {} and redis.published == []


def test_both_routes_ask_for_the_administrators_role(admin):
    from kdcube_ai_app.auth.AuthManager import RequireRoles, RequireUser

    _client, _redis, routes = admin
    assert {method for route in routes for method in route.methods} == {"GET", "POST"}
    for route in routes:
        (guard,) = route.dependant.dependencies
        held = [cell.cell_contents for cell in guard.call.__closure__ or ()]
        requirements = [item for value in held for item in (value if isinstance(value, (tuple, list)) else (value,))]
        assert any(isinstance(item, RequireUser) for item in requirements)
        roles = [item for item in requirements if isinstance(item, RequireRoles)]
        assert roles and ADMIN in repr(vars(roles[0]))


def test_ingress_listens_for_the_switch():
    from pathlib import Path

    source = (Path(platform_session.__file__).parent / "web_app.py").read_text()
    assert "TURNSTILE_SWITCH_SECTION: turnstile_switch().handler(app.state.redis_async)" in source
