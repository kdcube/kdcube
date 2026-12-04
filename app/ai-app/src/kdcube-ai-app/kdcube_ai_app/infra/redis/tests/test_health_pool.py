# SPDX-License-Identifier: MIT
"""Heartbeat/monitor capacity stays independent of request and lifecycle load."""
import ast
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from redis.asyncio import Connection
from redis.exceptions import ConnectionError

from kdcube_ai_app.apps.chat.sdk import config as sdk_config
from kdcube_ai_app.auth.platform_session_projection import RedisPlatformSessionProjection
from kdcube_ai_app.auth.sessions import SessionManager
from kdcube_ai_app.infra.availability.health_and_heartbeat import MultiprocessDistributedMiddleware
from kdcube_ai_app.infra.redis import client as redis_client
from kdcube_ai_app.infra.redis.factory import RedisClientFactory


class CommandConnection(Connection):
    fail_ping = False

    async def send_command(self, command, *args, **kwargs):
        self.command = command

    async def read_response(self, **kwargs):
        if self.command == 'PING':
            if self.fail_ping:
                raise ConnectionError('private-server-payload')
            return b'PONG'
        if self.command == 'GET':
            return json.dumps({'schema': 'kdcube.platform-session-projection.v1',
                'record': {'session_id': 'session'}, 'authority_key': 'authority',
                'revision': 1, 'expires_at': 2000000000}).encode()
        if self.command == 'SETEX':
            return b'OK'
        return 1


def configured_clients(monkeypatch):
    settings = SimpleNamespace(PLATFORM=SimpleNamespace(SERVICE=SimpleNamespace(
        REDIS_POOL_WAIT_TIMEOUT_SEC=3.5,
        REDIS_HEALTH_POOL_WAIT_TIMEOUT_SEC=0.4,
        REDIS_HEALTH_POOL_MAX_CONNECTIONS=3,
    )))
    monkeypatch.setattr(sdk_config, 'get_settings', lambda: settings)
    factory = RedisClientFactory(max_connections_resolver=lambda cap: 20 if cap is None else cap,
        pool_wait_timeout_resolver=redis_client._resolve_pool_wait_timeout)
    monkeypatch.setattr(redis_client, '_CLIENT_FACTORY', factory)
    main = redis_client.get_async_redis_client('redis://localhost:6379/0')
    health = redis_client.get_health_redis_client('redis://localhost:6379/0')
    assert health is redis_client.get_health_redis_client('redis://localhost:6379/0')
    assert main.connection_pool is not health.connection_pool
    assert health.connection_pool.max_connections == 3
    assert health.connection_pool.timeout == 0.4
    assert main.connection_pool.timeout == 3.5

    async def connected(connection):
        pass

    for client in (main, health):
        client.connection_pool.connection_class = CommandConnection
        monkeypatch.setattr(client.connection_pool, 'ensure_connection', connected)
    return factory, main, health


@pytest.mark.asyncio
async def test_health_succeeds_while_full_main_pool_queues_session_reads(monkeypatch):
    factory, main, health = configured_clients(monkeypatch)
    held = [await main.connection_pool.get_connection() for _ in range(20)]
    projection = RedisPlatformSessionProjection(main, tenant='tenant', project='project', generation_id='generation')
    reads = [asyncio.create_task(projection.read_by_session('session')) for _ in range(4)]
    ticks = []

    async def event_loop_heartbeat():
        for _ in range(3):
            await asyncio.sleep(0)
            ticks.append(True)

    try:
        await asyncio.sleep(0)
        assert all(not read.done() for read in reads)
        sessions = SessionManager('redis://localhost:6379/0', 'tenant', 'project')
        await sessions.init_redis()
        assert sessions.redis is main
        monitor = redis_client.RedisConnectionMonitor('redis://localhost:6379/0')
        assert monitor._client is health
        middleware = MultiprocessDistributedMiddleware('redis://localhost:6379/0', 'tenant', 'project', redis=health)
        await asyncio.wait_for(asyncio.gather(
            middleware.send_process_heartbeat('chat', 'rest', 1, 0, 10),
            monitor._check_connection(), event_loop_heartbeat(),
        ), timeout=1)
        assert monitor.is_healthy() is True
        assert len(ticks) == 3
        assert all(not read.done() for read in reads)
        assert len(main.connection_pool._in_use_connections) == 20
        assert not health.connection_pool._in_use_connections
        for connection in held:
            await main.connection_pool.release(connection)
        held.clear()
        results = await asyncio.wait_for(asyncio.gather(*reads), timeout=1)
        assert all(result.record['session_id'] == 'session' for result in results)
    finally:
        for read in reads:
            read.cancel()
        await asyncio.gather(*reads, return_exceptions=True)
        for connection in held:
            await main.connection_pool.release(connection)
        await factory.close()


@pytest.mark.asyncio
async def test_monitor_ignores_local_pool_timeout_but_reports_failed_ping(monkeypatch, caplog):
    factory, _, health = configured_clients(monkeypatch)
    pool = health.connection_pool
    pool.timeout = 0.01
    monitor = redis_client.RedisConnectionMonitor('redis://localhost:6379/0')
    states = []
    monitor.add_listener(lambda state, err: states.append(state))
    held = []
    try:
        await monitor._check_connection()
        assert monitor.is_healthy() is True
        changed_at = monitor.last_change_ts()
        held = [await pool.get_connection() for _ in range(3)]
        await monitor._check_connection()
        assert monitor.is_healthy() is True
        assert monitor.last_change_ts() == changed_at
        assert states == []
        for connection in held:
            await pool.release(connection)
        held.clear()
        monkeypatch.setattr(CommandConnection, 'fail_ping', True)
        await monitor._check_connection()
        assert monitor.is_healthy() is False
        assert states == ['down']
        assert 'private-server-payload' not in caplog.text
        monkeypatch.setattr(CommandConnection, 'fail_ping', False)
        await monitor._check_connection()
        assert monitor.is_healthy() is True
        assert states == ['down', 'up']
        assert not pool._in_use_connections
    finally:
        for connection in held:
            await pool.release(connection)
        await factory.close()


