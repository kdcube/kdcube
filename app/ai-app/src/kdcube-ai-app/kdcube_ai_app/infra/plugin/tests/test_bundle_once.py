# SPDX-License-Identifier: MIT

from __future__ import annotations

import asyncio
import time

import pytest

from kdcube_ai_app.infra.plugin import bundle_once
from kdcube_ai_app.infra.plugin.bundle_once import (
    SharedStorageOnceBackoff,
    SharedStorageOnceTimeout,
    run_once_for_shared_bundle_storage,
)


def test_run_once_for_shared_bundle_storage_runs_action_and_writes_signature(tmp_path):
    storage_root = tmp_path / "storage"
    signature_path = storage_root / ".demo.signature"
    output_path = storage_root / "output.txt"
    calls = []

    async def _case():
        async def _action():
            calls.append("run")
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_text("ok", encoding="utf-8")

        result = await run_once_for_shared_bundle_storage(
            storage_root=storage_root,
            operation="demo",
            signature_path=signature_path,
            signature="sig-1",
            ready=output_path.exists,
            action=_action,
        )
        return result

    result = asyncio.run(_case())

    assert result.status == "ran"
    assert result.ran is True
    assert calls == ["run"]
    assert signature_path.read_text(encoding="utf-8").strip() == "sig-1"


def test_run_once_writes_the_signature_discovered_inside_the_action(tmp_path):
    storage_root = tmp_path / "storage"
    signature_path = storage_root / ".demo.signature"
    output_path = storage_root / "output.txt"
    committed = {"signature": "sig-1"}

    async def _action():
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text("ok", encoding="utf-8")
        committed["signature"] = "sig-2"

    result = asyncio.run(
        run_once_for_shared_bundle_storage(
            storage_root=storage_root,
            operation="demo",
            signature_path=signature_path,
            signature="sig-1",
            ready=output_path.exists,
            action=_action,
            signature_after_action=lambda: committed["signature"],
        )
    )

    assert result.status == "ran"
    assert signature_path.read_text(encoding="utf-8").strip() == "sig-2"


def test_run_once_for_shared_bundle_storage_skips_when_current(tmp_path):
    storage_root = tmp_path / "storage"
    storage_root.mkdir()
    signature_path = storage_root / ".demo.signature"
    output_path = storage_root / "output.txt"
    signature_path.write_text("sig-1\n", encoding="utf-8")
    output_path.write_text("ok", encoding="utf-8")
    calls = []

    async def _action():
        calls.append("run")

    result = asyncio.run(
        run_once_for_shared_bundle_storage(
            storage_root=storage_root,
            operation="demo",
            signature_path=signature_path,
            signature="sig-1",
            ready=output_path.exists,
            action=_action,
        )
    )

    assert result.status == "already_current"
    assert result.ran is False
    assert calls == []


def test_run_once_for_shared_bundle_storage_accepts_async_ready(tmp_path):
    storage_root = tmp_path / "storage"
    signature_path = storage_root / ".demo.signature"
    output_path = storage_root / "output.txt"
    calls = []

    async def _ready():
        await asyncio.sleep(0)
        return output_path.exists()

    async def _action():
        calls.append("run")
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text("ok", encoding="utf-8")

    result = asyncio.run(
        run_once_for_shared_bundle_storage(
            storage_root=storage_root,
            operation="demo",
            signature_path=signature_path,
            signature="sig-1",
            ready=_ready,
            action=_action,
        )
    )

    assert result.status == "ran"
    assert calls == ["run"]


def test_run_once_for_shared_bundle_storage_requires_async_action(tmp_path):
    storage_root = tmp_path / "storage"
    signature_path = storage_root / ".demo.signature"
    output_path = storage_root / "output.txt"

    with pytest.raises(TypeError, match="action must return an awaitable"):
        asyncio.run(
            run_once_for_shared_bundle_storage(
                storage_root=storage_root,
                operation="demo",
                signature_path=signature_path,
                signature="sig-1",
                ready=output_path.exists,
                action=lambda: output_path.write_text("ok", encoding="utf-8"),
            )
        )


