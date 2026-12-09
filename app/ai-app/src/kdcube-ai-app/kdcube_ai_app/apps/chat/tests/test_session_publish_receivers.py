"""P9b: publishing to a session tells the caller how many ingress replicas heard it.

``ServiceCommunicator._pub_async`` and ``pub``
(``infra/orchestration/app/communicator.py``) and ``ChatRelayCommunicator.emit``
for a session (``apps/chat/emitters.py``) return Redis PUBLISH's receiver
count as an int: 0 when no ingress replica is subscribed to that session's
channel, and the number of subscribed replicas while any is. An app can then
tell "nobody has this page open" from "sent", instead of publishing into
silence. The Redis double is the relay lifecycle tests' ``_FakeRedis``, which
counts physical subscriptions the way PUBLISH does.
"""

from __future__ import annotations

import pytest

from kdcube_ai_app.apps.chat.emitters import ChatRelayCommunicator
from kdcube_ai_app.apps.chat.tests.test_relay_pubsub_lifecycle import _FakeRedis
from kdcube_ai_app.infra.orchestration.app import communicator as communicator_module
from kdcube_ai_app.infra.orchestration.app.communicator import ServiceCommunicator

TENANT, PROJECT, SESSION = "tenant-a", "project-a", "page-session"


@pytest.fixture
async def bus(monkeypatch):
    """A publisher (proc) and two ingress replicas, each with its own communicator, on one Redis."""
    redis = _FakeRedis()
    monkeypatch.setattr(communicator_module, "get_async_redis_client", lambda _redis_url: redis)

    def relay() -> ChatRelayCommunicator:
        # Every process shares the relay identity, which prefixes the channel names.
        return ChatRelayCommunicator(comm=ServiceCommunicator(redis_url="redis://unused",
                                                              orchestrator_identity="kdcube.relay.chatbot"))

    publisher, first, second = relay(), relay(), relay()
    try:
        yield publisher, first, second
    finally:
        for made in (publisher, first, second):
            await made.unsubscribe()


def _channel(publisher: ChatRelayCommunicator) -> str:
    return publisher._session_channel(SESSION, tenant=TENANT, project=PROJECT)


def _count(value) -> int:
    assert type(value) is int, f"PUBLISH's receiver count as an int, not {value!r}"
    return value


@pytest.mark.asyncio
async def test_p9b_service_communicator_returns_the_receiver_count(bus):
    """P9b: ``pub`` and ``_pub_async`` return 0 with no replica on the session's channel, then 1, then 2."""
    publisher, first, second = bus
    comm, channel = publisher._comm, _channel(publisher)
    assert _count(await comm.pub("chat.step", None, {"n": 0}, channel=channel, session_id=SESSION)) == 0
    assert _count(await comm._pub_async("chat.step", None, {"n": 0}, channel=channel, session_id=SESSION)) == 0

    await first.acquire_session_channel(SESSION, tenant=TENANT, project=PROJECT)
    assert _count(await comm.pub("chat.step", None, {"n": 1}, channel=channel, session_id=SESSION)) == 1
    assert _count(await comm._pub_async("chat.step", None, {"n": 1}, channel=channel, session_id=SESSION)) == 1

    await second.acquire_session_channel(SESSION, tenant=TENANT, project=PROJECT)
    assert _count(await comm.pub("chat.step", None, {"n": 2}, channel=channel, session_id=SESSION)) == 2


@pytest.mark.asyncio
async def test_p9b_relay_emit_for_a_session_returns_the_receiver_count(bus):
    """P9b: ``emit`` to a session returns 0 before a replica holds the page, 1 while one does, 0 after it lets go."""
    publisher, first, _ = bus

    async def emit() -> int:
        return _count(await publisher.emit(event="chat.step", data={"step": "s"}, tenant=TENANT, project=PROJECT,
                                           session_id=SESSION))

    assert await emit() == 0
    await first.acquire_session_channel(SESSION, tenant=TENANT, project=PROJECT)
    assert await emit() == 1
    await first.release_session_channel(SESSION, tenant=TENANT, project=PROJECT)
    assert await emit() == 0


@pytest.mark.asyncio
async def test_p9b_app_service_event_to_a_session_returns_the_receiver_count(bus):
    """P9b: an app's ``comm.service_event`` to a page session returns the same count, so the app can drop a closed page."""
    from kdcube_ai_app.apps.chat.emitters import ChatCommunicator

    publisher, first, _ = bus
    comm = ChatCommunicator(
        emitter=publisher,
        tenant=TENANT,
        project=PROJECT,
        user_id="person-a",
        user_type="registered",
        service={"request_id": "r1", "tenant": TENANT, "project": PROJECT, "user": "person-a"},
        conversation={"session_id": SESSION, "conversation_id": "", "turn_id": ""},
        room=SESSION,
    )

    async def service_event() -> int:
        return _count(await comm.service_event(type="app.presence", step="app", status="completed", data={"n": 1}))

    assert await service_event() == 0
    await first.acquire_session_channel(SESSION, tenant=TENANT, project=PROJECT)
    assert await service_event() == 1
    await first.release_session_channel(SESSION, tenant=TENANT, project=PROJECT)
    assert await service_event() == 0
