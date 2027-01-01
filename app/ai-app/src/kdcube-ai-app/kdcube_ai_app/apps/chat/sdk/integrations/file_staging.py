# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Staged inbound files for integration actions.

The mirror of the signed download URL: an external agent asks the namespace
for an upload slot (``request_upload``), PUTs the bytes to the returned signed
URL over plain HTTP — never through the model's context — and then references
the returned ``staged:`` ref in ``send``/``upload_file`` payloads. The adapter
resolves the staged bytes into the tool workspace at action time and deletes
them after use (single-use refs with a short TTL sweep as backstop).

The authenticated upload request creates an owner-bound slot before minting a
capability. Consumers pass their trusted context explicitly as ``owner`` for
loads and cleanup; provider-fetch reads explicitly pass ``None`` after checking
their signed capability. Public uploads use ``owner=None`` only to write an
existing slot. Trusted actions stage new provider copies with ``owner=ctx``.

Where staged files live: with a local ``STORAGE_PATH`` a folder under it, as
before. With a URI ``STORAGE_PATH`` (``s3://...``, several replicas) the shared
storage backend itself (``SharedStagingArea``), so a slot created on one
replica is written, read, consumed and refused the same on every other. Each
staged file costs one write and one read there, and its deletion after use.
Expiry is enforced by the consumer (a slot older than the TTL is refused on
every replica); the stored bytes of a slot nobody consumed are removed by the
store's own expiry rule on the staging prefix (see ``SharedStagingArea``),
never by a sweep per replica.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import json
import math
import os
import pathlib
import re
import shutil
import stat
import threading
import time
import uuid
from typing import Any, Union

from kdcube_ai_app.storage.storage import StorageUnavailableError

STAGED_REF_PREFIX = "staged:"
STAGED_TTL_SECONDS = 3600
# A slot may ask for more when a person has to look at its file first; never for more than this.
STAGED_TTL_MAX_SECONDS = 24 * 3600
MAX_STAGED_FILE_BYTES = 25 * 1024 * 1024
_STAGING_DIRNAME = "kdcube-integration-staging"
_STAGED_ID = re.compile(r"[0-9a-f]{32}")
_OWNER_FILENAME = ".owner.json"
_NOT_FOUND = "staged file not found (expired, already used, or never uploaded)"
# Replicas' clocks differ a little: a slot created "in the future" by this much is still valid.
_CLOCK_SKEW_SECONDS = 60


def _safe_filename(raw: str) -> str:
    name = pathlib.PurePosixPath(str(raw or "").replace("\\", "/")).name.strip()
    if not name or name in {".", ".."} or "\x00" in name or name.casefold() == _OWNER_FILENAME:
        raise ValueError("A staged file needs a plain filename (no directories).")
    return name


class SharedStagingArea:
    """Staged files on the shared storage backend, the same for every replica.

    Layout, under the backend's root: ``kdcube-integration-staging/<id>/.owner.json``
    (written create-only when the slot is made) and ``.../<id>/<filename>``.
    The owner record carries its creation time; every read checks it, so an
    expired slot is refused everywhere. Nothing sweeps the prefix per replica:
    on S3 the deployment gives ``<prefix>/kdcube-integration-staging/`` an
    expiration lifecycle rule (one day is the shortest S3 offers), which
    removes what was never consumed.
    """

    def __init__(self, backend: Any, *, prefix: str = _STAGING_DIRNAME) -> None:
        self.backend = backend
        self.prefix = prefix.strip("/")

    def key(self, staged_id: str, filename: str = "") -> str:
        if not _STAGED_ID.fullmatch(staged_id):
            raise ValueError("Invalid staged file identity.")
        slot = f"{self.prefix}/{staged_id}"
        if not filename:
            return slot
        if filename != _OWNER_FILENAME and _safe_filename(filename) != filename:
            raise ValueError("Invalid staged filename.")
        return f"{slot}/{filename}"


StagingRoot = Union[pathlib.Path, SharedStagingArea]

_shared_areas: dict[str, SharedStagingArea] = {}
_shared_areas_lock = threading.Lock()


def staging_root(storage_path: str = "") -> StagingRoot:
    """Where staged files live until an action consumes them.

    A local ``STORAGE_PATH``: a folder under it, shared by every proc worker on
    the host. A URI ``STORAGE_PATH``: the shared storage backend, so every
    replica sees the same slots. Without a ``STORAGE_PATH``: the system temp
    folder (a single local process). Upload route and action resolution must
    agree on this, so both derive it from the same entrypoint settings.
    """
    base = str(storage_path or "").strip()
    if base and "://" in base and not base.startswith("file://"):
        with _shared_areas_lock:
            area = _shared_areas.get(base)
            if area is None:
                from kdcube_ai_app.storage.storage import create_storage_backend

                area = _shared_areas[base] = SharedStagingArea(create_storage_backend(base))
            return area
    if base.startswith("file://"):
        from urllib.parse import unquote, urlparse

        base = unquote(urlparse(base).path)
    if base:
        root = pathlib.Path(base) / _STAGING_DIRNAME
    else:
        import tempfile

        root = pathlib.Path(tempfile.gettempdir()) / _STAGING_DIRNAME
    root.mkdir(parents=True, exist_ok=True)
    return root


def new_staged_ref(filename: str) -> str:
    return f"{STAGED_REF_PREFIX}{uuid.uuid4().hex}:{_safe_filename(filename)}"


def parse_staged_ref(ref: str) -> tuple[str, str]:
    """``staged:<id>:<filename>`` -> (id, filename); raises ValueError otherwise."""
    text = str(ref or "").strip()
    if not text.startswith(STAGED_REF_PREFIX):
        raise ValueError(f"not a staged ref: {text!r}")
    rest = text[len(STAGED_REF_PREFIX):]
    staged_id, _, filename = rest.partition(":")
    if not _STAGED_ID.fullmatch(staged_id) or not filename or _safe_filename(filename) != filename:
        raise ValueError("Malformed staged file reference. Request a new upload slot.")
    return staged_id, filename


def _staged_dir(root: pathlib.Path, staged_id: str) -> pathlib.Path:
    if not _STAGED_ID.fullmatch(staged_id):
        raise ValueError("Invalid staged file identity.")
    base = pathlib.Path(root).resolve()
    slot = base / staged_id
    if slot.is_symlink() or slot.resolve().parent != base:
        raise ValueError("Invalid staged file location.")
    return slot


def _staged_path(root: pathlib.Path, staged_id: str, filename: str) -> pathlib.Path:
    slot = _staged_dir(root, staged_id)
    if _safe_filename(filename) != filename:
        raise ValueError("Invalid staged filename.")
    target = slot / filename
    if target.is_symlink() or target.resolve().parent != slot:
        raise ValueError("Invalid staged file location.")
    return target


def _owner_identity(owner) -> dict[str, str]:
    def field(name, alternate=""):
        if isinstance(owner, dict):
            return str(owner.get(name) or owner.get(alternate) or "").strip()
        return str(getattr(owner, name, "") or getattr(owner, alternate, "") or "").strip()
    identity = {"user": field("user_id"), "tenant": field("tenant", "tenant_id"), "project": field("project", "project_id")}
    if not all(identity.values()):
        raise FileNotFoundError(_NOT_FOUND)
    return identity


@contextlib.contextmanager
def _open_slot(root: pathlib.Path, staged_id: str):
    # Pin the checked directory while checking ownership and accessing bytes.
    # openat + NOFOLLOW prevents a concurrent slot/file symlink substitution.
    slot = _staged_dir(root, staged_id)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    root_fd = os.open(slot.parent, flags)
    try:
        slot_fd = os.open(staged_id, flags, dir_fd=root_fd)
        try:
            yield slot, slot_fd
        finally:
            os.close(slot_fd)
    finally:
        os.close(root_fd)


def _read_file(slot_fd: int, filename: str, limit: int) -> bytes:
    fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=slot_fd)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
            raise FileNotFoundError(_NOT_FOUND)
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise FileNotFoundError(_NOT_FOUND)
        return data


