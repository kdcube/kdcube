# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Elena Viter

# kdcube_ai_app/apps/utils/request_trace.py
"""Request trace context: the ids that follow one request through KDCube.

One request id is chosen where a request enters KDCube (ingress, an app
operation, a Data Bus message, a scheduled job) and travels with the work:
in the queued task payload, into the worker that runs it, into a re-queued
copy of that task, into the isolated code sandbox, into MCP calls and into
calls between KDCube services. Every log record emitted inside that work
carries it, together with the user, session, tenant, project, conversation,
turn and task it belongs to (see ``logging_config.BundleContextFilter``).

This module is deliberately dependency-free so the logging filter, the
sandbox entry point and ingress can all import it cheaply.

Public surface for platform code and app writers:

- ``REQUEST_ID_HEADER``: the HTTP header that carries the id (``X-Request-ID``).
- ``normalize_request_id(value)``: accept a caller-supplied id only when it is
  safe to log and to put into a header; otherwise ``None``.
- ``sanitize_trace_value(key, value)``: the same check for any trace field.
- ``new_request_id()``: mint a fresh id.
- ``bind_trace(**fields)``: a context manager that binds trace fields for the
  current execution context (merged over the ones already bound).
- ``update_trace(**fields)``: add fields to the current binding in place.
- ``current_trace()`` / ``current_request_id()``: read what is bound.
- ``request_id_or_new()``: the bound id, or a fresh one.
- ``failed_answer(what)``: the plain answer for an unexpected error, with the id.
- ``trace_headers()``: headers to send on an outgoing call so the callee joins
  the same trace.
- ``trace_env()`` / ``bind_trace_from_env()``: carry the trace into a child
  process (the sandbox) through its environment.
"""
from __future__ import annotations

import os
import re
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Dict, Iterator, Mapping, Optional

REQUEST_ID_HEADER = "X-Request-ID"
FILE_CAPABILITY_PATH = "/api/cb/resources/file/"


def logged_request_path(path: str) -> str:
    """Keep bearer file addresses out of request diagnostics."""
    if path.startswith(FILE_CAPABILITY_PATH):
        return FILE_CAPABILITY_PATH + "{address}"
    return path

# The trace fields, in the order the default log format prints them.
TRACE_FIELDS = (
    "request_id",
    "tenant",
    "project",
    "user_id",
    "session_id",
    "conversation_id",
    "turn_id",
    "task_id",
)

# Environment variables that carry the trace into a child process.
TRACE_ENV_PREFIX = "KDCUBE_TRACE_"

# A caller-supplied id is accepted only when it is short and made of
# characters that are safe in a log line and an HTTP header.
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:\-]{0,127}$")

_TRACE_CV: ContextVar[Dict[str, str]] = ContextVar("kdcube_request_trace", default={})


