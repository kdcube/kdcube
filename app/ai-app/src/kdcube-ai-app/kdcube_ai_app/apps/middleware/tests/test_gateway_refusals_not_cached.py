# SPDX-License-Identifier: MIT
"""A gateway refusal names nobody, and asks not to be stored.

A 429 or 503 is a decision about one request. ``Cache-Control: no-store`` keeps a cache that
honours it from storing the refusal, but CloudFront does not honour it for some error statuses
(503 among them): it keeps them for its error-caching minimum TTL and serves them to every
viewer of that path. So no refusal carries the caller's session id or user type, in its headers
or its body, through the whole stack of ingress and proc; it keeps its status and Retry-After.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request
from starlette.responses import PlainTextResponse

from kdcube_ai_app.apps.chat.ingress import web_app as ingress
from kdcube_ai_app.apps.chat.proc import web_app as proc
from kdcube_ai_app.apps.middleware.gateway import FastAPIGatewayAdapter
from kdcube_ai_app.auth.AuthManager import AuthenticationError, AuthorizationError
from kdcube_ai_app.auth.sessions import UserType
from kdcube_ai_app.infra.gateway.backpressure import BackpressureError
from kdcube_ai_app.infra.gateway.definitions import GatewayError
from kdcube_ai_app.infra.gateway.rate_limiter import RateLimitError

SESSION = SimpleNamespace(session_id="session-of-alice", user_type=UserType.REGISTERED, user_id="alice")

REFUSALS = {
    "rate-limit": (lambda: RateLimitError("Hourly limit exceeded", 60, SESSION), 429),
    "backpressure": (lambda: BackpressureError("System under pressure", 5, SESSION), 503),
    "gateway": (lambda: GatewayError("Circuit open", 503, 7), 503),
    "authentication": (lambda: AuthenticationError("No token"), 401),
    "authorization": (lambda: AuthorizationError("Not allowed"), 403),
}


def _request(path: str = "/api/integrations/bundles/t/p/app@1-0/public/widgets/w/assets/index-a1.js") -> Request:
    return Request({
        "type": "http",
        "method": "GET",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(b"user-agent", b"browser"), (b"host", b"app.example.com")],
        "client": ("10.0.0.10", 50000),
        "server": ("app.example.com", 443),
        "scheme": "https",
    })


def _adapter(error: Exception) -> FastAPIGatewayAdapter:
    async def _resolve(request, context, allow_connection_hub=True):
        return SESSION

    async def _refuse(*args, **kwargs):
        raise error

    adapter = FastAPIGatewayAdapter.__new__(FastAPIGatewayAdapter)
    adapter.gateway = SimpleNamespace(process_request=_refuse)
    adapter.request_auth_resolver = SimpleNamespace(resolve_session=_resolve)
    return adapter


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", sorted(REFUSALS))
async def test_every_gateway_refusal_forbids_storing(kind):
    make, status = REFUSALS[kind]

    with pytest.raises(HTTPException) as refused:
        await _adapter(make()).process_request(_request())

    assert refused.value.status_code == status
    assert refused.value.headers["Cache-Control"] == "no-store"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["rate-limit", "backpressure"])
async def test_a_refusal_keeps_its_retry_and_names_nobody(kind):
    make, _status = REFUSALS[kind]
    with pytest.raises(HTTPException) as refused:
        await _adapter(make()).process_request(_request())

    headers = refused.value.headers
    assert headers["Retry-After"] in {"60", "5"}
    assert "X-Session-ID" not in headers and "X-User-Type" not in headers
    assert refused.value.detail == {"detail": make().message}


@pytest.mark.asyncio
async def test_an_ownership_refusal_forbids_storing():
    request = Request({**_request().scope, "query_string": b"user_session_id=someone-else"})
    other = SimpleNamespace(session_id="someone-else", user_type=UserType.REGISTERED, user_id="bob")
    adapter = _adapter(RuntimeError("not reached"))

    async def _get(session_id):
        return other

    adapter.gateway = SimpleNamespace(session_manager=SimpleNamespace(get_session_by_id=_get))

    with pytest.raises(HTTPException) as refused:
        await adapter._enforce_user_session_ownership(request, SESSION)

    assert refused.value.status_code == 403
    assert refused.value.headers["Cache-Control"] == "no-store"


class _RefusingGateway:
    def __init__(self, error: Exception) -> None:
        self.error = error

    async def process_by_policy(self, request: Request, **_options):
        raise self.error


async def _never(request: Request):
    return PlainTextResponse("not reached")


@pytest.mark.asyncio
@pytest.mark.parametrize("component", ["ingress", "proc"])
@pytest.mark.parametrize("kind", ["rate-limit", "backpressure"])
async def test_the_middleware_response_to_a_refusal_forbids_storing(monkeypatch, component, kind):
    module = {"ingress": ingress, "proc": proc}[component]
    make, status = REFUSALS[kind]
    refusal = None
    try:
        await _adapter(make()).process_request(_request())
    except HTTPException as exc:
        refusal = exc
    monkeypatch.setattr(module.app.state, "gateway_adapter", _RefusingGateway(refusal), raising=False)
    monkeypatch.setattr(module.app.state, "draining", False, raising=False)
    path = "/api/platform/control" if component == "ingress" else _request().url.path
    request = Request({**_request(path).scope, "app": module.app})

    response = await module.gateway_middleware(request, _never)

    assert response.status_code == status
    assert response.headers["cache-control"] == "no-store"


CALLER = ("session-of-alice", "registered")


def _stack_adapter(error: Exception) -> FastAPIGatewayAdapter:
    adapter = _adapter(error)

    async def _by_policy(request, **_options):
        return await adapter.process_request(request)

    adapter.process_by_policy = _by_policy
    return adapter


@pytest.mark.asyncio
@pytest.mark.parametrize("component", ["ingress", "proc"])
@pytest.mark.parametrize("anonymous", [True, False])
async def test_gateway_refusal_keeps_detail_and_marks_only_the_unsigned_caller(monkeypatch, component, anonymous):
    import httpx

    module = {"ingress": ingress, "proc": proc}[component]
    detail = "User is required." if anonymous else "User has no roles assigned."
    error = AuthorizationError(detail, sign_in_required=anonymous)
    monkeypatch.setattr(module.app.state, "gateway_adapter", _stack_adapter(error), raising=False)
    monkeypatch.setattr(module.app.state, "draining", False, raising=False)
    path = "/api/platform/control" if component == "ingress" else _request().url.path

    transport = httpx.ASGITransport(app=module.app)
    async with httpx.AsyncClient(transport=transport, base_url="https://app.example.com") as client:
        response = await client.get(path)

    assert response.status_code == 403
    assert response.headers["cache-control"] == "no-store"
    if anonymous:
        assert response.json() == {"detail": detail, "code": "sign_in_required"}
    else:
        detail_key = " detail" if component == "ingress" else "detail"
        assert response.json() == {detail_key: detail}


@pytest.mark.asyncio
@pytest.mark.parametrize("component", ["ingress", "proc"])
@pytest.mark.parametrize("kind", ["rate-limit", "backpressure"])
async def test_the_serialized_refusal_names_nobody_through_the_whole_stack(monkeypatch, component, kind):
    """Through every middleware of the service, as bytes on the wire: a CDN may replay these."""
    import httpx

    module = {"ingress": ingress, "proc": proc}[component]
    make, status = REFUSALS[kind]
    monkeypatch.setattr(module.app.state, "gateway_adapter", _stack_adapter(make()), raising=False)
    monkeypatch.setattr(module.app.state, "draining", False, raising=False)
    path = "/api/platform/control" if component == "ingress" else _request().url.path

    transport = httpx.ASGITransport(app=module.app)
    async with httpx.AsyncClient(transport=transport, base_url="https://app.example.com") as client:
        response = await client.get(path, headers={"user-agent": "browser", "x-request-id": "chosen-by-alice-01"})

    assert response.status_code == status
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["retry-after"]
    assert not {k for k in response.headers if k.lower() in {"x-session-id", "x-user-type"}}
    assert "x-request-id" not in {k.lower() for k in response.headers}
    for value in CALLER + ("chosen-by-alice-01",):
        assert value not in response.text
        assert value not in " ".join(response.headers.values())
    assert response.json() == {"detail": make().message}
