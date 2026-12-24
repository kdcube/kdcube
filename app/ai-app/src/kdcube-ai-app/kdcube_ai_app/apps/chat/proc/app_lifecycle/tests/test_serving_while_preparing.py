# SPDX-License-Identifier: MIT

"""An app's present version answers until its new one is prepared.

Before, a reload announced the new version, removed the old one and then prepared: on a deployment with one server the
app answered 503 for all that time.
"""

from __future__ import annotations

import asyncio
import os
import sys
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.proc.app_lifecycle import runtime
from kdcube_ai_app.apps.chat.proc.app_lifecycle.runtime import ProcApplicationLifecycle
from kdcube_ai_app.apps.chat.sdk.runtime import bundle_scheduler, local_sidecars
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus import worker as data_bus
from kdcube_ai_app.infra.plugin import app_readiness, bundle_loader, bundle_store
from kdcube_ai_app.infra.plugin.app_readiness import (
    ApplicationLifecycleState,
    ApplicationNotReadyError,
    ApplicationReadinessRegistry,
)
from kdcube_ai_app.infra.plugin.bundle_loader import BundleSpec, evict_inactive_specs, load_bundle_manifest
from kdcube_ai_app.infra.plugin.bundle_store import BundleEntry, BundlesRegistry

APP = "app@1-0"
T, P = "tenant-a", "project-a"
CHECK_PAGES = runtime.validate_prepared_application_manifest
WHERE = {"tenant": T, "project": P, "application_id": APP}

ENTRYPOINT = '''
from kdcube_ai_app.infra.plugin.bundle_loader import bundle_entrypoint
from .answers import VERSION

@bundle_entrypoint(name="app", version="1", priority=1)
class App:
    version = VERSION

    def late(self):
        from .late import VERSION as late_version
        return late_version
'''


