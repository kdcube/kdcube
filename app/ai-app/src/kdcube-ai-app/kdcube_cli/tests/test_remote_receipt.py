"""``kdcube info --remote``: the instance receipt of a deployment read from ECS and its chat-proc log, read-only."""
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from kdcube_cli import instances as inst
from kdcube_cli import remote_receipt as rr
from kdcube_cli.instances_lifecycle import RECEIPT_SCHEMA, CommandResult

REF = "2026.12.04.0234"
NOW = datetime(2026, 12, 4, 9, 0, tzinfo=timezone.utc)
STARTED = "2026-12-04T08:30:00+00:00"
SECRET = "s3cr3t-value-never-printed"


def _descriptors(tmp_path: Path, *, platform_ref=REF, apps=None) -> Path:
    folder = tmp_path / "descriptors"
    folder.mkdir(parents=True)
    (folder / "assembly.yaml").write_text(yaml.safe_dump({"platform": {"ref": platform_ref}, "ports": {}}))
    items = apps if apps is not None else [
        {"id": "board@1-0", "repo": "https://example.invalid/apps.git", "ref": "2026.12.04.0302", "subdir": "a/b"},
        {"id": "hub@1-0", "repo": "https://example.invalid/eco.git", "ref": "2026.12.03.1136"},
        {"id": "builtin@1-0", "path": "/bundles/builtin"},
    ]
    (folder / "bundles.yaml").write_text(yaml.safe_dump({"bundles": {"items": items}}))
    (folder / "secrets.yaml").write_text(yaml.safe_dump({"platform": {"key": SECRET}}))
    return folder


def _container(name, image, digest="sha256:" + "a" * 64):
    return {"name": name, "image": f"123456789012.dkr.ecr.eu-west-1.amazonaws.com/{image}", "imageDigest": digest,
            "lastStatus": "RUNNING"}


class FakeAws:
    """Answers the aws CLI calls the receipt makes; records every command."""

    def __init__(self, *, proc_tag=REF, ingress_tag=REF, deployments=1, running=1, events=None, fail=None,
                 started=STARTED, proc_tasks=1):
        self.calls = []
        self.proc_tag, self.ingress_tag = proc_tag, ingress_tag
        self.deployments, self.running = deployments, running
        self.events = events if events is not None else [
            _event("board@1-0", "2026.12.04.0302", "b88847b028da0e69a742f9009a7879bf96d9de0f", 1),
            _event("hub@1-0", "2026.12.03.1136", "f391252c592052929bbe15e8451df89b4661ac52", 2),
        ]
        self.fail = fail
        self.started = started
        self.proc_tasks = proc_tasks

    def __call__(self, command):
        self.calls.append(list(command))
        verb = " ".join(command[1:3])
        if self.fail and self.fail == verb:
            return CommandResult(255, "", "An error occurred (AccessDeniedException) when calling the operation\nmore")
        if verb == "ecs list-services":
            return _ok({"serviceArns": ["arn:aws:ecs:eu-west-1:1:service/c/chat-proc",
                                        "arn:aws:ecs:eu-west-1:1:service/c/chat-ingress"]})
        if verb == "ecs describe-services":
            return _ok({"services": [
                {"serviceName": name, "desiredCount": 1, "runningCount": self.running,
                 "deployments": [{"status": "PRIMARY"}] * self.deployments}
                for name in ("chat-proc", "chat-ingress")]})
        if verb == "ecs list-tasks":
            name = command[command.index("--service-name") + 1]
            count = self.proc_tasks if name == "chat-proc" else 1
            return _ok({"taskArns": [f"arn:aws:ecs:eu-west-1:1:task/c/{name}-task{i}" for i in range(1, count + 1)]})
        if verb == "ecs describe-tasks":
            tasks = command[command.index("--tasks") + 1:command.index("--region")]
            if "chat-proc" in tasks[0]:
                return _ok({"tasks": [{"taskArn": task, "startedAt": self.started, "taskDefinitionArn": "td/chat-proc:8",
                                       "containers": [_container("chat-proc", f"kdcube-chat-proc:{self.proc_tag}"),
                                                      _container("sidecar", "datadog/agent:7")]} for task in tasks]})
            task = tasks[0]
            return _ok({"tasks": [{"taskArn": task, "startedAt": STARTED, "taskDefinitionArn": "td/chat-ingress:8",
                                   "containers": [_container("chat-ingress",
                                                             f"kdcube-chat-ingress:{self.ingress_tag}")]}]})
        if verb == "ecs describe-task-definition":
            return _ok({"taskDefinition": {"containerDefinitions": [
                {"name": "chat-proc", "logConfiguration": {"options": {
                    "awslogs-group": "/kdcube/apps/env/chat-proc", "awslogs-stream-prefix": "ecs",
                    "awslogs-region": "eu-west-1"}},
                 "environment": [{"name": "TOKEN", "value": SECRET}]}]}})
        if verb == "logs filter-log-events":
            # As CloudWatch does: oldest first from --start-time, --max-items keeps the first N and adds NextToken.
            start = int(command[command.index("--start-time") + 1])
            limit = int(command[command.index("--max-items") + 1])
            events = sorted((e for e in self.events if int(e["timestamp"]) >= start), key=lambda e: e["timestamp"])
            answer = {"events": events[:limit]}
            if len(events) > limit:
                answer["NextToken"] = "eyJuZXh0IjoidG9rZW4ifQ=="
            return _ok(answer)
        raise AssertionError(f"unexpected aws call {command}")

    def verbs(self):
        return [" ".join(c[1:3]) for c in self.calls]


