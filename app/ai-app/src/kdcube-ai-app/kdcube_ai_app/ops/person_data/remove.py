# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Delete one person's rows, and take their name out of the rows that stay. All of it in one transaction.

Every row is decided once, by the same rules the look counts with, and locked. A row that hangs on another goes before
it. When anything can't be done, nothing is: the transaction ends without a change.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Iterable

from .declaration import CLEAR, DELETE, Declaration, Match, Rule, Table, Via
from .look import PersonIdentities, _columns, _Query, _quoted, collected

NOBODY = "deleted-person"   # the same for everybody, so what stays can't be joined to one person again
_TEXTS = frozenset({"text", "character varying", "character"})


class RemovalRefused(Exception):
    """Nothing was changed. The text names tables and columns, never a person."""


@dataclass
class Removed:
    deleted: dict[str, int] = field(default_factory=dict)   # table -> rows that are gone
    cleared: dict[str, int] = field(default_factory=dict)   # table -> rows that stay without the name


async def _foreign_keys(connection: Any, schema: str) -> set[tuple[str, str]]:
    """(table, the table it points to), as the database itself keeps them."""
    return {(row["child"], row["parent"]) for row in await connection.fetch(
        "SELECT child.relname AS child, parent.relname AS parent FROM pg_constraint k "
        "JOIN pg_class child ON child.oid = k.conrelid JOIN pg_class parent ON parent.oid = k.confrelid "
        "JOIN pg_namespace n ON n.oid = child.relnamespace "
        "WHERE k.contype = 'f' AND n.nspname = $1 AND parent.relnamespace = child.relnamespace "
        "AND k.conrelid <> k.confrelid", schema)}


def _children_first(tables: dict[str, Table], foreign_keys: Iterable[tuple[str, str]] = ()) -> list[Table]:
    """What is declared to hang on a row, and what the database won't let outlive it, goes before that row."""
    order: list[Table] = []
    hanging = {name: {place.parent for rule in table.rules for place in rule.where if isinstance(place, Via)}
               for name, table in tables.items()}
    for child, parent in foreign_keys:
        if child in tables and parent in tables:
            hanging[child].add(parent)
    left = dict(tables)
    while left:
        parents = {parent for name in left for parent in hanging[name]}
        free = [name for name in left if name not in parents]
        if not free:
            raise RemovalRefused(f"these tables hang on each other: {', '.join(sorted(left))}")
        order += [left.pop(name) for name in free]
    return order


class _Eraser:
    """Takes every form of the person's identity out of a value, and leaves a longer id that only contains it."""

    def __init__(self, person: PersonIdentities) -> None:
        needles = sorted(person.needles(), key=len, reverse=True)
        self._pattern = re.compile(
            "|".join(rf"(?<![\w.@+-]){re.escape(one)}(?![\w@-]|\.\w)" for one in needles), re.IGNORECASE)

    def __call__(self, value: Any) -> Any:
        if isinstance(value, str):
            return self._pattern.sub(NOBODY, value)
        if isinstance(value, list):
            return [self(item) for item in value]
        if isinstance(value, dict):
            return {self(key): self(item) for key, item in value.items()}
        return value


def _read(column: str, kind: str) -> str:
    return f"t.{_quoted(column)}::text" if kind in ("json", "jsonb") else f"t.{_quoted(column)}"


def _write(number: int, kind: str) -> str:
    return f"${number}::text::{kind}" if kind in ("json", "jsonb") else f"${number}"


def _erased(eraser: _Eraser, value: Any, kind: str, where: str) -> Any:
    if value is None:
        return None
    if kind in _TEXTS or kind == "ARRAY":
        return eraser(value)
    if kind in ("json", "jsonb"):
        return json.dumps(eraser(json.loads(value)), ensure_ascii=False)
    if kind == "bytea":
        try:
            return eraser(bytes(value).decode("utf-8")).encode("utf-8")
        except UnicodeDecodeError:
            return value
    raise RemovalRefused(f"no way to take a name out of {where} ({kind})")


async def remove_rows(connection: Any, *, schema: str, person: PersonIdentities,
                      declarations: Iterable[Declaration]) -> Removed:
    """The caller holds the person, has looked, and the look was complete."""
    tables, _ = collected(declarations)
    removed, eraser = Removed(), _Eraser(person)
    async with connection.transaction():
        types = await _columns(connection, schema)
        for table in _children_first(tables, await _foreign_keys(connection, schema)):
            if table.name in types and table.rules:
                await _one_table(connection, schema, person, tables, types, table, eraser, removed)
    return removed


async def _one_table(connection: Any, schema: str, person: PersonIdentities, tables: dict[str, Table],
                     types: dict[str, dict[str, str]], table: Table, eraser: _Eraser, removed: Removed) -> None:
    columns, query = types[table.name], _Query(schema, person, tables, types)
    rules = [query.rule(table.name, rule) for rule in table.rules]
    decided = "CASE " + " ".join(f"WHEN {rule} THEN {index}" for index, rule in enumerate(rules)) + " END"
    source = query.source(table.name)
    rows = await connection.fetch(
        f"SELECT t.tableoid AS part, t.ctid AS place, {decided} AS rule FROM {source} t "
        f"WHERE {' OR '.join(rules)} FOR UPDATE OF t", *query.arguments)

    going = [row for row in rows if table.rules[row["rule"]].what == DELETE]
    if going:
        gone = await connection.fetchval(
            f"WITH gone AS (DELETE FROM {source} t USING unnest($1::oid[], $2::tid[]) AS w(part, place) "
            "WHERE t.tableoid = w.part AND t.ctid = w.place RETURNING 1) SELECT count(*) FROM gone",
            [row["part"] for row in going], [row["place"] for row in going])
        if gone != len(going):
            raise RemovalRefused(f"{table.name}: {len(going)} rows were to go, {gone} went")
        removed.deleted[table.name] = gone

    for index, rule in enumerate(table.rules):
        staying = [row for row in rows if row["rule"] == index and rule.what == CLEAR]
        if staying:
            await _clear(connection, source, table, columns, rule, staying, eraser)
            removed.cleared[table.name] = removed.cleared.get(table.name, 0) + len(staying)


async def _clear(connection: Any, source: str, table: Table, columns: dict[str, str], rule: Rule,
                 rows: list[Any], eraser: _Eraser) -> None:
    # Everywhere in the row a name may stand, not only in the column that led to it.
    named = {place.column for each in table.rules for place in each.where if isinstance(place, Match)}
    wanted = [column for column in columns if column in named | set(table.may_name) and columns[column] != "tsvector"]
    listed = ", ".join(f"{_read(column, columns[column])} AS {_quoted(column)}" for column in wanted)
    for row in rows:
        place = (row["part"], row["place"])
        held = await connection.fetchrow(f"SELECT {listed} FROM {source} t WHERE t.tableoid = $1 AND t.ctid = $2",
                                         *place)
        new = {column: _erased(eraser, held[column], columns[column], f"{table.name}.{column}") for column in wanted}
        changed = [column for column in wanted if new[column] != held[column]]
        if not changed:
            continue
        put = ", ".join(f"{_quoted(column)} = {_write(number, columns[column])}"
                        for number, column in enumerate(changed, start=3))
        await connection.execute(f"UPDATE {source} t SET {put} WHERE t.tableoid = $1 AND t.ctid = $2", *place,
                                 *(new[column] for column in changed))


__all__ = ["NOBODY", "RemovalRefused", "Removed", "remove_rows"]
