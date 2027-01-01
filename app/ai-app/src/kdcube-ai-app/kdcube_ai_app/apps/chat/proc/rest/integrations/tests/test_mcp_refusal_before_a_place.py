# SPDX-License-Identifier: MIT

from __future__ import annotations

import json

import pytest
from starlette.requests import Request

from kdcube_ai_app.apps.chat.proc.rest.integrations import integrations


def _request(method: str, body: bytes = b"", headers: dict[str, str] | None = None) -> Request:
    delivered = False

    async def _receive():
        nonlocal delivered
        if delivered:
            return {"type": "http.disconnect"}
        delivered = True
        return {"type": "http.request", "body": body, "more_body": False}

    raw_headers = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": "/api/integrations/bundles/t/p/app@1-0/public/mcp/alias",
            "raw_path": b"/api/integrations/bundles/t/p/app@1-0/public/mcp/alias",
            "query_string": b"",
            "headers": raw_headers,
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
        },
        _receive,
    )


class _CountingLimit:
    def __init__(self):
        self.acquired = 0

    async def __aenter__(self):
        self.acquired += 1

    async def __aexit__(self, *exc):
        return False


@pytest.fixture
def limit(monkeypatch):
    sem = _CountingLimit()
    reached = []

    async def inner(**kwargs):
        reached.append(kwargs)
        return "reached"

    monkeypatch.setattr(integrations, "_get_integrations_semaphore", lambda: sem)
    monkeypatch.setattr(integrations, "_call_bundle_mcp_inner", inner)
    monkeypatch.setattr(integrations, "_build_mcp_request_session", lambda request: None)
    sem.reached = reached
    return sem


async def _call(request):
    return await integrations._call_bundle_mcp_limited(
        tenant="t", project="p", bundle_id="app@1-0", request=request,
        endpoint_alias="alias", route="public", mcp_path="",
    )


@pytest.mark.asyncio
async def test_subscriptions_listen_is_refused_with_method_not_found_before_a_place(limit):
    body = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "subscriptions/listen", "params": {}}).encode()
    response = await _call(_request("POST", body, {"content-type": "application/json"}))
    assert response.status_code == 200
    assert json.loads(response.body) == {
        "jsonrpc": "2.0", "id": 7, "error": {"code": -32601, "message": "Method not found"},
    }
    assert limit.acquired == 0 and limit.reached == []


@pytest.mark.asyncio
async def test_a_batch_holding_subscriptions_listen_is_refused_before_a_place(limit):
    body = json.dumps([
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 2, "method": "subscriptions/listen"},
    ]).encode()
    response = await _call(_request("POST", body, {"content-type": "application/json"}))
    assert response.status_code == 200 and json.loads(response.body)["error"]["code"] == -32601
    assert limit.acquired == 0 and limit.reached == []


@pytest.mark.asyncio
async def test_a_post_without_a_method_is_405_before_a_place(limit):
    response = await _call(_request("POST", b"not json", {"content-type": "application/json"}))
    assert response.status_code == 405 and response.headers["allow"] == "POST"
    assert limit.acquired == 0 and limit.reached == []


@pytest.mark.asyncio
async def test_a_get_for_an_event_stream_is_405_before_a_place(limit):
    response = await _call(_request("GET", headers={"accept": "text/event-stream"}))
    assert response.status_code == 405 and response.headers["allow"] == "POST"
    assert limit.acquired == 0 and limit.reached == []


@pytest.mark.asyncio
async def test_an_ordinary_browser_get_goes_on_as_before(limit):
    response = await _call(_request("GET", headers={"accept": "text/html"}))
    assert response == "reached"
    assert limit.acquired == 1 and len(limit.reached) == 1


@pytest.mark.asyncio
async def test_an_ordinary_call_goes_on_as_before(limit):
    body = json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}).encode()
    response = await _call(_request("POST", body, {"content-type": "application/json"}))
    assert response == "reached"
    assert limit.acquired == 1 and len(limit.reached) == 1


# The handler behind the check still gets its body whole: a real request through
# Starlette's TestClient, the real limited call, and an inner call that reads the
# body and gives it back.
def _echo_app(monkeypatch):
    from fastapi import FastAPI
    from fastapi.responses import Response as _Response

    limit = _CountingLimit()

    async def inner(*, request, **kwargs):
        return _Response(content=await request.body(), media_type="application/json")

    monkeypatch.setattr(integrations, "_get_integrations_semaphore", lambda: limit)
    monkeypatch.setattr(integrations, "_call_bundle_mcp_inner", inner)
    monkeypatch.setattr(integrations, "_build_mcp_request_session", lambda request: None)

    app = FastAPI()

    @app.post("/mcp/{alias}")
    async def endpoint(alias: str, request: Request):
        return await integrations._call_bundle_mcp_limited(
            tenant="t", project="p", bundle_id="app@1-0", request=request,
            endpoint_alias=alias, route="public", mcp_path="",
        )

    return app, limit


@pytest.mark.parametrize("size", [40, 1 << 20])
def test_an_ordinary_call_reaches_the_handler_with_its_body_whole(monkeypatch, size):
    from fastapi.testclient import TestClient

    app, limit = _echo_app(monkeypatch)
    body = json.dumps({
        "jsonrpc": "2.0", "id": 9, "method": "tools/call",
        "params": {"name": "x", "arguments": {"text": "a" * max(0, size - 80)}},
    }).encode()
    response = TestClient(app).post("/mcp/alias", content=body, headers={"content-type": "application/json"})
    assert response.status_code == 200
    assert response.content == body
    assert limit.acquired == 1
