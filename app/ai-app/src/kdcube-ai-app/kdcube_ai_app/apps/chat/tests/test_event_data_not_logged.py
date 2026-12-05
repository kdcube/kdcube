"""A published event's data never reaches a log record, at any level.

Callers pass data through pub/sub that they deliberately never store (for
example page content and search text from a console). The communicator's
publish and listen paths and the SSE relay log routing fields only: event,
channel, sid, session, and a size.
"""

from __future__ import annotations

import contextlib
import logging

import pytest

from kdcube_ai_app.apps.chat.ingress.sse import chat as sse_chat
from kdcube_ai_app.infra.orchestration.app import communicator as communicator_module
from kdcube_ai_app.infra.orchestration.app.communicator import ServiceCommunicator

MARKER = "event-data-never-logged-7f3c"


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def messages(self) -> list[str]:
        return [record.getMessage() for record in self.records]


@contextlib.contextmanager
def _captured(*loggers: logging.Logger):
    """Attach straight to each logger at DEBUG, so propagation settings cannot hide a record."""
    handler = _Capture()
    saved = [(lg, lg.level) for lg in loggers]
    for lg in loggers:
        lg.addHandler(handler)
        lg.setLevel(logging.DEBUG)
    try:
        yield handler
    finally:
        for lg, level in saved:
            lg.removeHandler(handler)
            lg.setLevel(level)


def _assert_marker_never_logged(handler: _Capture) -> None:
    for record in handler.records:
        assert MARKER not in record.getMessage(), record.getMessage()
        assert MARKER not in repr(record.args), record.args


class _FakeRedis:
    def __init__(self) -> None:
        self.published: list[tuple[str, str]] = []

    async def publish(self, channel: str, payload: str) -> int:
        self.published.append((channel, payload))
        return 1


class _FakePubSub:
    def __init__(self, messages: list[dict]) -> None:
        self._messages = messages

    async def listen(self):
        for message in self._messages:
            yield message


@pytest.fixture
def comm(monkeypatch):
    redis = _FakeRedis()
    monkeypatch.setattr(communicator_module, "get_async_redis_client", lambda _url: redis)
    service = ServiceCommunicator(redis_url="redis://unused", orchestrator_identity="test.event_data")
    return service, redis


@pytest.mark.asyncio
async def test_publish_logs_routing_fields_but_never_the_event_data(comm):
    service, redis = comm
    data = {"page": f"page text {MARKER}", "search": MARKER, "nested": {"value": MARKER}}

    with _captured(communicator_module.logger) as handler:
        await service.pub("chat_step", "sid-1", data, channel="chat.events", session_id="session-1")

    assert len(redis.published) == 1 and MARKER in redis.published[0][1]  # the data is still published
    _assert_marker_never_logged(handler)
    [line] = [m for m in handler.messages() if m.startswith("Publishing event")]
    for field in ("chat_step", "chat.events", "sid-1", "session-1", "chars="):
        assert field in line, line


@pytest.mark.asyncio
async def test_an_undecodable_message_logs_its_size_but_never_its_bytes(comm):
    service, _ = comm
    raw = f"not json {MARKER}".encode()
    service._pubsub = _FakePubSub([{"type": "message", "data": raw}])

    with _captured(communicator_module.logger) as handler:
        received = [payload async for payload in service.listen()]

    assert received == []
    _assert_marker_never_logged(handler)
    assert any("JSON decode error" in m and f"bytes={len(raw)}" in m for m in handler.messages()), handler.messages()


@pytest.mark.asyncio
async def test_a_failing_subscriber_logs_its_error_class_but_never_its_text(comm):
    import asyncio

    service, _ = comm
    service._pubsub = _FakePubSub([{"type": "message", "data": f'{{"event": "chat_step", "data": {{"x": "{MARKER}"}}}}'.encode()}])

    def subscriber(payload):
        raise KeyError(payload["data"]["x"])  # the exception text is the payload value

    with _captured(communicator_module.logger) as handler:
        await service.start_listener(subscriber)
        for _ in range(50):
            if any("on_message error" in m for m in handler.messages()):
                break
            await asyncio.sleep(0.02)
        service._listen_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await service._listen_task

    _assert_marker_never_logged(handler)
    assert any("on_message error error=KeyError" in m for m in handler.messages()), handler.messages()


@pytest.mark.asyncio
async def test_sse_relay_warnings_never_log_the_message_data():
    from kdcube_ai_app.apps.chat.emitters import PROJECT_BROADCAST_ROOM

    hub = sse_chat.SSEHub(chat_comm=object())
    unrouted = {"event": "chat_step", "target_sid": "sid-1", "data": {"text": MARKER}}
    no_scope = {"event": "chat_service", "session_id": PROJECT_BROADCAST_ROOM,
                "data": {"type": "demo.snapshot", "service": {}, "data": {"text": MARKER}}}

    with _captured(sse_chat.logger) as handler:
        await hub._on_relay(unrouted)
        await hub._on_relay(no_scope)

    _assert_marker_never_logged(handler)
    messages = handler.messages()
    assert any("unrouted message event=chat_step" in m and "target_sid=sid-1" in m for m in messages), messages
    assert any("missing tenant/project event=chat_service type=demo.snapshot" in m for m in messages), messages