class World:
    """One process: its registry of apps, its lifecycle, and what a call meets."""

    def __init__(self, folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.folder = folder
        self.readiness = ApplicationReadinessRegistry()
        self.lifecycle = ProcApplicationLifecycle(
            tenant=T, project=P, redis=object(), pg_pool=object(), concurrency=2,
            retry_initial_seconds=0.01, retry_max_seconds=0.01, registry=self.readiness,
        )
        self.gates: dict[str, asyncio.Event] = {}
        self.broken: set[str] = set()
        self.settings: dict = {}
        self.registry = BundlesRegistry()
        monkeypatch.setattr(app_readiness, "application_readiness_registry", self.readiness)

        async def props(**_):
            return dict(self.settings)

        async def resolve(_application_id, payload, **_):
            return payload

        async def nothing(*_, **__):
            return None

        async def preload(spec, _bundle_spec, **_):
            version = Path(spec.path).name
            if version in self.gates:
                await self.gates[version].wait()
            if version in self.broken:
                raise RuntimeError(f"{version} can't start")
            load_bundle_manifest(spec, bundle_id=spec.id)
            return object(), object()

        async def load_registry(*_, **__):
            return self.registry

        monkeypatch.setattr(runtime, "get_bundle_props_from_authority", props)
        monkeypatch.setattr(runtime, "resolve_git_bundle_entry_async", resolve)
        monkeypatch.setattr(runtime, "upsert_bundles_async", nothing)
        monkeypatch.setattr(runtime, "preload_bundle_async", preload)
        monkeypatch.setattr(runtime, "validate_prepared_application_manifest", nothing)
        monkeypatch.setattr(runtime, "deploy_loaded_bundle_app_resources", nothing)
        monkeypatch.setattr(bundle_store, "load_registry", load_registry)

    def spec(self, version: str) -> BundleSpec:
        return BundleSpec(id=APP, path=str(self.folder / version), module="entrypoint", singleton=False)

    def announce(self, version: str, *, git: bool = True, commit: str = "", readiness: str = "required") -> None:
        """What a reload reads from the descriptor."""
        path = self.folder / version
        if not path.exists():
            path.mkdir()
            (path / "entrypoint.py").write_text(ENTRYPOINT, encoding="utf-8")
            for name in ("answers", "late"):
                (path / f"{name}.py").write_text(f"VERSION = {version!r}\n", encoding="utf-8")
        source = {"repo": "https://example.com/apps.git", "ref": version} if git else {}
        if commit:
            source = {"activation": {"commit": commit}}
        self.registry = BundlesRegistry(default_bundle_id=APP, bundles={APP: BundleEntry(
            id=APP, path=str(path), module="entrypoint", service={"readiness": readiness}, **source)})

    async def reload(self, version: str, **options) -> set[str]:
        """The steps of both reload paths, in their order."""
        self.announce(version, **options)
        kept = await self.lifecycle.versions_kept_serving(self.registry, {APP})
        self.lifecycle.evict_unless_serving(self.spec(version))
        await self.lifecycle.reconcile(self.registry, force={APP}, keep_serving=kept)
        return kept

    async def change_settings(self, *, told: bool = True, **settings) -> None:
        """Told, as the message about new settings does it; not told, as the next look at the registry finds them."""
        self.settings = settings
        kept = await self.lifecycle.versions_kept_serving(self.registry, {APP}, settings_only=True) if told else ()
        await self.lifecycle.reconcile(self.registry, force={APP} if told else (), keep_serving=kept)

    async def settled(self) -> None:
        await asyncio.wait_for(self.lifecycle.wait_for_current(), timeout=5)

    async def call(self) -> str:
        """A request: admitted, resolved, and answered by the code it was resolved to."""
        self.readiness.require_ready(**WHERE)
        found = await bundle_store.resolve_bundle_spec_from_store(object(), tenant=T, project=P, bundle_id=APP)
        spec = BundleSpec(id=found.id, path=found.path, module=found.module, singleton=False)
        module = bundle_loader._resolve_module(spec)
        return module.App.version

    def snapshot(self):
        return self.readiness.snapshot(**WHERE)


@pytest.fixture
def world(tmp_path, monkeypatch):
    before = set(sys.modules)
    path_before = list(sys.path)
    monkeypatch.setenv("BUNDLE_STORAGE_ROOT", str(tmp_path / "storage"))
    monkeypatch.setattr(bundle_loader, "_bundle_venv_dir", lambda bundle_id: tmp_path / "venvs" / bundle_id)
    apps = tmp_path / "apps"
    apps.mkdir()
    yield World(apps, monkeypatch)
    bundle_loader.clear_bundle_loader_caches()
    for name in set(sys.modules) - before:
        if name.startswith("kdcube_bundle_") or name in {"entrypoint", "answers", "late"}:
            sys.modules.pop(name, None)
    sys.path[:] = path_before


@pytest.mark.asyncio
async def test_the_old_version_answers_until_the_new_one_is_prepared(world):
    await world.reload("v1")
    await world.settled()
    assert await world.call() == "v1"

    world.gates["v2"] = asyncio.Event()
    assert await world.reload("v2") == {APP}
    for _ in range(5):
        await asyncio.sleep(0)
        assert await world.call() == "v1"
    assert world.snapshot().state is ApplicationLifecycleState.PREPARING
    assert world.snapshot().ready is False and world.snapshot().available is True

    world.gates["v2"].set()
    await world.settled()
    assert await world.call() == "v2"
    assert world.snapshot().ready is True
    await world.lifecycle.shutdown()


@pytest.mark.asyncio
async def test_between_the_descriptor_and_the_announcement_a_call_runs_what_is_loaded(world):
    """The descriptor names the new version a moment before this process is told."""
    await world.reload("v1")
    await world.settled()
    world.announce("v2")
    assert await world.call() == "v1"
    await world.lifecycle.shutdown()


@pytest.mark.asyncio
async def test_the_pages_of_an_apps_site_run_the_version_that_serves(world):
    from kdcube_ai_app.apps.chat.proc.rest.integrations.integrations import running_site_spec

    def site(version: str):
        """The site catalog names a new version as soon as the descriptor does."""
        target = SimpleNamespace(path=str(world.folder / version), module="entrypoint", singleton=False)
        return SimpleNamespace(tenant=T, project=P), SimpleNamespace(application_id=APP, target=target)

    await world.reload("v1")
    await world.settled()
    world.gates["v2"] = asyncio.Event()
    await world.reload("v2")
    assert running_site_spec(*site("v2")).path.endswith("v1")
    world.gates["v2"].set()
    await world.settled()
    assert running_site_spec(*site("v2")).path.endswith("v2")
    await world.lifecycle.shutdown()


@pytest.mark.asyncio
async def test_a_new_version_that_cannot_start_leaves_the_app_available_and_says_so(world):
    await world.reload("v1")
    await world.settled()
    world.broken.add("v2")
    await world.reload("v2")
    await asyncio.sleep(0.05)

    assert await world.call() == "v1"
    seen = world.snapshot()
    assert seen.ready is False and "can't start" in (seen.error_message or "")
    diagnostic = seen.diagnostic_payload()
    assert diagnostic["available"] is True
    assert diagnostic["serving_generation"] not in (None, diagnostic["desired_generation"])
    assert world.lifecycle.loaded_source_diagnostic(APP)["path"].endswith("v1")
    # The server goes on taking calls: this app is required, and it answers.
    assert world.readiness.aggregate(tenant=T, project=P).ready is True

    # An administrator's retry doesn't take the working version away either.
    await world.lifecycle.retry(APP)
    assert await world.call() == "v1"
    await world.lifecycle.shutdown()


@pytest.mark.asyncio
async def test_a_third_version_replaces_one_that_never_became_ready(world):
    await world.reload("v1")
    await world.settled()
    world.gates["v2"] = asyncio.Event()
    await world.reload("v2")
    await asyncio.sleep(0)
    world.gates["v3"] = asyncio.Event()
    assert await world.reload("v3") == {APP}
    await asyncio.sleep(0)
    assert await world.call() == "v1"
    world.gates["v3"].set()
    await world.settled()
    assert await world.call() == "v3"
    await world.lifecycle.shutdown()


@pytest.mark.asyncio
async def test_going_back_to_the_version_that_still_serves_has_no_gap(world):
    await world.reload("v1")
    await world.settled()
    world.broken.add("v2")
    await world.reload("v2")
    await asyncio.sleep(0.02)
    assert await world.reload("v1") == {APP}
    assert await world.call() == "v1"
    await world.settled()
    assert await world.call() == "v1" and world.snapshot().ready is True
    await world.lifecycle.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["edited-folder", "same-version-again"])
