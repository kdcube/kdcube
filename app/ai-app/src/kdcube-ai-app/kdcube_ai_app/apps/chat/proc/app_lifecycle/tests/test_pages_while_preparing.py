# SPDX-License-Identifier: MIT

"""An app's own pages stay while its new version is prepared, under the settings of now."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from kdcube_ai_app.apps.chat.proc.app_deployment.coordinator import props_fingerprint, source_generation_for_spec
from kdcube_ai_app.apps.chat.proc.app_deployment.models import AppStaticSurfaceManifest, DeployedWidgetSurface
from kdcube_ai_app.apps.chat.proc.app_deployment.storage import write_deployment_manifest
from kdcube_ai_app.apps.chat.proc.app_lifecycle import runtime
from kdcube_ai_app.apps.chat.proc.app_lifecycle.tests.test_serving_while_preparing import APP, P, T, world  # noqa: F401
from kdcube_ai_app.apps.chat.proc.rest.integrations import integrations
from kdcube_ai_app.apps.chat.proc.rest.management import runtime as management
from kdcube_ai_app.infra.plugin import bundle_storage, bundle_store
from kdcube_ai_app.infra.plugin.bundle_loader import BundleInterfaceManifest, BundleSpec, UIWidgetSpec

STATIC = {"ui": {"widgets": {"w": {"src_folder": "ui", "build_command": "build"}}}}


class Pages:
    """The page route of one process, with the app's storage folder and its live settings."""

    def __init__(self, world, folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
        self.world, self.folder = world, folder
        self.settings: dict = dict(STATIC)
        self.asked: list[dict] = []
        self.loaded: list[str] = []
        folder.mkdir(parents=True)

        async def props(**_):
            return dict(self.settings)

        async def registry(*_, **__):
            return world.registry

        async def reprepare(*_, **kwargs):
            self.asked.append(kwargs)

        async def load(**_):
            found = await bundle_store.resolve_bundle_spec_from_store(object(), tenant=T, project=P, bundle_id=APP)
            self.loaded.append(Path(found.path).name)
            spec = BundleSpec(id=APP, path=found.path, module=found.module, singleton=False)
            return SimpleNamespace(), spec, T, P

        monkeypatch.setattr(runtime, "get_bundle_props_from_authority", props)
        monkeypatch.setattr(integrations, "application_readiness_registry", world.readiness)
        monkeypatch.setattr(integrations, "static_widget_delivery_mode", lambda: "deployed")
        monkeypatch.setattr(integrations, "_resolve_path_scope", lambda **_: (T, P))
        monkeypatch.setattr(integrations, "_get_app_redis", lambda _request: object())
        monkeypatch.setattr(integrations, "load_registry", registry)
        monkeypatch.setattr(integrations, "store_read_bundle_props_from_authority", props)
        monkeypatch.setattr(integrations, "request_properties_reprepare", reprepare)
        monkeypatch.setattr(integrations, "_endpoint_visible", lambda *_, **__: True)
        monkeypatch.setattr(integrations, "_load_bundle_workflow", load)
        monkeypatch.setattr(integrations, "_authoritative_bundle_props", lambda **_: dict(self.settings))
        monkeypatch.setattr(integrations, "discover_bundle_interface_manifest", lambda *_, **__: BundleInterfaceManifest(
            bundle_id=APP, ui_widgets=(UIWidgetSpec(method_name="w", alias="w", icon={}),)))
        monkeypatch.setattr(bundle_storage, "bundle_storage_dir", lambda **_: folder)
        monkeypatch.setattr(bundle_storage, "storage_for_spec", lambda **_: folder)

    async def built(self, version: str) -> None:
        """What a preparation leaves in the app's folder: the page, and the record of the version it belongs to."""
        folder = self.folder / ".ui.pages/widget.w" / version
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "index.html").write_text(f"<html><head></head><body>{version}</body></html>")
        await write_deployment_manifest(self.folder, AppStaticSurfaceManifest(
            tenant=T, project=P, bundle_id=APP,
            source_generation=source_generation_for_spec(self.world.registry.bundles[APP]),
            application_generation=self.world.snapshot().desired_generation,
            props_fingerprint=props_fingerprint(self.settings), deployment_signature="d" * 64,
            generated_at="2026-12-23T00:00:00+00:00",
            widgets={"w": DeployedWidgetSurface(
                alias="w", method_name="w", static=True, artifact_relpath=f".ui.pages/widget.w/{version}")}))

    async def visit(self) -> tuple[int, str]:
        request = Request({
            "type": "http", "http_version": "1.1", "method": "GET", "scheme": "http", "path": "/w", "raw_path": b"/w",
            "query_string": b"", "headers": [], "server": ("t", 80), "client": ("c", 1),
            "app": SimpleNamespace(state=SimpleNamespace(application_lifecycle=self.world.lifecycle))})
        try:
            answer = await integrations._serve_static_widget_app(
                tenant=T, project=P, bundle_id=APP, widget_alias="w", widget_path="index.html", request=request,
                session=SimpleNamespace(roles=[], user_type="registered"))
        except HTTPException as exc:
            return exc.status_code, str(exc.detail)
        body = bytes(answer.body).decode()
        return answer.status_code, "v2" if "v2" in body else "v1"


