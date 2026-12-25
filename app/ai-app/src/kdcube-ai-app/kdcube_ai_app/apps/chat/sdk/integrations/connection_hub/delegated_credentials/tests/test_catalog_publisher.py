# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Catalog publication under the shared critical section, against real Redis."""

from __future__ import annotations

import asyncio
import copy
import os
import uuid

import pytest

from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.catalog.publisher import (
    CatalogPublicationError,
    SIGNATURE_FILENAME,
    ensure_delegated_catalog,
)
from connection_hub.delegated_credentials.catalog.resolver import (
    DelegatedCatalogResolver,
)
from connection_hub.delegated_credentials.catalog.runtime_cache import (
    DelegatedCatalogRuntimeCache,
)
from connection_hub.delegated_credentials.catalog.store import (
    BundleStorageDelegatedCatalogStore,
)

CONNECTIONS = {
    "delegated_credentials": {
        "oauth": {
            "enabled": True,
            "resources": [
                {"resource": "https://ex/mcp", "grants": ["named_services:use", "slack:read"]}
            ],
        }
    }
}


pytestmark = pytest.mark.skipif(
    not os.environ.get("REDIS_URL"),
    reason="REDIS_URL is not set; catalog publication tests are skipped",
)


@pytest.fixture
async def redis_client():
    import redis.asyncio as redis_asyncio

    client = redis_asyncio.from_url(os.environ["REDIS_URL"])
    try:
        await client.ping()
    except Exception as exc:  # pragma: no cover - environment guard
        pytest.skip(f"Redis at REDIS_URL is unreachable: {exc}")
    yield client
    await client.aclose()


@pytest.fixture
def cache(redis_client) -> DelegatedCatalogRuntimeCache:
    return DelegatedCatalogRuntimeCache(
        redis_client, tenant=f"t-{uuid.uuid4().hex[:8]}", project=f"p-{uuid.uuid4().hex[:8]}"
    )


async def _ensure(connections, store, cache, **kwargs):
    return await ensure_delegated_catalog(
        connections=connections, store=store, cache=cache, **kwargs
    )


@pytest.mark.asyncio
async def test_first_publication_creates_one_version_and_active(tmp_path, cache):
    store = BundleStorageDelegatedCatalogStore(tmp_path)
    result = await _ensure(CONNECTIONS, store, cache, reason="app_deploy:startup")

    assert result.created is True
    active = await store.read_active()
    assert active.version == result.version
    assert active.connections == CONNECTIONS
    assert await store.version_exists(result.version) is True
    assert (await cache.read_active()).version == result.version


@pytest.mark.asyncio
async def test_unchanged_connections_do_not_create_a_second_version(tmp_path, cache):
    store = BundleStorageDelegatedCatalogStore(tmp_path)
    first = await _ensure(CONNECTIONS, store, cache, reason="app_deploy:startup")
    second = await _ensure(CONNECTIONS, store, cache, reason="app_deploy:props_changed")

    assert second.version == first.version
    assert second.created is False
    versions_dir = store.root / "versions"
    assert len(list(versions_dir.iterdir())) == 1


@pytest.mark.asyncio
async def test_map_key_reordering_does_not_create_a_version(tmp_path, cache):
    store = BundleStorageDelegatedCatalogStore(tmp_path)
    first = await _ensure(CONNECTIONS, store, cache)

    reordered = {
        "delegated_credentials": {
            "oauth": {
                "resources": [
                    {"grants": ["named_services:use", "slack:read"], "resource": "https://ex/mcp"}
                ],
                "enabled": True,
            }
        }
    }
    second = await _ensure(reordered, store, cache)
    assert second.version == first.version
    assert second.created is False


@pytest.mark.asyncio
async def test_a_real_change_creates_a_new_active_version(tmp_path, cache):
    store = BundleStorageDelegatedCatalogStore(tmp_path)
    first = await _ensure(CONNECTIONS, store, cache)

    changed = copy.deepcopy(CONNECTIONS)
    changed["delegated_credentials"]["oauth"]["resources"][0]["grants"] = ["slack:read"]
    second = await _ensure(changed, store, cache)

    assert second.version != first.version
    assert second.created is True
    assert (await store.read_active()).version == second.version
    # The previous immutable version remains available as a card baseline.
    assert await store.version_exists(first.version) is True


@pytest.mark.asyncio
async def test_concurrent_publishers_converge_on_one_version(tmp_path, cache):
    store = BundleStorageDelegatedCatalogStore(tmp_path)
    results = await asyncio.gather(
        *(_ensure(CONNECTIONS, store, cache, reason=f"worker-{index}") for index in range(5))
    )

    versions = {result.version for result in results}
    assert len(versions) == 1
    assert len(list((store.root / "versions").iterdir())) == 1


@pytest.mark.asyncio
async def test_restart_restores_redis_without_creating_a_version(tmp_path, cache, redis_client):
    store = BundleStorageDelegatedCatalogStore(tmp_path)
    first = await _ensure(CONNECTIONS, store, cache)

    await redis_client.delete(cache.active_key())
    await redis_client.delete(cache.version_key(first.version))

    second = await _ensure(CONNECTIONS, store, cache, reason="app_deploy:startup")
    assert second.version == first.version
    assert second.created is False
    assert (await cache.read_active()).version == first.version
    assert len(list((store.root / "versions").iterdir())) == 1


