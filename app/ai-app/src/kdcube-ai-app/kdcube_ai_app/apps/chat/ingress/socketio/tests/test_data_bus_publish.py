from __future__ import annotations

import asyncio
import errno
import json
import logging
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.federated_tokens.data_bus import issue_federated_data_bus_token
from kdcube_ai_app.auth.sessions import UserSession, UserType
from kdcube_ai_app.apps.chat.ingress.ingress_core import GatewayCheckResult, IngressResult
from kdcube_ai_app.apps.chat.ingress.socketio import chat as socket_chat
from kdcube_ai_app.apps.chat.ingress.socketio.data_bus import publish as pub
from kdcube_ai_app.apps.chat.ingress.socketio.data_bus.publish import DataBusSocketIOIngress
from kdcube_ai_app.apps.chat.sdk.application_operations import (
    APPLICATION_OPERATION_POLICY_PROPERTY,
    application_operation_policy,
    data_bus_application_operation_ref,
)
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.policy import DataBusPublishLimit, DataBusSettings
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.types import DataBusHandlerSpec
from kdcube_ai_app.apps.chat.sdk.runtime.tests.data_bus.live_lease_fake import (
    LEASE_SCRIPTS, eval_transport_lease,
)
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.actor_compaction import BINDING_INPUTS, REBUILT_FROM_CARD


async def _worker_view(monkeypatch, card, stored_actor):
    """What a handler sees: the worker's live Card re-check applied to the stored (compact) actor."""
    from kdcube_ai_app.apps.chat.sdk.runtime.data_bus import worker as worker_module

    authority = stored_actor["identity_authority"]
    assert not REBUILT_FROM_CARD & set(authority), "the stored actor still carries Card-rebuilt copies"
    assert set(authority["delegated_card_binding"]) <= set(BINDING_INPUTS)
    monkeypatch.setattr(worker_module, "resolve_live_grant_card", _async_return(card))
    monkeypatch.setattr(worker_module, "delegated_card_store", lambda **scope: object())
    return await worker_module._resolve_live_delegated_actor(object(), tenant="tenant-a", project="project-a",
                                                             actor=stored_actor)


class FakeRedis:
    def __init__(self):
        self.streams = {}
        self.values = {}
        self.sorted = {}
        self._next_id = 1

    async def xadd(self, key, fields, maxlen=None, approximate=True):
        stream_id = f"1-{self._next_id}"
        self._next_id += 1
        self.streams.setdefault(key, []).append((stream_id, dict(fields)))
        return stream_id

    async def xgroup_create(self, key, group, id="0-0", mkstream=True):
        # Publish creates the handler group before the first entry.
        self.streams.setdefault(key, [])
        self.groups = getattr(self, "groups", set()) | {(key, group)}

    async def setex(self, key, ttl, value):
        del ttl
        self.values[key] = value

    async def get(self, key):
        return self.values.get(key)

    def pipeline(self):
        return FakePipeline(self)

    async def eval(self, _script, key_count, *args):
        if _script in LEASE_SCRIPTS:
            return await eval_transport_lease(self, _script, key_count, *args)
        # The Data Bus admission script, emulated: count each key with
        # its increment; write only when every limit admits the package.
        keys = list(args[:key_count])
        rest = list(args[key_count:])
        increments = [int(value) for value in rest[1:1 + key_count]]
        limits = [int(value) for value in rest[1 + key_count:1 + 2 * key_count]]
        observed = [int(self.values.get(key) or 0) + inc for key, inc in zip(keys, increments)]
        admitted = all(lim == -1 or value <= lim for value, lim in zip(observed, limits))
        if admitted:
            for key, value in zip(keys, observed):
                self.values[key] = value
        return [1 if admitted else 0, *observed]

    async def incr(self, key):
        self.values[key] = int(self.values.get(key) or 0) + 1
        return self.values[key]

    async def incrby(self, key, amount):
        self.values[key] = int(self.values.get(key) or 0) + int(amount)
        return self.values[key]

    async def expire(self, key, ttl):
        del key, ttl
        return True

    async def delete(self, key):
        self.values.pop(key, None)
        return 1

    async def zadd(self, key, values):
        self.sorted.setdefault(key, {}).update(values)
        return len(values)

    async def zrem(self, key, member):
        self.sorted.get(key, {}).pop(member, None)
        return 1

    async def zremrangebyscore(self, key, low, high):
        del low
        cutoff = float(high)
        for member, score in list(self.sorted.get(key, {}).items()):
            if float(score) <= cutoff:
                self.sorted[key].pop(member, None)
        return 1

    async def zrangebyscore(self, key, low, high):
        minimum = float(low)
        maximum = float("inf") if high == "+inf" else float(high)
        return [
            member
            for member, score in self.sorted.get(key, {}).items()
            if minimum <= float(score) <= maximum
        ]


class FakePipeline:
    def __init__(self, redis):
        self.redis = redis
        self.ops = []

    def incr(self, key):
        self.ops.append(("incr", key, None))
        return self

    def incrby(self, key, amount):
        self.ops.append(("incrby", key, amount))
        return self

    def expire(self, key, ttl):
        self.ops.append(("expire", key, ttl))
        return self

    async def execute(self):
        results = []
        for op, key, value in self.ops:
            if op == "incr":
                results.append(await self.redis.incr(key))
            elif op == "incrby":
                results.append(await self.redis.incrby(key, value))
            elif op == "expire":
                results.append(await self.redis.expire(key, value))
        self.ops.clear()
        return results


class FakeSessionManager:
    def __init__(self):
        self.sessions = {}

    async def get_or_create_session(self, context, user_type, user_data):
        session = UserSession(
            session_id=f"session-{user_data['user_id']}",
            user_type=user_type,
            fingerprint=context.get_fingerprint(),
            user_id=user_data["user_id"],
            username=user_data.get("username"),
            email=user_data.get("email"),
            roles=list(user_data.get("roles") or []),
            permissions=list(user_data.get("permissions") or []),
            timezone="UTC",
            request_context=context,
            identity_authority=user_data.get("identity_authority"),
            rate_limit_subject=user_data.get("rate_limit_subject"),
        )
        self.sessions[session.session_id] = session
        return session

    async def get_session_by_id(self, session_id):
        return self.sessions.get(session_id)


class FakeSocketServer:
    def __init__(self):
        self.saved_sessions = {}
        self.rooms = []
        self.emitted = []

    async def save_session(self, sid, data):
        self.saved_sessions[sid] = data

    async def enter_room(self, sid, room):
        self.rooms.append((sid, room))

    async def emit(self, event, data, to=None, room=None):
        self.emitted.append((event, data, to, room))


class FakeComm:
    def __init__(self):
        self.acquired = []
        self.released = []

    async def acquire_session_channel(self, session_id, callback, tenant, project):
        del callback
        self.acquired.append((session_id, tenant, project))

    async def release_session_channel(self, session_id, tenant, project):
        self.released.append((session_id, tenant, project))


def _socket_session():
    return {
        "tenant": "tenant-a",
        "project": "project-a",
        "user_session": {
            "session_id": "session-1",
            "user_type": "registered",
            "fingerprint": "fp",
            "user_id": "user-1",
            "username": "user",
            "roles": [],
            "permissions": [],
            "timezone": "UTC",
        },
    }


def _gateway_config(data_bus=None):
    return SimpleNamespace(
        tenant_id="tenant-a",
        project_id="project-a",
        data_bus=data_bus or DataBusSettings(),
    )


def _app(redis, gateway_adapter=None, data_bus=None):
    return SimpleNamespace(
        state=SimpleNamespace(
            redis_async=redis,
            gateway_adapter=gateway_adapter or SimpleNamespace(
                gateway=SimpleNamespace(gateway_config=_gateway_config(data_bus=data_bus))
            ),
        )
    )


def _prompt_event(text: str = "hello") -> dict:
    return {
        "type": "event.user.prompt",
        "event_source_id": "event.user.prompt",
        "reactive": True,
        "payload": {
            "mime": "text/plain",
            "event": {"text": text},
        },
    }


