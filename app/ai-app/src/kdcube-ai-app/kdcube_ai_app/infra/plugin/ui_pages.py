# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Where an app's built pages lie, so that servers of two versions can share one storage.

During an update an old and a new server run side by side on the same bundle storage. Each page (the main view, each
widget) is therefore built into a folder named after the content it is built from and is never written again:

    .ui.pages/<page>/<fingerprint>/index.html, assets/...
    .ui.pages/current.json                     the folders of the last build, for delivery without a deployment record

A deployment record names the folders of its own version (``app_deployment/storage.py``). A page that didn't change
keeps its folder, and isn't built again.

``ui/`` is where pages were built before. Servers from before this layout read it, and one of them may be started again:
nothing here changes or removes what it holds. Only files with new names are laid beside its ``assets`` once, so that
such a server can also answer for a page that came from a new one.
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import shutil
import time
import uuid
from collections.abc import Collection, Mapping

PAGES_DIRNAME = ".ui.pages"
CURRENT_FILENAME = "current.json"
MAIN_PAGE = "main"
ASSETS_DIRNAME = "assets"
# A browser that loaded a page asks for its files later; a version being prepared has no record yet.
KEEP_UNUSED_SECONDS = 24 * 3600


def widget_page(alias: str) -> str:
    return f"widget.{str(alias or '').strip().replace('/', '_')}"


def earlier_relpath(page: str) -> str:
    """Where the page lay before pages had a folder for each build."""
    return "ui" if page == MAIN_PAGE else f"ui/widgets/{page.removeprefix('widget.')}"


def page_relpath(page: str, signature: str) -> str:
    return f"{PAGES_DIRNAME}/{page}/{hashlib.sha256(signature.encode('utf-8')).hexdigest()[:32]}"


def signature_path(storage_root: pathlib.Path, relpath: str) -> pathlib.Path:
    folder = pathlib.Path(storage_root) / relpath
    return folder.with_name(f".{folder.name}.signature")


def has_page(storage_root: pathlib.Path, relpath: str | None) -> bool:
    return bool(relpath) and (pathlib.Path(storage_root) / relpath / "index.html").is_file()


def current_pages(storage_root: pathlib.Path) -> dict[str, str]:
    try:
        pages = json.loads((pathlib.Path(storage_root) / PAGES_DIRNAME / CURRENT_FILENAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(page): str(relpath) for page, relpath in pages.items()} if isinstance(pages, dict) else {}


def publish_current(storage_root: pathlib.Path, pages: Mapping[str, str]) -> None:
    """Name the folders of a finished build. The first time, lay their files beside the pages of an earlier server."""
    target = pathlib.Path(storage_root) / PAGES_DIRNAME / CURRENT_FILENAME
    if not target.exists():
        for page, relpath in pages.items():
            _lay_beside_earlier_page(pathlib.Path(storage_root), page, relpath)
    if current_pages(storage_root) == dict(pages) and target.exists():
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.tmp.{os.getpid()}.{uuid.uuid4().hex}")
    temporary.write_text(json.dumps(dict(pages), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(target)


def _lay_beside_earlier_page(storage_root: pathlib.Path, page: str, relpath: str) -> None:
    earlier = storage_root / earlier_relpath(page)
    built = storage_root / relpath / ASSETS_DIRNAME
    if not (earlier / "index.html").is_file() or not built.is_dir():
        return
    for source in built.rglob("*"):
        if source.is_symlink() or not source.is_file():
            continue
        target = earlier / ASSETS_DIRNAME / source.relative_to(built)
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(source, target)
        except FileExistsError:
            continue
        except OSError:  # a storage without hard links
            temporary = target.with_name(f".{target.name}.tmp.{os.getpid()}.{uuid.uuid4().hex}")
            shutil.copyfile(source, temporary)
            temporary.replace(target)


def page_root(storage_root: pathlib.Path, page: str, recorded: str | None = None) -> pathlib.Path:
    """The folder to serve a page from: the one its version's record names, else the last build, else the earlier one."""
    for relpath in (recorded, current_pages(storage_root).get(page)):
        if has_page(storage_root, relpath):
            return pathlib.Path(storage_root) / str(relpath)
    return pathlib.Path(storage_root) / earlier_relpath(page)


def page_folders(storage_root: pathlib.Path, page: str) -> list[pathlib.Path]:
    """Every folder that holds a build of the page, the newest first."""

    def built_at(folder: pathlib.Path) -> float:
        try:
            return folder.stat().st_mtime
        except OSError:
            return 0.0

    try:
        folders = [one for one in (pathlib.Path(storage_root) / PAGES_DIRNAME / page).iterdir()
                   if not one.name.startswith(".") and one.is_dir()]
    except OSError:
        folders = []
    return [*sorted(folders, key=built_at, reverse=True), pathlib.Path(storage_root) / earlier_relpath(page)]


def asset_of_another_build(storage_root: pathlib.Path, page: str, path: str) -> pathlib.Path | None:
    """A file under ``assets/`` that another build of the same page brought.

    The page may have come from a server of another version, and the request for its file reaches this one. Such files
    carry their content's hash in their name. Links are not followed, as in ``asset_serving.open_asset``.
    """
    parts = pathlib.PurePosixPath(str(path or "").lstrip("/")).parts
    if len(parts) < 2 or parts[0] != ASSETS_DIRNAME or ".." in parts:
        return None
    for folder in page_folders(storage_root, page):
        target = folder.resolve().joinpath(*parts)
        if target.is_file() and target.resolve() == target:
            return target
    return None


def mark_used(storage_root: pathlib.Path, relpath: str) -> None:
    """A version uses this folder from now on: its time to stay begins again."""
    try:
        os.utime(pathlib.Path(storage_root) / relpath)
    except OSError:
        pass


def prune(storage_root: pathlib.Path, keep: Collection[str], *, now: float | None = None) -> list[str]:
    """Remove builds no record names and nobody used for a day. Returns what was removed."""
    root = pathlib.Path(storage_root)
    kept = set(keep) | set(current_pages(root).values())
    limit = (time.time() if now is None else now) - KEEP_UNUSED_SECONDS
    removed: list[str] = []
    try:
        pages = [one for one in (root / PAGES_DIRNAME).iterdir() if one.is_dir()]
    except OSError:
        return removed
    for page in pages:
        for folder in page.iterdir():
            relpath = folder.relative_to(root).as_posix()
            try:
                if not folder.is_dir() or relpath in kept or folder.stat().st_mtime > limit:
                    continue
                signature_path(root, relpath).unlink(missing_ok=True)
                # Out of sight in one step; a leftover of an interrupted removal is taken by the next one.
                hidden = folder if folder.name.startswith(".removed.") else folder.with_name(
                    f".removed.{folder.name}.{uuid.uuid4().hex}")
                if hidden is not folder:
                    folder.rename(hidden)
            except OSError:
                continue
            shutil.rmtree(hidden, ignore_errors=True)
            removed.append(relpath)
    return removed


__all__ = [
    "ASSETS_DIRNAME", "KEEP_UNUSED_SECONDS", "MAIN_PAGE", "asset_of_another_build", "current_pages", "earlier_relpath", "has_page",
    "mark_used", "page_folders", "page_relpath", "page_root", "prune", "publish_current", "signature_path",
    "widget_page",
]
