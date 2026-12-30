from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from kdcube_ai_app.apps.chat.proc.rest.integrations import mount_integrations_routers
from kdcube_ai_app.apps.chat.proc.rest.integrations import integrations
from kdcube_ai_app.infra.plugin.bundle_store import BundleEntry, BundlesRegistry


class _Entry:
    def __init__(self, payload):
        self._payload = payload
        for key, value in payload.items():
            setattr(self, key, value)
        self.singleton = bool(payload.get("singleton", False))

    def model_dump(self):
        return dict(self._payload)


class _Registry:
    def __init__(self, *, default_bundle_id: str, bundles: dict[str, _Entry]):
        self.default_bundle_id = default_bundle_id
        self.bundles = bundles


def test_internal_reload_authority_reapplies_registry(monkeypatch):
    app = FastAPI()
    app.state.redis_async = object()
    mount_integrations_routers(app)

    calls: dict[str, object] = {}

    async def fake_reload_registry_from_authority(redis, tenant, project):
        calls["reload"] = (redis, tenant, project)
        return _Registry(
            default_bundle_id="demo.bundle@1.0.0",
            bundles={
                "demo.bundle@1.0.0": _Entry(
                    {
                        "id": "demo.bundle@1.0.0",
                        "path": "/bundles/demo",
                        "module": "demo.entrypoint",
                    }
                )
            },
        )

    async def fake_set_registry_async(registry, default_bundle_id, **kwargs):
        calls["set_registry"] = (registry, default_bundle_id, kwargs)

    def fake_clear_bundle_loader_caches():
        calls["cleared"] = True

    class _Redis:
        async def publish(self, channel, payload):
            calls["publish"] = (channel, payload)
            return 1

    class _Lifecycle:
        async def publish_authority_discovery_change(self, registry):
            calls["authority_discovery"] = registry

        async def versions_kept_serving(self, registry, bundle_ids, **_):
            return set()

        async def reconcile(self, registry, *, force=None, keep_serving=()):
            calls["lifecycle"] = (registry, force)

    app.state.redis_async = _Redis()
    app.state.application_lifecycle = _Lifecycle()

    monkeypatch.setattr(
        integrations,
        "get_settings",
        lambda: SimpleNamespace(
            TENANT="demo-tenant",
            PROJECT="demo-project",
            INSTANCE_ID="proc-test",
        ),
    )
    monkeypatch.setattr(integrations, "_LOCALHOST", {"testclient", "127.0.0.1", "::1"})

    import kdcube_ai_app.infra.plugin.bundle_store as bundle_store
    import kdcube_ai_app.infra.plugin.bundle_registry as bundle_registry
    import kdcube_ai_app.infra.plugin.bundle_loader as bundle_loader

    monkeypatch.setattr(bundle_store, "reload_registry_from_authority", fake_reload_registry_from_authority)
    monkeypatch.setattr(bundle_registry, "set_registry_async", fake_set_registry_async)
    monkeypatch.setattr(bundle_loader, "clear_bundle_loader_caches", fake_clear_bundle_loader_caches)

    client = TestClient(app)
    response = client.post("/internal/bundles/reload-authority", json={})

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.json()["source"] == "authority"
    assert calls["reload"][1:] == ("demo-tenant", "demo-project")
    assert calls["set_registry"][1] == "demo.bundle@1.0.0"
    assert calls["set_registry"][2] == {
        "resolve_git": False,
        "source": "admin.reload-authority",
    }
    assert calls["cleared"] is True
    assert calls["publish"][0] == "kdcube:config:bundles:update:demo-tenant:demo-project"
    published = json.loads(calls["publish"][1])
    assert published["origin_instance_id"] == "proc-test"
    assert published["origin_process_id"] == os.getpid()


