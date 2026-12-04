# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Elena Viter

# # kdcube_ai_app/apps/chat/sdk/runtime/iso_runtime.py
import contextvars
import io
import re
import json
import shlex
import os, sys
import asyncio
import time
import pathlib
import tokenize
import errno
import platform
import ctypes
import keyword
from typing import Dict, Any, List, Tuple, Optional, Literal, Mapping

from kdcube_ai_app.apps.utils.request_trace import trace_env
from kdcube_ai_app.apps.chat.ids import new_exec_id
from kdcube_ai_app.apps.chat.sdk.config import get_settings
from kdcube_ai_app.apps.chat.sdk.runtime.exec_runtime_config import resolve_exec_runtime_profile
from kdcube_ai_app.apps.chat.sdk.runtime.harness.workspace import (
    ARTIFACT_OUTPUT_ENV,
    RUNTIME_OUTPUT_ENV,
    artifact_outdir_for,
)
from kdcube_ai_app.apps.chat.sdk.util import strip_lone_surrogates
from kdcube_ai_app.infra.service_hub.inventory import AgentLogger

_DEFAULT_EXEC_MAX_FILE_BYTES = 100 * 1024 * 1024
_DEFAULT_EXEC_MAX_WORKSPACE_DELTA_BYTES = 250 * 1024 * 1024
_DEFAULT_EXEC_MAX_WORKSPACE_BYTES = None
_DEFAULT_EXEC_WORKSPACE_MONITOR_INTERVAL_S = 0.5
_AF_ALG = 38
_SOCKET_SYSCALL_BY_MACHINE = {
    "x86_64": 41,
    "amd64": 41,
    "aarch64": 198,
    "arm64": 198,
}


def _effective_capabilities_from_proc_status(status_text: str) -> Optional[int]:
    for line in (status_text or "").splitlines():
        if not line.startswith("CapEff:"):
            continue
        raw = line.split(":", 1)[1].strip()
        if not raw:
            return None
        try:
            return int(raw, 16)
        except ValueError:
            return None
    return None


def _assert_no_effective_capabilities(*, logger=None) -> None:
    if sys.platform != "linux":
        return
    try:
        status_text = pathlib.Path("/proc/self/status").read_text(encoding="utf-8", errors="ignore")
    except Exception as e:
        if logger is not None:
            logger.warning("[executor] Could not verify effective capabilities after UID drop: %s", e)
        return
    cap_eff = _effective_capabilities_from_proc_status(status_text)
    if cap_eff is None:
        if logger is not None:
            logger.warning("[executor] Could not find CapEff in /proc/self/status after UID drop")
        return
    if cap_eff != 0:
        raise PermissionError(f"executor child retained effective capabilities after UID drop: CapEff=0x{cap_eff:x}")


def _drop_executor_identity(*, executor_uid: int, executor_gid: int, logger=None) -> None:
    """
    Drop generated-code subprocess identity without inheriting root's supplementary groups.

    This must run while the child is still privileged. Keeping root as a supplementary
    group is unnecessary and widens filesystem permission checks for group-readable files.
    """
    os.setgroups([executor_gid])
    os.umask(0o002)
    os.setgid(executor_gid)
    os.setuid(executor_uid)
    _assert_no_effective_capabilities(logger=logger)
    if logger is not None:
        logger.info("[executor] Dropped to UID %s GID %s groups=[%s]", executor_uid, executor_gid, executor_gid)


def _exec_bool_env(env: Optional[Mapping[str, str]], key: str, *, default: bool) -> bool:
    raw = (env or {}).get(key)
    if raw is None or raw == "":
        return default
    return str(raw).strip().lower() not in {"0", "false", "off", "none", "no", "disabled"}


def _install_af_alg_seccomp_filter(*, logger=None) -> bool:
    """
    Add a narrow child-process seccomp filter that rejects socket(AF_ALG, ...).

    This is intentionally applied inside the executor child before user code
    starts, rather than as a Docker-only profile. It therefore survives
    Docker-in-Docker / remote daemon path translation differences and is
    inherited by subprocesses spawned by generated code.
    """
    if sys.platform != "linux":
        if logger is not None:
            logger.warning("[executor] AF_ALG seccomp filter is only available on Linux")
        return False

    machine = platform.machine().lower()
    socket_syscall = _SOCKET_SYSCALL_BY_MACHINE.get(machine)
    if socket_syscall is None:
        if logger is not None:
            logger.warning("[executor] AF_ALG seccomp filter unsupported on architecture %s", machine)
        return False

    class SockFilter(ctypes.Structure):
        _fields_ = [
            ("code", ctypes.c_ushort),
            ("jt", ctypes.c_ubyte),
            ("jf", ctypes.c_ubyte),
            ("k", ctypes.c_uint32),
        ]

    class SockFprog(ctypes.Structure):
        _fields_ = [
            ("len", ctypes.c_ushort),
            ("filter", ctypes.POINTER(SockFilter)),
        ]

    BPF_LD = 0x00
    BPF_W = 0x00
    BPF_ABS = 0x20
    BPF_JMP = 0x05
    BPF_JEQ = 0x10
    BPF_K = 0x00
    BPF_RET = 0x06

    SECCOMP_RET_ALLOW = 0x7FFF0000
    SECCOMP_RET_ERRNO = 0x00050000
    PR_SET_NO_NEW_PRIVS = 38
    PR_SET_SECCOMP = 22
    SECCOMP_MODE_FILTER = 2

    # struct seccomp_data: nr @ 0, args[0] low word @ 16.
    instructions = (SockFilter * 6)(
        SockFilter(BPF_LD | BPF_W | BPF_ABS, 0, 0, 0),
        SockFilter(BPF_JMP | BPF_JEQ | BPF_K, 0, 3, int(socket_syscall)),
        SockFilter(BPF_LD | BPF_W | BPF_ABS, 0, 0, 16),
        SockFilter(BPF_JMP | BPF_JEQ | BPF_K, 0, 1, _AF_ALG),
        SockFilter(BPF_RET | BPF_K, 0, 0, SECCOMP_RET_ERRNO | errno.EAFNOSUPPORT),
        SockFilter(BPF_RET | BPF_K, 0, 0, SECCOMP_RET_ALLOW),
    )
    program = SockFprog(len=len(instructions), filter=instructions)

    libc = ctypes.CDLL("libc.so.6", use_errno=True)
    if libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        err = ctypes.get_errno()
        raise OSError(err, f"prctl(PR_SET_NO_NEW_PRIVS) failed: {os.strerror(err)}")
    if libc.prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, ctypes.byref(program)) != 0:
        err = ctypes.get_errno()
        raise OSError(err, f"prctl(PR_SET_SECCOMP) failed: {os.strerror(err)}")

    if logger is not None:
        logger.info("[executor] Installed seccomp deny rule for socket(AF_ALG)")
    return True


def _pick_runtime_cfg(cfg: Dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in cfg:
            return cfg.get(key)
    return None


def _as_runtime_arg_list(val: Any) -> List[str]:
    if isinstance(val, (list, tuple)):
        return [str(v).strip() for v in val if str(v).strip()]
    if isinstance(val, str) and val.strip():
        return [part for part in shlex.split(val) if part]
    return []


def _as_limit_bytes(raw: Any, *, default: Optional[int] = None) -> Optional[int]:
    if raw is None or raw == "":
        return default
    if isinstance(raw, bool):
        return default
    text = str(raw).strip().lower()
    if not text:
        return default
    if text in {"0", "false", "off", "none", "no", "disabled", "unlimited"}:
        return None

    multiplier = 1
    for suffix, value in (
        ("gib", 1024 ** 3),
        ("gb", 1024 ** 3),
        ("g", 1024 ** 3),
        ("mib", 1024 ** 2),
        ("mb", 1024 ** 2),
        ("m", 1024 ** 2),
        ("kib", 1024),
        ("kb", 1024),
        ("k", 1024),
        ("b", 1),
    ):
        if text.endswith(suffix):
            text = text[: -len(suffix)].strip()
            multiplier = value
            break
    try:
        value = int(float(text) * multiplier)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else None


def _exec_limit_bytes(
        env: Optional[Mapping[str, str]],
        key: str,
        *,
        default: Optional[int],
) -> Optional[int]:
    raw = (env or {}).get(key)
    return _as_limit_bytes(raw, default=default)


def _exec_limit_float(
        env: Optional[Mapping[str, str]],
        key: str,
        *,
        default: float,
) -> float:
    raw = (env or {}).get(key)
    try:
        value = float(raw) if raw not in (None, "") else default
    except (TypeError, ValueError):
        value = default
    return max(value, 0.1)


def apply_exec_file_size_limit(
        *,
        env: Optional[Mapping[str, str]] = None,
        logger: Any = None,
) -> Optional[int]:
    """
    Apply a kernel-enforced max file size to the current process.

    This limit is inherited by subprocesses. We use it both in the isolated
    entrypoint process and in local subprocess children so agent-written code
    cannot create very large single files even if it bypasses tool contracts.
    """
    limit = _exec_limit_bytes(env, "EXEC_MAX_FILE_BYTES", default=_DEFAULT_EXEC_MAX_FILE_BYTES)
    if limit is None:
        return None
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_FSIZE, (int(limit), int(limit)))
        if logger is not None:
            try:
                logger.info("[executor] Applied RLIMIT_FSIZE=%s bytes", int(limit))
            except Exception:
                try:
                    logger.log(f"[executor] Applied RLIMIT_FSIZE={int(limit)} bytes", level="INFO")
                except Exception:
                    pass
        return int(limit)
    except Exception as exc:
        if logger is not None:
            try:
                logger.warning("[executor] Failed to apply file size limit: %s", exc)
            except Exception:
                try:
                    logger.log(f"[executor] Failed to apply file size limit: {exc}", level="WARNING")
                except Exception:
                    pass
        return None


def _workspace_roots(*, env: Mapping[str, str], cwd: pathlib.Path, outdir: pathlib.Path) -> List[pathlib.Path]:
    candidates = [
        outdir,
        cwd,
        pathlib.Path(env["OUTPUT_DIR"]) if env.get("OUTPUT_DIR") else None,
        pathlib.Path(env["WORKDIR"]) if env.get("WORKDIR") else None,
        pathlib.Path(env["LOG_DIR"]) if env.get("LOG_DIR") else None,
        pathlib.Path(env["EXECUTOR_LOG_DIR"]) if env.get("EXECUTOR_LOG_DIR") else None,
    ]
    roots: List[pathlib.Path] = []
    seen: set[str] = set()
    for candidate in candidates:
        if candidate is None:
            continue
        try:
            root = candidate.resolve()
        except Exception:
            root = pathlib.Path(candidate)
        marker = str(root)
        if marker in seen or not root.exists() or not root.is_dir():
            continue
        seen.add(marker)
        roots.append(root)
    return roots


def _snapshot_workspace_file_sizes(roots: List[pathlib.Path]) -> Dict[str, int]:
    sizes: Dict[str, int] = {}
    for root in roots:
        try:
            iterator = root.rglob("*")
        except Exception:
            continue
        for path in iterator:
            try:
                if not path.is_file():
                    continue
                resolved = str(path.resolve())
                sizes[resolved] = int(path.stat().st_size)
            except Exception:
                continue
    return sizes


