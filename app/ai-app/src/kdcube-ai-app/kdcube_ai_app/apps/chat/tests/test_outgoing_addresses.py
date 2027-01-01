# SPDX-License-Identifier: MIT

"""The lines the network libraries write keep an address's host, never its path or query."""

from __future__ import annotations

import asyncio
import gc
import http.server
import io
import logging
import threading
import time
from types import SimpleNamespace

import httpx
import pytest

from kdcube_ai_app.apps.utils.outgoing_addresses import (
    OUTGOING_CALL_LIBRARIES,
    cut_addresses,
    keep_addresses_out_of_logs,
)

MADE_UP = "Zq81-made-up-key-77"
ADDRESS = f"https://mcp.example.com/s/{MADE_UP}/mcp?token={MADE_UP}"
QUIET = ("hpack", "httpcore", "httpcore2", "websockets")


@pytest.fixture
def lines():
    """What a handler attached to the root writes, at every level."""
    root, written = logging.getLogger(), io.StringIO()
    handler = logging.StreamHandler(written)
    handler.setFormatter(logging.Formatter("%(name)s %(message)s"))
    level, make = root.level, logging.getLogRecordFactory()
    levels = {name: logging.getLogger(name).level for name in (*OUTGOING_CALL_LIBRARIES, *QUIET)}
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    for name in levels:
        logging.getLogger(name).setLevel(logging.NOTSET)
    keep_addresses_out_of_logs()
    try:
        yield written
    finally:
        root.removeHandler(handler)
        root.setLevel(level)
        logging.setLogRecordFactory(make)
        for name, was in levels.items():
            logging.getLogger(name).setLevel(was)


