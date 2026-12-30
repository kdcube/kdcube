"""Staged files on a URI ``STORAGE_PATH`` live on the shared storage, the same for every replica.

The regression: with ``STORAGE_PATH`` an ``s3://``
URI, staging fell back to each container's own temp folder, so an upload staged
on replica A was "missing" when replica B finalized it. Here two replicas have
different temp folders and share one bucket (one in-memory backend).
"""

import asyncio
import json
import tempfile
import time
from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.sdk.integrations import file_staging as staging
from kdcube_ai_app.storage.storage import InMemoryStorageBackend

OWNER = SimpleNamespace(user_id="user-a", tenant="tenant-a", project="project-a")
OTHER = SimpleNamespace(user_id="user-b", tenant="tenant-a", project="project-a")
STORAGE_PATH = "s3://synthetic-bucket/deployment"


@pytest.fixture
def bucket(monkeypatch):
    """One shared bucket; every replica that resolves STORAGE_PATH reaches it."""
    shared = InMemoryStorageBackend()
    import kdcube_ai_app.storage.storage as storage_module

    monkeypatch.setattr(storage_module, "create_storage_backend", lambda uri, **kw: shared)
    monkeypatch.setattr(staging, "_shared_areas", {}, raising=False)
    return shared


def _replica(tmp_path, name, monkeypatch):
    """The staging root a replica resolves: its own temp folder, its own process-level cache."""
    temp = tmp_path / name
    temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    monkeypatch.setattr(staging, "_shared_areas", {}, raising=False)
    return staging.staging_root(STORAGE_PATH)


def test_a_file_staged_on_one_replica_is_finalized_on_another(tmp_path, monkeypatch, bucket):
    replica_a = _replica(tmp_path, "a", monkeypatch)
    ref = staging.new_staged_ref("report.pdf")
    staging.create_slot(replica_a, ref, OWNER)
    staging.save_staged(replica_a, ref, b"pdf bytes", owner=None)  # the public upload writes the slot

    replica_b = _replica(tmp_path, "b", monkeypatch)
    assert staging.load_staged(replica_b, ref, owner=OWNER) == ("report.pdf", b"pdf bytes")
    staging.delete_staged(replica_b, ref, owner=OWNER)

    with pytest.raises(FileNotFoundError):
        staging.load_staged(replica_a, ref, owner=OWNER)  # consumed everywhere
    local = [str(p.relative_to(tmp_path)) for name in ("a", "b") for p in (tmp_path / name).rglob("*")]
    assert not [p for p in local if "kdcube-integration-staging" in p], local  # no container-local slot
    assert not bucket.exists(staging._STAGING_DIRNAME + "/")


def test_the_owner_check_holds_on_every_replica(tmp_path, monkeypatch, bucket):
    area = _replica(tmp_path, "a", monkeypatch)
    ref = staging.new_staged_ref("image.png")
    staging.save_staged(area, ref, b"image", owner=OWNER)

    with pytest.raises(FileNotFoundError):
        staging.load_staged(area, ref, owner=OTHER)
    staging.delete_staged(area, ref, owner=OTHER)  # refused quietly
    assert staging.load_staged(area, ref, owner=OWNER) == ("image.png", b"image")


def test_a_public_upload_needs_a_slot_created_first(tmp_path, monkeypatch, bucket):
    area = _replica(tmp_path, "a", monkeypatch)
    ref = staging.new_staged_ref("image.png")
    with pytest.raises(FileNotFoundError):
        staging.save_staged(area, ref, b"image", owner=None)
    assert not bucket.exists(staging._STAGING_DIRNAME + "/")


def test_a_slot_is_created_once(tmp_path, monkeypatch, bucket):
    area = _replica(tmp_path, "a", monkeypatch)
    ref = staging.new_staged_ref("image.png")
    staging.create_slot(area, ref, OWNER)
    with pytest.raises(FileExistsError):
        staging.create_slot(area, ref, OTHER)  # a second creator never takes the slot over
    staging.save_staged(area, ref, b"image", owner=None)
    assert staging.load_staged(area, ref, owner=OWNER) == ("image.png", b"image")


def test_an_expired_slot_is_refused_on_every_replica(tmp_path, monkeypatch, bucket):
    area = _replica(tmp_path, "a", monkeypatch)
    ref = staging.new_staged_ref("image.png")
    staging.save_staged(area, ref, b"bytes", owner=OWNER)
    now = time.time()
    monkeypatch.setattr(staging.time, "time", lambda: now + staging.STAGED_TTL_SECONDS + 1)
    with pytest.raises(FileNotFoundError):
        staging.load_staged(area, ref, owner=OWNER)


