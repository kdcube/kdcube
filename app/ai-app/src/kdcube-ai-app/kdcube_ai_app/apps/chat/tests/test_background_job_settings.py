"""A background job runs with the app's saved settings, or not at all."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from kdcube_ai_app.apps.chat.sdk.solutions.chatbot import entrypoint as entrypoint_mod
from kdcube_ai_app.apps.chat.tests.test_singleton_request_context import _ctx, _DummyConfig
from kdcube_ai_app.infra.plugin.bundle_loader import load_saved_bundle_props, on_job, run_background_job

JOB = {"bundle_id": "bundle.jobs", "tenant": "demo", "project": "demo-project", "params": {"work_kind": "one"}}


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(entrypoint_mod, "get_settings", lambda: SimpleNamespace(TENANT="demo", PROJECT="demo-project"))
    monkeypatch.setattr(entrypoint_mod, "create_kv_cache_from_env", lambda: None)

    class _App(entrypoint_mod.BaseEntrypoint):
        def configuration_defaults(self):
            return {"feature": {"enabled": False, "limit": 3}}

        async def execute_core(self, *, state, thread_id, params):
            return {}

        @on_job
        async def work(self, **kwargs):
            self.ran = True
            return {"feature": dict(self.bundle_props["feature"]), "work_kind": kwargs["work_kind"]}

    app = _App(config=_DummyConfig(bundle_id="bundle.jobs"), comm_context=_ctx(user_type="registered"))
    app.ran = False
    app.kv_cache = MagicMock()
    app.kv_cache.get_json = AsyncMock(return_value={"feature": {"enabled": True}})
    return app


@pytest.mark.asyncio
async def test_the_handler_sees_the_saved_settings(app):
    assert app.bundle_props["feature"]["enabled"] is False
    assert await run_background_job(app, **JOB) == {"feature": {"enabled": True, "limit": 3}, "work_kind": "one"}


@pytest.mark.asyncio
async def test_without_its_settings_the_job_fails_before_the_handler(app):
    app.kv_cache.get_json.side_effect = ConnectionError("no store")
    with pytest.raises(RuntimeError, match="'bundle.jobs'.*settings could not be loaded.*did not run"):
        await run_background_job(app, **JOB)
    assert app.ran is False


@pytest.mark.asyncio
async def test_an_app_without_saved_settings_runs_its_job():
    class _Plain:
        @on_job
        async def work(self, **kwargs):
            return kwargs

    assert await run_background_job(_Plain(), **JOB) == {"work_kind": "one"}


@pytest.mark.asyncio
@pytest.mark.parametrize("handler, message", [(None, "does not implement"), (lambda self, **_kwargs: None, "async")])
async def test_an_app_without_a_usable_handler_is_refused(handler, message):
    app = type("_App", (), {"work": on_job(handler)} if handler else {})()
    with pytest.raises(RuntimeError, match=message):
        await run_background_job(app, **JOB)


@pytest.mark.asyncio
async def test_only_what_the_app_accepts_is_passed():
    seen = []

    class _Narrow:
        async def refresh_bundle_props(self, *, state):
            seen.append(state)

    class _Wide:
        def refresh_bundle_props(self, **kwargs):
            seen.append(kwargs)

    for app in (_Narrow(), _Wide()):
        await load_saved_bundle_props(app, tenant="demo", project="demo-project", reason="scheduled_job")
    state = {"tenant": "demo", "project": "demo-project"}
    assert seen == [state, {"state": state, "notify": False, "reason": "scheduled_job"}]
