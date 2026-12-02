# SPDX-License-Identifier: MIT
"""Every docker compose command the CLI runs names its compose project, and existing runtimes keep theirs."""
from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from kdcube_cli import compose_project as cp

PACKAGE = Path(cp.__file__).resolve().parent


def _source_files() -> list[Path]:
    return sorted(path for path in PACKAGE.rglob("*.py") if "tests" not in path.relative_to(PACKAGE).parts)


def _spelled_compose_commands(path: Path) -> list[int]:
    """Lines where a list or tuple literal starts with the strings "docker", "compose"."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.List, ast.Tuple)) and len(node.elts) >= 2:
            first, second = node.elts[0], node.elts[1]
            if (isinstance(first, ast.Constant) and first.value == "docker"
                    and isinstance(second, ast.Constant) and second.value == "compose"):
                found.append(node.lineno)
    return found


def test_every_compose_command_in_the_cli_is_built_by_the_project_helper():
    offenders = {
        str(path.relative_to(PACKAGE)): lines
        for path in _source_files()
        if path.name != "compose_project.py" and (lines := _spelled_compose_commands(path))
    }
    assert offenders == {}, (
        "These modules spell `docker compose` themselves; build the command with compose_project.compose_command "
        f"so it carries -p <project>: {offenders}"
    )


def test_the_helper_is_used_across_the_cli():
    """The scan above would pass on a package that ran no compose at all; the call sites are still there."""
    users = [path for path in _source_files()
             if "compose_command(" in path.read_text(encoding="utf-8") and path.name != "compose_project.py"]
    assert len(users) >= 8, users


def _env(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config" / ".env"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.mark.parametrize(
    "text, expected",
    [
        ("", "all_in_one_kdcube"),
        ("KDCUBE_COMPOSE_MODE=all-in-one\n", "all_in_one_kdcube"),
        ("KDCUBE_COMPOSE_MODE=custom-ui-managed-infra\n", "custom-ui-managed-infra"),
        ("KDCUBE_COMPOSE_MODE='custom-ui-managed-infra'\n", "custom-ui-managed-infra"),
        ("KDCUBE_COMPOSE_MODE=custom-ui-managed-infra\nKDCUBE_COMPOSE_PROJECT=custom-ui-managed-infra\n",
         "custom-ui-managed-infra"),
        ("KDCUBE_COMPOSE_PROJECT=kdcube-trial-a\n", "kdcube-trial-a"),
        # Compose read COMPOSE_PROJECT_NAME from the env file the CLI loads before -p was passed, so a runtime that
        # set it has run under that name all along.
        ("KDCUBE_COMPOSE_MODE=all-in-one\nCOMPOSE_PROJECT_NAME=my-stack\n", "my-stack"),
        ("COMPOSE_PROJECT_NAME=my-stack\nKDCUBE_COMPOSE_PROJECT=kdcube-trial-a\n", "kdcube-trial-a"),
    ],
)
def test_a_runtime_without_a_record_keeps_the_name_compose_gave_it(tmp_path, text, expected):
    env_file = _env(tmp_path, text)
    command = cp.compose_command(env_file, "ps")
    assert command == ["docker", "compose", "-p", expected, "--env-file", str(env_file), "ps"]


def test_recording_an_existing_runtimes_name_writes_install_meta_and_never_env(tmp_path):
    """Services that load the whole config/.env (postgres-db, redis, kdcube-secrets) would be recreated by a new
    line there, so an existing runtime's name goes into install-meta.json."""
    env_file = _env(tmp_path, "KDCUBE_COMPOSE_MODE=custom-ui-managed-infra\nKDCUBE_UI_PORT=80\n")
    meta = env_file.parent / "install-meta.json"
    meta.write_text(json.dumps({"install_mode": "upstream", "tenant": "t"}), encoding="utf-8")
    env_before = env_file.read_bytes()
    assert cp.record_project(env_file) == "custom-ui-managed-infra"
    assert env_file.read_bytes() == env_before
    assert json.loads(meta.read_text()) == {"install_mode": "upstream", "tenant": "t",
                                            "compose_project": "custom-ui-managed-infra"}
    # A later change of compose mode does not silently rename the recorded project.
    env_file.write_text("KDCUBE_COMPOSE_MODE=all-in-one\nKDCUBE_UI_PORT=80\n", encoding="utf-8")
    assert cp.compose_project(env_file) == "custom-ui-managed-infra"
    assert cp.record_project(env_file) == "custom-ui-managed-infra"
    assert cp.instance_name(env_file) == "" and cp.image_tag(env_file) == "latest"


