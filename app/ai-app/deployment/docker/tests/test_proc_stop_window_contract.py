"""chat-proc's container stop window matches the one its graceful shutdown is sized for.

proc reads PROC_CONTAINER_STOP_TIMEOUT_SEC (default 120 s, the ECS task's stopTimeout) and gives uvicorn's graceful
shutdown 10 s less. A compose service without stop_grace_period is killed 10 s after SIGTERM, so proc's shutdown
(its drain, the Data Bus handing its unfinished messages back) was cut short on every local stop and refresh.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

DOCKER_ROOT = Path(__file__).resolve().parents[1]
AI_APP_ROOT = DOCKER_ROOT.parents[1]
PROC_WEB_APP = AI_APP_ROOT / "src" / "kdcube-ai-app" / "kdcube_ai_app" / "apps" / "chat" / "proc" / "web_app.py"
COMPOSE_FILES = sorted(DOCKER_ROOT.glob("*/docker-compose.yaml"))


def _proc_default_stop_timeout() -> int:
    source = PROC_WEB_APP.read_text(encoding="utf-8")
    found = re.findall(r'os\.getenv\("PROC_CONTAINER_STOP_TIMEOUT_SEC", "(\d+)"\)', source)
    assert len(found) == 1, found
    return int(found[0])


def _seconds(value: object) -> int:
    match = re.fullmatch(r"(\d+)s", str(value).strip())
    assert match, f"stop_grace_period must be whole seconds like 120s, got {value!r}"
    return int(match.group(1))


def _compose_files_with_chat_proc() -> list[Path]:
    return [path for path in COMPOSE_FILES
            if "chat-proc" in ((yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("services") or {})]


def test_there_are_compose_files_with_chat_proc():
    assert _compose_files_with_chat_proc()


@pytest.mark.parametrize("compose", _compose_files_with_chat_proc(), ids=lambda path: path.parent.name)
def test_chat_proc_stop_grace_period_is_the_stop_window_proc_assumes(compose: Path):
    service = yaml.safe_load(compose.read_text(encoding="utf-8"))["services"]["chat-proc"]
    assert "stop_grace_period" in service, f"{compose}: chat-proc would be killed 10 s after SIGTERM"
    assert _seconds(service["stop_grace_period"]) == _proc_default_stop_timeout()


@pytest.mark.parametrize("env_file", sorted(DOCKER_ROOT.glob("*/sample_env/.env.proc")),
                         ids=lambda path: path.parents[1].name)
def test_a_sample_proc_env_that_names_the_stop_window_names_the_same_one(env_file: Path):
    values = re.findall(r"^PROC_CONTAINER_STOP_TIMEOUT_SEC=(\d+)\s*$", env_file.read_text(encoding="utf-8"),
                        flags=re.MULTILINE)
    for value in values:
        assert int(value) == _proc_default_stop_timeout()