def _checked_owner(raw: bytes, owner, *, skew: float = 0) -> dict:
    """The slot's owner record, when it is well formed, unexpired and (unless None) owned by ``owner``."""
    try:
        record = json.loads(raw)
        if not isinstance(record, dict) or set(record) - {"ttl", "first_created"} != {"user", "tenant", "project", "created"}:
            raise ValueError
        if not all(isinstance(record[key], str) and record[key].strip() for key in ("user", "tenant", "project")):
            raise ValueError
        created = record["created"]
        now, ttl = time.time(), record.get("ttl", STAGED_TTL_SECONDS)
        if type(ttl) is not int or not 0 < ttl <= STAGED_TTL_MAX_SECONDS:
            raise ValueError
        if type(created) not in (int, float) or not math.isfinite(created) or created > now + skew or created + ttl < now:
            raise ValueError
        first_created = record.get("first_created", created)
        if (type(first_created) not in (int, float) or not math.isfinite(first_created)
                or not first_created <= created < first_created + STAGED_TTL_MAX_SECONDS):
            raise ValueError
        if owner is not None and any(record[key] != value for key, value in _owner_identity(owner).items()):
            raise ValueError
        return record
    except (OSError, ValueError, TypeError) as exc:
        raise FileNotFoundError(_NOT_FOUND) from exc


