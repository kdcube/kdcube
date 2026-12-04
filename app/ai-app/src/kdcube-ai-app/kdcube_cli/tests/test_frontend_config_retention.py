"""Auth-mode applies retain files that existing frontend bind mounts can name."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
import yaml
from rich.console import Console

from kdcube_cli import cli, installer


@pytest.fixture
def runtime_factory(monkeypatch, tmp_path):
    repo = Path(__file__).resolve().parents[6]
    ai_app = repo / "app/ai-app"
    workdir = tmp_path / "runtime"
    config = workdir / "config"
    config.mkdir(parents=True)
    original_env = dict(os.environ)
    for key in list(os.environ):
        if key.startswith("KDCUBE_"):
            monkeypatch.delenv(key)
    for name in installer.ENV_FILES:
        (config / name).write_text("")
    assembly = {
        "context": {"tenant": "retention-tenant", "project": "retention-project"},
        "platform": {"ref": "2026.12.4.0"},
        "auth": {"type": "simple"},
        "proxy": {"ssl": False},
        "secrets": {"provider": "secrets-file"},
        "frontend": {"config": {"debug": {"animateStreaming": False}}},
    }
    (config / "assembly.yaml").write_text(yaml.safe_dump(assembly))
    (config / "secrets.yaml").write_text("platform:\n  services: {}\n")
    (config / "bundles.yaml").write_text("bundles:\n  items: []\n")
    (config / "bundles.secrets.yaml").write_text("bundles:\n  items: []\n")
    (config / "gateway.yaml").write_text(yaml.safe_dump({
        "gateway": {"tenant": "retention-tenant", "project": "retention-project"},
    }))

    monkeypatch.setattr(cli, "_load_cli_defaults", lambda: {})
    monkeypatch.setattr(cli, "_resolve_subcommand_workdir", lambda *a, **kw: workdir)
    monkeypatch.setattr(cli, "_resolve_cli_workdir", lambda *a, **kw: workdir)
    monkeypatch.setattr(cli, "_canonical_descriptor_dir_from_initialized_workdir", lambda *a: config)
    monkeypatch.setattr(cli, "_resolve_subcommand_repo", lambda *a, **kw: repo)
    monkeypatch.setattr(cli, "_parse_workdir_namespace", lambda *a: ("retention-tenant", "retention-project"))
    monkeypatch.setattr(installer, "ask", lambda console, label, default=None, **kw: str(default or ""))
    monkeypatch.setattr(installer, "ask_confirm", lambda console, label, default=False, **kw: default)
    monkeypatch.setattr(installer, "select_option", lambda console, title, options, default_index=0: options[default_index])
    monkeypatch.setattr(installer, "prompt_secret_value", lambda *a, **kw: None)
    # These build-tree artifacts are outside this renderer contract. Keep the
    # real frontend writer and runtime nginx generation in the disposable root.
    monkeypatch.setattr(installer, "ensure_ui_env_build_file", lambda *a, **kw: None)
    monkeypatch.setattr(installer, "ensure_ui_nginx_config_file", lambda *a, **kw: None)
    monkeypatch.setattr(installer, "git_clone_or_update", lambda *a, **kw: pytest.fail("unexpected Git operation"))
    # The dev-UI copies live under the checkout's gitignored public/private/;
    # tests render them in the disposable root instead.
    monkeypatch.setattr(installer, "_dev_ui_frontend_config_dir", lambda ctx: tmp_path / "dev-ui-private")

    def make_runtime(compose_mode):
        docker_dir = ai_app / "deployment/docker" / (
            "all_in_one_kdcube" if compose_mode == "all-in-one" else "custom-ui-managed-infra"
        )
        compose = yaml.safe_load((docker_dir / "docker-compose.yaml").read_text())
        frontend_binds = [
            volume for service in compose["services"].values()
            for volume in service.get("volumes", [])
            if isinstance(volume, str) and ":/usr/share/nginx/html/config.json:" in volume
        ]
        assert frontend_binds == ["${PATH_TO_FRONTEND_CONFIG_JSON}:/usr/share/nginx/html/config.json:ro"]
        ctx = installer.PathsContext(
            lib_root=ai_app / "src/kdcube-ai-app", ai_app_root=ai_app,
            docker_dir=docker_dir, sample_env_dir=docker_dir / "sample_env",
            workdir=workdir, config_dir=config, data_dir=workdir / "data",
        )

        def render(console, *, workdir: Path, runtime_workdir: Path, **kwargs):
            assert workdir == ctx.workdir == runtime_workdir
            installer.gather_configuration(
                console, ctx, compose_mode=compose_mode,
                release_descriptor_path=str(config / "assembly.yaml"),
                release_descriptor=installer.load_release_descriptor_soft(config / "assembly.yaml"),
                secrets_descriptor_path=str(config / "secrets.yaml"),
                secrets_descriptor=installer.load_release_descriptor_soft(config / "secrets.yaml"),
                bundles_descriptor_path=str(config / "bundles.yaml"),
                bundles_descriptor=installer.load_release_descriptor_soft(config / "bundles.yaml"),
                bundles_secrets_path=str(config / "bundles.secrets.yaml"),
                bundles_secrets_descriptor=installer.load_release_descriptor_soft(config / "bundles.secrets.yaml"),
                gateway_descriptor=installer.load_release_descriptor_soft(config / "gateway.yaml"),
                use_bundles_descriptor=True, use_bundles_secrets=True,
                runtime_workdir=runtime_workdir,
            )

        monkeypatch.setattr(installer, "run_setup", render)
        return workdir, config

    yield make_runtime
    # A CLI process normally ends after each command. Isolate its descriptor
    # selector environment without printing potentially sensitive values.
    for key in set(os.environ) - set(original_env):
        os.environ.pop(key)
    os.environ.update(original_env)


def apply_mode(monkeypatch, workdir, mode):
    flags = ["--client-id", "synthetic.apps.googleusercontent.com"] if mode == "bundle" else []
    if mode in {"cognito", "delegated"}:
        flags = ["--cognito-region", "eu-west-1", "--cognito-user-pool-id", "eu-west-1_synthetic",
                 "--cognito-app-client-id", "synthetic-client"]
    monkeypatch.setattr(sys, "argv", ["kdcube", "config", "apply", "--quiet", "--workdir", str(workdir),
        "--auth-type", mode, "--restart", *flags])
    cli.main()


@pytest.mark.parametrize("compose_mode", ["all-in-one", "custom-ui-managed-infra"])
@pytest.mark.parametrize("modes", [
    pytest.param(("bundle", "cognito", "bundle"), id="bundle-cognito-bundle"),
    pytest.param(("simple", "delegated", "simple"), id="simple-delegated-simple"),
    pytest.param(("delegated", "cognito", "delegated"), id="delegated-cognito-delegated"),
    pytest.param(("bundle", "delegated", "bundle"), id="bundle-delegated-bundle"),
    pytest.param(("simple", "cognito", "simple"), id="simple-cognito-simple"),
    pytest.param(("simple", "bundle", "simple"), id="simple-bundle-simple"),
])
def test_config_apply_auth_round_trip_keeps_frontend_bind_sources(monkeypatch, runtime_factory, compose_mode, modes):
    workdir, config = runtime_factory(compose_mode)
    seen = {}
    calls = []
    monkeypatch.setattr(cli, "stop_compose_stack", lambda *a, **kw: calls.append("stop"))
    monkeypatch.setattr(cli, "_check_before_start", lambda *a, **kw: calls.append("check"))

    def restart(*args, **kwargs):
        calls.append("start")
        env = installer.load_env_file(config / ".env")
        current = Path(env.entries["PATH_TO_FRONTEND_CONFIG_JSON"][1])
        assert current.is_file(), f"active frontend bind source is not a file: {current}"
        for path, (content, inode) in seen.items():
            assert path.is_file(), f"previous frontend bind source was removed: {path}"
            assert path.stat().st_ino == inode
            if path != current:
                expected = json.loads(content)
                previous_auth = expected.get("auth", {})
                if "token" in previous_auth:
                    previous_auth.pop("token")
                    assert json.loads(path.read_text()) == expected
                else:
                    assert path.read_bytes() == content

    monkeypatch.setattr(cli, "start_compose_stack", restart)
    for step, mode in enumerate(modes):
        assembly = installer.load_release_descriptor_soft(config / "assembly.yaml")
        assembly["frontend"]["config"]["debug"]["animateStreaming"] = bool(step % 2)
        assembly["frontend"]["config"]["supportEmail"] = f"support-{step}@example.test"
        if mode == "simple":
            assembly["frontend"]["config"].setdefault("auth", {})["token"] = f"synthetic-current-{step}"
        installer.save_release_descriptor(config / "assembly.yaml", assembly)
        apply_mode(monkeypatch, workdir, mode)
        assert calls == ["stop", "check", "start"] * (step + 1)
        current = Path(installer.load_env_file(config / ".env").entries["PATH_TO_FRONTEND_CONFIG_JSON"][1])
        expected = "hardcoded" if mode in {"simple", "bundle"} else mode
        assert current == config / f"frontend.config.{expected}.json"
        payload = json.loads(current.read_text())
        assert payload["auth"]["authType"] == mode
        assert payload["debug"]["animateStreaming"] is bool(step % 2)
        assert payload["supportEmail"] == f"support-{step}@example.test"
        if mode == "simple":
            assert payload["auth"]["token"] == f"synthetic-current-{step}"
        else:
            assert "token" not in payload["auth"]
        seen[current] = (current.read_bytes(), current.stat().st_ino)
    assert len(seen) == len({"hardcoded" if mode in {"simple", "bundle"} else mode for mode in modes})


@pytest.mark.parametrize("compose_mode", ["all-in-one", "custom-ui-managed-infra"])
@pytest.mark.parametrize("mode", ["simple", "bundle", "cognito", "delegated"])
def test_config_apply_removes_only_tokens_from_inactive_frontend_files(monkeypatch, runtime_factory, compose_mode, mode):
    workdir, config = runtime_factory(compose_mode)
    seeded = {}
    for name in ("hardcoded", "cognito", "delegated"):
        path = config / f"frontend.config.{name}.json"
        payload = {
            "auth": {"authType": "simple" if name == "hardcoded" else name,
                     "token": "synthetic-inactive-token", "customMetadata": {"keep": [1, 2]}},
            "customMetadata": {"name": name, "nested": {"enabled": False}},
        }
        path.write_text(json.dumps(payload, indent=4) + "\n")
        seeded[path] = (payload, path.stat().st_ino)
    assembly = installer.load_release_descriptor_soft(config / "assembly.yaml")
    assembly["frontend"]["config"]["auth"] = {"token": "synthetic-current-token"}
    installer.save_release_descriptor(config / "assembly.yaml", assembly)
    monkeypatch.setattr(cli, "stop_compose_stack", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "_check_before_start", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "start_compose_stack", lambda *a, **kw: None)

    apply_mode(monkeypatch, workdir, mode)

    current = Path(installer.load_env_file(config / ".env").entries["PATH_TO_FRONTEND_CONFIG_JSON"][1])
    for path, (original, inode) in seeded.items():
        assert path.is_file()
        assert path.stat().st_ino == inode
        payload = json.loads(path.read_text())
        if path != current:
            original["auth"].pop("token")
            assert payload == original, "inactive JSON must change only by auth.token removal"
        elif mode == "simple":
            assert payload["auth"]["token"] == "synthetic-current-token"
        else:
            assert "token" not in payload["auth"]

    # Once sanitized, an inactive file is a no-op on a repeated apply.
    inactive = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in seeded if path != current}
    apply_mode(monkeypatch, workdir, mode)
    for path, (content, mtime) in inactive.items():
        assert path.read_bytes() == content
        assert path.stat().st_mtime_ns == mtime


def test_frontend_template_inventory_excludes_unused_generic_config():
    frontend = Path(__file__).resolve().parents[6] / "app/ai-app/deployment/docker/all_in_one_kdcube/frontend"
    assert not (frontend / "config.json").exists()
    for name in ("hardcoded", "cognito", "delegated"):
        assert (frontend / f"config.{name}.json").is_file()


@pytest.mark.parametrize("content", ["not-json", "[]"])
def test_inactive_token_scrub_refuses_invalid_configuration_without_overwriting(tmp_path, content):
    from kdcube_cli.frontend_config import scrub_inactive_frontend_tokens

    inactive = tmp_path / "frontend.config.cognito.json"
    inactive.write_text(content)
    inode = inactive.stat().st_ino

    with pytest.raises(ValueError, match="Inactive frontend configuration"):
        scrub_inactive_frontend_tokens(tmp_path, tmp_path / "frontend.config.hardcoded.json")

    assert inactive.read_text() == content
    assert inactive.stat().st_ino == inode


def test_legacy_delegated_proxy_hint_is_used_without_a_descriptor_auth_type(runtime_factory):
    workdir, config = runtime_factory("all-in-one")
    assembly = installer.load_release_descriptor_soft(config / "assembly.yaml")
    assembly["auth"] = {"cognito": {
        "region": "eu-west-1", "user_pool_id": "eu-west-1_synthetic", "app_client_id": "synthetic-client",
    }}
    installer.save_release_descriptor(config / "assembly.yaml", assembly)
    (config / ".env").write_text(f"NGINX_PROXY_RUNTIME_CONFIG_PATH={config / 'nginx_proxy_delegated.conf'}\n")

    cli.run_installer(Console(quiet=True), Path(__file__).resolve().parents[6], workdir,
        "skip", None, None, True, runtime_workdir=workdir)

    env = installer.load_env_file(config / ".env")
    current = Path(env.entries["PATH_TO_FRONTEND_CONFIG_JSON"][1])
    assert current == config / "frontend.config.delegated.json"
    assert current.is_file()
    assert json.loads(current.read_text())["auth"]["authType"] == "delegated"
    assert installer.load_release_descriptor_soft(config / "assembly.yaml")["auth"]["type"] == "delegated"


RUNTIME_NAMES = {"hardcoded": "frontend.config.hardcoded.json", "cognito": "frontend.config.cognito.json",
                 "delegated": "frontend.config.delegated.json"}
DEV_UI_NAMES = {"hardcoded": "config.hardcoded.json", "cognito": "config.cognito.demo.json",
                "delegated": "config.delegated.json"}


def _mode_file(mode):
    return "hardcoded" if mode in {"simple", "bundle"} else mode


def _frontend_files(config, dev_ui):
    return [config / name for name in RUNTIME_NAMES.values()] + [dev_ui / name for name in DEV_UI_NAMES.values()]


def _snapshot(paths):
    return {path: (path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns) for path in paths if path.is_file()}


@pytest.mark.parametrize("compose_mode", ["all-in-one", "custom-ui-managed-infra"])
@pytest.mark.parametrize("mode", ["simple", "bundle", "cognito", "delegated"])
def test_config_apply_removes_only_tokens_from_inactive_dev_ui_copies(
    monkeypatch, runtime_factory, tmp_path, compose_mode, mode
):
    workdir, config = runtime_factory(compose_mode)
    dev_ui = tmp_path / "dev-ui-private"
    dev_ui.mkdir()
    seeded = {}
    for key, name in DEV_UI_NAMES.items():
        path = dev_ui / name
        payload = {
            "auth": {"authType": "simple" if key == "hardcoded" else key,
                     "token": "synthetic-inactive-token", "customMetadata": {"keep": [1, 2]}},
            "customMetadata": {"name": name, "nested": {"enabled": False}},
        }
        path.write_text(json.dumps(payload, indent=4) + "\n")
        seeded[path] = (payload, path.stat().st_ino)
    assembly = installer.load_release_descriptor_soft(config / "assembly.yaml")
    assembly["frontend"]["config"]["auth"] = {"token": "synthetic-current-token"}
    installer.save_release_descriptor(config / "assembly.yaml", assembly)
    monkeypatch.setattr(cli, "stop_compose_stack", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "_check_before_start", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "start_compose_stack", lambda *a, **kw: None)

    apply_mode(monkeypatch, workdir, mode)

    active = dev_ui / DEV_UI_NAMES[_mode_file(mode)]
    for path, (original, inode) in seeded.items():
        assert path.is_file()
        assert path.stat().st_ino == inode
        payload = json.loads(path.read_text())
        if path != active:
            original["auth"].pop("token")
            assert payload == original, "an inactive dev-UI copy must change only by auth.token removal"
        else:
            assert payload["auth"]["authType"] == mode
            if mode == "simple":
                assert payload["auth"]["token"] == "synthetic-current-token"
            else:
                assert "token" not in payload["auth"]

    # Once sanitized, an inactive dev-UI copy is a no-op on a repeated apply.
    inactive = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in seeded if path != active}
    apply_mode(monkeypatch, workdir, mode)
    for path, (content, mtime) in inactive.items():
        assert path.read_bytes() == content
        assert path.stat().st_mtime_ns == mtime


@pytest.mark.parametrize("compose_mode", ["all-in-one", "custom-ui-managed-infra"])
@pytest.mark.parametrize("artifact_set", ["runtime", "dev-ui"])
@pytest.mark.parametrize("content", ["not-json", "[]"])
def test_config_apply_stops_on_invalid_inactive_json_before_any_frontend_file_changes(
    monkeypatch, runtime_factory, tmp_path, compose_mode, artifact_set, content
):
    workdir, config = runtime_factory(compose_mode)
    dev_ui = tmp_path / "dev-ui-private"
    starts = []
    monkeypatch.setattr(cli, "stop_compose_stack", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "_check_before_start", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "start_compose_stack", lambda *a, **kw: starts.append("start"))

    def set_simple_token(value):
        assembly = installer.load_release_descriptor_soft(config / "assembly.yaml")
        assembly["frontend"]["config"]["auth"] = {"token": value}
        installer.save_release_descriptor(config / "assembly.yaml", assembly)

    # A working simple runtime, then a cognito one, so both sets hold an inactive file.
    set_simple_token("synthetic-first-token")
    apply_mode(monkeypatch, workdir, "simple")
    apply_mode(monkeypatch, workdir, "cognito")
    apply_mode(monkeypatch, workdir, "simple")
    assert starts == ["start"] * 3

    # Corrupt the inactive cognito file of one set, then switch to delegated.
    broken = (config / RUNTIME_NAMES["cognito"]) if artifact_set == "runtime" else (dev_ui / DEV_UI_NAMES["cognito"])
    broken.write_text(content)
    before = _snapshot(_frontend_files(config, dev_ui))

    def frontend_path():
        return installer.load_env_file(config / ".env").entries["PATH_TO_FRONTEND_CONFIG_JSON"][1]

    path_before = frontend_path()

    with pytest.raises(SystemExit, match="No frontend configuration file was changed") as stopped:
        apply_mode(monkeypatch, workdir, "delegated")
    assert str(broken) in str(stopped.value)

    # The failure boundary: every frontend file of both sets is exactly as it was
    # (bytes, inode, mtime), the env still selects the previous file, nothing restarted.
    # Other env values may already be saved by earlier render steps (not claimed).
    assert _snapshot(_frontend_files(config, dev_ui)) == before
    assert frontend_path() == path_before == str(config / RUNTIME_NAMES["hardcoded"])
    assert starts == ["start"] * 3

    # After the file is fixed, the same apply completes, and a fresh return to
    # simple renders the current token while every inactive copy has none.
    broken.write_text(json.dumps({"auth": {"authType": "cognito", "token": "synthetic-stale-token"}}) + "\n")
    apply_mode(monkeypatch, workdir, "delegated")
    set_simple_token("synthetic-return-token")
    apply_mode(monkeypatch, workdir, "simple")
    assert starts == ["start"] * 5
    current = Path(installer.load_env_file(config / ".env").entries["PATH_TO_FRONTEND_CONFIG_JSON"][1])
    assert current == config / RUNTIME_NAMES["hardcoded"]
    for names, folder in ((RUNTIME_NAMES, config), (DEV_UI_NAMES, dev_ui)):
        active = json.loads((folder / names["hardcoded"]).read_text())
        assert active["auth"]["token"] == "synthetic-return-token"
        for key in ("cognito", "delegated"):
            assert "token" not in json.loads((folder / names[key]).read_text()).get("auth", {})


def test_inactive_token_scrub_checks_every_file_before_writing_any(tmp_path):
    from kdcube_cli.frontend_config import scrub_inactive_frontend_tokens

    with_token = tmp_path / "frontend.config.cognito.json"
    with_token.write_text(json.dumps({"auth": {"token": "synthetic-inactive-token"}}) + "\n")
    invalid = tmp_path / "frontend.config.delegated.json"
    invalid.write_text("not-json")
    before = _snapshot([with_token, invalid])

    with pytest.raises(ValueError, match="Inactive frontend configuration"):
        scrub_inactive_frontend_tokens(tmp_path, tmp_path / "frontend.config.hardcoded.json")

    assert _snapshot([with_token, invalid]) == before