def test_internal_reload_authority_evicts_requested_bundle_scope(monkeypatch, tmp_path):
    app = FastAPI()
    mount_integrations_routers(app)
    bundle_path = tmp_path / "demo"
    bundle_path.mkdir()

    calls: dict[str, object] = {}

    class _Lifecycle:
        async def publish_authority_discovery_change(self, registry):
            calls["authority_discovery"] = registry

        async def versions_kept_serving(self, registry, bundle_ids, **_):
            return set()

        async def reconcile(self, registry, *, force=None, keep_serving=()):
            calls["lifecycle"] = (registry, force)

    async def fake_reload_registry_from_authority(redis, tenant, project):
        calls["reload"] = (redis, tenant, project)
        return _Registry(
            default_bundle_id="demo.bundle@1.0.0",
            bundles={
                "demo.bundle@1.0.0": _Entry(
                    {
                        "id": "demo.bundle@1.0.0",
                        "path": str(bundle_path),
                        "module": "demo.entrypoint",
                        "singleton": True,
                    }
                )
            },
        )

    async def fake_set_registry_async(registry, default_bundle_id, **kwargs):
        calls["set_registry"] = (registry, default_bundle_id, kwargs)

    def fake_clear_bundle_loader_caches():
        calls["cleared"] = True

    def fake_evict_bundle_scope(spec, *, drop_sys_modules=True):
        calls["evicted"] = {
            "path": spec.path,
            "module": spec.module,
            "singleton": spec.singleton,
            "drop_sys_modules": drop_sys_modules,
        }
        return {"evicted_modules": 1, "evicted_singletons": 1, "evicted_manifests": 1, "sys_modules_deleted": 2}

    class _Redis:
        async def publish(self, channel, payload):
            calls["publish"] = (channel, payload)
            return 1

    app.state.redis_async = _Redis()
    app.state.application_lifecycle = _Lifecycle()

    monkeypatch.setattr(
        integrations,
        "get_settings",
        lambda: SimpleNamespace(
            TENANT="demo-tenant",
            PROJECT="demo-project",
            INSTANCE_ID="proc-test",
        ),
    )
    monkeypatch.setattr(integrations, "_LOCALHOST", {"testclient", "127.0.0.1", "::1"})

    import kdcube_ai_app.infra.plugin.bundle_store as bundle_store
    import kdcube_ai_app.infra.plugin.bundle_registry as bundle_registry
    import kdcube_ai_app.infra.plugin.bundle_loader as bundle_loader

    monkeypatch.setattr(bundle_store, "reload_registry_from_authority", fake_reload_registry_from_authority)
    monkeypatch.setattr(bundle_registry, "set_registry_async", fake_set_registry_async)
    monkeypatch.setattr(bundle_loader, "clear_bundle_loader_caches", fake_clear_bundle_loader_caches)
    monkeypatch.setattr(bundle_loader, "evict_bundle_scope", fake_evict_bundle_scope)

    async def fake_invalidate_deployed(**kwargs):
        calls["deployed"] = kwargs

    monkeypatch.setattr(
        integrations,
        "_invalidate_deployed_widget_manifests",
        fake_invalidate_deployed,
    )

    client = TestClient(app)
    response = client.post("/internal/bundles/reload-authority", json={"bundle_id": "demo.bundle@1.0.0"})

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.json()["bundle_id"] == "demo.bundle@1.0.0"
    assert response.json()["eviction"]["sys_modules_deleted"] == 2
    assert calls["evicted"] == {
        "path": str(bundle_path),
        "module": "demo.entrypoint",
        "singleton": True,
        "drop_sys_modules": True,
    }
    assert calls["deployed"] == {
        "tenant": "demo-tenant",
        "project": "demo-project",
        "bundle_ids": ["demo.bundle@1.0.0"],
    }
    assert calls["lifecycle"][1] == {"demo.bundle@1.0.0"}
    assert "cleared" not in calls


