# SPDX-License-Identifier: MIT
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class DockerBuildStoragePolicy:
    max_cache_size: str = "12GB"
    min_free_space: str = "8GB"
    legacy_cache_age: str = "24h"


DEFAULT_DOCKER_BUILD_STORAGE_POLICY = DockerBuildStoragePolicy()

# The compose project names KDCube's compose directories give its stacks (the directory names).
KDCUBE_COMPOSE_PROJECTS = ("all_in_one_kdcube", "custom-ui-managed-infra")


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

    The image prune is scoped to the dangling images KDCube's own compose projects built (Compose labels every
    image it builds with ``com.docker.compose.project``), so a dangling image another project left on a shared
    host is never removed. BuildKit's cache carries no labels and cannot be scoped: its bounded prune runs only
    when ``include_build_cache`` is true, and ``kdcube start --no-docker-maintenance`` (which ``kdcube provision``
    always passes) skips this maintenance entirely.
    """
    commands: list[tuple[str, ...]] = [
        ("docker", "image", "prune", "-f", "--filter", f"label=com.docker.compose.project={project}")
        for project in KDCUBE_COMPOSE_PROJECTS
    ]
    if include_build_cache:
        commands.append(builder_cache_prune_command(builder_help_text, policy=policy))
    return tuple(commands)
