"""The servers that start git and page builds run under a process that collects what these leave behind."""

from pathlib import Path

import pytest
import yaml

DOCKER = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("setup", ["all_in_one_kdcube", "custom-ui-managed-infra"])
@pytest.mark.parametrize("service", ["chat-proc", "chat-ingress"])
def test_a_first_process_collects_ended_helpers(setup, service):
    services = yaml.safe_load((DOCKER / setup / "docker-compose.yaml").read_text(encoding="utf-8"))["services"]
    assert services[service].get("init") is True
