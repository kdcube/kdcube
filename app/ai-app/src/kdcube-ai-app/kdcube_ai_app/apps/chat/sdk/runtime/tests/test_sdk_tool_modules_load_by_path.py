# SPDX-License-Identifier: MIT

"""
Every SDK tool or event-source module must load from its file path without copying its siblings.

The tool subsystem (and the event subsystem, for event sources) resolves a spec's dotted ``module`` to its file and loads
that file as a dynamic module (``load_dynamic_module_for_path``) inside a
synthetic package. A relative import in such a module then loads a second copy
of the sibling module, with its own module state: ContextVars, caches,
registries. Found when ``named_services_providers.tools`` imported ``.client_tools``
relatively, so the per-turn capability deny that BaseWorkflow sets on the
canonical module never reached tool dispatch, and a service the user switched
off still answered. SDK code uses absolute imports only; this pins it for the
modules that are loaded this way.
"""

import importlib
import pathlib
import sys

import pytest

from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import load_dynamic_module_for_path

SDK_ROOT = pathlib.Path(__file__).resolve().parents[2]

# The SDK modules that tool specs name as ``module``, plus every ``*_tools.py``
# in the SDK's tools package.
NAMED_TOOL_MODULES = (
    "kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers.tools",
    "kdcube_ai_app.apps.chat.sdk.integrations.google.gmail_tools",
    "kdcube_ai_app.apps.chat.sdk.integrations.slack.tools",
)


def _tool_modules():
    from kdcube_ai_app.apps.chat.sdk.solutions.canvas.events.defaults import DEFAULT_CANVAS_EVENT_SOURCE_SPECS

    found = set(NAMED_TOOL_MODULES)
    # The SDK's default event sources, which the event subsystem loads by path.
    found.update(str(spec["module"]) for spec in DEFAULT_CANVAS_EVENT_SOURCE_SPECS)
    for path in sorted((SDK_ROOT / "tools").glob("*_tools.py")):
        found.add(f"kdcube_ai_app.apps.chat.sdk.tools.{path.stem}")
    return sorted(found)


@pytest.mark.parametrize("module_name", _tool_modules())
def test_a_tool_module_loaded_by_path_loads_no_copy_of_a_sibling(module_name):
    try:
        canonical = importlib.import_module(module_name)
    except ImportError as error:  # an optional integration's dependency is absent here
        pytest.skip(f"{module_name} is not importable here: {error}")
    before = set(sys.modules)
    dyn_name, _loaded = load_dynamic_module_for_path(canonical.__file__)
    added = set(sys.modules) - before
    try:
        root = dyn_name.split(".", 1)[0]
        copies = sorted(
            name
            for name in added
            if name != dyn_name
            and (name == root or name.startswith(root + "."))
            and getattr(sys.modules[name], "__file__", None)
        )
        assert copies == [], f"{module_name} loaded by path also copied {copies}: use absolute imports"
    finally:
        for name in added:
            sys.modules.pop(name, None)
