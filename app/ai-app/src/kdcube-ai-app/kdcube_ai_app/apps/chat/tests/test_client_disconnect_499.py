# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A client that went away is recorded as a disconnect (499), never as a server error.

A client can give up while its request waits, for example an MCP call queued behind the
integrations limiter. When the handler then reads the body, Starlette raises
``ClientDisconnect``. Unhandled, it reached the request trace middleware as an
"Unhandled error" with status 500, and in ingress the catch-all ``Exception`` handler made it a
500 too. The request trace middleware, which wraps every service, now records it as a client
disconnect: one info line and status 499, whatever handler, route or middleware it came through.
"""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest
from starlette.requests import ClientDisconnect, Request

from kdcube_ai_app.apps.chat.ingress import web_app as ingress
from kdcube_ai_app.apps.chat.proc import web_app as proc
from kdcube_ai_app.apps.chat.proc.rest.integrations import integrations
from kdcube_ai_app.apps.middleware.request_trace import (
    CLIENT_CLOSED_REQUEST,
    RequestTraceMiddleware,
    is_client_disconnect,
)
from kdcube_ai_app.auth.sessions import UserType


async def _gone():
    """The ASGI receive of a client that has already disconnected."""
    return {"type": "http.disconnect"}


async def _run(app, *, method: str = "POST", path: str = "/x", receive=_gone) -> list[dict]:
    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(b"host", b"app.example.com"), (b"content-type", b"application/json")],
        "client": ("10.0.0.10", 50000),
        "server": ("app.example.com", 443),
        "scheme": "https",
    }
    await app(scope, receive, send)
    return sent


def _status(sent: list[dict]) -> int:
    return next(m for m in sent if m["type"] == "http.response.start")["status"]


async def _reads_the_body(scope, receive, send):
    await Request(scope, receive).body()


def test_a_body_read_after_the_client_left_is_a_disconnect_not_a_server_error(caplog):
    with caplog.at_level(logging.INFO, logger="kdcube.request"):
        sent = asyncio.run(_run(RequestTraceMiddleware(_reads_the_body)))

    assert _status(sent) == CLIENT_CLOSED_REQUEST
    records = [r for r in caplog.records if r.name == "kdcube.request"]
    assert [r.levelno for r in records] == [logging.INFO]
    assert "Client disconnected before the response" in records[0].getMessage()


def test_a_disconnect_after_the_response_started_ends_the_request_quietly(caplog):
    async def streams_then_reads(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await Request(scope, receive).body()

    with caplog.at_level(logging.INFO, logger="kdcube.request"):
        sent = asyncio.run(_run(RequestTraceMiddleware(streams_then_reads)))

    assert _status(sent) == 200
    records = [r for r in caplog.records if r.name == "kdcube.request"]
    assert [r.levelno for r in records] == [logging.INFO]
    assert "after the response" in records[0].getMessage()


def test_only_a_group_made_entirely_of_disconnects_is_a_disconnect():
    assert is_client_disconnect(ClientDisconnect())
    assert is_client_disconnect(ExceptionGroup("g", [ClientDisconnect(), ClientDisconnect()]))
    assert not is_client_disconnect(ExceptionGroup("g", [ClientDisconnect(), RuntimeError("x")]))
    assert not is_client_disconnect(RuntimeError("x"))


class _SignedInGateway:
    async def process_by_policy(self, request: Request, **_options):
        return SimpleNamespace(
            user_type=UserType.REGISTERED, session_id="s-1", user_id="alice", roles=["viewer"],
        )


@pytest.fixture
def signed_in(monkeypatch: pytest.MonkeyPatch):
    for module in (ingress, proc):
        monkeypatch.setattr(module.app.state, "gateway_adapter", _SignedInGateway(), raising=False)
        monkeypatch.setattr(module.app.state, "draining", False, raising=False)


def test_an_mcp_client_that_left_while_its_call_waited_is_a_disconnect_in_chat_proc(
        signed_in, monkeypatch, caplog):
    """chat-proc's own stack: the public MCP route, its limiter, the gateway middleware, the trace."""

    async def inner(*, request: Request, **_kwargs):
        # What _call_bundle_mcp_inner does for a managed or proxied MCP endpoint.
        await request.body()

    monkeypatch.setattr(integrations, "_call_bundle_mcp_inner", inner)
    with caplog.at_level(logging.INFO, logger="kdcube.request"):
        sent = asyncio.run(_run(proc.app, path="/api/integrations/bundles/t/p/app@1-0/public/mcp/x"))

    assert _status(sent) == CLIENT_CLOSED_REQUEST
    assert not [r for r in caplog.records if r.name == "kdcube.request" and r.levelno >= logging.ERROR]


def test_ingress_catch_all_handler_does_not_turn_a_disconnect_into_a_500(signed_in, caplog):
    """Ingress registers a handler for every Exception; a disconnect is answered before it."""
    path = "/__test__/client-disconnect"

    async def reads_the_body(request: Request):
        await request.body()

    ingress.app.add_api_route(path, reads_the_body, methods=["POST"])
    ingress.app.middleware_stack = None  # rebuilt with the route on the next call
    try:
        with caplog.at_level(logging.INFO, logger="kdcube.request"):
            sent = asyncio.run(_run(ingress.app, path=path))
    finally:
        ingress.app.router.routes[:] = [r for r in ingress.app.router.routes if getattr(r, "path", None) != path]
        ingress.app.middleware_stack = None

    assert _status(sent) == CLIENT_CLOSED_REQUEST
    assert not [r for r in caplog.records if r.name == "kdcube.request" and r.levelno >= logging.ERROR]
