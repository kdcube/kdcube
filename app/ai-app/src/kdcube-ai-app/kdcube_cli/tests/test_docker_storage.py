from kdcube_cli import cli as cli_mod
from kdcube_cli.docker_storage import (
    DockerBuildStoragePolicy,
    build_storage_maintenance_commands,
    builder_cache_prune_command,
)

SCOPED_IMAGE_PRUNES = (
    ("docker", "image", "prune", "-f", "--filter", "label=com.docker.compose.project=all_in_one_kdcube"),
    ("docker", "image", "prune", "-f", "--filter", "label=com.docker.compose.project=custom-ui-managed-infra"),
    # the images KDCube builds outside Compose (py-code-exec)
    ("docker", "image", "prune", "-f", "--filter", "label=tech.kdcube.built-by=kdcube-cli"),
)


def test_modern_builder_cleanup_bounds_cache_and_reserves_free_space():
    command = builder_cache_prune_command(
        "--max-used-space bytes\n--min-free-space bytes\n--reserved-space bytes",
    )

    assert command == (
        "docker",
        "builder",
        "prune",
        "-f",
        "--max-used-space",
        "8GB",
        "--min-free-space",
        "8GB",
    )


def test_the_cache_cap_alone_bounds_the_cache():
    """Docker Desktop 28.4.0 ignores `--min-free-space`, so the cap must be low enough on its own: a refresh's
    prune with a 12GB cap reclaimed nothing on a 60GB Desktop disk with 6.6GB free, an 8GB cap freed 10GB."""
    command = builder_cache_prune_command("--max-used-space bytes\n--min-free-space bytes")
    cap = command[command.index("--max-used-space") + 1]
    assert cap == "8GB"
    assert DockerBuildStoragePolicy().max_cache_size == cap


def test_legacy_builder_cleanup_uses_supported_storage_limit():
    command = builder_cache_prune_command("--keep-storage bytes")

    assert command == (
        "docker",
        "builder",
        "prune",
        "-f",
        "--keep-storage",
        "8GB",
    )


def test_old_builder_cleanup_expires_stale_cache():
    command = builder_cache_prune_command(
        "Usage: docker builder prune",
        policy=DockerBuildStoragePolicy(legacy_cache_age="36h"),
    )

    assert command == (
        "docker",
        "builder",
        "prune",
        "-f",
        "--filter",
        "until=36h",
    )


def test_build_cleanup_never_prunes_named_images_or_volumes():
    commands = build_storage_maintenance_commands(
        "--max-used-space bytes\n--min-free-space bytes",
    )

    assert commands[:3] == SCOPED_IMAGE_PRUNES
    flattened = " ".join(part for command in commands for part in command)
    assert " volume " not in f" {flattened} "
    assert "--all" not in flattened


def test_build_storage_maintenance_reports_concise_results(monkeypatch):
    calls = []
    monkeypatch.setattr(
        cli_mod,
        "_docker_output_soft",
        lambda command, *, timeout: "--max-used-space\n--min-free-space\n",
    )

    def fake_output(command, *, timeout):
        calls.append((tuple(command), timeout))
        return "deleted: sha256:old\nTotal reclaimed space: 4.2GB\n"

    monkeypatch.setattr(cli_mod, "_docker_output", fake_output)
    console = cli_mod.Console(
        file=cli_mod.io.StringIO(), force_terminal=False, width=500
    )

    cli_mod._maintain_docker_build_storage(console, phase="after")

    assert [call[0] for call in calls] == [
        *SCOPED_IMAGE_PRUNES,
        (
            "docker",
            "builder",
            "prune",
            "-f",
            "--max-used-space",
            "8GB",
            "--min-free-space",
            "8GB",
        ),
    ]
    output = console.file.getvalue()
    assert "deleted: sha256:old" not in output
    assert output.count("Total reclaimed space: 4.2GB") == 4


def test_the_image_prune_is_always_scoped_to_kdcube_compose_projects():
    """An unscoped `docker image prune -f` removed 62 dangling images of another project on a shared
    host. Every image prune now carries a KDCube compose-project label filter."""
    for include_build_cache in (True, False):
        commands = build_storage_maintenance_commands("--keep-storage", include_build_cache=include_build_cache)
        image_prunes = [command for command in commands if command[:3] == ("docker", "image", "prune")]
        assert tuple(image_prunes) == SCOPED_IMAGE_PRUNES
    assert not any(
        command[:2] == ("docker", "builder")
        for command in build_storage_maintenance_commands("--keep-storage", include_build_cache=False)
    )
