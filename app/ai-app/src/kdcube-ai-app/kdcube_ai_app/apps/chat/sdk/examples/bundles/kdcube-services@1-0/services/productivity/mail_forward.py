# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A mail made ready to go on to somebody else. Nothing is sent here: the sending tool takes what this gives, so whoever is
asked sees the whole text and opens each file, and every limit of sending holds for a forwarded mail too."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from .mail_files import BYTES_MOST, FILES_MOST, MailFiles, refused

TEXT_READ = 24000   # as much of a message as the mail tools read
TEXT_MOST = 20000   # and as much as goes on: less, so that it is always known whether there was more


def _with_prefix(subject: str) -> str:
    return subject if subject.lower().startswith(("fwd:", "fw:")) else f"Fwd: {subject}".strip()


async def ready_to_forward(
    message: Mapping[str, Any], *, note: str, with_files: bool, mail_files: MailFiles | None,
    fetch: Callable[[Mapping[str, Any]], Awaitable[dict[str, Any]]], where: str,
) -> dict[str, Any]:
    """``message``: what the reading tool gave. ``fetch``: one of its attachments with its bytes. All files or none."""
    headers = {str(name).lower(): str(value or "") for name, value in dict(message.get("headers") or {}).items()}
    whole = str(message.get("body_text") or "").strip()
    body = whole[:TEXT_MOST] or str(message.get("snippet") or "")   # a snippet is only how it begins
    cut = bool(message.get("body_text_truncated")) or len(whole) > TEXT_MOST or bool(body and not whole)
    attached = [one for one in message.get("attachments") or [] if isinstance(one, Mapping)] if with_files else []
    if attached and mail_files is None:
        return refused("upload_not_configured", "This deployment has no upload path configured.", where)
    if len(attached) > FILES_MOST:
        return refused("too_many_files", f"The mail has {len(attached)} files, and one call carries at most {FILES_MOST}. Forward "
                       "it without files, or get them one by one with productivity_mail_attachment.", where)
    files: list[dict[str, Any]] = []

    async def none_of_them(answer: dict[str, Any]) -> dict[str, Any]:
        if files:
            await mail_files.drop(files)
        return answer

    for one in attached:
        given = await mail_files.give(await fetch(one), where=where, to_send=True)
        if not given.get("ok"):
            return await none_of_them(given)
        files.append({name: given["ret"][name] for name in ("staged_ref", "filename", "size", "sha256")})
        if sum(file["size"] for file in files) > BYTES_MOST:
            return await none_of_them(refused("files_too_large", f"The files of this mail are more than {BYTES_MOST // 2**20} MB "
                                              "together. Forward it without files.", where))
    letter = ["---------- Forwarded message ----------",
             *(f"{label}: {headers[name]}" for label, name in (("From", "from"), ("Date", "date"), ("Subject", "subject"), ("To", "to"))
               if headers.get(name)), "", body, *(["", "[The rest of the message was cut here.]"] if cut else [])]
    # Quoted, as mail does it: each line stays a line, and no sign in the letter becomes a heading or a list.
    quoted = "\n".join(f"> {line}".rstrip() for line in "\n".join(letter).splitlines())
    pictures = message.get("inline_attachment_count")
    return {"ok": True, "error": None, "ret": {
        "subject": _with_prefix(headers.get("subject", "")), "body_markdown": f"{note.strip()}\n\n{quoted}" if note.strip() else quoted, "files": files, "text_was_cut": cut,
        **({} if pictures is None else {"pictures_in_the_text_left_out": int(pictures)}), "account_id": message.get("account_id", "")}}


__all__ = ["ready_to_forward"]
