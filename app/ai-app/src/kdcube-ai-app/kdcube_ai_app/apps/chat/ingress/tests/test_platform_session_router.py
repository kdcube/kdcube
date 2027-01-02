# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The platform sign-in routes over an in-memory flow: the login redirect
with its attempt cookie, the callback that sets the session cookie and
clears the attempt, the refusals, and the status document."""

from __future__ import annotations

from http.cookies import SimpleCookie
from time import time
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from connection_hub.server_side_login.cookies import StandardCookiePolicy
from connection_hub.server_side_login.flow import BrowserSessionFlow
from connection_hub.server_side_login.memory import MemoryLoginAttemptStore, MemorySessionBackend
from connection_hub.server_side_login.model import LoginAttempt, SessionPolicy, VerifiedIdentity
from connection_hub.server_side_login.protocols import UpstreamRejected

from kdcube_ai_app.apps.chat.ingress import platform_session
from kdcube_ai_app.auth.AuthManager import AuthenticationError
from kdcube_ai_app.auth.bundle.first_sign_in import FirstSignInRefused
from kdcube_ai_app.auth.bundle.platform_principal import PlatformSignInRemoved
from kdcube_ai_app.auth.bundle.login_lane import RedisLoginAttemptStore
from kdcube_ai_app.auth.bundle.sessions import BundleSessionAuthority
from kdcube_ai_app.auth.sessions import UserSession, UserType
from kdcube_ai_app.auth.tests.test_bundle_sessions import FakeRedis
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
        self.can_sign_out = False

    async def begin(self, attempt: LoginAttempt) -> str:
        return f"https://idp.example/authorize?state={attempt.state}"

    async def complete(self, params, attempt: LoginAttempt) -> VerifiedIdentity:
        if "error_description" in params:
            raise UpstreamRejected("access_denied", params["error_description"])
        if self.reject:
            raise UpstreamRejected("id_token_invalid", "bad token")
        return VerifiedIdentity(provider="fake", subject="u1", email="u1@example.com", name="U One")

    def logout_url(self, *, post_logout_redirect: str = "") -> str:
        if not self.can_sign_out:
            return ""
        return "https://idp.example/logout?" + urlencode({"return": post_logout_redirect})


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
    state = {"now": time(), "sign_in_url": platform_session.SIGN_IN_PAGE_ROUTE}
    policy = SessionPolicy(
        idle_ttl_seconds=600, max_ttl_seconds=3600, touch_interval_seconds=60, attempt_ttl_seconds=120,
        return_origins=("https://www.kdcube.example",),
    )
    flow = BrowserSessionFlow(
        backend=MemorySessionBackend(secret="s"),
        attempts=MemoryLoginAttemptStore(clock=lambda: state["now"]),
        upstream=upstream,
        cookies=StandardCookiePolicy(session_name="__Secure-LATC", secure=True),
        policy=policy,
    )
    state["flow"] = flow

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

    app.include_router(create_platform_session_router(
        flow_provider=provide,
        sign_in_url=lambda _request: state["sign_in_url"],
    ))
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
    assert "__Host-kdcube-login" not in _cookies(refused)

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


class _PlacesFull(FirstSignInRefused):
    reason = "no_place_left"


class _ListUnavailable(FirstSignInRefused):
    reason = "unavailable"


class _Asked(FirstSignInRefused):
    reason = "asked"


class _RefusingBackend(MemorySessionBackend):
    def __init__(self, refusal):
        super().__init__(secret="s")
        self.refusal = refusal

    async def login_or_register(self, identity, **kwargs):
        raise self.refusal(identity.email)


def _refusal_client(monkeypatch, *, custom_page=True, refusal=None, provider_logout=True):
    upstream = FakeUpstream()
    upstream.can_sign_out = provider_logout
    authority = BundleSessionAuthority(tenant="t", project="p", redis=FakeRedis(), secret="test-platform-secret")

    async def provide(*, origin, on_attempt_taken):
        return BrowserSessionFlow(
            backend=_RefusingBackend(refusal) if refusal else MemorySessionBackend(secret="s"),
            attempts=RedisLoginAttemptStore(authority, on_attempt_taken=on_attempt_taken),
            upstream=upstream,
            cookies=StandardCookiePolicy(session_name="__Secure-LATC", secure=True),
        )

    monkeypatch.setattr(platform_session, "platform_login_flow", provide)
    app = FastAPI()
    page = "/app/sign-in?lang=en&refused=stale&next=/stale" if custom_page else platform_session.SIGN_IN_PAGE_ROUTE
    router = create_platform_session_router(sign_in_url=lambda request: page)
    app.include_router(router)
    return TestClient(app, base_url="https://kdcube.example", follow_redirects=False)


def _callback(client, **params):
    login = client.get("/api/platform/session/login", params={"next": "/chat?tab=2"})
    assert login.status_code == 302
    state = parse_qs(urlsplit(login.headers["location"]).query)["state"][0]
    return client.get("/api/platform/session/callback", params={"state": state, "code": "test", **params})


@pytest.mark.parametrize("reason", [
    "no_place_left", "taken_off", "not_invited", "has_account", "email_not_confirmed", "now_linked", "unavailable",
])
def test_custom_page_gets_only_the_recognized_signup_reason_and_saved_next(monkeypatch, reason):
    # This upstream has no logout endpoint. The refusal returns to the custom page directly.
    client = _refusal_client(monkeypatch, provider_logout=False)
    response = _callback(client, error_description=f"PreSignUp failed with error signup:{reason}.")
    assert response.status_code == 302
    location = urlsplit(response.headers["location"])
    assert location.path == "/app/sign-in"
    assert parse_qs(location.query) == {"lang": ["en"], "refused": [reason], "next": ["/chat?tab=2"]}
    assert _cookies(response)["__Host-kdcube-login"]["max-age"] == "0"
    assert "__Secure-LATC" not in _cookies(response)


@pytest.mark.parametrize("detail", [
    "",
    "The person cancelled sign-in.",
    "PreSignUp failed with error signup:unexpected. Contact foreign@example.com <b>Details</b>",
    "PreSignUp failed with error signup:now_linked.extra.",
    "PreSignUp failed with error signup:now_linked and signup:has_account.",
    "PreSignUp failed with error signup:email_not_confirmed and signup:UNKNOWN.",
])
def test_custom_page_uses_failed_for_unrecognized_provider_text(monkeypatch, caplog, detail):
    client = _refusal_client(monkeypatch)
    response = _callback(client, error_description=detail, next="/not-the-login-target")
    location = response.headers["location"]
    page = urlsplit(location)
    assert response.status_code == 302 and page.netloc == "" and page.path == "/app/sign-in"
    assert parse_qs(page.query) == {"lang": ["en"], "refused": ["failed"], "next": ["/chat?tab=2"]}
    cookies = _cookies(response)
    assert cookies["__Host-kdcube-login"]["max-age"] == "0"
    assert "__Host-kdcube-return" not in cookies and "__Secure-LATC" not in cookies
    for value in filter(None, (detail, "foreign@example.com", "<b>")):
        assert value not in location
        assert value not in caplog.text


def test_linked_account_returns_directly_even_when_the_issuer_supports_logout(monkeypatch):
    client = _refusal_client(monkeypatch)
    response = _callback(client, error_description="PreSignUp failed with error signup:now_linked.")
    assert urlsplit(response.headers["location"]).path == "/app/sign-in"
    assert "__Host-kdcube-return" not in _cookies(response)


def test_unconfirmed_upstream_email_offers_a_fresh_issuer_sign_in(monkeypatch):
    client = _refusal_client(monkeypatch)
    response = _callback(client, error_description="PreSignUp failed with error signup:email_not_confirmed.")
    assert urlsplit(response.headers["location"]).netloc == "idp.example"
    returned = client.get("/api/platform/session/signed-out")
    page = urlsplit(returned.headers["location"])
    assert page.path == "/app/sign-in"
    assert parse_qs(page.query)["refused"] == ["email_not_confirmed"]


def test_full_signup_signs_out_then_returns_to_the_custom_page(monkeypatch, caplog):
    caplog.set_level("INFO", logger=platform_session.__name__)
    client = _refusal_client(monkeypatch, refusal=_PlacesFull)
    response = _callback(client)
    location = urlsplit(response.headers["location"])
    assert (location.netloc, location.path) == ("idp.example", "/logout")
    assert parse_qs(location.query) == {"return": ["https://kdcube.example/api/platform/session/signed-out"]}
    assert _cookies(response)["__Host-kdcube-login"]["max-age"] == "0"
    assert "__Secure-LATC" not in _cookies(response)
    returned = client.get("/api/platform/session/signed-out")
    page = urlsplit(returned.headers["location"])
    assert page.path == "/app/sign-in"
    assert parse_qs(page.query) == {
        "lang": ["en"], "refused": ["no_place_left"], "next": ["/chat?tab=2"], "signed_out": ["1"],
    }
    assert _cookies(returned)["__Host-kdcube-return"]["max-age"] == "0"
    assert "u1@example.com" not in response.headers["location"] + returned.headers["location"] + caplog.text


def test_unavailable_platform_list_leaves_the_issuer_session_usable(monkeypatch):
    client = _refusal_client(monkeypatch, refusal=_ListUnavailable)
    response = _callback(client)
    page = urlsplit(response.headers["location"])
    assert page.path == "/app/sign-in"
    assert parse_qs(page.query)["refused"] == ["unavailable"]
    assert "__Host-kdcube-return" not in _cookies(response)


def test_failed_platform_identity_lookup_returns_unavailable_to_the_custom_page(monkeypatch, caplog):
    client = _refusal_client(monkeypatch, refusal=AuthenticationError)
    response = _callback(client)

    assert response.status_code == 302
    page = urlsplit(response.headers["location"])
    assert page.path == "/app/sign-in"
    assert parse_qs(page.query)["refused"] == ["unavailable"]
    assert _cookies(response)["__Host-kdcube-login"]["max-age"] == "0"
    assert "__Secure-LATC" not in _cookies(response)
    assert "u1@example.com" not in response.headers["location"] + caplog.text


@pytest.mark.parametrize("custom_page", [True, False])
def test_a_deleted_account_is_told_so_on_either_page(monkeypatch, custom_page):
    response = _callback(_refusal_client(monkeypatch, refusal=PlatformSignInRemoved, custom_page=custom_page))
    if custom_page:
        page = urlsplit(response.headers["location"])
        assert page.path == "/app/sign-in" and parse_qs(page.query)["refused"] == ["account_deleted"]
    else:
        assert response.status_code == 403 and "This account was deleted" in response.text
    assert "__Secure-LATC" not in _cookies(response)


def test_unavailable_platform_list_has_a_builtin_retry_page(monkeypatch):
    client = _refusal_client(monkeypatch, refusal=_ListUnavailable, custom_page=False)
    response = _callback(client)
    assert response.status_code == 503
    assert "Sign-in is temporarily unavailable" in response.text
    assert "idp.example" not in response.text
    assert _cookies(response)["__Host-kdcube-login"]["max-age"] == "0"


def test_unconfigured_custom_page_keeps_the_legacy_error_page(monkeypatch, caplog):
    client = _refusal_client(monkeypatch, custom_page=False)
    response = _callback(client, error_description="signup:email_not_confirmed. foreign@example.com <b>")
    assert response.status_code == 400
    assert "access_denied" in response.text and "Try again" in response.text
    assert "location" not in response.headers
    assert "foreign@example.com" not in response.text + caplog.text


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


@pytest.mark.parametrize(("failure", "reason"), [
    ("expired", "attempt_missing"),
    ("used", "attempt_missing"),
    ("other_browser", "binding_mismatch"),
    ("store_unavailable", "login_attempt_store_unavailable"),
])
def test_unfinished_callback_returns_to_the_configured_sign_in_page(harness, failure, reason):
    client, upstream, state = harness
    state["sign_in_url"] = "/app/sign-in?lang=en&refused=stale&next=/stale"
    start = client.get("/api/platform/session/login", params={"next": "/chat"}, follow_redirects=False)
    attempt = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
    callback = "/api/platform/session/callback"
    params = {"state": attempt, "code": "test", "next": "/ignored"}

    if failure == "expired":
        state["now"] += state["flow"].policy.attempt_ttl_seconds + 1
    elif failure == "used":
        completed = client.get(callback, params=params, follow_redirects=False)
        assert completed.headers["location"] == "/chat"
    elif failure == "other_browser":
        client = TestClient(client.app, base_url="https://kdcube.example")
    else:
        state["flow"] = _flow_with_an_unreachable_attempt_store(upstream, state["flow"].policy)

    refused = client.get(callback, params=params, follow_redirects=False)
    assert refused.status_code == 302
    location = urlsplit(refused.headers["location"])
    assert location.path == "/app/sign-in"
    assert parse_qs(location.query) == {"lang": ["en"], "refused": [reason]}
    assert refused.headers["cache-control"] == "no-store"
    cookies = _cookies(refused)
    assert "__Host-kdcube-login" not in cookies
    assert "__Secure-LATC" not in cookies


def test_late_callback_preserves_the_newer_sign_in(harness):
    client, _, state = harness
    state["sign_in_url"] = "/app/sign-in"

    def start(next_path):
        response = client.get("/api/platform/session/login", params={"next": next_path}, follow_redirects=False)
        return parse_qs(urlsplit(response.headers["location"]).query)["state"][0]

    def complete(attempt):
        return client.get(
            "/api/platform/session/callback", params={"state": attempt, "code": "test"}, follow_redirects=False,
        )

    older, newer = start("/old"), start("/new")
    refused = complete(older)
    assert refused.headers["location"] == "/app/sign-in?refused=binding_mismatch"
    assert "__Host-kdcube-login" not in _cookies(refused)

    completed = complete(newer)
    assert completed.status_code == 302 and completed.headers["location"] == "/new"
    assert "__Secure-LATC" in _cookies(completed)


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
    if route == "callback":
        assert "__Host-kdcube-login" not in _cookies(response)
    assert "Traceback" not in response.text


def test_a_kept_request_reaches_the_configured_page_as_its_own_reason(monkeypatch):
    client = _refusal_client(monkeypatch, refusal=_Asked, provider_logout=False)
    response = _callback(client)
    assert response.status_code == 302
    assert parse_qs(urlsplit(response.headers["location"]).query)["refused"] == ["asked"]
    assert "__Secure-LATC" not in _cookies(response)


def test_a_kept_request_is_told_on_the_platforms_own_page(monkeypatch):
    client = _refusal_client(monkeypatch, custom_page=False, refusal=_Asked, provider_logout=False)
    response = _callback(client)
    assert response.status_code == 403 and "We have your request" in response.text
    assert "Ask the person who runs this place" not in response.text


def test_the_identity_provider_cannot_claim_a_kept_request(monkeypatch):
    client = _refusal_client(monkeypatch, provider_logout=False)
    response = _callback(client, error_description="PreSignUp failed with error signup:asked.")
    assert parse_qs(urlsplit(response.headers["location"]).query)["refused"] == ["failed"]
