# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Elena Viter

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import pathlib
import subprocess
from dataclasses import dataclass
from typing import Optional, Dict, Iterator, Any, AsyncIterator, Iterable
import time
from contextlib import contextmanager, asynccontextmanager
from kdcube_ai_app.apps.chat.sdk.config import get_settings
from kdcube_ai_app.infra.plugin.git_bundle_checkout import clone_checkout, configure_checkout, refresh_checkout, source_sparse
from kdcube_ai_app.infra.plugin.git_bundle_process import run_git_process

from kdcube_ai_app.infra.git.auth import (
    build_git_env as _build_git_env,
    normalize_git_remote_url,
)
from kdcube_ai_app.infra.service_hub.inventory import AgentLogger
from kdcube_ai_app.storage.observed_file_locks import (
    lock_owner_summary,
    make_lock_metadata,
    observed_file_lock,
    observed_file_lock_async,
)
from kdcube_ai_app.storage.observed_redis_locks import observed_redis_lock_async
from kdcube_ai_app.storage.redis_lease import renew_redis_lease


@dataclass
class GitBundlePaths:
    repo_root: pathlib.Path
    bundle_root: pathlib.Path


@dataclass
class GitBundleCacheStatus:
    current: bool
    reason: str
    paths: GitBundlePaths
    marker: Optional[Dict[str, Any]] = None


def cache_reused_line(*, bundle_id: Optional[str], git_ref: Optional[str], git_subdir: Optional[str],
                      marker: Optional[Dict[str, Any]]) -> str:
    """The log line for an app served from a current cache: the same allow-listed fields as "cache marker
    written" (bundle, ref, subdir, commit) and nothing else from the marker, so a deployment's log attests every
    task that reused the shared cache after a restart or a scale-out (``kdcube info --remote``)."""
    commit = _clean_marker_value((marker or {}).get("commit"))
    return (f"[git.bundle] cache marker reused bundle={bundle_id} ref={git_ref or 'head'} "
            f"subdir={git_subdir or ''} commit={commit or 'unknown'} cache=reused")


_CACHE_MARKER_FILE = ".kdcube.git-bundle.json"
_CACHE_MARKER_SCHEMA = 1


def _missing_host_path_log_level() -> str:
    # Host-side paths document the host mount point for external runtimes.
    # They are not expected to exist inside the application container.
    if (
        pathlib.Path("/.dockerenv").exists()
        or os.getenv("ECS_CONTAINER_METADATA_URI_V4")
        or os.getenv("ECS_CONTAINER_METADATA_URI")
    ):
        return "DEBUG"
    return "WARNING"


class GitBundleCooldown(Exception):
    """Raised when a git bundle is in cooldown after failures."""


_FAIL_STATE: Dict[str, Dict[str, Any]] = {}


def _fail_key(*, git_url: str, bundle_id: str, git_ref: Optional[str]) -> str:
    repo = _repo_name_from_url(git_url)
    ref = _sanitize_ref(git_ref or "head")
    return f"{repo}::{bundle_id}::{ref}"


def _fail_backoff_initial() -> int:
    try:
        return get_settings().PLATFORM.APPLICATIONS.GIT.BUNDLE_GIT_FAIL_BACKOFF_SECONDS
    except Exception:
        return 60


def _fail_backoff_max() -> int:
    try:
        return get_settings().PLATFORM.APPLICATIONS.GIT.BUNDLE_GIT_FAIL_MAX_BACKOFF_SECONDS
    except Exception:
        return 300


def _check_fail_cooldown(key: str) -> None:
    state = _FAIL_STATE.get(key)
    if not state:
        return
    next_ts = state.get("next_ts", 0)
    if next_ts and time.time() < next_ts:
        raise GitBundleCooldown(state.get("last_error") or "git bundle in cooldown")


def _record_fail(key: str, err: Exception) -> None:
    now = time.time()
    state = _FAIL_STATE.get(key, {})
    prev_backoff = int(state.get("backoff", 0) or 0)
    backoff = prev_backoff * 2 if prev_backoff else _fail_backoff_initial()
    backoff = min(backoff, _fail_backoff_max())
    _FAIL_STATE[key] = {
        "backoff": backoff,
        "next_ts": now + backoff,
        "last_error": str(err),
        "last_ts": now,
    }


def _clear_fail(key: str) -> None:
    _FAIL_STATE.pop(key, None)