@pytest.fixture
async def pages(world, monkeypatch, tmp_path):  # noqa: F811
    pages = Pages(world, tmp_path / "store", monkeypatch)
    await world.reload("v1")
    await world.settled()
    await pages.built("v1")
    assert await pages.visit() == (200, "v1") and pages.loaded == []
    yield pages
    await world.lifecycle.shutdown()


async def _announce_v2(world, new_version: str) -> None:  # noqa: F811
    if new_version == "broken":
        world.broken.add("v2")
    else:
        world.gates["v2"] = asyncio.Event()
    assert await world.reload("v2") == {APP}
    await asyncio.sleep(0.02)
    assert await world.call() == "v1"


@pytest.mark.asyncio
@pytest.mark.parametrize("new_version", ["being prepared", "broken"])
async def test_a_page_stays(world, pages, new_version) -> None:  # noqa: F811
    await _announce_v2(world, new_version)
    assert await pages.visit() == (200, "v1")
    assert (pages.loaded, pages.asked) == ([], [])


@pytest.mark.asyncio
@pytest.mark.parametrize("new_version", ["being prepared", "broken"])
async def test_a_page_follows_the_settings_of_now(world, pages, new_version) -> None:  # noqa: F811
    """The serving version decides who may see it; the page doesn't ask for one more preparation."""
    pages.settings = {**STATIC, "n": 2}
    await _announce_v2(world, new_version)
    assert await pages.visit() == (200, "v1")
    pages.settings = {**STATIC, "enabled": {"widget": {"w": False}}}
    assert (await pages.visit())[0] == 404
    assert (pages.loaded, pages.asked) == (["v1", "v1"], [])


@pytest.mark.asyncio
async def test_another_process_that_is_ready_first_changes_nothing_here(world, pages) -> None:  # noqa: F811
    """Two processes share the folder. One builds the new page while this one still serves v1, and its own page."""
    await _announce_v2(world, "being prepared")
    await pages.built("v2")
    assert await pages.visit() == (200, "v1")
    assert (pages.loaded, pages.asked) == ([], [])


@pytest.mark.asyncio
async def test_the_new_page_after_the_switch(world, pages) -> None:  # noqa: F811
    """Ready again, the page must belong to the prepared version."""
    await _announce_v2(world, "being prepared")
    world.gates["v2"].set()
    await world.settled()
    assert (await pages.visit())[0] == 503
    await pages.built("v2")
    assert await pages.visit() == (200, "v2")


