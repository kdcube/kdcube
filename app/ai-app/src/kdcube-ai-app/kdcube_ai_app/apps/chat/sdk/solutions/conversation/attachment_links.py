# SPDX-License-Identifier: MIT
"""Short links to one stored attachment of a conversation.

``share_attachment`` writes one entry into the shared Redis, under the tenant, the project and the sha256 of the link's
name, never under the name itself. The entry says which attachment it is and until when the link lives; Redis ends it by
itself, so nothing is cleaned up. ``read_link`` reads the entry for a fetch, and counts it.

Nothing here asks another service, and no secret signs a link: the random name is the proof, and it is shown only to the
party it was given to. The same name for the same attachment gives the same answer and no more time; the same name for
another attachment is refused.

What this does not stop: whoever can read or write the shared Redis can use a link, and so can code running in the same
process as the application.
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
import time
from typing import Any, Optional

LINK_SECONDS_DEFAULT = 900
LINK_SECONDS_MIN = 60
LINK_SECONDS_MAX = 3600
MAX_FETCHES = 20
MAX_BYTES = 25 * 1024 * 1024
# The same list as provider_fetch.INLINE_MEDIA_TYPES: these open in the page, everything else downloads.
INLINE_MEDIA_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp", "application/pdf"})

_NAME_RE = re.compile(r"[A-Za-z0-9_-]{43}")  # secrets.token_urlsafe(32) is 43 characters
_MEDIA_RE = re.compile(r"[A-Za-z0-9.+-]{1,100}/[A-Za-z0-9.+-]{1,100}")
_PREFIX = "kdcube:attachment-link"
_ROUTE = "/api/cb/resources/file/get/"
# Folder names the store puts between the attachments folder and the owner: a role, never an owner.
_ROLE_FOLDERS = ("registered", "anonymous", "privileged", "paid")


class LinkNameInvalid(ValueError):
    """The name is not 43 characters of A-Z a-z 0-9 _ -."""


class LinkNameTaken(Exception):
    """The name already stands for another attachment."""


class LinkRefused(Exception):
    """Every refusal of a fetch. The route answers all of them the same way."""


def _hash(name: str) -> str:
    return hashlib.sha256(str(name).encode("utf-8")).hexdigest()


def link_key(tenant: str, project: str, link_name: str) -> str:
    return f"{_PREFIX}:{tenant}:{project}:{_hash(link_name)}"


def attachments_prefix(tenant: str, project: str) -> str:
    """Where a conversation's attachments are stored, under the store's root for this tenant and project."""
    return f"cb/tenants/{tenant}/projects/{project}/attachments/"


def inside_owner(path: str, tenant: str, project: str, owner: str) -> bool:
    """Whether a stored path lies below this owner's attachments: nothing else, no ``..``, no double slash, no sibling
    folder that merely starts the same way (the folder name ends with a slash)."""
    p = str(path or "")
    if not owner or "/" in str(owner) or owner in _ROLE_FOLDERS:
        return False
    if not p or "\\" in p or "//" in p or "\x00" in p or posixpath.normpath(p) != p:
        return False
    base = attachments_prefix(tenant, project)
    prefixes = [f"{base}{owner}/"] + [f"{base}{who}/{owner}/" for who in _ROLE_FOLDERS]
    return any(p.startswith(prefix) and len(p) > len(prefix) for prefix in prefixes)


def disposition(media_type: str) -> str:
    """``inline`` for what a page shows (pictures, PDF); ``attachment`` for everything else."""
    return "inline" if str(media_type or "").strip().lower() in INLINE_MEDIA_TYPES else "attachment"


def _text(raw: Any) -> str:
    return raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw or "")


async def share_attachment(
    redis: Any,
    *,
    tenant: str,
    project: str,
    link_name: str,
    attachment_path: str,
    file_name: str,
    media_type: str,
    size: int,
    owner: str,
    ttl_seconds: int = LINK_SECONDS_DEFAULT,
    now: Optional[float] = None,
) -> dict:
    """Make a link to one stored attachment. Returns ``{"path": ..., "expires_at": <unix seconds>}``."""
    now = time.time() if now is None else now
    if not _NAME_RE.fullmatch(str(link_name or "")):
        raise LinkNameInvalid("link name")
    if not tenant or not project or not owner:
        raise LinkRefused("scope")
    path = str(attachment_path or "")
    if not inside_owner(path, tenant, project, owner):
        raise LinkRefused("attachment path")
    if not isinstance(size, int) or isinstance(size, bool) or size < 0 or size > MAX_BYTES:
        raise LinkRefused("size")
    if not _MEDIA_RE.fullmatch(str(media_type or "")):
        raise LinkRefused("media type")
    ttl = max(LINK_SECONDS_MIN, min(int(ttl_seconds), LINK_SECONDS_MAX))
    rec = {
        "rel_path": path, "file_name": str(file_name), "media_type": str(media_type), "size": size,
        "owner": str(owner), "until": int(now + ttl),
    }
    key = link_key(tenant, project, link_name)
    if await redis.set(key, json.dumps(rec), ex=ttl, nx=True):
        return _answer(link_name, rec)
    prior = json.loads(_text(await redis.get(key)) or "{}")
    if prior.get("rel_path") == path and prior.get("owner") == rec["owner"]:
        return _answer(link_name, prior)  # the same attachment again: the same answer, no more time
    raise LinkNameTaken("link name")


def _answer(link_name: str, rec: dict) -> dict:
    return {"path": f"{_ROUTE}{link_name}", "expires_at": int(rec["until"])}


async def read_link(
    redis: Any, *, tenant: str, project: str, link_name: str, count: bool = True, now: Optional[float] = None,
) -> dict:
    """The entry of a live link. A fetch counts (``count=True``); a HEAD only reads. Refuses past MAX_FETCHES."""
    now = time.time() if now is None else now
    if not _NAME_RE.fullmatch(str(link_name or "")):
        raise LinkRefused("link name")
    key = link_key(tenant, project, link_name)
    raw = await redis.get(key)
    if raw is None:
        raise LinkRefused("no such link")
    rec = json.loads(_text(raw))
    if now >= rec["until"]:
        raise LinkRefused("ended")
    if count:
        counter = f"{key}:fetches"
        pipe = redis.pipeline(transaction=True)
        pipe.incr(counter)
        pipe.expire(counter, max(1, int(rec["until"] - now) + 60))
        n = int((await pipe.execute())[0])
        if n > MAX_FETCHES:
            raise LinkRefused("too many fetches")
    if not inside_owner(rec.get("rel_path", ""), tenant, project, rec.get("owner", "")):
        raise LinkRefused("attachment path")
    return rec


__all__ = [
    "INLINE_MEDIA_TYPES",
    "LINK_SECONDS_DEFAULT",
    "MAX_BYTES",
    "MAX_FETCHES",
    "LinkNameInvalid",
    "LinkNameTaken",
    "LinkRefused",
    "attachments_prefix",
    "disposition",
    "inside_owner",
    "link_key",
    "read_link",
    "share_attachment",
]
