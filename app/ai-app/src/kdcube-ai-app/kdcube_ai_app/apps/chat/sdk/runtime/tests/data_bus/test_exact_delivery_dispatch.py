"""Listener fairness, bounded admission and transport isolation for exact events."""
from __future__ import annotations

import asyncio
import copy
from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.ingress.socketio.chat import SocketIOChatHandler
from kdcube_ai_app.apps.chat.ingress.socketio.exact_delivery import ExactLiveDeliveryQueue
from kdcube_ai_app.apps.chat.sdk.integrations.telegram.stream import TelegramActivityStreamer
from kdcube_ai_app.apps.chat.sdk.config_scopes import ServiceConfig
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus import DataBusExactRouteError, DataBusLiveSessionRegistry
from kdcube_ai_app.apps.chat.sdk.runtime.tests.data_bus.test_exact_live_delivery import (
    MARKER, SCOPE, Wire, authority, publisher, register, replica,
)


async def pending():
    wire = Wire()
    registry = DataBusLiveSessionRegistry(wire)
    live, route = await register(registry)
    await publisher(wire).publish_exact(route=route, event_type="example.answer", data={"answer": MARKER})
    return wire, live, route, replica(wire, live), wire.messages[-1][1]


@pytest.mark.asyncio
async def test_slow_authority_does_not_block_relay_loop_or_ordinary_traffic(authority, caplog):
    wire, live, route, holder, message = await pending()
    entered, never = asyncio.Event(), asyncio.Event()

    async def blocked():
        entered.set()
        await never.wait()

    authority.before_read = blocked
    queue = holder._exact_live_delivery = ExactLiveDeliveryQueue(holder, timeout_seconds=.05)
    relay = publisher(wire).relay
    relay.add_listener(SocketIOChatHandler._on_pubsub_message.__get__(holder, type(holder)))
    ordinary = []

    async def other_transport(event):
        ordinary.append(event)

    relay.add_listener(other_transport)
    try:
        # A baseline inline await times out here, before unrelated traffic runs.
        await asyncio.wait_for(relay._dispatch(message), .2)
        await asyncio.wait_for(entered.wait(), .2)
        normal = {"event": "ordinary", "data": {}}
        await asyncio.wait_for(relay._dispatch(normal), .2)
        assert ordinary == [normal]  # No private exact event reached this listener.
        await asyncio.wait_for(queue.join(), 1)
        assert queue.pending_count == 0 and not any(row[0] == "chat_service" for row in holder.sent)
        assert "exact_delivery_timeout" in caplog.text and MARKER not in caplog.text
    finally:
        await queue.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("guard", [None, "route"])
async def test_actual_telegram_listener_never_receives_guarded_events(authority, guard):
    wire, live, route, holder, message = await pending()
    if guard is None:
        message["delivery_binding"] = None  # Malformed guards are private too.
    relay = publisher(wire).relay
    streamer = TelegramActivityStreamer(comm=SimpleNamespace(), bot_token="synthetic", chat_id="synthetic")
    relay.add_listener(streamer._on_relay_message)
    await relay._dispatch(message)
    assert streamer._queue.empty()
    normal = {"event": "chat_service", "data": {"type": "chat.service", "data": {"status": "working"}}}
    await relay._dispatch(normal)
    assert streamer._queue.qsize() == 1, "ordinary Telegram activity keeps its behavior"


@pytest.mark.asyncio
async def test_socket_queue_preserves_order_and_copies_before_authority_await(authority):
    wire, live, route, holder, message = await pending()
    entered, release = asyncio.Event(), asyncio.Event()

    async def blocked():
        entered.set()
        await release.wait()

    authority.before_read = blocked
    queue = ExactLiveDeliveryQueue(holder, timeout_seconds=1)
    second = copy.deepcopy(message)
    second["data"]["data"]["answer"] = "second"
    try:
        assert queue.submit(message) and queue.submit(second)
        await entered.wait()
        message["data"]["data"]["answer"] = "changed"
        second["data"]["data"]["answer"] = "changed-again"
        release.set()
        await asyncio.wait_for(queue.join(), 1)
        assert [row[1]["data"]["answer"] for row in holder.sent] == [MARKER, "second"]
        assert queue.pending_count == 0
    finally:
        await queue.close()


