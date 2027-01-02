# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Count what is there of one person. It reads, it never writes, and it returns numbers only: no id, no address."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence
from urllib.parse import quote

from .declaration import ADDRESS, HASH, ID, PERSON, Declaration, Match, Rule, Table, Via

_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
# Types that can't hold a name. Every other type, also one we don't know yet, has to be declared.
_NAMELESS = frozenset({
    "smallint", "integer", "bigint", "numeric", "real", "double precision", "money", "boolean", "date", "interval",
    "timestamp with time zone", "timestamp without time zone", "time with time zone", "time without time zone",
    "uuid", "vector", "halfvec", "sparsevec",
})


@dataclass(frozen=True)
class PersonIdentities:
    """Who is looked for. The caller resolves the agents and addresses from the recorded owner, never by likeness."""

    subject: str
    agents: tuple[str, ...] = ()
    addresses: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.subject.strip():
            raise ValueError("no person given")
        if any(not value.strip() for value in (*self.agents, *self.addresses)):
            raise ValueError("an empty identity would match rows that belong to nobody")

    def values(self, form: str) -> list[str]:
        ids = list(dict.fromkeys((self.subject, *self.agents)))
        if form == ID:
            return ids
        if form == PERSON:
            return [self.subject]
        if form == HASH:
            return [hashlib.sha256(value.encode("utf-8")).hexdigest() for value in ids]
        return sorted({value.strip().lower() for value in self.addresses})

    def needles(self) -> list[str]:
        """Every form as it may stand inside a longer text. In a link ``google:1`` is written ``google%3A1``."""
        plain = self.values(ID) + self.values(ADDRESS)
        return list(dict.fromkeys(plain + self.values(HASH) + [quote(value, safe="") for value in plain]))


@dataclass
class LookResult:
    rows: dict[str, dict[str, int]] = field(default_factory=dict)       # table -> what -> rows
    why: dict[str, dict[str, str]] = field(default_factory=dict)        # table -> what -> the reasons
    mentioned: dict[str, int] = field(default_factory=dict)             # table.column -> rows no rule is about
    stays: dict[str, dict[str, Any]] = field(default_factory=dict)      # table -> rows that stay with the name, and why
    unknown_tables: list[str] = field(default_factory=list)
    unknown_columns: list[str] = field(default_factory=list)
    wrongly_never: list[str] = field(default_factory=list)              # declared to name nobody, and does
    missing_columns: list[str] = field(default_factory=list)            # declared, but the table hasn't got them
    missing_tables: list[str] = field(default_factory=list)             # declared, not in this database
    elsewhere: dict[str, int] = field(default_factory=dict)             # another component's -> number of tables
    elsewhere_rows: dict[str, int] = field(default_factory=dict)        # ... -> rows there that still name them

    @property
    def complete(self) -> bool:
        """Only then may anything be deleted."""
        return not (self.unknown_tables or self.unknown_columns or self.missing_columns or self.wrongly_never)

    def total(self, what: str) -> int:
        return sum(found.get(what, 0) for found in self.rows.values())

    def to_dict(self) -> dict[str, Any]:
        return {"complete": self.complete, "rows": self.rows, "why": self.why, "mentioned": self.mentioned, "stays": self.stays,
                "unknown_tables": self.unknown_tables, "unknown_columns": self.unknown_columns,
                "wrongly_never": self.wrongly_never,
                "missing_columns": self.missing_columns, "missing_tables": self.missing_tables,
                "elsewhere": self.elsewhere, "elsewhere_rows": self.elsewhere_rows}

    def add(self, other: "LookResult", schema: str) -> None:
        """A further schema's result. Its tables carry the schema's name, so that none hides another."""
        for name in ("rows", "why", "mentioned", "stays"):
            getattr(self, name).update({f"{schema}.{key}": value for key, value in getattr(other, name).items()})
        for name in ("unknown_tables", "unknown_columns", "wrongly_never", "missing_columns", "missing_tables"):
            getattr(self, name).extend(f"{schema}.{key}" for key in getattr(other, name))
        for name in ("elsewhere", "elsewhere_rows"):
            mine = getattr(self, name)
            for key, number in getattr(other, name).items():
                mine[key] = mine.get(key, 0) + number


