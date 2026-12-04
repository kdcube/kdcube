"""Disposable Redis + two real Socket.IO ingress replicas and clients.

Uses synthetic Card/session authorities from the deterministic regression.
It proves transport isolation, not a deployed Connection Hub ceremony.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import uuid
from contextlib import AsyncExitStack
from dataclasses import replace
from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.ingress.socketio.chat import SocketIOChatHandler
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus import DataBusLiveSessionRegistry
from kdcube_ai_app.apps.chat.sdk.runtime.tests.data_bus.test_live_sessions_many_redis import redis_db
from kdcube_ai_app.apps.chat.sdk.runtime.tests.data_bus.test_exact_live_delivery import (
    AUTH, MARKER, SCOPE, authority, publisher,
)


@pytest.mark.asyncio
async def test_two_real_replicas_share_redis_but_only_exact_socket_receives(redis_db, authority):
    import socketio
    import uvicorn

    redis, tags = redis_db
    tag = uuid.uuid4().hex
    tags.append(tag)
    scope = {**SCOPE, "tenant": f"t-{tag}"}
    # The synthetic store checker in authority binds this namespace explicitly.
    import kdcube_ai_app.auth.session_authority_runtime as runtime
    original_factory = runtime.bundle_session_store_for
    authority.monkeypatch.setattr(runtime, "bundle_session_store_for", lambda **kw: original_factory(
        tenant=SCOPE["tenant"], project=kw["project"])
    )
    url = f"redis://127.0.0.1:{os.environ['W812_LEASE_TEST_REDIS_PORT']}/15"
    registry = DataBusLiveSessionRegistry(redis)
    received = [asyncio.Queue(), asyncio.Queue()]
    ready = [asyncio.Event(), asyncio.Event()]
    routes = [None, None]
    handlers = []
    servers, serving, clients, sockets = [], [], [], []

    async def start_replica(index):
        sio = socketio.AsyncServer(
            async_mode="asgi", logger=False, engineio_logger=False,
            client_manager=socketio.AsyncRedisManager(url, channel=f"exact-test-{tag}"))
        handler = SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(redis_async=redis)), sio=sio,
            _sid_to_session_id={}, _sid_to_tenant_project={}, _live_leases=None)
        registrations = {}
        handler._live_leases = SimpleNamespace(registration_id=lambda sid: registrations.get(sid))
        handlers.append(handler)

        @sio.event
        async def connect(sid, environ, auth):
            # Both sockets deliberately join the same runtime session room.
            session = f"runtime-{tag}"
            await sio.enter_room(sid, session)
            live = await registry.register(**scope, session_id=session, socket_id=sid,
                                           expires_at=1200, authorization_scope=AUTH)
            handler._sid_to_session_id[sid] = session
            handler._sid_to_tenant_project[sid] = {"tenant": scope["tenant"], "project": scope["project"]}
            registrations[sid] = live.registration_id
            routes[index] = await registry.exact_route(**scope, session_id=session,
                socket_id=sid, registration_id=live.registration_id)
            ready[index].set()

        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sockets.append(sock)
        port = sock.getsockname()[1]
        config = uvicorn.Config(socketio.ASGIApp(sio), log_level="warning", lifespan="off")
        server = uvicorn.Server(config)
        servers.append(server)
        serving.append(asyncio.create_task(server.serve(sockets=[sock])))
        async with asyncio.timeout(10):
            while not server.started:
                await asyncio.sleep(.01)
        client = socketio.AsyncClient(logger=False, engineio_logger=False)
        clients.append(client)

        @client.on("chat_service")
        async def answer(data):
            await received[index].put(data)

        await client.connect(f"http://127.0.0.1:{port}", transports=["websocket"])
        await asyncio.wait_for(ready[index].wait(), 10)

    try:
        await start_replica(0)
        await start_replica(1)
        target = publisher(redis)
        target.tenant = scope["tenant"]
        channel = target.relay._session_channel(routes[1].session_id,
            tenant=scope["tenant"], project=scope["project"])
        channel = target.relay._comm._fmt_channel(channel)
        async with AsyncExitStack() as stack:
            subscribers = [await stack.enter_async_context(redis.pubsub()) for _ in handlers]
            for sub in subscribers:
                await sub.subscribe(channel)
                # Consume the subscription acknowledgement before publishing.
                async with asyncio.timeout(10):
                    while (await sub.get_message(ignore_subscribe_messages=False, timeout=1)) is None:
                        pass
            target.relay._comm._aioredis = redis
            await target.publish_exact(route=routes[1], event_type="example.answer", data={"answer": MARKER})
            for handler, sub in zip(handlers, subscribers):
                async with asyncio.timeout(10):
                    incoming = None
                    while incoming is None:
                        incoming = await sub.get_message(ignore_subscribe_messages=True, timeout=1)
                await SocketIOChatHandler._on_pubsub_message(handler, json.loads(incoming["data"]))
            answer = await asyncio.wait_for(received[1].get(), 10)
            assert answer["data"] == {"answer": MARKER}
            await asyncio.sleep(.1)  # allow a forbidden second-manager fan-out to arrive
            assert received[0].empty()
            assert received[1].empty(), "the selected socket receives one copy"

            # The shared bus already holds an event when credential rotation
            # retires its original session. Only receiver-side admission can
            # prevent the old registration receiving these bytes.
            await target.publish_exact(route=routes[1], event_type="example.answer",
                                       data={"answer": MARKER, "sequence": 2})
            authority.state = replace(authority.state, session_state="revoked")
            for handler, sub in zip(handlers, subscribers):
                async with asyncio.timeout(10):
                    incoming = None
                    while incoming is None:
                        incoming = await sub.get_message(ignore_subscribe_messages=True, timeout=1)
                await SocketIOChatHandler._on_pubsub_message(handler, json.loads(incoming["data"]))
            await asyncio.sleep(.1)
            assert received[0].empty() and received[1].empty(), "a retired original session receives no queued event"
    finally:
        for client in clients:
            if client.connected:
                await client.disconnect()
        for server in servers:
            server.should_exit = True
        if serving:
            await asyncio.wait_for(asyncio.gather(*serving), 10)
        for handler in handlers:
            exact = getattr(handler, "_exact_live_delivery", None)
            if exact is not None:
                await exact.close()
            await handler.sio.shutdown()
            manager = handler.sio.manager
            task = getattr(manager, "thread", None)
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            for name in ("pubsub", "redis"):
                resource = getattr(manager, name, None)
                if resource is not None:
                    await resource.aclose()
        for route in routes:
            if route is not None:
                await redis.delete(registry._socket_key(route.socket_id))
        for sock in sockets:
            sock.close()
