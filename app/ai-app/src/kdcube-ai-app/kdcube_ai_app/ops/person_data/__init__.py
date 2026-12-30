# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Where one person's data lies, and what a deletion does with it. Every app declares its own places."""

from .declaration import CLEAR, DELETE, KEEP, Declaration, Match, Rule, Table, Via
from .look import LookResult, PersonIdentities, look

__all__ = ["CLEAR", "DELETE", "KEEP", "Declaration", "LookResult", "Match", "PersonIdentities", "Rule", "Table",
           "Via", "look"]