def _workspace_limit_violation(
        *,
        baseline: Dict[str, int],
        current: Dict[str, int],
        max_file_bytes: Optional[int],
        max_exec_workspace_delta_bytes: Optional[int],
        max_workspace_bytes: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    changed: List[Tuple[str, int, int]] = []
    for path, size in current.items():
        previous = int(baseline.get(path, 0))
        if size > previous:
            changed.append((path, size, previous))
        if max_file_bytes is not None and size > max_file_bytes and size > previous:
            return {
                "error": "file_size_limit",
                "error_summary": f"file exceeds max size ({size} > {max_file_bytes} bytes): {path}",
                "offending_path": path,
                "size_bytes": size,
                "limit_bytes": max_file_bytes,
            }

    if max_exec_workspace_delta_bytes is None:
        created_bytes = 0
    else:
        created_bytes = sum(max(0, size - previous) for _path, size, previous in changed)
        if created_bytes > max_exec_workspace_delta_bytes:
            changed.sort(key=lambda item: max(0, item[1] - item[2]), reverse=True)
            return {
                "error": "exec_workspace_delta_limit",
                "error_summary": f"exec workspace delta exceeds max size ({created_bytes} > {max_exec_workspace_delta_bytes} bytes)",
                "size_bytes": created_bytes,
                "limit_bytes": max_exec_workspace_delta_bytes,
                "offending_paths": [path for path, _size, _previous in changed[:20]],
            }

    if max_workspace_bytes is None:
        return None

    current_total = sum(max(0, int(size)) for size in current.values())
    if current_total <= max_workspace_bytes:
        return None

    changed.sort(key=lambda item: max(0, item[1] - item[2]), reverse=True)
    if changed:
        offending_paths = [path for path, _size, _previous in changed[:20]]
    else:
        largest = sorted(current.items(), key=lambda item: item[1], reverse=True)
        offending_paths = [path for path, _size in largest[:20]]
    return {
        "error": "workspace_size_limit",
        "error_summary": f"workspace total exceeds max size ({current_total} > {max_workspace_bytes} bytes)",
        "size_bytes": current_total,
        "limit_bytes": max_workspace_bytes,
        "offending_paths": offending_paths,
    }


def _run_in_executor_with_ctx(loop, fn, *args, **kwargs):
    ctx = contextvars.copy_context()
    return loop.run_in_executor(None, lambda: ctx.run(fn, *args, **kwargs))

def build_current_tool_imports(alias_map: dict[str, str]) -> str:
    """
    alias_map: {"io_tools":"io_tools","ctx_tools":"ctx_tools","web_tools":"web_tools","llm_tools":"llm_tools", ...}
    Returns a Markdown code block with python import lines.
    """
    # Always show the wrapper import first
    lines = ["from kdcube_ai_app.apps.chat.sdk.tools.io_tools import tools as agent_io_tools  # wrapper for tool_call/save_ret"]
    seen = set()

    for alias, module in (alias_map or {}).items():
        if not alias or not module:
            continue
        # Avoid duplicating the wrapper line
        line = f"from {module} import tools as {alias}"
        if line not in seen:
            lines.append(line)
            seen.add(line)

    return "```python\n" + "\n".join(lines) + "\n```"

def build_packages_installed_block() -> str:
    return (
        "[AVAILABLE PACKAGES]\n"
        "- Data: pandas, numpy, openpyxl, xlsxwriter\n"
        "- Files: python-docx, python-pptx, pymupdf, pypdf, reportlab, Pillow\n"
        "- Web: requests, aiohttp, httpx, playwright, beautifulsoup4, lxml\n"
        "- Viz: matplotlib, seaborn, plotly, networkx, graphviz, diagrams, folium\n"
        "- Text: markdown-it-py, pygments, jinja2, python-dateutil\n"
        "- Utils: pydantic, orjson, python-dotenv, PyJWT, geopy\n"
    )

def _merge_timeout_result(path: pathlib.Path, *, objective: str, seconds: int):
    reason = f"Solver runtime exceeded {seconds}s and was terminated."
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            data = {}
        # preserve existing fields, only enforce error shape and ok=False
        data["ok"] = False
        err = (data.get("error") or {})
        err.update({
            "where": "runtime",
            "error": "timeout",
            "description": reason,
            "managed": True,
        })
        data["error"] = err
        if not data.get("objective"):
            data["objective"] = objective
        try:
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except UnicodeEncodeError:
            safe_json = strip_lone_surrogates(
                json.dumps(data, ensure_ascii=False, indent=2)
            )
            path.write_text(safe_json, encoding="utf-8")

        return

    # no prior file — write minimal
    payload = {
        "ok": False,
        "objective": objective,
        "out": [],
        "error": {
            "where": "runtime",
            "error": "timeout",
            "description": reason,
            "managed": True
        }
    }
    try:
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except UnicodeEncodeError:
        safe_json = strip_lone_surrogates(
            json.dumps(payload, ensure_ascii=False, indent=2)
        )
        path.write_text(safe_json, encoding="utf-8")

def _inject_header_after_future(src: str, header: str) -> str:
    lines = src.splitlines(True)
    i = 0
    while i < len(lines) and lines[i].lstrip().startswith("from __future__ import"):
        i += 1
    # idempotent
    if header.strip() in src:
        return src
    return "".join(lines[:i] + [header] + lines[i:])

def _validate_and_report_fstring_issues(src: str, workdir: pathlib.Path) -> str:
    """
    Detect common f-string issues and log warnings.
    This is a safety net - codegen should generate correct code.
    """
    issues = []

    # Check for potential unescaped braces in f-strings
    import re
    # Pattern: f''' or f""" followed by content with { that might be problematic
    pattern = r"f['\"]{{3}}.*?\{[^{].*?['\"]{{3}}"

    matches = re.findall(pattern, src, re.DOTALL)
    for match in matches:
        # Check if there are single braces that look like JSON
        if re.search(r'\{["\w]+:', match) and not re.search(r'\{\{', match):
            issues.append(f"Potential unescaped brace in f-string: {match[:100]}...")

    if issues:
        warning_file = workdir / "codegen_warnings.txt"
        warning_file.write_text("\n".join(issues))
        print(f"[Runtime] Detected {len(issues)} potential f-string issues", file=sys.stderr)

    return src

def _fix_json_bools(src: str) -> str:
    """
    Replace NAME tokens 'true'/'false'/'null' with Python's True/False/None,
    preserving all original spacing and positions, and skipping strings/comments.
    Includes a fast path that returns src unchanged if none of the literals occur.
    """
    # Fast path: avoid tokenization if none of the JSON literals appear
    if ("true" not in src) and ("false" not in src) and ("null" not in src):
        return src

    mapping = {"true": "True", "false": "False", "null": "None"}
    out = []

    # Use TokenInfo objects to preserve exact spacing via start/end positions
    for tok in tokenize.generate_tokens(io.StringIO(src).readline):
        if tok.type == tokenize.NAME and tok.string in mapping:
            tok = tok._replace(string=mapping[tok.string])
        out.append(tok)

    return tokenize.untokenize(out)

def _max_sid_from_context(outdir: pathlib.Path) -> int:
    try:
        import json as _json
        p = outdir / "timeline.json"
        if not p.exists():
            return 0
        data = _json.loads(p.read_text(encoding="utf-8"))
        sources_path = outdir / "sources_pool.json"
        sources_data = None
        if sources_path.exists():
            try:
                sources_data = _json.loads(sources_path.read_text(encoding="utf-8"))
            except Exception:
                sources_data = None
        mx = 0
        pool = None
        if isinstance(sources_data, dict):
            pool = sources_data.get("sources_pool")
        elif isinstance(sources_data, list):
            pool = sources_data
        if pool is None:
            pool = data.get("sources_pool") or []
        for row in (pool or []):
            try:
                mx = max(mx, int(row.get("sid") or 0))
            except Exception:
                pass
        return mx
    except Exception:
        return 0

def _import_root_for_module_file(path: pathlib.Path) -> str:
    """
    Return a PYTHONPATH entry for a module file without exposing leaf package
    directories as top-level import roots.

    Adding a package leaf such as ``.../named_services_providers`` to
    PYTHONPATH makes sibling files like ``types.py`` shadow stdlib modules.
    Package-backed SDK tools should therefore contribute the parent of the
    top-most importable package. Bundle directories may intentionally have
    non-importable names such as ``task-and-memo-app@1-0``; for those, the
    bundle directory itself is the useful import root so ``tools.common`` works
    without exposing ``tools/common.py`` as top-level ``common``.
    """
    resolved = pathlib.Path(path).resolve()
    cur = resolved.parent
    top_pkg = None
    first_non_importable_pkg = None
    while (cur / "__init__.py").exists():
        top_pkg = cur
        if first_non_importable_pkg is None and (
            not cur.name.isidentifier() or keyword.iskeyword(cur.name)
        ):
            first_non_importable_pkg = cur
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    if first_non_importable_pkg is not None:
        return str(first_non_importable_pkg)
    if top_pkg is not None:
        return str(top_pkg.parent)
    return str(resolved.parent)


def _module_parent_dirs(tool_modules: List[Tuple[str, object]]) -> List[str]:
    paths = []
    for name, mod in tool_modules or []:
        try:
            p = pathlib.Path(getattr(mod, "__file__", "")).resolve()
            if p.exists():
                paths.append(_import_root_for_module_file(p))
        except Exception:
            pass
    # de-dup while preserving order
    seen = set(); uniq = []
    for d in paths:
        if d not in seen:
            uniq.append(d); seen.add(d)
    return uniq

def _uses_overlay_tmp(value: Optional[str]) -> bool:
    if not value:
        return True
    try:
        return pathlib.Path(value).as_posix().startswith("/tmp")
    except Exception:
        return True

#: Where the KDCube images bake Chromium. Its absence is how a host process is
#: recognised.
BAKED_BROWSERS_PATH = pathlib.Path("/opt/ms-playwright")


def _host_playwright_browsers_path() -> pathlib.Path:
    home = pathlib.Path.home()
    if sys.platform == "darwin":
        cache_root = home / "Library" / "Caches"
    elif sys.platform == "win32":
        cache_root = pathlib.Path(
            os.environ.get("LOCALAPPDATA") or (home / "AppData" / "Local")
        )
    else:
        cache_root = pathlib.Path(
            os.environ.get("XDG_CACHE_HOME") or (home / ".cache")
        )
    return cache_root / "ms-playwright"


def _ensure_subprocess_temp_env(env: dict, *, outdir: pathlib.Path) -> None:
    """
    Tool subprocesses must not rely on the container overlay /tmp.
    Playwright, matplotlib, fontconfig, and Python tempfile all need writable
    scratch space; use the mounted execution output tree so a full overlay does
    not turn browser/PDF tools into long hangs.
    """
    root = pathlib.Path(env.get("KDCUBE_EXEC_TEMP_ROOT") or (outdir / "_runtime_tmp")).resolve()
    tmp_dir = root / "tmp"
    cache_dir = root / "cache"
    config_dir = root / "config"
    mpl_dir = root / "mplconfig"
    font_dir = root / "fontconfig"
    for p in (tmp_dir, cache_dir, config_dir, mpl_dir, font_dir):
        p.mkdir(parents=True, exist_ok=True)
        try:
            p.chmod(0o777)
        except Exception:
            pass

    for key in ("TMPDIR", "TMP", "TEMP"):
        if _uses_overlay_tmp(env.get(key)):
            env[key] = str(tmp_dir)
    if _uses_overlay_tmp(env.get("XDG_CACHE_HOME")):
        env["XDG_CACHE_HOME"] = str(cache_dir)
    if _uses_overlay_tmp(env.get("XDG_CONFIG_HOME")):
        env["XDG_CONFIG_HOME"] = str(config_dir)
    if _uses_overlay_tmp(env.get("MPLCONFIGDIR")):
        env["MPLCONFIGDIR"] = str(mpl_dir)
    if _uses_overlay_tmp(env.get("FONTCONFIG_PATH")):
        env["FONTCONFIG_PATH"] = str(font_dir)
    if not env.get("PLAYWRIGHT_BROWSERS_PATH"):
        if BAKED_BROWSERS_PATH.exists():
            env["PLAYWRIGHT_BROWSERS_PATH"] = str(BAKED_BROWSERS_PATH)
        else:
            # No baked browser tree: this is a host process. The cache redirect
            # above would move Playwright's default browsers path into the
            # per-turn tree and hide an installed browser, so pin the path this
            # process itself resolves.
            host_browsers = _host_playwright_browsers_path()
            if host_browsers.is_dir():
                env["PLAYWRIGHT_BROWSERS_PATH"] = str(host_browsers)

async def _run_subprocess(entry_path: pathlib.Path, *,
                          cwd: pathlib.Path,
                          env: dict,
                          timeout_s: int,
                          outdir: pathlib.Path,
                          allow_network: bool = True,
                          exec_id: Optional[str] = None) -> Dict[str, Any]:
    """
    Environment toggles (per-call via env):
      - allow_network: True (default) -> network allowed
                       False          -> network disabled (--unshare-net)
    """

    import logging
    import ctypes
    log = logging.getLogger("agent.runtime")

    CLONE_NEWNET = 0x40000000
    EXECUTOR_UID = int(os.environ.get("EXECUTOR_UID", "1001"))
    # Use chat's GID so executor-created files are group-writable by appuser (UID/GID 1000)
    EXECUTOR_GID = int(os.environ.get("EXECUTOR_GID", "1000"))
    _ensure_subprocess_temp_env(env, outdir=outdir)
    # Carry the request trace into the child (bound there by configure_logging).
    for _trace_key, _trace_value in trace_env().items():
        env.setdefault(_trace_key, _trace_value)
    max_file_bytes = _exec_limit_bytes(env, "EXEC_MAX_FILE_BYTES", default=_DEFAULT_EXEC_MAX_FILE_BYTES)
    max_exec_workspace_delta_bytes = _exec_limit_bytes(
        env,
        "EXEC_MAX_WORKSPACE_DELTA_BYTES",
        default=_DEFAULT_EXEC_MAX_WORKSPACE_DELTA_BYTES,
    )
    max_workspace_bytes = _exec_limit_bytes(
        env,
        "EXEC_MAX_WORKSPACE_BYTES",
        default=_DEFAULT_EXEC_MAX_WORKSPACE_BYTES,
    )
    monitor_interval_s = _exec_limit_float(
        env,
        "EXEC_WORKSPACE_MONITOR_INTERVAL_S",
        default=_DEFAULT_EXEC_WORKSPACE_MONITOR_INTERVAL_S,
    )

    def preexec_fn():
        """This runs in the child process BEFORE exec.
        We're still root here, so we can create namespace and drop privileges."""
        try:
            apply_exec_file_size_limit(env=env, logger=log)
            network_preisolated = str(env.get("EXEC_NETWORK_PREISOLATED") or "").strip().lower() in {"1", "true", "yes"}
            if not network_preisolated:
                # 1. Create isolated network namespace (requires root)
                libc = ctypes.CDLL("libc.so.6")
                if libc.unshare(CLONE_NEWNET) != 0:
                    raise OSError(f"unshare(CLONE_NEWNET) failed")
            else:
                log.info("[executor] Network isolation already provided by container runtime")

            if _exec_bool_env(env, "EXEC_BLOCK_AF_ALG", default=True):
                if not _install_af_alg_seccomp_filter(logger=log):
                    if _exec_bool_env(env, "EXEC_REQUIRE_AF_ALG_BLOCK", default=True):
                        raise OSError("AF_ALG seccomp filter is required but unsupported on this architecture")

            # 2. Drop to unprivileged user without keeping root as a supplementary group.
            _drop_executor_identity(executor_uid=EXECUTOR_UID, executor_gid=EXECUTOR_GID, logger=log)
            log.info(f"[executor] Network isolated and dropped to UID {EXECUTOR_UID} GID {EXECUTOR_GID}")
        except Exception as e:
            log.error(f"[executor] Isolation failed: {e}")
            raise

    def limit_preexec_fn():
        try:
            apply_exec_file_size_limit(env=env, logger=log)
        except Exception:
            raise

    workspace_roots = _workspace_roots(env=env, cwd=cwd, outdir=outdir)
    workspace_baseline = _snapshot_workspace_file_sizes(workspace_roots)
    resource_violation: Optional[Dict[str, Any]] = None
    startup_violation = _workspace_limit_violation(
        baseline=workspace_baseline,
        current=workspace_baseline,
        max_file_bytes=max_file_bytes,
        max_exec_workspace_delta_bytes=max_exec_workspace_delta_bytes,
        max_workspace_bytes=max_workspace_bytes,
    )
    if startup_violation is not None:
        summary = str(startup_violation.get("error_summary") or "execution workspace already exceeds filesystem limits")
        try:
            log.error("[executor] preflight: %s", summary)
        except Exception:
            pass
        try:
            log_dir = pathlib.Path(env.get("LOG_DIR") or (outdir / "logs"))
            log_dir.mkdir(parents=True, exist_ok=True)
            with open(log_dir / "runtime.err.log", "ab") as f:
                f.write(f"[runtime] ERROR: {summary}\n".encode("utf-8", errors="ignore"))
        except Exception:
            pass
        return {
            "ok": False,
            "returncode": 153,
            "error": startup_violation.get("error") or "workspace_size_limit",
            "stderr_tail": summary,
            "error_summary": summary,
            "details": startup_violation,
        }

    if not allow_network:
        log.info(f"[_run_subprocess] Starting isolated executor (root->uid 1001, no network)")
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-u", str(entry_path),
            cwd=str(cwd),
            env=env,
            preexec_fn=preexec_fn,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    else:
        # Original behavior
        log.info(f"[_run_subprocess] Using plain subprocess for {entry_path}")
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-u", str(entry_path),
            cwd=str(cwd),
            env=env,
            preexec_fn=limit_preexec_fn if max_file_bytes is not None else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

    out: bytes = b""
    err: bytes = b""
    timed_out = False
    stderr_tail = ""
    error_summary = ""

    async def _monitor_workspace_limits() -> None:
        nonlocal resource_violation
        if max_file_bytes is None and max_exec_workspace_delta_bytes is None and max_workspace_bytes is None:
            return
        while proc.returncode is None:
            current = _snapshot_workspace_file_sizes(workspace_roots)
            violation = _workspace_limit_violation(
                baseline=workspace_baseline,
                current=current,
                max_file_bytes=max_file_bytes,
                max_exec_workspace_delta_bytes=max_exec_workspace_delta_bytes,
                max_workspace_bytes=max_workspace_bytes,
            )
            if violation is not None:
                resource_violation = violation
                log.error("[executor] %s", violation.get("error_summary") or violation.get("error"))
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass
                except PermissionError as e:
                    log.error("[executor] failed to terminate over-limit process: %s", e)
                await asyncio.sleep(1)
                if proc.returncode is None:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                    except PermissionError as e:
                        log.error("[executor] failed to kill over-limit process: %s", e)
                return
            await asyncio.sleep(monitor_interval_s)

    monitor_task = asyncio.create_task(_monitor_workspace_limits())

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
        # Read and wait at the same time; avoids pipe deadlock
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
    except asyncio.CancelledError:
        log.warning("[_run_subprocess] Cancelled while waiting for child process; terminating it")
        out2, err2 = await _terminate_proc_for_shutdown()
        out += out2
        err += err2
        raise
    except asyncio.TimeoutError:
        timed_out = True
        out2, err2 = await _terminate_proc_for_shutdown()
        out += out2
        err += err2
    finally:
        if not monitor_task.done():
            monitor_task.cancel()
            try:
                await monitor_task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        try:
            log_dir = pathlib.Path(env.get("LOG_DIR") or (outdir / "logs"))
            err_path = log_dir / "runtime.err.log"
            log_dir.mkdir(parents=True, exist_ok=True)

            ts = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
            eid = (exec_id or env.get("EXECUTION_ID") or "unknown")
            header = f"\n===== EXECUTION {eid} START {ts} =====\n".encode("utf-8")

            with open(err_path, "ab") as f:
                f.write(header)
                if out:
                    f.write(b"[stdout]\n")
                    f.write(out)
                    if not out.endswith(b"\n"):
                        f.write(b"\n")
                if err:
                    f.write(b"[stderr]\n")
                    f.write(err)
                    if not err.endswith(b"\n"):
                        f.write(b"\n")

            if timed_out or proc.returncode != 0:
                reason = "timeout" if timed_out else f"returncode={proc.returncode}"
                out_txt = out.decode("utf-8", errors="ignore")
                err_txt = err.decode("utf-8", errors="ignore")
                combined_parts = []
                if out_txt:
                    combined_parts.append("[stdout]\n" + out_txt)
                if err_txt:
                    combined_parts.append("[stderr]\n" + err_txt)
                combined_txt = "\n".join(combined_parts).strip()
                tail = combined_txt[-4000:] if combined_txt else ""
                stderr_tail = tail
                if combined_txt:
                    for line in combined_txt.splitlines():
                        if (
                                re.search(r"\b\w+Error\b", line)
                                or "Exception" in line
                        ):
                            error_summary = line.strip()
                            break
                if timed_out and not error_summary:
                    error_summary = f"timeout after {timeout_s}s"
                if error_summary:
                    diag = f"[runtime] ERROR: {error_summary}\n".encode("utf-8")
                    with open(err_path, "ab") as f:
                        f.write(diag)
        except Exception:
            pass

    current_workspace = _snapshot_workspace_file_sizes(workspace_roots)
    final_violation = _workspace_limit_violation(
        baseline=workspace_baseline,
        current=current_workspace,
        max_file_bytes=max_file_bytes,
        max_exec_workspace_delta_bytes=max_exec_workspace_delta_bytes,
        max_workspace_bytes=max_workspace_bytes,
    )
    if final_violation is not None and resource_violation is None:
        resource_violation = final_violation

    if resource_violation is not None:
        summary = str(resource_violation.get("error_summary") or "execution output exceeded filesystem limits")
        try:
            log_dir = pathlib.Path(env.get("LOG_DIR") or (outdir / "logs"))
            log_dir.mkdir(parents=True, exist_ok=True)
            with open(log_dir / "runtime.err.log", "ab") as f:
                f.write(f"[runtime] ERROR: {summary}\n".encode("utf-8", errors="ignore"))
        except Exception:
            pass
        return {
            "ok": False,
            "returncode": proc.returncode if proc.returncode is not None else 153,
            "error": resource_violation.get("error") or "exec_workspace_delta_limit",
            "stderr_tail": stderr_tail,
            "error_summary": summary,
            "details": resource_violation,
        }

    if timed_out:
        return {
            "ok": False,
            "error": "timeout",
            "seconds": timeout_s,
            "stderr_tail": stderr_tail,
            "error_summary": error_summary,
        }

    try:
        import signal as _signal

        if proc.returncode is not None and proc.returncode < 0 and -proc.returncode == _signal.SIGXFSZ:
            summary = f"file exceeds max size ({max_file_bytes} bytes)"
            return {
                "ok": False,
                "returncode": proc.returncode,
                "error": "file_size_limit",
                "stderr_tail": stderr_tail,
                "error_summary": summary,
                "details": {"limit_bytes": max_file_bytes},
            }
    except Exception:
        pass

    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "stderr_tail": stderr_tail,
        "error_summary": error_summary,
    }

