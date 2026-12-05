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


def test_refresh_records_the_given_source_only_after_a_successful_build_and_restart():
    """The record step follows _build_and_restart (which raises on any failure), uses the
    source resolved from --path, and runs only with --build."""
    source = Path(cli_mod.__file__).read_text(encoding="utf-8")
    start = source.index('if args.command == "refresh":')
    refresh = source[start:source.index('if args.command == "init":', start)]
    assert "_refresh_selected_source = _repo.resolve() if _refresh_path_provided else None" in refresh
    restart = refresh.index("_build_and_restart(")
    record = refresh.index("_record_install_meta_repo_root(console, _resolved, _refresh_selected_source)")
    assert restart < record
    assert re.search(r"if _refresh_selected_source is not None and args\.build:\s*\n\s*_record_install_meta_repo_root", refresh)
