"""What an app declares about its errors: their text in the log and in the answer, for every way in."""

from __future__ import annotations

import asyncio
import io
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from kdcube_ai_app.apps.chat.proc.rest.integrations import integrations
from kdcube_ai_app.apps.chat.sdk.runtime.http_ops import BundleStreamResponse
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus import worker as workers
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.stream import DataBusClaim
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.types import DataBusMessage
from kdcube_ai_app.apps.chat.sdk.runtime.tests.bundle_scheduler.test_job_callers import invocation  # noqa: F401
from kdcube_ai_app.apps.chat.sdk.runtime.tests.data_bus.test_transient_lane_redis import _patch_invocation
from kdcube_ai_app.apps.chat.tests.test_bundle_interfaces import _request, _session
from kdcube_ai_app.apps.utils import private_errors
from kdcube_ai_app.apps.utils.private_errors import PrivateErrorFilter, app_errors, is_private
from kdcube_ai_app.apps.utils.request_trace import bind_trace
from kdcube_ai_app.infra.plugin import bundle_loader
from kdcube_ai_app.infra.plugin.bundle_loader import (
    api, cron, data_bus_handler, discover_bundle_interface_manifest, mcp, on_job, run_background_job,
    ui_widget,
)

SECRET = "/home/somebody/notes?key=abc"
MODES = pytest.mark.parametrize("mode", ["private", "logged"])


@pytest.fixture
def log():
    """What a handler of the log writes, with the filter the platform puts on it."""
    text = io.StringIO()
    handler = logging.StreamHandler(text)
    handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    handler.addFilter(PrivateErrorFilter())
    root = logging.getLogger()
    before = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    yield text
    root.removeHandler(handler)
    root.setLevel(before)


def _fail():
    raise ValueError(SECRET)


def _checked(log, mode, *answers):
    """Private: the text is nowhere, the kind and the place are in the log. Otherwise the log holds it, as before."""
    written = log.getvalue()
    if mode == "private":
        assert SECRET not in written + repr(answers)
        assert "builtins.ValueError" in written and "in _fail" in written
    else:
        assert SECRET in written


async def _call(monkeypatch, app, inner, **words):
    async def load(**_kwargs):
        return app, SimpleNamespace(id="bundle.demo"), "t", "p"

    monkeypatch.setattr(integrations, "_load_bundle_workflow", load)
    with bind_trace(request_id="req-1"):
        return await inner(tenant="t", project="p", bundle_id="bundle.demo", route="operations", session=_session(), **words)


def _operation(monkeypatch, app):
    return _call(monkeypatch, app, integrations._call_bundle_op_inner, operation="work",
                 payload=integrations.BundleSuggestionsRequest(),
                 request=_request(method="POST", path="/api/integrations/bundles/t/p/bundle.demo/operations/work"))


@MODES
@pytest.mark.asyncio
async def test_an_operation(monkeypatch, log, mode):
    class App:
        @api(alias="work", errors=mode)
        async def work(self, **_kwargs):
            try:
                _fail()
            except ValueError:
                logging.getLogger("the.app").exception("inside")
                raise

    with pytest.raises(integrations.HTTPException) as refused:
        await _operation(monkeypatch, App())
    assert refused.value.detail == "work() failed. Request req-1"
    assert "ERROR inside" in log.getvalue()
    _checked(log, mode, refused.value.detail)


@MODES
@pytest.mark.asyncio
async def test_an_answer_that_fails_while_it_is_sent(monkeypatch, log, mode):
    class App:
        @api(alias="work", errors=mode)
        async def work(self, **_kwargs):
            async def chunks():
                yield b"one"
                try:
                    _fail()
                except ValueError:
                    logging.getLogger("the.app").exception("inside")
                    raise
            return BundleStreamResponse(chunks=chunks(), media_type="text/plain")

    answer = await _operation(monkeypatch, App())
    sent = []
    try:
        async for chunk in answer.body_iterator:
            sent.append(chunk)
            logging.getLogger("reader").warning("between: %s", KeyError("the reader's own"))
    except ValueError:
        logging.getLogger("uvicorn.error").exception("Exception in ASGI application")
    assert sent == [b"one"] and "ERROR inside" in log.getvalue() and "ASGI" in log.getvalue()
    assert "the reader's own" in log.getvalue()
    _checked(log, mode)


@MODES
def test_an_answer_sent_piece_by_piece_from_a_plain_generator(log, mode):
    closed = []

    def chunks():
        try:
            yield b"one"
            try:
                _fail()
            except ValueError:
                logging.getLogger("the.app").exception("inside, and on")
            yield b"two"
            _fail()
        finally:
            closed.append(True)

    def answer():
        given = BundleStreamResponse(chunks=chunks(), media_type="text/plain")
        return private_errors.keep_stream_errors_private(given) if mode == "private" else given

    sent = []
    with pytest.raises(ValueError) as failed:
        for chunk in answer().chunks:
            sent.append(chunk)
    assert sent == [b"one", b"two"] and "ERROR inside, and on" in log.getvalue()
    logging.getLogger("uvicorn.error").error("Exception in ASGI application", exc_info=failed.value)
    _checked(log, mode)
    reader = iter(answer().chunks)
    assert next(reader) == b"one"
    reader.close()
    assert closed == [True, True]