def resolve_bundles_root() -> pathlib.Path:
    """
    Resolve the non-managed local-path bundle root on the current host.
    Prefer the descriptor-backed local bundles root; fall back to the container
    non-managed bundles root.
    """
    settings = get_settings()
    host_root = str(getattr(settings, "HOST_BUNDLES_PATH", None) or "").strip()
    bundles_root = settings.PLATFORM.APPLICATIONS.BUNDLES_ROOT
    if host_root:
        host_path = pathlib.Path(host_root).expanduser()
        try:
            host_path = host_path.resolve()
        except Exception:
            pass
        if host_path.exists():
            return host_path
        log = AgentLogger("git.bundle")
        if bundles_root:
            log.log(
                f"HOST_BUNDLES_PATH points to missing path {host_path}; "
                f"using BUNDLES_ROOT={bundles_root}",
                level=_missing_host_path_log_level(),
            )
        else:
            log.log(
                f"HOST_BUNDLES_PATH points to missing path {host_path}; falling back to /bundles",
                level=_missing_host_path_log_level(),
            )
    root = bundles_root or "/bundles"
    return pathlib.Path(root).expanduser().resolve()


def resolve_managed_bundles_root() -> pathlib.Path:
    """
    Resolve the root used for platform-managed bundles materialized by KDCube.

    Preferred order:
    1. HOST_MANAGED_BUNDLES_PATH (host filesystem)
    2. MANAGED_BUNDLES_ROOT (container path)

    Managed bundles include git-resolved bundles and platform-shipped example
    bundles. User-managed local path bundles stay under the non-managed root.
    """
    settings = get_settings()
    host_root = str(getattr(settings, "HOST_MANAGED_BUNDLES_PATH", None) or "").strip()
    agentic_root = str(getattr(settings.PLATFORM.APPLICATIONS, "MANAGED_BUNDLES_ROOT", None) or "").strip()
    if host_root:
        host_path = pathlib.Path(host_root).expanduser()
        try:
            host_path = host_path.resolve()
        except Exception:
            pass
        if host_path.exists():
            return host_path
        log = AgentLogger("git.bundle")
        if agentic_root:
            log.log(
                f"HOST_MANAGED_BUNDLES_PATH points to missing path {host_path}; "
                f"using MANAGED_BUNDLES_ROOT={agentic_root}",
                level=_missing_host_path_log_level(),
            )
        else:
            log.log(
                f"HOST_MANAGED_BUNDLES_PATH points to missing path {host_path}; "
                "falling back to /managed-bundles",
                level=_missing_host_path_log_level(),
            )
    if agentic_root:
        return pathlib.Path(agentic_root).expanduser().resolve()
    return pathlib.Path("/managed-bundles").expanduser().resolve()


def _repo_name_from_url(url: str) -> str:
    name = (url or "").rstrip("/").split("/")[-1] or "bundle"
    if name.endswith(".git"):
        name = name[:-4]
    return name or "bundle"

def _sanitize_ref(ref: str) -> str:
    safe = "".join(ch if ch.isalnum() or ch in ("-", "_", ".") else "-" for ch in (ref or ""))
    safe = safe.strip("-_")
    return safe or "head"

def _atomic_dir_name(base_dir: str) -> str:
    return f".{base_dir}.tmp-{os.getpid()}-{time.time_ns()}"

def _lock_dir(root: pathlib.Path) -> pathlib.Path:
    lock_dir = root / ".bundle-locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    return lock_dir

def _lock_file_name(bundle_id: str, git_ref: Optional[str]) -> str:
    base = _bundle_dir_name(bundle_id, git_ref)
    safe = "".join(ch if ch.isalnum() or ch in ("-", "_", ".") else "-" for ch in base)
    return f"{safe}.lock"

def _instance_id_for_metadata() -> str:
    try:
        instance_id = str(get_settings().INSTANCE_ID or "").strip()
        if instance_id:
            return instance_id
    except Exception:
        pass
    return os.environ.get("INSTANCE_ID") or os.environ.get("HOSTNAME") or "unknown"

def _bundle_lock_resource_id(bundle_id: str, git_ref: Optional[str]) -> str:
    return f"git-bundle:{bundle_id}:{_sanitize_ref(git_ref or 'head')}"

def _log_bundle_lock_wait(
    lock_path: pathlib.Path,
    metadata: Optional[Dict[str, Any]],
    age: Optional[float],
    *,
    bundle_id: str,
    git_ref: Optional[str],
) -> None:
    owner = lock_owner_summary(metadata)
    age_text = f"{age:.1f}s" if age is not None else "unknown"
    AgentLogger("git.bundle").log(
        f"[git.bundle] waiting for bundle lock bundle={bundle_id} ref={git_ref or 'head'} "
        f"age={age_text} lock={lock_path}{owner}",
        level="WARNING",
    )

@contextmanager
def _bundle_lock(*, bundle_id: str, git_ref: Optional[str], bundles_root: pathlib.Path) -> Iterator[None]:
    lock_path = _lock_dir(bundles_root) / _lock_file_name(bundle_id, git_ref)
    with observed_file_lock(
        lock_path=lock_path,
        resource_id=_bundle_lock_resource_id(bundle_id, git_ref),
        operation="git.bundle.materialize",
        instance_id=_instance_id_for_metadata(),
        on_wait=lambda path, metadata, age: _log_bundle_lock_wait(
            path,
            metadata,
            age,
            bundle_id=bundle_id,
            git_ref=git_ref,
        ),
        wait_seconds=max(_redis_lock_wait(), _git_command_timeout() + 30),
    ):
        yield

