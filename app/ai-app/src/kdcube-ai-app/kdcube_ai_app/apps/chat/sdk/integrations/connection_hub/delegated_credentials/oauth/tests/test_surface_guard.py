# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

from __future__ import annotations

import dataclasses
import json
import re
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from starlette.requests import Request as StarletteRequest

from kdcube_ai_app.apps.chat.sdk.application_operations import (
    APPLICATION_OPERATION_POLICY_PROPERTY,
    APPLICATION_OPERATION_POLICY_SCHEMA_V2,
    application_operation_policy,
    application_operation_ref,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth import (
    surface_guard,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.current_grantor import (
    CurrentGrantorAuthority,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.tests.helpers import (
    bind_delegated_catalog,
)
from connection_hub.delegated_credentials.oauth.store import (
    GrantStoreUnavailable,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.automation_access import (
    ACCESS_SOURCE_OAUTH,
    AutomationAccessRecord,
    card_authority_from_record,
)
from connection_hub.delegated_credentials.cache_io import (
    encode_cache_value,
)
from connection_hub.delegated_credentials.cards.cache import (
    DelegatedCardRuntimeCache,
)
from connection_hub.delegated_credentials.cards.identity import (
    CARD_KIND_AUTOMATION,
    CARD_KIND_CONTROL,
)

from connection_hub.delegated_credentials.cards.model import (
    CARD_STATE_REVOKED,
    CardAuthority,
    ControlCardBinding,
    NamedServiceSelection,
)
from connection_hub.delegated_credentials.controls.snapshot import (
    materialize_control_snapshot,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.cards.service import (
    replace_state,
)
from connection_hub.delegated_credentials.cards.store import (
    BundleStorageDelegatedCardStore,
    subject_hash_for,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.serving import (
    SERVING_RESOLVERS_ATTR,
)
from connection_hub.delegated_credentials.cards.cache import DelegatedCardRuntimeCache as _CardCache
from connection_hub.delegated_credentials.cards.reconcile import CardProjectionEpochGate


@pytest.fixture(autouse=True)
def _projections_swept(monkeypatch):
    """This Redis run's Card projections are already swept against durable
    state, as after startup (cards/reconcile.py). The fake Redis has no run_id."""

    async def _ready(self):
        return True

    async def _read_in_current_run(self, access_id, *, call_of=""):
        return True, await self.read(access_id)

    async def _nobody_is_held(self, subject_hash):
        return False

    monkeypatch.setattr(CardProjectionEpochGate, "is_ready", _ready)
    monkeypatch.setattr(_CardCache, "grantor_is_held", _nobody_is_held)
    monkeypatch.setattr(
        _CardCache, "read_in_current_run", _read_in_current_run
    )


GUARD_RESOURCE = "http://testserver/guard"

# The catalog generation these tests enforce against. Drift cases trim it.
GUARD_CONNECTIONS = {
    "delegated_credentials": {
        "oauth": {
            "enabled": True,
            "resources": [
                {
                    "resource": GUARD_RESOURCE,
                    "grants": [
                        "records:read",
                        "records:write",
                        "memories:read",
                        "memories:write",
                    ],
                    "tools": {
                        "records_export": {"grants": ["records:read"]},
                        "records_update": {"grants": ["records:write"]},
                        "memory_search": {"grants": ["memories:read"]},
                        "memory_delete": {"grants": ["memories:write"]},
                    },
                },
            ],
        },
    },
}


def _connections_with_admin_wildcard(*, keep_guard_resource: bool = True) -> dict:
    """The catalog shape the guard suite could not express before.

    A deployment that declares the all-resource administrator row alongside its
    specific rows. Withdrawing a specific row then leaves a row that matches
    every URL, which is exactly the state that must still deny.
    """
    import copy as _copy

    trimmed = _copy.deepcopy(GUARD_CONNECTIONS)
    resources = trimmed["delegated_credentials"]["oauth"]["resources"]
    if not keep_guard_resource:
        resources.clear()
    resources.append(
        {
            "resource": "*",
            "label": "All platform and application APIs",
            "admin_only": True,
            "grants": ["kdcube:role:super-admin"],
        }
    )
    return trimmed


def _connections_without(*, tool: str = "", claim: str = "", resource: bool = True) -> dict:
    import copy as _copy

    trimmed = _copy.deepcopy(GUARD_CONNECTIONS)
    resources = trimmed["delegated_credentials"]["oauth"]["resources"]
    if not resource:
        resources.clear()
        return trimmed
    if tool:
        resources[0]["tools"].pop(tool, None)
    if claim:
        resources[0]["grants"] = [
            grant for grant in resources[0]["grants"] if grant != claim
        ]
    return trimmed


def _card_key(access_id: str) -> str:
    return DelegatedCardRuntimeCache(None, tenant="home", project="demo").card_key(access_id)


class _GrantStore:
    def __init__(self, record=None, redis=None):
        self.record = record
        self.redis = redis

    async def get_access_grant_record(self, access_token: str):
        if isinstance(self.record, Exception):
            raise self.record
        return self.record


_REDIS_MUTATING_METHODS = {
    "decr",
    "delete",
    "eval",
    "evalsha",
    "expire",
    "hdel",
    "hincrby",
    "hset",
    "incr",
    "lpush",
    "mset",
    "pexpire",
    "psetex",
    "rename",
    "rpush",
    "sadd",
    "set",
    "setex",
    "srem",
    "unlink",
    "zadd",
    "zrem",
}


_WRITING_SCRIPT = re.compile(r"""redis\.p?call\(\s*['"](?!(?:M?GET|HM?GET|EXISTS|P?TTL)['"])""", re.IGNORECASE)


class _RedisPipeline:
    def __init__(self, redis: "_Redis") -> None:
        self._redis = redis

    def __getattr__(self, name: str):
        if name not in _REDIS_MUTATING_METHODS:
            raise AttributeError(name)

        def _mutation(*args, **_kwargs):
            # A script that only reads is not a write; Redis runs both through EVAL.
            if name != "eval" or _WRITING_SCRIPT.search(str(args[0])):
                self._redis.write_count += 1
            return self

        return _mutation

    async def execute(self):
        return []


class _Redis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.fail_get = False
        self.read_count = 0
        self.write_count = 0

    async def get(self, key: str):
        self.read_count += 1
        if self.fail_get:
            raise RuntimeError("redis unavailable")
        return self.values.get(key)

    async def set(self, key: str, value: str, **_kwargs):
        self.write_count += 1
        self.values[key] = value
        return True

    async def delete(self, *keys: str):
        self.write_count += 1
        return sum(self.values.pop(key, None) is not None for key in keys)

    def pipeline(self, *_args, **_kwargs):
        return _RedisPipeline(self)

    def __getattr__(self, name: str):
        if name not in _REDIS_MUTATING_METHODS:
            raise AttributeError(name)

        async def _mutation(*_args, **_kwargs):
            self.write_count += 1
            return True

        return _mutation


def _authority(
    scopes=None,
    *,
    resource=GUARD_RESOURCE,
    grantor_subject="a1b2c3d4-5e6f-7a8b-9c0d-1e2f3a4b5c6d",
    identity_scope="grantor",
    subject="",
):
    subject = subject or f"integration:claude:{grantor_subject}"
    return {
        "schema": "kdcube.credential.v1",
        "credential_kind": "delegated_client_access",
        "issuer_authority_id": "delegated_client",
        "issuer_authenticator_id": "delegated_client.bearer",
        "subject": subject,
        "audience": "kdcube:delegated_client",
        "attrs": {
            "scopes": list(scopes or ["records:read"]),
            "resource_grants": {
                resource: list(scopes or ["records:read"]),
            },
            "grantor_subject": grantor_subject,
            "client_id": "claude",
            "identity_scope": identity_scope,
        },
    }


def _memory_authority():
    return _authority(scopes=["memories:read"])


def _rpc_tool_call(name="records_export", rpc_id=1):
    return {
        "jsonrpc": "2.0",
        "id": rpc_id,
        "method": "tools/call",
        "params": {"name": name, "arguments": {}},
    }


def test_mcp_auth_mode_keeps_bundle_owned_header_metadata_unmanaged():
    auth = {"header_name": "X-Knowledge-MCP-Token"}

    assert surface_guard.mcp_auth_mode(auth) == ""
    assert surface_guard.managed_mcp_auth_policy(auth) is None


def test_managed_policy_parses_per_tool_grants():
    policy = surface_guard.managed_mcp_auth_policy({
        "mode": "managed",
        "authority_id": "delegated_client",
        "tools": {
            "records_export": {
                "grants": ["records:read"],
            },
        },
    })

    assert policy is not None
    assert policy.authority_id == "delegated_client"
    assert policy.tool_policies is not None
    assert policy.tool_policies["records_export"].grants == ("records:read",)


def test_delegated_proxy_policy_is_explicit_and_has_no_tool_policy():
    policy = surface_guard.delegated_proxy_auth_policy({
        "mode": "delegated_proxy",
        "authority_id": "delegated_client",
        "roles": ["kdcube:role:delegated-client"],
    })

    assert policy is not None
    assert policy.authority_id == "delegated_client"
    assert policy.roles == ("kdcube:role:delegated-client",)


def test_extract_mcp_tool_calls_returns_the_singular_supported_call():
    calls = surface_guard.extract_mcp_tool_calls(
        b'{"jsonrpc":"2.0","id":2,"method":"tools/call",'
        b'"params":{"name":"records_export"}}'
    )

    assert calls == [(2, "records_export")]


def test_managed_mcp_transport_rejects_json_rpc_batches(monkeypatch):
    client = _client(
        monkeypatch,
        grant_record={
            "operations": ["records_export"],
            "credential": _authority(),
        },
    )

    response = client.post(
        "/guard",
        json=[_rpc_tool_call(rpc_id=1), _rpc_tool_call(rpc_id=2)],
        headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 400
    assert response.json() == {
        "error": "invalid_request",
        "error_description": "JSON-RPC batch requests are not supported by this MCP transport",
    }


def _native_grantor(monkeypatch, roles):
    """Explicit current authority fixture, independent of captured grant facts."""
    if roles is None:
        return
    from kdcube_ai_app.apps.chat.sdk.identity_authority import NativePlatformIdentity
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth import current_grantor

    async def resolve(**kwargs):
        return NativePlatformIdentity(
            authority_id="kdcube.platform", user_id=kwargs["platform_user_id"],
            roles=tuple(roles), permissions=("records:read",),
            source="bundle_session_native_user", updated_at=100,
        )

    monkeypatch.setattr(current_grantor, "resolve_native_platform_identity", resolve)


def _admitted_grantor(request, roles):
    """Supply the typed host fact required by synchronous projection readers."""
    delegated = request.state.delegated_credential
    credential = delegated["credential"]
    grant = delegated["grant_record"]
    request.state._delegated_current_grantor_authority = CurrentGrantorAuthority(
        tenant="home", project="demo",
        subject=credential["attrs"]["grantor_subject"],
        source_authority=credential["issuer_authority_id"],
        actor=credential["subject"], target_authority="kdcube.platform",
        edge_id=grant.get("registry_access_id", ""),
        edge_revision=grant.get("card_revision", 0),
        roles=tuple(roles), permissions=("records:read",),
        source="bundle_session_native_user", updated_at=100,
        freshness="last_native_sign_in_or_admin_write",
    )


def _client(
    monkeypatch,
    *,
    grant_record,
    auth=None,
    user=None,
    return_projection=False,
    return_named_services=False,
    redis=None,
    connections=None,
    catalog_unavailable="",
    cards=None,
    authority_backend="",
    native_roles=("kdcube:role:registered", "kdcube:role:super-admin"),
):
    _native_grantor(monkeypatch, native_roles)
    async def fake_authenticate(token: str):
        if token != "reader":
            return None
        return user or {
            "sub": "integration:claude:admin",
            "roles": ["kdcube:role:delegated-client"],
            "permissions": ["kdcube:*:records:*;read"],
        }

    monkeypatch.setattr(
        surface_guard,
        "_authenticate_delegated_client_access_token",
        fake_authenticate,
    )

    app = FastAPI()
    app.state.oauth_grant_store = _GrantStore(grant_record, redis=redis)
    app.state.oauth_delegated_config = {"tenant": "home", "project": "demo"}
    bind_delegated_catalog(
        app,
        GUARD_CONNECTIONS if connections is None else connections,
        unavailable=catalog_unavailable,
        cards=cards,
    )
    auth = auth or {
        "mode": "managed",
        "authority_id": "delegated_client",
        "tools": {
            "records_export": {
                "grants": ["records:read"],
            },
        },
        "selected_tool_grants": True,
    }

    @app.post("/guard")
    @app.post("/second")
    async def guard(request: Request):
        if authority_backend:
            request.state.oauth_authority_backend = authority_backend
        body = await request.body()
        denial = await surface_guard.authorize_delegated_mcp_request(
            request=request,
            body=body,
            auth=auth,
        )
        if return_projection:
            projection = surface_guard.delegated_mcp_runtime_projection(request)
            return denial or JSONResponse({"ok": True, "projection": projection})
        if return_named_services:
            # What the named-service bridge reads off the request.
            delegated = getattr(request.state, "delegated_credential", None) or {}
            record = delegated.get("grant_record") or {}
            return denial or JSONResponse({"ok": True, "named_services": record.get("named_services")})
        return denial or JSONResponse({"ok": True})

    return TestClient(app)


def _rest_client(
    monkeypatch,
    *,
    grant_record,
    auth=None,
    user=None,
    operation="records_export",
    redis=None,
    connections=None,
    catalog_unavailable="",
    cards=None,
    native_roles=("kdcube:role:registered", "kdcube:role:super-admin"),
):
    _native_grantor(monkeypatch, native_roles)
    async def fake_authenticate(token: str):
        if token != "reader":
            return None
        return user or {
            "sub": "integration:automation:admin",
            "roles": ["kdcube:role:delegated-client"],
            "permissions": ["records:read"],
        }

    monkeypatch.setattr(
        surface_guard,
        "_authenticate_delegated_client_access_token",
        fake_authenticate,
    )

    app = FastAPI()
    app.state.oauth_grant_store = _GrantStore(grant_record, redis=redis)
    app.state.oauth_delegated_config = {"tenant": "home", "project": "demo"}
    bind_delegated_catalog(
        app,
        GUARD_CONNECTIONS if connections is None else connections,
        unavailable=catalog_unavailable,
        cards=cards,
    )
    auth = auth or {
        "mode": "managed",
        "authority_id": "delegated_client",
        "operations": {
            "records_export": {
                "grants": ["records:read"],
            },
        },
        "selected_operation_grants": True,
    }

    @app.post("/guard")
    async def guard(request: Request):
        denial = await surface_guard.authorize_delegated_rest_request(
            request=request,
            auth=auth,
            operation=operation,
            method="POST",
        )
        projection = surface_guard.delegated_rest_runtime_projection(request)
        return denial or JSONResponse({"ok": True, "projection": projection})

    return TestClient(app)


def _proxy_client(monkeypatch, *, grant_record, auth=None):
    _native_grantor(monkeypatch, ("kdcube:role:registered", "kdcube:role:super-admin"))
    async def fake_authenticate(token: str):
        if token != "reader":
            return None
        return {
            "sub": "integration:claude:admin",
            "roles": ["kdcube:role:delegated-client"],
            "permissions": [],
        }

    monkeypatch.setattr(
        surface_guard,
        "_authenticate_delegated_client_access_token",
        fake_authenticate,
    )
    app = FastAPI()
    app.state.oauth_grant_store = _GrantStore(grant_record)
    app.state.oauth_delegated_config = {"tenant": "home", "project": "demo"}
    bind_delegated_catalog(app, GUARD_CONNECTIONS)
    auth = auth or {
        "mode": "delegated_proxy",
        "authority_id": "delegated_client",
    }

    @app.post("/guard")
    async def guard(request: Request):
        denial = await surface_guard.authorize_delegated_mcp_proxy_request(
            request=request,
            body=await request.body(),
            auth=auth,
        )
        view = surface_guard.DelegatedCredentialView.from_request(request)
        return denial or JSONResponse({
            "ok": True,
            "grantor": view.grantor_user_id,
            "resources": list(view.resources),
        })

    return TestClient(app)


def test_delegated_proxy_guard_authenticates_live_card_without_matching_proxy_url(
    monkeypatch,
):
    connector_resource = "urn:connection-hub:remote-mcp:mcp_0123456789abcdef01234567"
    client = _proxy_client(
        monkeypatch,
        grant_record={
            "credential": _authority(
                scopes=["external_mcp:use"], resource=connector_resource
            ),
        },
    )

    response = client.post(
        "/guard",
        json=_rpc_tool_call("mcp_0123456789abcdef01234567__search_123"),
        headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 200
    assert response.json()["resources"] == [connector_resource]


def test_delegated_proxy_guard_still_enforces_issuer_authority(monkeypatch):
    credential = _authority(
        scopes=["external_mcp:use"],
        resource="urn:connection-hub:remote-mcp:mcp_0123456789abcdef01234567",
    )
    credential["issuer_authority_id"] = "some_other_authority"
    client = _proxy_client(monkeypatch, grant_record={"credential": credential})

    response = client.post(
        "/guard",
        json=_rpc_tool_call(),
        headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 403
    assert response.json()["error_description"] == "delegated credential authority mismatch"


def _pointer_grant(access_id: str = "oauth-access-1") -> dict:
    return {
        "registry_access_id": access_id,
        "operations": ["records_export"],
        "credential": _authority(),
    }


def _live_card(
    *,
    access_id: str = "oauth-access-1",
    operations=("records_export",),
    resource_grants=None,
    resource_operations=None,
    named_service_operations=None,
    named_services=None,
    expires_at=None,
) -> AutomationAccessRecord:
    return AutomationAccessRecord(
        access_id=access_id,
        label="Claude records",
        client_id="claude",
        grantor_subject="a1b2c3d4-5e6f-7a8b-9c0d-1e2f3a4b5c6d",
        delegate_subject=(
            "integration:claude:a1b2c3d4-5e6f-7a8b-9c0d-1e2f3a4b5c6d"
        ),
        card_kind=CARD_KIND_AUTOMATION,
        operations=tuple(operations),
        resource_grants=(
            resource_grants
            if resource_grants is not None
            else {GUARD_RESOURCE: ("records:read",)}
        ),
        resource_operations=resource_operations,
        named_service_operations=(
            NamedServiceSelection.exact(named_service_operations)
            if named_service_operations
            else NamedServiceSelection.unknown()
        ),
        named_services=named_services or {},
        expires_at=int(time.time()) + 3600 if expires_at is None else int(expires_at),
        source=ACCESS_SOURCE_OAUTH,
    )


def _store_live_card(redis: _Redis, card: AutomationAccessRecord) -> None:
    authority = card_authority_from_record(card)
    redis.values[_card_key(card.access_id)] = encode_cache_value(
        {
            "kind": "card",
            "card_revision": authority.card_revision,
            "authority": authority.to_dict(),
        }
    )


def _store_card_authority(redis: _Redis, authority: CardAuthority) -> None:
    redis.values[_card_key(authority.access_id)] = encode_cache_value(
        {
            "kind": "card",
            "card_revision": authority.card_revision,
            "authority": authority.to_dict(),
        }
    )


def test_managed_mcp_guard_fails_closed_when_live_card_is_malformed(monkeypatch):
    redis = _Redis()
    redis.values[_card_key("oauth-access-1")] = "{"
    client = _client(
        monkeypatch,
        grant_record=_pointer_grant(),
        redis=redis,
    )

    response = client.post(
        "/guard",
        json=_rpc_tool_call(),
        headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 503
    assert response.json()["error"] == "temporarily_unavailable"


def test_managed_rest_guard_fails_closed_when_live_lookup_is_unavailable(monkeypatch):
    redis = _Redis()
    redis.fail_get = True
    client = _rest_client(
        monkeypatch,
        grant_record=_pointer_grant(),
        redis=redis,
    )

    response = client.post("/guard", headers={"Authorization": "Bearer reader"})

    assert response.status_code == 503
    assert response.json()["error"] == "temporarily_unavailable"


def test_postgresql_selected_live_card_requires_durable_card_reader(monkeypatch):
    redis = _Redis()
    _store_live_card(redis, _live_card())
    client = _client(
        monkeypatch,
        grant_record=_pointer_grant(),
        redis=redis,
        cards=None,
        authority_backend="postgresql",
    )

    response = client.post(
        "/guard",
        json=_rpc_tool_call(),
        headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 503
    assert response.json()["reason"] == (
        "live_grant_durable_card_store_unavailable"
    )


def test_managed_mcp_guard_uses_bound_postgresql_selected_grant_store(
    monkeypatch,
):
    client = _client(
        monkeypatch,
        grant_record={
            "operations": ["records_export"],
            "credential": _authority(),
        },
        authority_backend="postgresql",
    )

    response = client.post(
        "/guard",
        json=_rpc_tool_call(),
        headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 200
    assert response.json() == {"ok": True}


def test_managed_mcp_guard_names_unbound_postgresql_session_authority(
    monkeypatch,
):
    client = _client(
        monkeypatch,
        grant_record={
            "operations": ["records_export"],
            "credential": _authority(),
        },
        authority_backend="postgresql",
    )

    async def unavailable(_token):
        raise surface_guard.SessionAuthorityUnavailable(
            "session_authority_postgresql_store_not_bound"
        )

    monkeypatch.setattr(
        surface_guard,
        "_authenticate_delegated_client_access_token",
        unavailable,
    )

    response = client.post(
        "/guard",
        json=_rpc_tool_call(),
        headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 503
    assert response.json()["reason"] == (
        "session_authority_postgresql_store_not_bound"
    )


def test_control_card_tool_denial_names_control_and_has_no_caller_consent(monkeypatch):
    redis = _Redis()
    caller = card_authority_from_record(
        _live_card(resource_operations={GUARD_RESOURCE: ("records_export",)})
    )
    control = CardAuthority(
        access_id="control-card-1",
        client_id="",
        grantor_subject=caller.grantor_subject,
        delegate_subject="",
        source="control",
        card_kind=CARD_KIND_CONTROL,
        label="Project policy",
        card_revision=8,
        resource_grants={GUARD_RESOURCE: ("records:read",)},
        resource_operations={GUARD_RESOURCE: ()},
        named_service_operations=NamedServiceSelection.none(),
        identity_scope=caller.identity_scope,
        issuer_ref="work:project:demo",
        issuer_kind="application",
        issuer_label="Demo project",
        composition_mode="and",
    )
    control = materialize_control_snapshot(
        control,
        basis_catalog_version="catalog-test-v1",
        origin="test",
    )
    caller = dataclasses.replace(
        caller,
        control_card=ControlCardBinding(
            control_id=control.access_id,
            issuer_ref=control.issuer_ref,
            issuer_kind=control.issuer_kind,
            issuer_label=control.issuer_label,
            control_revision=control.card_revision,
        ),
    )
    _store_card_authority(redis, caller)
    _store_card_authority(redis, control)
    client = _client(
        monkeypatch,
        grant_record=_pointer_grant(),
        redis=redis,
    )

    response = client.post(
        "/guard",
        json=_rpc_tool_call(),
        headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 200
    body = json.loads(response.json()["result"]["content"][0]["text"])
    assert body["error"]["code"] == "delegated_capability_not_granted"
    assert body["ret"]["required_grants"] == ["records:read"]
    assert body["ret"]["missing_grants"] == []
    assert body["ret"]["available_grants"] == ["records:read"]
    assert body["ret"]["blocking_card"]["access_id"] == "control-card-1"
    assert body["ret"]["blocking_card"]["role"] == "control"
    assert body["ret"]["recovery"]["edit_route_available"] is False
    assert "consent" not in body


def test_managed_mcp_guard_reports_grant_store_unavailable(monkeypatch, caplog):
    client = _client(
        monkeypatch,
        grant_record=GrantStoreUnavailable("access_grant.get"),
    )

    response = client.post(
        "/guard",
        json=_rpc_tool_call(),
        headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 503
    assert response.json() == {
        "error": "temporarily_unavailable",
        "error_description": "Current delegated authorization state is unavailable",
        "reason": "access_grant.get",
    }
    assert "operation=access_grant.get" in caplog.text


def test_managed_mcp_guard_refuses_unavailable_authority_configuration(
    monkeypatch,
):
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth import (
        runtime_store,
    )

    async def fake_authenticate(token: str):
        if token != "reader":
            return None
        return {
            "sub": "integration:claude:admin",
            "roles": ["kdcube:role:delegated-client"],
            "permissions": ["kdcube:*:records:*;read"],
        }

    monkeypatch.setattr(
        surface_guard,
        "_authenticate_delegated_client_access_token",
        fake_authenticate,
    )
    async def unavailable_authority_config(**_kwargs):
        return None

    monkeypatch.setattr(
        runtime_store,
        "get_bundle_props_from_authority",
        unavailable_authority_config,
    )

    redis = _Redis()
    app = FastAPI()
    app.state.redis_async = redis
    app.state.oauth_delegated_config = {"tenant": "home", "project": "demo"}
    bind_delegated_catalog(app, GUARD_CONNECTIONS)

    @app.post("/guard")
    async def guard(request: Request):
        denial = await surface_guard.authorize_delegated_mcp_request(
            request=request,
            body=await request.body(),
            auth={
                "mode": "managed",
                "authority_id": "delegated_client",
                "tools": {
                    "records_export": {"grants": ["records:read"]},
                },
                "selected_tool_grants": True,
            },
        )
        return denial or JSONResponse({"ok": True})

    response = TestClient(app).post(
        "/guard",
        json=_rpc_tool_call(),
        headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 503
    assert response.json() == {
        "error": "temporarily_unavailable",
        "error_description": "Current delegated authorization state is unavailable",
        "reason": "selected_authority.configuration_unavailable",
    }
    assert redis.read_count == 0


def test_managed_rest_guard_reports_grant_store_unavailable(monkeypatch, caplog):
    client = _rest_client(
        monkeypatch,
        grant_record=GrantStoreUnavailable("access_grant.get"),
    )

    response = client.post("/guard", headers={"Authorization": "Bearer reader"})

    assert response.status_code == 503
    assert response.json() == {
        "error": "temporarily_unavailable",
        "error_description": "Current delegated authorization state is unavailable",
        "reason": "access_grant.get",
    }
    assert "operation=access_grant.get" in caplog.text


def test_managed_mcp_guard_applies_live_operation_narrowing(monkeypatch):
    redis = _Redis()
    _store_live_card(redis, _live_card(operations=()))
    client = _client(
        monkeypatch,
        grant_record=_pointer_grant(),
        redis=redis,
    )

    response = client.post(
        "/guard",
        json=_rpc_tool_call(),
        headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 200
    result = response.json()["result"]
    assert result["isError"] is True
    body = json.loads(result["content"][0]["text"])
    assert body["error"]["code"] == "delegated_capability_not_granted"
    assert body["ret"]["requested_capability"]["kind"] == "outer_operation"


def test_repeated_whole_card_guard_calls_read_once_and_never_write(monkeypatch):
    redis = _Redis()
    _store_live_card(
        redis,
        _live_card(
            resource_grants={
                GUARD_RESOURCE: ("records:read",),
                "https://other.example/mcp": ("memories:read",),
            },
            resource_operations={
                GUARD_RESOURCE: ("records_export",),
                "https://other.example/mcp": ("memory_search",),
            },
        ),
    )
    client = _client(
        monkeypatch,
        grant_record=_pointer_grant(),
        redis=redis,
    )

    first = client.post(
        "/guard",
        json=_rpc_tool_call(),
        headers={"Authorization": "Bearer reader"},
    )
    writes_after_first = redis.write_count
    second = client.post(
        "/guard",
        json=_rpc_tool_call(),
        headers={"Authorization": "Bearer reader"},
    )

    assert first.status_code == 200
    assert second.status_code == 200
    assert redis.read_count == 2
    assert writes_after_first == redis.write_count == 0


@pytest.mark.parametrize("surface", ["mcp", "rest"])
def test_one_check_reads_the_catalog_once_and_the_next_check_reads_it_again(monkeypatch, surface):
    """The catalog is the limit of what the deployment offers: every check reads it, none reads it twice."""
    record = {"operations": ["records_export"], "credential": _authority()}
    make, body = (_client, _rpc_tool_call()) if surface == "mcp" else (_rest_client, None)
    client = make(monkeypatch, grant_record=record)

    def send():
        return client.post("/guard", json=body, headers={"Authorization": "Bearer reader"})

    resolver = getattr(client.app.state, "delegated_serving_resolvers").catalog
    reads, real = [], resolver.resolve_active

    async def counted():
        reads.append(1)
        return await real()

    monkeypatch.setattr(resolver, "resolve_active", counted)
    for checks in (1, 2):
        assert send().status_code == 200
        assert len(reads) == checks
    resolver._unavailable = "cache_unavailable"
    assert send().status_code == 503, "a catalog that cannot be read refuses the very next call"


@pytest.mark.parametrize("surface", ["mcp", "rest"])
@pytest.mark.parametrize("package", ["with_check_form", "before_it"])
def test_a_check_names_its_resource_and_works_with_an_older_hub_package(monkeypatch, surface, package):
    record = {"operations": ["records_export"], "credential": _authority()}
    make, body = (_client, _rpc_tool_call()) if surface == "mcp" else (_rest_client, None)
    client = make(monkeypatch, grant_record=record)
    resolvers = client.app.state.delegated_serving_resolvers
    fixed, asked = resolvers.catalog, []

    class Resolver:
        async def resolve_active(self):
            assert package == "before_it", "the whole catalog was read although the check form exists"
            return await fixed.resolve_active()

    async def resolve_for_check(resources):
        asked.append(tuple(resources))
        return await fixed.resolve_active()

    stand_in = Resolver()
    if package == "with_check_form":
        stand_in.resolve_for_check = resolve_for_check
    monkeypatch.setattr(client.app.state, "delegated_serving_resolvers", dataclasses.replace(resolvers, catalog=stand_in))
    response = client.post("/guard", json=body, headers={"Authorization": "Bearer reader"})
    assert response.status_code == 200
    assert len(asked) == (1 if package == "with_check_form" else 0)
    assert all(all(resource for resource in resources) for resources in asked)


def test_whole_card_guard_denies_an_operation_granted_only_at_another_surface(
    monkeypatch,
):
    other_resource = "https://other.example/mcp"
    redis = _Redis()
    _store_live_card(
        redis,
        _live_card(
            operations=("memory_search",),
            resource_grants={other_resource: ("memories:read",)},
            resource_operations={other_resource: ("memory_search",)},
        ),
    )
    client = _client(
        monkeypatch,
        grant_record=_pointer_grant(),
        redis=redis,
    )

    response = client.post(
        "/guard",
        json=_rpc_tool_call("memory_search"),
        headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 403
    assert response.json()["error_description"] == (
        "delegated credential resource mismatch"
    )


def test_live_card_does_not_share_an_equal_tool_name_between_resources(monkeypatch):
    other_resource = "https://other.example/mcp"
    redis = _Redis()
    _store_live_card(
        redis,
        _live_card(
            resource_grants={
                GUARD_RESOURCE: ("records:read",),
                other_resource: ("records:read",),
            },
            resource_operations={
                GUARD_RESOURCE: (),
                other_resource: ("records_export",),
            },
        ),
    )
    client = _client(
        monkeypatch,
        grant_record=_pointer_grant(),
        redis=redis,
    )

    response = client.post(
        "/guard",
        json=_rpc_tool_call(),
        headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 200
    result = response.json()["result"]
    assert result["isError"] is True
    body = json.loads(result["content"][0]["text"])
    assert body["error"]["code"] == "delegated_capability_not_granted"
    requested = body["ret"]["requested_capability"]
    assert requested["kind"] == "outer_operation"
    assert requested["outer_operation"] == "records_export"
    assert requested["request_resource"] == GUARD_RESOURCE
    assert body["consent"]["agent_client_id"] == "claude"
    assert body["consent"]["resource"] == GUARD_RESOURCE
    assert body["consent"]["outer_operation"] == "records_export"
    assert "grant" not in body["consent"]


def test_live_multi_resource_card_allows_one_bearer_at_each_granted_resource(monkeypatch):
    second_resource = "http://testserver/second"
    connections = {
        "delegated_credentials": {
            "oauth": {
                "enabled": True,
                "resources": [
                    {
                        "resource": GUARD_RESOURCE,
                        "grants": ["records:read"],
                        "tools": {"records_export": {"grants": ["records:read"]}},
                    },
                    {
                        "resource": second_resource,
                        "grants": ["records:read"],
                        "tools": {"records_export": {"grants": ["records:read"]}},
                    },
                ],
            },
        },
    }
    redis = _Redis()
    _store_live_card(
        redis,
        _live_card(
            resource_grants={
                GUARD_RESOURCE: ("records:read",),
                second_resource: ("records:read",),
            },
            resource_operations={
                GUARD_RESOURCE: ("records_export",),
                second_resource: ("records_export",),
            },
        ),
    )
    client = _client(
        monkeypatch,
        grant_record=_pointer_grant(),
        redis=redis,
        connections=connections,
    )

    first = client.post(
        "/guard",
        json=_rpc_tool_call(),
        headers={"Authorization": "Bearer reader"},
    )
    second = client.post(
        "/second",
        json=_rpc_tool_call(),
        headers={"Authorization": "Bearer reader"},
    )

    assert first.status_code == 200
    assert first.json() == {"ok": True}
    assert second.status_code == 200
    assert second.json() == {"ok": True}


def test_hosted_agent_outer_operation_denial_opens_its_card_without_direct_grant(monkeypatch):
    client_id = "kdcube-agent:workspace@1-0:main"
    client = _client(
        monkeypatch,
        grant_record={
            "client_id": client_id,
            "operations": [],
            "credential": _authority(scopes=["records:write"]),
        },
    )

    response = client.post(
        "/guard",
        json=_rpc_tool_call(name="records_export"),
        headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 200
    body = json.loads(response.json()["result"]["content"][0]["text"])
    consent = body["consent"]
    assert consent["agent_client_id"] == client_id
    assert consent["outer_operation"] == "records_export"
    assert consent["claims"] == ["records:read"]
    assert consent["agent_card_consent"] is True
    assert "grant" not in consent
    query = parse_qs(urlsplit(consent["connection_hub_url"]).query)
    assert query["agent_card_consent"] == ["1"]
    assert query["agent_client_id"] == [client_id]
    assert query["resource"] == [GUARD_RESOURCE]
    assert query["claims"] == ["records:read"]
    assert query["outer_operation"] == ["records_export"]


def test_external_client_outer_operation_denial_links_the_denied_card(monkeypatch):
    # An OAuth card id is derived from the concrete URL the client consented
    # at, while the denial names the declared resource pattern; the hub cannot
    # re-derive the card from the link, so the link names it.
    redis = _Redis()
    _store_live_card(redis, _live_card(operations=()))
    client = _client(
        monkeypatch,
        grant_record=_pointer_grant(),
        redis=redis,
    )

    response = client.post(
        "/guard",
        json=_rpc_tool_call(),
        headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 200
    body = json.loads(response.json()["result"]["content"][0]["text"])
    assert body["ret"]["access_id"] == "oauth-access-1"
    consent = body["consent"]
    assert consent["agent_client_id"] == "claude"
    assert "grant" not in consent
    assert "agent_card_consent" not in consent
    assert "agent_card_consent" not in parse_qs(urlsplit(consent["connection_hub_url"]).query)
    assert "access_id=oauth-access-1" in consent["connection_hub_url"]


def test_managed_guard_uses_connection_hub_resource_policy(monkeypatch):
    config = {
        "enabled": True,
        "capabilities": [{"grant": "records:read"}],
        "resources": [
            {
                "resource": GUARD_RESOURCE,
                "tools": {
                    "records_export": {
                        "grants": ["records:read"],
                    },
                },
            }
        ],
    }
    client = _client(
        monkeypatch,
        auth={
            "mode": "managed",
            "authority_id": "delegated_client",
            "selected_tool_grants": True,
        },
        user={
            "sub": "integration:claude:user",
            "roles": ["kdcube:role:delegated-client"],
            "permissions": ["records:read"],
        },
        grant_record={
            "operations": ["records_export"],
            "credential": _authority(),
        },
    )
    client.app.state.oauth_delegated_config = config

    response = client.post(
        "/guard",
        json=_rpc_tool_call(),
        headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 200
    assert response.json() == {"ok": True}


def test_managed_rest_guard_accepts_consented_operation(monkeypatch):
    client = _rest_client(
        monkeypatch,
        grant_record={
            "operations": ["records_export"],
            "credential": _authority(),
        },
    )

    response = client.post("/guard", headers={"Authorization": "Bearer reader"})

    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is True
    assert payload["projection"]["schema"] == "connection_hub.delegated_rest_runtime_projection.v1"
    assert payload["projection"]["grantor_user_id"] == "a1b2c3d4-5e6f-7a8b-9c0d-1e2f3a4b5c6d"


def test_rest_admission_can_evaluate_an_explicit_external_resource(
    monkeypatch,
    caplog,
):
    _native_grantor(monkeypatch, ("kdcube:role:registered",))
    external_resource = "https://service.example/customers"
    connections = {
        "delegated_credentials": {
            "oauth": {
                "enabled": True,
                "resources": [
                    {
                        "resource": external_resource,
                        "grants": ["records:read"],
                        "tools": {
                            "customers.search": {"grants": ["records:read"]},
                        },
                    }
                ],
            }
        }
    }

    async def fake_authenticate(token: str):
        assert token == "reader"
        return {
            "sub": "integration:automation:user",
            "roles": ["kdcube:role:delegated-client"],
            "permissions": ["records:read"],
        }

    monkeypatch.setattr(
        surface_guard,
        "_authenticate_delegated_client_access_token",
        fake_authenticate,
    )
    app = FastAPI()
    app.state.oauth_grant_store = _GrantStore(
        {
            "operations": ["customers.search"],
            "credential": _authority(resource=external_resource),
        }
    )
    app.state.oauth_delegated_config = {"tenant": "home", "project": "demo"}
    bind_delegated_catalog(app, connections)
    caplog.set_level("INFO", logger="kdcube.connection_hub.oauth.rest_guard")

    @app.post("/admission")
    async def admission(request: Request):
        result = await surface_guard.evaluate_delegated_rest_admission(
            request=request,
            auth={
                "mode": "managed",
                "authority_id": "delegated_client",
                "selected_operation_grants": True,
            },
            operation="customers.search",
            method="POST",
            token="reader",
            request_resource=external_resource,
            log_identity_details=False,
        )
        return result.denial or JSONResponse(
            {
                "resource": result.request_resource,
                "grants": sorted(result.decision.available_grants),
                "projected_grants": result.runtime["grants"],
                "catalog_version": result.catalog.version,
            }
        )

    response = TestClient(app).post("/admission")

    assert response.status_code == 200
    assert response.json()["resource"] == external_resource
    assert response.json()["grants"] == ["records:read"]
    assert response.json()["projected_grants"] == ["records:read"]
    assert response.json()["catalog_version"]
    accepted_logs = [
        record.getMessage()
        for record in caplog.records
        if "accepted resource=" in record.getMessage()
    ]
    assert any("identity_details=suppressed" in message for message in accepted_logs)
    assert all("integration:automation:user" not in message for message in accepted_logs)
    assert all(
        "a1b2c3d4-5e6f-7a8b-9c0d-1e2f3a4b5c6d" not in message
        for message in accepted_logs
    )


def test_managed_rest_guard_accepts_configured_resource_pattern(monkeypatch):
    client = _rest_client(
        monkeypatch,
        grant_record={
            "operations": ["records_export"],
            "credential": _authority(resource="http://testserver/*"),
        },
    )

    response = client.post("/guard", headers={"Authorization": "Bearer reader"})

    assert response.status_code == 200
    assert response.json()["ok"] is True


def test_managed_rest_guard_scopes_grants_to_matching_resource(monkeypatch):
    authority = _authority(scopes=["records:read"], resource=GUARD_RESOURCE)
    authority["attrs"]["resource_grants"] = {
        GUARD_RESOURCE: ["records:read"],
        "http://testserver/other": ["records:write"],
    }
    client = _rest_client(
        monkeypatch,
        operation="records_update",
        auth={
            "mode": "managed",
            "authority_id": "delegated_client",
            "operations": {
                "records_update": {
                    "grants": ["records:write"],
                },
            },
            "selected_operation_grants": True,
        },
        grant_record={
            "operations": ["records_update"],
            "credential": authority,
        },
    )

    response = client.post("/guard", headers={"Authorization": "Bearer reader"})

    assert response.status_code == 403
    assert response.json()["error_description"] == (
        "required delegated grant is missing for operation: records_update"
    )


def test_managed_rest_guard_accepts_wildcard_resource_grant(monkeypatch):
    authority = _authority(scopes=["records:read"], resource=GUARD_RESOURCE)
    authority["attrs"]["resource_grants"] = {
        "*": ["records:write"],
        GUARD_RESOURCE: ["records:read"],
    }
    client = _rest_client(
        monkeypatch,
        operation="records_update",
        auth={
            "mode": "managed",
            "authority_id": "delegated_client",
            "operations": {
                "records_update": {
                    "grants": ["records:write"],
                },
            },
            "selected_operation_grants": True,
        },
        grant_record={
            "operations": ["records_update"],
            "credential": authority,
        },
    )

    response = client.post("/guard", headers={"Authorization": "Bearer reader"})

    assert response.status_code == 200
    assert response.json()["ok"] is True


def test_managed_rest_guard_rejects_unconsented_operation(monkeypatch):
    client = _rest_client(
        monkeypatch,
        grant_record={
            "operations": ["records_list"],
            "credential": _authority(),
        },
    )

    response = client.post("/guard", headers={"Authorization": "Bearer reader"})

    assert response.status_code == 403
    assert response.json()["error_description"] == (
        "operation not consented for this connection: records_export"
    )


def test_managed_rest_guard_uses_connection_hub_resource_policy(monkeypatch):
    config = {
        "enabled": True,
        "capabilities": [{"grant": "records:read"}],
        "resources": [
            {
                "resource": GUARD_RESOURCE,
                "operations": {
                    "records_export": {
                        "grants": ["records:read"],
                    },
                },
            }
        ],
    }
    client = _rest_client(
        monkeypatch,
        auth={
            "mode": "managed",
            "authority_id": "delegated_client",
            "selected_operation_grants": True,
        },
        grant_record={
            "operations": ["records_export"],
            "credential": _authority(),
        },
    )
    client.app.state.oauth_delegated_config = config

    response = client.post("/guard", headers={"Authorization": "Bearer reader"})

    assert response.status_code == 200
    assert response.json()["ok"] is True


def test_managed_rest_guard_resource_policy_requires_selected_operation(monkeypatch):
    config = {
        "enabled": True,
        "capabilities": [{"grant": "records:read"}],
        "resources": [
            {
                "resource": GUARD_RESOURCE,
                "operations": {
                    "records_export": {
                        "grants": ["records:read"],
                    },
                },
            }
        ],
    }
    client = _rest_client(
        monkeypatch,
        auth={
            "mode": "managed",
            "authority_id": "delegated_client",
        },
        grant_record={
            "operations": [],
            "credential": _authority(),
        },
    )
    client.app.state.oauth_delegated_config = config

    response = client.post("/guard", headers={"Authorization": "Bearer reader"})

    assert response.status_code == 403
    assert response.json()["error_description"] == (
        "operation not consented for this connection: records_export"
    )


def test_a_refused_grantor_is_named_in_the_answer_and_in_the_log(monkeypatch, caplog):
    from kdcube_ai_app.apps.chat.sdk.identity_authority import PlatformAuthorityResolutionError
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth import current_grantor

    async def resolve(**_kwargs):
        raise PlatformAuthorityResolutionError("target_authority_identity_unresolved")

    async def fake_authenticate(_token: str):
        return {"sub": "integration:automation:admin", "roles": ["kdcube:role:delegated-client"], "permissions": []}

    monkeypatch.setattr(current_grantor, "resolve_native_platform_identity", resolve)
    monkeypatch.setattr(surface_guard, "_authenticate_delegated_client_access_token", fake_authenticate)
    # A Card without an application row, like the one the Connection Hub CLI presents.
    resource = "urn:kdcube:management:deployment:home:demo"
    app = FastAPI()
    app.state.oauth_grant_store = _GrantStore({"operations": [], "credential": _authority(resource=resource)})
    app.state.oauth_delegated_config = {"tenant": "home", "project": "demo"}
    bind_delegated_catalog(app, {"delegated_credentials": {"oauth": {
        "enabled": True, "resources": [{"resource": resource, "grants": ["records:read"]}]}}})

    @app.post("/public/delegated_admission")
    async def admission(request: Request):
        denial = await surface_guard.authorize_delegated_application_operation_request(
            request=request, operation="connection-hub.delegated_admission", method="POST")
        return denial or JSONResponse({"ok": True})

    with caplog.at_level("WARNING"):
        response = TestClient(app).post("/public/delegated_admission", headers={"Authorization": "Bearer reader"})

    assert response.status_code == 403
    assert response.json()["reason"] == "target_authority_identity_unresolved"
    assert "application_operation_guard] denied reason=target_authority_identity_unresolved" in caplog.text


def test_application_operation_guard_uses_the_cards_wildcard_selection(monkeypatch):
    _native_grantor(monkeypatch, ("kdcube:role:registered",))
    selected = application_operation_ref(
        application_id="records@1-0",
        operation_id="records.export",
    )
    unselected = application_operation_ref(
        application_id="records@1-0",
        operation_id="records.delete",
    )
    credential = _authority(
        scopes=["kdcube:role:registered"],
        resource="*",
    )
    credential["attrs"]["resource_operations"] = {"*": [selected]}

    async def fake_authenticate(token: str):
        assert token == "reader"
        return {
            "sub": "integration:automation:admin",
            "roles": ["kdcube:role:delegated-client"],
            "permissions": ["kdcube:*"],
        }

    monkeypatch.setattr(
        surface_guard,
        "_authenticate_delegated_client_access_token",
        fake_authenticate,
    )
    app = FastAPI()
    app.state.oauth_grant_store = _GrantStore(
        {
            "operations": [selected],
            "properties": {
                APPLICATION_OPERATION_POLICY_PROPERTY: application_operation_policy(),
            },
            "credential": credential,
        }
    )
    app.state.oauth_delegated_config = {"tenant": "home", "project": "demo"}
    bind_delegated_catalog(
        app,
        {
            "delegated_credentials": {
                "oauth": {
                    "enabled": True,
                    "resources": [
                        {
                            "resource": "*",
                            "grants": ["kdcube:role:registered"],
                        }
                    ],
                }
            }
        },
    )

    @app.post("/selected")
    async def selected_operation(request: Request):
        denial = await surface_guard.authorize_delegated_application_operation_request(
            request=request,
            operation=selected,
            method="POST",
        )
        return denial or JSONResponse({"ok": True})

    @app.post("/unselected")
    async def unselected_operation(request: Request):
        denial = await surface_guard.authorize_delegated_application_operation_request(
            request=request,
            operation=unselected,
            method="POST",
        )
        return denial or JSONResponse({"ok": True})

    client = TestClient(app)

    allowed = client.post(
        "/selected",
        headers={"Authorization": "Bearer reader"},
    )
    denied = client.post(
        "/unselected",
        headers={"Authorization": "Bearer reader"},
    )

    assert allowed.status_code == 200
    assert allowed.json() == {"ok": True}
    assert denied.status_code == 403
    assert denied.json()["error_description"] == (
        f"operation not consented for this connection: {unselected}"
    )


def test_application_operation_guard_requires_explicit_card_policy_marker():
    credential = _authority(
        scopes=["kdcube:role:registered"],
        resource="*",
    )
    credential["attrs"]["resource_operations"] = {"*": []}
    request = SimpleNamespace(
        state=SimpleNamespace(
            delegated_credential={
                "credential": credential,
                "grant_record": {"credential": credential},
            }
        )
    )

    assert surface_guard.has_delegated_application_operation_card(request) is False

    request.state.delegated_credential["grant_record"]["properties"] = {
        APPLICATION_OPERATION_POLICY_PROPERTY: application_operation_policy(),
    }
    assert surface_guard.has_delegated_application_operation_card(request) is True


def test_application_operation_projection_uses_only_the_invocation_role():
    publish = application_operation_ref(
        application_id="records@1-0",
        operation_id="records.publish",
    )
    read = application_operation_ref(
        application_id="records@1-0",
        operation_id="records.read",
    )
    credential = _authority(
        scopes=["kdcube:role:registered"],
        resource="*",
    )
    credential["attrs"]["resource_operations"] = {"*": [publish, read]}
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/guard",
            "query_string": b"",
            "headers": [],
            "scheme": "http",
            "server": ("testserver", 80),
        }
    )
    request.state.delegated_credential = {
        "credential": credential,
        "grant_record": {
            "credential": credential,
            "properties": {
                APPLICATION_OPERATION_POLICY_PROPERTY: {
                    "schema": APPLICATION_OPERATION_POLICY_SCHEMA_V2,
                    "mode": "selected",
                    "default_role": "kdcube:role:registered",
                    "operation_roles": {
                        publish: "kdcube:role:super-admin",
                    },
                }
            },
            "grantor_authority": {
                "grantor_roles": ["kdcube:role:super-admin"],
                "grantor_permissions": ["kdcube:*"],
            },
        },
        "user": {
            "sub": credential["subject"],
            "roles": ["kdcube:role:delegated-client"],
            "permissions": ["kdcube:*"],
        },
    }

    _admitted_grantor(request, ("kdcube:role:super-admin",))
    elevated = surface_guard.delegated_rest_runtime_projection(
        request,
        request_resource="*",
        application_operation=publish,
    )
    ordinary = surface_guard.delegated_rest_runtime_projection(
        request,
        request_resource="*",
        application_operation=read,
    )

    assert elevated["roles"] == ["kdcube:role:super-admin"]
    assert elevated["permissions"] == ["kdcube:role:super-admin"]
    assert elevated["operations"] == [publish]
    assert elevated["identity_authority"]["resource_operations"] == {
        "*": [publish]
    }
    assert elevated["identity_authority"]["card_resource_operations"] == {
        "*": [publish, read]
    }
    assert ordinary["roles"] == ["kdcube:role:registered"]
    assert ordinary["permissions"] == ["kdcube:role:registered"]
    assert ordinary["operations"] == [read]
    assert "kdcube:role:super-admin" not in ordinary["roles"]


def test_application_operation_guard_rejects_a_mismatched_role_policy(monkeypatch):
    _native_grantor(monkeypatch, ("kdcube:role:super-admin",))
    selected = application_operation_ref(
        application_id="records@1-0",
        operation_id="records.export",
    )
    credential = _authority(
        scopes=["kdcube:role:registered"],
        resource="*",
    )
    credential["attrs"]["resource_operations"] = {"*": [selected]}

    async def fake_authenticate(token: str):
        assert token == "reader"
        return {
            "sub": "integration:automation:admin",
            "roles": ["kdcube:role:delegated-client"],
            "permissions": ["kdcube:*"],
        }

    monkeypatch.setattr(
        surface_guard,
        "_authenticate_delegated_client_access_token",
        fake_authenticate,
    )
    app = FastAPI()
    app.state.oauth_grant_store = _GrantStore(
        {
            "operations": [selected],
            "properties": {
                APPLICATION_OPERATION_POLICY_PROPERTY: {
                    "schema": APPLICATION_OPERATION_POLICY_SCHEMA_V2,
                    "mode": "selected",
                    "default_role": "kdcube:role:super-admin",
                    "operation_roles": {},
                }
            },
            "credential": credential,
        }
    )
    app.state.oauth_delegated_config = {"tenant": "home", "project": "demo"}
    bind_delegated_catalog(
        app,
        {
            "delegated_credentials": {
                "oauth": {
                    "enabled": True,
                    "resources": [
                        {
                            "resource": "*",
                            "grants": ["kdcube:role:registered"],
                        }
                    ],
                }
            }
        },
    )

    @app.post("/selected")
    async def selected_operation(request: Request):
        denial = await surface_guard.authorize_delegated_application_operation_request(
            request=request,
            operation=selected,
            method="POST",
        )
        return denial or JSONResponse({"ok": True})

    response = TestClient(app).post(
        "/selected",
        headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 403
    assert response.json()["error_description"].endswith(
        "application_default_role_mismatch"
    )


def test_application_operation_guard_ignores_a_non_delegated_bearer(monkeypatch):
    checked_tokens: list[str] = []

    async def fake_authenticate(token: str):
        checked_tokens.append(token)
        return None

    monkeypatch.setattr(
        surface_guard,
        "_authenticate_delegated_client_access_token",
        fake_authenticate,
    )
    app = FastAPI()

    @app.post("/direct")
    async def direct_operation(request: Request):
        denial = await surface_guard.authorize_delegated_application_operation_request(
            request=request,
            operation=application_operation_ref(
                application_id="records@1-0",
                operation_id="records.export",
            ),
            method="POST",
        )
        return denial or JSONResponse({"ok": True})

    response = TestClient(app).post(
        "/direct",
        headers={"Authorization": "Bearer platform-token"},
    )

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert checked_tokens == ["platform-token"]


def test_managed_guard_prefers_connection_hub_resource_policy_over_surface_tools(monkeypatch):
    config = {
        "enabled": True,
        "capabilities": [{"grant": "records:read"}],
        "resources": [
            {
                "resource": GUARD_RESOURCE,
                "tools": {
                    "records_export": {
                        "grants": ["records:read"],
                    },
                },
            }
        ],
    }
    client = _client(
        monkeypatch,
        auth={
            "mode": "managed",
            "authority_id": "delegated_client",
            "tools": {
                "records_export": {
                    "grants": ["wrong:grant"],
                },
            },
            "selected_tool_grants": True,
        },
        user={
            "sub": "integration:claude:user",
            "roles": ["kdcube:role:delegated-client"],
            "permissions": ["records:read"],
        },
        grant_record={
            "operations": ["records_export"],
            "credential": _authority(),
        },
    )
    client.app.state.oauth_delegated_config = config

    response = client.post(
        "/guard",
        json=_rpc_tool_call(),
        headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 200
    assert response.json() == {"ok": True}


def test_managed_guard_allows_consented_tool(monkeypatch):
    client = _client(
        monkeypatch,
        grant_record={
            "operations": ["records_export"],
            "credential": _authority(),
        },
    )

    response = client.post(
        "/guard",
        json=_rpc_tool_call(),
        headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 200
    assert response.json() == {"ok": True}


def test_managed_guard_allows_configured_non_feedback_tool(monkeypatch):
    client = _client(
        monkeypatch,
        auth={
            "mode": "managed",
            "authority_id": "delegated_client",
            "tools": {
                "memory_search": {
                    "grants": ["memories:read"],
                },
            },
            "selected_tool_grants": True,
        },
        user={
            "sub": "integration:claude:a1b2c3d4-5e6f-7a8b-9c0d-1e2f3a4b5c6d",
            "roles": ["kdcube:role:delegated-client"],
            "permissions": ["memories:read"],
        },
        grant_record={
            "operations": ["memory_search"],
            "credential": _memory_authority(),
        },
    )

    response = client.post(
        "/guard",
        json=_rpc_tool_call(name="memory_search"),
        headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 200
    assert response.json() == {"ok": True}


def test_managed_guard_exposes_runtime_projection_for_proc_bridge(monkeypatch):
    client = _client(
        monkeypatch,
        return_projection=True,
        auth={
            "mode": "managed",
            "authority_id": "delegated_client",
            "tools": {
                "memory_search": {
                    "grants": ["memories:read"],
                },
            },
            "selected_tool_grants": True,
        },
        user={
            "sub": "integration:claude:a1b2c3d4-5e6f-7a8b-9c0d-1e2f3a4b5c6d",
            "roles": ["kdcube:role:delegated-client"],
            "permissions": ["memories:read"],
        },
        grant_record={
            "operations": ["memory_search"],
            "credential": _authority(
                scopes=["memories:read"],
                grantor_subject="a1b2c3d4-5e6f-7a8b-9c0d-1e2f3a4b5c6d",
                identity_scope="grantor_identity_family",
            ),
            "grantor_authority": {
                "grantor_roles": ["kdcube:role:super-admin"],
                "grantor_permissions": ["memories:read"],
                "economics_budget_bypass": True,
            },
        },
    )

    response = client.post(
        "/guard",
        json=_rpc_tool_call(name="memory_search"),
        headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 200
    projection = response.json()["projection"]
    authority = projection["identity_authority"]
    assert projection["user_id"] == "a1b2c3d4-5e6f-7a8b-9c0d-1e2f3a4b5c6d"
    assert projection["user_type"] == "external"
    assert projection["delegate_identity"] == "integration:claude:a1b2c3d4-5e6f-7a8b-9c0d-1e2f3a4b5c6d"
    assert projection["grantor_user_id"] == "a1b2c3d4-5e6f-7a8b-9c0d-1e2f3a4b5c6d"
    assert projection["identity_scope"] == "grantor_identity_family"
    assert "memories:read" in projection["grants"]
    assert projection["roles"] == ["kdcube:role:registered"]
    assert authority["economics_user_id"] == "a1b2c3d4-5e6f-7a8b-9c0d-1e2f3a4b5c6d"
    assert authority["budget_bypass"] is False
    assert authority["actor_identity"] == "integration:claude:a1b2c3d4-5e6f-7a8b-9c0d-1e2f3a4b5c6d"


def test_card_selected_registered_role_does_not_inherit_grantor_admin() -> None:
    credential = _authority(
        scopes=["kdcube:role:registered", "records:read"],
        resource="*",
    )
    credential["attrs"]["resource_operations"] = {
        "*": ["urn:kdcube:app:records@1-0:records.export"]
    }
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/guard",
            "query_string": b"",
            "headers": [],
            "scheme": "http",
            "server": ("testserver", 80),
        }
    )
    request.state.delegated_credential = {
        "credential": credential,
        "grant_record": {
            "credential": credential,
            "grantor_authority": {
                "grantor_roles": ["kdcube:role:super-admin"],
                "grantor_permissions": ["kdcube:*"],
            },
        },
        "user": {
            "sub": credential["subject"],
            "roles": ["kdcube:role:delegated-client"],
            "permissions": ["kdcube:*"],
        },
    }

    _admitted_grantor(request, ("kdcube:role:super-admin",))
    projection = surface_guard.delegated_rest_runtime_projection(
        request,
        request_resource="*",
    )

    assert projection["user_type"] == "registered"
    assert projection["roles"] == ["kdcube:role:registered"]
    assert projection["permissions"] == [
        "kdcube:role:registered",
        "records:read",
    ]
    assert projection["delegated_roles_selected"] is True
    assert "kdcube:role:super-admin" not in projection["roles"]
    assert "kdcube:*" not in projection["permissions"]
    assert projection["identity_authority"]["budget_bypass"] is False


@pytest.mark.parametrize("forged_cast", [None, {"roles": ["kdcube:role:super-admin"]}])
def test_projection_requires_a_typed_host_authority_cast(forged_cast):
    credential = _authority(scopes=["kdcube:role:super-admin"], resource="*")
    request = SimpleNamespace(state=SimpleNamespace(
        delegated_credential={
            "credential": credential,
            "grant_record": {
                "credential": credential,
                "grantor_authority": {"grantor_roles": ["kdcube:role:super-admin"]},
            },
        },
        _delegated_current_grantor_authority=forged_cast,
    ))

    assert surface_guard.delegated_rest_runtime_projection(request, request_resource="*") == {}


def test_live_card_identity_is_carried_in_the_runtime_projection(monkeypatch):
    redis = _Redis()
    card = _live_card()
    _store_live_card(redis, card)
    client = _client(
        monkeypatch,
        return_projection=True,
        grant_record=_pointer_grant(card.access_id),
        redis=redis,
    )

    response = client.post(
        "/guard",
        json=_rpc_tool_call(),
        headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 200
    binding = response.json()["projection"]["identity_authority"][
        "delegated_card_binding"
    ]
    assert binding == {
        "schema": "connection_hub.delegated_card_binding.v1",
        "access_id": card.access_id,
        "client_id": card.client_id,
        "grantor_user_id": card.grantor_subject,
        "delegate_identity": card.delegate_subject,
        "expires_at": card.expires_at,
    }
    projection = response.json()["projection"]
    assert projection["delegated_resource"] == GUARD_RESOURCE
    assert projection["identity_authority"]["delegated_resource"] == GUARD_RESOURCE


def test_managed_guard_enforces_grants_per_called_tool(monkeypatch):
    client = _client(
        monkeypatch,
        auth={
            "mode": "managed",
            "authority_id": "delegated_client",
            "tools": {
                "memory_search": {"grants": ["memories:read"]},
                "memory_delete": {"grants": ["memories:write"]},
            },
            "selected_tool_grants": True,
        },
        user={
            "sub": "integration:claude:user",
            "roles": ["kdcube:role:delegated-client"],
            "permissions": ["memories:read"],
        },
        grant_record={
            "operations": ["memory_search", "memory_delete"],
            "credential": _memory_authority(),
        },
    )

    response = client.post(
        "/guard",
        json=_rpc_tool_call(name="memory_delete"),
        headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 200
    result = response.json()["result"]
    assert result["isError"] is True
    assert "delegated_capability_not_granted" in result["content"][0]["text"]


def test_managed_guard_fails_closed_when_tool_not_consented(monkeypatch):
    client = _client(
        monkeypatch,
        grant_record={
            "operations": [],
            "credential": _authority(),
        },
    )

    response = client.post(
        "/guard",
        json=_rpc_tool_call(),
        headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 200
    result = response.json()["result"]
    assert result["isError"] is True
    body = json.loads(result["content"][0]["text"])
    assert body["error"]["code"] == "delegated_capability_not_granted"
    assert body["ret"]["requested_capability"]["kind"] == "outer_operation"


def test_managed_guard_rejects_resource_mismatch(monkeypatch):
    client = _client(
        monkeypatch,
        grant_record={
            "operations": ["records_export"],
            "credential": _authority(resource="http://testserver/other"),
        },
    )

    response = client.post(
        "/guard",
        json=_rpc_tool_call(),
        headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 403
    assert response.json()["error_description"] == "delegated credential resource mismatch"


def test_managed_guard_rejects_missing_resource(monkeypatch):
    authority = _authority()
    authority["attrs"].pop("resource_grants")
    client = _client(
        monkeypatch,
        grant_record={
            "operations": ["records_export"],
            "credential": authority,
        },
    )

    response = client.post(
        "/guard",
        json=_rpc_tool_call(),
        headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 403
    assert response.json()["error_description"] == "delegated credential resource is missing"


def test_managed_guard_compares_the_public_resource_on_the_host_header(monkeypatch):
    # The catalog selector is a pattern, as a deployed descriptor writes it.
    forwarded_catalog = {
        "delegated_credentials": {
            "oauth": {
                "enabled": True,
                "resources": [
                    {
                        "resource": "*/guard",
                        "grants": ["records:read"],
                        "tools": {"records_export": {"grants": ["records:read"]}},
                    },
                ],
            },
        },
    }
    client = _client(
        monkeypatch,
        connections=forwarded_catalog,
        grant_record={
            "operations": ["records_export"],
            "credential": _authority(
                resource=(
                    "https://broodier-maxie-uninferrably.ngrok-free.dev"
                    "/guard"
                )
            ),
        },
    )

    response = client.post(
        "/guard",
        json=_rpc_tool_call(),
        headers={
            "Authorization": "Bearer reader",
            "Host": "broodier-maxie-uninferrably.ngrok-free.dev",
            "X-Forwarded-Proto": "http",
            "X-Forwarded-Host": "broodier-maxie-uninferrably.ngrok-free.dev",
        },
    )

    assert response.status_code == 200
    assert response.json() == {"ok": True}


def test_managed_guard_does_not_take_the_resource_host_from_a_forwarded_header(monkeypatch):
    # A bearer bound to one host's resource is not accepted on another host because the
    # request names the first host in X-Forwarded-Host or Forwarded: proxies can pass those
    # through from the client, so only Host places the request.
    for spoof in (
        {"X-Forwarded-Host": "broodier-maxie-uninferrably.ngrok-free.dev"},
        {"Forwarded": "host=broodier-maxie-uninferrably.ngrok-free.dev;proto=https"},
    ):
        client = _client(
            monkeypatch,
            connections={
                "delegated_credentials": {
                    "oauth": {
                        "enabled": True,
                        "resources": [
                            {
                                "resource": "*/guard",
                                "grants": ["records:read"],
                                "tools": {"records_export": {"grants": ["records:read"]}},
                            },
                        ],
                    },
                },
            },
            grant_record={
                "operations": ["records_export"],
                "credential": _authority(resource="https://broodier-maxie-uninferrably.ngrok-free.dev/guard"),
            },
        )

        response = client.post(
            "/guard",
            json=_rpc_tool_call(),
            headers={"Authorization": "Bearer reader", "Host": "other.example", "X-Forwarded-Proto": "https", **spoof},
        )

        assert response.status_code != 200, spoof


def test_managed_guard_requires_bearer(monkeypatch):
    client = _client(
        monkeypatch,
        grant_record={
            "operations": ["records_export"],
            "credential": _authority(),
        },
    )

    response = client.post("/guard", json=_rpc_tool_call())

    assert response.status_code == 401
    assert response.json()["error"] == "unauthorized"


def _challenge_request(headers):
    return StarletteRequest(
        {
            "type": "http",
            "method": "POST",
            "scheme": "http",
            "path": "/api/integrations/bundles/demo-tenant/demo-project/kdcube-services@1-0/public/mcp/example",
            "query_string": b"",
            "server": ("chat-proc", 8020),
            "headers": headers,
            "path_params": {"tenant": "demo-tenant", "project": "demo-project"},
        }
    )


def test_oauth_challenge_ignores_a_forwarded_host_that_differs_from_host():
    for spoof in (
        (b"x-forwarded-host", b"attacker.example"),
        (b"forwarded", b"host=attacker.example;proto=https"),
    ):
        request = _challenge_request([(b"host", b"hub.example"), (b"x-forwarded-proto", b"https"), spoof])

        challenge = surface_guard._oauth_challenge_headers(request, {"mode": "managed"})["WWW-Authenticate"]

        assert "attacker.example" not in challenge, spoof
        assert "https%3A%2F%2Fhub.example%2Fapi%2Fintegrations%2Fbundles%2Fdemo-tenant" in challenge, spoof


def test_oauth_challenge_uses_the_host_header_public_origin():
    request = StarletteRequest(
        {
            "type": "http",
            "method": "POST",
            "scheme": "http",
            "path": "/api/integrations/bundles/demo-tenant/demo-project/kdcube-services@1-0/public/mcp/example",
            "query_string": b"",
            "server": ("chat-proc", 8020),
            "headers": [
                (b"host", b"broodier-maxie-uninferrably.ngrok-free.dev"),
                (b"x-forwarded-proto", b"http"),
                (b"x-forwarded-host", b"broodier-maxie-uninferrably.ngrok-free.dev"),
            ],
            "path_params": {
                "tenant": "demo-tenant",
                "project": "demo-project",
            },
        }
    )

    headers = surface_guard._oauth_challenge_headers(request, {"mode": "managed"})

    challenge = headers["WWW-Authenticate"]
    assert (
        "https://broodier-maxie-uninferrably.ngrok-free.dev/"
        "api/integrations/bundles/demo-tenant/demo-project/connection-hub@1-0/public/oauth"
    ) in challenge
    assert "resource=https%3A%2F%2Fbroodier-maxie-uninferrably.ngrok-free.dev" in challenge
    assert "http%3A%2F%2Fchat-proc%3A8020" not in challenge


# ── the named-service boundary rides the card ─────────────────────────────────

NAMED_SERVICES_POLICY = {
    "namespaces": {
        "records": {
            "authority_id": "delegated_client",
            "tools": {"search": {"operation": "object.search", "grants": ["records:read"]}},
        },
    },
}


def _boundary(monkeypatch, *, named_services):
    redis = _Redis()
    _store_live_card(redis, _live_card(named_services=named_services))
    client = _client(
        monkeypatch,
        grant_record={**_pointer_grant(), "named_services": {"namespaces": {"stale": {}}}},
        redis=redis,
        return_named_services=True,
    )
    response = client.post(
        "/guard", json=_rpc_tool_call(), headers={"Authorization": "Bearer reader"},
    )
    assert response.status_code == 200, response.text
    return response.json()["named_services"]


def test_named_service_boundary_comes_from_the_card(monkeypatch):
    boundary = _boundary(monkeypatch, named_services=NAMED_SERVICES_POLICY)

    assert set(boundary["namespaces"]) == {"records"}


def test_named_service_boundary_narrowed_to_nothing_reaches_the_bridge(monkeypatch):
    """An empty namespace map is a real boundary, not a missing one."""
    boundary = _boundary(monkeypatch, named_services={"namespaces": {}})

    assert boundary == {"namespaces": {}}


def test_a_card_that_materialized_nothing_is_bounded_by_nothing(monkeypatch):
    """A pre-encoding card is bounded by what it materialized, not by the
    binding's embedded snapshot.

    The boundary key was omitted when a card carried neither a selection nor a
    tree, and an absent key leaves the descriptor as the only ceiling — so a
    record whose writer never filled the field reached every namespace the
    deployment configures.
    """
    boundary = _boundary(monkeypatch, named_services={})

    assert boundary == {}


# -- current-catalog intersection ----------------------------------------------


def _denial_path(payload):
    return payload["ret"]["requested_capability"]


def test_a_resource_removed_from_the_catalog_denies_before_the_tool_runs(monkeypatch):
    client = _client(
        monkeypatch,
        connections=_connections_without(resource=False),
        grant_record={"operations": ["records_export"], "credential": _authority()},
    )

    response = client.post(
        "/guard", json=_rpc_tool_call(), headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 403
    payload = response.json()
    assert payload["error"]["code"] == "delegated_capability_no_longer_available"
    assert payload["error"]["retryable"] is False
    assert _denial_path(payload)["kind"] == "resource"


def test_a_tool_removed_from_the_catalog_denies_with_its_whole_path(monkeypatch):
    client = _client(
        monkeypatch,
        connections=_connections_without(tool="records_export"),
        grant_record={"operations": ["records_export"], "credential": _authority()},
    )

    response = client.post(
        "/guard", json=_rpc_tool_call(), headers={"Authorization": "Bearer reader"},
    )

    # A tool call is refused inside the RPC result, carrying the full path.
    assert response.status_code == 200
    result = response.json()["result"]
    assert result["isError"] is True
    payload = json.loads(result["content"][0]["text"])
    assert payload["error"]["code"] == "delegated_capability_no_longer_available"
    path = _denial_path(payload)
    assert path["kind"] == "outer_operation"
    assert path["outer_operation"] == "records_export"
    assert path["resource"] == GUARD_RESOURCE
    assert path["surface"] == "mcp"


def test_a_claim_removed_from_the_catalog_denies_the_rest_operation(monkeypatch):
    client = _rest_client(
        monkeypatch,
        connections=_connections_without(claim="records:read"),
        auth={
            "mode": "managed",
            "authority_id": "delegated_client",
            "grants": ["records:read"],
            "operations": {"records_export": {"grants": ["records:read"]}},
            "selected_operation_grants": True,
        },
        grant_record={"operations": ["records_export"], "credential": _authority()},
    )

    response = client.post("/guard", headers={"Authorization": "Bearer reader"})

    assert response.status_code == 403
    payload = response.json()
    assert payload["error"]["code"] == "delegated_capability_no_longer_available"
    path = _denial_path(payload)
    assert path["kind"] == "resource_claim"
    assert path["claim"] == "records:read"


# -- the per-tool claim check reads the catalog, not request-local Hub config ---
#
# Effective props are an input to publication, not to governed authorization. The
# per-tool map used to be built from request-local Connection Hub config, which
# only the platform authentication surface and the Hub's own routes bind — so a
# door served through a bundle route saw an empty map and skipped the whole
# per-tool block, claim checks included. These pin the claim to the catalog and
# keep the surface declaration as the source of roles and permissions.


def test_a_claim_removed_from_the_catalog_denies_the_mcp_tool(monkeypatch):
    """The mirror of the REST case, on a door that declares no tool policy."""
    client = _client(
        monkeypatch,
        connections=_connections_without(claim="records:read"),
        auth={
            "mode": "managed",
            "authority_id": "delegated_client",
            "selected_tool_grants": True,
        },
        grant_record={"operations": ["records_export"], "credential": _authority()},
    )

    response = client.post(
        "/guard", json=_rpc_tool_call(), headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 200
    body = json.loads(response.json()["result"]["content"][0]["text"])
    assert body["error"]["code"] == "delegated_capability_no_longer_available"
    path = body["ret"]["requested_capability"]
    assert path["kind"] == "resource_claim"
    assert path["claim"] == "records:read"


def test_the_surface_declaration_still_supplies_roles(monkeypatch):
    """Grants move to the catalog; roles and permissions do not, because a
    catalog row does not carry them."""
    client = _client(
        monkeypatch,
        auth={
            "mode": "managed",
            "authority_id": "delegated_client",
            "tools": {"records_export": {"roles": ["kdcube:role:nobody"]}},
            "selected_tool_grants": True,
        },
        grant_record={"operations": ["records_export"], "credential": _authority()},
    )

    response = client.post(
        "/guard", json=_rpc_tool_call(), headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 200
    assert "required role is missing" in response.json()["result"]["content"][0]["text"]


def test_a_refused_tool_call_is_shaped_like_a_call_tool_result(monkeypatch):
    """The guard answers before the MCP application runs, so it builds this
    envelope itself. `mcp_types.CallToolResult` carries `resultType`, and a
    client validating against that model discards an envelope without it —
    never reaching the body, whatever the body says."""
    client = _client(
        monkeypatch,
        connections=_connections_without(tool="records_export"),
        grant_record={"operations": ["records_export"], "credential": _authority()},
    )

    response = client.post(
        "/guard", json=_rpc_tool_call(), headers={"Authorization": "Bearer reader"},
    )

    result = response.json()["result"]
    assert result["resultType"] == "complete"
    assert result["isError"] is True


def test_every_refusal_carries_a_structured_body(monkeypatch):
    """A capability the card never held and one the catalog withdrew are
    different answers, and both are objects: a bare sentence cannot say which
    side refused, nor name the card or the operation."""
    withdrawn = _client(
        monkeypatch,
        connections=_connections_without(tool="records_export"),
        grant_record={"operations": ["records_export"], "credential": _authority()},
    ).post("/guard", json=_rpc_tool_call(), headers={"Authorization": "Bearer reader"})
    not_held = _client(
        monkeypatch,
        grant_record={"operations": [], "credential": _authority()},
    ).post("/guard", json=_rpc_tool_call(), headers={"Authorization": "Bearer reader"})

    for response, code in (
        (withdrawn, "delegated_capability_no_longer_available"),
        (not_held, "delegated_capability_not_granted"),
    ):
        body = json.loads(response.json()["result"]["content"][0]["text"])
        assert body["error"]["code"] == code
        path = body["ret"]["requested_capability"]
        assert path["kind"] == "outer_operation"
        assert path["outer_operation"] == "records_export"


def test_a_card_that_still_matches_the_catalog_is_admitted(monkeypatch):
    client = _client(
        monkeypatch,
        grant_record={"operations": ["records_export"], "credential": _authority()},
    )

    response = client.post(
        "/guard", json=_rpc_tool_call(), headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 200
    assert response.json() == {"ok": True}


def test_an_unreadable_catalog_is_retryable_unavailability_not_a_denial(monkeypatch):
    client = _client(
        monkeypatch,
        catalog_unavailable="durable_active_unreadable",
        grant_record={"operations": ["records_export"], "credential": _authority()},
    )

    response = client.post(
        "/guard", json=_rpc_tool_call(), headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 503
    payload = response.json()
    assert payload["error"]["code"] == "temporarily_unavailable"
    assert payload["error"]["retryable"] is True
    assert payload["ret"]["reason"] == "durable_active_unreadable"


def test_uninstalled_serving_resolvers_fail_closed(monkeypatch):
    """Absent readers are a composition failure, never "no requirement"."""
    client = _client(
        monkeypatch,
        grant_record={"operations": ["records_export"], "credential": _authority()},
    )
    delattr(client.app.state, "delegated_serving_resolvers")

    response = client.post(
        "/guard", json=_rpc_tool_call(), headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 503
    assert response.json()["ret"]["reason"] == "delegated_serving_resolvers_absent"


# -- durable card read-through --------------------------------------------------


async def _commit_card(store, card: AutomationAccessRecord, *, revoked: bool = False) -> None:
    from datetime import datetime, timezone

    authority = card_authority_from_record(card)
    if revoked:
        authority = replace_state(authority, CARD_STATE_REVOKED)
    subject = subject_hash_for(card.grantor_subject)
    pointer = await store.write_revision(
        subject_hash=subject, authority=authority, updated_at=datetime.now(timezone.utc)
    )
    await store.advance_current(subject_hash=subject, pointer=pointer)


def _durable_client(monkeypatch, store, *, redis=None):
    return _client(
        monkeypatch,
        grant_record=_pointer_grant(),
        redis=redis if redis is not None else _Redis(),
        cards=store,
    )


@pytest.mark.asyncio
async def test_an_evicted_projection_is_restored_from_the_committed_revision(
    monkeypatch, tmp_path
):
    """A lost projection is not a revoked card: the durable revision stands."""
    store = BundleStorageDelegatedCardStore(tmp_path)
    await _commit_card(store, _live_card())
    client = _durable_client(monkeypatch, store)

    response = client.post(
        "/guard", json=_rpc_tool_call(), headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True}


@pytest.mark.asyncio
async def test_an_expired_durable_card_denies(monkeypatch, tmp_path):
    store = BundleStorageDelegatedCardStore(tmp_path)
    await _commit_card(store, _live_card(expires_at=int(time.time()) - 60))
    client = _durable_client(monkeypatch, store)

    response = client.post(
        "/guard", json=_rpc_tool_call(), headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_a_revoked_durable_card_denies(monkeypatch, tmp_path):
    store = BundleStorageDelegatedCardStore(tmp_path)
    await _commit_card(store, _live_card(), revoked=True)
    client = _durable_client(monkeypatch, store)

    response = client.post(
        "/guard", json=_rpc_tool_call(), headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_unreadable_durable_state_is_unavailability_not_a_denial(
    monkeypatch, tmp_path
):
    store = BundleStorageDelegatedCardStore(tmp_path)
    card = _live_card()
    await _commit_card(store, card)
    # The pointer names a revision that is gone: corruption, not absence.
    subject = subject_hash_for(card.grantor_subject)
    current = await store.read_current(subject_hash=subject, access_id=card.access_id)
    store.revision_path(
        subject_hash=subject,
        access_id=card.access_id,
        revision_name=current.revision_name,
    ).unlink()
    client = _durable_client(monkeypatch, store)

    response = client.post(
        "/guard", json=_rpc_tool_call(), headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 503
    assert response.json()["error"] == "temporarily_unavailable"


def test_a_capability_the_catalog_still_offers_keeps_the_consent_path(monkeypatch):
    """A card that never held a capability is not a withdrawn capability.

    Collapsing the two would answer "no longer available" to someone who only
    has to grant it, and consent is not offered for a withdrawn capability.
    """
    client = _client(
        monkeypatch,
        grant_record={"operations": [], "credential": _authority()},
    )

    response = client.post(
        "/guard", json=_rpc_tool_call(), headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 200
    result = response.json()["result"]
    assert result["isError"] is True
    text = result["content"][0]["text"]
    body = json.loads(text)
    assert body["error"]["code"] == "delegated_capability_not_granted"
    assert body["ret"]["requested_capability"]["kind"] == "outer_operation"
    assert "delegated_capability_no_longer_available" not in text


def test_a_removed_capability_denial_reads_no_historical_catalog(monkeypatch):
    """Governed execution intersects with the active catalog and nothing else."""
    client = _client(
        monkeypatch,
        connections=_connections_without(resource=False),
        grant_record={"operations": ["records_export"], "credential": _authority()},
    )
    resolvers = getattr(client.app.state, SERVING_RESOLVERS_ATTR)
    catalog = resolvers.catalog
    reads: list[str] = []
    original = catalog.resolve_version

    async def _counted(version: str):
        reads.append(version)
        return await original(version)

    catalog.resolve_version = _counted

    response = client.post(
        "/guard", json=_rpc_tool_call(), headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "delegated_capability_no_longer_available"
    assert reads == []


# -- the administrator all-resource row is a surface, not a catch-all ---------


def test_a_withdrawn_resource_is_denied_even_when_the_catalog_keeps_a_wildcard_row(
    monkeypatch,
):
    """The invariant the whole slice exists for: an administrator can take a
    door away. With a `*` row present, matching by request URL alone would find
    it, and the bearer would keep authority nobody could revoke through the
    catalog."""
    client = _client(
        monkeypatch,
        connections=_connections_with_admin_wildcard(keep_guard_resource=False),
        grant_record={"operations": ["records_export"], "credential": _authority()},
    )

    response = client.post(
        "/guard", json=_rpc_tool_call(), headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 403
    body = response.json()
    assert body["error"]["code"] == "delegated_capability_no_longer_available"
    assert body["ret"]["requested_capability"]["kind"] == "resource"


def test_an_administrator_card_still_reaches_the_wildcard_row(monkeypatch):
    """The same row remains a real delegation surface for a card that holds it:
    `*` answers a selector that is itself `*`."""
    authority = _authority(scopes=["kdcube:role:super-admin"])
    authority["attrs"]["resource_grants"] = {"*": ["kdcube:role:super-admin"]}
    client = _client(
        monkeypatch,
        connections=_connections_with_admin_wildcard(keep_guard_resource=False),
        auth={
            "mode": "managed",
            "authority_id": "delegated_client",
            "tools": {"records_export": {"grants": ["kdcube:role:super-admin"]}},
            "selected_tool_grants": True,
        },
        grant_record={"operations": ["records_export"], "credential": authority},
    )

    response = client.post(
        "/guard", json=_rpc_tool_call(), headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 200
    assert response.json()["ok"] is True


@pytest.mark.parametrize(
    ("native_roles", "allowed"),
    [
        (("kdcube:role:super-admin",), True),
        (("kdcube:role:registered",), False),
    ],
)
def test_generic_admin_entrance_requires_current_native_admin(monkeypatch, native_roles, allowed):
    credential = _authority(scopes=["kdcube:role:super-admin"], resource="*")
    client = _rest_client(
        monkeypatch,
        native_roles=native_roles,
        connections=_connections_with_admin_wildcard(keep_guard_resource=False),
        grant_record={"credential": credential, "grantor_authority": {
            "grantor_roles": ["kdcube:role:super-admin"],
            "economics_budget_bypass": True,
        }},
    )

    @client.app.post("/platform-admin")
    async def platform_admin(request: Request):
        runtime = await surface_guard.delegated_platform_admin_runtime_projection(
            request, authority_id="delegated_client",
        )
        return JSONResponse(runtime)

    projection = client.post("/platform-admin", headers={"Authorization": "Bearer reader"}).json()

    assert bool(projection) is allowed
    if allowed:
        assert projection["roles"] == ["kdcube:role:super-admin"]
        assert projection["identity_authority"]["budget_bypass"] is True


@pytest.mark.parametrize(
    ("constraint", "required", "message"),
    [
        ("roles", ["kdcube:role:nobody"], "required role is missing"),
        ("permissions", ["kdcube:nobody"], "required permission is missing"),
    ],
)
def test_the_administrator_wildcard_keeps_surface_tool_constraints(
    monkeypatch, constraint, required, message,
):
    """The wildcard delegates endpoint-owned operations, not an escape from
    the endpoint's declared role and permission checks."""
    authority = _authority(scopes=["kdcube:role:super-admin"])
    authority["attrs"]["resource_grants"] = {"*": ["kdcube:role:super-admin"]}
    client = _client(
        monkeypatch,
        connections=_connections_with_admin_wildcard(keep_guard_resource=False),
        auth={
            "mode": "managed",
            "authority_id": "delegated_client",
            "tools": {"records_export": {constraint: required}},
            "selected_tool_grants": True,
        },
        grant_record={"operations": ["records_export"], "credential": authority},
    )

    response = client.post(
        "/guard", json=_rpc_tool_call(), headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 200
    assert message in response.json()["result"]["content"][0]["text"]


def test_a_surviving_resource_is_unaffected_by_the_wildcard_row(monkeypatch):
    """A specific row still answers its own requests when both exist."""
    client = _client(
        monkeypatch,
        connections=_connections_with_admin_wildcard(),
        grant_record={"operations": ["records_export"], "credential": _authority()},
    )

    response = client.post(
        "/guard", json=_rpc_tool_call(), headers={"Authorization": "Bearer reader"},
    )

    assert response.status_code == 200
    assert response.json()["ok"] is True


@pytest.mark.parametrize(
    "message,reason",
    [
        ("bundle session is not active", "session_missing"),
        ("bundle session token was invalidated", "user_version_changed"),
        ("bundle session token signature is invalid", "signature_invalid"),
        ("bundle session token is expired", "token_expired"),
        ("bundle session user is disabled", "user_disabled"),
        ("bundle session secret is not configured at platform.services.session_token.secret", "secret_unavailable"),
        ("something new", "other"),
    ],
)
def test_a_refused_delegated_bearer_is_logged_with_a_fixed_reason_class(message, reason):
    # On 2026-09-21 every refusal read as `invalid_bearer`, and a lost session row
    # (heals with one refresh) was diagnosed as a dead card (needs re-authorization).
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth import (
        surface_guard,
    )

    assert surface_guard._bearer_refusal_reason(RuntimeError(message)) == reason


@pytest.mark.asyncio
async def test_the_guard_logs_why_a_session_bearer_was_refused_and_never_the_token(monkeypatch, caplog):
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth import (
        surface_guard,
    )
    from kdcube_ai_app.auth.AuthManager import AuthenticationError
    import kdcube_ai_app.auth.bundle as bundle_auth

    class _Manager:
        def __init__(self, *args, **kwargs):
            pass

        async def authenticate(self, token):
            raise AuthenticationError("bundle session is not active")

    monkeypatch.setattr(bundle_auth, "BundleSessionAuthManager", _Manager)
    monkeypatch.setattr(bundle_auth, "get_bundle_session_authority", lambda **kwargs: object())
    monkeypatch.setattr(surface_guard, "oauth_tenant_project", lambda: ("t", "p"))

    with caplog.at_level("INFO"):
        assert await surface_guard._authenticate_delegated_client_access_token("kst1.secret-token-marker") is None

    assert "delegated bearer refused reason=session_missing" in caplog.text
    assert "secret-token-marker" not in caplog.text
