# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Elena Viter
"""Hot/cold retention of the conversation index.

`ConversationRetention` moves `conv_messages` rows older than the hot window
into the cold tier (`conv_cold.ConversationColdArchive`), reads them back for
date-filtered requests, and deletes a scope of messages from both tiers.

Every step is driven by durable rows in `conv_archive_batches`, never by
process memory: a batch is written, then read back and verified, and only
then are its hot rows deleted in the same transaction that marks it pruned.
A run that stops anywhere resumes from the ledger on the next run.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import uuid
from collections import defaultdict
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple

from kdcube_ai_app.apps.chat.sdk.context.vector.conv_cold import (
    ConversationColdArchive,
    filter_records,
    row_to_record,
)

logger = logging.getLogger(__name__)


def _unguarded() -> Any:
    return nullcontext()

DEFAULT_HOT_DAYS = 14
ARCHIVE_BATCH_SIZE = 500

_ROW_COLUMNS = (
    "id, user_id, bundle_id, agent_id, conversation_id, message_id, role, text, hosted_uri, "
    "ts, ttl_days, user_type, tags, turn_id, anchors_text, embedding::text AS embedding"
)


def _utc_day(ts: datetime) -> date:
    stamp = ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone.utc).date()


def _as_utc(value: Any) -> datetime:
    stamp = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class MessageAgeWindow:
    """A fixed start (inclusive) and end (exclusive) for an app deletion."""

    start: datetime
    end: datetime

    def __post_init__(self) -> None:
        if self.start.utcoffset() is None or self.end.utcoffset() is None or self.start >= self.end:
            raise ValueError("the message age window needs two ordered, timezone-aware timestamps")
        object.__setattr__(self, "start", self.start.astimezone(timezone.utc))
        object.__setattr__(self, "end", self.end.astimezone(timezone.utc))

    def ledger_value(self) -> List[str]:
        return [self.start.isoformat(), self.end.isoformat()]

    @classmethod
    def from_ledger(cls, value: Sequence[str]) -> MessageAgeWindow:
        start, end = value
        return cls(datetime.fromisoformat(start), datetime.fromisoformat(end))


def _edge_dict(edge: Any) -> Dict[str, Any]:
    out = dict(edge)
    created = out.get("created_at")
    if hasattr(created, "isoformat"):
        out["created_at"] = created.isoformat()
    return out


_START_TAGS = frozenset({"conv.start", "artifact:turn.fingerprint.v1"})


def conversation_index_rows(batch_id: str, records: Sequence[Dict[str, Any]]) -> List[Tuple[Any, ...]]:
    """One `conv_archive_conversations` row per conversation scope in a batch."""

    groups: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}
    for record in records:
        key = (
            str(record.get("user_id") or ""),
            str(record.get("conversation_id") or ""),
            str(record.get("bundle_id") or ""),
            str(record.get("agent_id") or ""),
        )
        ts = _as_utc(record["ts"])
        ttl = record.get("ttl_days")
        expires = ts + timedelta(days=int(ttl)) if ttl is not None else None
        entry = groups.setdefault(key, {
            "rows": 0, "min_ts": ts, "max_ts": ts, "expires_at": expires,
            "start_min_ts": None, "start_last_ts": None, "start_last_text": None,
            "starts": [],
        })
        entry["rows"] += 1
        entry["min_ts"] = min(entry["min_ts"], ts)
        entry["max_ts"] = max(entry["max_ts"], ts)
        if expires is None or entry["expires_at"] is None:
            entry["expires_at"] = None
        else:
            entry["expires_at"] = max(entry["expires_at"], expires)
        if _START_TAGS.issubset(set(record.get("tags") or ())):
            # Each start keeps its own expiry: a scope can mix TTLs, and the
            # list must never show a start that has expired.
            entry["starts"].append((ts, expires, record.get("text")))
            if entry["start_min_ts"] is None or ts < entry["start_min_ts"]:
                entry["start_min_ts"] = ts
            if entry["start_last_ts"] is None or ts >= entry["start_last_ts"]:
                entry["start_last_ts"] = ts
                entry["start_last_text"] = record.get("text")
    rows = []
    for key, e in sorted(groups.items()):
        starts = sorted(e["starts"], key=lambda s: s[0])
        rows.append((
            batch_id, *key, e["rows"], e["min_ts"], e["max_ts"], e["expires_at"],
            e["start_min_ts"], e["start_last_ts"], e["start_last_text"],
            [s[0] for s in starts], [s[1] for s in starts], [s[2] for s in starts],
        ))
    return rows


class ConversationDeleteUnavailable(RuntimeError):
    """A deletion that cannot run now and changed nothing; it is safe to retry (HTTP 503)."""

    code = "conversation_delete_unavailable"
    retry_after_s = 5

    def __init__(self, message: str, *, code: Optional[str] = None) -> None:
        super().__init__(message)
        if code:
            self.code = code


class ConversationDeleteBusy(ConversationDeleteUnavailable):
    """The retention lock stayed held for the deletion's whole wait."""

    code = "conversation_delete_busy"


class ConversationDeleteIncomplete(RuntimeError):
    """A deletion that was recorded and started but did not finish (HTTP 202).

    Its ledger row stays open, so the conversation stays hidden and frozen,
    and the deletion is finished automatically (or by deleting again).
    """

    code = "conversation_delete_accepted"

    def __init__(self, deletion_id: str, message: str) -> None:
        super().__init__(message)
        self.deletion_id = deletion_id


DELETE_LOCK_WAIT_S = 30.0


def _strings(value: Any, depth: int = 0):
    """Every string in a JSON value, recursing into strings that hold JSON (a tool result's text)."""
    if depth > 32:
        return
    if isinstance(value, str):
        yield value
        text = value.strip()
        if text[:1] in ("{", "[") and len(text) < 2_000_000:
            try:
                inner = json.loads(text)
            except ValueError:
                return
            yield from _strings(inner, depth + 1)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item, depth + 1)


# The user-type folders earlier store versions wrote under `attachments/`.
_LEGACY_USER_TYPES = ("registered", "anonymous", "privileged", "paid")


def _attachment_objects(named: Sequence[str], listed: Sequence[Tuple[str, int]]) -> List[Tuple[str, str, Optional[int]]]:
    """Ledger rows for the attachments: the listed ones with their sizes, then the named ones not listed."""
    sizes: Dict[str, Optional[int]] = {str(key): int(size) for key, size in listed}
    for key in named:
        sizes.setdefault(str(key), None)
    return [("attachment", key, sizes[key]) for key in sorted(sizes)]


def _archive_objects(batch: Any) -> List[Tuple[str, str, Optional[int]]]:
    return [("archive", batch[field], None) for field in ("part_key", "manifest_key")]


