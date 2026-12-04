# SPDX-License-Identifier: MIT
"""``kdcube info --remote <name>``: the instance receipt of a deployment that is already running elsewhere.

A local instance's receipt (``instances_lifecycle.build_receipt``) comes from what its running containers report.
A deployed system on AWS ECS is read the same way, read-only, without changing it and without a shell in it:

- **components:** ECS ``DescribeTasks`` for each service's running tasks gives the image each container actually
  runs (tag and digest). A component is ``MATCH`` when its image tag equals the descriptor's platform ref, and the
  platform is ``MATCH`` when every component matches and every service runs one deployment at its desired count;
- **apps:** each git app writes ``[git.bundle] cache marker written bundle=<id> ref=<ref> ... commit=<sha>`` to the
  chat-proc log when it materializes. Only ``bundle``, ``ref`` and ``commit`` are taken from that line. An app is
  ``MATCH`` when every running chat-proc task's newest marker names the descriptor's ref and ``MISMATCH`` when one
  names another ref. Without a marker there is no evidence, and that is ``UNKNOWN`` with the reason, never
  "not loaded": the task may be older than the scanned window, or the app was reused from the shared cache, which
  writes no marker. A scan cut by the event cap attests nothing (``log_scan_truncated``): the newest marker may be
  the one left out. ``UNKNOWN`` apps fail the receipt unless the caller passes ``--allow-unattested-apps``;
- **configuration:** ``config_digest`` is the same host-independent digest as a local receipt
  (``instances.config_digest``), over the deployment's descriptor folder.

The log scan is bounded: from the chat-proc task's start, at most ``log_window_minutes`` back, at most
``log_max_events`` events, filtered to the marker lines server-side. Every AWS read goes through a ``Runner``
(the ``aws`` CLI with the caller's own profile), so the logic is tested without AWS. Nothing secret is read:
descriptor secrets count by key name only, and log lines are reduced to the allow-listed fields.

AWS permissions it needs, nothing more: ``ecs:ListServices``, ``ecs:DescribeServices``, ``ecs:ListTasks``,
``ecs:DescribeTasks``, ``ecs:DescribeTaskDefinition``, and ``logs:FilterLogEvents`` on the chat-proc log group.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Mapping, Optional, Sequence

from kdcube_cli import instances as inst
from kdcube_cli.instances_lifecycle import (
    RECEIPT_SCHEMA,
    CommandResult,
    Fetch,
    Runner,
    http_status,
    subprocess_runner,
)

PLATFORM_IMAGES = ("kdcube-", "py-code-exec", "proxylogin")
CHAT_PROC_IMAGE = "kdcube-chat-proc"
# CloudWatch OR filter: the marker lines ("written" on materialization, "reused" on a current cache, newer
# platforms) and the "skip current" lines every platform since 2026.08.19.120 logs when it serves a current cache.
MARKER_FILTER = '?"cache marker" ?"skip current"'
MARKER = re.compile(r"\[git\.bundle\] cache marker (?P<via>written|reused) bundle=(?P<bundle>\S+) ref=(?P<ref>\S+) "
                    r"subdir=\S* commit=(?P<commit>\S+)")
# The registry's and the prefetch's "skip current" lines: only id and ref are taken (no commit; the path is a host
# path and stays out).
SKIP_CURRENT = re.compile(r"(?:Git bundle|\[Bundles\] Git prefetch) skip current: id=(?P<bundle>\S+) "
                          r"ref=(?P<ref>\S+) ")
# The only values a marker line may contribute, each checked against its own shape.
SAFE_ID = re.compile(r"^[A-Za-z0-9@._\-]{1,120}$")
SAFE_REF = re.compile(r"^[A-Za-z0-9._/\-]{1,120}$")
SAFE_COMMIT = re.compile(r"^[0-9a-f]{7,40}$")
UNKNOWN_COMMIT = "unknown"  # what the platform logs when it could not read the commit
DEFAULT_LOG_WINDOW_MINUTES = 180
DEFAULT_LOG_MAX_EVENTS = 1000


class RemoteReadError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


@dataclass(frozen=True)
class RemoteTarget:
    name: str
    region: str
    cluster: str
    descriptors: Path
    endpoints: tuple[str, ...] = ()
    profile: str = ""
    log_window_minutes: int = DEFAULT_LOG_WINDOW_MINUTES
    log_max_events: int = DEFAULT_LOG_MAX_EVENTS
    allow_unattested_apps: bool = False


@dataclass
class Scan:
    """One bounded chat-proc log scan and what it found."""
    group: str = ""
    start_ms: int = 0
    task_start_ms: int = 0
    events_read: int = 0
    truncated: bool = False
    markers: dict = None  # {task_id: {app_id: {ref, commit}}}

    def __post_init__(self):
        self.markers = self.markers or {}


def _aws(runner: Runner, target: RemoteTarget, *args: str) -> dict:
    command = ["aws", *args, "--region", target.region, "--output", "json"]
    if target.profile:
        command += ["--profile", target.profile]
    result = runner(command)
    if result.returncode != 0:
        # Only the command name and the error's first line: no response body is echoed.
        first = (result.stderr or "").strip().splitlines()[:1]
        raise RemoteReadError("aws_read_failed", f"aws {' '.join(args[:2])} failed: {first[0][:200] if first else ''}")
    try:
        data = json.loads(result.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise RemoteReadError("aws_read_failed", f"aws {' '.join(args[:2])} returned no JSON") from exc
    return data if isinstance(data, dict) else {}


def _chunks(items: Sequence[str], size: int) -> list[list[str]]:
    return [list(items[i:i + size]) for i in range(0, len(items), size)]


def _repository(image: str) -> str:
    name = image.split("@", 1)[0].rsplit("/", 1)[-1]
    return name.split(":", 1)[0]


def _tag(image: str) -> str:
    name = image.split("@", 1)[0].rsplit("/", 1)[-1]
    return name.split(":", 1)[1] if ":" in name else ""


def read_services(runner: Runner, target: RemoteTarget) -> list[dict]:
    """Each service with its running tasks and their containers, from ECS."""
    arns = list(_aws(runner, target, "ecs", "list-services", "--cluster", target.cluster).get("serviceArns") or [])
    services: list[dict] = []
    for chunk in _chunks(arns, 10):
        described = _aws(runner, target, "ecs", "describe-services", "--cluster", target.cluster, "--services", *chunk)
        services += [s for s in described.get("services") or [] if isinstance(s, dict)]
    for service in services:
        task_arns = list(_aws(runner, target, "ecs", "list-tasks", "--cluster", target.cluster, "--service-name",
                              str(service.get("serviceName")), "--desired-status", "RUNNING").get("taskArns") or [])
        tasks: list[dict] = []
        for chunk in _chunks(task_arns, 100):
            tasks += list(_aws(runner, target, "ecs", "describe-tasks", "--cluster", target.cluster, "--tasks",
                               *chunk).get("tasks") or [])
        service["_tasks"] = tasks
    return services


def components(services: Sequence[Mapping], platform_ref: str) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for service in services:
        for task in service.get("_tasks") or []:
            for container in task.get("containers") or []:
                image = str(container.get("image") or "")
                if not _repository(image).startswith(PLATFORM_IMAGES):
                    continue
                tag = _tag(image)
                rows.append({"service": service.get("serviceName"), "container": container.get("name"),
                             "task": str(task.get("taskArn") or "").rsplit("/", 1)[-1],
                             "image": f"{_repository(image)}:{tag}", "image_digest": container.get("imageDigest"),
                             "source_version": tag,
                             "attestation": "MATCH" if platform_ref and tag == platform_ref else "MISMATCH"})
    return rows


def _settled(service: Mapping) -> bool:
    return (len(service.get("deployments") or []) == 1
            and int(service.get("runningCount") or 0) == int(service.get("desiredCount") or 0))


def _chat_proc_tasks(services: Sequence[Mapping]) -> list[tuple[Mapping, Mapping]]:
    pairs = []
    for service in services:
        for task in service.get("_tasks") or []:
            for container in task.get("containers") or []:
                if _repository(str(container.get("image") or "")) == CHAT_PROC_IMAGE:
                    pairs.append((task, container))
    return pairs


def _log_streams(runner: Runner, target: RemoteTarget, pairs: Sequence[tuple[Mapping, Mapping]]) -> tuple[str, list[str]]:
    """The chat-proc log group and the stream of each running chat-proc task (awslogs: prefix/container/task id)."""
    group, streams = "", []
    definitions: dict[str, dict] = {}
    for task, container in pairs:
        arn = str(task.get("taskDefinitionArn") or "")
        if arn not in definitions:
            definitions[arn] = _aws(runner, target, "ecs", "describe-task-definition", "--task-definition",
                                    arn).get("taskDefinition") or {}
        for definition in definitions[arn].get("containerDefinitions") or []:
            if definition.get("name") != container.get("name"):
                continue
            options = dict((definition.get("logConfiguration") or {}).get("options") or {})
            group = group or str(options.get("awslogs-group") or "")
            prefix = str(options.get("awslogs-stream-prefix") or "")
            task_id = str(task.get("taskArn") or "").rsplit("/", 1)[-1]
            if prefix and task_id:
                streams.append(f"{prefix}/{container.get('name')}/{task_id}")
    return group, streams


def _epoch_ms(value: object) -> int:
    if isinstance(value, (int, float)):
        return int(value * 1000) if value < 1e12 else int(value)
    if isinstance(value, str) and value:
        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000)
    return 0


def read_markers(runner: Runner, target: RemoteTarget, pairs: Sequence[tuple[Mapping, Mapping]], *,
                 now_ms: int) -> Scan:
    """The newest allow-listed marker per app and chat-proc task, from one bounded scan.

    CloudWatch returns events oldest first and ``--max-items`` keeps the first N, adding ``NextToken`` when it cuts;
    a cut scan is recorded as truncated so that no app is attested from it."""
    group, streams = _log_streams(runner, target, pairs)
    if not group or not streams:
        raise RemoteReadError("chat_proc_logs_unknown", "the chat-proc task definition names no awslogs group")
    started = min((_epoch_ms(task.get("startedAt")) for task, _ in pairs), default=0)
    start = max(started, now_ms - target.log_window_minutes * 60_000)
    answer = _aws(runner, target, "logs", "filter-log-events", "--log-group-name", group,
                  "--log-stream-names", *streams, "--start-time", str(start), "--filter-pattern", MARKER_FILTER,
                  "--max-items", str(target.log_max_events))
    events = list(answer.get("events") or [])
    scan = Scan(group=group, start_ms=start, task_start_ms=started, events_read=len(events),
                truncated=bool(answer.get("NextToken") or answer.get("nextToken")))
    markers = scan.markers
    for event in sorted(events, key=lambda e: int(e.get("timestamp") or 0)):
        message = str(event.get("message") or "")
        match = MARKER.search(message)
        if match:
            bundle, ref, commit, via = match["bundle"], match["ref"], match["commit"], match["via"]
        else:
            match = SKIP_CURRENT.search(message)
            if not match:
                continue
            bundle, ref, commit, via = match["bundle"], match["ref"], UNKNOWN_COMMIT, "skip_current"
        if not (SAFE_ID.match(bundle) and SAFE_REF.match(ref)
                and (SAFE_COMMIT.match(commit) or commit == UNKNOWN_COMMIT)):
            continue
        task_id = str(event.get("logStreamName") or "").rsplit("/", 1)[-1]
        markers.setdefault(task_id, {})[bundle] = {"ref": ref,
                                                   "commit": None if commit == UNKNOWN_COMMIT else commit,
                                                   "via": via}
    return scan


def git_apps(descriptors: Path) -> list[dict[str, str]]:
    items = ((inst._load_yaml(descriptors / "bundles.yaml").get("bundles") or {}).get("items")) or []
    return [{"id": str(item["id"]), "ref": str(item.get("ref") or "head")}
            for item in items if isinstance(item, dict) and item.get("id") and item.get("repo")]


def _iso(ms: int) -> Optional[str]:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if ms else None


def apps(requested: Sequence[Mapping[str, str]], scan: Scan, task_starts: Mapping[str, int],
         max_events: int = DEFAULT_LOG_MAX_EVENTS) -> list[dict[str, object]]:
    """Per git app: MATCH only when every running chat-proc task has a marker on the requested ref; MISMATCH when
    any task names another ref; otherwise UNKNOWN, with the reason and each unproven task's start."""
    rows = []
    for app in requested:
        seen = {task: dict(scan.markers.get(task, {}).get(app["id"]) or {}) for task in task_starts}
        loaded = {task: m for task, m in seen.items() if m}
        missing = sorted(task for task in task_starts if task not in loaded)
        entry: dict[str, object] = {"id": app["id"], "requested_ref": app["ref"],
                                    "running": [{"task": t, **m} for t, m in sorted(loaded.items())]}
        unproven = ", ".join(f"{task} (started {_iso(task_starts[task])})" for task in missing)
        if scan.truncated:
            entry["attestation"] = "UNKNOWN"
            entry["reason"] = (f"log_scan_truncated: more than {max_events} marker lines since {_iso(scan.start_ms)}; "
                               "the newest marker may be among those not read")
        elif any(m.get("ref") != app["ref"] for m in loaded.values()):
            entry["attestation"] = "MISMATCH"
        elif missing and loaded:
            entry["attestation"] = "UNKNOWN"
            entry["reason"] = f"partial_evidence: no marker on tasks {unproven}"
        elif missing and any(task_starts[task] < scan.start_ms for task in missing):
            entry["attestation"] = "UNKNOWN"
            entry["reason"] = (f"no_marker_in_scanned_window: the scan began at {_iso(scan.start_ms)}; "
                               f"no marker on tasks {unproven}")
        elif missing:
            entry["attestation"] = "UNKNOWN"
            entry["reason"] = (f"no_marker_since_task_start on tasks {unproven}: not loaded yet, or reused from the "
                               "shared app cache by a platform that logs no reuse")
        else:
            entry["attestation"] = "MATCH"
        rows.append(entry)
    return rows


