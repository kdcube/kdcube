# SPDX-License-Identifier: MIT
"""
Tests for the source-fingerprint accessors used by the static-UI route's
signature-aware short-circuit.

Covers:
 - `_compute_ui_build_signature` returns a stable fingerprint string
 - the fingerprint changes with a source file's content, never with its date
 - generated `.js` / `.jsx` siblings of `.ts` / `.tsx` files are ignored
   (regression for the shadow-file fix)
 - `compute_ui_main_view_signature` and `compute_ui_widget_signature` honour
   `enabled=false`, missing `src_folder`, and unknown widget aliases by
   returning `None`
"""

from __future__ import annotations

import asyncio
import os
import pathlib
import shutil
import signal
from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.sdk.solutions.chatbot.entrypoint import (
    BaseEntrypoint,
    _communicate_ui_build_process,
)
from kdcube_ai_app.infra.plugin import ui_pages


def _make_entrypoint(
    *,
    bundle_root: pathlib.Path,
    storage_root: pathlib.Path,
    bundle_props: dict | None = None,
) -> BaseEntrypoint:
    """
    Construct a BaseEntrypoint stub that doesn't run __init__.

    The signature accessors only need: `self.bundle_props`, `self.config`,
    `self.bundle_storage_root()`, `self._bundle_root()`. Everything else is
    irrelevant for these tests.
    """
    ep = BaseEntrypoint.__new__(BaseEntrypoint)
    ep.bundle_props = dict(bundle_props or {})
    ep.config = SimpleNamespace(ai_bundle_spec=SimpleNamespace(id="bundle@test"))
    ep.bundle_storage_root = lambda: storage_root  # type: ignore[assignment]
    ep._bundle_root = lambda: str(bundle_root)     # type: ignore[assignment]
    ep.logger = SimpleNamespace(log=lambda *args, **kwargs: None)
    return ep


def _touch(path: pathlib.Path, *, content: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _bump_mtime(path: pathlib.Path) -> None:
    """Force `st_mtime_ns` to differ even on filesystems with second
    resolution by writing fresh content."""
    current = path.read_text(encoding="utf-8") if path.exists() else ""
    path.write_text(current + "\n// edited\n", encoding="utf-8")
    # Also explicitly bump in case the filesystem coalesces same-second
    # writes (e.g. some EFS configurations).
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))


@pytest.mark.asyncio
async def test_cancelled_ui_build_reaps_its_process_group(monkeypatch):
    started = asyncio.Event()
    signals: list[tuple[int, int]] = []

    class _Process:
        pid = 4312
        returncode = None
        wait_calls = 0

        async def communicate(self):
            started.set()
            await asyncio.Event().wait()
            return b"", b""

        async def wait(self):
            self.wait_calls += 1
            self.returncode = -signal.SIGTERM
            return self.returncode

        def terminate(self):
            raise AssertionError("process-group termination should be used")

        def kill(self):
            raise AssertionError("process-group termination should be used")

    proc = _Process()
    monkeypatch.setattr(os, "killpg", lambda pid, sig: signals.append((pid, sig)))

    task = asyncio.create_task(
        _communicate_ui_build_process(proc, timeout_seconds=60)
    )
    await started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert signals == [(proc.pid, signal.SIGTERM)]
    assert proc.wait_calls == 1
    assert proc.returncode == -signal.SIGTERM


def test_compute_ui_widget_signature_changes_with_the_content_only(tmp_path):
    bundle_root = tmp_path / "bundle"
    storage_root = tmp_path / "storage"
    src = bundle_root / "ui" / "widgets" / "demo" / "src"
    _touch(src / "main.tsx", content="export const x = 1\n")
    _touch(src / "styles.css", content=".a{color:red}\n")

    ep = _make_entrypoint(
        bundle_root=bundle_root,
        storage_root=storage_root,
        bundle_props={
            "ui": {
                "widgets": {
                    "demo": {
                        "enabled": True,
                        "src_folder": "ui/widgets/demo/src",
                        "build_command": "npm install --no-package-lock && npm run build",
                    }
                }
            }
        },
    )

    sig_before = ep.compute_ui_widget_signature("demo")
    assert isinstance(sig_before, str) and sig_before

    _bump_mtime(src / "styles.css")

    sig_after = ep.compute_ui_widget_signature("demo")
    assert isinstance(sig_after, str) and sig_after
    assert sig_after != sig_before

    # A fresh checkout of the same commit: other dates, another place, the same page.
    copy = tmp_path / "another checkout"
    shutil.copytree(bundle_root, copy)
    for path in copy.rglob("*"):
        os.utime(path, (1, 1))
    ep._bundle_root = lambda: str(copy)
    assert ep.compute_ui_widget_signature("demo") == sig_after


