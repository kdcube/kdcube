# SPDX-License-Identifier: MIT
"""``kdcube provision`` / ``deprovision`` / ``instances list`` / ``info --instance`` (K2a, capacity-1 first cut).

Provision reuses what exists rather than adding a second path:

1. ``kdcube config export --include-platform-descriptors`` of the seed (no user data), so only the descriptors,
   the platform secrets and the app secrets are copied (``runtime_secrets_export``);
2. the instance overrides in the staged export (``instances.apply_overrides``);
3. ``kdcube init --workdir-base <instance root> --descriptors-location <staged export>``, so the installer derives
   every local path from the instance's own workdir;
4. the exported ``secrets/`` placed into ``<workdir>/config/secrets/`` before the first start, as
   ``docs/service/cicd/config-export-README.md`` section 5 describes;
5. ``kdcube start --build``, then an optional readiness wait, then the record.

Every external command goes through a ``Runner`` and every HTTP read through a ``Fetch``, so the order and the
refusals are tested without Docker. The CLI is called as a subprocess of itself, so provision behaves exactly as a
person running the same commands would.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Mapping, Optional, Sequence

from kdcube_cli import instances as inst
from kdcube_cli.control.local_runtime import DEFAULT_RUNTIME_ROOT, discover_local_targets

IMAGE_RECEIPT = Path(".kdcube") / "deployment-images.v1.json"


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""


Runner = Callable[[Sequence[str]], CommandResult]
Fetch = Callable[[str], int]  # HTTP status of a GET, or 0 when unreachable


def subprocess_runner(command: Sequence[str]) -> CommandResult:
    completed = subprocess.run(list(command), capture_output=True, text=True, check=False)
    return CommandResult(completed.returncode, completed.stdout, completed.stderr)


def http_status(url: str, *, timeout: float = 5.0) -> int:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310 - local loopback URLs only
            return int(response.status)
    except urllib.error.HTTPError as exc:
        return int(exc.code)
    except (urllib.error.URLError, OSError):
        return 0


def kdcube_command(*args: str) -> list[str]:
    """This same CLI, as a subprocess: ``python -m kdcube_cli.cli <args>``."""
    return [sys.executable, "-m", "kdcube_cli.cli", *args]


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _run(runner: Runner, command: Sequence[str], *, code: str, what: str) -> CommandResult:
    result = runner(command)
    if result.returncode != 0:
        raise inst.InstanceError(code, f"{what} failed (exit {result.returncode}). Command: {' '.join(command[2:])}")
    return result


# --- readiness -------------------------------------------------------------------------------------------


def readiness_urls(ports: Mapping[str, int]) -> dict[str, str]:
    return {
        "chat-proc": f"http://127.0.0.1:{ports['proc']}/health",
        "chat-ingress": f"http://127.0.0.1:{ports['ingress']}/health",
    }


def read_readiness(ports: Mapping[str, int], fetch: Fetch = http_status) -> dict[str, object]:
    checks = {name: fetch(url) for name, url in readiness_urls(ports).items()}
    return {"ready": all(status == 200 for status in checks.values()), "checks": checks}


def wait_ready(ports: Mapping[str, int], *, timeout_seconds: float, fetch: Fetch = http_status,
               sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
               interval_seconds: float = 5.0) -> dict[str, object]:
    """Poll chat-proc ``/health`` (readiness, not liveness) and ingress ``/health`` until both answer 200."""
    deadline = clock() + max(0.0, float(timeout_seconds))
    while True:
        state = read_readiness(ports, fetch)
        if state["ready"]:
            return state
        if clock() >= deadline:
            failing = ", ".join(f"{name} {status or 'unreachable'}"
                                for name, status in dict(state["checks"]).items() if status != 200)
            raise inst.InstanceError("not_ready", f"The instance was not ready within {timeout_seconds:g} s: {failing}.")
        sleep(interval_seconds)


# --- provision -------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ProvisionRequest:
    name: str
    seed: Optional[Path] = None          # a secrets-file seed workdir, exported here
    from_export: Optional[Path] = None   # or a directory `kdcube config export --include-platform-descriptors` wrote
    refs: str = ""
    port_base: int = 0
    lease_until: str = ""
    platform_path: Optional[Path] = None  # a clean tree of kdcube at the ref; without it, `init --release <ref>`
    wait: bool = False
    timeout_seconds: float = 900.0
    base: Optional[Path] = None


def running_compose_projects(runner: Runner) -> list[str]:
    result = runner(["docker", "compose", "ls", "--format", "json"])
    if result.returncode != 0:
        raise inst.InstanceError("docker_unavailable", "docker compose ls failed; is Docker running?")
    try:
        rows = json.loads(result.stdout or "[]")
    except json.JSONDecodeError as exc:
        raise inst.InstanceError("docker_unavailable", "docker compose ls returned no JSON.") from exc
    return [str(row.get("Name") or "") for row in rows if str(row.get("Status") or "").startswith("running")]


def local_runtime_workdirs(base: Path) -> list[Path]:
    """Every initialized runtime on the host the CLI knows: the default runtime root and every instance."""
    workdirs = [target.workdir for target in discover_local_targets(DEFAULT_RUNTIME_ROOT) if target.workdir]
    workdirs.extend(Path(record.workdir) for record in inst.list_records(base))
    return workdirs


def _stage_export(request: ProvisionRequest, target: Path, runner: Runner) -> None:
    if target.exists():
        shutil.rmtree(target)
    if request.from_export is not None:
        source = Path(request.from_export).expanduser().resolve()
        if not (source / "assembly.yaml").exists():
            raise inst.InstanceError("export_invalid", f"{source} holds no assembly.yaml; is it a config export?")
        shutil.copytree(source, target, symlinks=False)
        return
    seed = Path(request.seed or "").expanduser().resolve()
    if not (seed / "config" / ".env").exists():
        raise inst.InstanceError("seed_invalid", f"{seed} is not an initialized runtime workdir (no config/.env).")
    inst.refuse_non_all_in_one(seed)
    _run(runner, kdcube_command("config", "export", "--workdir", str(seed), "--out-dir", str(target),
                                "--include-platform-descriptors", "--json"),
         code="seed_export_failed", what="Exporting the seed's configuration")


def _place_secrets(staging: Path, workdir: Path) -> int:
    """Copy the exported ``secrets/`` into the runtime secrets folder, 0700 folders and 0600 files."""
    source = staging / inst.SECRETS_FOLDER
    if not source.is_dir():
        return 0
    target = workdir / "config" / inst.SECRETS_FOLDER
    copied = 0
    for path in sorted(source.rglob("*")):
        relative = path.relative_to(source)
        destination = target / relative
        if path.is_symlink():
            raise inst.InstanceError("export_invalid", "The staged secrets folder holds a symbolic link; refused.")
        if path.is_dir():
            destination.mkdir(mode=0o700, parents=True, exist_ok=True)
            continue
        destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        shutil.copyfile(path, destination)
        os.chmod(destination, 0o600)
        copied += 1
    os.chmod(target, 0o700)
    return copied


def provision(request: ProvisionRequest, *, runner: Runner = subprocess_runner, fetch: Fetch = http_status,
              port_probe: inst.PortProbe = inst.port_is_free) -> dict[str, object]:
    if (request.seed is None) == (request.from_export is None):
        raise inst.InstanceError("seed_required", "Give exactly one of --from <seed workdir> or --from-export <dir>.")
    paths = inst.instance_paths(request.name, request.base)
    refs = inst.parse_refs(request.refs)
    ports = inst.derive_ports(request.port_base)
    existing = inst.load_record(paths)

    staging_new = paths.root.with_name(f".{paths.name}.staging")
    _stage_export(request, staging_new, runner)
    inst.apply_overrides(staging_new, ports=ports, refs=refs)
    tenant, project = inst.seed_context(staging_new)
    fingerprint = inst.inputs_fingerprint(staging_new)
    workdir = paths.workdir(tenant, project)

    if existing is not None:
        shutil.rmtree(staging_new, ignore_errors=True)
        changed = [name for name, same in (("inputs", existing.inputs_fingerprint == fingerprint),
                                           ("refs", existing.refs == refs),
                                           ("port_base", existing.port_base == int(request.port_base)))
                   if not same]
        if changed:
            raise inst.InstanceError(
                "instance_inputs_changed",
                f"Instance {paths.name} exists with different {', '.join(changed)}. Deprovision it first, "
                "or provision under another name.",
            )
        return _ensure_running(paths, existing, request, runner=runner, fetch=fetch, changed=False)

    try:
        if paths.root.exists():
            raise inst.InstanceError("instance_record_missing",
                                     f"{paths.root} exists but holds no instance record; remove it or use another name.")
        inst.refuse_other_runtimes(inst.other_runtimes(local_workdirs=local_runtime_workdirs(paths.base),
                                                       running_projects=running_compose_projects(runner),
                                                       own_workdir=workdir))
        inst.refuse_taken_ports(ports, port_probe)
    except inst.InstanceError:
        shutil.rmtree(staging_new, ignore_errors=True)
        raise

    paths.root.mkdir(mode=0o700, parents=True, exist_ok=False)
    shutil.move(str(staging_new), str(paths.staging))
    record = inst.InstanceRecord(
        name=paths.name, seed=str(request.seed or request.from_export), inputs_fingerprint=fingerprint,
        tenant=tenant, project=project, workdir=str(workdir), port_base=int(request.port_base), ports=ports,
        refs=refs, lease_until=request.lease_until, state="provisioning", created_at=_now(), updated_at=_now(),
    )
    inst.save_record(paths, record)

    init = ["init", "--workdir-base", str(paths.root), "--tenant", tenant, "--project", project,
            "--descriptors-location", str(paths.staging)]
    if request.platform_path is not None:
        init += ["--path", str(Path(request.platform_path).expanduser().resolve())]
    else:
        init += ["--release", refs["kdcube"]]
    _run(runner, kdcube_command(*init), code="init_failed", what="kdcube init")
    record.extra["secrets_placed"] = _place_secrets(paths.staging, workdir)
    return _ensure_running(paths, record, request, runner=runner, fetch=fetch, changed=True, build=True)


def _ensure_running(paths: inst.InstancePaths, record: inst.InstanceRecord, request: ProvisionRequest, *,
                    runner: Runner, fetch: Fetch, changed: bool, build: bool = False) -> dict[str, object]:
    readiness = read_readiness(record.ports, fetch)
    if not readiness["ready"]:
        command = ["start", "--workdir", record.workdir] + (["--build"] if build else [])
        _run(runner, kdcube_command(*command), code="start_failed", what="kdcube start")
        if request.wait:
            readiness = wait_ready(record.ports, timeout_seconds=request.timeout_seconds, fetch=fetch)
        else:
            readiness = read_readiness(record.ports, fetch)
    record.state = "running"
    record.updated_at = _now()
    inst.save_record(paths, record)
    receipt = instance_receipt(record, runner=runner, fetch=fetch)
    return {"ok": True, "changed": changed, "receipt": receipt, "exit_code": receipt_exit_code(receipt)}


# --- deprovision -----------------------------------------------------------------------------------------


def _own_image_ids(workdir: Path) -> list[str]:
    """The image IDs this instance's builds recorded in its own image receipt (``deployment_provenance``)."""
    try:
        receipt = json.loads((workdir / IMAGE_RECEIPT).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return []
    ids = set()
    for entry in dict(receipt.get("images") or {}).values():
        image_id = str((entry or {}).get("image_id") or "").strip()
        if image_id:
            ids.add(image_id)
    return sorted(ids)


def deprovision(name: str, *, yes: bool, base: Optional[Path] = None,
                runner: Runner = subprocess_runner) -> dict[str, object]:
    paths = inst.instance_paths(name, base)
    record = inst.load_record(paths)
    if record is None:
        if paths.root.exists():
            raise inst.InstanceError("instance_record_missing",
                                     f"{paths.root} exists but holds no instance record; nothing was removed.")
        return {"ok": True, "changed": False, "removed": [], "message": f"No instance {paths.name}; nothing to do."}
    workdir = Path(record.workdir)
    images = _own_image_ids(workdir)
    plan = [f"stop the instance's compose stack ({workdir})",
            *[f"remove its image {image_id}" for image_id in images],
            f"remove its folder {paths.root}"]
    if not yes:
        return {"ok": False, "changed": False, "plan": plan, "message": "Nothing removed: pass --yes to deprovision."}
    stopped = runner(kdcube_command("stop", "--workdir", str(workdir), "--remove-volumes"))
    if stopped.returncode != 0 and "Deployment is not running" not in (stopped.stdout + stopped.stderr):
        raise inst.InstanceError("stop_failed", f"kdcube stop failed (exit {stopped.returncode}); nothing removed.")
    removed = [f"compose stack of {workdir}"]
    for image_id in images:
        result = runner(["docker", "image", "rm", image_id])
        if result.returncode == 0:
            removed.append(f"image {image_id}")
    shutil.rmtree(paths.root)
    removed.append(f"folder {paths.root}")
    return {"ok": True, "changed": True, "removed": removed}


# --- list and info ---------------------------------------------------------------------------------------


def list_instances(base: Optional[Path] = None) -> list[dict[str, object]]:
    return [{"name": record.name, "state": record.state, "lease_until": record.lease_until,
             "port_base": record.port_base, "workdir": record.workdir, "refs": record.refs}
            for record in inst.list_records(base)]


RECEIPT_SCHEMA = "kdcube.instance-receipt.v1"


def _json_or_empty(result: CommandResult) -> dict:
    if result.returncode not in (0, 1) or not result.stdout.strip():
        return {}
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def _app_ids(workdir: Path) -> list[str]:
    bundles = inst._load_yaml(workdir / "config" / "bundles.yaml")
    items = ((bundles.get("bundles") or {}).get("items")) or []
    return [str(item.get("id")) for item in items if isinstance(item, dict) and item.get("id")]


def _app_attestation(runner: Runner, workdir: Path, app_id: str) -> dict[str, object]:
    status = _json_or_empty(runner(kdcube_command("bundle", "status", app_id, "--workdir", str(workdir), "--live",
                                                  "--json")))
    attestation = dict(status.get("attestation") or {})
    return {"id": app_id, "attestation": str(attestation.get("status") or "UNKNOWN"),
            "comparisons": attestation.get("comparisons") or []}


def build_receipt(record: inst.InstanceRecord, *, info: Mapping[str, object], apps: Sequence[Mapping[str, object]],
                  readiness: Mapping[str, object], config_digest: str, observed_at: str) -> dict[str, object]:
    """One receipt shape for a local instance and, later, a remote deployment (operator, 2026-12-01).

    Running facts come from attestation (what the running images and apps report); the requested refs are
    recorded apart. Everything only a local instance has is in ``local``, which a remote receipt leaves out.
    """
    deployment = dict(info.get("deployment") or {})
    selected = dict(deployment.get("selected_source") or {})
    components = [
        {"service": item.get("service"), "image_id": item.get("image_id"),
         "source_version": (item.get("source") or {}).get("version") if isinstance(item.get("source"), Mapping)
         else None,
         "attestation": item.get("status") or "UNKNOWN"}
        for item in (deployment.get("services") or []) if isinstance(item, Mapping)
    ]
    return {
        "schema": RECEIPT_SCHEMA,
        "kind": "local",
        "name": record.name,
        "endpoints": {"ui": f"http://127.0.0.1:{record.ports['ui']}",
                      "ingress": f"http://127.0.0.1:{record.ports['ingress']}"},
        "running": {"platform_source": selected.get("version"),
                    "attestation": str(deployment.get("status") or "UNKNOWN"),
                    "components": components,
                    "apps": list(apps)},
        "requested": {"refs": dict(record.refs)},
        "config_digest": config_digest,
        "health": dict(readiness),
        "logs": info.get("logs_dir"),
        "created_at": record.created_at,
        "observed_at": observed_at,
        "local": {"workdir": record.workdir, "port_base": record.port_base, "ports": dict(record.ports),
                  "compose_project": Path(str(info["docker_dir"])).name if info.get("docker_dir") else None,
                  "lease_until": record.lease_until, "state": record.state},
    }


def receipt_exit_code(receipt: Mapping[str, object]) -> int:
    """Nonzero on any MISMATCH or UNKNOWN attestation (platform or app) or when not ready (W45 decision D5)."""
    running = dict(receipt.get("running") or {})
    statuses = [running.get("attestation")] + [app.get("attestation") for app in running.get("apps") or []]
    healthy = bool(dict(receipt.get("health") or {}).get("ready"))
    return 0 if healthy and all(status == "MATCH" for status in statuses) else 1


def instance_receipt(record: inst.InstanceRecord, *, runner: Runner, fetch: Fetch) -> dict[str, object]:
    workdir = Path(record.workdir)
    info = _json_or_empty(runner(kdcube_command("info", "--workdir", record.workdir, "--json")))
    apps = [_app_attestation(runner, workdir, app_id) for app_id in _app_ids(workdir)]
    return build_receipt(record, info=info, apps=apps, readiness=read_readiness(record.ports, fetch),
                         config_digest=inst.config_digest(workdir / "config"), observed_at=_now())


def instance_info(name: str, *, base: Optional[Path] = None, runner: Runner = subprocess_runner,
                  fetch: Fetch = http_status) -> tuple[dict[str, object], int]:
    """The instance receipt and its exit code."""
    paths = inst.instance_paths(name, base)
    record = inst.load_record(paths)
    if record is None:
        raise inst.InstanceError("instance_not_found", f"No instance {paths.name}.")
    receipt = instance_receipt(record, runner=runner, fetch=fetch)
    return receipt, receipt_exit_code(receipt)


# --- the CLI entry -----------------------------------------------------------------------------------------


def _base(args: object) -> Optional[Path]:
    raw = str(getattr(args, "instances_base", "") or "").strip()
    return Path(raw).expanduser() if raw else None


def _optional_path(raw: object) -> Optional[Path]:
    text = str(raw or "").strip()
    return Path(text).expanduser() if text else None


def _print(console: object, args: object, payload: Mapping[str, object], summary: Iterable[str]) -> None:
    if getattr(args, "json_output", False):
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
        return
    for line in summary:
        console.print(line)  # type: ignore[attr-defined]


def _receipt_lines(receipt: Mapping[str, object]) -> list[str]:
    running = dict(receipt.get("running") or {})
    health = dict(receipt.get("health") or {})
    local = dict(receipt.get("local") or {})
    lines = [f"[bold]Instance {receipt.get('name')}[/bold] ({receipt.get('kind')})",
             f"  URL:            {dict(receipt.get('endpoints') or {}).get('ui')}",
             f"  Platform:       {running.get('platform_source')} (attestation {running.get('attestation')})",
             f"  Requested refs: {dict(receipt.get('requested') or {}).get('refs')}",
             f"  Config digest:  {receipt.get('config_digest')}",
             f"  Ready:          {health.get('ready')} {health.get('checks')}",
             f"  Logs:           {receipt.get('logs')}"]
    for app in running.get("apps") or []:
        lines.append(f"  App {app.get('id')}: {app.get('attestation')}")
    if local:
        lines.append(f"  Workdir:        {local.get('workdir')} (port base {local.get('port_base')}, "
                     f"lease {local.get('lease_until') or 'none'})")
    return lines


def run_instances_command(args: object, console: object) -> int:
    """``kdcube provision`` / ``deprovision`` / ``instances list`` / ``info --instance``; returns the exit code."""
    command = str(getattr(args, "command", ""))
    try:
        if command == "provision":
            report = provision(ProvisionRequest(
                name=str(getattr(args, "instance")), seed=_optional_path(getattr(args, "seed", "")),
                from_export=_optional_path(getattr(args, "from_export", "")), refs=str(getattr(args, "refs", "")),
                port_base=int(getattr(args, "port_base")), lease_until=str(getattr(args, "lease_until", "") or ""),
                platform_path=_optional_path(getattr(args, "platform_path", "")),
                wait=bool(getattr(args, "wait", False)), timeout_seconds=float(getattr(args, "timeout", 900.0)),
                base=_base(args)))
            receipt = dict(report["receipt"])
            _print(console, args, report,
                   [("[green]Provisioned.[/green]" if report["changed"] else "[green]Already provisioned; no change.[/green]"),
                    *_receipt_lines(receipt)])
            return int(report["exit_code"])
        if command == "deprovision":
            report = deprovision(str(getattr(args, "instance")), yes=bool(getattr(args, "yes", False)),
                                 base=_base(args))
            lines = [str(report.get("message") or ("[green]Deprovisioned.[/green]" if report["changed"] else ""))]
            lines += [f"  would remove: {item}" for item in report.get("plan") or []]
            lines += [f"  removed: {item}" for item in report.get("removed") or []]
            _print(console, args, report, [line for line in lines if line])
            return 0 if report["ok"] else 2
        if command == "instances":
            rows = list_instances(_base(args))
            _print(console, args, {"instances": rows},
                   [f"{row['name']}  {row['state']}  port base {row['port_base']}  lease {row['lease_until'] or 'none'}"
                    for row in rows] or ["No instances."])
            return 0
        receipt, exit_code = instance_info(str(getattr(args, "instance")), base=_base(args))
        _print(console, args, receipt, _receipt_lines(receipt))
        return exit_code
    except inst.InstanceError as exc:
        if getattr(args, "json_output", False):
            print(json.dumps({"ok": False, "error": exc.code, "message": exc.message}, indent=2))
        else:
            console.print(f"[red]{exc.message}[/red]")  # type: ignore[attr-defined]
        return 2


__all__ = [
    "RECEIPT_SCHEMA",
    "run_instances_command",
    "build_receipt",
    "receipt_exit_code",
    "CommandResult",
    "ProvisionRequest",
    "deprovision",
    "instance_info",
    "kdcube_command",
    "list_instances",
    "provision",
    "read_readiness",
    "readiness_urls",
    "running_compose_projects",
    "wait_ready",
]
