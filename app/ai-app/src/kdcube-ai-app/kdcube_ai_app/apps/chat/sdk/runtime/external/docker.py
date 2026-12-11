# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Elena Viter

# kdcube_ai_app/apps/chat/sdk/runtime/docker/docker.py

import asyncio
import re
import datetime as _dt
import json
import os
import pathlib
import secrets
import time
from typing import Dict, Any, Optional
from urllib.parse import unquote, urlparse

from dotenv import find_dotenv, load_dotenv

from kdcube_ai_app.apps.utils.request_trace import trace_env
from kdcube_ai_app.apps.chat.ids import new_exec_id
from kdcube_ai_app.apps.chat.sdk.runtime.external.detect_aws_env import check_and_apply_cloud_environment
from kdcube_ai_app.apps.chat.sdk.runtime.external.base import (
    active_bundle_id_from_runtime_globals,
    active_user_id_from_runtime_globals,
    build_external_exec_env,
    descriptor_payload_scope_from_runtime_config,
)
from kdcube_ai_app.apps.chat.sdk.runtime.external.service_discovery import CONTAINER_BUNDLES_ROOT, _path, \
    _translate_container_path_to_host, _is_running_in_docker, _resolve_redis_url_for_container, get_host_mount_paths
from kdcube_ai_app.apps.chat.sdk.runtime.exec_runtime_config import resolve_exec_runtime_profile
from kdcube_ai_app.infra.service_hub.inventory import AgentLogger
from kdcube_ai_app.infra.config import (
    build_external_runtime_base_env,
    prepare_external_runtime_globals,
)
from kdcube_ai_app.apps.chat.sdk.runtime.isolated.executor_payload import build_executor_runtime_globals
from kdcube_ai_app.apps.chat.sdk.runtime.harness.workspace import (
    ARTIFACT_OUTPUT_ENV,
    RUNTIME_OUTPUT_ENV,
    artifact_outdir_for,
)
from kdcube_ai_app.apps.chat.sdk.config import get_settings

_DEFAULT_IMAGE = get_settings().PLATFORM.EXEC.PY.PY_CODE_EXEC_IMAGE
_DEFAULT_TIMEOUT_S = get_settings().PLATFORM.EXEC.PY.PY_CODE_EXEC_TIMEOUT
_RUNTIME_OUT_CONTAINER = "/workspace/runtime-out"
_ARTIFACT_OUT_CONTAINER = "/workspace/out"
_EXECUTOR_LOG_CONTAINER = "/workspace/logs/executor"
_SUPERVISOR_PRIVATE_ROOT = pathlib.Path("/tmp/kdcube-supervisor")
_SUPERVISOR_PRIVATE_BUNDLES_ROOT = _SUPERVISOR_PRIVATE_ROOT / "bundles"
_SUPERVISOR_PRIVATE_BUNDLE_STORAGE_ROOT = _SUPERVISOR_PRIVATE_ROOT / "bundle-storage"
_SUPERVISOR_PRIVATE_KDCUBE_STORAGE_ROOT = _SUPERVISOR_PRIVATE_ROOT / "kdcube-storage"
_SUPERVISOR_RUNTIME_GLOBALS_STDIN_ENV = "KDCUBE_EXEC_PAYLOAD_STDIN"
_SUPERVISOR_RUNTIME_GLOBALS_STDIN_VALUE = "env_json"
_SUPERVISOR_RUNTIME_GLOBALS_STDIN_BYTES_ENV = "KDCUBE_EXEC_PAYLOAD_STDIN_BYTES"
_SUPERVISOR_RUNTIME_GLOBALS_INLINE_MAX_BYTES_DEFAULT = 96 * 1024
_AUTO_NETWORK_MODE = "auto"

_PROC_VISIBLE_ROOTS = (
    "/exec-workspace",
    "/bundles",
    "/managed-bundles",
    "/bundle-storage",
    "/kdcube-storage",
    "/tmp",
)


def _log_path_translation_context(log: AgentLogger) -> None:
    host_mounts = get_host_mount_paths()
    host_bundles = host_mounts.bundles
    host_managed_bundles = host_mounts.managed_bundles
    host_exec_workspace = host_mounts.exec_workspace
    host_bundle_storage = host_mounts.bundle_storage
    host_kdcube_storage = host_mounts.kdcube_storage
    log.log(
        "[docker.exec] path translation env "
        f"HOST_BUNDLES_PATH={host_bundles or '<unset>'} "
        f"HOST_MANAGED_BUNDLES_PATH={host_managed_bundles or '<unset>'} "
        f"HOST_EXEC_WORKSPACE_PATH={host_exec_workspace or '<unset>'} "
        f"HOST_BUNDLE_STORAGE_PATH={host_bundle_storage or '<unset>'} "
        f"HOST_KDCUBE_STORAGE_PATH={host_kdcube_storage or '<unset>'}",
        level="INFO",
    )
    if not host_bundles:
        log.log(
            "[docker.exec] HOST_BUNDLES_PATH is unset; bundle mounts assume the host sees the same /bundles path as proc. "
            "That is often false for Docker-in-Docker on ECS.",
            level="WARNING",
        )
    if not host_exec_workspace:
        log.log(
            "[docker.exec] HOST_EXEC_WORKSPACE_PATH is unset; workdir/outdir mounts assume the host sees the same /exec-workspace path as proc. "
            "That is often false for Docker-in-Docker on ECS.",
            level="WARNING",
        )


def _resolved_path(path: pathlib.Path | str) -> pathlib.Path:
    p = pathlib.Path(path).expanduser()
    try:
        return p.resolve()
    except Exception:
        return p