def _build_injected_header(*, globals_src: str, imports_src: str) -> str:
    from textwrap import dedent
    return dedent('''\
# === AGENT-RUNTIME HEADER (auto-injected, do not edit) ===
from pathlib import Path
import json as _json
import os, importlib, asyncio, atexit, signal, sys, traceback, time
from kdcube_ai_app.apps.chat.sdk.runtime.run_ctx import OUTDIR_CV, WORKDIR_CV
from kdcube_ai_app.apps.chat.sdk.tools.io_tools import tools as agent_io_tools

import logging
import kdcube_ai_app.apps.utils.logging_config as logging_config

logging_config.configure_logging()
logger = logging.getLogger("agent.runtime")

# --- Directories / CV bootstrap ---
# Env is valid only at this isolated child-runtime boundary; hydrate CVs first.
try:
    if not OUTDIR_CV.get(""):
        od = os.environ.get("OUTPUT_DIR")
        if od:
            OUTDIR_CV.set(od)
    if not WORKDIR_CV.get(""):
        wd = os.environ.get("WORKDIR")
        if wd:
            WORKDIR_CV.set(wd)
except Exception:
    pass

OUTPUT_DIR = OUTDIR_CV.get()
if not OUTPUT_DIR:
    raise RuntimeError("OUTDIR_CV missing in run context")
OUT_DIR = Path(OUTPUT_DIR)
OUT = OUT_DIR
_EXEC_ID = os.environ.get("EXECUTION_ID") or "unknown"
logger.info(f"===== EXECUTION {_EXEC_ID} START =====")

# --- Redirect user stdout/stderr to dedicated logs ---
_user_log_dir = Path(os.environ.get("LOG_DIR") or (OUT_DIR / "logs"))
try:
    _user_log_dir.mkdir(parents=True, exist_ok=True)
    _user_out = open(_user_log_dir / "user.log", "a", buffering=1)
    _exec_id = os.environ.get("EXECUTION_ID") or "unknown"
    _ts = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
    _banner = f"===== EXECUTION {_exec_id} START {_ts} =====\\n"
    _user_out.write(_banner)
    _user_log_mode = (os.environ.get("EXEC_USER_LOG_MODE") or "include_logging").strip().lower()
    sys.stdout = _user_out
    sys.stderr = _user_out
    try:
        import logging as _logging
        import logging.handlers as _logging_handlers
        _root = _logging.getLogger()
        _runtime_handler = None
        for _h in list(_root.handlers):
            if isinstance(_h, (_logging_handlers.RotatingFileHandler, _logging.FileHandler)) and _runtime_handler is None:
                _runtime_handler = _h
            _root.removeHandler(_h)
        _fmt = os.environ.get("LOG_FORMAT", "%(asctime)s - %(name)s - %(levelname)s - %(message)s")
        # Every handler installed here carries the request-trace fields, so a
        # LOG_FORMAT that names them (%(request_id)s, %(trace_segment)s, ...)
        # formats instead of raising on every record of the program's output.
        try:
            from kdcube_ai_app.apps.utils.logging_config import BundleContextFilter as _TraceFilter
        except Exception:
            _TraceFilter = None
        if _user_log_mode == "include_logging":
            _user_handler = _logging.StreamHandler(sys.stdout)
            _user_handler.setLevel(_root.level)
            _user_handler.setFormatter(_logging.Formatter(_fmt))
            if _TraceFilter is not None:
                _user_handler.addFilter(_TraceFilter())
            _root.addHandler(_user_handler)
        elif _runtime_handler:
            _root.addHandler(_runtime_handler)
        if _runtime_handler:
            for _name in (
                "agent.runtime",
                "py_code_exec",
                "py_code_exec_entry",
                "executor",
                "supervisor",
                "supervisor.entry",
            ):
                _lg = _logging.getLogger(_name)
                _lg.propagate = False
                _lg.addHandler(_runtime_handler)
        user_logger = _logging.getLogger("user")
        user_logger.setLevel(_root.level)
        user_logger.propagate = False
        _user_logger_handler = _logging.StreamHandler(sys.stdout)
        _user_logger_handler.setLevel(_root.level)
        _user_logger_handler.setFormatter(_logging.Formatter(_fmt))
        if _TraceFilter is not None:
            _user_logger_handler.addFilter(_TraceFilter())
        user_logger.addHandler(_user_logger_handler)
    except Exception:
        pass
    def _close_user_logs():
        try:
            _user_out.flush()
            _user_out.close()
        except Exception:
            pass
    atexit.register(_close_user_logs)
except Exception:
    pass

# --- Portable spec handoff (context vars + model service + registry + communicator) ---
_PORTABLE_SPEC = os.environ.get("PORTABLE_SPEC")
# print(f"[Runtime Header] PORTABLE_SPEC {_PORTABLE_SPEC}", file=sys.stderr)
_TOOL_MODULES = _json.loads(os.environ.get("RUNTIME_TOOL_MODULES") or "[]")
_SHUTDOWN_MODULES = _json.loads(os.environ.get("RUNTIME_SHUTDOWN_MODULES") or "[]")

def _bootstrap_child():
    """
    - Apply env passthrough
    - Restore ALL ContextVars captured in the parent snapshot
    - Initialize ModelService/registry
    - Bind into every tool module
    - Rebuild ChatCommunicator if present
    """
    # Build the complete list of modules to bind into
    _BIND_TARGETS = list(_TOOL_MODULES or [])
    try:
        _ALIAS_TO_DYN = globals().get("TOOL_ALIAS_MAP", {}) or {}
        for _dyn in _ALIAS_TO_DYN.values():
            if _dyn and _dyn not in _BIND_TARGETS:
                _BIND_TARGETS.append(_dyn)
    except Exception as e:
        logger.error(f"Failed to build bind targets: {e}", exc_info=True)
    try:
        if "kdcube_ai_app.apps.chat.sdk.tools.io_tools" not in _BIND_TARGETS:
            _BIND_TARGETS.append("kdcube_ai_app.apps.chat.sdk.tools.io_tools")
    except Exception:
        pass
    
    # Perform a single, idempotent bootstrap and bind into all modules
    try:
        if _PORTABLE_SPEC and _BIND_TARGETS:
            from kdcube_ai_app.apps.chat.sdk.runtime.bootstrap import bootstrap_bind_all as _bootstrap_all
            _bootstrap_all(_PORTABLE_SPEC, module_names=_BIND_TARGETS, bootstrap_env=True)
            logger.info(f"Bootstrap completed successfully for {len(_BIND_TARGETS)} modules")
    except Exception as e:
        # Log with full traceback
        logger.error(f"Bootstrap failed: {e}", exc_info=True)
        # Write error marker so we know bootstrap failed
        try:
            marker_file = Path(os.environ.get("OUTPUT_DIR", ".")) / "bootstrap_failed.txt"
            marker_file.write_text(f"Bootstrap error: {e}\\n{traceback.format_exc()}")
            logger.info(f"Bootstrap failure marker written to {marker_file}")
        except Exception as write_err:
            logger.error(f"Could not write bootstrap failure marker: {write_err}", exc_info=True)
            
_bootstrap_child()

# --- Globals provided by parent (must come before alias imports) ---
<GLOBALS_SRC>

result_filename = (
    globals().get("RESULT_FILENAME")
    or os.environ.get("RESULT_FILENAME")
    or "result.json"
)

# --- Dyn tool modules pre-registration (by file path) ---
# The parent passes:
#   TOOL_ALIAS_MAP   : {"io_tools": "dyn_io_tools_<hash>", ...}
#   TOOL_MODULE_FILES: {"io_tools": "/abs/path/to/io_tools.py", ...}
_ALIAS_TO_DYN  = globals().get("TOOL_ALIAS_MAP", {}) or {}
_ALIAS_TO_FILE = globals().get("TOOL_MODULE_FILES", {}) or {}
for _alias, _dyn_name in (_ALIAS_TO_DYN or {}).items():
    _path = (_ALIAS_TO_FILE or {}).get(_alias)
    if not _path:
        continue
    try:
        _spec = importlib.util.spec_from_file_location(_dyn_name, _path)
        _mod  = importlib.util.module_from_spec(_spec)
        sys.modules[_dyn_name] = _mod
        _spec.loader.exec_module(_mod)
    except Exception as e:
        # Don't silently fail - this will cause import errors later!
        logger.error(f"Failed to load {_dyn_name} from {_path}: {e}", exc_info=True)
        print(f"[ERROR] Module load failed: {_alias} -> {_dyn_name}: {e}", file=sys.stderr)

# Bind services into alias modules as well (idempotent)
try:
    if _PORTABLE_SPEC:
        from kdcube_ai_app.apps.chat.sdk.runtime.bootstrap import bootstrap_from_spec as _bs
        for _dyn_name in (_ALIAS_TO_DYN or {}).values():
            try:
                _m = importlib.import_module(_dyn_name)
                _bs(_PORTABLE_SPEC, tool_module=_m)
            except Exception:
                pass
except Exception:
    pass
    
# --- Tool alias imports (auto-injected) ---
<TOOL_IMPORTS_SRC>

class _ToolAliasProxy:
    def __init__(self, alias: str):
        self._alias = str(alias or "").strip()

    def __getattr__(self, name: str):
        if not self._alias or not name or name.startswith("_"):
            raise AttributeError(name)

        tool_id = f"{self._alias}.{name}"

        async def _call(**kwargs):
            return await agent_io_tools.tool_call(
                fn=None,
                params=kwargs,
                tool_id=tool_id,
                call_reason=f"executor:{tool_id}",
            )

        _call.__name__ = name
        _call.__qualname__ = f"{self._alias}.{name}"
        _call.__module__ = self._alias
        return _call

for _alias in (_ALIAS_TO_DYN or {}).keys():
    if _alias and _alias not in globals():
        globals()[_alias] = _ToolAliasProxy(_alias)

# -------- Live progress cache (safe, in-process) --------
_PROGRESS = {
    "objective": "",
    "status": "In progress",
    "story": [],          # list[str]
    "out_dyn": {},        # slot_name -> slot dict (inline/file)
}
_FINALIZED = False  # prevents late checkpoints from overwriting the final result

def _build_project_log_md() -> str:
    lines = []
    lines.append("# Project Log")
    lines.append("")
    lines.append("## Objective")
    lines.append(str(_PROGRESS.get("objective", "")))
    lines.append("")
    lines.append("## Status")
    lines.append(str(_PROGRESS.get("status", "")))
    lines.append("")
    lines.append("## Story")
    story = " ".join(_PROGRESS.get("story") or [])
    lines.append(story)
    lines.append("")
    lines.append("## Produced Slots")

    for name, data in (_PROGRESS.get("out_dyn") or {}).items():
        if name == "project_log":
            continue
        t = (data.get("type") or "inline")
        desc = data.get("description", "")
        is_draft = data.get("draft", False)
        draft_marker = " [DRAFT]" if is_draft else ""
        
        lines.append(f"### {name} ({t}){draft_marker}")
        if desc:
            lines.append(desc)
        if t == "file":
            mime = data.get("mime", "")
            path = data.get("path", "")
            if mime:
                lines.append(f"**Mime:** {mime}")
            if path:
                lines.append(f"**Filename:** {path}")
        else:
            fmt = data.get("format", "")
            if fmt:
                lines.append(f"**Format:** {fmt}")

    return "\\n".join(lines).strip()

def _refresh_project_log_slot():
    """Keep 'project_log' as a first-class slot in _PROGRESS['out_dyn']."""
    od = _PROGRESS["out_dyn"]
    md = _build_project_log_md()
    od["project_log"] = {
        "type": "inline",
        "format": "markdown",
        "description": "Live run log",
        "value": md,
    }

def _dump_delta_cache_file():
    """
    Best-effort: write communicator comm-state side files under OUT_DIR.

    This includes delta_aggregates.json and comm_recorded_events.json when the
    communicator has those buffers. Safe to call multiple times; last write wins.
    """
    try:
        comm = None
        try:
            # prefer explicitly bound communicator if available
            comm = globals().get("_comm_obj") or get_comm()
        except Exception:
            pass
        if not comm:
            return
        dest = OUT_DIR / "delta_aggregates.json"
        try:
            ok = comm.dump_delta_cache(dest)
            if not ok:
                # fallback: inline export + write
                aggs = comm.export_delta_cache(merge_text=False)
                dest.write_text(_json.dumps({"items": aggs}, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
        try:
            dump_recorded = getattr(comm, "dump_recorded_events", None)
            if callable(dump_recorded):
                dest = OUT_DIR / "comm_recorded_events.json"
                ok = dump_recorded(dest)
                if not ok:
                    items = comm.export_recorded_events()
                    dest.write_text(_json.dumps({"items": items}, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
    except Exception:
        pass
        
async def set_progress(*, objective=None, status=None, story_append=None, out_dyn_patch=None, flush=False):
    if objective is not None:
        _PROGRESS["objective"] = str(objective)
    if status is not None:
        _PROGRESS["status"] = str(status)
    if story_append:
        if isinstance(story_append, (list, tuple)):
            _PROGRESS["story"].extend([str(s) for s in story_append])
        else:
            _PROGRESS["story"].append(str(story_append))
    if out_dyn_patch:
        od = _PROGRESS["out_dyn"]
        for k, v in (out_dyn_patch or {}).items():
            od[k] = v

    _refresh_project_log_slot()

    if flush and not globals().get("_FINALIZED", False):
        await _write_checkpoint(reason="progress", managed=True)
        
# initialize with an empty log so it's present even before first set_progress()
_refresh_project_log_slot()

async def _write_checkpoint(reason: str = "checkpoint", managed: bool = True):
    if globals().get("_FINALIZED", False):
        return
    try:
        # ensure log is up-to-date at checkpoint time
        _refresh_project_log_slot()
        g = globals()
        payload = {
            "ok": False,
            "objective": str(_PROGRESS.get("objective") or g.get("objective") or g.get("OBJECTIVE") or ""),
            "contract": (g.get("CONTRACT") or {}),
            "out_dyn": dict(_PROGRESS.get("out_dyn") or {}),
            "error": {
                "where": "runtime",
                "details": "",
                "error": reason,
                "description": reason,
                "managed": bool(managed),
            },
        }
        await agent_io_tools.save_ret(
            data=_json.dumps(payload, ensure_ascii=False),
            filename=result_filename,
        )
    except Exception:
        # best-effort only
        pass

async def done():
    # ensure latest log
    _refresh_project_log_slot()
    g = globals()
    # normalize status
    status = (_PROGRESS.get("status") or "Completed")
    if status.lower().startswith("in progress"):
        _PROGRESS["status"] = "Completed"
        _refresh_project_log_slot()
    payload = {
        "ok": True,
        "objective": str(_PROGRESS.get("objective") or g.get("objective") or g.get("OBJECTIVE") or ""),
        "contract": (g.get("CONTRACT") or {}),
        "out_dyn": dict(_PROGRESS.get("out_dyn") or {}),
    }
    globals()["_FINALIZED"] = True  # set BEFORE writing final file
    try:
        _dump_delta_cache_file()
    finally:
        pass
    return await agent_io_tools.save_ret(data=_json.dumps(payload, ensure_ascii=False), filename=result_filename)

async def fail(description: str,
               where: str = "",
               error: str = "",
               details: str = "",
               managed: bool = True,
               out_dyn: dict | None = None):
    """
    Managed failure helper. Always writes result.json with a normalized envelope.
    Uses the canonical _PROGRESS['out_dyn'] which already contains 'project_log'.
    """
    # update status for the log and refresh slot
    _PROGRESS["status"] = "Failed"
    _refresh_project_log_slot()

    g = globals()
    payload = {
        "ok": False,
        "objective": str(_PROGRESS.get("objective") or description),
        "contract": (g.get("CONTRACT") or {}),
        "out_dyn": dict(_PROGRESS.get("out_dyn") or {}),
        "error": {
            "where": (where or "runtime"),
            "details": str(details or ""),
            "error": str(error or ""),
            "description": description,
            "managed": bool(managed),
        },
    }
    globals()["_FINALIZED"] = True  # set BEFORE writing final file
    try:
        _dump_delta_cache_file()
    finally:
        pass
    return await agent_io_tools.save_ret(data=_json.dumps(payload, ensure_ascii=False), filename=result_filename)

def _on_term(signum, frame):
    """Handle SIGTERM/SIGINT by checkpointing and exiting."""
    if globals().get("_FINALIZED", False):
        # Already finalized, just exit
        sys.exit(0)
    
    try:
        # Try to persist deltas first (best-effort)
        try:
            _dump_delta_cache_file()
        except Exception:
            pass
        # Try to checkpoint synchronously if possible
        try:
            loop = asyncio.get_running_loop()
            # Schedule checkpoint but don't wait
            loop.create_task(_write_checkpoint(reason=f"signal:{signum}", managed=True))
            # Give it a moment to write
            # loop.run_until_complete(asyncio.sleep(0.1))
        except RuntimeError:
            # No loop running - create one just for checkpoint
            try:
                asyncio.run(_write_checkpoint(reason=f"signal:{signum}", managed=True))
            except:
                pass
    except Exception:
        pass
    finally:
        # Exit with appropriate signal code
        # Don't use os._exit in development; use sys.exit for clean shutdown
        sys.exit(128 + signum)  # Standard Unix convention

# --- Module shutdown on exit (KB, tool modules etc.) ---
async def _async_shutdown_mod(mod):
    try:
        if hasattr(mod, "shutdown") and callable(mod.shutdown):
            maybe = mod.shutdown()
            if asyncio.iscoroutine(maybe):
                await maybe
        elif hasattr(mod, "close") and callable(mod.close):
            maybe = mod.close()
            if asyncio.iscoroutine(maybe):
                await maybe
    except Exception:
        pass

def _sync_shutdown_all():
    try:
        import importlib
        mods = []
        for name in set(_SHUTDOWN_MODULES or []):
            try:
                mods.append(importlib.import_module(name))
            except Exception:
                pass
        async def _run():
            for m in mods:
                await _async_shutdown_mod(m)
        asyncio.run(_run())
    except Exception:
        pass

def _on_atexit():
    """
    Atexit marker. Should only run if done()/fail() wasn't called.
    DO NOT do async operations here - event loop is closed.
    """
    try:
        if os.environ.get("EXEC_NO_UNEXPECTED_EXIT") == "1":
            return
        # Persist deltas even if we didn't call done()/fail() (e.g., tool-only exec)
        try:
            _dump_delta_cache_file()
        except Exception:
            pass
        if not globals().get("_FINALIZED", False):
            import sys
            import traceback
            
            # Try to understand why we're here
            marker_path = Path(os.environ.get("OUTPUT_DIR", ".")) / "unexpected_exit.txt"
            exc_info = sys.exc_info()
            
            details = [
                "Process exiting without explicit done()/fail() call",
                f"_FINALIZED={globals().get('_FINALIZED', 'not set')}",
                f"Exception info: {exc_info}",
            ]
            
            # Check if there was an uncaught exception
            if exc_info[0] is not None:
                details.append(f"Uncaught exception: {exc_info[0].__name__}: {exc_info[1]}")
                details.append(traceback.format_exc())
            
            marker_path.write_text("\\n".join(details))
            print("[Runtime] " + details[0], file=sys.stderr)
    except Exception as e:
        print(f"[Runtime] atexit handler error: {e}", file=sys.stderr)

try:
    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)
except Exception:
    pass
# atexit.register(lambda: asyncio.run(_write_checkpoint(reason="atexit", managed=True)))
atexit.register(_on_atexit)
atexit.register(_sync_shutdown_all)

# === END HEADER ===
# === CHAT COMMUNICATOR RECONSTRUCTION ===
from kdcube_ai_app.apps.chat.sdk.protocol import (
    ChatEnvelope, ServiceCtx, ConversationCtx
)
from kdcube_ai_app.apps.chat.emitters import (ChatRelayCommunicator, ChatCommunicator)
from kdcube_ai_app.apps.chat.sdk.config import get_settings
from kdcube_ai_app.apps.chat.sdk.runtime.comm_ctx import set_comm, get_comm

def _rebuild_communicator_from_spec(spec: dict) -> ChatCommunicator:
    data_bus_spec = (spec or {}).get("data_bus") if isinstance((spec or {}).get("data_bus"), dict) else {}
    redis_url = data_bus_spec.get("redis_url") or get_settings().REDIS_URL
    if redis_url.startswith('"') and redis_url.endswith('"'):
        redis_url = redis_url[1:-1]
    channel   = (spec or {}).get("channel")   or "chat.events"
    relay = ChatRelayCommunicator(redis_url=redis_url, channel=channel)
    svc = ServiceCtx(**(spec.get("service") or {}))
    
    conv = ConversationCtx(**(spec.get("conversation") or {}))
    comm = ChatCommunicator(
        emitter=relay,
        service=svc.model_dump() if hasattr(svc, "model_dump") else dict(svc),
        conversation=conv.model_dump() if hasattr(conv, "model_dump") else dict(conv),
        room=spec.get("room"),
        target_sid=spec.get("target_sid"),
        # tenant=svc.tenant,
        # project=svc.project,
        user_id=spec.get("user_id"),
        user_type=spec.get("user_type"),
        tenant=spec.get("tenant"),
        project=spec.get("project"),
    )
    recording = (spec or {}).get("recording") or {}
    if isinstance(recording, dict) and recording.get("enabled"):
        scopes = recording.get("scopes")
        if isinstance(scopes, list) and scopes:
            first = True
            for rule in scopes:
                if not isinstance(rule, dict):
                    continue
                comm.record(
                    rule.get("filter"),
                    scope=rule.get("scope"),
                    mode="replace" if first else "append",
                    max_events=recording.get("max_events"),
                )
                first = False
        else:
            comm.record(
                recording.get("filter"),
                mode="replace",
                max_events=recording.get("max_events"),
            )
    return comm

try:
    _COMM_SPEC = globals().get("COMM_SPEC") or {}
    if _COMM_SPEC:
        _comm_obj = _rebuild_communicator_from_spec(_COMM_SPEC)
        set_comm(_comm_obj)
        globals()["_comm_obj"] = _comm_obj
        logger.info("ChatCommunicator initialized successfully")
except Exception as _comm_err:
    logger.error(f"Communicator setup failed: {_comm_err}", exc_info=True)
    print(f"[ERROR] ChatCommunicator failed: {_comm_err}", file=sys.stderr)
    
# === END COMMUNICATOR SETUP ===
# === USER CODE START ===
''').replace('<GLOBALS_SRC>', globals_src).replace('<TOOL_IMPORTS_SRC>', imports_src)

