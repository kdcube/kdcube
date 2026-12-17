# SPDX-License-Identifier: MIT

"""Who builds the widgets after a reload: the load hook or the app deployment.

Every request to an app on a process waits for that app's load hook
(``bundle_loader._maybe_run_bundle_on_load``). When the hook built the widgets
inline, the first requests after a reload with changed widget source waited
for npm install, tsc and vite. With static widget delivery ``shadow`` or
``deployed`` the deployment barrier builds them, so the hook must not.
"""

from __future__ import annotations

import asyncio
from types import ModuleType, SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.sdk.solutions.chatbot.entrypoint import BaseEntrypoint
from kdcube_ai_app.infra.plugin.bundle_loader import (
    BundleSpec,
    _maybe_run_bundle_on_load,
    clear_bundle_loader_caches,
)


def _settings(mode: str):
    return SimpleNamespace(
        PLATFORM=SimpleNamespace(APPLICATIONS=SimpleNamespace(STATIC_WIDGET_DELIVERY_MODE=mode)))


class _AppWithChangedWidgetSource(BaseEntrypoint):
    """An app whose widget build would never finish: changed source, a build that hangs."""

    async def refresh_bundle_props(self, **kwargs):
        return None

    async def _ensure_ui_build(self):
        self.build_started.set()
        await asyncio.Event().wait()

    async def _ensure_named_services_schema_indexes(self):
        return None

    async def _publish_named_services_discovery(self):
        return None

    async def _ensure_public_content_indexes(self):
        return None

    def _schedule_descriptor_control_ensure(self):
        return None


def _app(mode: str) -> _AppWithChangedWidgetSource:
    app = _AppWithChangedWidgetSource.__new__(_AppWithChangedWidgetSource)
    app.settings = _settings(mode)
    app.bundle_props = {}
    app._comm_context = SimpleNamespace(actor=SimpleNamespace(tenant_id="tenant-a", project_id="project-a"))
    app.config = SimpleNamespace(log_level="INFO", ai_bundle_spec=SimpleNamespace(id="widget-app"))
    app.build_started = asyncio.Event()
    return app


async def _first_request_after_reload(app: _AppWithChangedWidgetSource, *, timeout: float) -> None:
    """What a request does before its handler runs: wait for the app's load hook on this process."""
    await asyncio.wait_for(
        _maybe_run_bundle_on_load(
            instance=app,
            mod=ModuleType("widget_app"),
            spec=BundleSpec(id="widget-app", path="/tmp/widget-app", module="entrypoint"),
            config=app.config,
            comm_context=app._comm_context,
            pg_pool=None,
            redis=None,
        ),
        timeout=timeout,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["deployed", "shadow"])
async def test_request_after_reload_does_not_wait_for_the_widget_build(mode: str) -> None:
    clear_bundle_loader_caches()
    app = _app(mode)

    await _first_request_after_reload(app, timeout=2.0)

    assert not app.build_started.is_set()
    clear_bundle_loader_caches()


@pytest.mark.asyncio
async def test_legacy_delivery_still_builds_the_widgets_in_the_load_hook() -> None:
    clear_bundle_loader_caches()
    app = _app("legacy")

    with pytest.raises(asyncio.TimeoutError):
        await _first_request_after_reload(app, timeout=0.5)

    assert app.build_started.is_set()
    clear_bundle_loader_caches()


def test_an_unreadable_mode_keeps_the_build_in_the_load_hook() -> None:
    app = _app("cdn")
    app.logger = SimpleNamespace(log=lambda *args, **kwargs: None)

    assert app._ui_build_owned_by_app_deployment() is False