def _ok(data):
    return CommandResult(0, json.dumps(data), "")


T0 = int(datetime(2026, 12, 4, 8, 46, tzinfo=timezone.utc).timestamp() * 1000)


def _event(bundle, ref, commit, second, task="chat-proc-task1", extra=""):
    return {"logStreamName": f"ecs/chat-proc/{task}", "timestamp": T0 + second * 1000,
            "message": f"2026-12-04 08:46:0{second} INFO [git.bundle] cache marker written bundle={bundle} ref={ref} "
                       f"subdir=x commit={commit} repo=/data/bundles/{bundle}{extra}"}


def _target(folder, **kwargs):
    return rr.RemoteTarget(name="demo", region="eu-west-1", cluster="c", descriptors=folder,
                           endpoints=("https://demo.example.invalid/health",), **kwargs)


def _receipt(folder, runner, fetch=lambda url: 200, **kwargs):
    return rr.remote_receipt(_target(folder, **kwargs), runner=runner, fetch=fetch, now=lambda: NOW)


def test_a_matching_deployment_gives_the_v1_receipt_with_kind_remote_and_exit_0(tmp_path):
    folder = _descriptors(tmp_path)
    receipt, code = _receipt(folder, FakeAws())
    assert code == 0
    assert receipt["schema"] == RECEIPT_SCHEMA and receipt["kind"] == "remote" and "local" not in receipt
    running = receipt["running"]
    assert running["attestation"] == "MATCH" and running["platform_source"] == f"release:{REF}"
    assert {(c["service"], c["image"], c["attestation"]) for c in running["components"]} == {
        ("chat-proc", f"kdcube-chat-proc:{REF}", "MATCH"), ("chat-ingress", f"kdcube-chat-ingress:{REF}", "MATCH")}
    assert all(c["image_digest"].startswith("sha256:") for c in running["components"])
    assert {a["id"]: a["attestation"] for a in running["apps"]} == {"board@1-0": "MATCH", "hub@1-0": "MATCH"}
    board = next(a for a in running["apps"] if a["id"] == "board@1-0")
    assert board["running"] == [{"task": "chat-proc-task1", "ref": "2026.12.04.0302",
                                 "commit": "b88847b028da0e69a742f9009a7879bf96d9de0f", "via": "written"}]
    assert receipt["requested"] == {"platform_ref": REF, "refs": {"board@1-0": "2026.12.04.0302",
                                                                  "hub@1-0": "2026.12.03.1136"}}
    assert receipt["config_digest"] == inst.config_digest(folder)
    assert receipt["ownership"] == {"environment": "demo", "descriptor_digest": receipt["config_digest"]}
    assert receipt["teardown"] == "none" and receipt["observed_at"] == "2026-12-04T09:00:00Z"
    assert receipt["logs"] == {"chat_proc_log_group": "/kdcube/apps/env/chat-proc",
                               "scan": {"from": "2026-12-04T08:30:00Z", "task_started": "2026-12-04T08:30:00Z",
                                        "events_read": 2, "max_events": 1000, "truncated": False}}
    assert receipt["policy"] == {"allow_unattested_apps": False}
    assert receipt["health"]["ready"] is True


