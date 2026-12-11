# SPDX-License-Identifier: MIT
"""`kdcube refresh --build` must not leave the runtime down on a receipt check.

A refresh stopped the stack, built every image, then failed its deployment
source receipt ("no image reference for built service(s): proxylogin") and
ended without starting the stack. Two faults: the receipt read the compose
config without the proxylogin profile, and a receipt failure skipped the start.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console

from kdcube_cli import cli
from kdcube_cli import deployment_provenance as provenance


def _profiled_compose_config(**kwargs):
    # Like `docker compose config`: a service behind a profile is left out
    # unless that profile is enabled.
    services = {
        name: {"build": ".", "image": f"kdcube-{name}:latest"}
        for name in (
            "chat-ingress", "chat-proc", "metrics", "web-proxy",
            "postgres-setup", "kdcube-secrets", "web-ui",
        )
    }
    if "proxylogin" in tuple(kwargs.get("profile_args") or ()):
        services["proxylogin"] = {"build": ".", "image": "proxylogin:latest"}
    return {"services": services}


def test_the_build_receipt_reads_the_proxylogin_profile(monkeypatch, tmp_path: Path) -> None:
    docker_dir = tmp_path / "custom-ui-managed-infra"
    docker_dir.mkdir()
    (tmp_path / ".env").write_text("", encoding="utf-8")
    monkeypatch.setattr(
        cli, "_build_paths_for_repo",
        lambda repo_root, workdir: SimpleNamespace(docker_dir=docker_dir, config_dir=tmp_path),
    )
    monkeypatch.setattr(cli, "_ensure_docker_responsive", lambda: None)
    monkeypatch.setattr(cli.installer_mod, "load_env_file", lambda path: SimpleNamespace(entries={}))
    monkeypatch.setattr(cli.installer_mod, "missing_build_keys", lambda env: [])
    monkeypatch.setattr(cli, "_maintain_docker_build_storage", lambda console, phase: None)
    built: list[list[str]] = []
    monkeypatch.setattr(cli, "_run_compose", lambda console, command, cwd: built.append(list(command)))
    monkeypatch.setattr(provenance, "_compose_configuration", _profiled_compose_config)
    monkeypatch.setattr(provenance, "platform_source_identity", lambda _root: {"mode": "git", "version": "git:abc"})
    monkeypatch.setattr(
        provenance, "_inspect_image_id",
        lambda reference, strict=True: "sha256:" + reference.split(":")[0],
    )

    cli.build_compose_images(Console(quiet=True), repo_root=tmp_path, workdir=tmp_path)

    assert "proxylogin" in built[0]
    receipt = provenance.load_image_receipts(tmp_path)
    assert "proxylogin" in receipt["latest_services"]


def test_a_receipt_failure_still_starts_the_stack_and_exits_non_zero(tmp_path: Path) -> None:
    started: list[bool] = []

    def build() -> None:
        raise cli.ImageReceiptError(
            "Docker images were built, but their deployment source receipt failed: boom"
        )

    with pytest.raises(SystemExit) as raised:
        cli._build_and_restart(
            Console(quiet=True), build=build, start=lambda: started.append(True), workdir=tmp_path,
        )

    assert started == [True]
    assert "receipt failed: boom" in str(raised.value)
    assert "The stack was started on the new images." in str(raised.value)


def test_a_receipt_failure_with_no_restart_says_the_stack_was_not_started(tmp_path: Path) -> None:
    def build() -> None:
        raise cli.ImageReceiptError("receipt failed")

    with pytest.raises(SystemExit) as raised:
        cli._build_and_restart(Console(quiet=True), build=build, start=None, workdir=tmp_path)

    assert "not started (--no-restart)" in str(raised.value)


def test_a_failed_build_is_not_started_over(tmp_path: Path) -> None:
    # Only a receipt failure after a good build restarts; a build that failed
    # raises as before.
    started: list[bool] = []

    def build() -> None:
        raise SystemExit("Command failed: docker compose build")

    with pytest.raises(SystemExit, match="docker compose build"):
        cli._build_and_restart(
            Console(quiet=True), build=build, start=lambda: started.append(True), workdir=tmp_path,
        )
    assert started == []


def test_a_clean_refresh_builds_then_starts(tmp_path: Path) -> None:
    steps: list[str] = []
    cli._build_and_restart(
        Console(quiet=True),
        build=lambda: steps.append("build"),
        start=lambda: steps.append("start"),
        workdir=tmp_path,
    )
    assert steps == ["build", "start"]


def test_a_failed_start_after_a_receipt_failure_names_both(tmp_path: Path) -> None:
    def build() -> None:
        raise cli.ImageReceiptError("receipt failed: boom")

    def start() -> None:
        raise SystemExit("compose up failed")

    with pytest.raises(SystemExit) as raised:
        cli._build_and_restart(Console(quiet=True), build=build, start=start, workdir=tmp_path)

    assert "receipt failed: boom" in str(raised.value)
    assert "compose up failed" in str(raised.value)


# `kdcube refresh --build` builds before it stops: the running stack serves
# through the whole image build, and the outage is the swap alone. A refresh
# that stopped first kept a shared runtime down for the entire build.


def test_a_refresh_builds_before_it_stops_the_running_stack(tmp_path: Path) -> None:
    steps: list[str] = []
    cli._build_and_restart(
        Console(quiet=True),
        build=lambda: steps.append("build"),
        stop=lambda: steps.append("stop"),
        start=lambda: steps.append("start"),
        workdir=tmp_path,
    )
    assert steps == ["build", "stop", "start"]


def test_a_failed_build_leaves_the_running_stack_untouched(tmp_path: Path) -> None:
    steps: list[str] = []

    def build() -> None:
        raise SystemExit("Command failed: docker compose build")

    with pytest.raises(SystemExit, match="docker compose build"):
        cli._build_and_restart(
            Console(quiet=True),
            build=build,
            stop=lambda: steps.append("stop"),
            start=lambda: steps.append("start"),
            workdir=tmp_path,
        )
    assert steps == []


def test_a_receipt_failure_still_swaps_to_the_built_images(tmp_path: Path) -> None:
    steps: list[str] = []

    def build() -> None:
        raise cli.ImageReceiptError("receipt failed: boom")

    with pytest.raises(SystemExit, match="started on the new images"):
        cli._build_and_restart(
            Console(quiet=True),
            build=build,
            stop=lambda: steps.append("stop"),
            start=lambda: steps.append("start"),
            workdir=tmp_path,
        )
    assert steps == ["stop", "start"]


def test_a_failed_stop_after_a_receipt_failure_names_both(tmp_path: Path) -> None:
    def build() -> None:
        raise cli.ImageReceiptError("receipt failed: boom")

    def stop() -> None:
        raise SystemExit("compose stop failed")

    with pytest.raises(SystemExit) as raised:
        cli._build_and_restart(
            Console(quiet=True), build=build, stop=stop, start=lambda: None, workdir=tmp_path,
        )
    assert "receipt failed: boom" in str(raised.value)
    assert "compose stop failed" in str(raised.value)


def test_no_restart_still_stops_after_the_build(tmp_path: Path) -> None:
    steps: list[str] = []
    cli._build_and_restart(
        Console(quiet=True),
        build=lambda: steps.append("build"),
        stop=lambda: steps.append("stop"),
        start=None,
        workdir=tmp_path,
    )
    assert steps == ["build", "stop"]


def test_the_refresh_command_stops_only_through_the_swap() -> None:
    """The refresh command must not stop the stack before `_build_and_restart`:
    its only stop is the `_refresh_stop` it hands over, which runs after the build."""
    source = Path(cli.__file__).read_text(encoding="utf-8")
    begin = source.index('if args.command == "refresh":')
    refresh = source[begin:source.index('if args.command == "init":', begin)]
    stop_fn = refresh[refresh.index("def _refresh_stop() -> None:"):refresh.index("def _record_refresh_source() -> None:")]
    assert refresh.count("stop_compose_stack(") == 1
    assert "stop_compose_stack(" in stop_fn
    call = refresh[refresh.index("_build_and_restart("):]
    assert "stop=_refresh_stop," in call[:call.index(")")]


# The build's own image cleanup runs while the old containers still use the
# images it replaced, so they survive it; the swap releases them, and refresh
# reclaims them between the stop and the start.


def test_a_refresh_reclaims_the_replaced_images_between_stop_and_start(tmp_path: Path) -> None:
    steps: list[str] = []
    cli._build_and_restart(
        Console(quiet=True),
        build=lambda: steps.append("build"),
        stop=lambda: steps.append("stop"),
        reclaim=lambda: steps.append("reclaim"),
        start=lambda: steps.append("start"),
        workdir=tmp_path,
    )
    assert steps == ["build", "stop", "reclaim", "start"]


def test_reclaim_follows_a_receipt_failure_but_not_a_failed_build_or_a_refresh_without_build(tmp_path: Path) -> None:
    steps: list[str] = []

    def receipt_failed() -> None:
        raise cli.ImageReceiptError("receipt failed")

    with pytest.raises(SystemExit):
        cli._build_and_restart(
            Console(quiet=True), build=receipt_failed, stop=lambda: steps.append("stop"),
            reclaim=lambda: steps.append("reclaim"), start=lambda: steps.append("start"), workdir=tmp_path,
        )
    assert steps == ["stop", "reclaim", "start"]

    steps.clear()

    def build_failed() -> None:
        raise SystemExit("Command failed: docker compose build")

    with pytest.raises(SystemExit):
        cli._build_and_restart(
            Console(quiet=True), build=build_failed, stop=lambda: steps.append("stop"),
            reclaim=lambda: steps.append("reclaim"), start=lambda: steps.append("start"), workdir=tmp_path,
        )
    assert steps == []

    cli._build_and_restart(
        Console(quiet=True), build=None, stop=lambda: steps.append("stop"),
        reclaim=lambda: steps.append("reclaim"), start=lambda: steps.append("start"), workdir=tmp_path,
    )
    assert steps == ["stop", "start"]


def test_the_post_swap_reclaim_prunes_only_kdcube_images_and_never_raises(monkeypatch) -> None:
    ran: list[list[str]] = []

    def docker_output(command, timeout):
        ran.append(list(command))
        raise SystemExit("docker is gone")

    monkeypatch.setattr(cli, "_docker_output", docker_output)
    cli._reclaim_replaced_images(Console(quiet=True))
    assert ran, "the reclaim ran no command"
    assert all(command[:3] == ["docker", "image", "prune"] for command in ran)
    assert all("--filter" in command for command in ran)


def test_the_refresh_command_reclaims_through_the_swap() -> None:
    source = Path(cli.__file__).read_text(encoding="utf-8")
    begin = source.index('if args.command == "refresh":')
    refresh = source[begin:source.index('if args.command == "init":', begin)]
    call = refresh[refresh.index("_build_and_restart("):]
    assert "reclaim=lambda: _reclaim_replaced_images(console)," in call[:call.index("\n            )")]
    assert "stack_not_started_note=False" in refresh
