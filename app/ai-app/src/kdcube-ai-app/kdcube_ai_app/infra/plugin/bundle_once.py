# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Elena Viter

from __future__ import annotations

import asyncio
import atexit
import contextlib
import fcntl
import hashlib
import inspect
import json
import logging
import math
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
    "lost_lock",
]


@dataclass(frozen=True)
class SharedStorageOnceResult:
    status: OnceStatus
    storage_root: pathlib.Path
    operation: str
    lock_path: pathlib.Path
    signature_path: pathlib.Path
    ran: bool = False
    # True when the action ran but the lock was taken from this holder before
    # it finished (status "lost_lock"): no signature was written.
    lost_lock: bool = False


class SharedStorageOnceTimeout(TimeoutError):
    pass


class SharedStorageOnceBackoff(RuntimeError):
    """The same input failed recently and another attempt is deferred."""

    def __init__(self, operation: str, retry_after: float) -> None:
        self.retry_after = retry_after
        super().__init__(f"{operation} build retry deferred for {retry_after:.0f} seconds after a failed attempt")


_LOCK_HEARTBEAT_FILE = "heartbeat"
_LOCK_OWNER_FILE = "owner.json"

# A holder declares in its owner record how long its heartbeat may stand still
# before waiters treat it as gone: this many heartbeat intervals, never less
# than the floor. A heartbeat thread, not the event loop, writes the beat, so a
# busy or blocked loop cannot make a live holder look dead.
_DEAD_AFTER_INTERVALS = 3.0
_DEAD_AFTER_FLOOR_SECONDS = 15.0
_FAILURE_CLOCK_SKEW_SECONDS = 1.0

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


def _publish_signature_if_owner(
    lock_path: pathlib.Path, token: str, signature_path: pathlib.Path, signature: str,
    failure_path: pathlib.Path | None = None,
) -> bool:
    """Write the success signature only while the lock is still this holder's."""

    with _ownership_guard(lock_path):
        _transition("publish:guarded", lock_path)
        if not _still_owner(lock_path, token):
            return False
        _write_signature(signature_path, signature)
        if failure_path is not None:
            with contextlib.suppress(OSError):
                failure_path.unlink(missing_ok=True)
        return True


def _write_signature(signature_path: pathlib.Path, signature: str) -> None:
    signature_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = signature_path.with_name(f".{signature_path.name}.tmp.{os.getpid()}.{time.time_ns()}")
    tmp_path.write_text(f"{signature}\n", encoding="utf-8")
    tmp_path.replace(signature_path)


def _read_failure(path: pathlib.Path, fingerprint: str, delays: tuple[float, ...]) -> tuple[int, float]:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        if state["signature"] == fingerprint:
            count, at = state["count"], state["at"]
            if (type(count) is int and 0 < count <= len(delays)
                    and type(at) in (float, int) and math.isfinite(at)):
                age = time.time() - at
                # A clock correction must not extend a shared retry delay indefinitely.
                if age >= -_FAILURE_CLOCK_SKEW_SECONDS:
                    return count, delays[count - 1] - max(0.0, age)
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        pass
    return 0, 0


def _record_failure_if_owner(
    lock_path: pathlib.Path, token: str, path: pathlib.Path, fingerprint: str, count: int,
) -> None:
    with _ownership_guard(lock_path):
        if _still_owner(lock_path, token):
            _write_signature(path, json.dumps({"signature": fingerprint, "count": count, "at": time.time()}))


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


_GUARD_SUFFIX = ".guard"
_GUARD_THREAD_LOCKS: dict[str, threading.Lock] = {}
_GUARD_THREAD_LOCKS_GUARD = threading.Lock()

# Test seam: called with a step name at fixed points of an ownership change
# (for example "release:guarded" once the guard is held). None in production.
_TRANSITION_HOOK: Optional[Callable[[str, pathlib.Path], None]] = None


def _transition(step: str, lock_path: pathlib.Path) -> None:
    hook = _TRANSITION_HOOK
    if hook is not None:
        hook(step, lock_path)


def _guard_path(lock_path: pathlib.Path) -> pathlib.Path:
    return lock_path.with_name(f"{lock_path.name}{_GUARD_SUFFIX}")


