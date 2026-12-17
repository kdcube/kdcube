"""A slow direct operation or CSRF request is split into its phases on the request-timing logger.

The trace middleware's slow-request line says that a request was slow; this line says where: ``before_ms`` (from
the request's arrival to the handler: authentication, the body, any wait for the event loop), then each phase.
A request under ``log.slow_request_sec`` logs nothing, and a nested peer call keeps its own line.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time

import pytest

from kdcube_ai_app.apps.chat.proc.rest.integrations import integrations
from kdcube_ai_app.apps.chat.tests.test_integrations_operations_auth import (
    _Redis,
    _dispatch,
    _patch_bundle_runtime,
    _request,
    _session,
)
from kdcube_ai_app.apps.middleware.request_trace import STATE_RECEIVED_MONOTONIC

LINE = re.compile(
    r"^Slow request phases: kind=(?P<kind>\w+) bundle=(?P<bundle>\S*) operation=(?P<operation>\S+) "
    r"before_ms=(?P<before>-?[0-9.]+) (?P<phases>(?:\w+_ms=-?[0-9.]+ )+)total_ms=(?P<total>[0-9.]+) "
    r"outcome=(?P<outcome>[a-z0-9_]+)$"
)


def _lines(caplog):
    return [m for m in (LINE.match(r.getMessage()) for r in caplog.records
                        if r.name == "kdcube.request.timing") if m]


def _phases(line):
    return {k[:-3]: float(v) for k, v in (p.split("=") for p in line["phases"].split())}


def _slow_instance(monkeypatch, seconds=0.05):
    original = integrations.get_workflow_instance_async

    async def slow(*args, **kwargs):
        await asyncio.sleep(seconds)
        return await original(*args, **kwargs)

    monkeypatch.setattr(integrations, "get_workflow_instance_async", slow)


def _arrived(request, seconds_ago):
    request.scope = {"state": {STATE_RECEIVED_MONOTONIC: time.monotonic() - seconds_ago}}
    return request


@pytest.mark.asyncio
async def test_a_slow_direct_operation_names_its_phases_and_the_wait_before_it(monkeypatch, caplog):
    _patch_bundle_runtime(monkeypatch)
    _slow_instance(monkeypatch)
    monkeypatch.setattr(integrations, "slow_request_threshold", lambda: 0.04)
    request = _arrived(_request(), 0.2)  # the request waited 200 ms before the handler started
    with caplog.at_level(logging.INFO, logger="kdcube.request.timing"):
        await _dispatch("canvas_read", _session(["kdcube:role:member"]), request=request)
    (line,) = _lines(caplog)
    assert (line["kind"], line["operation"], line["outcome"]) == ("operation", "canvas_read", "ok")
    phases = _phases(line)
    assert list(phases) == ["secrets", "spec", "instance", "prep", "handler"]
    assert phases["instance"] >= 45.0 and max(phases, key=phases.get) == "instance"
    assert float(line["before"]) >= 195.0
    assert float(line["total"]) >= float(line["before"]) + sum(phases.values()) - 1.0


@pytest.mark.asyncio
async def test_a_fast_request_logs_nothing(monkeypatch, caplog):
    _patch_bundle_runtime(monkeypatch)
    monkeypatch.setattr(integrations, "slow_request_threshold", lambda: 5.0)
    with caplog.at_level(logging.INFO, logger="kdcube.request.timing"):
        await _dispatch("canvas_read", _session(["kdcube:role:member"]), request=_arrived(_request(), 0.0))
    assert _lines(caplog) == []


@pytest.mark.asyncio
async def test_a_zero_threshold_turns_it_off(monkeypatch, caplog):
    _patch_bundle_runtime(monkeypatch)
    _slow_instance(monkeypatch)
    monkeypatch.setattr(integrations, "slow_request_threshold", lambda: 0.0)
    with caplog.at_level(logging.INFO, logger="kdcube.request.timing"):
        await _dispatch("canvas_read", _session(["kdcube:role:member"]), request=_arrived(_request(), 2.0))
    assert _lines(caplog) == []


@pytest.mark.asyncio
async def test_a_peer_call_keeps_its_own_line_only(monkeypatch, caplog):
    _patch_bundle_runtime(monkeypatch)
    _slow_instance(monkeypatch)
    monkeypatch.setattr(integrations, "slow_request_threshold", lambda: 0.01)
    with caplog.at_level(logging.INFO):
        await _dispatch("canvas_read", _session(["kdcube:role:member"]), internal_peer_call=True)
    assert _lines(caplog) == []
    assert any(r.getMessage().startswith("[call_bundle_op.peer]") for r in caplog.records)


@pytest.mark.asyncio
async def test_without_the_middleware_mark_before_is_unknown(monkeypatch, caplog):
    _patch_bundle_runtime(monkeypatch)
    _slow_instance(monkeypatch)
    monkeypatch.setattr(integrations, "slow_request_threshold", lambda: 0.04)
    with caplog.at_level(logging.INFO, logger="kdcube.request.timing"):
        await _dispatch("canvas_read", _session(["kdcube:role:member"]))
    (line,) = _lines(caplog)
    assert line["before"] == "-1.0"


@pytest.mark.asyncio
async def test_a_slow_csrf_request_names_its_phases(monkeypatch, caplog):
    _patch_bundle_runtime(monkeypatch)
    _slow_instance(monkeypatch)
    monkeypatch.setattr(integrations, "slow_request_threshold", lambda: 0.04)
    request = _arrived(_request(redis=_Redis(), cookie=True), 0.1)
    with caplog.at_level(logging.INFO, logger="kdcube.request.timing"):
        response = await integrations._bundle_operation_csrf_token(
            tenant="tenant-a", project="project-a", bundle_id="bundle.demo",
            operation="delegated_access_create", request=request, session=_session(["kdcube:role:member"]))
    assert json.loads(response.body)["csrf_token"]
    (line,) = _lines(caplog)
    assert (line["kind"], line["operation"], line["outcome"]) == ("csrf", "delegated_access_create", "ok")
    phases = _phases(line)
    assert list(phases) == ["secrets", "spec", "instance", "props", "mint"]
    assert all(value >= 0 for value in phases.values()) and phases["instance"] >= 45.0