def _build_iso_injected_header(*, globals_src: str, imports_src: str) -> str:
    """
    Build the executor-side runtime header.

    IMPORTANT:
    - No bootstrap of ModelService / KB / communicator here.
    - No _dump_delta_cache_file here.
      All privileged state (COMM, KB, secrets) lives in the supervisor.
    - Executor owns only:
        * OUT_DIR / WORKDIR (via ContextVars or env)
        * _PROGRESS + project_log
        * set_progress / done / fail that proxy to supervisor via io_tools.save_ret.
    """
    from textwrap import dedent
    return dedent('''\
# === AGENT-RUNTIME HEADER (auto-injected, do not edit) ===
from pathlib import Path
import json as _json
import os, asyncio, atexit, signal, sys, importlib, time
from kdcube_ai_app.apps.chat.sdk.runtime.run_ctx import OUTDIR_CV, WORKDIR_CV
from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import load_dynamic_module_from_file
from kdcube_ai_app.apps.chat.sdk.tools.io_tools import tools as agent_io_tools

import logging
import kdcube_ai_app.apps.utils.logging_config as logging_config

logging_config.configure_logging()
logger = logging.getLogger("agent.runtime")

# --- Directories / CV bootstrap ---
# Env is valid only at this isolated child-runtime boundary; hydrate CVs first.
try:
    if not OUTDIR_CV.get(""):
        od = os.environ.get("OUTPUT_DIR")
        if od:
            OUTDIR_CV.set(od)
    if not WORKDIR_CV.get(""):
        wd = os.environ.get("WORKDIR")
        if wd:
            WORKDIR_CV.set(wd)
except Exception:
    pass

OUTPUT_DIR = OUTDIR_CV.get()
if not OUTPUT_DIR:
    raise RuntimeError("OUTDIR_CV missing in run context")
OUT_DIR = Path(OUTPUT_DIR)
OUT = OUT_DIR

# --- Globals provided by parent (must come before alias imports) ---
<GLOBALS_SRC>

result_filename = (
    globals().get("RESULT_FILENAME")
    or os.environ.get("RESULT_FILENAME")
    or "result.json"
)

# --- Dyn tool modules pre-registration (by file path) ---
# CRITICAL: Load dynamic modules before import statements try to use them
_ALIAS_TO_DYN  = globals().get("TOOL_ALIAS_MAP", {}) or {}
_ALIAS_TO_FILE = globals().get("TOOL_MODULE_FILES", {}) or {}
_RAW_TOOL_SPECS = globals().get("RAW_TOOL_SPECS", []) or []

# Build a map from alias → module name for library modules
_alias_to_module: dict[str, str] = {}
for _spec in _RAW_TOOL_SPECS:
    if "module" in _spec and _spec.get("alias"):
        _alias_to_module[_spec["alias"]] = _spec["module"]

# Preload dyn alias modules
for _alias, _dyn_name in (_ALIAS_TO_DYN or {}).items():
    _path = (_ALIAS_TO_FILE or {}).get(_alias)
    
    # If path is None, try to resolve from RAW_TOOL_SPECS module name
    if not _path and _alias in _alias_to_module:
        _module_name = _alias_to_module[_alias]
        try:
            _spec_obj = importlib.util.find_spec(_module_name)
            if _spec_obj and _spec_obj.origin:
                _path = _spec_obj.origin
                logger.info(
                    f"[executor] resolved library module: "
                    f"{_alias} → {_module_name} → {_path}"
                )
        except Exception as _e:
            logger.error(
                f"[executor] failed to resolve module {_module_name}: {_e}",
                exc_info=True
            )
            continue
    
    if not _path:
        logger.warning(f"[executor] no path for alias {_alias}, skipping dyn load")
        continue
        
    try:
        load_dynamic_module_from_file(_dyn_name, _path)
        logger.info(f"[executor] Loaded dynamic module {_dyn_name} from {_path}")
    except Exception as e:
        logger.error(f"[executor] Failed to load {_dyn_name} from {_path}: {e}", exc_info=True)
        print(f"[ERROR] Module load failed: {_alias} -> {_dyn_name}: {e}", file=sys.stderr)

# --- Tool alias imports (auto-injected) ---
<TOOL_IMPORTS_SRC>

class _ToolAliasProxy:
    def __init__(self, alias: str):
        self._alias = str(alias or "").strip()

    def __getattr__(self, name: str):
        if not self._alias or not name or name.startswith("_"):
            raise AttributeError(name)

        tool_id = f"{self._alias}.{name}"

        async def _call(**kwargs):
            return await agent_io_tools.tool_call(
                fn=None,
                params=kwargs,
                tool_id=tool_id,
                call_reason=f"executor:{tool_id}",
            )

        _call.__name__ = name
        _call.__qualname__ = f"{self._alias}.{name}"
        _call.__module__ = self._alias
        return _call

for _alias in (_ALIAS_TO_DYN or {}).keys():
    if _alias and _alias not in globals():
        globals()[_alias] = _ToolAliasProxy(_alias)

# -------- Live progress cache (executor-local) --------
_PROGRESS = {
    "objective": "",
    "status": "In progress",
    "story": [],          # list[str]
    "out_dyn": {},        # slot_name -> slot dict (inline/file)
}
_FINALIZED = False  # prevents late checkpoints from overwriting the final result

def _build_project_log_md() -> str:
    lines = []
    lines.append("# Project Log")
    lines.append("")
    lines.append("## Objective")
    lines.append(str(_PROGRESS.get("objective", "")))
    lines.append("")
    lines.append("## Status")
    lines.append(str(_PROGRESS.get("status", "")))
    lines.append("")
    lines.append("## Story")
    story = " ".join(_PROGRESS.get("story") or [])
    lines.append(story)
    lines.append("")
    lines.append("## Produced Slots")

    for name, data in (_PROGRESS.get("out_dyn") or {}).items():
        if name == "project_log":
            continue
        t = (data.get("type") or "inline")
        desc = data.get("description", "")
        is_draft = data.get("draft", False)
        draft_marker = " [DRAFT]" if is_draft else ""

        lines.append(f"### {name} ({t}){draft_marker}")
        if desc:
            lines.append(desc)
        if t == "file":
            mime = data.get("mime", "")
            path = data.get("path", "")
            if mime:
                lines.append(f"**Mime:** {mime}")
            if path:
                lines.append(f"**Filename:** {path}")
        else:
            fmt = data.get("format", "")
            if fmt:
                lines.append(f"**Format:** {fmt}")

    return "\\n".join(lines).strip()

def _refresh_project_log_slot():
    """Keep 'project_log' as a first-class slot in _PROGRESS['out_dyn']."""
    od = _PROGRESS["out_dyn"]
    md = _build_project_log_md()
    od["project_log"] = {
        "type": "inline",
        "format": "markdown",
        "description": "Live run log",
        "value": md,
    }

async def set_progress(*, objective=None, status=None, story_append=None, out_dyn_patch=None, flush=False):
    if objective is not None:
        _PROGRESS["objective"] = str(objective)
    if status is not None:
        _PROGRESS["status"] = str(status)
    if story_append:
        if isinstance(story_append, (list, tuple)):
            _PROGRESS["story"].extend([str(s) for s in story_append])
        else:
            _PROGRESS["story"].append(str(story_append))
    if out_dyn_patch:
        od = _PROGRESS["out_dyn"]
        for k, v in (out_dyn_patch or {}).items():
            od[k] = v

    _refresh_project_log_slot()

    if flush and not globals().get("_FINALIZED", False):
        await _write_checkpoint(reason="progress", managed=True)

# initialize with an empty log so it's present even before first set_progress()
_refresh_project_log_slot()

async def _write_checkpoint(reason: str = "checkpoint", managed: bool = True):
    if globals().get("_FINALIZED", False):
        return
    try:
        _refresh_project_log_slot()
        g = globals()
        payload = {
            "ok": False,
            "objective": str(_PROGRESS.get("objective") or g.get("objective") or g.get("OBJECTIVE") or ""),
            "contract": (g.get("CONTRACT") or {}),
            "out_dyn": dict(_PROGRESS.get("out_dyn") or {}),
            "error": {
                "where": "runtime",
                "details": "",
                "error": reason,
                "description": reason,
                "managed": bool(managed),
            },
        }
        await agent_io_tools.save_ret(
            data=_json.dumps(payload, ensure_ascii=False),
            filename=result_filename,
        )
    except Exception:
        # best-effort only
        pass

async def done():
    # ensure latest log
    _refresh_project_log_slot()
    g = globals()
    status = (_PROGRESS.get("status") or "Completed")
    if status.lower().startswith("in progress"):
        _PROGRESS["status"] = "Completed"
        _refresh_project_log_slot()
    payload = {
        "ok": True,
        "objective": str(_PROGRESS.get("objective") or g.get("objective") or g.get("OBJECTIVE") or ""),
        "contract": (g.get("CONTRACT") or {}),
        "out_dyn": dict(_PROGRESS.get("out_dyn") or {}),
    }
    globals()["_FINALIZED"] = True  # set BEFORE writing final file
    try:
        return await agent_io_tools.save_ret(
            data=_json.dumps(payload, ensure_ascii=False),
            filename=result_filename,
        )
    except Exception:
        # nothing more we can do here
        return None

async def fail(description: str,
               where: str = "",
               error: str = "",
               details: str = "",
               managed: bool = True,
               out_dyn: dict | None = None):
    """
    Managed failure helper. Always writes result.json with a normalized envelope.
    Uses the canonical _PROGRESS['out_dyn'] which already contains 'project_log'.
    """
    _PROGRESS["status"] = "Failed"
    _refresh_project_log_slot()

    g = globals()
    payload = {
        "ok": False,
        "objective": str(_PROGRESS.get("objective") or description),
        "contract": (g.get("CONTRACT") or {}),
        "out_dyn": dict(_PROGRESS.get("out_dyn") or {}),
        "error": {
            "where": (where or "runtime"),
            "details": str(details or ""),
            "error": str(error or ""),
            "description": description,
            "managed": bool(managed),
        },
    }
    globals()["_FINALIZED"] = True  # set BEFORE writing final file
    try:
        return await agent_io_tools.save_ret(
            data=_json.dumps(payload, ensure_ascii=False),
            filename=result_filename,
        )
    except Exception:
        return None

def _on_term(signum, frame):
    """
    Handle SIGTERM/SIGINT by best-effort checkpoint and exit.
    Done/Fail remain executor responsibilities; supervisor is not involved here.
    """
    try:
        if globals().get("_FINALIZED", False):
            sys.exit(0)

        try:
            asyncio.run(_write_checkpoint(reason=f"signal:{signum}", managed=True))
        except Exception:
            pass
    finally:
        # standard Unix convention for "terminated by signal"
        sys.exit(128 + signum)

def _on_atexit():
    """
    Atexit marker. Should only run if done()/fail() wasn't called.
    DO NOT do async operations here - event loop may be closed.
    """
    try:
        if os.environ.get("EXEC_NO_UNEXPECTED_EXIT") == "1":
            return
        if globals().get("_FINALIZED", False):
            return

        marker_path = Path(os.environ.get("OUTPUT_DIR", ".")) / "unexpected_exit.txt"
        details = [
            "Process exiting without explicit done()/fail() call",
            f"_FINALIZED={globals().get('_FINALIZED', 'not set')}",
        ]
        marker_path.write_text("\\n".join(details), encoding="utf-8")
        print("[Runtime] " + details[0], file=sys.stderr)
    except Exception:
        # avoid raising from atexit
        pass

try:
    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)
except Exception:
    # e.g., not allowed in some embedding environments
    pass

atexit.register(_on_atexit)

# === END HEADER ===
# === USER CODE START ===
''').replace('<GLOBALS_SRC>', globals_src).replace('<TOOL_IMPORTS_SRC>', imports_src)

