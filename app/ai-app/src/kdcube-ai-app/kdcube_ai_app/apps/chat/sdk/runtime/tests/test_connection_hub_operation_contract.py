"""Every Connection Hub operation the platform calls is one the Hub serves.

The named-service client refuses an operation the provider spec does not
declare before the call reaches Connection Hub, so a name the platform invents
fails at runtime, not in either repository's own tests. These checks hold the
two sides together.
"""

from __future__ import annotations

import ast
import pathlib
import re

import pytest

from connection_hub.contract import CONNECTION_OPERATIONS, TRANSPORT_LOCAL, build_connection_operations
from kdcube_ai_app.apps.chat.sdk.runtime.agent_capability_control import connection_hub_operation

_PACKAGE_ROOT = pathlib.Path(__file__).resolve().parents[5]
_HUB_OPERATION = re.compile(r"^agent_(capability|grant)\.[a-z_]+$")


@pytest.mark.parametrize("kind", ["sync", "publish", "turn", "conversation"])
def test_each_call_kind_names_an_operation_the_hub_serves_locally(kind):
    operation = connection_hub_operation(kind)
    served = build_connection_operations(transports=(TRANSPORT_LOCAL,))
    assert operation in CONNECTION_OPERATIONS
    assert TRANSPORT_LOCAL in served[operation].transports


def test_the_platform_names_no_hub_operation_the_contract_lacks():
    named: dict[str, str] = {}
    for path in sorted(_PACKAGE_ROOT.rglob("*.py")):
        if "tests" in path.parts:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except SyntaxError:
            continue  # a template or fixture, never imported as platform code
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and _HUB_OPERATION.match(node.value):
                named.setdefault(node.value, str(path.relative_to(_PACKAGE_ROOT)))
    missing = {operation: where for operation, where in named.items() if operation not in CONNECTION_OPERATIONS}
    assert not missing, f"operations the Hub contract does not declare: {missing}"