def test_socketio_handler_startup_has_no_local_upload_directory_dependency(monkeypatch):
    def fail_if_directory_is_created(*args, **kwargs):
        del args, kwargs
        raise OSError(errno.ENOSPC, "No space left on device")

    fake_sio = object()
    monkeypatch.setenv("CHAT_UPLOAD_DIR", "/tmp/chat_uploads")
    monkeypatch.setattr(Path, "mkdir", fail_if_directory_is_created)
    monkeypatch.setattr(
        socket_chat,
        "get_settings",
        lambda: SimpleNamespace(
            PLATFORM=SimpleNamespace(
                SERVICE=SimpleNamespace(CB_RELAY_IDENTITY="chat-ingress"),
            )
        ),
    )
    monkeypatch.setattr(
        socket_chat,
        "ChatRelayCommunicator",
        lambda **kwargs: SimpleNamespace(config=kwargs),
    )
    monkeypatch.setattr(
        socket_chat.SocketIOChatHandler,
        "_create_socketio_server",
        lambda self: fake_sio,
    )
    monkeypatch.setattr(
        socket_chat.SocketIOChatHandler,
        "_setup_event_handlers",
        lambda self: None,
    )

    handler = socket_chat.SocketIOChatHandler(
        app=SimpleNamespace(),
        gateway_adapter=SimpleNamespace(),
        chat_queue_manager=SimpleNamespace(),
        allowed_origins=["https://app.example"],
        instance_id="ingress-1",
        redis_url="redis://localhost:6379/0",
    )

    assert handler.sio is fake_sio
    assert not hasattr(handler, "upload_dir")


def _manifest():
    return SimpleNamespace(
        allowed_roles=(),
        allowed_roles_config=None,
        data_bus_handlers=(
            DataBusHandlerSpec(
                method_name="handle_patch",
                subject="task_tracker.canvas.patch",
                partition_by="object_ref",
                ordering="serial_per_partition",
                idempotency="required",
                user_types=("registered",),
            ),
        ),
    )


def _patch_registered_bundle(monkeypatch):
    async def fake_load_registry(_redis, tenant, project):
        return SimpleNamespace(
            bundles={
                "task-tracker@1-0": SimpleNamespace(
                    path="/bundles/task-tracker@1-0",
                    module="entrypoint",
                    singleton=True,
                )
            }
        )

    async def fake_get_bundle_props(_redis, tenant, project, bundle_id):
        return {}

    monkeypatch.setattr(pub, "load_registry", fake_load_registry)
    monkeypatch.setattr(pub, "get_bundle_props", fake_get_bundle_props)
    monkeypatch.setattr(pub, "get_settings", lambda: SimpleNamespace(TENANT="tenant-a", PROJECT="project-a"))


def _async_return(value):
    async def _inner(*args, **kwargs):
        del args, kwargs
        return value

    return _inner


@pytest.mark.asyncio
async def test_repeated_publish_and_readonly_registry_do_not_recompile_image_examples(monkeypatch, tmp_path):
    """A failed processor-only import is discovered once, not on every publish."""
    import importlib.machinery
    import sys
    from kdcube_ai_app.infra.plugin import bundle_store

    if hasattr(bundle_store, "declared_example_bundle_id"):
        from kdcube_ai_app.infra.plugin.example_bundle_discovery import clear_example_discovery_cache
        clear_example_discovery_cache()
    root = tmp_path / "examples"
    example = root / "toy-example@1-0"
    example.mkdir(parents=True)
    entrypoint = example / "entrypoint.py"
    entrypoint.write_text("BUNDLE_ID = 'toy-example@1-0'\nraise RuntimeError('synthetic processor-only import')\n")
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    monkeypatch.setattr(bundle_store, "_examples_enabled", lambda: True)
    monkeypatch.setattr(bundle_store, "_examples_root", lambda: root)
    monkeypatch.setattr(bundle_store, "_ensure_example_bundle_shared", lambda path: path)
    monkeypatch.setattr(bundle_store, "_bundle_allowed", lambda bid: True)
    monkeypatch.setattr(bundle_store, "_claim_redis_writeback", lambda key, state: False)
    state = {"registered": True, "disabled": False}

    def registry(include_props=True):  # load_registry asks for props only on a write-back
        entries = {"task-tracker@1-0": bundle_store.BundleEntry(
            id="task-tracker@1-0", path=str(tmp_path / "task"), module="entrypoint",
        )} if state["registered"] else {}
        return bundle_store.BundlesRegistry(bundles=entries), {}

    store = SimpleNamespace(load_registry_readonly=registry, descriptor_state_key=lambda: (0, 0))
    monkeypatch.setattr(bundle_store, "_get_authoritative_bundle_store", lambda tenant, project: store)
    monkeypatch.setattr(bundle_store, "_is_live_file_authority", lambda value: value is store)
    monkeypatch.setattr(pub, "get_settings", lambda: SimpleNamespace(TENANT="tenant-a", PROJECT="project-a"))

    async def current_props(*args, **kwargs):
        return {"enabled": {"bundle": not state["disabled"]}}

    monkeypatch.setattr(pub, "get_bundle_props", current_props)
    compiles = []
    compile_source = importlib.machinery.SourceFileLoader.source_to_code

    def counted_compile(loader, data, path, *args, **kwargs):
        if str(path) == str(entrypoint):
            compiles.append(path)
        return compile_source(loader, data, path, *args, **kwargs)

    monkeypatch.setattr(importlib.machinery.SourceFileLoader, "source_to_code", counted_compile)
    redis = FakeRedis()
    # Startup/warm-up preserves ID discovery; request-time work is metadata only.
    await bundle_store.load_registry(redis, "tenant-a", "project-a")
    assert len(compiles) == 1
    compiles.clear()
    ingress = DataBusSocketIOIngress(app=_app(redis))
    package = {"bundle_id": "task-tracker@1-0", "messages": [{"subject": "task_tracker.canvas.patch", "payload": {}}]}
    for index in range(16):
        ack = await ingress.handle_publish(sid="socket-1", socket_session=_socket_session(), data=package)
        assert ack["status"] == "accepted", ack
        await bundle_store.load_registry_from_authority_readonly("tenant-a", "project-a")
    assert compiles == [], "request-time registry lookup recompiled an immutable example"
    state["disabled"] = True
    assert (await ingress.handle_publish(sid="socket-1", socket_session=_socket_session(), data=package))["status"] == "rejected"
    state["disabled"] = False
    state["registered"] = False
    assert (await ingress.handle_publish(sid="socket-1", socket_session=_socket_session(), data=package))["status"] == "rejected"
    monkeypatch.setattr(bundle_store, "_bundle_allowed", lambda bid: False)
    state["registered"] = True
    assert (await ingress.handle_publish(sid="socket-1", socket_session=_socket_session(), data=package))["status"] == "rejected"
    assert compiles == []
    if hasattr(bundle_store, "declared_example_bundle_id"):
        clear_example_discovery_cache()


def _async_noop():
    async def _inner(*args, **kwargs):
        del args, kwargs
        return None

    return _inner


@pytest.mark.asyncio
async def test_registered_bundle_check_does_not_load_application_source(monkeypatch):
    redis = FakeRedis()
    _patch_registered_bundle(monkeypatch)

    await DataBusSocketIOIngress(app=_app(redis))._ensure_registered_bundle(
        tenant="tenant-a",
        project="project-a",
        bundle_id="task-tracker@1-0",
    )

    assert not hasattr(pub, "load_bundle_manifest")


