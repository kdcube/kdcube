# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""An agent's own call from inside a project: what goes out to somebody is refused before the service hears of it.

The decision itself is tested in Connection Hub. Here the call takes its whole way: the bridge, then
``call_named_service_endpoint``. Only the mail service behind it, and the lookup that finds it, are made up; it keeps what reached it.
"""

from __future__ import annotations

import copy
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from connection_hub.authority_registry import CredentialEnvelope
from connection_hub.delegated_credentials.catalog.authorization import ActiveCatalogCapabilities
from connection_hub.delegated_credentials.catalog.models import CatalogDocument
from connection_hub.delegated_credentials.controls.attribution import ResolvedCardComposition
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.named_service_admission import (
    store_managed_named_service_admission_snapshot,
)
from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import load_dynamic_module_for_path
from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers import NamedServiceResponse
from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers.transports import api_client

BUNDLE_ROOT = Path(__file__).resolve().parents[1]
RESOURCE = "*/api/integrations/bundles/*/*/kdcube-services@1-0/public/mcp/named_services*"
GRANT = "named_services:use"
ONLY_THROUGH_THE_PROJECT = "named_service_only_through_the_project"
LETTER = {"to": ["nora@example.test"], "subject": "The lamp", "body": "It is green."}


def _services(*, bare: bool = False) -> dict:
    """The mail service with its words as in the settings. ``bare``: an action without its name is offered too."""
    one = lambda **said: {"grants": [GRANT], **said}
    actions = {"object.action.send": one(sends=True), "object.action.forward": one(sends=True), "object.action.draft": one(sends=False)}
    if bare:
        actions["object.action"] = one()
    reads = {"list": "object.list", "schema": "object.schema"}
    return {"namespaces": {"mail": {
        "tools": {
            "action": {"operation": "object.action", "grants": [GRANT], "operations": copy.deepcopy(actions)},
            "call": {"grants": [GRANT], "operations": {**copy.deepcopy(actions), **{name: one() for name in reads.values()}}},
            **{tool: {"operation": name, "grants": [GRANT]} for tool, name in reads.items()},
        }}}}


def _composition(where: str) -> ResolvedCardComposition | None:
    project = SimpleNamespace(issuer_kind="application", control_card=None)
    person = SimpleNamespace(issuer_kind="project-person", control_card=project)
    return {
        "in a project": lambda: ResolvedCardComposition(
            caller_card=SimpleNamespace(control_card=person), effective_card=None, control_card=person, project_control=project),
        "outside a project": lambda: ResolvedCardComposition(caller_card=SimpleNamespace(control_card=None), effective_card=None),
        "a sign-in from before Cards": lambda: None,
    }[where]()


def _bridge(where: str, *, bare: bool = False):
    """Everything is ticked on the agent's Card, so only the project can be what refuses."""
    services = _services(bare=bare)
    record = {"client_id": "agent", "registry_access_id": "a", "grantor_subject": "erin", "card_revision": 1, "catalog_version": "v",
              "resource_grants": {RESOURCE: [GRANT]}, "account_scope": {}, "named_services": copy.deepcopy(services)}
    credential = CredentialEnvelope(subject="integration:agent:erin", attrs={
        "client_id": "agent", "grantor_subject": "erin", "grants": [GRANT], "resource": RESOURCE})
    catalog = {"delegated_credentials": {"oauth": {"enabled": True, "resources": [{
        "resource": RESOURCE, "grants": [GRANT], "tools": {"named_services_action": {"grants": [GRANT]}},
        "named_services": copy.deepcopy(services)}]}}}
    request = SimpleNamespace(state=SimpleNamespace(delegated_credential={"credential": credential.to_dict(), "grant_record": record}))
    store_managed_named_service_admission_snapshot(
        request, catalog=ActiveCatalogCapabilities(CatalogDocument.build(catalog)), grant_record=record, credential=credential,
        resource=RESOURCE, request_resource=RESOURCE, outer_operation="named_services_action", card_composition=_composition(where))
    _name, module = load_dynamic_module_for_path(BUNDLE_ROOT / "services" / "named_services" / "bridge.py")
    return module.NamedServicesMcpBridge(config=services, tenant="t", project="p", request=request)


