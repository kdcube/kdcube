# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The first sign-in list in PostgreSQL: who may come in to this deployment, changeable at once.

Settings, listed addresses, admitted people and a change log live in the deployment's own tables. A new person takes
one of the places only under a row lock of the settings row; known and listed people take no lock.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Any

from kdcube_ai_app.auth.addresses import address_key, address_key_sql
from kdcube_ai_app.auth.bundle.session_schema import (
    DISABLED_BY,
    TABLE_ISSUANCES,
    TABLE_SESSIONS,
    TABLE_USERS,
    bundle_session_schema,
)
from kdcube_ai_app.ops.deployment.sql.db_deployment import project_schema

REASON_NOT_INVITED = "not_invited"
REASON_NO_PLACE_LEFT = "no_place_left"
REASON_TAKEN_OFF = "taken_off"
REASON_EMAIL_NOT_CONFIRMED = "email_not_confirmed"
REASON_UNAVAILABLE = "unavailable"
DISABLED_BY_THIS_LIST = "first-sign-in-list"
REASON_ASKED = "asked"  # refused, and the request to come in stands on the administrator's page
REFUSAL_REASONS = (REASON_NOT_INVITED, REASON_NO_PLACE_LEFT, REASON_TAKEN_OFF, REASON_EMAIL_NOT_CONFIRMED, REASON_UNAVAILABLE)


logger = logging.getLogger(__name__)

MAX_OPEN_REQUESTS = 1000
REQUESTS_SHOWN = 200
REQUEST_DAYS = 30
REQUESTS_WAIT_SECONDS = 2.0
MAX_ADDRESS_LENGTH = 254
ACCOUNTS_A_PAGE = 10
ACCOUNTS_WAIT_SECONDS = 5.0


# One place per person, and one place per address: two accounts with the same verified address take one place.
TAKEN_SQL = ("SELECT count(DISTINCT COALESCE(NULLIF(email_norm, ''), subject)) FROM {schema}.first_sign_in_people "
             "WHERE admitted_by = 'place' AND NOT kept_out")


def _json(value: Any) -> Any:
    import json

    return json.loads(value) if isinstance(value, str) else (value or {})


class FirstSignInStoreUncertain(Exception):
    """A write whose outcome is not known: the connection broke while saving. The caller must say so."""


class FirstSignInStoreError(Exception):
    """The list cannot be read or written. The sign-in is refused with the fixed code ``unavailable``."""


def list_schema(*, tenant: str, project: str) -> str:
    return project_schema(tenant or "default", project or "default-project")


def list_schema_sql(schema: str) -> str:
    return f"""
CREATE SCHEMA IF NOT EXISTS {schema};

CREATE TABLE IF NOT EXISTS {schema}.first_sign_in_settings (
    id          INT PRIMARY KEY CHECK (id = 1),
    places      INT NOT NULL CHECK (places >= 0),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_by  TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS {schema}.first_sign_in_addresses (
    address_norm  TEXT PRIMARY KEY,
    state         TEXT NOT NULL DEFAULT 'listed' CHECK (state IN ('listed', 'kept_out')),
    added_by      TEXT NOT NULL DEFAULT '',
    added_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS {schema}.first_sign_in_people (
    subject             TEXT PRIMARY KEY,
    email_norm          TEXT NOT NULL DEFAULT '',
    admitted_by         TEXT NOT NULL CHECK (admitted_by IN ('place', 'list', 'known')),
    first_sign_in_at    TIMESTAMPTZ,
    kept_out            BOOLEAN NOT NULL DEFAULT FALSE,
    kept_out_by         TEXT NOT NULL DEFAULT '',
    kept_out_at         TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS first_sign_in_people_email_idx ON {schema}.first_sign_in_people (email_norm);

CREATE TABLE IF NOT EXISTS {schema}.first_sign_in_log (
    id      BIGSERIAL PRIMARY KEY,
    at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    who     TEXT NOT NULL,
    what    JSONB NOT NULL
);

CREATE TABLE IF NOT EXISTS {schema}.first_sign_in_requests (
    address_norm  TEXT PRIMARY KEY,
    first_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    tries         INT NOT NULL DEFAULT 1,
    state         TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'refused')),
    decided_by    TEXT NOT NULL DEFAULT '',
    decided_at    TIMESTAMPTZ
);
"""


# Added after the first version of the table, so a list made before gets them at the next start.
# ``pending``: a word of its own for each take-off and let-in, until the person's sessions and their agents' connections
# follow it (``settle``); empty when nothing is owed.
_LATER_COLUMNS = "ADD COLUMN pending TEXT NOT NULL DEFAULT ''"


def norm(value: Any) -> str:
    return address_key(value)


def platform_subject_forms(subject: str, *, provider: str = "") -> frozenset[str]:
    """Every form one person's id has on this deployment: ``provider:id``, and ``id`` alone from before providers were
    named. ``provider`` is the one on the person's own user record; an id alone gets no other provider."""
    if ":" in subject:
        return frozenset({subject, subject.split(":", 1)[1]} - {""})
    return frozenset({subject, f"{norm(provider)}:{subject}"} if norm(provider) else {subject})


# The id without its provider's name, as in ``platform_subject_forms``.
_ENDING = "substr({0}.subject, position(':' in {0}.subject) + 1)"


def _held_forms(row: Any) -> frozenset[str]:
    """The ids to hold for a person of ``_owed_rows``. The id alone is left out where it can be somebody else's."""
    forms = platform_subject_forms(row["subject"], provider=row["provider"] or "")
    return forms & {row["subject"]} if row["ending_is_anothers"] else forms


@dataclass(frozen=True)
class Owed:
    """A take-off (``kept_out``) or a let-in that has to be followed. ``forms`` are the ids to hold, or to free."""

    subject: str
    forms: frozenset[str]
    kept_out: bool


@dataclass(frozen=True)
class Admission:
    admitted: bool
    reason: str = ""
    admitted_by: str = ""


