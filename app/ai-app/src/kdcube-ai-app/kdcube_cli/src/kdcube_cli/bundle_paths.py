# SPDX-License-Identifier: MIT
"""Translate host app paths within one selected mount; preserve other owners."""
from __future__ import annotations

import os
import posixpath
from pathlib import Path


def _local_specs(payload: dict):
    bundles = payload.get("bundles")
    if not isinstance(bundles, dict):
        return []
    items = bundles.get("items")
    if isinstance(items, list):
        return [(str(spec.get("id") or "<unnamed>"), spec) for spec in items
                if isinstance(spec, dict) and spec.get("path") and not spec.get("repo")]
    return [(str(key), spec) for key, spec in bundles.items()
            if key not in {"version", "default_bundle_id"} and isinstance(spec, dict)
            and spec.get("path") and not spec.get("repo")]


def _under(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def normalize_local_bundle_paths(
    payload: dict,
    *,
    host_root: Path | None,
    fallback_root: Path,
    descriptor_dir: Path,
    bundles_root: str = "/bundles",
    managed_root: str = "/managed-bundles",
    allow_root_inference: bool = False,
) -> tuple[Path, list[str]]:
    """Return the chosen root and named diagnostics, without creating directories.

    A configured root is authoritative. Initial staging may infer a root only
    from existing host app directories when no unmanaged container path anchors
    the descriptor. Applying an initialized runtime always supplies its root.
    """
    specs = _local_specs(payload)
    root = (host_root or fallback_root).expanduser().resolve()
    configured_roots = tuple(Path(value) for value in (bundles_root, managed_root, "/app"))
    container_roots = tuple(Path(value) for value in dict.fromkeys(
        (bundles_root, managed_root, "/bundles", "/managed-bundles", "/app")
    ))

    def container_path(path: Path) -> bool:
        return path.is_absolute() and any(_under(path, mount) for mount in container_roots)

    def host_path(path: Path) -> Path:
        base = host_root if host_root is not None else descriptor_dir
        return (path if path.is_absolute() else base / path).expanduser().resolve()

    if allow_root_inference and host_root is None:
        host_paths = [host_path(Path(str(spec["path"]).strip()).expanduser())
                      for _, spec in specs if not container_path(Path(str(spec["path"]).strip()).expanduser())]
        anchored = any(_under(Path(str(spec["path"]).strip()), Path(bundles_root))
                       or _under(Path(str(spec["path"]).strip()), Path("/bundles")) for _, spec in specs)
        if host_paths and not anchored and all(path.is_dir() for path in host_paths):
            common = Path(os.path.commonpath([str(path) for path in host_paths]))
            if common != Path(common.anchor):
                root = common

    warnings = []
    updates = []
    for bundle_id, spec in specs:
        raw = str(spec["path"]).strip()
        path = Path(raw).expanduser()
        if container_path(path):
            # Container paths are never resolved against the host filesystem.
            normalized = Path(posixpath.normpath(path.as_posix()))
            owning_mounts = [mount for mount in container_roots if _under(path, mount)]
            if not any(_under(normalized, mount) for mount in owning_mounts):
                warnings.append(f"App {bundle_id}: path {raw!r} escapes its container mount; preserved unchanged.")
            elif not any(_under(path, mount) for mount in configured_roots):
                warnings.append(
                    f"App {bundle_id}: path {raw!r} is not under the configured container mounts "
                    f"{bundles_root!r} or {managed_root!r}; preserved unchanged."
                )
            continue
        resolved = host_path(path)
        if not resolved.is_relative_to(root):
            warnings.append(
                f"App {bundle_id}: path {raw!r} is outside the configured host bundles root {str(root)!r}; "
                "preserved unchanged. Move the app under that root or configure the intended root explicitly."
            )
            continue
        rel = resolved.relative_to(root)
        updates.append((spec, posixpath.join(bundles_root, rel.as_posix()) if rel.parts else bundles_root))
    for spec, value in updates:
        spec["path"] = value
    return root, warnings