def _slot_owner(slot_fd: int, owner) -> dict:
    try:
        raw = _read_file(slot_fd, _OWNER_FILENAME, 4096)
    except (OSError, ValueError) as exc:
        raise FileNotFoundError(_NOT_FOUND) from exc
    return _checked_owner(raw, owner)


def _run(coro):
    """Run a backend coroutine from these synchronous functions, also when the caller's thread runs a loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def _shared_owner(area: SharedStagingArea, staged_id: str, owner) -> dict:
    try:
        raw = area.backend.read_bytes(area.key(staged_id, _OWNER_FILENAME))
    except StorageUnavailableError:
        raise  # the store did not answer: retryable, never "not found"
    except (OSError, ValueError) as exc:  # missing (FileNotFoundError) or unreadable
        raise FileNotFoundError(_NOT_FOUND) from exc
    if len(raw) > 4096:
        raise FileNotFoundError(_NOT_FOUND)
    return _checked_owner(raw, owner, skew=_CLOCK_SKEW_SECONDS)


def _write_file(slot_fd: int, filename: str, data: bytes) -> None:
    temporary = ".upload-" + uuid.uuid4().hex
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=slot_fd)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.replace(temporary, filename, src_dir_fd=slot_fd, dst_dir_fd=slot_fd)
    finally:
        try:
            os.unlink(temporary, dir_fd=slot_fd)
        except FileNotFoundError:
            pass


def create_slot(root: pathlib.Path, staged_ref: str, owner, *, ttl_seconds: int = STAGED_TTL_SECONDS) -> pathlib.Path:
    """Create a new slot bound to the authenticated request's user and scope."""
    staged_id, _ = parse_staged_ref(staged_ref)
    record = {**_owner_identity(owner), "created": time.time()}
    if ttl_seconds != STAGED_TTL_SECONDS:
        record["ttl"] = max(1, min(int(ttl_seconds), STAGED_TTL_MAX_SECONDS))
    if isinstance(root, SharedStagingArea):
        # Create-only: a slot that exists raises FileExistsError, as the local mkdir does.
        _run(root.backend.create_bytes_a(root.key(staged_id, _OWNER_FILENAME), json.dumps(record).encode()))
        return root.key(staged_id)
    slot = _staged_dir(root, staged_id)
    slot.parent.mkdir(parents=True, exist_ok=True)
    slot.mkdir(mode=0o700)
    with _open_slot(root, staged_id) as (_, slot_fd):
        _write_file(slot_fd, _OWNER_FILENAME, json.dumps(record).encode())
    sweep_expired(root)
    return slot