def test_internal_remove_retires_only_descriptor_absent_bundle(monkeypatch):
    app = FastAPI()
    mount_integrations_routers(app)
    calls: dict[str, object] = {}
    current = _Registry(
        default_bundle_id="stable@1-0",
        bundles={
            "stable@1-0": _Entry(
                {
                    "id": "stable@1-0",
                    "path": "/bundles/stable",
                    "module": "entrypoint",
                }
            )
        },
    )

    class _Redis:
        async def publish(self, channel, payload):
            calls["publish"] = (channel, payload)
            return 2

    class _Lifecycle:
        async def publish_authority_discovery_change(self, registry):
            calls["authority_discovery"] = registry

        async def retire(self, bundle_id, registry):
            calls["lifecycle"] = (bundle_id, registry)

    async def fake_sync_removal(redis, *, tenant, project, bundle_id):
        calls["sync_registry_cache"] = (redis, tenant, project, bundle_id)
        return current

    async def fake_set_registry(registry, default_bundle_id, **kwargs):
        calls["set_registry"] = (registry, default_bundle_id, kwargs)

    def fake_get_all():
        return {
            "removed@1-0": {
                "id": "removed@1-0",
                "path": "/bundles/removed",
                "module": "entrypoint",
                "singleton": False,
            },
            "stable@1-0": {
                "id": "stable@1-0",
                "path": "/bundles/stable",
                "module": "entrypoint",
                "singleton": False,
            },
        }

    def fake_evict(spec, *, drop_sys_modules=True):
        calls["evicted"] = (spec.id, spec.path, drop_sys_modules)
        return {"evicted_modules": 1}

    def fake_invalidate_static(**kwargs):
        calls["invalidated_static"] = kwargs
        return 1

    def fake_stop_sidecars(**kwargs):
        calls["stopped_sidecars"] = kwargs
        return 1

    async def fake_invalidate_deployed(**kwargs):
        calls["invalidated_deployed"] = kwargs

    app.state.redis_async = _Redis()
    app.state.application_lifecycle = _Lifecycle()
    monkeypatch.setattr(
        integrations,
        "get_settings",
        lambda: SimpleNamespace(TENANT="demo-tenant", PROJECT="demo-project"),
    )
    monkeypatch.setattr(integrations, "_LOCALHOST", {"testclient", "127.0.0.1", "::1"})
    monkeypatch.setattr(
        integrations,
        "describe_authoritative_bundle_store",
        lambda tenant, project: {"kind": "bundles-yaml"},
    )
    monkeypatch.setattr(integrations, "_invalidate_deployed_widget_manifests", fake_invalidate_deployed)

    import kdcube_ai_app.apps.chat.sdk.runtime.local_sidecars as local_sidecars
    import kdcube_ai_app.infra.plugin.bundle_loader as bundle_loader
    import kdcube_ai_app.infra.plugin.bundle_registry as bundle_registry
    import kdcube_ai_app.infra.plugin.bundle_store as bundle_store

    monkeypatch.setattr(bundle_store, "sync_registry_after_bundle_removal", fake_sync_removal)
    monkeypatch.setattr(bundle_registry, "get_all", fake_get_all)
    monkeypatch.setattr(bundle_registry, "set_registry_async", fake_set_registry)
    monkeypatch.setattr(bundle_loader, "evict_bundle_scope", fake_evict)
    monkeypatch.setattr(bundle_loader, "invalidate_static_bundle_entrypoint_loads", fake_invalidate_static)
    monkeypatch.setattr(local_sidecars, "stop_local_sidecars_for_bundle_ids", fake_stop_sidecars)

    response = TestClient(app).post(
        "/internal/bundles/remove",
        json={"bundle_id": "removed@1-0"},
    )

    assert response.status_code == 200
    assert response.json()["changed_bundle_ids"] == ["removed@1-0"]
    assert calls["sync_registry_cache"][1:] == (
        "demo-tenant",
        "demo-project",
        "removed@1-0",
    )
    assert calls["set_registry"][0] == {
        "stable@1-0": {
            "id": "stable@1-0",
            "path": "/bundles/stable",
            "module": "entrypoint",
        }
    }
    assert calls["set_registry"][2] == {
        "resolve_git": False,
        "source": "admin.remove-authority",
    }
    assert calls["evicted"] == ("removed@1-0", "/bundles/removed", True)
    assert calls["stopped_sidecars"]["bundle_ids"] == {"removed@1-0"}
    retired_id, lifecycle_registry = calls["lifecycle"]
    assert retired_id == "removed@1-0"
    assert set(lifecycle_registry.bundles) == {"stable@1-0"}
    event = json.loads(calls["publish"][1])
    assert event["op"] == "remove"
    assert event["changed_bundle_ids"] == ["removed@1-0"]
    assert event["bundles"] == {}