class FirstSignInStore:
    """The list. ``pool`` is the deployment's asyncpg-style pool (acquire() gives a connection with fetch/fetchrow/execute)."""

    def __init__(self, *, pool: Any, tenant: str, project: str, max_open_requests: int = MAX_OPEN_REQUESTS) -> None:
        if pool is None:
            logger.error("first sign-in list: no database pool")
            raise FirstSignInStoreError(REASON_UNAVAILABLE)
        self._pool = pool
        self.schema = list_schema(tenant=tenant, project=project)
        self.tenant = str(tenant or "").strip() or "default"
        self.project = str(project or "").strip() or "default"
        self._max_open_requests = int(max_open_requests)
        # Requests are written one at a time anyway: a wave of them holds one connection of this process, not all.
        self._one_request = asyncio.Lock()
        # The same for ``settle``: it holds a connection while sessions and Cards are written.
        self._one_settle = asyncio.Lock()
        self._settle_now = asyncio.Semaphore(2)  # those of a press, beside it; never the whole pool

    async def ensure_schema(self) -> None:
        try:
            async with self._pool.acquire() as connection:
                async with connection.transaction():
                    # Two processes starting together: the second waits here, then finds the tables made.
                    await connection.execute(
                        "SELECT pg_advisory_xact_lock(hashtext($1))", f"first_sign_in_list:{self.schema}"
                    )
                    await connection.execute(list_schema_sql(self.schema))
                    if not await connection.fetchval(
                            f"""SELECT 1 FROM pg_attribute WHERE attname = 'pending' AND NOT attisdropped
                                AND attrelid = '{self.schema}.first_sign_in_people'::regclass"""):
                        await connection.execute(f"ALTER TABLE {self.schema}.first_sign_in_people {_LATER_COLUMNS}")
                        # Whoever was taken off before: their agents' connections are still owed.
                        await connection.execute(
                            f"""UPDATE {self.schema}.first_sign_in_people SET pending = gen_random_uuid()::text
                                WHERE kept_out""")
                        # Until now a let-in switched on every account it let in, whoever had switched it off, and
                        # nothing recorded who did. That rule stays for those on the list as taken off now: one that
                        # somebody else had switched off as well comes back with the press too.
                        users = f"{bundle_session_schema(tenant=self.tenant, project=self.project)}.{TABLE_USERS}"
                        if await connection.fetchval("SELECT to_regclass($1)", users) is not None:
                            await connection.execute(
                                f"""UPDATE {users}
                                    SET record = record || jsonb_build_object('{DISABLED_BY}', $3::text),
                                        revision = revision + 1, updated_at = now()
                                    WHERE tenant = $1 AND project = $2 AND state = 'active' AND disabled
                                      AND NOT record ? '{DISABLED_BY}'
                                      AND subject IN (SELECT subject FROM {self.schema}.first_sign_in_people
                                                      WHERE kept_out)""",
                                self.tenant, self.project, DISABLED_BY_THIS_LIST)
        except Exception as exc:
            logger.error("first sign-in list: schema setup failed (%s)", type(exc).__name__)
            raise FirstSignInStoreError(REASON_UNAVAILABLE) from None

    async def seed(self, start: Any) -> None:
        """Once at start: the configured places and addresses, only when the list has no settings row yet."""
        try:
            async with self._pool.acquire() as connection:
                async with connection.transaction():
                    await self._start_values(connection, start)
        except Exception as exc:
            logger.error("first sign-in list: start values failed (%s)", type(exc).__name__)
            raise FirstSignInStoreError(REASON_UNAVAILABLE) from None

    async def _state_on(self, connection: Any) -> dict[str, Any]:
        """The page's state, read on the given connection (inside a change's transaction, or its own read)."""
        settings = await connection.fetchrow(
            f"SELECT places, created_at FROM {self.schema}.first_sign_in_settings WHERE id = 1")
        addresses = await connection.fetch(
            f"""SELECT address_norm, state, added_by, added_at
                FROM {self.schema}.first_sign_in_addresses ORDER BY address_norm""")
        people = await connection.fetch(
            f"""SELECT subject, email_norm, admitted_by, first_sign_in_at, kept_out, kept_out_by, kept_out_at, pending
                FROM {self.schema}.first_sign_in_people ORDER BY first_sign_in_at NULLS FIRST, subject""")
        taken = await connection.fetchval(
            TAKEN_SQL.format(schema=self.schema))
        log = await connection.fetch(
            f"SELECT at, who, what FROM {self.schema}.first_sign_in_log ORDER BY id DESC LIMIT 20")
        places = None if settings is None else int(settings["places"])
        taken = int(taken or 0)
        return {
            "places": places,
            "taken": taken,
            "free": 0 if places is None else max(places - taken, 0),
            "since": None if settings is None else settings["created_at"].isoformat(),
            "addresses": [
                {"address": row["address_norm"], "state": row["state"], "who": row["added_by"],
                 "when": row["added_at"].isoformat()}
                for row in addresses
            ],
            "people": [
                {"person": row["subject"], "email": row["email_norm"],
                 "first_sign_in_at": None if row["first_sign_in_at"] is None else row["first_sign_in_at"].isoformat(),
                 "admitted_by": row["admitted_by"], "kept_out": bool(row["kept_out"]),
                 "kept_out_by": row["kept_out_by"] or "",
                 "kept_out_at": None if row["kept_out_at"] is None else row["kept_out_at"].isoformat(),
                 "unfinished": bool(row["pending"])}
                for row in people
            ],
            "log": [
                {"when": row["at"].isoformat(), "who": row["who"], "what": _json(row["what"])}
                for row in log
            ],
            **await self._requests_on(connection),
        }

    async def _requests_on(self, connection: Any) -> dict[str, Any]:
        """The requests as the page shows them. Requests that cannot be read are left out; the list itself still answers."""
        try:
            async with connection.transaction():
                rows = await connection.fetch(
                    f"""SELECT address_norm, first_at, last_at, tries, state FROM {self.schema}.first_sign_in_requests
                        ORDER BY (state = 'open') DESC, last_at DESC, address_norm LIMIT {REQUESTS_SHOWN}""",
                    timeout=REQUESTS_WAIT_SECONDS)
                waiting = int(await connection.fetchval(
                    f"SELECT count(*) FROM {self.schema}.first_sign_in_requests WHERE state = 'open'",
                    timeout=REQUESTS_WAIT_SECONDS) or 0)
        except Exception as exc:
            logger.error("first sign-in list: requests not read (%s)", type(exc).__name__)
            return {}
        return {
            "requests": [
                {"address": row["address_norm"], "first": row["first_at"].isoformat(),
                 "last": row["last_at"].isoformat(), "tries": int(row["tries"]), "state": row["state"]}
                for row in rows
            ],
            "requests_total": waiting,
            "requests_full": waiting >= self._max_open_requests,
        }

    async def read_state(self) -> dict[str, Any]:
        try:
            # Requests past their time go before the page shows them; a failure here never costs the page.
            async with self._pool.acquire() as connection:
                async with connection.transaction():
                    await self._clear_requests(connection)
        except Exception as exc:
            logger.error("first sign-in list: old requests not cleared (%s)", type(exc).__name__)
        try:
            async with self._pool.acquire() as connection:
                async with connection.transaction(isolation="repeatable_read", readonly=True):
                    return await self._state_on(connection)
        except Exception as exc:
            logger.error("first sign-in list: state read failed (%s)", type(exc).__name__)
            raise FirstSignInStoreError(REASON_UNAVAILABLE) from None

    async def read_accounts(self, *, query: str = "", page: int = 1, administrator_role: str,
                            server_accounts: frozenset[str] = frozenset()) -> dict[str, Any]:
        """One page of everybody who has an account here or may make one, in the order of their addresses.

        One row for each address: every account it is proven for, and a listed address nobody has signed in with yet. An
        address is proven where the account's record says the identity provider called it verified, or where the list
        kept it as verified when it let the person in. Any other account, also one of which nothing is said, has a row
        of its own, so that nobody shows up under somebody else's address. ``query`` is a part of the address, taken
        literally.

        ``signed_in`` is true where a session was ever begun (its row stays when it ends). It is false where there is
        no account, or only accounts that the reservation of a session made and no session ever followed. Otherwise it
        is None: an account from before sessions were kept here says nothing either way. Sessions are looked up for
        the rows of the page only.
        """
        schema = bundle_session_schema(tenant=self.tenant, project=self.project)
        sql = f"""
            WITH account AS (
                SELECT COALESCE(u.subject, p.subject) AS subject,
                       COALESCE(u.claimed, p.email_norm, '') AS address,
                       COALESCE(u.says_verified, FALSE) AND u.claimed IS NOT NULL
                           OR p.email_norm IS NOT NULL AND p.email_norm = COALESCE(u.claimed, p.email_norm) AS confirmed,
                       p.first_sign_in_at,
                       u.created_at AS account_since,
                       COALESCE(u.roles ? $4, FALSE) AS administrator,
                       COALESCE(p.kept_out, FALSE) OR COALESCE(u.disabled, FALSE) AS kept_out
                FROM (SELECT subject, state, disabled, created_at, record->'roles' AS roles,
                             NULLIF({address_key_sql("btrim(record->>'email')")}, '') AS claimed,
                             record->'metadata'->'email_verified' = 'true'::jsonb
                                 OR record->'metadata'->'email_verified' IS NULL
                                    AND record->'metadata'->'google_email_verified' = 'true'::jsonb
                                    AND {address_key_sql("btrim(record->'metadata'->>'google_email')")} = {address_key_sql("btrim(record->>'email')")}
                                 AS says_verified
                      FROM {schema}.{TABLE_USERS} WHERE tenant = $1 AND project = $2) AS u
                FULL JOIN (SELECT subject, NULLIF(email_norm, '') AS email_norm, first_sign_in_at, kept_out
                           FROM {self.schema}.first_sign_in_people) AS p ON p.subject = u.subject
                WHERE u.subject IS NULL OR u.state = 'active'
            ), person AS (
                SELECT CASE WHEN confirmed THEN address END AS shared,
                       min(address) AS address,
                       array_agg(subject ORDER BY subject) AS accounts,
                       min(first_sign_in_at) AS first_sign_in_at,
                       min(account_since) AS account_since,
                       bool_or(administrator) AS administrator,
                       bool_or(subject = ANY($5::text[])) AS server_account,
                       bool_and(kept_out) AS kept_out
                FROM account
                GROUP BY CASE WHEN confirmed THEN address END, CASE WHEN NOT confirmed THEN subject END
            ), everybody AS (
                SELECT COALESCE(person.address, listed.address_norm) AS address,
                       person.accounts IS NULL OR person.shared IS NOT NULL AS address_confirmed,
                       COALESCE(person.accounts, ARRAY[]::text[]) AS accounts,
                       person.first_sign_in_at, person.account_since,
                       COALESCE(person.administrator, FALSE) AS administrator,
                       COALESCE(person.server_account, FALSE)
                           OR COALESCE(person.shared, listed.address_norm, '') = ANY($5::text[]) AS server_account,
                       COALESCE(listed.state = 'listed', FALSE) AS listed,
                       COALESCE(person.kept_out, FALSE) OR COALESCE(listed.state = 'kept_out', FALSE) AS kept_out
                FROM person
                FULL JOIN {self.schema}.first_sign_in_addresses AS listed ON listed.address_norm = person.shared
            ), found AS (
                SELECT * FROM everybody WHERE $3 = '' OR position($3 IN address) > 0
            )
            SELECT counted.total, one.*,
                   CASE WHEN one.accounts = ARRAY[]::text[] THEN FALSE
                        WHEN EXISTS (SELECT 1 FROM {schema}.{TABLE_SESSIONS} AS session
                                     WHERE session.subject = ANY(one.accounts)) THEN TRUE
                        WHEN cardinality(one.accounts) = (
                            SELECT count(DISTINCT mine.subject)
                            FROM {schema}.{TABLE_USERS} AS mine JOIN {schema}.{TABLE_ISSUANCES} AS reserved
                                ON reserved.subject = mine.subject AND reserved.user_record IS NOT NULL
                                AND to_timestamp((reserved.session_record->>'iat')::bigint) = mine.created_at
                            WHERE mine.subject = ANY(one.accounts)) THEN FALSE
                   END AS signed_in
            FROM (SELECT count(*) AS total FROM found) AS counted
            LEFT JOIN (SELECT * FROM found ORDER BY address = '', address COLLATE "C", accounts
                       LIMIT {ACCOUNTS_A_PAGE} OFFSET $6) AS one ON TRUE
            ORDER BY one.address = '', one.address COLLATE "C", one.accounts"""
        try:
            async with self._pool.acquire() as connection:
                rows = await connection.fetch(
                    sql, self.tenant, self.project, norm(query), administrator_role, sorted(server_accounts),
                    (int(page) - 1) * ACCOUNTS_A_PAGE, timeout=ACCOUNTS_WAIT_SECONDS)
        except Exception as exc:
            logger.error("first sign-in list: accounts not read (%s)", type(exc).__name__)
            raise FirstSignInStoreError(REASON_UNAVAILABLE) from None

        def when(value: Any) -> str | None:
            return None if value is None else value.isoformat()

        return {
            "total": int(rows[0]["total"]),
            "page": int(page),
            "page_size": ACCOUNTS_A_PAGE,
            "accounts": [
                {"address": row["address"], "address_confirmed": row["address_confirmed"],
                 "accounts": list(row["accounts"]), "signed_in": row["signed_in"],
                 "first_sign_in_at": when(row["first_sign_in_at"]), "account_since": when(row["account_since"]),
                 "administrator": row["administrator"], "server_account": row["server_account"],
                 "listed": row["listed"], "kept_out": row["kept_out"]}
                for row in rows if row["address"] is not None
            ],
        }

    async def email_of(self, subject: str) -> str | None:  # noqa: D401 - a person's recorded mail, if any
        try:
            async with self._pool.acquire() as connection:
                row = await connection.fetchrow(
                    f"SELECT email_norm FROM {self.schema}.first_sign_in_people WHERE subject = $1", subject)
        except Exception as exc:
            logger.error("first sign-in list: person read failed (%s)", type(exc).__name__)
            raise FirstSignInStoreError(REASON_UNAVAILABLE) from None
        return None if row is None else (row["email_norm"] or None)

    async def accounts_for_email(self, email: str) -> list[str]:
        """The accounts of an address: those whose recorded mail is it on the session store's users table, and the
        list's own rows with it. Read in both passes of a take-off."""
        bundle_schema = bundle_session_schema(tenant=self.tenant, project=self.project)
        address = norm(email)
        try:
            async with self._pool.acquire() as connection:
                rows = await connection.fetch(
                    f"""SELECT subject FROM {bundle_schema}.{TABLE_USERS}
                        WHERE tenant = $1 AND project = $2 AND {address_key_sql("record->>'email'")} = $3
                        UNION
                        SELECT subject FROM {self.schema}.first_sign_in_people WHERE email_norm = $3""",
                    self.tenant, self.project, address)
        except Exception as exc:
            logger.error("first sign-in list: account read failed (%s)", type(exc).__name__)
            raise FirstSignInStoreError(REASON_UNAVAILABLE) from None
        return sorted(row["subject"] for row in rows)

    async def end_late_sessions(self, address: str, accounts: list[str]) -> int:
        """Ends the sessions of accounts that carry no mark of their own, while their address is taken off. A let-in
        waits for the address's row, so a session begun after it is never met here."""
        try:
            async with self._pool.acquire() as connection, connection.transaction():
                if await connection.fetchval(
                        f"""SELECT 1 FROM {self.schema}.first_sign_in_addresses
                            WHERE address_norm = $1 AND state = 'kept_out' FOR UPDATE""", norm(address)) is None:
                    return 0
                return await self._end_sessions_on(connection, accounts)
        except Exception as exc:
            logger.error("first sign-in list: late sessions not ended (%s)", type(exc).__name__)
            raise FirstSignInStoreError(REASON_UNAVAILABLE) from None

    async def _set_disabled_on(self, connection: Any, accounts: list[str], disabled: bool) -> int:
        """The platform switch of these accounts, on records that already exist. It never makes a record.

        Switching off notes on the record that this list did it; switching on needs that note. Whoever else sets the
        switch takes the note away (``register_user``), so an account off for another reason stays off.

        Written only by take-off and by let-in, in their own transactions. Refusals and sign-ins never write it.
        """
        if not accounts:
            return 0
        bundle_schema = bundle_session_schema(tenant=self.tenant, project=self.project)
        if disabled:
            # An account that is off already is off for another reason, and nothing is written on it.
            change, which = f"record || jsonb_build_object('disabled', TRUE, '{DISABLED_BY}', $3::text)", "NOT disabled"
        else:
            change = f"(record || jsonb_build_object('disabled', FALSE)) - '{DISABLED_BY}'"
            which = f"disabled AND record->>'{DISABLED_BY}' = $3::text"
        status = await connection.execute(
            f"""UPDATE {bundle_schema}.{TABLE_USERS}
                SET disabled = {'TRUE' if disabled else 'FALSE'}, record = {change},
                    revision = revision + 1, updated_at = now()
                WHERE tenant = $1 AND project = $2 AND subject = ANY($4::text[])
                  AND state = 'active' AND {which}""",
            self.tenant, self.project, DISABLED_BY_THIS_LIST, list(accounts),
        )
        return int(status.split()[-1]) if status else 0

    async def _end_sessions_on(self, connection: Any, accounts: list[str]) -> int:
        """Ends their sessions with the take-off itself, so a let-in right after it can't bring an old one back. What
        other processes keep of a session goes with ``invalidate_user`` afterwards."""
        bundle_schema = bundle_session_schema(tenant=self.tenant, project=self.project)
        # The person's row first, then their sessions, as everywhere.
        await connection.execute(
            f"""UPDATE {bundle_schema}.{TABLE_USERS}
                SET session_version = session_version + 1, revision = revision + 1, updated_at = now()
                WHERE tenant = $1 AND project = $2 AND subject = ANY($3::text[]) AND state = 'active'""",
            self.tenant, self.project, accounts)
        status = await connection.execute(
            f"""UPDATE {bundle_schema}.{TABLE_SESSIONS}
                SET state = 'revoked', revision = revision + 1, revoked_at = now(), updated_at = now()
                WHERE subject = ANY($1::text[]) AND state = 'active'""", accounts)
        return int(status.split()[-1]) if status else 0

    async def _let_in_on(self, connection: Any, accounts: list[str], mail: str) -> tuple[int, int]:
        """Clears the marks of these accounts and of everybody with this address, and switches on again the accounts
        that this list had switched off. An account that is off for another reason stays off. Returns how many were let in, and how many of them stay off."""
        rows = await connection.fetch(
            f"""UPDATE {self.schema}.first_sign_in_people
                SET kept_out = FALSE, kept_out_by = '', kept_out_at = NULL, pending = gen_random_uuid()::text
                WHERE kept_out AND (subject = ANY($1::text[]) OR ($2 <> '' AND email_norm = $2))
                RETURNING subject""", list(accounts), mail)
        people = [row["subject"] for row in rows]
        await self._set_disabled_on(connection, people, False)
        still_off = await connection.fetchval(
            f"""SELECT count(*) FROM {bundle_session_schema(tenant=self.tenant, project=self.project)}.{TABLE_USERS}
                WHERE tenant = $1 AND project = $2 AND subject = ANY($3::text[]) AND disabled""",
            self.tenant, self.project, people)
        return len(people), int(still_off or 0)

    async def _accounts_for_email_on(self, connection: Any, email: str) -> list[str]:
        """The accounts a let-in finds for an address, read on the given connection: the users table, where the
        address is not marked unconfirmed, and the list's rows. Take-off reads wider (``accounts_for_email``)."""
        bundle_schema = bundle_session_schema(tenant=self.tenant, project=self.project)
        rows = await connection.fetch(
            f"""SELECT subject FROM {bundle_schema}.{TABLE_USERS}
                WHERE tenant = $1 AND project = $2 AND {address_key_sql("record->>'email'")} = $3
                  AND coalesce(record->'metadata'->>'email_verified', '') IS DISTINCT FROM 'false'
                UNION
                SELECT subject FROM {self.schema}.first_sign_in_people WHERE email_norm = $3""",
            self.tenant, self.project, norm(email))
        return sorted(row["subject"] for row in rows)


    async def _log(self, connection: Any, actor: str, what: dict[str, Any]) -> None:
        import json

        await connection.execute(
            f"INSERT INTO {self.schema}.first_sign_in_log (who, what) VALUES ($1, $2::jsonb)",
            actor, json.dumps(what, sort_keys=True),
        )

    async def _write(self, work: Any) -> Any:
        """One change, one transaction. Failure before the commit: nothing saved (unavailable). Failure at the commit:
        the outcome is unknown, and the caller must be told so. A connection that fails after the commit is logged
        and the saved result is given back: a saved change never answers unavailable."""
        done: dict[str, Any] = {}
        try:
            async with self._pool.acquire() as connection:
                tx = connection.transaction()
                await tx.start()
                try:
                    result = await work(connection)
                except Exception as exc:
                    await tx.rollback()
                    logger.error("first sign-in list: change not saved (%s)", type(exc).__name__)
                    raise FirstSignInStoreError(REASON_UNAVAILABLE) from None
                try:
                    await tx.commit()
                except Exception as exc:
                    logger.error("first sign-in list: commit outcome unknown (%s)", type(exc).__name__)
                    raise FirstSignInStoreUncertain() from None
                done["result"] = result
        except (FirstSignInStoreError, FirstSignInStoreUncertain):
            raise
        except Exception as exc:
            if "result" in done:
                logger.error("first sign-in list: saved; the connection failed after the commit (%s)",
                             type(exc).__name__)
                return done["result"]
            logger.error("first sign-in list: no connection, nothing saved (%s)", type(exc).__name__)
            raise FirstSignInStoreError(REASON_UNAVAILABLE) from None
        return done["result"]

    async def person_known(self, subject: str) -> bool:
        """A person the list knows (a row) or the session store has a user record for. Never a guess."""
        bundle_schema = bundle_session_schema(tenant=self.tenant, project=self.project)
        try:
            async with self._pool.acquire() as connection:
                row = await connection.fetchval(
                    f"SELECT 1 FROM {self.schema}.first_sign_in_people WHERE subject = $1", subject)
                if row is None:
                    row = await connection.fetchval(
                        f"""SELECT 1 FROM {bundle_schema}.{TABLE_USERS}
                            WHERE tenant = $1 AND project = $2 AND subject = $3""",
                        self.tenant, self.project, subject)
        except Exception as exc:
            logger.error("first sign-in list: person read failed (%s)", type(exc).__name__)
            raise FirstSignInStoreError(REASON_UNAVAILABLE) from None
        return row is not None

    async def mails_of(self, accounts: list[str]) -> list[str]:
        """The verified mails recorded for these accounts: on their user records (unless the record says the address
        is unverified) and on the list's own rows."""
        bundle_schema = bundle_session_schema(tenant=self.tenant, project=self.project)
        try:
            async with self._pool.acquire() as connection:
                rows = await connection.fetch(
                    f"""SELECT {address_key_sql("record->>'email'")} AS mail FROM {bundle_schema}.{TABLE_USERS}
                        WHERE tenant = $1 AND project = $2 AND subject = ANY($3::text[])
                          AND coalesce(record->>'email', '') <> ''
                          AND coalesce(record->'metadata'->>'email_verified', '') IS DISTINCT FROM 'false'
                        UNION
                        SELECT email_norm AS mail FROM {self.schema}.first_sign_in_people
                        WHERE subject = ANY($3::text[]) AND email_norm <> ''""",
                    self.tenant, self.project, list(accounts))
        except Exception as exc:
            logger.error("first sign-in list: mail read failed (%s)", type(exc).__name__)
            raise FirstSignInStoreError(REASON_UNAVAILABLE) from None
        return sorted({norm(row["mail"]) for row in rows if row["mail"]})

    async def add_address(self, *, address: str, actor: str) -> dict[str, Any]:
        """Address listed again: its marks clear, the people with it come back. Answers with the state."""
        address_norm = norm(address)

        async def work(connection: Any) -> dict[str, Any]:
            await self._answer_request(connection, address_norm)
            row = await connection.fetchrow(
                f"""INSERT INTO {self.schema}.first_sign_in_addresses (address_norm, state, added_by)
                    VALUES ($1, 'listed', $2)
                    ON CONFLICT (address_norm) DO UPDATE
                        SET state = 'listed', added_by = EXCLUDED.added_by, added_at = now()
                        WHERE first_sign_in_addresses.state <> 'listed'
                    RETURNING address_norm""",
                address_norm, actor,
            )
            cleared_count, still_off = await self._let_in_on(
                connection, await self._accounts_for_email_on(connection, address_norm), address_norm)
            added = row is not None
            if not added and not cleared_count:
                return {"added": False, "cleared": 0}
            if added:
                await self._log(connection, actor, {"kind": "address_added", "address": address_norm})
            if cleared_count:
                await self._log(connection, actor, {"kind": "let_in_again", "address": address_norm,
                                                    "accounts": cleared_count})
            return {"added": added, "cleared": cleared_count, **({"still_off": still_off} if still_off else {}),
                    "state": await self._state_on(connection)}

        return await self._write(work)

    async def let_in_person(self, *, subject: str, actor: str) -> dict[str, Any]:
        """One person's mark cleared, and with it the address's own mark and every account with that address. A person
        who needs a place takes one only if one is free. Answers 'let_in', 'no_place_left' or 'unknown_person'."""

        async def work(connection: Any) -> dict[str, Any]:
            places = await connection.fetchval(
                f"SELECT places FROM {self.schema}.first_sign_in_settings WHERE id = 1 FOR UPDATE")
            taken = await connection.fetchval(
                TAKEN_SQL.format(schema=self.schema))
            row = await connection.fetchrow(
                f"SELECT kept_out, admitted_by, email_norm FROM {self.schema}.first_sign_in_people WHERE subject = $1",
                subject)
            if row is None:
                return {"outcome": "unknown_person"}
            if row["kept_out"] is False:
                # In already. Pressed again because something didn't follow: that is done once more.
                await connection.execute(
                    f"""UPDATE {self.schema}.first_sign_in_people SET pending = gen_random_uuid()::text
                        WHERE subject = $1""", subject)
                return {"outcome": "let_in", "state": await self._state_on(connection)}
            if row["admitted_by"] == "place" and (places is None or int(taken or 0) >= int(places)):
                return {"outcome": "no_place_left"}
            mail = str(row["email_norm"] or "")
            switched = sorted({subject, *await self._accounts_for_email_on(connection, mail)}) if mail else [subject]
            _, still_off = await self._let_in_on(connection, switched, mail)
            if mail:
                await connection.execute(
                    f"DELETE FROM {self.schema}.first_sign_in_addresses WHERE address_norm = $1 AND state = 'kept_out'",
                    mail)
            await self._log(connection, actor, {"kind": "let_in_again", "person": subject})
            return {"outcome": "let_in", **({"still_off": still_off} if still_off else {}), "state": await self._state_on(connection)}

        return await self._write(work)

    async def set_places(self, *, places: int, actor: str) -> dict[str, Any]:
        async def work(connection: Any) -> dict[str, Any]:
            old = await connection.fetchval(
                f"SELECT places FROM {self.schema}.first_sign_in_settings WHERE id = 1 FOR UPDATE")
            if old is None:
                # The row comes only from the start values, with the file's addresses in the same transaction.
                raise FirstSignInStoreError(REASON_UNAVAILABLE)
            await connection.execute(
                f"""UPDATE {self.schema}.first_sign_in_settings
                    SET places = $1, updated_by = $2, updated_at = now() WHERE id = 1""",
                int(places), actor,
            )
            await self._log(connection, actor, {"kind": "places_changed",
                                                "from": None if old is None else int(old), "to": int(places)})
            return {"state": await self._state_on(connection)}

        return await self._write(work)

    async def take_off(self, *, address: str | None, subject: str | None, subjects: list[str],
                       actor: str, spared: list[str] | None = None) -> dict[str, Any]:
        """The mark step, one transaction: the address (if any) and every account in ``subjects`` are marked.

        ``was_in`` counts the accounts that were in: those with no row yet, and rows not kept out, each once.
        ``place_freed`` is true when a place held by one of them is given up. ``_marked`` names every account marked now,
        ``_ended`` is how many of their sessions ended with it. ``{"error": "unknown_person"}`` writes
        nothing. ``spared`` are accounts with the same address that stay as they are.
        """

        async def work(connection: Any) -> dict[str, Any]:
            # What the accounts were, read before any mark is written, so that the answer counts the state before.
            if address:
                address_norm = norm(address)
                invited = await connection.fetchval(
                    f"SELECT 1 FROM {self.schema}.first_sign_in_addresses WHERE address_norm = $1 AND state = 'listed'",
                    address_norm) is not None
                freed_rows = await connection.fetchval(
                    f"""SELECT count(*) FROM {self.schema}.first_sign_in_people
                        WHERE email_norm = $1 AND admitted_by = 'place' AND NOT kept_out
                          AND NOT subject = ANY($2::text[])""", address_norm, list(spared or ()))
                row_email = address_norm
            else:
                row = await connection.fetchrow(
                    f"SELECT email_norm FROM {self.schema}.first_sign_in_people WHERE subject = $1", subject)
                if row is None and not subjects:
                    return {"error": "unknown_person"}
                row_email = "" if row is None else str(row["email_norm"] or "")
                freed_rows = 0
            rows = {
                one["subject"]: one for one in await connection.fetch(
                    f"""SELECT subject, kept_out, admitted_by FROM {self.schema}.first_sign_in_people
                        WHERE subject = ANY($1::text[])""", list(subjects))
            }
            was_in = [account for account in subjects
                      if account not in rows or not rows[account]["kept_out"]]
            await self._answer_request(connection, row_email)
            marked = list(subjects)
            if address:
                freed = int(freed_rows or 0) > 0
                await connection.execute(
                    f"""INSERT INTO {self.schema}.first_sign_in_addresses (address_norm, state, added_by)
                        VALUES ($1, 'kept_out', $2)
                        ON CONFLICT (address_norm) DO UPDATE SET state = 'kept_out'""",
                    address_norm, actor,
                )
                marked += [row["subject"] for row in await connection.fetch(
                    f"""UPDATE {self.schema}.first_sign_in_people
                        SET kept_out = TRUE, kept_out_by = $2, kept_out_at = now(), pending = gen_random_uuid()::text
                        WHERE email_norm = $1 AND NOT subject = ANY($3::text[]) RETURNING subject""",
                    address_norm, actor, list(spared or ()),
                )]
            else:
                freed = any(rows[one]["admitted_by"] == "place" and not rows[one]["kept_out"]
                            for one in was_in if one in rows)
            for account in subjects:
                await connection.execute(
                    f"""INSERT INTO {self.schema}.first_sign_in_people
                            (subject, email_norm, admitted_by, kept_out, kept_out_by, kept_out_at, pending)
                        VALUES ($1, $2, 'known', TRUE, $3, now(), gen_random_uuid()::text)
                        ON CONFLICT (subject) DO UPDATE
                            SET pending = EXCLUDED.pending,
                                kept_out = TRUE, kept_out_by = EXCLUDED.kept_out_by, kept_out_at = now(),
                                email_norm = CASE WHEN EXCLUDED.email_norm <> ''
                                                  THEN EXCLUDED.email_norm
                                                  ELSE first_sign_in_people.email_norm END""",
                    account, row_email, actor,
                )
            await self._set_disabled_on(connection, list(subjects), True)
            ended = await self._end_sessions_on(connection, list(subjects))
            await self._log(connection, actor, {"kind": "taken_off", "address": row_email or None,
                                                "subject": subject, "accounts": len(subjects)})
            state_now = await self._state_on(connection)
            person = {"was_in": len(was_in) > 0, "count": len(was_in)}
            if address:
                return {"address": {"address": address_norm, "invited": bool(invited), "kept_out_now": True},
                        "person": person, "place_freed": freed, "state": state_now, "_marked": marked, "_ended": ended}
            return {"person": person, "place_freed": freed, "state": state_now, "_marked": marked, "_ended": ended}

        return await self._write(work)

    # ---- What has to follow a take-off or a let-in outside this database. ----

    async def _owed_rows(self, connection: Any, where: str, *values: Any) -> list[Any]:
        """Rows of the list with what their forms depend on: the provider on the account, and whether an account of
        another provider has the same id, so that the id alone can be somebody else's. ``values`` are $3 and after."""
        users = f"{bundle_session_schema(tenant=self.tenant, project=self.project)}.{TABLE_USERS}"
        return await connection.fetch(
            f"""SELECT person.*, account.record->>'provider' AS provider,
                       person.subject LIKE '%:%' AND EXISTS (
                           SELECT 1 FROM {users} AS other
                           WHERE other.tenant = $1 AND other.project = $2
                             AND {_ENDING.format("other")} = {_ENDING.format("person")}
                             AND lower(CASE WHEN other.subject LIKE '%:%' THEN split_part(other.subject, ':', 1)
                                            ELSE COALESCE(other.record->>'provider', '') END)
                                 NOT IN ('', lower(split_part(person.subject, ':', 1)))
                       ) AS ending_is_anothers
                FROM {self.schema}.first_sign_in_people AS person
                LEFT JOIN {users} AS account
                  ON account.tenant = $1 AND account.project = $2 AND account.subject = person.subject
                WHERE {where}""", self.tenant, self.project, *values)

    async def held_now(self) -> set[str]:
        """Every form of the id of everybody taken off, as it is saved now, followed already or not."""
        async with self._pool.acquire() as connection:
            rows = await self._owed_rows(connection, "person.kept_out")
        return {form for row in rows for form in _held_forms(row)}

    async def settle(self, follow: Callable[[Owed], Awaitable[None]], *, only: Iterable[str] | None = None) -> int:
        """Brings after every change that is still owed, and returns how many could not be; those stay owed.

        One at a time for each person over all processes, and each reads the row as it is then, so an older change never
        comes after a newer one. ``follow`` may be asked for the same change again.

        With ``only`` just these people's changes, all together: a new take-off waits for nobody else's. Without it every
        owed change, one person after the other, take-offs first and the newest of them first.
        """
        try:
            if only is not None:
                subjects = sorted(set(only))
                if not subjects:
                    return 0
                async with self._settle_now:
                    return await self._settle(subjects, follow)
            left = 0
            async with self._one_settle:
                async with self._pool.acquire() as connection:
                    owed = [row["subject"] for row in await connection.fetch(
                        f"""SELECT subject FROM {self.schema}.first_sign_in_people WHERE pending <> ''
                            ORDER BY kept_out DESC, kept_out_at DESC NULLS LAST, subject""")]
                for subject in owed:
                    left += await self._settle([subject], follow)
            return left
        except Exception as exc:
            logger.error("first sign-in list: owed changes not read or noted (%s)", type(exc).__name__)
            raise FirstSignInStoreError(REASON_UNAVAILABLE) from None

    async def _settle(self, subjects: list[str], follow: Callable[[Owed], Awaitable[None]]) -> int:
        # All rows that can be one person's share the ending of the id, so it names what is locked and what is read.
        endings = sorted({subject.split(":", 1)[-1] for subject in subjects})
        async with self._pool.acquire() as connection, connection.transaction():
            await connection.fetch(
                """SELECT pg_advisory_xact_lock(key) FROM (
                       SELECT DISTINCT hashtext($1 || ending) AS key FROM unnest($2::text[]) AS ending ORDER BY key
                   ) AS keys""", f"first_sign_in_settle:{self.schema}:", endings)
            rows = await self._owed_rows(connection, f"{_ENDING.format('person')} = ANY($3::text[])", endings)
            # Two rows can be one person under both forms of the id: one let in never frees the other.
            kept = {form for row in rows if row["kept_out"] for form in _held_forms(row)}
            owed = [row for row in rows if row["pending"] and row["subject"] in subjects]
            done = await asyncio.gather(*(follow(Owed(
                row["subject"],
                _held_forms(row) if row["kept_out"] else
                platform_subject_forms(row["subject"], provider=row["provider"] or "") - kept,
                row["kept_out"],
            )) for row in owed), return_exceptions=True)
            left = 0
            for row, failure in zip(owed, done, strict=True):
                if isinstance(failure, BaseException):
                    if not isinstance(failure, Exception):
                        raise failure
                    # Its kind only; the others still follow.
                    logger.error("first sign-in list: a change is not followed yet (%s)", type(failure).__name__)
                    left += 1
                    continue
                await connection.execute(
                    f"""UPDATE {self.schema}.first_sign_in_people SET pending = ''
                        WHERE subject = $1 AND pending = $2""", row["subject"], row["pending"])
            return left

    # ---- Requests to come in: who was refused for want of an invitation or a place. A request lets nobody in. ----

    async def _requests_turn(self, connection: Any) -> None:
        """One change at a time where a request and the decision on its address meet, until the transaction ends.

        Whoever writes, drops or decides a request takes this first, before any row: a sign-in refused a moment ago then
        sees the address the administrator has just added or taken off, and never writes an open request beside it.
        """
        await connection.execute(
            "SELECT pg_advisory_xact_lock(hashtext($1))", f"first_sign_in_requests:{self.schema}",
            timeout=REQUESTS_WAIT_SECONDS)

    async def _clear_requests(self, connection: Any) -> None:
        """Requests past their time, and those answered another way: the address is on the list, has a place, or was
        taken off."""
        await self._requests_turn(connection)
        await connection.execute(
            f"""DELETE FROM {self.schema}.first_sign_in_requests AS request
                WHERE (state = 'open' AND last_at < now() - interval '{REQUEST_DAYS} days')
                   OR (state = 'refused' AND decided_at < now() - interval '{REQUEST_DAYS} days')
                   OR EXISTS (SELECT 1 FROM {self.schema}.first_sign_in_addresses AS address
                              WHERE address.address_norm = request.address_norm)
                   OR EXISTS (SELECT 1 FROM {self.schema}.first_sign_in_people AS person
                              WHERE person.email_norm = request.address_norm
                                AND (person.admitted_by = 'place' OR person.kept_out))""",
            timeout=REQUESTS_WAIT_SECONDS)

    async def _answer_request(self, connection: Any, address_norm: str) -> None:
        """The administrator's own decision answers a request of the same address. Called before the decision's rows are
        written; a request that cannot be reached never holds the decision up, and is cleared later."""
        if not address_norm:
            return
        try:
            async with connection.transaction():
                await self._requests_turn(connection)
                await connection.execute(
                    f"DELETE FROM {self.schema}.first_sign_in_requests WHERE address_norm = $1", address_norm,
                    timeout=REQUESTS_WAIT_SECONDS)
        except Exception as exc:
            logger.error("first sign-in list: request not answered (%s)", type(exc).__name__)

    async def ask_to_come_in(self, *, email: str) -> bool:
        """Keep the request of somebody just refused. True only when it stands open.

        Called after the decision, in a transaction of its own that takes no lock the decision needs, and asks once more
        whether the address is on the list or has a place by now. ``email`` must be
        verified. One row for each address; another try counts at most once a minute, and a refused one stays refused.
        At most ``max_open_requests`` open ones, also with many at the same moment: new rows are written one after the
        other. A newer request never pushes an older one out.
        """
        address = norm(email)
        if address.count("@") != 1 or len(address) > MAX_ADDRESS_LENGTH:
            return False
        read = f"SELECT state FROM {self.schema}.first_sign_in_requests WHERE address_norm = $1"
        try:
            async with self._one_request, self._pool.acquire() as connection:
                async with connection.transaction():
                    await self._clear_requests(connection)
                    await connection.execute(
                        f"""UPDATE {self.schema}.first_sign_in_requests SET last_at = now(), tries = tries + 1
                            WHERE address_norm = $1 AND last_at < now() - interval '1 minute'""", address)
                    state = await connection.fetchval(read, address)
                    if state is None:
                        await connection.execute(
                            f"""INSERT INTO {self.schema}.first_sign_in_requests (address_norm)
                                SELECT $1::text
                                WHERE (SELECT count(*) FROM {self.schema}.first_sign_in_requests
                                       WHERE state = 'open') < $2
                                  AND NOT EXISTS (SELECT 1 FROM {self.schema}.first_sign_in_addresses
                                                  WHERE address_norm = $1::text)
                                  AND NOT EXISTS (SELECT 1 FROM {self.schema}.first_sign_in_people
                                                  WHERE email_norm = $1::text AND (admitted_by = 'place' OR kept_out))
                                ON CONFLICT (address_norm) DO NOTHING""",
                            address, self._max_open_requests)
                        state = await connection.fetchval(read, address)
                    return state == "open"
        except Exception as exc:
            logger.error("first sign-in list: request not kept (%s)", type(exc).__name__)
            raise FirstSignInStoreError(REASON_UNAVAILABLE) from None

    async def refuse_request(self, *, address: str, actor: str) -> dict[str, Any]:
        """The request stays, marked refused, until its time is over. The change log names no address."""
        address_norm = norm(address)

        async def work(connection: Any) -> dict[str, Any]:
            await self._requests_turn(connection)
            known = await connection.fetchval(
                f"SELECT state FROM {self.schema}.first_sign_in_requests WHERE address_norm = $1 FOR UPDATE", address_norm)
            if known is None:
                return {"error": "unknown_request"}
            if known == "open":
                await connection.execute(
                    f"""UPDATE {self.schema}.first_sign_in_requests
                        SET state = 'refused', decided_by = $2, decided_at = now() WHERE address_norm = $1""",
                    address_norm, actor)
                await self._log(connection, actor, {"kind": "request_refused"})
            return {"state": await self._state_on(connection)}

        return await self._write(work)

    async def _kept_out(self, connection: Any, *, subject: str, email: str) -> bool:
        row = await connection.fetchrow(
            f"""SELECT 1 FROM {self.schema}.first_sign_in_people
                WHERE kept_out AND (subject = $1 OR ($2 <> '' AND email_norm = $2)) LIMIT 1""",
            subject, email,
        )
        if row is not None:
            return True
        row = await connection.fetchrow(
            f"SELECT 1 FROM {self.schema}.first_sign_in_addresses WHERE state = 'kept_out' AND address_norm = $1 LIMIT 1",
            email,
        )
        return row is not None

    async def taken_off(self, *, subject: str, email: str, email_verified: bool) -> bool:
        """One read: is this person taken off the list? Used before every quick return and after a session is made."""
        subject_v = str(subject or "").strip()
        # An address taken off refuses whoever signs in with it, verified or not: refusing is the safe direction.
        email_v = norm(email)
        try:
            async with self._pool.acquire() as connection:
                return await self._kept_out(connection, subject=subject_v, email=email_v)
        except Exception as exc:
            logger.error("first sign-in list: taken-off read failed (%s)", type(exc).__name__)
            raise FirstSignInStoreError(REASON_UNAVAILABLE) from None

    async def admit(self, *, subject: str, email: str, email_verified: bool, known_here: bool,
                    start: Any | None = None) -> Admission:
        """The sign-in decision for a person without an edge, in the order the page states.

        The subject is kept exactly as the session authority has it. An e-mail address counts only when the identity
        provider calls it verified, and is then compared without capitals. ``known_here`` is true when an edge or a user
        record already exists. Only a new person who needs a place takes the lock on the settings row; that person is
        decided again after the lock, so a retry of an admitted identity never sees "no place left".
        """
        subject_v = str(subject or "").strip()
        email_v = norm(email) if email_verified else ""
        try:
            async with self._pool.acquire() as connection:
                async with connection.transaction():
                    if start is not None:
                        await self._start_values(connection, start)
                    if await self._kept_out(connection, subject=subject_v, email=email_v):
                        return Admission(False, REASON_TAKEN_OFF)
                    admitted = await self._admitted_by(connection, subject_v)
                    if admitted:
                        return Admission(True, "", admitted)
                    if known_here:
                        await self._insert_person(connection, subject_v, email_v, "known", first_at=False)
                        return Admission(True, "", "known")
                    if not email_verified or not email_v:
                        return Admission(False, REASON_EMAIL_NOT_CONFIRMED)
                    listed = await connection.fetchrow(
                        f"SELECT 1 FROM {self.schema}.first_sign_in_addresses WHERE address_norm = $1 AND state = 'listed'",
                        email_v)
                    if listed is not None:
                        await self._insert_person(connection, subject_v, email_v, "list")
                        return Admission(True, "", "list")
                    settings = await connection.fetchrow(
                        f"SELECT places FROM {self.schema}.first_sign_in_settings WHERE id = 1 FOR UPDATE")
                    if await self._kept_out(connection, subject=subject_v, email=email_v):
                        return Admission(False, REASON_TAKEN_OFF)
                    admitted = await self._admitted_by(connection, subject_v)
                    if admitted:
                        return Admission(True, "", admitted)
                    listed = await connection.fetchrow(
                        f"SELECT 1 FROM {self.schema}.first_sign_in_addresses WHERE address_norm = $1 AND state = 'listed'",
                        email_v)
                    if listed is not None:
                        await self._insert_person(connection, subject_v, email_v, "list")
                        return Admission(True, "", "list")
                    shared = await connection.fetchval(
                        f"""SELECT 1 FROM {self.schema}.first_sign_in_people
                            WHERE admitted_by = 'place' AND NOT kept_out AND email_norm = $1 AND $1 <> ''""", email_v)
                    if shared is not None:
                        # The same verified address already holds a place: this account takes none.
                        await self._insert_person(connection, subject_v, email_v, "known")
                        return Admission(True, "", "known")
                    if settings is None or int(settings["places"]) == 0:
                        return Admission(False, REASON_NOT_INVITED)
                    taken = await connection.fetchval(TAKEN_SQL.format(schema=self.schema))
                    if int(taken) >= int(settings["places"]):
                        return Admission(False, REASON_NO_PLACE_LEFT)
                    await self._insert_person(connection, subject_v, email_v, "place")
                    return Admission(True, "", "place")
        except FirstSignInStoreError:
            raise
        except Exception as exc:
            logger.error("first sign-in list: operation failed (%s)", type(exc).__name__)
            raise FirstSignInStoreError(REASON_UNAVAILABLE) from None

    async def _admitted_by(self, connection: Any, subject: str) -> str:
        row = await connection.fetchrow(
            f"SELECT admitted_by FROM {self.schema}.first_sign_in_people WHERE subject = $1", subject)
        return str(row["admitted_by"]) if row is not None else ""

    async def _insert_person(self, connection: Any, subject: str, email: str, admitted_by: str, *,
                             first_at: bool = True) -> None:
        """A new row. ``first_at`` is false for a person from before the list: the time of the first sign-in is unknown."""
        await connection.execute(
            f"""INSERT INTO {self.schema}.first_sign_in_people (subject, email_norm, admitted_by, first_sign_in_at)
                VALUES ($1, $2, $3, CASE WHEN $4 THEN now() ELSE NULL END) ON CONFLICT (subject) DO NOTHING""",
            subject, email, admitted_by, bool(first_at),
        )

    async def _start_values(self, connection: Any, start: Any) -> None:
        """The file's values, once: only when the settings row does not exist yet."""
        inserted = await connection.fetchval(
            f"""INSERT INTO {self.schema}.first_sign_in_settings (id, places, updated_by)
                VALUES (1, $1, '') ON CONFLICT (id) DO NOTHING RETURNING id""",
            int(start.places),
        )
        if inserted is None:
            return
        for address in start.addresses:
            await connection.execute(
                f"""INSERT INTO {self.schema}.first_sign_in_addresses (address_norm, state, added_by)
                    VALUES ($1, 'listed', '') ON CONFLICT (address_norm) DO NOTHING""",
                norm(address),
            )
        await connection.execute(
            f"INSERT INTO {self.schema}.first_sign_in_log (who, what) VALUES ('', $1::jsonb)",
            '{"kind": "start_values_read"}',
        )
