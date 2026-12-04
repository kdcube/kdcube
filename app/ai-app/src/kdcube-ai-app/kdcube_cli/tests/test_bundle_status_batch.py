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


def test_the_batched_path_names_its_form(monkeypatch, tmp_path):
    ctx, _ = _wire(monkeypatch, tmp_path, {"status": "ok", "bundles": {"a@1": {"status": "ok", "loaded": True}}})
    assert cli._live_bundles_status(ctx, Path(tmp_path / ".env"), bundle_ids=["a@1"])["a@1"]["probe"] == "batched"


def test_a_refused_batch_is_not_mistaken_for_an_older_platform(monkeypatch, tmp_path):
    refused = SystemExit('Docker command failed: ... {"detail":"Burst limit exceeded (11/10)"}')
    ctx, calls = _wire(monkeypatch, tmp_path, refused)
    live = cli._live_bundles_status(ctx, Path(tmp_path / ".env"), bundle_ids=["a@1", "b@1"])
    assert len(calls) == 1 and all(item["available"] is False for item in live.values())


class _Gateway:
    """A fake clock and an anonymous burst limit of 10 requests per 60 s, as chat-proc's gateway enforces."""

    def __init__(self):
        self.now, self.sent, self.slept, self.refused = 0.0, [], [], 0

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds

    def admit(self):
        recent = [t for t in self.sent if t > self.now - 60]
        self.sent = recent
        if len(recent) >= 10:
            self.refused += 1
            return False
        self.sent.append(self.now)
        self.now += 0.5  # each call takes a moment
        return True


def _wire_paced(monkeypatch, tmp_path, ids):
    gateway, asked = _Gateway(), []

    def docker_output(cmd, **kwargs):
        if not gateway.admit():
            raise SystemExit('Docker command failed: ... {"detail":"Burst limit exceeded (11/10)"}')
        if '"bundle_ids"' in cmd[-1]:
            raise UNSUPPORTED
        bundle_id = json.loads(cmd[-1].split("data=", 1)[1].split(".encode", 1)[0].strip("'\""))["bundle_id"]
        asked.append(bundle_id)
        return json.dumps({"status": "ok", "loaded": True})

    monkeypatch.setattr(cli, "_runtime_proc_status", lambda ctx, env: {"chat_proc_running": True})
    monkeypatch.setattr(cli, "_docker_output", docker_output)
    live = cli._live_bundles_status(SimpleNamespace(docker_dir=tmp_path), Path(tmp_path / ".env"), bundle_ids=ids,
                                    sleep=gateway.sleep, clock=gateway.clock)
    return live, gateway, asked


def test_ten_apps_on_an_older_chat_proc_are_paced_and_all_checked(monkeypatch, tmp_path):
    """Review of 4bbf64b6f and the coordinator's policy: every app is checked; per-app calls are paced across
    burst windows instead of capped, and no request is ever refused."""
    ids = [f"a{i}@1" for i in range(10)]
    live, gateway, asked = _wire_paced(monkeypatch, tmp_path, ids)
    assert asked == ids and all(live[i]["loaded"] is True for i in ids)
    assert all(live[i]["probe"] == "per_app" and live[i]["probe_windows"] == 2 for i in ids)
    assert len(gateway.slept) == 1 and gateway.slept[0] <= cli.BURST_WINDOW_SECONDS
    assert gateway.refused == 0  # pacing, not the refusal path, kept it inside the burst limit


def test_the_pacing_stops_at_its_wait_bound_and_names_the_rest_not_probed(monkeypatch, tmp_path):
    ids = [f"a{i}@1" for i in range(30)]
    live, gateway, asked = _wire_paced(monkeypatch, tmp_path, ids)
    assert sum(gateway.slept) <= cli.PER_APP_MAX_EXTRA_WAIT_SECONDS
    assert asked == ids[:len(asked)] and 20 <= len(asked) < 30  # about 23 apps fit in three windows
    unprobed = [i for i in ids if live[i].get("not_probed")]
    assert unprobed == ids[len(asked):] and all("bound" in live[i]["reason"] for i in unprobed)
