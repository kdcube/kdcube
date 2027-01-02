# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Delete one person's data, inside the container that runs the apps.

    printf %s "$ID" | python -m kdcube_ai_app.ops.person_data.cli look   --tenant T --project P
    printf %s "$ID" | python -m kdcube_ai_app.ops.person_data.cli delete --tenant T --project P --expect N

``look`` counts and changes nothing. Its ``total`` is the number that ``delete`` wants to hear again: so nobody deletes
a person they haven't looked at. The person's id comes from standard input only, and stands in no output.

Exit 0: nothing is left of what it deletes; ``stays_with_their_name`` says what is kept on purpose, how much and why. 1: something is left, or it broke off; the person stays out, and the same command goes on.
2: refused, nothing was changed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from typing import Any, Callable, Sequence

from .declaration import CLEAR, DELETE
from .part import Parts
from .person import BrokeOff, Found, Report, delete_person, find_person, look_at_person
from .remove import RemovalRefused
from .stores import StoreRefused

DONE, LEFT, REFUSED = 0, 1, 2


def total(report: Report) -> int:
    return report.before.total(DELETE) + report.before.total(CLEAR) + sum(report.outside_before.values())


def told(report: Report, found: Found, parts: Parts) -> dict[str, Any]:
    """Numbers, names of tables and reasons. Never a person."""
    answer: dict[str, Any] = {
        "account": found.known, "agents": report.agents, "shared_addresses": report.shared_addresses,
        "signs_in_with": found.provider,
        "stays_with_their_name": (report.after or report.before).stays | report.outside_stays,
        "total": total(report), "database": report.before.to_dict(), "outside": report.outside_before,
        "why_outside": {store.name: store.why for store in parts.stores}, "apps_that_say_nothing": list(parts.silent)}
    if report.removed is not None:
        answer |= {"done": report.done, "deleted": report.removed.deleted, "name_taken_out": report.removed.cleared,
                   "outside_removed": report.outside_removed,
                   "left": report.after.to_dict() if report.after else None, "outside_left": report.outside_after}
    return answer


async def other_schemas(connection: Any, parts: Parts) -> list[str]:
    """Schemas with tables that no part speaks of. Another project's belong there; an app's own would be a gap."""
    rows = await connection.fetch(
        """SELECT DISTINCT n.nspname AS name FROM pg_catalog.pg_class k JOIN pg_catalog.pg_namespace n ON n.oid = k.relnamespace
            WHERE k.relkind IN ('r', 'p', 'm', 'f') AND n.nspname <> 'information_schema' AND n.nspname !~ '^pg_'
            ORDER BY 1""")
    return [row["name"] for row in rows if row["name"] not in parts.places]


async def run(connection: Any, parts: Parts, *, tenant: str, project: str, subject: str, delete: bool,
              expect: int | None = None, others_done: bool = False, say: Callable[[dict[str, Any]], None],
              **timing: Any) -> int:
    found = await find_person(connection, tenant=tenant, project=project, subject=subject)
    report = await look_at_person(connection, places=parts.places, found=found, stores=parts.stores)
    others = {"schemas_nobody_looked_into": await other_schemas(connection, parts)}
    if not delete:
        say(told(report, found, parts) | others)
        return DONE if report.before.complete and not total(report) else LEFT
    if expect != total(report):
        raise RemovalRefused(f"the look finds {total(report)} now, not {expect}: look again first")
    if report.before.elsewhere_rows and not others_done:
        raise RemovalRefused("another command's tables still name them: run that one first, or say --others-done")
    report = await delete_person(connection, places=parts.places, found=found, stores=parts.stores, holds=parts.holds,
                                 **timing)
    say(told(report, found, parts) | others)
    return DONE if report.done else LEFT


def _arguments(given: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="kdcube-person-data", description="Delete one person's data.")
    parser.add_argument("what", choices=("look", "delete"))
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--expect", type=int, help="the total that look said; needed for delete")
    parser.add_argument("--elsewhere", action="append", default=[], metavar="PREFIX=WHOSE",
                        help="tables that another command deletes, by the beginning of their names")
    parser.add_argument("--others-done", action="store_true",
                        help="what those tables still hold of the person is meant to stay")
    known = parser.parse_args(given)
    if known.what == "delete" and known.expect is None:
        parser.error("delete needs --expect, the total that look said")
    if any("=" not in one or one.startswith("=") for one in known.elsewhere):
        parser.error("--elsewhere is PREFIX=WHOSE")
    return known


async def _inside(known: argparse.Namespace, subject: str) -> int:
    from kdcube_ai_app.apps.chat.sdk.config import get_settings
    from kdcube_ai_app.auth.bundle.session_schema import bundle_session_schema
    from kdcube_ai_app.infra.redis.client import create_async_redis_client
    from kdcube_ai_app.ops.authority_cutover.runtime import _open_postgres_pool, _scope

    from .part import PersonDataContext
    from .runtime import open_parts

    settings = get_settings()
    if (known.tenant, known.project) != _scope(settings):   # before anything is opened
        raise RemovalRefused("this deployment is another tenant or project")
    pool = await _open_postgres_pool(settings, size=8, name="person-data")
    redis = create_async_redis_client(settings.REDIS_URL, decode_responses=False, client_name_kind="person_data")
    try:
        context = PersonDataContext(known.tenant, known.project,
                                    bundle_session_schema(tenant=known.tenant, project=known.project), pool, redis,
                                    settings)
        parts = await open_parts(context, elsewhere=dict(one.split("=", 1) for one in known.elsewhere))
        async with pool.acquire() as connection:
            return await run(connection, parts, tenant=known.tenant, project=known.project, subject=subject,
                             delete=known.what == "delete", expect=known.expect, others_done=known.others_done,
                             say=lambda answer: print(json.dumps(answer, ensure_ascii=False, indent=1)))
    finally:
        await redis.aclose()
        await pool.close()


def main(given: Sequence[str] | None = None) -> int:
    known = _arguments(given)
    subject = sys.stdin.read().strip()
    logging.disable(logging.CRITICAL)   # a log line of the code that is called could name the person
    if not subject or any(sign.isspace() for sign in subject):
        print("refused, nothing was changed: one id is needed on standard input", file=sys.stderr)
        return REFUSED
    try:
        return asyncio.run(_inside(known, subject))
    except (RemovalRefused, StoreRefused) as no:
        print(f"refused: {no}", file=sys.stderr)
        return REFUSED
    except BrokeOff as broke:
        print(f"broke off: {broke}. The person stays out; look again, then call it again", file=sys.stderr)
        return LEFT
    except Exception as broke:  # noqa: BLE001 - its kind only: the text could name somebody
        print(f"broke off: {type(broke).__name__}. Look again, then call it again", file=sys.stderr)
        return LEFT


if __name__ == "__main__":
    sys.exit(main())
