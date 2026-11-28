# SPDX-License-Identifier: MIT

"""An agent's named-service call names the conversation turn it runs in, by id.

The ids come from the restored request context, in the host and in an
isolated runtime alike, and travel in the relay selector as plain
identifiers; Connection Hub verifies them in KDCube's conversation registry.
A saved automation run names none. A context that names a conversation but
not its turn is refused locally, never admitted with the Card's defaults. A
Hub refusal of the turn is returned as itself, not as a consent demand.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers.admission import (
    NamedServiceAdmissionSelector,
)


def _ctx(conversation_id="c1", turn_id="t1"):
    return SimpleNamespace(routing=SimpleNamespace(conversation_id=conversation_id, turn_id=turn_id))


def _selector(**turn):
    return NamedServiceAdmissionSelector(
        mode="delegated", source="named_services.client_tool", delegated_kind="agent_card", client_id="client-1",
        grantor_user_id="user-1", source_bundle_id="app@1-0", source_agent_id="main", **turn)


@pytest.fixture
def not_automation(monkeypatch):
    from kdcube_ai_app.apps.chat.sdk.runtime import agent_capability_control

    monkeypatch.setattr(agent_capability_control, "turn_is_automation_execution", lambda: False)
    return monkeypatch


def test_the_call_names_the_turn_of_its_request_context(not_automation) -> None:
    from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers import tools

    assert tools._agent_call_turn(_ctx()) == {"conversation_id": "c1", "turn_id": "t1"}
    assert tools._agent_call_turn(_ctx(conversation_id="", turn_id="")) == {}
    with pytest.raises(tools._TurnUnnamed):
        tools._agent_call_turn(_ctx(turn_id=""))


def test_a_saved_automation_run_names_no_conversation(not_automation) -> None:
    from kdcube_ai_app.apps.chat.sdk.runtime import agent_capability_control
    from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers import tools

    not_automation.setattr(agent_capability_control, "turn_is_automation_execution", lambda: True)
    assert tools._agent_call_turn(_ctx()) == {}


def test_the_selector_carries_both_ids_as_plain_identifiers_and_nothing_else() -> None:
    selector = _selector(conversation_id="c1", turn_id="t1")
    assert selector.to_dict()["conversation_id"] == "c1" and selector.to_dict()["turn_id"] == "t1"
    assert NamedServiceAdmissionSelector.from_mapping(selector.to_dict()) == selector
    assert not any("token" in key for key in selector.to_dict())
    for broken in ({"conversation_id": "c1"}, {"turn_id": "t1"}):
        with pytest.raises(ValueError):
            _selector(**broken)
    with pytest.raises(ValueError):
        NamedServiceAdmissionSelector(mode="delegated", source="s", delegated_kind="bearer_card", client_id="c",
                                      access_id="aut_1", conversation_id="c1", turn_id="t1")


def test_the_relayed_check_asks_the_hub_with_the_turn_and_returns_its_refusal(monkeypatch) -> None:
    from kdcube_ai_app.apps.chat.sdk.infra import bundle_operations
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.named_service_admission import (
        admission_from_relay_selector,
    )
    from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers.types import NamedServiceRequest

    sent = []

    async def call(*, bundle_id, request, **_kwargs):
        sent.append(request["payload"])
        return SimpleNamespace(value={"ok": True, "ret": {"object": {"governed": True, "granted": False,
                                                                     "turn_error": "turn_not_alive"}}})

    monkeypatch.setattr(bundle_operations, "call_bundle_named_service", call)
    admission = admission_from_relay_selector(
        _selector(conversation_id="c1", turn_id="t1").to_dict(),
        actor={"user_id": "user-1", "source_bundle_id": "app@1-0", "source_agent_id": "main"})
    decision = asyncio.run(admission.authorize(NamedServiceRequest(namespace="slack", operation="object.list")))
    assert sent[0]["conversation_id"] == "c1" and sent[0]["turn_id"] == "t1"
    assert not decision.allowed and decision.denial.error.code == "turn_not_alive"


def test_an_in_process_turn_refusal_is_returned_as_itself_not_a_consent_demand(not_automation) -> None:
    from kdcube_ai_app.apps.chat.sdk.infra import bundle_operations
    from kdcube_ai_app.apps.chat.sdk.runtime import comm_ctx
    from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers import tools

    sent = []

    async def call(*, bundle_id, request, **_kwargs):
        sent.append(request["payload"])
        return SimpleNamespace(value={"ok": True, "ret": {"object": {
            "governed": True, "granted": False, "turn_error": "conversation_not_owned", "retryable": False}}})

    not_automation.setattr(bundle_operations, "call_bundle_named_service", call)
    not_automation.setattr(bundle_operations, "get_current_bundle_named_service_caller", lambda: object())
    not_automation.setattr(comm_ctx, "get_current_user_identity", lambda: {"user_id": "user-1",
                                                                           "bundle_id": "app@1-0"})
    not_automation.setattr(comm_ctx, "get_current_request_context", lambda: SimpleNamespace(
        event=SimpleNamespace(agent_id="main"), routing=SimpleNamespace(conversation_id="c1", turn_id="t1")))
    admission, error = asyncio.run(tools._agent_grant_admission("slack", "object.list", "slack_list"))
    assert admission is None and error["error"] == "conversation_not_owned"
    assert "consent" not in error
    assert sent[0]["conversation_id"] == "c1" and sent[0]["turn_id"] == "t1"
