# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Elena Viter

from __future__ import annotations

import pathlib
import json
import os
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional

from kdcube_ai_app.infra.service_hub.inventory import AgentLogger


@dataclass
class ExternalExecRequest:
    workdir: pathlib.Path
    outdir: pathlib.Path
    runtime_globals: Dict[str, Any]
    tool_module_names: List[str]
    timeout_s: int
    bundle_root: Optional[pathlib.Path] = None
    extra_env: Optional[Dict[str, str]] = None


@dataclass
class ExternalExecResult:
    ok: bool
    returncode: int
    error: Optional[str] = None
    seconds: Optional[float] = None


class ExternalRuntime:
    """Base interface for distributed execution runtimes."""

    async def run(self, request: ExternalExecRequest, *, logger: Optional[AgentLogger] = None) -> ExternalExecResult:
        raise NotImplementedError


def is_isolated_exec_process(env: Optional[Mapping[str, str]] = None) -> bool:
    """
    Best-effort detection for code already running inside an isolated exec process.

    We key primarily off RUNTIME_GLOBALS_JSON because it is injected into actual
    exec children (local, Docker, Fargate) but is not normally present for
    in-memory tool calls in the main proc runtime.
    """
    environ = env or os.environ
    runtime_globals = str(environ.get("RUNTIME_GLOBALS_JSON") or "").strip()
    if not runtime_globals:
        return False
    if str(environ.get("OUTPUT_DIR") or "").strip() and str(environ.get("WORKDIR") or "").strip():
        return True
    if str(environ.get("EXECUTION_ID") or "").strip():
        return True
    if str(environ.get("EXECUTION_SANDBOX") or "").strip():
        return True
    return True


def payload_size_bytes(payload: Any) -> int:
    return len(json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8"))


def summarize_mapping_sizes(
    payload: Mapping[str, Any],
    *,
    top_n: int = 8,
) -> List[tuple[str, int]]:
    sized: list[tuple[str, int]] = []
    for key, value in payload.items():
        sized.append((str(key), payload_size_bytes(value)))
    sized.sort(key=lambda item: item[1], reverse=True)
    return sized[:top_n]


def format_size_summary(
    payload: Mapping[str, Any],
    *,
    top_n: int = 8,
) -> str:
    parts = [f"{key}={size}" for key, size in summarize_mapping_sizes(payload, top_n=top_n)]
    return ", ".join(parts) if parts else "<empty>"


def active_bundle_id_from_runtime_globals(runtime_globals: Mapping[str, Any] | None) -> Optional[str]:
    rg = runtime_globals or {}
    bundle_spec = rg.get("BUNDLE_SPEC")
    candidates: list[Any] = []
    if isinstance(bundle_spec, Mapping):
        candidates.append(bundle_spec.get("id"))
    exec_context = rg.get("EXEC_CONTEXT")
    if isinstance(exec_context, Mapping):
        candidates.append(exec_context.get("bundle_id"))
    candidates.append(rg.get("BUNDLE_ID"))
    for candidate in candidates:
        text = str(candidate or "").strip()
        if text:
            return text
    return None


def active_user_id_from_runtime_globals(runtime_globals: Mapping[str, Any] | None) -> Optional[str]:
    """The user a run belongs to, from its execution context. Only this user's folder-stored secret
    records reach the isolated runtime; ``None`` sends none."""
    exec_context = (runtime_globals or {}).get("EXEC_CONTEXT")
    if isinstance(exec_context, Mapping):
        text = str(exec_context.get("user_id") or "").strip()
        if text:
            return text
    return None


def descriptor_payload_scope_from_runtime_config(cfg: Mapping[str, Any] | None) -> Optional[str]:
    data = cfg or {}
    for key in (
        "descriptor_payload_scope",
        "descriptor_scope",
        "bundle_descriptor_scope",
        "runtime_descriptor_payload_scope",
    ):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    for key in ("descriptor_payload", "descriptor_payloads", "descriptors"):
        block = data.get(key)
        if isinstance(block, Mapping):
            value = block.get("scope") or block.get("payload_scope") or block.get("filter_scope")
            if isinstance(value, str) and value.strip():
                return value.strip()
    for key in ("filter_bundle_descriptors", "filter_bundle_descriptor_payloads"):
        if data.get(key) is True:
            return "active_bundle"
    return None


def build_external_exec_env(
    *,
    base_env: Dict[str, Any],
    runtime_globals: Dict[str, Any] | None,
    tool_module_names: List[str] | None,
    exec_id: str,
    sandbox: str,
    log_file_prefix: str = "supervisor",
    bundle_root: Optional[str] = None,
    bundle_id: Optional[str] = None,
    include_runtime_payload: bool = True,
    extra_runtime_env: Optional[Dict[str, str]] = None,
) -> Dict[str, str]:
    env = {str(k): str(v) for k, v in (base_env or {}).items()}
    env.update(
        {
            "WORKDIR": "/workspace/work",
            "OUTPUT_DIR": "/workspace/out",
            "LOG_DIR": "/tmp/kdcube-supervisor/logs",
            "EXECUTOR_LOG_DIR": "/workspace/out/logs",
            "LOG_FILE_PREFIX": log_file_prefix,
            "EXECUTION_ID": str(exec_id),
            "EXECUTION_SANDBOX": sandbox,
            "SUPERVISOR_SOCKET_PATH": str(env.get("SUPERVISOR_SOCKET_PATH") or "/tmp/supervisor.sock"),
        }
    )
    if include_runtime_payload:
        env["RUNTIME_GLOBALS_JSON"] = json.dumps(runtime_globals or {}, ensure_ascii=False, default=str)
        env["RUNTIME_TOOL_MODULES"] = json.dumps(tool_module_names or [], ensure_ascii=False)
    if extra_runtime_env:
        env.update({str(k): str(v) for k, v in extra_runtime_env.items() if v is not None})
    if bundle_root:
        env["BUNDLE_ROOT"] = bundle_root
        env["EXEC_BUNDLE_ROOT"] = bundle_root
    if bundle_id:
        env["BUNDLE_ID"] = bundle_id
    return env
