# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Delete everything of one person: find out who it is, hold them, remove, and look again.

The order makes a break harmless. The person is held first, so nothing of theirs is written anew. What lies outside the
database goes next, and the rows last, all in one transaction, their account among them. Until then a second run finds
the person again and goes on; afterwards it finds nothing. The hold is lifted only when the last look found nothing.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, Iterable, Protocol, Sequence

from kdcube_ai_app.auth.bundle.first_sign_in_store import list_schema
from kdcube_ai_app.auth.bundle.session_schema import TABLE_USERS, bundle_session_schema

from .declaration import CLEAR, DELETE, Declaration
from .look import LookResult, PersonIdentities, look
from .remove import RemovalRefused, Removed, remove_rows
from .stores import Store, count_all, remove_all


class Hold(Protocol):
    """Keeps a person from acting while they are deleted. Holding twice, or lifting what isn't held, does no harm."""

    async def hold(self, person: PersonIdentities) -> None: ...

    async def lift(self, person: PersonIdentities) -> None: ...


@dataclass(frozen=True)
class Found:
    person: PersonIdentities
    known: bool                 # there is an account with this id
    shared_addresses: int = 0   # addresses another account carries too: left alone, and named


@dataclass
class Report:
    """Numbers only."""

    agents: int
    shared_addresses: int
    before: LookResult
    outside_before: dict[str, int]
    removed: Removed | None = None
    outside_removed: dict[str, int] = field(default_factory=dict)
    after: LookResult | None = None
    outside_after: dict[str, int] = field(default_factory=dict)

    @property
    def done(self) -> bool:
        return self.after is not None and _nothing_left(self.after, self.outside_after)


def _nothing_left(result: LookResult, outside: dict[str, int]) -> bool:
    return (result.complete and not result.total(DELETE) and not result.total(CLEAR)
            and not any(outside.values()))


async def find_person(connection: Any, *, tenant: str, project: str, subject: str) -> Found:
    """Only the id is given. Agents are theirs by their recorded owner, an address because their own record has it."""
    users = f"{bundle_session_schema(tenant=tenant, project=project)}.{TABLE_USERS}"
    people = f"{list_schema(tenant=tenant, project=project)}.first_sign_in_people"
    where = "tenant = $1 AND project = $2"
    own = await connection.fetchrow(
        f"SELECT lower(record->>'email') AS mail, record->'metadata'->>'email_verified' AS confirmed "
        f"FROM {users} WHERE {where} AND subject = $3", tenant, project, subject)
    agents = await connection.fetch(
        f"SELECT subject FROM {users} WHERE {where} AND record->>'provider' = 'integration' "
        "AND record->>'provider_subject' = $3 AND subject <> $3 ORDER BY subject", tenant, project, subject)
    mails = {str(row["mail"]).strip() for row in await connection.fetch(
        f"SELECT email_norm AS mail FROM {people} WHERE subject = $1", subject) if row["mail"]}
    if own is not None and own["mail"] and own["confirmed"] != "false":
        mails.add(own["mail"].strip())
    theirs = [subject, *(row["subject"] for row in agents)]
    others = {str(row["mail"]).strip() for row in await connection.fetch(
        f"SELECT lower(record->>'email') AS mail FROM {users} WHERE {where} AND NOT subject = ANY($3::text[]) "
        f"UNION SELECT email_norm FROM {people} WHERE NOT subject = ANY($3::text[])", tenant, project, theirs)
        if row["mail"]}
    return Found(PersonIdentities(subject, tuple(theirs[1:]), tuple(sorted(mails - others))), own is not None,
                 len(mails & others))


async def look_at_person(connection: Any, *, schema: str, found: Found, declarations: Iterable[Declaration],
                         stores: Sequence[Store]) -> Report:
    """The first step of the command. It writes nothing."""
    return Report(len(found.person.agents), found.shared_addresses,
                  await look(connection, schema=schema, person=found.person, declarations=declarations),
                  await count_all(stores, found.person))


async def delete_person(connection: Any, *, schema: str, found: Found, declarations: Sequence[Declaration],
                        stores: Sequence[Store], holds: Sequence[Hold], settle_seconds: float = 5.0,
                        tries: int = 3) -> Report:
    """Hold, remove, look again. What was written just before the hold is found by a further try."""
    report = await look_at_person(connection, schema=schema, found=found, declarations=declarations, stores=stores)
    if not report.before.complete:
        raise RemovalRefused("a place isn't declared, so nothing was removed; the look names it")
    person = found.person
    for hold in holds:
        await hold.hold(person)
    removed = report.removed = Removed()
    for _ in range(tries):
        await asyncio.sleep(settle_seconds)   # work that had begun before the hold comes to its end
        _add(report.outside_removed, await remove_all(stores, person))
        rows = await remove_rows(connection, schema=schema, person=person, declarations=declarations)
        _add(removed.deleted, rows.deleted)
        _add(removed.cleared, rows.cleared)
        report.after = await look(connection, schema=schema, person=person, declarations=declarations)
        report.outside_after = await count_all(stores, person)
        if report.done:
            for hold in reversed(holds):
                await hold.lift(person)
            break
    return report


def _add(total: dict[str, int], more: dict[str, int]) -> None:
    for name, number in more.items():
        total[name] = total.get(name, 0) + number


__all__ = ["Found", "Hold", "Report", "delete_person", "find_person", "look_at_person"]
