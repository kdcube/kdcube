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
nothing here changes or removes what it holds. Only the files of each new build are laid beside its ``assets``, so that
such a server can also answer for a page that came from a new one; they go with their build.
"""

from __future__ import annotations

import filecmp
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
    """Name the folders of a finished build."""
    target = pathlib.Path(storage_root) / PAGES_DIRNAME / CURRENT_FILENAME
    if current_pages(storage_root) == dict(pages) and target.exists():
        return
    _write_json(target, dict(pages))


def _write_json(target: pathlib.Path, value: object) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.tmp.{os.getpid()}.{uuid.uuid4().hex}")
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(target)


def _laid_path(storage_root: pathlib.Path, relpath: str) -> pathlib.Path:
    folder = pathlib.Path(storage_root) / relpath
    return folder.with_name(f".{folder.name}.laid.json")


def _laid(path: pathlib.Path) -> dict[str, int]:
    """The files one build has beside the earlier page, each with its inode: only those are ours to take away."""
    try:
        return {str(name): int(inode) for name, inode in json.loads(path.read_text(encoding="utf-8")).items()}
    except (OSError, ValueError, AttributeError):
        return {}


def _files_for_earlier_page(storage_root: pathlib.Path, page: str, relpath: str) -> list[tuple[str, pathlib.Path, pathlib.Path]]:
    """Each asset of a build with its place beside the earlier page. Empty where no such page lies."""
    root = pathlib.Path(storage_root).resolve()
    earlier = root / earlier_relpath(page)
    built = root / relpath / ASSETS_DIRNAME
    if relpath == earlier_relpath(page) or not (earlier / "index.html").is_file() or not built.is_dir():
        return []
    if (earlier / ASSETS_DIRNAME).resolve() != earlier / ASSETS_DIRNAME:
        return []
    names = sorted(one.relative_to(built).as_posix() for one in built.rglob("*") if one.is_file() and not one.is_symlink())
    return [(name, built / name, earlier / ASSETS_DIRNAME / name) for name in names]


def earlier_page_lacks_files(storage_root: pathlib.Path, pages: Mapping[str, str]) -> bool:
    """Whether a server from before this layout would miss a file of these builds."""
    return any(not target.exists()
               for page, relpath in pages.items()
               for _name, _source, target in _files_for_earlier_page(storage_root, page, relpath))


def lay_beside_earlier_pages(storage_root: pathlib.Path, pages: Mapping[str, str]) -> list[str]:
    """Lay the builds' files beside the pages of a server from before this layout; only adding, and again when needed.

    Called with the lock of the publication held, which such a server takes too. Returns the files whose place is taken
    by other content: those stay as they are.
    """
    refused: list[str] = []
    for page, relpath in pages.items():
        files = _files_for_earlier_page(storage_root, page, relpath)
        if not files:
            continue
        folder = pathlib.Path(storage_root) / relpath
        ours = {name: inode for path in folder.parent.glob(".*.laid.json") for name, inode in _laid(path).items()}
        laid: dict[str, int] = {}
        for name, source, target in files:
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                if not target.exists():
                    try:
                        os.link(source, target)
                    except FileExistsError:
                        pass
                    except OSError:  # a storage without hard links
                        temporary = target.with_name(f".{target.name}.tmp.{os.getpid()}.{uuid.uuid4().hex}")
                        shutil.copyfile(source, temporary)
                        if target.exists():
                            temporary.unlink()
                        else:
                            temporary.rename(target)
                            laid[name] = target.stat().st_ino
                inode = target.stat().st_ino
                if inode == source.stat().st_ino or ours.get(name) == inode:
                    laid[name] = inode
                if not filecmp.cmp(source, target, shallow=False):
                    refused.append(target.relative_to(pathlib.Path(storage_root).resolve()).as_posix())
            except FileNotFoundError:  # the earlier server builds its page anew: the next preparation lays them again
                continue
        if laid:
            _write_json(_laid_path(storage_root, relpath), laid)
    return refused


def _take_back_laid(storage_root: pathlib.Path, relpath: str) -> None:
    """A build goes: its files beside the earlier page go too, unless another build needs them or they aren't ours."""
    path = _laid_path(storage_root, relpath)
    mine = _laid(path)
    path.unlink(missing_ok=True)
    needed = {name for other in path.parent.glob(".*.laid.json") for name in _laid(other)}
    assets = pathlib.Path(storage_root) / earlier_relpath(path.parent.name) / ASSETS_DIRNAME
    for name, inode in mine.items():
        target = assets / name
        try:
            if name not in needed and target.stat().st_ino == inode:
                target.unlink()
        except OSError:
            continue


