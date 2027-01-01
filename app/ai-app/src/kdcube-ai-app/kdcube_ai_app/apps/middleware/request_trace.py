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

An unhandled error would otherwise reach Starlette's server error handler,
which sits outside every user middleware: its 500 response would carry no
``X-Request-ID`` and its error log no trace. So this middleware handles it
inside the trace: it runs the application's own exception handler for that
error (for example ingress's JSON ``{"detail": "Internal Server Error"}``),
keeping the response contract, and sends that response with the id; without
a handler it logs the error and sends Starlette's plain 500. When the
response had already started, it logs and re-raises.

A client that went away is not a server error. When the request fails with
Starlette's ``ClientDisconnect`` (for example reading the body of a request
whose client gave up while it waited), this middleware records it as a client
disconnect: one info line and status 499 ("client closed request"), before any
application handler, so a catch-all ``Exception`` handler does not turn it into
a 500. A disconnect after the response started ends the request the same way.

It also logs one line for a slow request: when the response starts, or the
request ends without one, ``log.slow_request_sec`` (default 1 s) or more
after the request reached this middleware. The line gives the method, the path
without its query string, the status, the time to the response start and the
total time. A streaming response that starts quickly is not slow, however long
it runs. Zero turns the line off.
"""
from __future__ import annotations

import inspect
import logging
import time
from typing import Any, Awaitable, Callable, MutableMapping, Optional

from starlette.requests import ClientDisconnect

from kdcube_ai_app.apps.utils.request_trace import (
    REQUEST_ID_HEADER,
    bind_trace,
    logged_request_path,
    new_request_id,
    normalize_request_id,
)

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

_HEADER_KEY = REQUEST_ID_HEADER.lower().encode("latin-1")

logger = logging.getLogger("kdcube.request")
timing_logger = logging.getLogger("kdcube.request.timing")

# Not a standard HTTP status: the status proxies record for a client that closed the request.
CLIENT_CLOSED_REQUEST = 499


def is_client_disconnect(exc: BaseException) -> bool:
    """Whether ``exc`` is the client going away: ``ClientDisconnect``, alone or as every member of a group."""
    if isinstance(exc, ClientDisconnect):
        return True
    if isinstance(exc, BaseExceptionGroup):
        return bool(exc.exceptions) and all(is_client_disconnect(e) for e in exc.exceptions)
    return False

DEFAULT_SLOW_REQUEST_SEC = 1.0
# The request's arrival, on ``time.monotonic()``, in the ASGI scope's ``state``.
STATE_RECEIVED_MONOTONIC = "received_monotonic"


def slow_request_threshold() -> float:
    """This service's ``log.slow_request_sec``; the default when it can't be read."""
    try:
        from kdcube_ai_app.apps.chat.sdk.config import get_settings

        return float(get_settings().PLATFORM.LOG.SLOW_REQUEST_SEC)
    except Exception:  # noqa: BLE001 - diagnostics fall back to the default
        logger.warning(
            "log.slow_request_sec could not be read; using %ss", DEFAULT_SLOW_REQUEST_SEC, exc_info=True)
        return DEFAULT_SLOW_REQUEST_SEC


def _app_exception_handler(scope: Scope, exc: BaseException) -> Optional[Callable[..., Any]]:
    """The application's registered handler for ``exc`` (most specific class first)."""
    handlers = getattr(scope.get("app"), "exception_handlers", None) or {}
    for cls in type(exc).__mro__:
        handler = handlers.get(cls)
        if handler is not None:
            return handler
    return None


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


def _cache_directives(headers) -> set[str]:
    directives: set[str] = set()
    for key, value in headers or ():
        if key.lower() == b"cache-control":
            for part in value.decode("latin-1").split(","):
                directives.add(part.strip().split("=", 1)[0].strip().lower())
    return directives


def shared_cacheable(headers) -> bool:
    """Whether a response with these ASGI headers may be stored by a shared cache and replayed to
    anyone: ``Cache-Control`` names ``public`` or ``s-maxage``, and neither ``private`` nor ``no-store``."""
    directives = _cache_directives(headers)
    if directives & {"private", "no-store"}:
        return False
    return bool(directives & {"public", "s-maxage"})