def _redis_lock_enabled() -> bool:
    return get_settings().PLATFORM.APPLICATIONS.GIT.BUNDLE_GIT_REDIS_LOCK

def _redis_lock_ttl() -> int:
    try:
        return get_settings().PLATFORM.APPLICATIONS.GIT.BUNDLE_GIT_REDIS_LOCK_TTL_SECONDS
    except Exception:
        return 300

def _redis_lock_wait() -> int:
    try:
        return get_settings().PLATFORM.APPLICATIONS.GIT.BUNDLE_GIT_REDIS_LOCK_WAIT_SECONDS
    except Exception:
        return 60

def _git_command_timeout() -> int:
    raw = os.environ.get("BUNDLE_GIT_COMMAND_TIMEOUT_SECONDS")
    if raw:
        try:
            value = int(raw)
            return value if value > 0 else 120
        except Exception:
            return 120
    try:
        value = int(get_settings().PLATFORM.APPLICATIONS.GIT.BUNDLE_GIT_COMMAND_TIMEOUT_SECONDS)
        return value if value > 0 else 120
    except Exception:
        return 120

def _redis_lock_key(bundle_id: str, git_ref: Optional[str]) -> str:
    tenant = "default"
    project = "default"
    try:
        settings = get_settings()
        tenant = settings.TENANT
        project = settings.PROJECT
    except Exception:
        pass
    ref = _sanitize_ref(git_ref or "head")
    # This segment is intentionally constant. The owner identity belongs in the
    # value/metadata, not in the key; otherwise ECS tasks do not coordinate.
    return f"kdcube:bundles:git-lock:{tenant}:{project}:shared:{bundle_id}:{ref}"

def _redis_lock_metadata(bundle_id: str, git_ref: Optional[str], owner_token: str) -> Dict[str, Any]:
    return make_lock_metadata(
        resource_id=_bundle_lock_resource_id(bundle_id, git_ref),
        owner_token=owner_token,
        operation="git.bundle.redis-lock",
        instance_id=_instance_id_for_metadata(),
        extra={"bundle_id": bundle_id, "git_ref": git_ref or "head"},
    )

def _log_redis_lock_wait(key: str, metadata: Optional[Dict[str, Any]], age: Optional[float]) -> None:
    age_text = f"{age:.1f}s" if age is not None else "unknown"
    AgentLogger("git.bundle").log(
        f"[git.bundle] waiting for redis bundle lock key={key} age={age_text}{lock_owner_summary(metadata)}",
        level="WARNING",
    )

@asynccontextmanager
async def _async_bundle_lock(
    *,
    bundle_id: str,
    git_ref: Optional[str],
    bundles_root: pathlib.Path,
) -> AsyncIterator[None]:
    lock_path = _lock_dir(bundles_root) / _lock_file_name(bundle_id, git_ref)
    async with observed_file_lock_async(
        lock_path=lock_path,
        resource_id=_bundle_lock_resource_id(bundle_id, git_ref),
        operation="git.bundle.materialize",
        instance_id=_instance_id_for_metadata(),
        on_wait=lambda path, metadata, age: _log_bundle_lock_wait(
            path,
            metadata,
            age,
            bundle_id=bundle_id,
            git_ref=git_ref,
        ),
        wait_seconds=max(_redis_lock_wait(), _git_command_timeout() + 30),
    ):
        yield


@asynccontextmanager
async def _async_redis_bundle_lock(*, bundle_id: str, git_ref: Optional[str]) -> AsyncIterator[None]:
    if not _redis_lock_enabled():
        yield
        return
    try:
        from kdcube_ai_app.infra.redis.client import create_async_redis_client
    except Exception:
        yield
        return
    redis_url = str(getattr(get_settings(), "REDIS_URL", None) or "").strip()
    if not redis_url:
        yield
        return
    client = None
    key = _redis_lock_key(bundle_id, git_ref)
    token = os.urandom(16).hex()
    try:
        client = create_async_redis_client(
            redis_url,
            decode_responses=True,
            client_name_kind="git_bundle_lock",
        )
        ttl_seconds = _redis_lock_ttl()
        async with observed_redis_lock_async(
            client=client,
            key=key,
            metadata=_redis_lock_metadata(bundle_id, git_ref, token),
            ttl_seconds=ttl_seconds,
            wait_seconds=_redis_lock_wait(),
            on_wait=_log_redis_lock_wait,
        ) as value:
            async with renew_redis_lease(
                client=client, key=key, value=value, ttl_seconds=ttl_seconds,
            ):
                yield
    finally:
        if client is not None:
            try:
                await client.aclose()
            except Exception:
                pass


def _bundle_dir_name(bundle_id: str, git_ref: Optional[str]) -> str:
    ref = (git_ref or "").strip()
    if not ref:
        return bundle_id
    return f"{bundle_id}__{_sanitize_ref(ref)}"