def _is_relative_to(path: pathlib.Path, root: pathlib.Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _iter_locally_visible_mount_roots() -> list[pathlib.Path]:
    roots: list[pathlib.Path] = []
    for raw_root in _PROC_VISIBLE_ROOTS:
        root = _resolved_path(raw_root)
        if root.exists():
            roots.append(root)

    host_mounts = get_host_mount_paths()
    for raw_value in (
        host_mounts.kdcube_storage,
        host_mounts.bundles,
        host_mounts.managed_bundles,
        host_mounts.bundle_storage,
        host_mounts.exec_workspace,
    ):
        if not raw_value:
            continue
        root = _resolved_path(raw_value)
        if root.exists():
            roots.append(root)

    unique_roots: list[pathlib.Path] = []
    seen: set[str] = set()
    for root in roots:
        marker = str(root)
        if marker in seen:
            continue
        seen.add(marker)
        unique_roots.append(root)
    return unique_roots


def _can_preflight_translated_host_path(path: pathlib.Path) -> bool:
    if not _is_running_in_docker():
        return True

    resolved = _resolved_path(path)
    if resolved.exists():
        return True

    for root in _iter_locally_visible_mount_roots():
        if _is_relative_to(resolved, root):
            return True
    return False


def _read_tail(path: pathlib.Path, *, max_chars: int = 4000) -> str:
    try:
        if not path.exists() or not path.is_file():
            return ""
        text = path.read_text(encoding="utf-8", errors="ignore")
        return text[-max_chars:] if text else ""
    except Exception:
        return ""


def _read_tail_any(paths: list[pathlib.Path], *, max_chars: int = 4000) -> str:
    for path in paths:
        text = _read_tail(path, max_chars=max_chars)
        if text:
            return text
    return ""


def _append_unique_text(base: str, extra: str, *, max_chars: int = 8000) -> str:
    base = (base or "").strip()
    extra = (extra or "").strip()
    if not extra:
        return base
    if extra in base:
        return base
    merged = (base + "\n" + extra).strip() if base else extra
    return merged[-max_chars:] if len(merged) > max_chars else merged


def _error_summary_from_text(text: str) -> str:
    for line in (text or "").splitlines():
        if (
                re.search(r"\b\w+Error\b", line)
                or "Exception" in line
        ):
            return line.strip()
    return ""


def _is_split_container_strategy(value: str | None) -> bool:
    normalized = str(value or "").strip().lower().replace("-", "_")
    return normalized in {"split", "split_container", "two_container", "two_containers"}


def _supervisor_runtime_globals_inline_max_bytes() -> int:
    raw = os.environ.get("KDCUBE_EXEC_RUNTIME_GLOBALS_INLINE_MAX_BYTES")
    if raw is None:
        return _SUPERVISOR_RUNTIME_GLOBALS_INLINE_MAX_BYTES_DEFAULT
    try:
        return max(0, int(str(raw).strip()))
    except Exception:
        return _SUPERVISOR_RUNTIME_GLOBALS_INLINE_MAX_BYTES_DEFAULT


def _prepare_supervisor_stdin_env(
        supervisor_env: Dict[str, str],
        *,
        inline_max_bytes: int | None = None,
) -> bytes | None:
    """Move ANY oversized supervisor env var off the `-e` command line into a
    stdin-delivered JSON map.

    A single `docker run -e KEY=VALUE` string is bounded by the OS per-argument
    limit (`MAX_ARG_STRLEN`, ~128 KiB on Linux), so one large value — the full
    `RUNTIME_GLOBALS_JSON`, or a base64 descriptor payload like
    `KDCUBE_RUNTIME_BUNDLES_YAML_B64` — trips `OSError: [Errno 7] Argument list
    too long` and nothing runs. Every value above the inline limit is relocated
    to stdin (the entrypoint hydrates `os.environ` from it before use); small
    control vars stay inline. Only the trusted supervisor is affected — the
    network-isolated executor path is untouched.
    """
    limit = (
        _supervisor_runtime_globals_inline_max_bytes()
        if inline_max_bytes is None
        else max(0, int(inline_max_bytes))
    )
    reserved = {
        _SUPERVISOR_RUNTIME_GLOBALS_STDIN_ENV,
        _SUPERVISOR_RUNTIME_GLOBALS_STDIN_BYTES_ENV,
    }
    oversized = {
        key: value
        for key, value in supervisor_env.items()
        if key not in reserved
        and value is not None
        and len(str(value).encode("utf-8")) > limit
    }
    if not oversized:
        return None
    for key in oversized:
        supervisor_env.pop(key, None)
    payload = json.dumps(oversized, ensure_ascii=False).encode("utf-8")
    supervisor_env[_SUPERVISOR_RUNTIME_GLOBALS_STDIN_ENV] = _SUPERVISOR_RUNTIME_GLOBALS_STDIN_VALUE
    supervisor_env[_SUPERVISOR_RUNTIME_GLOBALS_STDIN_BYTES_ENV] = str(len(payload))
    return payload


def _safe_docker_token(value: str, *, fallback: str) -> str:
    token = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(value or "").strip())
    token = token.strip("._-")
    return token[:80] or fallback


