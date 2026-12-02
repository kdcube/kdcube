from __future__ import annotations

import json

import pytest

from kdcube_ai_app.auth.AuthManager import AuthenticationError
from kdcube_ai_app.auth.bundle import (
    BundleSessionAuthManager,
    BundleSessionAuthority,
    BundleSessionInvalid,
)

class _FakePipeline:
    def __init__(self, redis: "FakeRedis") -> None:
        self._redis = redis
        self._operations = []

    def info(self, section):
        self._operations.append(("info", (section,)))
        return self

    def get(self, key):
        self._operations.append(("get", (key,)))
        return self

    def delete(self, key):
        self._operations.append(("delete", (key,)))
        return self

    async def execute(self):
        return [
            await getattr(self._redis, operation)(*args)
            for operation, args in self._operations
        ]


class FakeRedis:
    def __init__(self):
        self.values: dict[str, str] = {}
        self.sets: dict[str, set[str]] = {}
        self.ttls: dict[str, int] = {}
        self.run_id = "test-redis-run"

    async def info(self, section):
        assert section == "server"
        return {"run_id": self.run_id}

    def pipeline(self, *, transaction=True):
        assert transaction is True
        return _FakePipeline(self)

    async def get(self, key):
        return self.values.get(key)

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.values:
            return False
        self.values[key] = str(value)
        if ex is not None:
            self.ttls[key] = int(ex)
        return True

    async def setex(self, key, ttl, value):
        del ttl
        self.values[key] = str(value)
        return True

    async def delete(self, *keys):
        removed = 0
        for key in keys:
            if key in self.values:
                removed += 1
                self.values.pop(key, None)
            if key in self.sets:
                removed += 1
                self.sets.pop(key, None)
        return removed

    async def incr(self, key):
        value = int(self.values.get(key) or 0) + 1
        self.values[key] = str(value)
        return value

    async def sadd(self, key, *values):
        target = self.sets.setdefault(key, set())
        before = len(target)
        target.update(str(value) for value in values)
        return len(target) - before

    async def smembers(self, key):
        return set(self.sets.get(key, set()))

    async def expire(self, key, ttl):
        del key, ttl
        return True

    async def eval(self, _script, _numkeys, key, *arguments):
        if len(arguments) == 1:
            [token] = arguments
            if self.values.get(key) != token:
                return 0
            return await self.delete(key)
        encoded, revision, run_id = arguments
        existing = json.loads(self.values[key]) if key in self.values else None
        if (
            isinstance(existing, dict)
            and existing.get("redis_run_id") == run_id
        ):
            existing_revision = int(existing.get("edge_revision") or 0)
            if existing_revision > int(revision):
                return 0
            if existing_revision == int(revision):
                return 1 if self.values[key] == encoded else -1
        self.values[key] = encoded
        return 1


@pytest.mark.asyncio
async def test_bundle_session_register_login_validate_logout():
    authority = BundleSessionAuthority(
        tenant="tenant-a",
        project="project-a",
        redis=FakeRedis(),
        secret="session-secret",
    )

    await authority.register_user(
        sub="google:123",
        username="alice",
        email="alice@example.test",
        roles=["kdcube:role:registered"],
        permissions=["kdcube:*:chat:*;read;write"],
        provider="google",
        provider_subject="123",
    )
    grant = await authority.login(sub="google:123", provider="google", provider_subject="123")

    verified = await authority.validate_token(grant.token)
    assert verified.session_id == grant.session_id
    assert verified.user.sub == "google:123"
    assert verified.user.roles == ["kdcube:role:registered"]

    assert await authority.logout(token=grant.token) is True
    with pytest.raises(BundleSessionInvalid):
        await authority.validate_token(grant.token)


@pytest.mark.asyncio
async def test_bundle_session_delete_user_invalidates_existing_session():
    authority = BundleSessionAuthority(
        tenant="tenant-a",
        project="project-a",
        redis=FakeRedis(),
        secret="session-secret",
    )

    await authority.register_user(sub="telegram:42", username="bob", roles=["kdcube:role:registered"])
    grant = await authority.login(sub="telegram:42")

    assert await authority.delete_user("telegram:42") is True
    with pytest.raises(BundleSessionInvalid):
        await authority.validate_token(grant.token)


@pytest.mark.asyncio
async def test_bundle_session_invalidate_user_bumps_version():
    authority = BundleSessionAuthority(
        tenant="tenant-a",
        project="project-a",
        redis=FakeRedis(),
        secret="session-secret",
    )

    await authority.register_user(sub="oidc:abc", username="carol", roles=["kdcube:role:registered"])
    grant = await authority.login(sub="oidc:abc")

    await authority.invalidate_user("oidc:abc")
    with pytest.raises(BundleSessionInvalid, match="not active|invalidated"):
        await authority.validate_token(grant.token)


@pytest.mark.asyncio
async def test_bundle_session_auth_manager_returns_gateway_user():
    authority = BundleSessionAuthority(
        tenant="tenant-a",
        project="project-a",
        redis=FakeRedis(),
        secret="session-secret",
    )
    await authority.register_user(
        sub="google:admin",
        username="admin",
        email="admin@example.test",
        roles=["kdcube:role:super-admin"],
    )
    grant = await authority.login(sub="google:admin")
    manager = BundleSessionAuthManager(authority=authority)

    user = await manager.authenticate(grant.token)
    assert user.sub == "google:admin"
    assert user.username == "admin"
    assert user.email == "admin@example.test"
    assert user.roles == ["kdcube:role:super-admin"]

    with pytest.raises(AuthenticationError):
        await manager.authenticate("bad-token")


@pytest.mark.asyncio
async def test_bundle_session_registration_embeds_credential_claim():
    authority = BundleSessionAuthority(
        tenant="tenant-a",
        project="project-a",
        redis=FakeRedis(),
        secret="session-secret",
    )
    credential = {
        "schema": "kdcube.credential.v1",
        "credential_id": "cred_test",
        "credential_kind": "delegated_client_access",
        "issuer_authority_id": "delegated_client",
        "issuer_authenticator_id": "delegated_client.bearer",
        "subject": "integration:claude:google:admin@example.test",
        "audience": "kdcube:delegated_client",
        "attrs": {
            "grantor_subject": "google:admin@example.test",
            "client_id": "claude",
            "scopes": ["records:read"],
            "operations": ["records.search"],
            "resource_grants": {"https://mcp.example.test": ["records:read"]},
            "account_scope": {"google": {"admin@example.test": ["drive.read"]}},
            "identity_scope": "grantor",
        },
        "unexpected": {"must_not_be_signed": True},
    }

    grant = await authority.login_or_register(
        sub="integration:claude:google:admin@example.test",
        username="claude-feedback-reader",
        roles=["kdcube:role:feedback-reader"],
        provider="integration",
        provider_subject="google:admin@example.test",
        metadata={"credential": credential},
    )

    assert grant.claims["credential"]["schema"] == "kdcube.credential.v1"
    assert grant.claims["credential"]["issuer_authority_id"] == "delegated_client"
    assert grant.claims["credential"]["attrs"] == credential["attrs"]
    assert "unexpected" not in grant.claims["credential"]
    verified = await authority.validate_token(grant.token)
    assert verified.claims["credential"]["subject"] == credential["subject"]
    assert verified.claims["credential"]["attrs"] == credential["attrs"]
    assert "unexpected" not in verified.claims["credential"]
