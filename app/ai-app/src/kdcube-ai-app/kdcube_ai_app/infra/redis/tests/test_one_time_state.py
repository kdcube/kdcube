# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Redis custody for one-time state payloads: sealed, bound to its record,
expiring with the attempt, and usable under Connection Hub's single-use store."""

from __future__ import annotations

import time
import uuid

import pytest

from connection_hub.one_time_state import RedisRunBoundPointerStore, SecretBackedOneTimeStateStore

from kdcube_ai_app.auth.tests.test_bundle_sessions import FakeRedis
from kdcube_ai_app.infra.redis.one_time_state import (
    OneTimeStatePayloadError,
    RedisOneTimeStatePayloadStore,
)


def _store(redis: FakeRedis, *, secret="seal-secret", namespace="login-attempts") -> RedisOneTimeStatePayloadStore:
    return RedisOneTimeStatePayloadStore(redis, prefix="kdcube:test", namespace=namespace, seal_secret=secret)


@pytest.mark.asyncio
async def test_a_record_is_sealed_and_expires_with_its_own_ttl():
    redis = FakeRedis()
    store = _store(redis)
    ref = uuid.uuid4().hex

    await store.set(secret_ref=ref, value='{"code_verifier":"plain-verifier"}', expires_at=int(time.time()) + 300)

    key = store.key(ref)
    assert key == f"kdcube:test:payload:login-attempts:{ref}"
    assert "plain-verifier" not in redis.values[key]
    assert 0 < redis.ttls[key] <= 300
    assert await store.get(secret_ref=ref) == '{"code_verifier":"plain-verifier"}'

    await store.delete(secret_ref=ref)
    assert await store.get(secret_ref=ref) is None


@pytest.mark.asyncio
async def test_a_value_opens_only_under_its_secret_namespace_and_record():
    redis = FakeRedis()
    store = _store(redis)
    first, second = uuid.uuid4().hex, uuid.uuid4().hex
    await store.set(secret_ref=first, value="payload", expires_at=int(time.time()) + 60)

    assert await _store(redis, secret="another-secret").get(secret_ref=first) is None

    other_namespace = _store(redis, namespace="account-connect")
    redis.values[other_namespace.key(first)] = redis.values[store.key(first)]
    assert await other_namespace.get(secret_ref=first) is None

    redis.values[store.key(second)] = redis.values[store.key(first)]
    assert await store.get(secret_ref=second) is None

    redis.values[store.key(first)] = "not-sealed"
    assert await store.get(secret_ref=first) is None


@pytest.mark.asyncio
async def test_the_seal_secret_may_come_from_an_async_source():
    redis = FakeRedis()
    calls: list[int] = []

    async def resolve():
        calls.append(1)
        return "resolved-secret"

    store = RedisOneTimeStatePayloadStore(redis, prefix="kdcube:test", namespace="login-attempts", seal_secret=resolve)
    ref = uuid.uuid4().hex
    await store.set(secret_ref=ref, value="v", expires_at=int(time.time()) + 60)
    assert await store.get(secret_ref=ref) == "v"
    assert calls == [1]
    assert await _store(redis, secret="resolved-secret").get(secret_ref=ref) == "v"


@pytest.mark.asyncio
async def test_refusals():
    redis = FakeRedis()
    store = _store(redis)
    with pytest.raises(OneTimeStatePayloadError, match="one_time_payload_already_expired"):
        await store.set(secret_ref=uuid.uuid4().hex, value="v", expires_at=int(time.time()))
    with pytest.raises(OneTimeStatePayloadError, match="one_time_payload_ref_invalid"):
        store.key("../other")
    with pytest.raises(OneTimeStatePayloadError, match="one_time_payload_seal_secret_missing"):
        await _store(redis, secret="  ").set(secret_ref=uuid.uuid4().hex, value="v", expires_at=int(time.time()) + 60)
    with pytest.raises(OneTimeStatePayloadError, match="one_time_payload_namespace_invalid"):
        _store(redis, namespace="Not Valid")
    assert redis.values == {}
    assert await store.purge_expired(now=int(time.time()), limit=100) == 0


@pytest.mark.asyncio
async def test_under_the_single_use_store_nothing_outlives_a_claim_or_a_restart():
    redis = FakeRedis()
    payloads = _store(redis)
    one_time = SecretBackedOneTimeStateStore(
        pointers=RedisRunBoundPointerStore(redis, prefix="kdcube:test"),
        secrets=payloads,
        purpose="browser-login",
    )

    await one_time.put("state-a", {"k": "v"}, ttl_seconds=120)
    assert all(0 < redis.ttls[key] <= 120 for key in redis.values)
    assert await one_time.pop("state-a") == {"k": "v"}
    assert await one_time.pop("state-a") is None
    assert redis.values == {}

    await one_time.put("state-b", {"k": "v"}, ttl_seconds=120)
    redis.run_id = "restored-from-an-older-snapshot"
    assert await one_time.pop("state-b") is None
    assert redis.values == {}
