# SPDX-License-Identifier: MIT
"""``asset_root_only`` runs every check of the deployed widget path, then returns the build root."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from kdcube_ai_app.apps.chat.proc.app_deployment.coordinator import props_fingerprint, source_generation_for_spec
from kdcube_ai_app.apps.chat.proc.app_deployment.models import AppStaticSurfaceManifest, DeployedWidgetSurface
from kdcube_ai_app.apps.chat.proc.app_deployment.storage import write_deployment_manifest
from kdcube_ai_app.apps.chat.proc.rest.integrations import integrations
from kdcube_ai_app.infra.plugin import bundle_storage

ENTRY = SimpleNamespace(
    id="app@1-0", path="/bundles/app", module="entrypoint", singleton=False,
    repo=None, ref=None, subdir=None, git_commit="commit-1",
)


def _request() -> Request:
    return Request({
        "type": "http", "http_version": "1.1", "method": "GET", "scheme": "http",
        "path": "/w", "raw_path": b"/w", "query_string": b"", "headers": [],
        "server": ("testserver", 80), "client": ("127.0.0.1", 1),
        "app": SimpleNamespace(state=SimpleNamespace()),
    })


async def _setup(monkeypatch, tmp_path: Path, *, visible: bool, enabled: bool = True) -> list:
    widget_root = tmp_path / "ui" / "widgets" / "stats"
    (widget_root / "assets").mkdir(parents=True)
    (widget_root / "index.html").write_text("<html></html>", encoding="utf-8")
    manifest = AppStaticSurfaceManifest(
        tenant="tenant-a", project="project-a", bundle_id="app@1-0",
        source_generation=source_generation_for_spec(ENTRY), props_fingerprint=props_fingerprint({}),
        deployment_signature="d" * 64, generated_at="2026-12-16T00:00:00+00:00",
        widgets={"stats": DeployedWidgetSurface(
            alias="stats", method_name="stats_widget", roles=["viewer"], static=True,
            artifact_relpath="ui/widgets/stats", enabled=enabled,
        )},
    )
    await write_deployment_manifest(tmp_path, manifest)
    calls: list = []

    async def _registry(*args, **kwargs):
        return SimpleNamespace(bundles={"app@1-0": ENTRY})

    async def _props(**kwargs):
        return {}

    def _visible(*args, **kwargs):
        calls.append("visible")
        return visible

    monkeypatch.setattr(integrations, "_resolve_path_scope", lambda **kwargs: ("tenant-a", "project-a"))
    monkeypatch.setattr(integrations, "_get_app_redis", lambda request: object())
    monkeypatch.setattr(integrations, "load_registry", _registry)
    monkeypatch.setattr(integrations, "store_read_bundle_props_from_authority", _props)
    monkeypatch.setattr(integrations, "_endpoint_visible", _visible)
    monkeypatch.setattr(bundle_storage, "bundle_storage_dir", lambda **kwargs: tmp_path)
    return calls


async def _root(**overrides):
    return await integrations._try_serve_deployed_static_widget_app(
        tenant="tenant-a", project="project-a", bundle_id="app@1-0", widget_alias="stats",
        widget_path="index.html", request=_request(), session=SimpleNamespace(roles=["viewer"]),
        asset_root_only=True, **overrides,
    )


@pytest.mark.asyncio
async def test_a_visible_widget_returns_its_build_root(monkeypatch, tmp_path: Path):
    calls = await _setup(monkeypatch, tmp_path, visible=True)
    result = await _root()
    assert isinstance(result, integrations.WidgetBuildRoot)
    assert result.path == (tmp_path / "ui" / "widgets" / "stats").resolve()
    assert calls == ["visible"]


@pytest.mark.asyncio
async def test_a_hidden_widget_is_still_refused(monkeypatch, tmp_path: Path):
    await _setup(monkeypatch, tmp_path, visible=False)
    with pytest.raises(HTTPException) as exc_info:
        await _root()
    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_a_disabled_widget_is_still_refused(monkeypatch, tmp_path: Path):
    await _setup(monkeypatch, tmp_path, visible=True, enabled=False)
    with pytest.raises(HTTPException) as exc_info:
        await _root()
    assert exc_info.value.status_code == 404
