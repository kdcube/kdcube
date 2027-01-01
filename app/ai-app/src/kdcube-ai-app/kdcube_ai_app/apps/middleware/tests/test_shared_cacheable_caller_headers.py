# SPDX-License-Identifier: MIT
"""A response a shared cache may store carries nothing about its caller, in ingress and in proc.

A CDN in front of a deployment stores a ``public`` response and replays it, headers included, to
every later viewer. The gateway middleware of both services sets the caller's ``X-Session-ID`` and
``X-User-Type`` (and in proc the instance headers) on the responses it passes on; on a response a
shared cache may store (``request_trace.shared_cacheable``) it must set none of them, whatever the
route. A private response keeps them. Without this, an edge cache replays the first caller's
session id on a public widget's build file.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from starlette.requests import Request
from starlette.responses import Response

from kdcube_ai_app.apps.chat.ingress import web_app as ingress
from kdcube_ai_app.apps.chat.proc import web_app as proc
from kdcube_ai_app.auth.sessions import UserType

APPS = {
    "ingress": (ingress, "/api/platform/control"),
    "proc": (proc, "/api/integrations/bundles/t/p/app@1-0/public/widgets/w/assets/index-a1.js"),
}
CALLER_HEADERS = ("x-session-id", "x-user-type", "x-kdcube-proc-instance", "x-kdcube-worker-pid")


class _SignedInGateway:
    async def process_by_policy(self, request: Request, **_options):
        return SimpleNamespace(
            user_type=UserType.REGISTERED, session_id="session-of-alice", user_id="alice", roles=["viewer"],
        )


def _request(app, path: str) -> Request:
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
        "app": app,
    })


@pytest.fixture
def signed_in(monkeypatch: pytest.MonkeyPatch):
    for module, _path in APPS.values():
        monkeypatch.setattr(module.app.state, "gateway_adapter", _SignedInGateway(), raising=False)
        monkeypatch.setattr(module.app.state, "draining", False, raising=False)


def _handler(cache_control: str):
    async def handler(request: Request):
        return Response(b"body();", media_type="text/javascript", headers={"Cache-Control": cache_control})
    return handler


@pytest.mark.asyncio
@pytest.mark.parametrize("component", sorted(APPS))
@pytest.mark.parametrize("cache_control", ["public, max-age=31536000, immutable", "max-age=60, s-maxage=600"])
async def test_a_shared_cacheable_response_carries_no_caller_header(signed_in, component, cache_control):
    module, path = APPS[component]

    response = await module.gateway_middleware(_request(module.app, path), _handler(cache_control))

    assert response.status_code == 200
    assert not [h for h in CALLER_HEADERS if h in response.headers]


@pytest.mark.asyncio
@pytest.mark.parametrize("component", sorted(APPS))
@pytest.mark.parametrize("cache_control", ["private, no-cache", "no-store", "public, no-store"])
async def test_a_private_response_keeps_the_caller_headers(signed_in, component, cache_control):
    module, path = APPS[component]

    response = await module.gateway_middleware(_request(module.app, path), _handler(cache_control))

    assert response.headers["x-session-id"] == "session-of-alice"
    assert response.headers["x-user-type"] == "registered"
    if component == "proc":
        assert "x-kdcube-proc-instance" in response.headers


@pytest.mark.asyncio
async def test_ingress_file_address_keeps_gateway_checks_without_forwarding_authentication(signed_in, monkeypatch):
    gateway_calls = []

    async def process(request, **options):
        gateway_calls.append(options)
        return await _SignedInGateway().process_by_policy(request)

    state = ingress.app.state
    had = "gateway_adapter" in state._state
    previous = getattr(state, "gateway_adapter", None)
    state.gateway_adapter = SimpleNamespace(process_by_policy=process)
    try:
        example = "/api/cb/resources/file/upload/example"
        upload = Request({
            **_request(ingress.app, example).scope,
            "method": "POST",
            "headers": [(b"content-type", b"text/plain"), (b"content-length", b"4")],
        })
        response = await ingress.gateway_middleware(upload, _handler("no-store"))
        assert response.status_code == 200
        await ingress.gateway_middleware(_request(ingress.app, APPS["ingress"][1]), _handler("no-store"))
        assert gateway_calls == [{"connection_hub": False}, {}]
    finally:
        if had:
            state.gateway_adapter = previous
        else:
            state._state.pop("gateway_adapter", None)
