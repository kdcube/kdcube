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
from typing import Any, Mapping, Sequence

from kdcube_ai_app.auth.bundle.first_sign_in_store import list_schema
from kdcube_ai_app.auth.bundle.session_schema import TABLE_USERS, bundle_session_schema

from .declaration import CLEAR, DELETE, Declaration
from .look import LookResult, PersonIdentities, look
from .part import Hold
from .remove import RemovalRefused, Removed, remove_rows
from .stores import Store, StoreRefused, count_all, remove_all, what_stays


class BrokeOff(Exception):
    """It stopped after the hold: the person stays out, and the same command goes on."""


@dataclass(frozen=True)
class Found:
    person: PersonIdentities
    known: bool                 # there is an account with this id
    shared_addresses: int = 0   # addresses another account carries too: left alone, and named
    provider: str = ""          # where they sign in, for example "cognito": their user there isn't deleted here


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
    outside_stays: dict[str, dict[str, Any]] = field(default_factory=dict)   # store -> files kept on purpose, and why

    @property
    def done(self) -> bool:
        return self.after is not None and _nothing_left(self.after, self.outside_after)


def _nothing_left(result: LookResult, outside: dict[str, int]) -> bool:
    return (result.complete and not result.total(DELETE) and not result.total(CLEAR)
            and not any(outside.values()))


async def find_person(connection: Any, *, tenant: str, project: str, subject: str) -> Found:
    """Only the id is given. Agents are theirs by their recorded owner or by their id, an address because their own record has it."""
    users = f"{bundle_session_schema(tenant=tenant, project=project)}.{TABLE_USERS}"
    people = f"{list_schema(tenant=tenant, project=project)}.first_sign_in_people"
    # A deployment whose sign-in list never stood has no such table; then nobody has an address there.
    listed = await connection.fetchval("SELECT to_regclass($1) IS NOT NULL", people)
    where = "tenant = $1 AND project = $2"
    own = await connection.fetchrow(
        f"SELECT lower(record->>'email') AS mail, record->'metadata'->>'email_verified' AS confirmed, "
        f"record->>'provider' AS provider FROM {users} WHERE {where} AND subject = $3", tenant, project, subject)
    agents = await connection.fetch(
        # An account made together with its Card records no owner. Its id ends with the owner's; of two people whose ids
        # both fit, the longer one is meant.
        f"""SELECT a.subject FROM {users} a WHERE a.tenant = $1 AND a.project = $2
               AND a.record->>'provider' = 'integration' AND a.subject <> $3
               AND (a.record->>'provider_subject' = $3
                    OR coalesce(a.record->>'provider_subject', '') = '' AND a.subject LIKE 'integration:%'
                       AND right(a.subject, length($3) + 1) = ':' || $3
                       AND NOT EXISTS (SELECT 1 FROM {users} o WHERE o.tenant = $1 AND o.project = $2
                            AND coalesce(o.record->>'provider', '') <> 'integration' AND length(o.subject) > length($3)
                            AND right(a.subject, length(o.subject) + 1) = ':' || o.subject))
             ORDER BY a.subject""", tenant, project, subject)
    mails = {str(row["mail"]).strip() for row in await connection.fetch(
        f"SELECT email_norm AS mail FROM {people} WHERE subject = $1", subject) if row["mail"]} if listed else set()
    if own is not None and own["mail"] and own["confirmed"] != "false":
        mails.add(own["mail"].strip())
    theirs = [subject, *(row["subject"] for row in agents)]
    others = {str(row["mail"]).strip() for row in await connection.fetch(
        f"SELECT lower(record->>'email') AS mail FROM {users} WHERE {where} AND NOT subject = ANY($3::text[])"
        + (f" UNION SELECT email_norm FROM {people} WHERE NOT subject = ANY($3::text[])" if listed else ""),
        tenant, project, theirs)
        if row["mail"]}
    return Found(PersonIdentities(subject, tuple(theirs[1:]), tuple(sorted(mails - others))), own is not None,
                 len(mails & others), str((own and own["provider"]) or subject.partition(":")[0]))


Places = Mapping[str, Sequence[Declaration]]   # schema -> who keeps tables there, the project's schema first


async def _look(connection: Any, places: Places, person: PersonIdentities) -> LookResult:
    total: LookResult | None = None
    for schema, declarations in places.items():
        one = await look(connection, schema=schema, person=person, declarations=declarations)
        if total is None:
            total = one
        else:
            total.add(one, schema)
    if total is None:
        raise RemovalRefused("no place was given")
    return total


async def _remove(connection: Any, places: Places, person: PersonIdentities, removed: Removed) -> None:
    """Every schema in one transaction: all rows go, or none."""
    done = []
    async with connection.transaction():
        for schema, declarations in places.items():
            done.append(await remove_rows(connection, schema=schema, person=person, declarations=declarations))
    for number, (schema, one) in enumerate(zip(places, done)):
        before = f"{schema}." if number else ""
        _add(removed.deleted, {before + name: rows for name, rows in one.deleted.items()})
        _add(removed.cleared, {before + name: rows for name, rows in one.cleared.items()})


async def look_at_person(connection: Any, *, places: Places, found: Found, stores: Sequence[Store]) -> Report:
    """The first step of the command. It writes nothing."""
    return Report(len(found.person.agents), found.shared_addresses,
                  await _look(connection, places, found.person),
                  await count_all(stores, found.person), outside_stays=await what_stays(stores, found.person))


async def delete_person(connection: Any, *, places: Places, found: Found, stores: Sequence[Store],
                        holds: Sequence[Hold], settle_seconds: float = 5.0, tries: int = 3) -> Report:
    """Hold, remove, look again. What was written just before the hold is found by a further try."""
    report = await look_at_person(connection, places=places, found=found, stores=stores)
    if not report.before.complete:
        raise RemovalRefused("a place isn't declared, so nothing was removed; the look names it")
    person = found.person
    try:
        return await _delete(connection, places, person, stores, holds, settle_seconds, tries, report)
    except (RemovalRefused, StoreRefused) as no:   # from here on "nothing was changed" isn't true any more
        raise BrokeOff(str(no)) from no


async def _delete(connection: Any, places: Places, person: PersonIdentities, stores: Sequence[Store],
                  holds: Sequence[Hold], settle_seconds: float, tries: int, report: Report) -> Report:
    for hold in holds:
        await hold.hold(person)
    removed = report.removed = Removed()
    for _ in range(tries):
        await asyncio.sleep(settle_seconds)   # work that had begun before the hold comes to its end
        _add(report.outside_removed, await remove_all(stores, person))
        # Only the rows say which agents are theirs. While anything of them lies outside, the rows stay.
        if not any((await count_all(stores, person)).values()):
            await _remove(connection, places, person, removed)
        report.after = await _look(connection, places, person)
        report.outside_after = await count_all(stores, person)
        report.outside_stays = await what_stays(stores, person)
        if report.done:
            for hold in reversed(holds):
                await hold.lift(person)
            break
    return report


def _add(total: dict[str, int], more: dict[str, int]) -> None:
    for name, number in more.items():
        total[name] = total.get(name, 0) + number


__all__ = ["BrokeOff", "Found", "Places", "Report", "delete_person", "find_person", "look_at_person"]
