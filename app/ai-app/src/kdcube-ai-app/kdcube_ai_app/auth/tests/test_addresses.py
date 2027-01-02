# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A letter that only looks like a plain one never makes an address somebody else's. Every address is made up."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from connection_hub.hub.edges import ConnectionEdgeStore

from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.authority_providers import bundle_login
from kdcube_ai_app.apps.chat.sdk.integrations.google import oidc
from kdcube_ai_app.auth.AuthManager import AuthenticationError
from kdcube_ai_app.auth.addresses import address_key
from kdcube_ai_app.auth.bundle.first_sign_in import FirstSignInRefused, first_sign_in, server_accounts
from kdcube_ai_app.auth.bundle.login_lane import PlatformSessionBackend
from kdcube_ai_app.auth.bundle.platform_principal import PlatformPrincipalResolution, PlatformPrincipalResolver
from kdcube_ai_app.auth.bundle.sessions import BundleSessionAuthority
from kdcube_ai_app.auth.tests.test_bundle_sessions import FakeRedis
from kdcube_ai_app.auth.tests.test_first_sign_in_accounts_postgres import person, read, signup_list  # noqa: F401
from kdcube_ai_app.auth.tests.test_bound_session_issuance_store import store  # noqa: F401
from kdcube_ai_app.auth.tests.test_platform_principal import _identity

LISTED = "kim@example.test"
KELVIN = "\u212aim@example.test"   # str.lower() makes it kim@example.test
DOTTED = "k\u0130m@example.test"   # PostgreSQL's lower() makes it kim@example.test


def test_only_a_to_z_are_written_small():
    assert KELVIN.lower() == LISTED, "the letter this is about"
    assert address_key(" KIM@Example.TEST ") == LISTED
    assert address_key(KELVIN) == KELVIN and address_key(DOTTED) == DOTTED
    assert address_key(None) == ""
    plain = [chr(one) for one in range(128, 0x110000) if address_key(f"x{chr(one)}x").isascii()]
    assert plain == [], "no other letter becomes a plain one either"


@pytest.mark.parametrize("alike", [KELVIN, DOTTED])
def test_the_list_takes_it_for_nobody_listed(alike):
    rule = first_sign_in({"first_sign_in": {"known_only": True, "addresses": [LISTED.upper()], "never_kept_out": [LISTED]}})
    assert rule.listed(email="Kim@Example.test", email_verified=True)
    assert not rule.listed(email=alike, email_verified=True)
    with pytest.raises(FirstSignInRefused):
        rule.check(email=alike, email_verified=True)
    assert address_key(alike) not in rule.never_kept_out
    assert address_key(alike) not in server_accounts({"server_accounts": [LISTED]})


@pytest.mark.parametrize("alike", [KELVIN, DOTTED])
def test_a_role_given_to_an_address_is_not_given_to_it(alike):
    rule = {"when": {"provider": "google", "claims": {"email": LISTED}}}

    def given(email):
        return bundle_login._bootstrap_rule_matches(
            rule, sub="google:1", provider="google", provider_subject="1",
            verified_claims={"email": email, "email_verified": True})

    assert given("Kim@Example.test") and not given(alike)


def test_googles_claim_keeps_the_letter():
    def read(email):
        return oidc.validate_google_claims(
            {"iss": "https://accounts.google.com", "aud": "client", "sub": "1", "exp": 2_000_000_000,
             "email": email, "email_verified": True}, client_id="client", now=1_900_000_000)["email"]

    assert read("Kim@Example.test") == LISTED and read(KELVIN) == KELVIN


@pytest.mark.parametrize("alike", [KELVIN, DOTTED])
def test_it_is_not_protected_when_the_list_cannot_answer(tmp_path, alike):
    resolver = PlatformPrincipalResolver(
        authority=None, edge_store=ConnectionEdgeStore(tmp_path), tenant="tenant", project="project",
        never_kept_out=frozenset({LISTED.upper()}))
    assert resolver._protected(_identity(email="Kim@Example.test"))
    assert not resolver._protected(_identity(email=alike))


@pytest.mark.asyncio
async def test_the_account_is_written_with_the_letter_and_is_not_switched_on_as_protected():
    authority = BundleSessionAuthority(tenant="tenant", project="project", redis=FakeRedis(), secret="secret")

    async def principal(_identity, **_):
        return PlatformPrincipalResolution(user_id="one", source="test", edge_id="")

    asked = []

    async def login(**given):
        asked.append((given["email"], given["disabled"]))
        raise AuthenticationError("far enough")

    authority.login_or_register = login
    backend = PlatformSessionBackend(
        authority, grants=lambda *_: (["kdcube:role:registered"], [], "test"), principal_resolver=principal,
        policy=SimpleNamespace(max_ttl_seconds=3600), never_kept_out=frozenset({LISTED}))
    for email in (KELVIN, "Kim@Example.test"):
        with pytest.raises(AuthenticationError):
            await backend.login_or_register(_identity(email=email), expires_at=2**31)
    assert asked == [(KELVIN, None), (LISTED, False)]


@pytest.mark.asyncio
@pytest.mark.parametrize("alike", [KELVIN, DOTTED])
async def test_the_database_keeps_the_two_people_apart(store, signup_list, alike):  # noqa: F811
    await person(store, "provider:kim", LISTED)
    await person(store, "provider:alike", alike)
    assert await signup_list.accounts_for_email("Kim@Example.test") == ["provider:kim"]
    assert await signup_list.accounts_for_email(alike) == ["provider:alike"]
    answer = await read(signup_list)
    assert {row["address"]: row["accounts"] for row in answer["accounts"]} == {LISTED: ["provider:kim"], alike: ["provider:alike"]}
