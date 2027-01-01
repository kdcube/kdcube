# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The request layer of the first-sign-in administration: who may call, and the store it reaches."""

import pytest
from starlette.requests import Request

from kdcube_ai_app.auth.bundle import first_sign_in_admin as admin
from kdcube_ai_app.auth.tests.test_first_sign_in_admin_inner import ACTOR, FakeStore


def _request(headers=()):
    scope = {"type": "http", "method": "POST", "path": "/", "headers": list(headers), "query_string": b""}
    return Request(scope)


@pytest.mark.asyncio
async def test_a_bearer_header_with_no_browser_cookie_is_refused_and_no_store_is_touched(monkeypatch):
    monkeypatch.setattr(admin, "_bound_store", lambda: pytest.fail("store touched"))
    got = await admin.first_sign_in_set_places(
        _request([(b"authorization", b"Bearer not-a-browser-session")]), places=3)
    assert got == {"error": "not_administrator"}


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_an_ordinary_cookie_session_is_refused_by_the_real_check_and_the_store_is_not_touched(
        monkeypatch, status):
    """A made-up ordinary browser session: the real administrator check maps the refusal, nothing is saved."""
    from fastapi import HTTPException

    from kdcube_ai_app.apps.chat.ingress import resolvers
    from kdcube_ai_app.apps.chat.sdk.config import get_settings

    class OrdinaryAdapter:
        async def process_request(self, *_args, **_kwargs):
            raise HTTPException(status_code=status)

    store = FakeStore()
    monkeypatch.setattr(admin, "_bound_store", lambda: store)
    monkeypatch.setattr(resolvers, "get_fastapi_adapter", lambda: OrdinaryAdapter())
    cookie = get_settings().AUTH.AUTH_TOKEN_COOKIE_NAME
    request = _request([(b"cookie", f"{cookie}=ordinary-made-up".encode())])
    got = await admin.first_sign_in_add_address(request, address="x@example.test")
    assert got == {"error": "not_administrator"}
    assert store.addresses == {}


@pytest.mark.asyncio
async def test_an_administrator_without_a_verified_mail_is_still_allowed_with_who_empty(monkeypatch):
    store = FakeStore()
    monkeypatch.setattr(admin, "_bound_store", lambda: store)

    async def administrator(_request):
        return True, "", None
    monkeypatch.setattr(admin, "_administrator", administrator)
    got = await admin.first_sign_in_set_places(_request(), places=50)
    assert got["places"] == 50


@pytest.mark.asyncio
async def test_an_administrator_cannot_take_off_herself(monkeypatch):
    monkeypatch.setattr(admin, "_bound_store", lambda: FakeStore())
    monkeypatch.setattr(admin, "_never_kept_out", lambda: frozenset())

    async def administrator(_request):
        return True, ACTOR, None
    monkeypatch.setattr(admin, "_administrator", administrator)
    assert await admin.first_sign_in_take_off(_request(), address=ACTOR) == {"error": "yourself"}


@pytest.mark.asyncio
async def test_with_no_bound_list_the_answer_is_unavailable(monkeypatch):
    monkeypatch.setattr(admin, "_bound_store", lambda: None)

    async def administrator(_request):
        return True, ACTOR, None
    monkeypatch.setattr(admin, "_administrator", administrator)
    assert await admin.first_sign_in_state(_request()) == {"error": "unavailable"}


@pytest.mark.asyncio
async def test_limited_is_unavailable_when_the_settings_cannot_be_read(monkeypatch):
    def unreadable():
        raise RuntimeError("settings unreadable")
    monkeypatch.setattr(admin, "_platform_settings", unreadable)
    assert await admin.first_sign_in_limited() == {"error": "unavailable"}


@pytest.mark.asyncio
async def test_a_protected_address_cannot_be_taken_off(monkeypatch):
    store = FakeStore()
    monkeypatch.setattr(admin, "_bound_store", lambda: store)
    monkeypatch.setattr(admin, "_never_kept_out", lambda: frozenset({"founder@example.test"}))

    async def administrator(_request):
        return True, ACTOR, None
    monkeypatch.setattr(admin, "_administrator", administrator)
    assert await admin.first_sign_in_take_off(_request(), address="founder@example.test") == {"error": "protected"}
    assert store.addresses == {}