def _bundle_dir_name_for_git(bundle_id: Optional[str], git_url: str, git_ref: Optional[str]) -> str:
    repo = _repo_name_from_url(git_url)
    bid = (bundle_id or "").strip() or repo
    base = f"{repo}__{bid}" if bid and bid != repo else repo
    ref = (git_ref or "").strip()
    if not ref:
        return base
    return f"{base}__{_sanitize_ref(ref)}"


def bundle_dir_for_git(bundle_id: str, git_ref: Optional[str] = None, git_url: Optional[str] = None, *, sparse_subdir: Optional[str] = None) -> str:
    """
    Public helper to compute base directory name for a git bundle.
    If git_url is provided, the repo name is included in the directory.
    """
    bid = (bundle_id or "").strip() or "bundle"
    base = _bundle_dir_name_for_git(bid, git_url, git_ref) if git_url else _bundle_dir_name(bid, git_ref)
    if sparse_subdir:
        digest = hashlib.sha256(str(sparse_subdir).strip().encode("utf-8")).hexdigest()[:12]
        base += f"__sparse-{digest}"
    return base


def compute_git_bundle_paths(
    *,
    bundle_id: Optional[str],
    git_url: str,
    git_ref: Optional[str] = None,
    git_subdir: Optional[str] = None,
    bundles_root: Optional[pathlib.Path] = None,
    sparse: bool = False,
) -> GitBundlePaths:
    root = bundles_root or resolve_managed_bundles_root()
    bid = (bundle_id or "").strip()
    folder = bundle_dir_for_git(bid or _repo_name_from_url(git_url), git_ref, git_url,
                                sparse_subdir=git_subdir if sparse else None)
    repo_root = (root / folder).resolve()
    if git_subdir:
        bundle_root = (repo_root / git_subdir).resolve()
    else:
        bundle_root = repo_root
    return GitBundlePaths(repo_root=repo_root, bundle_root=bundle_root)


def _marker_path(repo_root: pathlib.Path) -> pathlib.Path:
    return repo_root / _CACHE_MARKER_FILE


def _clean_marker_value(value: Optional[str]) -> str:
    return str(value or "").strip()


def _expected_cache_marker(
    *,
    bundle_id: str,
    git_url: str,
    normalized_git_url: str,
    git_ref: Optional[str],
    git_subdir: Optional[str],
    commit: Optional[str] = None,
) -> Dict[str, Any]:
    marker: Dict[str, Any] = {
        "schema": _CACHE_MARKER_SCHEMA,
        "bundle_id": _clean_marker_value(bundle_id),
        "git_url": _clean_marker_value(git_url),
        "normalized_git_url": _clean_marker_value(normalized_git_url),
        "git_ref": _clean_marker_value(git_ref),
        "git_subdir": _clean_marker_value(git_subdir),
    }
    if commit:
        marker["commit"] = _clean_marker_value(commit)
    return marker


def _read_cache_marker(repo_root: pathlib.Path) -> tuple[Optional[Dict[str, Any]], Optional[str]]:
    marker_file = _marker_path(repo_root)
    if not marker_file.exists():
        return None, "missing_marker"
    try:
        raw = json.loads(marker_file.read_text(encoding="utf-8"))
    except Exception:
        return None, "marker_invalid_json"
    if not isinstance(raw, dict):
        return None, "marker_invalid_type"
    return raw, None


def _write_cache_marker(
    *,
    repo_root: pathlib.Path,
    bundle_id: str,
    git_url: str,
    normalized_git_url: str,
    git_ref: Optional[str],
    git_subdir: Optional[str],
    commit: Optional[str],
    sparse: Optional[bool] = None,
) -> None:
    marker = _expected_cache_marker(
        bundle_id=bundle_id,
        git_url=git_url,
        normalized_git_url=normalized_git_url,
        git_ref=git_ref,
        git_subdir=git_subdir,
        commit=commit,
    )
    if sparse is not None:
        marker["requested_sparse"] = sparse
    marker_file = _marker_path(repo_root)
    marker_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = marker_file.with_name(f".{marker_file.name}.tmp.{os.getpid()}.{time.time_ns()}")
    tmp.write_text(json.dumps(marker, sort_keys=True, indent=2), encoding="utf-8")
    tmp.replace(marker_file)


def _marker_mismatch_reason(
    marker: Dict[str, Any],
    *,
    bundle_id: str,
    normalized_git_url: str,
    git_ref: Optional[str],
    git_subdir: Optional[str],
) -> Optional[str]:
    expected = {
        "schema": _CACHE_MARKER_SCHEMA,
        "bundle_id": _clean_marker_value(bundle_id),
        "normalized_git_url": _clean_marker_value(normalized_git_url),
        "git_ref": _clean_marker_value(git_ref),
        "git_subdir": _clean_marker_value(git_subdir),
    }
    for key, value in expected.items():
        if marker.get(key) != value:
            return f"{key}_mismatch"
    return None


