from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest

from kdcube_ai_app.infra import accounting
from kdcube_ai_app.infra.embedding import embedding
from kdcube_ai_app.infra.service_hub import inventory


def _service(custom: bool):
    service = inventory.ModelServiceBase.__new__(inventory.ModelServiceBase)
    service._emb_model = SimpleNamespace(
        provider=SimpleNamespace(provider=inventory.AIProviderName.open_ai, apiToken="test"),
        systemName="text-embedding-test",
    )
    service._custom_embeddings = (
        inventory.CustomEmbeddings("https://embedding.invalid", model="test", size=2)
        if custom else None
    )
    return service


class _Response:
    def raise_for_status(self):
        pass

    def json(self):
        return {"data": [{"embedding": [1.0, 2.0]}], "embedding": [1.0, 2.0]}


@pytest.mark.asyncio
@pytest.mark.parametrize("custom", [False, True])
async def test_embedding_keeps_loop_live_and_accounts_before_return(monkeypatch, custom):
    loop = asyncio.get_running_loop()
    started = threading.Event()
    released = threading.Event()
    blocked = []
    events = []
    requests = []

    def post(url, **kwargs):
        requests.append(kwargs["json"])
        started.set()
        # A parallel coroutine must be able to release the provider request.
        if not released.wait(timeout=1):
            blocked.append(True)
        return _Response()

    class Storage:
        async def store_event(self, event):
            assert asyncio.get_running_loop() is loop
            events.append(event)
            return True

    async def parallel_request():
        while not started.is_set():
            await asyncio.sleep(0)
        released.set()

    monkeypatch.setattr(embedding.requests, "post", post)
    storage_token = accounting._storage_var.set(Storage())
    parallel = asyncio.create_task(parallel_request())
    try:
        with accounting.with_accounting(
            "embedding.test", tenant_id="tenant", project_id="project", user_id="user",
            metadata={"scope_id": "search-1"},
        ):
            vectors = await _service(custom).embed_texts(["first text", "second text"])
        assert not blocked, "provider request blocked the caller's event loop"
        assert vectors == [[1.0, 2.0], [1.0, 2.0]]
        assert len(requests) == 2
        assert len(events) == (1 if custom else 2)
        assert sum(event.usage.requests for event in events) == 2
        assert all(event.success and event.usage.embedding_dimensions == 2 for event in events)
        assert all(event.context["user_id"] == "user" for event in events)
        assert all(event.context["tenant_id"] == "tenant" for event in events)
        assert all(event.metadata["scope_id"] == "search-1" for event in events)
    finally:
        released.set()
        await parallel
        accounting._storage_var.reset(storage_token)


@pytest.mark.asyncio
async def test_embedding_provider_error_is_accounted_before_it_propagates(monkeypatch):
    events = []
    loop = asyncio.get_running_loop()

    class Storage:
        async def store_event(self, event):
            assert asyncio.get_running_loop() is loop
            events.append(event)
            return True

    def fail(*args, **kwargs):
        raise ConnectionError("provider unavailable")

    monkeypatch.setattr(embedding.requests, "post", fail)
    storage_token = accounting._storage_var.set(Storage())
    try:
        with accounting.with_accounting("embedding.test", user_id="user"):
            with pytest.raises(ConnectionError, match="provider unavailable"):
                await _service(False).embed_texts(["text"])
        assert len(events) == 1
        assert events[0].success is False
        assert events[0].context["user_id"] == "user"
    finally:
        accounting._storage_var.reset(storage_token)


@pytest.mark.asyncio
@pytest.mark.parametrize("custom", [False, True])
async def test_empty_embedding_batch_makes_no_provider_call(monkeypatch, custom):
    def unexpected(*args, **kwargs):
        pytest.fail("an empty batch must not call the provider")

    monkeypatch.setattr(embedding.requests, "post", unexpected)
    assert await _service(custom).embed_texts([]) == []


@pytest.mark.parametrize("custom", [False, True])
def test_sync_embedding_adapter_keeps_single_accounting_event(monkeypatch, custom):
    events = []

    class Storage:
        async def store_event(self, event):
            events.append(event)
            return True

    monkeypatch.setattr(embedding.requests, "post", lambda *args, **kwargs: _Response())
    storage_token = accounting._storage_var.set(Storage())
    try:
        with accounting.with_accounting("embedding.sync", user_id="sync-user"):
            service = _service(custom)
            result = (service._custom_embeddings.embed_documents(["text"])
                      if custom else [embedding.get_embedding(service._emb_model, "text")])
        assert result == [[1.0, 2.0]]
        assert len(events) == 1
        assert events[0].usage.requests == 1
        assert events[0].context["user_id"] == "sync-user"
    finally:
        accounting._storage_var.reset(storage_token)
