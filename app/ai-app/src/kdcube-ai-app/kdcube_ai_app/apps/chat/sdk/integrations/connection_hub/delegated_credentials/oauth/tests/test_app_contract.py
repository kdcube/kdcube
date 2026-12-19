# SPDX-License-Identifier: MIT
"""What the Connection Hub app takes from this module, though both names are private.

The app lives in another repository and is released on its own, so an installed app can be older than the platform.
It calls the managed check with exactly these arguments and reads the FIRST value of the answer: the denial, or None.
Facts may be added after it. A change of the first value, of an argument or of the second name breaks a Card in its
own header there, and no test of this repository would notice without this file.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from starlette.requests import Request

from connection_hub.delegated_credentials.catalog.models import CatalogDocument
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth import surface_guard


def _request() -> Request:
    return Request({"type": "http", "method": "POST", "path": "/", "headers": [], "query_string": b"",
                    "scheme": "http", "server": ("testserver", 80), "app": FastAPI()})


async def _ask(request: Request, token: str):
    return await surface_guard._authorize_delegated_managed_request(
        request=request, auth=None, authority_id="delegated_client", roles=(), permissions=(),
        logger=logging.getLogger("test"), surface_label="card_bearer", token=token, request_resource="*",
        match_request_resource=False)


@pytest.mark.parametrize("token", ["", "unknown"])
async def test_the_first_value_is_the_denial(monkeypatch, token):
    async def nobody(_token):
        return None

    monkeypatch.setattr(surface_guard, "_authenticate_delegated_client_access_token", nobody)
    assert (await _ask(_request(), token))[0].status_code == 401


async def test_the_first_value_is_none_for_an_accepted_card_and_its_facts_are_on_the_request(monkeypatch):
    record = {"credential": {
        "schema": "kdcube.credential.v1", "credential_kind": "delegated_client_access",
        "issuer_authority_id": "delegated_client", "issuer_authenticator_id": "delegated_client.bearer",
        "subject": "integration:card:person", "audience": "kdcube:delegated_client",
        "attrs": {"scopes": ["read"], "resource_grants": {"*": ["read"]}, "grantor_subject": "person",
                  "client_id": "card", "identity_scope": "grantor"}}}

    async def user(_token):
        return {"sub": "integration:card:person", "roles": [], "permissions": []}

    async def stored(**_kwargs):
        return record, None

    async def live(_request, grant_record):
        return grant_record

    monkeypatch.setattr(surface_guard, "_authenticate_delegated_client_access_token", user)
    monkeypatch.setattr(surface_guard, "_access_grant_record", stored)
    async def grantor(*_args, **_kwargs):
        return SimpleNamespace(require_roles=lambda _roles: None)

    async def catalog(_request, *, resource):
        return surface_guard.ActiveCatalogCapabilities(CatalogDocument.build({})), ""

    monkeypatch.setattr(surface_guard, "_live_grant_record", live)
    monkeypatch.setattr(surface_guard, "_active_catalog", catalog)
    monkeypatch.setattr(surface_guard, "resolve_current_grantor_authority", grantor)
    request = _request()
    denial = (await _ask(request, "card-bearer"))[0]
    assert denial is None, denial.body
    assert request.state.delegated_credential["credential"]["attrs"]["client_id"] == "card"


def test_the_app_can_drop_the_cards_facts_from_the_request():
    surface_guard._store_live_card_composition(_request(), None)
