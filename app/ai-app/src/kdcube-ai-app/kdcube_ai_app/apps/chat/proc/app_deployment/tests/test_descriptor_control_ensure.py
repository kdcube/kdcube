# SPDX-License-Identifier: MIT

"""Each load of an application keeps its descriptor Controls current, in the background.

A platform-only restart keeps the deployment's generation, so the deployment
publishes nothing; the ensure scheduled from ``on_bundle_load`` publishes
instead. It never gates readiness, retries only an unreachable Hub, records a
refusal once, and a load that was reloaded writes nothing.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.proc.app_deployment import coordinator, descriptor_controls
from kdcube_ai_app.apps.chat.sdk.infra import descriptor_control_ensure
from kdcube_ai_app.apps.chat.sdk.runtime import agent_capability_control, agent_inventory
from kdcube_ai_app.infra.plugin import bundle_loader

PROPS = {"surfaces": {"as_consumer": {"agents": {"main": {}, "helper": {}}}}}


class _Scope:
    def __init__(self) -> None:
        self.current = True

    def is_current(self) -> bool:
        return self.current


class _Readiness:
    def __init__(self) -> None:
        self.notices: list[dict] = []

    def record_notice(self, **kwargs) -> bool:
        self.notices.append(kwargs)
        return True


class _Logger:
    def __init__(self) -> None:
        self.lines: list[tuple[str, str]] = []

    def log(self, message: str, level: str = "INFO") -> None:
        self.lines.append((level, message))


class _Hub:
    """Connection Hub's answer per agent: holds a descriptor once published."""

    def __init__(self, answers=None) -> None:
        self.answers = list(answers or [])
        self.held: set[str] = set()
        self.calls: list[str] = []

    async def publish(self, workflow, *, catalog, agent_id, bundle_props, identity):
        self.calls.append(agent_id)
        if self.answers:
            answer = self.answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        changed = agent_id not in self.held
        self.held.add(agent_id)
        return {"ok": True, "control_changed": changed}


@pytest.fixture
def hub(monkeypatch):
    hub = _Hub()
    monkeypatch.setattr(agent_capability_control, "publish_agent_capability_control", hub.publish)
    monkeypatch.setattr(agent_inventory, "agent_capabilities_catalog", lambda *a, **k: {})

    async def props_now(workflow, **_kwargs):
        return dict(PROPS)

    monkeypatch.setattr(coordinator, "effective_props_now", props_now)
    return hub


async def _ensure(tmp_path, *, scope=None, sleep=None, readiness=None, logger=None):
    sleeps: list[float] = []

    async def _sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if sleep is not None:
            await sleep(seconds)

    outcomes = await descriptor_controls.ensure_agent_descriptor_controls(
        workflow=SimpleNamespace(), scope=scope or _Scope(), tenant="t", project="p", bundle_id="agent@1-0",
        storage_root=tmp_path, redis=None, pg_pool=None, logger=logger, sleep=_sleep,
        readiness=readiness or _Readiness())
    return outcomes, sleeps


@pytest.mark.asyncio
async def test_a_load_publishes_every_declared_agent_once(tmp_path, hub) -> None:
    outcomes, sleeps = await _ensure(tmp_path)
    assert outcomes == {"helper": "published", "main": "published"}
    assert sleeps == []
    assert sorted(hub.calls) == ["helper", "main"]


@pytest.mark.asyncio
async def test_two_processes_produce_one_write_each_and_the_later_gets_unchanged(tmp_path, hub) -> None:
    (first, _), (second, _) = await asyncio.gather(_ensure(tmp_path), _ensure(tmp_path))
    assert sorted([first["main"], second["main"]]) == ["published", "unchanged"]
    assert sorted([first["helper"], second["helper"]]) == ["published", "unchanged"]


@pytest.mark.asyncio
async def test_an_unreachable_hub_is_retried_with_backoff_and_logged_once_per_state(tmp_path, hub) -> None:
    hub.answers = [ConnectionError("down"), ConnectionError("down"),
                   ConnectionError("down"), ConnectionError("down")]
    logger = _Logger()
    outcomes, sleeps = await _ensure(tmp_path, logger=logger)
    assert outcomes == {"helper": "published", "main": "published"}
    assert sleeps == list(descriptor_controls.ENSURE_BACKOFF_SECONDS[:2])
    waiting = [message for level, message in logger.lines if "waiting:" in message]
    assert len(waiting) == 1 and "failed:ConnectionError" in waiting[0]


