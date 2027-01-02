# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Files of a mail go past the model: a call only names a file that was uploaded, and a received one is fetched by a link.

The place for an upload, the store and the link are the ones every integration uses (``integrations.file_staging``).
What is added here: the call says name, size and SHA-256 of each file, and exactly the bytes these were compared with go
out. A host can so show a person the files first and be sure that no other file leaves.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from types import SimpleNamespace
from typing import Any

from kdcube_ai_app.apps.chat.sdk.config import get_settings
from kdcube_ai_app.apps.chat.sdk.integrations.file_staging import (
    MAX_STAGED_FILE_BYTES,
    STAGED_TTL_MAX_SECONDS,
    create_slot_a,
    delete_staged_a,
    load_staged_a,
    new_staged_ref,
    save_staged_a,
)
from kdcube_ai_app.apps.chat.sdk.integrations.google.gmail_tools import _safe_filename
from kdcube_ai_app.apps.chat.sdk.runtime.comm_ctx import get_current_user_identity
from kdcube_ai_app.infra.gateway.safe_preflight import AV_CLEAN, AV_INFECTED, av_check_bytes_async
from kdcube_ai_app.storage.storage import StorageUnavailableError

FILES_MOST = 10
BYTES_MOST = MAX_STAGED_FILE_BYTES   # all files of one mail together, as mail itself carries
_SCAN_SECONDS = 60.0
_FIELDS = {"staged_ref", "filename", "size", "sha256"}
Minted = Callable[[Any, Mapping[str, Any]], Awaitable[Mapping[str, Any] | None]]


def refused(code: str, message: str, where: str, *, retryable: bool = False) -> dict[str, Any]:
    return {"ok": False, "error": {"code": code, "message": message, "where": where, "retryable": retryable}, "ret": {}}


def _owner() -> Any:
    """Whose place it is: the person the call runs for, never something the call says."""
    said = get_current_user_identity() or {}
    return SimpleNamespace(user_id=str(said.get("user_id") or ""), tenant=str(said.get("tenant_id") or ""),
                           project=str(said.get("project_id") or ""))


