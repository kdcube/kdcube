# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Elena Viter

from __future__ import annotations

import asyncio
import atexit
import inspect
import json
import logging
import os
import pathlib
import shutil
import socket
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Literal, Optional

_log = logging.getLogger("kdcube.plugin.bundle_once")

OnceStatus = Literal[
    "already_current",
    "ran",
    "became_current",
    "lock_existing",
    "lock_timeout_existing",
]


@dataclass(frozen=True)
class SharedStorageOnceResult:
    status: OnceStatus
    storage_root: pathlib.Path
    operation: str
    lock_path: pathlib.Path
    signature_path: pathlib.Path
    ran: bool = False


class SharedStorageOnceTimeout(TimeoutError):
    pass


_LOCK_HEARTBEAT_FILE = "heartbeat"
_LOCK_OWNER_FILE = "owner.json"

# A holder declares in its owner record how long its heartbeat may stand still
# before waiters treat it as gone: this many heartbeat intervals, never less
# than the floor. A heartbeat thread, not the event loop, writes the beat, so a
# busy or blocked loop cannot make a live holder look dead.
_DEAD_AFTER_INTERVALS = 3.0
_DEAD_AFTER_FLOOR_SECONDS = 15.0

# Locks this process holds, path -> owner token, so an interpreter exit that
# skips the action's finally still releases them.
_HELD_LOCKS: dict[pathlib.Path, str] = {}
_HELD_LOCKS_GUARD = threading.Lock()


def _sanitize_segment(raw: str) -> str:
    safe = "".join(ch if ch.isalnum() or ch in ("-", "_", ".") else "-" for ch in (raw or ""))
    safe = safe.strip("-_.")
    return safe or "operation"


def _logger_log(logger: Any, message: str, level: str = "INFO") -> None:
    if logger is None:
        getattr(_log, level.lower(), _log.info)(message)
        return
    log_fn = getattr(logger, "log", None)
    if callable(log_fn):
        try:
            log_fn(message, level)
            return
        except TypeError:
            pass
    std_fn = getattr(logger, level.lower(), None)
    if callable(std_fn):
        std_fn(message)


async def _run_action(action: Callable[[], Awaitable[Any]]) -> Any:
    value = action()
    if not inspect.isawaitable(value):
        raise TypeError("run_once_for_shared_bundle_storage action must return an awaitable")
    return await value


async def _run_ready(ready: Callable[[], bool | Awaitable[bool]]) -> bool:
    if inspect.iscoroutinefunction(ready):
        value = ready()
    else:
        value = await asyncio.to_thread(ready)
    if inspect.isawaitable(value):
        value = await value
    return bool(value)


async def _signature_current(
    *,
    signature_path: pathlib.Path,
    signature: str,
    ready: Callable[[], bool | Awaitable[bool]],
) -> bool:
    try:
        current = await asyncio.to_thread(signature_path.read_text, encoding="utf-8")
        return current.strip() == signature and await _run_ready(ready)
    except Exception:
        return False


def _write_signature(signature_path: pathlib.Path, signature: str) -> None:
    signature_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = signature_path.with_name(f".{signature_path.name}.tmp.{os.getpid()}.{time.time_ns()}")
    tmp_path.write_text(f"{signature}\n", encoding="utf-8")
    tmp_path.replace(signature_path)


def _lock_freshness_mtime(lock_path: pathlib.Path) -> float:
    heartbeat_path = lock_path / _LOCK_HEARTBEAT_FILE
    try:
        return heartbeat_path.stat().st_mtime
    except OSError:
        return lock_path.stat().st_mtime


def _lock_is_past_ttl(lock_path: pathlib.Path, *, lock_ttl_seconds: float) -> bool:
    try:
        return (time.time() - _lock_freshness_mtime(lock_path)) > lock_ttl_seconds
    except OSError:
        return True