def _build_iso_injected_header_step_artifacts(*, globals_src: str, imports_src: str) -> str:
    """
    Build the executor-side runtime header.

    IMPORTANT:
    - No bootstrap of ModelService / KB / communicator here.
    - No _dump_delta_cache_file here.
      All privileged state (COMM, KB, secrets) lives in the supervisor.
    - Executor owns only:
        * OUTDIR / WORKDIR (via ContextVars or env)
        * _PROGRESS + project_log
        * set_progress / done / fail that proxy to supervisor via io_tools.save_ret.
    """
    from textwrap import dedent
    return dedent('''\
# === AGENT-RUNTIME HEADER (auto-injected, do not edit) ===
from pathlib import Path
import json as _json
import os, asyncio, atexit, signal, sys, importlib, time
from kdcube_ai_app.apps.chat.sdk.runtime.run_ctx import OUTDIR_CV, WORKDIR_CV
from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import load_dynamic_module_from_file
from kdcube_ai_app.apps.chat.sdk.tools.io_tools import tools as agent_io_tools

import logging
import kdcube_ai_app.apps.utils.logging_config as logging_config

logging_config.configure_logging()
logger = logging.getLogger("agent.runtime")

# --- Directories / CV bootstrap ---
# Env is valid only at this isolated child-runtime boundary; hydrate CVs first.
try:
    if not OUTDIR_CV.get(""):
        od = os.environ.get("OUTPUT_DIR")
        if od:
            OUTDIR_CV.set(od)
    if not WORKDIR_CV.get(""):
        wd = os.environ.get("WORKDIR")
        if wd:
            WORKDIR_CV.set(wd)
except Exception:
    pass

OUTPUT_DIR = OUTDIR_CV.get()
if not OUTPUT_DIR:
    raise RuntimeError("OUTDIR_CV missing in run context")
OUT_DIR = Path(OUTPUT_DIR)
OUT = OUT_DIR

# --- Globals provided by parent (must come before alias imports) ---
<GLOBALS_SRC>

result_filename = (
    globals().get("RESULT_FILENAME")
    or os.environ.get("RESULT_FILENAME")
    or "result.json"
)
print(f"Effective result filename: {result_filename}")

# --- Redirect user stdout/stderr to dedicated logs (after header prints) ---
_user_log_dir = Path(os.environ.get("LOG_DIR") or (OUT_DIR / "logs"))
try:
    _user_log_dir.mkdir(parents=True, exist_ok=True)
    _user_out = open(_user_log_dir / "user.log", "a", buffering=1)
    _exec_id = os.environ.get("EXECUTION_ID") or "unknown"
    _ts = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
    _banner = f"===== EXECUTION {_exec_id} START {_ts} =====\\n"
    _user_out.write(_banner)
    _user_log_mode = (os.environ.get("EXEC_USER_LOG_MODE") or "include_logging").strip().lower()
    sys.stdout = _user_out
    sys.stderr = _user_out
    try:
        import logging as _logging
        import logging.handlers as _logging_handlers
        _root = _logging.getLogger()
        _runtime_handler = None
        for _h in list(_root.handlers):
            if isinstance(_h, (_logging_handlers.RotatingFileHandler, _logging.FileHandler)) and _runtime_handler is None:
                _runtime_handler = _h
            _root.removeHandler(_h)
        _fmt = os.environ.get("LOG_FORMAT", "%(asctime)s - %(name)s - %(levelname)s - %(message)s")
        # Every handler installed here carries the request-trace fields, so a
        # LOG_FORMAT that names them (%(request_id)s, %(trace_segment)s, ...)
        # formats instead of raising on every record of the program's output.
        try:
            from kdcube_ai_app.apps.utils.logging_config import BundleContextFilter as _TraceFilter
        except Exception:
            _TraceFilter = None
        if _user_log_mode == "include_logging":
            _user_handler = _logging.StreamHandler(sys.stdout)
            _user_handler.setLevel(_root.level)
            _user_handler.setFormatter(_logging.Formatter(_fmt))
            if _TraceFilter is not None:
                _user_handler.addFilter(_TraceFilter())
            _root.addHandler(_user_handler)
        elif _runtime_handler:
            _root.addHandler(_runtime_handler)
        if _runtime_handler:
            for _name in (
                "agent.runtime",
                "py_code_exec",
                "py_code_exec_entry",
                "executor",
                "supervisor",
                "supervisor.entry",
            ):
                _lg = _logging.getLogger(_name)
                _lg.propagate = False
                _lg.addHandler(_runtime_handler)
        user_logger = _logging.getLogger("user")
        user_logger.setLevel(_root.level)
        user_logger.propagate = False
        _user_logger_handler = _logging.StreamHandler(sys.stdout)
        _user_logger_handler.setLevel(_root.level)
        _user_logger_handler.setFormatter(_logging.Formatter(_fmt))
        if _TraceFilter is not None:
            _user_logger_handler.addFilter(_TraceFilter())
        user_logger.addHandler(_user_logger_handler)
        user_logger.propagate = False
    except Exception:
        pass
    def _close_user_logs():
        try:
            _user_out.flush()
            _user_out.close()
        except Exception:
            pass
    atexit.register(_close_user_logs)
except Exception:
    pass

# --- Skills descriptor (if provided)
# Harmless no-op guard: executor doesn't use skills directly, but some tool modules
# import skills registry at load time. Pre-setting avoids any dependency on
# missing runtime context.
try:
    _skills_desc = globals().get("SKILLS_DESCRIPTOR") or {}
    if isinstance(_skills_desc, dict) and _skills_desc:
        from kdcube_ai_app.apps.chat.sdk.skills.skills_registry import set_skills_descriptor
        set_skills_descriptor(_skills_desc)
except Exception:
    pass

# --- Dyn tool modules pre-registration (by file path) ---
# CRITICAL: Load dynamic modules before import statements try to use them
_ALIAS_TO_DYN  = globals().get("TOOL_ALIAS_MAP", {}) or {}
_ALIAS_TO_FILE = globals().get("TOOL_MODULE_FILES", {}) or {}
_RAW_TOOL_SPECS = globals().get("RAW_TOOL_SPECS", []) or []

# Build alias -> module map for library modules (optional)
_alias_to_module: dict[str, str] = {}
for _spec in _RAW_TOOL_SPECS:
    if isinstance(_spec, dict) and _spec.get("alias") and _spec.get("module"):
        _alias_to_module[_spec["alias"]] = _spec["module"]

# Preload dyn alias modules
for _alias, _dyn_name in (_ALIAS_TO_DYN or {}).items():
    _path = (_ALIAS_TO_FILE or {}).get(_alias)
    
    # If path is None, try to resolve from RAW_TOOL_SPECS module name
    if not _path and _alias in _alias_to_module:
        _module_name = _alias_to_module[_alias]
        try:
            _spec_obj = importlib.util.find_spec(_module_name)
            if _spec_obj and _spec_obj.origin:
                _path = _spec_obj.origin
                logger.info(
                    f"[executor] resolved library module: "
                    f"{_alias} → {_module_name} → {_path}"
                )
        except Exception as _e:
            logger.error(
                f"[executor] failed to resolve module {_module_name}: {_e}",
                exc_info=True
            )
            continue
    
    if not _path:
        logger.warning(f"[executor] no path for alias {_alias}, skipping dyn load")
        continue
        
    try:
        load_dynamic_module_from_file(_dyn_name, _path)
        logger.info(f"[executor] Loaded dynamic module {_dyn_name} from {_path}")
    except Exception as e:
        logger.error(f"[executor] Failed to load {_dyn_name} from {_path}: {e}", exc_info=True)
        print(f"[ERROR] Module load failed: {_alias} -> {_dyn_name}: {e}", file=sys.stderr)

# --- Tool alias imports (auto-injected) ---
<TOOL_IMPORTS_SRC>

class _ToolAliasProxy:
    def __init__(self, alias: str):
        self._alias = str(alias or "").strip()

    def __getattr__(self, name: str):
        if not self._alias or not name or name.startswith("_"):
            raise AttributeError(name)

        tool_id = f"{self._alias}.{name}"

        async def _call(**kwargs):
            return await agent_io_tools.tool_call(
                fn=None,
                params=kwargs,
                tool_id=tool_id,
                call_reason=f"executor:{tool_id}",
            )

        _call.__name__ = name
        _call.__qualname__ = f"{self._alias}.{name}"
        _call.__module__ = self._alias
        return _call

for _alias in (_ALIAS_TO_DYN or {}).keys():
    if _alias and _alias not in globals():
        globals()[_alias] = _ToolAliasProxy(_alias)

# -------- Live progress cache (executor-local) --------
_PROGRESS = {
    "objective": "",
    "status": "In progress",
    "story": [],          # list[str]
    "out_dyn": {},        # artifact_id -> artifact payload (inline/file)
}
_FINALIZED = False  # prevents late checkpoints from overwriting the final result

def _build_project_log_md() -> str:
    lines = []
    lines.append("# Project Log")
    lines.append("")
    lines.append("## Objective")
    lines.append(str(_PROGRESS.get("objective", "")))
    lines.append("")
    lines.append("## Status")
    lines.append(str(_PROGRESS.get("status", "")))
    lines.append("")
    lines.append("## Story")
    story = " ".join(_PROGRESS.get("story") or [])
    lines.append(story)
    lines.append("")
    lines.append("## Produced Artifacts")

    for name, data in (_PROGRESS.get("out_dyn") or {}).items():
        if name == "project_log":
            continue
        t = (data.get("type") or "inline")
        desc = data.get("description", "")
        is_draft = bool(data.get("draft", False))
        draft_marker = " [DRAFT]" if is_draft else ""

        lines.append(f"### {name} ({t}){draft_marker}")
        if desc:
            lines.append(desc)
        if t == "file":
            mime = data.get("mime", "")
            path = data.get("path", "")
            if not isinstance(path, str) or not path:
                path = data.get("filename", "")
                if not isinstance(path, str):
                    path = ""
            if mime:
                lines.append(f"**Mime:** {mime}")
            if path:
                lines.append(f"**Filename:** {path}")
        else:
            fmt = data.get("format", "")
            if fmt:
                lines.append(f"**Format:** {fmt}")

    return "\\n".join(lines).strip()

def _refresh_project_log_slot():
    """Keep 'project_log' as a first-class slot in _PROGRESS['out_dyn']."""
    od = _PROGRESS["out_dyn"]
    md = _build_project_log_md()
    od["project_log"] = {
        "type": "inline",
        "format": "markdown",
        "description": "Live run log",
        "value": md,
    }

def _apply_artifact_update(artifact):
    """
    Accept either:
      A) Single artifact dict with ('name' or 'artifact_id') and 'type'
         -> stored under that id (without the name fields)
      B) Mapping dict: {artifact_id: artifact_payload, ...}
         -> each stored as-is
    """
    if artifact is None:
        return

    if not isinstance(artifact, dict):
        raise TypeError("artifact must be a dict")

    def _coerce_file_path(val):
        if isinstance(val, Path):
            return str(val)
        return val

    od = _PROGRESS["out_dyn"]

    # Case A: looks like a single artifact object
    if ("type" in artifact) and (("name" in artifact) or ("artifact_id" in artifact)):
        aid = artifact.get("name") or artifact.get("artifact_id")
        if not aid:
            raise ValueError("artifact missing name/artifact_id")
        obj = dict(artifact)
        obj.pop("name", None)
        obj.pop("artifact_id", None)
        if obj.get("type") == "file" and "path" in obj:
            obj["path"] = _coerce_file_path(obj.get("path"))
        od[str(aid)] = obj
        return

    # Case B: treat as mapping patch
    for k, v in artifact.items():
        if isinstance(v, dict) and v.get("type") == "file" and "path" in v:
            v = dict(v)
            v["path"] = _coerce_file_path(v.get("path"))
        od[str(k)] = v
    print(f"[Runtime] Applied artifact update: {artifact}")

async def _write_checkpoint(reason: str = "checkpoint", managed: bool = True):
    if globals().get("_FINALIZED", False):
        return
    try:
        _refresh_project_log_slot()
        g = globals()
        payload = {
            "ok": False,
            "objective": str(_PROGRESS.get("objective") or g.get("objective") or g.get("OBJECTIVE") or ""),
            "contract": (g.get("CONTRACT") or {}),
            "out_dyn": dict(_PROGRESS.get("out_dyn") or {}),
            "error": {
                "where": "runtime",
                "details": "",
                "error": reason,
                "description": reason,
                "managed": bool(managed),
            },
        }
        out_dyn = dict(_PROGRESS.get("out_dyn") or {})
        print(f"[Runtime] Writing checkpoint.out_dyn={out_dyn}")
        await agent_io_tools.save_ret(
            data=_json.dumps(payload, ensure_ascii=False),
            filename=result_filename,
            artifact_lvl="artifact",
        )
    except Exception:
        # best-effort only
        pass

async def set_progress(*, objective=None, status=None, story_append=None, artifact=None, flush: bool = False):
    if objective is not None:
        _PROGRESS["objective"] = str(objective)
    if status is not None:
        print(f"[Runtime] Progress status updated: {status}")
        _PROGRESS["status"] = str(status)

    if story_append:
        if isinstance(story_append, (list, tuple)):
            _PROGRESS["story"].extend([str(s) for s in story_append])
        else:
            _PROGRESS["story"].append(str(story_append))

    if artifact is not None:
        print(f"[Runtime] artifact update: {artifact}")
        _apply_artifact_update(artifact)
        print(f"[Runtime] artifact update completed: {artifact}")

    _refresh_project_log_slot()

    if flush and not globals().get("_FINALIZED", False):
        await _write_checkpoint(reason="progress", managed=True)

# ensure project_log exists from the start
_refresh_project_log_slot()

async def done():
    print("[Runtime] done() called, finalizing result")
    # ensure latest log
    _refresh_project_log_slot()
    g = globals()
    status = (_PROGRESS.get("status") or "Completed")
    if status.lower().startswith("in progress"):
        _PROGRESS["status"] = "Completed"
        _refresh_project_log_slot()
    out_dyn = dict(_PROGRESS.get("out_dyn") or {})
    payload = {
        "ok": True,
        "objective": str(_PROGRESS.get("objective") or g.get("objective") or g.get("OBJECTIVE") or ""),
        "contract": (g.get("CONTRACT") or {}),
        "out_dyn": out_dyn,
    }
    print(f"[Runtime] done(). out_dyn={out_dyn}")
    globals()["_FINALIZED"] = True  # set BEFORE writing final file
    try:
        return await agent_io_tools.save_ret(
            data=_json.dumps(payload, ensure_ascii=False),
            filename=result_filename,
            artifact_lvl="artifact",
        )
        print(f"[Runtime] done(). ret saved to {result_filename}")
    except Exception:
        # nothing more we can do here
        import traceback
        print(traceback.format_exc(), file=sys.stderr)
        return None

async def fail(description: str,
               where: str = "",
               error: str = "",
               details: str = "",
               managed: bool = True):
    """
    Managed failure helper. Always writes result.json with a normalized envelope.
    Uses the canonical _PROGRESS['out_dyn'] which already contains 'project_log'.
    """
    _PROGRESS["status"] = "Failed"
    _refresh_project_log_slot()

    g = globals()
    payload = {
        "ok": False,
        "objective": str(_PROGRESS.get("objective") or description),
        "contract": (g.get("CONTRACT") or {}),
        "out_dyn": dict(_PROGRESS.get("out_dyn") or {}),
        "error": {
            "where": (where or "runtime"),
            "details": str(details or ""),
            "error": str(error or ""),
            "description": description,
            "managed": bool(managed),
        },
    }
    globals()["_FINALIZED"] = True  # set BEFORE writing final file
    try:
        return await agent_io_tools.save_ret(
            data=_json.dumps(payload, ensure_ascii=False),
            filename=result_filename,
            artifact_lvl="artifact",
        )
    except Exception:
        return None

def _on_term(signum, frame):
    """
    Handle SIGTERM/SIGINT by best-effort checkpoint and exit.
    Done/Fail remain executor responsibilities; supervisor is not involved here.
    """
    try:
        if globals().get("_FINALIZED", False):
            sys.exit(0)

        try:
            asyncio.run(_write_checkpoint(reason=f"signal:{signum}", managed=True))
        except Exception:
            pass
    finally:
        # standard Unix convention for "terminated by signal"
        sys.exit(128 + signum)

def _on_atexit():
    """
    Atexit marker. Should only run if done()/fail() wasn't called.
    DO NOT do async operations here - event loop may be closed.
    """
    try:
        if os.environ.get("EXEC_NO_UNEXPECTED_EXIT") == "1":
            return
        if globals().get("_FINALIZED", False):
            return

        marker_path = Path(os.environ.get("OUTPUT_DIR", ".")) / "unexpected_exit.txt"
        details = [
            "Process exiting without explicit done()/fail() call",
            f"_FINALIZED={globals().get('_FINALIZED', 'not set')}",
        ]
        marker_path.write_text("\\n".join(details), encoding="utf-8")
        print("[Runtime] " + details[0], file=sys.stderr)
    except Exception:
        # avoid raising from atexit
        pass

try:
    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)
except Exception:
    # e.g., not allowed in some embedding environments
    pass

atexit.register(_on_atexit)

# === END HEADER ===
# === USER CODE START ===
''').replace('<GLOBALS_SRC>', globals_src).replace('<TOOL_IMPORTS_SRC>', imports_src)

