# SPDX-License-Identifier: MIT
from __future__ import annotations

import os
import tempfile
import uuid
from pathlib import Path


SECRET_DESCRIPTOR_FILENAMES = frozenset({"secrets.yaml", "bundles.secrets.yaml"})
_OWNER_ONLY_MODE = 0o600


def is_secret_descriptor(path: Path) -> bool:
    return path.name in SECRET_DESCRIPTOR_FILENAMES


def enforce_secret_descriptor_permissions(path: Path) -> None:
    if os.name == "posix" and is_secret_descriptor(path) and path.exists():
        path.chmod(_OWNER_ONLY_MODE)


def _write_owner_only_bytes(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.tmp-", dir=str(path.parent))
    temp_path = Path(temp_name)
    try:
        if os.name == "posix":
            os.fchmod(fd, _OWNER_ONLY_MODE)
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        temp_path.replace(path)
        enforce_secret_descriptor_permissions(path)
    finally:
        if fd >= 0:
            os.close(fd)
        temp_path.unlink(missing_ok=True)


def _replace_plain_bytes(path: Path, payload: bytes) -> None:
    """Exchange the file in one step: a running KDCube reads it at any moment, and a file cut off in the middle
    would name no app. The file keeps its rights and its owner; a link stays a link."""
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    present = path.stat() if path.exists() else None
    temp_path = path.with_name(f".{path.name}.tmp-{uuid.uuid4().hex}")
    try:
        with temp_path.open("xb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
            if present is not None and os.name == "posix":
                made = os.fstat(handle.fileno())
                if (made.st_uid, made.st_gid) != (present.st_uid, present.st_gid):
                    os.fchown(handle.fileno(), present.st_uid, present.st_gid)
                os.fchmod(handle.fileno(), present.st_mode & 0o7777)
        temp_path.replace(path)
    except PermissionError:
        # Somebody else's file or folder that this user may write but not exchange: as before, in place.
        path.write_bytes(payload)
    finally:
        temp_path.unlink(missing_ok=True)


def _write_descriptor_bytes(path: Path, payload: bytes) -> None:
    if is_secret_descriptor(path):
        _write_owner_only_bytes(path, payload)
    else:
        _replace_plain_bytes(path, payload)


def write_descriptor_text(path: Path, text: str, *, encoding: str = "utf-8") -> None:
    _write_descriptor_bytes(path, text.encode(encoding))


def copy_descriptor_file(source: Path, target: Path) -> None:
    _write_descriptor_bytes(target, source.read_bytes())