@pytest.mark.asyncio
async def test_a_refusal_is_recorded_once_and_never_retried(tmp_path, hub) -> None:
    hub.answers = [{"ok": False, "error": "agent_descriptor_invalid", "status": 422}]
    readiness = _Readiness()
    outcomes, sleeps = await _ensure(tmp_path, readiness=readiness)
    # The refused agent is not tried again; the other one publishes.
    assert outcomes["helper"] == "refused:agent_descriptor_invalid"
    assert outcomes["main"] == "published"
    assert hub.calls.count("helper") == 1
    assert sleeps == []
    assert len(readiness.notices) == 1
    notice = readiness.notices[0]
    assert notice["code"] == descriptor_controls.ENSURE_REFUSED_NOTICE
    assert notice["application_id"] == "agent@1-0"
    assert "agent=helper error=agent_descriptor_invalid" in notice["message"]


@pytest.mark.asyncio
async def test_a_reload_during_backoff_ends_the_old_ensure_without_a_write(tmp_path, hub) -> None:
    hub.answers = [ConnectionError("down"), ConnectionError("down")]
    scope = _Scope()

    async def reloaded_while_waiting(_seconds: float) -> None:
        scope.current = False

    outcomes, sleeps = await _ensure(tmp_path, scope=scope, sleep=reloaded_while_waiting)
    assert len(sleeps) == 1
    assert len(hub.calls) == 2  # the first attempt only
    assert hub.held == set()


@pytest.mark.asyncio
async def test_a_reload_during_a_publication_stops_before_the_next_agent(tmp_path, hub, monkeypatch) -> None:
    scope = _Scope()
    published: list[str] = []

    async def publish(workflow, *, catalog, agent_id, bundle_props, identity):
        published.append(agent_id)
        scope.current = False  # the application is reloaded while this call is in flight
        return {"ok": True, "control_changed": True}

    monkeypatch.setattr(agent_capability_control, "publish_agent_capability_control", publish)
    await _ensure(tmp_path, scope=scope)
    assert published == ["helper"]


@pytest.mark.asyncio
async def test_a_publication_lock_held_elsewhere_is_waited_out_with_backoff(tmp_path, hub, monkeypatch) -> None:
    monkeypatch.setattr(descriptor_controls, "ENSURE_LOCK_WAIT_SECONDS", 0.05)
    release = asyncio.Event()

    async def held_by_a_deployment():
        async with descriptor_controls.descriptor_control_publish_lock(
                tmp_path, bundle_id="agent@1-0", wait_seconds=1.0):
            await release.wait()

    holder = asyncio.create_task(held_by_a_deployment())
    await asyncio.sleep(0.05)

    async def let_go(_seconds: float) -> None:
        release.set()
        await holder

    outcomes, sleeps = await _ensure(tmp_path, sleep=let_go)
    assert outcomes == {"helper": "published", "main": "published"}
    assert len(sleeps) == 1


@pytest.mark.asyncio
async def test_on_bundle_load_schedules_the_ensure_only_where_it_is_registered(tmp_path, monkeypatch) -> None:
    from kdcube_ai_app.apps.chat.sdk.solutions.chatbot.entrypoint import BaseEntrypoint

    calls: list[dict] = []
    release = asyncio.Event()

    async def ensure(**kwargs):
        calls.append(kwargs)
        await release.wait()

    app = SimpleNamespace(
        bundle_props=PROPS, comm_context=SimpleNamespace(actor=SimpleNamespace(tenant_id="t", project_id="p")),
        config=SimpleNamespace(ai_bundle_spec=SimpleNamespace(id="agent@1-0")),
        bundle_storage_root=lambda: tmp_path, redis="redis", pg_pool="pool", logger=None)
    spec = bundle_loader.BundleSpec(id="agent@1-0", path=str(tmp_path / "agent"), module="entrypoint")
    bundle_loader.clear_bundle_loader_caches()
    token = bundle_loader._current_bundle_load_scope.set(
        bundle_loader._bundle_load_scope(spec, app.comm_context))
    try:
        descriptor_control_ensure.register_descriptor_control_ensure(None)
        assert BaseEntrypoint._schedule_descriptor_control_ensure(app) is None  # an ingress process

        descriptor_control_ensure.register_descriptor_control_ensure(ensure)
        no_agents = SimpleNamespace(**{**vars(app), "bundle_props": {}})
        assert BaseEntrypoint._schedule_descriptor_control_ensure(no_agents) is None

        task = BaseEntrypoint._schedule_descriptor_control_ensure(app)
        assert isinstance(task, asyncio.Task)
        await asyncio.sleep(0)
        assert calls and calls[0]["bundle_id"] == "agent@1-0" and calls[0]["storage_root"] == tmp_path
        assert calls[0]["scope"].is_current()

        bundle_loader.evict_bundle_scope(spec, drop_sys_modules=False)  # a reload
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        bundle_loader._current_bundle_load_scope.reset(token)
        descriptor_control_ensure.register_descriptor_control_ensure(None)
        bundle_loader.clear_bundle_loader_caches()