async def git_bundle_cache_status(
    *,
    bundle_id: Optional[str],
    git_url: str,
    git_ref: Optional[str] = None,
    git_subdir: Optional[str] = None,
    bundles_root: Optional[pathlib.Path] = None,
    sparse: Optional[bool] = None,
) -> GitBundleCacheStatus:
    bid = (bundle_id or "").strip() or _repo_name_from_url(git_url)
    normalized_git_url = await normalize_git_remote_url(git_url)
    paths = compute_git_bundle_paths(
        bundle_id=bid,
        git_url=normalized_git_url,
        git_ref=git_ref,
        git_subdir=git_subdir,
        bundles_root=bundles_root,
        sparse=bool(sparse),
    )
    if not paths.repo_root.exists():
        return GitBundleCacheStatus(False, "repo_missing", paths)
    if not (paths.repo_root / ".git").exists():
        return GitBundleCacheStatus(False, "git_dir_missing", paths)
    if not paths.bundle_root.exists():
        return GitBundleCacheStatus(False, "bundle_subdir_missing", paths)

    marker, marker_error = _read_cache_marker(paths.repo_root)
    if marker_error:
        return GitBundleCacheStatus(False, marker_error, paths)
    assert marker is not None

    mismatch = _marker_mismatch_reason(
        marker,
        bundle_id=bid,
        normalized_git_url=normalized_git_url,
        git_ref=git_ref,
        git_subdir=git_subdir,
    )
    if mismatch:
        return GitBundleCacheStatus(False, mismatch, paths, marker=marker)

    if sparse is not None and marker.get("requested_sparse") is not sparse:
        return GitBundleCacheStatus(False, "sparse_policy_mismatch", paths, marker=marker)

    marker_commit = _clean_marker_value(marker.get("commit"))
    if not marker_commit:
        return GitBundleCacheStatus(False, "commit_missing", paths, marker=marker)
    try:
        proc = await _run_git_capture_async(
            ["git", "-C", str(paths.repo_root), "rev-parse", "HEAD"],
            check=True,
        )
        current_commit = (proc.stdout or "").strip()
    except Exception:
        return GitBundleCacheStatus(False, "commit_unreadable", paths, marker=marker)
    if current_commit != marker_commit:
        return GitBundleCacheStatus(False, "commit_mismatch", paths, marker=marker)

    return GitBundleCacheStatus(True, "current", paths, marker=marker)


async def invalidate_git_bundle_cache(
    *,
    bundle_id: Optional[str],
    git_url: str,
    git_ref: Optional[str] = None,
    git_subdir: Optional[str] = None,
    bundles_root: Optional[pathlib.Path] = None,
    logger: Optional[AgentLogger] = None,
    sparse: bool = False,
) -> bool:
    """Make the next ``ensure_git_bundle`` converge with the remote.

    The cache marker equates "current" with "marker commit == local HEAD".
    That is right for a ref pinned to a commit — nothing can have moved — and
    permanently wrong for a BRANCH: after the first materialization the marker
    always matches HEAD, so the clone is declared current forever and the
    fetch/reset step never runs again. Seen live: a store clone serving a
    branch sat 114 commits behind origin while every sync reported success,
    because the sync's ensure returned on ``status.current`` before fetching.

    Removing the marker is the narrow, honest invalidation: ensure's cache
    status reads ``missing_marker``, stops trusting the clone, and re-drives
    the fetch + ``checkout --force`` + ``reset --hard origin/<ref>``. That
    reset is DESTRUCTIVE to local work in the clone — the caller owns the
    dirty/ahead guard and must have cleared it before calling this. This
    function only makes staleness visible; it never checks.

    Returns whether a marker existed to remove.
    """
    log = logger or AgentLogger("git.bundle")
    bid = (bundle_id or "").strip() or _repo_name_from_url(git_url)
    normalized_git_url = await normalize_git_remote_url(git_url)
    root = bundles_root or resolve_managed_bundles_root()
    async with _async_redis_bundle_lock(bundle_id=bid, git_ref=git_ref):
        async with _async_bundle_lock(bundle_id=bid, git_ref=git_ref, bundles_root=root):
            paths = compute_git_bundle_paths(
                bundle_id=bid,
                git_url=normalized_git_url,
                git_ref=git_ref,
                git_subdir=git_subdir,
                bundles_root=root,
                sparse=bool(sparse),
            )
            marker_file = _marker_path(paths.repo_root)
            if not marker_file.exists():
                return False
            marker_file.unlink(missing_ok=True)
            log.log(
                f"[git.bundle] cache marker invalidated for {bid} "
                f"(ref={git_ref or 'default'}) — the next ensure converges "
                "with the remote",
                level="INFO",
            )
            return True


