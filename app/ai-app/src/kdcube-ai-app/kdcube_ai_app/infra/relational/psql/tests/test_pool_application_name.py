# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Every platform Postgres pool names itself on the server: ``application_name`` is ``kdcube-<component>-<site>``,
so ``pg_stat_activity`` shows each pool's connections against the engine's ``max_connections`` (W475)."""
from __future__ import annotations

import os

import asyncpg
import pytest

from kdcube_ai_app.infra.relational.psql import sdk_pools


def test_name_carries_component_and_site(monkeypatch):
    monkeypatch.setenv("GATEWAY_COMPONENT", "proc")
    assert sdk_pools.pool_application_name("gateway") == "kdcube-proc-gateway"
    monkeypatch.setenv("GATEWAY_COMPONENT", "chat-rest")
    assert sdk_pools.pool_application_name("session-authority") == "kdcube-ingress-session-authority"


def test_name_fits_postgres_limit(monkeypatch):
    monkeypatch.setenv("GATEWAY_COMPONENT", "proc")
    name = sdk_pools.pool_application_name("x" * 200)
    assert len(name.encode("utf-8")) == sdk_pools.APPLICATION_NAME_MAX
    assert name.startswith("kdcube-proc-x")


def test_callers_own_name_and_settings_are_kept(monkeypatch):
    monkeypatch.setenv("GATEWAY_COMPONENT", "proc")
    kwargs = {"server_settings": {"application_name": "mine", "search_path": "s"}}
    sdk_pools.with_application_name(kwargs, "gateway")
    assert kwargs["server_settings"] == {"application_name": "mine", "search_path": "s"}
    kwargs = {"server_settings": {"search_path": "s"}}
    sdk_pools.with_application_name(kwargs, "gateway")
    assert kwargs["server_settings"] == {"search_path": "s", "application_name": "kdcube-proc-gateway"}


@pytest.mark.asyncio
async def test_sdk_pool_passes_its_name(monkeypatch):
    monkeypatch.setenv("GATEWAY_COMPONENT", "proc")
    sdk_pools._reset_for_tests()
    created = []

    async def fake_create_pool(**kwargs):
        created.append(kwargs)
        return object()

    monkeypatch.setattr(sdk_pools.asyncpg, "create_pool", fake_create_pool)
    await sdk_pools.create_sdk_pool("memory-store", dsn="postgresql://unused")
    assert created[0]["server_settings"] == {"application_name": "kdcube-proc-sdk-memory-store"}
    sdk_pools._reset_for_tests()


@pytest.mark.asyncio
async def test_name_is_visible_in_pg_stat_activity(monkeypatch):
    """On a disposable database (``KDCUBE_TEST_POSTGRES_DSN``), never a running KDCube's."""
    dsn = os.environ.get("KDCUBE_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("KDCUBE_TEST_POSTGRES_DSN is not set")
    monkeypatch.setenv("GATEWAY_COMPONENT", "proc")
    sdk_pools._reset_for_tests()
    pool = await sdk_pools.create_sdk_pool("w475-visible", dsn=dsn)
    try:
        async with pool.acquire() as connection:
            names = await connection.fetch(
                "SELECT application_name FROM pg_stat_activity WHERE pid = pg_backend_pid()")
        assert [row["application_name"] for row in names] == ["kdcube-proc-sdk-w475-visible"]
    finally:
        await pool.close()
        sdk_pools._reset_for_tests()
