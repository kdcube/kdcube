# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from dataclasses import dataclass, replace
from typing import Any, Mapping

from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.actor_compaction import compact_card_actor
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.types import (
    DataBusMessage,
    DataBusResult,
    data_bus_group_name,
    data_bus_stream_key,
)

logger = logging.getLogger("kdcube.data_bus.stream")

DATA_BUS_AUTOCLAIM_IDLE_MS = max(1000, int(os.getenv("DATA_BUS_AUTOCLAIM_IDLE_MS", "60000") or "60000"))

# The DLQ has no consumer group: its count cap stays (a changed window is a policy decision). Results are kept by key
# (result_key below); for one release they are also appended to the results stream under this count cap, which the
# retention sweep also holds to a day.
DATA_BUS_RESULT_STREAM_MAXLEN = max(128, int(os.getenv("DATA_BUS_RESULT_STREAM_MAXLEN", "10000") or "10000"))
DATA_BUS_DLQ_STREAM_MAXLEN = max(128, int(os.getenv("DATA_BUS_DLQ_STREAM_MAXLEN", "10000") or "10000"))

# The DLQ policy (16 KB inline plus 7 days):
# a DLQ entry keeps the envelope (who, what, why) and at most this many UTF-8 bytes of each failed body, with the
# body's size and SHA-256; the count cap above stays. Measured before: 178 entries held 18 MB, p90 568 KB, max
# 761 KB, so the 10,000-entry cap alone allowed several GB. Both values are this fixed policy, not configuration:
# no environment knob reads them (a changed window is a new policy decision); tests pass constructor arguments.
DATA_BUS_DLQ_INLINE_BYTES = 16384
# DLQ entries older than this are removed (by stream ID, the server clock) after a DLQ write.
DATA_BUS_DLQ_RETENTION_SECONDS = 7 * 24 * 3600
DLQ_BODY_SCHEMA = "kdcube.data_bus.dlq_body.v1"

# Result data above this many UTF-8 bytes is stored once under its own key and the results-stream entry
# keeps a digest- and size-bound reference (live: p50 574 B, p90 158 KB). The body lives at least
# DATA_BUS_RESULT_BODY_TTL_SECONDS, and at least the polling caller's declared wait plus a margin, capped at a day.
DATA_BUS_RESULT_INLINE_BYTES = max(1024, int(os.getenv("DATA_BUS_RESULT_INLINE_BYTES", "16384") or "16384"))
DATA_BUS_RESULT_BODY_TTL_SECONDS = max(60, int(os.getenv("DATA_BUS_RESULT_BODY_TTL_SECONDS", "3600") or "3600"))
RESULT_BODY_WAIT_MARGIN_SECONDS = 300
RESULT_BODY_TTL_CAP_SECONDS = 86400
RESULT_BODY_SCHEMA = "kdcube.data_bus.result_body.v1"
# The longest wait a polling caller may declare: its body then lives past the deadline by the margin, within the cap
# (an inadmissible deadline is refused before acceptance, never silently outlived).
RESULT_WAIT_MAX_MS = (RESULT_BODY_TTL_CAP_SECONDS - RESULT_BODY_WAIT_MARGIN_SECONDS) * 1000


class DataBusResultWaitTooLong(ValueError):
    """A caller asked to wait longer than a result body is ever kept; refused before the message is published."""

    code = "data_bus_result_wait_too_long"


class DataBusResultBodyUnavailable(RuntimeError):
    """A result's stored body is missing or does not match its reference: the outcome is unknown, never empty.

    Retryable for reads; a mutation is not re-sent automatically because of it (its durable receipt, where the
    application keeps one, is the authority).
    """

    code = "data_bus_result_body_unavailable"
    outcome_unknown = True


def result_body_ttl_seconds(wait_ms: Any = None) -> int:
    """The body's lifetime: the default, or the caller's declared wait plus a margin, capped at one day."""
    ttl = DATA_BUS_RESULT_BODY_TTL_SECONDS
    try:
        wait_seconds = int(wait_ms) // 1000 if wait_ms is not None else 0
    except (TypeError, ValueError):
        wait_seconds = 0
    if wait_seconds > 0:
        ttl = max(ttl, wait_seconds + RESULT_BODY_WAIT_MARGIN_SECONDS)
    return min(ttl, RESULT_BODY_TTL_CAP_SECONDS)


def result_body_key(results_key: str, key_suffix: str) -> str:
    """The body key sits next to its own results stream: same tenant, project and bundle scope."""
    prefix = results_key[: -len(":results")] if results_key.endswith(":results") else results_key
    return f"{prefix}:result-body:{key_suffix}"


# A result is kept for exactly the caller that waits for it, and only while it can still read it: under its own key,
# for the caller's declared wait plus the margin, never less than RESULT_MIN_TTL_SECONDS, capped at a day. Nothing
# else reads a stored result (the chat UI and every other client get theirs over the session), so a result whose
# caller has stopped waiting has no reader left and Redis drops it by itself. Before, results went to a stream capped
# only by count (10,000 entries): a busy app filled it within hours and the stream then held its last 10,000
# results for good, read by nobody, and a caller scanning its newest entries could miss its own under load.
RESULT_MIN_TTL_SECONDS = 60


