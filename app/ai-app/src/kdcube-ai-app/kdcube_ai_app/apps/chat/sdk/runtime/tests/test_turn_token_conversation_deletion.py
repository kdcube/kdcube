"""No turn token while the conversation is being deleted."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.sdk.runtime import agent_capability_control as control


class _DeletionIndex:
    def __init__(self, deleting=False, fails=False, epoch=0):
        self.deleting, self.fails, self.epoch, self.asked = deleting, fails, epoch, []

    async def conversation_deletion_status(self, *, user_id, conversation_id):
        self.asked.append((user_id, conversation_id))
        if self.fails:
            raise RuntimeError("pg down")
        return {"open_deletion_id": "del_1" if self.deleting else None, "epoch": self.epoch}


def _entrypoint(index):
    async def get_ctx_client():
        return SimpleNamespace(idx=index)

    return SimpleNamespace(get_ctx_client=get_ctx_client)


@pytest.fixture
def hub_calls(monkeypatch):
    calls = []
    monkeypatch.setattr(control, "agent_capability_identity",
                        lambda entrypoint: {"tenant": "t", "project": "p", "bundle_id": "app@1-0", "user_id": "u1"})

    async def hub(entrypoint, kind, payload, **kwargs):
        calls.append(payload)
        return SimpleNamespace(ok=True, object={"turn_token": "tok"}, error=None)

    monkeypatch.setattr(control, "_call_connection_hub", hub)
    return calls


@pytest.mark.asyncio
@pytest.mark.parametrize("deleting,fails,expected", [(True, False, "conversation_deleting"),
                                                     (False, True, "conversation_registry_unavailable")])
async def test_every_token_path_is_refused_for_a_conversation_being_deleted(hub_calls, deleting, fails, expected):
    """Turn start, per-call MCP tokens and renewal all come through here; the check fails closed."""
    index = _DeletionIndex(deleting=deleting, fails=fails)
    for mode, token in (("renew", ""), ("per_call", ""), ("renew", "previous-token")):
        answer = await control.request_agent_turn_token(_entrypoint(index), agent_id="agent", conversation_id="c1",
                                                        turn_id="turn-1", mode=mode, turn_token=token)
        assert answer["ok"] is False and answer["error"] == expected
    assert hub_calls == [] and index.asked == [("u1", "c1")] * 3


@pytest.mark.asyncio
async def test_a_conversation_without_an_open_deletion_gets_its_token_naming_its_epoch(hub_calls):
    answer = await control.request_agent_turn_token(_entrypoint(_DeletionIndex(epoch=5000)), agent_id="agent",
                                                    conversation_id="c1", turn_id="turn-1")
    assert answer == {"ok": True, "turn_token": "tok"} and len(hub_calls) == 1
    assert hub_calls[0]["conversation_epoch"] == 5000


@pytest.mark.asyncio
async def test_a_running_workflow_names_its_conversation_through_its_own_client(hub_calls):
    """A workflow holds its conversation client as an attribute, not behind get_ctx_client()."""
    index = _DeletionIndex(epoch=7)
    workflow = SimpleNamespace(ctx_client=SimpleNamespace(idx=index), conv_idx=index)

    answer = await control.request_agent_turn_token(workflow, agent_id="agent", conversation_id="c1",
                                                    turn_id="turn-1")

    assert answer == {"ok": True, "turn_token": "tok"}
    assert index.asked == [("u1", "c1")] and hub_calls[0]["conversation_epoch"] == 7


@pytest.mark.asyncio
async def test_a_workflow_with_only_its_index_is_checked_too(hub_calls):
    index = _DeletionIndex(deleting=True)

    answer = await control.request_agent_turn_token(SimpleNamespace(conv_idx=index), agent_id="agent",
                                                    conversation_id="c1", turn_id="turn-1")

    assert answer["error"] == "conversation_deleting" and hub_calls == []