@pytest.mark.asyncio
async def test_data_bus_publish_accepts_messages_into_bundle_stream(monkeypatch):
    redis = FakeRedis()
    app = _app(redis)
    _patch_registered_bundle(monkeypatch)

    ingress = DataBusSocketIOIngress(app=app)
    ack = await ingress.handle_publish(
        sid="socket-1",
        socket_session=_socket_session(),
        data={
            "schema": "kdcube.data_bus.ingress.v1",
            "bundle_id": "task-tracker@1-0",
            "messages": [
                {
                    "message_id": "m1",
                    "subject": "task_tracker.canvas.patch",
                    "object_ref": "canvas:main",
                    "idempotency_key": "op-1",
                    "payload": {"base_revision": 1, "operations": []},
                }
            ],
        },
    )

    assert ack["status"] == "accepted"
    assert ack["accepted"] == [{"message_id": "m1", "stream_id": "1-1"}]
    assert ack["rejected"] == []
    stream_key = "kdcube:data-bus:tenant-a:project-a:task-tracker@1-0:messages"
    assert stream_key in redis.streams
    record = json.loads(redis.streams[stream_key][0][1]["json"])
    assert record["schema"] == "kdcube.data_bus.message.v1"
    assert record["subject"] == "task_tracker.canvas.patch"
    assert record["reply"] == {
        "transport": "socketio",
        "session_id": "session-1",
        "socket_id": "socket-1",
    }
    assert "external_events" not in record


@pytest.mark.asyncio
async def test_data_bus_publish_rejects_an_expired_federated_session() -> None:
    redis = FakeRedis()
    ingress = DataBusSocketIOIngress(app=_app(redis))
    socket_session = {
        **_socket_session(),
        "federated_claims": {
            "bundle_id": "task-tracker@1-0",
            "exp": 1,
        },
    }

    ack = await ingress.handle_publish(
        sid="socket-1",
        socket_session=socket_session,
        data={
            "schema": "kdcube.data_bus.ingress.v1",
            "bundle_id": "task-tracker@1-0",
            "messages": [
                {
                    "message_id": "m1",
                    "subject": "task_tracker.canvas.patch",
                    "object_ref": "canvas:main",
                    "idempotency_key": "op-1",
                    "payload": {},
                }
            ],
        },
    )

    assert ack["status"] == "rejected"
    assert ack["accepted"] == []
    assert ack["rejected"] == [
        {
            "index": None,
            "error": "federated Data Bus session is expired",
            "error_type": "federated_token_expired",
            "status": 401,
        }
    ]
    assert redis.streams == {}


@pytest.mark.asyncio
async def test_data_bus_publish_package_message_limit_rejection_does_not_write_stream(monkeypatch):
    redis = FakeRedis()
    app = _app(
        redis,
        data_bus=DataBusSettings(publish_limits={
            "registered": DataBusPublishLimit(max_messages_per_package=0),
        }),
    )
    _patch_registered_bundle(monkeypatch)

    ingress = DataBusSocketIOIngress(app=app)
    ack = await ingress.handle_publish(
        sid="socket-1",
        socket_session=_socket_session(),
        data={
            "schema": "kdcube.data_bus.ingress.v1",
            "bundle_id": "task-tracker@1-0",
            "messages": [
                {
                    "message_id": "m1",
                    "subject": "task_tracker.canvas.patch",
                    "object_ref": "canvas:main",
                    "idempotency_key": "op-1",
                    "payload": {"base_revision": 1, "operations": []},
                }
            ],
        },
    )

    assert ack["status"] == "rejected"
    assert ack["accepted"] == []
    assert ack["rejected"][0]["error_type"] == "data_bus_limit"
    assert ack["rejected"][0]["limit"] == "max_messages_per_package"
    assert ack["rejected"][0]["limit_value"] == 0
    assert ack["rejected"][0]["observed"] == 1
    assert redis.streams == {}


@pytest.mark.asyncio
async def test_data_bus_publish_limits_can_be_disabled_for_prototyping(monkeypatch):
    redis = FakeRedis()
    app = _app(
        redis,
        data_bus=DataBusSettings(
            publish_limits={
                "registered": DataBusPublishLimit(enabled=False, max_messages_per_package=0),
            },
        ),
    )
    _patch_registered_bundle(monkeypatch)

    ingress = DataBusSocketIOIngress(app=app)
    ack = await ingress.handle_publish(
        sid="socket-1",
        socket_session=_socket_session(),
        data={
            "schema": "kdcube.data_bus.ingress.v1",
            "bundle_id": "task-tracker@1-0",
            "messages": [
                {
                    "message_id": "m1",
                    "subject": "task_tracker.canvas.patch",
                    "object_ref": "canvas:main",
                    "idempotency_key": "op-1",
                    "payload": {"base_revision": 1, "operations": []},
                }
            ],
        },
    )

    assert ack["status"] == "accepted"
    stream_key = "kdcube:data-bus:tenant-a:project-a:task-tracker@1-0:messages"
    assert len(redis.streams[stream_key]) == 1
    assert not any(":data-bus-publish:" in key for key in redis.values)


@pytest.mark.asyncio
async def test_data_bus_publish_package_rate_limit_rejection_does_not_write_second_package(monkeypatch):
    redis = FakeRedis()
    app = _app(
        redis,
        data_bus=DataBusSettings(publish_limits={
            "registered": DataBusPublishLimit(
                packages_per_minute=1,
                messages_per_minute=-1,
                bytes_per_minute=-1,
            ),
        }),
    )
    _patch_registered_bundle(monkeypatch)

    ingress = DataBusSocketIOIngress(app=app)
    payload = {
        "schema": "kdcube.data_bus.ingress.v1",
        "bundle_id": "task-tracker@1-0",
        "messages": [
            {
                "message_id": "m1",
                "subject": "task_tracker.canvas.patch",
                "object_ref": "canvas:main",
                "idempotency_key": "op-1",
                "payload": {"base_revision": 1, "operations": []},
            }
        ],
    }

    first_ack = await ingress.handle_publish(sid="socket-1", socket_session=_socket_session(), data=payload)
    second_payload = json.loads(json.dumps(payload))
    second_payload["messages"][0]["message_id"] = "m2"
    second_ack = await ingress.handle_publish(sid="socket-1", socket_session=_socket_session(), data=second_payload)

    assert first_ack["status"] == "accepted"
    assert second_ack["status"] == "rejected"
    assert second_ack["rejected"][0]["limit"] == "packages_per_minute"
    assert second_ack["rejected"][0]["observed"] == 2
    stream_key = "kdcube:data-bus:tenant-a:project-a:task-tracker@1-0:messages"
    assert len(redis.streams[stream_key]) == 1


@pytest.mark.asyncio
async def test_data_bus_publish_defaults_to_timestamp_message_id(monkeypatch):
    redis = FakeRedis()
    app = _app(redis)
    _patch_registered_bundle(monkeypatch)

    ingress = DataBusSocketIOIngress(app=app)
    ack = await ingress.handle_publish(
        sid="socket-1",
        socket_session=_socket_session(),
        data={
            "schema": "kdcube.data_bus.ingress.v1",
            "bundle_id": "task-tracker@1-0",
            "messages": [
                {
                    "subject": "task_tracker.canvas.patch",
                    "object_ref": "canvas:main",
                    "payload": {"base_revision": 1, "operations": []},
                }
            ],
        },
    )

    assert ack["status"] == "accepted"
    message_id = ack["accepted"][0]["message_id"]
    assert message_id.startswith("dbmsg_20")
    stream_key = "kdcube:data-bus:tenant-a:project-a:task-tracker@1-0:messages"
    record = json.loads(redis.streams[stream_key][0][1]["json"])
    assert record["message_id"] == message_id


@pytest.mark.asyncio
async def test_data_bus_publish_can_target_sse_reply_stream(monkeypatch):
    redis = FakeRedis()
    app = _app(redis)
    _patch_registered_bundle(monkeypatch)

    ingress = DataBusSocketIOIngress(app=app)
    ack = await ingress.handle_publish(
        sid="stream-1",
        socket_session=_socket_session(),
        reply_transport="sse",
        data={
            "schema": "kdcube.data_bus.ingress.v1",
            "bundle_id": "task-tracker@1-0",
            "messages": [
                {
                    "message_id": "m1",
                    "subject": "task_tracker.canvas.patch",
                    "object_ref": "canvas:main",
                    "payload": {"base_revision": 1, "operations": []},
                }
            ],
        },
    )

    assert ack["status"] == "accepted"
    stream_key = "kdcube:data-bus:tenant-a:project-a:task-tracker@1-0:messages"
    record = json.loads(redis.streams[stream_key][0][1]["json"])
    assert record["reply"] == {
        "transport": "sse",
        "session_id": "session-1",
        "socket_id": "stream-1",
        "stream_id": "stream-1",
    }