def replayable_refusal(status: int, headers) -> bool:
    """Whether a response is an error its origin marked caller-specific (``no-store``), which an edge
    may still replay to other callers: CloudFront ignores ``no-store`` on some error statuses (503
    among them) and keeps them for its error-caching TTL. The gateway's refusals are such responses.
    """
    return status >= 400 and "no-store" in _cache_directives(headers)


class RequestTraceMiddleware:
    """Bind a request id to every HTTP request and echo it in the response.

    Two responses do not carry it, because a cache could replay one request's id, possibly one its
    caller chose, to everyone else: a response a shared cache may store (``shared_cacheable``), and a
    refusal (``replayable_refusal``). The id stays bound for logs either way.
    """

    def __init__(self, app: ASGIApp, slow_request_sec: Optional[float] = None) -> None:
        self.app = app
        self.slow_request_sec = (
            slow_request_threshold() if slow_request_sec is None else slow_request_sec
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        request_id = request_id_from_scope(scope)
        state = scope.setdefault("state", {})
        if isinstance(state, dict):
            state["request_id"] = request_id
            # On the monotonic clock, so a handler can split a slow request into what came before it and its phases.
            state[STATE_RECEIVED_MONOTONIC] = time.monotonic()

        response_started = False
        received_at = time.perf_counter()
        response_start_sec: Optional[float] = None
        status_code = 0

        async def send_with_request_id(message: Message) -> None:
            nonlocal response_started, response_start_sec, status_code
            if message.get("type") == "http.response.start":
                response_started = True
                response_start_sec = time.perf_counter() - received_at
                headers = [
                    (k, v) for k, v in (message.get("headers") or [])
                    if k.lower() != _HEADER_KEY
                ]
                status = int(message.get("status") or 0)
                status_code = status
                if not shared_cacheable(headers) and not replayable_refusal(status, headers):
                    headers.append((_HEADER_KEY, request_id.encode("latin-1")))
                message["headers"] = headers
            await send(message)

        with bind_trace(request_id=request_id):
            try:
                await self.app(scope, receive, send_with_request_id)
            except Exception as exc:
                if is_client_disconnect(exc):
                    logger.info(
                        "Client disconnected %s the response in %s %s",
                        "after" if response_started else "before",
                        scope.get("method", ""),
                        logged_request_path(scope.get("path", "")),
                    )
                    if not response_started:
                        # Nobody reads it; it records the outcome in the trace and the slow-request line.
                        await send_with_request_id({
                            "type": "http.response.start",
                            "status": CLIENT_CLOSED_REQUEST,
                            "headers": [(b"content-type", b"text/plain; charset=utf-8")],
                        })
                        await send_with_request_id({"type": "http.response.body", "body": b""})
                    return
                if response_started:
                    logger.exception(
                        "Unhandled error after the response started in %s %s",
                        scope.get("method", ""),
                        logged_request_path(scope.get("path", "")),
                    )
                    raise
                handler = _app_exception_handler(scope, exc)
                if handler is not None:
                    # The application's own contract, in the trace (the
                    # handler's log lines carry the id too).
                    from starlette.requests import Request  # noqa: WPS433

                    response = handler(Request(scope, receive), exc)
                    if inspect.isawaitable(response):
                        response = await response
                    await response(scope, receive, send_with_request_id)
                    return
                logger.exception(
                    "Unhandled error in %s %s",
                    scope.get("method", ""),
                    logged_request_path(scope.get("path", "")),
                )
                await send_with_request_id({
                    "type": "http.response.start",
                    "status": 500,
                    "headers": [(b"content-type", b"text/plain; charset=utf-8")],
                })
                await send_with_request_id({
                    "type": "http.response.body",
                    "body": b"Internal Server Error",
                })
            finally:
                self._log_if_slow(scope, received_at, response_start_sec, status_code)

    def _log_if_slow(
        self,
        scope: Scope,
        received_at: float,
        response_start_sec: Optional[float],
        status_code: int,
    ) -> None:
        threshold = self.slow_request_sec
        if threshold <= 0:
            return
        total_sec = time.perf_counter() - received_at
        waited = response_start_sec if response_start_sec is not None else total_sec
        if waited < threshold:
            return
        timing_logger.info(
            "Slow request: %s %s status=%s to_response_start=%s total=%.3fs",
            scope.get("method", ""),
            logged_request_path(scope.get("path", "")),
            status_code or "-",
            f"{response_start_sec:.3f}s" if response_start_sec is not None else "-",
            total_sec,
        )
