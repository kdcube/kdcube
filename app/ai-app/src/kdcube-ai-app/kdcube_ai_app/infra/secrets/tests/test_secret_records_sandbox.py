# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter
"""Isolated execution receives the folder-stored per-user and app secrets with the yaml copies' scope."""
from __future__ import annotations

import json
import os

import yaml

from kdcube_ai_app.infra.secrets.manager import SecretsFileSecretsManager, SecretsManagerConfig
from kdcube_ai_app.infra.secrets.tests.test_user_secret_files import (
    HUB, OTHER, USER, _app_key, _key, _manager, _root,
)
from kdcube_ai_app.infra.secrets.user_secret_files import UserSecretFileStore


def test_isolated_execution_receives_the_folder_records_with_the_yaml_copies_scope(tmp_path, monkeypatch):
    import base64

    from kdcube_ai_app.apps.chat.sdk.runtime.isolated import py_code_exec_entry
    from kdcube_ai_app.infra.config import platform_env
    from kdcube_ai_app.infra.secrets import manager as manager_module

    bundle_yaml = tmp_path / "config" / "bundles.secrets.yaml"
    host = _manager(tmp_path, bundle_secrets_yaml=bundle_yaml.as_uri())
    store = UserSecretFileStore(root=_root(tmp_path))
    store.set_app(bundle_id=HUB, key="google.client_secret", value="synthetic-app")
    store.set_app(bundle_id=OTHER, key="k", value="synthetic-other-app")
    store.set(user_id=USER, bundle_id=HUB, key="token", value="synthetic-user")
    def configured_manager(*args, **kwargs):
        # The host must ask for the configured manager WITH settings; a bare call is the empty
        # in-memory manager in the running proc.
        assert args or kwargs, "platform_env called get_secrets_manager() without settings"
        return host
    monkeypatch.setattr(manager_module, "get_secrets_manager", configured_manager)
    exported = {"KDCUBE_RUNTIME_SECRETS_YAML_B64": "x", "KDCUBE_RUNTIME_BUNDLES_SECRETS_YAML_B64": "x"}
    payload = platform_env._secret_records_payload(
        exported, bundle_id=HUB, descriptor_payload_scope="active_bundle", user_id=USER)
    records = json.loads(base64.b64decode(payload))["records"]
    assert records == {_app_key(): "synthetic-app", _key(key="token"): "synthetic-user"}  # other bundle excluded
    everything = json.loads(base64.b64decode(platform_env._secret_records_payload(
        exported, bundle_id=None, descriptor_payload_scope=None, user_id=USER)))["records"]
    assert _app_key(bundle=OTHER, key="k") in everything
    assert platform_env._secret_records_payload({}, bundle_id=HUB, descriptor_payload_scope=None) is None

    runtime_dir = tmp_path / "sandbox"
    runtime_dir.mkdir(mode=0o700)
    (runtime_dir / "secrets.yaml").write_text("platform: {}\n")
    (runtime_dir / "assembly.yaml").write_text(yaml.safe_dump(
        {"secrets": {"runtime": {"root": "/config/secrets", "namespaces": ["login-attempts"]}}}))
    monkeypatch.setenv("KDCUBE_RUNTIME_SECRET_RECORDS_B64", payload)
    logged = []
    py_code_exec_entry._materialize_secret_records(runtime_dir, type("L", (), {"log": lambda self, *a: logged.append(a)})())
    assert "KDCUBE_RUNTIME_SECRET_RECORDS_B64" not in os.environ
    assert yaml.safe_load((runtime_dir / "assembly.yaml").read_text())["secrets"]["runtime"]["root"] == str(
        runtime_dir / "secrets")
    sandbox = SecretsFileSecretsManager(SecretsManagerConfig(
        provider="secrets-file", component="exec", global_secrets_yaml=(runtime_dir / "secrets.yaml").as_uri(),
        runtime_secrets_root=str(runtime_dir / "secrets")))
    import asyncio

    assert asyncio.run(sandbox.get_secret(_app_key())) == "synthetic-app"
    assert asyncio.run(sandbox.get_secret(_key(key="token"))) == "synthetic-user"
    assert not any("synthetic-" in str(entry) for entry in logged)


