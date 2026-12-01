"""W48: `kdcube bundle status --apps a,b --live` asks chat-proc once for every app.

Trial 6 on spark1: the in-container probe is an anonymous caller, and one request per app tripped the gateway's
anonymous burst limit (10 per 60 s), so a healthy instance's receipt read UNKNOWN."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from kdcube_cli import cli


def _wire(monkeypatch, tmp_path, answer):
    calls = []

    def docker_output(cmd, **kwargs):
        calls.append(list(cmd))
        if isinstance(answer, BaseException):
            raise answer
        return json.dumps(answer)

    monkeypatch.setattr(cli, "_runtime_proc_status", lambda ctx, env: {"chat_proc_running": True})
    monkeypatch.setattr(cli, "_docker_output", docker_output)
    return SimpleNamespace(docker_dir=tmp_path), calls


def test_several_apps_take_one_exec_and_one_request(monkeypatch, tmp_path):
    ctx, calls = _wire(monkeypatch, tmp_path, {"status": "ok", "bundles": {
        "a@1": {"status": "ok", "loaded": True, "source": {"mode": "git"}},
        "b@1": {"status": "ok", "loaded": False},
    }})
    live = cli._live_bundles_status(ctx, Path(tmp_path / ".env"), bundle_ids=["a@1", "b@1", "c@1"])
    [cmd] = calls
    assert cmd[:2] == ["docker", "compose"] and "exec" in cmd and "chat-proc" in cmd
    script = cmd[-1]
    assert '"bundle_ids": ["a@1", "b@1", "c@1"]' in script and "/internal/bundles/status" in script
    assert live["a@1"]["loaded"] is True and live["a@1"]["available"] is True
    assert live["b@1"]["loaded"] is False
    assert live["c@1"]["available"] is False  # the endpoint gave no answer for it


def test_a_failed_probe_is_unavailable_for_every_app(monkeypatch, tmp_path):
    refused = SystemExit('Docker command failed: ... {"detail":"Burst limit exceeded (11/10)"}')
    ctx, calls = _wire(monkeypatch, tmp_path, refused)
    live = cli._live_bundles_status(ctx, Path(tmp_path / ".env"), bundle_ids=["a@1", "b@1"])
    assert len(calls) == 1
    assert all(item["available"] is False and "Burst limit" in item["reason"] for item in live.values())


def test_one_explicit_id_keeps_the_single_payload(monkeypatch, tmp_path):
    ctx, calls = _wire(monkeypatch, tmp_path, {"status": "ok", "loaded": True})
    live = cli._live_bundle_status(ctx, Path(tmp_path / ".env"), bundle_id="a@1")
    assert '"bundle_id": "a@1"' in calls[0][-1] and live["loaded"] is True
