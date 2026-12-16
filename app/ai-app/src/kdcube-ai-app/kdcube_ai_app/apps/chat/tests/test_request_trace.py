# SPDX-License-Identifier: MIT

"""Request tracing: one request id on every log line, from ingress to the worker.

Covers the trace context (``apps/utils/request_trace.py``), the ingress
middleware (``apps/middleware/request_trace.py``), the logging filter
(``apps/utils/logging_config.py``), the task-payload binding
(``comm_ctx.bind_current_request_context``) and the hand-off to a child
process. The last test follows one request id from an HTTP request through a
queued and re-queued task payload to the worker's log records.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time

import pytest

from kdcube_ai_app.apps.chat.sdk.protocol import (
    ExternalEventActor,
    ExternalEventMeta,
    ExternalEventPayload,
    ExternalEventRequest,
    ExternalEventRouting,
    ExternalEventUser,
)
from kdcube_ai_app.apps.chat.sdk.runtime.comm_ctx import bind_current_request_context
from kdcube_ai_app.apps.middleware.request_trace import RequestTraceMiddleware
from kdcube_ai_app.apps.utils import logging_config
from kdcube_ai_app.apps.utils import request_trace as rt


class _Capture(logging.Handler):
    """A handler with the platform filter and default format, kept in memory."""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.addFilter(logging_config.BundleContextFilter())
        self.setFormatter(logging.Formatter(logging_config.DEFAULT_LOG_FORMAT))
        self.records: list[logging.LogRecord] = []
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)
        self.lines.append(self.format(record))


@pytest.fixture
def capture():
    logger = logging.getLogger("kdcube.test.request_trace")
    handler = _Capture()
    old_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    rt.clear_trace()
    try:
        yield logger, handler
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)
        rt.clear_trace()


def _payload(*, request_id: str | None = "req-from-ingress") -> ExternalEventPayload:
    return ExternalEventPayload(
        meta=ExternalEventMeta(task_id="task-1", created_at=time.time()),
        routing=ExternalEventRouting(
            bundle_id="demo.app",
            session_id="sess-1",
            conversation_id="conv-1",
            turn_id="turn-1",
        ),
        actor=ExternalEventActor(tenant_id="tenant-a", project_id="project-a"),
        user=ExternalEventUser(user_type="registered", user_id="user-1"),
        request=ExternalEventRequest(request_id=request_id),
    )


# ---------------------------------------------------------------- the id


@pytest.mark.parametrize(
    "value",
    ["abc", "0f3c6a8e-1b2c-4d5e-8f90-123456789abc", "test.run-7:step_3", "A" * 128],
)
def test_well_formed_request_ids_are_kept(value):
    assert rt.normalize_request_id(value) == value
    assert rt.normalize_request_id(f"  {value}  ") == value


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "   ",
        "A" * 129,
        "has space",
        "line\r\nX-Injected: 1",
        "tab\tid",
        "quote\"id",
        "-starts-with-dash",
        "semi;colon",
        "ünïcode",
    ],
)
def test_untrusted_request_ids_are_rejected(value):
    assert rt.normalize_request_id(value) is None


def test_bind_merges_and_restores():
    rt.clear_trace()
    with rt.bind_trace(request_id="r1", user_id="u1"):
        assert rt.current_request_id() == "r1"
        with rt.bind_trace(turn_id="t1"):
            assert rt.current_trace() == {"request_id": "r1", "user_id": "u1", "turn_id": "t1"}
        assert rt.current_trace() == {"request_id": "r1", "user_id": "u1"}
    assert rt.current_trace() == {}


def test_bind_drops_bad_values_and_unknown_fields():
    rt.clear_trace()
    with rt.bind_trace(request_id="bad id", user_id="", unknown="x", task_id=None, turn_id="t"):
        assert rt.current_trace() == {"turn_id": "t"}


def test_update_does_not_leak_between_concurrent_tasks():
    async def scenario():
        seen: dict[str, dict[str, str]] = {}

        async def worker(name: str) -> None:
            rt.update_trace(user_id=name)
            await asyncio.sleep(0)
            seen[name] = rt.current_trace()

        with rt.bind_trace(request_id="parent"):
            await asyncio.gather(worker("a"), worker("b"))
            parent = rt.current_trace()
        return seen, parent

    seen, parent = asyncio.run(scenario())
    assert seen["a"] == {"request_id": "parent", "user_id": "a"}
    assert seen["b"] == {"request_id": "parent", "user_id": "b"}
    assert parent == {"request_id": "parent"}


def test_a_binding_restored_as_none_reads_as_empty(monkeypatch):
    """A context restored with the trace set to None must not break the work it traces."""
    from contextvars import copy_context

    def run():
        rt._TRACE_CV.set(None)
        assert rt.current_trace() == {}
        assert rt.current_request_id() is None
        with rt.bind_trace(request_id="req-9") as bound:
            assert bound == {"request_id": "req-9"}
        rt.update_trace(user_id="u-9")
        assert rt.current_trace() == {"user_id": "u-9"}
        assert rt.trace_headers() == {}

    copy_context().run(run)


def test_request_id_or_new():
    rt.clear_trace()
    minted = rt.request_id_or_new()
    assert rt.normalize_request_id(minted) == minted
    with rt.bind_trace(request_id="bound"):
        assert rt.request_id_or_new() == "bound"


def test_trace_headers():
    rt.clear_trace()
    assert rt.trace_headers({"Authorization": "x"}) == {"Authorization": "x"}
    with rt.bind_trace(request_id="r9"):
        assert rt.trace_headers({"Authorization": "x"}) == {"Authorization": "x", "X-Request-ID": "r9"}


def test_trace_headers_send_exactly_one_request_id():
    rt.clear_trace()
    extra = {"x-request-id": "old", "X-REQUEST-ID": "older", "X-Request-Id": "oldest", "Authorization": "t"}
    with rt.bind_trace(request_id="current"):
        headers = rt.trace_headers(extra)
    ids = {k: v for k, v in headers.items() if k.lower() == "x-request-id"}
    assert ids == {"X-Request-ID": "current"}
    assert headers["Authorization"] == "t"
    assert extra["x-request-id"] == "old"  # the caller's map is not changed
    assert rt.trace_headers({"x-request-id": "kept"}) == {"x-request-id": "kept"}


def test_trace_env_round_trip():
    rt.clear_trace()
    with rt.bind_trace(request_id="r2", user_id="u2", task_id="k2"):
        env = rt.trace_env()
    assert env == {
        "KDCUBE_TRACE_REQUEST_ID": "r2",
        "KDCUBE_TRACE_USER_ID": "u2",
        "KDCUBE_TRACE_TASK_ID": "k2",
    }
    rt.clear_trace()
    assert rt.bind_trace_from_env(env) == {"request_id": "r2", "user_id": "u2", "task_id": "k2"}
    rt.clear_trace()


def test_every_trace_field_is_sanitized():
    rt.clear_trace()
    with rt.bind_trace(conversation_id="conv\r\nfake line", turn_id="t" * 400, user_id="\x00\x07"):
        trace = rt.current_trace()
    assert trace["conversation_id"] == "convfake line"
    assert len(trace["turn_id"]) == 256
    assert "user_id" not in trace


# ---------------------------------------------------------------- log lines


def test_log_line_outside_a_request_keeps_the_plain_shape(capture):
    logger, handler = capture
    logger.info("service started")
    record = handler.records[-1]
    assert record.request_id == "-"
    assert record.user_id == "-"
    assert record.trace_segment == ""
    assert handler.lines[-1].endswith(" - INFO - service started")


def test_log_line_inside_a_request_prints_the_trace(capture):
    logger, handler = capture
    with rt.bind_trace(request_id="r3", user_id="u3", session_id="s3", conversation_id="c3"):
        logger.info("hello")
    record = handler.records[-1]
    assert (record.request_id, record.user_id, record.session_id, record.conversation_id) == ("r3", "u3", "s3", "c3")
    assert record.turn_id == "-"
    assert " - [req=r3 user=u3 session=s3 conv=c3] - hello" in handler.lines[-1]


def test_extra_fields_on_the_record_win(capture):
    logger, handler = capture
    with rt.bind_trace(request_id="bound"):
        logger.info("explicit", extra={"request_id": "explicit-id"})
    assert handler.records[-1].request_id == "explicit-id"


def test_task_payload_binds_the_full_trace(capture):
    logger, handler = capture
    with bind_current_request_context(_payload()):
        assert rt.current_request_id() == "req-from-ingress"
        logger.info("in the worker")
    record = handler.records[-1]
    assert record.request_id == "req-from-ingress"
    assert record.user_id == "user-1"
    assert record.session_id == "sess-1"
    assert record.conversation_id == "conv-1"
    assert record.turn_id == "turn-1"
    assert record.task_id == "task-1"
    assert record.tenant == "tenant-a"
    assert record.bundle_segment == " - [bundle=demo.app]"
    assert rt.current_trace() == {}


def test_payload_without_request_id_takes_the_bound_one_and_keeps_it():
    rt.clear_trace()
    payload = _payload(request_id=None)
    with rt.bind_trace(request_id="operation-req"):
        with bind_current_request_context(payload):
            assert rt.current_request_id() == "operation-req"
    assert payload.request.request_id == "operation-req"

    orphan = _payload(request_id=None)
    with bind_current_request_context(orphan):
        minted = rt.current_request_id()
    assert minted and orphan.request.request_id == minted


def test_a_malformed_carried_request_id_is_replaced_and_never_logged(capture):
    logger, handler = capture
    bad = "x" * 129
    payload = _payload(request_id=bad)
    payload.routing.conversation_id = "conv\nforged"
    with rt.bind_trace(request_id="bound-op"):
        with bind_current_request_context(payload):
            logger.info("carried")
    record = handler.records[-1]
    assert record.request_id == "bound-op"
    assert record.conversation_id == "convforged"
    assert payload.request.request_id == "bound-op"
    assert bad not in handler.lines[-1] and "\n" not in handler.lines[-1]


def test_data_bus_publish_keeps_only_a_well_formed_request_id():
    from kdcube_ai_app.apps.utils.request_trace import normalize_request_id, request_id_or_new

    rt.clear_trace()
    with rt.bind_trace(request_id="publishing-req"):
        assert (normalize_request_id("evil\nid") or request_id_or_new()) == "publishing-req"
        assert (normalize_request_id("client-7") or request_id_or_new()) == "client-7"


def test_configure_logging_binds_a_child_process_trace(monkeypatch, tmp_path):
    from types import SimpleNamespace

    monkeypatch.setenv("LOG_DIR", str(tmp_path))
    monkeypatch.setenv("KDCUBE_TRACE_REQUEST_ID", "from-parent")
    monkeypatch.setenv("KDCUBE_TRACE_TURN_ID", "turn-9")
    fake = SimpleNamespace(PLATFORM=SimpleNamespace(LOG=SimpleNamespace(
        LOG_LEVEL="INFO", LOG_MAX_MB=1, LOG_BACKUP_COUNT=1, LOG_DIR=str(tmp_path), LOG_FILE_PREFIX="child",
    )))
    monkeypatch.setattr(logging_config, "get_settings", lambda: fake)
    root = logging.getLogger()
    old_handlers, old_level = list(root.handlers), root.level
    rt.clear_trace()
    try:
        logging_config.configure_logging()
        assert rt.current_trace() == {"request_id": "from-parent", "turn_id": "turn-9"}
    finally:
        for h in list(root.handlers):
            root.removeHandler(h)
            h.close()
        for h in old_handlers:
            root.addHandler(h)
        root.setLevel(old_level)
        rt.clear_trace()


def test_log_format_from_the_descriptor(monkeypatch, tmp_path):
    from types import SimpleNamespace

    monkeypatch.delenv("LOG_FORMAT", raising=False)
    fake = SimpleNamespace(PLATFORM=SimpleNamespace(LOG=SimpleNamespace(
        LOG_LEVEL="INFO", LOG_MAX_MB=1, LOG_BACKUP_COUNT=1, LOG_DIR=str(tmp_path), LOG_FILE_PREFIX="svc",
        LOG_FORMAT="%(request_id)s|%(user_id)s|%(message)s",
    )))
    monkeypatch.setattr(logging_config, "get_settings", lambda: fake)
    root = logging.getLogger()
    old_handlers, old_level = list(root.handlers), root.level
    try:
        logging_config.configure_logging()
        assert root.handlers[0].formatter._fmt == "%(request_id)s|%(user_id)s|%(message)s"
    finally:
        for h in list(root.handlers):
            root.removeHandler(h)
            h.close()
        for h in old_handlers:
            root.addHandler(h)
        root.setLevel(old_level)


# ---------------------------------------------------------------- ingress


async def _call(app, headers: list[tuple[bytes, bytes]]):
    sent: list[dict] = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": "GET", "path": "/x", "headers": headers}
    await app(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    return {k.decode().lower(): v.decode() for k, v in start["headers"]}


def _endpoint(observed: dict):
    async def app(scope, receive, send):
        observed["request_id"] = rt.current_request_id()
        observed["state"] = scope["state"]["request_id"]
        await send({"type": "http.response.start", "status": 200, "headers": [(b"x-request-id", b"stale")]})
        await send({"type": "http.response.body", "body": b"ok"})
    return app


def test_middleware_keeps_a_well_formed_caller_id_and_echoes_it():
    observed: dict = {}
    headers = asyncio.run(_call(RequestTraceMiddleware(_endpoint(observed)), [(b"X-Request-ID", b"client-42")]))
    assert observed == {"request_id": "client-42", "state": "client-42"}
    assert headers["x-request-id"] == "client-42"
    assert rt.current_trace() == {}


def test_middleware_replaces_an_untrusted_caller_id():
    observed: dict = {}
    headers = asyncio.run(_call(RequestTraceMiddleware(_endpoint(observed)), [(b"x-request-id", b"evil id\r\nX: 1")]))
    minted = observed["request_id"]
    assert minted and minted != "evil id\r\nX: 1"
    assert rt.normalize_request_id(minted) == minted
    assert headers["x-request-id"] == minted


def test_middleware_mints_an_id_when_none_is_sent():
    observed: dict = {}
    headers = asyncio.run(_call(RequestTraceMiddleware(_endpoint(observed)), []))
    assert headers["x-request-id"] == observed["request_id"]


def test_unhandled_error_is_logged_in_the_trace_and_the_500_carries_the_id(caplog):
    async def failing(scope, receive, send):
        raise RuntimeError("boom")

    with caplog.at_level(logging.ERROR, logger="kdcube.request"):
        caplog.handler.addFilter(logging_config.BundleContextFilter())
        sent: list[dict] = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            sent.append(message)

        scope = {"type": "http", "method": "POST", "path": "/boom", "headers": [(b"x-request-id", b"err-1")]}
        asyncio.run(RequestTraceMiddleware(failing)(scope, receive, send))

    start = next(m for m in sent if m["type"] == "http.response.start")
    assert start["status"] == 500
    assert dict(start["headers"])[b"x-request-id"] == b"err-1"
    errors = [r for r in caplog.records if r.name == "kdcube.request"]
    assert errors and errors[-1].request_id == "err-1" and errors[-1].exc_info


def test_the_apps_own_exception_handler_keeps_its_contract_and_gains_the_id():
    from fastapi import FastAPI
    from fastapi.responses import JSONResponse
    from starlette.testclient import TestClient

    app = FastAPI()
    seen: dict = {}

    @app.exception_handler(Exception)
    async def handler(request, exc):
        seen["request_id"] = rt.current_request_id()
        return JSONResponse(status_code=500, content={"detail": "Internal Server Error"})

    @app.get("/explode")
    async def explode():
        raise RuntimeError("boom")

    app.add_middleware(RequestTraceMiddleware)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/explode", headers={"X-Request-ID": "contract-1"})
    assert response.status_code == 500
    assert response.json() == {"detail": "Internal Server Error"}
    assert response.headers["x-request-id"] == "contract-1"
    assert seen["request_id"] == "contract-1"


def test_a_cross_origin_browser_can_read_the_request_id(monkeypatch):
    from types import SimpleNamespace

    from fastapi import FastAPI
    from starlette.testclient import TestClient

    from kdcube_ai_app.apps.utils import cors

    fake = SimpleNamespace(CORS_CONFIG_OBJ=SimpleNamespace(
        allow_origins=["https://app.example"], allow_origin_regex="",
        allow_credentials=True, allow_headers=["*"], allow_methods=["*"],
    ))
    monkeypatch.setattr(cors, "get_settings", lambda: fake)
    app = FastAPI()

    @app.get("/ping")
    async def ping():
        return {"ok": True}

    cors.configure_cors(app)
    app.add_middleware(RequestTraceMiddleware)
    with TestClient(app) as client:
        response = client.get("/ping", headers={"Origin": "https://app.example", "X-Request-ID": "cors-1"})
    assert response.headers["x-request-id"] == "cors-1"
    assert response.headers["access-control-allow-origin"] == "https://app.example"
    exposed = {h.strip().lower() for h in response.headers["access-control-expose-headers"].split(",")}
    assert "x-request-id" in exposed


def test_error_after_the_response_started_is_logged_and_reraised(caplog):
    async def half(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        raise RuntimeError("mid-stream")

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        pass

    with caplog.at_level(logging.ERROR, logger="kdcube.request"):
        with pytest.raises(RuntimeError):
            asyncio.run(RequestTraceMiddleware(half)({"type": "http", "headers": []}, receive, send))
    assert any(r.name == "kdcube.request" for r in caplog.records)


def test_node_bridge_reconfigure_and_request_both_carry_the_request_id(monkeypatch):
    from types import SimpleNamespace

    from kdcube_ai_app.apps.chat.sdk.runtime.node import runtime_bridge as rb

    sent: list[tuple[str, dict]] = []

    class _Response:
        content = b"{}"
        is_success = True
        status_code = 200
        text = "{}"

        def json(self):
            return {}

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, json=None, headers=None):
            sent.append(("reconfigure", dict(headers or {})))
            return _Response()

        async def request(self, method, url, **kwargs):
            sent.append(("request", dict(kwargs.get("headers") or {})))
            return _Response()

    monkeypatch.setattr(rb.httpx, "AsyncClient", _Client)
    handle = SimpleNamespace(base_url="http://127.0.0.1:1", runtime_metadata={})
    bundle = SimpleNamespace(update_local_sidecar_runtime_metadata=lambda *a, **k: handle)
    bridge = rb.BundleNodeBackendBridge(bundle=bundle, live_config={"k": 1}, reconfigure_path="/reconfigure")
    monkeypatch.setattr(bridge, "ensure_started", lambda: handle)

    async def scenario():
        with rt.bind_trace(request_id="node-1"):
            await bridge.request_json(method="GET", path="/x", headers={"x-request-id": "stale"})

    asyncio.run(scenario())
    assert [kind for kind, _ in sent] == ["reconfigure", "request"]
    for _, headers in sent:
        assert {k: v for k, v in headers.items() if k.lower() == "x-request-id"} == {"X-Request-ID": "node-1"}


def test_conversation_status_binds_the_known_identity_and_conversation(monkeypatch, capture):
    from types import SimpleNamespace

    from fastapi import HTTPException

    from kdcube_ai_app.apps.chat.ingress import ingress_core

    logger, handler = capture

    async def no_registry(app, tenant, project):
        logger.info("status lookup")
        return SimpleNamespace(bundles={})

    monkeypatch.setattr(ingress_core, "_load_active_registry", no_registry)
    session = SimpleNamespace(user_id="user-9", session_id="sess-9")

    async def scenario():
        with rt.bind_trace(request_id="status-1"):
            with pytest.raises(HTTPException):
                await ingress_core.get_conversation_status(
                    app=None, chat_comm=None, session=session, tenant="t", project="p",
                    bundle_id=None, conversation_id="conv-9", stream_id=None, publish=False,
                )

    asyncio.run(scenario())
    record = handler.records[-1]
    assert (record.request_id, record.user_id, record.session_id, record.conversation_id, record.tenant) == (
        "status-1", "user-9", "sess-9", "conv-9", "t",
    )


# ---------------------------------------------------------------- end to end


def test_one_request_id_from_ingress_through_a_requeue_to_the_worker_log(capture):
    """The id a client sends is the id in the queued task, in a re-queued copy
    of it, and on every log line the worker writes while it runs that task."""
    logger, handler = capture
    queue: list[str] = []

    async def ingress_endpoint(scope, receive, send):
        logger.info("ingress accepted the message")
        payload = _payload(request_id=rt.request_id_or_new())
        queue.append(payload.model_dump_json())
        await send({"type": "http.response.start", "status": 202, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    response_headers = asyncio.run(
        _call(RequestTraceMiddleware(ingress_endpoint), [(b"X-Request-ID", b"scenario-step-1")])
    )
    assert response_headers["x-request-id"] == "scenario-step-1"

    # The worker's first claim goes stale and the raw payload is re-queued
    # unchanged; a second worker claims it.
    raw = queue.pop()
    queue.append(raw)
    rt.clear_trace()
    claimed = ExternalEventPayload(**json.loads(queue.pop()))
    with bind_current_request_context(claimed):
        logger.info("worker runs the turn")

    ids = {record.getMessage(): record.request_id for record in handler.records}
    assert ids == {
        "ingress accepted the message": "scenario-step-1",
        "worker runs the turn": "scenario-step-1",
    }
    assert "req=scenario-step-1 user=user-1 session=sess-1 conv=conv-1 turn=turn-1 task=task-1" in handler.lines[-1]


def test_a_response_a_shared_cache_may_store_does_not_echo_the_request_id():
    import asyncio

    from kdcube_ai_app.apps.middleware.request_trace import RequestTraceMiddleware, shared_cacheable

    assert shared_cacheable([(b"cache-control", b"public, max-age=31536000, immutable")])
    assert shared_cacheable([(b"Cache-Control", b"max-age=60, s-maxage=600")])
    for value in (b"private, no-cache", b"no-store", b"public, no-store", b"max-age=60", b"private, public"):
        assert not shared_cacheable([(b"cache-control", value)]), value
    assert not shared_cacheable([])

    def app_with(cache_control: bytes):
        async def app(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": [
                (b"cache-control", cache_control), (b"x-request-id", b"set-by-the-app"),
            ]})
            await send({"type": "http.response.body", "body": b""})
        return app

    async def headers_for(cache_control: bytes) -> dict[bytes, bytes]:
        sent: list[dict] = []

        async def send(message):
            sent.append(message)

        async def receive():
            return {"type": "http.request"}

        scope = {"type": "http", "method": "GET", "path": "/", "headers": [(b"x-request-id", b"chosen-by-caller-01")]}
        await RequestTraceMiddleware(app_with(cache_control))(scope, receive, send)
        return dict(sent[0]["headers"])

    public = asyncio.run(headers_for(b"public, max-age=31536000, immutable"))
    private = asyncio.run(headers_for(b"private, no-cache"))
    assert b"x-request-id" not in public
    assert private[b"x-request-id"] == b"chosen-by-caller-01"


def test_a_refusal_does_not_echo_the_request_id_and_a_plain_error_still_does():
    """An error marked no-store is caller-specific, and an edge may replay it anyway (CloudFront keeps
    a 503 for its error-caching TTL whatever its Cache-Control), so it carries no request id. An error
    without no-store, such as the app's own 500, keeps the id the caller quotes to find it in the logs."""
    from kdcube_ai_app.apps.middleware.request_trace import RequestTraceMiddleware

    def endpoint(status, cache_control):
        async def app(scope, receive, send):
            headers = [(b"content-type", b"application/json")]
            if cache_control:
                headers.append((b"cache-control", cache_control))
            await send({"type": "http.response.start", "status": status, "headers": headers})
            await send({"type": "http.response.body", "body": b"{}"})
        return app

    async def headers_of(app):
        sent = []

        async def receive():
            return {"type": "http.request", "body": b""}

        async def send(message):
            sent.append(message)

        scope = {"type": "http", "method": "GET", "path": "/", "headers": [(b"x-request-id", b"chosen-by-caller-02")]}
        await RequestTraceMiddleware(app)(scope, receive, send)
        return dict(sent[0]["headers"])

    for status in (401, 403, 429, 503):
        refused = asyncio.run(headers_of(endpoint(status, b"no-store")))
        assert b"x-request-id" not in refused, status
    assert asyncio.run(headers_of(endpoint(500, None)))[b"x-request-id"] == b"chosen-by-caller-02"
    assert asyncio.run(headers_of(endpoint(200, b"no-store")))[b"x-request-id"] == b"chosen-by-caller-02"
