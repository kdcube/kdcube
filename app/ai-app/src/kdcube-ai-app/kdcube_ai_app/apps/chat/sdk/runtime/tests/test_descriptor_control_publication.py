# SPDX-License-Identifier: MIT

"""The application's deployment publishes its agents' shared descriptor Control.

A user's sync never writes the Control. When the Hub answers that this
descriptor revision is not published yet, the runtime publishes it itself,
but only a descriptor equal to the props authority's at that moment (so an
instance holding older props never overwrites a newer publication), seeded
with the descriptor's own default and never with this user's picks; then it
syncs once more.
"""

from __future__ import annotations

import copy
from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.sdk.infra.bundle_operations import (
    BundleNamedServiceResult,
    bind_bundle_named_service_caller,
)
from kdcube_ai_app.apps.chat.sdk.runtime.agent_capability_control import (
    LOADED_GENERATION_IS_CURRENT,
    AgentCapabilityControlUnavailable,
    publish_agent_capability_control,
    selected_capabilities_from_disabled,
    sync_agent_capability_projection,
)
from kdcube_ai_app.apps.chat.sdk.runtime.tests.test_agent_capability_control import (
    AGENT, APPLICATION, PROJECT, TENANT, _catalog, _props,
)
from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers.types import NamedServiceResponse

SYNC, PUBLISH = "agent_capability.sync", "agent_capability.publish"


def _owner(props=None):
    return SimpleNamespace(bundle_props=props or _props(), bundle_props_defaults={},
                           _agent_selection_identity=lambda: {"tenant": TENANT, "project": PROJECT,
                                                              "user_id": "user-a", "bundle_id": APPLICATION})


def _hub(*answers):
    """A Hub that answers each call in turn and records it."""
    calls, queue = [], list(answers)

    async def call(request):
        calls.append(request.request)
        answer = queue.pop(0)
        if answer == "ok":
            payload = request.request["payload"]
            selection = payload.get("selected_capabilities") or {}
            value = NamedServiceResponse.ok_response(object={"ok": True, "selection": selection,
                                                             "projection": selection, "states": {}})
        else:
            value = NamedServiceResponse.error_response(code=answer, message=answer, status=409,
                                                        details={"error": answer, "retryable": True, "status": 409})
        return BundleNamedServiceResult(value=value)

    return calls, call


@pytest.fixture
def authority(monkeypatch):
    holder = {"props": _props()}

    async def read(**_kwargs):
        return copy.deepcopy(holder["props"])

    monkeypatch.setattr("kdcube_ai_app.infra.plugin.bundle_store.get_bundle_props_from_authority", read)
    return holder


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal", ["agent_descriptor_control_not_published", "agent_descriptor_control_not_current"])
async def test_an_unpublished_descriptor_is_published_then_synced_once(authority, refusal) -> None:
    calls, call = _hub(refusal, "ok", "ok")
    with bind_bundle_named_service_caller(call):
        result = await sync_agent_capability_projection(
            _owner(), catalog=_catalog(), agent_id=AGENT, initial_disabled={"skills": ["work.review"]})

    assert [c["operation"] for c in calls] == [SYNC, PUBLISH, SYNC]
    assert result["ok"] is True
    published = calls[1]["payload"]
    # The Control is seeded with the descriptor's own default, not with this user's picks.
    assert published["selected_capabilities"] == selected_capabilities_from_disabled(
        authority=published["capability_authority"], catalog=_catalog(), disabled={})
    assert not any(key.startswith("selected_resource") or key.startswith("selected_named") or key == "replace_selection"
                   for key in published)
    assert published["descriptor_revision"] == calls[0]["payload"]["descriptor_revision"]


def _newer_props() -> dict:
    """The agent's props after an edit that changes its descriptor: the review action is gone."""
    props = _props()
    tools = props["delegated_catalog"]["named_service_namespaces"][0]["namespaces"]["work"]["tools"]
    del tools["action"]
    return props