def normalize_request_id(value: object) -> Optional[str]:
    """Return ``value`` as a request id if it is safe to use, else ``None``.

    Accepted: 1 to 128 characters, letters, digits and ``. _ : -``, starting
    with a letter or digit. Anything else (empty, too long, spaces, control
    characters, quotes) is rejected, so an untrusted header can never inject
    text into log lines or response headers.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text or not _REQUEST_ID_RE.match(text):
        return None
    return text


def new_request_id() -> str:
    """Mint a fresh request id."""
    return str(uuid.uuid4())


_MAX_FIELD_CHARS = 256
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def sanitize_trace_value(key: str, value: object) -> Optional[str]:
    """A trace field value safe to put on a log line, or ``None``.

    ``request_id`` must pass ``normalize_request_id``. Every other field (some,
    like a conversation id, come from the client) loses control characters
    such as line breaks and is cut to 256 characters, so no field can forge
    or split a log line.
    """
    if value is None:
        return None
    if key == "request_id":
        return normalize_request_id(value)
    text = _CONTROL_RE.sub("", str(value)).strip()
    if not text:
        return None
    return text[:_MAX_FIELD_CHARS]


def _clean(fields: Mapping[str, object]) -> Dict[str, str]:
    cleaned: Dict[str, str] = {}
    for key, value in fields.items():
        if key not in TRACE_FIELDS:
            continue
        text = sanitize_trace_value(key, value)
        if text is not None:
            cleaned[key] = text
    return cleaned


def _bound() -> Dict[str, str]:
    """The current binding; anything but a dict (a context restored as ``None``)
    reads as no fields, so tracing never breaks the work it describes."""
    value = _TRACE_CV.get()
    return value if isinstance(value, dict) else {}


def current_trace() -> Dict[str, str]:
    """The trace fields bound to the current execution context (a copy)."""
    return dict(_bound())


def current_request_id() -> Optional[str]:
    """The request id bound to the current execution context, if any."""
    return _bound().get("request_id")


def request_id_or_new() -> str:
    """The bound request id, or a fresh one when nothing is bound."""
    return current_request_id() or new_request_id()


def failed_answer(what: str) -> str:
    """What a caller hears of an error nobody expected.

    The error's own text can hold a path, an address or a piece of a query, so it stands only in the log, where every line
    carries this id. An answer meant for the caller, such as a refusal with its reason, never goes through here.
    """
    return f"{what} failed. Request {request_id_or_new()}"


@contextmanager
def bind_trace(**fields: object) -> Iterator[Dict[str, str]]:
    """Bind trace fields for the current execution context.

    The new fields are merged over the ones already bound, and the previous
    binding is restored on exit. ``None`` or empty values are ignored, and a
    request id that fails ``normalize_request_id`` is dropped.
    """
    merged = dict(_bound())
    merged.update(_clean(fields))
    token = _TRACE_CV.set(merged)
    try:
        yield dict(merged)
    finally:
        _TRACE_CV.reset(token)


def set_trace(**fields: object) -> None:
    """Bind trace fields without a scope (for a whole asyncio task or process).

    Prefer ``bind_trace`` where a ``with`` block fits. Like ``bind_trace``,
    the fields merge over the current binding.
    """
    update_trace(**fields)


def update_trace(**fields: object) -> None:
    """Add fields to the current execution context's binding.

    Use it when an id becomes known later in the same request, for example
    the user after authentication or the conversation after parsing the
    message. The binding is copied, never mutated, so a concurrent task that
    shares the parent's binding (an asyncio task copies its parent's context)
    never sees another task's fields.
    """
    cleaned = _clean(fields)
    if not cleaned:
        return
    merged = dict(_bound())
    merged.update(cleaned)
    _TRACE_CV.set(merged)


def clear_trace() -> None:
    """Remove every trace field from the current execution context."""
    _TRACE_CV.set({})


def trace_headers(extra: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """Headers for an outgoing call so the callee joins this trace.

    When an id is bound, any request-id header already in ``extra`` (in any
    letter case) is replaced, so exactly one ``X-Request-ID`` is sent.
    Without a bound id, ``extra`` is returned unchanged.
    """
    headers: Dict[str, str] = dict(extra or {})
    request_id = current_request_id()
    if request_id:
        lowered = REQUEST_ID_HEADER.lower()
        for key in [k for k in headers if str(k).lower() == lowered]:
            del headers[key]
        headers[REQUEST_ID_HEADER] = request_id
    return headers


def trace_env(fields: Optional[Mapping[str, object]] = None) -> Dict[str, str]:
    """Environment variables that carry the trace into a child process."""
    source = _clean(fields) if fields is not None else current_trace()
    return {f"{TRACE_ENV_PREFIX}{key.upper()}": value for key, value in source.items()}


def bind_trace_from_env(environ: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """In a child process: bind the trace its parent passed through ``trace_env``."""
    env = environ if environ is not None else os.environ
    fields = {
        key: env.get(f"{TRACE_ENV_PREFIX}{key.upper()}")
        for key in TRACE_FIELDS
    }
    set_trace(**fields)
    return current_trace()