class MailFiles:
    def __init__(self, *, root: Callable[[], Any], place: Minted, link: Minted) -> None:
        self._root, self._place, self._link = root, place, link

    async def place(self, filename: str, *, where: str) -> dict[str, Any]:
        """An address for one file. It lives as long as a person may take to look at it."""
        if not str(filename or "").strip():
            return refused("filename_required", "filename is required.", where)
        name = _safe_filename(filename)   # the name the mail will carry, so the person sees that one
        slot = await self._place(_owner(), {"filename": name, "ttl_seconds": STAGED_TTL_MAX_SECONDS})
        if not slot or not slot.get("upload_url"):
            return refused("upload_not_configured", "There is no address for an upload right now. Try again in a minute; if it stays, tell whoever runs this server.", where)
        return {"ok": True, "error": None, "ret": {**slot, "filename": name}}

    async def read_bytes(self, files: Sequence[Any], *, where: str) -> tuple[list[tuple[str, bytes]], dict[str, Any] | None]:
        """Owner-bound bytes that match the names, sizes and digests in the call."""
        if len(files) > FILES_MOST:
            return [], refused("too_many_files", f"One call carries at most {FILES_MOST} files.", where)
        if not all(
            isinstance(one, Mapping) and set(one) == _FIELDS and type(one["size"]) is int and one["size"] > 0
            and all(isinstance(one[name], str) for name in _FIELDS - {"size"}) for one in files
        ):
            return [], refused("file_entry_invalid", "Each file needs exactly staged_ref, filename, size and sha256.", where)
        if sum(one["size"] for one in files) > BYTES_MOST:
            return [], refused("files_too_large", f"The files of one call are {BYTES_MOST // 2**20} MB together at most.", where)
        root, owner, loaded = self._root(), _owner(), []
        for one in files:
            try:
                name, data = await load_staged_a(root, one["staged_ref"], owner=owner)
            except StorageUnavailableError:
                return [], refused("file_store_unavailable", "The files can't be read just now.", where, retryable=True)
            except (FileNotFoundError, ValueError):
                return [], refused("file_gone", "A named file isn't there any more. Upload it again.", where)
            if (name, len(data), hashlib.sha256(data).hexdigest()) != (one["filename"], one["size"], one["sha256"]):
                return [], refused("file_changed", "A file isn't the one the call names. Nothing was sent.", where)
            loaded.append((name, data))
        return loaded, None

    async def read(self, files: Sequence[Any], *, where: str) -> tuple[str, dict[str, Any] | None]:
        """The named files as the mail tools take them, or why nothing goes."""
        loaded, denial = await self.read_bytes(files, where=where)
        if denial is not None:
            return "", denial
        return json.dumps([{"filename": name, "content_base64": base64.b64encode(data).decode("ascii")}
                           for name, data in loaded]), None

    async def scan(
        self, data: bytes, *, where: str, required: bool = False, deadline: float | None = None,
    ) -> dict[str, Any] | None:
        enabled = get_settings().PLATFORM.HOSTED_SERVICES.AV.APP_AV_SCAN
        if not enabled and not required:
            return None
        clock = asyncio.get_running_loop().time
        if enabled and (deadline is None or clock() < deadline):
            try:
                async with asyncio.timeout_at(deadline):
                    check = await av_check_bytes_async(data, _SCAN_SECONDS)
            except TimeoutError:
                pass
            else:
                if deadline is None or clock() < deadline:
                    if check.state == AV_CLEAN:
                        return None
                    if check.state == AV_INFECTED:
                        return refused("attachment_has_a_virus", "The attachment holds a virus and isn't given out.", where)
        return refused("attachment_not_checked", "The virus check gave no answer, so the attachment isn't given out.",
                       where, retryable=True)

    async def drop(self, files: Sequence[Mapping[str, Any]]) -> None:
        for one in files:
            await delete_staged_a(self._root(), one["staged_ref"], owner=_owner())

    async def give(self, answer: dict[str, Any], *, where: str, to_send: bool = False) -> dict[str, Any]:
        """A received attachment as a link in place of its bytes, once a virus scanner has said that it is clean.
        ``to_send``: it goes on in another mail, so it has no link and waits as long as one that was uploaded."""
        if not answer.get("ok"):
            return answer
        ret = dict(answer.get("ret") or {})
        data = await asyncio.to_thread(base64.b64decode, ret.pop("content_base64", "") or "")
        return await self.give_bytes({**answer, "ret": ret}, data, where=where, to_send=to_send)

    async def give_bytes(
        self,
        answer: dict[str, Any],
        data: bytes,
        *,
        where: str,
        to_send: bool = False,
        require_scan: bool = False,
        scan_deadline: float | None = None,
    ) -> dict[str, Any]:
        """Stage a file's original bytes and return short-lived download metadata."""
        ret = dict(answer.get("ret") or {})
        denial = await self.scan(data, where=where, required=require_scan, deadline=scan_deadline)
        if denial is not None:
            return denial
        name, owner, root = _safe_filename(str(ret.get("filename") or "")), _owner(), self._root()
        ref = new_staged_ref(name)
        try:
            await create_slot_a(root, ref, owner, **({"ttl_seconds": STAGED_TTL_MAX_SECONDS} if to_send else {}))
            await save_staged_a(root, ref, data, owner=owner)
        except (StorageUnavailableError, OSError, ValueError):
            await delete_staged_a(root, ref, owner=owner)
            return refused("file_store_unavailable", "The attachment can't be laid down just now.", where, retryable=True)
        link = {} if to_send else await self._link(owner, {"staged_ref": ref})
        if not to_send and (not link or not link.get("url")):
            await delete_staged_a(root, ref, owner=owner)
            return refused("download_not_configured", "There is no address for the file right now. Try again in a minute; if it stays, tell whoever runs this server.", where)
        size = ret.pop("size_bytes", len(data))
        return {**answer, "ret": {**ret, "filename": name, "size": size, "sha256": hashlib.sha256(data).hexdigest(),
                                  "staged_ref": ref, **link}}


__all__ = ["MailFiles", "refused"]
