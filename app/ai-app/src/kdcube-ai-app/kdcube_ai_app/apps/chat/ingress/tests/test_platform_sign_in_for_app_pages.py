# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A sign-in page an app hosts, over the platform's password steps: the
sign-in route answers the attempt as JSON when asked (the attempt cookie set,
no page and no look), and issuer.sign_in.page_url names where the login route
sends the browser, with no key keeping the platform's own page."""

from __future__ import annotations

from kdcube_ai_app.apps.chat.ingress.tests.test_platform_sign_in_page import (
    ORIGIN,
    TOKENS,
    _cookies,
    _harness,
    _post,
)

JSON = {"accept": "application/json"}


def test_the_sign_in_route_answers_the_attempt_as_json_and_sets_the_attempt_cookie():
    client, _ = _harness()
    response = client.get("/api/platform/session/sign-in", params={"next": "/sites/demo/"}, headers=JSON)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["status"] == "attempt" and body["state"]
    assert body["next"] == "/sites/demo/"
    assert body["identityProviders"] == ["Google"]
    assert body["routes"] == {
        "login": "/api/platform/session/login",
        "password": "/api/platform/session/password",
        "challenge": "/api/platform/session/challenge",
        "reset": "/api/platform/session/reset",
        "resetConfirm": "/api/platform/session/reset/confirm",
    }
    jar = _cookies(response)
    assert jar["__Host-kdcube-login"]["httponly"]
    # The binding stays in the HttpOnly cookie, never in the answer; no page, no look.
    assert jar["__Host-kdcube-login"].value not in response.text
    assert "<" not in response.text and "colors" not in response.text


def test_a_json_attempt_continues_through_the_password_step():
    client, cognito = _harness()
    cognito.script["InitiateAuth"] = [TOKENS]
    state = client.get("/api/platform/session/sign-in", params={"next": "/sites/demo/"}, headers=JSON).json()["state"]
    response = _post(client, "/api/platform/session/password", {"state": state, "email": "person@example.test", "password": "pw"})
    assert response.json() == {"status": "signed_in", "redirect": "/sites/demo/"}
    assert "__Secure-LATC" in _cookies(response)


def test_a_json_attempt_is_bound_to_the_browser_that_asked():
    client, cognito = _harness()
    state = client.get("/api/platform/session/sign-in", headers=JSON).json()["state"]
    client.cookies.clear()
    response = _post(client, "/api/platform/session/password", {"state": state, "email": "person@example.test", "password": "pw"})
    assert response.json()["reason"] == "binding_mismatch"
    assert cognito.calls == []


def test_a_browser_asking_for_html_still_gets_the_page():
    client, _ = _harness()
    page = client.get("/api/platform/session/sign-in", headers={"accept": "text/html,application/json;q=0.9"})
    assert page.headers["content-type"].startswith("text/html")


def test_without_password_sign_in_the_json_answer_names_the_login_route():
    client, _ = _harness(password=False)
    response = client.get("/api/platform/session/sign-in", params={"next": "/x"}, headers=JSON, follow_redirects=False)
    assert response.status_code == 200
    assert response.json() == {"status": "redirect", "location": "/api/platform/session/login?next=%2Fx"}
    assert "__Host-kdcube-login" not in _cookies(response)


def test_the_login_route_sends_the_browser_to_the_configured_page_keeping_next():
    client, _ = _harness(sign_in_url="/api/integrations/bundles/t/p/problem-board@1-0/public/sign_in")
    response = client.get("/api/platform/session/login", params={"next": "/sites/demo/?view=inbox"}, follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"] == (
        "/api/integrations/bundles/t/p/problem-board@1-0/public/sign_in?next=%2Fsites%2Fdemo%2F%3Fview%3Dinbox"
    )
    status = client.get("/api/platform/session/status").json()
    assert status["signInUrl"] == "/api/integrations/bundles/t/p/problem-board@1-0/public/sign_in"
    assert status["signInAttemptUrl"] == "/api/platform/session/sign-in"


def test_a_configured_page_with_a_query_keeps_it_and_adds_next():
    client, _ = _harness(sign_in_url="/app/sign-in?lang=en")
    response = client.get("/api/platform/session/login", params={"next": "/x"}, follow_redirects=False)
    assert response.headers["location"] == "/app/sign-in?lang=en&next=%2Fx"


def test_a_listed_provider_still_goes_straight_to_it_with_a_configured_page():
    client, _ = _harness(sign_in_url="/app/sign-in")
    response = client.get("/api/platform/session/login", params={"idp": "Google"}, follow_redirects=False)
    assert response.headers["location"].startswith("https://login.example.test/oauth2/authorize")


def test_without_the_key_the_login_route_keeps_the_platform_page():
    client, _ = _harness()
    response = client.get("/api/platform/session/login", follow_redirects=False)
    assert response.headers["location"] == "/api/platform/session/sign-in"
    assert client.get("/api/platform/session/status").json()["signInUrl"] == "/api/platform/session/sign-in"


def test_the_password_step_from_an_app_page_on_this_origin_is_accepted():
    client, cognito = _harness(sign_in_url="/app/sign-in")
    cognito.script["InitiateAuth"] = [TOKENS]
    state = client.get("/api/platform/session/sign-in", headers=JSON).json()["state"]
    assert _post(client, "/api/platform/session/password", {"state": state, "email": "person@example.test", "password": "pw"},
                 origin=ORIGIN).json()["status"] == "signed_in"