@pytest.mark.asyncio
async def test_settings_written_by_hand_cost_no_page_visit_and_count_at_once(world, pages) -> None:  # noqa: F811
    """The first visit already goes by them, and asks for the preparation."""
    pages.settings = {**STATIC, "n": 2}
    assert await pages.visit() == (200, "v1") and len(pages.asked) == 1
    pages.settings = {**STATIC, "enabled": {"widget": {"w": False}}}
    assert (await pages.visit())[0] == 404 and len(pages.asked) == 2
    # Also while the app is prepared with them, and not one more preparation is asked for.
    world.gates["v1"] = asyncio.Event()
    await world.lifecycle.reconcile(world.registry)
    assert world.snapshot().ready is False
    assert (await pages.visit())[0] == 404 and len(pages.asked) == 2


@pytest.mark.asyncio
async def test_new_settings_during_the_preparation_keep_the_present_version(world, pages, monkeypatch) -> None:  # noqa: F811
    """The message ``bundles.props.update``, through the processor's own listener."""
    from kdcube_ai_app.apps.chat.sdk import config
    from kdcube_ai_app.apps.chat.sdk.solutions import sites
    from kdcube_ai_app.apps.chat.tests.test_processor import _build_processor, _RedisWithMessagePubSub
    from kdcube_ai_app.infra.plugin import bundle_loader

    async def nothing(*_, **__):
        return None

    async def told(spec, **_):
        notified.append(Path(spec.path).name)

    notified: list[str] = []
    monkeypatch.setattr(config, "get_settings", lambda: SimpleNamespace(
        TENANT=T, PROJECT=P, INSTANCE_ID="proc-test", plain=lambda *_, **__: ""))
    monkeypatch.setattr(sites, "refresh_application_site_catalog", nothing)
    monkeypatch.setattr(bundle_loader, "notify_cached_bundle_props_changed", told)

    async def message() -> None:
        redis = _RedisWithMessagePubSub(asyncio.Event(), [{
            "type": "message", "channel": bundle_store.props_update_channel(T, P),
            "data": json.dumps({"type": "bundles.props.update", "bundle_id": APP}).encode()}])
        processor = _build_processor(redis)
        redis.pubsub_instance.stop_event = processor._stop_event
        processor._application_lifecycle = world.lifecycle
        await processor._config_listener_loop()

    await _announce_v2(world, "being prepared")
    wanted = world.snapshot().desired_generation
    pages.settings = {**STATIC, "n": 2}
    reconcile, settings_of = world.lifecycle.reconcile, []

    async def noted(registry, **kwargs):
        settings_of.append(kwargs.get("settings_of"))
        await reconcile(registry, **kwargs)

    monkeypatch.setattr(world.lifecycle, "reconcile", noted)
    await message()
    assert notified == ["v1"]
    # The listener looks at every app once when it connects. For the message only this app's files are read.
    assert settings_of == [None, APP]
    assert world.snapshot().desired_generation != wanted
    assert await world.call() == "v1"
    world.gates["v2"].set()
    await world.settled()
    assert await world.call() == "v2"


@pytest.mark.asyncio
async def test_new_settings_nobody_announced_keep_the_present_version(world, pages) -> None:  # noqa: F811
    """Another app's reload looks at every app, and finds other settings here."""
    await _announce_v2(world, "being prepared")
    pages.settings = {**STATIC, "n": 2}
    await world.lifecycle.reconcile(world.registry, force={"another-app"})
    assert await world.call() == "v1"
    world.gates["v2"].set()
    await world.settled()
    assert await world.call() == "v2"


@pytest.mark.asyncio
async def test_the_list_of_surfaces_names_those_that_answer(world, pages, monkeypatch) -> None:  # noqa: F811
    asked: list[str] = []

    def manifest(spec, **_):
        asked.append(Path(spec.path).name)
        return BundleInterfaceManifest(bundle_id=APP)

    async def registry(*_, **__):
        return world.registry

    monkeypatch.setattr(management, "load_registry", registry)
    monkeypatch.setattr(management, "load_bundle_manifest", manifest)
    await _announce_v2(world, "broken")
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(redis_async=object())))
    await management.KDCubeManagementRuntime(request, tenant=T, project=P).application_surfaces(APP)
    assert asked == ["v1"]