@pytest.mark.asyncio
async def test_a_runtime_with_props_older_than_the_authority_never_publishes(authority) -> None:
    # The authority already holds a newer descriptor for the agent; this
    # runtime still runs the older props.
    authority["props"] = _newer_props()
    calls, call = _hub("agent_descriptor_control_not_current")
    with bind_bundle_named_service_caller(call):
        with pytest.raises(AgentCapabilityControlUnavailable) as caught:
            await sync_agent_capability_projection(_owner(), catalog=_catalog(), agent_id=AGENT)

    assert caught.value.code == "agent_descriptor_control_not_current"
    assert [c["operation"] for c in calls] == [SYNC]


def _with_mcp_door(props: dict, name: str) -> dict:
    """The props with one more MCP entry on the agent's tools: a change that lives in the capability catalog."""
    props = copy.deepcopy(props)
    agent = props.setdefault("surfaces", {}).setdefault("as_consumer", {}).setdefault("agents", {}).setdefault(AGENT, {})
    agent.setdefault("tools", []).append({"kind": "mcp", "name": name, "allowed": ["search"]})
    return props


@pytest.mark.asyncio
async def test_a_runtime_whose_catalog_is_older_than_the_authority_never_publishes(authority) -> None:
    # A reload added an MCP entry to the agent; a turn of the instance that started before it still runs the older
    # props and the catalog built from them. The descriptor's tools and MCP entries come from that catalog, so a
    # revision computed with it would equal the authority's props: the guard rebuilds the catalog from each side.
    authority["props"] = _with_mcp_door(_props(), "knowledge")
    calls, call = _hub("agent_descriptor_control_not_current")
    with bind_bundle_named_service_caller(call):
        with pytest.raises(AgentCapabilityControlUnavailable) as caught:
            await sync_agent_capability_projection(_owner(), catalog=_catalog(), agent_id=AGENT)

    assert caught.value.code == "agent_descriptor_control_not_current"
    assert [c["operation"] for c in calls] == [SYNC]


@pytest.mark.asyncio
async def test_a_runtime_whose_catalog_matches_the_authority_still_publishes(authority) -> None:
    props = _with_mcp_door(_props(), "knowledge")
    authority["props"] = props
    calls, call = _hub("agent_descriptor_control_not_published", "ok", "ok")
    with bind_bundle_named_service_caller(call):
        result = await sync_agent_capability_projection(_owner(props), catalog=_catalog(), agent_id=AGENT)

    assert result["ok"] is True
    assert [c["operation"] for c in calls] == [SYNC, PUBLISH, SYNC]


def _owner_of_generation(current: bool, props=None):
    """An entrypoint whose class the deployment marked with its loaded generation."""
    async def is_current() -> bool:
        return current

    owner = _owner(props)
    setattr(owner, LOADED_GENERATION_IS_CURRENT, is_current)
    return owner


@pytest.mark.asyncio
async def test_an_instance_a_reload_superseded_never_publishes_even_with_equal_props(authority) -> None:
    # Only code changed (a skill under the app folder, a function in a tool module): props are equal on both sides,
    # so only the loaded generation tells this instance it is the older one.
    calls, call = _hub("agent_descriptor_control_not_published")
    with bind_bundle_named_service_caller(call):
        with pytest.raises(AgentCapabilityControlUnavailable) as caught:
            await sync_agent_capability_projection(_owner_of_generation(False), catalog=_catalog(), agent_id=AGENT)

    assert caught.value.code == "agent_descriptor_control_not_published"
    assert [c["operation"] for c in calls] == [SYNC]


@pytest.mark.asyncio
async def test_the_current_generation_still_publishes(authority) -> None:
    calls, call = _hub("agent_descriptor_control_not_published", "ok", "ok")
    with bind_bundle_named_service_caller(call):
        result = await sync_agent_capability_projection(_owner_of_generation(True), catalog=_catalog(), agent_id=AGENT)

    assert result["ok"] is True
    assert [c["operation"] for c in calls] == [SYNC, PUBLISH, SYNC]


