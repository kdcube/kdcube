# SPDX-License-Identifier: MIT
"""The Docker Compose project a runtime runs as, passed explicitly on every compose call.

Without ``-p``, Compose names the project after the compose directory, so every all-in-one runtime on a host is
the project ``all_in_one_kdcube`` and every custom-UI runtime is ``custom-ui-managed-infra``. Two runtimes would
then share containers, networks and volumes. So every ``docker compose`` command the CLI runs is built here, and
always carries ``-p <project>`` (a test asserts that no other module spells ``docker compose`` itself).

Where the project name comes from, read from the runtime's ``config/.env`` (or an overlay written from it):

- ``KDCUBE_COMPOSE_PROJECT``: the recorded name. An instance records ``kdcube-<instance name>`` when it is
  provisioned. An existing runtime records its current name the first time ``init``, ``start`` or ``refresh``
  runs, so its containers keep their names (they are not recreated).
- otherwise the name Compose gave the runtime so far: ``custom-ui-managed-infra`` when ``KDCUBE_COMPOSE_MODE``
  selects that mode, else ``all_in_one_kdcube``.

An instance also records ``KDCUBE_INSTANCE`` (its name) and ``KDCUBE_IMAGE_TAG`` (its platform source identity,
so instances on one source share images and instances on different sources never overwrite each other's). An
existing runtime records neither: it keeps the host-wide lock and the ``:latest`` images.

These keys are the CLI's own host-side records, not platform configuration: no service reads them.
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Mapping, Optional, Sequence

PROJECT_KEY = "KDCUBE_COMPOSE_PROJECT"
INSTANCE_KEY = "KDCUBE_INSTANCE"
IMAGE_TAG_KEY = "KDCUBE_IMAGE_TAG"
COMPOSE_MODE_KEY = "KDCUBE_COMPOSE_MODE"

LEGACY_ALL_IN_ONE_PROJECT = "all_in_one_kdcube"
LEGACY_CUSTOM_UI_PROJECT = "custom-ui-managed-infra"
LEGACY_PROJECTS = (LEGACY_ALL_IN_ONE_PROJECT, LEGACY_CUSTOM_UI_PROJECT)
LEGACY_IMAGE_TAG = "latest"
INSTANCE_PROJECT_PREFIX = "kdcube-"
INSTANCE_LOCK_FILENAME = "cli-lock.json"

# Docker Compose project names: lowercase letters, digits, dashes and underscores, starting with a letter or digit.
_PROJECT_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
# Docker image tags: up to 128 characters of letters, digits, underscores, periods and dashes.
_IMAGE_TAG = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
_ASSIGNMENT = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")


class ComposeProjectError(ValueError):
    """A recorded project name or image tag that Docker would refuse."""


def read_env_values(env_file: Path, keys: Sequence[str]) -> dict[str, str]:
    """The named keys of a ``.env`` file (the last assignment wins); a missing file reads as empty."""
    wanted = set(keys)
    found: dict[str, str] = {}
    try:
        lines = Path(env_file).read_text(encoding="utf-8").splitlines()
    except (FileNotFoundError, NotADirectoryError):
        return found
    for line in lines:
        match = _ASSIGNMENT.match(line)
        if match and match.group(1) in wanted:
            value = match.group(2).strip()
            if " #" in value and not value.startswith(("'", '"')):
                value = value.split(" #", 1)[0].strip()
            found[match.group(1)] = value.strip("'\"")
    return found


def legacy_project_name(compose_mode: Optional[str]) -> str:
    """The name Compose has given a runtime with no recorded project: its compose directory's name."""
    return LEGACY_CUSTOM_UI_PROJECT if str(compose_mode or "").strip() == "custom-ui-managed-infra" \
        else LEGACY_ALL_IN_ONE_PROJECT


def validate_project_name(name: str) -> str:
    value = str(name or "").strip()
    if not _PROJECT_NAME.match(value):
        raise ComposeProjectError(
            f"Compose project name {value!r} is not valid: use lowercase letters, digits, dashes and underscores, "
            "starting with a letter or digit."
        )
    return value


def project_for_env(values: Mapping[str, str]) -> str:
    recorded = str(values.get(PROJECT_KEY) or "").strip()
    if recorded:
        return validate_project_name(recorded)
    return legacy_project_name(values.get(COMPOSE_MODE_KEY))


def compose_project(env_file: Path) -> str:
    """The compose project of the runtime whose ``.env`` (or overlay of it) is ``env_file``."""
    return project_for_env(read_env_values(env_file, (PROJECT_KEY, COMPOSE_MODE_KEY)))