def test_run_once_for_shared_bundle_storage_coalesces_concurrent_callers(tmp_path):
    storage_root = tmp_path / "storage"
    signature_path = storage_root / ".demo.signature"
    output_path = storage_root / "output.txt"
    calls = []

    async def _action():
        calls.append("run")
        await asyncio.sleep(0.05)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text("ok", encoding="utf-8")

    async def _case():
        return await asyncio.gather(
            run_once_for_shared_bundle_storage(
                storage_root=storage_root,
                operation="demo",
                signature_path=signature_path,
                signature="sig-1",
                ready=output_path.exists,
                action=_action,
            ),
            run_once_for_shared_bundle_storage(
                storage_root=storage_root,
                operation="demo",
                signature_path=signature_path,
                signature="sig-1",
                ready=output_path.exists,
                action=_action,
            ),
        )

    results = asyncio.run(_case())

    assert calls == ["run"]
    assert sorted(result.status for result in results) == ["became_current", "ran"]
    assert signature_path.read_text(encoding="utf-8").strip() == "sig-1"


@pytest.mark.asyncio
async def test_workers_share_bounded_failure_delays_but_changed_inputs_run_immediately(tmp_path, monkeypatch):
    clock = 100.0
    monkeypatch.setattr(bundle_once.time, "time", lambda: clock)
    signature_path = tmp_path / "demo.signature"
    output = tmp_path / "index.html"
    attempts = 0

    async def fail():
        nonlocal attempts
        attempts += 1
        await asyncio.sleep(0.02)
        raise RuntimeError("build failed")

    async def run(signature, action=fail):
        return await run_once_for_shared_bundle_storage(
            storage_root=tmp_path, operation="demo", signature_path=signature_path,
            signature=signature, ready=output.exists, action=action,
            failure_retry_delays=(60, 120), poll_interval_seconds=0.01,
        )

    results = await asyncio.gather(run("a"), run("a"), return_exceptions=True)
    assert attempts == 1
    assert {type(result) for result in results} == {RuntimeError, SharedStorageOnceBackoff}
    assert not signature_path.exists()

    clock += 60
    with pytest.raises(RuntimeError, match="build failed"):
        await run("a")
    clock += 60
    with pytest.raises(SharedStorageOnceBackoff) as blocked:
        await run("a")
    assert blocked.value.retry_after == 60 and attempts == 2
    clock += 60
    with pytest.raises(RuntimeError, match="build failed"):
        await run("a")
    with pytest.raises(SharedStorageOnceBackoff) as capped:
        await run("a")
    assert capped.value.retry_after == 120 and attempts == 3

    async def succeed():
        output.write_text("new build", encoding="utf-8")

    assert (await run("b", succeed)).status == "ran"
    assert signature_path.read_text(encoding="utf-8").strip() == "b"
    assert not (tmp_path / ".kdcube.once" / "demo.failure").exists()
    with pytest.raises(RuntimeError, match="build failed"):
        await run("a")
    assert attempts == 4 and output.read_text(encoding="utf-8") == "new build"


@pytest.mark.asyncio
async def test_failure_written_before_a_clock_correction_allows_a_retry(tmp_path, monkeypatch):
    clock = 3600.0
    monkeypatch.setattr(bundle_once.time, "time", lambda: clock)

    async def fail():
        raise RuntimeError("build failed")

    async def run():
        return await run_once_for_shared_bundle_storage(
            storage_root=tmp_path, operation="demo", signature_path=tmp_path / "demo.signature",
            signature="unchanged", ready=lambda: False, action=fail, failure_retry_delays=(60, 120),
        )

    with pytest.raises(RuntimeError, match="build failed"):
        await run()

    clock -= 3600
    with pytest.raises(RuntimeError, match="build failed"):
        await run()
    with pytest.raises(SharedStorageOnceBackoff) as blocked:
        await run()
    assert blocked.value.retry_after == 60