def test_internal_remove_rejects_bundle_still_in_descriptor(monkeypatch):
    app = FastAPI()
    app.state.redis_async = object()
    mount_integrations_routers(app)
    monkeypatch.setattr(
        integrations,
        "get_settings",
        lambda: SimpleNamespace(TENANT="demo-tenant", PROJECT="demo-project"),
    )
    monkeypatch.setattr(integrations, "_LOCALHOST", {"testclient", "127.0.0.1", "::1"})

    import kdcube_ai_app.infra.plugin.bundle_store as bundle_store

    async def fake_sync_removal(redis, *, tenant, project, bundle_id):
        del redis, tenant, project
        raise bundle_store.BundleStillDeclaredError(bundle_id)

    monkeypatch.setattr(bundle_store, "sync_registry_after_bundle_removal", fake_sync_removal)

    response = TestClient(app).post(
        "/internal/bundles/remove",
        json={"bundle_id": "still-here@1-0"},
    )

    assert response.status_code == 409
    assert "still present" in response.json()["detail"]


def test_internal_deprovision_quiesces_and_runs_only_declared_target(monkeypatch):
    app = FastAPI()
    mount_integrations_routers(app)
    calls: dict[str, object] = {}
    target = BundleEntry(
        id="remove@1-0",
        path="/bundles/remove",
        module="entrypoint",
        singleton=True,
    )
    authority = BundlesRegistry(
        default_bundle_id="stable@1-0",
        bundles={
            "remove@1-0": target,
            "stable@1-0": BundleEntry(
                id="stable@1-0",
                path="/bundles/stable",
                module="entrypoint",
            ),
        },
    )

    async def _load_registry(redis, tenant, project):
        calls["authority"] = (redis, tenant, project)
        return authority

    class _Processor:
        async def quiesce_application_runtime(self, bundle_id):
            calls["processor"] = bundle_id
            return {"active_tasks_drained": 2}

    class _Lifecycle:
        async def deprovision(self, entry, **kwargs):
            calls["lifecycle_entry"] = entry
            calls["lifecycle_kwargs"] = kwargs
            quiesce = await kwargs["quiesce_runtime"]()
            return {
                "status": "ok",
                "hook_present": True,
                "operation_id": kwargs["operation_id"],
                "purge_data": kwargs["purge_data"],
                "quiesce": quiesce,
            }

    app.state.redis_async = object()
    app.state.processor = _Processor()
    app.state.application_lifecycle = _Lifecycle()
    monkeypatch.setattr(integrations, "load_registry", _load_registry)
    monkeypatch.setattr(
        integrations,
        "get_settings",
        lambda: SimpleNamespace(TENANT="demo-tenant", PROJECT="demo-project"),
    )
    monkeypatch.setattr(integrations, "_LOCALHOST", {"testclient", "127.0.0.1", "::1"})

    import kdcube_ai_app.apps.chat.sdk.runtime.local_sidecars as local_sidecars
    import kdcube_ai_app.infra.plugin.bundle_registry as bundle_registry

    monkeypatch.setattr(bundle_registry, "get_all", lambda: {"remove@1-0": target})
    monkeypatch.setattr(
        local_sidecars,
        "stop_local_sidecars_for_bundle_ids",
        lambda **kwargs: calls.setdefault("sidecars", kwargs) or 1,
    )

    response = TestClient(app).post(
        "/internal/bundles/deprovision",
        json={
            "bundle_id": "remove@1-0",
            "operation_id": "operation-a",
            "purge_data": True,
        },
    )

    assert response.status_code == 200
    assert response.json()["operation"] == "deprovision"
    assert response.json()["purge_data"] is True
    assert calls["processor"] == "remove@1-0"
    assert calls["sidecars"]["bundle_ids"] == {"remove@1-0"}
    assert calls["lifecycle_entry"].id == "remove@1-0"
    assert calls["lifecycle_kwargs"]["operation_id"] == "operation-a"
    assert set(authority.bundles) == {"remove@1-0", "stable@1-0"}