@contextlib.contextmanager
def _ownership_guard(lock_path: pathlib.Path):
    """Serialise every change of a once-lock's ownership.

    Acquiring, releasing and breaking the lock each check its token and change
    the lock directory while holding this guard: an exclusive POSIX record lock
    (``fcntl.lockf``) on ``<operation>.lock.guard`` beside the lock directory.
    The guard file is created once and never removed. The guard is held only
    for the check and the change; the long-held lock stays the directory with
    its token and heartbeat.

    POSIX record locks exclude other processes, on a local disk and on NFSv4
    mounts such as EFS, where the server keeps the lock. They don't exclude
    threads of one process (a process owns its record locks), so a per-path
    thread lock serialises this process's own callers first.
    """

    guard_path = _guard_path(lock_path)
    key = str(guard_path)
    with _GUARD_THREAD_LOCKS_GUARD:
        thread_lock = _GUARD_THREAD_LOCKS.setdefault(key, threading.Lock())
    with thread_lock:
        guard_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(guard_path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.lockf(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.lockf(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _tombstone_path(lock_path: pathlib.Path) -> pathlib.Path:
    return lock_path.with_name(f"{lock_path.name}.broken.{os.getpid()}.{uuid.uuid4().hex}")


def _try_acquire_lock(lock_path: pathlib.Path, owner: dict[str, Any]) -> bool:
    """Create the lock with its owner record and first beat, under the guard.

    A waiter that checks a token under the guard therefore never sees a lock
    without one.
    """

    with _ownership_guard(lock_path):
        _transition("acquire:guarded", lock_path)
        try:
            lock_path.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            return False
        try:
            (lock_path / _LOCK_OWNER_FILE).write_text(json.dumps(owner, sort_keys=True), encoding="utf-8")
            _touch_lock_heartbeat(lock_path)
        except Exception:
            shutil.rmtree(lock_path, ignore_errors=True)
            raise
        with _HELD_LOCKS_GUARD:
            _HELD_LOCKS[lock_path] = str(owner.get("token") or "")
        return True


_UNSET: Any = object()


def _break_lock(
    lock_path: pathlib.Path,
    *,
    expected_token: Optional[str],
    expected_beat: Any = _UNSET,
    still_breakable: Optional[Callable[[], bool]] = None,
) -> bool:
    """Take a dead holder's lock away; True when no lock is left at the path.

    Under the guard, the lock is moved aside only while its token is still
    ``expected_token`` (None meaning "no token": a holder that wrote none),
    its heartbeat is still ``expected_beat`` (the beat the waiter saw stand
    still; heartbeat writes take the same guard), and ``still_breakable`` still
    holds. A lock with another token, or a holder that beat since, is left
    untouched.
    """

    tombstone: Optional[pathlib.Path] = None
    with _ownership_guard(lock_path):
        _transition("break:guarded", lock_path)
        if not lock_path.exists():
            return True
        if _read_lock_owner(lock_path).get("token") != expected_token:
            return False
        if expected_beat is not _UNSET and _read_heartbeat(lock_path) != expected_beat:
            return False
        if still_breakable is not None and not still_breakable():
            return False
        tombstone = _tombstone_path(lock_path)
        os.rename(lock_path, tombstone)
    shutil.rmtree(tombstone, ignore_errors=True)
    return True


def _declares_heartbeat(owner: dict[str, Any]) -> bool:
    try:
        return float(owner.get("dead_after_seconds")) > 0
    except (TypeError, ValueError):
        return False


def _remove_stale_lock(
    lock_path: pathlib.Path, *, lock_ttl_seconds: float, expected_token: Optional[str]
) -> bool:
    """The TTL path: only for a holder that declared no heartbeat.

    A holder that declares one is judged by its heartbeat alone, so a late beat
    never lets the TTL take a live lock. The TTL and the token are checked
    again under the guard before the lock is moved.
    """

    owner = _read_lock_owner(lock_path)
    if _declares_heartbeat(owner) or not _lock_is_past_ttl(lock_path, lock_ttl_seconds=lock_ttl_seconds):
        return False

    def _still_legacy_and_stale() -> bool:
        return not _declares_heartbeat(_read_lock_owner(lock_path)) and _lock_is_past_ttl(
            lock_path, lock_ttl_seconds=lock_ttl_seconds
        )

    return _break_lock(lock_path, expected_token=expected_token, still_breakable=_still_legacy_and_stale)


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

    def still_dead(self, lock_path: pathlib.Path) -> bool:
        """Re-judge the holder at break time; called under the ownership guard.

        Heartbeat writes take the same guard, so no beat lands between this
        check and the break. True only while the token is the one observed,
        and the holder's process is still gone on this machine, or its
        heartbeat is still the exact beat the waiter saw stand still for the
        declared dead-after time. A holder that beat since, or a new holder,
        is never broken.
        """

        owner = _read_lock_owner(lock_path)
        token = owner.get("token")
        if not token or token != self.token:
            return False
        if _holder_process_gone(owner):
            return True
        if _read_heartbeat(lock_path) != self.beat:
            return False
        try:
            dead_after = float(owner.get("dead_after_seconds"))
        except (TypeError, ValueError):
            return False
        return dead_after > 0 and (time.monotonic() - self.changed_at) >= dead_after


def _lock_age_seconds(lock_path: pathlib.Path) -> Optional[float]:
    try:
        return max(0.0, time.time() - _lock_freshness_mtime(lock_path))
    except OSError:
        return None


def _touch_lock_heartbeat(lock_path: pathlib.Path, beat: int = 0) -> None:
    """Write a beat by temp file and rename, so a reader never sees half a beat."""

    heartbeat_path = lock_path / _LOCK_HEARTBEAT_FILE
    tmp_path = lock_path / f".{_LOCK_HEARTBEAT_FILE}.tmp.{os.getpid()}.{threading.get_ident()}"
    tmp_path.write_text(f"{time.time()} {beat}\n", encoding="utf-8")
    os.replace(tmp_path, heartbeat_path)


def _still_owner(lock_path: pathlib.Path, token: str) -> bool:
    """Whether the lock at its path is still this holder's. Call under the guard."""

    return lock_path.is_dir() and _read_lock_owner(lock_path).get("token") == token


def _beat_if_owner(lock_path: pathlib.Path, token: str, beat: int) -> bool:
    """One heartbeat, written only while the lock is still this holder's."""

    with _ownership_guard(lock_path):
        _transition("heartbeat:guarded", lock_path)
        if not _still_owner(lock_path, token):
            return False
        _touch_lock_heartbeat(lock_path, beat)
        return True


class _HeartbeatThread:
    """Rewrites the lock's heartbeat every interval until stopped.

    A daemon thread, so it beats while the event loop is busy and stops only
    when it is stopped, the process ends, or the lock is no longer its
    holder's. Each beat is written under the ownership guard and only while
    the lock carries the holder's token, so a former holder's thread never
    touches a successor's heartbeat; on a token mismatch it stops and records
    that the holder lost the lock.
    """

    def __init__(self, lock_path: pathlib.Path, *, token: str, interval_seconds: float, name: str) -> None:
        self._lock_path = lock_path
        self._token = token
        self._interval = max(0.01, float(interval_seconds))
        self._stop = threading.Event()
        self.lost = threading.Event()
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def _run(self) -> None:
        beat = 0
        while not self._stop.wait(self._interval):
            beat += 1
            try:
                if not _beat_if_owner(self._lock_path, self._token, beat):
                    self.lost.set()
                    return
            except Exception:
                pass

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=max(1.0, self._interval * 2))


def _release_lock(lock_path: pathlib.Path, token: str) -> None:
    """Remove the lock if this holder still owns it.

    Under the guard, and only while the lock's token is this holder's: a lock
    that waiters broke and someone else took since is left alone. Synchronous,
    so it completes even while the event loop is shutting down.
    """

    with _HELD_LOCKS_GUARD:
        _HELD_LOCKS.pop(lock_path, None)
    tombstone: Optional[pathlib.Path] = None
    with _ownership_guard(lock_path):
        _transition("release:guarded", lock_path)
        if not lock_path.exists() or _read_lock_owner(lock_path).get("token") != token:
            return
        tombstone = _tombstone_path(lock_path)
        os.rename(lock_path, tombstone)
    shutil.rmtree(tombstone, ignore_errors=True)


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
    failure_retry_delays: tuple[float, ...] = (),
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

    With ``failure_retry_delays``, a failed action records a bounded retry delay
    for its input. Waiters check it under the same lock, and other inputs can
    run immediately. A deferral raises ``SharedStorageOnceBackoff`` so the
    caller does not publish an unbuilt generation as ready.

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
    on the waiter's own clock. ``lock_ttl_seconds`` applies only to a lock
    whose holder declared no heartbeat. Every change of ownership (acquire,
    release, break) checks the lock's token under one cross-process guard, so
    none of them removes a lock a newer holder took.
    """
    root, sig_path = await asyncio.to_thread(
        lambda: (
            pathlib.Path(storage_root).expanduser().resolve(),
            pathlib.Path(signature_path).expanduser().resolve(),
        )
    )
    op = _sanitize_segment(operation)
    lock_path = root / ".kdcube.once" / f"{op}.lock"
    failure_path = lock_path.with_suffix(".failure") if failure_retry_delays else None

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
        if await asyncio.to_thread(_try_acquire_lock, lock_path, owner):
            lock_acquired = True
            _logger_log(logger, f"{log_prefix} lock acquired op={op} storage={root}", "INFO")
            break
        owner_summary = await asyncio.to_thread(_lock_owner_summary, lock_path)
        dead_reason, dead_token = await asyncio.to_thread(holder_watch.dead_reason, lock_path)
        if dead_reason is not None:
            broken = await asyncio.to_thread(
                _break_lock,
                lock_path,
                expected_token=dead_token,
                expected_beat=holder_watch.beat,
                still_breakable=lambda: holder_watch.still_dead(lock_path),
            )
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
            expected_token=dead_token,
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
            lock_path,
            token=owner_token,
            interval_seconds=heartbeat_interval,
            name=f"bundle-once-heartbeat:{op}",
        )
        heartbeat.start()
        attempts, fingerprint = 0, ""
        if failure_path is not None:
            fingerprint = hashlib.sha256(signature.encode("utf-8")).hexdigest()
            attempts, retry_after = await asyncio.to_thread(
                _read_failure, failure_path, fingerprint, failure_retry_delays,
            )
            if retry_after > 0:
                raise SharedStorageOnceBackoff(op, retry_after)
        try:
            await _run_action(action)
            if not await _run_ready(ready):
                raise RuntimeError(f"{op} action completed but ready() is false for storage={root}")
        except Exception:
            if failure_path is not None:
                try:
                    await asyncio.to_thread(
                        _record_failure_if_owner, lock_path, owner_token, failure_path, fingerprint,
                        min(attempts + 1, len(failure_retry_delays)),
                    )
                except OSError:
                    _logger_log(logger, f"{log_prefix} could not record retry delay op={op} storage={root}", "WARNING")
            raise
        committed_signature = (
            signature_after_action() if signature_after_action is not None else signature
        )
        if not isinstance(committed_signature, str):
            raise TypeError("signature_after_action must return a string")
        published = await asyncio.to_thread(
            _publish_signature_if_owner, lock_path, owner_token, sig_path, committed_signature, failure_path,
        )
        if not published:
            # Waiters judged this holder dead and took the lock; the output it
            # produced is not declared current, and the caller is told so.
            _logger_log(
                logger,
                f"{log_prefix} lost the lock before finishing; signature not written op={op} storage={root}",
                "ERROR",
            )
            return SharedStorageOnceResult(
                "lost_lock", root, op, lock_path, sig_path, ran=True, lost_lock=True
            )
        _logger_log(logger, f"{log_prefix} done: op={op} storage={root}", "INFO")
        return SharedStorageOnceResult("ran", root, op, lock_path, sig_path, ran=True)
    finally:
        # Synchronous on purpose: a task cancelled during shutdown still
        # releases its lock before the loop goes away.
        if heartbeat is not None:
            heartbeat.stop()
        if lock_acquired:
            _release_lock(lock_path, owner_token)