async def test_a_change_inside_the_same_folder_is_as_before(world, case):
    """Its files have changed already, or a fresh load was asked for: there is no old version to go on with."""
    git = case == "same-version-again"
    await world.reload("v1", git=git)
    await world.settled()
    world.gates["v1"] = asyncio.Event()
    assert await world.reload("v1", git=git) == set()
    with pytest.raises(ApplicationNotReadyError):
        world.readiness.require_ready(**WHERE)
    world.gates["v1"].set()
    await world.settled()
    assert await world.call() == "v1"
    await world.lifecycle.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("shared", ["own-python-environment", "plain-imports", "sidecar"])
async def test_an_app_with_something_all_its_versions_share_is_not_kept(world, monkeypatch, tmp_path, shared):
    await world.reload("v1")
    await world.settled()
    if shared == "own-python-environment":
        (tmp_path / "venvs" / APP).mkdir(parents=True)
    elif shared == "plain-imports":
        monkeypatch.syspath_prepend(str(world.folder / "v1"))
        __import__("answers")
    else:
        monkeypatch.setattr(local_sidecars, "has_running_local_sidecar", lambda **_: True)
    world.gates["v2"] = asyncio.Event()
    assert await world.reload("v2") == set()
    with pytest.raises(ApplicationNotReadyError):
        world.readiness.require_ready(**WHERE)
    world.gates["v2"].set()
    await world.settled()
    assert await world.call() == "v2"
    await world.lifecycle.shutdown()