@pytest.mark.asyncio
async def test_data_bus_publish_queues_platform_registered_session_for_proc_visibility(monkeypatch):
    redis = FakeRedis()
    app = _app(redis)
    _patch_registered_bundle(monkeypatch)

    ingress = DataBusSocketIOIngress(app=app)
    ack = await ingress.handle_publish(
        sid="socket-1",
        socket_session=_socket_session(),
        data={
            "schema": "kdcube.data_bus.ingress.v1",
            "bundle_id": "task-tracker@1-0",
            "messages": [
                {
                    "message_id": "m1",
                    "subject": "workspace.echo",
                    "object_ref": "probe:memory",
                    "idempotency_key": "echo-1",
                    "payload": {"source": "platform-widget"},
                }
            ],
        },
    )

    assert ack["status"] == "accepted"
    assert ack["rejected"] == []


@pytest.mark.asyncio
async def test_data_bus_publish_queues_unknown_subject_for_proc_side_rejection(monkeypatch):
    redis = FakeRedis()
    app = _app(redis)
    _patch_registered_bundle(monkeypatch)

    ingress = DataBusSocketIOIngress(app=app)
    ack = await ingress.handle_publish(
        sid="socket-1",
        socket_session=_socket_session(),
        data={
            "bundle_id": "task-tracker@1-0",
            "messages": [
                {
                    "message_id": "m1",
                    "subject": "unknown.subject",
                    "payload": {},
                }
            ],
        },
    )

    assert ack["status"] == "accepted"
    assert ack["accepted"] == [{"message_id": "m1", "stream_id": "1-1"}]
    assert ack["rejected"] == []
    stream_key = "kdcube:data-bus:tenant-a:project-a:task-tracker@1-0:messages"
    record = json.loads(redis.streams[stream_key][0][1]["json"])
    assert record["subject"] == "unknown.subject"


@pytest.mark.asyncio
async def test_data_bus_publish_rejects_bundle_outside_federated_token_scope(monkeypatch):
    redis = FakeRedis()
    app = _app(redis)
    _patch_registered_bundle(monkeypatch)

    socket_session = _socket_session()
    socket_session["federated_claims"] = {
        "bundle_id": "task-tracker@1-0",
    }

    ingress = DataBusSocketIOIngress(app=app)
    ack = await ingress.handle_publish(
        sid="socket-1",
        socket_session=socket_session,
        data={
            "bundle_id": "other-bundle@1-0",
            "messages": [
                {
                    "message_id": "m1",
                    "subject": "known.subject",
                    "payload": {},
                }
            ],
        },
    )

    assert ack["status"] == "rejected"
    assert ack["accepted"] == []
    assert ack["rejected"][0]["error"] == "bundle_id is not allowed by federated token"
    assert redis.streams == {}


@pytest.mark.asyncio
async def test_socketio_chat_message_and_data_bus_publish_coexist_without_cross_routing(monkeypatch):
    redis = FakeRedis()
    app = _app(redis)
    _patch_registered_bundle(monkeypatch)

    captured_chat: dict[str, dict] = {}

    async def fake_process_chat_message(**kwargs):
        message_data = dict(kwargs["message_data"])
        captured_chat["message_data"] = message_data
        assert message_data.get("external_events")
        assert "messages" not in message_data
        assert "subject" not in message_data
        return IngressResult(
            ok=True,
            task_id="chat-task-1",
            conversation_id=message_data["conversation_id"],
            turn_id=message_data["turn_id"],
            session_id="session-1",
            user_type="registered",
        )

    handler = socket_chat.SocketIOChatHandler.__new__(socket_chat.SocketIOChatHandler)
    handler.app = app
    handler.gateway_adapter = SimpleNamespace()
    handler.chat_queue_manager = SimpleNamespace()
    handler.instance_id = "ingress-1"
    handler._comm = SimpleNamespace(emit_error=_async_noop())
    handler.sio = SimpleNamespace(get_session=_async_return(_socket_session()))

    monkeypatch.setattr(socket_chat, "build_ws_chat_request_context", lambda: SimpleNamespace(user_utc_offset_min=None))
    monkeypatch.setattr(socket_chat, "run_gateway_checks", _async_return(GatewayCheckResult(kind="ok")))
    monkeypatch.setattr(socket_chat, "process_chat_message", fake_process_chat_message)

    chat_ack = await handler._handle_chat_message(
        "socket-1",
        {"external_events": [_prompt_event()]},
    )

    assert chat_ack["ok"] is True
    assert captured_chat["message_data"]["external_events"][0]["type"] == "event.user.prompt"
    assert redis.streams == {}

    ingress = DataBusSocketIOIngress(app=app)
    data_ack = await ingress.handle_publish(
        sid="socket-1",
        socket_session=_socket_session(),
        data={
            "schema": "kdcube.data_bus.ingress.v1",
            "bundle_id": "task-tracker@1-0",
            "messages": [
                {
                    "message_id": "m2",
                    "subject": "task_tracker.canvas.patch",
                    "object_ref": "canvas:main",
                    "idempotency_key": "op-2",
                    "payload": {"base_revision": 2, "operations": []},
                }
            ],
        },
    )

    assert data_ack["status"] == "accepted"
    stream_key = "kdcube:data-bus:tenant-a:project-a:task-tracker@1-0:messages"
    record = json.loads(redis.streams[stream_key][0][1]["json"])
    assert record["subject"] == "task_tracker.canvas.patch"
    assert record["payload"] == {"base_revision": 2, "operations": []}
    assert "external_events" not in record


async def _federated_handler(monkeypatch, *, identity_authority=None):
    from kdcube_ai_app.apps.chat.sdk import config as sdk_config

    async def fake_get_secret(key, default=None, **kwargs):
        del kwargs
        if key == "platform.services.federated_token.secret":
            return "test-secret"
        return default

    monkeypatch.setattr(sdk_config, "get_secret", fake_get_secret)
    redis = FakeRedis()
    session_manager = FakeSessionManager()
    app = SimpleNamespace(
        state=SimpleNamespace(
            redis_async=redis,
            gateway_adapter=SimpleNamespace(gateway=SimpleNamespace(session_manager=session_manager)),
        )
    )
    grant = await issue_federated_data_bus_token(
        request=SimpleNamespace(
            headers={"user-agent": "pytest"},
            client=SimpleNamespace(host="127.0.0.1"),
            app=app,
        ),
        tenant="tenant-a",
        project="project-a",
        bundle_id="task-tracker@1-0",
        user_id="telegram:42",
        user_type=UserType.REGISTERED,
        username="telegram-user",
        identity_authority=identity_authority,
        secret="test-secret",
    )

    handler = socket_chat.SocketIOChatHandler.__new__(socket_chat.SocketIOChatHandler)
    handler.app = app
    handler.gateway_adapter = app.state.gateway_adapter
    handler.allowed_origins = ["https://app.example"]
    handler.sio = FakeSocketServer()
    handler._comm = FakeComm()
    handler._sid_to_session_id = {}
    handler._sid_to_tenant_project = {}
    handler._session_refcounts = {}
    handler._live_leases = SimpleNamespace(lease_seconds=75, start=_async_noop(), stop=_async_noop(),
                                          registration_id=lambda sid: None, session=lambda sid: None)
    return handler, grant