async def _clone_maybe_sparse(
    *, git_url: str, dest: pathlib.Path, git_subdir: Optional[str],
    depth: Optional[int], logger: Any, env: Optional[Dict[str, str]],
    sparse: bool = False, git_ref: Optional[str] = None,
) -> None:
    await clone_checkout(
        git_url=git_url, dest=dest, git_subdir=git_subdir, git_ref=git_ref,
        depth=depth, sparse=sparse, run=_run_git_async, env=env, logger=logger,
    )


async def _run_git_async(
    args: list[str],
    *,
    logger: Optional[AgentLogger] = None,
    env: Optional[Dict[str, str]] = None,
) -> subprocess.CompletedProcess[str]:
    log = logger or AgentLogger("git.bundle")
    timeout = _git_command_timeout()
    try:
        proc = await run_git_process(args, env=env, timeout=timeout)
    except TimeoutError:
        log.log(
            f"[git.bundle] command timed out after {timeout}s: {' '.join(args)}",
            level="ERROR",
        )
        raise
    stdout = proc.stdout.strip()
    stderr = proc.stderr.strip()
    if proc.returncode != 0:
        msg = stderr or stdout or f"exit {proc.returncode}"
        log.log(f"[git.bundle] command failed: {' '.join(args)} :: {msg}", level="ERROR")
        raise subprocess.CalledProcessError(proc.returncode or 1, args, output=stdout, stderr=stderr)
    if stdout:
        log.log(stdout, level="INFO")
    if stderr:
        log.log(stderr, level="WARNING")
    return subprocess.CompletedProcess(args, proc.returncode, stdout=stdout, stderr=stderr)


async def _run_git_capture_async(
    args: list[str],
    *,
    env: Optional[Dict[str, str]] = None,
    check: bool = True,
) -> subprocess.CompletedProcess:
    proc = await run_git_process(args, env=env, timeout=_git_command_timeout())
    stdout, stderr = proc.stdout, proc.stderr
    if check and proc.returncode != 0:
        raise subprocess.CalledProcessError(proc.returncode or 1, args, output=stdout, stderr=stderr)
    return subprocess.CompletedProcess(args, proc.returncode or 0, stdout=stdout, stderr=stderr)


async def _current_branch_name_async(repo_root: pathlib.Path, *, env: Optional[Dict[str, str]] = None) -> Optional[str]:
    try:
        proc = await _run_git_capture_async(
            ["git", "-C", str(repo_root), "symbolic-ref", "--quiet", "--short", "HEAD"],
            check=True,
            env=env,
        )
    except subprocess.CalledProcessError:
        return None
    branch = (proc.stdout or "").strip()
    return branch or None


def cleanup_old_git_bundles(
    *,
    bundle_id: str,
    bundles_root: Optional[pathlib.Path] = None,
    keep: Optional[int] = None,
    ttl_hours: Optional[int] = None,
    active_paths: Optional[Iterable[str]] = None,
    logger: Optional[AgentLogger] = None,
) -> int:
    """
    Remove old atomic bundle dirs. Returns number removed.
    """
    log = logger or AgentLogger("git.bundle")
    root = (bundles_root or resolve_managed_bundles_root()).resolve()
    keep = keep if keep is not None else get_settings().PLATFORM.APPLICATIONS.GIT.BUNDLE_GIT_KEEP
    ttl_hours = ttl_hours if ttl_hours is not None else get_settings().PLATFORM.APPLICATIONS.GIT.BUNDLE_GIT_TTL_HOURS
    prefix = f"{bundle_id}__"
    if not root.exists():
        return 0
    candidates = []
    active_set: set[pathlib.Path] = set()
    if active_paths:
        for ap in active_paths:
            try:
                active_set.add(pathlib.Path(ap).resolve())
            except Exception:
                continue
    for p in root.iterdir():
        if not p.is_dir():
            continue
        if not p.name.startswith(prefix):
            continue
        # A full cache's prefix also precedes its sparse variants. Each
        # shape owns its retention count and TTL independently.
        if p.name[len(prefix):].startswith("sparse-"):
            continue
        # Try to parse timestamp suffix: ...__YYYYmmdd-HHMMSS
        parts = p.name.split("__")
        ts = parts[-1] if len(parts) >= 3 else ""
        candidates.append((p, ts))
    # Sort by timestamp if present, else mtime
    def _sort_key(item):
        p, ts = item
        if ts and len(ts) >= 15:
            return ts
        try:
            return str(int(p.stat().st_mtime))
        except Exception:
            return "0"
    candidates.sort(key=_sort_key, reverse=True)

    removed = 0
    def _is_active_dir(p: pathlib.Path) -> bool:
        if not active_set:
            return False
        for ap in active_set:
            try:
                ap.relative_to(p)
                return True
            except Exception:
                continue
        return False

    # TTL cleanup
    if ttl_hours and ttl_hours > 0:
        import time as _time
        cutoff = _time.time() - (ttl_hours * 3600)
        for p, _ in list(candidates):
            try:
                if _is_active_dir(p):
                    continue
                if p.stat().st_mtime < cutoff:
                    _delete_dir(p)
                    removed += 1
                    candidates = [(x, ts) for x, ts in candidates if x != p]
            except Exception:
                continue
    # Keep-N cleanup
    for p, _ in candidates[keep:]:
        try:
            if _is_active_dir(p):
                continue
            _delete_dir(p)
            removed += 1
        except Exception:
            continue
    if removed:
        log.log(f"[git.bundle] cleaned {removed} old bundles for {bundle_id}", level="INFO")
    return removed


