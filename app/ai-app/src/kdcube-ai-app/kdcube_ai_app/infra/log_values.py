# SPDX-License-Identifier: MIT
"""Log values in a fixed form: one line each, and never longer than a set size.

``FixedFormValues`` is a filter for one logger. It works on the values of a log
call, not on its text, so the module's log lines keep their names and wording.
"""

from __future__ import annotations

import logging
from typing import Any, Mapping

CUT = "..."


def fixed_form(text: str, limit: int) -> str:
    """``text`` on one line, in at most ``limit`` bytes of UTF-8; a cut value ends with ``...``."""
    # A character is at least one byte, so nothing after the first ``limit`` + 1 can stay.
    head = "".join(ch if ch.isprintable() else "?" for ch in text[: limit + 1])
    raw = head.encode("utf-8", "replace")
    if len(raw) <= limit:
        return head
    return raw[: limit - len(CUT)].decode("utf-8", "ignore") + CUT


class FixedFormValues(logging.Filter):
    """Gives every value of a log call its fixed form. Numbers, booleans and None stay as they are."""

    def __init__(self, limit: int = 128):
        super().__init__()
        self.limit = limit

    def _value(self, value: Any) -> Any:
        if value is None or isinstance(value, (bool, int, float)):
            return value
        text = value if isinstance(value, str) else str(value)
        fixed = fixed_form(text, self.limit)
        return value if fixed == text else fixed

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, Mapping):
            record.args = {key: self._value(value) for key, value in record.args.items()}
        elif isinstance(record.args, tuple):
            record.args = tuple(self._value(value) for value in record.args)
        return True
