# SPDX-License-Identifier: MIT

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.proc.app_lifecycle import runtime
from kdcube_ai_app.apps.chat.proc.app_lifecycle.runtime import ProcApplicationLifecycle
from kdcube_ai_app.apps.chat.proc.app_lifecycle.supervisor import ApplicationPreparation
from kdcube_ai_app.infra.plugin.app_readiness import (
    ApplicationLifecycleState,
    ApplicationReadinessMode,
    ApplicationReadinessRegistry,
    DesiredApplicationState,
)
from kdcube_ai_app.infra.plugin.bundle_store import BundleEntry, BundlesRegistry


def _registry(path: Path, *, readiness: str = "independent") -> BundlesRegistry:
    return BundlesRegistry(
        default_bundle_id="app@1-0",
        bundles={
            "app@1-0": BundleEntry(
                id="app@1-0",
                path=str(path),
                module="entrypoint",
                singleton=True,
                service={"readiness": readiness},
            )
        },
    )


def _patch_preparation(
    monkeypatch: pytest.MonkeyPatch,
    *,
    started: asyncio.Event | None = None,
    release: asyncio.Event | None = None,
) -> list[str]:
    calls: list[str] = []

    async def _props(**kwargs):
        del kwargs
        return {"feature": {"enabled": True}}

    async def _resolve(application_id, payload, **kwargs):
        del application_id, kwargs
        return payload

    async def _upsert(*args, **kwargs):
        del args, kwargs

    async def _preload(spec, bundle_spec, **kwargs):
        del bundle_spec, kwargs
        calls.append(spec.id)
        if started is not None:
            started.set()
        if release is not None:
            await release.wait()
        return object(), object()

    async def _validate(**kwargs):
        del kwargs

    async def _deploy(**kwargs):
        del kwargs

    monkeypatch.setattr(runtime, "get_bundle_props_from_authority", _props)
    monkeypatch.setattr(runtime, "resolve_git_bundle_entry_async", _resolve)
    monkeypatch.setattr(runtime, "upsert_bundles_async", _upsert)
    monkeypatch.setattr(runtime, "preload_bundle_async", _preload)
    monkeypatch.setattr(runtime, "validate_prepared_application_manifest", _validate)
    monkeypatch.setattr(runtime, "deploy_loaded_bundle_app_resources", _deploy)
    return calls


def _lifecycle(registry: ApplicationReadinessRegistry) -> ProcApplicationLifecycle:
    return ProcApplicationLifecycle(
        tenant="tenant-a",
        project="project-a",
        redis=object(),
        pg_pool=object(),
        concurrency=2,
        retry_initial_seconds=0,
        retry_max_seconds=0,
        registry=registry,
    )