@pytest.fixture
def reached(monkeypatch) -> list[str]:
    """What the made-up mail service was asked, in order."""
    asked: list[str] = []

    async def _service(_endpoint, request, *, admission, admission_decision):
        asked.append(f"{request.operation}.{request.action}" if request.action else request.operation)
        return NamedServiceResponse.ok_response(object={"done": True})

    async def _found(endpoint, _request):
        return replace(endpoint, bundle_id="made-up-mail@1-0")

    monkeypatch.setattr(api_client, "_resolve_endpoint_from_discovery", _found)
    monkeypatch.setattr(api_client, "_call_bundle_registry_endpoint", _service)
    return asked


async def _act(bridge, action: str) -> dict:
    return await bridge.object_action(namespace="mail", object_ref="mail:draft", action=action, payload_json=LETTER)


def _code(answer: dict) -> str:
    error = answer.get("error")
    return str(error.get("code") if isinstance(error, dict) else error or "")


@pytest.mark.parametrize("action", ["send", "forward"])
async def test_in_a_project_a_letter_is_refused_and_the_service_never_called(reached, action):
    bridge = _bridge("in a project")
    by_name = await bridge.generic_call(operation="object.action", namespace="mail", object_ref="mail:draft", action=action, payload_json=LETTER)
    for answer in (await _act(bridge, action), by_name):
        assert answer["ok"] is False and _code(answer) == ONLY_THROUGH_THE_PROJECT
    assert reached == []


async def test_in_a_project_a_draft_and_reading_reach_the_service(reached):
    bridge = _bridge("in a project")
    answers = [await _act(bridge, "draft"),
               await bridge.call(tool_name="list", operation="object.list", namespace="mail"),
               await bridge.call(tool_name="schema", operation="object.schema", namespace="mail")]
    assert all(answer["ok"] for answer in answers), answers
    assert reached == ["object.action.draft", "object.list", "object.schema"]


@pytest.mark.parametrize("where", ["in a project", "outside a project"])
@pytest.mark.parametrize("inside", ["payload_json", "object_json"])
async def test_an_action_named_only_inside_the_letter_is_no_name(reached, where, inside):
    """The settings offer no action without its name, so nobody gets through with one, in a project or outside."""
    answer = await _bridge(where).generic_call(
        operation="object.action", namespace="mail", object_ref="mail:draft", **{inside: {"action": "send", **LETTER}})
    assert _code(answer) == "named_service_operation_not_configured"
    assert reached == []


@pytest.mark.parametrize("inside", ["payload_json", "object_json"])
async def test_in_a_project_an_action_without_its_name_is_refused_also_where_the_settings_offer_it(reached, inside):
    answer = await _bridge("in a project", bare=True).generic_call(
        operation="object.action", namespace="mail", object_ref="mail:draft", **{inside: {"action": "send", **LETTER}})
    assert _code(answer) == ONLY_THROUGH_THE_PROJECT
    assert reached == []


async def test_outside_a_project_a_letter_reaches_the_service(reached):
    bridge = _bridge("outside a project")
    assert (await _act(bridge, "send"))["ok"] and (await _act(bridge, "forward"))["ok"]
    assert reached == ["object.action.send", "object.action.forward"]


async def test_a_sign_in_from_before_cards_is_not_seen_as_standing_in_a_project(reached):
    """A limit, held as it is today: such a sign-in names no Card, so no project can be read from it, and nothing is refused.

    It is not covered by the refusal above. Whoever closes this changes this test.
    """
    assert (await _act(_bridge("a sign-in from before Cards"), "send"))["ok"]
    assert reached == ["object.action.send"]