async def ensure_git_bundle(
    *,
    bundle_id: Optional[str],
    git_url: str,
    git_ref: Optional[str] = None,
    git_subdir: Optional[str] = None,
    bundles_root: Optional[pathlib.Path] = None,
    logger: Optional[AgentLogger] = None,
    atomic: bool = False,
    sparse: bool = False,
    depth: Optional[int] = None,
) -> GitBundlePaths:
    """
    Async git bundle materializer.

    Git subprocesses use asyncio.create_subprocess_exec() with bounded timeouts.
    Filesystem operations are still local/EFS operations, but the network/process
    waits do not block the event loop.
    """
    log = logger or AgentLogger("git.bundle")
    sparse = bool(sparse and git_subdir)
    if depth is None and sparse and git_subdir:
        depth = 1
    bundle_id = (bundle_id or "").strip() or _repo_name_from_url(git_url)
    normalized_git_url = await normalize_git_remote_url(git_url)
    if normalized_git_url != git_url:
        log.log(f"[git.bundle] using HTTPS for {git_url}", level="INFO")
        git_url = normalized_git_url
    root = bundles_root or resolve_managed_bundles_root()
    fail_key = _fail_key(git_url=git_url, bundle_id=bundle_id, git_ref=git_ref)
    _check_fail_cooldown(fail_key)
    force_pull = get_settings().PLATFORM.APPLICATIONS.GIT.BUNDLE_GIT_ALWAYS_PULL
    async with _async_redis_bundle_lock(bundle_id=bundle_id, git_ref=git_ref):
        async with _async_bundle_lock(bundle_id=bundle_id, git_ref=git_ref, bundles_root=root):
            try:
                paths = compute_git_bundle_paths(
                    bundle_id=bundle_id,
                    git_url=git_url,
                    git_ref=git_ref,
                    git_subdir=git_subdir,
                    bundles_root=root,
                    sparse=sparse,
                )
                repo_root = paths.repo_root
                repo_root.parent.mkdir(parents=True, exist_ok=True)
                env = await _build_git_env(git_url=git_url)

                fetched_requested_ref = False
                git_dir = repo_root / ".git"
                if git_dir.exists() and not force_pull:
                    status = await git_bundle_cache_status(
                        bundle_id=bundle_id,
                        git_url=git_url,
                        git_ref=git_ref,
                        git_subdir=git_subdir,
                        bundles_root=root,
                        sparse=sparse,
                    )
                    if status.current:
                        _clear_fail(fail_key)
                        log.log(cache_reused_line(bundle_id=bundle_id, git_ref=git_ref, git_subdir=git_subdir,
                                                  marker=status.marker), level="INFO")
                        return paths
                    log.log(
                        f"[git.bundle] existing cache is not current for {bundle_id}: "
                        f"reason={status.reason} repo={status.paths.repo_root}",
                        level="WARNING",
                    )
                if not git_dir.exists():
                    if atomic:
                        tmp_root = repo_root.parent / _atomic_dir_name(repo_root.name)
                        log.log(f"[git.bundle] cloning {git_url} -> {tmp_root}", level="INFO")
                        await _clone_maybe_sparse(
                            git_url=git_url, dest=tmp_root, git_subdir=git_subdir,
                            depth=depth, logger=log, env=env, sparse=sparse, git_ref=git_ref,
                        )
                        try:
                            tmp_root.rename(repo_root)
                        except Exception:
                            repo_root = tmp_root
                            paths = compute_git_bundle_paths(
                                bundle_id=repo_root.name,
                                git_url=git_url,
                                git_ref=git_ref,
                                git_subdir=git_subdir,
                                bundles_root=repo_root.parent,
                                sparse=sparse,
                            )
                    else:
                        log.log(f"[git.bundle] cloning {git_url} -> {repo_root}", level="INFO")
                        await _clone_maybe_sparse(
                            git_url=git_url, dest=repo_root, git_subdir=git_subdir,
                            depth=depth, logger=log, env=env, sparse=sparse, git_ref=git_ref,
                        )
                else:
                    try:
                        proc = await _run_git_capture_async(
                            ["git", "-C", str(repo_root), "config", "--get", "remote.origin.url"],
                            check=True,
                        )
                        remote_url = (proc.stdout or "").strip()
                        if remote_url and remote_url != git_url:
                            log.log(
                                f"[git.bundle] remote mismatch for {repo_root}: {remote_url} != {git_url}",
                                level="WARNING",
                            )
                            await _run_git_async(
                                ["git", "-C", str(repo_root), "remote", "set-url", "origin", git_url],
                                logger=log,
                                env=env,
                            )
                    except Exception:
                        pass
                    log.log(f"[git.bundle] fetching updates in {repo_root}", level="INFO")
                    try:
                        await configure_checkout(repo=repo_root, subdir=git_subdir, sparse=sparse,
                                                 run=_run_git_async, env=env, logger=log)
                    except Exception:
                        log.log("[git.bundle] sparse checkout unavailable; restoring full checkout", level="WARNING")
                        await configure_checkout(repo=repo_root, subdir=None, sparse=False,
                                                 run=_run_git_async, env=env, logger=log)
                    fetched_requested_ref = await refresh_checkout(
                        repo=repo_root, git_ref=git_ref, depth=depth,
                        run=_run_git_async, env=env, logger=log,
                    )

                if git_ref:
                    # Keep a branch checkout attached for Git-store callers;
                    # tags and bare commits use the explicitly fetched commit.
                    checkout_target = "FETCH_HEAD" if fetched_requested_ref else git_ref
                    if fetched_requested_ref:
                        active_branch = await _current_branch_name_async(repo_root, env=env)
                        if active_branch == git_ref:
                            checkout_target = git_ref
                    log.log(f"[git.bundle] checkout {git_ref}", level="INFO")
                    try:
                        await _run_git_async(["git", "-C", str(repo_root), "checkout", "--force", checkout_target], logger=log, env=env)
                    except Exception:
                        if depth:
                            try:
                                await _run_git_async(["git", "-C", str(repo_root), "fetch", "--unshallow"], logger=log, env=env)
                                await _run_git_async(["git", "-C", str(repo_root), "checkout", "--force", checkout_target], logger=log, env=env)
                            except Exception:
                                raise
                        else:
                            raise
                    branch_name = await _current_branch_name_async(repo_root, env=env)
                    if branch_name:
                        await _run_git_async(
                            ["git", "-C", str(repo_root), "reset", "--hard", f"origin/{branch_name}"],
                            logger=log,
                            env=env,
                        )

                commit: Optional[str] = None
                try:
                    proc = await _run_git_capture_async(
                        ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
                        check=True,
                        env=env,
                    )
                    commit = (proc.stdout or "").strip()
                    if commit:
                        log.log(f"[git.bundle] HEAD={commit}", level="INFO")
                except Exception:
                    pass

                if not paths.bundle_root.exists():
                    raise FileNotFoundError(f"Bundle subdir not found: {paths.bundle_root}")

                _write_cache_marker(
                    repo_root=repo_root,
                    bundle_id=bundle_id,
                    git_url=git_url,
                    normalized_git_url=git_url,
                    git_ref=git_ref,
                    git_subdir=git_subdir,
                    commit=commit,
                    sparse=sparse,
                )
                log.log(
                    f"[git.bundle] cache marker written bundle={bundle_id} ref={git_ref or 'head'} "
                    f"subdir={git_subdir or ''} commit={commit or 'unknown'} repo={repo_root}",
                    level="INFO",
                )
                _clear_fail(fail_key)
                return paths
            except Exception as e:
                _record_fail(fail_key, e)
                raise