def test_a_running_image_on_another_tag_is_a_mismatch_with_both_values(tmp_path):
    receipt, code = _receipt(_descriptors(tmp_path), FakeAws(proc_tag="2026.12.03.1314"))
    assert code == 1
    proc = next(c for c in receipt["running"]["components"] if c["service"] == "chat-proc")
    assert proc["attestation"] == "MISMATCH" and proc["source_version"] == "2026.12.03.1314"
    assert receipt["requested"]["platform_ref"] == REF and receipt["running"]["attestation"] == "MISMATCH"


def test_an_app_running_another_ref_is_a_mismatch(tmp_path):
    events = [_event("board@1-0", "2026.12.03.2312", "566ef7da82cd0000000000000000000000000000", 1),
              _event("hub@1-0", "2026.12.03.1136", "f391252c592052929bbe15e8451df89b4661ac52", 2)]
    receipt, code = _receipt(_descriptors(tmp_path), FakeAws(events=events))
    assert code == 1
    assert {a["id"]: a["attestation"] for a in receipt["running"]["apps"]}["board@1-0"] == "MISMATCH"


def test_the_newest_marker_wins_for_an_app(tmp_path):
    events = [_event("board@1-0", "2026.12.03.2312", "566ef7da82cd0000000000000000000000000000", 1),
              _event("board@1-0", "2026.12.04.0302", "b88847b028da0e69a742f9009a7879bf96d9de0f", 3),
              _event("hub@1-0", "2026.12.03.1136", "f391252c592052929bbe15e8451df89b4661ac52", 2)]
    receipt, code = _receipt(_descriptors(tmp_path), FakeAws(events=events))
    assert code == 0


def test_an_app_without_a_marker_since_the_task_start_is_unknown_and_fails(tmp_path):
    # R3: a cache hit (shared app cache) writes no marker, so "not loaded" would be a false claim.
    events = [_event("board@1-0", "2026.12.04.0302", "b88847b028da0e69a742f9009a7879bf96d9de0f", 1)]
    receipt, code = _receipt(_descriptors(tmp_path), FakeAws(events=events))
    hub = next(a for a in receipt["running"]["apps"] if a["id"] == "hub@1-0")
    assert hub["attestation"] == "UNKNOWN" and hub["reason"].startswith("no_marker_since_task_start")
    assert "shared app cache" in hub["reason"] and "chat-proc-task1 (started 2026-12-04T08:30:00Z)" in hub["reason"]
    assert code == 1


def test_allow_unattested_apps_lets_unknown_apps_pass_but_never_a_mismatch(tmp_path):
    events = [_event("board@1-0", "2026.12.04.0302", "b88847b028da0e69a742f9009a7879bf96d9de0f", 1)]
    receipt, code = _receipt(_descriptors(tmp_path), FakeAws(events=events), allow_unattested_apps=True)
    assert code == 0 and receipt["policy"] == {"allow_unattested_apps": True}
    wrong = [_event("board@1-0", "2026.01.01.0000", "b88847b028da0e69a742f9009a7879bf96d9de0f", 1)]
    _, code = _receipt(_descriptors(tmp_path / "w"), FakeAws(events=wrong), allow_unattested_apps=True)
    assert code == 1


def test_a_task_older_than_the_window_gives_unknown_with_the_window_reason(tmp_path):
    # R2: the board loaded at startup, ten hours ago, on a wrong ref, before the scanned window.
    old_start = "2026-12-03T23:00:00+00:00"
    events = [{"logStreamName": "ecs/chat-proc/chat-proc-task1",
               "timestamp": int(datetime.fromisoformat(old_start).timestamp() * 1000) + 60_000,
               "message": "[git.bundle] cache marker written bundle=board@1-0 ref=2026.01.01.0000 subdir= "
                          "commit=b88847b028da0e69a742f9009a7879bf96d9de0f repo=/x"}]
    receipt, code = _receipt(_descriptors(tmp_path), FakeAws(events=events, started=old_start))
    board = next(a for a in receipt["running"]["apps"] if a["id"] == "board@1-0")
    assert board["attestation"] == "UNKNOWN" and board["reason"].startswith("no_marker_in_scanned_window")
    assert "2026-12-03T23:00:00Z" in board["reason"]
    assert code == 1


