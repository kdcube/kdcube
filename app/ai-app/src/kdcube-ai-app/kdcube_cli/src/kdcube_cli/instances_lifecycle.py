# SPDX-License-Identifier: MIT
"""``kdcube provision`` / ``deprovision`` / ``instances list`` / ``info --instance``, several instances
per host.

Provision reuses what exists rather than adding a second path:

1. ``kdcube config export --include-platform-descriptors`` of the seed (no user data), so only the descriptors,
   the platform secrets and the app secrets are copied (``runtime_secrets_export``);
2. the instance overrides in the staged export (``instances.apply_overrides``);
3. ``kdcube init --workdir-base <instance root> --descriptors-location <staged export>``, so the installer derives
   every local path from the instance's own workdir;
4. the exported ``secrets/`` placed into ``<workdir>/config/secrets/`` before the first start, as
   ``docs/service/cicd/config-export-README.md`` section 5 describes;
5. the instance's name, compose project ``kdcube-<name>`` and image tag recorded in its ``config/.env``
   (``compose_project.record_instance``);
6. ``kdcube start``, with ``--build`` only when the images for its platform source are not on the host yet (another
   instance on the same source built them), then an optional readiness wait, then the record.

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

import yaml
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Mapping, Optional, Sequence

from kdcube_cli import instances as inst
from kdcube_cli.compose_project import compose_project, instance_image_tag, instance_project_name, record_instance
from kdcube_cli.deployment_provenance import platform_source_identity, release_source_identity

IMAGE_RECEIPT = Path(".kdcube") / "deployment-images.v1.json"
NOT_LOADED = "NOT_LOADED"
PROBE_UNAVAILABLE = "PROBE_UNAVAILABLE"
NOT_PROBED = "NOT_PROBED"
OUTPUT_TAIL_LINES = 25
# The images a KDCube build tags (compose services and the code-execution image): docker ``reference`` filters.
KDCUBE_IMAGE_REFERENCES = ("kdcube-*", "py-code-exec", "proxylogin")
# Base images an all-in-one stack runs as root, used only when none of the instance's own images is left
# to run the removal of container-owned data with. Never pulled (``--pull never``).
FALLBACK_HELPER_IMAGES = ("pgvector/pgvector:pg16", "redis:latest")
# The images an all-in-one instance runs under its source tag: what ``start --build`` builds through Compose, and the
# code-execution image chat-proc starts (built beside them).
INSTANCE_COMPOSE_IMAGES = ("kdcube-chat-ingress", "kdcube-chat-proc", "kdcube-metrics", "kdcube-web-proxy",
                           "kdcube-postgres-setup", "kdcube-secrets", "kdcube-web-ui")
EXEC_IMAGE = "py-code-exec"
# Removed with the last instance on a tag; proxylogin is built only behind its compose profile.
INSTANCE_TAGGED_IMAGES = (*INSTANCE_COMPOSE_IMAGES, EXEC_IMAGE, "proxylogin")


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


def _display(command: Sequence[str]) -> str:
    words = list(command)
    if words[1:3] == ["-m", "kdcube_cli.cli"]:
        words = ["kdcube", *words[3:]]
    return " ".join(words)


def secret_values(directory: Optional[Path]) -> list[str]:
    """Every secret value in a staged export (``secrets.yaml``, ``bundles.secrets.yaml``, ``secrets/``), longest
    first, so command output can be redacted before it is shown or logged."""
    values: set[str] = set()

    def walk(node: object) -> None:
        if isinstance(node, Mapping):
            for value in node.values():
                walk(value)
        elif isinstance(node, (list, tuple)):
            for value in node:
                walk(value)
        elif isinstance(node, (str, int, float)) and not isinstance(node, bool):
            text = str(node).strip()
            if len(text) >= 4:
                values.add(text)

    if directory is None:
        return []
    for name in ("secrets.yaml", "bundles.secrets.yaml"):
        path = directory / name
        if path.is_file():
            try:
                walk(yaml.safe_load(path.read_text(encoding="utf-8")))
            except yaml.YAMLError:
                pass
    folder = directory / inst.SECRETS_FOLDER
    if folder.is_dir():
        for path in folder.rglob("*"):
            if path.is_file() and not path.is_symlink():
                text = path.read_text(encoding="utf-8", errors="replace")
                try:
                    walk(json.loads(text))
                except json.JSONDecodeError:
                    walk(text)
    return sorted(values, key=len, reverse=True)


def redact(text: str, secrets: Sequence[str]) -> str:
    for value in secrets:
        text = text.replace(value, "<redacted>")
    return text


def _append_log(log: Optional[Path], command: Sequence[str], result: CommandResult, secrets: Sequence[str]) -> None:
    if log is None:
        return
    log.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    body = redact(f"$ {_display(command)}\n{result.stdout or ''}{result.stderr or ''}"
                  f"\n[exit {result.returncode} at {_now()}]\n\n", secrets)
    fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as handle:
        handle.write(body)


def failure_message(what: str, command: Sequence[str], result: CommandResult, *, secrets: Sequence[str] = (),
                    log: Optional[Path] = None) -> str:
    """The failing command, its exit code and the last lines of its output (secret values redacted)."""
    output = redact("\n".join(part for part in (result.stdout, result.stderr) if part), secrets)
    tail = [line.rstrip() for line in output.splitlines() if line.strip()][-OUTPUT_TAIL_LINES:]
    message = f"{what} failed (exit {result.returncode}). Command: {_display(command)}"
    if tail:
        message += "\nLast lines of its output:\n" + "\n".join(f"  {line}" for line in tail)
    if log is not None:
        message += f"\nFull output: {log}"
    return message


def _run(runner: Runner, command: Sequence[str], *, code: str, what: str, log: Optional[Path] = None,
         secrets: Sequence[str] = ()) -> CommandResult:
    result = runner(command)
    _append_log(log, command, result, secrets)
    if result.returncode != 0:
        raise inst.InstanceError(code, failure_message(what, command, result, secrets=secrets, log=log))
    return result


def kdcube_image_ids(runner: Runner) -> list[str]:
    """Full IDs of the images on the host tagged like a KDCube build (``KDCUBE_IMAGE_REFERENCES``)."""
    command = ["docker", "images", "--no-trunc", "--format", "{{.ID}}"]
    for reference in KDCUBE_IMAGE_REFERENCES:
        command += ["--filter", f"reference={reference}"]
    result = runner(command)
    if result.returncode != 0:
        raise inst.InstanceError("docker_unavailable", failure_message("Listing KDCube images", command, result))
    return sorted({line.strip() for line in (result.stdout or "").splitlines() if line.strip()})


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

    tag = source_image_tag(request, refs)
    staging_new = paths.root.with_name(f".{paths.name}.staging")
    _stage_export(request, staging_new, runner)
    inst.apply_overrides(staging_new, ports=ports, refs=refs, image_tag=tag)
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
        if existing.state == "provisioning":
            # An earlier run stopped part-way (init or start failed, or it was interrupted): finish its steps.
            return _complete_provisioning(paths, existing, request, runner=runner, fetch=fetch)
        return _ensure_running(paths, existing, request, runner=runner, fetch=fetch, changed=False)

    try:
        if paths.root.exists():
            raise inst.InstanceError("instance_record_missing",
                                     f"{paths.root} exists but holds no instance record; remove it or use another name.")
        if removal_paths(paths)[0].exists():
            raise inst.InstanceError("deprovision_unfinished",
                                     f"A deprovision of {paths.name} is unfinished; run `kdcube deprovision {paths.name} "
                                     "--yes` first.")
        # Other runtimes may run beside it (their compose projects, locks and images are their own); only a
        # host port one of them holds is refused.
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
        extra={"image_tag": tag, "compose_project": instance_project_name(paths.name)},
    )
    inst.save_record(paths, record)

    return _complete_provisioning(paths, record, request, runner=runner, fetch=fetch)


def _complete_provisioning(paths: inst.InstancePaths, record: inst.InstanceRecord, request: ProvisionRequest, *,
                           runner: Runner, fetch: Fetch) -> dict[str, object]:
    """The steps after the record is written, each skipped when an earlier run already did it, so the same
    provision command finishes an instance whose first run stopped part-way. The record says ``running`` only
    after ``start --build`` succeeded. The host ports reach Compose through assembly ``ports.<name>_host``,
    which init writes into ``config/.env``."""
    workdir = Path(record.workdir)
    if not record.extra.get("init_done"):
        init = ["init", "--workdir-base", str(paths.root), "--tenant", record.tenant, "--project", record.project,
                "--descriptors-location", str(paths.staging)]
        if request.platform_path is not None:
            init += ["--path", str(Path(request.platform_path).expanduser().resolve())]
        else:
            init += ["--release", record.refs["kdcube"]]
        _run(runner, kdcube_command(*init), code="init_failed", what="kdcube init", log=provision_log(paths),
             secrets=secret_values(paths.staging))
        record.extra["init_done"] = True
        inst.save_record(paths, record)
    if "secrets_placed" not in record.extra:
        record.extra["secrets_placed"] = _place_secrets(paths.staging, workdir)
        inst.save_record(paths, record)
    if record.extra.get("image_tag"):
        if not record.extra.get("instance_recorded"):
            record_instance(workdir / "config" / ".env", instance=record.name, tag=str(record.extra["image_tag"]))
            record.extra["instance_recorded"] = True
            inst.save_record(paths, record)
        return _ensure_running(paths, record, request, runner=runner, fetch=fetch, changed=True,
                               build=not tagged_images_present(record, runner))
    if "preexisting_images" not in record.extra:
        # Recorded before the first build, so deprovision can tell the images this instance's build made even
        # when the build stops before the image receipt is written.
        record.extra["preexisting_images"] = kdcube_image_ids(runner)
        inst.save_record(paths, record)
    return _ensure_running(paths, record, request, runner=runner, fetch=fetch, changed=True, build=True)


def source_image_tag(request: ProvisionRequest, refs: Mapping[str, str]) -> str:
    """The image tag for the instance's platform source: the clean tree's identity with ``--platform-path``, else
    the release ref ``init --release`` stages (``deployment_provenance``)."""
    if request.platform_path is not None:
        version = platform_source_identity(Path(request.platform_path).expanduser().resolve())["version"]
    else:
        version = release_source_identity(repository="kdcube", ref=refs["kdcube"])["version"]
    return instance_image_tag(str(version))


def _tagged(image: str, record: inst.InstanceRecord) -> str:
    return f"{image}:{record.extra['image_tag']}"


def tagged_images_present(record: inst.InstanceRecord, runner: Runner) -> bool:
    """Whether every image the instance runs already exists under its source tag (another instance on the same
    source built them), so its first start needs no build."""
    return all(_image_present(runner, _tagged(image, record)) for image in (*INSTANCE_COMPOSE_IMAGES, EXEC_IMAGE))


def _build_exec_image(paths: inst.InstancePaths, record: inst.InstanceRecord, runner: Runner) -> None:
    """``start --build`` builds the compose images; the code-execution image is built beside them, from the same
    staged source, under the same tag."""
    image = _tagged(EXEC_IMAGE, record)
    if _image_present(runner, image):
        return
    docker_dir = compose_dir(Path(record.workdir))
    command = ["docker", "build", "-t", image, "-f", str(docker_dir / "Dockerfile_Exec"), str(docker_dir.parents[2])]
    _run(runner, command, code="build_failed", what=f"Building {image}", log=provision_log(paths))


def other_instances_on_tag(record: inst.InstanceRecord, base: Optional[Path]) -> list[str]:
    tag = str(record.extra.get("image_tag") or "")
    if not tag:
        return []
    return sorted(other.name for other in inst.list_records(base)
                  if other.name != record.name and str(other.extra.get("image_tag") or "") == tag)


def _record_built_images(paths: inst.InstancePaths, record: inst.InstanceRecord, runner: Runner) -> None:
    """Right after a successful ``start --build``: the KDCube images that did not exist before the build. The
    image receipt names only the services running at that moment, so a one-shot service that has already exited
    (postgres-setup, trial 5) is caught here; and since provision refuses any other runtime, nothing else has
    built in between."""
    before = record.extra.get("preexisting_images")
    if isinstance(before, list):
        record.extra["built_images"] = sorted(set(kdcube_image_ids(runner)) - {str(item) for item in before})


def _ensure_running(paths: inst.InstancePaths, record: inst.InstanceRecord, request: ProvisionRequest, *,
                    runner: Runner, fetch: Fetch, changed: bool, build: bool = False) -> dict[str, object]:
    readiness = read_readiness(record.ports, fetch)
    if build or not readiness["ready"]:
        # --no-docker-maintenance: an instance never runs a host-wide prune (a shared host's images and build
        # cache belong to others too).
        command = ["start", "--workdir", record.workdir] + (["--build", "--no-docker-maintenance"] if build else [])
        _run(runner, kdcube_command(*command), code="start_failed", what="kdcube start", log=provision_log(paths),
             secrets=secret_values(paths.staging))
        if build and record.extra.get("image_tag"):
            _build_exec_image(paths, record, runner)
            record.extra["built"] = True
        elif build:
            _record_built_images(paths, record, runner)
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


def provision_log(paths: inst.InstancePaths) -> Path:
    return paths.root / "logs" / "provision.log"


def removal_paths(paths: inst.InstancePaths) -> tuple[Path, Path]:
    """The folder an instance is moved to while it is removed, and the plan file kept beside it."""
    folder = paths.root.with_name(f".{paths.name}.removing")
    return folder, folder.with_name(f"{folder.name}.json")


def _receipt_image_ids(workdir: Path) -> list[str]:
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


def own_image_ids(record: inst.InstanceRecord, runner: Runner) -> list[str]:
    """For an instance with a source tag: the images under that tag that exist on the host (deprovision removes
    them only when no other instance names the same tag). For a record from before images had tags: the images this
    instance's build made: those its image receipt records plus ``built_images`` (recorded
    right after the successful build, so exited one-shot services count); without either (a build that never
    reached a successful start), the KDCube images that did not exist before its first build."""
    if record.extra.get("image_tag"):
        tagged = [_tagged(image, record) for image in INSTANCE_TAGGED_IMAGES]
        return [image for image in tagged if _image_present(runner, image)]
    receipt = set(_receipt_image_ids(Path(record.workdir)))
    built = record.extra.get("built_images")
    if receipt or isinstance(built, list):
        return sorted(receipt | {str(item) for item in (built or [])})
    # No receipt: the build stopped before writing it. Fall back to the KDCube images that did not exist before
    # the first build; one another runtime built on this host since then would be counted too, which is why the
    # plan lists every image before --yes.
    before = record.extra.get("preexisting_images")
    if not isinstance(before, list):
        return []
    return sorted(set(kdcube_image_ids(runner)) - {str(item) for item in before})


def compose_dir(workdir: Path) -> Path:
    """The compose project directory of an all-in-one instance: its staged platform source (Compose labels every
    container with it as ``com.docker.compose.project.working_dir``)."""
    return Path(workdir) / "repo" / "app" / "ai-app" / "deployment" / "docker" / "all_in_one_kdcube"


def own_volume_names(record: inst.InstanceRecord, runner: Runner) -> list[str]:
    """Docker volumes mounted by this instance's own compose containers (pgadmin's anonymous volume, for one).
    ``kdcube stop --remove-volumes`` (``compose down -v``) removes them with the stack; they are listed so the plan
    names everything that goes."""
    label = f"label=com.docker.compose.project.working_dir={compose_dir(Path(record.workdir))}"
    listed = runner(["docker", "ps", "-a", "-q", "--filter", label])
    names: set[str] = set()
    for container in (listed.stdout or "").split() if listed.returncode == 0 else []:
        mounts = runner(["docker", "inspect", "--format",
                         '{{range .Mounts}}{{if eq .Type "volume"}}{{.Name}} {{end}}{{end}}', container])
        if mounts.returncode == 0:
            names.update((mounts.stdout or "").split())
    return sorted(names)


def _image_present(runner: Runner, image: str) -> bool:
    return runner(["docker", "image", "inspect", "--format", "{{.Id}}", image]).returncode == 0


def _image_in_use(runner: Runner, image: str) -> bool:
    result = runner(["docker", "ps", "-a", "-q", "--filter", f"ancestor={image}"])
    return result.returncode != 0 or bool((result.stdout or "").strip())


def _rmtree_quietly(folder: Path) -> bool:
    """Remove what the host user may remove; True when the folder is gone."""
    def ignore(function, path, excinfo):  # noqa: ARG001 - shutil's callback signature
        return None

    shutil.rmtree(folder, onerror=ignore)
    return not folder.exists()


def _remove_folder(folder: Path, images: Sequence[str], runner: Runner) -> str:
    """Remove the instance folder. Files the containers' users own (``data/postgres``, ``data/redis``) are removed
    by a throwaway root container of an image already on the host, mounted on this folder only."""
    if not folder.exists() or _rmtree_quietly(folder):
        return "host"
    helper = next((image for image in [*images, *FALLBACK_HELPER_IMAGES] if _image_present(runner, image)), None)
    if helper is None:
        raise inst.InstanceError(
            "data_not_removable",
            f"{folder} holds files its containers own, and no local image is left to remove them with. Remove that "
            "folder as root, then run the same deprovision again.",
        )
    command = ["docker", "run", "--rm", "--pull", "never", "--network", "none", "--user", "0:0",
               "--entrypoint", "/bin/sh", "--volume", f"{folder}:/instance", helper,
               "-c", "find /instance -mindepth 1 -maxdepth 1 -exec rm -rf {} +"]
    result = runner(command)
    if result.returncode != 0 or not _rmtree_quietly(folder):
        raise inst.InstanceError(
            "data_not_removable",
            failure_message("Removing the container-owned files", command, result)
            + f"\n{folder} is kept; run the same deprovision again, or remove it as root.",
        )
    return f"container {helper}"


def deprovision(name: str, *, yes: bool, base: Optional[Path] = None,
                runner: Runner = subprocess_runner) -> dict[str, object]:
    """Stop the instance, move it aside, remove its folder (container-owned files included) and its own images.

    Restartable: a removal that stopped part-way leaves ``.<name>.removing`` and its plan, and the same command
    finishes it. An absent instance is success with nothing to do.
    """
    paths = inst.instance_paths(name, base)
    folder, plan_file = removal_paths(paths)
    record = inst.load_record(paths)
    if record is None and not folder.exists():
        if paths.root.exists():
            raise inst.InstanceError("instance_record_missing",
                                     f"{paths.root} exists but holds no instance record; nothing was removed.")
        return {"ok": True, "changed": False, "removed": [], "message": f"No instance {paths.name}; nothing to do."}

    if record is not None:
        workdir = Path(record.workdir)
        sharing = other_instances_on_tag(record, base)
        images = [] if sharing else own_image_ids(record, runner)
        volumes = own_volume_names(record, runner)
        plan = [f"stop the instance's compose stack ({workdir})",
                *[f"remove its volume {name} (with the stack)" for name in volumes],
                f"remove its folder {paths.root}",
                *[f"remove its image {image_id}" for image_id in images]]
        if sharing:
            plan.append(f"keep the images tagged {record.extra['image_tag']}: "
                        f"instance(s) {', '.join(sharing)} use them")
    else:
        images = list(json.loads(plan_file.read_text(encoding="utf-8")).get("images") or []) \
            if plan_file.exists() else []
        plan = [f"finish removing {folder}", *[f"remove its image {image_id}" for image_id in images]]
    if not yes:
        return {"ok": False, "changed": False, "plan": plan, "message": "Nothing removed: pass --yes to deprovision."}

    removed: list[str] = []
    kept: list[str] = []
    if record is not None:
        if folder.exists():
            raise inst.InstanceError(
                "deprovision_unfinished",
                f"{folder} is left from an earlier removal of {paths.name}; move it away before removing this one.")
        if (workdir / "config" / ".env").exists():
            stop = kdcube_command("stop", "--workdir", str(workdir), "--remove-volumes")
            stopped = runner(stop)
            if stopped.returncode != 0 and "Deployment is not running" not in (stopped.stdout + stopped.stderr):
                raise inst.InstanceError("stop_failed",
                                         failure_message("kdcube stop", stop, stopped,
                                                         secrets=secret_values(paths.staging))
                                         + "\nNothing was removed.")
            removed.append(f"compose stack of {workdir}")
            for name in volumes:
                gone = runner(["docker", "volume", "inspect", "--format", "{{.Name}}", name]).returncode != 0
                (removed if gone else kept).append(f"volume {name}" + ("" if gone else " (still present after the stop)"))
        plan_file.write_text(json.dumps({"name": paths.name, "images": images}, indent=2), encoding="utf-8")
        os.replace(paths.root, folder)
    how = _remove_folder(folder, images, runner)
    removed.append(f"folder {paths.root} (by {how})")
    for image_id in images:
        if not _image_present(runner, image_id):
            continue
        if _image_in_use(runner, image_id):
            kept.append(f"image {image_id} (used by a container)")
            continue
        result = runner(["docker", "image", "rm", image_id])
        (removed if result.returncode == 0 else kept).append(f"image {image_id}")
    plan_file.unlink(missing_ok=True)
    report: dict[str, object] = {"ok": True, "changed": True, "removed": removed}
    if kept:
        report["kept"] = kept
    return report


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


PROBE_RETRY_SECONDS = 10.0


def _classify_app(app_id: str, status: Mapping[str, object]) -> dict[str, object]:
    attestation = dict(status.get("attestation") or {})
    state = str(attestation.get("status") or "UNKNOWN")
    entry: dict[str, object] = {"id": app_id, "attestation": state, "comparisons": attestation.get("comparisons") or []}
    live = status.get("live")
    if isinstance(live, Mapping) and live.get("probe"):
        entry["probe"] = str(live.get("probe"))  # batched, or per_app on a chat-proc before batched status
        if live.get("probe_windows"):
            entry["probe_windows"] = int(live.get("probe_windows"))  # burst windows a per-app round used
    if state != "UNKNOWN" or not isinstance(live, Mapping):
        return entry
    if live.get("not_probed"):
        # Not asked: an older chat-proc has no batched status, and the paced per-app calls reached their wait
        # bound. Unchecked is not attested, so it fails the receipt (coordinator, 2026-12-01).
        entry["attestation"] = NOT_PROBED
        entry["reason"] = str(live.get("reason") or "not probed")[-300:]
    elif live.get("available") is False:
        # The probe itself failed (a refused or failed exec, or the gateway's rate limit): nothing was checked.
        entry["attestation"] = PROBE_UNAVAILABLE
        entry["reason"] = str(live.get("reason") or "the live status probe was unavailable")[-300:]
    elif live.get("status") == "ok" and live.get("loaded") is False:
        # chat-proc answers for the process that served the call, and apps load lazily per process: no live
        # source to compare yet. Reported, not a failure (W45 D5 as refined by the coordinator, 2026-12-01).
        pid = (live.get("process") or {}).get("pid") if isinstance(live.get("process"), Mapping) else None
        entry["attestation"] = NOT_LOADED
        entry["reason"] = (f"not loaded in the chat-proc process that answered (pid {pid}); apps load lazily, "
                           "per process")
    return entry


def _apps_attestation(runner: Runner, workdir: Path, app_ids: Sequence[str]) -> list[dict[str, object]]:
    if not app_ids:
        return []
    command = kdcube_command("bundle", "status", "--apps", ",".join(app_ids), "--workdir", str(workdir), "--live",
                             "--json")
    answers = dict(_json_or_empty(runner(command)).get("apps") or {})
    return [_classify_app(app_id, dict(answers.get(app_id) or {})) for app_id in app_ids]


def apps_attestation(runner: Runner, workdir: Path, app_ids: Sequence[str], *,
                     sleep: Callable[[float], None] = time.sleep) -> list[dict[str, object]]:
    """Every app's attestation from ONE live request (W48 trial 6: one request per app tripped chat-proc's
    anonymous burst limit, 10 per 60 s).

    Only a failed **batched** probe is retried, once, after a short wait, and only for the apps it left
    unanswered; every answer of the first round is kept. A per-app round (an older chat-proc) is never retried:
    it has already used the burst budget, so a retry would only be refused. An app still unavailable stays
    PROBE_UNAVAILABLE, which fails the receipt."""
    apps = _apps_attestation(runner, workdir, app_ids)
    retry = [app["id"] for app in apps if app["attestation"] == PROBE_UNAVAILABLE and app.get("probe") != "per_app"]
    if retry:
        sleep(PROBE_RETRY_SECONDS)
        again = {app["id"]: app for app in _apps_attestation(runner, workdir, retry)}
        apps = [again.get(str(app["id"]), app) for app in apps]
    return apps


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
                  "compose_project": compose_project(Path(record.workdir) / "config" / ".env"),
                  "image_tag": record.extra.get("image_tag"),
                  "lease_until": record.lease_until, "state": record.state},
    }


def receipt_exit_code(receipt: Mapping[str, object]) -> int:
    """Nonzero when not ready, on any MISMATCH, or on UNKNOWN for the platform, a component or a loaded app.
    An app NOT_LOADED in the answering chat-proc process is reported, not a failure (W45 decision D5, refined by
    the coordinator on 2026-12-01). PROBE_UNAVAILABLE (still, after one retry) fails: nothing was checked."""
    running = dict(receipt.get("running") or {})
    statuses = [running.get("attestation")]
    statuses += [item.get("attestation") for item in running.get("components") or []]
    statuses += [app.get("attestation") for app in running.get("apps") or [] if app.get("attestation") != NOT_LOADED]
    healthy = bool(dict(receipt.get("health") or {}).get("ready"))
    return 0 if healthy and all(status == "MATCH" for status in statuses) else 1


def instance_receipt(record: inst.InstanceRecord, *, runner: Runner, fetch: Fetch,
                     sleep: Callable[[float], None] = time.sleep) -> dict[str, object]:
    workdir = Path(record.workdir)
    info = _json_or_empty(runner(kdcube_command("info", "--workdir", record.workdir, "--json")))
    apps = apps_attestation(runner, workdir, _app_ids(workdir), sleep=sleep)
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
            lines += [f"  kept: {item}" for item in report.get("kept") or []]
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
    "wait_ready",
]
