# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The platform sign-in routes over an in-memory flow: the login redirect
with its attempt cookie, the callback that sets the session cookie and
clears the attempt, the refusals, and the status document."""

from __future__ import annotations

from http.cookies import SimpleCookie

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from connection_hub.server_side_login.cookies import StandardCookiePolicy
from connection_hub.server_side_login.flow import BrowserSessionFlow
from connection_hub.server_side_login.memory import MemoryLoginAttemptStore, MemorySessionBackend
from connection_hub.server_side_login.model import LoginAttempt, SessionPolicy, VerifiedIdentity
from connection_hub.server_side_login.protocols import UpstreamRejected

from kdcube_ai_app.auth.sessions import UserSession, UserType
from kdcube_ai_app.apps.chat.ingress.platform_session import (
    LOGIN_LOCATION_HEADER,
    REQUIRE_SESSION_ROUTE,
    create_platform_session_router,
)
from kdcube_ai_app.apps.middleware.gateway import STATE_SESSION


class FakeUpstream:
    name = "fake-idp"

    def __init__(self) -> None:
        self.reject = False

    async def begin(self, attempt: LoginAttempt) -> str:
        return f"https://idp.example/authorize?state={attempt.state}"

    async def complete(self, params, attempt: LoginAttempt) -> VerifiedIdentity:
        if self.reject:
            raise UpstreamRejected("id_token_invalid", "bad token")
        return VerifiedIdentity(provider="fake", subject="u1", email="u1@example.com", name="U One")

    def logout_url(self, *, post_logout_redirect: str = "") -> str:
        return ""


def _cookies(response) -> dict[str, SimpleCookie]:
    jar: dict[str, SimpleCookie] = {}
    for header in response.headers.get_list("set-cookie"):
        cookie = SimpleCookie()
        cookie.load(header)
        for name, morsel in cookie.items():
            jar[name] = morsel
    return jar


@pytest.fixture
def harness():
    upstream = FakeUpstream()
    policy = SessionPolicy(
        idle_ttl_seconds=600, max_ttl_seconds=3600, touch_interval_seconds=60, attempt_ttl_seconds=120,
        return_origins=("https://www.kdcube.example",),
    )
    flow = BrowserSessionFlow(
        backend=MemorySessionBackend(secret="s"),
        attempts=MemoryLoginAttemptStore(),
        upstream=upstream,
        cookies=StandardCookiePolicy(session_name="__Secure-LATC", secure=True),
        policy=policy,
    )
    state = {"flow": flow}

    async def provide(_request):
        return state["flow"]

    app = FastAPI()

    @app.middleware("http")
    async def bind_test_session(request, call_next):
        if request.headers.get("x-test-platform-user") == "registered":
            setattr(
                request.state,
                STATE_SESSION,
                UserSession(
                    session_id="session-1",
                    user_type=UserType.REGISTERED,
                    user_id="user-1",
                ),
            )
        return await call_next(request)

    app.include_router(create_platform_session_router(flow_provider=provide))
    client = TestClient(app, base_url="https://kdcube.example")
    return client, upstream, state


def test_login_redirects_to_the_upstream_with_a_bound_attempt_cookie(harness):
    client, _, _ = harness
    response = client.get("/api/platform/session/login", params={"next": "/chat?x=1"}, follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"].startswith("https://idp.example/authorize?state=")
    assert response.headers["cache-control"] == "no-store"
    jar = _cookies(response)
    attempt = jar["__Host-kdcube-login"]
    assert attempt["httponly"] and attempt["secure"] and attempt["path"] == "/"
    assert int(attempt["max-age"]) == 120


def test_require_session_redirect_contract_preserves_the_full_return_uri(harness):
    client, _, _ = harness
    response = client.get(
        REQUIRE_SESSION_ROUTE,
        headers={
            "x-kdcube-original-uri": (
                "/sites/problem-board/?view=inbox&message="
                "work%3Ainbox%3Aone"
            ),
        },
        follow_redirects=False,
    )

    assert response.status_code == 401
    assert response.headers[LOGIN_LOCATION_HEADER] == (
        "/api/platform/session/login?next=%2Fsites%2Fproblem-board%2F%3Fview%3Dinbox%26message%3Dwork%253Ainbox%253Aone"
    )
    assert response.headers["cache-control"] == "no-store"


def test_require_session_allows_a_registered_platform_user(harness):
    client, _, _ = harness
    response = client.get(
        REQUIRE_SESSION_ROUTE,
        headers={"x-test-platform-user": "registered"},
    )

    assert response.status_code == 204


def test_require_session_defers_when_server_side_login_is_not_configured(harness):
    client, _, state = harness
    state["flow"] = None

    response = client.get(REQUIRE_SESSION_ROUTE)

    assert response.status_code == 204


def test_callback_sets_the_session_cookie_and_clears_the_attempt(harness):
    client, _, _ = harness
    start = client.get("/api/platform/session/login", params={"next": "/chat?x=1"}, follow_redirects=False)
    state = start.headers["location"].split("state=")[1]
    binding = _cookies(start)["__Host-kdcube-login"].value

    client.cookies.set("__Host-kdcube-login", binding)
    done = client.get("/api/platform/session/callback", params={"state": state, "code": "abc"}, follow_redirects=False)
    assert done.status_code == 302
    assert done.headers["location"] == "/chat?x=1"
    jar = _cookies(done)
    session = jar["__Secure-LATC"]
    assert session.value.startswith("kst1.")
    assert session["httponly"] and session["secure"] and session["samesite"].lower() == "lax"
    assert int(session["max-age"]) == 3600
    assert jar["__Host-kdcube-login"]["max-age"] in ("0", "") or jar["__Host-kdcube-login"].value == ""


def test_callback_without_the_binding_cookie_is_refused_and_the_attempt_is_spent(harness):
    client, _, _ = harness
    start = client.get("/api/platform/session/login", follow_redirects=False)
    state = start.headers["location"].split("state=")[1]
    binding = _cookies(start)["__Host-kdcube-login"].value
    client.cookies.clear()  # another browser: it never received the attempt cookie

    refused = client.get("/api/platform/session/callback", params={"state": state, "code": "abc"}, follow_redirects=False)
    assert refused.status_code == 400
    assert "binding_mismatch" in refused.text
    assert "__Secure-LATC" not in _cookies(refused)

    client.cookies.set("__Host-kdcube-login", binding)
    replay = client.get("/api/platform/session/callback", params={"state": state, "code": "abc"}, follow_redirects=False)
    assert replay.status_code == 400 and "attempt_missing" in replay.text, "the attempt was spent by the refused call"


def test_upstream_rejection_is_a_plain_page_not_a_stack(harness):
    client, upstream, _ = harness
    upstream.reject = True
    start = client.get("/api/platform/session/login", follow_redirects=False)
    state = start.headers["location"].split("state=")[1]
    binding = _cookies(start)["__Host-kdcube-login"].value
    client.cookies.set("__Host-kdcube-login", binding)
    response = client.get("/api/platform/session/callback", params={"state": state, "code": "abc"}, follow_redirects=False)
    assert response.status_code == 400
    assert "id_token_invalid" in response.text and "Try again" in response.text
    assert "Traceback" not in response.text


def test_status_and_the_unconfigured_lane(harness):
    client, _, state = harness
    status = client.get("/api/platform/session/status").json()
    assert status["configured"] is True and status["authenticator"] == "fake-idp"
    assert status["loginUrl"] == "/api/platform/session/login" and status["idleTtlSeconds"] == 600

    state["flow"] = None
    assert client.get("/api/platform/session/status").json()["configured"] is False
    assert client.get("/api/platform/session/login", follow_redirects=False).status_code == 404
    assert client.get("/api/platform/session/callback", params={"state": "x"}, follow_redirects=False).status_code == 404


def test_signed_out_continues_to_the_destination_from_the_return_cookie(harness):
    client, _, state = harness
    client.cookies.set("__Host-kdcube-return", "/chat?tab=2")
    response = client.get("/api/platform/session/signed-out", follow_redirects=False)
    # The landing page learns the person signed out, so it does not start a login by itself.
    assert response.status_code == 302 and response.headers["location"] == "/chat?tab=2&signed_out=1"
    assert _cookies(response)["__Host-kdcube-return"].value == "", "the return cookie is cleared"

    client.cookies.set("__Host-kdcube-return", "https://evil.example/x")
    assert client.get("/api/platform/session/signed-out", follow_redirects=False).headers["location"] == "/?signed_out=1"
    client.cookies.clear()
    assert client.get("/api/platform/session/signed-out", follow_redirects=False).headers["location"] == "/?signed_out=1"
    assert client.get("/api/platform/session/status").json()["signedOutUrl"] == "/api/platform/session/signed-out"

    state["flow"] = None
    assert client.get("/api/platform/session/signed-out", follow_redirects=False).status_code == 302


def test_sign_in_and_signed_out_return_to_a_listed_website_origin(harness):
    client, _, _ = harness
    start = client.get("/api/platform/session/login", params={"next": "https://www.kdcube.example/docs?x=1"}, follow_redirects=False)
    state = start.headers["location"].split("state=")[1]
    client.cookies.set("__Host-kdcube-login", _cookies(start)["__Host-kdcube-login"].value)
    done = client.get("/api/platform/session/callback", params={"state": state, "code": "abc"}, follow_redirects=False)
    assert done.headers["location"] == "https://www.kdcube.example/docs?x=1"

    client.cookies.set("__Host-kdcube-return", "https://www.kdcube.example/pricing")
    assert client.get("/api/platform/session/signed-out", follow_redirects=False).headers["location"] == "https://www.kdcube.example/pricing"
    client.cookies.set("__Host-kdcube-return", "https://evil.example/pricing")
    assert client.get("/api/platform/session/signed-out", follow_redirects=False).headers["location"] == "/?signed_out=1"


# ---- the attempt store failing: a stable, safe outcome ----------------------

class _UnreachableRedis:
    """A Redis that refuses every call, as when the server is down."""

    def __getattr__(self, name):
        from redis.exceptions import ConnectionError as RedisConnectionError

        def refuse(*_args, **_kwargs):
            raise RedisConnectionError("Error 111 connecting to redis:6379. Connection refused.")

        return refuse


def _flow_with_an_unreachable_attempt_store(upstream, policy):
    from kdcube_ai_app.auth.bundle import BundleSessionAuthority
    from kdcube_ai_app.auth.bundle.login_lane import RedisLoginAttemptStore

    authority = BundleSessionAuthority(tenant="t", project="p", redis=_UnreachableRedis(), secret="s3cret")
    return BrowserSessionFlow(
        backend=MemorySessionBackend(secret="s"),
        attempts=RedisLoginAttemptStore(authority),
        upstream=upstream,
        cookies=StandardCookiePolicy(session_name="__Secure-LATC", secure=True),
        policy=policy,
    )


@pytest.mark.parametrize("route", ["login", "callback"])
def test_an_unavailable_attempt_store_answers_a_coded_safe_page(harness, route):
    client, upstream, state = harness
    state["flow"] = _flow_with_an_unreachable_attempt_store(upstream, state["flow"].policy)

    if route == "login":
        response = client.get("/api/platform/session/login", params={"next": "/chat"}, follow_redirects=False)
    else:
        client.cookies.set("__Host-kdcube-login", "binding")
        response = client.get(
            "/api/platform/session/callback",
            params={"code": "c", "state": "s"},
            follow_redirects=False,
        )

    assert response.status_code == 503
    assert response.headers["cache-control"] == "no-store"
    assert "<code>login_attempt_store_unavailable</code>" in response.text
    assert "Start the sign-in again." in response.text
    assert "/api/platform/session/login" in response.text
    assert "Connection refused" not in response.text
    assert "Traceback" not in response.text