@pytest.mark.asyncio
async def test_pending_limits_and_global_concurrency_are_bounded(authority, caplog):
    wire, first, route, holder, message = await pending()
    second, second_route = await register(DataBusLiveSessionRegistry(wire), socket="socket-b")
    await publisher(wire).publish_exact(route=second_route, event_type="example.answer", data={"answer": MARKER})
    other_message = wire.messages[-1][1]
    holder._sid_to_session_id[second.socket_id] = second.session_id
    holder._sid_to_tenant_project[second.socket_id] = {"tenant": SCOPE["tenant"], "project": SCOPE["project"]}
    registrations = {first.socket_id: first.registration_id, second.socket_id: second.registration_id}
    holder._live_leases = SimpleNamespace(registration_id=lambda sid: registrations.get(sid))
    entered, release = asyncio.Event(), asyncio.Event()
    active, peak = 0, 0

    async def blocked():
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        entered.set()
        try:
            await release.wait()
        finally:
            active -= 1

    authority.before_read = blocked
    queue = ExactLiveDeliveryQueue(holder, max_pending=2, max_per_socket=1, concurrency=1, timeout_seconds=1)
    try:
        assert queue.submit(message)
        assert not queue.submit(message), "per-socket bound includes the active job"
        assert queue.submit(other_message)
        assert not queue.submit(other_message), "global pending bound includes both sockets"
        await entered.wait()
        assert queue.pending_count == 2 and peak == 1
        release.set()
        await asyncio.wait_for(queue.join(), 1)
        assert len(holder.sent) == 2 and peak == 1 and queue.pending_count == 0
        assert "exact_delivery_overloaded" in caplog.text and MARKER not in caplog.text
    finally:
        await queue.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("started", [False, True])
async def test_shutdown_discards_queued_payloads_and_releases_all_capacity(authority, started):
    wire, live, route, holder, message = await pending()
    entered, never = asyncio.Event(), asyncio.Event()

    async def blocked():
        entered.set()
        await never.wait()

    authority.before_read = blocked
    queue = ExactLiveDeliveryQueue(holder)
    assert queue.submit(message) and queue.submit(message)
    if started:
        await entered.wait()
    await asyncio.wait_for(queue.close(), 1)
    assert queue.pending_count == 0 and not queue._queues and not queue._tasks
    assert not holder.sent and not queue.submit(message)


@pytest.mark.asyncio
@pytest.mark.parametrize("had_queue", [False, True])
async def test_handler_shutdown_fences_lazy_queue_during_lease_teardown(authority, had_queue):
    wire, live, route, holder, message = await pending()
    entered, release = asyncio.Event(), asyncio.Event()
    holder._listener_started = True
    holder._exact_delivery_stopped = False
    holder._stopping = False
    if had_queue:
        holder._exact_live_delivery = ExactLiveDeliveryQueue(holder)

    async def stop_leases():
        # stop_all removes registrations one at a time; the last registration
        # remains authoritative while this await is suspended.
        entered.set()
        await release.wait()
        await DataBusLiveSessionRegistry(wire).unregister(
            socket_id=live.socket_id, registration_id=live.registration_id)
        holder._sid_to_session_id.clear()
        holder._sid_to_tenant_project.clear()

    holder._live_leases.stop_all = stop_leases
    task = asyncio.create_task(SocketIOChatHandler.stop(holder))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        await SocketIOChatHandler.start(holder)
        assert not holder._listener_started, "start must not reopen an active shutdown"
        await SocketIOChatHandler._on_pubsub_message(holder, message)
        assert getattr(holder, "_exact_live_delivery", None) is None
        assert not holder.sent
        release.set()
        await asyncio.wait_for(task, 1)
        await SocketIOChatHandler._on_pubsub_message(holder, message)
        assert getattr(holder, "_exact_live_delivery", None) is None
        assert holder._exact_delivery_stopped and not holder.sent
        await SocketIOChatHandler.start(holder)
        assert holder._listener_started and not holder._exact_delivery_stopped
    finally:
        release.set()
        await task
        queue = getattr(holder, "_exact_live_delivery", None)
        if queue is not None:
            await queue.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_point", ["queue", "leases"])