def instance_name(env_file: Path) -> str:
    """The instance this runtime is, or ``""`` for a runtime that is not an instance."""
    return str(read_env_values(env_file, (INSTANCE_KEY,)).get(INSTANCE_KEY) or "").strip()


def image_tag(env_file: Path) -> str:
    """The tag of the images this runtime builds and runs: its instance's source tag, else ``latest``."""
    value = str(read_env_values(env_file, (IMAGE_TAG_KEY,)).get(IMAGE_TAG_KEY) or "").strip()
    return value or LEGACY_IMAGE_TAG


def compose_command(env_file: Path, *args: str, project: Optional[str] = None) -> list[str]:
    """``docker compose -p <project> --env-file <env_file> <args...>``: the only way the CLI calls Compose for one
    runtime. ``project`` overrides the recorded name (a lock written before the name was recorded)."""
    name = validate_project_name(project) if project else compose_project(env_file)
    return ["docker", "compose", "-p", name, "--env-file", str(env_file), *args]


def compose_host_command(*args: str) -> list[str]:
    """A compose command about the host, not about one runtime (``docker compose ls``)."""
    return ["docker", "compose", *args]


def instance_project_name(instance: str) -> str:
    return validate_project_name(f"{INSTANCE_PROJECT_PREFIX}{instance}")


def instance_image_tag(source_version: str) -> str:
    """A Docker tag for a platform source identity (``deployment_provenance``): ``git-<commit>`` for a clean
    commit, else the kind and a digest of the whole identity, so different sources never share a tag."""
    version = str(source_version or "").strip()
    if not version:
        raise ComposeProjectError("A platform source identity is required to tag an instance's images.")
    clean_git = re.fullmatch(r"git:([0-9a-f]{40})", version)
    if clean_git:
        return f"git-{clean_git.group(1)[:12]}"
    kind = re.sub(r"[^a-z0-9]+", "-", version.split(":", 1)[0].lower()).strip("-") or "source"
    tag = f"{kind}-{hashlib.sha256(version.encode('utf-8')).hexdigest()[:16]}"
    if not _IMAGE_TAG.match(tag):
        raise ComposeProjectError(f"Cannot derive an image tag from {version!r}.")
    return tag


def lock_file_for(env_file: Path, workdir: Path, default: Path) -> Path:
    """Where a runtime's CLI lock lives: an instance's under its own instance folder (the workdir's parent), so
    instances never wait for each other; any other runtime keeps the host-wide ``default`` lock."""
    if instance_name(env_file):
        return Path(workdir).expanduser().resolve().parent / INSTANCE_LOCK_FILENAME
    return Path(default)


def record_project(env_file: Path) -> str:
    """Record the runtime's current compose project name in its ``.env`` when it has none yet (an existing
    runtime: the name Compose already uses, so no container changes), and return the name."""
    from . import installer as installer_mod

    path = Path(env_file)
    values = read_env_values(path, (PROJECT_KEY, COMPOSE_MODE_KEY))
    name = project_for_env(values)
    if not str(values.get(PROJECT_KEY) or "").strip() and path.exists():
        env = installer_mod.load_env_file(path)
        installer_mod.update_env_value(env, PROJECT_KEY, name)
        installer_mod.save_env_file(env)
    return name


def record_instance(env_file: Path, *, instance: str, tag: str) -> None:
    """Record an instance's name, its compose project ``kdcube-<instance>`` and its image tag in its ``.env``."""
    from . import installer as installer_mod

    if not _IMAGE_TAG.match(str(tag or "")):
        raise ComposeProjectError(f"Image tag {tag!r} is not valid.")
    env = installer_mod.load_env_file(Path(env_file))
    installer_mod.update_env_value(env, INSTANCE_KEY, instance)
    installer_mod.update_env_value(env, PROJECT_KEY, instance_project_name(instance))
    installer_mod.update_env_value(env, IMAGE_TAG_KEY, tag)
    installer_mod.save_env_file(env)


__all__ = [
    "COMPOSE_MODE_KEY", "ComposeProjectError", "IMAGE_TAG_KEY", "INSTANCE_KEY", "LEGACY_PROJECTS", "PROJECT_KEY",
    "compose_command", "compose_host_command", "compose_project", "image_tag", "instance_image_tag", "instance_name",
    "instance_project_name", "legacy_project_name", "lock_file_for", "read_env_values", "record_instance",
    "record_project",
]
