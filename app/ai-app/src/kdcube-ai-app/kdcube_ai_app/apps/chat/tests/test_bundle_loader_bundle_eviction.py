from __future__ import annotations

import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.sdk.protocol import (
    ExternalEventActor,
    ExternalEventPayload,
    ExternalEventRequest,
    ExternalEventRouting,
    ExternalEventUser,
)
from kdcube_ai_app.infra.plugin.bundle_loader import (
    BundleSpec,
    _manifest_cache,
    _module_cache,
    _singleton_cache,
    cache_key_for_spec,
    clear_bundle_loader_caches,
    evict_bundle_scope,
    get_workflow_instance,
)


def test_evict_bundle_scope_removes_only_target_bundle_modules(tmp_path):
    bundle_root = tmp_path / "bundle-a"
    bundle_root.mkdir()
    entrypoint_file = bundle_root / "entrypoint.py"
    utils_file = bundle_root / "utils.py"
    entrypoint_file.write_text("x = 1\n")
    utils_file.write_text("y = 2\n")

    other_root = tmp_path / "bundle-b"
    other_root.mkdir()
    other_file = other_root / "entrypoint.py"
    other_file.write_text("z = 3\n")

    spec = BundleSpec(id="bundle-a", path=str(bundle_root), module="entrypoint", singleton=True)
    key = cache_key_for_spec(spec)

    target_module = types.ModuleType("kdcube_bundle_123.entrypoint")
    target_module.__file__ = str(entrypoint_file)
    target_utils = types.ModuleType("kdcube_bundle_123.utils")
    target_utils.__file__ = str(utils_file)
    target_pkg = types.ModuleType("kdcube_bundle_123")
    target_pkg.__path__ = [str(bundle_root)]

    other_module = types.ModuleType("kdcube_bundle_999.entrypoint")
    other_module.__file__ = str(other_file)

    _module_cache[key] = target_module
    _singleton_cache[key] = (object(), target_module)
    _manifest_cache[key] = object()  # type: ignore[assignment]

    sys.modules[target_module.__name__] = target_module
    sys.modules[target_utils.__name__] = target_utils
    sys.modules[target_pkg.__name__] = target_pkg
    sys.modules[other_module.__name__] = other_module

    try:
        result = evict_bundle_scope(spec, drop_sys_modules=True)

        assert result["evicted_modules"] == 1
        assert result["evicted_singletons"] == 1
        assert result["evicted_manifests"] == 1
        assert result["sys_modules_deleted"] >= 3
        assert "kdcube_bundle_123.entrypoint" not in sys.modules
        assert "kdcube_bundle_123.utils" not in sys.modules
        assert "kdcube_bundle_123" not in sys.modules
        assert "kdcube_bundle_999.entrypoint" in sys.modules
    finally:
        _module_cache.pop(key, None)
        _singleton_cache.pop(key, None)
        _manifest_cache.pop(key, None)
        for mod_name in [
            "kdcube_bundle_123.entrypoint",
            "kdcube_bundle_123.utils",
            "kdcube_bundle_123",
            "kdcube_bundle_999.entrypoint",
        ]:
            sys.modules.pop(mod_name, None)


def test_singleton_base_workflow_entrypoint_is_rejected(tmp_path):
    clear_bundle_loader_caches()
    bundle_root = tmp_path / "bad-workflow-bundle"
    bundle_root.mkdir()
    (bundle_root / "entrypoint.py").write_text(
        """
from kdcube_ai_app.infra.plugin.bundle_loader import bundle_entrypoint
from kdcube_ai_app.apps.chat.sdk.solutions.chatbot.base_workflow import BaseWorkflow

@bundle_entrypoint(name="Bad Workflow")
class BadWorkflow(BaseWorkflow):
    pass
""".lstrip()
    )
    spec = BundleSpec(id="bad.workflow", path=str(bundle_root), module="entrypoint", singleton=True)
    config = SimpleNamespace(ai_bundle_spec=SimpleNamespace(id="bad.workflow"), log_level="INFO")
    ctx = ExternalEventPayload(
        request=ExternalEventRequest(request_id="req-1"),
        routing=ExternalEventRouting(
            bundle_id="bad.workflow",
            session_id="session-1",
            conversation_id="conv-1",
            turn_id="turn-1",
        ),
        actor=ExternalEventActor(tenant_id="demo", project_id="demo-project"),
        user=ExternalEventUser(user_type="registered", user_id="user-1"),
    )

    try:
        with pytest.raises(TypeError, match="BaseWorkflow subclasses are per-message orchestrators"):
            get_workflow_instance(spec, config, comm_context=ctx)
    finally:
        clear_bundle_loader_caches()


def test_bundle_cache_key_includes_application_id(tmp_path):
    first = BundleSpec(id="site-a", path=str(tmp_path), module="entrypoint")
    second = BundleSpec(id="site-b", path=str(tmp_path), module="entrypoint")

    assert cache_key_for_spec(first) != cache_key_for_spec(second)


def test_bundle_spec_requires_application_id(tmp_path):
    with pytest.raises(ValueError, match="non-empty id"):
        BundleSpec(id="", path=str(tmp_path), module="entrypoint")


def test_evicting_the_builtin_admin_app_keeps_the_platform_modules(tmp_path):
    """The built-in admin app's root is the platform's own plugin package. Evicting it (a reload of
    every app reaches a non-origin worker as a catch-up that evicts each changed app) must not remove
    the platform modules under that folder: a later in-function import would build a second registry
    module with an empty app registry, and that worker would project no app sites."""
    import importlib

    from kdcube_ai_app.infra.plugin import bundle_registry

    admin = bundle_registry._admin_bundle_spec()
    admin_root = Path(admin["path"]).resolve()
    assert Path(bundle_registry.__file__).resolve().parent == admin_root  # the premise

    spec = BundleSpec(id=admin["id"], path=admin["path"], module=admin["module"], singleton=True)
    app_pkg = types.ModuleType("kdcube_bundle_admin_test")
    app_pkg.__path__ = [str(admin_root / "admin_bundle")]
    app_entry = types.ModuleType("kdcube_bundle_admin_test.entrypoint")
    app_entry.__file__ = str(admin_root / "admin_bundle" / "entrypoint.py")
    key = cache_key_for_spec(spec)

    saved = dict(sys.modules)
    try:
        _module_cache[key] = app_entry
        sys.modules[app_pkg.__name__] = app_pkg
        sys.modules[app_entry.__name__] = app_entry
        get_all_before = bundle_registry.get_all
        platform_before = {
            name: module for name, module in sys.modules.items()
            if name == "kdcube_ai_app" or name.startswith("kdcube_ai_app.")
        }

        evict_bundle_scope(spec, drop_sys_modules=True)

        # The app's own code goes; every platform module stays, the same object.
        assert app_pkg.__name__ not in sys.modules and app_entry.__name__ not in sys.modules
        removed = sorted(name for name, module in platform_before.items() if sys.modules.get(name) is not module)
        assert removed == []
        assert sys.modules.get("kdcube_ai_app.infra.plugin.bundle_registry") is bundle_registry
        assert sys.modules.get("kdcube_ai_app.infra.plugin.bundle_loader") is not None
        reimported = importlib.import_module("kdcube_ai_app.infra.plugin.bundle_registry")
        assert reimported is bundle_registry and reimported.get_all is get_all_before
    finally:
        _module_cache.pop(key, None)
        for name in [n for n in sys.modules if n not in saved]:
            sys.modules.pop(name, None)
        sys.modules.update(saved)
