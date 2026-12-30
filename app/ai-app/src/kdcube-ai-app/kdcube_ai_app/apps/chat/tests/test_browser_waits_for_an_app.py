# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A person who opens an address of an app that is starting sees a page; a program gets the JSON as before."""
from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from kdcube_ai_app.apps.chat.proc import web_app
from kdcube_ai_app.infra.plugin.app_readiness import (
    ApplicationLifecycleState as State,
    ApplicationNotReadyError,
    ApplicationReadinessMode,
    ApplicationReadinessSnapshot,
)

BROWSER = {"accept": "text/html,application/xhtml+xml,*/*;q=0.8", "sec-fetch-mode": "navigate"}
TOP = {**BROWSER, "sec-fetch-dest": "document"}
PROGRAMS = [
    ("GET", {}),
    ("GET", {"accept": "*/*"}),
    ("GET", {"accept": "application/json"}),
    ("GET", {"accept": "text/html", "sec-fetch-mode": "cors", "sec-fetch-dest": "empty"}),
    ("POST", TOP),
    # The page around a frame may read the JSON and show its own notice; without the mark it could be a frame.
    ("GET", {**BROWSER, "sec-fetch-dest": "iframe"}),
    ("GET", {**BROWSER, "sec-fetch-dest": "frame"}),
    ("GET", {"accept": BROWSER["accept"]}),
]


def _request(method: str, headers: dict[str, str]) -> Request:
    return Request({
        "type": "http", "method": method, "path": "/api/integrations/bundles/t/p/app@1/widgets/board",
        "query_string": b"code=once", "scheme": "https", "server": ("app.example.com", 443),
        "headers": [(name.encode(), value.encode()) for name, value in headers.items()],
    })


def _not_ready(state: State = State.PREPARING) -> ApplicationNotReadyError:
    return ApplicationNotReadyError(ApplicationReadinessSnapshot(
        tenant="t", project="p", application_id="app@1", readiness=ApplicationReadinessMode.INDEPENDENT,
        state=state, desired_generation="2", ready_generation="1", attempt=1, error_code=None,
        error_message=None, retry_at=None, started_at=None, finished_at=None, updated_at="2026-12-24T00:00:00Z",
    ))


def _stale_widget() -> HTTPException:
    return HTTPException(status_code=503, headers={"Retry-After": "2"}, detail={
        "type": "application_not_ready", "application_id": "app@1", "state": "widget_artifact_stale",
        "retryable": True, "widget_alias": "board",
    })


@pytest.mark.asyncio
async def test_a_person_sees_the_waiting_page():
    request = _request("GET", TOP)
    for response in (
        await web_app.application_not_ready_handler(request, _not_ready()),
        await web_app.http_error_handler(request, _stale_widget()),
    ):
        body = response.body.decode()
        assert response.status_code == 503 and response.headers["retry-after"] == "2"
        assert response.media_type == "text/html" and response.headers["cache-control"] == "no-store"
        assert "This site is getting ready" in body
        assert '"autoRetry":true' in body and '"loadDirectly":true' in body
        assert "application_not_ready" not in body


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [State.FAILED, State.DEPROVISIONING, State.DEPROVISION_FAILED])
async def test_the_page_does_not_try_again_by_itself_when_only_an_operator_can_help(state):
    response = await web_app.application_not_ready_handler(_request("GET", TOP), _not_ready(state))
    assert "This site needs attention" in response.body.decode()
    assert '"autoRetry":false' in response.body.decode()


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "headers"), PROGRAMS)
async def test_a_program_gets_the_json_as_before(method, headers):
    request = _request(method, headers)

    response = await web_app.application_not_ready_handler(request, _not_ready())
    assert (response.status_code, response.headers["retry-after"]) == (503, "2")
    assert json.loads(response.body) == {
        "type": "application_not_ready", "application_id": "app@1", "state": "preparing", "retryable": True,
    }

    stale = _stale_widget()
    response = await web_app.http_error_handler(request, stale)
    assert (response.status_code, response.headers["retry-after"]) == (503, "2")
    assert json.loads(response.body) == {"detail": stale.detail}


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "detail"), [(503, "busy"), (503, {"type": "other"}), (404, "Not found")])
async def test_every_other_error_stays_as_it_was(status, detail):
    response = await web_app.http_error_handler(
        _request("GET", TOP), HTTPException(status_code=status, detail=detail))
    assert response.status_code == status and json.loads(response.body) == {"detail": detail}


def test_both_answers_are_the_ones_the_server_uses():
    handlers = web_app.app.exception_handlers
    assert handlers[ApplicationNotReadyError] is web_app.application_not_ready_handler
    assert handlers[HTTPException] is web_app.http_error_handler


# Runs the page's own script again and again, as a browser does when it loads the page, with a clock that jumps.
_BROWSER = """
const script = require("fs").readFileSync(0, "utf8");
let now = 1000000, loads = 0, asked = 0, text = "", next = null;
const kept = {};
const stored = process.argv[2] === "refused"
  ? { getItem() { throw new Error("refused"); }, setItem() { throw new Error("refused"); } }
  : { getItem: (k) => kept[k] ?? null, setItem: (k, v) => { kept[k] = v; } };
Date.now = () => now;
const part = { addEventListener() {}, set textContent(value) { text = value; } };
globalThis.document = { getElementById: () => part };
globalThis.window = {
  location: { pathname: "/board", href: "/board?code=once#top", reload() { loads += 1; next = "load"; } },
  sessionStorage: stored, setInterval: () => 0, clearInterval() {},
  setTimeout(run, delay) { next = () => { now += delay; return run(); }; },
  fetch() { asked += 1; throw new Error("the page must not ask in the background"); },
};
const wait = async () => {
  const from = now, before = loads;
  next = "load";
  for (let turn = 0; next && turn < 100; turn += 1) {
    const step = next;
    next = null;
    if (step === "load") new Function(script)(); else await step();
  }
  return { loads: loads - before, seconds: (now - from) / 1000, text };
};
(async () => {
  const first = await wait();
  now += 3600 * 1000;
  console.log(JSON.stringify({ first, later: await wait(), asked }));
})();
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
@pytest.mark.asyncio
async def test_the_page_loads_itself_eight_times_at_most_and_never_asks_in_the_background():
    response = await web_app.application_not_ready_handler(_request("GET", TOP), _not_ready())
    script = re.search(r"<script nonce=[^>]*>(.*)</script>", response.body.decode(), re.S).group(1)

    def browser(storage: str) -> dict:
        run = subprocess.run(["node", "-e", _BROWSER, "page", storage], input=script, capture_output=True,
                             text=True, timeout=30)
        assert run.returncode == 0, run.stderr
        return json.loads(run.stdout)

    seen = browser("kept")
    assert (seen["first"]["loads"], seen["first"]["seconds"]) == (8, 102.5)
    assert "Use Try now" in seen["first"]["text"]
    assert seen["later"]["loads"] == 8, "a wait an hour later starts its own count"
    assert seen["asked"] == 0

    seen = browser("refused")
    assert seen["first"]["loads"] == 0 and "Use Try now" in seen["first"]["text"]
