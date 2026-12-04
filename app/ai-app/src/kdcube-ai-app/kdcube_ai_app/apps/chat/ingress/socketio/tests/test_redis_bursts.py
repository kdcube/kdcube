# SPDX-License-Identifier: MIT
"""Exercise real transport/registry lifecycle owners with occupied Redis slots."""
import asyncio
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from kdcube_ai_app.apps.chat.ingress.socketio.chat import SocketIOChatHandler
from kdcube_ai_app.apps.chat.ingress.socketio.live_lease import DataBusSocketLeases
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.live_sessions import DataBusLiveSession, DataBusLiveSessionRegistry
from kdcube_ai_app.infra.redis.factory import RedisClientFactory


class PooledCommands:
    def __init__(self, pool):
        self.connection_pool = pool
        self.full = asyncio.Event()
        self.release_commands = asyncio.Event()
        self.started = self.completed = 0
        self.peak = 0
        self.records = {}

    async def command(self, name, args):
        pool = self.connection_pool
        connection = await pool.get_connection()
        try:
            self.started += 1
            self.peak = max(self.peak, len(pool._in_use_connections))
            if self.started == 3:
                self.full.set()
            await self.release_commands.wait()
            if name == 'get':
                result = self.records.get(args[0])
            else:
                if 'data_bus.release_transport_lease.v1' in args[0]:
                    self.records.pop(args[2], None)
                result = 1
            self.completed += 1
            return result
        finally:
            await pool.release(connection)

    async def get(self, key):
        return await self.command('get', (key,))

    async def eval(self, *args):
        return await self.command('eval', args)


@asynccontextmanager
async def occupied_pool(monkeypatch):
    factory = RedisClientFactory()
    owner = factory.client(factory.request(
        'redis://localhost:6379/0', max_connections=20, shared=False,
    ))
    pool = owner.connection_pool

    async def connected(connection):
        pass

    monkeypatch.setattr(pool, 'ensure_connection', connected)
    # Model process subscriptions plus pre-existing in-flight commands. These
    # are explicit occupied slots, not a claim of 17 per-socket subscriptions.
    held = [await pool.get_connection() for _ in range(17)]
    commands = PooledCommands(pool)
    try:
        yield commands
    finally:
        commands.release_commands.set()
        for connection in held:
            await pool.release(connection)
        await owner.aclose()


@pytest.mark.parametrize('operation', ['connect', 'renew', 'disconnect'])
@pytest.mark.asyncio
async def test_four_socket_lifecycle_burst_with_occupied_pool(monkeypatch, operation, caplog):
    async with occupied_pool(monkeypatch) as redis:
        registry = DataBusLiveSessionRegistry(redis)
        sessions = [DataBusLiveSession('principal', f'session-{n}', f'socket-{n}', 2000000000, f'generation-{n}') for n in range(4)]
        leases = None
        if operation == 'disconnect':
            leases = DataBusSocketLeases(SimpleNamespace(eio=SimpleNamespace(ping_interval=25, ping_timeout=20)))
            handler = object.__new__(SocketIOChatHandler)
            handler.app = SimpleNamespace(state=SimpleNamespace(redis_async=redis))
            handler._comm = SimpleNamespace(release_session_channel=AsyncMock())
            handler._live_leases = leases
            handler._sid_to_session_id = {s.socket_id: s.session_id for s in sessions}
            handler._sid_to_tenant_project = {s.socket_id: {'tenant': 'tenant', 'project': 'project'} for s in sessions}
            for session in sessions:
                redis.records[registry._socket_key(session.socket_id)] = json.dumps({
                    'registration_id': session.registration_id, 'session_id': session.session_id,
                    'socket_id': session.socket_id, 'principal': session.principal,
                    'tenant': 'tenant', 'project': 'project', 'bundle_id': 'bundle',
                })
                await leases.start(registry=registry, session=session, tenant='tenant', project='project', bundle_id='bundle')
            await asyncio.sleep(0)  # all renewal tasks are sleeping, holding no slot
            operations = [handler._handle_disconnect(s.socket_id) for s in sessions]
        elif operation == 'renew':
            operations = [registry.renew(tenant='tenant', project='project', bundle_id='bundle', session=s) for s in sessions]
        else:
            operations = [registry.register(tenant='tenant', project='project', bundle_id='bundle', principal=s.principal,
                session_id=s.session_id, socket_id=s.socket_id, expires_at=s.expires_at) for s in sessions]
        tasks = [asyncio.create_task(item) for item in operations]
        try:
            await asyncio.wait_for(redis.full.wait(), timeout=1)
            await asyncio.sleep(0)  # the fourth operation must wait for a slot
            redis.release_commands.set()
            await asyncio.wait_for(asyncio.gather(*tasks), timeout=2)
            assert redis.completed == (12 if operation == 'disconnect' else 4)
            assert redis.peak == 20
            assert len(redis.connection_pool._in_use_connections) == 17
            assert 'cleanup unavailable' not in caplog.text
            assert 'Failed to unregister' not in caplog.text
            if leases is not None:
                assert not leases._tasks and not leases._sessions
                assert not handler._sid_to_session_id and not handler._sid_to_tenant_project
                assert handler._comm.release_session_channel.await_count == 4
        finally:
            redis.release_commands.set()
            await asyncio.gather(*tasks, return_exceptions=True)
            if leases is not None:
                await leases.stop_all()


@pytest.mark.asyncio
async def test_disconnect_relay_failure_is_consumed_and_redacted(caplog):
    handler = object.__new__(SocketIOChatHandler)
    handler.app = SimpleNamespace(state=SimpleNamespace(redis_async=None))
    handler._live_leases = None
    handler._sid_to_session_id = {'private-socket': 'private-session'}
    handler._sid_to_tenant_project = {'private-socket': {}}
    handler._comm = SimpleNamespace(release_session_channel=AsyncMock(side_effect=RuntimeError('private-payload')))
    await handler._handle_disconnect('private-socket')
    assert 'Socket disconnect relay cleanup failed error_type=RuntimeError' in caplog.text
    # The existing informational disconnect log carries its SID, so constrain
    # the redaction assertion to the failure diagnostic being introduced here.
    failure = next(record.message for record in caplog.records if 'relay cleanup failed' in record.message)
    assert 'private-' not in failure
    assert not handler._sid_to_session_id and not handler._sid_to_tenant_project