def test_compute_ui_widget_signature_ignores_generated_shadow_files(tmp_path):
    """Vite/tsc emit `.js` (and `.js.map`) siblings of `.ts`/`.tsx` files
    inside the source folder on some configurations. Those generated
    artifacts must not change the fingerprint — otherwise the build would
    loop forever (regression check for the shadow-file fix)."""
    bundle_root = tmp_path / "bundle"
    storage_root = tmp_path / "storage"
    src = bundle_root / "ui" / "widgets" / "demo" / "src"
    _touch(src / "main.tsx", content="export const x = 1\n")

    ep = _make_entrypoint(
        bundle_root=bundle_root,
        storage_root=storage_root,
        bundle_props={
            "ui": {
                "widgets": {
                    "demo": {
                        "enabled": True,
                        "src_folder": "ui/widgets/demo/src",
                        "build_command": "npm install --no-package-lock && npm run build",
                    }
                }
            }
        },
    )

    sig_before = ep.compute_ui_widget_signature("demo")

    # Emit a generated .js sibling and a .js.map for main.tsx.
    _touch(src / "main.js", content="var x=1;//# sourceMappingURL=main.js.map\n")
    _touch(src / "main.js.map", content="{}")

    sig_after = ep.compute_ui_widget_signature("demo")
    assert sig_after == sig_before


def test_compute_ui_widget_signature_returns_none_when_disabled(tmp_path):
    bundle_root = tmp_path / "bundle"
    storage_root = tmp_path / "storage"
    src = bundle_root / "ui" / "widgets" / "demo" / "src"
    _touch(src / "main.tsx", content="export const x = 1\n")

    ep = _make_entrypoint(
        bundle_root=bundle_root,
        storage_root=storage_root,
        bundle_props={
            "ui": {
                "widgets": {
                    "demo": {
                        "enabled": False,
                        "src_folder": "ui/widgets/demo/src",
                        "build_command": "npm install --no-package-lock && npm run build",
                    }
                }
            }
        },
    )

    assert ep.compute_ui_widget_signature("demo") is None


def test_compute_ui_widget_signature_returns_none_when_missing_src_folder(tmp_path):
    bundle_root = tmp_path / "bundle"
    storage_root = tmp_path / "storage"

    ep = _make_entrypoint(
        bundle_root=bundle_root,
        storage_root=storage_root,
        bundle_props={
            "ui": {
                "widgets": {
                    "demo": {
                        "enabled": True,
                        # No src_folder — the build is unconfigured.
                        "build_command": "npm install --no-package-lock && npm run build",
                    }
                }
            }
        },
    )

    assert ep.compute_ui_widget_signature("demo") is None


def test_compute_ui_widget_signature_returns_none_for_unknown_alias(tmp_path):
    bundle_root = tmp_path / "bundle"
    storage_root = tmp_path / "storage"
    src = bundle_root / "ui" / "widgets" / "demo" / "src"
    _touch(src / "main.tsx", content="export const x = 1\n")

    ep = _make_entrypoint(
        bundle_root=bundle_root,
        storage_root=storage_root,
        bundle_props={
            "ui": {
                "widgets": {
                    "demo": {
                        "enabled": True,
                        "src_folder": "ui/widgets/demo/src",
                        "build_command": "npm install --no-package-lock && npm run build",
                    }
                }
            }
        },
    )

    assert ep.compute_ui_widget_signature("unknown-widget") is None


def test_compute_ui_main_view_signature_changes_with_source(tmp_path):
    bundle_root = tmp_path / "bundle"
    storage_root = tmp_path / "storage"
    src = bundle_root / "ui" / "main" / "src"
    _touch(src / "App.tsx", content="export const App = () => null\n")

    ep = _make_entrypoint(
        bundle_root=bundle_root,
        storage_root=storage_root,
        bundle_props={
            "ui": {
                "main_view": {
                    "enabled": True,
                    "src_folder": "ui/main/src",
                    "build_command": "npm install --no-package-lock && npm run build",
                }
            }
        },
    )

    sig_before = ep.compute_ui_main_view_signature()
    assert isinstance(sig_before, str) and sig_before

    _bump_mtime(src / "App.tsx")

    sig_after = ep.compute_ui_main_view_signature()
    assert isinstance(sig_after, str)
    assert sig_after != sig_before


def test_compute_ui_main_view_signature_returns_none_when_unconfigured(tmp_path):
    bundle_root = tmp_path / "bundle"
    storage_root = tmp_path / "storage"

    ep = _make_entrypoint(
        bundle_root=bundle_root,
        storage_root=storage_root,
        bundle_props={"ui": {}},
    )

    assert ep.compute_ui_main_view_signature() is None


def test_compute_ui_widget_signature_returns_none_when_storage_unavailable(tmp_path):
    bundle_root = tmp_path / "bundle"
    src = bundle_root / "ui" / "widgets" / "demo" / "src"
    _touch(src / "main.tsx", content="export const x = 1\n")

    ep = BaseEntrypoint.__new__(BaseEntrypoint)
    ep.bundle_props = {
        "ui": {
            "widgets": {
                "demo": {
                    "enabled": True,
                    "src_folder": "ui/widgets/demo/src",
                    "build_command": "npm install --no-package-lock && npm run build",
                }
            }
        }
    }
    ep.config = SimpleNamespace(ai_bundle_spec=SimpleNamespace(id="bundle@test"))
    ep.bundle_storage_root = lambda: None       # type: ignore[assignment]
    ep._bundle_root = lambda: str(bundle_root)  # type: ignore[assignment]

    assert ep.compute_ui_widget_signature("demo") is None