def _resolve_trusted_network_mode(
        network_mode: str | None,
        *,
        environ: Dict[str, str] | None = None,
        running_in_docker: bool | None = None,
) -> str:
    """Resolve the trusted supervisor's descriptor-owned Docker network mode.

    ``auto`` keeps direct host launches on Docker's host network. When proc is
    itself a container, it shares proc's existing network namespace so the
    trusted supervisor can reach every deployment-private service already
    available to proc without publishing those services on the host. The
    generated split executor still uses its independent ``none`` network.
    """
    requested = str(network_mode or "host").strip() or "host"
    if requested.lower() != _AUTO_NETWORK_MODE:
        return requested
    in_docker = _is_running_in_docker() if running_in_docker is None else running_in_docker
    if not in_docker:
        return "host"
    env = os.environ if environ is None else environ
    parent = str(env.get("HOSTNAME") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", parent):
        raise ValueError("current Docker container identity is unavailable")
    return f"container:{parent}"


def _sanitize_docker_argv(argv: list[str]) -> list[str]:
    sanitized: list[str] = []
    skip_next = False
    for idx, arg in enumerate(argv):
        if skip_next:
            skip_next = False
            continue
        sanitized.append(arg)
        if arg == "-e" and idx + 1 < len(argv):
            env_val = argv[idx + 1]
            if "=" in env_val:
                key = env_val.split("=", 1)[0]
                sanitized.append(f"{key}=******")
            else:
                sanitized.append(env_val)
            skip_next = True
    return sanitized


def _prepare_split_writable_tree(path: pathlib.Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    for item in [path, *path.rglob("*")]:
        try:
            if item.is_dir():
                # setgid so files a root container creates here inherit the
                # host group and stay writable by the harness process.
                os.chmod(item, 0o2777)
            elif item.is_file():
                os.chmod(item, 0o666)
        except Exception:
            pass


async def _prepare_split_writable_tree_async(path: pathlib.Path) -> None:
    await asyncio.to_thread(_prepare_split_writable_tree, path)


def _build_split_bind_source_prepare_argv(*, image: str, host_paths: list[pathlib.Path]) -> list[str]:
    argv: list[str] = [
        "docker", "run", "--rm",
        "--network", "none",
        "--cap-drop=ALL",
        "--cap-add=CHOWN",
        "--cap-add=FOWNER",
        "--security-opt", "no-new-privileges",
        "--read-only",
        "--tmpfs", "/tmp:rw,noexec,nosuid,size=16m",
        "--entrypoint", "/bin/sh",
    ]
    target_paths: list[str] = []
    seen: set[str] = set()
    for idx, host_path in enumerate(host_paths):
        marker = _path(host_path)
        if marker in seen:
            continue
        seen.add(marker)
        target = f"/kdcube-bind-src-{idx}"
        target_paths.append(target)
        argv += ["-v", f"{marker}:{target}:rw"]
    script = (
        "set -eu; "
        "for d in \"$@\"; do "
        "test -d \"$d\"; "
        "chmod -R a+rwX \"$d\"; "
        "done"
    )
    argv += [image, "-c", script, "kdcube-bind-source-prep", *target_paths]
    return argv


async def _prepare_split_host_bind_sources_with_docker(
        *,
        image: str,
        host_paths: list[pathlib.Path],
        log: AgentLogger,
) -> tuple[bool, str]:
    argv = _build_split_bind_source_prepare_argv(image=image, host_paths=host_paths)
    log.log(f"[docker.exec.split] Prepare host bind sources: {' '.join(_sanitize_docker_argv(argv))}", level="INFO")
    rc, out, err = await _docker_control(argv, timeout_s=30)
    if rc == 0:
        return True, ""
    summary = (err or out or "docker bind source preparation failed").strip()
    return False, summary[-4000:]


async def _docker_control(args: list[str], *, timeout_s: int = 10) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        out, err = await proc.communicate()
    return (
        proc.returncode if proc.returncode is not None else 1,
        out.decode("utf-8", errors="ignore"),
        err.decode("utf-8", errors="ignore"),
    )


def _extract_accounting_storage_uri(runtime_globals: Dict[str, Any], base_env: Dict[str, str]) -> str:
    spec_json = runtime_globals.get("PORTABLE_SPEC_JSON")
    if isinstance(spec_json, str) and spec_json.strip():
        try:
            payload = json.loads(spec_json)
            accounting = payload.get("accounting_storage") or {}
            storage_path = accounting.get("storage_path")
            if isinstance(storage_path, str) and storage_path.strip():
                return storage_path.strip()
        except Exception:
            pass
    raw = str(base_env.get("KDCUBE_STORAGE_PATH") or "").strip()
    return raw


def _rewrite_portable_spec_storage_uri(runtime_globals: Dict[str, Any], storage_uri: str) -> Dict[str, Any]:
    spec_json = runtime_globals.get("PORTABLE_SPEC_JSON")
    if not isinstance(spec_json, str) or not spec_json.strip():
        return runtime_globals
    try:
        payload = json.loads(spec_json)
    except Exception:
        return runtime_globals
    if not isinstance(payload, dict):
        return runtime_globals
    accounting = payload.get("accounting_storage")
    if not isinstance(accounting, dict):
        return runtime_globals
    current = accounting.get("storage_path")
    if not isinstance(current, str) or not current.strip():
        return runtime_globals
    rewritten_payload = dict(payload)
    rewritten_accounting = dict(accounting)
    rewritten_accounting["storage_path"] = storage_uri
    rewritten_payload["accounting_storage"] = rewritten_accounting
    out = dict(runtime_globals)
    out["PORTABLE_SPEC_JSON"] = json.dumps(
        rewritten_payload,
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    )
    return out


def _resolve_local_storage_mount(storage_uri: str) -> tuple[pathlib.Path, pathlib.Path] | None:
    raw = str(storage_uri or "").strip()
    if not raw:
        return None
    parsed = urlparse(raw)
    if parsed.scheme and parsed.scheme != "file":
        return None
    container_raw = unquote(parsed.path if parsed.scheme == "file" else raw).strip()
    if not container_raw or not container_raw.startswith("/"):
        return None
    container_path = pathlib.Path(container_raw)
    host_path = _translate_container_path_to_host(container_path)
    return container_path, host_path


def _private_mount_path(original_path: pathlib.Path, private_root: pathlib.Path) -> pathlib.Path:
    rel = pathlib.Path(str(original_path).lstrip("/"))
    return (private_root / rel).resolve()


def _bundle_tool_mount_checks(
        *,
        tool_module_files: Dict[str, Any],
        proc_bundle_root: pathlib.Path | None,
        checked_bundle_root: pathlib.Path | None,
        checked_bundle_label: str,
) -> list[str]:
    problems: list[str] = []
    if proc_bundle_root is None or checked_bundle_root is None:
        return problems
    proc_bundle_root = _resolved_path(proc_bundle_root)
    checked_bundle_root = _resolved_path(checked_bundle_root)
    for alias, raw_path in (tool_module_files or {}).items():
        if not raw_path or not isinstance(raw_path, str):
            continue
        try:
            tool_path = _resolved_path(raw_path)
            rel = tool_path.relative_to(proc_bundle_root)
        except Exception:
            continue
        checked_tool_path = checked_bundle_root / rel
        if not checked_tool_path.exists():
            problems.append(
                f"{checked_bundle_label} for tool alias '{alias}' does not exist: {checked_tool_path}"
            )
    return problems


def _docker_mount_preflight(
        *,
        log: AgentLogger,
        proc_workdir: pathlib.Path,
        proc_outdir: pathlib.Path,
        host_workdir: pathlib.Path,
        host_outdir: pathlib.Path,
        proc_bundle_root: pathlib.Path | None,
        host_bundle_root: pathlib.Path | None,
        proc_bundle_storage_dir: pathlib.Path | None,
        host_bundle_storage_dir: pathlib.Path | None,
        raw_tool_module_files: Dict[str, Any],
) -> list[str]:
    problems: list[str] = []

    proc_workdir = _resolved_path(proc_workdir)
    proc_outdir = _resolved_path(proc_outdir)
    host_workdir = _resolved_path(host_workdir)
    host_outdir = _resolved_path(host_outdir)
    proc_bundle_root = _resolved_path(proc_bundle_root) if proc_bundle_root is not None else None
    host_bundle_root = _resolved_path(host_bundle_root) if host_bundle_root is not None else None
    proc_bundle_storage_dir = _resolved_path(proc_bundle_storage_dir) if proc_bundle_storage_dir is not None else None
    host_bundle_storage_dir = _resolved_path(host_bundle_storage_dir) if host_bundle_storage_dir is not None else None

    if not proc_workdir.exists():
        problems.append(f"proc workdir does not exist: {proc_workdir}")
    main_py = proc_workdir / "main.py"
    if not main_py.exists():
        problems.append(f"proc workdir does not contain main.py: {main_py}")
    if not proc_outdir.exists():
        problems.append(f"proc outdir does not exist: {proc_outdir}")
    if proc_bundle_root is not None:
        if not proc_bundle_root.exists():
            problems.append(f"proc bundle root does not exist: {proc_bundle_root}")
        else:
            problems.extend(
                _bundle_tool_mount_checks(
                    tool_module_files=raw_tool_module_files,
                    proc_bundle_root=proc_bundle_root,
                    checked_bundle_root=proc_bundle_root,
                    checked_bundle_label="proc bundle path",
                )
            )
    if proc_bundle_storage_dir is not None and not proc_bundle_storage_dir.exists():
        problems.append(f"proc bundle storage dir does not exist: {proc_bundle_storage_dir}")

    if host_workdir != proc_workdir:
        if _can_preflight_translated_host_path(host_workdir):
            if not host_workdir.exists():
                problems.append(f"translated host workdir does not exist: {host_workdir}")
            host_main_py = host_workdir / "main.py"
            if not host_main_py.exists():
                problems.append(f"translated host workdir does not contain main.py: {host_main_py}")
        else:
            log.log(
                f"[docker.exec] translated host workdir is not locally visible from proc; "
                f"skipping local existence check: {host_workdir}",
                level="INFO",
            )

    if host_outdir != proc_outdir:
        if _can_preflight_translated_host_path(host_outdir):
            if not host_outdir.exists():
                problems.append(f"translated host outdir does not exist: {host_outdir}")
        else:
            log.log(
                f"[docker.exec] translated host outdir is not locally visible from proc; "
                f"skipping local existence check: {host_outdir}",
                level="INFO",
            )

    if host_bundle_root is not None and proc_bundle_root is not None and host_bundle_root != proc_bundle_root:
        if _can_preflight_translated_host_path(host_bundle_root):
            if not host_bundle_root.exists():
                problems.append(f"translated host bundle root does not exist: {host_bundle_root}")
            else:
                problems.extend(
                    _bundle_tool_mount_checks(
                        tool_module_files=raw_tool_module_files,
                        proc_bundle_root=proc_bundle_root,
                        checked_bundle_root=host_bundle_root,
                        checked_bundle_label="translated host bundle path",
                    )
                )
        else:
            log.log(
                f"[docker.exec] translated host bundle root is not locally visible from proc; "
                f"skipping local existence check: {host_bundle_root}",
                level="INFO",
            )
    if (
            host_bundle_storage_dir is not None
            and proc_bundle_storage_dir is not None
            and host_bundle_storage_dir != proc_bundle_storage_dir
    ):
        if _can_preflight_translated_host_path(host_bundle_storage_dir):
            if not host_bundle_storage_dir.exists():
                problems.append(f"translated host bundle storage dir does not exist: {host_bundle_storage_dir}")
        else:
            log.log(
                f"[docker.exec] translated host bundle storage dir is not locally visible from proc; "
                f"skipping local existence check: {host_bundle_storage_dir}",
                level="INFO",
            )
    return problems

def _with_trace_env(extra_env: Dict[str, str] | None) -> Dict[str, str]:
    """The sandbox's explicit env plus the current request trace (KDCUBE_TRACE_*),
    so the sandbox's log lines carry the request id of the turn that ran it."""
    merged = dict(trace_env())
    merged.update(extra_env or {})
    return merged


def _build_docker_argv(
        *,
        image: str,
        host_workdir: pathlib.Path,
        host_outdir: pathlib.Path,
        extra_env: Dict[str, str] | None = None,
        extra_args: list[str] | None = None,
        bundle_root: pathlib.Path | None = None,
        container_bundle_root: str | None = None,
        bundle_id: str | None = None,
        readonly_mounts: list[tuple[pathlib.Path, str]] | None = None,
        rw_mounts: list[tuple[pathlib.Path, str]] | None = None,
        network_mode: str | None = None,
) -> list[str]:
    """
    Build a `docker run` invocation that:
      - mounts host_workdir to /workspace/work
      - mounts host_outdir to /workspace/out
      - sets WORKDIR=/workspace/work, OUTPUT_DIR=/workspace/out
      - passes through extra_env as -e KEY=VAL
      - uses `image` as the container image
    """
    argv: list[str] = ["docker", "run", "--rm"]
    # Required for the generated-code child to create its own network namespace
    # before it drops from root to the executor UID.
    argv += ["--cap-add=SYS_ADMIN"]
    argv += ["--network", network_mode]

    # Optional extra args (e.g. --cpus, --memory) if you ever need them
    if extra_args:
        argv.extend(extra_args)

    # Bind mounts: host workdir/outdir -> /workspace/{work,out} in container
    argv += [
        # root FS read-only, only explicit mounts writable
        "--read-only",

        # main workspace, with two subdirs:
        "-v",
        f"{_path(host_workdir)}:/workspace/work:rw",
        "-v",
        f"{_path(host_outdir)}:/workspace/out:rw",

        # tmpfs for /tmp so Python etc. can still write temp files
        "--tmpfs",
        "/tmp:rw,noexec,nosuid,size=64m",

        # runtime dirs
        "-e",
        "WORKDIR=/workspace/work",
        "-e",
        "OUTPUT_DIR=/workspace/out",
    ]

    # Mount bundle root if provided
    if bundle_root is not None:
        subpath = container_bundle_root or (
            f"{CONTAINER_BUNDLES_ROOT}/{bundle_id}" if bundle_id else CONTAINER_BUNDLES_ROOT
        )
        argv += [
            "-v",
            f"{_path(bundle_root)}:{subpath}:ro",  # ← :ro is important
        ]
    for host_path, container_path in (readonly_mounts or []):
        argv += [
            "-v",
            f"{_path(host_path)}:{container_path}:ro",
        ]
    for host_path, container_path in (rw_mounts or []):
        argv += [
            "-v",
            f"{_path(host_path)}:{container_path}:rw",
        ]

    # Propagate selected host env if you want (keys can be tuned)
    # For now, only pass explicit extra_env to keep it deterministic.
    for k, v in _with_trace_env(extra_env).items():
        # Avoid overriding WORKDIR/OUTPUT_DIR accidentally
        if k in {"WORKDIR", "OUTPUT_DIR"}:
            continue
        argv += ["-e", f"{k}={v}"]

    # Finally the image (command/entrypoint is defined in the Dockerfile)
    argv.append(image)
    return argv


def _build_split_supervisor_argv(
        *,
        image: str,
        name: str,
        socket_volume: str,
        host_workdir: pathlib.Path,
        host_outdir: pathlib.Path,
        host_runtime_outdir: pathlib.Path | None = None,
        host_artifact_outdir: pathlib.Path | None = None,
        extra_env: Dict[str, str],
        extra_args: list[str] | None = None,
        bundle_root: pathlib.Path | None = None,
        container_bundle_root: str | None = None,
        bundle_id: str | None = None,
        readonly_mounts: list[tuple[pathlib.Path, str]] | None = None,
        rw_mounts: list[tuple[pathlib.Path, str]] | None = None,
        network_mode: str | None = None,
        interactive_stdin: bool = False,
) -> list[str]:
    runtime_mount = host_runtime_outdir or host_outdir
    artifact_mount = host_artifact_outdir or host_outdir
    argv: list[str] = [
        "docker", "run", "--rm",
    ]
    if interactive_stdin:
        argv.append("-i")
    argv += [
        "--name", name,
        "--network", network_mode or "host",
        "--read-only",
        "-v", f"{_path(host_workdir)}:/workspace/work:rw",
        "-v", f"{_path(artifact_mount)}:{_ARTIFACT_OUT_CONTAINER}:rw",
        "-v", f"{_path(runtime_mount)}:{_RUNTIME_OUT_CONTAINER}:rw",
        "-v", f"{socket_volume}:/supervisor-socket:rw",
        "--tmpfs", "/tmp:rw,noexec,nosuid,size=128m",
        "-e", "WORKDIR=/workspace/work",
        "-e", f"OUTPUT_DIR={_ARTIFACT_OUT_CONTAINER}",
        "-e", f"{ARTIFACT_OUTPUT_ENV}={_ARTIFACT_OUT_CONTAINER}",
        "-e", f"{RUNTIME_OUTPUT_ENV}={_RUNTIME_OUT_CONTAINER}",
        "-e", "EXEC_CONTAINER_ROLE=supervisor",
        "-e", "SUPERVISOR_SOCKET_PATH=/supervisor-socket/supervisor.sock",
    ]
    if extra_args:
        argv.extend(extra_args)
    if bundle_root is not None:
        subpath = container_bundle_root or (
            f"{CONTAINER_BUNDLES_ROOT}/{bundle_id}" if bundle_id else CONTAINER_BUNDLES_ROOT
        )
        argv += ["-v", f"{_path(bundle_root)}:{subpath}:ro"]
    for host_path, container_path in (readonly_mounts or []):
        argv += ["-v", f"{_path(host_path)}:{container_path}:ro"]
    for host_path, container_path in (rw_mounts or []):
        argv += ["-v", f"{_path(host_path)}:{container_path}:rw"]
    for k, v in _with_trace_env(extra_env).items():
        if k in {"WORKDIR", "OUTPUT_DIR", ARTIFACT_OUTPUT_ENV, RUNTIME_OUTPUT_ENV, "EXEC_CONTAINER_ROLE", "SUPERVISOR_SOCKET_PATH"}:
            continue
        argv += ["-e", f"{k}={v}"]
    argv.append(image)
    return argv


def _build_split_executor_argv(
        *,
        image: str,
        name: str,
        socket_volume: str,
        host_workdir: pathlib.Path,
        host_outdir: pathlib.Path,
        host_artifact_outdir: pathlib.Path | None = None,
        host_logdir: pathlib.Path | None = None,
        extra_env: Dict[str, str],
        timeout_s: int,
) -> list[str]:
    artifact_mount = host_artifact_outdir or host_outdir
    argv: list[str] = [
        "docker", "run", "--rm",
        "--name", name,
        "--network", "none",
        "--cap-drop=ALL",
        "--cap-add=CHOWN",
        "--cap-add=SETUID",
        "--cap-add=SETGID",
        "--cap-add=FOWNER",
        "--cap-add=KILL",
        "--security-opt", "no-new-privileges",
        "--read-only",
        "-v", f"{_path(host_workdir)}:/workspace/work:rw",
        "-v", f"{_path(artifact_mount)}:{_ARTIFACT_OUT_CONTAINER}:rw",
        "-v", f"{socket_volume}:/supervisor-socket:rw",
        "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m",
        "-e", "WORKDIR=/workspace/work",
        "-e", f"OUTPUT_DIR={_ARTIFACT_OUT_CONTAINER}",
        "-e", f"{ARTIFACT_OUTPUT_ENV}={_ARTIFACT_OUT_CONTAINER}",
        "-e", "HOME=/tmp/kdcube-executor/home",
        "-e", f"LOG_DIR={_EXECUTOR_LOG_CONTAINER}",
        "-e", f"EXECUTOR_LOG_DIR={_EXECUTOR_LOG_CONTAINER}",
        "-e", "EXEC_CONTAINER_ROLE=executor",
        "-e", "EXEC_NETWORK_PREISOLATED=1",
        "-e", "SUPERVISOR_SOCKET_PATH=/supervisor-socket/supervisor.sock",
        "-e", "PYTHONDONTWRITEBYTECODE=1",
        "-e", f"PY_CODE_EXEC_TIMEOUT={timeout_s}",
        "-e", "EXEC_BLOCK_AF_ALG=1",
        "-e", "EXEC_REQUIRE_AF_ALG_BLOCK=1",
    ]
    if host_logdir is not None:
        argv += ["-v", f"{_path(host_logdir)}:{_EXECUTOR_LOG_CONTAINER}:rw"]
    for k, v in _with_trace_env(extra_env).items():
        if k in {
            "WORKDIR",
            "OUTPUT_DIR",
            ARTIFACT_OUTPUT_ENV,
            "HOME",
            "LOG_DIR",
            "EXECUTOR_LOG_DIR",
            "EXEC_CONTAINER_ROLE",
            "SUPERVISOR_SOCKET_PATH",
        }:
            continue
        argv += ["-e", f"{k}={v}"]
    argv.append(image)
    return argv


async def _run_py_in_split_docker_prepared(
        *,
        img: str,
        to: int,
        exec_id: str,
        host_workdir: pathlib.Path,
        host_outdir: pathlib.Path,
        base_env: Dict[str, str],
        runtime_globals: Dict[str, Any],
        log: AgentLogger,
        outdir: pathlib.Path,
        bundle_root: pathlib.Path | None,
        container_bundle_root: str | None,
        bundle_dir: str | None,
        readonly_mounts: list[tuple[pathlib.Path, str]],
        rw_mounts: list[tuple[pathlib.Path, str]],
        extra_docker_args: list[str] | None,
        network_mode: str | None,
) -> Dict[str, Any]:
    safe_exec_id = _safe_docker_token(exec_id, fallback="exec")
    unique_suffix = _safe_docker_token(f"{int(time.time() * 1000)}", fallback="run")
    supervisor_name = f"kdcube-supervisor-{safe_exec_id}-{unique_suffix}"[:120]
    executor_name = f"kdcube-executor-{safe_exec_id}-{unique_suffix}"[:120]
    socket_volume = f"kdcube-supervisor-socket-{safe_exec_id}-{unique_suffix}"[:120]
    supervisor_auth_token = secrets.token_urlsafe(32)
    host_runtime_outdir = host_outdir
    host_artifact_outdir = artifact_outdir_for(host_runtime_outdir, create=False)
    host_executor_logdir = host_runtime_outdir / "logs" / "executor"
    host_supervisor_logdir = host_runtime_outdir / "logs" / "supervisor"

    split_bind_source_paths = [
        host_workdir,
        host_outdir,
        host_artifact_outdir,
        host_executor_logdir,
        host_supervisor_logdir,
    ]
    if _can_preflight_translated_host_path(host_workdir):
        await _prepare_split_writable_tree_async(host_workdir)
    else:
        log.log(f"[docker.exec.split] host workdir is not locally visible; skipping chmod: {host_workdir}", level="INFO")
    if _can_preflight_translated_host_path(host_outdir):
        await _prepare_split_writable_tree_async(host_outdir)
    else:
        log.log(f"[docker.exec.split] host outdir is not locally visible; skipping chmod: {host_outdir}", level="INFO")
    for label, path in (
            ("artifact outdir", host_artifact_outdir),
            ("executor logdir", host_executor_logdir),
            ("supervisor logdir", host_supervisor_logdir),
    ):
        if _can_preflight_translated_host_path(path):
            await _prepare_split_writable_tree_async(path)
        else:
            log.log(f"[docker.exec.split] host {label} is not locally visible; skipping chmod: {path}", level="INFO")
    if _is_running_in_docker() and not all(
            _can_preflight_translated_host_path(path)
            for path in split_bind_source_paths
    ):
        ok, summary = await _prepare_split_host_bind_sources_with_docker(
            image=img,
            host_paths=split_bind_source_paths,
            log=log,
        )
        if not ok:
            log.log(f"[docker.exec.split] host bind source preparation failed: {summary}", level="ERROR")
            return {
                "ok": False,
                "returncode": 127,
                "error": "docker_bind_source_prepare_failed",
                "stderr_tail": summary,
                "error_summary": summary.splitlines()[0] if summary else "docker bind source preparation failed",
            }

    volume_rc, volume_out, volume_err = await _docker_control(["docker", "volume", "create", socket_volume])
    if volume_rc != 0:
        summary = (volume_err or volume_out or "docker volume create failed").strip()
        log.log(f"[docker.exec.split] socket volume create failed: {summary}", level="ERROR")
        return {
            "ok": False,
            "returncode": volume_rc,
            "error": "docker_volume_create_failed",
            "stderr_tail": summary,
            "error_summary": summary,
        }

    supervisor_env = dict(base_env)
    supervisor_env["SUPERVISOR_AUTH_TOKEN"] = supervisor_auth_token
    supervisor_env["SUPERVISOR_SOCKET_PATH"] = "/supervisor-socket/supervisor.sock"
    supervisor_env["EXEC_CONTAINER_ROLE"] = "supervisor"
    supervisor_env["EXECUTION_SANDBOX"] = "docker-split-supervisor"
    supervisor_env["HOME"] = "/tmp/kdcube-supervisor/home"
    supervisor_env["LOG_DIR"] = f"{_RUNTIME_OUT_CONTAINER}/logs/supervisor"
    supervisor_env["LOG_FILE_PREFIX"] = "supervisor"
    supervisor_env[ARTIFACT_OUTPUT_ENV] = _ARTIFACT_OUT_CONTAINER
    supervisor_env[RUNTIME_OUTPUT_ENV] = _RUNTIME_OUT_CONTAINER
    supervisor_env["PLAYWRIGHT_BROWSERS_PATH"] = "/opt/ms-playwright"
    supervisor_stdin_payload = _prepare_supervisor_stdin_env(supervisor_env)
    if supervisor_stdin_payload is not None:
        log.log(
            "[docker.exec.split] Supervisor env vars exceed inline arg limit; "
            f"passing oversized vars via stdin bytes={len(supervisor_stdin_payload)}",
            level="INFO",
        )

    exec_runtime_globals = build_executor_runtime_globals(runtime_globals)
    executor_env_keys = {
        "EXECUTION_ID",
        "EXECUTION_MODE",
        "EXEC_NO_UNEXPECTED_EXIT",
        "RESULT_FILENAME",
        "EXEC_MAX_FILE_BYTES",
        "EXEC_MAX_WORKSPACE_DELTA_BYTES",
        "EXEC_MAX_WORKSPACE_BYTES",
        "EXEC_WORKSPACE_MONITOR_INTERVAL_S",
        "EXEC_BLOCK_AF_ALG",
        "EXEC_REQUIRE_AF_ALG_BLOCK",
    }
    executor_env = {
        key: str(base_env[key])
        for key in executor_env_keys
        if key in base_env and base_env[key] not in (None, "")
    }
    executor_env.update(
        {
            "EXECUTION_ID": exec_id,
            "EXECUTION_SANDBOX": "docker-split-executor",
            "SUPERVISOR_AUTH_TOKEN": supervisor_auth_token,
            "SUPERVISOR_SOCKET_PATH": "/supervisor-socket/supervisor.sock",
            "SUPERVISOR_CONNECT_TIMEOUT_S": "10",
            "EXEC_BLOCK_AF_ALG": executor_env.get("EXEC_BLOCK_AF_ALG") or "1",
            "EXEC_REQUIRE_AF_ALG_BLOCK": executor_env.get("EXEC_REQUIRE_AF_ALG_BLOCK") or "1",
            "LOG_DIR": _EXECUTOR_LOG_CONTAINER,
            "EXECUTOR_LOG_DIR": _EXECUTOR_LOG_CONTAINER,
            "LOG_FILE_PREFIX": "executor-entry",
            ARTIFACT_OUTPUT_ENV: _ARTIFACT_OUT_CONTAINER,
            "PLAYWRIGHT_BROWSERS_PATH": "/opt/ms-playwright",
            "RUNTIME_GLOBALS_JSON": json.dumps(exec_runtime_globals, ensure_ascii=False, default=str),
            "RUNTIME_TOOL_MODULES": "[]",
        }
    )

    supervisor_argv = _build_split_supervisor_argv(
        image=img,
        name=supervisor_name,
        socket_volume=socket_volume,
        host_workdir=host_workdir,
        host_outdir=host_outdir,
        host_runtime_outdir=host_runtime_outdir,
        host_artifact_outdir=host_artifact_outdir,
        extra_env=supervisor_env,
        extra_args=extra_docker_args or [],
        bundle_root=bundle_root,
        container_bundle_root=container_bundle_root,
        bundle_id=bundle_dir,
        readonly_mounts=readonly_mounts,
        rw_mounts=rw_mounts,
        network_mode=network_mode or "host",
        interactive_stdin=supervisor_stdin_payload is not None,
    )
    executor_argv = _build_split_executor_argv(
        image=img,
        name=executor_name,
        socket_volume=socket_volume,
        host_workdir=host_workdir,
        host_outdir=host_outdir,
        host_artifact_outdir=host_artifact_outdir,
        host_logdir=host_executor_logdir,
        extra_env=executor_env,
        timeout_s=to,
    )

    log.log(f"[docker.exec.split] Supervisor: {' '.join(_sanitize_docker_argv(supervisor_argv))}")
    log.log(f"[docker.exec.split] Executor: {' '.join(_sanitize_docker_argv(executor_argv))}")

    supervisor_proc: asyncio.subprocess.Process | None = None
    executor_proc: asyncio.subprocess.Process | None = None
    supervisor_out = supervisor_err = executor_out = executor_err = b""
    supervisor_collected = False
    supervisor_start_failed = False
    supervisor_start_rc = 1
    supervisor_start_summary = ""
    timed_out = False

    async def _stop_container(name: str) -> None:
        await _docker_control(["docker", "stop", "-t", "2", name], timeout_s=8)

    async def _write_supervisor_stdin_payload(proc: asyncio.subprocess.Process, payload: bytes) -> None:
        if proc.stdin is None:
            raise RuntimeError("split supervisor stdin pipe was not created")
        proc.stdin.write(payload)
        await proc.stdin.drain()
        proc.stdin.close()
        await proc.stdin.wait_closed()

    try:
        supervisor_proc = await asyncio.create_subprocess_exec(
            *supervisor_argv,
            stdin=asyncio.subprocess.PIPE if supervisor_stdin_payload is not None else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        if supervisor_stdin_payload is not None:
            try:
                await asyncio.wait_for(
                    _write_supervisor_stdin_payload(supervisor_proc, supervisor_stdin_payload),
                    timeout=10,
                )
            except Exception as exc:
                supervisor_start_failed = True
                supervisor_start_summary = f"failed to write supervisor runtime payload to stdin: {exc}"
        await asyncio.sleep(0.25)
        if supervisor_start_failed:
            supervisor_start_rc = supervisor_proc.returncode if supervisor_proc.returncode is not None else 1
        elif supervisor_proc.returncode is not None:
            supervisor_out, supervisor_err = await supervisor_proc.communicate()
            supervisor_collected = True
            supervisor_start_failed = True
            supervisor_start_rc = supervisor_proc.returncode
            supervisor_start_summary = _error_summary_from_text(
                supervisor_err.decode("utf-8", errors="ignore")
                or supervisor_out.decode("utf-8", errors="ignore")
            ) or "split supervisor exited before executor started"
        else:
            executor_proc = await asyncio.create_subprocess_exec(
                *executor_argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                executor_out, executor_err = await asyncio.wait_for(executor_proc.communicate(), timeout=to)
            except asyncio.TimeoutError:
                timed_out = True
                await _stop_container(executor_name)
                executor_out, executor_err = await executor_proc.communicate()
    except asyncio.CancelledError:
        if executor_proc is not None:
            await _stop_container(executor_name)
        if supervisor_proc is not None:
            await _stop_container(supervisor_name)
        raise
    finally:
        if supervisor_proc is not None:
            if not supervisor_collected:
                await _stop_container(supervisor_name)
                try:
                    supervisor_out, supervisor_err = await asyncio.wait_for(supervisor_proc.communicate(), timeout=5)
                except asyncio.TimeoutError:
                    try:
                        supervisor_proc.kill()
                    except ProcessLookupError:
                        pass
                    supervisor_out, supervisor_err = await supervisor_proc.communicate()
        await _docker_control(["docker", "volume", "rm", "-f", socket_volume], timeout_s=10)

    log_dir = outdir / "logs"
    stderr_tail = ""
    error_summary = ""
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        ts = _dt.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        header = f"\n===== EXECUTION {exec_id} START {ts} =====\n".encode("utf-8")
        with open(log_dir / "docker.out.log", "ab") as f:
            f.write(header)
            for label, payload in (
                (b"[split supervisor stdout]\n", supervisor_out),
                (b"[split executor stdout]\n", executor_out),
            ):
                if payload:
                    f.write(label)
                    f.write(payload)
                    if not payload.endswith(b"\n"):
                        f.write(b"\n")
        with open(log_dir / "docker.err.log", "ab") as f:
            f.write(header)
            for label, payload in (
                (b"[split supervisor stderr]\n", supervisor_err),
                (b"[split executor stderr]\n", executor_err),
            ):
                if payload:
                    f.write(label)
                    f.write(payload)
                    if not payload.endswith(b"\n"):
                        f.write(b"\n")
    except Exception:
        pass

    docker_err_text = "\n".join(
        part.decode("utf-8", errors="ignore")
        for part in (supervisor_err, executor_err)
        if part
    )
    stderr_tail = docker_err_text[-4000:] if docker_err_text else ""
    runtime_tail = _read_tail_any(
        [
            log_dir / "executor" / "runtime.err.log",
            log_dir / "runtime.err.log",
        ],
        max_chars=4000,
    )
    user_tail = _read_tail_any(
        [
            log_dir / "executor" / "user.log",
            log_dir / "user.log",
        ],
        max_chars=4000,
    )
    stderr_tail = _append_unique_text(stderr_tail, runtime_tail)
    stderr_tail = _append_unique_text(stderr_tail, user_tail)
    error_summary = _error_summary_from_text(stderr_tail)

    if supervisor_start_failed:
        log.log(f"[docker.exec.split] Supervisor failed before executor start: {supervisor_start_summary}", level="ERROR")
        return {
            "ok": False,
            "returncode": supervisor_start_rc,
            "error": "split_supervisor_start_failed",
            "stderr_tail": stderr_tail,
            "error_summary": supervisor_start_summary or error_summary,
        }

    if timed_out:
        log.log(f"[docker.exec.split] Timeout after {to}s", level="ERROR")
        return {
            "ok": False,
            "returncode": 124,
            "error": "timeout",
            "seconds": to,
            "stderr_tail": stderr_tail,
            "error_summary": error_summary or f"Timeout after {to}s",
        }

    rc = executor_proc.returncode if executor_proc is not None else 1
    ok = rc == 0
    if not ok:
        log.log(f"[docker.exec.split] Executor exited with {rc}", level="ERROR")
        if error_summary:
            log.log(f"[docker.exec.split] stderr summary: {error_summary}", level="ERROR")
        elif stderr_tail:
            log.log(f"[docker.exec.split] stderr tail: {stderr_tail[-1000:]}", level="ERROR")

    return {
        "ok": ok,
        "returncode": rc,
        "stderr_tail": stderr_tail,
        "error_summary": error_summary,
    }

async def run_py_in_docker(
        *,
        workdir: pathlib.Path,
        outdir: pathlib.Path,
        runtime_globals: Dict[str, Any],
        tool_module_names: list[str],
        logger: Optional[AgentLogger] = None,
        image: Optional[str] = None,
        timeout_s: Optional[int] = None,
        extra_env: Optional[Dict[str, str]] = None,
        bundle_root: Optional[pathlib.Path] = None,
        extra_docker_args: Optional[list[str]] = None,
        network_mode: Optional[str] = None,
        container_strategy: Optional[str] = None,
) -> Dict[str, Any]:
    """
    High-level helper used by iso_runtime / ReAct execution:

    - `workdir` & `outdir` are host paths that you already prepared
      (main.py, etc.). They will be bind-mounted into the container.
    - `runtime_globals` is exactly the dict you currently pass as `globals`
      to _InProcessRuntime.execute_py_code:
        { "CONTRACT": ..., "COMM_SPEC": ..., "PORTABLE_SPEC_JSON": ...,
          "TOOL_ALIAS_MAP": ..., "TOOL_MODULE_FILES": ..., ... }
    - `tool_module_names` is the list of tool module names
      (e.g. from ToolSubsystem.tool_modules_tuple_list(): [name for name, _ in ...])

    Inside the container, the entrypoint will:
      - read RUNTIME_GLOBALS_JSON & RUNTIME_TOOL_MODULES from env
      - call iso_runtime.run_py_code() which recreates the previous behavior
        (header injection, bootstrap, writing result.json, runtime logs, etc.)
    """
    log = logger or AgentLogger("docker.exec")
    settings = get_settings()

    exec_runtime_raw = runtime_globals.get("EXEC_RUNTIME_CONFIG") if isinstance(runtime_globals, dict) else {}
    exec_runtime_cfg = resolve_exec_runtime_profile(
        runtime=exec_runtime_raw if isinstance(exec_runtime_raw, dict) else {}
    )
    base_env = build_external_runtime_base_env(
        os.environ,
        settings=settings,
        bundle_id=active_bundle_id_from_runtime_globals(runtime_globals),
        descriptor_payload_scope=descriptor_payload_scope_from_runtime_config(
            exec_runtime_cfg if isinstance(exec_runtime_cfg, dict) else {}
        ),
        user_id=active_user_id_from_runtime_globals(runtime_globals),
    )
    # Add any extra_env passed in
    if extra_env:
        base_env.update(extra_env)

    # Mark executor Redis clients for easy attribution in CLIENT LIST
    base_env.setdefault("REDIS_CLIENT_NAME", "exec")

    redis_url = base_env.get("REDIS_URL") or settings.REDIS_URL
    resolved_redis_url = _resolve_redis_url_for_container(redis_url, logger=log)
    base_env["REDIS_URL"] = resolved_redis_url

    # Auto-detect cloud environment and get credentials if needed
    check_and_apply_cloud_environment(base_env, log)

    workdir = workdir.resolve()
    outdir = outdir.resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    outdir.mkdir(parents=True, exist_ok=True)
    raw_tool_module_files = dict(runtime_globals.get("TOOL_MODULE_FILES") or {})
    proc_bundle_root: pathlib.Path | None = bundle_root.resolve() if bundle_root is not None else None
    proc_bundle_storage_dir_raw = runtime_globals.get("BUNDLE_STORAGE_DIR")
    original_proc_bundle_storage_dir = None
    proc_bundle_storage_dir = None
    if isinstance(proc_bundle_storage_dir_raw, str) and proc_bundle_storage_dir_raw.strip():
        original_proc_bundle_storage_dir = pathlib.Path(proc_bundle_storage_dir_raw).resolve()
        proc_bundle_storage_dir = _private_mount_path(
            original_proc_bundle_storage_dir,
            _SUPERVISOR_PRIVATE_BUNDLE_STORAGE_ROOT,
        )
    storage_uri = _extract_accounting_storage_uri(runtime_globals, base_env)
    proc_kdcube_storage_dir = None
    host_kdcube_storage_dir = None
    local_storage_mount = _resolve_local_storage_mount(storage_uri)
    if local_storage_mount is not None:
        original_proc_kdcube_storage_dir, host_kdcube_storage_dir = local_storage_mount
        proc_kdcube_storage_dir = _private_mount_path(
            original_proc_kdcube_storage_dir,
            _SUPERVISOR_PRIVATE_KDCUBE_STORAGE_ROOT,
        )
        try:
            host_kdcube_storage_dir.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass

    exec_id = (extra_env or {}).get("EXECUTION_ID") or runtime_globals.get("EXECUTION_ID") or runtime_globals.get("RESULT_FILENAME")
    if not exec_id:
        exec_id = new_exec_id()
    base_env["EXECUTION_ID"] = exec_id

    # This will be the *directory name* under /bundles in the container
    bundle_dir: Optional[str] = None

    bundle_spec = dict(runtime_globals.get("BUNDLE_SPEC") or {})
    if bundle_root is not None:
        bundle_root = bundle_root.resolve()
        module_name = bundle_spec.get("module") or ""
        module_first_segment = module_name.split(".", 1)[0] if module_name else None

        # Use the actual bundle identifier/path name for the mounted container directory.
        # Using module="entrypoint" here produces misleading paths like /bundles/entrypoint/...
        bundle_dir = bundle_spec.get("id") or bundle_root.name or module_first_segment
    elif bundle_spec:
        module_name = bundle_spec.get("module") or ""
        module_first_segment = module_name.split(".", 1)[0] if module_name else None
        bundle_dir = bundle_spec.get("id") or module_first_segment

    container_bundle_root = (
        str((_SUPERVISOR_PRIVATE_BUNDLES_ROOT / bundle_dir).resolve())
        if bundle_dir
        else None
    )
    runtime_globals = prepare_external_runtime_globals(
        runtime_globals,
        host_bundle_root=bundle_root,
        bundle_root=container_bundle_root,
        bundle_dir=bundle_dir,
        bundle_id=(bundle_spec.get("id") if isinstance(bundle_spec, dict) else None) or bundle_dir,
    )
    if proc_bundle_storage_dir is not None:
        base_env["BUNDLE_STORAGE_DIR"] = str(proc_bundle_storage_dir)
    if proc_kdcube_storage_dir is not None:
        rewritten_storage_uri = f"file://{proc_kdcube_storage_dir}"
        base_env["KDCUBE_STORAGE_PATH"] = rewritten_storage_uri
        runtime_globals = _rewrite_portable_spec_storage_uri(runtime_globals, rewritten_storage_uri)
    base_env = build_external_exec_env(
        base_env=base_env,
        runtime_globals=runtime_globals,
        tool_module_names=tool_module_names,
        exec_id=exec_id,
        sandbox=base_env.get("EXECUTION_SANDBOX") or "docker",
        log_file_prefix="supervisor",
        bundle_root=container_bundle_root,
        bundle_id=bundle_dir,
    )

    img = image or _DEFAULT_IMAGE
    to = timeout_s or _DEFAULT_TIMEOUT_S
    try:
        trusted_network_mode = _resolve_trusted_network_mode(network_mode)
    except ValueError:
        log.log(
            "[docker.exec] descriptor network mode 'auto' requires the current "
            "processor container identity",
            level="ERROR",
        )
        return {
            "ok": False,
            "returncode": 127,
            "error": "docker_network_mode_unavailable",
            "stderr_tail": "trusted Docker runtime network is unavailable",
            "error_summary": "trusted Docker runtime network is unavailable",
        }

    # Translate paths for Docker-in-Docker
    host_workdir = _translate_container_path_to_host(workdir)
    host_outdir = _translate_container_path_to_host(outdir)
    host_bundle_storage_dir = None

    if bundle_root is not None:
        bundle_root = _translate_container_path_to_host(bundle_root)
    if original_proc_bundle_storage_dir is not None:
        host_bundle_storage_dir = _translate_container_path_to_host(original_proc_bundle_storage_dir)

    if _is_running_in_docker():
        log.log(f"[docker.exec] Running in Docker-in-Docker mode", level="INFO")
        _log_path_translation_context(log)
    log.log(f"[docker.exec] Container paths: workdir={workdir}, outdir={outdir}")
    log.log(f"[docker.exec] Host paths: workdir={host_workdir}, outdir={host_outdir}")
    if proc_bundle_root is not None:
        log.log(f"[docker.exec] Bundle paths: container={proc_bundle_root}, host={bundle_root}", level="INFO")
    if original_proc_bundle_storage_dir is not None:
        log.log(
            f"[docker.exec] Bundle storage paths: proc={original_proc_bundle_storage_dir}, "
            f"exec={proc_bundle_storage_dir}, host={host_bundle_storage_dir}",
            level="INFO",
        )
    if proc_kdcube_storage_dir is not None and host_kdcube_storage_dir is not None:
        log.log(
            f"[docker.exec] KDCUBE storage paths: container={proc_kdcube_storage_dir}, host={host_kdcube_storage_dir}",
            level="INFO",
        )

    preflight_problems = _docker_mount_preflight(
        log=log,
        proc_workdir=workdir,
        proc_outdir=outdir,
        host_workdir=host_workdir,
        host_outdir=host_outdir,
        proc_bundle_root=proc_bundle_root,
        host_bundle_root=bundle_root,
        proc_bundle_storage_dir=original_proc_bundle_storage_dir,
        host_bundle_storage_dir=host_bundle_storage_dir,
        raw_tool_module_files=raw_tool_module_files,
    )
    if preflight_problems:
        message = "; ".join(preflight_problems)
        log.log(f"[docker.exec] mount preflight failed: {message}", level="ERROR")
        return {
            "ok": False,
            "returncode": 127,
            "error": f"host_mount_error: {message}",
            "stderr_tail": "\n".join(preflight_problems),
            "error_summary": preflight_problems[0],
        }

    readonly_mounts = [
        (host_bundle_storage_dir, str(proc_bundle_storage_dir))
        for host_bundle_storage_dir, proc_bundle_storage_dir in (
            (host_bundle_storage_dir, proc_bundle_storage_dir),
        )
        if host_bundle_storage_dir is not None and proc_bundle_storage_dir is not None
    ]
    rw_mounts = [
        (host_kdcube_storage_dir, str(proc_kdcube_storage_dir))
        for host_kdcube_storage_dir, proc_kdcube_storage_dir in (
            (host_kdcube_storage_dir, proc_kdcube_storage_dir),
        )
        if host_kdcube_storage_dir is not None and proc_kdcube_storage_dir is not None
    ]

    if _is_split_container_strategy(container_strategy):
        log.log("[docker.exec] using split container strategy", level="INFO")
        # In Docker-in-Docker deployments the translated host path can be a host-only
        # absolute path that is not visible from inside chat-proc. The proc-visible
        # /exec-workspace mount is still the same backing tree, so create writable
        # bind-source directories before the host Docker daemon sees them.
        await _prepare_split_writable_tree_async(workdir)
        await _prepare_split_writable_tree_async(outdir)
        await _prepare_split_writable_tree_async(artifact_outdir_for(outdir, create=False))
        await _prepare_split_writable_tree_async(outdir / "logs" / "executor")
        await _prepare_split_writable_tree_async(outdir / "logs" / "supervisor")
        return await _run_py_in_split_docker_prepared(
            img=img,
            to=to,
            exec_id=exec_id,
            host_workdir=host_workdir,
            host_outdir=host_outdir,
            base_env=base_env,
            runtime_globals=runtime_globals,
            log=log,
            outdir=outdir,
            bundle_root=bundle_root,
            container_bundle_root=container_bundle_root,
            bundle_dir=bundle_dir,
            readonly_mounts=readonly_mounts,
            rw_mounts=rw_mounts,
            extra_docker_args=extra_docker_args or [],
            network_mode=trusted_network_mode,
        )

    argv = _build_docker_argv(
        image=img,
        host_workdir=host_workdir,
        host_outdir=host_outdir,
        extra_env=base_env,
        extra_args=extra_docker_args or [],
        bundle_root=bundle_root,
        container_bundle_root=container_bundle_root,
        bundle_id=bundle_dir,
        readonly_mounts=readonly_mounts,
        rw_mounts=rw_mounts,
        network_mode=trusted_network_mode,
    )

    log.log(f"[docker.exec] Running: {' '.join(_sanitize_docker_argv(argv))}")

    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    out: bytes = b""
    err: bytes = b""
    timed_out = False
    stderr_tail = ""
    error_summary = ""

    async def _terminate_proc_for_shutdown() -> tuple[bytes, bytes]:
        try:
            proc.terminate()
        except ProcessLookupError:
            return b"", b""
        try:
            return await asyncio.wait_for(proc.communicate(), timeout=5)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            return await proc.communicate()

    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=to)
    except asyncio.CancelledError:
        log.log("[docker.exec] Cancelled while waiting for container; terminating child process", level="WARNING")
        out2, err2 = await _terminate_proc_for_shutdown()
        out += out2
        err += err2
        raise
    except asyncio.TimeoutError:
        timed_out = True
        out2, err2 = await _terminate_proc_for_shutdown()
        out += out2
        err += err2

    # Persist Docker-level stdout/err under logs/
    try:
        log_dir = outdir / "logs"
        out_path = log_dir / "docker.out.log"
        err_path = log_dir / "docker.err.log"
        log_dir.mkdir(parents=True, exist_ok=True)
        ts = _dt.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        header = f"\n===== EXECUTION {exec_id} START {ts} =====\n".encode("utf-8")
        with open(out_path, "ab") as f:
            f.write(header)
            if out:
                f.write(out)
                if not out.endswith(b"\n"):
                    f.write(b"\n")
        with open(err_path, "ab") as f:
            f.write(header)
            if err:
                f.write(err)
                if not err.endswith(b"\n"):
                    f.write(b"\n")
        if timed_out or proc.returncode != 0:
            reason = "timeout" if timed_out else f"returncode={proc.returncode}"
            err_txt = err.decode("utf-8", errors="ignore")
            tail = err_txt[-4000:] if err_txt else ""
            stderr_tail = tail
            if err_txt:
                for line in err_txt.splitlines():
                    if (
                            re.search(r"\b\w+Error\b", line)
                            or "Exception" in line
                    ):
                        error_summary = line.strip()
                        break
            if timed_out and not error_summary:
                error_summary = f"Timeout after {to}s"
            if error_summary:
                diag = f"[docker] ERROR: {error_summary}\n".encode("utf-8")
                with open(err_path, "ab") as f:
                    f.write(diag)
    except Exception:
        # Best-effort only
        pass

    if timed_out or proc.returncode != 0:
        log_dir = outdir / "logs"
        runtime_tail = _read_tail(log_dir / "runtime.err.log", max_chars=4000)
        user_tail = _read_tail(log_dir / "user.log", max_chars=4000)
        stderr_tail = _append_unique_text(stderr_tail, runtime_tail)
        stderr_tail = _append_unique_text(stderr_tail, user_tail)
        if not error_summary:
            error_summary = _error_summary_from_text(stderr_tail)

    if timed_out:
        log.log(f"[docker.exec] Timeout after {to}s", level="ERROR")
        return {
            "ok": False,
            "returncode": 124,
            "error": "timeout",
            "seconds": to,
            "stderr_tail": stderr_tail,
            "error_summary": error_summary or f"Timeout after {to}s",
        }

    rc = proc.returncode
    ok = (rc == 0)
    if not ok:
        log.log(f"[docker.exec] Container exited with {rc}", level="ERROR")
        if error_summary:
            log.log(f"[docker.exec] stderr summary: {error_summary}", level="ERROR")
        elif stderr_tail:
            log.log(f"[docker.exec] stderr tail: {stderr_tail[-1000:]}", level="ERROR")

    return {
        "ok": ok,
        "returncode": rc,
        "stderr_tail": stderr_tail,
        "error_summary": error_summary,
    }