async def _delegated_handler():
    redis = FakeRedis()
    session_manager = FakeSessionManager()
    calls = []

    async def resolve_delegated_resource_session(**kwargs):
        calls.append(dict(kwargs))
        resource = str(kwargs["resource"])
        return UserSession(
            session_id="session-card-worker-a",
            user_type=UserType.REGISTERED,
            fingerprint="fp-card-worker-a",
            user_id="card:worker-card-a",
            username="worker-a",
            roles=["kdcube:role:registered"],
            permissions=["work:relay"],
            identity_authority={
                "delegated_resource": resource,
                "grants": ["work:relay"],
                "operations": ["worker.heartbeat"],
                "delegated_card_binding": {
                    "schema": "connection_hub.delegated_card_binding.v1",
                    "access_id": "worker-card-a",
                    "client_id": "worker-client-a",
                    "grantor_user_id": "user-a",
                    "delegate_identity": "worker-a",
                    "expires_at": int(time.time()) + 3600,
                },
            },
            rate_limit_subject="card:worker-card-a",
        )

    gateway_adapter = SimpleNamespace(
        gateway=SimpleNamespace(session_manager=session_manager),
        request_auth_resolver=SimpleNamespace(
            resolve_delegated_resource_session=resolve_delegated_resource_session
        ),
    )
    app = SimpleNamespace(
        state=SimpleNamespace(
            redis_async=redis,
            gateway_adapter=gateway_adapter,
        )
    )
    handler = socket_chat.SocketIOChatHandler.__new__(
        socket_chat.SocketIOChatHandler
    )
    handler.app = app
    handler.gateway_adapter = gateway_adapter
    handler.allowed_origins = ["https://app.example"]
    handler.sio = FakeSocketServer()
    handler._comm = FakeComm()
    handler._sid_to_session_id = {}
    handler._sid_to_tenant_project = {}
    handler._session_refcounts = {}
    handler._live_leases = SimpleNamespace(lease_seconds=75, start=_async_noop(), stop=_async_noop(),
                                          registration_id=lambda sid: None)
    return handler, calls


@pytest.mark.asyncio
async def test_socketio_connect_accepts_scoped_federated_data_bus_token(monkeypatch):
    from kdcube_ai_app.apps.chat.ingress.person_traffic import PersonTraffic

    authority = {
        "delegated_card_binding": {
            "access_id": "worker-card-a",
            "grantor_user_id": "user-a",
        }
    }
    handler, grant = await _federated_handler(
        monkeypatch, identity_authority=authority
    )
    handler.app.state.person_traffic = PersonTraffic(None)
    handler.sio.manager = SimpleNamespace(eio_sid_from_sid=lambda sid, namespace: "engine-1")

    ok = await handler._handle_connect(
        "socket-1",
        {
            "HTTP_ORIGIN": "https://app.example",
            "REMOTE_ADDR": "127.0.0.1",
            "HTTP_USER_AGENT": "pytest",
        },
        {
            "tenant": "tenant-a",
            "project": "project-a",
            "bundle_id": "task-tracker@1-0",
            "federated_token": grant.token,
        },
    )

    assert ok is True
    assert handler.app.state.person_traffic._sockets["engine-1"] == (
        "tenant-a", "project-a", "telegram:42", False,
    )
    assert handler._sid_to_session_id["socket-1"] == grant.session.session_id
    assert handler.sio.rooms == [("socket-1", grant.session.session_id)]
    assert handler.sio.saved_sessions["socket-1"]["user_session"]["user_id"] == "telegram:42"
    assert (
        handler.sio.saved_sessions["socket-1"]["user_session"]["identity_authority"]
        == authority
    )
    assert handler.sio.saved_sessions["socket-1"]["bundle_id"] == "task-tracker@1-0"
    assert any(
        "principal:" in key and rows
        for key, rows in handler.app.state.redis_async.sorted.items()
    )


@pytest.mark.asyncio
async def test_socketio_connect_uses_card_bearer_directly_for_data_bus(monkeypatch):
    from kdcube_ai_app.apps.chat.ingress.person_traffic import PersonTraffic

    handler, calls = await _delegated_handler()
    handler.app.state.person_traffic = PersonTraffic(None)
    handler.sio.manager = SimpleNamespace(eio_sid_from_sid=lambda sid, namespace: "engine-card-1")
    noted = []
    monkeypatch.setattr(handler, "_access_changed", SimpleNamespace(
        connected=lambda sid, **scope: noted.append((sid, scope["tenant"], scope["project"],
                                                     scope["data_bus_scope"]["access_id"]))), raising=False)
    resource = (
        "https://board.example/api/integrations/bundles/tenant-a/project-a/"
        "task-tracker@1-0/public/mcp/problem_board"
    )

    ok = await handler._handle_connect(
        "socket-card-1",
        {
            "HTTP_ORIGIN": "https://app.example",
            "REMOTE_ADDR": "127.0.0.1",
            "HTTP_USER_AGENT": "pytest",
        },
        {
            "tenant": "tenant-a",
            "project": "project-a",
            "bundle_id": "task-tracker@1-0",
            "delegated_bearer_token": "card-bearer-secret",
            "delegated_resource": resource,
            "client_role": "service",
        },
    )

    assert ok is True
    assert handler.app.state.person_traffic._sockets["engine-card-1"] == (
        "tenant-a", "project-a", "user-a", True,
    )
    assert len(calls) == 1
    assert calls[0]["bearer_token"] == "card-bearer-secret"
    assert calls[0]["resource"] == resource
    saved = handler.sio.saved_sessions["socket-card-1"]
    assert saved["data_bus_scope"] == {
        "schema": "kdcube.data_bus.delegated_card_scope.v1",
        "credential_kind": "delegated_card",
        "tenant": "tenant-a",
        "project": "project-a",
        "bundle_id": "task-tracker@1-0",
        "resource": resource,
        "access_id": "worker-card-a",
        "client_id": "worker-client-a",
        "grantor_user_id": "user-a",
        "delegate_identity": "worker-a",
        "expires_at": saved["data_bus_scope"]["expires_at"],
    }
    assert "card-bearer-secret" not in json.dumps(saved)
    assert handler._sid_to_session_id["socket-card-1"] == "session-card-worker-a"
    # A delegated-Card socket is told it may renew its credential in place.
    info = [data for event, data, *_ in handler.sio.emitted if event == "session_info"]
    assert info and info[-1]["capabilities"] == ["data_bus.credential_renew.v1"]
    # And it is noted as a socket to tell when this Card changes.
    assert noted == [("socket-card-1", "tenant-a", "project-a", "worker-card-a")]


@pytest.mark.asyncio
@pytest.mark.parametrize("expired", [False, True])
async def test_socketio_card_scope_keeps_verified_original_session_and_actual_expiry(expired):
    handler, _ = await _delegated_handler()
    original = handler.gateway_adapter.request_auth_resolver.resolve_delegated_resource_session
    expiry = int(time.time()) + (-1 if expired else 30)

    async def resolve(**kwargs):
        session = await original(**kwargs)
        session.identity_authority.update(credential_session_id="bsn-current", credential_expires_at=expiry)
        return session

    handler.gateway_adapter.request_auth_resolver.resolve_delegated_resource_session = resolve
    ok = await handler._handle_connect(
        "socket-original", {"REMOTE_ADDR": "127.0.0.1", "HTTP_USER_AGENT": "pytest"},
        {"tenant": "tenant-a", "project": "project-a", "bundle_id": "task-tracker@1-0",
         "delegated_bearer_token": "card-bearer-secret",
         "delegated_resource": "https://board.example/api/integrations/bundles/tenant-a/project-a/task-tracker@1-0/public/mcp/problem_board"},
    )
    assert ok is (not expired)
    if not expired:
        saved = handler.sio.saved_sessions["socket-original"]
        assert saved["data_bus_scope"]["credential_session_id"] == "bsn-current"
        assert saved["data_bus_scope"]["expires_at"] == expiry
        assert saved["data_bus_registration_id"]
        assert "card-bearer-secret" not in json.dumps(saved)


