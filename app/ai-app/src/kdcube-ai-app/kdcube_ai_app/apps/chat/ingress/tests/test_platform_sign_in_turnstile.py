# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Cloudflare Turnstile on the platform's password sign-in: the site key
reaches the page, the password and reset steps need a token checked with
Siteverify before Cognito is asked, a refused step keeps the attempt, and an
unreachable Siteverify or a missing secret refuses the step (fail closed).
Without a site key nothing changes."""

from __future__ import annotations

import asyncio
import re

import pytest

from kdcube_ai_app.apps.chat.ingress.tests.test_platform_sign_in_page import (
    ORIGIN,
    TOKENS,
    _harness,
    _open_page,
    _post,
)
from kdcube_ai_app.auth.bundle.turnstile import (
    DEFAULT_SECRET_REF,
    TurnstileConfig,
    TurnstileRefused,
    TurnstileVerifier,
    turnstile_config,
)

SITE_KEY = "0x-test-site-key"
SECRET = "test-secret-value"


class FakeSiteverify:
    """Stands in for Cloudflare: records each form and answers from a script."""

    def __init__(self, *answers) -> None:
        self.answers = list(answers)
        self.forms: list[dict] = []

    async def __call__(self, url, form, timeout_seconds):
        self.forms.append({"url": url, "timeout": timeout_seconds, **form})
        answer = self.answers.pop(0) if self.answers else (200, {"success": True, "hostname": "app.example.test", "action": "sign-in"})
        if isinstance(answer, BaseException):
            raise answer
        return answer


def _verifier(siteverify, *, secret=SECRET, hostnames=("app.example.test",), action="sign-in"):
    async def resolve(ref):
        assert ref == DEFAULT_SECRET_REF
        return secret

    config = TurnstileConfig(site_key=SITE_KEY, allowed_hostnames=tuple(hostnames), action=action)
    return TurnstileVerifier(config, resolve_secret=resolve, post=siteverify)


def _ok(hostname="app.example.test", action="sign-in"):
    return (200, {"success": True, "hostname": hostname, "action": action})


def _sign_in(client, state, **extra):
    return _post(client, "/api/platform/session/password", {"state": state, "email": "person@example.test", "password": "pw", **extra})


# ---- configuration ----------------------------------------------------------------------------


class _Settings:
    def __init__(self, value):
        self.value = value

    def plain(self, key, default=None):
        assert key == "auth.turnstile"
        return self.value if self.value is not None else default


@pytest.mark.parametrize("value", [None, {}, {"site_key": ""}, {"site_key": "  "}, "not-a-mapping"])
def test_without_a_site_key_turnstile_is_off(value):
    assert turnstile_config(_Settings(value)) is None


def test_the_descriptor_keys_are_read_with_defaults():
    config = turnstile_config(_Settings({"site_key": SITE_KEY, "allowed_hostnames": ["App.Example.Test"], "action": "sign-in"}))
    assert config == TurnstileConfig(site_key=SITE_KEY, allowed_hostnames=("app.example.test",), action="sign-in")
    assert config.secret_ref == DEFAULT_SECRET_REF and config.timeout_seconds == 5.0
    assert config.public() == {"siteKey": SITE_KEY, "action": "sign-in"}
    bare = turnstile_config(_Settings({"site_key": SITE_KEY, "secret_ref": "custom.ref", "timeout_seconds": 999}))
    assert bare.public() == {"siteKey": SITE_KEY} and bare.secret_ref == "custom.ref" and bare.timeout_seconds == 30.0


# ---- the page and the attempt JSON ----------------------------------------------------------------


def test_the_attempt_json_and_the_status_carry_the_site_key_only_when_on():
    client, _ = _harness(turnstile=_verifier(FakeSiteverify()))
    attempt = client.get("/api/platform/session/sign-in", headers={"accept": "application/json"}).json()
    assert attempt["turnstile"] == {"siteKey": SITE_KEY, "action": "sign-in"}
    assert client.get("/api/platform/session/status").json()["turnstile"] == {"siteKey": SITE_KEY, "action": "sign-in"}

    off, _ = _harness()
    assert "turnstile" not in off.get("/api/platform/session/sign-in", headers={"accept": "application/json"}).json()
    assert "turnstile" not in off.get("/api/platform/session/status").json()


def test_the_platform_page_loads_the_widget_and_allows_only_cloudflare_when_on():
    client, _ = _harness(turnstile=_verifier(FakeSiteverify()))
    page, _state = _open_page(client)
    csp = page.headers["content-security-policy"]
    assert "script-src 'nonce-" in csp and "https://challenges.cloudflare.com" in re.search(r"script-src[^;]*", csp).group(0)
    assert "frame-src https://challenges.cloudflare.com" in csp
    assert "connect-src 'self' https://challenges.cloudflare.com" in csp
    assert "unsafe-inline" not in csp
    assert f'"siteKey": "{SITE_KEY}"' in page.text and "turnstile/v0/api.js?render=explicit" in page.text
    assert 'id="turnstile-sign-in"' in page.text and 'id="turnstile-reset"' in page.text

    off, _ = _harness()
    off_page, _state = _open_page(off)
    assert "challenges.cloudflare.com" not in off_page.headers["content-security-policy"]
    assert '"turnstile":' not in off_page.text and "api.js" not in off_page.text
    assert "frame-src" not in off_page.headers["content-security-policy"]


# ---- the password step -----------------------------------------------------------------------------


def test_a_valid_token_is_checked_with_siteverify_before_cognito_and_signs_in():
    siteverify = FakeSiteverify(_ok())
    client, cognito = _harness(turnstile=_verifier(siteverify), hops=0)
    _page, state = _open_page(client)
    cognito.script["InitiateAuth"] = [TOKENS]
    answer = _sign_in(client, state, turnstileToken="token-1")
    assert answer.json()["status"] == "signed_in"
    assert [form["response"] for form in siteverify.forms] == ["token-1"]
    assert siteverify.forms[0]["secret"] == SECRET and siteverify.forms[0]["remoteip"]
    assert [operation for operation, _ in cognito.calls] == ["InitiateAuth"]


@pytest.mark.parametrize(
    "token, answer, reason, status",
    [
        (None, None, "turnstile_missing", 400),
        ("", None, "turnstile_missing", 400),
        ("x" * 2049, None, "turnstile_missing", 400),
        ("bad", (200, {"success": False, "error-codes": ["invalid-input-response"]}), "turnstile_failed", 400),
        ("other-host", _ok(hostname="elsewhere.test"), "turnstile_failed", 400),
        ("other-action", _ok(action="reset"), "turnstile_failed", 400),
        ("timeout", asyncio.TimeoutError(), "turnstile_unavailable", 503),
        ("network", OSError("unreachable"), "turnstile_unavailable", 503),
        ("server-error", (502, None), "turnstile_unavailable", 503),
        ("no-verdict", (200, {"unexpected": True}), "turnstile_unavailable", 503),
        ("cloudflare-internal", (200, {"success": False, "error-codes": ["internal-error"]}), "turnstile_unavailable", 503),
    ],
)
def test_a_refused_check_never_reaches_cognito_and_keeps_the_attempt(token, answer, reason, status):
    siteverify = FakeSiteverify(*([answer] if answer is not None else []))
    client, cognito = _harness(turnstile=_verifier(siteverify))
    _page, state = _open_page(client)
    body = {} if token is None else {"turnstileToken": token}
    refused = _sign_in(client, state, **body)
    assert refused.status_code == status
    assert refused.json() == {"status": "error", "reason": reason, "state": state}
    assert cognito.calls == []
    if reason == "turnstile_missing":
        assert siteverify.forms == []

    # The same attempt signs in once a valid token arrives.
    siteverify.answers = [_ok()]
    cognito.script["InitiateAuth"] = [TOKENS]
    assert _sign_in(client, state, turnstileToken="fresh").json()["status"] == "signed_in"


def test_a_missing_secret_refuses_the_step_rather_than_skipping_the_check():
    siteverify = FakeSiteverify()
    client, cognito = _harness(turnstile=_verifier(siteverify, secret=None))
    _page, state = _open_page(client)
    refused = _sign_in(client, state, turnstileToken="token")
    assert refused.status_code == 503 and refused.json()["reason"] == "turnstile_unavailable"
    assert siteverify.forms == [] and cognito.calls == []


def test_the_origin_check_and_the_throttle_still_come_first():
    from kdcube_ai_app.auth.bundle.sign_in_throttle import ThrottleRule

    siteverify = FakeSiteverify()
    client, cognito = _harness(turnstile=_verifier(siteverify), rules={"address": ThrottleRule(limit=1, window_seconds=600)})
    _page, state = _open_page(client)
    foreign = _post(client, "/api/platform/session/password", {"state": state, "turnstileToken": "t"}, origin="https://evil.test")
    assert foreign.status_code == 403 and siteverify.forms == []
    assert _sign_in(client, state).json()["reason"] == "turnstile_missing"
    limited = _sign_in(client, state, turnstileToken="t")
    assert limited.status_code == 429 and limited.json()["reason"] == "try_later"
    assert siteverify.forms == [] and cognito.calls == []


def test_requests_without_a_valid_token_do_not_use_up_the_account_attempts():
    from kdcube_ai_app.auth.bundle.sign_in_throttle import ThrottleRule

    siteverify = FakeSiteverify((200, {"success": False, "error-codes": ["invalid-input-response"]}))
    client, cognito = _harness(turnstile=_verifier(siteverify), rules={"account": ThrottleRule(limit=1, window_seconds=900)})
    _page, state = _open_page(client)
    # A script without tokens, or with bad ones, against one person's account.
    for body in ({}, {}, {"turnstileToken": "forged"}):
        refused = _sign_in(client, state, **body)
        assert refused.json()["reason"] in {"turnstile_missing", "turnstile_failed"}
    # The person still has their attempt.
    siteverify.answers = [_ok()]
    cognito.script["InitiateAuth"] = [TOKENS]
    assert _sign_in(client, state, turnstileToken="real").json()["status"] == "signed_in"


def test_the_account_limit_still_applies_after_the_check():
    from kdcube_ai_app.auth.bundle.sign_in_throttle import ThrottleRule
    from connection_hub.server_side_login.cognito_password import CognitoError

    siteverify = FakeSiteverify(_ok(), _ok(), _ok())
    client, cognito = _harness(turnstile=_verifier(siteverify), rules={"account": ThrottleRule(limit=1, window_seconds=900)})
    _page, state = _open_page(client)
    cognito.script["InitiateAuth"] = [CognitoError("NotAuthorizedException", "Incorrect username or password.")]
    assert _sign_in(client, state, turnstileToken="a").json()["reason"] == "credentials_rejected"
    limited = _sign_in(client, state, turnstileToken="b")
    assert limited.status_code == 429 and limited.json()["reason"] == "try_later"
    assert len(cognito.calls) == 1


def test_reset_requests_without_a_token_do_not_use_up_the_reset_limit():
    from kdcube_ai_app.auth.bundle.sign_in_throttle import ThrottleRule

    siteverify = FakeSiteverify(_ok())
    client, cognito = _harness(turnstile=_verifier(siteverify), rules={"reset": ThrottleRule(limit=1, window_seconds=3600)})
    for _ in range(3):
        assert _post(client, "/api/platform/session/reset", {"email": "person@example.test"}).json()["reason"] == "turnstile_missing"
    cognito.script["ForgotPassword"] = [{"CodeDeliveryDetails": {"DeliveryMedium": "EMAIL"}}]
    assert _post(client, "/api/platform/session/reset", {"email": "person@example.test", "turnstileToken": "t"}).json() == {"status": "sent"}


def test_without_turnstile_the_password_step_needs_no_token():
    client, cognito = _harness()
    _page, state = _open_page(client)
    cognito.script["InitiateAuth"] = [TOKENS]
    assert _sign_in(client, state).json()["status"] == "signed_in"


# ---- the reset step --------------------------------------------------------------------------------


def test_the_reset_needs_a_token_before_cognito_is_asked():
    siteverify = FakeSiteverify(_ok())
    client, cognito = _harness(turnstile=_verifier(siteverify))
    missing = _post(client, "/api/platform/session/reset", {"email": "person@example.test"})
    assert missing.status_code == 400 and missing.json()["reason"] == "turnstile_missing" and cognito.calls == []
    cognito.script["ForgotPassword"] = [{"CodeDeliveryDetails": {"DeliveryMedium": "EMAIL"}}]
    sent = _post(client, "/api/platform/session/reset", {"email": "person@example.test", "turnstileToken": "t"})
    assert sent.json() == {"status": "sent"}
    assert [operation for operation, _ in cognito.calls] == ["ForgotPassword"]


def test_the_challenge_and_the_reset_confirmation_take_no_token():
    siteverify = FakeSiteverify(_ok())
    client, cognito = _harness(turnstile=_verifier(siteverify))
    _page, state = _open_page(client)
    cognito.script["InitiateAuth"] = [{"ChallengeName": "NEW_PASSWORD_REQUIRED", "Session": "s", "ChallengeParameters": {}}]
    cognito.script["RespondToAuthChallenge"] = [TOKENS]
    step = _sign_in(client, state, turnstileToken="t").json()
    assert step["status"] == "challenge"
    done = _post(client, "/api/platform/session/challenge", {"state": step["state"], "answers": {"new_password": "a new long password"}})
    assert done.json()["status"] == "signed_in"
    cognito.script["ConfirmForgotPassword"] = [{}]
    confirmed = _post(client, "/api/platform/session/reset/confirm", {"email": "person@example.test", "code": "123456", "new_password": "a new long password"})
    assert confirmed.json() == {"status": "reset"}
    assert len(siteverify.forms) == 1


# ---- the verifier on its own -------------------------------------------------------------------------


def test_the_verifier_sends_secret_token_and_address_and_never_raises_other_errors():
    siteverify = FakeSiteverify(_ok())
    asyncio.run(_verifier(siteverify).check("tok", remote_ip="203.0.113.7"))
    form = siteverify.forms[0]
    assert form["url"] == "https://challenges.cloudflare.com/turnstile/v0/siteverify"
    assert (form["secret"], form["response"], form["remoteip"], form["timeout"]) == (SECRET, "tok", "203.0.113.7", 5.0)

    async def broken_secret(_ref):
        raise RuntimeError("store down")

    verifier = TurnstileVerifier(TurnstileConfig(site_key=SITE_KEY), resolve_secret=broken_secret, post=FakeSiteverify())
    with pytest.raises(TurnstileRefused) as refused:
        asyncio.run(verifier.check("tok"))
    assert (refused.value.reason, refused.value.status_code) == ("turnstile_unavailable", 503)


def test_without_listed_hostnames_or_action_only_success_is_checked():
    siteverify = FakeSiteverify((200, {"success": True, "hostname": "example.com"}))
    asyncio.run(_verifier(siteverify, hostnames=(), action="").check("tok"))


# ---- the frontend config ------------------------------------------------------------------------------


def test_the_frontend_config_publishes_the_site_key_only_when_set():
    from kdcube_ai_app.infra.config.frontend_config import build_frontend_config

    on = build_frontend_config(tenant="t", project="p", assembly={"auth": {"turnstile": {"site_key": SITE_KEY}}})
    assert on["auth"]["turnstileSiteKey"] == SITE_KEY
    off = build_frontend_config(tenant="t", project="p", assembly={"auth": {"turnstile": {"site_key": ""}}},
                                existing_data={"auth": {"turnstileSiteKey": "stale"}})
    assert "turnstileSiteKey" not in off["auth"]
