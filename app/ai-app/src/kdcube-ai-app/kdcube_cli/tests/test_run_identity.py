"""W53: a Linux all-in-one install runs its containers as the host user when that user is not uid 1000."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml

from kdcube_cli import installer

DOCKER = Path(__file__).resolve().parents[4] / "deployment" / "docker"
COMPOSE_FILES = [DOCKER / "all_in_one_kdcube" / "docker-compose.yaml",
                 DOCKER / "custom-ui-managed-infra" / "docker-compose.yaml"]
ENTRYPOINTS = [DOCKER / "all_in_one_kdcube" / "docker-entrypoint.sh",
               DOCKER / "custom-ui-managed-infra" / "docker-entrypoint.sh"]


@pytest.mark.parametrize("platform,uid,expected", [
    ("linux", 1101, {"KDCUBE_RUN_UID": "1101", "KDCUBE_RUN_GID": "1200", "KDCUBE_RUN_HOME": "/tmp"}),
    ("linux", 1000, {}),     # the images' appuser: unchanged
    ("linux", 0, {}),        # root: unchanged
    ("darwin", 501, {}),     # Docker Desktop maps ownership: unchanged
])
def test_the_run_identity_is_set_only_for_a_non_1000_non_root_linux_user(platform, uid, expected):
    assert installer.run_identity_environment(platform=platform, uid=uid, gid=1200) == expected


def _config(tmp_path, env_text):
    config = tmp_path / "config"
    config.mkdir()
    (config / "assembly.yaml").write_text(yaml.safe_dump({"secrets": {"provider": "secrets-file"},
                                                          "auth": {"type": "simple"}}))
    (config / ".env").write_text(env_text)
    return config


def _env(config):
    return installer.load_env_file(config / ".env").entries


def test_start_preparation_writes_the_host_ids_into_the_env_and_the_overlay(tmp_path, monkeypatch):
    config = _config(tmp_path, "KDCUBE_CONFIG_DIR=/x\n")
    monkeypatch.setattr(installer, "run_identity_environment",
                        lambda: {"KDCUBE_RUN_UID": "1101", "KDCUBE_RUN_GID": "1200", "KDCUBE_RUN_HOME": "/tmp"})
    installer.prepare_runtime_secrets(config)
    entries = _env(config)
    assert entries["KDCUBE_RUN_UID"][1] == "1101" and entries["KDCUBE_RUN_GID"][1] == "1200"
    assert entries["KDCUBE_CONFIG_DIR"][1] == "/x"
    overlay = installer.write_env_overlay(config / ".env", {})
    try:
        assert installer.load_env_file(overlay).entries["KDCUBE_RUN_UID"][1] == "1101"
    finally:
        overlay.unlink()


def test_a_stale_run_identity_is_removed_when_the_user_is_1000(tmp_path, monkeypatch):
    """A workdir started by uid 1101 and then by uid 1000 (or copied to a Mac) runs as the default again."""
    config = _config(tmp_path, "KDCUBE_RUN_UID=1101\nKDCUBE_RUN_GID=1200\nKDCUBE_RUN_HOME=/tmp\nOTHER=1\n")
    monkeypatch.setattr(installer, "run_identity_environment", lambda: {})
    installer.prepare_runtime_secrets(config)
    entries = _env(config)
    assert not set(installer.RUN_IDENTITY_KEYS) & set(entries) and entries["OTHER"][1] == "1"


def _services(path):
    return yaml.safe_load(path.read_text())["services"]


@pytest.mark.parametrize("path", COMPOSE_FILES, ids=lambda p: p.parent.name)
def test_compose_runs_the_appuser_services_as_the_run_uid_with_1000_as_default(path):
    services = _services(path)
    for name in ("chat-ingress", "metrics", "postgres-setup"):
        assert services[name]["user"] == "${KDCUBE_RUN_UID:-1000}:${KDCUBE_RUN_GID:-1000}", name
        assert "HOME=${KDCUBE_RUN_HOME:-/home/appuser}" in services[name]["environment"], name
    proc_env = services["chat-proc"]["environment"]
    assert "KDCUBE_RUN_UID=${KDCUBE_RUN_UID:-}" in proc_env and "KDCUBE_RUN_GID=${KDCUBE_RUN_GID:-}" in proc_env
    assert "user" not in services["chat-proc"]  # its root entrypoint re-maps appuser and drops privileges
    for name in ("kdcube-secrets", "chat-ingress", "chat-proc"):
        owner = [item for item in services[name]["environment"] if item.startswith("KDCUBE_SECRETS_OWNER_UID=")]
        assert owner == ["KDCUBE_SECRETS_OWNER_UID=${KDCUBE_SECRETS_OWNER_UID:-${KDCUBE_RUN_UID:-1000}}"], name


@pytest.mark.parametrize("path", ENTRYPOINTS, ids=lambda p: p.parent.name)
def test_the_chat_proc_entrypoint_remaps_appuser_before_it_drops_privileges(path, tmp_path):
    """Run the entrypoint's re-map with stub id/groupmod/usermod and no-op later steps; check what it calls."""
    text = path.read_text()
    start = text.index("APPUSER_UID=1000\n")
    end = text.index('echo "[entrypoint] Starting Docker-in-Docker setup..."')
    remap = text[start:end]
    assert text.index("usermod -o -u") < text.index("ownership_repair") < text.index('exec gosu "$APPUSER"')
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls"
    for tool, body in (("id", 'echo 1000'), ("groupmod", f'echo "groupmod $*" >> {calls}'),
                       ("usermod", f'echo "usermod $*" >> {calls}')):
        (bin_dir / tool).write_text(f"#!/bin/sh\n{body}\n")
        (bin_dir / tool).chmod(0o755)
    script = tmp_path / "remap.sh"
    script.write_text(f'set -e\nAPPUSER=appuser\n{remap}\necho "UID=$APPUSER_UID"\n')

    def run(**env):
        calls.unlink(missing_ok=True)
        result = subprocess.run(["bash", str(script)], capture_output=True, text=True, check=True,
                                env={"PATH": f"{bin_dir}:{os.environ['PATH']}", **env})
        return result.stdout, calls.read_text() if calls.exists() else ""

    out, called = run(KDCUBE_RUN_UID="1101", KDCUBE_RUN_GID="1200")
    assert "UID=1101" in out and called == "groupmod -o -g 1200 appuser\nusermod -o -u 1101 appuser\n"
    out, called = run()
    assert "UID=1000" in out and called == ""
    out, called = run(KDCUBE_RUN_UID="1101; rm -rf /", KDCUBE_RUN_GID="abc")  # not numeric: ignored
    assert "UID=1000" in out and called == ""