def test_run_once_for_shared_bundle_storage_heartbeat_keeps_live_lock_fresh(tmp_path):
    storage_root = tmp_path / "storage"
    signature_path = storage_root / ".demo.signature"
    output_path = storage_root / "output.txt"
    calls = []

    async def _action():
        calls.append("run")
        await asyncio.sleep(0.25)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text("ok", encoding="utf-8")

    async def _case():
        first = asyncio.create_task(
            run_once_for_shared_bundle_storage(
                storage_root=storage_root,
                operation="demo",
                signature_path=signature_path,
                signature="sig-1",
                ready=output_path.exists,
                action=_action,
                lock_ttl_seconds=0.12,
                lock_heartbeat_interval_seconds=0.03,
                poll_interval_seconds=0.02,
            )
        )
        await asyncio.sleep(0.08)
        second = await run_once_for_shared_bundle_storage(
            storage_root=storage_root,
            operation="demo",
            signature_path=signature_path,
            signature="sig-1",
            ready=output_path.exists,
            action=_action,
            lock_wait_seconds=1.0,
            lock_ttl_seconds=0.12,
            lock_heartbeat_interval_seconds=0.03,
            poll_interval_seconds=0.02,
        )
        return await first, second

    results = asyncio.run(_case())

    assert calls == ["run"]
    assert sorted(result.status for result in results) == ["became_current", "ran"]


def test_run_once_for_shared_bundle_storage_raises_when_lock_times_out_without_output(tmp_path):
    storage_root = tmp_path / "storage"
    lock_path = storage_root / ".kdcube.once" / "demo.lock"
    lock_path.mkdir(parents=True)
    signature_path = storage_root / ".demo.signature"
    output_path = storage_root / "output.txt"

    async def _action():
        output_path.write_text("ok", encoding="utf-8")

    with pytest.raises(SharedStorageOnceTimeout):
        asyncio.run(
            run_once_for_shared_bundle_storage(
                storage_root=storage_root,
                operation="demo",
                signature_path=signature_path,
                signature="sig-1",
                ready=output_path.exists,
                action=_action,
                lock_wait_seconds=0.01,
                lock_ttl_seconds=3600,
                poll_interval_seconds=0.01,
                allow_existing_on_timeout=False,
            )
        )


def test_run_once_for_shared_bundle_storage_uses_existing_output_while_locked_when_allowed(tmp_path):
    storage_root = tmp_path / "storage"
    lock_path = storage_root / ".kdcube.once" / "demo.lock"
    lock_path.mkdir(parents=True)
    signature_path = storage_root / ".demo.signature"
    signature_path.write_text("old-sig\n", encoding="utf-8")
    output_path = storage_root / "output.txt"
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text("ok", encoding="utf-8")
    calls = []

    async def _action():
        calls.append("run")

    result = asyncio.run(
        run_once_for_shared_bundle_storage(
            storage_root=storage_root,
            operation="demo",
            signature_path=signature_path,
            signature="new-sig",
            ready=output_path.exists,
            action=_action,
            lock_wait_seconds=60,
            lock_ttl_seconds=3600,
            allow_existing_while_locked=True,
        )
    )

    assert result.status == "lock_existing"
    assert result.ran is False
    assert calls == []
    assert signature_path.read_text(encoding="utf-8").strip() == "old-sig"


def test_run_once_for_shared_bundle_storage_removes_stale_lock(tmp_path):
    storage_root = tmp_path / "storage"
    lock_path = storage_root / ".kdcube.once" / "demo.lock"
    lock_path.mkdir(parents=True)
    old = time.time() - 3600
    lock_path.touch()
    lock_path.chmod(0o755)
    import os

    os.utime(lock_path, (old, old))
    signature_path = storage_root / ".demo.signature"
    output_path = storage_root / "output.txt"

    async def _action():
        output_path.write_text("ok", encoding="utf-8")

    result = asyncio.run(
        run_once_for_shared_bundle_storage(
            storage_root=storage_root,
            operation="demo",
            signature_path=signature_path,
            signature="sig-1",
            ready=output_path.exists,
            action=_action,
            lock_ttl_seconds=0.01,
        )
    )

    assert result.status == "ran"
    assert output_path.exists()