def test_an_existing_runtimes_compose_project_name_is_what_gets_recorded(tmp_path):
    env_file = _env(tmp_path, "KDCUBE_COMPOSE_MODE=all-in-one\nCOMPOSE_PROJECT_NAME=my-stack\n")
    meta = env_file.parent / "install-meta.json"
    meta.write_text("{}", encoding="utf-8")
    assert cp.record_project(env_file) == "my-stack"
    assert json.loads(meta.read_text()) == {"compose_project": "my-stack"}


def test_without_install_meta_nothing_is_written_and_the_mode_decides(tmp_path):
    env_file = _env(tmp_path, "KDCUBE_COMPOSE_MODE=all-in-one\n")
    assert cp.record_project(env_file) == "all_in_one_kdcube"
    assert sorted(path.name for path in env_file.parent.iterdir()) == [".env"]


def test_an_overlay_written_from_the_env_carries_the_same_project(tmp_path):
    env_file = _env(tmp_path, "KDCUBE_COMPOSE_PROJECT=kdcube-trial-a\nKDCUBE_INSTANCE=trial-a\n")
    overlay = tmp_path / "kdcube-env-overlay.env"
    overlay.write_text(env_file.read_text() + "SECRETS_TOKEN=x\n", encoding="utf-8")
    assert cp.compose_command(overlay, "up", "-d")[2:4] == ["-p", "kdcube-trial-a"]


def test_an_instance_records_its_name_project_and_image_tag(tmp_path):
    env_file = _env(tmp_path, "KDCUBE_COMPOSE_MODE=all-in-one\n")
    cp.record_instance(env_file, instance="trial-a", tag="git-0123456789ab")
    assert cp.compose_project(env_file) == "kdcube-trial-a"
    assert cp.instance_name(env_file) == "trial-a"
    assert cp.image_tag(env_file) == "git-0123456789ab"


def test_an_instance_takes_its_own_lock_and_an_existing_runtime_keeps_the_host_lock(tmp_path):
    host_lock = tmp_path / "home" / ".kdcube" / "cli-lock.json"
    legacy_workdir = tmp_path / "runtime" / "t__p"
    legacy_env = _env(legacy_workdir, "KDCUBE_COMPOSE_MODE=all-in-one\n")
    assert cp.lock_file_for(legacy_env, legacy_workdir, host_lock) == host_lock
    instance_workdir = tmp_path / "instances" / "trial-a" / "t__p"
    instance_env = _env(instance_workdir, "KDCUBE_INSTANCE=trial-a\nKDCUBE_COMPOSE_PROJECT=kdcube-trial-a\n")
    assert cp.lock_file_for(instance_env, instance_workdir, host_lock) == (
        tmp_path / "instances" / "trial-a" / "cli-lock.json").resolve()


def test_image_tags_name_the_source_and_differ_between_sources():
    commit = "0123456789abcdef0123456789abcdef01234567"
    assert cp.instance_image_tag(f"git:{commit}") == "git-0123456789ab"
    dirty = cp.instance_image_tag(f"git:{commit}+dirty:{'a' * 64}")
    other_dirty = cp.instance_image_tag(f"git:{commit}+dirty:{'b' * 64}")
    release = cp.instance_image_tag("release:kdcube@2026.12.01.1200")
    assert dirty.startswith("git-") and dirty != other_dirty
    assert release.startswith("release-")
    assert len({dirty, other_dirty, release, cp.instance_image_tag(f"git:{commit}")}) == 4
    with pytest.raises(cp.ComposeProjectError):
        cp.instance_image_tag("")


def test_a_recorded_name_docker_would_refuse_is_refused(tmp_path):
    env_file = _env(tmp_path, "KDCUBE_COMPOSE_PROJECT=Not Valid\n")
    with pytest.raises(cp.ComposeProjectError):
        cp.compose_command(env_file, "ps")