def platform_ref(descriptors: Path) -> str:
    platform = inst._load_yaml(descriptors / "assembly.yaml").get("platform") or {}
    return str(platform.get("ref") or "") if isinstance(platform, dict) else ""


def build_remote_receipt(target: RemoteTarget, *, services: Sequence[Mapping], app_rows: Sequence[Mapping],
                         readiness: Mapping[str, object], config_digest: str, observed_at: str,
                         scan: Optional[Scan] = None) -> dict[str, object]:
    """The local receipt's v1 shape with ``kind: remote`` and no ``local`` section."""
    ref = platform_ref(target.descriptors)
    rows = components(services, ref)
    unsettled = [str(s.get("serviceName")) for s in services if not _settled(s)]
    attested = bool(rows) and all(row["attestation"] == "MATCH" for row in rows) and not unsettled
    receipt: dict[str, object] = {
        "schema": RECEIPT_SCHEMA,
        "kind": "remote",
        "name": target.name,
        "endpoints": {"health": list(target.endpoints)},
        "running": {"platform_source": f"release:{ref}" if ref else None,
                    "attestation": "MATCH" if attested else "MISMATCH",
                    "components": rows,
                    "apps": list(app_rows)},
        "requested": {"platform_ref": ref, "refs": {str(a["id"]): str(a["requested_ref"]) for a in app_rows}},
        "config_digest": config_digest,
        "health": dict(readiness),
        "logs": {"chat_proc_log_group": (scan.group if scan else None) or None,
                 "scan": ({"from": _iso(scan.start_ms), "task_started": _iso(scan.task_start_ms),
                           "events_read": scan.events_read, "max_events": target.log_max_events,
                           "truncated": scan.truncated} if scan else None)},
        "policy": {"allow_unattested_apps": target.allow_unattested_apps},
        "created_at": None,
        "observed_at": observed_at,
        "teardown": "none",
        "ownership": {"environment": target.name, "descriptor_digest": config_digest},
        "remote": {"platform": "aws-ecs", "region": target.region, "cluster": target.cluster},
    }
    if unsettled:
        receipt["running"]["unsettled_services"] = unsettled  # type: ignore[index]
    return receipt


