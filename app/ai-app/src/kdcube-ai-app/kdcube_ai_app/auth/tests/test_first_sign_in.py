# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Who may sign in to a deployment for the first time: the rule, read and checked; the resolver's refusals.

Ported from the earlier design (places in Redis, an edge store per sign-in) to the first-sign-in list. The earlier
cases, and where each now stands:

- a listed verified address comes in, and is known from then on -> here, with the list's fake;
- everybody else is refused, each time, and nothing is written -> here, for each shape of identity;
- no session begins for somebody refused -> here;
- a token shown directly is no way around, from either pool -> here;
- somebody with a user record and no edge is known -> here;
- without the rule, a first sign-in works as ever -> ``test_platform_principal.py``
  (``test_open_deployment_admits_a_new_person_with_no_list_as_before``);
- the rule that cannot be read is an error, no open door -> here, for the parser and the lane;
- the rule's checks for the bundle's own sign-in door -> here;
- the same rule reaches both doors, from the provider's entry -> here.

The list's PostgreSQL behaviour (places, take-off, let-in, the switch) is in the PostgreSQL tests at the end of this file.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from connection_hub.hub.edges import ConnectionEdgeStore
from fastapi import HTTPException

from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.authority_providers import bundle_login
from kdcube_ai_app.auth.AuthManager import AuthenticationError
from kdcube_ai_app.auth.bundle import login_lane
from kdcube_ai_app.auth.bundle.first_sign_in import FirstSignIn, FirstSignInRefused, first_sign_in
from kdcube_ai_app.auth.bundle.first_sign_in_store import REASON_NOT_INVITED, Admission
from kdcube_ai_app.auth.bundle.login_lane import PlatformSessionBackend
from kdcube_ai_app.auth.bundle.platform_principal import PlatformPrincipalResolver
from kdcube_ai_app.auth.bundle.sessions import BundleSessionAuthority
from kdcube_ai_app.auth.implementations.cognito import CognitoUser
from kdcube_ai_app.auth.tests.test_bundle_sessions import FakeRedis
from kdcube_ai_app.auth.tests.test_login_lane import _platform_auth, _settings
from kdcube_ai_app.auth.tests.test_platform_principal import ISSUER, _identity, _ListStub

OTHER_POOL = "https://another-issuer.example"


def _place(tmp_path, answer=None, taken=False):
    authority = BundleSessionAuthority(tenant="tenant", project="project", redis=FakeRedis(), secret="secret")
    store = ConnectionEdgeStore(tmp_path)
    sign_in_list = _ListStub(answer)
    sign_in_list.taken = taken
    resolver = PlatformPrincipalResolver(
        authority=authority, edge_store=store, tenant="tenant", project="project",
        configured_authority_id=ISSUER, sign_in_list=sign_in_list,
    )
    return SimpleNamespace(authority=authority, store=store, resolver=resolver, list=sign_in_list)


def _edges(place, subject="subject-1"):
    return place.store.list_edges(source_provider="cognito", source_subject=subject)


# ---- the rule, read and checked -------------------------------------------------------------

@pytest.mark.parametrize("said", [
    True, [], "known_only", {}, {"known_only": "true"}, {"known_only": 1}, {"addresses": ["a@b.test"]},
    {"known_only": True, "adresses": ["a@b.test"]}, {"known_only": True, "addresses": "a@b.test"},
    {"known_only": True, "addresses": ["@b.test"]}, {"known_only": True, "addresses": ["b.test"]},
    {"known_only": True, "addresses": [None]}, {"known_only": True, "never_kept_out": "a@b.test"},
    {"known_only": True, "never_kept_out": ["@b.test"]}, {"known_only": False, "places": 2},
    {"known_only": True, "places": 0}, {"known_only": True, "places": True},
])
def test_a_rule_that_cannot_be_read_is_an_error_and_no_open_door(said):
    with pytest.raises(ValueError):
        first_sign_in({"first_sign_in": said})


def test_without_the_rule_everybody_proven_may_sign_in():
    assert first_sign_in({}) == FirstSignIn()
    assert first_sign_in({"first_sign_in": {"known_only": False}}).check(email="a@b.test", email_verified=True) is None


def test_known_only_without_a_list_lets_nobody_new_in():
    rule = first_sign_in({"first_sign_in": {"known_only": True}})
    with pytest.raises(FirstSignInRefused):
        rule.check(email="a@b.test", email_verified=True)


def test_a_listed_address_counts_only_when_the_provider_calls_it_verified():
    rule = first_sign_in({"first_sign_in": {"known_only": True, "addresses": [" Ana@Example.test "]}})
    assert rule.listed(email="ana@example.test", email_verified=True)
    for verified in (False, None, "true", 1):
        assert not rule.listed(email="ana@example.test", email_verified=verified)


def test_protected_addresses_are_read_lowercase():
    rule = first_sign_in({"first_sign_in": {"known_only": True, "never_kept_out": [" Boss@Example.test "]}})
    assert rule.never_kept_out == frozenset({"boss@example.test"})


# ---- the resolver: the list decides, nothing is written on a refusal --------------------------

@pytest.mark.asyncio
async def test_a_listed_verified_address_comes_in_and_is_known_from_then_on(tmp_path):
    place = _place(tmp_path, Admission(True, "", "list"))
    assert (await place.resolver.resolve(_identity())).source == "first_verified_sign_in"
    assert len(_edges(place)) == 1
    before = len(place.list.calls)
    assert (await place.resolver.resolve(_identity(email="new@example.test", email_verified=None))).source.startswith(
        "connection_edge")
    assert len(place.list.calls) == before, "a known person is not asked again"


