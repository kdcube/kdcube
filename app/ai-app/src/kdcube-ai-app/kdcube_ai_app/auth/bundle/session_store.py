# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from typing import Any, Mapping, Protocol, Sequence

from kdcube_ai_app.auth.bundle.session_issuance_store import (
    PostgresSessionIssuanceStore,
    SessionIssuanceReservation,
)
from kdcube_ai_app.auth.bundle.session_schema import (
    DISABLED_BY,
    TABLE_ISSUANCES,
    TABLE_SESSIONS,
    TABLE_USERS,
    bundle_session_schema,
    bundle_session_schema_sql,
)


def _json_object(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8")
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return dict(parsed) if isinstance(parsed, Mapping) else {}
    return {}


def _json_text(value: Mapping[str, Any]) -> str:
    return json.dumps(dict(value), separators=(",", ":"), sort_keys=True)


def _affected_rows(status: str) -> int:
    try:
        return int(str(status).rsplit(" ", 1)[-1])
    except (TypeError, ValueError):
        return 0


#: What an unfinished removal still has to clear, on the mark of the removed person.
PENDING_IDENTITIES = "pending_identities"
REQUESTED_BY = "requested_by"
#: Key of the mark for one ended identity, beside the marks of the accounts. An
#: identity can end while an account that carries its name goes on.
ENDED_IDENTITY_PREFIX = "ended:"


class BundleUserRemoved(Exception):
    """The subject belongs to a person whose sign-in was removed for good."""


@dataclass(frozen=True)
class RemovedIdentity:
    """One way a removed person signed in."""

    authority_id: str
    provider: str
    subject: str
    #: An account of its own this identity had before it was linked, to erase too.
    account: str = ""
    #: The identity's user is to be deleted at its provider.
    delete_upstream: bool = False
    #: It was linked until now: its mark gets the time of this removal.
    linked: bool = False

    @property
    def name(self) -> str:
        return f"{self.provider}:{self.subject}"

    def as_record(self) -> dict[str, Any]:
        return {
            "authority_id": self.authority_id,
            "provider": self.provider,
            "subject": self.subject,
            "account": self.account,
            "delete_upstream": self.delete_upstream,
        }

    @classmethod
    def from_record(cls, row: Mapping[str, Any]) -> "RemovedIdentity":
        return cls(
            authority_id=str(row.get("authority_id") or ""),
            provider=str(row.get("provider") or ""),
            subject=str(row.get("subject") or ""),
            account=str(row.get("account") or ""),
            delete_upstream=row.get("delete_upstream") is True,
        )


@dataclass(frozen=True)
class BundleUserRemoval:
    removed_at: int
    #: Every identity this removal ends, those of an earlier stopped call included.
    identities: tuple[RemovedIdentity, ...] = ()


def _removed_record(
    subject: str,
    identities: Sequence[RemovedIdentity] = (),
    requested_by: str = "",
) -> dict[str, Any]:
    record: dict[str, Any] = {"sub": subject, "disabled": True}
    if identities or requested_by:
        record[PENDING_IDENTITIES] = [row.as_record() for row in identities]
        record[REQUESTED_BY] = requested_by
    return record


@dataclass(frozen=True)
class OpenRemoval:
    subject: str
    requested_by: str
    identities: tuple[RemovedIdentity, ...]


def _merged_identities(
    kept: Any,
    given: Sequence[RemovedIdentity],
) -> tuple[RemovedIdentity, ...]:
    merged: dict[tuple[str, str, str], RemovedIdentity] = {}
    for row in (
        *(RemovedIdentity.from_record(row) for row in kept or () if isinstance(row, Mapping)),
        *given,
    ):
        key = (row.authority_id, row.provider, row.subject)
        earlier = merged.get(key)
        if earlier is not None:
            row = replace(
                row,
                account=row.account or earlier.account,
                # Once deleted, it stays deleted when the removal is repeated.
                delete_upstream=earlier.delete_upstream,
            )
        merged[key] = row
    return tuple(merged.values())


@dataclass(frozen=True)
class BundleSessionLoginState:
    user: dict[str, Any]
    version: int
    user_revision: int = 0


@dataclass(frozen=True)
class BundleSessionValidationState:
    session: dict[str, Any]
    session_state: str
    idle_expires_at: int
    hard_expires_at: int
    user: dict[str, Any]
    user_state: str
    user_disabled: bool
    version: int
    session_revision: int = 0
    user_revision: int = 0


@dataclass(frozen=True)
class BundleSessionValidationFence:
    session_state: str
    idle_expires_at: int
    hard_expires_at: int
    user_state: str
    user_disabled: bool
    version: int
    session_revision: int
    user_revision: int


class BundleSessionStore(Protocol):
    async def register_user(
        self,
        *,
        sub: str,
        updates: Mapping[str, Any],
        now: int,
    ) -> dict[str, Any]: ...

    async def get_user(self, sub: str) -> dict[str, Any] | None: ...

    async def get_login_state(self, sub: str) -> BundleSessionLoginState | None: ...

    async def issue_session(
        self,
        record: Mapping[str, Any],
        *,
        expected_version: int,
    ) -> bool: ...

    async def get_validation_state(
        self,
        session_id: str,
    ) -> BundleSessionValidationState | None: ...

    async def get_validation_fence(
        self,
        session_id: str,
    ) -> BundleSessionValidationFence | None: ...

    async def touch_session(
        self,
        session_id: str,
        *,
        expires_at: int,
        now: int,
    ) -> dict[str, Any] | None: ...

    async def revoke_session(self, session_id: str) -> bool: ...

    async def invalidate_user(self, sub: str, *, only_off: bool = False) -> int: ...

    async def delete_user(self, sub: str) -> bool: ...

    async def remove_user(
        self,
        sub: str,
        *,
        identities: Sequence[RemovedIdentity] = (),
        requested_by: str = "",
    ) -> BundleUserRemoval: ...

    async def open_removals(self, *, limit: int = 100) -> list[OpenRemoval]: ...

    async def is_removal_open(self, sub: str) -> bool: ...

    async def upstream_deleted(self, sub: str, identity_subject: str) -> None: ...

    async def finish_removal(self, sub: str) -> None: ...

    async def get_removed_at(self, sub: str, *, identity: bool = False) -> int | None: ...


class PostgresBundleSessionStore:
    """PostgreSQL authority for bundle users, epochs, and live sessions."""

    def __init__(self, *, pg_pool: Any, tenant: str, project: str) -> None:
        if pg_pool is None:
            raise RuntimeError("PostgresBundleSessionStore requires pg_pool")
        self._pool = pg_pool
        self.tenant = str(tenant or "").strip() or "default"
        self.project = str(project or "").strip() or "default"
        self.schema = bundle_session_schema(
            tenant=self.tenant,
            project=self.project,
        )

    async def ensure_schema(self) -> None:
        async with self._pool.acquire() as connection:
            async with connection.transaction():
                await connection.execute(bundle_session_schema_sql(self.schema))

    async def read_issuance(self, identity: str) -> SessionIssuanceReservation | None:
        return await PostgresSessionIssuanceStore(
            pg_pool=self._pool, schema=self.schema, tenant=self.tenant, project=self.project,
        ).read_issuance(identity)

    async def reserve_issuance(
        self, identity: str, inputs_digest: str, session_id: str, secret_ref: str,
        expires_at: int, *, session_record: Mapping[str, Any], expected_version: int,
        user_record: Mapping[str, Any] | None = None,
        expected_user_revision: int | None = None,
        delivery_deadline: int | None = None,
        reserved_until: int | None = None,
    ) -> SessionIssuanceReservation:
        return await PostgresSessionIssuanceStore(
            pg_pool=self._pool, schema=self.schema, tenant=self.tenant, project=self.project,
        ).reserve_issuance(
            identity, inputs_digest, session_id, secret_ref, expires_at,
            session_record=session_record, expected_version=expected_version,
            user_record=user_record,
            expected_user_revision=expected_user_revision,
            delivery_deadline=delivery_deadline, reserved_until=reserved_until,
        )

    async def activate_reserved(
        self, identity: str, *, expected_inputs_digest: str | None = None,
        activation_digest: str | None = None,
    ) -> SessionIssuanceReservation:
        return await PostgresSessionIssuanceStore(
            pg_pool=self._pool, schema=self.schema, tenant=self.tenant, project=self.project,
        ).activate_reserved(
            identity, expected_inputs_digest=expected_inputs_digest,
            activation_digest=activation_digest,
        )

    async def retire_issuance(self, context: object) -> SessionIssuanceReservation | None:
        return await PostgresSessionIssuanceStore(
            pg_pool=self._pool, schema=self.schema, tenant=self.tenant, project=self.project,
        ).retire_issuance(context)

    async def import_user_authority(
        self,
        *,
        subject: str,
        record: Mapping[str, Any] | None,
        session_version: int,
    ) -> bool:
        """Insert one Redis user/version authority or prove an exact rerun."""

        sub = str(subject or "").strip()
        version = int(session_version)
        if not sub or version < 1:
            raise ValueError("bundle user migration identity is invalid")
        source_record = dict(record) if record is not None else None
        state = "active" if source_record is not None else "deleted"
        stored_record = source_record or {"sub": sub, "disabled": True}
        if str(stored_record.get("sub") or "") != sub:
            raise ValueError("bundle user migration subject mismatch")
        disabled = bool(stored_record.get("disabled") or state == "deleted")
        created_at = int(stored_record.get("created_at") or 0)
        updated_at = int(stored_record.get("updated_at") or created_at)
        async with self._pool.acquire() as connection:
            async with connection.transaction():
                status = await connection.execute(
                    f"""
                    INSERT INTO {self.schema}.{TABLE_USERS} (
                        subject, tenant, project, record, session_version,
                        state, disabled, created_at, updated_at
                    ) VALUES (
                        $1, $2, $3, ($4::text)::jsonb, $5,
                        $6, $7, to_timestamp($8), to_timestamp($9)
                    )
                    ON CONFLICT (subject) DO NOTHING
                    """,
                    sub,
                    self.tenant,
                    self.project,
                    _json_text(stored_record),
                    version,
                    state,
                    disabled,
                    created_at,
                    updated_at,
                )
                row = await connection.fetchrow(
                    f"""
                    SELECT tenant, project, record, session_version,
                           state, disabled
                    FROM {self.schema}.{TABLE_USERS}
                    WHERE subject = $1
                    FOR UPDATE
                    """,
                    sub,
                )
                value = dict(row) if row is not None else {}
                if (
                    str(value.get("tenant") or "") != self.tenant
                    or str(value.get("project") or "") != self.project
                    or _json_object(value.get("record")) != stored_record
                    or int(value.get("session_version") or 0) != version
                    or str(value.get("state") or "") != state
                    or bool(value.get("disabled")) != disabled
                ):
                    raise RuntimeError("bundle_user_migration_target_conflict")
        return str(status or "").strip().endswith(" 1")

    async def import_session_authority(self, record: Mapping[str, Any]) -> bool:
        """Insert one live Redis bundle session without renewing its expiry."""

        payload = dict(record or {})
        subject = str(payload.get("sub") or "").strip()
        session_id = str(payload.get("session_id") or "").strip()
        token_sha256 = str(payload.get("token_sha256") or "").strip().lower()
        issued_at = int(payload.get("iat") or 0)
        idle_expires_at = int(payload.get("exp") or 0)
        hard_expires_at = int(payload.get("max_exp") or idle_expires_at)
        last_seen = int(payload.get("last_seen") or issued_at)
        if (
            not subject
            or not session_id
            or len(token_sha256) != 64
            or issued_at <= 0
            or idle_expires_at <= issued_at
            or hard_expires_at < idle_expires_at
        ):
            raise ValueError("bundle session migration record is invalid")
        async with self._pool.acquire() as connection:
            async with connection.transaction():
                user = await connection.fetchrow(
                    f"""
                    SELECT session_version, state, disabled
                    FROM {self.schema}.{TABLE_USERS}
                    WHERE subject = $1
                    FOR UPDATE
                    """,
                    subject,
                )
                user_value = dict(user) if user is not None else {}
                if (
                    str(user_value.get("state") or "") != "active"
                    or bool(user_value.get("disabled"))
                    or int(user_value.get("session_version") or 0)
                    != int(payload.get("version") or 0)
                ):
                    raise RuntimeError("bundle_session_migration_user_conflict")
                status = await connection.execute(
                    f"""
                    INSERT INTO {self.schema}.{TABLE_SESSIONS} (
                        session_id, subject, token_sha256, record, state,
                        issued_at, idle_expires_at, hard_expires_at,
                        last_seen_at
                    ) VALUES (
                        $1, $2, $3, ($4::text)::jsonb, 'active',
                        to_timestamp($5), to_timestamp($6), to_timestamp($7),
                        to_timestamp($8)
                    )
                    ON CONFLICT DO NOTHING
                    """,
                    session_id,
                    subject,
                    token_sha256,
                    _json_text(payload),
                    issued_at,
                    idle_expires_at,
                    hard_expires_at,
                    last_seen,
                )
                row = await connection.fetchrow(
                    f"""
                    SELECT subject, token_sha256, record, state,
                           floor(extract(epoch FROM issued_at))::bigint AS issued_at,
                           floor(extract(epoch FROM idle_expires_at))::bigint
                               AS idle_expires_at,
                           floor(extract(epoch FROM hard_expires_at))::bigint
                               AS hard_expires_at,
                           floor(extract(epoch FROM last_seen_at))::bigint AS last_seen
                    FROM {self.schema}.{TABLE_SESSIONS}
                    WHERE session_id = $1
                    FOR UPDATE
                    """,
                    session_id,
                )
                value = dict(row) if row is not None else {}
                if (
                    str(value.get("subject") or "") != subject
                    or str(value.get("token_sha256") or "") != token_sha256
                    or _json_object(value.get("record")) != payload
                    or str(value.get("state") or "") != "active"
                    or int(value.get("issued_at") or 0) != issued_at
                    or int(value.get("idle_expires_at") or 0) != idle_expires_at
                    or int(value.get("hard_expires_at") or 0) != hard_expires_at
                    or int(value.get("last_seen") or 0) != last_seen
                ):
                    raise RuntimeError("bundle_session_migration_target_conflict")
        return str(status or "").strip().endswith(" 1")

    async def migration_rows(
        self,
        *,
        captured_at_ms: int,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        async with self._pool.acquire() as connection:
            users = await connection.fetch(
                f"""
                SELECT subject, record, session_version, state, disabled
                FROM {self.schema}.{TABLE_USERS}
                ORDER BY subject
                """
            )
            sessions = await connection.fetch(
                f"""
                SELECT session_id, record,
                       floor(extract(epoch FROM idle_expires_at) * 1000)::bigint
                           AS expires_at_ms
                FROM {self.schema}.{TABLE_SESSIONS}
                WHERE state = 'active'
                  AND idle_expires_at > to_timestamp($1::double precision / 1000.0)
                ORDER BY session_id
                """,
                int(captured_at_ms),
            )
        user_rows = []
        for row in users:
            value = dict(row)
            value["record"] = _json_object(value.get("record"))
            user_rows.append(value)
        session_rows = []
        for row in sessions:
            value = dict(row)
            value["record"] = _json_object(value.get("record"))
            session_rows.append(value)
        return user_rows, session_rows

    async def register_user(
        self,
        *,
        sub: str,
        updates: Mapping[str, Any],
        now: int,
    ) -> dict[str, Any]:
        subject = str(sub or "").strip()
        if not subject:
            raise ValueError("bundle session user sub is required")
        timestamp = int(now)
        initial = {
            "sub": subject,
            "roles": [],
            "permissions": [],
            "metadata": {},
            "disabled": False,
            "created_at": timestamp,
            "updated_at": timestamp,
        }
        created = dict(initial)
        created.update(dict(updates))
        created["sub"] = subject
        created["created_at"] = timestamp
        created["updated_at"] = timestamp
        created["disabled"] = bool(created.get("disabled") or False)
        async with self._pool.acquire() as connection:
            async with connection.transaction():
                await connection.execute(
                    f"""
                    INSERT INTO {self.schema}.{TABLE_USERS} (
                        subject, tenant, project, record, session_version,
                        state, disabled, created_at, updated_at
                    ) VALUES (
                        $1, $2, $3, ($4::text)::jsonb, 1,
                        'active', $5, to_timestamp($6), to_timestamp($6)
                    )
                    ON CONFLICT (subject) DO NOTHING
                    """,
                    subject,
                    self.tenant,
                    self.project,
                    _json_text(created),
                    bool(created["disabled"]),
                    timestamp,
                )
                row = await connection.fetchrow(
                    f"""
                    SELECT record, state, disabled, revision
                    FROM {self.schema}.{TABLE_USERS}
                    WHERE subject = $1
                    FOR UPDATE
                    """,
                    subject,
                )
                row_value = dict(row) if row else {}
                if str(row_value.get("state") or "") == "deleted":
                    # A sign-in that was under way when the person was removed
                    # must not bring them back.
                    raise BundleUserRemoved("bundle session user was removed")
                existing_record = _json_object(row_value.get("record"))
                existing = existing_record or initial
                merged = dict(existing)
                merged.update(dict(updates))
                if "disabled" in updates:  # set by this caller now: the account is no longer off because of another
                    merged.pop(DISABLED_BY, None)
                merged["sub"] = subject
                merged["created_at"] = int(existing.get("created_at") or timestamp)
                merged["disabled"] = bool(merged.get("disabled") or False)
                comparable_existing = dict(existing_record)
                comparable_existing.pop("updated_at", None)
                comparable_merged = dict(merged)
                comparable_merged.pop("updated_at", None)
                changed = (
                    str(row_value.get("state") or "") != "active"
                    or bool(row_value.get("disabled")) != bool(merged["disabled"])
                    or comparable_existing != comparable_merged
                )
                if changed:
                    merged["updated_at"] = timestamp
                    await connection.execute(
                        f"""
                        UPDATE {self.schema}.{TABLE_USERS}
                        SET record = ($2::text)::jsonb,
                            disabled = $3,
                            state = 'active',
                            revision = revision + 1,
                            updated_at = to_timestamp($4)
                        WHERE subject = $1
                        """,
                        subject,
                        _json_text(merged),
                        bool(merged["disabled"]),
                        timestamp,
                    )
                else:
                    merged = existing_record
        return merged

    async def get_user(self, sub: str) -> dict[str, Any] | None:
        subject = str(sub or "").strip()
        if not subject:
            return None
        async with self._pool.acquire() as connection:
            row = await connection.fetchrow(
                f"""
                SELECT record
                FROM {self.schema}.{TABLE_USERS}
                WHERE subject = $1 AND state = 'active'
                """,
                subject,
            )
        return _json_object(dict(row).get("record")) if row is not None else None

    async def get_login_state(self, sub: str) -> BundleSessionLoginState | None:
        subject = str(sub or "").strip()
        if not subject:
            return None
        async with self._pool.acquire() as connection:
            row = await connection.fetchrow(
                f"""
                SELECT record, session_version, revision
                FROM {self.schema}.{TABLE_USERS}
                WHERE subject = $1 AND state = 'active'
                """,
                subject,
            )
        if row is None:
            return None
        value = dict(row)
        return BundleSessionLoginState(
            user=_json_object(value.get("record")),
            version=int(value.get("session_version") or 0),
            user_revision=int(value.get("revision") or 0),
        )

    async def issue_session(
        self,
        record: Mapping[str, Any],
        *,
        expected_version: int,
    ) -> bool:
        payload = dict(record)
        subject = str(payload.get("sub") or "").strip()
        session_id = str(payload.get("session_id") or "").strip()
        token_sha256 = str(payload.get("token_sha256") or "").strip()
        if not subject or not session_id or len(token_sha256) != 64:
            raise ValueError("bundle session record identity is invalid")
        issued_at = int(payload.get("iat") or 0)
        idle_expires_at = int(payload.get("exp") or 0)
        hard_expires_at = int(payload.get("max_exp") or idle_expires_at)
        last_seen = int(payload.get("last_seen") or issued_at)
        async with self._pool.acquire() as connection:
            async with connection.transaction():
                user = await connection.fetchrow(
                    f"""
                    SELECT session_version, state, disabled
                    FROM {self.schema}.{TABLE_USERS}
                    WHERE subject = $1
                    FOR UPDATE
                    """,
                    subject,
                )
                if user is None:
                    return False
                current = dict(user)
                if (
                    str(current.get("state") or "") != "active"
                    or bool(current.get("disabled"))
                    or int(current.get("session_version") or 0)
                    != int(expected_version)
                ):
                    return False
                await connection.execute(
                    f"""
                    INSERT INTO {self.schema}.{TABLE_SESSIONS} (
                        session_id, subject, token_sha256, record, state,
                        issued_at, idle_expires_at, hard_expires_at,
                        last_seen_at
                    ) VALUES (
                        $1, $2, $3, ($4::text)::jsonb, 'active',
                        to_timestamp($5), to_timestamp($6), to_timestamp($7),
                        to_timestamp($8)
                    )
                    """,
                    session_id,
                    subject,
                    token_sha256,
                    _json_text(payload),
                    issued_at,
                    idle_expires_at,
                    hard_expires_at,
                    last_seen,
                )
        return True

    async def get_validation_state(
        self,
        session_id: str,
    ) -> BundleSessionValidationState | None:
        sid = str(session_id or "").strip()
        if not sid:
            return None
        async with self._pool.acquire() as connection:
            row = await connection.fetchrow(
                f"""
                SELECT bundle_session.record AS session_record,
                       bundle_session.state AS session_state,
                       bundle_session.revision AS session_revision,
                       floor(extract(epoch FROM bundle_session.idle_expires_at))::bigint
                           AS idle_expires_at,
                       floor(extract(epoch FROM bundle_session.hard_expires_at))::bigint
                           AS hard_expires_at,
                       bundle_user.record AS user_record,
                       bundle_user.state AS user_state,
                       bundle_user.disabled AS user_disabled,
                       bundle_user.session_version,
                       bundle_user.revision AS user_revision
                FROM {self.schema}.{TABLE_SESSIONS} AS bundle_session
                JOIN {self.schema}.{TABLE_USERS} AS bundle_user
                  ON bundle_user.subject = bundle_session.subject
                WHERE bundle_session.session_id = $1
                """,
                sid,
            )
        if row is None:
            return None
        value = dict(row)
        return BundleSessionValidationState(
            session=_json_object(value.get("session_record")),
            session_state=str(value.get("session_state") or ""),
            idle_expires_at=int(value.get("idle_expires_at") or 0),
            hard_expires_at=int(value.get("hard_expires_at") or 0),
            user=_json_object(value.get("user_record")),
            user_state=str(value.get("user_state") or ""),
            user_disabled=bool(value.get("user_disabled")),
            version=int(value.get("session_version") or 0),
            session_revision=int(value.get("session_revision") or 0),
            user_revision=int(value.get("user_revision") or 0),
        )

    async def get_validation_fence(
        self,
        session_id: str,
    ) -> BundleSessionValidationFence | None:
        """Read the compact authority facts that fence one Redis projection."""

        sid = str(session_id or "").strip()
        if not sid:
            return None
        async with self._pool.acquire() as connection:
            row = await connection.fetchrow(
                f"""
                SELECT bundle_session.state AS session_state,
                       bundle_session.revision AS session_revision,
                       floor(extract(epoch FROM bundle_session.idle_expires_at))::bigint
                           AS idle_expires_at,
                       floor(extract(epoch FROM bundle_session.hard_expires_at))::bigint
                           AS hard_expires_at,
                       bundle_user.state AS user_state,
                       bundle_user.disabled AS user_disabled,
                       bundle_user.session_version,
                       bundle_user.revision AS user_revision
                FROM {self.schema}.{TABLE_SESSIONS} AS bundle_session
                JOIN {self.schema}.{TABLE_USERS} AS bundle_user
                  ON bundle_user.subject = bundle_session.subject
                WHERE bundle_session.session_id = $1
                """,
                sid,
            )
        if row is None:
            return None
        value = dict(row)
        return BundleSessionValidationFence(
            session_state=str(value.get("session_state") or ""),
            idle_expires_at=int(value.get("idle_expires_at") or 0),
            hard_expires_at=int(value.get("hard_expires_at") or 0),
            user_state=str(value.get("user_state") or ""),
            user_disabled=bool(value.get("user_disabled")),
            version=int(value.get("session_version") or 0),
            session_revision=int(value.get("session_revision") or 0),
            user_revision=int(value.get("user_revision") or 0),
        )

    async def touch_session(
        self,
        session_id: str,
        *,
        expires_at: int,
        now: int,
    ) -> dict[str, Any] | None:
        sid = str(session_id or "").strip()
        if not sid:
            return None
        async with self._pool.acquire() as connection:
            async with connection.transaction():
                row = await connection.fetchrow(
                    f"""
                    WITH candidate AS (
                        SELECT session_id,
                               record,
                               idle_expires_at,
                               GREATEST(
                                   idle_expires_at,
                                   LEAST(to_timestamp($2), hard_expires_at)
                               ) AS next_expiry
                        FROM {self.schema}.{TABLE_SESSIONS}
                        WHERE session_id = $1
                          AND state = 'active'
                          AND idle_expires_at >= to_timestamp($3)
                          AND hard_expires_at >= to_timestamp($3)
                        FOR UPDATE
                    ), updated AS (
                        UPDATE {self.schema}.{TABLE_SESSIONS} AS bundle_session
                        SET idle_expires_at = candidate.next_expiry,
                            record = bundle_session.record || jsonb_build_object(
                                'exp', floor(extract(epoch FROM candidate.next_expiry))::bigint
                            ),
                            revision = bundle_session.revision + 1,
                            updated_at = now()
                        FROM candidate
                        WHERE bundle_session.session_id = candidate.session_id
                          AND candidate.idle_expires_at < to_timestamp($3) + (
                              (candidate.next_expiry - to_timestamp($3)) / 2
                          )
                        RETURNING bundle_session.record
                    )
                    SELECT record FROM updated
                    UNION ALL
                    SELECT candidate.record
                    FROM candidate
                    WHERE NOT EXISTS (SELECT 1 FROM updated)
                    LIMIT 1
                    """,
                    sid,
                    int(expires_at),
                    int(now),
                )
        return _json_object(dict(row).get("record")) if row is not None else None

    async def revoke_session(self, session_id: str) -> bool:
        sid = str(session_id or "").strip()
        if not sid:
            return False
        async with self._pool.acquire() as connection:
            async with connection.transaction():
                status = await connection.execute(
                    f"""
                    UPDATE {self.schema}.{TABLE_SESSIONS}
                    SET state = 'revoked',
                        revision = revision + 1,
                        revoked_at = now(),
                        updated_at = now()
                    WHERE session_id = $1 AND state = 'active'
                    """,
                    sid,
                )
        return _affected_rows(status) > 0

    async def invalidate_user(self, sub: str, *, only_off: bool = False) -> int:
        """End every session. With ``only_off`` only while the account is switched off, decided on its locked row: an
        older take-off that comes late can't end a session begun after the person was let in again."""
        subject = str(sub or "").strip()
        if not subject:
            return 0
        async with self._pool.acquire() as connection:
            async with connection.transaction():
                user = await connection.fetchrow(
                    f"""
                    SELECT subject
                    FROM {self.schema}.{TABLE_USERS}
                    WHERE subject = $1 AND state = 'active' AND (disabled OR NOT $2::boolean)
                    FOR UPDATE
                    """,
                    subject,
                    only_off,
                )
                if user is None:
                    return 0
                await connection.execute(
                    f"""
                    UPDATE {self.schema}.{TABLE_USERS}
                    SET session_version = session_version + 1,
                        revision = revision + 1,
                        updated_at = now()
                    WHERE subject = $1 AND state = 'active'
                    """,
                    subject,
                )
                status = await connection.execute(
                    f"""
                    UPDATE {self.schema}.{TABLE_SESSIONS}
                    SET state = 'revoked',
                        revision = revision + 1,
                        revoked_at = now(),
                        updated_at = now()
                    WHERE subject = $1 AND state = 'active'
                    """,
                    subject,
                )
        return _affected_rows(status)

    async def delete_user(self, sub: str) -> bool:
        """Erase an existing person; ``False`` when there is none to erase."""

        subject = str(sub or "").strip()
        if not subject:
            return False
        async with self._pool.acquire() as connection:
            async with connection.transaction():
                return await self._erase_user(connection, subject) is not None

    async def remove_user(
        self,
        sub: str,
        *,
        identities: Sequence[RemovedIdentity] = (),
        requested_by: str = "",
    ) -> BundleUserRemoval:
        """Block a person for good and erase what the rows hold about them.

        One transaction marks the person and every identity they signed in with.
        A mark holds the subject, and the time in ``updated_at``. It is written
        even for a subject that was never registered, so a first sign-in that is
        still under way finds it. The identities stay on the person's mark until
        ``finish_removal``, so that a removal that stopped can be repeated.
        """

        subject = str(sub or "").strip()
        if not subject:
            raise ValueError("bundle session user sub is required")
        async with self._pool.acquire() as connection:
            async with connection.transaction():
                removal = await self._erase_user(
                    connection, subject, mark=True, identities=identities, requested_by=requested_by
                )
                for account in sorted({row.account for row in identities} - {"", subject}):
                    await self._erase_user(connection, account)
                for row in sorted(identities, key=lambda row: row.name):
                    if row.name == subject:
                        continue  # the person's own mark says it
                    await self._end_identity(connection, row)
        assert removal is not None
        return removal

    async def _end_identity(self, connection: Any, identity: RemovedIdentity) -> None:
        # Only an identity that was linked until now gets a new time. Otherwise a
        # repeated removal would move somebody who has signed up again meanwhile.
        key = ENDED_IDENTITY_PREFIX + identity.name
        conflict = (
            "DO UPDATE SET updated_at = now(), revision = kdcube_user.revision + 1"
            if identity.linked
            else "DO NOTHING"
        )
        await connection.execute(
            f"""
            INSERT INTO {self.schema}.{TABLE_USERS} AS kdcube_user (
                subject, tenant, project, record, state, disabled
            ) VALUES ($1, $2, $3, ($4::text)::jsonb, 'deleted', TRUE)
            ON CONFLICT (subject) {conflict}
            """,
            key,
            self.tenant,
            self.project,
            _json_text(_removed_record(key)),
        )

    async def _erase_user(
        self,
        connection: Any,
        subject: str,
        *,
        mark: bool = False,
        identities: Sequence[RemovedIdentity] = (),
        requested_by: str = "",
    ) -> BundleUserRemoval | None:
        """Inside the caller's transaction. ``None``: nobody there, and no ``mark`` asked for."""

        if mark:
            await connection.execute(
                f"""
                INSERT INTO {self.schema}.{TABLE_USERS} (
                    subject, tenant, project, record, state, disabled
                ) VALUES ($1, $2, $3, ($4::text)::jsonb, 'deleted', TRUE)
                ON CONFLICT (subject) DO NOTHING
                """,
                subject,
                self.tenant,
                self.project,
                _json_text(_removed_record(subject)),
            )
        # The person's row is locked before their sessions, as in every other
        # authority write.
        row = await connection.fetchrow(
            f"""
            SELECT record, state
            FROM {self.schema}.{TABLE_USERS}
            WHERE subject = $1
            FOR UPDATE
            """,
            subject,
        )
        current = dict(row) if row is not None else {}
        if str(current.get("state") or "") != "active" and not mark:
            return None
        earlier = _json_object(current.get("record"))
        left = _merged_identities(earlier.get(PENDING_IDENTITIES), identities)
        requested_by = requested_by or str(earlier.get(REQUESTED_BY) or "")
        # A repeated removal keeps the time of the first one: a sign-in begun
        # between the two is already a new person's.
        marked = await connection.fetchrow(
            f"""
            UPDATE {self.schema}.{TABLE_USERS}
            SET state = 'deleted',
                disabled = TRUE,
                session_version = session_version + 1,
                revision = revision + 1,
                record = ($2::text)::jsonb,
                created_at = CASE WHEN state = 'active' THEN now() ELSE updated_at END,
                updated_at = CASE WHEN state = 'active' THEN now() ELSE updated_at END
            WHERE subject = $1
            RETURNING floor(extract(epoch FROM updated_at))::bigint AS removed_at
            """,
            subject,
            _json_text(_removed_record(subject, left, requested_by)),
        )
        await connection.execute(
            f"""
            UPDATE {self.schema}.{TABLE_SESSIONS}
            SET state = 'revoked',
                revision = revision + 1,
                record = jsonb_build_object('sub', subject),
                revoked_at = COALESCE(revoked_at, now()),
                updated_at = now()
            WHERE subject = $1
            """,
            subject,
        )
        # A reservation holds the same profile. Without its row it cannot be
        # activated, and reserving again meets the mark.
        await connection.execute(
            f"DELETE FROM {self.schema}.{TABLE_ISSUANCES} WHERE subject = $1",
            subject,
        )
        return BundleUserRemoval(
            removed_at=int((dict(marked) if marked is not None else {}).get("removed_at") or 0),
            identities=left,
        )

    async def open_removals(self, *, limit: int = 100) -> list[OpenRemoval]:
        async with self._pool.acquire() as connection:
            rows = await connection.fetch(
                f"""
                SELECT subject, record
                FROM {self.schema}.{TABLE_USERS}
                WHERE state = 'deleted' AND record ? '{PENDING_IDENTITIES}'
                ORDER BY updated_at
                LIMIT $1
                """,
                limit,
            )
        found = []
        for row in rows:
            record = _json_object(dict(row).get("record"))
            found.append(OpenRemoval(
                subject=str(dict(row).get("subject") or ""),
                requested_by=str(record.get(REQUESTED_BY) or ""),
                identities=_merged_identities(record.get(PENDING_IDENTITIES), ()),
            ))
        return found

    async def is_removal_open(self, sub: str) -> bool:
        async with self._pool.acquire() as connection:
            row = await connection.fetchrow(
                f"""
                SELECT 1 AS found
                FROM {self.schema}.{TABLE_USERS}
                WHERE subject = $1 AND state = 'deleted' AND record ? '{PENDING_IDENTITIES}'
                """,
                str(sub or "").strip(),
            )
        return row is not None

    async def upstream_deleted(self, sub: str, identity_subject: str) -> None:
        """One identity's user is gone at its provider: a repeat goes on with the next."""

        subject = str(sub or "").strip()
        async with self._pool.acquire() as connection:
            async with connection.transaction():
                row = await connection.fetchrow(
                    f"""
                    SELECT record
                    FROM {self.schema}.{TABLE_USERS}
                    WHERE subject = $1 AND state = 'deleted'
                    FOR UPDATE
                    """,
                    subject,
                )
                record = _json_object(dict(row).get("record")) if row is not None else {}
                if PENDING_IDENTITIES not in record:
                    return
                left = [
                    replace(identity, delete_upstream=False)
                    if identity.subject == identity_subject
                    else identity
                    for identity in _merged_identities(record[PENDING_IDENTITIES], ())
                ]
                await connection.execute(
                    f"""
                    UPDATE {self.schema}.{TABLE_USERS}
                    SET record = ($2::text)::jsonb, revision = revision + 1
                    WHERE subject = $1
                    """,
                    subject,
                    _json_text(_removed_record(subject, left, str(record.get(REQUESTED_BY) or ""))),
                )

    async def finish_removal(self, sub: str) -> None:
        """Nothing is left to clear: the mark keeps the subject and the time."""

        subject = str(sub or "").strip()
        async with self._pool.acquire() as connection:
            await connection.execute(
                f"""
                UPDATE {self.schema}.{TABLE_USERS}
                SET record = ($2::text)::jsonb,
                    revision = revision + 1
                WHERE subject = $1 AND state = 'deleted'
                """,
                subject,
                _json_text(_removed_record(subject)),
            )

    async def get_removed_at(self, sub: str, *, identity: bool = False) -> int | None:
        """When this account was removed; ``None`` for a living or unknown one.

        With ``identity``, also when the identity of that name ended; the later counts.
        """

        subject = str(sub or "").strip()
        if not subject:
            return None
        names = [subject, ENDED_IDENTITY_PREFIX + subject] if identity else [subject]
        async with self._pool.acquire() as connection:
            row = await connection.fetchrow(
                f"""
                SELECT floor(extract(epoch FROM max(updated_at)))::bigint AS removed_at
                FROM {self.schema}.{TABLE_USERS}
                WHERE subject = ANY($1::text[]) AND state = 'deleted'
                """,
                names,
            )
        value = dict(row).get("removed_at") if row is not None else None
        return int(value) if value is not None else None