@pytest.mark.asyncio
async def test_monitor_preserves_real_connection_failure_detection(monkeypatch):
    factory, _, health = configured_clients(monkeypatch)
    monitor = redis_client.RedisConnectionMonitor('redis://localhost:6379/0')
    states = []
    monitor.add_listener(lambda state, err: states.append(state))
    try:
        await monitor._check_connection()

        async def network_failure(connection):
            raise ConnectionError('private-connect-error')

        monkeypatch.setattr(health.connection_pool, 'ensure_connection', network_failure)
        await monitor._check_connection()
        assert monitor.is_healthy() is False
        assert states == ['down']
        assert not health.connection_pool._in_use_connections
    finally:
        await factory.close()


@pytest.mark.asyncio
async def test_monitor_reports_hanging_connect_and_read_as_down(monkeypatch):
    factory, _, health = configured_clients(monkeypatch)
    health.connection_pool.timeout = 0.001
    monitor = redis_client.RedisConnectionMonitor('redis://localhost:6379/0', timeout_sec=0.01)
    states = []
    monitor.add_listener(lambda state, err: states.append(state))
    try:
        await monitor._check_connection()
        connected = health.connection_pool.ensure_connection

        async def stalled(connection):
            await asyncio.Event().wait()

        monkeypatch.setattr(health.connection_pool, 'ensure_connection', stalled)
        await monitor._check_connection()
        assert monitor.is_healthy() is False
        assert states == ['down']
        assert not health.connection_pool._in_use_connections

        monkeypatch.setattr(health.connection_pool, 'ensure_connection', connected)
        await monitor._check_connection()
        assert monitor.is_healthy() is True
        assert states == ['down', 'up']

        async def stalled_response(self, **kwargs):
            await asyncio.Event().wait()

        monkeypatch.setattr(CommandConnection, 'read_response', stalled_response)
        await monitor._check_connection()
        assert monitor.is_healthy() is False
        assert states == ['down', 'up', 'down']
        assert not health.connection_pool._in_use_connections
    finally:
        await factory.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('timeout_sec', [0.4, 0.1, 0, float('nan')])
async def test_monitor_rejects_deadline_that_cannot_classify_pool_wait(monkeypatch, timeout_sec):
    factory, _, _ = configured_clients(monkeypatch)
    try:
        with pytest.raises(ValueError):
            redis_client.RedisConnectionMonitor('redis://localhost:6379/0', timeout_sec=timeout_sec)
    finally:
        await factory.close()


def test_service_lifespans_wire_health_separately_from_sessions():
    sdk = Path(__file__).resolve().parents[3]
    for component in ('ingress', 'proc'):
        tree = ast.parse((sdk / f'apps/chat/{component}/web_app.py').read_text())
        lifespan = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == 'lifespan')
        calls = [node for node in ast.walk(lifespan) if isinstance(node, ast.Call)]

        def call(name):
            return next(node for node in calls if isinstance(node.func, ast.Name) and node.func.id == name)

        def keyword(name, key):
            return ast.unparse(next(kw.value for kw in call(name).keywords if kw.arg == key))

        assert any(isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == 'app.state.redis_health'
            and isinstance(node.value, ast.Call) and ast.unparse(node.value.func) == 'get_health_redis_client'
            for node in ast.walk(lifespan))
        assert keyword('get_heartbeats_mgr_and_middleware', 'redis_client') == 'app.state.redis_async'
        assert keyword('get_heartbeats_mgr_and_middleware', 'heartbeat_redis_client') == 'app.state.redis_health'
        call('get_redis_monitor_instance')
        if component == 'ingress':
            assert keyword('prepare_configured_session_authority', 'redis') == 'app.state.redis_async'
            assert keyword('maybe_install_connection_hub_authentication_surface', 'redis') == 'app.state.redis_async'

    resolver = ast.parse((sdk / 'apps/chat/ingress/resolvers.py').read_text())
    heartbeat_resolver = next(node for node in resolver.body if isinstance(node, ast.FunctionDef)
        and node.name == 'get_heartbeats_mgr_and_middleware')
    middleware_assignments = {
        ast.unparse(node.targets[0]): node.value
        for node in ast.walk(heartbeat_resolver) if isinstance(node, ast.Assign)
        and isinstance(node.value, ast.Call) and ast.unparse(node.value.func) == 'MultiprocessDistributedMiddleware'
    }
    for target, redis_source in [('middleware', 'redis_client'), ('heartbeat_middleware', 'heartbeat_redis_client')]:
        assert ast.unparse(next(kw.value for kw in middleware_assignments[target].keywords if kw.arg == 'redis')) == redis_source
    manager = next(node for node in ast.walk(heartbeat_resolver) if isinstance(node, ast.Call)
        and ast.unparse(node.func) == 'ProcessHeartbeatManager')
    assert ast.unparse(next(kw.value for kw in manager.keywords if kw.arg == 'middleware')) == 'heartbeat_middleware'
    assert ast.unparse(next(node.value for node in ast.walk(heartbeat_resolver) if isinstance(node, ast.Return))) == '(middleware, heartbeat_manager)'
    monitor_resolver = next(node for node in resolver.body if isinstance(node, ast.AsyncFunctionDef)
        and node.name == 'get_redis_monitor_instance')
    assert any(isinstance(node, ast.Call) and ast.unparse(node.func) == 'get_redis_monitor'
        for node in ast.walk(monitor_resolver))
