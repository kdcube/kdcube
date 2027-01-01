# SPDX-License-Identifier: MIT

"""Which mail services a deployment has, read without a person."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.sdk.infra.bundle_operations import service_call_context
from kdcube_ai_app.apps.chat.sdk.integrations.mail import realm
from kdcube_ai_app.apps.chat.sdk.runtime.comm_ctx import bind_current_request_context
from kdcube_ai_app.infra.plugin import bundle_store

PROPS = {"connections": {"delegated_to_kdcube": {"providers": {
    "post_office": {
        "label": "Post Office", "adapter": realm.IMAP_SMTP_ADAPTER, "enabled": True,
        "claims": {"email:read": {"label": "Read"}, "email:send": {"label": "Send"}},
        "connector_apps": {"app_password": {"enabled": True, "allowed_claims": ["email:read", "email:send"]}},
    },
    "library": {"label": "Library", "adapter": "library.oauth", "enabled": True, "claims": {"books:read": {"label": "Read"}}},
}}}}


def _read(monkeypatch, loader):
    monkeypatch.setattr(realm, "_SERVICE", SimpleNamespace(redis=object()))
    monkeypatch.setattr(bundle_store, "get_bundle_props", loader)

    async def _run():
        with bind_current_request_context(service_call_context(bundle_id="b", tenant="t", project="p"), comm=None):
            return await realm.deployment_mail_providers()
    return asyncio.run(_run())


def test_the_members_stand_in_the_configuration(monkeypatch):
    async def _props(_redis, **_kwargs):
        return PROPS
    assert [(one.provider_id, one.transport, one.read_claim) for one in _read(monkeypatch, _props)] == [
        ("post_office", "imap_smtp", "email:read")]


def test_an_unreadable_configuration_is_not_an_empty_one(monkeypatch):
    async def _broken(_redis, **_kwargs):
        raise ConnectionError("away")
    with pytest.raises(ConnectionError):
        _read(monkeypatch, _broken)
