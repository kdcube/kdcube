"""A refresh from a given platform source records it as install-meta ``repo_root``.

``kdcube info`` attests the running images against ``repo_root``. A refresh from a clean
export or a deploy worktree left it naming an older staged checkout, so the attestation
compared the running images with a stale tree and read MISMATCH.
"""

import json
import re
from io import StringIO
from pathlib import Path

from rich.console import Console

from kdcube_cli import cli as cli_mod
from kdcube_cli.cli import _record_install_meta_repo_root


def _runtime(tmp_path: Path, meta: dict | None) -> Path:
    workdir = tmp_path / "runtime"
    (workdir / "config").mkdir(parents=True)
    if meta is not None:
        (workdir / "config" / "install-meta.json").write_text(json.dumps(meta), encoding="utf-8")
    return workdir


def _console() -> Console:
    return Console(file=StringIO(), width=200)


def test_a_new_source_replaces_a_stale_repo_root_and_keeps_the_other_keys(tmp_path: Path):
    workdir = _runtime(tmp_path, {"repo_root": "/old/platform-source", "compose_project": "custom-ui", "tenant": "t"})
    export = tmp_path / "deploy" / "kdcube-abc"
    export.mkdir(parents=True)

    assert _record_install_meta_repo_root(_console(), workdir, export) is True

    meta = json.loads((workdir / "config" / "install-meta.json").read_text(encoding="utf-8"))
    assert meta == {"repo_root": str(export.resolve()), "compose_project": "custom-ui", "tenant": "t"}


def test_the_same_source_changes_nothing(tmp_path: Path):
    export = tmp_path / "deploy" / "kdcube-abc"
    export.mkdir(parents=True)
    workdir = _runtime(tmp_path, {"repo_root": str(export.resolve())})
    before = (workdir / "config" / "install-meta.json").read_text(encoding="utf-8")

    assert _record_install_meta_repo_root(_console(), workdir, export) is False
    assert (workdir / "config" / "install-meta.json").read_text(encoding="utf-8") == before


def test_a_runtime_without_install_meta_is_left_alone(tmp_path: Path):
    workdir = _runtime(tmp_path, None)

    assert _record_install_meta_repo_root(_console(), workdir, tmp_path) is False
    assert not (workdir / "config" / "install-meta.json").exists()


def test_a_failed_write_warns_and_does_not_raise(tmp_path: Path, monkeypatch):
    """The record runs inside the build step: a write failure must not turn a good build
    into a failed refresh (the stack would not start), and a part-way failure must leave the
    old file whole (its other keys, compose_project among them), with no temporary left."""
    workdir = _runtime(tmp_path, {"repo_root": "/old"})
    export = tmp_path / "deploy" / "kdcube-abc"
    export.mkdir(parents=True)
    original = Path.write_text

    def refuse(self, data, *args, **kwargs):
        # Fail part-way: something reaches the disk, then the write errors (a full disk).
        if self.name.startswith(".install-meta.json"):
            original(self, data[: len(data) // 2], *args, **kwargs)
            raise OSError(28, "No space left on device")
        return original(self, data, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", refuse)
    out = StringIO()

    assert _record_install_meta_repo_root(Console(file=out, width=300), workdir, export) is False
    assert "could not record repo_root" in out.getvalue()
    monkeypatch.undo()
    assert json.loads((workdir / "config" / "install-meta.json").read_text(encoding="utf-8")) == {"repo_root": "/old"}
    assert sorted(p.name for p in (workdir / "config").iterdir()) == ["install-meta.json"]


def test_refresh_records_the_given_source_on_the_build_not_after_the_start():
    """A build that succeeded makes the running images come from the --path source even when
    the start then fails or the image receipt fails (the stack still starts on the new images),
    so the record follows the build: on success and on a receipt failure, never after the start."""
    source = Path(cli_mod.__file__).read_text(encoding="utf-8")
    start = source.index('if args.command == "refresh":')
    refresh = source[start:source.index('if args.command == "init":', start)]
    assert "_refresh_selected_source = _repo.resolve() if _refresh_path_provided else None" in refresh
    build = refresh[refresh.index("def _refresh_build() -> None:"):refresh.index("def _refresh_start() -> None:")]
    images = build.index("build_compose_images(console, repo_root=_repo, workdir=_resolved)")
    receipt = build.index("except ImageReceiptError:")
    assert images < receipt < build.index("_record_refresh_source()", receipt) < build.index("raise", receipt)
    assert build.count("_record_refresh_source()") == 2
    after_restart = refresh[refresh.index("_build_and_restart("):]
    assert "_record_install_meta_repo_root" not in after_restart
    assert "_record_refresh_source" not in after_restart