@pytest.mark.parametrize("cancelled", [False, True])
async def test_handler_can_restart_after_shutdown_cleanup_raises(authority, failure_point, cancelled):
    wire, live, route, holder, message = await pending()
    failure = asyncio.CancelledError() if cancelled else RuntimeError("cleanup failed")
    queue = ExactLiveDeliveryQueue(holder)
    close = queue.close

    async def close_queue():
        await close()
        if failure_point == "queue":
            raise failure

    async def stop_leases():
        if failure_point == "leases":
            raise failure

    queue.close = close_queue
    holder._exact_live_delivery = queue
    holder._listener_started = True
    holder._stopping = False
    holder._exact_delivery_stopped = False
    holder._live_leases.stop_all = stop_leases
    with pytest.raises(type(failure)) as caught:
        await SocketIOChatHandler.stop(holder)
    assert caught.value is failure
    assert not holder._stopping
    assert holder._exact_delivery_stopped and not holder._listener_started
    await SocketIOChatHandler.start(holder)
    assert holder._listener_started and not holder._exact_delivery_stopped
    await SocketIOChatHandler._on_pubsub_message(holder, message)
    restarted_queue = holder._exact_live_delivery
    try:
        await asyncio.wait_for(restarted_queue.join(), 1)
        assert [row[1]["data"]["answer"] for row in holder.sent] == [MARKER]
    finally:
        # Close through the class so the control's retained, fault-injected
        # instance cannot replace the delivery assertion with a cleanup error.
        await ExactLiveDeliveryQueue.close(restarted_queue)


@pytest.mark.asyncio
async def test_gate_is_off_by_default_for_publisher_and_receiver(authority):
    wire, live, route, holder, message = await pending()
    wire.messages.clear()
    authority.settings.PLATFORM.SERVICE = ServiceConfig()
    assert authority.settings.PLATFORM.SERVICE.DATA_BUS_EXACT_DELIVERY_ENABLED is False
    with pytest.raises(DataBusExactRouteError, match="^exact_delivery_disabled$"):
        await publisher(wire).publish_exact(route=route, event_type="example.answer", data={"answer": MARKER})
    queue = ExactLiveDeliveryQueue(holder)
    assert not queue.submit(message)
    assert not wire.messages and not holder.sent and queue.pending_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["publisher", "receiver"])
async def test_disabling_at_authority_await_fences_delivery(authority, side):
    wire, live, route, holder, message = await pending()
    wire.messages.clear()

    async def disable():
        authority.settings.PLATFORM.SERVICE.DATA_BUS_EXACT_DELIVERY_ENABLED = False

    authority.before_read = disable
    if side == "publisher":
        with pytest.raises(DataBusExactRouteError, match="^exact_delivery_disabled$"):
            await publisher(wire).publish_exact(route=route, event_type="example.answer", data={"answer": MARKER})
    else:
        queue = ExactLiveDeliveryQueue(holder)
        assert queue.submit(message)
        await queue.join()
    assert not wire.messages and not holder.sent


@pytest.mark.asyncio
async def test_zero_redis_subscribers_is_not_reported_as_queued(authority):
    wire, live, route, holder, message = await pending()

    async def no_subscribers(*_args):
        return 0

    wire.publish = no_subscribers
    with pytest.raises(DataBusExactRouteError, match="^exact_delivery_no_subscribers$"):
        await publisher(wire).publish_exact(route=route, event_type="example.answer", data={"answer": MARKER})
