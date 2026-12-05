"""A platform build removes the code-execution image it superseded, and nothing else.

Every platform build rebuilt ``py-code-exec`` with plain ``docker build``. The old image lost its tag and,
carrying no Compose project label, matched no scoped prune: about 3 GB stayed dangling per build (five builds in
one day took a host from about 39 to 19 GiB free).
"""

import re
from pathlib import Path
from types import SimpleNamespace

from kdcube_cli import cli as cli_mod
from kdcube_cli.docker_storage import KDCUBE_BUILT_IMAGE_LABEL, remove_superseded_image


class FakeDocker:
    """Answers `docker image inspect` and `docker image rm` from a table of image ID -> tags."""

    def __init__(self, *, tags: dict[str, list[str]], refuse_rm: bool = False):
        self.tags = tags
        self.refuse_rm = refuse_rm
        self.calls: list[list[str]] = []

    def __call__(self, command):
        command = list(command)
        self.calls.append(command)
        if command[:3] == ["docker", "image", "inspect"]:
            fmt, ref = command[4], command[5]
            if fmt == "{{.Id}}":
                found = [image for image, names in self.tags.items() if ref == image or ref in names]
                return f"{found[0]}\n" if found else None
            if ref not in self.tags:
                return None
            return f"{len(self.tags[ref])}\n"
        if command[:3] == ["docker", "image", "rm"]:
            if self.refuse_rm:
                return None
            self.tags.pop(command[3], None)
            return f"Deleted: {command[3]}\n"
        raise AssertionError(command)

    def removals(self):
        return [call for call in self.calls if call[:3] == ["docker", "image", "rm"]]


def test_a_rebuild_removes_the_image_it_superseded_and_nothing_else():
    docker = FakeDocker(tags={"sha256:new": ["py-code-exec:latest"], "sha256:old": [], "sha256:other": []})

    assert remove_superseded_image("py-code-exec:latest", "sha256:old", docker_output=docker) == "sha256:old"
    assert docker.removals() == [["docker", "image", "rm", "sha256:old"]]
    assert set(docker.tags) == {"sha256:new", "sha256:other"}


def test_an_image_that_still_has_a_tag_is_kept():
    docker = FakeDocker(
        tags={"sha256:new": ["py-code-exec:latest"], "sha256:old": ["kdcube/py-code-exec:2026.12.3"]}
    )

    assert remove_superseded_image("py-code-exec:latest", "sha256:old", docker_output=docker) is None
    assert docker.removals() == []


def test_an_unchanged_image_or_no_previous_image_removes_nothing():
    docker = FakeDocker(tags={"sha256:same": ["py-code-exec:latest"]})

    assert remove_superseded_image("py-code-exec:latest", "sha256:same", docker_output=docker) is None
    assert remove_superseded_image("py-code-exec:latest", None, docker_output=docker) is None
    assert docker.removals() == []


def test_an_image_a_container_still_uses_is_kept():
    """`docker image rm` without --force refuses while a container, running or stopped, uses the image."""
    docker = FakeDocker(tags={"sha256:new": ["py-code-exec:latest"], "sha256:old": []}, refuse_rm=True)

    assert remove_superseded_image("py-code-exec:latest", "sha256:old", docker_output=docker) is None
    assert "sha256:old" in docker.tags
    assert all("--force" not in call and "-f" not in call for call in docker.removals())


def test_the_platform_build_labels_the_exec_image_and_removes_the_one_it_replaced(monkeypatch, tmp_path):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / ".env").write_text("")
    docker = FakeDocker(tags={"sha256:old": ["py-code-exec:latest"]})
    runs = []

    def fake_run_compose(console, command, *, cwd):
        runs.append(list(command))
        if "Dockerfile_Exec" in command:  # the rebuild moves the tag to a new image
            docker.tags["sha256:old"] = []
            docker.tags["sha256:new"] = ["py-code-exec:latest"]

    monkeypatch.setattr(
        cli_mod, "_build_paths_for_repo",
        lambda repo, wd: SimpleNamespace(config_dir=config_dir, docker_dir=tmp_path / "docker"),
    )
    monkeypatch.setattr(cli_mod, "_ensure_docker_responsive", lambda: None)
    monkeypatch.setattr(cli_mod.installer_mod, "load_env_file", lambda path: SimpleNamespace(entries={}))
    monkeypatch.setattr(cli_mod.installer_mod, "missing_build_keys", lambda env: [])
    monkeypatch.setattr(cli_mod, "image_tag", lambda env_file: "latest")
    monkeypatch.setattr(cli_mod, "_maintain_docker_build_storage", lambda console, *, phase: None)
    monkeypatch.setattr(cli_mod, "_run_compose", fake_run_compose)
    monkeypatch.setattr(cli_mod, "record_compose_image_receipts", lambda **kwargs: None)
    monkeypatch.setattr(cli_mod, "_docker_output_soft", lambda command, *, timeout: docker(command))
    console = cli_mod.Console(file=cli_mod.io.StringIO(), force_terminal=False, width=500)

    cli_mod.build_compose_images(console, repo_root=tmp_path, workdir=tmp_path)

    exec_build = next(run for run in runs if "Dockerfile_Exec" in run)
    assert exec_build[exec_build.index("--label") + 1] == KDCUBE_BUILT_IMAGE_LABEL
    assert set(docker.tags) == {"sha256:new"}
    assert "Removed the superseded py-code-exec image old" in console.file.getvalue()


def test_every_exec_image_build_in_the_cli_carries_the_kdcube_label():
    """Each place that builds Dockerfile_Exec labels the image, so the scoped prune also covers its old copies."""
    builds = 0
    for path in sorted(Path(cli_mod.__file__).parent.glob("*.py")):
        for match in re.finditer(r'\[\s*"docker",\s*"build",[^\]]*Dockerfile_Exec', path.read_text()):
            builds += 1
            assert "KDCUBE_BUILT_IMAGE_LABEL" in match.group(0), f"{path.name}: {match.group(0)}"
    assert builds >= 2
