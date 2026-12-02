# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Elena Viter

# kdcube_ai_app/apps/middleware/request_trace.py
"""ASGI middleware that starts the request trace for every HTTP request.

For each HTTP request it takes the caller's ``X-Request-ID`` when that value
is well formed (see ``request_trace.normalize_request_id``), otherwise mints
a fresh id; binds it as the request trace for everything the request runs,
so every log line carries it; and returns it to the caller in the
``X-Request-ID`` response header, so a client, a proxy or a test can quote
the id and find the request in every service's logs.

It is a plain ASGI middleware (not ``BaseHTTPMiddleware``), so it does not
buffer streaming responses such as SSE. Install it as the outermost
middleware so authentication, admission and rejection logs carry the id too.
"""
from __future__ import annotations

from typing import Any, Awaitable, Callable, MutableMapping

from kdcube_ai_app.apps.utils.request_trace import (
    REQUEST_ID_HEADER,
    bind_trace,
    new_request_id,
    normalize_request_id,
)

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

_HEADER_KEY = REQUEST_ID_HEADER.lower().encode("latin-1")


def request_id_from_scope(scope: Scope) -> str:
    """The well-formed ``X-Request-ID`` of an ASGI scope, or a fresh id."""
    for key, value in scope.get("headers") or ():
        if key.lower() == _HEADER_KEY:
            try:
                normalized = normalize_request_id(value.decode("latin-1"))
            except Exception:
                normalized = None
            if normalized:
                return normalized
            break
    return new_request_id()


class RequestTraceMiddleware:
    """Bind a request id to every HTTP request and echo it in the response."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        request_id = request_id_from_scope(scope)
        state = scope.setdefault("state", {})
        if isinstance(state, dict):
            state["request_id"] = request_id

        async def send_with_request_id(message: Message) -> None:
            if message.get("type") == "http.response.start":
                headers = [
                    (k, v) for k, v in (message.get("headers") or [])
                    if k.lower() != _HEADER_KEY
                ]
                headers.append((_HEADER_KEY, request_id.encode("latin-1")))
                message["headers"] = headers
            await send(message)

        with bind_trace(request_id=request_id):
            await self.app(scope, receive, send_with_request_id)
