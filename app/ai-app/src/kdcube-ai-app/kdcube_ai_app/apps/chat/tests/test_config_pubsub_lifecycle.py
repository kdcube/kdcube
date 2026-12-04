# SPDX-License-Identifier: MIT
"""Finite-pool outage regressions against the real service listener loops."""
import asyncio
from types import SimpleNamespace

import pytest

from kdcube_ai_app.infra.gateway import config as gateway_config


@pytest.mark.parametrize("listener", ["gateway", "processor", "site_catalog"])
@pytest.mark.asyncio
async def test_failed_unsubscribe_on_reconnect_does_not_exhaust_the_command_pool(monkeypatch, listener):
    from redis.asyncio import ConnectionPool
    from redis.exceptions import ConnectionError as RedisConnectionError

    pool = ConnectionPool(max_connections=2)

    async def connected(connection):
        # Exercise redis-py's real pool bookkeeping without a Redis server.
        pass

    monkeypatch.setattr(pool, "ensure_connection", connected)
    stop = asyncio.Event()
    subscriptions = []
    peak_in_use = 0

    class FailedTransport:
        connection = None
        closed = False

        async def subscribe(self, *channels):
            nonlocal peak_in_use
            self.connection = await pool.get_connection()
            peak_in_use = max(peak_in_use, len(pool._in_use_connections))

        async def get_message(self, **kwargs):
            raise RedisConnectionError("synthetic transport outage")

        async def unsubscribe(self, *channels):
            raise RedisConnectionError("unsubscribe also fails during the outage")

        async def aclose(self):
            if self.connection is not None:
                await pool.release(self.connection)
                self.connection = None
            self.closed = True

        close = aclose  # The pre-fix listeners use redis-py's legacy alias.

    class Client:
        _kdcube_shared = True

        def pubsub(self):
            transport = FailedTransport()
            subscriptions.append(transport)
            if len(subscriptions) == 6:
                stop.set()
            return transport

    original_sleep = asyncio.sleep

    async def retry_now(seconds):
        await original_sleep(0)

    client = Client()
    monkeypatch.setattr(gateway_config, "get_async_redis_client", lambda *args, **kwargs: client)
    monkeypatch.setattr(gateway_config.asyncio, "sleep", retry_now)
    try:
        if listener == "gateway":
            operation = gateway_config.subscribe_gateway_config_updates(
                gateway_adapter=SimpleNamespace(), tenant="tenant-a", project="project-a",
                redis_url="redis://example", stop_event=stop,
            )
        elif listener == "site_catalog":
            from kdcube_ai_app.apps.chat.sdk.solutions.sites import runtime as sites

            async def no_catalog(*args, **kwargs):
                return None

            monkeypatch.setattr(sites, "load_application_site_catalog", no_catalog)
            operation = sites.subscribe_application_site_catalog_updates(
                client, tenant="tenant-a", project="project-a",
                runtime=SimpleNamespace(), stop_event=stop,
            )
        else:
            from kdcube_ai_app.apps.chat.tests.test_processor import _build_processor
            from kdcube_ai_app.apps.chat.sdk import config as sdk_config
            from kdcube_ai_app.infra.plugin import bundle_store, bundle_registry

            processor = _build_processor(client)
            processor._stop_event = stop

            async def no_reset(*args, **kwargs):
                pass

            async def empty_registry(*args, **kwargs):
                return SimpleNamespace(bundles={}, default_bundle_id=None)

            monkeypatch.setattr(sdk_config, "get_settings", lambda: SimpleNamespace(
                TENANT="tenant-a", PROJECT="project-a",
            ))
            monkeypatch.setattr(bundle_store, "load_registry", empty_registry)
            monkeypatch.setattr(bundle_registry, "set_registry_async", no_reset)
            monkeypatch.setattr(processor, "_reset_shared_async_pool", no_reset)
            operation = processor._config_listener_loop()
        await asyncio.wait_for(operation, timeout=3)
        # Before the fix, failed UNSUBSCRIBE skips close twice and this borrow
        # raises redis.exceptions.ConnectionError("Too many connections").
        command_connection = await pool.get_connection()
        await pool.release(command_connection)
        assert not pool._in_use_connections
        assert peak_in_use == 1
        assert all(transport.closed for transport in subscriptions)
    finally:
        await pool.disconnect()