class _InProcessRuntime:
    def __init__(self, logger: AgentLogger):
        self.log = logger or AgentLogger("tool_runtime")

    def _ensure_modules_on_sys_modules(self, modules: List[Tuple[str, object]]):
        """Make sure codegen can 'from <name> import tools as <alias>' for each module."""
        for name, mod in modules or []:
            if name and name not in sys.modules:
                sys.modules[name] = mod

    async def execute_py_code(
            self,
            *,
            workdir: pathlib.Path,
            output_dir: pathlib.Path,
            bundle_root: str|None,
            tool_modules: List[Tuple[str, object]],
            globals: Dict[str, Any] | None = None,
            isolation: Optional[Literal["none", "docker", "local", "fargate", "external"]] = "none",
            timeout_s: int = 90,
            extra_env: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """Execute workdir/main.py in an isolated runtime."""

        # Make a working copy so we don't mutate caller's dict
        g = dict(globals or {})
        exec_id = (extra_env or {}).get("EXECUTION_ID") or g.get("EXECUTION_ID") or g.get("RESULT_FILENAME")
        if not exec_id:
            exec_id = new_exec_id()
        if extra_env is None:
            extra_env = {}
        extra_env.setdefault("EXECUTION_ID", exec_id)

        # Compute tool module names (needed by both docker and local)
        alias_map = g.get("TOOL_ALIAS_MAP") or {}
        tool_module_names: List[str] = [name for name, _ in (tool_modules or []) if name]
        for dyn_name in alias_map.values():
            if dyn_name and dyn_name not in tool_module_names:
                tool_module_names.append(dyn_name)

        exec_runtime_cfg = resolve_exec_runtime_profile(
            runtime=g.get("EXEC_RUNTIME_CONFIG"),
            profile=None,
        )
        runtime_mode = ""
        if isinstance(exec_runtime_cfg, dict):
            mode_val = exec_runtime_cfg.get("mode")
            if isinstance(mode_val, str):
                runtime_mode = mode_val.strip().lower()
        if not runtime_mode:
            runtime_mode = (
                (extra_env or {}).get("EXEC_RUNTIME_MODE")
                or os.environ.get("EXEC_RUNTIME_MODE")
                or ""
            ).strip().lower()
        try:
            py_exec_cfg = get_settings().PLATFORM.EXEC.PY
        except Exception:
            py_exec_cfg = None
        platform_limit_env = (
            ("EXEC_MAX_FILE_BYTES", getattr(py_exec_cfg, "EXEC_MAX_FILE_BYTES", "100m")),
            ("EXEC_MAX_WORKSPACE_DELTA_BYTES", getattr(py_exec_cfg, "EXEC_MAX_WORKSPACE_DELTA_BYTES", "250m")),
            ("EXEC_MAX_WORKSPACE_BYTES", getattr(py_exec_cfg, "EXEC_MAX_WORKSPACE_BYTES", "")),
            (
                "EXEC_WORKSPACE_MONITOR_INTERVAL_S",
                getattr(py_exec_cfg, "EXEC_WORKSPACE_MONITOR_INTERVAL_S", 0.5),
            ),
        )
        for env_key, value in platform_limit_env:
            if value not in (None, ""):
                extra_env[env_key] = str(value).strip()

        limit_env_from_profile = (
            ("EXEC_MAX_FILE_BYTES", ("max_file_bytes",)),
            ("EXEC_MAX_WORKSPACE_DELTA_BYTES", ("max_exec_workspace_delta_bytes",)),
            ("EXEC_MAX_WORKSPACE_BYTES", ("max_workspace_bytes",)),
            ("EXEC_WORKSPACE_MONITOR_INTERVAL_S", ("workspace_monitor_interval_s",)),
        )
        for env_key, cfg_keys in limit_env_from_profile:
            value = _pick_runtime_cfg(exec_runtime_cfg, *cfg_keys)
            if value not in (None, ""):
                extra_env[env_key] = str(value).strip()

        # --- EXTERNAL BRANCH: distributed exec ---
        if isolation in ("fargate", "external") or runtime_mode in ("fargate", "external"):
            from kdcube_ai_app.apps.chat.sdk.runtime.external import fargate as fargate_runtime
            extra_env = extra_env or {}
            extra_env.setdefault("EXECUTION_SANDBOX", "fargate")
            return await fargate_runtime.run_py_in_fargate(
                workdir=workdir,
                outdir=output_dir,
                runtime_globals=g,
                tool_module_names=tool_module_names,
                logger=self.log,
                timeout_s=timeout_s,
                bundle_root=pathlib.Path(bundle_root).resolve() if bundle_root else None,
                extra_env=extra_env,
            )

        # --- DOCKER BRANCH: Just delegate, don't touch files ---
        if isolation == "docker":
            from kdcube_ai_app.apps.chat.sdk.runtime.external import docker as docker_runtime
            docker_image = str(
                _pick_runtime_cfg(exec_runtime_cfg, "image", "docker_image", "PY_CODE_EXEC_IMAGE")
                or ""
            ).strip() or None
            network_mode = str(
                _pick_runtime_cfg(
                    exec_runtime_cfg,
                    "network_mode",
                    "docker_network_mode",
                    "PY_CODE_EXEC_NETWORK_MODE",
                )
                or get_settings().PLATFORM.EXEC.PY.PY_CODE_EXEC_NETWORK_MODE
            ).strip() or "host"
            docker_extra_args: List[str] = []
            docker_cpus = _pick_runtime_cfg(exec_runtime_cfg, "cpus", "docker_cpus")
            if docker_cpus not in (None, ""):
                docker_extra_args.extend(["--cpus", str(docker_cpus).strip()])
            docker_memory = _pick_runtime_cfg(exec_runtime_cfg, "memory", "docker_memory")
            if docker_memory not in (None, ""):
                docker_extra_args.extend(["--memory", str(docker_memory).strip()])
            container_strategy = str(
                _pick_runtime_cfg(
                    exec_runtime_cfg,
                    "container_strategy",
                    "docker_container_strategy",
                    "executor_container_strategy",
                )
                or getattr(get_settings().PLATFORM.EXEC.PY, "PY_CODE_EXEC_CONTAINER_STRATEGY", "")
                or ""
            ).strip() or None
            docker_extra_args.extend(
                _as_runtime_arg_list(
                    _pick_runtime_cfg(
                        exec_runtime_cfg,
                        "extra_args",
                        "docker_args",
                        "extra_docker_args",
                    )
                )
            )
            extra_env = extra_env or {}
            extra_env.setdefault("EXECUTION_SANDBOX", "docker")
            # Docker will handle everything - just pass globals as-is
            # (including PORTABLE_SPEC which supervisor needs)
            return await docker_runtime.run_py_in_docker(
                workdir=workdir,
                outdir=output_dir,
                runtime_globals=g,  # Keep PORTABLE_SPEC in here!
                tool_module_names=tool_module_names,
                logger=self.log,
                image=docker_image,
                timeout_s=timeout_s,
                bundle_root=pathlib.Path(bundle_root).resolve() if bundle_root else None,
                extra_env=extra_env,  # propagate explicit env (e.g., EXECUTION_MODE)
                extra_docker_args=docker_extra_args or None,
                network_mode=network_mode,
                container_strategy=container_strategy,
            )

        # --- LOCAL BRANCH: Prepare file and run subprocess ---
        workdir.mkdir(parents=True, exist_ok=True)
        output_dir.mkdir(parents=True, exist_ok=True)

        main_path = workdir / "main.py"
        if not main_path.exists():
            raise FileNotFoundError(f"main.py not found in workdir: {workdir}")

        # Read & transform main.py
        src = main_path.read_text(encoding="utf-8")
        src = _fix_json_bools(src)
        src = _validate_and_report_fstring_issues(src, workdir)

        # Build imports for header
        imports_src = ""
        for alias, mod_name in (alias_map or {}).items():
            imports_src += f"\nfrom {mod_name} import tools as {alias}\n"

        # Build globals for header (exclude PORTABLE_SPEC from injected code)
        globals_src = ""
        for k, v in g.items():
            if k and k != "__name__" and k not in {"PORTABLE_SPEC", "PORTABLE_SPEC_JSON"}:
                globals_src += f"\n{k} = {repr(v)}\n"

        # Inject header
        injected_header = _build_injected_header(globals_src=globals_src, imports_src=imports_src)
        src = _inject_header_after_future(src, injected_header)
        main_path.write_text(src, encoding="utf-8")

        # Build subprocess env
        child_env = os.environ.copy()
        artifact_output_dir = artifact_outdir_for(output_dir)
        child_env["OUTPUT_DIR"] = str(artifact_output_dir)
        child_env[ARTIFACT_OUTPUT_ENV] = str(artifact_output_dir)
        child_env[RUNTIME_OUTPUT_ENV] = str(output_dir)
        child_env["WORKDIR"] = str(workdir)
        child_env["LOG_DIR"] = str(pathlib.Path(child_env.get("LOG_DIR") or (output_dir / "logs")))
        child_env["LOG_FILE_PREFIX"] = "executor"
        if extra_env:
            for k, v in extra_env.items():
                if k in {"WORKDIR", "OUTPUT_DIR", ARTIFACT_OUTPUT_ENV, RUNTIME_OUTPUT_ENV}:
                    continue
                child_env[k] = v

        # Serialize runtime_globals (KEEP PORTABLE_SPEC in it for bootstrap to use)
        ps = g.get("PORTABLE_SPEC_JSON") or g.get("PORTABLE_SPEC")
        if ps is not None:
            portable_spec_str = ps if isinstance(ps, str) else json.dumps(ps, ensure_ascii=False)
            child_env["PORTABLE_SPEC"] = portable_spec_str
        try:
            child_env["RUNTIME_GLOBALS_JSON"] = json.dumps(g, ensure_ascii=False, default=str)
        except Exception:
            pass
        skills_desc = g.get("SKILLS_DESCRIPTOR")
        if isinstance(skills_desc, dict) and skills_desc:
            try:
                child_env["SKILLS_DESCRIPTOR_JSON"] = json.dumps(skills_desc, ensure_ascii=False)
            except Exception:
                pass

        child_env["RUNTIME_TOOL_MODULES"] = json.dumps(tool_module_names, ensure_ascii=False)
        shutdown_candidates = list(tool_module_names) + ["kdcube_ai_app.apps.chat.sdk.retrieval.kb_client"]
        child_env["RUNTIME_SHUTDOWN_MODULES"] = json.dumps(shutdown_candidates, ensure_ascii=False)

        # Augment PYTHONPATH
        parents = _module_parent_dirs(tool_modules)
        file_parents: List[str] = []
        alias_files = g.get("TOOL_MODULE_FILES") or {}
        for _p in (alias_files or {}).values():
            if _p:
                file_parents.append(_import_root_for_module_file(pathlib.Path(_p).resolve()))

        seen = set()
        extra_paths: List[str] = []
        for d in [str(workdir)] + file_parents + parents:
            if d and d not in seen:
                extra_paths.append(d)
                seen.add(d)

        child_env["PYTHONPATH"] = os.pathsep.join(extra_paths + [child_env.get("PYTHONPATH", "")])

        # Run subprocess
        return await _run_subprocess(
            entry_path=main_path,
            cwd=output_dir,
            env=child_env,
            timeout_s=timeout_s,
            outdir=output_dir,
            allow_network=True,
            exec_id=exec_id,
        )

    async def run_tool_in_isolation(
            self,
            *,
            workdir: pathlib.Path,
            output_dir: pathlib.Path,
            bundle_root: str,
            tool_modules: List[Tuple[str, object]],
            tool_id: str,
            params: Dict[str, Any],
            call_reason: Optional[str] = None,
            globals: Dict[str, Any] | None = None,
            isolation: Optional[Literal["none", "docker", "local", "fargate", "external"]] = "none",
            timeout_s: int = 90,
    ) -> Dict[str, Any]:
        """
        Wrap a single tool call into main.py and execute it via execute_py_code.

        docker=False → local subprocess
        docker=True  → py-code-exec docker container
        """
        workdir.mkdir(parents=True, exist_ok=True)
        output_dir.mkdir(parents=True, exist_ok=True)

        params_json = json.dumps(params, ensure_ascii=False)

        main_py = f"""
import os, json, importlib, asyncio, sys
from pathlib import Path
from kdcube_ai_app.apps.chat.sdk.tools.io_tools import tools as agent_io_tools

TOOL_ID  = {tool_id!r}
PARAMS   = json.loads({params_json!r})
REASON   = {call_reason!r} or f"ReAct: {{TOOL_ID}}"

async def _main():
    from kdcube_ai_app.apps.chat.sdk.runtime.tool_subsystem import parse_tool_id
    origin, provider, func_name = parse_tool_id(TOOL_ID)
    fn = None
    if origin == "mod":
        if not provider or not func_name:
            raise ValueError(f"Unsupported tool id for iso_runtime: {{TOOL_ID}}")
        alias = provider

        # prefer alias symbol injected by the runtime header
        owner = globals().get(alias)

        # fallback 1: import alias module if available
        if owner is None:
            try:
                mod = importlib.import_module(alias)
                owner = getattr(mod, "tools", None) or mod
            except Exception:
                owner = None

        if owner is None:
            raise ImportError(f"Could not resolve tool owner for alias '{{alias}}'")

        fn = getattr(owner, func_name, None)
        if fn is None:
            raise AttributeError(f"Function '{{func_name}}' not found on alias '{{alias}}'")
    elif origin == "mcp":
        if not provider or not func_name:
            raise ValueError(f"Unsupported MCP tool id for iso_runtime: {{TOOL_ID}}")
        fn = None
    else:
        raise ValueError(f"Unsupported tool id for iso_runtime: {{TOOL_ID}}")

    # Execute via io_tools so the call is persisted to <sanitized>-<idx>.json and indexed
    await agent_io_tools.tool_call(
        fn=fn,
        params=PARAMS,
        call_reason=REASON,
        tool_id=TOOL_ID
    )

    # Mark this tool-only run as finalized so atexit doesn't warn about missing done()/fail()
    globals()["_FINALIZED"] = True

asyncio.run(_main())
"""
        (workdir / "main.py").write_text(main_py, encoding="utf-8")

        # keep the same subprocess plumbing as execute_py_code (header injection, bootstrap, alias maps, etc.)
        g = dict(globals or {})
        res = await self.execute_py_code(
            workdir=workdir,
            output_dir=output_dir,
            bundle_root=bundle_root,
            tool_modules=tool_modules,
            globals=g,
            isolation=isolation,
            timeout_s=timeout_s,
        )
        return res