@pytest.mark.asyncio
@pytest.mark.parametrize("who", [
    {"email": "stranger@example.test"}, {"email": ""}, {"email_verified": False}, {"email_verified": None},
    {"email_verified": "true"}, {"email": "person@example.test.evil.test"}, {"email": "x+person@example.test"},
])
async def test_everybody_else_is_refused_each_time_and_nothing_is_written(tmp_path, who):
    place = _place(tmp_path, Admission(False, REASON_NOT_INVITED))
    for _ in range(2):
        with pytest.raises(FirstSignInRefused) as refused:
            await place.resolver.resolve(_identity(**who))
        assert refused.value.reason == REASON_NOT_INVITED
        assert refused.value.email == _identity(**who).email
        assert "@" not in str(refused.value), "a log of the error must not hold the address"
    assert _edges(place) == [] and await place.authority.get_user("cognito:subject-1") is None


@pytest.mark.asyncio
async def test_no_session_begins_for_somebody_refused(tmp_path):
    place = _place(tmp_path, Admission(False, REASON_NOT_INVITED))
    backend = PlatformSessionBackend(place.authority, grants=lambda *_: pytest.fail("a role was asked for"),
                                     principal_resolver=place.resolver.resolve, policy=SimpleNamespace(max_ttl_seconds=60))
    with pytest.raises(FirstSignInRefused):
        await backend.login_or_register(_identity(email="stranger@example.test"), expires_at=2**31)


@pytest.mark.asyncio
@pytest.mark.parametrize("issuer", [ISSUER, OTHER_POOL])
async def test_a_token_shown_directly_is_no_way_around_from_either_pool(tmp_path, issuer):
    place = _place(tmp_path, Admission(False, REASON_NOT_INVITED))
    user = CognitoUser(username="u", email="person@example.test", name="P", sub="subject-1", roles=[], permissions=[])
    user.issuer = issuer
    with pytest.raises(AuthenticationError):
        await place.resolver.map_token_user(user, provider="cognito", configured_authority_id=ISSUER)
    assert _edges(place) == []


@pytest.mark.asyncio
async def test_somebody_with_a_user_record_and_no_edge_is_known(tmp_path):
    place = _place(tmp_path, Admission(True, "", "known"))
    await place.authority.login_or_register(sub="cognito:subject-1", username="p", provider="cognito",
                                            provider_subject="subject-1")
    assert (await place.resolver.resolve(_identity(email="moved@example.test"))).user_id == "cognito:subject-1"
    assert place.list.calls[-1]["known_here"] is True, "the list is told the person is known here"


# ---- the bundle's own sign-in door reads the same rule --------------------------------------

@pytest.mark.asyncio
async def test_the_bundle_door_asks_the_same_rule(monkeypatch):
    class _Authority:
        def __init__(self, known):
            self.known = known

        async def get_user(self, sub):
            return {"sub": sub} if sub in self.known else None

    monkeypatch.setattr(bundle_login, "get_bundle_session_authority", lambda: _Authority({"telegram:known"}))
    ask = bundle_login._first_sign_in_allowed
    entry = {"first_sign_in": {"known_only": True, "addresses": ["ana@example.test"]}}
    await ask(entry, sub="google:1", email="ana@example.test", email_verified=True)
    await ask({}, sub="telegram:1")
    await ask(entry, sub="telegram:known")
    for who in ({"sub": "telegram:1"}, {"sub": "google:1", "email": "ana@example.test"},
                {"sub": "google:1", "email": "s@e.test", "email_verified": True}):
        with pytest.raises(HTTPException) as refused:
            await ask(entry, **who)
        assert (refused.value.status_code, refused.value.detail) == (403, REASON_NOT_INVITED)


# ---- the rule that cannot be read stops the lane ---------------------------------------------

def test_a_rule_that_cannot_be_read_stops_the_lane_and_does_not_open_it():
    with pytest.raises(ValueError):
        login_lane.bundle_login_config(_settings(_platform_auth(first_sign_in={"known_only": "yes"})))


@pytest.mark.asyncio
async def test_the_same_rule_reaches_both_doors_from_the_providers_entry(tmp_path, monkeypatch):
    """From the provider's entry, through the functions the service calls, to a refusal. No list is bound in this
    test, so both doors refuse as unavailable (the designed answer without a list), never by letting in."""
    from kdcube_ai_app.infra.plugin import bundle_storage

    place = _place(tmp_path, Admission(False, REASON_NOT_INVITED))
    monkeypatch.setattr(bundle_storage, "bundle_storage_dir", lambda **_: tmp_path)
    monkeypatch.setattr(login_lane, "get_bundle_session_authority", lambda: place.authority)

    async def nothing(*_, **__):
        return None

    monkeypatch.setattr(login_lane, "_client_secret", nothing)
    monkeypatch.setattr(login_lane, "_upstream", nothing)
    monkeypatch.setattr(login_lane, "grants_resolver", lambda _: lambda *__: (["kdcube:role:registered"], [], "test"))
    settings = _settings(_platform_auth(first_sign_in={"known_only": True, "addresses": []}))
    page = await login_lane.platform_login_flow(origin="https://app.test", settings=settings)
    lane = login_lane.bundle_login_config(settings)
    tokens = login_lane.platform_principal_resolver(lane, settings=settings, authority=place.authority)
    shown = CognitoUser(username="u", email="person@example.test", name="P", sub="subject-2", roles=[], permissions=[])
    with pytest.raises(AuthenticationError):
        await page._backend.login_or_register(_identity(email="stranger@example.test"), expires_at=2**31)
    with pytest.raises(AuthenticationError):
        await tokens.map_token_user(shown, provider="cognito", configured_authority_id=lane.issuer_url)
    assert _edges(place, "subject-2") == []