@pytest.mark.asyncio
async def test_loaded_source_is_published_only_after_preparation_succeeds(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    source = tmp_path / "app"
    source.mkdir()
    _patch_preparation(monkeypatch)
    lifecycle = _lifecycle(ApplicationReadinessRegistry())
    entry = _registry(source).bundles["app@1-0"]
    preparation = ApplicationPreparation(
        application_id="app@1-0",
        generation="generation-1",
        readiness=ApplicationReadinessMode.INDEPENDENT,
        payload=entry,
    )

    await lifecycle._prepare(preparation)

    assert lifecycle.loaded_source_diagnostic("app@1-0") == {
        "source": {"mode": "local-path", "path": str(source)},
        "source_generation": runtime.source_generation_for_spec(runtime.bundle_entry_to_spec(entry)),
        "application_generation": "generation-1",
        "path": str(source),
    }

    async def _failed_deploy(**kwargs):
        del kwargs
        raise RuntimeError("widget publication failed")

    monkeypatch.setattr(runtime, "deploy_loaded_bundle_app_resources", _failed_deploy)
    failed = ApplicationPreparation(
        application_id="app@1-0",
        generation="generation-2",
        readiness=ApplicationReadinessMode.INDEPENDENT,
        payload=entry,
    )
    with pytest.raises(RuntimeError, match="widget publication failed"):
        await lifecycle._prepare(failed)

    assert lifecycle.loaded_source_diagnostic("app@1-0")["application_generation"] == "generation-1"
    await lifecycle.shutdown()


@pytest.mark.asyncio
async def test_registry_change_is_the_only_authority_publication_boundary(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    calls: list[int] = []

    async def _reconcile_authority_discovery(**kwargs):
        calls.append(int(kwargs["source_revision"]))

    monkeypatch.setattr(
        runtime,
        "reconcile_authority_discovery",
        _reconcile_authority_discovery,
    )
    _patch_preparation(monkeypatch)
    lifecycle = _lifecycle(ApplicationReadinessRegistry())
    registry = _registry(tmp_path)

    await lifecycle.reconcile(registry)
    await lifecycle.wait_for_current()
    assert calls == []

    await lifecycle.publish_authority_discovery_change(registry)

    await lifecycle.shutdown()
    assert calls == [1]


@pytest.mark.asyncio
async def test_reconcile_publishes_state_without_waiting_for_application_work(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    source = tmp_path / "app"
    source.mkdir()
    started = asyncio.Event()
    release = asyncio.Event()
    calls = _patch_preparation(monkeypatch, started=started, release=release)
    registry = ApplicationReadinessRegistry()
    lifecycle = _lifecycle(registry)

    await lifecycle.reconcile(_registry(source))
    await asyncio.wait_for(started.wait(), timeout=1)

    snapshot = registry.snapshot(
        tenant="tenant-a",
        project="project-a",
        application_id="app@1-0",
    )
    assert snapshot is not None
    assert snapshot.state.value == "preparing"
    assert registry.aggregate(tenant="tenant-a", project="project-a").ready is True

    release.set()
    await asyncio.wait_for(lifecycle.wait_for_current(), timeout=1)
    assert registry.require_ready(
        tenant="tenant-a",
        project="project-a",
        application_id="app@1-0",
    )
    assert calls == ["app@1-0"]
    await lifecycle.shutdown()


@pytest.mark.asyncio
async def test_required_policy_blocks_aggregate_but_does_not_change_generation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    source = tmp_path / "app"
    source.mkdir()
    calls = _patch_preparation(monkeypatch)
    registry = ApplicationReadinessRegistry()
    lifecycle = _lifecycle(registry)

    await lifecycle.reconcile(_registry(source, readiness="independent"))
    await asyncio.wait_for(lifecycle.wait_for_current(), timeout=1)
    before = registry.snapshot(
        tenant="tenant-a",
        project="project-a",
        application_id="app@1-0",
    )
    assert before is not None

    await lifecycle.reconcile(_registry(source, readiness="required"))
    after = registry.snapshot(
        tenant="tenant-a",
        project="project-a",
        application_id="app@1-0",
    )
    assert after is not None
    assert after.readiness is ApplicationReadinessMode.REQUIRED
    assert after.desired_generation == before.desired_generation
    assert after.ready is True
    assert calls == ["app@1-0"]
    await lifecycle.shutdown()


@pytest.mark.asyncio
async def test_source_edit_creates_a_new_generation_and_reprepares_application(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    source = tmp_path / "app"
    source.mkdir()
    widget_source = source / "widget.tsx"
    widget_source.write_text("export const value = 'one';\n", encoding="utf-8")
    calls = _patch_preparation(monkeypatch)
    registry = ApplicationReadinessRegistry()
    lifecycle = _lifecycle(registry)

    await lifecycle.reconcile(_registry(source))
    await asyncio.wait_for(lifecycle.wait_for_current(), timeout=1)
    before = registry.snapshot(
        tenant="tenant-a",
        project="project-a",
        application_id="app@1-0",
    )
    assert before is not None and before.ready

    widget_source.write_text("export const value = 'two-with-new-source';\n", encoding="utf-8")
    await lifecycle.reconcile(_registry(source))
    await asyncio.wait_for(lifecycle.wait_for_current(), timeout=1)
    after = registry.snapshot(
        tenant="tenant-a",
        project="project-a",
        application_id="app@1-0",
    )

    assert after is not None and after.ready
    assert after.desired_generation != before.desired_generation
    assert after.ready_generation == after.desired_generation
    assert calls == ["app@1-0", "app@1-0"]
    await lifecycle.shutdown()


@pytest.mark.asyncio
async def test_only_an_app_with_another_source_or_configuration_counts_as_changed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    for name in ("one", "two"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "entrypoint.py").write_text("VALUE = 1\n", encoding="utf-8")

    def _two(**second) -> BundlesRegistry:
        return BundlesRegistry(
            default_bundle_id="one@1-0",
            bundles={
                "one@1-0": BundleEntry(id="one@1-0", path=str(tmp_path / "one"), module="entrypoint"),
                "two@1-0": BundleEntry(**{"id": "two@1-0", "path": str(tmp_path / "two"), "module": "entrypoint", **second}),
            },
        )

    _patch_preparation(monkeypatch)
    lifecycle = _lifecycle(ApplicationReadinessRegistry())
    assert await lifecycle.changed_application_ids(_two()) == {"one@1-0", "two@1-0"}  # nothing prepared yet

    await lifecycle.reconcile(_two())
    await asyncio.wait_for(lifecycle.wait_for_current(), timeout=1)
    assert await lifecycle.changed_application_ids(_two()) == set()

    assert await lifecycle.changed_application_ids(_two(module="other")) == {"two@1-0"}
    (tmp_path / "two" / "entrypoint.py").write_text("VALUE = 'changed'\n", encoding="utf-8")
    assert await lifecycle.changed_application_ids(_two()) == {"two@1-0"}

    async def _other_props(**kwargs):
        return {"feature": {"enabled": kwargs["bundle_id"] != "one@1-0"}}

    monkeypatch.setattr(runtime, "get_bundle_props_from_authority", _other_props)
    assert await lifecycle.changed_application_ids(_two()) == {"one@1-0", "two@1-0"}
    await lifecycle.shutdown()


async def _two_apps_ready(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Two prepared apps; which app's files are read from now on is noted in ``read``."""
    for name in ("one", "two"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "entrypoint.py").write_text("VALUE = 1\n", encoding="utf-8")
    apps = BundlesRegistry(
        default_bundle_id="one@1-0",
        bundles={
            f"{name}@1-0": BundleEntry(id=f"{name}@1-0", path=str(tmp_path / name), module="entrypoint")
            for name in ("one", "two")
        },
    )
    prepared = _patch_preparation(monkeypatch)
    settings: dict[str, int] = {}

    async def _props(**kwargs):
        return {"value": settings.get(kwargs["bundle_id"], 0)}

    monkeypatch.setattr(runtime, "get_bundle_props_from_authority", _props)
    read: list[str] = []
    fingerprint = runtime.app_source_fingerprint

    async def _noted(spec):
        read.append(spec.id)
        return await fingerprint(spec)

    monkeypatch.setattr(runtime, "app_source_fingerprint", _noted)
    lifecycle = _lifecycle(ApplicationReadinessRegistry())

    async def _reconcile(registry: BundlesRegistry = apps, **kwargs) -> tuple[list[str], list[str]]:
        """(the apps whose files were read, the apps prepared again)"""
        read.clear()
        prepared.clear()
        await lifecycle.reconcile(registry, **kwargs)
        await asyncio.wait_for(lifecycle.wait_for_current(), timeout=1)
        return sorted(read), sorted(prepared)

    assert await _reconcile() == (["one@1-0", "two@1-0"], ["one@1-0", "two@1-0"])
    return apps, settings, lifecycle, _reconcile


@pytest.mark.asyncio
async def test_a_settings_change_reads_the_files_of_its_own_app_only(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _apps, settings, lifecycle, reconcile = await _two_apps_ready(monkeypatch, tmp_path)

    settings["one@1-0"] = 1
    assert await reconcile(force={"one@1-0"}, settings_of="one@1-0") == (["one@1-0"], ["one@1-0"])

    # Another app's settings that changed without a message are still found, without a look at its files.
    settings["two@1-0"] = 1
    assert await reconcile(force={"one@1-0"}, settings_of="one@1-0") == (["one@1-0"], ["one@1-0", "two@1-0"])
    await lifecycle.shutdown()


@pytest.mark.asyncio
async def test_another_apps_edited_files_are_found_by_a_reload_and_by_its_own_settings_change(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    apps, settings, lifecycle, reconcile = await _two_apps_ready(monkeypatch, tmp_path)
    two = tmp_path / "two" / "entrypoint.py"

    two.write_text("VALUE = 'edited'\n", encoding="utf-8")
    assert await reconcile(force={"one@1-0"}, settings_of="one@1-0") == (["one@1-0"], ["one@1-0"])
    # Not taken for known: the question a reload asks still names the app.
    assert await lifecycle.changed_application_ids(apps) == {"two@1-0"}
    assert await reconcile() == (["one@1-0", "two@1-0"], ["two@1-0"])

    two.write_text("VALUE = 'edited once more'\n", encoding="utf-8")
    assert await reconcile(settings_of="two@1-0") == (["two@1-0"], ["two@1-0"])

    # A process that starts knows nothing yet and reads every app.
    fresh = _lifecycle(ApplicationReadinessRegistry())
    assert await fresh.changed_application_ids(apps) == {"one@1-0", "two@1-0"}
    await fresh.shutdown()
    await lifecycle.shutdown()


@pytest.mark.asyncio
async def test_an_app_with_another_source_is_read_whoevers_settings_changed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    apps, _settings, lifecycle, reconcile = await _two_apps_ready(monkeypatch, tmp_path)
    moved = apps.model_copy(deep=True)
    moved.bundles["two@1-0"].path = str(tmp_path / "elsewhere")
    entries = list(moved.bundles.values())

    # Its folder isn't there yet: it is looked for each time, and "unavailable" is never kept.
    for _ in range(2):
        assert (await lifecycle._source_fingerprints(entries, settings_of="one@1-0"))["two@1-0"] == "unavailable"

    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "entrypoint.py").write_text("VALUE = 1\n", encoding="utf-8")
    assert await reconcile(moved, settings_of="one@1-0") == (["one@1-0", "two@1-0"], ["two@1-0"])
    assert await reconcile(moved, settings_of="one@1-0") == (["one@1-0"], [])
    await lifecycle.shutdown()


@pytest.mark.asyncio
async def test_an_app_whose_configuration_cannot_be_read_counts_as_changed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    source = tmp_path / "app"
    source.mkdir()
    _patch_preparation(monkeypatch)

    async def _unreadable(**kwargs):
        raise OSError("configuration is not readable")

    monkeypatch.setattr(runtime, "get_bundle_props_from_authority", _unreadable)
    lifecycle = _lifecycle(ApplicationReadinessRegistry())
    await lifecycle.reconcile(_registry(source))
    await asyncio.wait_for(lifecycle.wait_for_current(), timeout=1)

    # Unreadable both times: the two generations are alike, and that must not read as "nothing changed".
    assert await lifecycle.changed_application_ids(_registry(source)) == {"app@1-0"}
    await lifecycle.shutdown()


@pytest.mark.asyncio
async def test_explicit_retry_reprepares_only_the_selected_application(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    source = tmp_path / "app"
    source.mkdir()
    calls = _patch_preparation(monkeypatch)
    registry = ApplicationReadinessRegistry()
    lifecycle = _lifecycle(registry)

    await lifecycle.reconcile(_registry(source))
    await asyncio.wait_for(lifecycle.wait_for_current(), timeout=1)
    await lifecycle.retry("app@1-0")
    retrying = registry.snapshot(
        tenant="tenant-a",
        project="project-a",
        application_id="app@1-0",
    )
    assert retrying is not None
    assert retrying.ready is False
    assert retrying.state.value in {"pending", "preparing"}
    await asyncio.wait_for(lifecycle.wait_for_current(), timeout=1)

    assert calls == ["app@1-0", "app@1-0"]
    await lifecycle.shutdown()


@pytest.mark.asyncio
async def test_catalog_participant_retries_transient_publication_before_ready(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    source = tmp_path / "app"
    source.mkdir()
    calls = _patch_preparation(monkeypatch)
    attempts = 0

    async def participants(**kwargs):
        del kwargs
        return {"app@1-0"}

    async def publish(**kwargs):
        nonlocal attempts
        del kwargs
        attempts += 1
        if attempts == 1:
            raise RuntimeError("catalog cache unavailable")
        return SimpleNamespace(version="catalog-v2", created=True)

    monkeypatch.setattr(runtime, "authoritative_catalog_participant_ids", participants)
    monkeypatch.setattr(runtime, "publish_authoritative_delegated_catalog", publish)
    registry = ApplicationReadinessRegistry()
    lifecycle = _lifecycle(registry)

    await lifecycle.reconcile(_registry(source))
    await asyncio.wait_for(lifecycle.wait_for_current(), timeout=1)

    snapshot = registry.snapshot(
        tenant="tenant-a",
        project="project-a",
        application_id="app@1-0",
    )
    assert snapshot is not None and snapshot.ready
    assert attempts == 2
    assert calls == ["app@1-0"]
    await lifecycle.shutdown()


def _ready_deprovision_registry() -> ApplicationReadinessRegistry:
    registry = ApplicationReadinessRegistry()
    registry.replace_desired(
        tenant="tenant-a",
        project="project-a",
        applications={
            "remove@1-0": DesiredApplicationState(generation="remove-generation"),
            "stable@1-0": DesiredApplicationState(generation="stable-generation"),
        },
    )
    for application_id, generation in (
        ("remove@1-0", "remove-generation"),
        ("stable@1-0", "stable-generation"),
    ):
        assert registry.transition(
            tenant="tenant-a",
            project="project-a",
            application_id=application_id,
            generation=generation,
            state=ApplicationLifecycleState.READY,
        )
    return registry


@pytest.mark.asyncio
async def test_deprovision_closes_admission_before_quiesce_and_runs_target_hook(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    source = tmp_path / "remove"
    source.mkdir()
    registry = _ready_deprovision_registry()
    lifecycle = _lifecycle(registry)
    calls: list[str] = []

    async def _load(*args, **kwargs):
        del args, kwargs
        calls.append("load")
        return object(), object()

    async def _deprovision(**kwargs):
        assert kwargs["operation_id"] == "operation-a"
        assert kwargs["purge_data"] is True
        calls.append("hook")
        return {"status": "ok", "hook_present": True}

    async def _quiesce():
        target = registry.snapshot(
            tenant="tenant-a",
            project="project-a",
            application_id="remove@1-0",
        )
        sibling = registry.snapshot(
            tenant="tenant-a",
            project="project-a",
            application_id="stable@1-0",
        )
        assert target is not None
        assert target.state is ApplicationLifecycleState.DEPROVISIONING
        assert sibling is not None and sibling.ready
        calls.append("quiesce")
        return {"active_tasks_drained": 1}

    monkeypatch.setattr(runtime, "load_bundle_for_deprovision_async", _load)
    monkeypatch.setattr(runtime, "deprovision_loaded_bundle_app_resources", _deprovision)

    result = await lifecycle.deprovision(
        BundleEntry(
            id="remove@1-0",
            path=str(source),
            module="entrypoint",
            singleton=True,
        ),
        operation_id="operation-a",
        purge_data=True,
        quiesce_runtime=_quiesce,
    )

    assert calls == ["quiesce", "load", "hook"]
    assert result["quiesce"] == {"active_tasks_drained": 1}
    assert registry.snapshot(
        tenant="tenant-a",
        project="project-a",
        application_id="stable@1-0",
    ).ready


@pytest.mark.asyncio
async def test_deprovision_failure_remains_closed_and_records_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    source = tmp_path / "remove"
    source.mkdir()
    registry = _ready_deprovision_registry()
    lifecycle = _lifecycle(registry)

    async def _load(*args, **kwargs):
        del args, kwargs
        return object(), object()

    async def _deprovision(**kwargs):
        del kwargs
        raise RuntimeError("cleanup failed")

    monkeypatch.setattr(runtime, "load_bundle_for_deprovision_async", _load)
    monkeypatch.setattr(runtime, "deprovision_loaded_bundle_app_resources", _deprovision)

    with pytest.raises(RuntimeError, match="cleanup failed"):
        await lifecycle.deprovision(
            BundleEntry(
                id="remove@1-0",
                path=str(source),
                module="entrypoint",
            ),
            operation_id="operation-failed",
            purge_data=False,
        )

    failed = registry.snapshot(
        tenant="tenant-a",
        project="project-a",
        application_id="remove@1-0",
    )
    assert failed is not None
    assert failed.state is ApplicationLifecycleState.DEPROVISION_FAILED
    assert failed.public_unavailable_payload()["retryable"] is False
    assert registry.snapshot(
        tenant="tenant-a",
        project="project-a",
        application_id="stable@1-0",
    ).ready


@pytest.mark.asyncio
async def test_a_running_server_renews_the_versions_it_serves(monkeypatch, tmp_path) -> None:
    """The pages of a version that answers stay, however long its server runs (``app_deployment/storage.py``)."""
    source = tmp_path / "app"
    source.mkdir()
    _patch_preparation(monkeypatch)
    renewed: list[tuple[Path, str]] = []
    done = asyncio.Event()

    async def _storage(**_):
        return tmp_path / "storage"

    async def _renew(storage_root, generation):
        renewed.append((storage_root, generation))
        done.set()

    monkeypatch.setattr(runtime, "resolve_app_storage_root", _storage)
    monkeypatch.setattr(runtime, "renew_version", _renew)
    monkeypatch.setattr(runtime, "RENEW_SERVED_VERSIONS_SECONDS", 0.01)
    readiness = SimpleNamespace(ready=True, desired_generation="new", serving_generation=None)
    lifecycle = _lifecycle(ApplicationReadinessRegistry())
    monkeypatch.setattr(lifecycle.registry, "snapshot", lambda **_: readiness)
    await lifecycle._prepare(ApplicationPreparation(
        application_id="app@1-0", generation="new", readiness=ApplicationReadinessMode.INDEPENDENT,
        payload=_registry(source).bundles["app@1-0"]))
    await asyncio.wait_for(done.wait(), 5)
    assert renewed[0] == (tmp_path / "storage", "new")

    # While the next version is prepared, the present one is the one that answers.
    readiness.ready, readiness.desired_generation, readiness.serving_generation = False, "next", "new"
    renewed.clear()
    await lifecycle._renew_served_versions()
    assert {generation for _root, generation in renewed} == {"new"}

    await lifecycle.shutdown()
    with pytest.raises(asyncio.CancelledError):
        await lifecycle._renewing