@pytest.fixture
def server():
    """A server of the test's own: ``/end/...`` answers, every other path sends on to it."""

    class Answers(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            on = "/end/" not in self.path
            self.send_response(302 if on else 200)
            if on:
                self.send_header("Location", f"/end/{MADE_UP}")
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_POST = do_DELETE = do_GET

        def log_message(self, *_):
            pass

    held = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Answers)
    threading.Thread(target=held.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{held.server_port}"
    finally:
        held.shutdown()
        held.server_close()


def test_the_mcp_client_as_for_an_outside_service(lines, server):
    """Also the guard for a new version of ``mcp``: whatever library makes its calls, no key is written."""
    mcp = pytest.importorskip("mcp")
    streamable_http = pytest.importorskip("mcp.client.streamable_http")

    async def call():
        async with asyncio.timeout(5):
            async with streamable_http.streamable_http_client(f"{server}/end/{MADE_UP}/mcp?token={MADE_UP}") as streams:
                async with mcp.ClientSession(streams[0], streams[1]) as session:
                    await session.initialize()

    # The server speaks no MCP, so the call ends in an error of one kind or another.
    with pytest.raises(BaseException):
        asyncio.run(call())
    assert "127.0.0.1" in lines.getvalue(), "the call was never written, so nothing is shown"
    assert MADE_UP not in lines.getvalue()


@pytest.mark.parametrize("library", ["httpx", "httpx2"])
def test_a_call_that_is_sent_on(lines, server, library):
    client = pytest.importorskip(library)
    client.get(f"{server}/s/{MADE_UP}?token={MADE_UP}", follow_redirects=True)
    assert lines.getvalue().count("HTTP Request: GET http://127.0.0.1") == 2
    assert MADE_UP not in lines.getvalue()


def test_urllib3_sent_on_and_tried_again(lines, server):
    urllib3 = pytest.importorskip("urllib3")
    urllib3.PoolManager().request("GET", f"{server}/s/{MADE_UP}")
    with pytest.raises(urllib3.exceptions.MaxRetryError):
        urllib3.PoolManager().request(
            "GET", f"http://127.0.0.1:9/s/{MADE_UP}?token={MADE_UP}", retries=urllib3.Retry(2, backoff_factor=0)
        )
    assert "Redirecting" in lines.getvalue() and "Retrying" in lines.getvalue()
    assert MADE_UP not in lines.getvalue()


def test_a_task_nobody_waited_for(lines):
    async def refused():
        httpx.Response(401, request=httpx.Request("GET", ADDRESS)).raise_for_status()

    async def lose_it():
        task = asyncio.create_task(refused())
        await asyncio.sleep(0)
        del task
        gc.collect()
        await asyncio.sleep(0)

    asyncio.run(lose_it())
    written = lines.getvalue()
    assert "never retrieved" in written and "https://mcp.example.com/..." in written
    assert "test_outgoing_addresses.py:" in written, "the place in the code stays"
    assert MADE_UP not in written


@pytest.mark.parametrize("name", sorted(OUTGOING_CALL_LIBRARIES))
def test_every_logger_of_a_library_is_covered(lines, name):
    logger = logging.getLogger(f"{name}.a_logger_of_tomorrow")
    logger.warning("Connecting to %s", ADDRESS)
    logger.warning(f"Connecting to {ADDRESS}")
    assert lines.getvalue().count("https://mcp.example.com/...") == 2
    assert MADE_UP not in lines.getvalue()


@pytest.mark.parametrize("name", QUIET)
def test_headers_are_never_written(lines, name):
    logging.getLogger(f"{name}.connection").debug("headers %s", [(b"Set-Cookie", MADE_UP)])
    assert lines.getvalue() == ""


def test_the_place_of_a_fault_stays_in_a_traceback(lines):
    try:
        raise OSError(f"no answer from /s/{MADE_UP}")
    except OSError:
        logging.getLogger("urllib3.connectionpool").exception("failed")
    assert f'File "{__file__}", line ' in lines.getvalue()
    assert "OSError: no answer from /..." in lines.getvalue()


def test_an_address_in_a_traceback_is_cut_too(lines):
    try:
        httpx.Response(401, request=httpx.Request("GET", ADDRESS)).raise_for_status()
    except httpx.HTTPStatusError:
        logging.getLogger("mcp.client.streamable_http").exception("Error in post_writer")
    assert "HTTPStatusError" in lines.getvalue() and "https://mcp.example.com/..." in lines.getvalue()
    assert MADE_UP not in lines.getvalue()


def test_an_app_s_own_line_is_left_as_it_is(lines):
    logging.getLogger("app.of.somebody").warning("see %s", "https://example.com/docs/page")
    assert "https://example.com/docs/page" in lines.getvalue()


def test_a_line_that_cannot_be_read_is_replaced_and_breaks_nothing(lines):
    class Broken:
        def __str__(self):
            raise RuntimeError(MADE_UP)

    logging.getLogger("httpx").warning("%s", Broken())
    assert "could not be read" in lines.getvalue() and MADE_UP not in lines.getvalue()


def test_it_is_there_once_however_often_it_is_asked_for(lines):
    make = logging.getLogRecordFactory()
    keep_addresses_out_of_logs()
    assert logging.getLogRecordFactory() is make


@pytest.mark.parametrize("written, kept", [
    ("https://example.com", "https://example.com"),
    ("https://example.com/", "https://example.com/"),
    ("https://example.com/a", "https://example.com/..."),
    ("https://example.com?key=a", "https://example.com/..."),
    ("https://example.com/#a", "https://example.com/..."),
    ("https://user:word@example.com:8443/a", "https://example.com:8443/..."),
    ("http://[::1]:8080/a", "http://[::1]:8080/..."),
    ("HTTPS://Example.com/a'b(c),d", "HTTPS://Example.com/..."),
    ('https://example.com:443 "GET /a?b=c HTTP/1.1" 200 5', 'https://example.com:443 "GET /... HTTP/1.1" 200 5'),
    ("Redirecting https://a.example/x -> https://b.example/y", "Redirecting https://a.example/... -> https://b.example/..."),
    ("url: /s/key?a=b (attempt 2)", "url: /... (attempt 2)"),
    ("url:/s/key", "url:/..."),
    ("//example.com/s/key", "/..."),
    ("example.com/s/key", "example.com/..."),
    ("to example.com:443/s/key?a=b now", "to example.com:443/... now"),
    ("Location: b'/s/key'", "Location: b'/..."),
    ("python-httpx/0.29.0 aiohttp/3.14.5", "python-httpx/0.29.0 aiohttp/3.14.5"),
    ("done, defined at /app/service.py:12> text/html HTTP/1.1", "done, defined at /app/service.py:12> text/html HTTP/1.1"),
    ("/s/key.py:12?a", "/..."),
    ("50% of nothing", "50% of nothing"),
])
def test_what_stays_of_an_address(written, kept):
    assert cut_addresses(written) == kept


@pytest.mark.parametrize("piece", ["a", "a.", "a-", "a:", "/", "/a", "a/", ":/", "a:/", "a://", ".py:1", "/a.py:1", "1", "|", " |", 'File "', "é", "\n"])
def test_a_very_long_word_of_a_service_is_read_at_once(piece):
    word = piece * (400_000 // len(piece))
    began = time.perf_counter()
    cut_addresses(word)
    cut_addresses(f"Unknown SSE event: {word}!")
    assert time.perf_counter() - began < 2


def test_configure_logging_turns_it_on(monkeypatch, tmp_path):
    from kdcube_ai_app.apps.utils import logging_config

    monkeypatch.setenv("LOG_DIR", str(tmp_path))
    monkeypatch.setenv("LOG_FILE_PREFIX", "proc")
    monkeypatch.setenv("LOG_LEVEL", "INFO")
    log = SimpleNamespace(LOG_LEVEL="INFO", LOG_MAX_MB=1, LOG_BACKUP_COUNT=1, LOG_DIR=str(tmp_path), LOG_FILE_PREFIX="proc")
    monkeypatch.setattr(logging_config, "get_settings", lambda: SimpleNamespace(PLATFORM=SimpleNamespace(LOG=log)))
    root = logging.getLogger()
    handlers, level, make = list(root.handlers), root.level, logging.getLogRecordFactory()
    try:
        logging_config.configure_logging()
        with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200))) as client:
            client.get(ADDRESS)
        written = (tmp_path / "proc.log").read_text(encoding="utf-8")
        assert "https://mcp.example.com/..." in written and MADE_UP not in written
    finally:
        for handler in list(root.handlers):
            root.removeHandler(handler)
            handler.close()
        for handler in handlers:
            root.addHandler(handler)
        root.setLevel(level)
        logging.setLogRecordFactory(make)
