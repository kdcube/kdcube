# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Who wrote a message, its subject and its date, from its header alone: enough to show somebody which message is meant."""

from __future__ import annotations

from collections.abc import Iterable
from email import policy
from email.errors import ObsoleteHeaderDefect
from email.message import Message
from typing import Any

HEAD_FIELDS = ("FROM", "SUBJECT", "DATE")
_NOTHING = {"from_address": "", "from_name": "", "subject": "", "date": ""}


def _sender(header: Any) -> tuple[str, str]:
    """The address and the name beside it. A name is free text and can look like an address of its own. So the address counts only
    when it is the one there is, stands at the end and nothing was left over; otherwise both are empty."""
    if any(not isinstance(one, ObsoleteHeaderDefect) for one in getattr(header, "defects", ())):   # that one is only a dot in a name
        return "", ""
    addresses = getattr(header, "addresses", ())
    if len(addresses) != 1 or not addresses[0].username or not addresses[0].domain:
        return "", ""
    address, text = addresses[0].addr_spec, str(header).strip()
    return (address, addresses[0].display_name) if text == address or text.endswith(f"<{address}>") else ("", "")


def message_head(message: Message) -> dict[str, str]:
    """``message``: read with ``email.policy.default``. A field that stands there twice: each mail program shows another one of the
    two, so nobody can say what its reader sees, and all stays empty."""
    if any(len(message.get_all(field, ())) > 1 for field in HEAD_FIELDS):
        return dict(_NOTHING)
    try:
        address, name = _sender(message.get("From"))
    except Exception:  # noqa: BLE001 - a header nobody can read names nobody
        address, name = "", ""

    def text(field: str) -> str:
        try:
            return str(message.get(field) or "")
        except Exception:  # noqa: BLE001
            return ""
    return {"from_address": address, "from_name": name, "subject": text("Subject"), "date": text("Date")}


def head_of_fields(fields: Iterable[tuple[str, str]]) -> dict[str, str]:
    """The same from header fields a provider gives as text, each as often as it stands there."""
    message = policy.default.message_factory(policy.default)
    for name, value in fields:
        if name.strip().upper() in HEAD_FIELDS:
            if name in message:   # a message takes such a field only once
                return dict(_NOTHING)
            message[name.strip()] = " ".join(value.split())
    return message_head(message)


__all__ = ["HEAD_FIELDS", "head_of_fields", "message_head"]
