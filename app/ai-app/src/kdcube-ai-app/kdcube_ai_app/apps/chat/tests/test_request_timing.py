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
from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.sdk import config as sdk_config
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
async def test_a_slow_request_logs_one_line_without_its_query(caplog):
    caplog.set_level(logging.INFO, logger="kdcube.request.timing")

    await _drive(RequestTraceMiddleware(_app(before_start=0.05, status=201), slow_request_sec=0.02))

    lines = _timing_lines(caplog)
    assert len(lines) == 1
    assert lines[0].startswith("Slow request: POST /api/integrations/x status=201 to_response_start=")
    assert "secret-value" not in lines[0]


@pytest.mark.asyncio
async def test_a_fast_request_logs_nothing(caplog):
    caplog.set_level(logging.INFO, logger="kdcube.request.timing")

    await _drive(RequestTraceMiddleware(_app(), slow_request_sec=5.0))

    assert _timing_lines(caplog) == []


@pytest.mark.asyncio
async def test_a_stream_that_starts_quickly_is_not_slow(caplog):
    caplog.set_level(logging.INFO, logger="kdcube.request.timing")

    await _drive(RequestTraceMiddleware(_app(after_start=0.05), slow_request_sec=0.02))

    assert _timing_lines(caplog) == []


@pytest.mark.asyncio
async def test_zero_turns_the_line_off(caplog):
    caplog.set_level(logging.INFO, logger="kdcube.request.timing")

    await _drive(RequestTraceMiddleware(_app(before_start=0.03), slow_request_sec=0.0))

    assert _timing_lines(caplog) == []


def _settings(**log):
    return SimpleNamespace(PLATFORM=SimpleNamespace(LOG=SimpleNamespace(**log)))


def test_thresholds_come_from_the_service_log_settings(monkeypatch):
    monkeypatch.setattr(
        sdk_config, "get_settings",
        lambda: _settings(SLOW_REQUEST_SEC=2.5, LOOP_LAG_WARN_SEC=0.0),
    )
    assert request_trace.slow_request_threshold() == 2.5
    assert RequestTraceMiddleware(_app()).slow_request_sec == 2.5
    assert loop_lag.loop_lag_threshold() == 0.0


def test_unreadable_settings_give_the_defaults(monkeypatch):
    def _broken():
        raise RuntimeError("no descriptor")

    monkeypatch.setattr(sdk_config, "get_settings", _broken)
    assert request_trace.slow_request_threshold() == request_trace.DEFAULT_SLOW_REQUEST_SEC
    assert loop_lag.loop_lag_threshold() == loop_lag.DEFAULT_THRESHOLD_SEC


@pytest.mark.parametrize(
    "value, expected",
    [(None, 1.0), (2.5, 2.5), (3, 3.0), (0, 0.0), (-1, 0.0), ("2", 1.0), (True, 1.0)],
)
def test_descriptor_seconds_parsing(value, expected):
    assert sdk_config._log_seconds(value, 1.0, "log.slow_request_sec") == expected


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
async def test_loop_lag_sampler_is_off_at_zero():
    assert loop_lag.start_loop_lag_watch("test", threshold=0.0) is None


@pytest.mark.parametrize("component", ["ingress", "proc"])
def test_the_service_descriptor_sets_both_thresholds(monkeypatch, component):
    from kdcube_ai_app.apps.chat.sdk import config_scopes

    values = {
        f"platform.services.{component}.log.slow_request_sec": 2,
        f"platform.services.{component}.log.loop_lag_warn_sec": 0,
    }
    for module in (config_scopes, sdk_config):
        original = getattr(module, "_load_assembly_plain")
        monkeypatch.setattr(
            module, "_load_assembly_plain",
            lambda path, _original=original: values[path] if path in values else _original(path),
        )
    settings = sdk_config.Settings(GATEWAY_COMPONENT=component, _env_file=None)
    monkeypatch.setattr(sdk_config, "get_settings", lambda: settings)

    assert RequestTraceMiddleware(_app()).slow_request_sec == 2.0
    assert loop_lag.start_loop_lag_watch(component) is None