@pytest.mark.asyncio
async def test_a_refused_publication_leaves_the_sync_refusal(authority) -> None:
    calls, call = _hub("agent_descriptor_control_not_published", "agent_descriptor_publication_requires_deployment")
    with bind_bundle_named_service_caller(call):
        with pytest.raises(AgentCapabilityControlUnavailable) as caught:
            await sync_agent_capability_projection(_owner(), catalog=_catalog(), agent_id=AGENT)
    assert [c["operation"] for c in calls] == [SYNC, PUBLISH]
    assert caught.value.code == "agent_descriptor_control_not_published"


@pytest.mark.asyncio
async def test_other_sync_refusals_never_publish(authority) -> None:
    calls, call = _hub("agent_capability_selection_outside_control")
    with bind_bundle_named_service_caller(call):
        with pytest.raises(AgentCapabilityControlUnavailable):
            await sync_agent_capability_projection(_owner(), catalog=_catalog(), agent_id=AGENT)
    assert [c["operation"] for c in calls] == [SYNC]


@pytest.mark.asyncio
async def test_the_deployment_publication_uses_the_props_it_was_given() -> None:
    calls, call = _hub("ok")
    with bind_bundle_named_service_caller(call):
        answer = await publish_agent_capability_control(_owner(props={}), catalog=_catalog(), agent_id=AGENT,
                                                        bundle_props=_props())
    assert answer["ok"] is True
    assert [c["operation"] for c in calls] == [PUBLISH]
    assert calls[0]["payload"]["application"] == APPLICATION and calls[0]["payload"]["agent_id"] == AGENT


@pytest.mark.asyncio
async def test_an_authority_that_moves_during_the_publication_stops_the_retry(authority) -> None:
    calls, call = _hub("agent_descriptor_control_not_published", "ok")
    reads = {"n": 0}
    original = authority["props"]

    async def moving(**_kwargs):
        reads["n"] += 1
        return copy.deepcopy(original if reads["n"] == 1 else _newer_props())

    import kdcube_ai_app.infra.plugin.bundle_store as bundle_store
    bundle_store.get_bundle_props_from_authority, saved = moving, bundle_store.get_bundle_props_from_authority
    try:
        with bind_bundle_named_service_caller(call):
            with pytest.raises(AgentCapabilityControlUnavailable) as caught:
                await sync_agent_capability_projection(_owner(), catalog=_catalog(), agent_id=AGENT)
    finally:
        bundle_store.get_bundle_props_from_authority = saved
    assert [c["operation"] for c in calls] == [SYNC, PUBLISH]
    assert caught.value.code == "agent_descriptor_control_not_published"


@pytest.mark.asyncio
async def test_a_refused_publication_returns_codes_and_retryability_never_the_hub_message() -> None:
    async def call(request):
        return BundleNamedServiceResult(value=NamedServiceResponse.error_response(
            code="agent_descriptor_invalid", message="internal detail /srv/secret-path", status=422,
            details={"reason": "unknown_operation", "path": "/srv/secret-path"}))

    with bind_bundle_named_service_caller(call):
        answer = await publish_agent_capability_control(_owner(), catalog=_catalog(), agent_id=AGENT,
                                                        bundle_props=_props())
    assert answer == {"ok": False, "error": "agent_descriptor_invalid", "reason": "unknown_operation",
                      "retryable": False, "status": 422}


@pytest.mark.asyncio
async def test_a_busy_hub_answer_is_retryable() -> None:
    async def call(request):
        return BundleNamedServiceResult(value=NamedServiceResponse.error_response(
            code="card_lock_busy", message="busy", status=503))

    with bind_bundle_named_service_caller(call):
        answer = await publish_agent_capability_control(_owner(), catalog=_catalog(), agent_id=AGENT,
                                                        bundle_props=_props())
    assert answer["ok"] is False and answer["retryable"] is True and answer["error"] == "card_lock_busy"
