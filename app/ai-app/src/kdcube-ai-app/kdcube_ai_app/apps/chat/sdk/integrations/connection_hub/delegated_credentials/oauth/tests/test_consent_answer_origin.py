# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""An answer that rests on the session cookie comes from a page of this address."""
from __future__ import annotations

import pytest

from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.tests.test_authorize import client  # noqa: F401

PATH = "/oauth/authorize/consent/decision"
OWN = "https://connector.example.test"
BODY = '{"draft_id": "unknown", "decision": "approve"}'
JSON = {"content-type": "application/json"}


@pytest.fixture
def answer(client):  # noqa: F811
    client.app.state.oauth_delegated_config = {**client.app.state.oauth_delegated_config, "issuer": OWN}
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.config import oauth_delegated_config

    class _Request:
        app = client.app
    name = oauth_delegated_config(_Request()).auth_cookie_name

    def post(headers, *, cookie=True):
        client.cookies.clear()
        sent = {**headers, **({"cookie": f"{name}=admin-tok"} if cookie else {})}
        got = client.post(PATH, content=BODY, headers=sent)
        return got.status_code, got.json()["error"]
    return post


# The number is unknown, so an answer that is let in is told that it has run out.
TAKEN = (410, "oauth_consent_draft_unavailable")
FOREIGN = (403, "oauth_consent_own_page_required")


@pytest.mark.parametrize("headers", [
    {"sec-fetch-site": "same-origin"},
    {"sec-fetch-site": "same-origin", "origin": "https://second-name.example.test"},
    {"origin": OWN},
    {"origin": "https://CONNECTOR.example.test:443"},
])
def test_a_page_of_this_address_may_answer(answer, headers):
    assert answer({**JSON, **headers}) == TAKEN


@pytest.mark.parametrize("headers", [
    {},
    {"origin": "null"},
    {"origin": ""},
    {"origin": "https://other.example.test"},
    {"origin": "http://connector.example.test"},
    {"origin": "https://connector.example.test:444"},
    {"origin": "https://connector.example.test:bad"},
    {"origin": "https://other.example.test", "host": "other.example.test", "x-forwarded-host": "other.example.test"},
    {"sec-fetch-site": "same-site"},
    {"sec-fetch-site": "cross-site"},
    {"sec-fetch-site": "none"},
    {"sec-fetch-site": "same-site", "origin": OWN},
    {"sec-fetch-site": "cross-site", "origin": "null"},
    {"authorization": "Basic YTpi", "sec-fetch-site": "cross-site"},
])
def test_another_page_may_not(answer, headers):
    assert answer({**JSON, **headers}) == FOREIGN


def test_without_a_configured_address_only_the_browser_s_own_word_counts(answer, client):  # noqa: F811
    client.app.state.oauth_delegated_config = {**client.app.state.oauth_delegated_config, "issuer": ""}
    assert answer({**JSON, "origin": "http://testserver", "host": "testserver"}) == FOREIGN
    assert answer({**JSON, "sec-fetch-site": "same-origin"}) == TAKEN


@pytest.mark.parametrize("origin,expected", [
    ("https://mounted.example.test", TAKEN), (OWN, FOREIGN), ("https://other.example.test", FOREIGN)])
def test_the_address_a_mount_names_is_the_one_compared(answer, client, origin, expected):  # noqa: F811
    @client.app.middleware("http")
    async def mounted(request, call_next):
        request.state.oauth_delegated_issuer = "https://mounted.example.test/prefix"
        return await call_next(request)
    assert answer({**JSON, "origin": origin}) == expected


def test_a_caller_with_its_own_bearer_has_no_page(answer):
    assert answer({**JSON, "authorization": "Bearer admin-tok"}, cookie=False) == TAKEN


@pytest.mark.parametrize("content_type", ["text/plain", "application/x-www-form-urlencoded", "multipart/form-data", ""])
@pytest.mark.parametrize("caller", [{"sec-fetch-site": "same-origin"}, {"authorization": "Bearer admin-tok"}])
def test_an_answer_is_json(answer, caller, content_type):
    assert answer({"content-type": content_type, **caller}) == (415, "oauth_consent_json_required")
    assert answer({"content-type": "application/json; charset=utf-8", **caller}) == TAKEN


def test_nobody_signed_in_is_told_only_that(answer):
    assert answer({**JSON, "sec-fetch-site": "cross-site"}, cookie=False) == (401, "login_required")