class ConversationRetention:
    """Archive, read and delete across the hot index and the cold tier."""

    def __init__(self, *, pool: Any, schema: str, archive: ConversationColdArchive, store: Any = None):
        self._pool = pool
        self.schema = schema
        self.archive = archive
        self.store = store

    def _lock_key(self) -> int:
        return int.from_bytes(
            hashlib.sha256(f"kdcube.conv_retention:{self.schema}".encode()).digest()[:8], "big", signed=True
        )

    @asynccontextmanager
    async def _exclusive(self, *, wait_s: Optional[float] = None):
        """Hold this schema's retention lock: archive steps and deletions never interleave.

        A PostgreSQL session advisory lock, so it holds across processes.
        Archive runs take it once per batch and wait for it by polling
        `pg_try_advisory_lock`, holding no pool connection meanwhile. A
        deletion (`wait_s` set) queues for it in PostgreSQL with
        `pg_advisory_lock` under `lock_timeout`; a try fails while a request
        is queued, so a running archive yields to the deletion at its next
        batch boundary. A deletion therefore waits at most one batch, and
        raises `ConversationDeleteBusy` after `wait_s` seconds.

        Pool size: the holder keeps one connection for the lock's session and
        needs another for its work, so the pool needs at least 2 connections,
        plus one for each deletion queued meanwhile.
        """

        key = self._lock_key()
        if wait_s is not None and wait_s <= 0:
            # Only when free right now: background work never queues ahead of
            # a deletion a person is waiting for.
            async with self._pool.acquire() as con:
                if not await con.fetchval("SELECT pg_try_advisory_lock($1)", key):
                    raise ConversationDeleteBusy("the retention lock is held; try again later")
                try:
                    yield
                finally:
                    await con.fetchval("SELECT pg_advisory_unlock($1)", key)
            return
        if wait_s is not None:
            async with self._pool.acquire() as con:
                await con.fetchval("SELECT set_config('lock_timeout', $1, false)", f"{max(1, int(wait_s * 1000))}ms")
                try:
                    await con.fetchval("SELECT pg_advisory_lock($1)", key)
                except Exception as exc:
                    if getattr(exc, "sqlstate", None) == "55P03":  # lock_not_available
                        raise ConversationDeleteBusy(
                            f"an archive step or another deletion held the retention lock for {wait_s:g}s"
                        ) from exc
                    raise
                finally:
                    await con.execute("RESET lock_timeout")
                try:
                    yield
                finally:
                    await con.fetchval("SELECT pg_advisory_unlock($1)", key)
            return
        delay = 0.05
        while True:
            async with self._pool.acquire() as con:
                if await con.fetchval("SELECT pg_try_advisory_lock($1)", key):
                    try:
                        yield
                    finally:
                        await con.fetchval("SELECT pg_advisory_unlock($1)", key)
                    return
            await asyncio.sleep(delay)
            delay = min(delay * 2, 1.0)

    # ---------- archive ----------
    async def archive_before(
        self,
        cutoff: datetime,
        *,
        batch_size: int = ARCHIVE_BATCH_SIZE,
        max_batches: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Move every hot row with ts < cutoff to the cold tier.

        A resumed batch that fails its readback stays 'written' with its
        error recorded and is reported in "stuck_batches"; its hot rows stay
        hot and are left out of new batches, and the run goes on.
        Each batch is one step under the retention lock (see `_exclusive`):
        the lock is taken, one batch is selected, written, verified and
        pruned, and the lock is released, so a deletion waits at most one
        batch. A deletion between batches commits before the next selection,
        and one that finds a batch left written or verified settles it first.
        """

        summary: Dict[str, Any] = {"resumed": 0, "stuck": 0, "batches": 0, "rows": 0, "indexed": 0, "relaid": 0}
        summary["resumed"], summary["stuck_batches"] = await self._resume_unfinished(guard=self._exclusive)
        summary["stuck"] = len(summary["stuck_batches"])
        summary["indexed"] = await self._index_unindexed_batches(guard=self._exclusive)
        # Moving legacy parts counts toward the same budget as archiving.
        summary["relaid"] = await self._relayout_legacy_batches(limit=max_batches, guard=self._exclusive)
        while max_batches is None or summary["batches"] + summary["relaid"] < max_batches:
            async with self._exclusive():
                rows = await self._archive_next_batch(cutoff, batch_size)
            if not rows:
                break
            summary["batches"] += 1
            summary["rows"] += rows
        return summary

    def _not_stuck(self, alias: str) -> str:
        # rows of an unconfirmed (stuck) batch stay hot until it is resolved
        return (
            f"NOT EXISTS (SELECT 1 FROM {self.schema}.conv_archive_batches b "
            f"JOIN {self.schema}.conv_archive_conversations c ON c.batch_id = b.batch_id "
            f"WHERE b.state IN ('written', 'verified') "
            f"AND {alias}.id BETWEEN b.min_id AND b.max_id "
            f"AND ({alias}.ts AT TIME ZONE 'UTC')::date = b.day "
            f"AND c.user_id = {alias}.user_id AND c.conversation_id = {alias}.conversation_id)"
        )

    async def _archive_next_batch(self, cutoff: datetime, batch_size: int) -> int:
        """Archive one batch: up to batch_size rows of the oldest archivable row's user, conversation and UTC day.

        One part per user, conversation and UTC day: users and conversations
        have no bound, so a part never mixes them. Returns its row count (0
        when nothing is left to archive).
        """

        async with self._pool.acquire() as con:
            rows = await con.fetch(
                f"SELECT {_ROW_COLUMNS} FROM {self.schema}.conv_messages "
                f"WHERE ts < $1 AND {self._not_stuck('conv_messages')} "
                f"AND (user_id, conversation_id, (ts AT TIME ZONE 'UTC')::date) = ("
                f"SELECT m.user_id, m.conversation_id, (m.ts AT TIME ZONE 'UTC')::date "
                f"FROM {self.schema}.conv_messages m WHERE m.ts < $1 AND {self._not_stuck('m')} "
                f"ORDER BY m.ts, m.id LIMIT 1) "
                f"ORDER BY ts, id LIMIT $2",
                cutoff,
                max(1, int(batch_size)),
            )
            if not rows:
                return 0
            ids = [int(r["id"]) for r in rows]
            edges = await con.fetch(
                f"SELECT from_id, to_id, policy, created_at FROM {self.schema}.conv_artifact_edges "
                f"WHERE from_id = ANY($1::bigint[]) OR to_id = ANY($1::bigint[])",
                ids,
            )
        edges_by_id: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
        for edge in edges:
            as_dict = _edge_dict(edge)
            edges_by_id[int(edge["from_id"])].append(as_dict)
            if int(edge["to_id"]) != int(edge["from_id"]):
                edges_by_id[int(edge["to_id"])].append(as_dict)
        records = [row_to_record(dict(row), edges=edges_by_id.get(int(row["id"]), ())) for row in rows]
        await self._archive_batch(_utc_day(rows[0]["ts"]), records)
        return len(records)

    async def _archive_batch(self, day: date, records: Sequence[Dict[str, Any]]) -> None:
        ids = [int(r["id"]) for r in records]
        batch_id = f"{day:%Y%m%d}-{min(ids)}-{max(ids)}"
        manifest = await self.archive.write_batch(day=day, batch_id=batch_id, records=records)
        async with self._pool.acquire() as con:
            async with con.transaction():
                await con.execute(
                    f"""
                    INSERT INTO {self.schema}.conv_archive_batches
                        (batch_id, day, row_count, min_id, max_id, min_ts, max_ts, part_key, manifest_key, sha256, state)
                    VALUES ($1, $2, $3, $4, $5, $6::timestamptz, $7::timestamptz, $8, $9, $10, 'written')
                    ON CONFLICT (batch_id) DO UPDATE
                       SET sha256 = EXCLUDED.sha256, row_count = EXCLUDED.row_count,
                           state = 'written', error = NULL, updated_at = now()
                     WHERE {self.schema}.conv_archive_batches.state <> 'pruned'
                    """,
                    batch_id, day, len(ids), min(ids), max(ids),
                    datetime.fromisoformat(manifest["min_ts"]) if manifest.get("min_ts") else None,
                    datetime.fromisoformat(manifest["max_ts"]) if manifest.get("max_ts") else None,
                    manifest["part_key"], manifest["manifest_key"], manifest["sha256"],
                )
                await self._index_batch(con, batch_id, records)
        await self._verify_and_prune(manifest["manifest_key"], batch_id)

    async def _index_batch(self, con: Any, batch_id: str, records: Sequence[Dict[str, Any]]) -> None:
        """Record which conversations the batch holds (replacing any earlier rows for it)."""

        await con.execute(
            f"DELETE FROM {self.schema}.conv_archive_conversations WHERE batch_id = $1", batch_id
        )
        rows = conversation_index_rows(batch_id, records)
        if rows:
            await con.executemany(
                f"""
                INSERT INTO {self.schema}.conv_archive_conversations
                    (batch_id, user_id, conversation_id, bundle_id, agent_id, row_count, min_ts, max_ts,
                     expires_at, start_min_ts, start_last_ts, start_last_text,
                     start_ts_list, start_expires_list, start_text_list)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12,
                        $13::timestamptz[], $14::timestamptz[], $15::text[])
                """,
                rows,
            )

    async def _batch_state(self, batch_id: str) -> Tuple[Optional[str], Optional[str]]:
        async with self._pool.acquire() as con:
            row = await con.fetchrow(
                f"SELECT state, part_key FROM {self.schema}.conv_archive_batches WHERE batch_id = $1", batch_id
            )
        return (row["state"], row["part_key"]) if row else (None, None)

    async def _index_unindexed_batches(self, *, guard: Any = _unguarded) -> int:
        """Index live batches archived before the conversation index (or its per-start expiry) existed.

        Each batch is one `guard` step; one a deletion changed meanwhile is left alone.
        """

        async with self._pool.acquire() as con:
            pending = await con.fetch(
                f"""
                SELECT b.batch_id, b.day, b.manifest_key FROM {self.schema}.conv_archive_batches b
                 WHERE b.state = 'pruned'
                   AND NOT EXISTS (SELECT 1 FROM {self.schema}.conv_archive_conversations c
                                    WHERE c.batch_id = b.batch_id AND c.start_ts_list IS NOT NULL)
                 ORDER BY b.day, b.batch_id
                """
            )
        indexed = 0
        for row in pending:
            async with guard():
                if (await self._batch_state(row["batch_id"]))[0] != "pruned":
                    continue
                manifest = await self.archive.read_manifest(row["manifest_key"])
                records = await self.archive.read_part(manifest)
                async with self._pool.acquire() as con:
                    async with con.transaction():
                        await self._index_batch(con, row["batch_id"], records)
                indexed += 1
        return indexed

    async def _verify_and_prune(self, manifest_key: str, batch_id: str) -> None:
        manifest = await self.archive.read_manifest(manifest_key)
        try:
            await self.archive.verify_batch(manifest)
        except Exception as exc:
            async with self._pool.acquire() as con:
                await con.execute(
                    f"UPDATE {self.schema}.conv_archive_batches SET error = $2, updated_at = now() WHERE batch_id = $1",
                    batch_id, str(exc)[:500],
                )
            raise
        async with self._pool.acquire() as con:
            async with con.transaction():
                await con.execute(
                    f"UPDATE {self.schema}.conv_archive_batches SET state = 'verified', updated_at = now() "
                    f"WHERE batch_id = $1 AND state IN ('written', 'verified')",
                    batch_id,
                )
                await con.execute(
                    f"DELETE FROM {self.schema}.conv_messages WHERE id = ANY($1::bigint[])",
                    [int(i) for i in manifest["ids"]],
                )
                await con.execute(
                    f"UPDATE {self.schema}.conv_archive_batches SET state = 'pruned', updated_at = now() "
                    f"WHERE batch_id = $1",
                    batch_id,
                )

    async def _resume_unfinished(self, *, guard: Any = _unguarded) -> Tuple[int, List[str]]:
        """Finish batches left 'written'/'verified'; returns (finished, stuck batch ids).

        Each batch is isolated: one whose readback fails keeps its state, gets
        the error recorded on its ledger row, and does not stop the others.
        Nothing is deleted for it, so its rows stay hot. Each batch is one
        `guard` step; one a deletion settled meanwhile is skipped.
        """

        async with self._pool.acquire() as con:
            pending = await con.fetch(
                f"SELECT batch_id, day, manifest_key FROM {self.schema}.conv_archive_batches "
                f"WHERE state IN ('written', 'verified') ORDER BY day, batch_id"
            )
        stuck: List[str] = []
        finished = 0
        for row in pending:
            async with guard():
                if (await self._batch_state(row["batch_id"]))[0] not in ("written", "verified"):
                    continue
                try:
                    await self._verify_and_prune(row["manifest_key"], row["batch_id"])
                    finished += 1
                except Exception as exc:
                    logger.warning("[conversation-archive] stuck batch %s: %s", row["batch_id"], str(exc)[:200])
                    async with self._pool.acquire() as con:
                        await con.execute(
                            f"UPDATE {self.schema}.conv_archive_batches SET error = $2, updated_at = now() WHERE batch_id = $1",
                            row["batch_id"], str(exc)[:500],
                        )
                    stuck.append(str(row["batch_id"]))
        return finished, stuck

    async def watermark(self) -> Optional[datetime]:
        """The newest archived message time; reads older than it may need the cold tier."""

        async with self._pool.acquire() as con:
            return await con.fetchval(
                f"SELECT max(max_ts) FROM {self.schema}.conv_archive_batches WHERE state = 'pruned'"
            )

    # ---------- read ----------
    async def _pruned_batches(self, first_day: Optional[date] = None, last_day: Optional[date] = None) -> List[Any]:
        """The ledger's live cold batches, optionally within a day range.

        Reads and deletions follow the ledger, never a storage listing: a part
        left behind by an interrupted retirement or archive is not cold data.
        """

        args: List[Any] = []
        where = ["state = 'pruned'"]
        if first_day is not None:
            args.append(first_day)
            where.append(f"day >= ${len(args)}")
        if last_day is not None:
            args.append(last_day)
            where.append(f"day <= ${len(args)}")
        async with self._pool.acquire() as con:
            return await con.fetch(
                f"SELECT batch_id, day, part_key, manifest_key FROM {self.schema}.conv_archive_batches "
                f"WHERE {' AND '.join(where)} ORDER BY day, batch_id",
                *args,
            )

    async def fetch_cold(
        self,
        *,
        from_ts: Any,
        to_ts: Any = None,
        user_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
        bundle_id: Optional[str] = None,
        agent_id: Optional[str] = None,
        roles: Optional[Sequence[str]] = None,
        tags_all: Optional[Sequence[str]] = None,
        include_embedding: bool = False,
    ) -> List[Dict[str, Any]]:
        """Cold records in [from_ts, to_ts) for this scope, by time, without ranking."""

        mark = await self.watermark()
        if mark is None:
            return []
        start = _as_utc(from_ts)
        if start > mark:
            return []
        end = _as_utc(to_ts) if to_ts is not None else mark + timedelta(microseconds=1)
        records: List[Dict[str, Any]] = []
        for batch in await self._pruned_batches(_utc_day(start), _utc_day(min(end, mark))):
            manifest = await self.archive.read_manifest(batch["manifest_key"])
            for record in await self.archive.read_part(manifest):
                if start <= _as_utc(record["ts"]) < end:
                    records.append(record)
        records.sort(key=lambda r: (r["ts"], r["id"]))
        out = filter_records(
            records,
            user_id=user_id,
            conversation_id=conversation_id,
            bundle_id=bundle_id,
            agent_id=agent_id,
            roles=roles,
            tags_all=tags_all,
        )
        if not include_embedding:
            out = [{k: v for k, v in r.items() if k != "embedding"} for r in out]
        for record in out:
            record["storage"] = "cold"
        return out

    async def list_archived_conversations(
        self,
        *,
        user_id: str,
        from_ts: Any,
        bundle_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """The user's archived conversations from the conversation index; reads no part.

        Like the hot list, a conversation start counts only inside the read's
        rolling window (`from_ts`) and while its own TTL lasts.
        """

        args: List[Any] = [user_id, _as_utc(from_ts)]
        where = [
            "b.state = 'pruned'",
            "c.user_id = $1",
            "c.max_ts >= $2",
            "(c.expires_at IS NULL OR c.expires_at >= now())",
        ]
        if bundle_id:
            args.append(bundle_id)
            where.append(f"c.bundle_id = ${len(args)}")
        async with self._pool.acquire() as con:
            rows = await con.fetch(
                f"""
                SELECT c.conversation_id,
                       max(c.max_ts) AS last_activity_at,
                       min(s.ts) FILTER (WHERE s.ts >= $2 AND (s.expires IS NULL OR s.expires >= now()))
                           AS started_at,
                       (array_agg(s.text ORDER BY s.ts DESC)
                           FILTER (WHERE s.ts >= $2 AND (s.expires IS NULL OR s.expires >= now())))[1]
                           AS conv_start_text
                  FROM {self.schema}.conv_archive_conversations c
                  JOIN {self.schema}.conv_archive_batches b ON b.batch_id = c.batch_id
                  LEFT JOIN LATERAL unnest(c.start_ts_list, c.start_expires_list, c.start_text_list)
                         AS s(ts, expires, text) ON TRUE
                 WHERE {' AND '.join(where)}
                 GROUP BY c.conversation_id
                """,
                *args,
            )
        return [dict(r) for r in rows]

    async def fetch_cold_conversation(
        self,
        *,
        user_id: str,
        conversation_id: str,
        from_ts: Any,
        bundle_id: Optional[str] = None,
        bundle_ids: Optional[Sequence[str]] = None,
        agent_id: Optional[str] = None,
        roles: Optional[Sequence[str]] = None,
        include_embedding: bool = False,
    ) -> List[Dict[str, Any]]:
        """One conversation's cold records since from_ts, oldest first; reads only the parts that hold it."""

        start = _as_utc(from_ts)
        args: List[Any] = [user_id, conversation_id, start]
        where = ["b.state = 'pruned'", "c.user_id = $1", "c.conversation_id = $2", "c.max_ts >= $3"]
        if bundle_id:
            args.append(bundle_id)
            where.append(f"c.bundle_id = ${len(args)}")
        elif bundle_ids is not None:
            args.append([str(v).strip() for v in bundle_ids if str(v).strip()])
            where.append(f"c.bundle_id = ANY(${len(args)}::text[])")
        if agent_id:
            args.append(agent_id)
            where.append(f"c.agent_id = ${len(args)}")
        async with self._pool.acquire() as con:
            batches = await con.fetch(
                f"""
                SELECT DISTINCT b.batch_id, b.day, b.manifest_key
                  FROM {self.schema}.conv_archive_conversations c
                  JOIN {self.schema}.conv_archive_batches b ON b.batch_id = c.batch_id
                 WHERE {' AND '.join(where)}
                 ORDER BY b.day, b.batch_id
                """,
                *args,
            )
        allowed = None
        if not bundle_id and bundle_ids is not None:
            allowed = {str(v).strip() for v in bundle_ids if str(v).strip()}
        records: List[Dict[str, Any]] = []
        for batch in batches:
            manifest = await self.archive.read_manifest(batch["manifest_key"])
            for record in await self.archive.read_part(manifest):
                if _as_utc(record["ts"]) < start:
                    continue
                if allowed is not None and record.get("bundle_id") not in allowed:
                    continue
                records.append(record)
        records.sort(key=lambda r: (r["ts"], r["id"]))
        out = filter_records(
            records,
            user_id=user_id,
            conversation_id=conversation_id,
            bundle_id=bundle_id or None,
            agent_id=agent_id or None,
            roles=roles,
        )
        if not include_embedding:
            out = [{k: v for k, v in r.items() if k != "embedding"} for r in out]
        for record in out:
            record["storage"] = "cold"
        return out

    # ---------- delete ----------
    async def plan_app_message_expiry(
        self, *, bundle_id: str, cutoff: datetime, max_days: int,
    ) -> Tuple[Optional[MessageAgeWindow], List[Tuple[str, str]], Dict[str, int]]:
        """Return the oldest eligible UTC window, its conversations and counts of deferred conversations."""
        if not bundle_id or not bundle_id.strip() or cutoff.utcoffset() is None or valid_hot_days(max_days) is None:
            raise ValueError("message expiry needs one app, a timezone-aware cutoff and a positive day limit")
        async with self._pool.acquire() as con:
            candidates = await con.fetch(
                f"""
                WITH pending AS (
                    SELECT scope->>'user_id' AS user_id, scope->>'conversation_id' AS conversation_id,
                           bool_or(scope ? 'age_window' AND scope->>'bundle_id' = $1) AS this_app,
                           min(created_at) AS first_at
                      FROM {self.schema}.conv_archive_deletions
                     WHERE state IN ('started', 'failed')
                     GROUP BY 1, 2
                ), deferred AS (
                    SELECT count(*) AS conversations,
                           count(*) FILTER (WHERE d.first_at <= now() - interval '24 hours') AS overdue
                      FROM pending d
                     WHERE d.this_app OR EXISTS (
                        SELECT 1 FROM {self.schema}.conv_messages m
                         WHERE m.user_id = d.user_id AND m.conversation_id = d.conversation_id
                           AND m.bundle_id = $1 AND m.ts < $2
                     ) OR EXISTS (
                        SELECT 1 FROM {self.schema}.conv_archive_conversations c
                          JOIN {self.schema}.conv_archive_batches b USING (batch_id)
                         WHERE c.user_id = d.user_id AND c.conversation_id = d.conversation_id
                           AND c.bundle_id = $1 AND c.min_ts < $2 AND b.state = 'pruned'
                     )
                ), oldest AS (
                    SELECT LEAST(
                        (SELECT m.ts FROM {self.schema}.conv_messages m
                          WHERE m.bundle_id = $1 AND m.ts < $2 AND NOT EXISTS (
                                SELECT 1 FROM pending d
                                 WHERE d.user_id = m.user_id AND d.conversation_id = m.conversation_id)
                          ORDER BY m.ts LIMIT 1),
                        (SELECT c.min_ts FROM {self.schema}.conv_archive_conversations c
                          JOIN {self.schema}.conv_archive_batches b USING (batch_id)
                         WHERE c.bundle_id = $1 AND c.min_ts < $2 AND b.state = 'pruned'
                           AND NOT EXISTS (SELECT 1 FROM pending d
                                            WHERE d.user_id = c.user_id AND d.conversation_id = c.conversation_id)
                         ORDER BY c.min_ts LIMIT 1)
                    ) AS ts
                ), bounds AS (
                    SELECT date_trunc('day', ts, 'UTC') AS starts_at,
                           LEAST($2, date_trunc('day', ts, 'UTC') + $3::int * interval '24 hours') AS ends_at
                      FROM oldest WHERE ts IS NOT NULL
                ), candidates AS (
                    SELECT m.user_id, m.conversation_id, w.starts_at, w.ends_at
                      FROM bounds w JOIN {self.schema}.conv_messages m
                        ON m.ts >= w.starts_at AND m.ts < w.ends_at
                     WHERE m.bundle_id = $1
                    UNION
                    SELECT c.user_id, c.conversation_id, w.starts_at, w.ends_at
                      FROM bounds w JOIN {self.schema}.conv_archive_conversations c
                        ON c.max_ts >= w.starts_at AND c.min_ts < w.ends_at
                      JOIN {self.schema}.conv_archive_batches b USING (batch_id)
                     WHERE c.bundle_id = $1 AND b.state = 'pruned'
                )
                SELECT c.*, deferred.conversations AS deferred, deferred.overdue
                  FROM deferred LEFT JOIN candidates c ON NOT EXISTS (
                       SELECT 1 FROM pending d WHERE d.user_id = c.user_id AND d.conversation_id = c.conversation_id)
                 ORDER BY c.user_id, c.conversation_id
                """,
                bundle_id, cutoff, max_days,
            )
        first = candidates[0]
        deferred = {"skipped_open_deletions": first["deferred"], "overdue_open_deletions": first["overdue"]}
        if first["starts_at"] is None:
            return None, [], deferred
        return (
            MessageAgeWindow(first["starts_at"], first["ends_at"]),
            [(row["user_id"], row["conversation_id"]) for row in candidates],
            deferred,
        )

    async def count_app_message_expiry(
        self, *, bundle_id: str, cutoff: datetime, max_days: int,
    ) -> Dict[str, int]:
        """Read the same bounded scope as the live job without changing storage or ledgers."""
        counts = {"hot_rows": 0, "cold_rows": 0, "body_objects": 0}
        async with self._exclusive(wait_s=0):
            window, candidates, deferred = await self.plan_app_message_expiry(
                bundle_id=bundle_id, cutoff=cutoff, max_days=max_days,
            )
            counts.update(deferred)
            if window is None:
                return counts
            for user_id, conversation_id in candidates:
                async with self._pool.acquire() as con:
                    hot = await con.fetch(
                        f"""
                        SELECT hosted_uri FROM {self.schema}.conv_messages
                         WHERE user_id = $1 AND conversation_id = $2 AND bundle_id = $3
                           AND ts >= $4 AND ts < $5
                        """,
                        user_id, conversation_id, bundle_id, window.start, window.end,
                    )
                plan, uris = await self._cold_matches(
                    user_id=user_id, conversation_id=conversation_id, bundle_id=bundle_id,
                    tags=(), age_window=window,
                )
                uris.update(row["hosted_uri"] for row in hot if row["hosted_uri"])
                counts["hot_rows"] += len(hot)
                counts["cold_rows"] += sum(len(entry["matching_ids"]) for entry in plan)
                counts["body_objects"] += len(await self._age_body_objects(
                    uris, plan, user_id=user_id, conversation_id=conversation_id,
                    bundle_id=bundle_id, window=window,
                ))
        return counts

    async def delete_messages(
        self,
        *,
        actor: str,
        user_id: str,
        conversation_id: str,
        bundle_id: Optional[str] = None,
        bundle_ids: Optional[Sequence[str]] = None,
        tags_all: Optional[Sequence[str]] = None,
        age_window: Optional[MessageAgeWindow] = None,
        reason: str = "",
        lock_wait_s: float = DELETE_LOCK_WAIT_S,
        storage_owner: Optional[str] = None,
        sweep: Optional[Callable[[], Awaitable[Dict[str, int]]]] = None,
        skip_open_deletion: bool = False,
    ) -> Dict[str, Any]:
        """Delete a scope of messages from the hot index, the cold tier, their bodies and attachments.

        The deletion is recorded in `conv_archive_deletions` before anything
        is deleted (who, when, the scope), then marked `completed` with its
        counts, or `failed` with the error; a failed deletion can be run again.
        `bundle_ids` (used when `bundle_id` is not given) limits the scope to
        those bundles; an empty list matches nothing.
        An age window requires one app and removes only matching messages and
        their bodies. Attachments are also deleted if no message remains in
        either tier. A scheduled pass can skip a conversation with work
        already in the deletion ledger and leave it to the retry worker.

        Holds the retention lock, so no archive step interleaves; a running
        archive yields it at its next batch boundary. When the lock is not
        free within `lock_wait_s` seconds, raises `ConversationDeleteBusy`
        before anything is recorded or deleted. Batches of the conversation
        that an earlier run left unfinished are finished first, or retired
        when their readback fails (all their rows are still hot), so the next
        run cannot bring the deleted rows back.

        Every stored object it removes (a message body, an attachment) is a row
        of `conv_archive_deletion_objects`, all planned before the first is
        deleted and then marked `deleted` or `absent` one by one; the deletion
        is `completed` only when none is still `planned`. A run first finishes
        the planned objects an earlier unfinished deletion of the conversation
        left. The attachments are the keys the matching message records name,
        inside the conversation's attachment folder; an unfiltered deletion (no
        tags, no app) also lists that folder,
        `<project root>/attachments/<storage_owner>/<conversation_id>/`, and
        never anything wider. `storage_owner` is the folder's owner id
        (`ConversationStore._who_and_id`), the user id when not given.

        `sweep` removes what else is stored for the conversation. It runs
        last, only when the whole conversation is deleted, and before the
        deletion is marked `completed`: when it fails, the deletion stays open
        and is run again like any other. Its answer is returned as `swept`.
        """

        if not actor or not user_id or not conversation_id:
            raise ValueError("delete_messages needs actor, user_id and conversation_id")
        if age_window is not None and (not bundle_id or not bundle_id.strip() or bundle_ids is not None or tags_all):
            raise ValueError("an age deletion needs exactly one app and an age window")
        if age_window is not None and self.store is None:
            raise ConversationDeleteUnavailable("message body storage is unavailable; no age deletion was started")
        async with self._exclusive(wait_s=lock_wait_s):
            if skip_open_deletion:
                async with self._pool.acquire() as con:
                    pending = await con.fetchval(
                        f"""
                        SELECT 1 FROM {self.schema}.conv_archive_deletions
                         WHERE state IN ('started', 'failed') AND scope->>'user_id' = $1
                           AND scope->>'conversation_id' = $2 LIMIT 1
                        """,
                        user_id, conversation_id,
                    )
                if pending:
                    return {"skipped_open_deletion": True}
            return await self._delete_messages_locked(
                actor=actor, user_id=user_id, conversation_id=conversation_id, bundle_id=bundle_id,
                bundle_ids=bundle_ids, tags_all=tags_all, reason=reason, storage_owner=storage_owner,
                sweep=sweep, age_window=age_window,
            )

    async def _delete_messages_locked(
        self,
        *,
        actor: str,
        user_id: str,
        conversation_id: str,
        bundle_id: Optional[str] = None,
        bundle_ids: Optional[Sequence[str]] = None,
        tags_all: Optional[Sequence[str]] = None,
        age_window: Optional[MessageAgeWindow] = None,
        reason: str = "",
        storage_owner: Optional[str] = None,
        sweep: Optional[Callable[[], Awaitable[Dict[str, int]]]] = None,
    ) -> Dict[str, Any]:
        tags = [str(t) for t in (tags_all or ()) if str(t)]
        bundles = None if bundle_id or bundle_ids is None else sorted({str(b).strip() for b in bundle_ids if str(b).strip()})
        deletion_id = f"del_{uuid.uuid4().hex}"
        scope = {"user_id": user_id, "conversation_id": conversation_id, "bundle_id": bundle_id, "tags_all": tags}
        if bundles is not None:
            scope["bundle_ids"] = bundles
        if age_window is not None:
            scope["age_window"] = age_window.ledger_value()
            # Older workers see an empty whole-conversation scope and skip it.
            scope["bundle_ids"] = []
        if storage_owner and storage_owner != user_id:
            scope["storage_owner"] = storage_owner
        folders = self._attachment_folders(storage_owner or user_id, conversation_id)
        unfiltered = age_window is None and not tags and not bundle_id and bundles is None
        async with self._pool.acquire() as con:
            await con.execute(
                f"""
                INSERT INTO {self.schema}.conv_archive_deletions (deletion_id, actor, reason, scope, state)
                VALUES ($1, $2, $3, ($4::text)::jsonb, 'started')
                """,
                # Through text: a pool with a jsonb codec (the platform's)
                # would otherwise encode this JSON again and store a string.
                deletion_id, actor, reason or None, json.dumps(scope),
            )
        counts = {"hot_rows": 0, "body_objects": 0, "cold_rows": 0}
        attachments = 0
        swept: Dict[str, int] = {}
        settled = {"finished": 0, "retired": 0}
        try:
            settled = await self._settle_unfinished(
                deletion_id, user_id=user_id, conversation_id=conversation_id, track_files=age_window is not None,
            )
            # What an earlier run planned and did not finish, under that run's id.
            resumed = await self._finish_earlier_objects(
                deletion_id, user_id=user_id, conversation_id=conversation_id,
                bundle_id=bundle_id, age_window=age_window,
            )
            args: List[Any] = [user_id, conversation_id]
            where = ["user_id = $1", "conversation_id = $2"]
            if bundle_id:
                args.append(bundle_id)
                where.append(f"bundle_id = ${len(args)}")
            elif bundles is not None:
                args.append(bundles)
                where.append(f"bundle_id = ANY(${len(args)}::text[])")
            if tags:
                args.append(tags)
                where.append(f"tags @> ${len(args)}::text[]")
            if age_window is not None:
                args.extend((age_window.start, age_window.end))
                where.extend((f"ts >= ${len(args) - 1}", f"ts < ${len(args)}"))
            scope_sql = " AND ".join(where)
            # An app filter that leaves nothing of the conversation outside it
            # deletes the whole conversation: its folders are listed too, so
            # the caller's sweep of what is left finds no attachment unrecorded.
            if age_window is None and not unfiltered and not tags:
                unfiltered = not await self._messages_outside_apps(
                    user_id=user_id, conversation_id=conversation_id,
                    apps=[bundle_id] if bundle_id else list(bundles or []),
                )
            # Bodies first: while their records exist, a failed deletion can
            # be run again and still find every body it has not removed.
            async with self._pool.acquire() as con:
                hot = await con.fetch(
                    f"SELECT hosted_uri FROM {self.schema}.conv_messages WHERE {scope_sql}", *args
                )
            cold_plan, cold_uris = await self._cold_matches(
                user_id=user_id, conversation_id=conversation_id, bundle_id=bundle_id, tags=tags,
                bundles=bundles, age_window=age_window,
            )
            uris = {r["hosted_uri"] for r in hot if r["hosted_uri"]} | cold_uris
            named = await self._named_attachments(uris, folders) if age_window is None else []
            listed = await self._list_attachments(folders) if unfiltered else []
            bodies = self._body_objects(uris) if age_window is None else await self._age_body_objects(
                uris, cold_plan, user_id=user_id, conversation_id=conversation_id,
                bundle_id=bundle_id, window=age_window,
            )
            await self._plan_objects(deletion_id, bodies + _attachment_objects(named, listed))
            done = await self._delete_planned(deletion_id)
            counts["body_objects"], attachments = done["body"], done["attachment"]
            async with self._pool.acquire() as con:
                deleted = await con.fetch(
                    f"DELETE FROM {self.schema}.conv_messages WHERE {scope_sql} RETURNING id", *args
                )
            counts["hot_rows"] = len(deleted)
            for _attempt in range(_COLD_DELETION_ATTEMPTS):
                try:
                    if age_window is None:
                        counts["cold_rows"] += await self._apply_cold_deletion(cold_plan)
                    else:
                        counts["cold_rows"] += await self._apply_cold_deletion(cold_plan, deletion_id=deletion_id)
                    break
                except _BatchChanged as changed:
                    # Another run rewrote a part this deletion planned on (an
                    # archive run moving a legacy part): plan again from the ledger.
                    counts["cold_rows"] += changed.removed
                    cold_plan, more_uris = await self._cold_matches(
                        user_id=user_id, conversation_id=conversation_id, bundle_id=bundle_id, tags=tags,
                        bundles=bundles, age_window=age_window,
                    )
                    more_uris -= uris
                    more_named = await self._named_attachments(more_uris, folders) if age_window is None else []
                    more_bodies = self._body_objects(more_uris) if age_window is None else await self._age_body_objects(
                        more_uris, cold_plan, user_id=user_id, conversation_id=conversation_id,
                        bundle_id=bundle_id, window=age_window,
                    )
                    await self._plan_objects(deletion_id, more_bodies + _attachment_objects(more_named, []))
                    done = await self._delete_planned(deletion_id)
                    counts["body_objects"] += done["body"]
                    attachments += done["attachment"]
                    uris |= more_uris
            else:
                raise RuntimeError("the cold tier kept changing during the deletion; run it again")
            if age_window is not None:
                # The attachment folders belong to the whole conversation. Check
                # both tiers after the scoped delete, including when a retry has
                # no rows left to remove but the folder cleanup was interrupted.
                if (resumed or counts["hot_rows"] or counts["cold_rows"]) and not await self._messages_outside_apps(
                    user_id=user_id, conversation_id=conversation_id, apps=[],
                ):
                    listed = await self._list_attachments(folders)
                    if listed:
                        # The chat ingress writes state before it hosts a file,
                        # but the direct harness can host a file first. Look for
                        # both before recording any final attachments to delete.
                        recent = await self._has_recent_attachments(listed)
                        if not await self._messages_outside_apps(
                            user_id=user_id, conversation_id=conversation_id, apps=[],
                        ):
                            if recent:
                                # Nothing has been planned, so the file's turn
                                # can still be indexed before this scope retries.
                                raise RuntimeError("recent attachments are still waiting for a turn")
                            await self._plan_final_attachments(deletion_id, listed)
                attachments += (await self._delete_planned(deletion_id))["attachment"]
            left = await self._planned_left(deletion_id)
            if left:
                raise RuntimeError(f"{left} planned object(s) are not deleted yet; run the deletion again")
            if sweep is not None and unfiltered:
                swept = await sweep()
        except Exception as exc:
            await self._finish_deletion(deletion_id, "failed", counts, error=f"{type(exc).__name__}: {exc}")
            raise ConversationDeleteIncomplete(deletion_id, f"{type(exc).__name__}: {exc}") from exc
        await self._finish_deletion(deletion_id, "completed", counts)
        if not tags:
            await self._close_covered_deletions(deletion_id, user_id=user_id, conversation_id=conversation_id,
                                                bundle_id=bundle_id, bundles=bundles, age_window=age_window)
        return {"deletion_id": deletion_id, **counts, "attachment_objects": attachments,
                "whole_conversation": unfiltered, "unfinished_batches": settled, "swept": swept}

    async def _close_covered_deletions(self, deletion_id: str, *, user_id: str, conversation_id: str,
                                       bundle_id: Optional[str], bundles: Optional[List[str]],
                                       age_window: Optional[MessageAgeWindow] = None) -> int:
        """Mark earlier unfinished deletions of this conversation that this one covered as completed."""
        covered = None if (bundle_id is None and bundles is None) else ({bundle_id} if bundle_id else set(bundles))
        async with self._pool.acquire() as con:
            rows = await con.fetch(
                f"""
                SELECT deletion_id, scope FROM {self.schema}.conv_archive_deletions d
                 WHERE state IN ('started', 'failed') AND deletion_id <> $3
                   AND (scope->>'user_id') = $1 AND (scope->>'conversation_id') = $2
                   AND COALESCE(jsonb_array_length(scope->'tags_all'), 0) = 0
                   AND NOT EXISTS (SELECT 1 FROM {self.schema}.conv_archive_deletion_objects o
                                    WHERE o.deletion_id = d.deletion_id AND o.state = 'planned')
                """,
                user_id, conversation_id, deletion_id,
            )
            closed = []
            for row in rows:
                scope = row["scope"] if isinstance(row["scope"], dict) else json.loads(row["scope"])
                if "age_window" in scope:
                    if (age_window is not None and scope.get("bundle_id") == bundle_id
                            and scope["age_window"] == age_window.ledger_value()):
                        closed.append(row["deletion_id"])
                    continue
                if age_window is not None:
                    continue
                earlier = (None if not scope.get("bundle_id") and scope.get("bundle_ids") is None
                           else ({scope["bundle_id"]} if scope.get("bundle_id") else set(scope.get("bundle_ids") or ())))
                if covered is None or (earlier is not None and earlier <= covered):
                    closed.append(row["deletion_id"])
            if closed:
                await con.execute(
                    f"""
                    UPDATE {self.schema}.conv_archive_deletions
                       SET state = 'completed', completed_at = now(), error = $2
                     WHERE deletion_id = ANY($1::text[]) AND state IN ('started', 'failed')
                    """,
                    closed, f"finished by {deletion_id}",
                )
        return len(closed)

    async def unfinished_conversation_deletions(self, *, limit: int = 20) -> List[Dict[str, Any]]:
        """Conversations whose deletion did not finish, least recently tried first, with their latest scope.

        Every attempt records a row, so a conversation whose deletion keeps
        failing moves behind the others instead of taking the whole batch each
        run. ``attempts`` counts the unfinished runs recorded for it.
        A ``started`` row whose run is still going is listed too; finishing it
        takes the retention lock, which that run holds.
        """
        async with self._pool.acquire() as con:
            rows = await con.fetch(
                f"""
                SELECT DISTINCT ON (scope->>'user_id', scope->>'conversation_id',
                                    scope->'age_window', CASE WHEN scope ? 'age_window' THEN scope->>'bundle_id' END)
                       scope, created_at,
                       COUNT(*) OVER deletion_scope AS attempts,
                       MIN(created_at) OVER deletion_scope AS first_at
                  FROM {self.schema}.conv_archive_deletions
                 WHERE state IN ('started', 'failed')
                   AND COALESCE(jsonb_array_length(scope->'tags_all'), 0) = 0
                   AND (scope ? 'age_window' OR NOT (scope ? 'bundle_ids')
                        OR jsonb_array_length(scope->'bundle_ids') > 0)
                 WINDOW deletion_scope AS (PARTITION BY scope->>'user_id', scope->>'conversation_id',
                                            scope->'age_window',
                                            CASE WHEN scope ? 'age_window' THEN scope->>'bundle_id' END)
                 ORDER BY scope->>'user_id', scope->>'conversation_id', scope->'age_window',
                          CASE WHEN scope ? 'age_window' THEN scope->>'bundle_id' END, created_at DESC
                """,
            )
        out = []
        for row in rows:
            scope = row["scope"] if isinstance(row["scope"], dict) else json.loads(row["scope"])
            item = {"user_id": scope.get("user_id"), "conversation_id": scope.get("conversation_id"),
                    "bundle_id": scope.get("bundle_id"), "bundle_ids": scope.get("bundle_ids"),
                    "storage_owner": scope.get("storage_owner"), "attempts": int(row["attempts"]),
                    "first_at": row["first_at"], "last_at": row["created_at"]}
            if "age_window" in scope:
                item["age_window"] = MessageAgeWindow.from_ledger(scope["age_window"])
            out.append(item)
        out.sort(key=lambda item: (item["last_at"], item["first_at"]))
        return out[: max(1, int(limit))]

    async def _settle_unfinished(
        self, deletion_id: str, *, user_id: str, conversation_id: str, track_files: bool = False,
    ) -> Dict[str, int]:
        """Finish or retire the conversation's 'written'/'verified' batches before a deletion plans.

        A batch is finished (verified and pruned) when its readback passes, so
        the deletion's cold plan sees it. One whose readback fails is retired
        and its files removed: pruning only follows a verified readback, so
        every row it holds is still hot, and the deletion removes the scope's
        rows there; the rest are archived again by the next run. Its ledger
        row names the deletion. Nothing an unfinished batch holds can come back.
        Files that cannot be removed once the row is retired are logged as an
        error with the batch id and both keys, for an orphan sweep.
        """

        async with self._pool.acquire() as con:
            pending = await con.fetch(
                f"""
                SELECT b.batch_id, b.part_key, b.manifest_key FROM {self.schema}.conv_archive_batches b
                 WHERE b.state IN ('written', 'verified')
                   AND EXISTS (SELECT 1 FROM {self.schema}.conv_archive_conversations c
                                WHERE c.batch_id = b.batch_id AND c.user_id = $1 AND c.conversation_id = $2)
                 ORDER BY b.day, b.batch_id
                """,
                user_id, conversation_id,
            )
        settled = {"finished": 0, "retired": 0}
        for row in pending:
            try:
                await self._verify_and_prune(row["manifest_key"], row["batch_id"])
                settled["finished"] += 1
                continue
            except Exception as exc:
                error = f"retired by deletion {deletion_id}: {exc}"[:500]
            logger.warning("[conversation-archive] %s", error[:200])
            async with self._pool.acquire() as con:
                async with con.transaction():
                    retired = await con.fetchval(
                        f"UPDATE {self.schema}.conv_archive_batches SET state = 'retired', error = $2, updated_at = now() "
                        f"WHERE batch_id = $1 AND state IN ('written', 'verified') RETURNING batch_id",
                        row["batch_id"], error,
                    )
                    if retired is not None:
                        await con.execute(
                            f"DELETE FROM {self.schema}.conv_archive_conversations WHERE batch_id = $1", row["batch_id"]
                        )
                        if track_files:
                            await self._insert_planned_objects(con, deletion_id, _archive_objects(row))
            if retired is not None:
                settled["retired"] += 1
                if track_files:
                    continue
                try:
                    await self.archive.delete_batch(row["part_key"], row["manifest_key"])
                except Exception as exc:
                    # The ledger no longer names these files: only an orphan sweep finds them.
                    logger.error(
                        "[conversation-archive] retired batch %s (deletion %s) left its files: "
                        "part_key=%s manifest_key=%s: %s",
                        row["batch_id"], deletion_id, row["part_key"], row["manifest_key"], str(exc)[:200],
                    )
        return settled

    # ---------- the per-object ledger ----------
    def _attachment_folders(self, owner: str, conversation_id: str) -> List[str]:
        """The conversation's attachment folders, inside this project's storage root.

        The store writes `attachments/<owner>/<conversation>`; earlier versions
        wrote `attachments/<user type>/<owner>/<conversation>`, which the store
        still reads and `ConversationStore.delete_conversation` still sweeps.
        Every one is planned, so nothing is deleted without a ledger row.
        """
        for part in (owner, conversation_id):
            if not part or "/" in part or part in (".", ".."):
                raise ValueError(f"not a storage folder name: {part!r}")
        base = f"{self.archive.project_root}/attachments"
        return [f"{base}/{owner}/{conversation_id}"] + [
            f"{base}/{who}/{owner}/{conversation_id}" for who in _LEGACY_USER_TYPES
        ]

    async def _list_attachments(self, folders: Sequence[str]) -> List[Tuple[str, int]]:
        listed = []
        for folder in folders:
            listed.extend(await self.archive.backend.list_files_a(folder))
        return listed

    async def _has_recent_attachments(self, listed: Sequence[Tuple[str, int]]) -> bool:
        """Defer an empty conversation while a just-stored upload can still be indexed."""
        before = datetime.now(timezone.utc) - _ATTACHMENT_SETTLE_AGE
        for key, _ in listed:
            try:
                modified_at = await self.archive.backend.get_modified_time_utc_a(key)
            except FileNotFoundError:
                continue
            if modified_at >= before:
                return True
        return False

    def _body_objects(self, uris: Any) -> List[Tuple[str, str, Optional[int]]]:
        # Without the store no body can be deleted, so none is planned.
        if self.store is None:
            return []
        return [("body", str(uri), None) for uri in sorted(uris) if uri and uri != "index_only"]

    async def _age_body_objects(
        self, uris: set, plan: Sequence[Dict[str, Any]], *, user_id: str,
        conversation_id: str, bundle_id: str, window: MessageAgeWindow,
    ) -> List[Tuple[str, str, Optional[int]]]:
        """A retained record of this conversation can share an expired record's body."""
        selected = {uri for _, uri, _ in self._body_objects(uris)}
        if not selected:
            return []
        archive_ids = {entry["batch_id"] for entry in plan}
        for entry in plan:
            selected.difference_update(
                r.get("hosted_uri") for r in entry["records"] if int(r["id"]) not in entry["matching_ids"]
            )
        if not selected:
            return []
        async with self._pool.acquire() as con:
            hot_survivors = await con.fetch(
                f"""
                SELECT DISTINCT hosted_uri FROM {self.schema}.conv_messages
                 WHERE user_id = $1 AND conversation_id = $2 AND hosted_uri = ANY($3::text[])
                   AND (bundle_id IS DISTINCT FROM $4 OR ts < $5 OR ts >= $6)
                """,
                user_id, conversation_id, sorted(selected), bundle_id, window.start, window.end,
            )
            selected.difference_update(row["hosted_uri"] for row in hot_survivors)
            if not selected:
                return []
            # Cold parts are independently indexed by conversation. Exclude
            # parts already read above, and leave all other conversations out.
            cold_survivors = await con.fetch(
                f"""
                SELECT DISTINCT b.manifest_key
                  FROM {self.schema}.conv_archive_conversations c
                  JOIN {self.schema}.conv_archive_batches b USING (batch_id)
                 WHERE b.state = 'pruned' AND c.user_id = $1 AND c.conversation_id = $2
                   AND NOT (b.batch_id = ANY($3::text[]))
                """,
                user_id, conversation_id, sorted(archive_ids),
            )
        for batch in cold_survivors:
            manifest = await self.archive.read_manifest(batch["manifest_key"])
            records = await self.archive.read_part(manifest)
            selected.difference_update(record.get("hosted_uri") for record in records)
            if not selected:
                break
        return self._body_objects(selected)

    async def _named_attachments(self, uris: Any, folders: Sequence[str]) -> List[str]:
        """The attachment keys the message bodies at `uris` name, inside one of `folders`.

        No index row holds an attachment key: the turn log's body (and the
        timeline's) names each hosted file in its blocks, as `meta.key` /
        `meta.hosted_uri`, or inside a tool result's JSON text. So each body
        is read once, before anything is deleted, and every string in it that
        resolves to a key inside the conversation's folder is taken. A body
        already gone names nothing (an earlier run deleted it, and planned
        what it named); any other read failure stops the deletion unplanned.
        """
        read = getattr(self.store, "get_blob_bytes", None)
        if not callable(read):
            return []
        prefixes = tuple(folder.rstrip("/") + "/" for folder in folders)
        found: set = set()
        for uri in sorted(u for u in uris if u and u != "index_only"):
            try:
                raw = await read(uri)
            except FileNotFoundError:
                continue
            try:
                body = json.loads(raw)
            except (ValueError, UnicodeDecodeError):
                continue
            for value in _strings(body):
                key = self._storage_key(value)
                if key and key.startswith(prefixes):
                    found.add(key)
        return sorted(found)

    def _storage_key(self, value: str) -> Optional[str]:
        """The storage key a string names (a key, a file:// or s3:// URI), or None."""
        text = value.strip()
        if not text or len(text) > 4096 or "/attachments/" not in text:
            return None
        to_rel = getattr(self.store, "_rel_from_uri_or_path", None)
        try:
            key = to_rel(text) if callable(to_rel) else text
        except Exception:
            return None
        key = str(key).lstrip("/")
        return None if "/../" in f"/{key}/" else key

    async def _plan_objects(self, deletion_id: str, objects: Sequence[Tuple[str, str, Optional[int]]]) -> None:
        if not objects:
            return
        async with self._pool.acquire() as con:
            await self._insert_planned_objects(con, deletion_id, objects)

    async def _plan_final_attachments(self, deletion_id: str, listed: Sequence[Tuple[str, int]]) -> None:
        """Hold off new turns while the now-empty conversation has planned attachments."""
        if not listed:
            return
        async with self._pool.acquire() as con, con.transaction():
            await con.execute(
                f"UPDATE {self.schema}.conv_archive_deletions"
                " SET scope = jsonb_set(scope, '{age_attachment_cleanup}', 'true'::jsonb) WHERE deletion_id = $1",
                deletion_id,
            )
            await self._insert_planned_objects(con, deletion_id, _attachment_objects([], listed))

    async def _insert_planned_objects(
        self, con: Any, deletion_id: str, objects: Sequence[Tuple[str, str, Optional[int]]],
    ) -> None:
        await con.execute(
            f"""
            INSERT INTO {self.schema}.conv_archive_deletion_objects (deletion_id, kind, key, size)
            SELECT $1, o.kind, o.key, o.size
              FROM unnest($2::text[], $3::text[], $4::bigint[]) AS o(kind, key, size)
            ON CONFLICT (deletion_id, key) DO NOTHING
            """,
            deletion_id, [o[0] for o in objects], [o[1] for o in objects], [o[2] for o in objects],
        )

    async def _delete_planned(self, deletion_id: str) -> Dict[str, int]:
        """Delete each object still planned for `deletion_id`, marking it as it goes; counts what was deleted."""
        async with self._pool.acquire() as con:
            planned = await con.fetch(
                f"SELECT kind, key FROM {self.schema}.conv_archive_deletion_objects"
                f" WHERE deletion_id = $1 AND state = 'planned' ORDER BY key",
                deletion_id,
            )
        done = {"body": 0, "attachment": 0}
        for row in planned:
            kind, key = row["kind"], row["key"]
            if kind == "body":
                existed = bool(await self.store.delete_message(key)) if self.store is not None else None
            else:
                existed = await self.archive.backend.exists_a(key)
                if existed:
                    await self.archive.backend.delete_a(key)
            if existed is None:
                continue  # no store to delete it with: it stays planned and the deletion stays open
            async with self._pool.acquire() as con:
                await con.execute(
                    f"UPDATE {self.schema}.conv_archive_deletion_objects SET state = $3, at = now()"
                    f" WHERE deletion_id = $1 AND key = $2 AND state = 'planned'",
                    deletion_id, key, "deleted" if existed else "absent",
                )
            if existed and kind in done:
                done[kind] += 1
        return done

    async def _planned_left(self, deletion_id: str) -> int:
        async with self._pool.acquire() as con:
            return int(await con.fetchval(
                f"SELECT count(*) FROM {self.schema}.conv_archive_deletion_objects"
                f" WHERE deletion_id = $1 AND state = 'planned'",
                deletion_id,
            ) or 0)

    async def _finish_earlier_objects(
        self, deletion_id: str, *, user_id: str, conversation_id: str,
        bundle_id: Optional[str] = None, age_window: Optional[MessageAgeWindow] = None,
    ) -> bool:
        """Finish objects already planned for the scope, and say whether it was open before."""
        args = [user_id, conversation_id, deletion_id]
        if age_window is None:
            scope_sql = "NOT (d.scope ? 'age_window')"
        else:
            scope_sql = "d.scope->>'bundle_id' = $4 AND d.scope->'age_window' = ($5::text)::jsonb"
            args.extend((bundle_id, json.dumps(age_window.ledger_value())))
        async with self._pool.acquire() as con:
            earlier = await con.fetch(
                f"""
                SELECT d.deletion_id, EXISTS (
                    SELECT 1 FROM {self.schema}.conv_archive_deletion_objects o
                     WHERE o.deletion_id = d.deletion_id AND o.state = 'planned'
                ) AS planned
                  FROM {self.schema}.conv_archive_deletions d
                 WHERE d.state IN ('started', 'failed') AND d.deletion_id <> $3
                   AND (d.scope->>'user_id') = $1 AND (d.scope->>'conversation_id') = $2
                   AND {scope_sql}
                 ORDER BY d.deletion_id
                """,
                *args,
            )
        for row in earlier:
            if row["planned"]:
                await self._delete_planned(row["deletion_id"])
        return bool(earlier)

    async def _finish_deletion(self, deletion_id: str, state: str, counts: Dict[str, int], *, error: str = "") -> None:
        async with self._pool.acquire() as con:
            await con.execute(
                f"""
                UPDATE {self.schema}.conv_archive_deletions
                   SET state = $2, hot_rows = $3, body_objects = $4, cold_rows = $5,
                       error = $6, completed_at = now()
                 WHERE deletion_id = $1
                """,
                deletion_id, state, counts["hot_rows"], counts["body_objects"], counts["cold_rows"], error[:500] or None,
            )

    async def _messages_outside_apps(self, *, user_id: str, conversation_id: str, apps: Sequence[str]) -> bool:
        """Whether any hot row or archived record of the conversation belongs to none of `apps`.

        Read from the indexes only (the cold tier's conversation index carries
        the app id): no part is read. A row with no app id is outside.
        """
        async with self._pool.acquire() as con:
            hot = await con.fetchval(
                f"""
                SELECT 1 FROM {self.schema}.conv_messages
                 WHERE user_id = $1 AND conversation_id = $2
                   AND NOT (COALESCE(bundle_id, '') = ANY($3::text[]))
                 LIMIT 1
                """,
                user_id, conversation_id, list(apps),
            )
            if hot:
                return True
            cold = await con.fetchval(
                f"""
                SELECT 1 FROM {self.schema}.conv_archive_conversations c
                  JOIN {self.schema}.conv_archive_batches b ON b.batch_id = c.batch_id
                 WHERE b.state = 'pruned' AND c.user_id = $1 AND c.conversation_id = $2
                   AND NOT (COALESCE(c.bundle_id, '') = ANY($3::text[]))
                 LIMIT 1
                """,
                user_id, conversation_id, list(apps),
            )
        return bool(cold)

    async def _cold_matches(
        self,
        *,
        user_id: str,
        conversation_id: str,
        bundle_id: Optional[str],
        tags: Sequence[str],
        bundles: Optional[Sequence[str]] = None,
        age_window: Optional[MessageAgeWindow] = None,
    ) -> Tuple[List[Dict[str, Any]], set]:
        """The live cold batches holding matching records, and those records' body URIs."""

        plan: List[Dict[str, Any]] = []
        uris: set = set()
        # Only the batches the conversation index says hold this conversation:
        # never a scan of the whole cold tier.
        args: List[Any] = [user_id, conversation_id]
        where = ["b.state = 'pruned'", "c.user_id = $1", "c.conversation_id = $2"]
        if bundle_id:
            args.append(bundle_id)
            where.append(f"c.bundle_id = ${len(args)}")
        elif bundles is not None:
            args.append(list(bundles))
            where.append(f"c.bundle_id = ANY(${len(args)}::text[])")
        if age_window is not None:
            args.extend((age_window.start, age_window.end))
            where.extend((f"c.max_ts >= ${len(args) - 1}", f"c.min_ts < ${len(args)}"))
        async with self._pool.acquire() as con:
            batches = await con.fetch(
                f"""
                SELECT DISTINCT b.batch_id, b.day, b.part_key, b.manifest_key
                  FROM {self.schema}.conv_archive_conversations c
                  JOIN {self.schema}.conv_archive_batches b ON b.batch_id = c.batch_id
                 WHERE {' AND '.join(where)}
                 ORDER BY b.day, b.batch_id
                """,
                *args,
            )
        for batch in batches:
            day, batch_id = batch["day"], batch["batch_id"]
            manifest = await self.archive.read_manifest(batch["manifest_key"])
            records = await self.archive.read_part(manifest)
            matching = filter_records(
                records,
                user_id=user_id,
                conversation_id=conversation_id,
                bundle_id=bundle_id,
                tags_all=tags,
                now=datetime.min.replace(tzinfo=timezone.utc),
            )
            if bundles is not None:
                matching = [r for r in matching if r.get("bundle_id") in set(bundles)]
            if age_window is not None:
                matching = [r for r in matching if age_window.start <= _as_utc(r["ts"]) < age_window.end]
            if not matching:
                continue
            uris |= {r["hosted_uri"] for r in matching if r.get("hosted_uri")}
            plan.append({
                "day": day,
                "batch_id": batch_id,
                "part_key": batch["part_key"],
                "manifest_key": batch["manifest_key"],
                "records": records,
                "matching_ids": {int(r["id"]) for r in matching},
            })
        return plan, uris

    async def _relayout_legacy_batches(self, *, limit: Optional[int] = None, guard: Any = _unguarded) -> int:
        """Move parts written in the legacy day-only layout to the user/conversation layout.

        Each legacy part is read and verified, rewritten as one verified part
        per user and conversation, and retired in the same transaction that
        records the new parts; then its files are removed. A run that stops
        anywhere leaves the ledger consistent: the old part is live until the
        new ones are recorded. A part that a deletion or another run rewrote
        meanwhile is left to that run. At most `limit` parts move per call,
        each as one `guard` step. Returns how many legacy parts moved.
        """

        if limit is not None and limit <= 0:
            return 0
        async with self._pool.acquire() as con:
            legacy = await con.fetch(
                f"SELECT batch_id, day, part_key, manifest_key FROM {self.schema}.conv_archive_batches "
                f"WHERE state = 'pruned' AND part_key ~ '/conversation-cold/[0-9]{{4}}/[0-9]{{2}}/[0-9]{{2}}/[^/]+$' "
                f"ORDER BY day, batch_id" + ("" if limit is None else f" LIMIT {int(limit)}")
            )
        moved = 0
        for batch in legacy:
            async with guard():
                if await self._batch_state(batch["batch_id"]) != ("pruned", batch["part_key"]):
                    continue  # a deletion rewrote or retired it meanwhile
                manifest = await self.archive.read_manifest(batch["manifest_key"])
                records = await self.archive.read_part(manifest)
                try:
                    await self._apply_cold_deletion([{
                        "day": batch["day"],
                        "batch_id": batch["batch_id"],
                        "part_key": batch["part_key"],
                        "manifest_key": batch["manifest_key"],
                        "records": records,
                        "matching_ids": set(),
                    }])
                except _BatchChanged:
                    continue
                moved += 1
        return moved

    async def _apply_cold_deletion(
        self, plan: Sequence[Dict[str, Any]], *, deletion_id: Optional[str] = None,
    ) -> int:
        """Rewrite each planned batch without its matching records; returns how many were removed."""

        removed = 0
        for entry in plan:
            day, batch_id, matching_ids = entry["day"], entry["batch_id"], entry["matching_ids"]
            kept = [r for r in entry["records"] if int(r["id"]) not in matching_ids]
            written: List[Tuple[str, Dict[str, Any], List[Dict[str, Any]]]] = []
            try:
                await self._rewrite_cold_batch(
                    day, batch_id, kept, written,
                    archive_cleanup=(deletion_id, _archive_objects(entry)) if deletion_id else None,
                )
            except _BatchChanged:
                # Retired by another run since it was read: what this call
                # wrote is never recorded, so its files go too.
                for _new_id, new_manifest, _group in written:
                    await self.archive.delete_batch(new_manifest["part_key"], new_manifest["manifest_key"])
                raise _BatchChanged(removed)
            removed += len(matching_ids)
            # The ledger already says retired; removing the files is cleanup,
            # and a part left behind is never read (reads follow the ledger).
            if deletion_id is None:
                await self.archive.delete_batch(entry["part_key"], entry["manifest_key"])
        return removed

    async def _retire(self, con: Any, batch_id: str) -> None:
        """Retire a live batch, or raise `_BatchChanged` when another run already did."""

        retired = await con.fetchval(
            f"UPDATE {self.schema}.conv_archive_batches SET state = 'retired', updated_at = now() "
            f"WHERE batch_id = $1 AND state = 'pruned' RETURNING batch_id",
            batch_id,
        )
        if retired is None:
            raise _BatchChanged(0)
        await con.execute(f"DELETE FROM {self.schema}.conv_archive_conversations WHERE batch_id = $1", batch_id)

    async def _rewrite_cold_batch(
        self,
        day: date,
        batch_id: str,
        kept: Sequence[Dict[str, Any]],
        written: List[Tuple[str, Dict[str, Any], List[Dict[str, Any]]]],
        *,
        archive_cleanup: Optional[Tuple[str, Sequence[Tuple[str, str, Optional[int]]]]] = None,
    ) -> None:
        """Write `kept` as verified parts, then record them and retire `batch_id` in one transaction."""

        if kept:
            # What stays is rewritten one part per user and conversation,
            # so a legacy day part that mixed them moves to the new layout.
            kept_groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
            for record in kept:
                kept_groups[(str(record.get("user_id") or ""), str(record.get("conversation_id") or ""))].append(record)
            for scope in sorted(kept_groups):
                group = kept_groups[scope]
                new_id = f"{batch_id}-r{uuid.uuid4().hex[:8]}"
                new_manifest = await self.archive.write_batch(day=day, batch_id=new_id, records=group)
                await self.archive.verify_batch(new_manifest)
                written.append((new_id, new_manifest, group))
            async with self._pool.acquire() as con:
                async with con.transaction():
                    # Retire first: a batch another run already rewrote
                    # stops here, before anything stale is recorded.
                    await self._retire(con, batch_id)
                    if archive_cleanup:
                        await self._insert_planned_objects(con, *archive_cleanup)
                    for new_id, new_manifest, group in written:
                        ids = [int(r["id"]) for r in group]
                        await con.execute(
                            f"""
                            INSERT INTO {self.schema}.conv_archive_batches
                                (batch_id, day, row_count, min_id, max_id, min_ts, max_ts, part_key, manifest_key, sha256, state)
                            VALUES ($1, $2, $3, $4, $5, $6::timestamptz, $7::timestamptz, $8, $9, $10, 'pruned')
                            """,
                            new_id, day, len(ids), min(ids), max(ids),
                            datetime.fromisoformat(new_manifest["min_ts"]) if new_manifest.get("min_ts") else None,
                            datetime.fromisoformat(new_manifest["max_ts"]) if new_manifest.get("max_ts") else None,
                            new_manifest["part_key"], new_manifest["manifest_key"], new_manifest["sha256"],
                        )
                        await self._index_batch(con, new_id, group)
        else:
            async with self._pool.acquire() as con:
                async with con.transaction():
                    await self._retire(con, batch_id)
                    if archive_cleanup:
                        await self._insert_planned_objects(con, *archive_cleanup)