def save_staged(root: pathlib.Path, staged_ref: str, data: bytes, *, owner) -> pathlib.Path:
    staged_id, filename = parse_staged_ref(staged_ref)
    if len(data) > MAX_STAGED_FILE_BYTES:
        raise ValueError(f"staged file exceeds the {MAX_STAGED_FILE_BYTES}-byte limit")
    if owner is not None:
        try:
            create_slot(root, staged_ref, owner)
        except FileExistsError:
            pass
    if isinstance(root, SharedStagingArea):
        _shared_owner(root, staged_id, owner)
        target = root.key(staged_id, filename)
        try:
            root.backend.write_bytes(target, data)
        except StorageUnavailableError:
            raise
        except OSError as exc:
            # The slot's owner was just read, so a failed write is the store's failure, never a missing slot: once
            # an S3 writer bug read as "missing" and hid every staged save on S3.
            cause = exc.__cause__ or exc
            raise StorageUnavailableError(target, retryable=False, code=type(cause).__name__) from exc
        return target
    target = _staged_path(root, staged_id, filename)
    try:
        with _open_slot(root, staged_id) as (_, slot_fd):
            _slot_owner(slot_fd, owner)
            _write_file(slot_fd, filename, data)
    except OSError as exc:
        raise FileNotFoundError(_NOT_FOUND) from exc
    sweep_expired(root)
    return target


def load_staged(root: pathlib.Path, staged_ref: str, *, owner) -> tuple[str, bytes]:
    """Read an owned slot. Only a verified provider-fetch capability uses None."""
    staged_id, filename = parse_staged_ref(staged_ref)
    if isinstance(root, SharedStagingArea):
        _shared_owner(root, staged_id, owner)
        try:
            data = root.backend.read_bytes(root.key(staged_id, filename))
        except StorageUnavailableError:
            raise
        except (OSError, ValueError) as exc:
            raise FileNotFoundError(_NOT_FOUND) from exc
        if len(data) > MAX_STAGED_FILE_BYTES:
            raise FileNotFoundError(_NOT_FOUND)
        return filename, data
    try:
        _staged_path(root, staged_id, filename)
        with _open_slot(root, staged_id) as (_, slot_fd):
            _slot_owner(slot_fd, owner)
            return filename, _read_file(slot_fd, filename, MAX_STAGED_FILE_BYTES)
    except (OSError, ValueError) as exc:
        raise FileNotFoundError(_NOT_FOUND) from exc


def keep_staged(root: pathlib.Path, staged_ref: str, *, owner) -> None:
    """Give a file that was laid down the longest time from now on, because a person is being asked about it.

    The first day's cutoff is measured from the slot's initial timestamp. A legacy record starts from its
    currently recorded creation time. A renewal before the cutoff keeps the file for a full day. A late
    renewal raises ``FileNotFoundError`` so the caller can request a fresh upload before asking the owner.
    """
    staged_id, filename = parse_staged_ref(staged_ref)
    if owner is None:
        raise FileNotFoundError(_NOT_FOUND)

    def renewed(record: dict) -> bytes:
        now = time.time()
        first_created = record.get("first_created", record["created"])
        if now >= first_created + STAGED_TTL_MAX_SECONDS:
            raise FileNotFoundError(_NOT_FOUND)
        return json.dumps({**record, "first_created": first_created, "created": max(now, first_created),
                           "ttl": STAGED_TTL_MAX_SECONDS}).encode()

    if isinstance(root, SharedStagingArea):
        record = _shared_owner(root, staged_id, owner)
        if not root.backend.exists(root.key(staged_id, filename)):
            raise FileNotFoundError(_NOT_FOUND)
        root.backend.write_bytes(root.key(staged_id, _OWNER_FILENAME), renewed(record))
        return
    try:
        with _open_slot(root, staged_id) as (_, slot_fd):
            record = _slot_owner(slot_fd, owner)
            if not stat.S_ISREG(os.stat(filename, dir_fd=slot_fd, follow_symlinks=False).st_mode):
                raise FileNotFoundError(_NOT_FOUND)
            _write_file(slot_fd, _OWNER_FILENAME, renewed(record))
    except (OSError, ValueError) as exc:
        raise FileNotFoundError(_NOT_FOUND) from exc