def test_the_real_factory_with_an_explicit_host_root_feeds_the_payload(tmp_path, monkeypatch):
    """Infra review of d3bf9bbd: the producer must use the host's configured manager (its settings and an
    explicit secrets.runtime.root elsewhere than <descriptor-dir>/secrets), through the real factory."""
    import base64
    from types import SimpleNamespace

    from kdcube_ai_app.apps.chat.sdk import config as sdk_config
    from kdcube_ai_app.infra.config import platform_env
    from kdcube_ai_app.infra.secrets import manager as manager_module

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "secrets.yaml").write_text("platform: {}\n")
    (config_dir / "bundles.secrets.yaml").write_text("bundles: {version: '1', items: []}\n")
    explicit_root = tmp_path / "elsewhere" / "runtime-secrets"
    explicit_root.parent.mkdir()
    store = UserSecretFileStore(root=explicit_root)
    store.set_app(bundle_id=HUB, key="google.client_secret", value="synthetic-explicit-root-app")
    settings = SimpleNamespace(
        SECRETS_PROVIDER="secrets-file", GATEWAY_COMPONENT="proc", TENANT="t", PROJECT="p",
        GLOBAL_SECRETS_YAML=(config_dir / "secrets.yaml").as_uri(),
        BUNDLE_SECRETS_YAML=(config_dir / "bundles.secrets.yaml").as_uri(),
        SECRETS_RUNTIME_ROOT=str(explicit_root), SECRETS_RUNTIME_NAMESPACES=())
    monkeypatch.setattr(sdk_config, "get_settings", lambda: settings)
    monkeypatch.setattr(manager_module, "_manager_cache", None, raising=False)
    exported = {"KDCUBE_RUNTIME_BUNDLES_SECRETS_YAML_B64": "x"}
    raw = platform_env._secret_records_payload(exported, bundle_id=None, descriptor_payload_scope=None)
    assert raw is not None, "the explicit host root was not used"
    assert json.loads(base64.b64decode(raw))["records"] == {_app_key(): "synthetic-explicit-root-app"}


def test_a_run_receives_only_its_own_users_records(tmp_path, monkeypatch):
    """A run's supervisor gets its own user's folder records, never another user's, whatever the scope;
    with no user id it gets no user record at all (fail closed). App records keep their own scope."""
    import base64

    from kdcube_ai_app.infra.config import platform_env
    from kdcube_ai_app.infra.secrets import manager as manager_module

    host = _manager(tmp_path, bundle_secrets_yaml=(tmp_path / "config" / "bundles.secrets.yaml").as_uri())
    store = UserSecretFileStore(root=_root(tmp_path))
    store.set_app(bundle_id=HUB, key="google.client_secret", value="synthetic-app")
    store.set(user_id=USER, bundle_id=HUB, key="token", value="synthetic-mine")
    store.set(user_id="user-2", bundle_id=HUB, key="token", value="synthetic-other-user")
    store.set(user_id=f"{USER}.x", bundle_id=HUB, key="token", value="synthetic-prefix-user")
    # Ids whose provider keys read, as text, like USER's own: users.<USER>.secrets.x@y.bundles...,
    # users.<USER>.bundles.b.bundles... (review F1). Only USER's own folders may be read.
    store.set(user_id=f"{USER}.secrets.x@y", bundle_id=HUB, key="token", value="synthetic-ambiguous-secrets")
    store.set(user_id=f"{USER}.bundles.b", bundle_id=HUB, key="token", value="synthetic-ambiguous-bundles")
    store.set(user_id=USER, bundle_id=OTHER, key="pref", value="synthetic-mine-other-app")
    monkeypatch.setattr(manager_module, "get_secrets_manager", lambda *a, **k: host)
    exported = {"KDCUBE_RUNTIME_SECRETS_YAML_B64": "x", "KDCUBE_RUNTIME_BUNDLES_SECRETS_YAML_B64": "x"}

    def records(**kw):
        raw = platform_env._secret_records_payload(exported, bundle_id=HUB, **kw)
        return json.loads(base64.b64decode(raw))["records"] if raw else {}

    for scope in ("active_bundle", None):
        mine = records(descriptor_payload_scope=scope, user_id=USER)
        assert mine[_key(key="token")] == "synthetic-mine"
        assert mine[_key(bundle=OTHER, key="pref")] == "synthetic-mine-other-app"
        user_values = {v for k, v in mine.items() if k.startswith("users.")}
        assert user_values == {"synthetic-mine", "synthetic-mine-other-app"}
        assert _key(user="user-2", key="token") not in mine
        assert _key(user=f"{USER}.x", key="token") not in mine
        assert not any(k.startswith("users.") and not k.startswith(f"users.{USER}.") for k in mine)
        assert _app_key() in mine
        unknown = records(descriptor_payload_scope=scope, user_id=None)
        assert not any(k.startswith("users.") for k in unknown)
        assert _app_key() in unknown


def test_the_launchers_take_the_user_from_the_execution_context():
    from kdcube_ai_app.apps.chat.sdk.runtime.external.base import active_user_id_from_runtime_globals

    assert active_user_id_from_runtime_globals({"EXEC_CONTEXT": {"user_id": " u-1 "}}) == "u-1"
    assert active_user_id_from_runtime_globals({"EXEC_CONTEXT": {"user_id": ""}}) is None
    assert active_user_id_from_runtime_globals({}) is None
    assert active_user_id_from_runtime_globals(None) is None