async def cleanup_old_git_bundles_async(
    *,
    bundle_id: str,
    bundles_root: Optional[pathlib.Path] = None,
    keep: Optional[int] = None,
    ttl_hours: Optional[int] = None,
    active_paths: Optional[Iterable[str]] = None,
    logger: Optional[AgentLogger] = None,
) -> int:
    """
    Async wrapper around cleanup_old_git_bundles (runs in thread pool).
    """
    return await asyncio.to_thread(
        cleanup_old_git_bundles,
        bundle_id=bundle_id,
        bundles_root=bundles_root,
        keep=keep,
        ttl_hours=ttl_hours,
        active_paths=active_paths,
        logger=logger,
    )


async def cleanup_git_bundle_versions_async(
    *,
    bundle_id: str,
    git_url: str,
    git_ref: Optional[str] = None,
    git_subdir: Optional[str] = None,
    sparse: Optional[bool] = None,
    bundles_root: Optional[pathlib.Path] = None,
    keep: Optional[int] = None,
    ttl_hours: Optional[int] = None,
    active_paths: Optional[Iterable[str]] = None,
    logger: Optional[AgentLogger] = None,
) -> int:
    """Clean versions of the same repository/ref/shape the source selects."""
    base_dir = bundle_dir_for_git(
        bundle_id, git_ref, git_url,
        sparse_subdir=git_subdir if source_sparse(git_subdir, sparse) else None,
    )
    return await cleanup_old_git_bundles_async(
        bundle_id=base_dir, bundles_root=bundles_root, keep=keep,
        ttl_hours=ttl_hours, active_paths=active_paths, logger=logger,
    )


def _delete_dir(path: pathlib.Path) -> None:
    import shutil
    shutil.rmtree(path, ignore_errors=True)