def read_readiness(services: Sequence[Mapping], endpoints: Sequence[str], fetch: Fetch) -> dict[str, object]:
    checks = {f"service:{s.get('serviceName')}": f"{s.get('runningCount')}/{s.get('desiredCount')}" for s in services}
    statuses = {url: fetch(url) for url in endpoints}
    checks.update({f"endpoint:{url}": status for url, status in statuses.items()})
    ready = all(_settled(s) for s in services) and all(status == 200 for status in statuses.values())
    return {"ready": bool(services) and ready, "checks": checks}


def remote_exit_code(receipt: Mapping[str, object]) -> int:
    """0 when ready and every component and app is MATCH. An app without evidence (UNKNOWN) fails, unless the
    receipt's policy allows unattested apps; a MISMATCH always fails."""
    running = dict(receipt.get("running") or {})
    allow = bool(dict(receipt.get("policy") or {}).get("allow_unattested_apps"))
    statuses = [running.get("attestation")]
    statuses += [row.get("attestation") for row in running.get("components") or []]
    statuses += [row.get("attestation") for row in running.get("apps") or []
                 if not (allow and row.get("attestation") == "UNKNOWN")]
    return 0 if dict(receipt.get("health") or {}).get("ready") and all(s == "MATCH" for s in statuses) else 1