@pytest.mark.asyncio
async def test_socketio_session_metadata_excludes_login_bearers(monkeypatch):
    handler, grant = await _federated_handler(monkeypatch)
    session_manager = handler.gateway_adapter.gateway.session_manager
    session_manager.sessions[grant.session.session_id] = grant.session

    async def keep_session(**kwargs):
        return kwargs["session"]

    monkeypatch.setattr(socket_chat, "upgrade_session_from_tokens", keep_session)

    # The caller is proven by the bearer it sends, resolved from the connection's
    # own scope as for HTTP; the session it names is its own.
    async def resolve_caller(request, context):
        assert request.headers.get("authorization") == "Bearer access-secret"
        return grant.session

    handler.gateway_adapter.request_auth_resolver = SimpleNamespace(resolve_session=resolve_caller)
    handler.gateway_adapter._extract_context = lambda request: SimpleNamespace()

    ok = await handler._handle_connect(
        "socket-login-1",
        {
            "HTTP_ORIGIN": "https://app.example",
            "REMOTE_ADDR": "127.0.0.1",
            "HTTP_USER_AGENT": "pytest-agent",
            "asgi.scope": {
                "type": "http", "method": "GET", "path": "/socket.io/", "query_string": b"",
                "headers": [(b"user-agent", b"pytest-agent")], "client": ("127.0.0.1", 40000),
            },
        },
        {
            "tenant": "tenant-a",
            "project": "project-a",
            "bundle_id": "task-tracker@1-0",
            "user_session_id": grant.session.session_id,
            "bearer_token": "access-secret",
            "id_token": "id-secret",
        },
    )

    assert ok is True
    saved = handler.sio.saved_sessions["socket-login-1"]
    assert "access-secret" not in json.dumps(saved)
    assert "id-secret" not in json.dumps(saved)
    assert saved["request_context"]["client_ip"] == "127.0.0.1"
    assert saved["request_context"]["user_agent"] == "pytest-agent"


@pytest.mark.asyncio
async def test_socketio_connect_rejects_card_resource_for_another_bundle():
    handler, calls = await _delegated_handler()

    ok = await handler._handle_connect(
        "socket-card-wrong-bundle",
        {"REMOTE_ADDR": "127.0.0.1", "HTTP_USER_AGENT": "pytest"},
        {
            "tenant": "tenant-a",
            "project": "project-a",
            "bundle_id": "task-tracker@1-0",
            "delegated_bearer_token": "card-bearer-secret",
            "delegated_resource": (
                "https://board.example/api/integrations/bundles/tenant-a/"
                "project-a/other@1-0/public/mcp/problem_board"
            ),
        },
    )

    assert ok is False
    assert calls == []


@pytest.mark.asyncio
async def test_federated_disconnect_removes_live_route_and_releases_channel(monkeypatch):
    handler, grant = await _federated_handler(monkeypatch)

    assert await handler._handle_connect(
        "socket-1",
        {
            "HTTP_ORIGIN": "https://app.example",
            "REMOTE_ADDR": "127.0.0.1",
            "HTTP_USER_AGENT": "pytest",
        },
        {
            "tenant": "tenant-a",
            "project": "project-a",
            "bundle_id": "task-tracker@1-0",
            "federated_token": grant.token,
        },
    ) is True

    await handler._handle_disconnect("socket-1")

    assert all(
        not rows for rows in handler.app.state.redis_async.sorted.values()
    )
    assert "socket-1" not in handler._sid_to_session_id
    assert "socket-1" not in handler._sid_to_tenant_project
    assert handler._comm.released == [
        (grant.session.session_id, "tenant-a", "project-a")
    ]


def test_data_bus_actor_preserves_delegated_authority_for_handler_policy() -> None:
    authority = {
        "delegated_card_binding": {
            "access_id": "worker-card-a",
            "grantor_user_id": "user-a",
        }
    }
    session = pub._session_from_socket_meta(
        {
            "user_session": {
                **_socket_session()["user_session"],
                "identity_authority": authority,
                "rate_limit_subject": "card:worker-card-a",
            }
        }
    )

    actor = pub._actor_from_session(session)

    assert actor["identity_authority"] == authority
    assert actor["rate_limit_subject"] == "card:worker-card-a"


@pytest.mark.asyncio
async def test_data_bus_publish_refreshes_live_card_authority(monkeypatch):
    redis = FakeRedis()
    app = _app(redis)
    _patch_registered_bundle(monkeypatch)
    resource = (
        "https://board.example/api/integrations/bundles/tenant-a/project-a/"
        "task-tracker@1-0/public/mcp/problem_board"
    )
    card = SimpleNamespace(
        access_id="worker-card-a",
        client_id="worker-client-a",
        grantor_subject="user-a",
        delegate_subject="worker-a",
        expires_at=int(time.time()) + 3600,
        card_revision=2,
        resource_grants={resource: ("work:relay", "work:journal:view")},
        resource_operations={resource: ("worker.heartbeat", "journal.view.publish")},
    )
    monkeypatch.setattr(pub, "resolve_live_grant_for", _async_return(card))
    socket_session = _socket_session()
    socket_session["user_session"].update(
        {
            "user_id": "card:worker-card-a",
            "identity_authority": {
                "grants": ["stale:grant"],
                "delegated_card_binding": {"access_id": "worker-card-a"},
            },
            "rate_limit_subject": "card:worker-card-a",
        }
    )
    socket_session["data_bus_scope"] = {
        "credential_kind": "delegated_card",
        "tenant": "tenant-a",
        "project": "project-a",
        "bundle_id": "task-tracker@1-0",
        "resource": resource,
        "access_id": "worker-card-a",
        "client_id": "worker-client-a",
        "delegate_identity": "worker-a",
        "expires_at": card.expires_at,
    }

    ack = await DataBusSocketIOIngress(app=app).handle_publish(
        sid="socket-card-1",
        socket_session=socket_session,
        data={
            "bundle_id": "task-tracker@1-0",
            "messages": [
                {
                    "message_id": "m-card-1",
                    "subject": "task_tracker.canvas.patch",
                    "object_ref": "canvas:main",
                    "idempotency_key": "op-card-1",
                    "payload": {},
                }
            ],
        },
    )

    assert ack["status"] == "accepted"
    stream_key = "kdcube:data-bus:tenant-a:project-a:task-tracker@1-0:messages"
    record = json.loads(redis.streams[stream_key][0][1]["json"])
    authority = (await _worker_view(monkeypatch, card, record["actor"]))["identity_authority"]
    assert authority["delegated_card_binding"]["card_revision"] == 2
    assert authority["delegated_resource"] == resource
    assert authority["grants"] == ["work:relay", "work:journal:view"]
    assert authority["operations"] == [
        "journal.view.publish",
        "worker.heartbeat",
    ]
    assert authority["delegated_card_binding"]["access_id"] == "worker-card-a"