def delete_staged(root: pathlib.Path, staged_ref: str, *, owner) -> None:
    try:
        staged_id, _filename = parse_staged_ref(staged_ref)
        if isinstance(root, SharedStagingArea):
            _shared_owner(root, staged_id, owner)
            root.backend.delete_tree(root.key(staged_id) + "/")
            return
        with _open_slot(root, staged_id) as (slot, slot_fd):
            _slot_owner(slot_fd, owner)
            # rmtree's directory-fd implementation refuses substituted links.
            root_fd = os.open(slot.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                if os.stat(staged_id, dir_fd=root_fd, follow_symlinks=False).st_ino == os.fstat(slot_fd).st_ino:
                    shutil.rmtree(staged_id, dir_fd=root_fd)
            finally:
                os.close(root_fd)
    except (OSError, ValueError):
        return


def _asked_for_longer(root: pathlib.Path, staged_id: str) -> bool:
    """Whether this slot asked for more than the usual time and still has some of it."""
    try:
        with _open_slot(root, staged_id) as (_, slot_fd):
            return "ttl" in _slot_owner(slot_fd, None)
    except (OSError, ValueError):
        return False


def sweep_expired(root: pathlib.Path, *, ttl_seconds: int = STAGED_TTL_SECONDS) -> None:
    """Best-effort removal of staged dirs older than the TTL.

    Local folders only. A shared area is never swept by a replica: its unread
    slots expire by the store's own rule (see ``SharedStagingArea``).
    """
    if isinstance(root, SharedStagingArea):
        return
    cutoff = time.time() - max(60, int(ttl_seconds))
    try:
        for entry in pathlib.Path(root).iterdir():
            try:
                slot = _staged_dir(root, entry.name)
                if slot.is_dir() and slot.stat().st_mtime < cutoff and not _asked_for_longer(root, entry.name):
                    base_fd = os.open(slot.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                    try:
                        shutil.rmtree(slot.name, dir_fd=base_fd)
                    finally:
                        os.close(base_fd)
            except (OSError, ValueError):
                continue
    except OSError:
        pass


# ---- from async code ------------------------------------------------------
# On a shared area every call above is a network round trip (an S3 GET, a PUT
# of up to MAX_STAGED_FILE_BYTES), and even a local folder is disk I/O: async
# code awaits these, so the event loop never waits on the store.


async def create_slot_a(root: StagingRoot, staged_ref: str, owner, *, ttl_seconds: int = STAGED_TTL_SECONDS):
    """``create_slot`` in a worker thread."""
    return await asyncio.to_thread(create_slot, root, staged_ref, owner, ttl_seconds=ttl_seconds)


async def save_staged_a(root: StagingRoot, staged_ref: str, data: bytes, *, owner):
    """``save_staged`` in a worker thread."""
    return await asyncio.to_thread(save_staged, root, staged_ref, data, owner=owner)


async def load_staged_a(root: StagingRoot, staged_ref: str, *, owner) -> tuple[str, bytes]:
    """``load_staged`` in a worker thread."""
    return await asyncio.to_thread(load_staged, root, staged_ref, owner=owner)


async def keep_staged_a(root: StagingRoot, staged_ref: str, *, owner) -> None:
    """``keep_staged`` in a worker thread."""
    await asyncio.to_thread(keep_staged, root, staged_ref, owner=owner)


async def delete_staged_a(root: StagingRoot, staged_ref: str, *, owner) -> None:
    """``delete_staged`` in a worker thread."""
    await asyncio.to_thread(delete_staged, root, staged_ref, owner=owner)


__all__ = [
    "create_slot_a",
    "save_staged_a",
    "load_staged_a",
    "delete_staged_a",
    "keep_staged",
    "keep_staged_a",
    "MAX_STAGED_FILE_BYTES",
    "STAGED_REF_PREFIX",
    "STAGED_TTL_SECONDS",
    "SharedStagingArea",
    "create_slot",
    "delete_staged",
    "load_staged",
    "new_staged_ref",
    "parse_staged_ref",
    "save_staged",
    "staging_root",
    "sweep_expired",
]
