# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Somebody signs in here for the first time and isn't let in: the whole walk against a real token issuer, with the
real resolver behind it. They read what happened and what comes next, they get no account, and no cookie is a session.
"""

from __future__ import annotations

import asyncio

import pytest

from connection_hub.hub.edges import ConnectionEdgeStore
from connection_hub.server_side_login.flow import BrowserSessionFlow, PasswordRejected
from kdcube_ai_app.apps.chat.ingress.tests.test_platform_session_end_to_end import (  # noqa: F401 - issuer is a fixture
    Harness,
    _cookie_values,
    _walk_to_callback,
    issuer,
)
from kdcube_ai_app.auth.implementations.cognito import CognitoUser
from kdcube_ai_app.auth.bundle.first_sign_in import FirstSignIn, FirstSignInRefused
from kdcube_ai_app.auth.bundle.first_sign_in_store import REASON_EMAIL_NOT_CONFIRMED, REASON_NOT_INVITED, Admission
from kdcube_ai_app.auth.bundle.login_lane import PlatformSessionBackend
from kdcube_ai_app.auth.bundle.platform_principal import PlatformPrincipalResolver

ANA = "idp-user-1"
SUB = f"mock-idp:{ANA}"


class SignInList:
    """Stands for the list in PostgreSQL, in the same order: known, verified, listed. ``asked`` are its requests."""

    def __init__(self, rule: FirstSignIn) -> None:
        self.rule, self.asked, self.keeps_requests = rule, [], True

    async def taken_off(self, **_who) -> bool:
        return False

    async def admit(self, *, subject, email, email_verified, known_here) -> Admission:
        if known_here:
            return Admission(True, "", "known")
        if not email_verified:
            return Admission(False, REASON_EMAIL_NOT_CONFIRMED)
        if self.rule.listed(email=email, email_verified=email_verified):
            return Admission(True, "", "list")
        return Admission(False, REASON_NOT_INVITED)

    async def ask_to_come_in(self, *, email) -> bool:
        if self.keeps_requests:
            self.asked.append(email)
        return self.keeps_requests


class Place(Harness):
    def __init__(self, mock, folder, rule: FirstSignIn) -> None:
        super().__init__(mock)
        self.edges = ConnectionEdgeStore(folder)
        self.set_rule(rule)

    def set_rule(self, rule: FirstSignIn) -> None:
        self.list = SignInList(rule) if rule.known_only else None
        self.resolver = PlatformPrincipalResolver(
            authority=self.authority, edge_store=self.edges, tenant="t", project="p",
            sign_in_list=self.list, open_sign_in=not rule.known_only)
        self.flow._backend = PlatformSessionBackend(
            self.authority, grants=lambda identity, user: (["kdcube:role:registered"], [], "test"),
            principal_resolver=self.resolver.resolve, policy=self.policy)

    def sign_in(self, mock):
        callback, binding, _state = _walk_to_callback(self, mock)
        self.client.cookies.set("__Host-kdcube-login", binding)
        return self.client.get(callback, follow_redirects=False)

    def kept(self) -> tuple:
        return self.edges.list_edges(source_provider="mock-idp", source_subject=ANA), asyncio.run(self.authority.get_user(SUB))


LISTED = FirstSignIn(known_only=True, addresses=frozenset({"person@example.com"}))
NOBODY = FirstSignIn(known_only=True)


@pytest.fixture(autouse=True)
def _as_before(issuer):  # noqa: F811
    yield
    issuer.email, issuer.email_verified = "Person@Example.com", True


@pytest.mark.parametrize("kept, read", [
    (True, "We have your request."), (False, "Ask the person who runs this place to add your address.")])
def test_a_stranger_reads_what_comes_next_and_gets_no_account(issuer, tmp_path, kept, read):  # noqa: F811
    place = Place(issuer, tmp_path, NOBODY)
    place.list.keeps_requests = kept
    seen = place.sign_in(issuer)
    assert seen.status_code == 403
    assert "You don't have access here yet" in seen.text and "Person@Example.com" in seen.text and read in seen.text
    assert [one.lower() for one in place.list.asked] == (["person@example.com"] if kept else [])
    assert "Reason code" not in seen.text and "not_invited" not in seen.text and "did not complete" not in seen.text
    cookies = _cookie_values(seen)
    assert not cookies.get("__Secure-LATC") and cookies.get("__Host-kdcube-login") == ""
    edges, user = place.kept()
    assert not edges and user is None


def test_the_button_ends_the_sign_in_at_the_issuer_first(issuer, tmp_path):  # noqa: F811
    seen = Place(issuer, tmp_path, NOBODY).sign_in(issuer)
    assert f"href='{issuer.issuer}/logout?" in seen.text and "signed-out" in seen.text


def test_an_address_is_shown_as_text(issuer, tmp_path):  # noqa: F811
    issuer.email = '"<img src=x>"@example.com'
    seen = Place(issuer, tmp_path, NOBODY).sign_in(issuer)
    assert seen.status_code == 403 and "<img src=x>" not in seen.text and "&lt;img" in seen.text


def test_a_listed_address_comes_in(issuer, tmp_path):  # noqa: F811
    seen = Place(issuer, tmp_path, LISTED).sign_in(issuer)
    assert seen.status_code == 302 and _cookie_values(seen)["__Secure-LATC"].startswith("kst1.")


@pytest.mark.parametrize("said", [False, "false", None])
def test_a_listed_address_the_issuer_does_not_vouch_for_stays_out(issuer, tmp_path, said):  # noqa: F811
    issuer.email_verified = said
    place = Place(issuer, tmp_path, LISTED)
    seen = place.sign_in(issuer)
    assert seen.status_code == 403 and "We have your request." not in seen.text and not place.list.asked


def test_who_was_here_before_the_rule_comes_in_also_when_the_cache_is_empty(issuer, tmp_path):  # noqa: F811
    place = Place(issuer, tmp_path, FirstSignIn())
    assert place.sign_in(issuer).status_code == 302
    place.set_rule(NOBODY)
    assert place.sign_in(issuer).status_code == 302
    fresh = Place(issuer, tmp_path, NOBODY)     # a new, empty Redis over the same durable folder
    assert fresh.sign_in(issuer).status_code == 302


def test_refused_once_and_listed_afterwards_comes_in(issuer, tmp_path):  # noqa: F811
    place = Place(issuer, tmp_path, NOBODY)
    assert place.sign_in(issuer).status_code == 403
    place.set_rule(LISTED)
    assert place.sign_in(issuer).status_code == 302


@pytest.mark.parametrize("rule", [NOBODY, LISTED])
def test_a_token_shown_directly_brings_nobody_new_in(issuer, tmp_path, rule):  # noqa: F811
    """The second road: a pool's own token in a header, without the sign-in page."""
    place = Place(issuer, tmp_path, rule)
    shown = CognitoUser(sub=ANA, username="ana", email="person@example.com", name="Ana", roles=[], permissions=[])

    async def show():
        await place.resolver.map_token_user(shown, provider="mock-idp", configured_authority_id=issuer.issuer)

    with pytest.raises(FirstSignInRefused) as refused:
        asyncio.run(show())
    assert refused.value.code == 401
    assert not place.kept()[0]