@pytest.mark.asyncio
async def test_data_bus_publish_carries_selected_operation_and_card_role(monkeypatch):
    redis = FakeRedis()
    app = _app(redis)
    handler = DataBusHandlerSpec(
        method_name="handle_publish",
        subject="report.publish.requested",
        operation_id="report.publish",
        operation_id_explicit=True,
        user_types=("registered",),
    )
    _patch_registered_bundle(monkeypatch)
    resource = (
        "https://board.example/api/integrations/bundles/tenant-a/project-a/"
        "task-tracker@1-0/public/mcp/problem_board"
    )
    operation_ref = data_bus_application_operation_ref(
        application_id="task-tracker@1-0",
        subject=handler.subject,
        operation_id=handler.operation_id,
    )
    card = SimpleNamespace(
        access_id="worker-card-a",
        client_id="worker-client-a",
        grantor_subject="user-a",
        delegate_subject="worker-a",
        expires_at=int(time.time()) + 3600,
        card_revision=7,
        resource_grants={"*": ("kdcube:role:registered", "reports:write")},
        resource_operations={"*": (operation_ref,)},
        properties={
            APPLICATION_OPERATION_POLICY_PROPERTY: application_operation_policy(),
        },
    )
    monkeypatch.setattr(pub, "resolve_live_grant_for", _async_return(card))
    socket_session = _socket_session()
    socket_session["user_session"].update(
        {
            "user_type": "privileged",
            "roles": ["kdcube:role:super-admin"],
            "permissions": ["kdcube:*"],
        }
    )
    socket_session["data_bus_scope"] = {
        "credential_kind": "delegated_card",
        "tenant": "tenant-a",
        "project": "project-a",
        "bundle_id": "task-tracker@1-0",
        "resource": resource,
        "access_id": "worker-card-a",
        "client_id": "worker-client-a",
        "delegate_identity": "worker-a",
        "expires_at": card.expires_at,
    }

    ack = await DataBusSocketIOIngress(app=app).handle_publish(
        sid="socket-card-operation",
        socket_session=socket_session,
        data={
            "bundle_id": "task-tracker@1-0",
            "messages": [
                {
                    "message_id": "m-card-operation",
                    "subject": handler.subject,
                    "payload": {},
                }
            ],
        },
    )

    assert ack["status"] == "accepted"
    stream_key = "kdcube:data-bus:tenant-a:project-a:task-tracker@1-0:messages"
    record = json.loads(redis.streams[stream_key][0][1]["json"])
    assert record["actor"]["user_type"] == "registered"
    assert record["actor"]["roles"] == ["kdcube:role:registered"]
    assert record["actor"]["permissions"] == [
        "kdcube:role:registered",
        "reports:write",
    ]
    assert "kdcube:role:super-admin" not in record["actor"]["roles"]
    seen = await _worker_view(monkeypatch, card, record["actor"])
    assert seen["identity_authority"]["delegated_card_binding"]["card_revision"] == 7
    assert seen["identity_authority"][
        APPLICATION_OPERATION_POLICY_PROPERTY
    ] == application_operation_policy()


@pytest.mark.asyncio
async def test_data_bus_publish_carries_unselected_operation_to_worker_guard(monkeypatch):
    redis = FakeRedis()
    app = _app(redis)
    handler = DataBusHandlerSpec(
        method_name="handle_publish",
        subject="report.publish.requested",
        operation_id="report.publish",
        operation_id_explicit=True,
    )
    _patch_registered_bundle(monkeypatch)
    resource = (
        "https://board.example/api/integrations/bundles/tenant-a/project-a/"
        "task-tracker@1-0/public/mcp/problem_board"
    )
    card = SimpleNamespace(
        access_id="worker-card-a",
        client_id="worker-client-a",
        grantor_subject="user-a",
        delegate_subject="worker-a",
        expires_at=int(time.time()) + 3600,
        card_revision=9,
        resource_grants={"*": ("kdcube:role:registered",)},
        resource_operations={
            "*": (
                data_bus_application_operation_ref(
                    application_id="task-tracker@1-0",
                    subject="report.read.requested",
                    operation_id="report.read",
                ),
            )
        },
        properties={
            APPLICATION_OPERATION_POLICY_PROPERTY: application_operation_policy(),
        },
    )
    monkeypatch.setattr(pub, "resolve_live_grant_for", _async_return(card))
    socket_session = _socket_session()
    socket_session["data_bus_scope"] = {
        "credential_kind": "delegated_card",
        "tenant": "tenant-a",
        "project": "project-a",
        "bundle_id": "task-tracker@1-0",
        "resource": resource,
        "access_id": "worker-card-a",
        "client_id": "worker-client-a",
        "delegate_identity": "worker-a",
        "expires_at": card.expires_at,
    }

    ack = await DataBusSocketIOIngress(app=app).handle_publish(
        sid="socket-card-unselected",
        socket_session=socket_session,
        data={
            "bundle_id": "task-tracker@1-0",
            "messages": [{"subject": handler.subject, "payload": {}}],
        },
    )

    assert ack["status"] == "accepted"
    stream_key = "kdcube:data-bus:tenant-a:project-a:task-tracker@1-0:messages"
    record = json.loads(redis.streams[stream_key][0][1]["json"])
    seen = await _worker_view(monkeypatch, card, record["actor"])
    assert seen["identity_authority"]["delegated_card_binding"]["card_revision"] == 9
    assert seen["identity_authority"]["resource_operations"]["*"] == [
        data_bus_application_operation_ref(
            application_id="task-tracker@1-0",
            subject="report.read.requested",
            operation_id="report.read",
        )
    ]
    assert seen["identity_authority"][
        APPLICATION_OPERATION_POLICY_PROPERTY
    ] == application_operation_policy()


@pytest.mark.asyncio
async def test_data_bus_publish_rejects_revoked_card_before_stream_write(monkeypatch):
    redis = FakeRedis()
    app = _app(redis)
    resource = (
        "https://board.example/api/integrations/bundles/tenant-a/project-a/"
        "task-tracker@1-0/public/mcp/problem_board"
    )
    monkeypatch.setattr(pub, "resolve_live_grant_for", _async_return(None))
    socket_session = _socket_session()
    socket_session["data_bus_scope"] = {
        "credential_kind": "delegated_card",
        "tenant": "tenant-a",
        "project": "project-a",
        "bundle_id": "task-tracker@1-0",
        "resource": resource,
        "access_id": "worker-card-a",
        "expires_at": int(time.time()) + 3600,
    }

    ack = await DataBusSocketIOIngress(app=app).handle_publish(
        sid="socket-card-revoked",
        socket_session=socket_session,
        data={
            "bundle_id": "task-tracker@1-0",
            "messages": [{"subject": "task_tracker.canvas.patch", "payload": {}}],
        },
    )

    assert ack["status"] == "rejected"
    assert ack["rejected"][0]["error_type"] == "delegated_card_not_active"
    assert redis.streams == {}


@pytest.mark.asyncio
async def test_federated_connect_allows_missing_origin_for_same_origin_polling(monkeypatch):
    handler, grant = await _federated_handler(monkeypatch)

    ok = await handler._handle_connect(
        "socket-no-origin",
        {
            "REMOTE_ADDR": "127.0.0.1",
            "HTTP_USER_AGENT": "pytest",
        },
        {
            "tenant": "tenant-a",
            "project": "project-a",
            "bundle_id": "task-tracker@1-0",
            "federated_token": grant.token,
        },
    )

    assert ok is True


@pytest.mark.asyncio
async def test_federated_connect_rejects_explicitly_disallowed_origin(monkeypatch):
    handler, grant = await _federated_handler(monkeypatch)

    ok = await handler._handle_connect(
        "socket-bad-origin",
        {
            "HTTP_ORIGIN": "https://attacker.example",
            "REMOTE_ADDR": "127.0.0.1",
            "HTTP_USER_AGENT": "pytest",
        },
        {
            "tenant": "tenant-a",
            "project": "project-a",
            "bundle_id": "task-tracker@1-0",
            "federated_token": grant.token,
        },
    )

    assert ok is False



@pytest.mark.asyncio
async def test_publish_card_lookup_reads_through_the_durable_store(monkeypatch):
    # A missing projection must resolve from the durable Card, not read as
    # revoked (2026-09-21 migration incident), so the lookup carries the
    # durable store and the grantor from the admission scope.
    seen: dict = {}
    store = object()

    async def resolve(redis, **kwargs):
        del redis
        seen.update(kwargs)
        return None

    monkeypatch.setattr(pub, "resolve_live_grant_for", resolve)
    monkeypatch.setattr(pub, "delegated_card_store", lambda **scope: store)

    card, error = await pub._live_delegated_card(
        redis=object(),
        tenant="tenant-a",
        project="project-a",
        scope={
            "access_id": "card-a",
            "resource": "https://runtime.example/problem-board",
            "client_id": "client-a",
            "grantor_user_id": "grantor-a",
            "delegate_identity": "worker-a",
        },
    )

    assert card is None and error is not None
    assert seen["card_store"] is store
    assert seen["expected_grantor_subject"] == "grantor-a"
    assert tuple(seen["operations"]) == ()  # the door decides on no operation, so Redis sends none


