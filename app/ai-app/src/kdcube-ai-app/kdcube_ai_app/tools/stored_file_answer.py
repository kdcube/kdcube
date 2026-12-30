# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""How a stored file is answered to a browser.

A stored file is content somebody else may have written: a person, an agent, a run. Shown at the server's own address,
an HTML or SVG file would run its script as the person who opened it. So a browser shows only what can't run anything:
four kinds of picture, recognised by their first bytes, and plain text. Everything else is handed out as a download,
whatever the address, the name or the stored type says. ``CLOSED`` goes with every answer, refusals included.
"""

from __future__ import annotations

import mimetypes
import re
from urllib.parse import quote

CLOSED = {
    "Content-Security-Policy": "sandbox; default-src 'none'",
    "X-Content-Type-Options": "nosniff",
}

_TEXT = frozenset({"text/plain", "text/markdown", "text/csv", "application/json"})
"""By name. Shown as plain text, never as their own type."""


def _picture(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return ""


def shown_type(filename: str, data: bytes) -> str:
    """The type a browser may show this file as, or "" when it is only handed out as a download."""
    named = mimetypes.guess_type(filename)[0] or ("text/markdown" if filename.lower().endswith(".md") else "")
    picture = _picture(data)
    if picture:
        return picture if named in ("", picture) else ""
    if named not in _TEXT or b"\x00" in data:
        return ""
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return ""
    return "text/plain; charset=utf-8"


def _disposition(filename: str, *, shown: bool) -> str:
    kind = "inline" if shown else "attachment"
    plain = re.sub(r"[^A-Za-z0-9 ._()-]+", "_", filename).strip(" ._") or "file"
    if plain == filename:
        return f'{kind}; filename="{plain}"'
    return f"{kind}; filename=\"{plain}\"; filename*=UTF-8''{quote(filename, safe='')}"


def stored_file_headers(filename: str, data: bytes, mime: str, *, download: bool) -> dict[str, str]:
    """The headers of one stored file. ``mime`` is its own type; a download keeps it."""
    shown = "" if download else shown_type(filename, data)
    return {
        **CLOSED,
        "Content-Disposition": _disposition(filename, shown=bool(shown)),
        "Content-Type": shown or mime or "application/octet-stream",
    }
