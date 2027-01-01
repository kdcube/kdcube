"""An anonymous chat message over the socket is refused at the message gate.

Over SSE an anonymous caller is refused by default; the socket now does the same
for a chat message, by default and on its own switch, while still letting the
visitor open the socket. The refusal happens before the conversation is resolved
or the message processed, and the answer is plain. A signed-in caller is
unaffected.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from kdcube_ai_app.apps.chat.ingress.socketio import chat as socket_chat
from kdcube_ai_app.apps.chat.ingress.socketio.chat import SocketIOChatHandler


class _Comm:
    def __init__(self):
        self.errors = []

    async def emit_error(self, svc, conv, *, error, target_sid=None, session_id=None):
        self.errors.append(error)


class _Sio:
    def __init__(self, session):
        self._session = session

    async def get_session(self, sid):
        return self._session


def _handler(session):
    # Build the handler without __init__ (which wires a real Socket.IO server);
    # set only the attributes _handle_chat_message touches.
    h = SocketIOChatHandler.__new__(SocketIOChatHandler)
    h.sio = _Sio(session)
    h._comm = _Comm()
    h.app = SimpleNamespace()
    h.chat_queue_manager = SimpleNamespace()
    h.gateway_adapter = SimpleNamespace()
    h.instance_id = "test-instance"
    h.max_upload_mb = 20
    return h


def _payload():
    return {"external_events": [{"type": "user_message", "text": "hello"}]}


def _session(user_type, **extra):
    us = {"user_type": user_type, "session_id": "sess-1", "fingerprint": "fp-1"}
    us.update(extra)
    return {"user_session": us, "request_context": None}


def test_anonymous_socket_message_is_refused_before_any_write(monkeypatch):
    writes = []

    async def _resolve(*a, **k):
        writes.append("resolve_ingress_conversation_id")
        return ("conv", True)

    async def _process(*a, **k):
        writes.append("process_chat_message")
        return {}

    async def _gw_ok(**k):
        return SimpleNamespace(kind="ok")

    # The two steps that resolve the conversation and process the message. An
    # anonymous message must be refused before either of them runs.
    monkeypatch.setattr(socket_chat, "resolve_ingress_conversation_id", _resolve)
    monkeypatch.setattr(socket_chat, "process_chat_message", _process)
    monkeypatch.setattr(socket_chat, "run_gateway_checks", _gw_ok)
    # Default behaviour (the switch unset): refuse.
    monkeypatch.delenv("CHAT_WS_REJECT_ANONYMOUS_MESSAGE", raising=False)

    h = _handler(_session("anonymous"))
    result = asyncio.run(h._handle_chat_message("sid-anon", _payload()))

    # Nothing is processed: the conversation is never resolved and the message is
    # never handled. This list is the heart of the test.
    assert writes == [], f"a visitor's refused message was still processed: {writes}"
    # Refused, cleanly.
    assert result["ok"] is False
    assert result["status"] == 401
    assert result["error_type"] == "anonymous_not_allowed"
    # A plain answer: no database table, column, row or path text.
    answer = " ".join(str(v) for v in result.values()).lower()
    for leak in ("database", "table", "column", "insert", "select", "conversation/unknown", "psql", "sql"):
        assert leak not in answer, f"answer leaks {leak!r}: {result}"
    # A plain error was emitted to the client.
    assert h._comm.errors, "no error was emitted to the visitor"
    assert "not allowed" in h._comm.errors[-1].lower()


def test_anonymous_message_may_be_allowed_when_the_switch_is_off(monkeypatch):
    reached = []

    async def _resolve(*a, **k):
        reached.append("resolve")
        raise _Stop()

    monkeypatch.setattr(socket_chat, "resolve_ingress_conversation_id", _resolve)

    async def _gw_ok(**k):
        return SimpleNamespace(kind="ok")

    monkeypatch.setattr(socket_chat, "run_gateway_checks", _gw_ok)
    # Explicitly off: parity with SSE's own opt-out, so a deployment can allow it.
    monkeypatch.setenv("CHAT_WS_REJECT_ANONYMOUS_MESSAGE", "0")

    h = _handler(_session("anonymous"))
    try:
        asyncio.run(h._handle_chat_message("sid-anon2", _payload()))
    except _Stop:
        pass
    assert "resolve" in reached, "with the switch off, an anonymous message should proceed"


def test_signed_in_message_passes_the_anonymous_gate(monkeypatch):
    reached = []

    async def _resolve(*a, **k):
        reached.append("resolve")
        raise _Stop()

    async def _gw_ok(**k):
        return SimpleNamespace(kind="ok")

    monkeypatch.setattr(socket_chat, "resolve_ingress_conversation_id", _resolve)
    monkeypatch.setattr(socket_chat, "run_gateway_checks", _gw_ok)
    monkeypatch.delenv("CHAT_WS_REJECT_ANONYMOUS_MESSAGE", raising=False)

    h = _handler(_session("registered", user_id="user-1", username="u", email="u@example.test"))
    try:
        asyncio.run(h._handle_chat_message("sid-reg", _payload()))
    except _Stop:
        pass
    # The signed-in message is not refused: it reaches conversation resolution.
    assert "resolve" in reached, "a signed-in message must pass the anonymous gate"
    # The anonymous gate did not fire: no "not allowed" refusal was emitted.
    # (The handler's generic error path may emit the _Stop sentinel's empty
    # message; only a refusal emit would carry the anonymous-not-allowed text.)
    assert not any("not allowed" in (e or "").lower() for e in h._comm.errors), \
        f"a signed-in message was refused by the anonymous gate: {h._comm.errors}"


class _Stop(Exception):
    """Stops the handler right after the anonymous gate, so the test needs no
    full conversation pipeline."""
