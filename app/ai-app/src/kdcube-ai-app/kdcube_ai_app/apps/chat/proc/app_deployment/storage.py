# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

from __future__ import annotations

import asyncio
import hashlib
import os
import pathlib
import re
import time

from kdcube_ai_app.apps.chat.proc.app_deployment.models import AppStaticSurfaceManifest
from kdcube_ai_app.apps.chat.proc.app_deployment.modes import static_widget_deployment_enabled
from kdcube_ai_app.infra.plugin import ui_pages
from kdcube_ai_app.infra.plugin.bundle_storage import storage_for_spec

DEPLOYMENT_DIRNAME = ".kdcube.app-deployment"
# One record for each version of the app. Servers from before read one record for all of them,
# ``static-widget-surfaces.v1.json`` beside this folder: it stays as the last of them left it.
VERSIONS_DIRNAME = "versions"
KEEP_VERSIONS = 3
APP_RESOURCES_SIGNATURE_FILENAME = "app-resources.v1.signature"


def deployment_directory(storage_root: pathlib.Path) -> pathlib.Path:
    return pathlib.Path(storage_root) / DEPLOYMENT_DIRNAME


def _version_name(application_generation: str | None) -> str:
    name = str(application_generation or "unversioned")
    return name if re.fullmatch(r"[0-9A-Za-z_-]{1,80}", name) else hashlib.sha256(name.encode("utf-8")).hexdigest()


def deployment_manifest_path(storage_root: pathlib.Path, application_generation: str | None) -> pathlib.Path:
    return deployment_directory(storage_root) / VERSIONS_DIRNAME / f"{_version_name(application_generation)}.json"


def deployment_signature_path(storage_root: pathlib.Path, application_generation: str | None) -> pathlib.Path:
    return deployment_manifest_path(storage_root, application_generation).with_suffix(".signature")


def _deployment_manifest_paths(storage_root: pathlib.Path) -> list[pathlib.Path]:
    """The records of all versions, the one used last first."""

    def used_at(path: pathlib.Path) -> float:
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0

    paths = (deployment_directory(storage_root) / VERSIONS_DIRNAME).glob("*.json")
    return sorted((path for path in paths if not path.name.startswith(".")), key=used_at, reverse=True)


def app_resources_signature_path(storage_root: pathlib.Path) -> pathlib.Path:
    return deployment_directory(storage_root) / APP_RESOURCES_SIGNATURE_FILENAME


def _read_manifest(path: pathlib.Path) -> AppStaticSurfaceManifest | None:
    try:
        return AppStaticSurfaceManifest.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _load_deployment_manifest_sync(
    storage_root: pathlib.Path, application_generation: str | None = None
) -> AppStaticSurfaceManifest | None:
    if application_generation:
        return _read_manifest(deployment_manifest_path(storage_root, application_generation))
    return next(
        (found for found in map(_read_manifest, _deployment_manifest_paths(storage_root)) if found is not None), None)


async def load_deployment_manifest(
    storage_root: pathlib.Path, application_generation: str | None = None
) -> AppStaticSurfaceManifest | None:
    """The record of one version. A process that doesn't know its version gets the one prepared last."""
    return await asyncio.to_thread(_load_deployment_manifest_sync, storage_root, application_generation)


def _recorded_page(manifest: AppStaticSurfaceManifest | None, page: str) -> str | None:
    if manifest is None:
        return None
    if page == ui_pages.MAIN_PAGE:
        return manifest.main_view_relpath
    return next((one.artifact_relpath for alias, one in manifest.widgets.items() if ui_pages.widget_page(alias) == page),
                None)


def _built_page_root_sync(storage_root: pathlib.Path, page: str, application_generation: str | None) -> pathlib.Path:
    if application_generation:
        manifest = _load_deployment_manifest_sync(storage_root, application_generation)
        if manifest is not None or static_widget_deployment_enabled():
            return ui_pages.recorded_page_root(pathlib.Path(storage_root), page, _recorded_page(manifest, page))
    return ui_pages.page_root(pathlib.Path(storage_root), page)


async def built_page_root(
    storage_root: pathlib.Path, *, page: str, application_generation: str | None
) -> pathlib.Path:
    """The folder a page of this version is served from. It need not exist: another version's is never given instead.

    Only where apps are not deployed (delivery mode ``legacy``) no version has a record, and all share the last build.
    """
    return await asyncio.to_thread(_built_page_root_sync, storage_root, page, application_generation)