def _quoted(name: str) -> str:
    if not _NAME.match(name):
        raise ValueError(f"not a plain name: {name!r}")
    return f'"{name}"'


class _Query:
    def __init__(self, schema: str, person: PersonIdentities, tables: dict[str, Table],
                 types: dict[str, dict[str, str]]) -> None:
        self.schema, self.person, self.tables, self.types = _quoted(schema), person, tables, types
        self.arguments: list[Any] = []

    def _argument(self, value: Any) -> str:
        self.arguments.append(value)
        return f"${len(self.arguments)}"

    def source(self, table: str) -> str:
        return f"{self.schema}.{_quoted(table)}"

    def _value(self, table: str, match: Match) -> str:
        column = f"t.{_quoted(match.column)}"
        if match.path:
            if self.types[table][match.column] == "json":
                column = f"{column}::jsonb"
            # A connection that turns JSON into text by itself stores an object as a text inside JSON.
            unwrapped = (f"CASE WHEN jsonb_typeof({column}) = 'string' AND ltrim({column} #>> '{{}}') LIKE '{{%' "
                         f"THEN ({column} #>> '{{}}')::jsonb ELSE {column} END")
            column = f"(({unwrapped}) #>> {self._argument(list(match.path))}::text[])"
        else:
            column = f"{column}::text"
        return f"lower({column})" if match.form == ADDRESS else column

    def place(self, table: str, place: Match | Via, seen: tuple[str, ...] = ()) -> str:
        if isinstance(place, Match):
            return f"{self._value(table, place)} = ANY({self._argument(self.person.values(place.form))}::text[])"
        if place.parent in seen or place.parent not in self.tables:
            raise ValueError(f"{table} hangs on {place.parent}, which can't be followed")
        if place.parent not in self.types:
            return "FALSE"
        parent_rules = self.tables[place.parent].rules
        above = " OR ".join(self.place(place.parent, item, (*seen, table)) for rule in parent_rules
                            for item in rule.where)
        # The inner "t" hides the outer one, so the row's own column is compared outside the subquery.
        return (f"t.{_quoted(place.column)}::text IN (SELECT t.{_quoted(place.parent_column)}::text "
                f"FROM {self.source(place.parent)} t WHERE {above})")

    def rule(self, table: str, rule: Rule) -> str:
        found = "(" + " OR ".join(f"COALESCE({self.place(table, item)}, FALSE)" for item in rule.where) + ")"
        for column, value in rule.only_if:
            held = f"COALESCE(t.{_quoted(column)}::text, '')"
            found += f" AND {held} <> ''" if value is None else f" AND {held} = {self._argument(value)}"
        for match in rule.only_if_empty:
            found += f" AND COALESCE({self._value(table, match)}, '') = ''"
        return f"({found})"

    def mentions(self, table: str, column: str) -> str:
        name = f"t.{_quoted(column)}"
        if self.types[table][column] == "bytea":
            wanted = self._argument([needle.encode("utf-8") for needle in self.person.needles()])
            return f"EXISTS (SELECT 1 FROM unnest({wanted}::bytea[]) n WHERE position(n IN {name}) > 0)"
        wanted = self._argument([needle.lower() for needle in self.person.needles()])
        return f"EXISTS (SELECT 1 FROM unnest({wanted}::text[]) n WHERE position(n IN lower({name}::text)) > 0)"


async def _columns(connection: Any, schema: str) -> dict[str, dict[str, str]]:
    rows = await connection.fetch(
        """SELECT c.table_name, c.column_name,
                  CASE WHEN c.data_type = 'USER-DEFINED' THEN c.udt_name ELSE c.data_type END AS data_type
             FROM information_schema.columns c
             JOIN pg_catalog.pg_class k ON k.relname = c.table_name
             JOIN pg_catalog.pg_namespace n ON n.oid = k.relnamespace AND n.nspname = c.table_schema
            WHERE c.table_schema = $1 AND k.relkind IN ('r', 'p', 'm', 'f') AND NOT k.relispartition
            ORDER BY c.table_name, c.ordinal_position""", schema)
    found: dict[str, dict[str, str]] = {}
    for row in rows:
        found.setdefault(row["table_name"], {})[row["column_name"]] = row["data_type"]
    return found