@pytest.mark.asyncio
async def test_unhashable_connections_are_a_publication_error(tmp_path, cache):
    store = BundleStorageDelegatedCatalogStore(tmp_path)
    with pytest.raises(CatalogPublicationError) as exc:
        await _ensure({"resources": {object()}}, store, cache)
    # Unsupported wire values are refused before the content-hash step.
    assert exc.value.reason == "connections_not_wire_safe"
    assert await store.read_active() is None


@pytest.mark.asyncio
async def test_published_catalog_is_resolvable_for_request_serving(tmp_path, cache):
    store = BundleStorageDelegatedCatalogStore(tmp_path)
    published = await _ensure(CONNECTIONS, store, cache)

    resolver = DelegatedCatalogResolver(cache=cache, store=store)
    active = await resolver.resolve_active()
    assert active.version == published.version
    assert (await resolver.resolve_version(published.version)).connections == CONNECTIONS


# -- publishing what is current, not what was captured ------------------------
#
# A publisher that read its props before another generation was published would
# otherwise register that older content under a later version stamp. No version
# comparison can refuse it: the stamp is minted at publication, so the stale
# document looks newer on both the durable and the serving side.


def _changed(**resource_overrides) -> dict:
    body = copy.deepcopy(CONNECTIONS)
    body["delegated_credentials"]["oauth"]["resources"][0].update(resource_overrides)
    return body


@pytest.mark.asyncio
async def test_a_stale_publisher_registers_current_connections(tmp_path, cache):
    store = BundleStorageDelegatedCatalogStore(tmp_path)
    current = _changed(grants=["named_services:use", "slack:read", "slack:write"])
    published = await _ensure(current, store, cache)

    async def _reread():
        return current

    # This publisher captured CONNECTIONS before `current` was published.
    stale = await _ensure(CONNECTIONS, store, cache, reread=_reread)

    assert stale.version == published.version
    assert stale.created is False
    assert (await store.read_active()).connections == current
    assert (await cache.read_active()).connections == current


@pytest.mark.asyncio
async def test_the_reread_value_is_published_not_the_captured_one(tmp_path, cache):
    store = BundleStorageDelegatedCatalogStore(tmp_path)
    await _ensure(CONNECTIONS, store, cache)
    captured = _changed(grants=["named_services:use"])
    moved = _changed(grants=["named_services:use", "slack:read", "mail:read"])

    async def _reread():
        return moved

    # `captured` differs from what is registered, so the publisher enters the
    # section rather than taking the signature fast path.
    result = await _ensure(captured, store, cache, reread=_reread)

    active = await store.read_active()
    assert result.created is True
    assert active.connections == moved
    assert result.content_hash == active.content_hash
    assert (store.root / SIGNATURE_FILENAME).read_text(encoding="utf-8").strip() == active.content_hash


@pytest.mark.asyncio
async def test_a_publisher_whose_capture_is_registered_skips_before_the_section(tmp_path, cache):
    store = BundleStorageDelegatedCatalogStore(tmp_path)
    first = await _ensure(CONNECTIONS, store, cache)
    reread_calls = 0

    async def _reread():
        nonlocal reread_calls
        reread_calls += 1
        return CONNECTIONS

    second = await _ensure(CONNECTIONS, store, cache, reread=_reread)

    assert second.version == first.version
    assert reread_calls == 0


@pytest.mark.asyncio
async def test_without_a_reread_the_captured_value_is_published(tmp_path, cache):
    store = BundleStorageDelegatedCatalogStore(tmp_path)
    result = await _ensure(CONNECTIONS, store, cache)

    assert (await store.read_active()).connections == CONNECTIONS
    assert result.created is True


@pytest.mark.asyncio
async def test_an_unhashable_reread_is_a_publication_error(tmp_path, cache):
    store = BundleStorageDelegatedCatalogStore(tmp_path)

    async def _reread():
        return {"resources": {object()}}

    with pytest.raises(CatalogPublicationError) as exc:
        await _ensure(CONNECTIONS, store, cache, reread=_reread)
    assert exc.value.reason == "connections_not_wire_safe"
    assert await store.read_active() is None


@pytest.mark.asyncio
async def test_a_setting_that_is_no_part_of_the_catalogue_is_never_published(tmp_path, cache):
    """Connection Hub publishes from the settings it runs with, the platform from the assembled ones: one version."""
    store = BundleStorageDelegatedCatalogStore(tmp_path)
    with_entry = copy.deepcopy(CONNECTIONS)
    with_entry["delegated_credentials"]["oauth"]["device_approvals"] = [{"application": "example@1-0"}]

    async def reread():
        return with_entry

    first = await _ensure(CONNECTIONS, store, cache)
    for again in (None, reread):
        assert (await _ensure(with_entry, store, cache, reread=again)).version == first.version
    changed = copy.deepcopy(with_entry)
    changed["delegated_credentials"]["oauth"]["resources"].append({"resource": "https://ex/other"})

    async def reread_changed():
        return changed

    await _ensure(with_entry | {"later": 1}, store, cache, reread=reread_changed)
    active = await store.read_active()
    assert active.version != first.version and "device_approvals" not in active.connections["delegated_credentials"]["oauth"]
    assert with_entry["delegated_credentials"]["oauth"]["device_approvals"]
