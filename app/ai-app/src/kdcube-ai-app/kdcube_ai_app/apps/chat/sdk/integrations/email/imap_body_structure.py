# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Attachment information from the same IMAP FETCH as a message's headers."""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any


_HEADER_LITERAL = re.compile(
    rb"\bBODY\[HEADER(?:\.FIELDS(?:\.NOT)?(?: \([^)]*\))?)?\](?:<\d+>)?\s+\{\d+\}$",
    re.IGNORECASE,
)
_BODY_STRUCTURE = re.compile(rb"(?:^|\s)BODYSTRUCTURE\s*(?=\()", re.IGNORECASE)
_TOKEN = re.compile(rb'\s*(?:(\()|(\))|"((?:[^"\\\r\n]|\\[^\r\n])*)"|\{(\d{1,10})\}\r\n|([^\s(){}"]+))')
_MAX_DEPTH = 32
_MAX_METADATA_BYTES = 64 * 1024


def fetch_header_and_structure(data: Iterable[Any]) -> tuple[bytes, bytes, bool | None]:
    """Keep the header literal separate from any literal MIME parameter values."""
    header = b""
    metadata = bytearray()
    for item in data or ():
        if isinstance(item, tuple) and len(item) == 2 and isinstance(item[0], bytes) and isinstance(item[1], bytes):
            prefix, literal = item
            if match := _HEADER_LITERAL.search(prefix):
                header = literal
                wire = prefix[:match.start()] + b"HEADER NIL"
            elif len(literal) <= _MAX_METADATA_BYTES:
                wire = prefix + b"\r\n" + literal
            else:
                # Preserve the header and date even if a MIME parameter is too large to inspect.
                wire = prefix + b"\r\n"
        elif isinstance(item, bytes):
            wire = item
        else:
            continue
        metadata.extend(wire)
        metadata.extend(b" ")
    raw = bytes(metadata)
    structure = _BODY_STRUCTURE.search(raw)
    if structure is None:
        return header, raw, None
    body = _read_list(raw[structure.end():structure.end() + _MAX_METADATA_BYTES])
    return header, raw, _has_attachment(body)


def _read_list(raw: bytes) -> list | None:
    """Read a bounded MIME list, treating quoted and counted strings as atoms."""
    cursor = 0
    stack: list[list] = []
    while match := _TOKEN.match(raw, cursor):
        opening, closing, quoted, literal_size, atom = match.groups()
        cursor = match.end()
        if opening:
            if len(stack) >= _MAX_DEPTH:
                return None
            node: list = []
            if stack:
                stack[-1].append(node)
            stack.append(node)
        elif closing:
            if not stack:
                return None
            node = stack.pop()
            if not stack:
                return node
        elif not stack:
            return None
        elif quoted is not None:
            stack[-1].append(re.sub(rb"\\(.)", rb"\1", quoted))
        elif literal_size is not None:
            end = cursor + int(literal_size)
            if end > len(raw):
                return None
            stack[-1].append(raw[cursor:end])
            cursor = end
        else:
            stack[-1].append(None if atom.upper() == b"NIL" else atom)
    return None


def _param(params: list | None, key: bytes) -> bool:
    if not isinstance(params, list):
        return False
    return any(isinstance(name, bytes) and name.split(b"*", 1)[0].upper() == key and isinstance(value, bytes) and value.strip()
               for name, value in zip(params[::2], params[1::2]))


def _has_attachment(part: list | None) -> bool | None:
    if not part:
        return None
    if isinstance(part[0], list):
        children = []
        for child in part:
            if not isinstance(child, list):
                break
            children.append(_has_attachment(child))
        if True in children:
            return True
        return None if None in children else False
    if len(part) < 7 or not all(isinstance(value, bytes) for value in part[:2]):
        return None
    kind, subtype = (value.upper() for value in part[:2])
    if kind == b"MESSAGE" and subtype == b"RFC822":
        # The MIME reader skips the attached-message container and inspects its parts.
        return _has_attachment(part[8]) if len(part) > 8 and isinstance(part[8], list) else None
    disposition_at = 9 if kind == b"TEXT" else 8
    disposition = part[disposition_at] if len(part) > disposition_at else None
    if isinstance(disposition, list) and len(disposition) == 2:
        label, params = disposition
        if (isinstance(label, bytes) and label.upper() == b"ATTACHMENT") or _param(params, b"FILENAME"):
            return True
    return _param(part[2], b"NAME")