@pytest.mark.asyncio
async def test_a_call_that_began_in_the_old_version_ends_in_it(world, monkeypatch):
    """Its code stays for a while after the switch, its background work doesn't."""
    monkeypatch.setattr(runtime, "REPLACED_VERSION_GRACE_SECONDS", 0.1)
    await world.reload("v1")
    await world.settled()
    old = world.spec("v1")
    running_call = bundle_loader._resolve_module(old).App()
    scope = bundle_loader.BundleBackgroundScope(
        cache_key=bundle_loader.cache_key_for_spec(old),
        load_key=f"{bundle_loader.cache_key_for_spec(old)}::{T}::{P}",
        generation=bundle_loader._bundle_scope_generations.setdefault(bundle_loader.cache_key_for_spec(old), 0),
    )
    background = bundle_loader.start_bundle_background_task(
        lambda _scope: asyncio.Event().wait(), name="loop", scope=scope)

    await world.reload("v2")
    assert not background.done()
    await world.settled()
    await asyncio.sleep(0)
    assert background.cancelled()
    # Its first import of a module of its own, after the switch.
    assert running_call.late() == "v1"
    assert bundle_loader.cache_key_for_spec(old) in bundle_loader._module_cache

    await asyncio.sleep(0.15)
    assert bundle_loader.cache_key_for_spec(old) not in bundle_loader._module_cache
    assert await world.call() == "v2"
    await world.lifecycle.shutdown()


@pytest.mark.asyncio
async def test_old_exported_versions_go_a_while_after_the_new_one_answers(world, monkeypatch, tmp_path):
    """An app at a commit of its folder: the two newest exports stay, and what some process ran lately."""
    exports = tmp_path / "managed" / APP / "snapshots"
    exports.mkdir(parents=True)
    world.folder = exports

    class Redis:
        answers = False

        async def zrangebyscore(self, *_):
            if not self.answers:
                raise ConnectionError("Redis is away")
            return [str(exports / "v2").encode()]

    world.lifecycle.redis = Redis()
    monkeypatch.setattr(runtime, "prune_snapshots", partial(runtime.prune_snapshots, managed_root=tmp_path / "managed"))
    for age, version in enumerate(("v1", "v2", "v3", "v4", "v5")):
        await world.reload(version, git=False, commit=version)
        os.utime(exports / version, (1000 + age, 1000 + age))
        await world.settled()
    assert {p.name for p in exports.iterdir()} == {"v1", "v2", "v3", "v4", "v5"}  # not before the grace has passed

    monkeypatch.setattr(runtime, "REPLACED_VERSION_GRACE_SECONDS", 0)
    await world.reload("v5", git=False, commit="v5")
    await world.settled()
    await asyncio.gather(*world.lifecycle._pruning.values())
    assert len(list(exports.iterdir())) == 5  # nobody can say what the other processes run

    world.lifecycle.redis.answers = True
    world.lifecycle._prune_later(APP)
    await asyncio.gather(*world.lifecycle._pruning.values())
    assert {p.name for p in exports.iterdir()} == {"v2", "v4", "v5"}
    assert await world.call() == "v5"
    await world.lifecycle.shutdown()


@pytest.mark.asyncio
async def test_a_version_wanted_again_within_the_grace_is_not_dropped_by_its_timer(world, monkeypatch):
    monkeypatch.setattr(runtime, "REPLACED_VERSION_GRACE_SECONDS", 0.05)
    for version in ("v1", "v2", "v1"):
        await world.reload(version)
        await world.settled()
    await asyncio.sleep(0.1)
    assert bundle_loader.cache_key_for_spec(world.spec("v1")) in bundle_loader._module_cache
    assert bundle_loader.cache_key_for_spec(world.spec("v2")) not in bundle_loader._module_cache
    assert await world.call() == "v1"
    await world.lifecycle.shutdown()