@MODES
@pytest.mark.asyncio
async def test_a_tool_of_an_mcp_endpoint(monkeypatch, log, mode):
    from mcp.server.mcpserver import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError

    server = MCPServer("demo")

    @server.tool()
    async def work(number: int = 0) -> str:
        _fail()

    @server.tool()
    async def refuse() -> str:
        raise ToolError("Ask for one day at a time.")

    @server.prompt()
    async def draft(day: str) -> str:
        _fail()

    class App:
        @mcp(alias="tools", errors=mode)
        async def tools(self, **_kwargs):
            return server

    async def ask(name, _method="tools/call", **arguments):
        body = {"jsonrpc": "2.0", "id": 1, "method": _method, "params": {"name": name, "arguments": arguments}}
        request = _request(method="POST", path="/api/integrations/bundles/t/p/bundle.demo/mcp/tools", headers=[
            (b"content-type", b"application/json"), (b"accept", b"application/json, text/event-stream"),
            (b"mcp-protocol-version", b"2025-06-18")], body=json.dumps(body).encode())
        answer = await _call(monkeypatch, App(), integrations._call_bundle_mcp_inner, request=request,
                             endpoint_alias="tools", mcp_path="")
        told = json.loads(answer.body)
        return told["result"] if _method == "tools/call" else told["error"]["message"]

    failed = await ask("work")
    assert failed["isError"] is True
    text = failed["content"][0]["text"]
    if mode == "private":
        assert text == "work failed. Request req-1"
        _checked(log, mode, failed)
    else:
        assert SECRET in text
    # What the tool words for its caller, and what is wrong with the caller's own arguments, arrives in both.
    assert "Ask for one day at a time." in (await ask("refuse"))["content"][0]["text"]
    assert "number" in (await ask("work", number="many"))["content"][0]["text"]
    assert "nothing_here" in (await ask("nothing_here"))["content"][0]["text"]

    failed = await ask("draft", "prompts/get", day="monday")
    if mode == "private":
        assert failed == "draft failed. Request req-1"
        _checked(log, mode, failed)
    else:
        assert SECRET in failed
    assert "day" in await ask("draft", "prompts/get")
    assert await ask("nothing_here", "prompts/get") == "Unknown prompt: nothing_here"


@MODES
@pytest.mark.asyncio
async def test_a_message_on_the_data_bus(monkeypatch, log, mode):
    class App:
        @data_bus_handler(subject="work.do", errors=mode)
        async def work(self, ctx, message):
            _fail()

    spec, = discover_bundle_interface_manifest(App(), bundle_id="bundle.demo").data_bus_handlers
    _patch_invocation(monkeypatch, App())
    worker = workers.DataBusBundleWorker(
        redis=object(), redis_url="", tenant="t", project="p", bundle_id="bundle.demo", bundle_spec=SimpleNamespace(id="b"),
        bundle_config=object(), handler_specs={"work.do": spec}, instance_id="one")
    worker.stream = SimpleNamespace(requeue=AsyncMock(), write_result=AsyncMock(), write_dlq=AsyncMock(), ack=AsyncMock())
    for tries in (0, workers.DATA_BUS_MAX_RETRIES):
        message = DataBusMessage(message_id="m1", tenant="t", project="p", bundle_id="bundle.demo", subject="work.do",
                                 payload={}, actor={}, trace={"retry_count": tries})
        claim = DataBusClaim(stream_key="s", stream_id="1-0", message=message, fields={}, consumer_name="c")
        with bind_trace(request_id="req-1"):
            try:
                await worker._invoke_handler(claim, spec)
            except ValueError as error:
                monkeypatch.setattr(worker, "_complete_terminal_result", AsyncMock())
                await worker._handle_handler_failure(claim, error)
    result = worker._complete_terminal_result.await_args
    told, stored = result.args[1].error["message"], result.kwargs["dlq_details"]["error"]
    assert (told, stored) == (("work.do failed. Request req-1", "ValueError") if mode == "private" else (SECRET, SECRET))
    _checked(log, mode, told, stored)


@MODES
@pytest.mark.parametrize("threaded", [False, True])
def test_a_scheduled_job(invocation, log, mode, threaded):  # noqa: F811
    @cron(alias="nightly", cron_expression="* * * * *", errors=mode)
    async def job():
        _fail()

    @cron(alias="nightly", cron_expression="* * * * *", errors=mode)
    def job_in_a_thread():
        _fail()

    with pytest.raises(ValueError):
        asyncio.run(invocation.invoke(job_in_a_thread if threaded else job))
    assert "Job raised" in log.getvalue()
    _checked(log, mode)