def test_the_door_gives_a_message_no_operation_neither_fresh_nor_from_the_sign_in():
    resource = "https://runtime.example/problem-board"
    old = {"operations": ["old.operation"], "resource_operations": {resource: ["old.operation"]},
           APPLICATION_OPERATION_POLICY_PROPERTY: {"old": True}, "client_id": "client-a", "grants": ["old:grant"]}
    session = pub._session_from_socket_meta({"user_session": {"identity_authority": old}})
    card = SimpleNamespace(access_id="card-a", client_id="client-a", grantor_subject="grantor-a",
                           delegate_subject="worker-a", expires_at=1, resource_grants={resource: ("work:use",)})

    pub._apply_live_delegated_card(session, card=card, resource=resource)  # an answer without operations is enough

    authority = pub._actor_from_session(session)["identity_authority"]
    assert authority["grants"] == ["work:use"] and authority["client_id"] == "client-a"
    assert not set(authority) & {"operations", "resource_operations", APPLICATION_OPERATION_POLICY_PROPERTY}
    assert old["operations"] == ["old.operation"]  # the socket's own copy is left alone


@pytest.mark.asyncio
async def test_rejected_data_bus_publishes_do_not_spend_the_window(monkeypatch):
    """A rejected package is not counted, so retries cannot keep the window full."""

    redis = FakeRedis()
    app = _app(
        redis,
        data_bus=DataBusSettings(publish_limits={
            "registered": DataBusPublishLimit(packages_per_minute=1, messages_per_minute=-1, bytes_per_minute=-1),
        }),
    )
    _patch_registered_bundle(monkeypatch)
    ingress = DataBusSocketIOIngress(app=app)

    def payload(message_id):
        return {
            "schema": "kdcube.data_bus.ingress.v1",
            "bundle_id": "task-tracker@1-0",
            "messages": [{
                "message_id": message_id, "subject": "task_tracker.canvas.patch",
                "object_ref": "canvas:main", "idempotency_key": message_id,
                "payload": {"base_revision": 1, "operations": []},
            }],
        }

    assert (await ingress.handle_publish(sid="socket-1", socket_session=_socket_session(), data=payload("m1")))["status"] == "accepted"
    for index in range(5):
        ack = await ingress.handle_publish(sid="socket-1", socket_session=_socket_session(), data=payload(f"retry-{index}"))
        assert ack["status"] == "rejected"
        # Each retry observes 2 (the admitted package plus itself), never more.
        assert ack["rejected"][0]["observed"] == 2
    counters = [int(value) for key, value in redis.values.items() if key.endswith(":packages")]
    assert counters == [1]



def _ingress_records(caplog):
    return [r for r in caplog.records if "[data_bus.publish]" in r.getMessage() or "[socketio.relay]" in r.getMessage()]


@pytest.mark.asyncio
async def test_an_accepted_message_writes_one_debug_line_and_no_info(monkeypatch, caplog):
    """Idle clients publish several commands a second; three INFO lines each flooded the ingress log."""

    caplog.set_level(logging.DEBUG)
    redis = FakeRedis()
    _patch_registered_bundle(monkeypatch)
    ack = await DataBusSocketIOIngress(app=_app(redis)).handle_publish(
        sid="socket-1",
        socket_session=_socket_session(),
        data={
            "schema": "kdcube.data_bus.ingress.v1",
            "bundle_id": "task-tracker@1-0",
            "messages": [{"message_id": "m1", "subject": "task_tracker.canvas.patch", "object_ref": "canvas:main",
                          "idempotency_key": "op-1", "payload": {"base_revision": 1, "operations": []}}],
        },
    )

    assert ack["status"] == "accepted"
    records = _ingress_records(caplog)
    assert [r.levelno for r in records] == [logging.DEBUG]
    line = records[0].getMessage()
    assert "message_id=m1" in line and "stream_id=1-1" in line and "subject=task_tracker.canvas.patch" in line
    assert "operations" not in line


@pytest.mark.asyncio
async def test_the_relay_logs_data_bus_replies_at_debug_and_hub_events_at_info(caplog):
    caplog.set_level(logging.DEBUG)
    emitted = []

    class Sio:
        async def emit(self, event, data, room=None, ignore_queue=False):
            emitted.append((event, data["type"], room))

    handler = SimpleNamespace(sio=Sio())
    for event_type in ("kdcube.data_bus.result", "connection_hub.grant.changed", "chat.delta"):
        await socket_chat.SocketIOChatHandler._on_pubsub_message(handler, {
            "event": "chat_service",
            "data": {"type": event_type, "data": {"message_id": "m1"}},
            "target_sid": "socket-1",
        })

    assert [e[1] for e in emitted] == ["kdcube.data_bus.result", "connection_hub.grant.changed", "chat.delta"]
    levels = {r.getMessage().split("type=")[1].split()[0]: r.levelno for r in _ingress_records(caplog)}
    assert levels == {"kdcube.data_bus.result": logging.DEBUG, "connection_hub.grant.changed": logging.INFO}


@pytest.mark.asyncio
async def test_a_failed_stream_write_logs_one_warning_without_payload_or_error_text(monkeypatch, caplog):
    """With the INFO receipt line gone, a storage failure still leaves one server-side line (found in review)."""

    caplog.set_level(logging.DEBUG)
    _patch_registered_bundle(monkeypatch)

    async def failing_publish(self, message):
        raise ConnectionError("redis refused secret-value-in-error")

    monkeypatch.setattr(pub.RedisDataBusStream, "publish", failing_publish)
    ack = await DataBusSocketIOIngress(app=_app(FakeRedis())).handle_publish(
        sid="socket-1",
        socket_session=_socket_session(),
        data={
            "schema": "kdcube.data_bus.ingress.v1",
            "bundle_id": "task-tracker@1-0",
            "messages": [
                {"message_id": "m1", "subject": "task_tracker.canvas.patch", "object_ref": "canvas:main",
                 "idempotency_key": "op-1", "payload": {"base_revision": 1, "operations": ["payload-marker"]}},
                "not-an-object",
            ],
        },
    )

    assert ack["status"] == "rejected" and len(ack["rejected"]) == 2
    records = _ingress_records(caplog)
    assert [r.levelno for r in records] == [logging.WARNING]
    line = records[0].getMessage()
    assert "message_id=m1" in line and "index=0" in line and "error=ConnectionError" in line
    assert "payload-marker" not in line and "secret-value-in-error" not in line


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [{"target_sid": "socket-1"}, {"session_id": "session-1"}])
async def test_a_relayed_event_reaches_each_replicas_own_sockets_once_without_a_second_redis_trip(target):
    # Two replicas hold a socket in the same room. Both receive the relay event from the session's channel.
    import socketio
    from socketio.async_pubsub_manager import AsyncPubSubManager

    published = []

    class Manager(AsyncPubSubManager):
        async def _publish(self, data):
            published.append(data)

        async def _listen(self):
            await asyncio.Event().wait()
            yield None

    room = target.get("target_sid") or target["session_id"]
    delivered = []
    for replica in ("a", "b"):
        sio = socketio.AsyncServer(async_mode="asgi", client_manager=Manager())
        sio.manager_initialized = True

        async def local(sid, *args, replica=replica, **kwargs):
            delivered.append((replica, sid))

        eio_sid = f"eio-{replica}"
        sid = await sio.manager.connect(eio_sid, "/")
        await sio.manager.enter_room(sid, "/", room)
        sio._send_packet = local
        sio._send_eio_packet = local
        await socket_chat.SocketIOChatHandler._on_pubsub_message(SimpleNamespace(sio=sio), {
            "event": "chat_service", "data": {"type": "kdcube.data_bus.result"}, **target,
        })

    assert published == []
    assert sorted(replica for replica, _ in delivered) == ["a", "b"]