def test_internal_deprovision_rejects_absent_and_default_bundles(monkeypatch):
    app = FastAPI()
    app.state.redis_async = object()
    app.state.application_lifecycle = object()
    mount_integrations_routers(app)
    authority = BundlesRegistry(
        default_bundle_id="default@1-0",
        bundles={
            "default@1-0": BundleEntry(
                id="default@1-0",
                path="/bundles/default",
                module="entrypoint",
            )
        },
    )

    async def _load_registry(*args, **kwargs):
        del args, kwargs
        return authority

    monkeypatch.setattr(integrations, "load_registry", _load_registry)
    monkeypatch.setattr(
        integrations,
        "get_settings",
        lambda: SimpleNamespace(TENANT="demo-tenant", PROJECT="demo-project"),
    )
    monkeypatch.setattr(integrations, "_LOCALHOST", {"testclient", "127.0.0.1", "::1"})
    client = TestClient(app)

    absent = client.post(
        "/internal/bundles/deprovision",
        json={"bundle_id": "absent@1-0", "operation_id": "operation-a"},
    )
    default = client.post(
        "/internal/bundles/deprovision",
        json={"bundle_id": "default@1-0", "operation_id": "operation-b"},
    )

    assert absent.status_code == 409
    assert "before descriptor removal" in absent.json()["detail"]
    assert default.status_code == 409
    assert "default bundle" in default.json()["detail"]


def test_internal_bundle_update_targets_changed_app_and_schedules_preparation(monkeypatch):
    app = FastAPI()
    mount_integrations_routers(app)
    calls: dict[str, object] = {}
    event_order: list[str] = []

    current = BundlesRegistry(
        default_bundle_id="stable@1-0",
        bundles={
            "changed@1-0": BundleEntry(
                id="changed@1-0",
                path="/bundles/changed-old",
                module="entrypoint",
            ),
            "stable@1-0": BundleEntry(
                id="stable@1-0",
                path="/bundles/stable",
                module="entrypoint",
            ),
        },
    )

    class _Redis:
        async def publish(self, channel, payload):
            calls["publish"] = (channel, payload)
            return 1

    class _Lifecycle:
        async def publish_authority_discovery_change(self, registry):
            calls["authority_discovery"] = registry
            event_order.append("authority_discovery")

        async def versions_kept_serving(self, registry, bundle_ids, **_):
            return set()

        async def reconcile(self, registry, *, force=None, keep_serving=()):
            calls["lifecycle"] = (registry, force)
            event_order.append("lifecycle")

    app.state.redis_async = _Redis()
    app.state.application_lifecycle = _Lifecycle()

    async def _load_registry(redis, tenant, project):
        del redis
        calls["load"] = (tenant, project)
        return current

    async def _save_registry(redis, registry, tenant, project, **kwargs):
        del redis
        calls["save"] = (registry, tenant, project, kwargs)
        event_order.append("durable_save")

    async def _set_registry(registry, default_bundle_id, **kwargs):
        calls["set_registry"] = (registry, default_bundle_id, kwargs)
        event_order.append("process_registry")

    def _evict(spec, *, drop_sys_modules=True):
        calls.setdefault("evicted", []).append((spec.id, spec.path, drop_sys_modules))
        return {}

    def _invalidate_static(**kwargs):
        calls.setdefault("invalidated", []).append(kwargs)
        return 1

    async def _invalidate_deployed(**kwargs):
        calls["deployed"] = kwargs

    monkeypatch.setattr(
        integrations,
        "get_settings",
        lambda: SimpleNamespace(TENANT="demo-tenant", PROJECT="demo-project"),
    )
    monkeypatch.setattr(integrations, "_LOCALHOST", {"testclient", "127.0.0.1", "::1"})
    monkeypatch.setattr(integrations, "_invalidate_deployed_widget_manifests", _invalidate_deployed)

    import kdcube_ai_app.infra.plugin.bundle_store as bundle_store
    import kdcube_ai_app.infra.plugin.bundle_registry as bundle_registry
    import kdcube_ai_app.infra.plugin.bundle_loader as bundle_loader
    import kdcube_ai_app.apps.chat.sdk.runtime.local_sidecars as local_sidecars

    monkeypatch.setattr(bundle_store, "load_registry", _load_registry)
    monkeypatch.setattr(bundle_store, "save_registry", _save_registry)
    monkeypatch.setattr(bundle_registry, "set_registry_async", _set_registry)
    monkeypatch.setattr(bundle_loader, "evict_bundle_scope", _evict)
    monkeypatch.setattr(bundle_loader, "invalidate_static_bundle_entrypoint_loads", _invalidate_static)
    monkeypatch.setattr(local_sidecars, "stop_local_sidecars_for_bundle_ids", lambda **kwargs: 0)

    client = TestClient(app)
    response = client.post(
        "/internal/bundles/update",
        json={
            "op": "merge",
            "bundles": {
                "changed@1-0": {
                    "id": "changed@1-0",
                    "path": "/bundles/changed-new",
                    "module": "entrypoint",
                }
            },
        },
    )

    assert response.status_code == 200
    assert calls["set_registry"][2] == {
        "resolve_git": False,
        "source": "admin.save",
    }
    assert calls["evicted"] == [("changed@1-0", "/bundles/changed-new", True)]
    assert calls["invalidated"] == [{
        "bundle_id": "changed@1-0",
        "tenant": "demo-tenant",
        "project": "demo-project",
    }]
    lifecycle_registry, force = calls["lifecycle"]
    assert set(lifecycle_registry.bundles) == {
        "changed@1-0",
        "kdcube.admin",
        "stable@1-0",
    }
    assert force == {"changed@1-0"}
    assert event_order.index("durable_save") < event_order.index("authority_discovery")
    assert event_order.index("authority_discovery") < event_order.index("process_registry")
    assert event_order.index("authority_discovery") < event_order.index("lifecycle")


