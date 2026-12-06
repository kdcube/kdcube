# SPDX-License-Identifier: MIT
from __future__ import annotations

import subprocess
from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class DockerBuildStoragePolicy:
    # The cap is what keeps the cache bounded. `--min-free-space` is passed too, but some engines ignore it: on
    # Docker Desktop 28.4.0 (buildx v0.28.0-desktop.1) a prune with only `--min-free-space` above the free space
    # reclaimed nothing, while `--max-used-space` freed down to its cap. The cap counts the cache's private part
    # (what `docker system df` reports), not the layers it shares with images; 12GB left a 60GB Desktop disk with
    # 6.6GB free after a refresh, 8GB with 16GB.
    max_cache_size: str = "8GB"
    min_free_space: str = "8GB"
    legacy_cache_age: str = "24h"


DEFAULT_DOCKER_BUILD_STORAGE_POLICY = DockerBuildStoragePolicy()

# The compose project names KDCube's compose directories give its stacks (the directory names).
KDCUBE_COMPOSE_PROJECTS = ("all_in_one_kdcube", "custom-ui-managed-infra")

# The label on images KDCube builds with plain `docker build`, outside Compose (the code-execution image
# `py-code-exec`). Without it, the old copy a rebuild leaves dangling matched no scoped prune and stayed on the
# host, about 3 GB per platform build.
KDCUBE_BUILT_IMAGE_LABEL = "tech.kdcube.built-by=kdcube-cli"

DockerOutput = Callable[[list[str]], "str | None"]


def _docker_output_soft(command: list[str], timeout: float = 120) -> str | None:
    try:
        return subprocess.run(command, check=True, capture_output=True, text=True, timeout=timeout).stdout
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None


def image_id(image_ref: str, *, docker_output: DockerOutput = _docker_output_soft) -> str | None:
    """The full ID of the image ``image_ref`` names now, or None when there is none."""
    output = docker_output(["docker", "image", "inspect", "--format", "{{.Id}}", image_ref])
    value = (output or "").strip()
    return value or None


def remove_superseded_image(
    image_ref: str,
    previous_id: str | None,
    *,
    docker_output: DockerOutput = _docker_output_soft,
) -> str | None:
    """After a build moved ``image_ref`` to a new image, remove the image it named before.

    Only that one image, by the ID recorded before the build, and only when nothing names it any more: an image
    that still carries any tag is kept, and `docker image rm` without `--force` refuses while any container,
    running or stopped, uses it. Returns the removed ID, or None when nothing was removed.
    """
    if not previous_id:
        return None
    current_id = image_id(image_ref, docker_output=docker_output)
    if current_id is None or current_id == previous_id:
        return None
    tags = docker_output(["docker", "image", "inspect", "--format", "{{len .RepoTags}}", previous_id])
    if tags is None or tags.strip() != "0":
        return None
    if docker_output(["docker", "image", "rm", previous_id]) is None:
        return None
    return previous_id


def builder_cache_prune_command(
    help_text: str,
    *,
    policy: DockerBuildStoragePolicy = DEFAULT_DOCKER_BUILD_STORAGE_POLICY,
) -> tuple[str, ...]:
    """Select bounded cache cleanup flags supported by the local Docker CLI."""
    base = ("docker", "builder", "prune", "-f")
    help_text = str(help_text or "")
    if "--max-used-space" in help_text and "--min-free-space" in help_text:
        return (
            *base,
            "--max-used-space",
            policy.max_cache_size,
            "--min-free-space",
            policy.min_free_space,
        )
    if "--keep-storage" in help_text:
        return (*base, "--keep-storage", policy.max_cache_size)
    return (*base, "--filter", f"until={policy.legacy_cache_age}")


def build_storage_maintenance_commands(
    builder_help_text: str,
    *,
    policy: DockerBuildStoragePolicy = DEFAULT_DOCKER_BUILD_STORAGE_POLICY,
    include_build_cache: bool = True,
) -> tuple[tuple[str, ...], ...]:
    """Return the cleanup commands; named images and volumes remain untouched.

    The image prune is scoped to the dangling images KDCube's own builds left: Compose labels every image it builds
    with ``com.docker.compose.project``, and KDCube labels the images it builds outside Compose with
    ``KDCUBE_BUILT_IMAGE_LABEL``. A dangling image another project left on a shared host is never removed. BuildKit's cache carries no labels and cannot be scoped: its bounded prune runs only
    when ``include_build_cache`` is true, and ``kdcube start --no-docker-maintenance`` (which ``kdcube provision``
    always passes) skips this maintenance entirely.
    """
    commands: list[tuple[str, ...]] = [
        ("docker", "image", "prune", "-f", "--filter", f"label=com.docker.compose.project={project}")
        for project in KDCUBE_COMPOSE_PROJECTS
    ]
    commands.append(("docker", "image", "prune", "-f", "--filter", f"label={KDCUBE_BUILT_IMAGE_LABEL}"))
    if include_build_cache:
        commands.append(builder_cache_prune_command(builder_help_text, policy=policy))
    return tuple(commands)
