"""P11: no Data Bus setting is read from the environment.

An operator changes how long durable entries are kept in the deployment's
descriptor, ``platform.services.proc.service.data_bus.message_retention_seconds``
(and the ``ingress`` block for what ingress reads); setting
``DATA_BUS_MESSAGE_RETENTION_SECONDS`` in a container changes nothing. The
defaults stay as they are (six hours).

Excluded from the static scan, and why:

- ``size_report.py``: its command-line ``--redis-url-env`` argument names the
  variable that holds the Redis URL for an operator's one-off report; it is a
  CLI tool, not a setting of the running bus.
- ``worker.py``: ``os.getenv("INSTANCE_ID")``, the process identity every
  service shares, used only to name the consumer; not a Data Bus setting.
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

import kdcube_ai_app
from kdcube_ai_app.apps.chat.sdk.runtime.tests.data_bus.two_lanes_support import services

PACKAGE = Path(kdcube_ai_app.__file__).resolve().parent
SCANNED = (
    PACKAGE / "apps/chat/sdk/runtime/data_bus",
    PACKAGE / "apps/chat/ingress/socketio/data_bus",
)


def _excluded(path: Path, node: ast.Call) -> bool:
    name = path.name
    first = node.args[0] if node.args else None
    if name == "size_report.py":
        return (isinstance(first, ast.Attribute) and isinstance(first.value, ast.Name)
                and first.value.id == "args" and first.attr == "redis_url_env")
    if name == "worker.py":
        return isinstance(first, ast.Constant) and first.value == "INSTANCE_ID"
    return False


def _environment_reads(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(), filename=str(path))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "os":
            for alias in node.names:
                if alias.name in {"getenv", "environ", "getenvb", "environb"}:
                    found.append(f"{path.name}:{node.lineno} from os import {alias.name}")
        if isinstance(node, ast.Call):
            func = node.func
            is_getenv = (isinstance(func, ast.Attribute) and func.attr in {"getenv", "getenvb"}
                         and isinstance(func.value, ast.Name) and func.value.id == "os")
            if is_getenv and not _excluded(path, node):
                found.append(f"{path.name}:{node.lineno} os.{func.attr}")
        if (isinstance(node, ast.Attribute) and node.attr in {"environ", "environb"}
                and isinstance(node.value, ast.Name) and node.value.id == "os"):
            found.append(f"{path.name}:{node.lineno} os.{node.attr}")
    return found


def test_p11_no_data_bus_module_reads_the_environment():
    """P11: a static scan of the Data Bus runtime finds no environment read (two listed exclusions)."""
    found = []
    for folder in SCANNED:
        for path in sorted(folder.glob("*.py")):
            found.extend(_environment_reads(path))
    assert found == [], "Data Bus settings come from the descriptor only:\n" + "\n".join(found)


def test_p11_the_scan_catches_an_environment_read(tmp_path):
    """Negative control: the scan above is not blind."""
    sample = tmp_path / "stream.py"
    sample.write_text('import os\nA = os.getenv("DATA_BUS_X", "1")\nB = os.environ.get("Y")\n')
    assert len(_environment_reads(sample)) == 2


_PROBE = """
import json
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.stream import RedisDataBusStream
stream = RedisDataBusStream(object(), tenant="t", project="p", bundle_id="b@1")
print(json.dumps({"retention_ms": stream.message_retention_ms}))
"""


def _retention_ms(tmp_path: Path, *, component: str, tree: dict | None, environment: dict[str, str]) -> int:
    path = tmp_path / f"assembly-{component}-{len(environment)}.yaml"
    path.write_text(yaml.safe_dump(tree or {}))
    env = {key: value for key, value in os.environ.items() if not key.startswith("DATA_BUS_")}
    env.update(environment)
    env.update(ASSEMBLY_YAML_DESCRIPTOR_PATH=str(path), GATEWAY_COMPONENT=component,
               PYTHONDONTWRITEBYTECODE="1")
    env.pop("PLATFORM_DESCRIPTORS_DIR", None)
    result = subprocess.run([sys.executable, "-c", _PROBE], env=env, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr[-2000:]
    return json.loads(result.stdout.strip().splitlines()[-1])["retention_ms"]


@pytest.mark.parametrize("component", ["proc", "ingress"])
def test_p11_retention_comes_from_the_descriptor_and_never_the_environment(tmp_path, component):
    """P11: the descriptor value sets the retention; DATA_BUS_MESSAGE_RETENTION_SECONDS changes nothing."""
    configured = services(**{component: {"data_bus": {"message_retention_seconds": 600}}})
    assert _retention_ms(tmp_path, component=component, tree=configured,
                         environment={"DATA_BUS_MESSAGE_RETENTION_SECONDS": "120"}) == 600_000
    assert _retention_ms(tmp_path, component=component, tree=None,
                         environment={"DATA_BUS_MESSAGE_RETENTION_SECONDS": "120"}) == 21_600_000, \
        "with no descriptor value the six-hour default holds, whatever the environment says"