def _reload_two_apps(monkeypatch, *, changed: set[str], payload: dict, lifecycle: bool = True, serving: str = ""):
    """Post one reload to a server that serves two apps; returns the answer and what it did.

    ``serving`` names the app whose present version can go on answering.
    """
    import kdcube_ai_app.infra.plugin.bundle_loader as bundle_loader
    import kdcube_ai_app.infra.plugin.bundle_registry as bundle_registry
    import kdcube_ai_app.infra.plugin.bundle_snapshot as bundle_snapshot
    import kdcube_ai_app.infra.plugin.bundle_store as bundle_store

    seen: dict[str, object] = {"cleared": False, "evicted": [], "discovery": 0, "force": None}
    held = {name: {"id": name, "path": f"/bundles/old/{name}", "module": "entrypoint"} for name in ("one@1-0", "two@1-0")}

    async def _reload(redis, tenant, project):
        return _Registry(
            default_bundle_id="one@1-0",
            bundles={name: _Entry({**item, "path": f"/bundles/new/{name}"}) for name, item in held.items()},
        )

    async def _set(registry, default_bundle_id, **kwargs):
        held.update(registry)

    async def _manifests(*, tenant, project, bundle_ids):
        seen["manifests"] = list(bundle_ids)

    async def _activation(entry, **_):
        return None, {"mode": "mounted", "path": entry["path"]}

    class _Redis:
        async def publish(self, channel, message):
            seen["announced"] = json.loads(message)["changed_bundle_ids"]
            return 1

    class _Lifecycle:
        async def publish_authority_discovery_change(self, registry):
            seen["discovery"] += 1

        async def changed_application_ids(self, registry):
            return set(changed)

        async def versions_kept_serving(self, registry, bundle_ids, **_):
            return {serving} & set(bundle_ids)

        def evict_unless_serving(self, spec):
            if spec.path != f"/bundles/old/{serving}":
                seen["evicted"].append(spec.path)
            return {}

        async def reconcile(self, registry, *, force=None, keep_serving=()):
            seen["force"], seen["keep_serving"] = set(force), set(keep_serving)

    app = FastAPI()
    mount_integrations_routers(app)
    app.state.redis_async = _Redis()
    if lifecycle:
        app.state.application_lifecycle = _Lifecycle()
    else:
        async def _discovery(*args, **kwargs):
            seen["discovery"] += 1

        monkeypatch.setattr(integrations, "_publish_authority_discovery_change", _discovery)
    monkeypatch.setattr(
        integrations, "get_settings",
        lambda: SimpleNamespace(TENANT="demo-tenant", PROJECT="demo-project", INSTANCE_ID="proc-test"),
    )
    monkeypatch.setattr(integrations, "_LOCALHOST", {"testclient"})
    monkeypatch.setattr(integrations, "_invalidate_deployed_widget_manifests", _manifests)
    monkeypatch.setattr(bundle_store, "reload_registry_from_authority", _reload)
    monkeypatch.setattr(bundle_registry, "set_registry_async", _set)
    monkeypatch.setattr(bundle_registry, "get_all", lambda: dict(held))
    monkeypatch.setattr(bundle_snapshot, "prepare_activation", _activation)
    monkeypatch.setattr(bundle_loader, "clear_bundle_loader_caches", lambda: seen.update(cleared=True))
    monkeypatch.setattr(bundle_loader, "evict_bundle_scope", lambda spec, **kwargs: seen["evicted"].append(spec.path) or {})
    return TestClient(app).post("/internal/bundles/reload-authority", json=payload), seen


