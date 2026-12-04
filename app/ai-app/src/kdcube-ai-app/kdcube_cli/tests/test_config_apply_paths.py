"""Configuration previews use the original runtime topology in disposable files."""
import copy
import io
import json
import os
from pathlib import Path

import pytest
import yaml
from rich.console import Console

from kdcube_cli import cli


@pytest.mark.parametrize("root_changed", [False, True])
def test_preview_preserves_logical_paths_reports_mount_change_and_keeps_source_bytes(
    monkeypatch, tmp_path: Path, capsys, root_changed,
):
    workdir = tmp_path / "runtime"
    config = workdir / "config"
    config.mkdir(parents=True)
    old_root = tmp_path / "old-apps"
    new_root = tmp_path / "new-apps" if root_changed else old_root
    assembly = {"paths": {"host_bundles_path": str(new_root)}, "auth": {"type": "simple"}}
    (config / "assembly.yaml").write_text(yaml.safe_dump(assembly))
    (config / "bundles.yaml").write_text("bundles:\n  items: []\n")
    (config / ".env").write_text(f"HOST_BUNDLES_PATH={old_root}\nPRIVATE_VALUE=not-a-real-secret\n")
    original = {p.name: p.read_bytes() for p in config.iterdir()}
    before_env = dict(os.environ)
    called = []

    def render(console, *, workdir: Path, runtime_workdir: Path, path_warnings, **kwargs):
        called.append((workdir, runtime_workdir))
        assert runtime_workdir == tmp_path / "runtime"
        assert workdir != runtime_workdir
        assert (workdir / "config" / ".env").read_bytes() == original[".env"]
        path_warnings.append("App outside: unmapped path preserved unchanged.")
        (workdir / "config" / ".env").write_text(f"HOST_BUNDLES_PATH={new_root}\nPRIVATE_VALUE=not-a-real-secret\n")

    monkeypatch.setattr(cli.installer_mod, "run_setup", render)
    output = io.StringIO()
    cli._config_apply_dry_run(Console(file=output), repo=tmp_path / "repo", workdir=workdir,
        config_dir=config, assembly_with_flags=copy.deepcopy(assembly), json_output=True)
    text = capsys.readouterr().out
    result = json.loads(text)
    assert result["changed_descriptors"] == []
    assert result["mount_root_changes"] == ([{
        "field": "paths.host_bundles_path", "env_key": "HOST_BUNDLES_PATH",
        "current": str(old_root), "proposed": str(new_root),
    }] if root_changed else [])
    assert result["path_warnings"] == ["App outside: unmapped path preserved unchanged."]
    assert "kdcube-config-apply-" not in text
    assert called and not called[0][0].exists()
    assert {p.name: p.read_bytes() for p in config.iterdir()} == original
    assert set(os.environ) == set(before_env)
    assert all(os.environ[key] == value for key, value in before_env.items())
    assert not old_root.exists() and not new_root.exists()


@pytest.mark.parametrize("field", ["host_bundles_path", "host_kdcube_storage_path", "host_bundle_storage_path"])
def test_preview_json_names_root_change_without_exposing_other_env_values(monkeypatch, tmp_path, capsys, field):
    workdir = tmp_path / "runtime"
    config = workdir / "config"
    config.mkdir(parents=True)
    (config / "assembly.yaml").write_text("paths: {}\n")
    key = field.upper()
    (config / ".env").write_text(f"{key}=/old\nPRIVATE_VALUE=hidden-value\n")

    def render(console, *, workdir, runtime_workdir, path_warnings, **kwargs):
        (workdir / "config" / ".env").write_text(f"{key}=/new\nPRIVATE_VALUE=changed-hidden-value\n")
        path_warnings.append("App outside: path preserved unchanged.")

    monkeypatch.setattr(cli.installer_mod, "run_setup", render)
    cli._config_apply_dry_run(Console(), repo=tmp_path, workdir=workdir, config_dir=config,
        assembly_with_flags={"paths": {}}, json_output=True)
    text = capsys.readouterr().out
    result = json.loads(text)
    assert result["changed_descriptors"] == []
    assert result["mount_root_changes"] == [{"field": f"paths.{field}", "env_key": key,
        "current": "/old", "proposed": "/new"}]
    assert result["path_warnings"] == ["App outside: path preserved unchanged."]
    assert "hidden-value" not in text


def test_setup_passes_original_runtime_topology_to_configuration_gathering(monkeypatch, tmp_path):
    # Execute the real setup entry point up to its gather boundary. The gather
    # producer itself is covered with real throwaway descriptors in the suite.
    repo = Path(__file__).resolve().parents[6]
    staged = tmp_path / "preview"
    config = staged / "config"
    config.mkdir(parents=True)
    (config / ".env").write_text("KDCUBE_COMPOSE_MODE=all-in-one\n")
    (config / "assembly.yaml").write_text("auth:\n  type: simple\n")
    for key in list(os.environ):
        if key.startswith("KDCUBE_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("KDCUBE_CLI_NONINTERACTIVE", "1")
    logical = tmp_path / "runtime"
    warnings = []

    class GatherReached(Exception):
        pass

    def gather(console, ctx, *, runtime_workdir, path_warnings, **kwargs):
        assert ctx.workdir == staged
        assert runtime_workdir == logical
        assert path_warnings is warnings
        raise GatherReached

    monkeypatch.setattr(cli.installer_mod, "gather_configuration", gather)
    with pytest.raises(GatherReached):
        cli.installer_mod.run_setup(Console(quiet=True), repo_root=repo, workdir=staged,
            dry_run=True, runtime_workdir=logical, path_warnings=warnings)
    assert not logical.exists()
