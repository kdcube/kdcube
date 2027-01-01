# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""What the general interface can do for a service, the tool surface can too, or it says why not.

Each action's tool, or the reason why it has none, stands in ``productivity_table.py``. Here stand only the operations that
are no action. A new one in the deployment's settings fails here until it has a tool. So the two never drift apart.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml

from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import load_dynamic_module_for_path

HERE = Path(__file__).resolve()
SETTINGS = next(up / "deployment" / "bundles.yaml" for up in HERE.parents if (up / "deployment" / "bundles.yaml").is_file())

# These explain the interface itself. A tool of its own has its description and its form.
OURS = {"provider.about", "provider.capabilities", "object.schema"}

TOOLS = {
    "slack": {"object.list": ["slack_channels"], "object.search": ["slack_search"], "object.get": ["slack_history", "slack_file"]},
    "mail": {"object.list": ["mail_accounts"], "object.search": ["mail_search"], "object.get": ["mail_get"]},
    "docs": {
        "object.list": ["docs_search"], "object.search": ["docs_search"], "object.get": ["docs_get"], "object.upsert": ["docs_create"],
        "object.delete": ["docs_delete_comment"],
    },
    "sheets": {
        "object.list": ["sheets_search"], "object.search": ["sheets_search"], "object.get": ["sheets_describe", "sheets_read"],
        "object.upsert": ["sheets_create_spreadsheet"], "object.delete": ["sheets_delete_tab"],
    },
    "linkedin": {"object.list": ["linkedin_accounts"], "object.get": ["linkedin_profile"]},
}
ACTION = "object.action."


def _general() -> dict[str, set[str]]:
    """Service -> each action that any entry of the settings allows for it."""
    found: dict[str, set[str]] = {service: set() for service in TOOLS}

    def walk(node):
        if isinstance(node, dict):
            for name, service in (node.get("namespaces") or {}).items() if isinstance(node.get("namespaces"), dict) else ():
                for tool in ((service or {}).get("tools") or {}).values() if name in found else ():
                    inner = (tool or {}).get("operations") or {}
                    found[name] |= set(inner) or {one for one in [(tool or {}).get("operation")] if one}
            for one in node.values():
                walk(one)
        elif isinstance(node, list):
            for one in node:
                walk(one)
    walk(yaml.safe_load(SETTINGS.read_text(encoding="utf-8")))
    return found


def _surface():
    _name, module = load_dynamic_module_for_path(HERE.parents[1] / "surfaces" / "mcp" / "productivity.py")
    return module, sys.modules[module.table_tools.__module__]


@pytest.mark.parametrize("service", sorted(TOOLS))
def test_each_operation_has_a_tool_or_a_reason(service):
    module, table = _surface()
    general, has = _general()[service], TOOLS[service]
    assert general, "the settings name no action of this service any more"
    actions = {one.removeprefix(ACTION) for one in general if one.startswith(ACTION)}
    assert actions <= set(table.TABLES[service][0]["actions"]), "the settings name an action that the service doesn't have"
    assert {one for one in actions if table.tool_name(service, one) not in module.PRODUCTIVITY_TOOLS} <= {
        action for of, action in table.LEFT_OUT if of == service}, "neither a tool nor a reason"
    assert {one for one in general if not one.startswith(ACTION)} - OURS == set(has), "an operation without a tool, or one that is gone"
    assert {f"productivity_{tool}" for tools in has.values() for tool in tools} <= set(module.PRODUCTIVITY_TOOLS)