def _app_with_a_main_page_and_a_widget(tmp_path):
    bundle_root, storage_root = tmp_path / "bundle", tmp_path / "storage"
    storage_root.mkdir()
    _touch(bundle_root / "ui" / "main" / "page.txt", content="one")
    _touch(bundle_root / "ui" / "widgets" / "list" / "page.txt", content="list")
    build = ('echo built >> "{log}" && mkdir -p "$OUTDIR/assets" && cp page.txt "$OUTDIR/index.html"'
             ' && cp page.txt "$OUTDIR/assets/$(cat page.txt).js"')
    ep = _make_entrypoint(bundle_root=bundle_root, storage_root=storage_root, bundle_props={"ui": {
        "main_view": {"src_folder": "ui/main", "build_command": build.format(log=tmp_path / "main.log")},
        "widgets": {"list": {"src_folder": "ui/widgets/list", "build_command": build.format(log=tmp_path / "list.log")}}}})
    return ep, bundle_root, storage_root, lambda name: len((tmp_path / f"{name}.log").read_text().split())


def _files(root):
    return {one.relative_to(root).as_posix(): (one.read_text(), one.stat().st_mtime_ns)
            for one in root.rglob("*") if one.is_file()}


@pytest.mark.asyncio
async def test_a_new_main_page_leaves_every_built_page_as_it_is(tmp_path):
    ep, bundle_root, storage, builds = _app_with_a_main_page_and_a_widget(tmp_path)
    await ep._ensure_ui_build()
    first = ui_pages.current_pages(storage)
    before = {page: _files(storage / relpath) for page, relpath in first.items()}
    assert (builds("main"), builds("list")) == (1, 1)

    _touch(bundle_root / "ui" / "main" / "page.txt", content="second")
    await ep._ensure_ui_build()

    second = ui_pages.current_pages(storage)
    assert (builds("main"), builds("list")) == (2, 1)
    assert second["widget.list"] == first["widget.list"] and second["main"] != first["main"]
    assert (storage / second["main"] / "index.html").read_text() == "second"
    assert {page: _files(storage / relpath) for page, relpath in first.items()} == before   # the old main page too

    _touch(bundle_root / "ui" / "main" / "page.txt", content="one")   # the way back builds nothing
    await ep._ensure_ui_build()
    assert ui_pages.current_pages(storage) == first and builds("main") == 2


@pytest.mark.asyncio
async def test_a_main_page_that_fails_to_build_leaves_everything_as_it_was(tmp_path):
    ep, bundle_root, storage, _builds = _app_with_a_main_page_and_a_widget(tmp_path)
    await ep._ensure_ui_build()
    pages = ui_pages.current_pages(storage)
    (bundle_root / "ui" / "main" / "page.txt").unlink()
    _touch(bundle_root / "ui" / "main" / "other.txt", content="no page")
    with pytest.raises(RuntimeError, match="UI build failed"):
        await ep._ensure_ui_build()
    assert ui_pages.current_pages(storage) == pages
    assert all(ui_pages.has_page(storage, relpath) for relpath in pages.values())
    assert not list(storage.glob(".ui.build.tmp.*"))


@pytest.mark.asyncio
async def test_what_a_server_from_before_built_stays_and_gains_the_new_files(tmp_path):
    """That server still runs, or is started again. It finds its pages and their signatures as it left them."""
    ep, _bundle_root, storage, _builds = _app_with_a_main_page_and_a_widget(tmp_path)
    for name in ("ui/index.html", "ui/assets/old.js", "ui/widgets/list/index.html", "ui/widgets/list/assets/old.js",
                 "ui/widgets/removed/index.html", ".ui.signature", ".ui.widgets/list.signature",
                 ".ui.widgets/removed.signature", ".kdcube.app-deployment/static-widget-surfaces.v1.json"):
        _touch(storage / name, content="before")
    before = _files(storage)

    await ep._ensure_ui_build()

    after = _files(storage)
    assert {name: after.get(name) for name in before} == before
    added = {name for name in set(after) - set(before) if not name.startswith((".ui.pages/", ".kdcube.once/"))}
    assert added == {"ui/assets/one.js", "ui/widgets/list/assets/list.js"}


@pytest.mark.asyncio
async def test_a_removed_widget_is_named_no_more(tmp_path):
    ep, _bundle_root, storage, _builds = _app_with_a_main_page_and_a_widget(tmp_path)
    await ep._ensure_ui_build()
    ep.bundle_props = {"ui": {}}
    await ep._ensure_ui_build()
    assert ui_pages.current_pages(storage) == {}
