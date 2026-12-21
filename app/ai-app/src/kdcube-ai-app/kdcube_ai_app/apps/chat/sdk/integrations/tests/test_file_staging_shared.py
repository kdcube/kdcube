"""Staged files on a URI ``STORAGE_PATH`` live on the shared storage, the same for every replica.

The regression (codex-eng@mac-pro, W1386): with ``STORAGE_PATH`` an ``s3://``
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
