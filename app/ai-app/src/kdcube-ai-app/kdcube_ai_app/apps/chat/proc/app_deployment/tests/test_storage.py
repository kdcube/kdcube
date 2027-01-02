# SPDX-License-Identifier: MIT

import os
import time
from pathlib import Path

import pytest

from kdcube_ai_app.apps.chat.proc.app_deployment.models import (
    AppStaticSurfaceManifest,
    DeployedWidgetSurface,
)
from kdcube_ai_app.apps.chat.proc.app_deployment.storage import (
    deployment_manifest_path,
    deployment_manifest_ready,
    keep_recent_versions,
    load_deployment_manifest,
    resolve_deployed_widget_target,
    write_deployment_manifest,
)


def _manifest() -> AppStaticSurfaceManifest:
    return AppStaticSurfaceManifest(
        tenant="tenant-a",
        project="project-a",
        bundle_id="app@1-0",
        source_generation="source-1",
        props_fingerprint="props-1",
        deployment_signature="deploy-1",
        generated_at="2026-07-27T00:00:00+00:00",
        widgets={
            "stats": DeployedWidgetSurface(
                alias="stats",
                method_name="stats_widget",
                static=True,
                artifact_relpath="ui/widgets/stats",
            )
        },
    )


@pytest.mark.asyncio
async def test_manifest_is_atomic_and_requires_built_entrypoint(tmp_path: Path) -> None:
    manifest = _manifest()
    await write_deployment_manifest(tmp_path, manifest)
    assert await load_deployment_manifest(tmp_path) == manifest
    assert await deployment_manifest_ready(tmp_path, application_generation=None, expected_signature="deploy-1") is False

    widget_root = tmp_path / "ui" / "widgets" / "stats"
    widget_root.mkdir(parents=True)
    (widget_root / "index.html").write_text("<html></html>", encoding="utf-8")
    assert await deployment_manifest_ready(tmp_path, application_generation=None, expected_signature="deploy-1") is True
    assert await deployment_manifest_ready(tmp_path, application_generation=None, expected_signature="other") is False


@pytest.mark.asyncio
async def test_each_version_has_its_own_record(tmp_path: Path) -> None:
    for name in ("v1", "v2"):
        await write_deployment_manifest(tmp_path, _manifest().model_copy(update={
            "application_generation": name, "main_view_relpath": f".ui.pages/main/{name}"}))
    for name in ("v1", "v2"):
        assert (await load_deployment_manifest(tmp_path, name)).application_generation == name
    assert await load_deployment_manifest(tmp_path, "v3") is None
    assert not (tmp_path / ".kdcube.app-deployment" / "static-widget-surfaces.v1.json").exists()
    # A record names a main view that isn't there: not ready.
    assert await deployment_manifest_ready(tmp_path, application_generation="v1", expected_signature="deploy-1") is False


@pytest.mark.asyncio
async def test_old_versions_go_and_what_is_used_stays(tmp_path: Path) -> None:
    long_ago = time.time() - 10 * 24 * 3600
    for number in range(1, 7):
        folder = tmp_path / ".ui.pages" / "main" / f"page{number}"
        folder.mkdir(parents=True)
        (folder / "index.html").write_text(str(number))
        await write_deployment_manifest(tmp_path, _manifest().model_copy(update={
            "application_generation": f"v{number}", "widgets": {}, "main_view_relpath": f".ui.pages/main/page{number}"}))
        when = long_ago + number * 3600
        for path in (folder, deployment_manifest_path(tmp_path, f"v{number}")):
            os.utime(path, (when, when))
    unused = tmp_path / ".ui.pages" / "main" / "being-built"   # no record names it yet
    unused.mkdir()

    await keep_recent_versions(tmp_path, "v2")   # a way back: an old version is the one used now

    assert sorted(one.name for one in deployment_manifest_path(tmp_path, "v1").parent.iterdir()) == [
        "v2.json", "v5.json", "v6.json"]
    assert sorted(one.name for one in unused.parent.iterdir()) == ["being-built", "page2", "page5", "page6"]


@pytest.mark.asyncio
async def test_widget_target_stays_inside_published_artifact(tmp_path: Path) -> None:
    widget_root = tmp_path / "ui" / "widgets" / "stats"
    widget_root.mkdir(parents=True)
    (widget_root / "index.html").write_text("<html></html>", encoding="utf-8")
    resolved_root, target = await resolve_deployed_widget_target(
        tmp_path,
        artifact_relpath="ui/widgets/stats",
        widget_path="missing.js",
    )
    assert resolved_root == widget_root.resolve()
    assert target == (widget_root / "index.html").resolve()

    with pytest.raises(ValueError):
        await resolve_deployed_widget_target(
            tmp_path,
            artifact_relpath="ui/widgets/stats",
            widget_path="../../../../secrets.yaml",
        )
