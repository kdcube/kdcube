# SPDX-License-Identifier: MIT
"""Every header of an outgoing mail is one line, also once its encoded words are decoded."""
from __future__ import annotations

import re
from email.errors import HeaderParseError
from email.header import decode_header
from email.message import EmailMessage
from typing import Any

_FOLD = re.compile(r"\r?\n(?=[ \t])")
_LINE_BREAKS = "\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029"


def _breaks(value: Any) -> bool:
    text = str(value)
    if any(sign in text for sign in _LINE_BREAKS):
        return True
    try:
        parts = decode_header(text)
    except (HeaderParseError, ValueError):
        return True  # what can't be read can't be promised to be one line
    for part, charset in parts:
        if isinstance(part, bytes):
            try:
                part = part.decode(charset or "ascii", "replace")
            except LookupError:
                part = part.decode("ascii", "replace")  # other bytes may be part of ordinary letters
        if any(sign in part for sign in _LINE_BREAKS):
            return True
    return False


def require_one_line_headers(message: EmailMessage) -> EmailMessage:
    """Raise ``ValueError`` when a header of the mail or of one of its parts holds a line break.

    The library refuses a plain line break when a header is set. One inside an encoded word (``=?utf-8?q?a=0Ab?=``) it
    decodes and keeps; whether the text after it can become a header of its own then depends on the Python version.
    """
    for part in message.walk():
        for name, value in part.items():
            # As the library reads it, and as it goes out: a comment in an address is only in the second.
            sent = _FOLD.sub("", value.fold(policy=part.policy)).rstrip("\r\n") if hasattr(value, "fold") else ""
            if _breaks(value) or _breaks(sent):
                raise ValueError(f"The header {name} holds a line break")
    return message