@MODES
@pytest.mark.asyncio
async def test_a_background_job(monkeypatch, log, mode):
    monkeypatch.setattr(bundle_loader, "load_saved_bundle_props", AsyncMock())

    class App:
        @on_job(errors=mode)
        async def work(self, **_kwargs):
            _fail()

    with pytest.raises(ValueError) as failed, bind_trace(request_id="req-1"):
        await run_background_job(App(), bundle_id="bundle.demo", tenant="t", project="p", params={})
    logging.getLogger("proc").error("The app's work failed", exc_info=failed.value)
    with bind_trace(request_id="req-1"):
        told = private_errors.told_to_caller(failed.value, "This work")
    assert told == ("This work failed. Request req-1" if mode == "private" else SECRET)
    _checked(log, mode, told)


def _private_error():
    with pytest.raises(ValueError) as caught, app_errors("private"):
        _fail()
    return caught.value


@pytest.mark.parametrize("how", ["from", "during", "from None", "group", "group in a group"])
def test_an_error_raised_over_a_private_one_is_private_too(log, how):
    inner = _private_error()
    try:
        if how == "group":
            raise ExceptionGroup("several", [KeyError("other"), inner])
        if how == "group in a group":
            raise RuntimeError("outer") from ExceptionGroup("several", [ExceptionGroup("deep", [inner])])
        try:
            raise inner
        except ValueError as error:
            if how == "from":
                raise RuntimeError(f"outer {error}") from error
            if how == "from None":
                raise RuntimeError(f"outer {error}") from None
            raise RuntimeError(f"outer {error}")
    except Exception as error:
        assert is_private(error)
        logging.getLogger("x").exception("caught")
        logging.getLogger("x").warning("again: %s", error)
        logging.getLogger("x").warning("named: %(error)s", {"error": error})
        logging.getLogger("x").warning(error)
    _checked(log, "private")
    assert "ERROR caught" in log.getvalue() and log.getvalue().count("WARNING") == 3


def test_each_error_behind_a_private_one_is_private_when_it_is_logged_alone(log):
    with pytest.raises(RuntimeError) as caught, app_errors("private"):
        try:
            _fail()
        except ValueError as error:
            raise RuntimeError("outer") from ExceptionGroup("several", [KeyError("other"), error])
    group = caught.value.__cause__
    for error in (group, *group.exceptions):
        logging.getLogger("x").error("%s", error)
        logging.getLogger("x").error("%s", [{"all": (error,)}])
        logging.getLogger("x").error("%s %s", "one", {error})
    assert SECRET not in log.getvalue() and log.getvalue().count("ValueError") >= 3


def test_the_mark_is_found_behind_any_number_of_errors(log):
    error = _private_error()
    for number in range(200):
        outer = RuntimeError(f"{number} {SECRET}")
        outer.__cause__ = error
        error = outer
    logging.getLogger("x").error("caught", exc_info=error)
    assert SECRET not in log.getvalue() and "RuntimeError" in log.getvalue()


def test_an_ordinary_error_is_written_as_ever(log):
    with app_errors("private"):
        pass
    try:
        _fail()
    except ValueError as error:
        assert not is_private(error)
        logging.getLogger("x").exception("caught %s", error)
    assert log.getvalue().count(SECRET) >= 2 and "Traceback (most recent call last)" in log.getvalue()


def test_a_fault_of_the_filter_loses_no_line_and_shows_no_text(log, monkeypatch):
    monkeypatch.setattr(private_errors, "_described", lambda _error: 1 / 0)
    with bind_trace(request_id="req-1"):
        try:
            raise _private_error()
        except ValueError as error:
            logging.getLogger("x").exception("caught %s", error)
    assert SECRET not in log.getvalue()
    assert "ZeroDivisionError" in log.getvalue() and "ValueError" in log.getvalue() and "req-1" in log.getvalue()


@pytest.mark.parametrize("declare", [
    lambda word: api(errors=word), lambda word: mcp(errors=word), lambda word: ui_widget(icon="x", errors=word),
    lambda word: cron(errors=word), lambda word: on_job(errors=word), lambda word: data_bus_handler(subject="a.b", errors=word)])
def test_an_unknown_word_is_refused_when_the_app_loads(declare):
    for word in ("Private", "", None, True):
        with pytest.raises(ValueError, match="Unsupported errors"):
            declare(word)


def test_the_declaration_reaches_the_platform_and_an_app_without_one_stays_as_it_was():
    def app(**word):
        class App:
            @api(alias="a", **word)
            async def a(self): ...
            @mcp(alias="b", **word)
            async def b(self): ...
            @ui_widget(icon="x", alias="c", **word)
            async def c(self): ...
            @cron(alias="d", **word)
            async def d(self): ...
            @data_bus_handler(subject="e.f", **word)
            async def e(self, ctx, message): ...
            @on_job(**word)
            async def f(self): ...
        found = discover_bundle_interface_manifest(App(), bundle_id="b")
        return [spec.errors for spec in (*found.api_endpoints, *found.mcp_endpoints, *found.ui_widgets,
                                         *found.scheduled_jobs, *found.data_bus_handlers, found.on_job)]

    assert app(errors="private") == ["private"] * 6
    assert app() == ["logged"] * 6
