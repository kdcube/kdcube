# SPDX-License-Identifier: MIT
"""Session reads and heartbeat writes retain slots during lifecycle bursts."""
import asyncio
import json
from types import SimpleNamespace

import pytest
from redis.asyncio import Connection

from kdcube_ai_app.apps.chat.sdk import config as sdk_config
from kdcube_ai_app.auth.platform_session_projection import RedisPlatformSessionProjection
from kdcube_ai_app.auth.sessions import UserSessionManager
from kdcube_ai_app.infra.availability.health_and_heartbeat import MultiprocessDistributedMiddleware
from kdcube_ai_app.infra.redis import client as redis_client
from kdcube_ai_app.infra.redis.factory import RedisClientFactory


class CommandConnection(Connection):
    async def send_command(self, command, *args, **kwargs):
        self.command = command

    async def read_response(self, **kwargs):
        if self.command == 'PING':
            return b'PONG'
        if self.command == 'GET':
            return json.dumps({'schema': 'kdcube.platform-session-projection.v1',
                'record': {'session_id': 'session'}, 'authority_key': 'authority',
                'revision': 1, 'expires_at': 2000000000}).encode()
        if self.command == 'SETEX':
            return b'OK'
        return 1


@pytest.mark.asyncio
async def test_profile_projection_and_heartbeat_run_while_lifecycle_pool_is_full(monkeypatch):
    settings = SimpleNamespace(PLATFORM=SimpleNamespace(SERVICE=SimpleNamespace(
        REDIS_POOL_WAIT_TIMEOUT_SEC=5.0,
        REDIS_CONTROL_POOL_WAIT_TIMEOUT_SEC=0.25,
        REDIS_CONTROL_POOL_MAX_CONNECTIONS=2,
    )))
    monkeypatch.setattr(sdk_config, 'get_settings', lambda: settings)
    factory = RedisClientFactory(max_connections_resolver=lambda cap: 20 if cap is None else cap,
        pool_wait_timeout_resolver=redis_client._resolve_pool_wait_timeout)
    monkeypatch.setattr(redis_client, '_CLIENT_FACTORY', factory)
    main = redis_client.get_async_redis_client('redis://localhost:6379/0')
    control = redis_client.get_control_redis_client('redis://localhost:6379/0')
    assert control is redis_client.get_control_redis_client('redis://localhost:6379/0')
    assert main.connection_pool is not control.connection_pool
    assert control.connection_pool.max_connections == 2
    assert control.connection_pool.timeout == 0.25
    assert main.connection_pool.timeout == 5

    async def connected(connection):
        pass

    for client in (main, control):
        client.connection_pool.connection_class = CommandConnection
        monkeypatch.setattr(client.connection_pool, 'ensure_connection', connected)
    held = [await main.connection_pool.get_connection() for _ in range(20)]
    waiting = asyncio.create_task(main.connection_pool.get_connection())
    ticks = []

    async def event_loop_heartbeat():
        for _ in range(3):
            await asyncio.sleep(0)
            ticks.append(True)

    try:
        await asyncio.sleep(0)
        assert not waiting.done()
        sessions = UserSessionManager('redis://localhost:6379/0', 'tenant', 'project')
        await sessions.init_redis()
        assert sessions.redis is control
        monitor = redis_client.RedisConnectionMonitor('redis://localhost:6379/0')
        assert monitor._client is control
        projection = RedisPlatformSessionProjection(control, tenant='tenant', project='project', generation_id='generation')
        middleware = MultiprocessDistributedMiddleware('redis://localhost:6379/0', 'tenant', 'project', redis=control)
        profile_state, _, _, _ = await asyncio.wait_for(asyncio.gather(
            projection.read_by_session('session'),
            middleware.send_process_heartbeat('chat', 'rest', 1, 0, 10),
            monitor._client.ping(), event_loop_heartbeat(),
        ), timeout=1)
        assert profile_state.record['session_id'] == 'session'
        assert len(ticks) == 3
        assert not waiting.done()
        assert len(main.connection_pool._in_use_connections) == 20
        assert not control.connection_pool._in_use_connections
    finally:
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)
        for connection in held:
            await main.connection_pool.release(connection)
        await factory.close()