def test_a_replica_whose_clock_is_a_little_behind_still_reads_the_slot(tmp_path, monkeypatch, bucket):
    area = _replica(tmp_path, "a", monkeypatch)
    ref = staging.new_staged_ref("image.png")
    staging.save_staged(area, ref, b"bytes", owner=OWNER)
    now = time.time()
    monkeypatch.setattr(staging.time, "time", lambda: now - 30)  # replica B's clock
    assert staging.load_staged(area, ref, owner=OWNER) == ("image.png", b"bytes")
    monkeypatch.setattr(staging.time, "time", lambda: now - 3600)  # far in the past: refused
    with pytest.raises(FileNotFoundError):
        staging.load_staged(area, ref, owner=OWNER)


def test_a_file_somebody_is_asked_about_is_kept_for_a_day_on_every_replica(tmp_path, monkeypatch, bucket):
    area, other = _replica(tmp_path, "a", monkeypatch), _replica(tmp_path, "b", monkeypatch)
    ref, empty, now = staging.new_staged_ref("image.png"), staging.new_staged_ref("empty.png"), time.time()
    staging.save_staged(area, ref, b"bytes", owner=OWNER)
    staging.create_slot(area, empty, OWNER)
    for wrong, owner in ((ref, OTHER), (ref, None), (empty, OWNER), (staging.new_staged_ref("image.png"), OWNER)):
        with pytest.raises(FileNotFoundError):
            staging.keep_staged(other, wrong, owner=owner)
    asked = now + staging.STAGED_TTL_SECONDS - 60
    monkeypatch.setattr(staging.time, "time", lambda: asked)
    asyncio.run(staging.keep_staged_a(other, ref, owner=OWNER))
    monkeypatch.setattr(staging.time, "time", lambda: asked + staging.STAGED_TTL_MAX_SECONDS - 1)
    assert staging.load_staged(area, ref, owner=OWNER) == ("image.png", b"bytes")
    monkeypatch.setattr(staging.time, "time", lambda: asked + staging.STAGED_TTL_MAX_SECONDS + 1)
    with pytest.raises(FileNotFoundError):
        staging.load_staged(area, ref, owner=OWNER)


def test_no_replica_sweeps_the_shared_area(tmp_path, monkeypatch, bucket):
    area = _replica(tmp_path, "a", monkeypatch)
    ref = staging.new_staged_ref("image.png")
    staging.save_staged(area, ref, b"bytes", owner=OWNER)

    def no_listing(*_a, **_k):
        pytest.fail("a replica must never list the shared staging prefix")

    monkeypatch.setattr(bucket, "list_dir", no_listing)
    monkeypatch.setattr(bucket, "list_with_prefix", no_listing)
    staging.sweep_expired(area, ttl_seconds=0)
    staging.save_staged(area, staging.new_staged_ref("b.png"), b"b", owner=OWNER)
    staging.create_slot(area, staging.new_staged_ref("c.png"), OWNER)


def test_one_write_and_one_read_per_staged_file(tmp_path, monkeypatch, bucket):
    area = _replica(tmp_path, "a", monkeypatch)
    ref = staging.new_staged_ref("image.png")
    staging.create_slot(area, ref, OWNER)
    writes, reads = [], []
    write, read = bucket.write_bytes, bucket.read_bytes
    monkeypatch.setattr(bucket, "write_bytes", lambda path, data, meta=None: (writes.append(path), write(path, data, meta))[1])
    monkeypatch.setattr(bucket, "read_bytes", lambda path: (reads.append(path), read(path))[1])

    staging.save_staged(area, ref, b"image", owner=None)
    staging.load_staged(area, ref, owner=OWNER)

    staged_id, _ = staging.parse_staged_ref(ref)
    assert [p for p in writes if not p.endswith(".owner.json")] == [f"kdcube-integration-staging/{staged_id}/image.png"]
    assert [p for p in reads if not p.endswith(".owner.json")] == [f"kdcube-integration-staging/{staged_id}/image.png"]


def test_a_slot_can_be_created_from_inside_a_running_event_loop(tmp_path, monkeypatch, bucket):
    """The services app calls create_slot synchronously from an async operation."""
    area = _replica(tmp_path, "a", monkeypatch)
    ref = staging.new_staged_ref("image.png")

    async def operation():
        staging.create_slot(area, ref, OWNER)

    asyncio.run(operation())
    staged_id, _ = staging.parse_staged_ref(ref)
    record = json.loads(bucket.read_bytes(f"kdcube-integration-staging/{staged_id}/.owner.json"))
    assert record["user"] == "user-a"


def test_a_local_storage_path_keeps_its_folder(tmp_path):
    assert staging.staging_root(str(tmp_path)) == tmp_path / "kdcube-integration-staging"
    assert staging.staging_root(tmp_path.as_uri()) == tmp_path / "kdcube-integration-staging"


# ---- the event loop never waits on the store (review of #667) ---------------

import ast as _ast
import threading
from pathlib import Path as _Path

from kdcube_ai_app.storage.storage import StorageUnavailableError