def _break_lock(lock_path: pathlib.Path, *, expected_token: Optional[str]) -> bool:
    """Take a dead holder's lock away; True when the lock is gone.

    The lock directory is renamed to a unique tombstone first, so of several
    waiters that judge the same holder dead only one moves it. When the waiter
    observed the holder's token, it moves the lock only while that token is
    still in place, and puts back a lock that turns out to be newer.
    """

    if expected_token is not None and _read_lock_owner(lock_path).get("token") != expected_token:
        return False
    tombstone = lock_path.with_name(f"{lock_path.name}.broken.{os.getpid()}.{uuid.uuid4().hex}")
    try:
        os.rename(lock_path, tombstone)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    if expected_token is not None and _read_lock_owner(tombstone).get("token") != expected_token:
        try:
            os.rename(tombstone, lock_path)
            return False
        except OSError:
            pass
    shutil.rmtree(tombstone, ignore_errors=True)
    return True


def _remove_stale_lock(lock_path: pathlib.Path, *, lock_ttl_seconds: float) -> bool:
    if not _lock_is_past_ttl(lock_path, lock_ttl_seconds=lock_ttl_seconds):
        return False
    return _break_lock(lock_path, expected_token=None)


def _boot_id() -> Optional[str]:
    try:
        return pathlib.Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def _pid_namespace() -> Optional[str]:
    """This process's pid namespace; pids are comparable only inside one."""

    try:
        return os.readlink("/proc/self/ns/pid") or None
    except OSError:
        return None


def _process_start_token(pid: int) -> Optional[str]:
    """The kernel's start time of a process, which a reused pid does not share."""

    try:
        stat = pathlib.Path(f"/proc/{int(pid)}/stat").read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    # Field 22 (starttime); the command name in field 2 may contain spaces,
    # so count from its closing parenthesis.
    fields = stat[stat.rfind(")") + 2:].split()
    return fields[19] if len(fields) > 19 else None


def _process_alive(pid: int) -> bool:
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OverflowError, ValueError):
        return True
    return True


def _holder_process_gone(owner: dict[str, Any]) -> bool:
    """True only when the holder ran on this machine and its process is gone.

    "This machine" means the same host name, boot and pid namespace: two
    containers on one machine have their own pid namespaces, so a pid from
    another container is never looked up here. A holder elsewhere, or one whose
    record lacks these, is never judged here; its heartbeat decides.
    """

    boot_id = owner.get("boot_id")
    pid_ns = owner.get("pid_ns")
    start = owner.get("pid_start")
    pid = owner.get("pid")
    if not boot_id or not pid_ns or not start or pid is None:
        return False
    if owner.get("host") != socket.gethostname() or boot_id != _boot_id() or pid_ns != _pid_namespace():
        return False
    if not _process_alive(pid):
        return True
    current = _process_start_token(pid)
    return current is not None and current != str(start)


def _read_heartbeat(lock_path: pathlib.Path) -> Optional[str]:
    try:
        return (lock_path / _LOCK_HEARTBEAT_FILE).read_text(encoding="utf-8")
    except OSError:
        return None


class _HolderWatch:
    """A waiter's view of one holder's heartbeat, on the waiter's own clock.

    The holder rewrites its heartbeat file with a new beat every interval. The
    waiter remembers the last beat it read and when, by its monotonic clock, it
    last saw it change; clocks of other hosts never enter the decision. The
    holder is dead when the beat stood still for the dead-after time it
    declared in its owner record. A record without that declaration (a holder
    from before heartbeats were declared) leaves only the TTL.
    """

    def __init__(self) -> None:
        self.token: Optional[str] = None
        self.beat: Optional[str] = None
        self.changed_at = time.monotonic()

    def dead_reason(self, lock_path: pathlib.Path) -> tuple[Optional[str], Optional[str]]:
        owner = _read_lock_owner(lock_path)
        token = owner.get("token")
        beat = _read_heartbeat(lock_path)
        now = time.monotonic()
        if token != self.token or beat != self.beat:
            self.token, self.beat, self.changed_at = token, beat, now
        if not token:
            return None, None
        if _holder_process_gone(owner):
            return "holder process gone", token
        try:
            dead_after = float(owner.get("dead_after_seconds"))
        except (TypeError, ValueError):
            return None, token
        if dead_after > 0 and (now - self.changed_at) >= dead_after:
            return f"heartbeat still for {now - self.changed_at:.1f}s", token
        return None, token