def page_root(storage_root: pathlib.Path, page: str) -> pathlib.Path:
    """The folder to serve a page from where no version has a record: the last build's, else the earlier one."""
    relpath = current_pages(storage_root).get(page)
    return pathlib.Path(storage_root) / (str(relpath) if has_page(storage_root, relpath) else earlier_relpath(page))


def recorded_page_root(storage_root: pathlib.Path, page: str, recorded: str | None) -> pathlib.Path:
    """The folder a version's record names, whether it is there or not: never the page of another version."""
    return pathlib.Path(storage_root) / (recorded or f"{PAGES_DIRNAME}/{page}/.not-recorded")


def page_folders(storage_root: pathlib.Path, page: str) -> list[pathlib.Path]:
    """Every folder that holds a build of the page, the newest first."""

    def built_at(folder: pathlib.Path) -> float:
        try:
            return folder.stat().st_mtime
        except OSError:
            return 0.0

    try:
        folders = [one for one in (pathlib.Path(storage_root) / PAGES_DIRNAME / page).iterdir()
                   if not one.name.startswith(".") and one.is_dir() and not one.is_symlink()]
    except OSError:
        folders = []
    return [*sorted(folders, key=built_at, reverse=True), pathlib.Path(storage_root) / earlier_relpath(page)]


def asset_of_another_build(storage_root: pathlib.Path, page: str, path: str) -> pathlib.Path | None:
    """A file under ``assets/`` that another build of the same page brought.

    The page may have come from a server of another version, and the request for its file reaches this one. Such files
    carry their content's hash in their name. No link is followed, from the storage root down to the file.
    """
    parts = pathlib.PurePosixPath(str(path or "").lstrip("/")).parts
    if len(parts) < 2 or parts[0] != ASSETS_DIRNAME or ".." in parts:
        return None
    for folder in page_folders(pathlib.Path(storage_root).resolve(), page):
        target = folder.joinpath(*parts)
        if target.is_file() and target.resolve() == target:
            return target
    return None


def mark_used(storage_root: pathlib.Path, relpath: str) -> None:
    """A version uses this folder from now on: its time to stay begins again."""
    try:
        os.utime(pathlib.Path(storage_root) / relpath)
    except OSError:
        pass


def set_aside_if_unused(path: pathlib.Path, *, limit: float) -> pathlib.Path | None:
    """Move a record or folder nobody used since ``limit`` out of sight. Returns where it is, or None: it stays.

    Who begins to use one renews its time first and looks for it then (``mark_used``). So the time is read again after
    the move: renewed in between, it is moved back. Renewed later, the user doesn't find it and makes it anew.
    """
    hidden = path.with_name(f".removed.{path.name}.{uuid.uuid4().hex}")
    try:
        if path.stat().st_mtime > limit:
            return None
        path.rename(hidden)
        if hidden.stat().st_mtime <= limit:
            return hidden
        if not path.exists():
            hidden.rename(path)
            return None
    except OSError:
        return None
    return hidden  # somebody has made it anew already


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
            if not folder.is_dir() or relpath in kept:
                continue
            if folder.name.startswith(".removed."):  # left by a removal that was broken off
                shutil.rmtree(folder, ignore_errors=True)
                continue
            hidden = set_aside_if_unused(folder, limit=limit)
            if hidden is None:
                continue
            shutil.rmtree(hidden, ignore_errors=True)
            if folder.exists():
                continue  # made anew meanwhile: its signature and its files beside the earlier page count again
            signature_path(root, relpath).unlink(missing_ok=True)
            _take_back_laid(root, relpath)
            removed.append(relpath)
    return removed


__all__ = [
    "ASSETS_DIRNAME", "KEEP_UNUSED_SECONDS", "MAIN_PAGE", "asset_of_another_build", "current_pages", "earlier_page_lacks_files",
    "earlier_relpath", "has_page", "lay_beside_earlier_pages", "mark_used", "page_folders", "page_relpath", "page_root",
    "prune", "publish_current", "recorded_page_root", "set_aside_if_unused", "signature_path", "widget_page",
]