def test_a_reload_of_only_what_changed_leaves_the_other_apps_serving(monkeypatch):
    response, seen = _reload_two_apps(monkeypatch, changed={"two@1-0"}, payload={"only_changed": True})

    assert response.status_code == 200
    assert response.json()["changed_bundle_ids"] == ["two@1-0"]
    assert (seen["force"], seen["announced"], seen["manifests"]) == ({"two@1-0"}, ["two@1-0"], ["two@1-0"])
    assert seen["evicted"] == ["/bundles/old/two@1-0", "/bundles/new/two@1-0"]
    assert seen["cleared"] is False
    assert seen["discovery"] == 1


@pytest.mark.parametrize("payload", [{"only_changed": True}, {"bundle_id": "two@1-0"}], ids=["changed", "named"])
def test_a_reload_removes_nothing_of_a_version_that_goes_on_answering(monkeypatch, payload):
    response, seen = _reload_two_apps(monkeypatch, changed={"two@1-0"}, payload=payload, serving="two@1-0")

    assert response.status_code == 200
    assert response.json()["kept_serving_bundle_ids"] == ["two@1-0"]
    assert (seen["force"], seen["keep_serving"]) == ({"two@1-0"}, {"two@1-0"})
    # The new version's code is loaded fresh; the old one's code and its pages stay until the switch.
    assert seen["evicted"] == ["/bundles/new/two@1-0"]
    assert seen["manifests"] == []


def test_a_reload_of_everything_keeps_no_old_version(monkeypatch):
    response, seen = _reload_two_apps(monkeypatch, changed=set(), payload={}, serving="two@1-0")

    assert response.json()["kept_serving_bundle_ids"] == []
    assert seen["cleared"] is True and seen["keep_serving"] == set()


def test_a_reload_without_a_change_touches_no_app_and_still_publishes_the_sign_in_providers(monkeypatch):
    response, seen = _reload_two_apps(monkeypatch, changed=set(), payload={"only_changed": True})

    assert response.status_code == 200
    assert response.json()["changed_bundle_ids"] == []
    assert (seen["force"], seen["announced"], seen["evicted"], seen["cleared"]) == (set(), [], [], False)
    assert seen["discovery"] == 1


def test_a_plain_reload_still_prepares_every_app(monkeypatch):
    for payload, lifecycle in (({}, True), ({"only_changed": True}, False)):  # the second can't tell what changed
        response, seen = _reload_two_apps(monkeypatch, changed=set(), payload=payload, lifecycle=lifecycle)
        assert response.status_code == 200
        assert response.json()["changed_bundle_ids"] == ["one@1-0", "two@1-0"]
        assert seen["announced"] == ["one@1-0", "two@1-0"]
        assert seen["cleared"] is True


def test_only_changed_is_refused_for_one_named_app(monkeypatch):
    response, seen = _reload_two_apps(monkeypatch, changed=set(), payload={"only_changed": True, "bundle_id": "one@1-0"})

    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "bundle_reload_only_changed_is_for_all"
    assert seen["discovery"] == 0