def test_a_truncated_scan_attests_no_app(tmp_path):
    # R1: the newest board marker sits behind more lines than the cap; the cut scan must not yield MATCH.
    filler = [_event("other@1-0", "2026.12.04.0302", "b88847b028da0e69a742f9009a7879bf96d9de0f", i % 50)
              for i in range(60)]
    events = [_event("board@1-0", "2026.12.04.0302", "b88847b028da0e69a742f9009a7879bf96d9de0f", 0),
              *filler, _event("board@1-0", "2026.12.05.0000", "c" * 40, 55)]
    receipt, code = _receipt(_descriptors(tmp_path), FakeAws(events=events), log_max_events=50)
    assert code == 1
    assert {a["attestation"] for a in receipt["running"]["apps"]} == {"UNKNOWN"}
    assert all(a["reason"].startswith("log_scan_truncated") for a in receipt["running"]["apps"])
    assert receipt["logs"]["scan"]["truncated"] is True and receipt["logs"]["scan"]["events_read"] == 50


def test_a_marker_with_an_unknown_commit_keeps_the_ref(tmp_path):
    # N1: the platform logs commit=unknown when it cannot read the commit.
    events = [_event("board@1-0", "2026.12.04.0302", "unknown", 1),
              _event("hub@1-0", "2026.12.03.1136", "f391252c592052929bbe15e8451df89b4661ac52", 2)]
    receipt, code = _receipt(_descriptors(tmp_path), FakeAws(events=events))
    board = next(a for a in receipt["running"]["apps"] if a["id"] == "board@1-0")
    assert board["attestation"] == "MATCH" and board["running"][0]["commit"] is None
    assert code == 0


def test_two_deployments_or_a_missing_task_fail_the_platform_and_readiness(tmp_path):
    receipt, code = _receipt(_descriptors(tmp_path), FakeAws(deployments=2))
    assert code == 1 and receipt["running"]["attestation"] == "MISMATCH"
    assert receipt["running"]["unsettled_services"] == ["chat-proc", "chat-ingress"]
    receipt, code = _receipt(_descriptors(tmp_path / "x"), FakeAws(running=0))
    assert code == 1 and receipt["health"]["ready"] is False


def test_an_unhealthy_endpoint_fails_readiness(tmp_path):
    receipt, code = _receipt(_descriptors(tmp_path), FakeAws(), fetch=lambda url: 503)
    assert code == 1 and receipt["health"]["checks"]["endpoint:https://demo.example.invalid/health"] == 503


def test_only_the_allow_listed_marker_fields_and_no_secret_reach_the_receipt(tmp_path):
    hostile = [_event("board@1-0", "2026.12.04.0302", "b88847b028da0e69a742f9009a7879bf96d9de0f", 1,
                      extra=f" token={SECRET} user=jane@example.invalid"),
               {"logStreamName": "ecs/chat-proc/chat-proc-task1", "timestamp": 1796374809000,
                # Well formed, so only the allow-list can reject its values.
                "message": "[git.bundle] cache marker written bundle=hub@1-0 ref=x;$(id) subdir= commit=notahex "
                           "repo=/data/bundles/hub"}]
    receipt, _ = _receipt(_descriptors(tmp_path), FakeAws(events=hostile))
    text = json.dumps(receipt)
    assert SECRET not in text and "jane@" not in text and "$(id)" not in text and "notahex" not in text
    assert "/data/bundles" not in text
    hub = next(a for a in receipt["running"]["apps"] if a["id"] == "hub@1-0")
    assert hub["attestation"] == "UNKNOWN"  # the line with unsafe values is dropped, not trusted


def test_the_log_scan_is_bounded_by_time_and_count(tmp_path):
    runner = FakeAws()
    _receipt(_descriptors(tmp_path), runner, log_window_minutes=10, log_max_events=50)
    scan = next(c for c in runner.calls if c[1:3] == ["logs", "filter-log-events"])
    start = int(scan[scan.index("--start-time") + 1])
    assert start == int(NOW.timestamp() * 1000) - 10 * 60_000  # the window, later than the task's start
    assert scan[scan.index("--max-items") + 1] == "50"
    assert scan[scan.index("--filter-pattern") + 1] == '?"cache marker" ?"skip current"'
    assert scan[scan.index("--log-stream-names") + 1] == "ecs/chat-proc/chat-proc-task1"


