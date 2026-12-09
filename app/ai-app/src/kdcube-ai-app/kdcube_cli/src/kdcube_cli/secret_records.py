# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter
"""Secret records: one secret value with its plain-text metadata, as a leaf of a nested secrets document.

A leaf of ``secrets.yaml``, of an app's ``secrets`` block in ``bundles.secrets.yaml`` or of an aws-sm grouped
document is either a bare string (as always) or a marked record::

    {"_secret": "v1", "value": "<the secret>", "description": "...", "labels": {...}, ...}

The marker is what makes a mapping a record: a mapping without ``_secret`` stays a namespace, so no existing key
(``a.value`` included) changes meaning. A record is one leaf for readers and writers alike:

- a read of its key returns ``value``; its other members are metadata, never child keys;
- a value-only write replaces ``value`` and keeps the metadata;
- a write or delete beneath it is refused (``secret_key_beneath_record``); a delete of its key removes it whole;
- flattening, inventories, export and comparison count it as one key.

Metadata is plain text and never secret (descriptions are listed without reading values). A per-secret file of
the secrets-file provider (``{"value": ...}``) takes the same metadata members beside ``value``.

This is the host CLI's copy of ``kdcube_ai_app.infra.secrets.records`` (the CLI does not import the SDK). Keep
the two identical in behaviour: ``kdcube_ai_app/infra/secrets/tests/test_secret_records.py`` runs one table
against both.
"""
from __future__ import annotations

import time
from typing import Any, Mapping

RECORD_MARKER = "_secret"
RECORD_VERSION = "v1"
# Members a record (or a per-secret file) may carry beside its value. Anything else is refused on read.
METADATA_FIELDS = frozenset({"description", "labels", "content_type", "created_at", "updated_at"})
RECORD_FIELDS = frozenset({RECORD_MARKER, "value"}) | METADATA_FIELDS
FILE_RECORD_FIELDS = frozenset({"value"}) | METADATA_FIELDS

BENEATH_RECORD = "secret_key_beneath_record"
RECORD_INVALID = "secret_record_invalid"


class SecretRecordError(ValueError):
    """A record is malformed, or a write would go beneath one. ``str(error)`` is the reason code."""


def is_record(node: Any) -> bool:
    """True for a mapping that claims to be a record (it carries the marker), valid or not."""
    return isinstance(node, Mapping) and RECORD_MARKER in node


def record_value(node: Mapping[str, Any]) -> str:
    """The value of a marked record; a record of another version or shape is refused, never read as text."""
    if (node.get(RECORD_MARKER) != RECORD_VERSION or not set(node) <= RECORD_FIELDS
            or type(node.get("value")) is not str):
        raise SecretRecordError(RECORD_INVALID)
    return node["value"]


def record_metadata(node: Mapping[str, Any]) -> dict[str, Any]:
    """The metadata members of a record or a per-secret file record (no value)."""
    return {key: node[key] for key in METADATA_FIELDS if key in node}


def leaf_value(node: Any) -> Any:
    """A leaf's value: a record's ``value``, anything else unchanged (strings, namespaces, None)."""
    return record_value(node) if is_record(node) else node


def _parts(path: str) -> list[str]:
    return [part.strip() for part in str(path or "").split(".") if part.strip()]


def resolve(root: Any, path: str) -> Any:
    """Walk ``path`` (dotted; list indexes allowed); a record on the way is a leaf, so nothing lies beneath it.

    Returns the record's value when the path ends at a record, the node otherwise, None when absent."""
    parts = _parts(path)
    cursor: Any = root
    for part in parts:
        if is_record(cursor):
            return None
        if isinstance(cursor, dict):
            cursor = cursor.get(part)
            if cursor is None:
                return None
            continue
        if isinstance(cursor, list) and part.isdigit():
            idx = int(part)
            if idx < 0 or idx >= len(cursor):
                return None
            cursor = cursor[idx]
            continue
        return None
    return leaf_value(cursor)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def set_value(root: dict[str, Any], path: str, value: str) -> None:
    """Set one leaf. A record there keeps its metadata (``updated_at`` is set); a record on the way is refused.

    A non-mapping on the way (a string leaf) is replaced by a namespace, as before records existed."""
    parts = _parts(path)
    if not parts:
        raise SecretRecordError("secret_key_path_empty")
    cursor = root
    for part in parts[:-1]:
        existing = cursor.get(part)
        if is_record(existing):
            raise SecretRecordError(BENEATH_RECORD)
        if not isinstance(existing, dict):
            existing = {}
            cursor[part] = existing
        cursor = existing
    current = cursor.get(parts[-1])
    if is_record(current):
        record_value(current)  # a malformed record is refused, never overwritten blind
        current["value"] = value
        current["updated_at"] = _now()
        return
    cursor[parts[-1]] = value


def delete(root: dict[str, Any], path: str) -> None:
    """Delete one leaf (a record whole) and prune emptied namespaces; a delete beneath a record is refused."""
    parts = _parts(path)
    if not parts:
        return

    def _walk(node: dict[str, Any], idx: int) -> bool:
        key = parts[idx]
        if key not in node:
            return not node
        if idx == len(parts) - 1:
            node.pop(key, None)
            return not node
        child = node.get(key)
        if is_record(child):
            raise SecretRecordError(BENEATH_RECORD)
        if not isinstance(child, dict):
            return not node
        if _walk(child, idx + 1):
            node.pop(key, None)
        return not node

    _walk(root, 0)


def flatten(prefix: str, node: Any, out: dict[str, str], *, invalid: list[str] | None = None) -> None:
    """Flatten a nested document into dotted keys; a record is one key with its value (empty values skipped).

    A malformed record is never read as text. With ``invalid`` its key is appended there and skipped, so the rest
    of the document still reads; without it the walk is refused, naming the key (``secret_record_invalid: <key>``).
    """
    if node is None:
        return
    if is_record(node):
        try:
            value = record_value(node)
        except SecretRecordError:
            if invalid is None:
                raise SecretRecordError(f"{RECORD_INVALID}: {prefix}") from None
            invalid.append(prefix)
            return
        if value != "" and prefix:
            out[prefix] = value
        return
    if isinstance(node, dict):
        for key, value in node.items():
            if key is None:
                continue
            child = str(key).strip()
            if not child:
                continue
            flatten(f"{prefix}.{child}" if prefix else child, value, out, invalid=invalid)
        return
    if isinstance(node, list):
        for idx, value in enumerate(node):
            flatten(f"{prefix}.{idx}" if prefix else str(idx), value, out, invalid=invalid)
        return
    if isinstance(node, str):
        if node == "":
            return
        out[prefix] = node
        return
    out[prefix] = str(node)


def read_file_record(record: Any, *, max_value_bytes: int) -> str:
    """The value of a per-secret file record: ``{"value"}`` plus optional metadata members, nothing else."""
    if (type(record) is not dict or "value" not in record or not set(record) <= FILE_RECORD_FIELDS
            or type(record["value"]) is not str or len(record["value"].encode("utf-8")) > max_value_bytes):
        raise SecretRecordError(RECORD_INVALID)
    return record["value"]


def file_record_for_write(value: str, existing: Mapping[str, Any] | None) -> dict[str, Any]:
    """The record a value-only write stores: the new value, the existing record's metadata kept."""
    record: dict[str, Any] = {"value": value}
    if existing:
        meta = record_metadata(existing)
        if meta:
            record.update(meta)
            record["updated_at"] = _now()
    return record
