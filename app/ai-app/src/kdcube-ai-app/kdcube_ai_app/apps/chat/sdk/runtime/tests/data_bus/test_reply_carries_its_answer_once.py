# SPDX-License-Identifier: MIT
"""A handler's answer travels once. The readable text that chat events carry would be a second copy of it."""

from __future__ import annotations

import json

import pytest

from kdcube_ai_app.apps.chat.emitters import ChatCommunicator
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.types import DataBusMessage, DataBusReply

ROWS = [{"name": f"worker-{n}", "state": "listening"} for n in range(200)]


class _Relay:
    def __init__(self):
        self.sent = []

    async def emit(self, *, event, data, **_route):
        self.sent.append((event, json.loads(json.dumps(data))))
        return 1


def _reply():
    relay = _Relay()
    comm = ChatCommunicator(
        emitter=relay, tenant="t", project="p", user_id="u", user_type="registered",
        service={}, conversation={"session_id": "s", "conversation_id": "c", "turn_id": None})
    message = DataBusMessage(
        message_id="m1", tenant="t", project="p", bundle_id="board", subject="board.workers.list", object_ref="board")
    return DataBusReply(message=message, comm=comm), relay


@pytest.mark.parametrize("kind", ["ok", "accepted", "conflict", "error", "event"])
async def test_every_kind_of_answer_travels_once(kind):
    reply, relay = _reply()
    answer = {"workers": ROWS}
    if kind == "error":
        await reply.error("code", "message", details=answer)
    elif kind == "event":
        await reply.event("kdcube.data_bus.progress", answer)
    else:
        await getattr(reply, kind)(answer)
    [(event, sent)] = relay.sent
    assert event == "chat_service"
    data = sent["data"]["data"]
    assert (data["details"] if kind == "error" else data) == answer
    assert "markdown" not in sent["event"]
    text = json.dumps(sent)
    assert text.count("worker-199") == 1 and len(text) < 1.1 * len(json.dumps(answer)) + 1000
