# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Sign-out must make the browser drop the platform's session cookies.

A browser ignores a Set-Cookie for a ``__Secure-`` or ``__Host-`` name that
lacks ``Secure``, so an expiry written without it leaves the session cookie in
place and the browser stays signed in after sign-out.
"""

from __future__ import annotations

from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.responses import Response

from kdcube_ai_app.auth.cookie_expiry import expire_cookies, request_is_secure, requires_secure


def _set_cookies(response) -> list[str]:
    return [value.decode("latin-1") for key, value in response.raw_headers if key == b"set-cookie"]


def _attributes(header: str) -> set[str]:
    return {part.strip().split("=", 1)[0].lower() for part in header.split(";")[1:]}


def test_secure_prefixed_names_are_always_expired_with_secure():
    response = Response()
    expire_cookies(response, ["__Secure-LATC", "__Host-kdcube-return", "plain"], secure=False)
    by_name = {header.split("=", 1)[0]: header for header in _set_cookies(response)}
    assert set(by_name) == {"__Secure-LATC", "__Host-kdcube-return", "plain"}
    for name in ("__Secure-LATC", "__Host-kdcube-return"):
        assert "secure" in _attributes(by_name[name]), by_name[name]
        assert "max-age=0" in by_name[name].lower().replace(" ", "")
    assert "secure" not in _attributes(by_name["plain"])
    assert requires_secure("__Secure-x") and requires_secure("__Host-x") and not requires_secure("x")


def test_a_configured_domain_expires_both_the_host_only_and_the_domain_cookie():
    response = Response()
    expire_cookies(response, ["__Secure-LATC", "__Host-kdcube-login"], domain="app.example.test", same_site="strict")
    headers = _set_cookies(response)
    latc = [header for header in headers if header.startswith("__Secure-LATC=")]
    assert len(latc) == 2
    assert sum("domain=app.example.test" in header.lower() for header in latc) == 1
    host = [header for header in headers if header.startswith("__Host-kdcube-login=")]
    assert len(host) == 1 and "domain" not in _attributes(host[0]), "a __Host- cookie never carries a Domain"
    assert all("samesite=strict" in header.lower() for header in headers)


def test_request_is_secure_reads_the_forwarded_protocol_first():
    def request(proto, scheme):
        return SimpleNamespace(headers={"x-forwarded-proto": proto} if proto else {}, url=SimpleNamespace(scheme=scheme))

    assert request_is_secure(request("https", "http"))
    assert request_is_secure(request("", "https"))
    assert not request_is_secure(request("http", "https"))
    assert not request_is_secure(request("", "http"))


def test_oauth_logout_expires_the_session_cookies_with_secure(monkeypatch):
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.http import routes

    monkeypatch.setattr(routes, "oauth_delegated_config", lambda request: SimpleNamespace(auth_cookie_name="__Secure-LATC"))
    monkeypatch.setattr(routes, "get_settings", lambda: SimpleNamespace(AUTH=SimpleNamespace(
        AUTH_TOKEN_COOKIE_NAME="__Secure-LATC",
        ID_TOKEN_COOKIE_NAME="__Secure-LITC",
        MASQUERADED_TOKEN_COOKIE_NAME="",
    )))
    monkeypatch.setattr(routes, "sign_in_bounce_path", lambda: "/signin")
    app = FastAPI()
    app.include_router(routes.router)
    client = TestClient(app, base_url="https://app.example.test")
    reply = client.post("/oauth/logout", data={"next": "/chat"}, follow_redirects=False)
    assert reply.status_code == 302
    headers = reply.headers.get_list("set-cookie")
    names = {header.split("=", 1)[0] for header in headers}
    assert names == {"__Secure-LATC", "__Secure-LITC"}
    for header in headers:
        assert "secure" in _attributes(header), f"browsers ignore this expiry without Secure: {header}"
        assert "max-age=0" in header.lower().replace(" ", "")


def test_platform_logout_expires_the_session_cookies_with_secure():
    from kdcube_ai_app.apps.chat.ingress import web_app
    from kdcube_ai_app.apps.chat.sdk.config import get_settings

    auth_cfg = get_settings().AUTH
    client = TestClient(web_app.app, base_url="https://app.example.test")
    reply = client.post("/api/platform/logout", headers={"Accept": "application/json"})
    assert reply.status_code == 200
    headers = reply.headers.get_list("set-cookie")
    expected = {auth_cfg.AUTH_TOKEN_COOKIE_NAME, auth_cfg.ID_TOKEN_COOKIE_NAME}
    by_name = {header.split("=", 1)[0]: header for header in headers}
    assert expected <= set(by_name), headers
    for name in expected:
        header = by_name[name]
        if requires_secure(name):
            assert "secure" in _attributes(header), f"browsers ignore this expiry without Secure: {header}"
        assert "max-age=0" in header.lower().replace(" ", "")