def _write_deployment_manifest_sync(
    storage_root: pathlib.Path,
    manifest: AppStaticSurfaceManifest,
) -> pathlib.Path:
    path = deployment_manifest_path(storage_root, manifest.application_generation)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.tmp.{os.getpid()}.{time.time_ns()}")
    tmp_path.write_text(manifest.model_dump_json(indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(path)
    return path


async def write_deployment_manifest(
    storage_root: pathlib.Path,
    manifest: AppStaticSurfaceManifest,
) -> pathlib.Path:
    return await asyncio.to_thread(_write_deployment_manifest_sync, storage_root, manifest)


def recorded_pages(manifest: AppStaticSurfaceManifest) -> dict[str, str]:
    """Each page of a version with its folder."""
    pages = {ui_pages.widget_page(alias): widget.artifact_relpath for alias, widget in manifest.widgets.items()}
    return {page: relpath for page, relpath in {ui_pages.MAIN_PAGE: manifest.main_view_relpath, **pages}.items() if relpath}


def _renew_version_sync(storage_root: pathlib.Path, application_generation: str | None) -> None:
    try:
        os.utime(deployment_manifest_path(storage_root, application_generation))
    except OSError:
        pass


async def renew_version(storage_root: pathlib.Path, application_generation: str | None) -> None:
    """A server uses this version now: it stays for another day, however many others are deployed."""
    await asyncio.to_thread(_renew_version_sync, storage_root, application_generation)


def _keep_recent_versions_sync(storage_root: pathlib.Path, application_generation: str | None) -> list[str]:
    root = pathlib.Path(storage_root)
    used = deployment_manifest_path(root, application_generation)
    _renew_version_sync(root, application_generation)
    limit = time.time() - ui_pages.KEEP_UNUSED_SECONDS
    pages: set[str] = set()
    removed: list[str] = []
    for position, path in enumerate(_deployment_manifest_paths(root)):
        if position >= KEEP_VERSIONS and path != used:
            hidden = ui_pages.set_aside_if_unused(path, limit=limit)
            if hidden is not None:
                hidden.unlink(missing_ok=True)
                if not path.exists():
                    path.with_suffix(".signature").unlink(missing_ok=True)
                    removed.append(path.name)
                    continue
        # After the decision: a record that was taken into use meanwhile keeps its pages too.
        manifest = _read_manifest(path)
        if manifest is not None:
            pages.update(recorded_pages(manifest).values())
    return removed + ui_pages.prune(root, pages)


async def keep_recent_versions(storage_root: pathlib.Path, application_generation: str | None) -> list[str]:
    """This version is used now. Older records and pages go: all but the last three and what was used within a day.

    Called with the lock of the publication held.
    """
    return await asyncio.to_thread(_keep_recent_versions_sync, storage_root, application_generation)


def _deployment_manifest_ready_sync(
    storage_root: pathlib.Path,
    *,
    application_generation: str | None,
    expected_signature: str,
) -> bool:
    manifest = _read_manifest(deployment_manifest_path(storage_root, application_generation))
    if manifest is None or manifest.deployment_signature != expected_signature:
        return False
    if manifest.main_view_relpath and not ui_pages.has_page(storage_root, manifest.main_view_relpath):
        return False
    root = pathlib.Path(storage_root).resolve()
    for widget in manifest.widgets.values():
        if not (widget.enabled and widget.static):
            continue
        if not widget.artifact_relpath:
            return False
        try:
            artifact_root = (root / widget.artifact_relpath).resolve()
            artifact_root.relative_to(root)
        except ValueError:
            return False
        if not (artifact_root / "index.html").is_file():
            return False
    return True


async def deployment_manifest_ready(
    storage_root: pathlib.Path,
    *,
    application_generation: str | None,
    expected_signature: str,
) -> bool:
    return await asyncio.to_thread(
        _deployment_manifest_ready_sync,
        storage_root,
        application_generation=application_generation,
        expected_signature=expected_signature,
    )


def _resolve_deployed_widget_target_sync(
    storage_root: pathlib.Path,
    *,
    artifact_relpath: str,
    widget_path: str,
) -> tuple[pathlib.Path, pathlib.Path]:
    root = pathlib.Path(storage_root).resolve()
    artifact_root = (root / artifact_relpath).resolve()
    artifact_root.relative_to(root)
    cleaned_path = str(widget_path or "index.html").strip().lstrip("/") or "index.html"
    target = (artifact_root / cleaned_path).resolve()
    target.relative_to(artifact_root)
    if target.is_dir():
        target = (target / "index.html").resolve()
        target.relative_to(artifact_root)
    if not target.exists():
        target = (artifact_root / "index.html").resolve()
        target.relative_to(artifact_root)
    return artifact_root, target


async def resolve_deployed_widget_target(
    storage_root: pathlib.Path,
    *,
    artifact_relpath: str,
    widget_path: str,
) -> tuple[pathlib.Path, pathlib.Path]:
    return await asyncio.to_thread(
        _resolve_deployed_widget_target_sync,
        storage_root,
        artifact_relpath=artifact_relpath,
        widget_path=widget_path,
    )


async def deployed_widget_target_is_file(target: pathlib.Path) -> bool:
    return await asyncio.to_thread(target.is_file)


async def read_deployed_widget_text(target: pathlib.Path) -> str:
    return await asyncio.to_thread(target.read_text, encoding="utf-8")


async def resolve_app_storage_root(
    *,
    spec: object,
    tenant: str,
    project: str,
    ensure: bool,
) -> pathlib.Path | None:
    return await asyncio.to_thread(
        storage_for_spec,
        spec=spec,
        tenant=tenant,
        project=project,
        ensure=ensure,
    )
