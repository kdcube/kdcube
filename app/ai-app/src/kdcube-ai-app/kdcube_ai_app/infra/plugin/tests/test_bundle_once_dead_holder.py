# SPDX-License-Identifier: MIT

"""A shared once-lock whose holder stopped no longer holds waiters for the TTL.

A deployment stopped the chat-proc task that had just taken a shared widget-build
lock; the replacement task waited out the whole 300 s TTL while the app answered
"not ready". These tests reproduce that holder with a real process killed after
it took the lock, and pin the rules that keep a live holder's lock: a beating
heartbeat and a running process are never broken.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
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

TTL = 300.0  # the widget build's default TTL: no test may wait for it


def _paths(tmp_path):
    storage_root = tmp_path / "storage"
    return (
        storage_root,
        storage_root / ".kdcube.once" / "demo.lock",
        storage_root / ".demo.signature",
        storage_root / "output.txt",
    )


def _waiter(storage_root, signature_path, output_path, calls, *, wait=5.0):
    async def _action():
        calls.append("run")
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text("ok", encoding="utf-8")

    return run_once_for_shared_bundle_storage(
        storage_root=storage_root,
        operation="demo",
        signature_path=signature_path,
        signature="sig-1",
        ready=output_path.exists,
        action=_action,
        lock_wait_seconds=wait,
        lock_ttl_seconds=TTL,
        poll_interval_seconds=0.02,
        allow_existing_on_timeout=False,
    )


def _write_owner(lock_path, **fields):
    lock_path.mkdir(parents=True, exist_ok=True)
    owner = {"token": uuid.uuid4().hex, "pid": 1, "host": "another-task", "operation": "demo"}
    owner.update(fields)
    (lock_path / "owner.json").write_text(json.dumps(owner), encoding="utf-8")
    (lock_path / "heartbeat").write_text("0 0\n", encoding="utf-8")
    return owner


@pytest.mark.skipif(not os.path.exists("/proc/self/stat"), reason="needs /proc for the process check")
def test_a_holder_killed_after_taking_the_lock_does_not_make_a_waiter_wait_the_ttl(tmp_path):
    storage_root, lock_path, signature_path, output_path = _paths(tmp_path)
    holder = textwrap.dedent(
        f"""
        import asyncio, pathlib
        from kdcube_ai_app.infra.plugin.bundle_once import run_once_for_shared_bundle_storage

        async def never_finishes():
            await asyncio.sleep(3600)

        asyncio.run(run_once_for_shared_bundle_storage(
            storage_root={str(storage_root)!r},
            operation="demo",
            signature_path={str(signature_path)!r},
            signature="sig-1",
            ready=lambda: False,
            action=never_finishes,
            lock_ttl_seconds={TTL},
        ))
        """
    )
    proc = subprocess.Popen([sys.executable, "-c", holder], env=dict(os.environ))
    try:
        deadline = time.time() + 20
        while not (lock_path / "owner.json").exists():
            assert proc.poll() is None, "the holder exited before taking the lock"
            assert time.time() < deadline, "the holder never took the lock"
            time.sleep(0.02)
        time.sleep(0.1)
        # Stopped hard, the way a replaced task's process ends: no finally runs.
        proc.send_signal(signal.SIGKILL)
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert lock_path.exists(), "the killed holder must leave its lock behind"

    calls: list[str] = []
    started = time.monotonic()
    result = asyncio.run(_waiter(storage_root, signature_path, output_path, calls))
    elapsed = time.monotonic() - started

    assert result.status == "ran"
    assert calls == ["run"]
    assert elapsed < 5.0, f"waited {elapsed:.1f}s for a dead holder"


def test_a_holder_on_another_host_whose_heartbeat_stopped_is_broken_after_its_declared_time(tmp_path):
    storage_root, lock_path, signature_path, output_path = _paths(tmp_path)
    _write_owner(lock_path, dead_after_seconds=0.3, heartbeat_interval_seconds=0.1)
    calls: list[str] = []
    started = time.monotonic()
    result = asyncio.run(_waiter(storage_root, signature_path, output_path, calls))
    elapsed = time.monotonic() - started

    assert result.status == "ran"
    assert calls == ["run"]
    assert 0.3 <= elapsed < 5.0


def test_a_holder_on_another_host_with_a_beating_heartbeat_is_never_broken(tmp_path):
    storage_root, lock_path, signature_path, output_path = _paths(tmp_path)
    _write_owner(lock_path, dead_after_seconds=0.3, heartbeat_interval_seconds=0.05)
    stop = threading.Event()

    def beat():
        n = 0
        while not stop.wait(0.05):
            n += 1
            (lock_path / "heartbeat").write_text(f"{time.time()} {n}\n", encoding="utf-8")

    beater = threading.Thread(target=beat, daemon=True)
    beater.start()
    calls: list[str] = []
    try:
        with pytest.raises(SharedStorageOnceTimeout):
            asyncio.run(_waiter(storage_root, signature_path, output_path, calls, wait=1.2))
    finally:
        stop.set()
        beater.join()
    assert calls == []
    assert (lock_path / "owner.json").exists()


@pytest.mark.skipif(not os.path.exists("/proc/self/stat"), reason="needs /proc for the process check")
def test_a_live_holder_process_on_this_machine_is_never_broken(tmp_path):
    storage_root, lock_path, signature_path, output_path = _paths(tmp_path)
    # This test's own process is the holder: alive, same machine, still
    # heartbeat (the dead-after time is long), so only the process check speaks.
    _write_owner(
        lock_path,
        host=bundle_once.socket.gethostname(),
        pid=os.getpid(),
        pid_start=bundle_once._process_start_token(os.getpid()),
        boot_id=bundle_once._boot_id(),
        pid_ns=bundle_once._pid_namespace(),
        dead_after_seconds=3600,
    )
    calls: list[str] = []
    with pytest.raises(SharedStorageOnceTimeout):
        asyncio.run(_waiter(storage_root, signature_path, output_path, calls, wait=0.5))
    assert calls == []


def test_a_record_without_a_declared_heartbeat_keeps_the_ttl(tmp_path):
    # A holder from before heartbeats were declared: only the TTL may break it.
    storage_root, lock_path, signature_path, output_path = _paths(tmp_path)
    _write_owner(lock_path)
    calls: list[str] = []
    with pytest.raises(SharedStorageOnceTimeout):
        asyncio.run(_waiter(storage_root, signature_path, output_path, calls, wait=0.6))
    assert calls == []


def test_two_waiters_over_one_dead_holder_run_the_action_once(tmp_path):
    storage_root, lock_path, signature_path, output_path = _paths(tmp_path)
    _write_owner(lock_path, dead_after_seconds=0.2, heartbeat_interval_seconds=0.1)
    calls: list[str] = []

    async def both():
        return await asyncio.gather(
            _waiter(storage_root, signature_path, output_path, calls),
            _waiter(storage_root, signature_path, output_path, calls),
        )

    results = asyncio.run(both())
    assert calls == ["run"]
    assert sorted(r.status for r in results) == ["became_current", "ran"]


def test_the_heartbeat_keeps_beating_while_the_event_loop_is_blocked(tmp_path):
    storage_root, lock_path, signature_path, output_path = _paths(tmp_path)
    beats: list[str] = []
    stop = threading.Event()

    def sample():
        while not stop.wait(0.02):
            try:
                beats.append((lock_path / "heartbeat").read_text(encoding="utf-8"))
            except OSError:
                pass

    async def blocking_action():
        time.sleep(0.6)  # holds the event loop, as a heavy synchronous step would
        output_path.write_text("ok", encoding="utf-8")

    sampler = threading.Thread(target=sample, daemon=True)
    sampler.start()
    try:
        asyncio.run(
            run_once_for_shared_bundle_storage(
                storage_root=storage_root,
                operation="demo",
                signature_path=signature_path,
                signature="sig-1",
                ready=output_path.exists,
                action=blocking_action,
                lock_ttl_seconds=TTL,
                lock_heartbeat_interval_seconds=0.05,
            )
        )
    finally:
        stop.set()
        sampler.join()
    assert len(set(beats)) >= 4, f"the heartbeat stood still under a blocked loop: {sorted(set(beats))}"


def test_the_holder_owner_record_declares_its_heartbeat(tmp_path):
    storage_root, lock_path, signature_path, output_path = _paths(tmp_path)
    seen: dict = {}

    async def action():
        seen.update(json.loads((lock_path / "owner.json").read_text(encoding="utf-8")))
        output_path.write_text("ok", encoding="utf-8")

    asyncio.run(
        run_once_for_shared_bundle_storage(
            storage_root=storage_root,
            operation="demo",
            signature_path=signature_path,
            signature="sig-1",
            ready=output_path.exists,
            action=action,
            lock_ttl_seconds=TTL,
        )
    )
    assert seen["token"]
    assert seen["heartbeat_interval_seconds"] == 10.0
    assert seen["dead_after_seconds"] == 30.0
    assert not lock_path.exists()


def test_a_holder_never_removes_a_lock_that_someone_else_took_since(tmp_path):
    storage_root, lock_path, signature_path, output_path = _paths(tmp_path)

    async def action():
        # Waiters judged this holder dead and another holder took the lock.
        (lock_path / "owner.json").write_text(json.dumps({"token": "someone-else"}), encoding="utf-8")
        output_path.write_text("ok", encoding="utf-8")

    asyncio.run(
        run_once_for_shared_bundle_storage(
            storage_root=storage_root,
            operation="demo",
            signature_path=signature_path,
            signature="sig-1",
            ready=output_path.exists,
            action=action,
            lock_ttl_seconds=TTL,
        )
    )
    assert json.loads((lock_path / "owner.json").read_text(encoding="utf-8"))["token"] == "someone-else"
