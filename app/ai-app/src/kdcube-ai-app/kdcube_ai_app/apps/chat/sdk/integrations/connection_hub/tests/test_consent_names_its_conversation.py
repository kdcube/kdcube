# SPDX-License-Identifier: MIT

"""A hosted agent's consent demand names the conversation it was raised in.

The link the user follows to approve carries that conversation, from the
demand's own request context (a resident gateway call names it in a header
beside its turn token), so the approval can add the grant to that
conversation's selection. A saved automation run names none.
"""

from __future__ import annotations

from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

CLIENT = "kdcube-agent:app@1-0:main"


@pytest.fixture
def in_conversation(monkeypatch):
    from kdcube_ai_app.apps.chat.sdk.runtime import agent_capability_control, comm_ctx

    monkeypatch.setattr(agent_capability_control, "turn_is_automation_execution", lambda: False)
    monkeypatch.setattr(comm_ctx, "get_current_request_context",
                        lambda: SimpleNamespace(routing=SimpleNamespace(conversation_id="c1", turn_id="t1")))
    monkeypatch.setattr(comm_ctx, "get_current_user_identity",
                        lambda: {"tenant_id": "t", "project_id": "p", "user_id": "u"})
    return monkeypatch


def _consent(**fields):
    return SimpleNamespace(consent={"agent_client_id": CLIENT, **fields}, resource="r", claims=["slack:post"])


def test_a_built_link_names_the_demands_conversation(in_conversation) -> None:
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub import mcp_consent

    consent = mcp_consent._agent_card_review(_consent())
    assert consent.consent["conversation_id"] == "c1"
    assert parse_qs(urlsplit(consent.consent["connection_hub_url"]).query)["conversation_id"] == ["c1"]


def test_an_existing_link_gains_the_conversation(in_conversation) -> None:
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub import mcp_consent

    consent = mcp_consent._agent_card_review(_consent(connection_hub_url="https://hub/x?agent_client_id=a"))
    assert parse_qs(urlsplit(consent.consent["connection_hub_url"]).query)["conversation_id"] == ["c1"]


def test_an_automation_run_names_no_conversation(in_conversation) -> None:
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub import mcp_consent
    from kdcube_ai_app.apps.chat.sdk.runtime import agent_capability_control

    in_conversation.setattr(agent_capability_control, "turn_is_automation_execution", lambda: True)
    consent = mcp_consent._agent_card_review(_consent())
    assert "conversation_id" not in consent.consent
    assert "conversation_id" not in parse_qs(urlsplit(consent.consent["connection_hub_url"]).query)


def test_the_gateway_names_the_conversation_beside_its_turn_token() -> None:
    import asyncio

    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth import surface_guard
    from kdcube_ai_app.apps.chat.sdk.runtime.agent_capability_control import TurnTokenProvider
    from kdcube_ai_app.apps.chat.sdk.runtime.resident_resources import runtime_binding

    provider = TurnTokenProvider(SimpleNamespace(), agent_id="main", conversation_id="c1", turn_id="t1",
                                 token="kdt.x")
    assert provider.conversation_id == "c1"
    assert runtime_binding.CONVERSATION_HEADER == surface_guard.CONVERSATION_HEADER
    request = SimpleNamespace(headers={surface_guard.CONVERSATION_HEADER: "c1"})
    assert surface_guard._request_conversation_id(request) == "c1"
    assert surface_guard._request_conversation_id(SimpleNamespace(headers={})) == ""


def test_a_connected_account_consent_link_names_the_conversation(in_conversation) -> None:
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_to_kdcube.preflight import (
        connected_account_consent_payload,
    )

    payload = connected_account_consent_payload(
        tenant="t", project="p", connection_hub_bundle_id="connection-hub@1-0",
        missing=[{"tool_name": "send", "failures": [{"reason": "agent_grant_required", "provider_id": "google",
                                                       "claims": ["gmail:send"], "account_id": "acct-1"}]}],
        agent_client_id=CLIENT, agent_resource="r")
    urls = [value for value in _strings(payload) if "conversation_id=" in value]
    assert urls and all("conversation_id=c1" in url for url in urls)


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)
