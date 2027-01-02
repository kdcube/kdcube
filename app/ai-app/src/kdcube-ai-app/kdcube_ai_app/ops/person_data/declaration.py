# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""How a component says where it keeps a person's data.

A component (the platform, or an app with tables of its own) gives one :class:`Declaration`. It names every table it
owns and, for each, every column that can hold text: which one says whose row it is, which one may name a person
anywhere inside it, and which one never does. Nothing is taken for granted: a table or a column nobody declared makes
the look incomplete, and nothing may be deleted on an incomplete look.
"""

from __future__ import annotations

from dataclasses import dataclass, field

DELETE = "delete"   # the row goes
CLEAR = "clear"     # the row stays, the person's name is taken out of it
KEEP = "keep"       # the row stays as it is, for the reason given

ID = "id"               # the person's id, or the id of one of their agents
PERSON = "person"       # the person's own id only, never an agent's
HASH = "hash"           # the SHA-256 of one of these ids, in hex
ADDRESS = "address"     # a mail address our own records prove to be theirs, in lower case
FORMS = (ID, PERSON, HASH, ADDRESS)


@dataclass(frozen=True)
class Match:
    """A row is the person's when this column (or this field of a JSON column) equals one of their identities."""

    column: str
    path: tuple[str, ...] = ()
    form: str = ID

    def __post_init__(self) -> None:
        if self.form not in FORMS:
            raise ValueError(f"unknown form of an identity: {self.form}")


@dataclass(frozen=True)
class Via:
    """A row is the person's because the row it hangs on is: ``column`` here equals ``parent_column`` there."""

    column: str
    parent: str
    parent_column: str


@dataclass(frozen=True)
class Rule:
    what: str
    why: str
    where: tuple[Match | Via, ...]
    only_if: tuple[tuple[str, str | None], ...] = ()   # column and its value as text; None: anything but empty
    only_if_empty: tuple[Match, ...] = ()              # and nothing stands in these

    def __post_init__(self) -> None:
        if self.what not in (DELETE, CLEAR, KEEP):
            raise ValueError(f"unknown rule: {self.what}")
        if not self.why.strip():
            raise ValueError("a rule says why")
        if not self.where:
            raise ValueError("a rule says which rows it is about")


@dataclass(frozen=True)
class Table:
    """One table. The first rule that fits a row counts, so every row is counted once."""

    name: str
    rules: tuple[Rule, ...] = ()
    may_name: tuple[str, ...] = ()   # free text or JSON: searched, and reported when a row that stays names the person
    never: tuple[str, ...] = ()      # holds no person: searched all the same, and a find there is a fault
    stays: str = ""                  # why rows that name the person stay all the same: counted and said in every answer

    @property
    def columns(self) -> frozenset[str]:
        ruled = {place.column for rule in self.rules for place in rule.where}
        ruled |= {column for rule in self.rules for column, _ in rule.only_if}
        ruled |= {match.column for rule in self.rules for match in rule.only_if_empty}
        return frozenset(ruled | set(self.may_name) | set(self.never))


@dataclass(frozen=True)
class Declaration:
    owner: str
    tables: tuple[Table, ...] = ()
    # Tables of another component that deletes them by its own command. They are named in the result, not counted.
    elsewhere: dict[str, str] = field(default_factory=dict)   # prefix of the table's name -> whose, and by what

    def __post_init__(self) -> None:
        names = [table.name for table in self.tables]
        if len(names) != len(set(names)):
            raise ValueError(f"{self.owner} declares a table twice")