def result_key(results_key: str, message_id: str) -> str:
    """The one key a waiting caller reads its result from, in its results stream's tenant, project and app scope."""
    prefix = results_key[: -len(":results")] if results_key.endswith(":results") else results_key
    return f"{prefix}:result:{message_id}"


def result_ttl_seconds(wait_ms: Any = None) -> int:
    """How long a result stays readable: the caller's declared wait plus the margin, at least a minute, capped."""
    try:
        wait_seconds = max(0, int(wait_ms) // 1000) if wait_ms is not None else 0
    except (TypeError, ValueError):
        wait_seconds = 0
    return min(max(RESULT_MIN_TTL_SECONDS, wait_seconds + RESULT_BODY_WAIT_MARGIN_SECONDS), RESULT_BODY_TTL_CAP_SECONDS)

# The message stream is bounded by age, never by count on insert. A count cap (XADD MAXLEN) removed the
# oldest entries whether or not every consumer group had read and acknowledged them, so a pending message lost its
# body while still listed as pending; when the client lacked the argument the cap silently disappeared instead.
# An acknowledged message is finished and nothing reads it again, so by default it leaves the stream with its
# acknowledgement and Redis holds only what is in flight. A service descriptor may keep finished messages for a time
# (data_bus_message_retention_seconds); they are then removed by age, once every group has acknowledged them.
DATA_BUS_MESSAGE_RETENTION_SECONDS = max(0, int(os.getenv("DATA_BUS_MESSAGE_RETENTION_SECONDS", "0") or "0"))
# One trim removes at most this many entries (XTRIM ... LIMIT), so no single call blocks Redis for long.
DATA_BUS_TRIM_LIMIT = max(1, int(os.getenv("DATA_BUS_TRIM_LIMIT", "1000") or "1000"))
# A process trims one stream at most this often; the trim follows acknowledgements and appends, not a timer.
DATA_BUS_TRIM_INTERVAL_SECONDS = max(0.0, float(os.getenv("DATA_BUS_TRIM_INTERVAL_SECONDS", "5") or "5"))

def configured_message_retention_seconds() -> int:
    """The service's retention for acknowledged messages: the descriptor key
    ``platform.services.<svc>.service.data_bus_message_retention_seconds``, else the environment variable, else 0:
    a message leaves the stream when it is acknowledged."""
    try:
        from kdcube_ai_app.apps.chat.sdk.config import get_settings

        return max(0, int(get_settings().PLATFORM.SERVICE.DATA_BUS_MESSAGE_RETENTION_SECONDS))
    except Exception:
        logger.debug("[data_bus.retention] service settings unavailable; using the environment or default", exc_info=True)
        return DATA_BUS_MESSAGE_RETENTION_SECONDS


if os.getenv("DATA_BUS_STREAM_MAXLEN"):
    logger.warning("[data_bus.retention] DATA_BUS_STREAM_MAXLEN is no longer applied: the message stream is bounded "
                   "by DATA_BUS_MESSAGE_RETENTION_SECONDS over acknowledged entries, never by count")

# Atomic: the age boundary comes from the server clock and the group state is read in the same call, so no
# group can be created, read or acknowledged between the check and the trim.
#   KEYS[1]  stream
#   ARGV[1]  retention in milliseconds
#   ARGV[2]  per-call entry limit
# Every consumer group must have acknowledged an entry; a stream with no group is kept. The boundary is computed
# here on every Redis version: XTRIM's own ACKED option removed nothing with "~ ... LIMIT" on Redis 8.4.0
# (found in review), and LIMIT requires "~".
# Returns the number of entries removed, or -1 when the stream is kept because no group is known.
_TRIM_SCRIPT = """
local key = KEYS[1]
if redis.call('EXISTS', key) == 0 then return 0 end
local now = redis.call('TIME')
local age_ms = tonumber(now[1]) * 1000 + math.floor(tonumber(now[2]) / 1000) - tonumber(ARGV[1])
if age_ms <= 0 then return 0 end
local boundary = tostring(age_ms) .. '-0'
local limit = ARGV[2]
local groups = redis.call('XINFO', 'GROUPS', key)
if #groups == 0 then return -1 end
local function before(a, b)
  local ams, aseq = string.match(a, '^(%d+)-(%d+)$')
  local bms, bseq = string.match(b, '^(%d+)-(%d+)$')
  ams, aseq, bms, bseq = tonumber(ams), tonumber(aseq), tonumber(bms), tonumber(bseq)
  return ams < bms or (ams == bms and aseq < bseq)
end
for _, group in ipairs(groups) do
  local info = {}
  for i = 1, #group, 2 do info[group[i]] = group[i + 1] end
  local delivered = info['last-delivered-id']
  if type(delivered) ~= 'string' or not string.match(delivered, '^%d+-%d+$') then return -1 end
  -- Entries after last-delivered-id are unread by this group: keep them (and the last delivered one).
  if before(delivered, boundary) then boundary = delivered end
  if tonumber(info['pending'] or 0) > 0 then
    local summary = redis.call('XPENDING', key, info['name'])
    local oldest = summary[2]
    if type(oldest) ~= 'string' then return -1 end
    if before(oldest, boundary) then boundary = oldest end
  end
end
return redis.call('XTRIM', key, 'MINID', '~', boundary, 'LIMIT', limit)
"""

_LAST_TRIM: dict[tuple[int, str], float] = {}

# A live finding (532 consumers, all with 0 pending, in one group): every worker start registers a
# new consumer name (instance:pid:bundle) and nothing removed the old ones. A consumer with nothing pending whose
# idle time (since its last read ATTEMPT, so a live blocking reader stays near its block time) passes the threshold
# is deleted; one with pending entries never is. The check and the delete are one atomic script.
DATA_BUS_CONSUMER_IDLE_PRUNE_SECONDS = max(
    300, int(os.getenv("DATA_BUS_CONSUMER_IDLE_PRUNE_SECONDS", "3600") or "3600"))
DATA_BUS_CONSUMER_PRUNE_INTERVAL_SECONDS = max(
    0.0, float(os.getenv("DATA_BUS_CONSUMER_PRUNE_INTERVAL_SECONDS", "600") or "600"))
DATA_BUS_CONSUMER_PRUNE_LIMIT = max(1, int(os.getenv("DATA_BUS_CONSUMER_PRUNE_LIMIT", "100") or "100"))
_LAST_PRUNE: dict[tuple[int, str, str], float] = {}

#   KEYS[1] stream; ARGV[1] group; ARGV[2] minimum idle ms; ARGV[3] per-call limit; ARGV[4] consumer to keep.
# Returns the number of consumers deleted.
_PRUNE_SCRIPT = """
local key, group = KEYS[1], ARGV[1]
local min_idle, limit, keep = tonumber(ARGV[2]), tonumber(ARGV[3]), ARGV[4]
if redis.call('EXISTS', key) == 0 then return 0 end
local ok, consumers = pcall(redis.call, 'XINFO', 'CONSUMERS', key, group)
if not ok then return 0 end
local removed = 0
for _, consumer in ipairs(consumers) do
  if removed >= limit then break end
  local info = {}
  for i = 1, #consumer, 2 do info[consumer[i]] = consumer[i + 1] end
  local name, pending, idle = info['name'], tonumber(info['pending']), tonumber(info['idle'])
  if name and name ~= keep and pending == 0 and idle and idle >= min_idle then
    redis.call('XGROUP', 'DELCONSUMER', key, group, name)
    removed = removed + 1
  end
end
return removed
"""
# Groups this process has created or found, so publish checks a stream's group once, not on every message.
_GROUP_READY: set[tuple[int, str, str]] = set()


def _decode(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8")
    return str(value or "")


def _json_dump(value: Any) -> str:
    return json.dumps(value if value is not None else {}, ensure_ascii=False, sort_keys=True)


def _bounded_body(value: Any, limit: int) -> Any:
    """``value`` itself when its JSON fits ``limit`` bytes, else its size, digest and first ``limit`` bytes.

    The head is cut on a UTF-8 character boundary, so it is always valid text, never re-parsed as the body.
    """
    raw = value.encode("utf-8") if isinstance(value, str) else _json_dump(value).encode("utf-8")
    if len(raw) <= limit:
        return value
    return {
        "schema": DLQ_BODY_SCHEMA,
        "truncated": True,
        "bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "head": raw[:limit].decode("utf-8", errors="ignore"),
    }


def _json_load(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, bytes):
        value = value.decode("utf-8")
    if not isinstance(value, str):
        return value
    return json.loads(value)


# Keep a message this consumer is still processing owned by it. XAUTOCLAIM takes a pending entry whose idle
# time passed DATA_BUS_AUTOCLAIM_IDLE_MS, and nothing else resets that time while a handler runs, so a handler
# running past it could be taken and run a second time. One atomic call: only while the entry is still pending for
# this exact consumer, reset its idle time (XCLAIM to itself, JUSTID: the delivery count is not raised). An entry
# another consumer already took is never taken back. Returns 1 when kept, 0 when no longer ours.
_KEEP_CLAIM_SCRIPT = """
local pending = redis.call('XPENDING', KEYS[1], ARGV[1], ARGV[3], ARGV[3], 1)
if (not pending[1]) or pending[1][2] ~= ARGV[2] then
  return 0
end
redis.call('XCLAIM', KEYS[1], ARGV[1], ARGV[2], 0, ARGV[3], 'JUSTID')
return 1
"""

# Take back, with its fields, a message this consumer deferred (its application was not ready). One atomic call:
# only while the entry is still pending for this exact consumer. An entry another consumer already took
# (XAUTOCLAIM), or that was acknowledged, is left as it is and nothing is returned.
_RECLAIM_OWN_SCRIPT = """
local pending = redis.call('XPENDING', KEYS[1], ARGV[1], ARGV[3], ARGV[3], 1)
if (not pending[1]) or pending[1][2] ~= ARGV[2] then
  return false
end
return redis.call('XCLAIM', KEYS[1], ARGV[1], ARGV[2], 0, ARGV[3])
"""

# Acknowledge a message and remove it in one atomic call, so a finished message never stays behind and one whose
# acknowledgement failed is never lost. With a second group on the stream the entry stays for that group; trim()
# removes it once every group has acknowledged it.
#   KEYS[1] stream; ARGV[1] group; ARGV[2] entry ID. Returns the number of entries removed.
_ACK_AND_REMOVE_SCRIPT = """
redis.call('XACK', KEYS[1], ARGV[1], ARGV[2])
if #redis.call('XINFO', 'GROUPS', KEYS[1]) ~= 1 then return 0 end
return redis.call('XDEL', KEYS[1], ARGV[2])
"""

# Hand a message this consumer holds but will not finish back to its group, at once (a graceful process shutdown).
# One atomic call: only while the entry is still pending for this exact consumer, set its idle time to ARGV[4]
# (the autoclaim idle threshold), so the next XAUTOCLAIM by any consumer of the group takes it at once instead of
# after the threshold. JUSTID: the delivery count is not raised. An entry another consumer already took, or that
# was acknowledged, is left as it is. Returns 1 when released, 0 otherwise.
_RELEASE_OWN_SCRIPT = """
local pending = redis.call('XPENDING', KEYS[1], ARGV[1], ARGV[3], ARGV[3], 1)
if (not pending[1]) or pending[1][2] ~= ARGV[2] then
  return 0
end
redis.call('XCLAIM', KEYS[1], ARGV[1], ARGV[2], 0, ARGV[3], 'IDLE', ARGV[4], 'JUSTID')
return 1
"""


@dataclass(frozen=True)
class DataBusClaim:
    stream_key: str
    stream_id: str
    message: DataBusMessage
    fields: dict[str, Any]
    consumer_name: str


@dataclass(frozen=True)
class DataBusPublishResult:
    message_id: str
    stream_key: str
    stream_id: str


class RedisDataBusStream:
    def __init__(
        self,
        redis: Any,
        *,
        tenant: str,
        project: str,
        bundle_id: str,
        group_name: str | None = None,
        result_inline_bytes: int = DATA_BUS_RESULT_INLINE_BYTES,
        message_retention_seconds: int | None = None,
        result_stream_maxlen: int = DATA_BUS_RESULT_STREAM_MAXLEN,
        dlq_stream_maxlen: int = DATA_BUS_DLQ_STREAM_MAXLEN,
        dlq_inline_bytes: int = DATA_BUS_DLQ_INLINE_BYTES,
        dlq_retention_seconds: int = DATA_BUS_DLQ_RETENTION_SECONDS,
        trim_limit: int = DATA_BUS_TRIM_LIMIT,
        trim_interval_seconds: float = DATA_BUS_TRIM_INTERVAL_SECONDS,
        consumer_idle_prune_seconds: int = DATA_BUS_CONSUMER_IDLE_PRUNE_SECONDS,
        consumer_prune_interval_seconds: float = DATA_BUS_CONSUMER_PRUNE_INTERVAL_SECONDS,
        consumer_prune_limit: int = DATA_BUS_CONSUMER_PRUNE_LIMIT,
    ) -> None:
        self.redis = redis
        self.tenant = tenant
        self.project = project
        self.bundle_id = bundle_id
        self.group_name = group_name or data_bus_group_name(
            tenant=tenant,
            project=project,
            bundle_id=bundle_id,
        )
        if message_retention_seconds is None:
            message_retention_seconds = configured_message_retention_seconds()
        self.message_retention_ms = max(0, int(message_retention_seconds)) * 1000
        self.result_stream_maxlen = max(0, int(result_stream_maxlen or 0))
        self.result_inline_bytes = max(1, int(result_inline_bytes))
        self.dlq_stream_maxlen = max(0, int(dlq_stream_maxlen or 0))
        self.dlq_inline_bytes = max(1, int(dlq_inline_bytes))
        self.dlq_retention_ms = max(1, int(dlq_retention_seconds)) * 1000
        self.trim_limit = max(1, int(trim_limit))
        self.trim_interval_seconds = max(0.0, float(trim_interval_seconds))
        self.consumer_idle_prune_ms = max(1, int(consumer_idle_prune_seconds)) * 1000
        self.consumer_prune_interval_seconds = max(0.0, float(consumer_prune_interval_seconds))
        self.consumer_prune_limit = max(1, int(consumer_prune_limit))

    @property
    def messages_key(self) -> str:
        return data_bus_stream_key(
            tenant=self.tenant,
            project=self.project,
            bundle_id=self.bundle_id,
            kind="messages",
        )

    @property
    def results_key(self) -> str:
        return data_bus_stream_key(
            tenant=self.tenant,
            project=self.project,
            bundle_id=self.bundle_id,
            kind="results",
        )

    @property
    def dlq_key(self) -> str:
        return data_bus_stream_key(
            tenant=self.tenant,
            project=self.project,
            bundle_id=self.bundle_id,
            kind="dlq",
        )

    async def publish(self, message: DataBusMessage) -> DataBusPublishResult:
        # The handler group exists before the first entry, so retention always has a group that must read and
        # acknowledge it; a stream without a group is never trimmed.
        await self._ensure_group_once()
        # A Card-bound actor's Card-rebuilt copies are not stored (the worker re-reads the Card).
        if message.actor:
            message = replace(message, actor=compact_card_actor(message.actor))
        stream_id = await self._xadd(self.messages_key, {"json": message.to_json()})
        return DataBusPublishResult(
            message_id=message.message_id,
            stream_key=self.messages_key,
            stream_id=stream_id,
        )

    async def claim_next(
        self,
        *,
        consumer_name: str,
        count: int = 1,
        block_ms: int = 1000,
        autoclaim_idle_ms: int = DATA_BUS_AUTOCLAIM_IDLE_MS,
    ) -> DataBusClaim | None:
        await self._ensure_group_once()
        await self.prune_idle_consumers(keep=consumer_name)
        try:
            raw_items = await self._xreadgroup(
                consumer_name=consumer_name,
                count=count,
                block_ms=block_ms,
            )
            if not raw_items:
                raw_items = await self._xautoclaim(
                    consumer_name=consumer_name,
                    min_idle_ms=autoclaim_idle_ms,
                    count=count,
                )
        except Exception as exc:
            if "NOGROUP" not in str(exc):
                raise
            # Redis no longer has the stream or its group: make it again; the next claim reads from the start.
            logger.warning("[data_bus.claim] The consumer group is gone and is created again stream=%s",
                           self.messages_key)
            await self.ensure_group()
            return None
        if not raw_items:
            return None
        stream_id, fields = raw_items[0]
        return await self._claim_from_item(consumer_name, stream_id, fields)

    async def reclaim_own(self, *, consumer_name: str, stream_id: str) -> DataBusClaim | None:
        """Take back a message this consumer deferred, at once rather than after the autoclaim idle time.

        Returns the claim only while the entry is still pending for ``consumer_name``; None when it was taken by
        another consumer, acknowledged, or trimmed, or when the client has no scripts (the autoclaim sweep then
        stays the only path, as before).
        """
        evaluate = getattr(self.redis, "eval", None)
        if not callable(evaluate) or not str(stream_id or "").strip():
            return None
        response = await evaluate(_RECLAIM_OWN_SCRIPT, 1, self.messages_key, self.group_name, consumer_name,
                                  stream_id)
        items = self._flatten_script_claim(response)
        if not items:
            return None
        claimed_id, fields = items[0]
        return await self._claim_from_item(consumer_name, claimed_id, fields)

    async def release_own(self, *, consumer_name: str, stream_id: str,
                          idle_ms: int = DATA_BUS_AUTOCLAIM_IDLE_MS) -> bool:
        """Make a message this consumer holds but will not finish takeable by the group's next autoclaim at once.

        Used on a graceful process shutdown: the process forgets what it held, and its successor runs under another
        consumer name, so before this only the autoclaim sweep took the message again, after ``idle_ms``. True when
        released; False when it was taken by another consumer, acknowledged or trimmed, or when the client has no
        scripts (the sweep then stays the only path, as before).
        """
        evaluate = getattr(self.redis, "eval", None)
        if not callable(evaluate) or not str(stream_id or "").strip():
            return False
        released = await evaluate(_RELEASE_OWN_SCRIPT, 1, self.messages_key, self.group_name, consumer_name,
                                  stream_id, max(1, int(idle_ms or 1)))
        return bool(int(released or 0))

    async def _claim_from_item(
        self,
        consumer_name: str,
        stream_id: str,
        fields: Mapping[Any, Any],
    ) -> DataBusClaim | None:
        try:
            message = self.message_from_fields(fields)
        except Exception:
            logger.warning(
                "[data_bus.claim] Invalid Data Bus payload stream=%s id=%s",
                self.messages_key,
                stream_id,
                exc_info=True,
            )
            await self.write_dlq_raw(
                stream_id=stream_id,
                fields=fields,
                reason="invalid_payload",
            )
            await self.ack_stream_id(stream_id=stream_id)
            return None
        return DataBusClaim(
            stream_key=self.messages_key,
            stream_id=stream_id,
            message=message,
            fields=dict(fields or {}),
            consumer_name=consumer_name,
        )

    def message_from_fields(self, fields: Mapping[Any, Any]) -> DataBusMessage:
        data = {_decode(k): v for k, v in dict(fields or {}).items()}
        raw_json = data.get("json")
        if raw_json is None:
            raise ValueError("Data Bus stream record is missing json field")
        return DataBusMessage.from_json(raw_json)

    async def requeue(
        self,
        claim: DataBusClaim,
        *,
        reason: str,
        max_retries: int,
    ) -> bool:
        message = claim.message
        trace = dict(message.trace or {})
        retries = int(trace.get("retry_count") or 0) + 1
        if retries > max(0, int(max_retries or 0)):
            await self.write_dlq(
                message,
                reason=reason,
                details={"retry_count": retries, "source_stream_id": claim.stream_id},
            )
            await self.ack(claim)
            return False
        trace.update({
            "retry_count": retries,
            "retry_reason": reason,
            "source_stream_id": claim.stream_id,
        })
        retry_message = DataBusMessage(
            message_id=message.message_id,
            tenant=message.tenant,
            project=message.project,
            bundle_id=message.bundle_id,
            subject=message.subject,
            object_ref=message.object_ref,
            idempotency_key=message.idempotency_key,
            actor=dict(message.actor or {}),
            payload=dict(message.payload or {}),
            reply=dict(message.reply or {}) if message.reply is not None else None,
            trace=trace,
            created_at=message.created_at,
            schema=message.schema,
        )
        await self.publish(retry_message)
        await self.ack(claim)
        return True

    async def write_result(self, result: DataBusResult, *, stream_id: str | None = None, wait_ms: Any = None) -> str:
        """Store a result for a publisher that waits for it, and return the key it is stored under.

        ``publish_and_wait`` declares its wait in the message's trace. Without one the reply goes over the session and
        nothing reads a stored result, so none is stored and the key is empty. With one, the result is kept under
        ``result_key`` for ``result_ttl_seconds(wait_ms)`` and then expires. For one release it is also appended to
        the results stream (count cap, and the sweep's one-day age), for callers of the earlier version.
        """
        if wait_ms is None:
            return ""
        payload = result.to_dict()
        if stream_id:
            payload["source_stream_id"] = stream_id
        data = payload.get("data")
        if data:
            body = _json_dump(data).encode("utf-8")
            if len(body) > self.result_inline_bytes:
                digest = hashlib.sha256(body).hexdigest()
                key_suffix = f"{result.message_id}:{digest[:16]}"
                ttl = result_body_ttl_seconds(wait_ms)
                payload["data"] = {}
                try:
                    await self._keep_result_body(result_body_key(self.results_key, key_suffix), body, digest, ttl)
                except Exception:
                    # EMain D1 (00:47Z): never an unbounded inline bypass of the 16 KiB bound. The polling reader gets
                    # a named outcome-unknown; the socket reply still carries the data; nothing is re-sent. Counted
                    # by name in the log so a recurring Redis write problem is visible.
                    logger.warning("[data_bus.result] result_body_write_failed subject=%s bytes=%s",
                                   result.subject, len(body), exc_info=True)
                    payload["data_unavailable"] = {"schema": RESULT_BODY_SCHEMA, "reason": "result_body_write_failed",
                                                   "bytes": len(body)}
                else:
                    payload["data_ref"] = {"schema": RESULT_BODY_SCHEMA, "key_suffix": key_suffix,
                                           "sha256": digest, "bytes": len(body),
                                           "body_expires_at": int(time.time()) + ttl}
        key = result_key(self.results_key, result.message_id)
        entry = _json_dump(payload)
        await self.redis.set(key, entry, ex=result_ttl_seconds(wait_ms))
        # For one release, also append it to the results stream with its count cap: during a rolling deploy a caller
        # of the earlier version still polls that stream, and would time out on work a worker of this version handled.
        # Removed in the release after this one, with the stream fallback in DataBusPublisher._find_result.
        await self._xadd(self.results_key, {"json": entry}, maxlen=self.result_stream_maxlen)
        return key

    async def _keep_result_body(self, key: str, body: bytes, digest: str, ttl: int) -> None:
        """Store the body once; a replay verifies the stored bytes and never shortens their remaining lifetime."""
        if await self.redis.set(key, body, nx=True, ex=ttl):
            return
        stored = await self.redis.get(key)
        if isinstance(stored, str):
            stored = stored.encode("utf-8")
        if not isinstance(stored, bytes) or hashlib.sha256(stored).hexdigest() != digest:
            raise RuntimeError("an existing result body does not match its digest")
        remaining = await self.redis.ttl(key)
        if remaining is None or int(remaining) < ttl:
            await self.redis.expire(key, ttl)

    async def write_dlq(
        self,
        message: DataBusMessage,
        *,
        reason: str,
        details: Mapping[str, Any] | None = None,
    ) -> str:
        envelope = message.to_dict()
        # The envelope stays whole; the failed body and the details (an error text can be long) are bounded.
        envelope["payload"] = _bounded_body(envelope.get("payload"), self.dlq_inline_bytes)
        payload = {
            "schema": "kdcube.data_bus.dlq.v1",
            "reason": str(reason or "failed"),
            "details": _bounded_body(dict(details or {}), self.dlq_inline_bytes),
            "message": envelope,
        }
        return await self._write_dlq_entry(payload)

    async def write_dlq_raw(
        self,
        *,
        stream_id: str,
        fields: Mapping[Any, Any],
        reason: str,
    ) -> str:
        # An unreadable record is kept per field, each bounded the same way.
        safe_fields = {_decode(k): _bounded_body(_decode(v), self.dlq_inline_bytes)
                       for k, v in dict(fields or {}).items()}
        payload = {
            "schema": "kdcube.data_bus.dlq.v1",
            "reason": str(reason or "failed"),
            "stream_id": stream_id,
            "fields": safe_fields,
        }
        return await self._write_dlq_entry(payload)

    async def _write_dlq_entry(self, payload: Mapping[str, Any]) -> str:
        entry_id = await self._xadd(self.dlq_key, {"json": _json_dump(payload)}, maxlen=self.dlq_stream_maxlen)
        await self.trim_dlq()
        return entry_id

    async def trim_dlq(self, *, force: bool = False) -> int | None:
        """Remove DLQ entries older than the DLQ retention window.

        The DLQ has no consumer group, so age is the only rule: an EXACT XTRIM MINID <server now - window>. Not the
        approximate "~" form: that removes only whole stream nodes (100 entries by default), so a small DLQ, often a
        single node, would keep entries past the window (found in review). Exact needs no LIMIT (XTRIM
        allows LIMIT only with "~"); the DLQ is small, written rarely and count-capped, so one call stays short.
        Throttled like trim(); returns the number removed, or None when skipped or refused. Never fails the caller.
        """
        clock = time.monotonic()
        marker = (id(self.redis), self.dlq_key)
        if not force and clock - _LAST_TRIM.get(marker, float("-inf")) < self.trim_interval_seconds:
            return None
        _LAST_TRIM[marker] = clock
        try:
            seconds, micros = await self.redis.time()
            boundary_ms = int(seconds) * 1000 + int(micros) // 1000 - self.dlq_retention_ms
            if boundary_ms <= 0:
                return 0
            removed = await self.redis.xtrim(self.dlq_key, minid=f"{boundary_ms}-0", approximate=False)
        except Exception:
            logger.warning("[data_bus.retention] DLQ trim refused stream=%s", self.dlq_key, exc_info=True)
            return None
        return int(removed or 0)

    async def keep_claim(self, claim: DataBusClaim) -> bool:
        """Reset the idle time of a message this consumer is still processing; False when it is no longer ours.

        Atomic (one script): an entry already acknowledged, or taken by another consumer, is left as it is.
        """
        evaluate = getattr(self.redis, "eval", None)
        if not callable(evaluate):
            return True  # nothing to keep against (a client without scripts): the caller's behaviour is unchanged
        kept = await evaluate(_KEEP_CLAIM_SCRIPT, 1, self.messages_key, self.group_name, claim.consumer_name,
                              claim.stream_id)
        return bool(int(kept or 0))

    async def ack(self, claim: DataBusClaim) -> None:
        await self.ack_stream_id(stream_id=claim.stream_id)

    async def ack_stream_id(self, *, stream_id: str) -> None:
        stream_id = str(stream_id or "").strip()
        if not stream_id:
            return
        try:
            evaluate = getattr(self.redis, "eval", None)
            if self.message_retention_ms == 0 and callable(evaluate):
                await evaluate(_ACK_AND_REMOVE_SCRIPT, 1, self.messages_key, self.group_name, stream_id)
            else:
                await self.redis.xack(self.messages_key, self.group_name, stream_id)
        except Exception:
            logger.debug(
                "[data_bus.ack] Failed to ack stream=%s id=%s",
                self.messages_key,
                stream_id,
                exc_info=True,
            )
            return
        await self.trim()

    async def trim(self, *, force: bool = False) -> int | None:
        """Remove message entries older than the retention window that every consumer group acknowledged.

        Returns the number removed, -1 when the stream is kept because its group state is unknown, or None when
        this process trimmed the stream too recently or Redis refused. A failed trim never fails the caller.
        """
        clock = time.monotonic()
        stream_key = self.messages_key
        marker = (id(self.redis), stream_key)
        if not force and clock - _LAST_TRIM.get(marker, float("-inf")) < self.trim_interval_seconds:
            return None
        _LAST_TRIM[marker] = clock
        evaluate = getattr(self.redis, "eval", None)
        if not callable(evaluate):
            return None
        try:
            removed = await evaluate(_TRIM_SCRIPT, 1, stream_key, self.message_retention_ms, self.trim_limit)
            # No publisher may wait longer than this (RESULT_WAIT_MAX_MS), so an older result has no reader left.
            now_ms = int((await self.redis.time())[0]) * 1000
            await self.redis.xtrim(self.results_key, minid=f"{now_ms - RESULT_BODY_TTL_CAP_SECONDS * 1000}-0",
                                   approximate=True, limit=self.trim_limit)
        except Exception:
            logger.warning("[data_bus.retention] trim refused stream=%s", stream_key, exc_info=True)
            return None
        return int(removed or 0)

    async def prune_idle_consumers(self, *, keep: str = "", force: bool = False) -> int | None:
        """Delete this group's consumers that have nothing pending and have been idle past the threshold.

        Never one with pending entries and never ``keep`` (the caller's own consumer). Throttled per process and
        bounded per call; returns the number deleted, or None when skipped or refused. Never fails the caller.
        """
        clock = time.monotonic()
        marker = (id(self.redis), self.messages_key, self.group_name)
        if not force and clock - _LAST_PRUNE.get(marker, float("-inf")) < self.consumer_prune_interval_seconds:
            return None
        _LAST_PRUNE[marker] = clock
        evaluate = getattr(self.redis, "eval", None)
        if not callable(evaluate):
            return None
        try:
            removed = int(await evaluate(_PRUNE_SCRIPT, 1, self.messages_key, self.group_name,
                                         self.consumer_idle_prune_ms, self.consumer_prune_limit, keep or "") or 0)
        except Exception:
            logger.warning("[data_bus.retention] consumer prune refused stream=%s", self.messages_key, exc_info=True)
            return None
        if removed:
            logger.info("[data_bus.retention] pruned idle consumers stream=%s removed=%s", self.messages_key, removed)
        return removed

    async def ensure_group(self) -> None:
        try:
            await self.redis.xgroup_create(self.messages_key, self.group_name, id="0-0", mkstream=True)
        except Exception as exc:
            if "BUSYGROUP" not in str(exc):
                raise
        _GROUP_READY.add(self._group_marker())

    def _group_marker(self) -> tuple[int, str, str]:
        return (id(self.redis), self.messages_key, self.group_name)

    async def _ensure_group_once(self) -> None:
        """Create the group on this process's first use of the stream; ``claim_next`` restores a lost one."""
        if self._group_marker() not in _GROUP_READY:
            await self.ensure_group()

    async def _xadd(self, stream_key: str, fields: dict[str, str], *, maxlen: int = 0) -> str:
        # The message stream passes no maxlen: a count cap would drop unread or pending entries; its
        # retention is trim(). Results and DLQ keep their existing approximate count caps.
        if not maxlen:
            stream_id = await self.redis.xadd(stream_key, fields)
        else:
            try:
                stream_id = await self.redis.xadd(stream_key, fields, maxlen=maxlen, approximate=True)
            except TypeError:
                stream_id = await self.redis.xadd(stream_key, fields)
        if isinstance(stream_id, bytes):
            stream_id = stream_id.decode("utf-8")
        return str(stream_id or "")

    async def _xreadgroup(
        self,
        *,
        consumer_name: str,
        count: int,
        block_ms: int,
    ) -> list[tuple[str, dict[Any, Any]]]:
        response = await self.redis.xreadgroup(
            self.group_name,
            consumer_name,
            {self.messages_key: ">"},
            count=max(1, int(count or 1)),
            block=max(0, int(block_ms or 0)),
        )
        return self._flatten_xread_response(response)

    async def _xautoclaim(
        self,
        *,
        consumer_name: str,
        min_idle_ms: int,
        count: int,
    ) -> list[tuple[str, dict[Any, Any]]]:
        claimer = getattr(self.redis, "xautoclaim", None)
        if not callable(claimer):
            return []
        response = await claimer(
            self.messages_key,
            self.group_name,
            consumer_name,
            max(1, int(min_idle_ms or 1)),
            "0-0",
            count=max(1, int(count or 1)),
        )
        if isinstance(response, (tuple, list)) and len(response) >= 2:
            return self._flatten_claim_items(response[1] or [])
        return []

    @staticmethod
    def _flatten_xread_response(response: Any) -> list[tuple[str, dict[Any, Any]]]:
        out: list[tuple[str, dict[Any, Any]]] = []
        for stream_entry in response or []:
            if not isinstance(stream_entry, (tuple, list)) or len(stream_entry) < 2:
                continue
            for item in stream_entry[1] or []:
                if not isinstance(item, (tuple, list)) or len(item) < 2:
                    continue
                stream_id = item[0].decode("utf-8") if isinstance(item[0], bytes) else str(item[0] or "")
                fields = item[1] if isinstance(item[1], dict) else {}
                out.append((stream_id, fields))
        return out

    @staticmethod
    def _flatten_script_claim(response: Any) -> list[tuple[str, dict[Any, Any]]]:
        """XCLAIM's reply as a script returns it: entries of [id, [field, value, ...]]; a trimmed entry is nil."""
        out: list[tuple[str, dict[Any, Any]]] = []
        for item in response or []:
            if not isinstance(item, (tuple, list)) or len(item) < 2 or not item[1]:
                continue
            stream_id = item[0].decode("utf-8") if isinstance(item[0], bytes) else str(item[0] or "")
            raw = item[1]
            if isinstance(raw, dict):
                fields = dict(raw)
            else:
                flat = list(raw)
                fields = {flat[i]: flat[i + 1] for i in range(0, len(flat) - 1, 2)}
            out.append((stream_id, fields))
        return out

    @staticmethod
    def _flatten_claim_items(items: Any) -> list[tuple[str, dict[Any, Any]]]:
        out: list[tuple[str, dict[Any, Any]]] = []
        for item in items or []:
            if not isinstance(item, (tuple, list)) or len(item) < 2:
                continue
            stream_id = item[0].decode("utf-8") if isinstance(item[0], bytes) else str(item[0] or "")
            fields = item[1] if isinstance(item[1], dict) else {}
            out.append((stream_id, fields))
        return out
