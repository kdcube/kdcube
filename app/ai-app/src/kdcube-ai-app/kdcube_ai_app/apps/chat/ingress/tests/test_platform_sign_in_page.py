# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The platform's own sign-in page (issuer.login_page: own) over an in-memory
flow and a scripted Cognito: the login route sends the browser to the page,
the page carries a fresh attempt under a strict CSP, the password steps answer
JSON and set only the platform's cookie, every step checks the origin and the
attempt cookie, the throttle refuses before Cognito is asked, and the reset
answers the same for an unknown email."""

from __future__ import annotations

import asyncio
import re
from http.cookies import SimpleCookie
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from connection_hub.server_side_login.cognito_password import CognitoError, CognitoPasswordAuth, CognitoPasswordConfig
from connection_hub.server_side_login.cookies import StandardCookiePolicy
from connection_hub.server_side_login.flow import BrowserSessionFlow
from connection_hub.server_side_login.memory import MemoryLoginAttemptStore, MemorySessionBackend
from connection_hub.server_side_login.model import SessionPolicy
from connection_hub.server_side_login.oidc import OidcClientConfig, OidcCodeFlow, OidcEndpoints

from kdcube_ai_app.apps.chat.ingress.platform_session import client_address, create_platform_session_router
from kdcube_ai_app.auth.bundle.sign_in_throttle import (DEFAULT_RULES, MemoryCounters, RedisCounters, SignInThrottle,
                                                       ThrottleRule, configured_rules, limits_from)

ORIGIN = "https://app.example.test"
ISSUER = "https://cognito-idp.eu-west-1.amazonaws.com/eu-west-1_POOL"
TOKENS = {"AuthenticationResult": {"IdToken": "id-token", "AccessToken": "access-token"}}


class ScriptedCognito:
    def __init__(self) -> None:
        self.script: dict[str, list] = {}
        self.calls: list[tuple[str, dict]] = []

    async def call(self, operation, payload):
        self.calls.append((operation, dict(payload)))
        answers = self.script.get(operation) or []
        if not answers:
            raise AssertionError(f"unexpected Cognito call {operation}")
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


class Verifier:
    async def verify(self, id_token, *, audience, issuer=""):
        assert (audience, issuer) == ("client-id", ISSUER)
        return {"sub": "u-1", "token_use": "id", "email": "person@example.test", "email_verified": True}


def _cookies(response) -> dict:
    jar = {}
    for header in response.headers.get_list("set-cookie"):
        cookie = SimpleCookie()
        cookie.load(header)
        jar.update(cookie)
    return jar


def _harness(*, password=True, providers=("Google",), rules=None, hops=0, sign_in_url=None, turnstile=None):
    cognito = ScriptedCognito()
    upstream = OidcCodeFlow(
        OidcClientConfig.cognito(issuer=ISSUER, client_id="client-id", redirect_uri=f"{ORIGIN}/api/platform/session/callback",
                                 hosted_ui_domain="https://login.example.test", identity_providers=providers),
        verifier=Verifier(),
        discover=None,
    )
    upstream._endpoints = OidcEndpoints(authorization_endpoint="https://login.example.test/oauth2/authorize",
                                        token_endpoint="https://login.example.test/oauth2/token", issuer=ISSUER)
    auth = CognitoPasswordAuth(CognitoPasswordConfig(region="eu-west-1", user_pool_id="eu-west-1_POOL", client_id="client-id"),
                               verifier=Verifier(), idp=cognito) if password else None
    flow = BrowserSessionFlow(
        backend=MemorySessionBackend(secret="s"),
        attempts=MemoryLoginAttemptStore(),
        upstream=upstream,
        cookies=StandardCookiePolicy(session_name="__Secure-LATC", secure=True),
        policy=SessionPolicy(attempt_ttl_seconds=300),
        password=auth,
    )

    async def provide(_request):
        return flow

    throttle = SignInThrottle(MemoryCounters(), rules=rules or {})
    app = FastAPI()
    app.include_router(create_platform_session_router(flow_provider=provide, throttle=throttle, page_title=lambda _r: "Sign in to the workspace",
                                                  proxy_hops=lambda _r: hops,
                                                  sign_in_url=(lambda _r: sign_in_url) if sign_in_url else None,
                                                  turnstile=lambda _r: turnstile))
    client = TestClient(app, base_url=ORIGIN)
    return client, cognito


def _open_page(client, next_path="/sites/demo/"):
    page = client.get("/api/platform/session/sign-in", params={"next": next_path})
    assert page.status_code == 200
    state = re.search(r'"state": "([^"]+)"', page.text).group(1)
    return page, state


def _post(client, route, body, *, origin=ORIGIN, forwarded=None):
    headers = {"origin": origin} if origin else {}
    if forwarded:
        headers["x-forwarded-for"] = forwarded
    return client.post(route, json=body, headers=headers)


def test_the_login_route_sends_the_browser_to_the_own_page_keeping_next():
    client, _ = _harness()
    response = client.get("/api/platform/session/login", params={"next": "/sites/demo/?view=inbox"}, follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"] == "/api/platform/session/sign-in?next=%2Fsites%2Fdemo%2F%3Fview%3Dinbox"


def test_a_listed_provider_goes_straight_to_it_and_an_unlisted_one_is_refused():
    client, _ = _harness()
    response = client.get("/api/platform/session/login", params={"idp": "Google", "next": "/sites/demo/"}, follow_redirects=False)
    assert response.status_code == 302
    query = parse_qs(urlsplit(response.headers["location"]).query)
    assert query["identity_provider"] == ["Google"] and query["code_challenge_method"] == ["S256"]
    assert "__Host-kdcube-login" in _cookies(response)
    refused = client.get("/api/platform/session/login", params={"idp": "Facebook"}, follow_redirects=False)
    assert refused.status_code == 400 and "identity_provider_unknown" in refused.text


def test_the_page_carries_a_fresh_attempt_under_a_strict_policy():
    client, _ = _harness()
    page, state = _open_page(client)
    csp = page.headers["content-security-policy"]
    nonce = re.search(r"script-src 'nonce-([^']+)'", csp).group(1)
    assert "default-src 'none'" in csp and "connect-src 'self'" in csp and "frame-ancestors 'none'" in csp
    assert f'nonce="{nonce}"' in page.text and "unsafe-inline" not in csp
    assert page.headers["x-frame-options"] == "DENY" and page.headers["cache-control"] == "no-store"
    assert "__Host-kdcube-login" in _cookies(page) and state
    assert "Sign in to the workspace" in page.text and '"name": "Google"' in page.text


def test_a_hosted_lane_has_no_own_page():
    client, _ = _harness(password=False)
    response = client.get("/api/platform/session/sign-in", params={"next": "/x"}, follow_redirects=False)
    assert response.status_code == 302 and response.headers["location"].startswith("/api/platform/session/login")
    assert client.get("/api/platform/session/status").json()["loginPage"] == "hosted"
    assert _post(client, "/api/platform/session/password", {"state": "s"}).status_code == 404


def test_a_password_sign_in_sets_only_the_platform_cookie():
    client, cognito = _harness()
    cognito.script["InitiateAuth"] = [TOKENS]
    _page, state = _open_page(client)
    response = _post(client, "/api/platform/session/password", {"state": state, "email": "person@example.test", "password": "pw"})
    assert response.status_code == 200
    assert response.json() == {"status": "signed_in", "redirect": "/sites/demo/"}
    jar = _cookies(response)
    assert jar["__Secure-LATC"]["httponly"] and jar["__Secure-LATC"]["secure"]
    assert jar["__Host-kdcube-login"]["max-age"] in ("0", 0)
    assert "id-token" not in response.text and "access-token" not in response.text
    assert "id-token" not in str(response.headers)


@pytest.mark.parametrize("origin", ["https://evil.example.test", ""])
def test_a_post_from_another_origin_or_none_is_refused_before_cognito(origin):
    client, cognito = _harness()
    _page, state = _open_page(client)
    response = _post(client, "/api/platform/session/password", {"state": state, "email": "p@example.test", "password": "pw"}, origin=origin)
    assert response.status_code == 403 and response.json()["reason"] == "origin_refused"
    assert cognito.calls == []


def test_an_invited_person_sets_a_password_and_the_cognito_session_never_reaches_the_browser():
    client, cognito = _harness()
    cognito.script["InitiateAuth"] = [{"ChallengeName": "NEW_PASSWORD_REQUIRED", "Session": "cognito-session", "ChallengeParameters": {}}]
    cognito.script["RespondToAuthChallenge"] = [TOKENS]
    _page, state = _open_page(client)
    step = _post(client, "/api/platform/session/password", {"state": state, "email": "person@example.test", "password": "temp"})
    assert step.json()["status"] == "challenge" and step.json()["challenge"] == "NEW_PASSWORD_REQUIRED"
    assert "cognito-session" not in step.text
    done = _post(client, "/api/platform/session/challenge", {"state": step.json()["state"], "answers": {"new_password": "a new long password"}})
    assert done.json()["status"] == "signed_in"
    assert cognito.calls[-1][1]["Session"] == "cognito-session"


def test_a_wrong_password_reads_like_an_unknown_email_and_may_be_retried():
    client, cognito = _harness()
    cognito.script["InitiateAuth"] = [CognitoError("UserNotFoundException", "User does not exist."), TOKENS]
    _page, state = _open_page(client)
    wrong = _post(client, "/api/platform/session/password", {"state": state, "email": "nobody@example.test", "password": "pw"})
    assert wrong.status_code == 400
    assert wrong.json()["reason"] == "credentials_rejected" and "exist" not in wrong.text
    again = _post(client, "/api/platform/session/password", {"state": wrong.json()["state"], "email": "person@example.test", "password": "pw"})
    assert again.json()["status"] == "signed_in"


def test_the_throttle_refuses_before_cognito_and_keeps_the_state():
    client, cognito = _harness(rules={"account": ThrottleRule(limit=2, window_seconds=900)})
    cognito.script["InitiateAuth"] = [CognitoError("NotAuthorizedException", "Incorrect username or password.")] * 2
    _page, state = _open_page(client)
    for _ in range(2):
        state = _post(client, "/api/platform/session/password", {"state": state, "email": "person@example.test", "password": "x"}).json()["state"]
    refused = _post(client, "/api/platform/session/password", {"state": state, "email": "Person@Example.test", "password": "x"})
    assert refused.status_code == 429 and refused.json() == {"status": "error", "reason": "try_later", "state": state}
    assert len(cognito.calls) == 2


def test_many_people_behind_one_address_sign_in_with_a_password_and_a_code():
    client, cognito = _harness(rules={"address": ThrottleRule(limit=3, window_seconds=600)})
    challenge = {"ChallengeName": "SOFTWARE_TOKEN_MFA", "Session": "cognito-session", "ChallengeParameters": {}}
    for n in range(20):
        cognito.script.update(InitiateAuth=[challenge], RespondToAuthChallenge=[TOKENS])
        client.cookies.clear()
        _page, state = _open_page(client)
        step = _post(client, "/api/platform/session/password", {"state": state, "email": f"person-{n}@example.test", "password": "pw"})
        assert step.json()["status"] == "challenge", (n, step.json())
        done = _post(client, "/api/platform/session/challenge", {"state": step.json()["state"], "answers": {"code": "123456"}})
        assert done.json()["status"] == "signed_in", (n, done.json())


def test_accepted_sign_ins_give_back_no_refused_try_of_their_address_and_none_of_their_account():
    refusal = CognitoError("NotAuthorizedException", "Incorrect username or password.")
    client, cognito = _harness(rules={"address": ThrottleRule(limit=3, window_seconds=600),
                                      "account": ThrottleRule(limit=4, window_seconds=900)})

    def sign_in(email, answer):
        cognito.script["InitiateAuth"] = [answer]
        client.cookies.clear()
        _page, state = _open_page(client)
        return _post(client, "/api/platform/session/password", {"state": state, "email": email, "password": "x"})

    # Guessing at others, with a good sign-in of one's own after each guess: the third guess is still the last.
    for n in range(2):
        assert sign_in(f"other-{n}@example.test", refusal).json()["reason"] != "try_later"
        assert sign_in("own@example.test", TOKENS).json()["status"] == "signed_in"
    assert sign_in("other-3@example.test", refusal).json()["reason"] != "try_later"
    assert sign_in("own@example.test", TOKENS).status_code == 429

    client, cognito = _harness(rules={"account": ThrottleRule(limit=2, window_seconds=900)})
    assert [sign_in("own@example.test", TOKENS).status_code for _ in range(3)] == [200, 200, 429]


@pytest.mark.asyncio
async def test_a_class_that_signs_in_at_the_same_moment_gets_in_and_guessing_stays_stopped():
    """100 people behind one address press the button together. Those refused count nothing, so they get in when they
    try again; a wrong password counts as before, however often a refused one is repeated."""
    client, cognito = _harness(rules={"address": ThrottleRule(limit=30, window_seconds=600)})
    asked, answered = [], asyncio.Event()

    async def cognito_answers(_operation, payload):
        asked.append(payload["AuthParameters"]["USERNAME"])
        await answered.wait()
        if payload["AuthParameters"]["PASSWORD"] != "right":
            raise CognitoError("NotAuthorizedException", "Incorrect username or password.")
        return TOKENS

    cognito.call = cognito_answers

    async def press(name, password="right"):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app, client=("203.0.113.7", 1)),
                                     base_url=ORIGIN) as browser:
            page = await browser.get("/api/platform/session/sign-in", params={"next": "/"})
            state = re.search(r'"state": "([^"]+)"', page.text).group(1)
            answer = await browser.post("/api/platform/session/password", headers={"origin": ORIGIN},
                                        json={"state": state, "email": f"{name}@example.test", "password": password})
            return answer.json().get("reason") or answer.json()["status"]

    async def all_press(names, password="right"):
        answered.clear()
        pressed = [asyncio.create_task(press(name, password)) for name in names]
        while sum(task.done() for task in pressed) + len(asked) < len(names):
            await asyncio.sleep(0)   # everybody was refused, or waits for Cognito
        answered.set()
        asked.clear()
        return dict(zip(names, await asyncio.gather(*pressed)))

    left, rounds = [f"pupil-{n}" for n in range(100)], []
    while left and len(rounds) < 10:
        said = await all_press(left)
        assert set(said.values()) <= {"signed_in", "try_later"}
        left = [name for name in left if said[name] == "try_later"]
        rounds.append(len(said) - len(left))
    assert (left, rounds) == ([], [30, 30, 30, 10])

    said = await all_press([f"guess-{n}" for n in range(100)], "wrong")
    assert sorted(said.values()) == ["credentials_rejected"] * 30 + ["try_later"] * 70
    assert set((await all_press([f"guess-{n}" for n in range(100, 200)], "wrong")).values()) == {"try_later"}
    assert await press("pupil-1") == "try_later"   # 30 wrong ones close the address, as before


@pytest.mark.asyncio
async def test_a_refused_try_is_taken_off_the_counter_that_counted_it():
    class NoRedis:
        async def hit(self, _key, _seconds):
            raise ConnectionError

        def window(self, _seconds):
            return 0

        async def give_back(self, *_args):
            raise AssertionError("it counted nothing")

    memory = MemoryCounters(clock=lambda: 1000.0)
    throttle = SignInThrottle(NoRedis(), rules={"address": ThrottleRule(limit=2, window_seconds=600)}, fallback=memory)
    assert [await throttle.allow_address("203.0.113.7") for _ in range(5)] == [True, True, False, False, False]
    assert memory._windows == {"address:203.0.113.7": (1, 2), "closed:address:203.0.113.7": (1, 3)}


WRONG = CognitoError("NotAuthorizedException", "Incorrect username or password.")


def _sign_in(client, cognito, email, answer=TOKENS, address="203.0.113.7"):
    cognito.script["InitiateAuth"] = [answer]
    client.cookies.clear()
    _page, state = _open_page(client)
    said = client.post("/api/platform/session/password", headers={"origin": ORIGIN, "x-forwarded-for": address},
                       json={"state": state, "email": email, "password": "pw"}).json()
    return said.get("reason") or said["status"]


def test_a_class_whose_members_mistype_once_or_twice_is_not_locked_out():
    """200 people behind one address, every third with one or two wrong tries first, with the limits people have."""
    client, cognito = _harness()
    wrong = 0
    for n in range(200):
        for _ in range(0 if n % 3 else 1 + n % 2):
            assert _sign_in(client, cognito, f"pupil-{n}@example.test", WRONG) == "credentials_rejected"
            wrong += 1
        assert _sign_in(client, cognito, f"pupil-{n}@example.test") == "signed_in"
    assert wrong == 100


def test_one_name_from_one_address_is_stopped_and_keeps_its_attempts_elsewhere():
    client, cognito = _harness(rules={"name": ThrottleRule(limit=3, window_seconds=600),
                                      "account": ThrottleRule(limit=5, window_seconds=900)})
    assert [_sign_in(client, cognito, "ann@example.test", WRONG) for _ in range(9)] == (
        ["credentials_rejected"] * 3 + ["try_later"] * 6)
    # Others behind the address go on, and so does the person from another address:
    # the six refused tries did not use up the account's five.
    assert _sign_in(client, cognito, "ben@example.test") == "signed_in"
    assert _sign_in(client, cognito, "ann@example.test", address="198.51.100.4") == "signed_in"


def test_an_accepted_sign_in_gives_its_name_its_try_back():
    client, cognito = _harness(rules={"name": ThrottleRule(limit=1, window_seconds=600)})
    assert [_sign_in(client, cognito, "ann@example.test") for _ in range(3)] == ["signed_in"] * 3


def test_a_code_is_stopped_after_a_few_tries_of_one_sign_in_whatever_the_address_allows():
    client, cognito = _harness()
    challenge = {"ChallengeName": "SOFTWARE_TOKEN_MFA", "Session": "cognito-session", "ChallengeParameters": {}}
    wrong_code = CognitoError("CodeMismatchException", "Invalid code received for user")

    def start(name):
        client.cookies.clear()
        cognito.script["InitiateAuth"] = [challenge]
        _page, state = _open_page(client)
        return _post(client, "/api/platform/session/password",
                     {"state": state, "email": f"{name}@example.test", "password": "pw"}).json()["state"]

    def answer(state, said):
        cognito.script["RespondToAuthChallenge"] = [said]
        return _post(client, "/api/platform/session/challenge", {"state": state, "answers": {"code": "123456"}})

    state = start("ann")
    for _ in range(5):
        wrong = answer(state, wrong_code)
        assert wrong.status_code == 400 and wrong.json()["state"], wrong.json()
        state = wrong.json()["state"]
    asked = len(cognito.calls)
    sixth = answer(state, TOKENS)
    assert (sixth.status_code, sixth.json()["reason"]) == (429, "try_later") and len(cognito.calls) == asked
    # Somebody else behind the same address goes on, and a new sign-in with the right code works.
    assert answer(start("ben"), TOKENS).json()["status"] == "signed_in"
    assert answer(start("ann"), TOKENS).json()["status"] == "signed_in"


def test_resets_keep_a_low_limit_for_each_address():
    client, cognito = _harness(rules={"reset_address": ThrottleRule(limit=3, window_seconds=600)})
    said = []
    for n in range(5):
        cognito.script["ForgotPassword"] = [{}]
        said.append(_post(client, "/api/platform/session/reset", {"email": f"person-{n}@example.test"}).status_code)
    assert said == [200] * 3 + [429] * 2
    assert DEFAULT_RULES["reset_address"] == ThrottleRule(30, 600)
    # A sign-in from the same address isn't touched by it.
    assert _sign_in(client, cognito, "ann@example.test", address="testclient") == "signed_in"


def test_a_closed_address_writes_one_line_without_address_or_name(caplog):
    client, cognito = _harness(rules={"address": ThrottleRule(limit=2, window_seconds=600)})
    with caplog.at_level("WARNING"):
        said = [_sign_in(client, cognito, f"ann-{n}@example.test", WRONG) for n in range(6)]
    assert said == ["credentials_rejected"] * 2 + ["try_later"] * 4
    lines = [record.getMessage() for record in caplog.records if "reached its limit" in record.getMessage()]
    assert lines == ["sign-in throttle: an address reached its limit and waits for the next window "
                     "limit=2 window_seconds=600"]
    assert "203.0.113.7" not in caplog.text and "ann-" not in caplog.text


def test_the_limits_come_from_the_setting_and_a_wrong_number_never_opens_one(caplog):
    assert limits_from(None) == limits_from({}) == DEFAULT_RULES
    assert limits_from({"address": {"limit": 50}, "name": {"limit": 4, "window_seconds": 60}}) == {
        **DEFAULT_RULES, "address": ThrottleRule(50, 600), "name": ThrottleRule(4, 60)}
    for wrong in ({"address": {"limit": 0}}, {"address": {"limit": "many"}}, {"address": {"limit": True}},
                  {"address": 5}, {"adress": {"limit": 5}}, "off"):
        caplog.clear()
        assert limits_from(wrong) == DEFAULT_RULES
        assert "auth.sign_in_limits" in caplog.text

    class Settings:
        value = {"account": {"limit": 7}}

        def plain(self, key):
            assert key == "auth.sign_in_limits"
            if self.value is None:
                raise RuntimeError("unreadable")
            return self.value

    settings = Settings()
    assert configured_rules(settings)["account"] == ThrottleRule(7, 900)
    settings.value = None
    assert configured_rules(settings) == DEFAULT_RULES


@pytest.mark.asyncio
async def test_a_count_is_given_back_in_its_own_window_only():
    class Redis:
        def __init__(self):
            self.values = {}

        async def incr(self, name):
            self.values[name] = self.values.get(name, 0) + 1
            return self.values[name]

        async def decr(self, name):
            self.values[name] = self.values.get(name, 0) - 1
            return self.values[name]

        async def expire(self, _name, _seconds):
            return True

        async def delete(self, name):
            self.values.pop(name, None)

    for make in (lambda clock: MemoryCounters(clock), lambda clock: RedisCounters(Redis(), clock)):
        now = [1_000.0]
        throttle = SignInThrottle(make(lambda: now[0]), rules={"address": ThrottleRule(limit=1, window_seconds=600)})
        accepted = await throttle.address_attempt("203.0.113.7")
        await accepted.give_back()
        assert accepted.allowed and (await throttle.address_attempt("203.0.113.7")).allowed
        assert not (await throttle.address_attempt("203.0.113.7")).allowed
        late = await throttle.address_attempt("198.51.100.1")
        now[0] += 600
        assert (await throttle.address_attempt("198.51.100.1")).allowed
        await late.give_back()
        assert not (await throttle.address_attempt("198.51.100.1")).allowed

    redis = Redis()
    gone = await SignInThrottle(RedisCounters(redis, lambda: 1_000.0)).address_attempt("203.0.113.7")
    redis.values.clear()  # its window's counter ran out
    await gone.give_back()
    assert redis.values == {}


def test_another_browser_cannot_continue_the_sign_in():
    client, cognito = _harness()
    _page, state = _open_page(client)
    client.cookies.clear()
    response = _post(client, "/api/platform/session/password", {"state": state, "email": "person@example.test", "password": "pw"})
    assert response.json()["reason"] == "binding_mismatch" and response.json()["state"] == ""
    assert cognito.calls == []


def test_the_reset_answers_the_same_for_an_unknown_email_and_confirms_with_the_code():
    client, cognito = _harness()
    cognito.script["ForgotPassword"] = [CognitoError("UserNotFoundException", ""), {"CodeDeliveryDetails": {"DeliveryMedium": "EMAIL"}},
                                        CognitoError("LimitExceededException", ""), CognitoError("CodeDeliveryFailureException", "")]
    cognito.script["ConfirmForgotPassword"] = [CognitoError("CodeMismatchException", ""), {}]
    unknown = _post(client, "/api/platform/session/reset", {"email": "nobody@example.test"})
    known = _post(client, "/api/platform/session/reset", {"email": "person@example.test"})
    limited = _post(client, "/api/platform/session/reset", {"email": "person@example.test"})
    undelivered = _post(client, "/api/platform/session/reset", {"email": "person@example.test"})
    assert unknown.json() == known.json() == limited.json() == undelivered.json() == {"status": "sent"}
    assert {r.status_code for r in (unknown, known, limited, undelivered)} == {200}
    wrong = _post(client, "/api/platform/session/reset/confirm", {"email": "person@example.test", "code": "1", "new_password": "a new long password"})
    assert wrong.json()["reason"] == "code_rejected"
    done = _post(client, "/api/platform/session/reset/confirm", {"email": "person@example.test", "code": "123456", "new_password": "a new long password"})
    assert done.json() == {"status": "reset"}


def test_the_status_names_the_page_and_the_providers():
    client, _ = _harness()
    status = client.get("/api/platform/session/status").json()
    assert status["loginPage"] == "own" and status["signInUrl"] == "/api/platform/session/sign-in"
    assert status["identityProviders"] == ["Google"]


@pytest.mark.parametrize("hops, chain", [
    # nginx straight on the internet: it appends the peer it saw.
    (0, lambda n: f"198.51.100.{n}, 203.0.113.7"),
    # a load balancer in front: it appends the browser, nginx appends the balancer.
    (1, lambda n: f"198.51.100.{n}, 203.0.113.7, 10.0.0.2"),
])
def test_a_forged_forwarded_address_does_not_escape_the_address_limit(hops, chain):
    client, cognito = _harness(rules={"address": ThrottleRule(limit=2, window_seconds=600)}, hops=hops)
    _page, state = _open_page(client)
    answers = [
        _post(client, "/api/platform/session/challenge", {"state": state, "answers": {"code": "1"}}, forwarded=chain(n))
        for n in range(3)
    ]
    # The forged left-hand entry changes on every request; the counted address does not.
    assert [a.status_code for a in answers][-1] == 429
    assert answers[-1].json()["reason"] == "try_later"


def test_the_counted_address_is_the_one_the_trusted_chain_wrote():
    from starlette.requests import Request

    def request(forwarded=None):
        headers = [(b"x-forwarded-for", forwarded.encode())] if forwarded else []
        return Request({"type": "http", "headers": headers, "client": ("192.0.2.1", 1234)})

    assert client_address(request("evil, 203.0.113.7")) == "203.0.113.7"
    assert client_address(request("evil, 203.0.113.7, 10.0.0.2"), 1) == "203.0.113.7"
    assert client_address(request("203.0.113.7"), 3) == "203.0.113.7"
    assert client_address(request()) == "192.0.2.1"