def remote_receipt(target: RemoteTarget, *, runner: Runner = subprocess_runner, fetch: Fetch = http_status,
                   now: Optional[Callable[[], datetime]] = None) -> tuple[dict[str, object], int]:
    if not (target.descriptors / "assembly.yaml").is_file():
        raise RemoteReadError("descriptors_not_found", f"No assembly.yaml in {target.descriptors}.")
    moment = (now or (lambda: datetime.now(timezone.utc)))()
    services = read_services(runner, target)
    pairs = _chat_proc_tasks(services)
    requested = git_apps(target.descriptors)
    scan = read_markers(runner, target, pairs, now_ms=int(moment.timestamp() * 1000)) if pairs and requested else Scan()
    task_starts = {str(task.get("taskArn") or "").rsplit("/", 1)[-1]: _epoch_ms(task.get("startedAt"))
                   for task, _ in pairs}
    receipt = build_remote_receipt(
        target, services=services, app_rows=apps(requested, scan, task_starts, target.log_max_events),
        readiness=read_readiness(services, target.endpoints, fetch),
        config_digest=inst.config_digest(target.descriptors),
        observed_at=moment.strftime("%Y-%m-%dT%H:%M:%SZ"), scan=scan if scan.group else None)
    return receipt, remote_exit_code(receipt)


