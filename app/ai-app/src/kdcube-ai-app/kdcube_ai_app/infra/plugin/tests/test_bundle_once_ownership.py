# SPDX-License-Identifier: MIT

"""Every change of a once-lock's ownership keeps a successor's lock.

Releasing, breaking and the TTL path each read the lock's token and then change
the lock directory. A successor that took the lock between the read and the
change used to lose it: the release removed it, and a break that could not put
it back deleted it. These tests start the successor exactly between the two:
the step's own token read starts it and waits for it. With the ownership guard
the successor cannot act until the step is done, and its lock survives.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import textwrap
import threading
import time
import uuid

import pytest

from kdcube_ai_app.infra.plugin import bundle_once
from kdcube_ai_app.infra.plugin.bundle_once import (
    SharedStorageOnceTimeout,
    run_once_for_shared_bundle_storage,
)

TTL = 300.0
# How long the step under test waits for the successor to take the lock. With
# the guard the successor is blocked and this wait runs out; without it the
# successor finishes well inside it.
SUCCESSOR_WAIT = 1.0


def _paths(tmp_path):
    storage_root = tmp_path / "storage"
    return (
        storage_root,
        storage_root / ".kdcube.once" / "demo.lock",
        storage_root / ".demo.signature",
        storage_root / "output.txt",
    )


def _write_owner(lock_path, **fields):
    lock_path.mkdir(parents=True, exist_ok=True)
    owner = {"token": "A", "pid": 1, "host": "another-task", "operation": "demo"}
    owner.update(fields)
    (lock_path / "owner.json").write_text(json.dumps(owner), encoding="utf-8")
    (lock_path / "heartbeat").write_text("0 0\n", encoding="utf-8")


def _token(lock_path):
    try:
        return json.loads((lock_path / "owner.json").read_text(encoding="utf-8")).get("token")
    except OSError:
        return None


class _Successor:
    """A real waiter in its own thread and loop that takes the lock and holds it."""

    def __init__(self, storage_root, signature_path, output_path, lock_path):
        self.started = threading.Event()
        self.finish = threading.Event()
        self.token = None
        self.result = None
        self.error = None
        lock = lock_path

        async def action():
            self.token = _token(lock)
            self.started.set()
            await asyncio.to_thread(self.finish.wait, 30)
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_text("ok", encoding="utf-8")

        def run():
            try:
                self.result = asyncio.run(
                    run_once_for_shared_bundle_storage(
                        storage_root=storage_root,
                        operation="demo",
                        signature_path=signature_path,
                        signature="sig-1",
                        ready=output_path.exists,
                        action=action,
                        lock_wait_seconds=30,
                        lock_ttl_seconds=TTL,
                        poll_interval_seconds=0.01,
                        allow_existing_on_timeout=False,
                    )
                )
            except BaseException as exc:  # reported by the test
                self.error = exc

        self.thread = threading.Thread(target=run, name="successor", daemon=True)

    def start(self):
        self.thread.start()

    def stop(self):
        self.finish.set()
        self.thread.join(timeout=30)


def _start_successor_on_main_thread_read(monkeypatch, successor, on_second_read=None):
    """Start the successor at the step's first token read, on the main thread.

    The read happens wherever the step reads the token: under the guard with
    the fix, between the read and the change without it.
    """

    real_read = bundle_once._read_lock_owner
    main = threading.main_thread()
    reads = {"n": 0}

    def read(path):
        value = real_read(path)
        if threading.current_thread() is main:
            reads["n"] += 1
            if reads["n"] == 1:
                successor.start()
                successor.started.wait(SUCCESSOR_WAIT)
            elif reads["n"] == 2 and on_second_read is not None:
                on_second_read()
        return value

    monkeypatch.setattr(bundle_once, "_read_lock_owner", read)


def test_a_release_racing_a_successor_keeps_the_successors_lock(tmp_path, monkeypatch):
    storage_root, lock_path, signature_path, output_path = _paths(tmp_path)
    # Holder A's lock, which waiters will soon judge dead.
    _write_owner(lock_path, dead_after_seconds=0.05, heartbeat_interval_seconds=0.02)
    successor = _Successor(storage_root, signature_path, output_path, lock_path)
    _start_successor_on_main_thread_read(monkeypatch, successor)
    try:
        bundle_once._release_lock(lock_path, "A")
        assert successor.started.wait(10), "the successor never took the lock"
        assert lock_path.is_dir(), "the release removed the successor's lock"
        assert _token(lock_path) == successor.token != "A"
    finally:
        successor.stop()
    assert successor.error is None
    assert successor.result.status == "ran"


def test_a_break_racing_a_successor_never_deletes_the_successors_lock(tmp_path, monkeypatch):
    storage_root, lock_path, signature_path, output_path = _paths(tmp_path)
    _write_owner(lock_path, dead_after_seconds=0.05, heartbeat_interval_seconds=0.02)
    successor = _Successor(storage_root, signature_path, output_path, lock_path)

    def a_third_process_takes_the_path():
        # Only a break that moved the successor's lock aside reads a second
        # time; occupy the path so that it cannot put the lock back.
        lock_path.mkdir(exist_ok=True)
        (lock_path / "owner.json").write_text(json.dumps({"token": "S2"}), encoding="utf-8")

    _start_successor_on_main_thread_read(monkeypatch, successor, on_second_read=a_third_process_takes_the_path)
    try:
        bundle_once._break_lock(lock_path, expected_token="A")
        assert successor.started.wait(10), "the successor never took the lock"
        assert _token(lock_path) == successor.token != "A", "the break deleted the successor's lock"
    finally:
        successor.stop()
    assert successor.error is None


def test_a_break_finding_the_dead_holders_lock_already_replaced_removes_nothing(tmp_path):
    _, lock_path, _, _ = _paths(tmp_path)
    _write_owner(lock_path, token="successor", dead_after_seconds=0.05)
    assert bundle_once._break_lock(lock_path, expected_token="A") is False
    assert _token(lock_path) == "successor"


def test_the_ttl_path_with_a_mismatched_token_removes_nothing(tmp_path):
    _, lock_path, _, _ = _paths(tmp_path)
    _write_owner(lock_path, token="L2")  # a legacy holder: no declared heartbeat
    old = time.time() - 3600
    os.utime(lock_path / "heartbeat", (old, old))
    assert bundle_once._remove_stale_lock(lock_path, lock_ttl_seconds=1, expected_token="L1") is False
    assert _token(lock_path) == "L2"
    # The token it observed: a legacy holder past its TTL is removed.
    assert bundle_once._remove_stale_lock(lock_path, lock_ttl_seconds=1, expected_token="L2") is True
    assert not lock_path.exists()


def test_the_ttl_never_removes_a_holder_that_declared_a_heartbeat(tmp_path):
    storage_root, lock_path, signature_path, output_path = _paths(tmp_path)
    # A live holder whose last beat is late (old mtime) but within the
    # dead-after time it declared: only its heartbeat may judge it.
    _write_owner(lock_path, dead_after_seconds=3600, heartbeat_interval_seconds=10)
    old = time.time() - 600
    os.utime(lock_path / "heartbeat", (old, old))
    calls = []

    async def action():
        calls.append("run")

    with pytest.raises(SharedStorageOnceTimeout):
        asyncio.run(
            run_once_for_shared_bundle_storage(
                storage_root=storage_root,
                operation="demo",
                signature_path=signature_path,
                signature="sig-1",
                ready=output_path.exists,
                action=action,
                lock_wait_seconds=0.5,
                lock_ttl_seconds=0.05,
                poll_interval_seconds=0.01,
                allow_existing_on_timeout=False,
            )
        )
    assert calls == []
    assert _token(lock_path) == "A"


def test_the_guard_excludes_another_process(tmp_path):
    _, lock_path, _, _ = _paths(tmp_path)
    lock_path.parent.mkdir(parents=True)
    release = tmp_path / "release"
    holder = textwrap.dedent(
        f"""
        import pathlib, sys, time
        from kdcube_ai_app.infra.plugin import bundle_once
        with bundle_once._ownership_guard(pathlib.Path({str(lock_path)!r})):
            print("held", flush=True)
            while not pathlib.Path({str(release)!r}).exists():
                time.sleep(0.01)
        """
    )
    proc = subprocess.Popen([sys.executable, "-c", holder], stdout=subprocess.PIPE, text=True, env=dict(os.environ))
    try:
        assert proc.stdout.readline().strip() == "held"
        done = threading.Event()
        outcome = {}

        def acquire():
            outcome["acquired"] = bundle_once._try_acquire_lock(lock_path, {"token": "mine"})
            done.set()

        worker = threading.Thread(target=acquire, daemon=True)
        worker.start()
        assert not done.wait(0.5), "acquired while another process held the guard"
        release.write_text("go", encoding="utf-8")
        assert done.wait(10)
        assert outcome["acquired"] is True
        assert _token(lock_path) == "mine"
        bundle_once._release_lock(lock_path, "mine")
        assert not lock_path.exists()
        assert bundle_once._guard_path(lock_path).exists()  # the guard file is never removed
    finally:
        if not release.exists():
            release.write_text("go", encoding="utf-8")
        proc.wait(timeout=10)


def test_a_holder_that_beats_after_the_waiter_saw_it_stand_still_is_not_broken(tmp_path, monkeypatch):
    storage_root, lock_path, signature_path, output_path = _paths(tmp_path)
    # A holder on another task, judged dead once its beat stood still 0.05 s.
    _write_owner(lock_path, dead_after_seconds=0.05, heartbeat_interval_seconds=0.02)
    stop = threading.Event()
    beater = {"thread": None}

    def holder_resumes():
        # From here the holder beats again, as a paused process does when it
        # resumes; its first beat lands after the waiter's observation and
        # before the waiter's break.
        def beat():
            n = 0
            while True:
                n += 1
                (lock_path / "heartbeat").write_text(f"resumed {n}\n", encoding="utf-8")
                if stop.wait(0.01):
                    return

        (lock_path / "heartbeat").write_text("resumed 0\n", encoding="utf-8")
        beater["thread"] = threading.Thread(target=beat, daemon=True)
        beater["thread"].start()

    fired = {"n": 0}

    def hook(step, path):
        if step == "break:guarded" and fired["n"] == 0:
            fired["n"] += 1
            holder_resumes()

    monkeypatch.setattr(bundle_once, "_TRANSITION_HOOK", hook, raising=False)
    calls = []

    async def action():
        calls.append("run")

    try:
        with pytest.raises(SharedStorageOnceTimeout):
            asyncio.run(
                run_once_for_shared_bundle_storage(
                    storage_root=storage_root,
                    operation="demo",
                    signature_path=signature_path,
                    signature="sig-1",
                    ready=output_path.exists,
                    action=action,
                    lock_wait_seconds=0.6,
                    lock_ttl_seconds=TTL,
                    poll_interval_seconds=0.01,
                    allow_existing_on_timeout=False,
                )
            )
    finally:
        stop.set()
        if beater["thread"] is not None:
            beater["thread"].join()
    assert fired["n"] == 1, "the waiter never tried to break the stalled holder"
    assert calls == []
    assert _token(lock_path) == "A"


class _HolderThatLosesTheLock:
    """A real holder whose lock a successor takes while its action runs."""

    def __init__(self, storage_root, signature_path, output_path, lock_path):
        self.started = threading.Event()
        self.finish = threading.Event()
        self.result = None
        self.error = None
        self.lock_path = lock_path

        async def action():
            self.started.set()
            await asyncio.to_thread(self.finish.wait, 30)
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_text("ok", encoding="utf-8")

        def run():
            try:
                self.result = asyncio.run(
                    run_once_for_shared_bundle_storage(
                        storage_root=storage_root,
                        operation="demo",
                        signature_path=signature_path,
                        signature="sig-1",
                        ready=output_path.exists,
                        action=action,
                        lock_ttl_seconds=TTL,
                        lock_heartbeat_interval_seconds=0.02,
                    )
                )
            except BaseException as exc:
                self.error = exc

        self.thread = threading.Thread(target=run, name="former-holder", daemon=True)

    def take_over(self):
        """Waiters broke the lock and a successor took it, through the guard."""
        with bundle_once._ownership_guard(self.lock_path):
            self.lock_path.rename(self.lock_path.with_name("demo.lock.broken.test"))
            self.lock_path.mkdir()
            (self.lock_path / "owner.json").write_text(json.dumps({"token": "successor"}), encoding="utf-8")
            (self.lock_path / "heartbeat").write_text("successor 0\n", encoding="utf-8")


def _heartbeat_threads():
    return [t for t in threading.enumerate() if t.name == "bundle-once-heartbeat:demo" and t.is_alive()]


def test_a_former_holders_heartbeat_thread_never_touches_the_successors_heartbeat(tmp_path):
    storage_root, lock_path, signature_path, output_path = _paths(tmp_path)
    holder = _HolderThatLosesTheLock(storage_root, signature_path, output_path, lock_path)
    holder.thread.start()
    try:
        assert holder.started.wait(10)
        holder.take_over()
        # The former holder's thread stops by itself once it sees the token;
        # without that it keeps beating for as long as the action runs.
        deadline = time.monotonic() + 3.0
        while _heartbeat_threads() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not _heartbeat_threads(), "the former holder's heartbeat thread is still running"
        assert (lock_path / "heartbeat").read_text(encoding="utf-8") == "successor 0\n"
        assert _token(lock_path) == "successor"
    finally:
        holder.finish.set()
        holder.thread.join(timeout=30)


def test_a_former_holder_finishing_after_losing_the_lock_publishes_no_signature(tmp_path):
    storage_root, lock_path, signature_path, output_path = _paths(tmp_path)
    holder = _HolderThatLosesTheLock(storage_root, signature_path, output_path, lock_path)
    holder.thread.start()
    assert holder.started.wait(10)
    holder.take_over()
    holder.finish.set()
    holder.thread.join(timeout=30)
    assert holder.error is None
    assert not signature_path.exists(), "the former holder published a success signature"
    assert holder.result.status == "lost_lock"
    assert holder.result.lost_lock is True
    assert _token(lock_path) == "successor"  # and it did not release the successor's lock
