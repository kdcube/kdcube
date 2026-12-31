# SPDX-License-Identifier: MIT

"""A key somebody still holds is worth nothing once its Card is withdrawn, and the key of another Card goes on working.

The whole chain with nothing of it stood in for: the server makes both keys at its token route, the real guard admits
them, the person withdraws one Card, and the very same keys are tried again. Needs a disposable Redis (REDIS_URL with
CONNECTION_HUB_TEST_DISPOSABLE_REDIS=1) and a disposable PostgreSQL (CONNECTION_HUB_TEST_POSTGRES_DSN).
"""

from __future__ import annotations

import os
import secrets
import uuid

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from connection_hub.delegated_credentials.cards.cache import DelegatedCardRuntimeCache
from connection_hub.delegated_credentials.cards.store import BundleStorageDelegatedCardStore
from connection_hub.delegated_credentials.oauth.authority_store import PostgresOAuthAuthorityStore
from connection_hub.delegated_credentials.oauth.pkce import make_s256_challenge
from connection_hub.delegated_credentials.oauth.store import GrantStore

from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth import surface_guard
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth import grants as oauth_grants
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.tests import helpers
from kdcube_ai_app.auth import bundle

pytestmark = pytest.mark.skipif(
    os.environ.get("CONNECTION_HUB_TEST_DISPOSABLE_REDIS") != "1" or not os.environ.get("REDIS_URL")
    or not os.environ.get("CONNECTION_HUB_TEST_POSTGRES_DSN"),
    reason="needs a disposable Redis and a disposable PostgreSQL",
)

GRANTOR, RESOURCE, BACK = "person-1", "http://testserver/guard", "http://127.0.0.1:9000/callback"
TOOL = {"name": "records_export", "label": "Export", "description": "Export.", "grants": ["records:read"]}
CONFIG = {
    "enabled": True, "issuer": "https://connector.example.test",
    "capabilities": [{"grant": "records:read", "label": "Read", "description": "Read.", "tools": [TOOL]}],
    "resources": [{"resource": RESOURCE, "grants": ["records:read"], "tools": [TOOL]}],
}


class _World:
    async def key(self, client_id):
        """The server makes the key itself: a consented code, exchanged at the token route."""
        verifier = secrets.token_urlsafe(48)
        code = await self.store.create_auth_code(
            client_id=client_id, redirect_uri=BACK, code_challenge=make_s256_challenge(verifier), sub=GRANTOR,
            scopes=["records:read"], operations=["records_export"], resource=RESOURCE,
            resource_grants={RESOURCE: ["records:read"]}, resource_operations={RESOURCE: ["records_export"]})
        answer = await self.http.post("/oauth/token", data={
            "grant_type": "authorization_code", "code": code, "redirect_uri": BACK, "client_id": client_id,
            "code_verifier": verifier})
        assert answer.status_code == 200, answer.json().get("error")
        return {**answer.json(), "client_id": client_id}

    async def use(self, key):
        answer = await self.http.post("/guard", headers={"Authorization": "Bearer " + key["access_token"]}, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "records_export", "arguments": {}}})
        return answer.status_code, answer.json()

    async def renew(self, key):
        answer = await self.http.post("/oauth/token", data={
            "grant_type": "refresh_token", "refresh_token": key["refresh_token"], "client_id": key["client_id"]})
        return answer.status_code, answer.json()


