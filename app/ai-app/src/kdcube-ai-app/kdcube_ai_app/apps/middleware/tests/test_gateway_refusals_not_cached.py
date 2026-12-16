# SPDX-License-Identifier: MIT
"""No cache may store a gateway refusal.

A 429 or 503 from the gateway names the caller's session (``X-Session-ID`` and the body's
``session_id``), and every refusal is a decision about one request. A CDN keeps an error
response for a while by default (CloudFront: 10 seconds) when the origin does not forbid it,
and then serves it, first caller's session id included, to every viewer of that path. So
each refusal the gateway adapter raises carries ``Cache-Control: no-store``, and so does the
response the gateway middleware of ingress and proc builds from it.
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
async def test_a_refusal_keeps_its_retry_and_caller_headers():
    with pytest.raises(HTTPException) as refused:
        await _adapter(RateLimitError("Hourly limit exceeded", 60, SESSION)).process_request(_request())

    headers = refused.value.headers
    assert headers["Retry-After"] == "60"
    assert headers["X-Session-ID"] == "session-of-alice"
    assert headers["Cache-Control"] == "no-store"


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
