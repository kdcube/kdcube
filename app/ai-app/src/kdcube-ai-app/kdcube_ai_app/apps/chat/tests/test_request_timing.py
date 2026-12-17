# SPDX-License-Identifier: MIT

"""Slow-request lines from the request trace middleware, and the loop-lag sampler.

A person's request can wait before the app's handler runs, while the worker's
event loop is busy. These two signals show where that time goes: the
middleware's line gives a request's own time from arrival to response start,
and the sampler says when the loop itself ran late.
"""
from __future__ import annotations

import asyncio
import logging
import time

import pytest

from kdcube_ai_app.apps.middleware import request_trace
from kdcube_ai_app.apps.middleware.request_trace import RequestTraceMiddleware
from kdcube_ai_app.apps.utils import loop_lag


def _scope(path="/api/integrations/x", query=b"token=secret-value"):
    return {"type": "http", "method": "POST", "path": path, "query_string": query, "headers": []}


async def _drive(app):
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    await app(_scope(), receive, send)
    return sent


def _app(*, before_start=0.0, after_start=0.0, status=200):
    async def app(scope, receive, send):
        await asyncio.sleep(before_start)
        await send({"type": "http.response.start", "status": status, "headers": []})
        await asyncio.sleep(after_start)
        await send({"type": "http.response.body", "body": b"ok"})
    return app


def _timing_lines(caplog):
    return [r.getMessage() for r in caplog.records if r.name == "kdcube.request.timing"]


@pytest.mark.asyncio
async def test_a_slow_request_logs_one_line_without_its_query(monkeypatch, caplog):
    monkeypatch.setenv(request_trace.SLOW_REQUEST_ENV, "0.02")
    caplog.set_level(logging.INFO, logger="kdcube.request.timing")

    await _drive(RequestTraceMiddleware(_app(before_start=0.05, status=201)))

    lines = _timing_lines(caplog)
    assert len(lines) == 1
    assert lines[0].startswith("Slow request: POST /api/integrations/x status=201 to_response_start=")
    assert "secret-value" not in lines[0]


@pytest.mark.asyncio
async def test_a_fast_request_logs_nothing(monkeypatch, caplog):
    monkeypatch.setenv(request_trace.SLOW_REQUEST_ENV, "5")
    caplog.set_level(logging.INFO, logger="kdcube.request.timing")

    await _drive(RequestTraceMiddleware(_app()))

    assert _timing_lines(caplog) == []


@pytest.mark.asyncio
async def test_a_stream_that_starts_quickly_is_not_slow(monkeypatch, caplog):
    monkeypatch.setenv(request_trace.SLOW_REQUEST_ENV, "0.02")
    caplog.set_level(logging.INFO, logger="kdcube.request.timing")

    await _drive(RequestTraceMiddleware(_app(after_start=0.05)))

    assert _timing_lines(caplog) == []


@pytest.mark.asyncio
async def test_zero_turns_the_line_off(monkeypatch, caplog):
    monkeypatch.setenv(request_trace.SLOW_REQUEST_ENV, "0")
    caplog.set_level(logging.INFO, logger="kdcube.request.timing")

    await _drive(RequestTraceMiddleware(_app(before_start=0.03)))

    assert _timing_lines(caplog) == []


@pytest.mark.parametrize("raw, expected", [("", 1.0), ("2.5", 2.5), ("0", 0.0), ("-1", 0.0), ("x", 1.0)])
def test_slow_request_threshold_from_env(monkeypatch, raw, expected):
    monkeypatch.setenv(request_trace.SLOW_REQUEST_ENV, raw)
    assert request_trace.slow_request_threshold() == expected


@pytest.mark.asyncio
async def test_loop_lag_sampler_warns_when_the_loop_is_blocked(caplog):
    caplog.set_level(logging.WARNING, logger="kdcube.loop_lag")
    task = asyncio.get_running_loop().create_task(
        loop_lag.watch_loop_lag(threshold=0.05, interval=0.01)
    )
    await asyncio.sleep(0.03)
    time.sleep(0.15)  # hold the loop, as CPU work in a handler would
    await asyncio.sleep(0.03)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    warnings = [r.getMessage() for r in caplog.records if r.name == "kdcube.loop_lag"]
    assert warnings and warnings[0].startswith("Event loop lag: woke ")


@pytest.mark.asyncio
async def test_loop_lag_sampler_is_off_at_zero(monkeypatch):
    monkeypatch.setenv(loop_lag.LOOP_LAG_ENV, "0")
    assert loop_lag.start_loop_lag_watch("test") is None
