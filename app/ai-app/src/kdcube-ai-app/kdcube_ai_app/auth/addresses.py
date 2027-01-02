# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""One way to compare e-mail addresses, for the sign-in, its list and the roles given by address."""

from __future__ import annotations

import string
from typing import Any

_SMALL = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


def address_key(value: Any) -> str:
    """The address without the space around it, with A to Z written small and every other letter as it is.

    ``str.lower()`` turns the Kelvin sign U+212A into a plain ``k``, and PostgreSQL's ``lower()`` also turns U+0130 into
    a plain ``i``: an address with one of them would count as somebody else's. In SQL ``address_key_sql`` is the same.
    """
    return str(value or "").strip().translate(_SMALL)


def address_key_sql(expression: str) -> str:
    """The same for a text expression in SQL; the "C" rules change only A to Z."""
    return f'lower(({expression}) COLLATE "C")'


__all__ = ["address_key", "address_key_sql"]