@pytest.mark.asyncio
async def test_a_cleanup_while_the_new_version_is_prepared_spares_the_serving_one(world):
    await world.reload("v1")
    await world.settled()
    loaded = bundle_loader._resolve_module(world.spec("v1"))
    world.gates["v2"] = asyncio.Event()
    await world.reload("v2")
    evict_inactive_specs(active_specs=[world.spec("v2"), *world.lifecycle.serving_specs()])
    assert bundle_loader._module_cache[bundle_loader.cache_key_for_spec(world.spec("v1"))] is loaded
    await world.lifecycle.shutdown()


@pytest.mark.asyncio
async def test_a_removed_app_stops_at_once_also_while_its_new_version_is_prepared(world):
    await world.reload("v1")
    await world.settled()
    world.gates["v2"] = asyncio.Event()
    await world.reload("v2")
    await world.lifecycle.retire(APP, BundlesRegistry())
    with pytest.raises(ApplicationNotReadyError):
        world.readiness.require_ready(**WHERE)
    assert bundle_loader.cache_key_for_spec(world.spec("v1")) not in bundle_loader._module_cache
    await world.lifecycle.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("consumer", ["data-bus", "scheduled-jobs"])
async def test_the_bus_and_the_jobs_stay_on_the_old_version_and_then_move(world, monkeypatch, consumer):
    """Only the gap used to restart them. Their handlers and times can be the same in both versions."""
    handler = SimpleNamespace(subject="s", operation_id="o", method_name="m", partition_by="none", ordering="none",
                              idempotency="none", user_types=(), roles=(), max_concurrency=1, delivery="durable",
                              operation_id_explicit=False, admission=None)
    job = SimpleNamespace(alias="job", method_name="run", cron_expression="0 3 * * *", expr_config=None,
                          timezone=None, tz_config=None, span="process")
    manifest = SimpleNamespace(data_bus_handlers=(handler,), scheduled_jobs=(job,), allowed_roles=())
    started: list[str] = []

    async def props(*_, **__):
        return {}

    async def config(**_):
        return SimpleNamespace()

    async def run_job(*, bundle_spec, **_):
        started.append(Path(bundle_spec.path).name)
        await asyncio.Event().wait()

    class Worker:
        def __init__(self, *, bundle_spec, **_):
            self.spec = bundle_spec
            self.stopped = asyncio.Event()

        async def run(self):
            started.append(Path(self.spec.path).name)
            await self.stopped.wait()

        def stop(self):
            self.stopped.set()

    monkeypatch.setattr(bundle_store, "get_bundle_props", props)
    if consumer == "data-bus":
        monkeypatch.setattr(data_bus, "load_bundle_manifest", lambda *_, **__: manifest)
        monkeypatch.setattr(data_bus, "apply_bundle_overrides", lambda value, *_, **__: value)
        monkeypatch.setattr(data_bus, "resolve_handler_admission", lambda *_: ((), ()))
        monkeypatch.setattr(data_bus, "DataBusBundleWorker", Worker)
        monkeypatch.setattr(data_bus.DataBusRuntimeManager, "_start_retention_sweep", lambda self: None)
        manager = data_bus.DataBusRuntimeManager(redis=object(), redis_url=None, tenant=T, project=P, instance_id="i")
    else:
        monkeypatch.setattr(bundle_loader, "load_bundle_manifest", lambda *_, **__: manifest)
        monkeypatch.setattr(bundle_scheduler, "_run_job_loop", run_job)
        manager = bundle_scheduler.BundleSchedulerManager(redis=object(), tenant=T, project=P, instance_id="i")
    monkeypatch.setattr(bundle_scheduler, "_make_headless_config", config)

    async def reconciled() -> list[str]:
        await manager.reconcile(world.registry)
        await asyncio.sleep(0)
        return started

    await world.reload("v1")
    await world.settled()
    assert await reconciled() == ["v1"]
    world.gates["v2"] = asyncio.Event()
    await world.reload("v2")
    assert await reconciled() == ["v1"]
    world.gates["v2"].set()
    await world.settled()
    assert await reconciled() == ["v1", "v2"]
    assert await reconciled() == ["v1", "v2"]
    await manager.shutdown()
    await world.lifecycle.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("told", [True, False], ids=["told", "written-by-hand"])
