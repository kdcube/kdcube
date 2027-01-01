# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

from __future__ import annotations

from pathlib import Path

import yaml

from connection_hub.delegated_credentials.access_map import (
    build_delegated_access_map,
)
from connection_hub.delegated_credentials.named_service_policy import (
    configured_named_service_operations,
)
from connection_hub.delegated_credentials.oauth.config import (
    oauth_delegated_config_from_connections,
)


DELEGABLE_PLATFORM_ROLES = [
    "kdcube:role:registered",
    "kdcube:role:paid",
    "kdcube:role:privileged",
    "kdcube:role:super-admin",
]


def _deployment_descriptor() -> dict:
    for parent in Path(__file__).resolve().parents:
        path = parent / "deployment" / "bundles.yaml"
        if path.is_file():
            return yaml.safe_load(path.read_text(encoding="utf-8"))
    raise AssertionError("ai-app deployment/bundles.yaml not found")


def _connection_hub_oauth() -> dict:
    bundles = (_deployment_descriptor().get("bundles") or {}).get("items") or []
    bundle = next(item for item in bundles if item.get("id") == "connection-hub@1-0")
    return bundle["config"]["connections"]["delegated_credentials"]["oauth"]


def test_default_descriptor_uses_one_role_ceiling_for_application_downscoping() -> None:
    oauth = _connection_hub_oauth()
    capabilities = {
        capability["grant"]: capability
        for capability in oauth["capabilities"]
    }
    all_applications = next(
        resource for resource in oauth["resources"] if resource.get("resource") == "*"
    )

    # The default offers every platform role; the approver's delegable role
    # ceiling still narrows the choices and the resulting authority.
    assert all_applications.get("admin_only", False) is False
    assert all_applications["grants"] == DELEGABLE_PLATFORM_ROLES
    assert capabilities["kdcube:role:registered"]["delegable_roles"] == (
        DELEGABLE_PLATFORM_ROLES
    )
    assert capabilities["kdcube:role:paid"]["delegable_roles"] == (
        DELEGABLE_PLATFORM_ROLES[1:]
    )
    assert capabilities["kdcube:role:privileged"]["delegable_roles"] == (
        DELEGABLE_PLATFORM_ROLES[2:]
    )
    assert capabilities["kdcube:role:super-admin"]["delegable_roles"] == [
        "kdcube:role:super-admin"
    ]

    access_map = build_delegated_access_map(
        {"delegated_credentials": {"oauth": oauth}}
    )
    all_applications_view = next(
        resource
        for resource in access_map["resources"]
        if resource.get("resource") == "*"
    )
    assert all_applications_view["grant_union"] == sorted(DELEGABLE_PLATFORM_ROLES)
    assert {
        grant["grant"]: grant["delegable_roles"]
        for grant in access_map["grants"]
        if grant["grant"] in DELEGABLE_PLATFORM_ROLES
    }["kdcube:role:registered"] == DELEGABLE_PLATFORM_ROLES


def _consumer_agents() -> list[tuple[str, str, list]]:
    agents = []
    for bundle in (_deployment_descriptor().get("bundles") or {}).get("items") or []:
        surfaces = ((bundle.get("config") or {}).get("surfaces") or {}).get("as_consumer") or {}
        for agent_id, agent in (surfaces.get("agents") or {}).items():
            agents.append((bundle["id"], agent_id, list((agent or {}).get("tools") or [])))
    return agents


def test_default_agents_delegated_doors_ask_only_for_grants_the_catalog_allows() -> None:
    """Every default agent's delegated MCP door publishes against the default catalog.

    When an agent's descriptor is published, Connection Hub refuses a door
    whose ``scopes`` hold a grant its catalog row does not allow
    (``delegated resource grants invalid``), and the agent's application never
    becomes ready. A namespace's own grants come from the roster, per
    operation, never from ``scopes``. Each roster namespace must resolve to one
    catalog row that offers every operation the agent lists.
    """
    catalog = oauth_delegated_config_from_connections(
        {"delegated_credentials": {"oauth": _connection_hub_oauth()}}
    )
    checked: list[str] = []
    for bundle_id, agent_id, tools in _consumer_agents():
        doors = [
            tool for tool in tools
            if isinstance(tool, dict) and tool.get("kind") == "mcp" and tool.get("delegated")
        ]
        if not doors:
            continue
        where = f"{bundle_id} agent {agent_id}"
        for door in doors:
            row = catalog.card_selector_config(door["resource"])
            assert row is not None, f"{where}: door {door['name']!r} is not in the catalog"
            asked = set(door.get("claims") or door.get("scopes") or ())
            allowed = set(catalog.resource_grants(row.resource))
            assert asked <= allowed, (
                f"{where}: door {door['name']!r} asks for {sorted(asked - allowed)}, "
                f"which its catalog row does not allow (allowed: {sorted(allowed)})"
            )
            checked.append(f"{where} door {door['name']}")
        for roster in (tool for tool in tools if isinstance(tool, dict) and tool.get("kind") == "named_service"):
            for namespace, policy in (roster.get("namespaces") or {}).items():
                offering = [
                    offered[namespace]
                    for row in catalog.resources
                    if isinstance(row.named_services, dict)
                    for offered in [configured_named_service_operations(row.named_services)]
                    if namespace in offered
                ]
                assert len(offering) == 1, (
                    f"{where}: namespace {namespace!r} is offered by {len(offering)} catalog rows"
                )
                missing = set((policy or {}).get("allowed") or ()) - offering[0]
                assert not missing, f"{where}: namespace {namespace!r} does not offer {sorted(missing)}"
                checked.append(f"{where} namespace {namespace}")
    # The default install declares lg-react's door and its conv and mem namespaces.
    assert {
        "ported-langgraph-agents@2026-07-13 agent lg-react door named_services",
        "ported-langgraph-agents@2026-07-13 agent lg-react namespace conv",
        "ported-langgraph-agents@2026-07-13 agent lg-react namespace mem",
    } <= set(checked), checked


def test_every_provider_of_the_default_descriptor_asks_a_first_account_for_reading_only() -> None:
    bundles = _deployment_descriptor()["bundles"]["items"]
    hub = next(item for item in bundles if item.get("id") == "connection-hub@1-0")
    providers = hub["config"]["connections"]["delegated_to_kdcube"]["providers"]
    assert providers
    for name, provider in providers.items():
        claims = provider["claims"]
        first = [claim for claim, said in claims.items() if said.get("first_sign_in") is True]
        assert first, f"{name} can't be connected: no right is marked for a first account"
        for claim in first:
            words = f"{claim} {claims[claim]['label']} {claims[claim]['description']}".lower().replace(":", " ").split()
            assert not {"write", "send", "post", "publish", "edit", "create", "comment", "delete"} & set(words), claim
        for app in provider["connector_apps"].values():
            assert set(app["allowed_claims"]) <= set(claims), name
