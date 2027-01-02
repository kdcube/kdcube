# SPDX-License-Identifier: MIT

"""What chat-proc does between its stop signal and the end of its answers."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.proc import web_app
from kdcube_ai_app.apps.chat.sdk.config import _log_seconds, DEFAULT_ANSWER_WHILE_LEAVING_SEC


def _setting(monkeypatch, seconds: float, window: str | None = None) -> None:
    monkeypatch.setattr(web_app, "get_settings", lambda: SimpleNamespace(
        PLATFORM=SimpleNamespace(SERVICE=SimpleNamespace(ANSWER_WHILE_LEAVING_SEC=seconds))))
    monkeypatch.delenv("PROC_UVICORN_GRACEFUL_SHUTDOWN_TIMEOUT_SEC", raising=False)
    if window is None:
        monkeypatch.delenv("PROC_CONTAINER_STOP_TIMEOUT_SEC", raising=False)
    else:
        monkeypatch.setenv("PROC_CONTAINER_STOP_TIMEOUT_SEC", window)


@pytest.mark.parametrize("seconds, window, answers, graceful", [
    (25.0, None, 25, 85),   # the default stop window of 120 s
    (0.0, None, 0, 110),    # one server alone: as before
    (25.0, "30", 10, 10),   # never more than a third of the window
])
def test_answering_and_shutdown_fit_into_the_stop_window(monkeypatch, seconds, window, answers, graceful):
    _setting(monkeypatch, seconds, window)
    assert web_app._get_proc_answer_while_leaving_sec() == answers
    assert web_app._get_proc_graceful_shutdown_timeout_sec() == graceful
    assert answers + graceful + 10 <= int(window or 120)


def test_the_setting_reads_numbers_only():
    read = lambda value: _log_seconds(value, DEFAULT_ANSWER_WHILE_LEAVING_SEC, "x")  # noqa: E731
    assert (read(None), read(40), read(0), read("soon")) == (25.0, 40.0, 0.0, 25.0)


@pytest.mark.asyncio
async def test_a_leaving_worker_claims_nothing_and_health_says_so():
    import json

    claimed = []
    app = web_app.app
    before = dict(app.state._state)
    try:
        app.state.draining = app.state.leaving = False
        app.state.processor = SimpleNamespace(stop_claiming=lambda: claimed.append("stopped"))
        web_app._begin_leaving(app)
        assert claimed == ["stopped"]
        answer = await web_app.health()
        assert answer.status_code == 503 and json.loads(answer.body)["draining"] is True
        alive = await web_app.health_live()
        assert alive["draining"] is False, "the worker still answers"
    finally:
        app.state._state.clear()
        app.state._state.update(before)