def _lock_age_seconds(lock_path: pathlib.Path) -> Optional[float]:
    try:
        return max(0.0, time.time() - _lock_freshness_mtime(lock_path))
    except OSError:
        return None


def _touch_lock_heartbeat(lock_path: pathlib.Path, beat: int = 0) -> None:
    heartbeat_path = lock_path / _LOCK_HEARTBEAT_FILE
    heartbeat_path.write_text(f"{time.time()} {beat}\n", encoding="utf-8")


class _HeartbeatThread:
    """Rewrites the lock's heartbeat every interval until stopped.

    A daemon thread, so it beats while the event loop is busy and stops only
    when it is stopped or the process ends: a stopped beat means a released
    lock or a dead holder.
    """

    def __init__(self, lock_path: pathlib.Path, *, interval_seconds: float, name: str) -> None:
        self._lock_path = lock_path
        self._interval = max(0.01, float(interval_seconds))
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def _run(self) -> None:
        beat = 0
        while not self._stop.wait(self._interval):
            beat += 1
            try:
                _touch_lock_heartbeat(self._lock_path, beat)
            except Exception:
                pass

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=max(1.0, self._interval * 2))


def _release_lock(lock_path: pathlib.Path, token: str) -> None:
    """Remove the lock if this holder still owns it.

    A lock that waiters broke and someone else took since is left alone.
    Synchronous, so it completes even while the event loop is shutting down.
    """

    with _HELD_LOCKS_GUARD:
        _HELD_LOCKS.pop(lock_path, None)
    owner_token = _read_lock_owner(lock_path).get("token")
    if owner_token not in (None, token):
        return
    shutil.rmtree(lock_path, ignore_errors=True)


@atexit.register
def _release_held_locks_at_exit() -> None:
    with _HELD_LOCKS_GUARD:
        held = list(_HELD_LOCKS.items())
    for lock_path, token in held:
        try:
            _release_lock(lock_path, token)
        except Exception:
            pass


