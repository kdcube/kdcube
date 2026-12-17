"""A silent props refresh takes no snapshot of the previous props.

``refresh_bundle_props`` snapshots the previous props only to tell
``on_props_changed`` what changed. The Data Bus worker refreshes before every
handler with ``notify=False``, so that snapshot was a deep copy per handler that
nothing read.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from kdcube_ai_app.apps.chat.sdk.solutions.chatbot import entrypoint as entrypoint_mod
from kdcube_ai_app.apps.chat.tests.test_singleton_request_context import _ctx, _DummyConfig

STATE = {"tenant": "demo", "project": "demo-project"}


class _CopyCounter:
    """A props value that counts how often it is deep-copied."""

    copies = 0

    def __deepcopy__(self, memo):
        type(self).copies += 1
        return self


def _entrypoint(monkeypatch, overrides):
    monkeypatch.setattr(entrypoint_mod, "get_settings", lambda: SimpleNamespace(TENANT="demo", PROJECT="demo-project"))
    monkeypatch.setattr(entrypoint_mod, "create_kv_cache_from_env", lambda: None)

    class _ProbeEntrypoint(entrypoint_mod.BaseEntrypoint):
        def __init__(self, *args, **kwargs):
            self.events = []
            super().__init__(*args, **kwargs)

        def configuration_defaults(self):
            return {"feature": {"enabled": False}}

        async def execute_core(self, *, state, thread_id, params):
            del state, thread_id, params
            return {}

        async def on_props_changed(self, **kwargs):
            self.events.append(kwargs)

    ep = _ProbeEntrypoint(config=_DummyConfig(bundle_id="bundle.props"), comm_context=_ctx(user_type="registered"))
    ep.kv_cache = MagicMock()
    ep.kv_cache.get_json = AsyncMock(side_effect=lambda key: overrides())
    return ep


@pytest.mark.asyncio
async def test_a_silent_refresh_does_not_copy_the_previous_props(monkeypatch):
    ep = _entrypoint(monkeypatch, lambda: {"feature": {"enabled": True}})
    _CopyCounter.copies = 0
    ep.bundle_props = {"probe": _CopyCounter()}

    props = await ep.refresh_bundle_props(state=STATE, notify=False)

    assert _CopyCounter.copies == 0
    assert props["feature"]["enabled"] is True
    assert ep.events == []


@pytest.mark.asyncio
async def test_a_notifying_refresh_still_reports_the_previous_props(monkeypatch):
    ep = _entrypoint(monkeypatch, lambda: {"feature": {"enabled": True}})
    _CopyCounter.copies = 0
    probe = _CopyCounter()
    ep.bundle_props = {"probe": probe, "feature": {"enabled": False}}

    await ep.refresh_bundle_props(state=STATE)

    assert _CopyCounter.copies == 1
    assert len(ep.events) == 1
    assert ep.events[0]["previous_props"] == {"probe": probe, "feature": {"enabled": False}}
    assert ep.events[0]["current_props"]["feature"]["enabled"] is True


@pytest.mark.asyncio
async def test_a_new_write_is_seen_by_the_next_silent_refresh(monkeypatch):
    stored = {"feature": {"enabled": True, "name": "one"}}
    ep = _entrypoint(monkeypatch, lambda: {"feature": dict(stored["feature"])})

    first = await ep.refresh_bundle_props(state=STATE, notify=False)
    first["feature"]["name"] = "changed by a caller"
    stored["feature"]["name"] = "two"
    again = await ep.refresh_bundle_props(state=STATE, notify=False)

    assert again["feature"]["name"] == "two"
    assert ep.bundle_props_defaults["feature"] == {"enabled": False}