@pytest.fixture
async def world(monkeypatch, tmp_path):
    import asyncpg
    import redis.asyncio as redis_asyncio

    from kdcube_ai_app.apps.middleware import platform_auth

    made = _World()
    tenant, project = f"t{uuid.uuid4().hex[:10]}", "p"
    redis = redis_asyncio.from_url(os.environ["REDIS_URL"])
    pool = await asyncpg.create_pool(os.environ["CONNECTION_HUB_TEST_POSTGRES_DSN"], min_size=1, max_size=4)
    monkeypatch.setattr(platform_auth, "platform_authenticator_descriptor", lambda *_: {
        "provider": "bundle", "authority_id": "kdcube.platform"})
    authority = bundle.BundleSessionAuthority(tenant=tenant, project=project, redis=redis, secret=secrets.token_bytes(32))
    monkeypatch.setattr(authority, "_active_authority_store", lambda: None)   # its sessions stand in the Redis above
    for module in (bundle, oauth_grants):
        monkeypatch.setattr(module, "get_bundle_session_authority", lambda **_: authority, raising=False)
    monkeypatch.setattr(surface_guard, "oauth_tenant_project", lambda *_a, **_k: (tenant, project))
    await authority.register_user(sub=GRANTOR, roles=["kdcube:role:registered"], permissions=["records:read"])

    durable = PostgresOAuthAuthorityStore(pg_pool=pool, tenant=tenant, project=project)
    await durable.ensure_schema()
    made.store = GrantStore(redis, tenant=tenant, project=project, authority_store=durable)
    app = FastAPI()
    app.state.oauth_delegated_config = {**CONFIG, "tenant": tenant, "project": project}
    app.state.oauth_grant_store = made.store
    helpers.bind_delegated_catalog(
        app, {"delegated_credentials": {"oauth": CONFIG}}, cards=BundleStorageDelegatedCardStore(tmp_path))
    helpers.mount_test_oauth_adapter(app)
    helpers.bind_delegated_card_persistence(app, redis=redis, storage_root=tmp_path)
    await redis.set(DelegatedCardRuntimeCache(redis, tenant=tenant, project=project).projection_epoch_key(),
                    (await redis.info("server"))["run_id"])   # as after a start: the Cards in Redis are this run's

    @app.post("/guard")
    async def guard(request: Request):
        denial = await surface_guard.authorize_delegated_mcp_request(
            request=request, body=await request.body(), auth={
                "mode": "managed", "authority_id": "delegated_client", "selected_tool_grants": True,
                "tools": {"records_export": {"grants": ["records:read"]}}})
        return denial or JSONResponse({"ok": True})

    made.cards = app.state.automation_access_factory
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as made.http:
        yield made
    await pool.close()
    await redis.aclose()


ACCEPTED = (200, {"ok": True})


@pytest.mark.asyncio
async def test_a_key_is_refused_once_its_card_is_withdrawn_and_another_cards_key_is_not(world):
    withdrawn, kept = await world.key("agent-one"), await world.key("agent-two")
    assert withdrawn["access_id"] != kept["access_id"]
    assert await world.use(withdrawn) == ACCEPTED and await world.use(kept) == ACCEPTED

    done = await world.cards().revoke_access({"sub": GRANTOR}, access_id=withdrawn["access_id"])
    assert done["ok"] is True and done["removed"] is True

    status, answer = await world.use(withdrawn)
    assert status in (401, 403) and "ok" not in answer, (status, answer)
    status, answer = await world.renew(withdrawn)
    assert status == 400 and answer["error"] == "invalid_grant" and "access_token" not in answer
    assert await world.use(kept) == ACCEPTED
    assert (await world.renew(kept))[0] == 200


@pytest.mark.asyncio
async def test_the_card_alone_decides_even_where_the_keys_own_records_stay(world, monkeypatch):
    """As if the clean-up of the keys had failed: both keys still stand in the stores, and the Card refuses them."""
    withdrawn, kept = await world.key("agent-one"), await world.key("agent-two")
    assert await world.use(withdrawn) == ACCEPTED

    async def left_standing(*_args, **_kwargs):
        return False

    for name in ("revoke_refresh_token", "revoke_access_grant"):
        monkeypatch.setattr(world.store, name, left_standing)
    await world.cards().revoke_access({"sub": GRANTOR}, access_id=withdrawn["access_id"])
    assert await world.store.get_access_grant_record(withdrawn["access_token"])
    assert await world.store.validate_refresh_token(withdrawn["refresh_token"])

    status, answer = await world.use(withdrawn)
    assert status in (401, 403) and "ok" not in answer, (status, answer)
    status, answer = await world.renew(withdrawn)
    assert status == 400 and "access_token" not in answer
    assert await world.use(kept) == ACCEPTED