class _ThreadRecordingBackend(InMemoryStorageBackend):
    def __init__(self):
        super().__init__()
        self.threads = set()

    def read_bytes(self, path):
        self.threads.add(threading.get_ident())
        return super().read_bytes(path)

    def write_bytes(self, path, data, meta=None, **kwargs):
        self.threads.add(threading.get_ident())
        return super().write_bytes(path, data, meta, **kwargs)

    def delete_tree(self, path):
        self.threads.add(threading.get_ident())
        return super().delete_tree(path)


def test_the_async_variants_never_touch_the_store_on_the_loop_thread(monkeypatch):
    backend = _ThreadRecordingBackend()
    area = staging.SharedStagingArea(backend)
    ref = staging.new_staged_ref("image.png")

    async def flow():
        loop_thread = threading.get_ident()
        await staging.create_slot_a(area, ref, OWNER)
        await staging.save_staged_a(area, ref, b"bytes", owner=None)
        assert await staging.load_staged_a(area, ref, owner=OWNER) == ("image.png", b"bytes")
        await staging.delete_staged_a(area, ref, owner=OWNER)
        return loop_thread

    loop_thread = asyncio.run(flow())
    assert backend.threads and loop_thread not in backend.threads


# Staging calls that reach the store, and the sync helpers that make them.
_BLOCKING = {
    "create_slot", "save_staged", "load_staged", "delete_staged",
    "resolve_payload_file_entries", "serve_provider_fetch",
    "_image_file_item", "_discard_upload", "load_staged_image", "_resolve_image_files",
}


def test_no_async_function_calls_a_blocking_staging_function_directly():
    """Async code awaits the `_a` variants or `asyncio.to_thread`; a direct call would block the loop on S3."""
    sdk = _Path(staging.__file__).resolve().parents[1]
    found = []
    for root in (sdk / "integrations", sdk / "examples" / "bundles"):
        for path in root.rglob("*.py"):
            if "tests" in path.parts:
                continue
            tree = _ast.parse(path.read_text())

            def walk(node, fn):
                for child in _ast.iter_child_nodes(node):
                    current = child if isinstance(child, (_ast.FunctionDef, _ast.AsyncFunctionDef)) else fn
                    if isinstance(child, _ast.Call) and isinstance(fn, _ast.AsyncFunctionDef):
                        func = child.func
                        name = func.attr if isinstance(func, _ast.Attribute) else getattr(func, "id", None)
                        if name in _BLOCKING:
                            found.append(f"{path.relative_to(sdk)}:{child.lineno} {name} in async {fn.name}")
                    walk(child, current)

            walk(tree, None)
    assert found == []


def test_an_unavailable_store_is_not_reported_as_a_missing_file(tmp_path, monkeypatch, bucket):
    area = _replica(tmp_path, "a", monkeypatch)
    ref = staging.new_staged_ref("image.png")
    staging.save_staged(area, ref, b"bytes", owner=OWNER)

    def down(_path):
        raise StorageUnavailableError(_path, retryable=True, code="SlowDown")

    monkeypatch.setattr(bucket, "read_bytes", down)
    with pytest.raises(StorageUnavailableError):
        staging.load_staged(area, ref, owner=OWNER)


@pytest.mark.parametrize("old_renewal", [False, True])
def test_replicas_stop_renewing_one_day_after_the_original_slot_time(tmp_path, monkeypatch, bucket, old_renewal):
    area, replica = _replica(tmp_path, "a", monkeypatch), _replica(tmp_path, "b", monkeypatch)
    now, elapsed = time.time(), [0]
    monkeypatch.setattr(staging.time, "time", lambda: now + elapsed[0])
    ref = staging.new_staged_ref("image.png")
    staging.save_staged(area, ref, b"bytes", owner=OWNER)
    if old_renewal:
        staged_id, _ = staging.parse_staged_ref(ref)
        owner_key = area.key(staged_id, ".owner.json")
        record = json.loads(area.backend.read_bytes(owner_key))
        area.backend.write_bytes(owner_key, json.dumps({**record, "ttl": staging.STAGED_TTL_MAX_SECONDS}).encode())

    day = staging.STAGED_TTL_MAX_SECONDS
    for offset, store in ((staging.STAGED_TTL_SECONDS // 2, replica), (day - 1, area)):
        elapsed[0] = offset
        staging.keep_staged(store, ref, owner=OWNER)
    elapsed[0] = day
    with pytest.raises(FileNotFoundError):
        staging.keep_staged(replica, ref, owner=OWNER)
    elapsed[0] = 2 * day - 2
    assert staging.load_staged(replica, ref, owner=OWNER) == ("image.png", b"bytes")
    elapsed[0] = 2 * day
    with pytest.raises(FileNotFoundError):
        staging.load_staged(area, ref, owner=OWNER)