def run_remote_receipt(args: object, console: object) -> int:
    target = RemoteTarget(
        name=str(getattr(args, "remote")), region=str(getattr(args, "region", "") or ""),
        cluster=str(getattr(args, "cluster", "") or ""),
        descriptors=Path(str(getattr(args, "descriptors", "") or "")).expanduser(),
        endpoints=tuple(getattr(args, "endpoint", None) or ()), profile=str(getattr(args, "aws_profile", "") or ""),
        log_window_minutes=int(getattr(args, "log_window_minutes", DEFAULT_LOG_WINDOW_MINUTES)),
        log_max_events=int(getattr(args, "log_max_events", DEFAULT_LOG_MAX_EVENTS)),
        allow_unattested_apps=bool(getattr(args, "allow_unattested_apps", False)))
    try:
        if not (target.region and target.cluster and str(target.descriptors) not in ("", ".")):
            raise RemoteReadError("arguments_missing", "--remote needs --region, --cluster and --descriptors.")
        receipt, code = remote_receipt(target)
    except RemoteReadError as exc:
        if getattr(args, "json_output", False):
            print(json.dumps({"ok": False, "error": exc.code, "message": exc.message}, indent=2))
        else:
            console.print(f"[red]{exc.message}[/red]")  # type: ignore[attr-defined]
        return 2
    if getattr(args, "json_output", False):
        print(json.dumps(receipt, indent=2))
    else:
        running = dict(receipt["running"])  # type: ignore[arg-type]
        console.print(f"[bold]Deployment {receipt['name']}[/bold] (remote)")  # type: ignore[attr-defined]
        console.print(f"  platform {running.get('platform_source')}: {running.get('attestation')}")  # type: ignore[attr-defined]
        for row in running.get("apps") or []:
            console.print(f"  app {row['id']}: {row['attestation']}")  # type: ignore[attr-defined]
        console.print(f"  ready: {dict(receipt['health']).get('ready')}")  # type: ignore[attr-defined,arg-type]
    return code


__all__ = ["RemoteTarget", "RemoteReadError", "build_remote_receipt", "remote_receipt", "remote_exit_code",
           "run_remote_receipt", "CommandResult"]
