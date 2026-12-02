# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Elena Viter

# kdcube_ai_app/apps/chat/sdk/runtime/isolated/py_code_exec.py

import pathlib, os, json
from typing import Optional, Dict, Any

from kdcube_ai_app.apps.chat.sdk.runtime.iso_runtime import _fix_json_bools, _validate_and_report_fstring_issues, \
    _build_iso_injected_header, _inject_header_after_future, _run_subprocess, _build_iso_injected_header_step_artifacts
from kdcube_ai_app.infra.service_hub.inventory import AgentLogger


def _prepare_workspace_for_executor(
        output_dir: pathlib.Path,
        executor_uid: int = 1001,
        executor_gid: Optional[int] = None,
        logger: Optional[AgentLogger] = None,
        include_logs: bool = True,
) -> None:
    """
    Ensure output directories are writable by executor user.
    Must be called BEFORE _run_subprocess drops privileges.

    This runs while we're still privileged (root in Docker, or regular user on host).
    """
    import subprocess

    log = logger or AgentLogger("workspace_prep")

    logs_dir = output_dir / "logs" if include_logs else None
    if logs_dir is not None:
        logs_dir.mkdir(parents=True, exist_ok=True)

    # Try to chown to executor user (requires root). Keep group as chat's GID for shared writes.
    try:
        if executor_gid is None:
            executor_gid = int(os.environ.get("EXECUTOR_GID", "1000"))
        subprocess.run(
            ["chown", "-R", f"{executor_uid}:{executor_gid}", str(output_dir)],
            check=True,
            capture_output=True,
            timeout=5
        )
        log.log(
            f"[workspace_prep] Set ownership of {output_dir} to UID {executor_uid} GID {executor_gid}",
            level="INFO"
        )
        # Ensure shared workspace remains writable across containers/users
        try:
            subprocess.run(
                ["chmod", "-R", "g+rwX", str(output_dir)],
                check=True,
                capture_output=True,
                timeout=5,
            )
            os.chmod(output_dir, 0o777)
            if logs_dir is not None:
                os.chmod(logs_dir, 0o777)
        except Exception as chmod_err:
            log.log(
                f"[workspace_prep] chmod after chown failed: {chmod_err}",
                level="WARNING"
            )
    except subprocess.CalledProcessError as e:
        # Not root - try fallback (chmod)
        log.log(
            f"[workspace_prep] chown failed (not root?): {e.stderr.decode()}. "
            f"Falling back to chmod.",
            level="WARNING"
        )
        try:
            try:
                subprocess.run(
                    ["chmod", "-R", "g+rwX", str(output_dir)],
                    check=True,
                    capture_output=True,
                    timeout=5,
                )
            except Exception:
                pass
            os.chmod(output_dir, 0o777)
            if logs_dir is not None:
                os.chmod(logs_dir, 0o777)
            log.log(
                f"[workspace_prep] Made {output_dir} world-writable (fallback)",
                level="WARNING"
            )
        except Exception as chmod_err:
            log.log(
                f"[workspace_prep] Failed to fix permissions: {chmod_err}. "
                f"Executor may fail to write logs!",
                level="ERROR"
            )
    except FileNotFoundError:
        # chown command not available (unlikely in Docker)
        log.log(
            "[workspace_prep] chown command not found. Using chmod fallback.",
            level="WARNING"
        )
        try:
            os.chmod(output_dir, 0o777)
            if logs_dir is not None:
                os.chmod(logs_dir, 0o777)
        except Exception as chmod_err:
            log.log(
                f"[workspace_prep] chmod fallback failed: {chmod_err}",
                level="ERROR"
            )
    except subprocess.TimeoutExpired:
        log.log(
            "[workspace_prep] chown timed out",
            level="ERROR"
        )
    except Exception as e:
        log.log(
            f"[workspace_prep] Unexpected error: {e}",
            level="ERROR"
        )

# --- Docker entry runtime: run_py_code --------------------------------------

