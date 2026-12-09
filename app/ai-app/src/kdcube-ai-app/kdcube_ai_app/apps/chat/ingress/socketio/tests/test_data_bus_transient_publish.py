"""P7/P8 (ingress half): a transient subject is published, never stored.

With the gate ``platform.services.ingress.service.data_bus_transient.enabled``
on and the app listing a subject in ``data_bus.transient_subjects``, ingress
runs the same admission as durable publish, then PUBLISHes the envelope on
``kdcube:data-bus:{tenant}:{project}:{bundle}:live`` instead of XADD. The ack
carries the subscriber count; no subscriber is refused with
``transient_no_subscriber``. With the gate off a transient subject is refused
with ``transient_disabled``. A subject not listed keeps today's durable path.
"""

from __future__ import annotations

import json

import pytest

from kdcube_ai_app.apps.chat.ingress.socketio.data_bus import publish as pub
from kdcube_ai_app.apps.chat.ingress.socketio.data_bus.publish import DataBusSocketIOIngress
from kdcube_ai_app.apps.chat.ingress.socketio.tests.test_data_bus_publish import (
    FakeRedis,
    _app,
    _socket_session,
)
from kdcube_ai_app.apps.chat.sdk.runtime.tests.data_bus.two_lanes_support import (  # noqa: F401
    app_props,
    descriptor,
    live_channel,
    services,
)

BUNDLE = "task-tracker@1-0"
STREAM = f"kdcube:data-bus:tenant-a:project-a:{BUNDLE}:messages"
CHANNEL = live_channel("tenant-a", "project-a", BUNDLE)
MARKER = "private-transient-marker"


class PublishingRedis(FakeRedis):
    def __init__(self, subscribers: int = 1):
        super().__init__()
        self.subscribers = subscribers
        self.published: list[tuple[str, str]] = []
        self.dedupe: dict[str, object] = {}

    async def publish(self, channel, value):
        self.published.append((channel, value))
        return self.subscribers

    async def set(self, key, value, **kwargs):
        self.values[key] = value
        return True


def _registered(monkeypatch, props):
    async def load_registry(_redis, tenant, project):
        from types import SimpleNamespace

        return SimpleNamespace(bundles={BUNDLE: SimpleNamespace(path="/bundles/t", module="entrypoint",
                                                                singleton=True)})

    monkeypatch.setattr(pub, "load_registry", load_registry)
    app_props(monkeypatch, {BUNDLE: props})


def _package(*subjects):
    return {"bundle_id": BUNDLE, "messages": [
        {"message_id": f"m{n}", "subject": subject, "payload": {"secret": MARKER}}
        for n, subject in enumerate(subjects)]}


TRANSIENT_PROPS = {"data_bus": {"transient_subjects": ["task_tracker.cursor"]}}
GATE_ON = services(ingress={"data_bus_transient": {"enabled": True}})


@pytest.mark.asyncio
async def test_p7_a_transient_subject_is_published_on_the_live_channel_and_not_stored(monkeypatch, descriptor):
    """P7: a cursor move reaches subscribed proc replicas and leaves no stream entry."""
    descriptor(GATE_ON, component="ingress")
    _registered(monkeypatch, TRANSIENT_PROPS)
    redis = PublishingRedis(subscribers=3)
    ack = await DataBusSocketIOIngress(app=_app(redis)).handle_publish(
        sid="socket-1", socket_session=_socket_session(), data=_package("task_tracker.cursor"))
    assert ack["status"] == "accepted", ack
    assert ack["accepted"][0]["message_id"] == "m0"
    assert ack["accepted"][0]["subscribers"] == 3
    assert not redis.streams.get(STREAM), "a transient subject is never XADDed"
    assert [channel for channel, _ in redis.published] == [CHANNEL]
    assert "task_tracker.cursor" in redis.published[0][1]
    assert not any(MARKER in str(value) for value in redis.values.values()), "no key holds the payload"


@pytest.mark.asyncio
async def test_p7_no_subscriber_is_refused_never_dropped_silently(monkeypatch, descriptor):
    """P7: with no proc subscribed the sender is told, so it can fall back."""
    descriptor(GATE_ON, component="ingress")
    _registered(monkeypatch, TRANSIENT_PROPS)
    redis = PublishingRedis(subscribers=0)
    ack = await DataBusSocketIOIngress(app=_app(redis)).handle_publish(
        sid="socket-1", socket_session=_socket_session(), data=_package("task_tracker.cursor"))
    assert ack["status"] == "rejected"
    assert ack["rejected"][0]["error_type"] == "transient_no_subscriber"
    assert not redis.streams.get(STREAM)


@pytest.mark.asyncio
async def test_p7_a_durable_subject_in_the_same_package_keeps_the_stream(monkeypatch, descriptor):
    """P7: durable work is untouched: a listed subject goes live, an unlisted one is XADDed as today."""
    descriptor(GATE_ON, component="ingress")
    _registered(monkeypatch, TRANSIENT_PROPS)
    redis = PublishingRedis(subscribers=1)
    ack = await DataBusSocketIOIngress(app=_app(redis)).handle_publish(
        sid="socket-1", socket_session=_socket_session(),
        data=_package("task_tracker.cursor", "task_tracker.canvas.patch"))
    assert ack["status"] == "accepted", ack
    assert len(redis.streams[STREAM]) == 1
    assert json.loads(redis.streams[STREAM][0][1]["json"])["subject"] == "task_tracker.canvas.patch"
    assert len(redis.published) == 1


@pytest.mark.asyncio
async def test_p8_a_transient_subject_is_refused_while_the_gate_is_off(monkeypatch, descriptor):
    """P8: with stock descriptors a transient publish is refused with transient_disabled, and nothing is stored."""
    descriptor({}, component="ingress")
    _registered(monkeypatch, TRANSIENT_PROPS)
    redis = PublishingRedis(subscribers=1)
    ack = await DataBusSocketIOIngress(app=_app(redis)).handle_publish(
        sid="socket-1", socket_session=_socket_session(), data=_package("task_tracker.cursor"))
    assert ack["status"] == "rejected"
    assert ack["rejected"][0]["error_type"] == "transient_disabled"
    assert not redis.published and not redis.streams.get(STREAM)


@pytest.mark.asyncio
async def test_p8_durable_publish_is_unchanged_with_stock_descriptors(monkeypatch, descriptor):
    """P8: an app with no transient subjects publishes exactly as before."""
    descriptor({}, component="ingress")
    _registered(monkeypatch, {})
    redis = PublishingRedis(subscribers=1)
    ack = await DataBusSocketIOIngress(app=_app(redis)).handle_publish(
        sid="socket-1", socket_session=_socket_session(), data=_package("task_tracker.canvas.patch"))
    assert ack["status"] == "accepted"
    assert ack["accepted"] == [{"message_id": "m0", "stream_id": "1-1"}]
    assert not redis.published
