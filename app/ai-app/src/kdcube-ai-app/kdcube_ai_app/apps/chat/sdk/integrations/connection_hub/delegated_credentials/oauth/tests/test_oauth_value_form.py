# SPDX-License-Identifier: MIT
"""The OAuth addresses check the form of a value first: the answer is the one for an unknown value.

Through the real addresses, with each kind of store: Redis (KDCUBE_TEST_REDIS_URL), and PostgreSQL
beside it (KDCUBE_TEST_POSTGRES_DSN).
"""

from __future__ import annotations

import logging
import os
import uuid

import httpx
import pytest
from fastapi import FastAPI

from connection_hub.delegated_credentials.oauth.authority_store import PostgresOAuthAuthorityStore
from connection_hub.delegated_credentials.oauth.store import GrantStore
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.http import routes
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.tests.helpers import (
    enable_delegated_client,
    mount_test_oauth_adapter,
)

CALLBACK = "http://127.0.0.1:3000/callback"
CODE_GRANT = {"grant_type": "authorization_code", "redirect_uri": CALLBACK, "code_verifier": "v" * 43}
DEVICE_GRANT = {"grant_type": "urn:ietf:params:oauth:grant-type:device_code"}


class _Counted:
    """The store of the deployment, with the names of the client calls it was asked."""

    def __init__(self, store):
        self._store, self.asked = store, []

    def __getattr__(self, name):
        if name in {"get_client_record", "register_client"}:
            self.asked.append(name)
        return getattr(self._store, name)


@pytest.fixture(params=["redis", "postgresql"])
async def hub(request):
    import redis.asyncio as aioredis

    redis_url, dsn = os.environ.get("KDCUBE_TEST_REDIS_URL"), os.environ.get("KDCUBE_TEST_POSTGRES_DSN")
    if not redis_url or (request.param == "postgresql" and not dsn):
        pytest.skip("requires a disposable Redis, and PostgreSQL for its own case")
    project = f"form{uuid.uuid4().hex[:12]}"
    redis, pool, authority = aioredis.from_url(redis_url), None, None
    if request.param == "postgresql":
        import asyncpg

        pool = await asyncpg.create_pool(dsn, min_size=1, max_size=2)
        authority = PostgresOAuthAuthorityStore(pg_pool=pool, tenant="t", project=project)
        await authority.ensure_schema()
    app = FastAPI()
    enable_delegated_client(app)
    mount_test_oauth_adapter(app)
    app.state.oauth_grant_store = _Counted(GrantStore(redis, "t", project, authority_store=authority))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://connector.example.test"
    ) as client:
        client.asked = app.state.oauth_grant_store.asked
        yield client
    if pool is not None:
        await pool.execute(f'DROP SCHEMA IF EXISTS "{authority.schema}" CASCADE')
        await pool.close()
    await redis.aclose()


def _authorize(client, client_id):
    return client.get("/oauth/authorize", params={
        "client_id": client_id, "redirect_uri": CALLBACK, "response_type": "code", "state": "s"})


CLIENT_CALLS = {
    "authorize": _authorize,
    "consent": lambda client, value: client.post("/oauth/authorize/consent", data={
        "client_id": value, "redirect_uri": CALLBACK, "response_type": "code"}),
    "device": lambda client, value: client.post("/oauth/device_authorization", data={"client_id": value}),
}
GRANT_CALLS = {
    "code": lambda client, value: client.post(
        "/oauth/token", data={**CODE_GRANT, "client_id": "dcr-a", "code": value}),
    "client of a code": lambda client, value: client.post(
        "/oauth/token", data={**CODE_GRANT, "client_id": value, "code": "c"}),
    "device code": lambda client, value: client.post(
        "/oauth/token", data={**DEVICE_GRANT, "client_id": "dcr-a", "device_code": value}),
    "client of a device code": lambda client, value: client.post(
        "/oauth/token", data={**DEVICE_GRANT, "client_id": value, "device_code": "d" * 43}),
    "refresh token": lambda client, value: client.post(
        "/oauth/token", data={"grant_type": "refresh_token", "client_id": "dcr-a", "refresh_token": value}),
    "client of a refresh token": lambda client, value: client.post(
        "/oauth/token", data={"grant_type": "refresh_token", "client_id": value, "refresh_token": "r"}),
    "revoke": lambda client, value: client.post("/oauth/revoke", data={"token": value, "client_id": value}),
}


def _tracebacks(caplog):
    return [record for record in caplog.records if record.exc_info]


@pytest.mark.parametrize("name", CLIENT_CALLS)
async def test_a_client_id_of_another_form_is_an_unknown_client(hub, caplog, name):
    unknown = await CLIENT_CALLS[name](hub, "dcr-unknown")
    assert unknown.status_code == 400 and hub.asked == ["get_client_record"]
    hub.asked.clear()
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=routes.LOGGER.name):
        answer = await CLIENT_CALLS[name](hub, "dcr-\x00abc")
    assert (answer.status_code, answer.json()) == (unknown.status_code, unknown.json())
    assert "location" not in answer.headers
    assert hub.asked == [] and _tracebacks(caplog) == []


@pytest.mark.parametrize("name", GRANT_CALLS)
async def test_a_code_or_token_of_another_form_is_an_unknown_one(hub, caplog, name):
    unknown = await GRANT_CALLS[name](hub, "unknown")
    caplog.clear()
    answer = await GRANT_CALLS[name](hub, "unknown\x00abc")
    assert unknown.status_code == (200 if name == "revoke" else 400)
    assert (answer.status_code, answer.json()) == (unknown.status_code, unknown.json())
    assert _tracebacks(caplog) == []


@pytest.mark.parametrize("part", [
    {"client_name": "Shop\x00"}, {"contacts": ["a", {"b\x00": "c"}]}, {"redirect_uris": [CALLBACK + "\x00"]},
])
async def test_a_registration_of_another_form_is_refused(hub, caplog, part):
    answer = await hub.post("/oauth/register", json={"client_name": "Shop", "redirect_uris": [CALLBACK], **part})
    assert answer.status_code == 400
    assert answer.json()["error"] in {"invalid_client_metadata", "invalid_redirect_uri"}
    assert hub.asked == [] and _tracebacks(caplog) == []


async def test_a_real_client_registers_and_is_known(hub):
    answer = await hub.post("/oauth/register", json={"client_name": "Shop \\u0000 – Zoë", "redirect_uris": [CALLBACK]})
    assert answer.status_code == 201 and answer.json()["client_name"] == "Shop \\u0000 – Zoë"
    known = await _authorize(hub, answer.json()["client_id"])
    assert known.status_code == 302