async def run_py_code(
        *,
        workdir: pathlib.Path,
        output_dir: pathlib.Path,
        globals: Dict[str, Any] | None = None,
        logger: Optional[AgentLogger] = None,
        timeout_s: int = 600,
) -> Dict[str, Any]:
    """
    Execute workdir/main.py *inside the current container*.

    This is intended to be called from the py-code-exec Docker entrypoint:
      - WORKDIR / OUTPUT_DIR are container paths (/workspace, /output)
      - RUNTIME_GLOBALS_JSON and RUNTIME_TOOL_MODULES have been provided via env

    It mirrors the behavior of _InProcessRuntime.execute_py_code, but:
      - assumes we are already in an isolated Docker container
      - runs generated code as a no-network UID-dropped child process
      - writes runtime.out.log / runtime.err.log into OUTPUT_DIR
    """
    log = logger or AgentLogger("py_code_exec")

    workdir = workdir.resolve()
    output_dir = output_dir.resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)

    executor_uid = int(os.environ.get("EXECUTOR_UID", "1001"))
    executor_gid = int(os.environ.get("EXECUTOR_GID", "1000"))
    _prepare_workspace_for_executor(workdir, executor_uid=executor_uid, executor_gid=executor_gid, logger=log, include_logs=False)
    _prepare_workspace_for_executor(output_dir, executor_uid=executor_uid, executor_gid=executor_gid, logger=log, include_logs=False)

    main_path = workdir / "main.py"
    if not main_path.exists():
        raise FileNotFoundError(f"main.py not found in workdir: {workdir}")

    # --- Read & transform main.py (JSON bool fix + f-string lint + header injection) ---
    src = main_path.read_text(encoding="utf-8")
    src = _fix_json_bools(src)
    src = _validate_and_report_fstring_issues(src, workdir)

    # ⚠️ DO NOT leak full os.environ into untrusted code.
    # Start from an empty env and selectively copy safe variables.
    base_env = os.environ
    child_env: dict[str, str] = {}

    # Minimal runtime stuff the interpreter actually needs
    SAFE_KEYS = {
        "PATH",
        "PYTHONPATH",      # so imports from /opt/app etc. continue to work
        "LANG",
        "LC_ALL",
        "TZ",
        "PYTHONUNBUFFERED",
        # if you care about consistent home expansion in user code:
        "HOME",
        # custom socket path, so executor can reach supervisor:
        "SUPERVISOR_SOCKET_PATH",
        "SUPERVISOR_AUTH_TOKEN",
        # Logging configuration (ADDED)
        "LOG_DIR",
        "LOG_LEVEL",
        "LOG_FORMAT",
        "LOG_MAX_MB",
        "LOG_BACKUP_COUNT",
        "RESULT_FILENAME",
        "EXECUTION_ID",
        "EXECUTION_SANDBOX",
        "EXEC_USER_LOG_MODE",
        "EXECUTION_MODE",
        "EXEC_NO_UNEXPECTED_EXIT",
        "EXEC_MAX_FILE_BYTES",
        "EXEC_MAX_WORKSPACE_DELTA_BYTES",
        "EXEC_MAX_WORKSPACE_BYTES",
        "EXEC_WORKSPACE_MONITOR_INTERVAL_S",
        "EXEC_BLOCK_AF_ALG",
        "EXEC_REQUIRE_AF_ALG_BLOCK",
        "PLAYWRIGHT_BROWSERS_PATH",
        "SSL_CERT_DIR",
        "SSL_CERT_FILE",
        "REQUESTS_CA_BUNDLE",
    }
    for k in SAFE_KEYS:
        v = base_env.get(k)
        if v is not None:
            child_env[k] = v
    # The request trace (KDCUBE_TRACE_*: request, user, session, conversation,
    # turn, task ids) so the executor's log lines join the turn's trace.
    for k, v in base_env.items():
        if k.startswith("KDCUBE_TRACE_"):
            child_env[k] = v

    g = globals or {}

    # ❌ IMPORTANT: do NOT propagate PORTABLE_SPEC into executor
    # (we already used it in the supervisor, and py_code_exec_entry
    # should have popped it from runtime_globals before calling run_py_code).
    # So: no PORTABLE_SPEC, no env_passthrough, no secrets here.

    # Build globals prelude (simple assignments injected into header)
    globals_src = ""
    for k, v in g.items():
        if k and k != "__name__":
            globals_src += f"\n{k} = {repr(v)}\n"

    # Executor code must not import bundle tool modules directly.
    # It only talks to the privileged supervisor through agent_io_tools.
    imports_src = ""
    alias_map = (g.get("TOOL_ALIAS_MAP") or {}) if g else {}

    mode = child_env.get("EXECUTION_MODE") or "STANDALONE"
    if mode == "STANDALONE":
        injected_header = _build_iso_injected_header(globals_src=globals_src, imports_src=imports_src)
    else:
        injected_header = _build_iso_injected_header_step_artifacts(globals_src=globals_src, imports_src=imports_src)

    src = _inject_header_after_future(src, injected_header)
    main_path.write_text(src, encoding="utf-8")

    # OUTPUT_DIR remains the user-visible artifact/data root.
    child_env["OUTPUT_DIR"] = str(output_dir)
    child_env["WORKDIR"] = str(workdir)
    child_env["AGENT_IO_CONTEXT"] = "limited"
    executor_private_root = pathlib.Path(
        child_env.get("EXECUTOR_PRIVATE_ROOT")
        or (output_dir / "_runtime_tmp" / "executor")
    )
    executor_tmp_dir = executor_private_root / "tmp"
    executor_log_dir = pathlib.Path(child_env.get("EXECUTOR_LOG_DIR") or child_env.get("LOG_DIR") or (output_dir / "logs"))
    executor_home = pathlib.Path(child_env.get("HOME") or (executor_private_root / "home"))
    executor_cache = executor_private_root / "cache"
    executor_config = executor_private_root / "config"
    mpl_cache_dir = executor_private_root / "mplconfig"
    font_cache_dir = executor_private_root / "fontconfig"
    for private_dir in (executor_log_dir, executor_tmp_dir, executor_home, executor_cache, executor_config, mpl_cache_dir, font_cache_dir):
        private_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chown(private_dir, executor_uid, executor_gid)
        except Exception:
            pass
        try:
            os.chmod(private_dir, 0o777)
        except Exception:
            pass
    child_env["HOME"] = str(executor_home)
    child_env["LOG_DIR"] = str(executor_log_dir)
    child_env["LOG_FILE_PREFIX"] = "executor"
    child_env["TMPDIR"] = str(executor_tmp_dir)
    child_env["TMP"] = str(executor_tmp_dir)
    child_env["TEMP"] = str(executor_tmp_dir)
    child_env["MPLCONFIGDIR"] = str(mpl_cache_dir)
    child_env["XDG_CACHE_HOME"] = str(executor_cache)
    child_env["XDG_CONFIG_HOME"] = str(executor_config)
    child_env["FONTCONFIG_PATH"] = str(font_cache_dir)
    child_env["MPLBACKEND"] = "Agg"
    # RUNTIME_TOOL_MODULES:
    # - Start from env (if any), then augment with dynamic alias modules from TOOL_ALIAS_MAP
    tool_module_names: list[str] = []
    raw_modules = child_env.get("RUNTIME_TOOL_MODULES") or ""
    try:
        if raw_modules:
            tool_module_names = list(json.loads(raw_modules) or [])
    except Exception:
        tool_module_names = []

    child_env["RUNTIME_TOOL_MODULES"] = json.dumps(tool_module_names, ensure_ascii=False)
    # Modules to shutdown on exit (KB client included)
    shutdown_candidates = list(tool_module_names) + [
        "kdcube_ai_app.apps.chat.sdk.retrieval.kb_client"
    ]
    child_env["RUNTIME_SHUTDOWN_MODULES"] = json.dumps(shutdown_candidates, ensure_ascii=False)

    # We rely on the container image having all required modules installed on sys.path,
    # so we do NOT need to modify PYTHONPATH here (unlike host-based iso_runtime).

    log.log(
        f"[py_code_exec] Running main.py in-container: workdir={workdir}, outdir={output_dir}, "
        f"run_mode={mode}; runtime_modules={tool_module_names}",
        level="INFO",
    )
    log.log(f"[py_code_exec] About to call _run_subprocess", level="INFO")
    # Execute the rewritten main.py as a child process inside this container.
    log.log(f"[py_code_exec] base_env PYTHONPATH: {base_env.get('PYTHONPATH')}", level="INFO")
    log.log(f"[py_code_exec] child_env PYTHONPATH: {child_env.get('PYTHONPATH')}", level="INFO")
    log.log(f"[py_code_exec] child_env keys: {sorted(child_env.keys())}", level="INFO")
    preisolated_network = str(base_env.get("EXEC_NETWORK_PREISOLATED") or "").strip().lower() in {"1", "true", "yes"}
    if preisolated_network:
        log.log("[py_code_exec] executor container is already network-isolated", level="INFO")
        child_env["EXEC_NETWORK_PREISOLATED"] = "1"
    res = await _run_subprocess(
        entry_path=main_path,
        cwd=output_dir,
        env=child_env,
        timeout_s=timeout_s,
        outdir=output_dir,
        allow_network=False,
    )
    if isinstance(res, dict):
        ok = res.get("ok", True)
        rc = res.get("returncode")
        log.log(
            f"[py_code_exec] _run_subprocess finished: ok={ok} returncode={rc}",
            level="INFO",
        )
        if not ok:
            summary = str(res.get("error_summary") or res.get("error") or "").strip()
            tail = str(res.get("stderr_tail") or "").strip()
            if summary:
                log.log(f"[py_code_exec] subprocess error summary: {summary}", level="ERROR")
            if tail:
                log.log(f"[py_code_exec] subprocess stderr tail:\n{tail[-4000:]}", level="ERROR")
    return res