@pytest.mark.parametrize("shared", ["nothing", "own-python-environment", "sidecar"])
async def test_new_settings_alone_leave_the_app_answering_with_its_loaded_code(world, monkeypatch, tmp_path, told, shared):
    """Also for an app whose versions can't run side by side: here there is only one."""
    await world.reload("v1")
    await world.settled()
    if shared == "own-python-environment":
        (tmp_path / "venvs" / APP).mkdir(parents=True)
    elif shared == "sidecar":
        monkeypatch.setattr(local_sidecars, "has_running_local_sidecar", lambda **_: True)
    await world.call()
    code = bundle_loader._module_cache[bundle_loader.cache_key_for_spec(world.spec("v1"))]
    before = world.snapshot().desired_generation

    world.gates["v1"] = asyncio.Event()
    await world.change_settings(told=told, colour="blue")
    for _ in range(5):
        await asyncio.sleep(0)
        assert await world.call() == "v1"
    assert world.snapshot().ready is False and world.snapshot().available is True

    world.gates["v1"].set()
    await world.settled()
    seen = world.snapshot()
    assert seen.ready is True and before != seen.desired_generation == seen.serving_generation
    assert bundle_loader._module_cache[bundle_loader.cache_key_for_spec(world.spec("v1"))] is code
    assert await world.call() == "v1"
    await world.lifecycle.shutdown()


@pytest.mark.asyncio
async def test_new_settings_together_with_a_new_version(world):
    await world.reload("v1")
    await world.settled()
    world.gates["v2"] = asyncio.Event()
    world.settings = {"colour": "blue"}
    assert await world.reload("v2") == {APP}
    assert await world.call() == "v1"
    world.gates["v2"].set()
    await world.settled()
    assert await world.call() == "v2" and world.snapshot().ready is True
    await world.lifecycle.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("told", [True, False], ids=["told", "written-by-hand"])
async def test_new_settings_while_another_version_is_prepared(world, told):
    await world.reload("v1")
    await world.settled()
    world.gates["v2"] = asyncio.Event()
    await world.reload("v2")
    await asyncio.sleep(0)
    await world.change_settings(told=told, colour="blue")
    await asyncio.sleep(0)
    assert await world.call() == "v1"
    world.gates["v2"].set()
    await world.settled()
    assert await world.call() == "v2" and world.snapshot().ready is True
    await world.lifecycle.shutdown()


@pytest.mark.asyncio
async def test_settings_the_app_cannot_be_prepared_with_leave_it_available_and_say_so(world):
    await world.reload("v1")
    await world.settled()
    world.broken.add("v1")
    await world.change_settings(colour="unknown")
    await asyncio.sleep(0.05)
    assert await world.call() == "v1"
    assert world.snapshot().ready is False and "can't start" in (world.snapshot().error_message or "")

    world.broken.clear()
    await world.change_settings(colour="blue")
    await world.settled()
    assert await world.call() == "v1" and world.snapshot().ready is True
    await world.lifecycle.shutdown()


@pytest.mark.asyncio
async def test_a_page_the_settings_name_and_the_app_lacks_does_not_cost_it_its_loaded_code(world, monkeypatch):
    """The check looks again after dropping the code. The code that answers stays."""
    await world.reload("v1")
    await world.settled()
    await world.call()
    key = bundle_loader.cache_key_for_spec(world.spec("v1"))
    code = bundle_loader._module_cache[key]
    monkeypatch.setattr(runtime, "validate_prepared_application_manifest", CHECK_PAGES)
    await world.change_settings(ui={"widgets": {"missing": {}}})
    await asyncio.sleep(0.05)
    assert "missing" in (world.snapshot().error_message or "")
    assert bundle_loader._module_cache[key] is code and await world.call() == "v1"
    await world.lifecycle.shutdown()
