# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""
Tests for POST /oauth/token: authorization_code exchange (with PKCE) and
refresh_token rotation. A fake access-token minter is injected so these stay
unit tests independent of the platform-session authority.
"""
from __future__ import annotations

import os
import time
from functools import wraps

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.tests.helpers import (
    bind_delegated_card_persistence,
    mount_test_oauth_adapter,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.http import (
    routes as oauth_routes,
)
from connection_hub.delegated_credentials.oauth.authority import (
    DELEGATED_CLIENT_CREDENTIAL_KIND,
)
from connection_hub.delegated_credentials.live_grant import (
    AUTHORITY_UPDATE_REASONS,
    LiveGrantCardError,
)
from connection_hub.delegated_credentials.oauth.store import GrantStore
from connection_hub.authority_registry import (
    DELEGATED_CLIENT_AUTHENTICATOR_ID,
    DELEGATED_CLIENT_AUTHORITY_ID,
)
from connection_hub.delegated_credentials.oauth.pkce import make_s256_challenge
from connection_hub.delegated_credentials.oauth.authority_store import (
    RefreshTokenReuseDetected,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.tests.test_clients_and_store import FakeRedis
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.tests.helpers import enable_delegated_client
from connection_hub.delegated_credentials.cache_io import (
    encode_cache_value,
)
from connection_hub.delegated_credentials.cards.cache import (
    DelegatedCardRuntimeCache,
)
from connection_hub.delegated_credentials.cards.identity import (
    CARD_KIND_AUTOMATION,
)
from connection_hub.delegated_credentials.cards.model import (
    CardAuthority,
    NamedServiceSelection,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.cards.persistence import (
    DurableCardPersistence,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.cards.service import (
    CardCommitFailed,
    CardConflict,
)

VERIFIER = "code-verifier-" + "z" * 60
CHALLENGE = make_s256_challenge(VERIFIER)


async def _fake_minter(sub, scopes):
    return {"access_token": f"kst1.mock.{sub}", "expires_in": 3600}



def _card_key(access_id: str) -> str:
    return DelegatedCardRuntimeCache(None, tenant="home", project="demo").card_key(access_id)


def _seed_live_card(
    store,
    refresh_record,
    *,
    operations=("records_export",),
    resource_grants=None,
    resource_operations=None,
) -> str:
    """Establish the live card projection the refresh path reads.

    The precondition here is a live card, not a persistence layer, so the test
    states it directly.
    """
    credential = refresh_record.get("credential") or {}
    access_id = str(refresh_record["registry_access_id"])
    card_kind = str(
        refresh_record.get("card_kind") or CARD_KIND_AUTOMATION
    ).strip()
    resource = str(refresh_record.get("resource") or "") or "*"
    authority = CardAuthority(
        access_id=access_id,
        client_id=str(refresh_record.get("client_id") or ""),
        grantor_subject=str(refresh_record.get("sub") or ""),
        delegate_subject=str(credential.get("subject") or ""),
        source="oauth",
        card_kind=card_kind,
        card_revision=1,
        operations=tuple(operations),
        resource_grants=(
            resource_grants if resource_grants is not None else {resource: ("records:read",)}
        ),
        resource_operations=resource_operations or {},
        named_service_operations=NamedServiceSelection.unknown(),
        expires_at=int(time.time()) + 3600,
    )
    store.redis.values[_card_key(access_id)] = encode_cache_value(
        {
            "kind": "card",
            "card_revision": authority.card_revision,
            "authority": authority.to_dict(),
        }
    )
    return access_id


@pytest.fixture
def ctx(tmp_path):
    if not os.environ.get("REDIS_URL"):
        pytest.skip("REDIS_URL is not set; token issuance commits a delegated card")
    import redis.asyncio as redis_asyncio

    app = FastAPI()
    enable_delegated_client(app)
    mount_test_oauth_adapter(app)
    store = GrantStore(FakeRedis(), tenant="home", project="demo")
    app.state.oauth_grant_store = store
    app.state.oauth_mint_access_token = _fake_minter
    redis = redis_asyncio.from_url(os.environ["REDIS_URL"])
    bind_delegated_card_persistence(app, redis=redis, storage_root=tmp_path)
    # Entered as a context manager so every request in a test runs on the same
    # event loop: the Redis client the card persistence holds cannot survive a
    # per-request loop.
    with TestClient(app) as client:
        yield client, store


async def _seed_code(store, *, redirect_uri="http://127.0.0.1:9000/callback", client_id="claude"):
    return await store.create_auth_code(
        client_id=client_id, redirect_uri=redirect_uri, code_challenge=CHALLENGE,
        sub="google:admin@example.test", scopes=["records:read"], operations=["records_export"],
        identity_scope="grantor_identity_family",
    )


@pytest.mark.asyncio
async def test_access_token_grant_binds_consented_tools(ctx):
    client, store = ctx
    # Reviewer's scenario: admin unchecked the tool -> code carries no tools.
    code = await store.create_auth_code(
        client_id="claude", redirect_uri="http://127.0.0.1:9000/callback",
        code_challenge=CHALLENGE, sub="google:admin@example.test",
        scopes=["records:read"], operations=[],
        grantor_authority={
            "grantor_roles": ["kdcube:role:super-admin"],
            "grantor_permissions": ["kdcube:*:records:*;read"],
            "economics_budget_bypass": True,
        },
    )
    body = client.post("/oauth/token", data={
        "grant_type": "authorization_code", "code": code,
        "redirect_uri": "http://127.0.0.1:9000/callback", "client_id": "claude",
        "code_verifier": VERIFIER,
    }).json()
    # The issued access token's grant must reflect the (empty) consent, and the
    # refresh token must carry it so it survives rotation.
    assert await store.get_access_grant(body["access_token"]) == []
    grant_record = await store.get_access_grant_record(body["access_token"])
    assert grant_record["credential"]["schema"] == "kdcube.credential.v1"
    assert grant_record["credential"]["credential_kind"] == DELEGATED_CLIENT_CREDENTIAL_KIND
    assert grant_record["credential"]["issuer_authority_id"] == DELEGATED_CLIENT_AUTHORITY_ID
    assert grant_record["credential"]["issuer_authenticator_id"] == DELEGATED_CLIENT_AUTHENTICATOR_ID
    assert grant_record["credential"]["audience"] == "kdcube:delegated_client"
    assert grant_record["credential"]["attrs"]["identity_scope"] == "grantor"
    assert grant_record["resource_operations"] == {}
    assert "grantor_roles" not in grant_record["credential"]["attrs"]
    assert not {
        "grantor_roles", "grantor_permissions", "economics_budget_bypass",
    }.intersection(grant_record["grantor_authority"])
    refresh_record = await store.validate_refresh_token(body["refresh_token"])
    assert refresh_record["operations"] == []
    assert refresh_record["resource_operations"] == {}
    assert refresh_record["credential"]["issuer_authority_id"] == DELEGATED_CLIENT_AUTHORITY_ID
    assert not {
        "grantor_roles", "grantor_permissions", "economics_budget_bypass",
    }.intersection(refresh_record["grantor_authority"])


@pytest.mark.asyncio
async def test_authorization_code_exchange_succeeds(ctx):
    client, store = ctx
    code = await _seed_code(store)
    r = client.post("/oauth/token", data={
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": "http://127.0.0.1:9000/callback",
        "client_id": "claude",
        "code_verifier": VERIFIER,
    })
    assert r.status_code == 200
    body = r.json()
    assert body["access_token"] == "kst1.mock.google:admin@example.test"
    assert body["token_type"] == "Bearer"
    assert body["expires_in"] == 3600
    assert body["scope"] == "records:read"
    assert body["refresh_token"]
    refresh_record = await store.validate_refresh_token(body["refresh_token"])
    assert body["access_id"] == refresh_record["registry_access_id"]
    assert refresh_record["credential"]["subject"] == "integration:claude:google:admin@example.test"
    assert refresh_record["resource_operations"] == {"*": ["records_export"]}
    assert refresh_record["credential"]["attrs"]["resource_operations"] == {
        "*": ["records_export"]
    }
    assert refresh_record["identity_scope"] == "grantor_identity_family"
    assert refresh_record["credential"]["attrs"]["identity_scope"] == "grantor_identity_family"
    assert r.headers.get("Cache-Control") == "no-store"


@pytest.mark.asyncio
async def test_owner_connector_authority_survives_oauth_exchange_and_refresh(ctx):
    client, store = ctx
    proxy = "https://hub.example.test/mcp/remote_mcp_proxy"
    connector = "urn:connection-hub:remote-mcp:mcp_0123456789abcdef01234567"
    resource_grants = {
        proxy: ["external_mcp:use"],
        connector: ["external_mcp:use"],
    }
    resource_operations = {
        proxy: [],
        connector: ["records.search"],
    }
    code = await store.create_auth_code(
        client_id="openclaw",
        redirect_uri="http://127.0.0.1:9000/callback",
        code_challenge=CHALLENGE,
        sub="google:admin@example.test",
        scopes=["external_mcp:use"],
        operations=["records.search"],
        resource=proxy,
        resource_grants=resource_grants,
        resource_operations=resource_operations,
    )

    first = client.post("/oauth/token", data={
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": "http://127.0.0.1:9000/callback",
        "client_id": "openclaw",
        "code_verifier": VERIFIER,
    })

    assert first.status_code == 200
    first_body = first.json()
    first_access = await store.get_access_grant_record(first_body["access_token"])
    first_refresh = await store.validate_refresh_token(first_body["refresh_token"])
    assert first_access["resource_grants"] == resource_grants
    assert first_access["resource_operations"] == resource_operations
    assert first_refresh["resource_grants"] == resource_grants
    assert first_refresh["credential"]["attrs"]["resource_grants"] == resource_grants

    _seed_live_card(
        store,
        first_refresh,
        operations=("records.search",),
        resource_grants={key: tuple(value) for key, value in resource_grants.items()},
        resource_operations={
            key: tuple(value) for key, value in resource_operations.items()
        },
    )
    refreshed = client.post("/oauth/token", data={
        "grant_type": "refresh_token",
        "refresh_token": first_body["refresh_token"],
        "client_id": "openclaw",
    })

    assert refreshed.status_code == 200
    refreshed_body = refreshed.json()
    refreshed_access = await store.get_access_grant_record(
        refreshed_body["access_token"]
    )
    refreshed_record = await store.validate_refresh_token(
        refreshed_body["refresh_token"]
    )
    assert refreshed_access["resource_grants"] == resource_grants
    assert refreshed_access["resource_operations"] == resource_operations
    assert refreshed_record["resource_grants"] == resource_grants
    assert refreshed_record["resource_operations"] == resource_operations


@pytest.mark.asyncio
async def test_token_is_withheld_when_the_card_does_not_commit(ctx, monkeypatch):
    client, store = ctx
    code = await _seed_code(store)

    async def failing_persist(self, *args, **kwargs):
        raise CardCommitFailed("durable_commit_failed")

    monkeypatch.setattr(DurableCardPersistence, "persist", failing_persist)

    r = client.post("/oauth/token", data={
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": "http://127.0.0.1:9000/callback",
        "client_id": "claude",
        "code_verifier": VERIFIER,
    })

    assert r.status_code == 503
    assert r.json()["error"] == "temporarily_unavailable"
    # The code was consumed before the card commit was attempted, so the client
    # re-consents rather than retrying this exchange.
    replay = client.post("/oauth/token", data={
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": "http://127.0.0.1:9000/callback",
        "client_id": "claude",
        "code_verifier": VERIFIER,
    })
    assert replay.status_code == 400
    assert replay.json()["error"] == "invalid_grant"


@pytest.mark.asyncio
async def test_exchange_fails_on_bad_verifier(ctx):
    client, store = ctx
    code = await _seed_code(store)
    r = client.post("/oauth/token", data={
        "grant_type": "authorization_code", "code": code,
        "redirect_uri": "http://127.0.0.1:9000/callback", "client_id": "claude",
        "code_verifier": "the-wrong-verifier-" + "q" * 50,
    })
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_grant"


@pytest.mark.asyncio
async def test_exchange_fails_on_redirect_mismatch(ctx):
    client, store = ctx
    code = await _seed_code(store)
    r = client.post("/oauth/token", data={
        "grant_type": "authorization_code", "code": code,
        "redirect_uri": "http://127.0.0.1:1111/callback", "client_id": "claude",
        "code_verifier": VERIFIER,
    })
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_grant"


@pytest.mark.asyncio
async def test_code_cannot_be_replayed(ctx):
    client, store = ctx
    code = await _seed_code(store)
    common = {
        "grant_type": "authorization_code", "code": code,
        "redirect_uri": "http://127.0.0.1:9000/callback", "client_id": "claude",
        "code_verifier": VERIFIER,
    }
    assert client.post("/oauth/token", data=common).status_code == 200
    # second use of the same code must fail.
    assert client.post("/oauth/token", data=common).status_code == 400


def test_unknown_code_is_invalid_grant(ctx):
    client, _ = ctx
    r = client.post("/oauth/token", data={
        "grant_type": "authorization_code", "code": "nope",
        "redirect_uri": "http://127.0.0.1:9000/callback", "client_id": "claude",
        "code_verifier": VERIFIER,
    })
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_grant"


def test_unsupported_grant_type(ctx):
    client, _ = ctx
    r = client.post("/oauth/token", data={"grant_type": "password", "username": "x"})
    assert r.status_code == 400
    assert r.json()["error"] == "unsupported_grant_type"


@pytest.mark.asyncio
async def test_refresh_token_rotates_and_issues_new_access(ctx):
    client, store = ctx
    # First, get a refresh token via the code path.
    code = await _seed_code(store)
    first = client.post("/oauth/token", data={
        "grant_type": "authorization_code", "code": code,
        "redirect_uri": "http://127.0.0.1:9000/callback", "client_id": "claude",
        "code_verifier": VERIFIER,
    }).json()
    rt = first["refresh_token"]
    _seed_live_card(store, await store.validate_refresh_token(rt))

    r = client.post("/oauth/token", data={
        "grant_type": "refresh_token", "refresh_token": rt, "client_id": "claude",
    })
    assert r.status_code == 200
    body = r.json()
    assert body["access_token"] == "kst1.mock.google:admin@example.test"
    assert body["refresh_token"] and body["refresh_token"] != rt   # rotated
    refresh_record = await store.validate_refresh_token(body["refresh_token"])
    assert refresh_record["identity_scope"] == "grantor_identity_family"
    assert refresh_record["credential"]["attrs"]["identity_scope"] == "grantor_identity_family"
    assert refresh_record["resource_operations"] == {"*": ["records_export"]}

    # Old refresh token no longer works.
    again = client.post("/oauth/token", data={
        "grant_type": "refresh_token", "refresh_token": rt, "client_id": "claude",
    })
    assert again.status_code == 400


@pytest.mark.asyncio
async def test_refresh_card_failure_restores_held_token_and_retry_succeeds(
    ctx,
    monkeypatch,
):
    client, store = ctx
    code = await _seed_code(store)
    first = client.post("/oauth/token", data={
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": "http://127.0.0.1:9000/callback",
        "client_id": "claude",
        "code_verifier": VERIFIER,
    }).json()
    refresh_token = first["refresh_token"]
    _seed_live_card(store, await store.validate_refresh_token(refresh_token))
    original_persist = DurableCardPersistence.persist
    attempts = 0

    async def fail_once(self, *args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise CardCommitFailed("durable_commit_failed")
        return await original_persist(self, *args, **kwargs)

    monkeypatch.setattr(DurableCardPersistence, "persist", fail_once)
    request = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": "claude",
    }

    failed = client.post("/oauth/token", data=request)

    assert failed.status_code == 503
    assert failed.json()["error"] == "temporarily_unavailable"
    assert failed.json()["error_description"].endswith(
        "token issuance failed; the presented refresh token remains valid, "
        "retry with it"
    )
    assert failed.json()["refresh_token_restored"] is True
    assert failed.json()["cause"]["status"] == 503
    assert await store.validate_refresh_token(refresh_token) is not None

    retried = client.post("/oauth/token", data=request)

    assert retried.status_code == 200
    assert retried.json()["refresh_token"] != refresh_token
    assert await store.validate_refresh_token(refresh_token) is None
    assert await store.validate_refresh_token(
        retried.json()["refresh_token"]
    ) is not None


@pytest.mark.asyncio
async def test_refresh_refused_for_a_card_without_its_entry_door_is_not_a_retryable_503(
    ctx,
    monkeypatch,
):
    """Seen live: an editor Save emptied a connector Card's
    entry_resource, the Hub refused the next refresh with card_identity_entry_resource_missing, and
    the client was told 503 "the presented refresh token remains valid, retry with it" for good."""

    client, store = ctx
    code = await _seed_code(store)
    first = client.post("/oauth/token", data={
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": "http://127.0.0.1:9000/callback",
        "client_id": "claude",
        "code_verifier": VERIFIER,
    }).json()
    refresh_token = first["refresh_token"]
    _seed_live_card(store, await store.validate_refresh_token(refresh_token))

    async def identity_refused(self, *args, **kwargs):
        raise CardConflict("card_identity_entry_resource_missing")

    monkeypatch.setattr(DurableCardPersistence, "persist", identity_refused)
    response = client.post("/oauth/token", data={
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": "claude",
    })

    assert response.status_code == 400
    body = response.json()
    assert body["error"] == "invalid_grant"
    assert "card_identity_entry_resource_missing" in body["error_description"]
    assert "remains valid" not in body["error_description"]
    assert "refresh_token_restored" not in body


@pytest.mark.asyncio
async def test_refresh_issuance_exception_returns_named_503_and_restores_token(
    ctx,
    monkeypatch,
):
    client, store = ctx
    code = await _seed_code(store)
    first = client.post("/oauth/token", data={
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": "http://127.0.0.1:9000/callback",
        "client_id": "claude",
        "code_verifier": VERIFIER,
    }).json()
    refresh_token = first["refresh_token"]
    _seed_live_card(store, await store.validate_refresh_token(refresh_token))

    async def raise_issuance(*_args, **_kwargs):
        raise RuntimeError("issuance failed")

    monkeypatch.setattr(oauth_routes, "_issue_tokens", raise_issuance)
    response = client.post("/oauth/token", data={
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": "claude",
    })

    assert response.status_code == 503
    assert response.json() == {
        "error": "temporarily_unavailable",
        "error_description": (
            "token_issuance_raised: token issuance failed; the presented "
            "refresh token remains valid, retry with it"
        ),
        "refresh_token_restored": True,
        "cause": {"error": "token_issuance_raised", "status": 0},
    }
    assert await store.validate_refresh_token(refresh_token) is not None


@pytest.mark.asyncio
async def test_refresh_issuance_4xx_keeps_rotation_consumed(ctx, monkeypatch):
    client, store = ctx
    code = await _seed_code(store)
    first = client.post("/oauth/token", data={
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": "http://127.0.0.1:9000/callback",
        "client_id": "claude",
        "code_verifier": VERIFIER,
    }).json()
    refresh_token = first["refresh_token"]
    _seed_live_card(store, await store.validate_refresh_token(refresh_token))

    async def refuse_issuance(*_args, **_kwargs):
        return oauth_routes._token_error(
            "invalid_grant",
            "the current authority refused token issuance",
        )

    monkeypatch.setattr(oauth_routes, "_issue_tokens", refuse_issuance)
    response = client.post("/oauth/token", data={
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": "claude",
    })

    assert response.status_code == 400
    assert response.json()["error_description"] == (
        "the current authority refused token issuance"
    )
    assert await store.validate_refresh_token(refresh_token) is None


@pytest.mark.asyncio
async def test_refresh_issuance_names_unrestorable_rotation(ctx, monkeypatch):
    client, store = ctx
    code = await _seed_code(store)
    first = client.post("/oauth/token", data={
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": "http://127.0.0.1:9000/callback",
        "client_id": "claude",
        "code_verifier": VERIFIER,
    }).json()
    refresh_token = first["refresh_token"]
    _seed_live_card(store, await store.validate_refresh_token(refresh_token))

    async def fail_issuance(*_args, **_kwargs):
        return oauth_routes._token_error(
            "temporarily_unavailable",
            "the authority store is unavailable",
            status=503,
        )

    async def refuse_restore(*_args, **_kwargs):
        return False

    monkeypatch.setattr(oauth_routes, "_issue_tokens", fail_issuance)
    monkeypatch.setattr(store, "rollback_refresh_token_rotation", refuse_restore)
    response = client.post("/oauth/token", data={
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": "claude",
    })

    assert response.status_code == 503
    assert response.json() == {
        "error": "temporarily_unavailable",
        "error_description": (
            "temporarily_unavailable (the authority store is unavailable): "
            "token issuance failed; the refresh token could not be restored, "
            "authorize again"
        ),
        "refresh_token_restored": False,
        "cause": {"error": "temporarily_unavailable", "status": 503},
    }
    assert await store.validate_refresh_token(refresh_token) is None


@pytest.mark.asyncio
async def test_refresh_issuance_5xx_keeps_its_own_reason_and_retry_after(ctx, monkeypatch, caplog):
    """The named 503 used to replace a returned 5xx's own
    description, so a client read "issuance failed" and never why."""

    client, store = ctx
    code = await _seed_code(store)
    first = client.post("/oauth/token", data={
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": "http://127.0.0.1:9000/callback",
        "client_id": "claude",
        "code_verifier": VERIFIER,
    }).json()
    refresh_token = first["refresh_token"]
    _seed_live_card(store, await store.validate_refresh_token(refresh_token))

    async def cards_unavailable(*_args, **_kwargs):
        return oauth_routes._token_error(
            "delegated_cards_unavailable",
            "delegated card storage is unavailable",
            status=503,
            retry_after_seconds=30,
        )

    monkeypatch.setattr(oauth_routes, "_issue_tokens", cards_unavailable)
    with caplog.at_level("WARNING"):
        response = client.post("/oauth/token", data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": "claude",
        })

    assert response.status_code == 503
    assert (
        "refresh issuance failed after rotation reason=delegated_cards_unavailable "
        "status=503 restored=True client_id=claude"
    ) in caplog.text
    assert response.headers["retry-after"] == "30"
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["error"] == "temporarily_unavailable"
    assert body["error_description"] == (
        "delegated_cards_unavailable (delegated card storage is unavailable): "
        "token issuance failed; the presented refresh token remains valid, "
        "retry with it"
    )
    assert body["refresh_token_restored"] is True
    assert body["cause"] == {"error": "delegated_cards_unavailable", "status": 503}
    assert await store.validate_refresh_token(refresh_token) is not None


@pytest.mark.asyncio
async def test_refresh_rotation_race_reports_family_reuse(ctx, caplog):
    client, store = ctx
    code = await _seed_code(store)
    first = client.post("/oauth/token", data={
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": "http://127.0.0.1:9000/callback",
        "client_id": "claude",
        "code_verifier": VERIFIER,
    }).json()
    refresh_token = first["refresh_token"]
    _seed_live_card(store, await store.validate_refresh_token(refresh_token))

    @wraps(store.rotate_refresh_token)
    async def reuse_detected(*_args, **_kwargs):
        raise RefreshTokenReuseDetected("credential family revoked")

    store.rotate_refresh_token = reuse_detected
    with caplog.at_level("WARNING", logger="kdcube.connection_hub.oauth"):
        response = client.post("/oauth/token", data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": "claude",
        })

    assert response.status_code == 400
    assert response.json()["error_description"] == (
        "refresh token reuse detected; the credential family was revoked"
    )
    assert "refresh denied reason=refresh_token_reuse_detected" in caplog.text
    assert refresh_token not in caplog.text


@pytest.mark.asyncio
async def test_refresh_token_keeps_old_token_when_live_card_lookup_is_unavailable(ctx):
    client, store = ctx
    code = await _seed_code(store)
    first = client.post("/oauth/token", data={
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": "http://127.0.0.1:9000/callback",
        "client_id": "claude",
        "code_verifier": VERIFIER,
    }).json()
    refresh_token = first["refresh_token"]
    refresh_record = await store.validate_refresh_token(refresh_token)
    card_key = _card_key(_seed_live_card(store, refresh_record))
    original_get = store.redis.get

    async def failing_card_get(key):
        if key == card_key:
            raise RuntimeError("live card unavailable")
        return await original_get(key)

    store.redis.get = failing_card_get

    response = client.post("/oauth/token", data={
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": "claude",
    })

    assert response.status_code == 503
    assert response.json()["error"] == "temporarily_unavailable"
    assert await store.validate_refresh_token(refresh_token) is not None


@pytest.mark.asyncio
async def test_refresh_token_rejects_malformed_live_card_without_rotation(ctx):
    client, store = ctx
    code = await _seed_code(store)
    first = client.post("/oauth/token", data={
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": "http://127.0.0.1:9000/callback",
        "client_id": "claude",
        "code_verifier": VERIFIER,
    }).json()
    refresh_token = first["refresh_token"]
    refresh_record = await store.validate_refresh_token(refresh_token)
    store.redis.values[_card_key(refresh_record["registry_access_id"])] = "{"

    response = client.post("/oauth/token", data={
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": "claude",
    })

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_grant"
    assert await store.validate_refresh_token(refresh_token) is not None


@pytest.mark.asyncio
async def test_refresh_token_applies_effective_narrowing_without_rewriting_card(ctx):
    client, store = ctx
    recorded_cards = []
    record_calls = []
    service_factory = client.app.state.automation_access_factory

    class RecordingAutomationAccess:
        def __init__(self, service):
            self._service = service

        def __getattr__(self, name):
            return getattr(self._service, name)

        async def record_oauth_grant(self, **kwargs):
            record_calls.append(dict(kwargs))
            recorded = await self._service.record_oauth_grant(**kwargs)
            recorded_cards.append(recorded)
            return recorded

    client.app.state.automation_access_factory = lambda: RecordingAutomationAccess(
        service_factory()
    )
    application_policy = {
        "kdcube.application_operations": {
            "schema": "kdcube.application_operations.v1",
            "mode": "selected",
        }
    }
    code = await store.create_auth_code(
        client_id="claude",
        redirect_uri="http://127.0.0.1:9000/callback",
        code_challenge=CHALLENGE,
        sub="google:admin@example.test",
        scopes=["records:read"],
        operations=["records_export"],
        identity_scope="grantor_identity_family",
        properties=application_policy,
    )
    first = client.post("/oauth/token", data={
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": "http://127.0.0.1:9000/callback",
        "client_id": "claude",
        "code_verifier": VERIFIER,
    }).json()
    initial_card = recorded_cards[-1]
    assert initial_card.resource_operations == {"*": ("records_export",)}
    assert initial_card.properties == application_policy
    assert record_calls[-1]["properties"] == application_policy
    refresh_token = first["refresh_token"]
    refresh_record = await store.validate_refresh_token(refresh_token)
    resource = str(refresh_record.get("resource") or "") or "*"
    _seed_live_card(
        store, refresh_record, operations=(), resource_grants={resource: ()}
    )

    response = client.post("/oauth/token", data={
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": "claude",
    })

    assert response.status_code == 200
    body = response.json()
    assert body["scope"] == ""
    assert await store.get_access_grant(body["access_token"]) == []
    rotated = await store.validate_refresh_token(body["refresh_token"])
    assert rotated["operations"] == []
    assert rotated["scopes"] == []
    assert record_calls[-1]["operations"] is None
    assert record_calls[-1]["resource_grants"] is None
    assert record_calls[-1]["resource_operations"] is None
    assert record_calls[-1]["properties"] is None
    refreshed_card = recorded_cards[-1]
    assert refreshed_card.card_revision == initial_card.card_revision + 1
    assert refreshed_card.resource_operations == initial_card.resource_operations
    assert refreshed_card.resource_grants == initial_card.resource_grants
    assert refreshed_card.properties == initial_card.properties


def test_unknown_refresh_token_is_invalid_grant(ctx):
    client, _ = ctx
    r = client.post("/oauth/token", data={
        "grant_type": "refresh_token", "refresh_token": "bogus", "client_id": "claude",
    })
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_grant"


def test_refresh_token_reuse_revocation_is_named_for_the_client_and_log(
    ctx,
    caplog,
):
    client, store = ctx

    async def reuse_detected(_refresh_token):
        raise RefreshTokenReuseDetected("credential family revoked")

    store.get_refresh_token_state = reuse_detected
    with caplog.at_level("WARNING", logger="kdcube.connection_hub.oauth"):
        response = client.post("/oauth/token", data={
            "grant_type": "refresh_token",
            "refresh_token": "replayed-secret",
            "client_id": "claude",
        })

    assert response.status_code == 400
    assert response.json() == {
        "error": "invalid_grant",
        "error_description": (
            "refresh token reuse detected; the credential family was revoked"
        ),
    }
    assert "refresh denied reason=refresh_token_reuse_detected" in caplog.text
    assert "replayed-secret" not in caplog.text


def test_grant_store_outage_is_logged_and_returned_as_retryable_503(ctx, caplog):
    client, store = ctx

    async def unavailable_get(key):
        raise ConnectionError("redis unavailable")

    store.redis.get = unavailable_get
    with caplog.at_level("ERROR", logger="kdcube.connection_hub.oauth"):
        response = client.post("/oauth/token", data={
            "grant_type": "refresh_token",
            "refresh_token": "cannot-read",
            "client_id": "claude",
        })

    assert response.status_code == 503
    assert response.json() == {
        "error": "temporarily_unavailable",
        "error_description": "OAuth authorization state is temporarily unavailable",
    }
    assert "route=token operation=refresh_token.read" in caplog.text



@pytest.mark.asyncio
async def test_refresh_reads_a_missing_projection_through_to_the_durable_card(ctx):
    # 2026-09-21: the Card identity migration removed every moved Card's
    # projection and the token route, with no durable store, refused every
    # refresh as "delegated consent was revoked". It reads through now.
    import json
    from dataclasses import replace

    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.serving import (
        SERVING_RESOLVERS_ATTR,
    )

    client, store = ctx
    code = await _seed_code(store)
    first = client.post("/oauth/token", data={
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": "http://127.0.0.1:9000/callback",
        "client_id": "claude",
        "code_verifier": VERIFIER,
    }).json()
    refresh_token = first["refresh_token"]
    refresh_record = await store.validate_refresh_token(refresh_token)
    card_key = _card_key(_seed_live_card(store, refresh_record))
    durable = CardAuthority.from_mapping(
        json.loads(store.redis.values.pop(card_key))["authority"]
    )

    class _DurableCards:
        reads = 0

        async def read_current_authority(self, *, subject_hash, access_id):
            _DurableCards.reads += 1
            assert access_id == durable.access_id
            return object(), durable

    state = client.app.state
    setattr(
        state,
        SERVING_RESOLVERS_ATTR,
        replace(getattr(state, SERVING_RESOLVERS_ATTR), cards=_DurableCards()),
    )

    response = client.post("/oauth/token", data={
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": "claude",
    })

    assert response.status_code == 200, response.json()
    assert response.json()["refresh_token"] != refresh_token
    assert _DurableCards.reads == 1


def test_every_refused_refresh_names_its_reason(ctx, caplog):
    client, _ = ctx
    with caplog.at_level("WARNING", logger="kdcube.connection_hub.oauth"):
        response = client.post("/oauth/token", data={
            "grant_type": "refresh_token", "refresh_token": "bogus", "client_id": "claude",
        })

    assert response.status_code == 400
    assert "refresh denied reason=refresh_token_unknown client_id=claude" in caplog.text
    assert "bogus" not in caplog.text



async def _refresh_with_live_grant(ctx, monkeypatch, resolve):
    """One refresh of a fresh family whose live Card check is ``resolve``."""

    client, store = ctx
    code = await _seed_code(store)
    first = client.post("/oauth/token", data={
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": "http://127.0.0.1:9000/callback",
        "client_id": "claude",
        "code_verifier": VERIFIER,
    }).json()
    refresh_token = first["refresh_token"]
    monkeypatch.setattr(oauth_routes, "resolve_live_grant_card", resolve)
    response = client.post("/oauth/token", data={
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": "claude",
    })
    return response, await store.validate_refresh_token(refresh_token)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason",
    sorted(AUTHORITY_UPDATE_REASONS | {"card_version_effects_pending", "control_card_dependency_changed"}),
)
async def test_a_card_being_changed_is_a_retryable_503_that_keeps_the_token(ctx, monkeypatch, reason):
    # 2026-09-21 and 2026-12-22: a temporary state answered 400 invalid_grant,
    # so the client took its channel as refused for good.
    async def being_changed(*_args, **_kwargs):
        raise LiveGrantCardError(reason)

    response, kept = await _refresh_with_live_grant(ctx, monkeypatch, being_changed)

    assert response.status_code == 503
    assert response.json()["error"] == "temporarily_unavailable"
    assert int(response.headers["Retry-After"]) > 0
    assert kept is not None


@pytest.mark.asyncio
async def test_a_revoked_card_and_a_mismatched_card_stay_final(ctx, monkeypatch):
    async def revoked(*_args, **_kwargs):
        return None

    async def mismatched(*_args, **_kwargs):
        raise LiveGrantCardError("client_id_mismatch")

    for resolve in (revoked, mismatched):
        response, _ = await _refresh_with_live_grant(ctx, monkeypatch, resolve)
        assert response.status_code == 400
        assert response.json()["error"] == "invalid_grant"
        assert "Retry-After" not in response.headers


@pytest.mark.asyncio
async def test_refresh_passes_a_retry_fingerprint_only_when_the_client_sends_an_attempt(ctx, caplog):
    """The attempt id reaches the store as a fingerprint of this client, resource and scope."""

    from connection_hub.delegated_credentials.oauth.authority_store import (
        refresh_request_fingerprint,
    )

    client, store = ctx
    code = await _seed_code(store)
    first = client.post("/oauth/token", data={
        "grant_type": "authorization_code", "code": code,
        "redirect_uri": "http://127.0.0.1:9000/callback", "client_id": "claude",
        "code_verifier": VERIFIER,
    }).json()
    refresh_token = first["refresh_token"]
    _seed_live_card(store, await store.validate_refresh_token(refresh_token))

    seen: list[tuple[str, dict]] = []
    original_state = store.get_refresh_token_state
    original_rotate = store.rotate_refresh_token

    async def recording_state(token, **kwargs):
        seen.append(("state", dict(kwargs)))
        return await original_state(token)

    @wraps(original_rotate)
    async def recording_rotate(token, **kwargs):
        seen.append(("rotate", {k: v for k, v in kwargs.items() if k == "refresh_request_fingerprint"}))
        kwargs.pop("refresh_request_fingerprint", None)
        return await original_rotate(token, **kwargs)

    store.get_refresh_token_state = recording_state
    store.rotate_refresh_token = recording_rotate
    attempt = "attempt-" + "e" * 40
    with caplog.at_level("DEBUG"):
        response = client.post("/oauth/token", data={
            "grant_type": "refresh_token", "refresh_token": refresh_token,
            "client_id": "claude", "refresh_attempt": attempt,
        })
    assert response.status_code == 200
    expected = refresh_request_fingerprint(
        refresh_attempt=attempt, client_id="claude", resource="", scope="",
    )
    assert seen == [
        ("state", {"refresh_request_fingerprint": expected}),
        ("rotate", {"refresh_request_fingerprint": expected}),
    ]
    assert attempt not in caplog.text

    # A client that sends no attempt calls the store exactly as before.
    renewed = response.json()["refresh_token"]
    _seed_live_card(store, await store.validate_refresh_token(renewed))
    seen.clear()
    again = client.post("/oauth/token", data={
        "grant_type": "refresh_token", "refresh_token": renewed, "client_id": "claude",
    })
    assert again.status_code == 200
    assert seen == [("state", {}), ("rotate", {})]


@pytest.mark.asyncio
async def test_a_renewal_is_counted_on_its_card_and_a_refused_one_on_the_visitor(ctx, monkeypatch):
    """Many computers renew behind one network address: a visitor's budget is only for what proves nothing."""
    client, store = ctx
    counted = []

    async def on_card(_request, access_id="", **_kwargs):
        counted.append(access_id)

    async def on_visitor(_request):
        counted.append("visitor")

    monkeypatch.setattr(oauth_routes, "count_on_card", on_card)
    monkeypatch.setattr(oauth_routes, "count_on_visitor", on_visitor)
    first = client.post("/oauth/token", data={
        "grant_type": "authorization_code", "code": await _seed_code(store),
        "redirect_uri": "http://127.0.0.1:9000/callback", "client_id": "claude", "code_verifier": VERIFIER,
    }).json()
    assert counted == ["visitor"]

    counted.clear()
    card = _seed_live_card(store, await store.validate_refresh_token(first["refresh_token"]))
    renewal = {"grant_type": "refresh_token", "refresh_token": first["refresh_token"], "client_id": "claude"}
    assert client.post("/oauth/token", data=renewal).status_code == 200
    assert counted == [card]

    counted.clear()
    assert client.post("/oauth/token", data={**renewal, "refresh_token": "made-up"}).status_code == 400
    assert counted == ["visitor"]