def test_the_scan_starts_at_the_task_start_when_that_is_later_than_the_window(tmp_path):
    runner = FakeAws()
    _receipt(_descriptors(tmp_path), runner, log_window_minutes=600)
    scan = next(c for c in runner.calls if c[1:3] == ["logs", "filter-log-events"])
    assert int(scan[scan.index("--start-time") + 1]) == int(datetime.fromisoformat(STARTED).timestamp() * 1000)


def test_only_read_only_aws_calls_are_made(tmp_path):
    runner = FakeAws()
    _receipt(_descriptors(tmp_path), runner, profile="readonly")
    allowed = {"ecs list-services", "ecs describe-services", "ecs list-tasks", "ecs describe-tasks",
               "ecs describe-task-definition", "logs filter-log-events"}
    assert set(runner.verbs()) <= allowed
    assert all(c[-2:] == ["--profile", "readonly"] for c in runner.calls)


def test_a_refused_aws_read_is_a_coded_error_without_the_response_body(tmp_path):
    with pytest.raises(rr.RemoteReadError) as exc:
        _receipt(_descriptors(tmp_path), FakeAws(fail="ecs describe-tasks"))
    assert exc.value.code == "aws_read_failed" and "AccessDeniedException" in exc.value.message
    assert "more" not in exc.value.message


def test_missing_descriptors_are_refused(tmp_path):
    with pytest.raises(rr.RemoteReadError) as exc:
        _receipt(tmp_path / "absent", FakeAws())
    assert exc.value.code == "descriptors_not_found"


def _two(task, bundle="board@1-0", ref="2026.12.04.0302", second=1):
    return _event(bundle, ref, "b88847b028da0e69a742f9009a7879bf96d9de0f", second, task=task)


def test_an_app_proven_on_one_task_but_not_the_other_is_unknown_partial_evidence(tmp_path):
    # R4: task2 has markers on the right refs, task1 (restarted with the cache reused) has none.
    events = [_two("chat-proc-task2"), _two("chat-proc-task2", "hub@1-0", "2026.12.03.1136", 2)]
    receipt, code = _receipt(_descriptors(tmp_path), FakeAws(events=events, proc_tasks=2))
    rows = {a["id"]: a for a in receipt["running"]["apps"]}
    assert {a["attestation"] for a in rows.values()} == {"UNKNOWN"}
    assert rows["board@1-0"]["reason"] == ("partial_evidence: no marker on tasks chat-proc-task1 "
                                           "(started 2026-12-04T08:30:00Z)")
    assert [r["task"] for r in rows["board@1-0"]["running"]] == ["chat-proc-task2"]
    assert code == 1


def test_an_app_proven_on_every_task_is_match(tmp_path):
    events = [_two("chat-proc-task1"), _two("chat-proc-task2"),
              _two("chat-proc-task1", "hub@1-0", "2026.12.03.1136", 2),
              _two("chat-proc-task2", "hub@1-0", "2026.12.03.1136", 3)]
    _, code = _receipt(_descriptors(tmp_path), FakeAws(events=events, proc_tasks=2))
    assert code == 0


def test_a_mismatch_on_one_task_stays_a_mismatch_even_with_another_task_unproven(tmp_path):
    events = [_two("chat-proc-task2", ref="2026.01.01.0000")]
    receipt, code = _receipt(_descriptors(tmp_path), FakeAws(events=events, proc_tasks=2),
                             allow_unattested_apps=True)
    board = next(a for a in receipt["running"]["apps"] if a["id"] == "board@1-0")
    assert board["attestation"] == "MISMATCH" and code == 1


def test_the_reuse_line_of_newer_platforms_attests_like_a_written_marker(tmp_path):
    reused = {"logStreamName": "ecs/chat-proc/chat-proc-task1", "timestamp": T0 + 5000,
              "message": "[git.bundle] cache marker reused bundle=board@1-0 ref=2026.12.04.0302 subdir=a/b "
                         "commit=b88847b028da0e69a742f9009a7879bf96d9de0f cache=reused"}
    events = [reused, _event("hub@1-0", "2026.12.03.1136", "f391252c592052929bbe15e8451df89b4661ac52", 2)]
    receipt, code = _receipt(_descriptors(tmp_path), FakeAws(events=events))
    assert code == 0
    assert next(a for a in receipt["running"]["apps"] if a["id"] == "board@1-0")["attestation"] == "MATCH"


