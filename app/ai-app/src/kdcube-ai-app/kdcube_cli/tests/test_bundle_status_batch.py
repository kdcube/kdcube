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


UNSUPPORTED = SystemExit(
    'Docker command failed: ... {"detail":[{"type":"missing","loc":["body","bundle_id"],"msg":"Field required"}]}')


def _wire_old_platform(monkeypatch, tmp_path, per_app):
    """A chat-proc built from a platform before the batched form: the batch gets 422, single ids answer."""
    calls = []

    def docker_output(cmd, **kwargs):
        calls.append(cmd[-1])
        if '"bundle_ids"' in cmd[-1]:
            raise UNSUPPORTED
        bundle_id = json.loads(cmd[-1].split("data=", 1)[1].split(".encode", 1)[0].strip("'\""))["bundle_id"]
        return json.dumps(per_app[bundle_id])

    monkeypatch.setattr(cli, "_runtime_proc_status", lambda ctx, env: {"chat_proc_running": True})
    monkeypatch.setattr(cli, "_docker_output", docker_output)
    return SimpleNamespace(docker_dir=tmp_path), calls


def test_an_older_chat_proc_without_the_batch_form_is_asked_per_app(monkeypatch, tmp_path):
    """Review of 7419b56cf: an instance pinned to an older platform answers the batch with 422; every app then
    read PROBE_UNAVAILABLE on a healthy instance."""
    ok = {"status": "ok", "loaded": True, "source": {"mode": "git"}}
    ctx, calls = _wire_old_platform(monkeypatch, tmp_path, {"a@1": ok, "b@1": ok})
    live = cli._live_bundles_status(ctx, Path(tmp_path / ".env"), bundle_ids=["a@1", "b@1"])
    assert len(calls) == 3 and '"bundle_ids"' in calls[0]  # the batch, then one call per app
    assert live["a@1"]["loaded"] is True and live["b@1"]["loaded"] is True
    assert live["a@1"]["probe"] == live["b@1"]["probe"] == "per_app"


def test_the_per_app_path_asks_at_most_its_limit_and_names_the_rest(monkeypatch, tmp_path):
    ok = {"status": "ok", "loaded": True}
    ids = [f"a{i}@1" for i in range(10)]
    ctx, calls = _wire_old_platform(monkeypatch, tmp_path, {app_id: ok for app_id in ids})
    live = cli._live_bundles_status(ctx, Path(tmp_path / ".env"), bundle_ids=ids)
    assert len(calls) == 1 + cli.PER_APP_STATUS_LIMIT  # the batch, then at most the limit
    skipped = [app_id for app_id in ids if live[app_id].get("available") is False]
    assert skipped == ids[cli.PER_APP_STATUS_LIMIT:]
    assert all("not probed" in live[app_id]["reason"] for app_id in skipped)


def test_the_batched_path_names_its_form(monkeypatch, tmp_path):
    ctx, _ = _wire(monkeypatch, tmp_path, {"status": "ok", "bundles": {"a@1": {"status": "ok", "loaded": True}}})
    assert cli._live_bundles_status(ctx, Path(tmp_path / ".env"), bundle_ids=["a@1"])["a@1"]["probe"] == "batched"


def test_a_refused_batch_is_not_mistaken_for_an_older_platform(monkeypatch, tmp_path):
    refused = SystemExit('Docker command failed: ... {"detail":"Burst limit exceeded (11/10)"}')
    ctx, calls = _wire(monkeypatch, tmp_path, refused)
    live = cli._live_bundles_status(ctx, Path(tmp_path / ".env"), bundle_ids=["a@1", "b@1"])
    assert len(calls) == 1 and all(item["available"] is False for item in live.values())