_COLD_DELETION_ATTEMPTS = 3
_ATTACHMENT_SETTLE_AGE = timedelta(minutes=10)


class _BatchChanged(Exception):
    """A cold batch was retired by another run between being read and rewritten."""

    def __init__(self, removed: int) -> None:
        super().__init__("cold batch changed")
        self.removed = removed


def _turn_key(record: Dict[str, Any]) -> Optional[str]:
    if record.get("turn_id"):
        return str(record["turn_id"])
    for tag in record.get("tags") or ():
        if str(tag).startswith("turn:"):
            return str(tag)[len("turn:"):]
    return None


def cold_turn_catalog(records: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Turn-catalog entries for cold records, the hot catalog's shape without ordinals.

    One entry per turn: its latest `kind:turn.log` artifact, with the turn's
    working summary, first user message and last assistant message as `about`.
    """

    by_turn: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for record in records:
        key = _turn_key(record)
        if key:
            by_turn[key].append(record)
    entries: List[Dict[str, Any]] = []
    for turn_id, items in by_turn.items():
        items = sorted(items, key=lambda r: (r["ts"], r["id"]))
        logs = [r for r in items if r.get("role") == "artifact" and "kind:turn.log" in (r.get("tags") or ())]
        if not logs:
            continue
        log = logs[-1]
        summaries = [r for r in items if r.get("role") == "assistant" and "kind:working.summary" in (r.get("tags") or ())]
        users = [r for r in items if r.get("role") == "user"]
        assistants = [
            r for r in items
            if r.get("role") == "assistant"
            and not ({"kind:working.summary", "chat:summary"} & set(r.get("tags") or ()))
        ]
        entry = {
            "ordinal": None,
            "total_turns": None,
            "id": log["id"],
            "message_id": log.get("message_id"),
            "role": log.get("role"),
            "text": log.get("text"),
            "hosted_uri": log.get("hosted_uri"),
            "ts": log.get("ts"),
            "tags": log.get("tags"),
            "turn_id": turn_id,
            "bundle_id": log.get("bundle_id"),
            "agent_id": log.get("agent_id"),
            "conversation_id": log.get("conversation_id"),
            "working_summary_text": summaries[-1]["text"] if summaries else None,
            "working_summary_ts": summaries[-1]["ts"] if summaries else None,
            "first_user_text": users[0]["text"] if users else None,
            "first_user_ts": users[0]["ts"] if users else None,
            "last_assistant_text": assistants[-1]["text"] if assistants else None,
            "last_assistant_ts": assistants[-1]["ts"] if assistants else None,
            "storage": "cold",
        }
        entries.append(entry)
    entries.sort(key=lambda e: (e["ts"], e["id"]))
    return entries


def valid_hot_days(value: Any) -> Optional[int]:
    """`value` as a hot window in days, or None when it is not a whole number >= 1."""

    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


def hot_cutoff(hot_days: int, *, now: Optional[datetime] = None) -> datetime:
    """The archive cutoff for a hot window of `hot_days` days."""

    moment = now or datetime.now(timezone.utc)
    return moment - timedelta(days=max(1, int(hot_days)))