def test_an_invalidated_marker_line_is_not_evidence(tmp_path):
    invalidated = {"logStreamName": "ecs/chat-proc/chat-proc-task1", "timestamp": T0 + 5000,
                   "message": "[git.bundle] cache marker invalidated for board@1-0 ref=2026.12.04.0302"}
    receipt, _ = _receipt(_descriptors(tmp_path), FakeAws(events=[invalidated]))
    assert {a["attestation"] for a in receipt["running"]["apps"]} == {"UNKNOWN"}


def _line(message, second, task="chat-proc-task1"):
    return {"logStreamName": f"ecs/chat-proc/{task}", "timestamp": T0 + second * 1000, "message": message}


def test_the_skip_current_lines_attest_a_reused_cache_with_id_and_ref_only(tmp_path):
    # The platform since 2026.08.19.120 logs these when a restarted task serves a current cache.
    events = [
        _line("INFO kdcube_ai_app.infra.plugin.bundle_registry Git bundle skip current: id=board@1-0 "
              "ref=2026.12.04.0302 subdir=a/b path=/data/bundles/host/board source=descriptor", 1),
        _line("INFO kdcube_ai_app.apps.chat.processor [Bundles] Git prefetch skip current: id=hub@1-0 "
              "ref=2026.12.03.1136 subdir= path=/data/bundles/host/hub", 2),
    ]
    receipt, code = _receipt(_descriptors(tmp_path), FakeAws(events=events))
    rows = {a["id"]: a for a in receipt["running"]["apps"]}
    assert code == 0 and {a["attestation"] for a in rows.values()} == {"MATCH"}
    assert rows["board@1-0"]["running"] == [{"task": "chat-proc-task1", "ref": "2026.12.04.0302", "commit": None,
                                             "via": "skip_current"}]
    assert "/data/bundles" not in json.dumps(receipt) and "descriptor" not in json.dumps(rows)


def test_a_skip_current_line_on_another_ref_is_a_mismatch(tmp_path):
    events = [_line("Git bundle skip current: id=board@1-0 ref=2026.01.01.0000 subdir= path=/x source=y", 1),
              _line("Git bundle skip current: id=hub@1-0 ref=2026.12.03.1136 subdir= path=/x source=y", 2)]
    receipt, code = _receipt(_descriptors(tmp_path), FakeAws(events=events))
    assert {a["id"]: a["attestation"] for a in receipt["running"]["apps"]}["board@1-0"] == "MISMATCH" and code == 1


def test_a_skip_current_line_with_unsafe_values_is_not_evidence(tmp_path):
    events = [_line("Git bundle skip current: id=board@1-0 ref=x;$(id) subdir= path=/x source=y", 1)]
    receipt, _ = _receipt(_descriptors(tmp_path), FakeAws(events=events))
    board = next(a for a in receipt["running"]["apps"] if a["id"] == "board@1-0")
    assert board["attestation"] == "UNKNOWN" and "$(id)" not in json.dumps(receipt)


def test_a_cache_not_current_line_is_not_evidence(tmp_path):
    events = [_line("WARNING Git bundle cache not current: id=board@1-0 reason=commit_mismatch ref=2026.12.04.0302 "
                    "subdir= path=/x source=y", 1)]
    receipt, _ = _receipt(_descriptors(tmp_path), FakeAws(events=events))
    assert next(a for a in receipt["running"]["apps"] if a["id"] == "board@1-0")["attestation"] == "UNKNOWN"


def test_a_safe_ref_with_an_unsafe_commit_is_not_evidence(tmp_path):
    # Pins SAFE_COMMIT on its own: the ref is valid, only the commit is not a hex sha (or "unknown").
    events = [_line("[git.bundle] cache marker written bundle=board@1-0 ref=2026.12.04.0302 subdir= "
                    "commit=deadbeef;$(id) repo=/x", 1)]
    receipt, _ = _receipt(_descriptors(tmp_path), FakeAws(events=events))
    board = next(a for a in receipt["running"]["apps"] if a["id"] == "board@1-0")
    assert board["attestation"] == "UNKNOWN" and "$(id)" not in json.dumps(receipt)