def collected(declarations: Iterable[Declaration]) -> tuple[dict[str, Table], dict[str, str]]:
    """Every declared table by its name, and the prefixes of tables another command deletes."""
    tables: dict[str, Table] = {}
    elsewhere: dict[str, str] = {}
    for declaration in declarations:
        for table in declaration.tables:
            if table.name in tables:
                raise ValueError(f"two components declare {table.name}")
            tables[table.name] = table
        elsewhere.update(declaration.elsewhere)
    return tables, elsewhere


async def look(connection: Any, *, schema: str, person: PersonIdentities,
               declarations: Iterable[Declaration]) -> LookResult:
    """One read-only, repeatable look at the whole schema."""
    tables, elsewhere = collected(declarations)
    result = LookResult()
    async with connection.transaction(isolation="repeatable_read", readonly=True):
        types = await _columns(connection, schema)
        result.missing_tables = sorted(set(tables) - set(types))
        for name, columns in types.items():
            table = tables.get(name)
            if table is None:
                whose = next((who for prefix, who in elsewhere.items() if name.startswith(prefix)), None)
                if whose is None:
                    result.unknown_tables.append(name)
                else:
                    result.elsewhere[whose] = result.elsewhere.get(whose, 0) + 1
                    await _count_elsewhere(connection, schema, person, types, name, whose, result)
                continue
            gone = table.columns - set(columns)
            searchable = [column for column, kind in columns.items() if kind not in _NAMELESS]
            result.unknown_columns += [f"{name}.{column}" for column in searchable if column not in table.columns]
            if gone:
                result.missing_columns += [f"{name}.{column}" for column in sorted(gone)]
                continue
            await _count(connection, schema, person, tables, types, table, searchable, result)
    return result


async def _count_elsewhere(connection: Any, schema: str, person: PersonIdentities, types: dict[str, dict[str, str]],
                           name: str, whose: str, result: LookResult) -> None:
    """Another command deletes these. What still names the person there says whether it has run."""
    query = _Query(schema, person, {}, types)
    named = [query.mentions(name, column) for column, kind in types[name].items() if kind not in _NAMELESS]
    if named:
        found = await connection.fetchval(
            f"SELECT count(*) FROM {query.source(name)} t WHERE {' OR '.join(named)}", *query.arguments)
        if found:
            result.elsewhere_rows[whose] = result.elsewhere_rows.get(whose, 0) + found


async def _count(connection: Any, schema: str, person: PersonIdentities, tables: dict[str, Table],
                 types: dict[str, dict[str, str]], table: Table, searchable: Sequence[str],
                 result: LookResult) -> None:
    query = _Query(schema, person, tables, types)
    rules = [query.rule(table.name, rule) for rule in table.rules]
    ruled = " OR ".join(rules) or "FALSE"
    wanted = [f"count(*) FILTER (WHERE {rule}{''.join(f' AND NOT {earlier}' for earlier in rules[:index])})"
              for index, rule in enumerate(rules)]
    # What no rule is about, and still names the person: in free text, or where nobody should be named.
    searched = [column for column in searchable if column in table.columns]
    wanted += [f"count(*) FILTER (WHERE {query.mentions(table.name, column)}"
               f"{'' if column in table.never else f' AND NOT ({ruled})'})" for column in searched]
    if not wanted:
        return
    if table.stays:   # by row: one row may name them in several columns
        named = " OR ".join(query.mentions(table.name, column) for column in searched if column not in table.never) or "FALSE"
        wanted.append(f"count(*) FILTER (WHERE ({named}) AND NOT ({ruled}))")
    row = await connection.fetchrow(f"SELECT {', '.join(wanted)} FROM {query.source(table.name)} t", *query.arguments)
    for index, rule in enumerate(table.rules):
        if row[index]:
            found = result.rows.setdefault(table.name, {})
            found[rule.what] = found.get(rule.what, 0) + row[index]
            result.why.setdefault(table.name, {})[rule.what] = rule.why
    for index, column in enumerate(searched, start=len(rules)):
        if row[index]:
            if column in table.never:
                result.wrongly_never.append(f"{table.name}.{column}")
            else:
                result.mentioned[f"{table.name}.{column}"] = row[index]
    if table.stays and row[len(wanted) - 1]:
        result.stays[table.name] = {"rows": row[len(wanted) - 1], "why": table.stays}