def _read_lock_owner(lock_path: pathlib.Path) -> dict[str, Any]:
    try:
        value = json.loads((lock_path / _LOCK_OWNER_FILE).read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


def _lock_owner_summary(lock_path: pathlib.Path) -> str:
    owner = _read_lock_owner(lock_path)
    if not owner:
        return "owner=unknown"
    pieces = []
    for key in ("host", "pid", "operation", "bundle_id", "kind"):
        value = owner.get(key)
        if value is not None and value != "":
            pieces.append(f"{key}={value}")
    return "owner=" + ",".join(pieces) if pieces else "owner=unknown"


async def run_once_for_shared_bundle_storage(
    *,
    storage_root: str | os.PathLike[str],
    operation: str,
    signature_path: str | os.PathLike[str],
    signature: str,
    ready: Callable[[], bool | Awaitable[bool]],
    action: Callable[[], Awaitable[Any]],
    signature_after_action: Callable[[], str] | None = None,
    logger: Optional[Any] = None,
    owner_metadata: Optional[dict[str, Any]] = None,
    lock_wait_seconds: float = 600.0,
    lock_ttl_seconds: float = 900.0,
    lock_heartbeat_interval_seconds: float | None = None,
    poll_interval_seconds: float = 0.25,
    allow_existing_while_locked: bool = False,
    allow_existing_on_timeout: bool = True,
    log_prefix: str = "[bundle.once]",
) -> SharedStorageOnceResult:
    """
    Run an idempotent storage-scoped action once for all processes sharing a bundle storage root.

    This is async-first so request handlers and bundle lifecycle hooks can await it.

    The action is considered current when both are true:
    - signature_path contains `signature`
    - ready() returns True; it may be synchronous or awaitable

    ``signature_after_action`` supports actions that discover their committed
    identity only inside the lock. The initial ``signature`` still controls
    admission to the action; after a successful action the callback's value is
    written while the lock is held.

    The lock is a directory under `<storage_root>/.kdcube.once/`, which works for
    local filesystems and shared mounts such as EFS. Filesystem operations run
    outside the proc event loop.

    A holder that stops (a task the deployment replaced, a crash) does not keep
    waiters for the whole TTL. The holder releases the lock in ``finally`` and
    at interpreter exit. When it dies without either, a waiter breaks the lock:
    at once when the holder ran on the same machine and its process is gone,
    otherwise when the holder's heartbeat, written by a thread every
    ``lock_heartbeat_interval_seconds``, has not changed for the dead-after
    time the holder declared (three intervals, at least 15 seconds), measured
    on the waiter's own clock. ``lock_ttl_seconds`` stays the last resort for
    a lock whose holder declared nothing.
    """
    root, sig_path = await asyncio.to_thread(
        lambda: (
            pathlib.Path(storage_root).expanduser().resolve(),
            pathlib.Path(signature_path).expanduser().resolve(),
        )
    )
    op = _sanitize_segment(operation)
    lock_path = root / ".kdcube.once" / f"{op}.lock"

    if await _signature_current(signature_path=sig_path, signature=signature, ready=ready):
        _logger_log(logger, f"{log_prefix} skipped: signature cache hit op={op} storage={root}", "INFO")
        return SharedStorageOnceResult("already_current", root, op, lock_path, sig_path, ran=False)

    await asyncio.to_thread(root.mkdir, parents=True, exist_ok=True)
    await asyncio.to_thread(lock_path.parent.mkdir, parents=True, exist_ok=True)
    deadline = time.time() + max(0.0, float(lock_wait_seconds))
    lock_acquired = False
    last_wait_log_at = 0.0
    heartbeat_interval = (
        float(lock_heartbeat_interval_seconds)
        if lock_heartbeat_interval_seconds is not None
        else min(max(1.0, float(lock_ttl_seconds) / 3.0), 10.0)
    )
    dead_after = max(_DEAD_AFTER_FLOOR_SECONDS, _DEAD_AFTER_INTERVALS * heartbeat_interval)
    owner_token = uuid.uuid4().hex
    holder_watch = _HolderWatch()

    while True:
        if await _signature_current(signature_path=sig_path, signature=signature, ready=ready):
            _logger_log(logger, f"{log_prefix} skipped: became current op={op} storage={root}", "INFO")
            return SharedStorageOnceResult("became_current", root, op, lock_path, sig_path, ran=False)

        try:
            await asyncio.to_thread(lock_path.mkdir, parents=True, exist_ok=False)
            lock_acquired = True
            owner = dict(owner_metadata or {})
            owner.update(
                {
                    "pid": os.getpid(),
                    "pid_start": _process_start_token(os.getpid()),
                    "boot_id": _boot_id(),
                    "pid_ns": _pid_namespace(),
                    "host": socket.gethostname(),
                    "created_at": time.time(),
                    "operation": op,
                    "signature": signature,
                    "token": owner_token,
                    "heartbeat_interval_seconds": heartbeat_interval,
                    "dead_after_seconds": dead_after,
                }
            )
            with _HELD_LOCKS_GUARD:
                _HELD_LOCKS[lock_path] = owner_token
            try:
                await asyncio.to_thread(
                    (lock_path / _LOCK_OWNER_FILE).write_text,
                    json.dumps(owner, sort_keys=True),
                    encoding="utf-8",
                )
                await asyncio.to_thread(_touch_lock_heartbeat, lock_path)
            except Exception:
                pass
            _logger_log(logger, f"{log_prefix} lock acquired op={op} storage={root}", "INFO")
            break
        except FileExistsError:
            owner_summary = await asyncio.to_thread(_lock_owner_summary, lock_path)
            dead_reason, dead_token = await asyncio.to_thread(holder_watch.dead_reason, lock_path)
            if dead_reason is not None:
                broken = await asyncio.to_thread(_break_lock, lock_path, expected_token=dead_token)
                if broken:
                    _logger_log(
                        logger,
                        f"{log_prefix} broke lock of a dead holder ({dead_reason}) "
                        f"op={op} storage={root} {owner_summary}",
                        "WARNING",
                    )
                    holder_watch = _HolderWatch()
                    continue
            removed_stale = await asyncio.to_thread(
                _remove_stale_lock,
                lock_path,
                lock_ttl_seconds=float(lock_ttl_seconds),
            )
            if removed_stale:
                _logger_log(
                    logger,
                    f"{log_prefix} removed stale lock op={op} storage={root} {owner_summary}",
                    "WARNING",
                )
                continue
            if allow_existing_while_locked and await _run_ready(ready):
                age = await asyncio.to_thread(_lock_age_seconds, lock_path)
                age_part = f" lock_age_sec={age:.1f}" if age is not None else ""
                _logger_log(
                    logger,
                    f"{log_prefix} lock held; using existing output op={op} storage={root}{age_part} {owner_summary}",
                    "WARNING",
                )
                return SharedStorageOnceResult("lock_existing", root, op, lock_path, sig_path, ran=False)
            if time.time() >= deadline:
                if allow_existing_on_timeout and await _run_ready(ready):
                    _logger_log(
                        logger,
                        f"{log_prefix} lock wait timed out; using existing output "
                        f"op={op} storage={root} {owner_summary}",
                        "WARNING",
                    )
                    return SharedStorageOnceResult("lock_timeout_existing", root, op, lock_path, sig_path, ran=False)
                raise SharedStorageOnceTimeout(f"{op} lock wait timed out for storage={root}")
            now = time.time()
            if last_wait_log_at <= 0.0 or (now - last_wait_log_at) >= 5.0:
                age = await asyncio.to_thread(_lock_age_seconds, lock_path)
                age_part = f" lock_age_sec={age:.1f}" if age is not None else ""
                _logger_log(
                    logger,
                    f"{log_prefix} waiting for lock op={op} storage={root}{age_part} {owner_summary}",
                    "WARNING",
                )
                last_wait_log_at = now
            await asyncio.sleep(max(0.01, float(poll_interval_seconds)))

    heartbeat: _HeartbeatThread | None = None
    try:
        if await _signature_current(signature_path=sig_path, signature=signature, ready=ready):
            _logger_log(logger, f"{log_prefix} skipped: signature cache hit under lock op={op} storage={root}", "INFO")
            return SharedStorageOnceResult("became_current", root, op, lock_path, sig_path, ran=False)

        heartbeat = _HeartbeatThread(
            lock_path, interval_seconds=heartbeat_interval, name=f"bundle-once-heartbeat:{op}"
        )
        heartbeat.start()
        await _run_action(action)
        if not await _run_ready(ready):
            raise RuntimeError(f"{op} action completed but ready() is false for storage={root}")
        committed_signature = (
            signature_after_action() if signature_after_action is not None else signature
        )
        if not isinstance(committed_signature, str):
            raise TypeError("signature_after_action must return a string")
        await asyncio.to_thread(_write_signature, sig_path, committed_signature)
        _logger_log(logger, f"{log_prefix} done: op={op} storage={root}", "INFO")
        return SharedStorageOnceResult("ran", root, op, lock_path, sig_path, ran=True)
    finally:
        # Synchronous on purpose: a task cancelled during shutdown still
        # releases its lock before the loop goes away.
        if heartbeat is not None:
            heartbeat.stop()
        if lock_acquired:
            _release_lock(lock_path, owner_token)
