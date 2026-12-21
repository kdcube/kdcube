# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The Data Bus retention sweep: every stream is held to its age rule even when no request touches it.

A stream is otherwise trimmed only when something appends to it or acknowledges a message on it
(``RedisDataBusStream.trim``, ``trim_dlq``). A stream that nothing writes any more, typically one of an app that is
no longer deployed, therefore kept every entry for good: on one local runtime the streams of three apps no longer
used held 80 MB of its 146 MB, some entries 90 days old.

Every ``DATA_BUS_SWEEP_INTERVAL_SECONDS`` one process per tenant and project (a ``SET NX EX`` marker, so replicas take
turns and nothing is coordinated beyond it) walks that tenant's and project's Data Bus streams with ``SCAN`` and:

- **messages:** removes the acknowledged entries older than the service's retention, exactly as an acknowledgement
  does (the same atomic script: an unread or pending entry is never removed);
- **results** (written only by an earlier version, which appended each result to a stream): removes entries no caller
  can still wait for (older than the longest wait plus its margin, a day);
- **dlq:** removes entries older than the DLQ's own window (7 days);
- **a stream not written for ``DATA_BUS_IDLE_STREAM_SECONDS`` (7 days)** is deleted, consumer groups included, when
  its app is not deployed on this service, or when nothing consumes it (no consumer group). A deployed app's
  consumed stream is never deleted, only trimmed: its group and its unread work stay.

The deployed set comes from the service's last registry reconcile. A reconcile that read an empty or partial registry
would make every app look undeployed, so a sweep deletes nothing (it only trims) when that set is empty or lost an app
since the previous sweep; a real removal is then deleted one interval later, once the smaller set has held.

Both values are this fixed policy, not configuration, like the DLQ's window; tests pass arguments. Nothing is
copied or kept: the sweep only removes.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from typing import Any, Iterable

from kdcube_ai_app.apps.chat.sdk.runtime.data_bus import stream as stream_module

logger = logging.getLogger("kdcube.data_bus.retention_sweep")

DATA_BUS_SWEEP_INTERVAL_SECONDS = 600
DATA_BUS_IDLE_STREAM_SECONDS = 7 * 24 * 3600
# SCAN's hint per round trip; the walk covers every key of the scope whatever the hint.
DATA_BUS_SWEEP_SCAN_COUNT = 500

_KINDS = ("messages", "results", "dlq")

#   KEYS[1] stream; ARGV[1] idle ms; ARGV[2] "1" when the stream's app is deployed on this service.
# Returns 1 when the stream was deleted, else 0. Atomic: no entry or group can arrive between the check and the delete.
_IDLE_SCRIPT = """
local key = KEYS[1]
if redis.call('EXISTS', key) == 0 then return 0 end
local info = redis.call('XINFO', 'STREAM', key)
local last = nil
for i = 1, #info, 2 do
  if info[i] == 'last-generated-id' then last = info[i + 1] end
end
local last_ms = tonumber(string.match(tostring(last or ''), '^(%d+)-')) or 0
local now = redis.call('TIME')
local now_ms = tonumber(now[1]) * 1000 + math.floor(tonumber(now[2]) / 1000)
if now_ms - last_ms < tonumber(ARGV[1]) then return 0 end
if ARGV[2] == '1' and #redis.call('XINFO', 'GROUPS', key) > 0 then return 0 end
redis.call('DEL', key)
return 1
"""


def sweep_marker_key(*, tenant: str, project: str) -> str:
    return f"kdcube:data-bus:{tenant}:{project}:retention-sweep"


@dataclass
class SweepReport:
    """What one sweep did, by count only (never a stream's content)."""

    ran: bool = False
    deletes_allowed: bool = False
    streams: int = 0
    deleted: int = 0
    trimmed_entries: dict[str, int] = field(default_factory=lambda: {kind: 0 for kind in _KINDS})


def deletes_allowed(deployed: set[str], previous: Iterable[str] | None) -> bool:
    """Deleting needs a deployed set that is not empty and kept every app the previous sweep saw."""
    if not deployed:
        return False
    return previous is None or {str(bundle_id) for bundle_id in previous} <= deployed


def next_previous(previous: set[str] | None, deployed: set[str]) -> set[str] | None:
    """The set the next sweep compares against: the last non-empty one, so an empty read followed by a partial
    one still counts as a shrink."""
    return set(deployed) if deployed else previous


def _text(value: Any) -> str:
    return value.decode("utf-8") if isinstance(value, bytes) else str(value or "")


def _parse(key: str, *, tenant: str, project: str) -> tuple[str, str] | None:
    """(bundle id, kind) of a Data Bus stream key in this scope, else None."""
    prefix = f"kdcube:data-bus:{tenant}:{project}:"
    if not key.startswith(prefix):
        return None
    bundle_id, _, kind = key[len(prefix):].rpartition(":")
    if not bundle_id or kind not in _KINDS:
        return None
    return bundle_id, kind


async def sweep_data_bus_streams(
    redis: Any,
    *,
    tenant: str,
    project: str,
    deployed_bundle_ids: Iterable[str],
    previous_deployed_bundle_ids: Iterable[str] | None = None,
    interval_seconds: int = DATA_BUS_SWEEP_INTERVAL_SECONDS,
    idle_seconds: int = DATA_BUS_IDLE_STREAM_SECONDS,
    message_retention_seconds: int | None = None,
    force: bool = False,
) -> SweepReport:
    """Hold every Data Bus stream of this tenant and project to its age rule; at most once per interval overall.

    ``previous_deployed_bundle_ids`` is the set the previous sweep of this process used (None for its first): when
    the current set is empty or misses one of those, nothing is deleted. ``force`` skips the shared marker (tests,
    an operator's one-off). A failure on one stream is logged and the sweep goes on with the next.
    """
    report = SweepReport()
    if not force:
        claimed = await redis.set(sweep_marker_key(tenant=tenant, project=project), uuid.uuid4().hex,
                                  nx=True, ex=max(1, int(interval_seconds)))
        if not claimed:
            return report
    report.ran = True
    deployed = {str(bundle_id) for bundle_id in deployed_bundle_ids}
    report.deletes_allowed = deletes_allowed(deployed, previous_deployed_bundle_ids)
    retention = (stream_module.configured_message_retention_seconds() if message_retention_seconds is None
                 else max(0, int(message_retention_seconds)))
    idle_ms = max(0, int(idle_seconds)) * 1000
    now_ms = int((await redis.time())[0]) * 1000
    pattern = f"kdcube:data-bus:{tenant}:{project}:*"
    async for raw_key in redis.scan_iter(match=pattern, count=DATA_BUS_SWEEP_SCAN_COUNT, _type="stream"):
        key = _text(raw_key)
        parsed = _parse(key, tenant=tenant, project=project)
        if parsed is None:
            continue
        bundle_id, kind = parsed
        report.streams += 1
        try:
            if report.deletes_allowed and int(
                    await redis.eval(_IDLE_SCRIPT, 1, key, idle_ms, "1" if bundle_id in deployed else "0") or 0):
                report.deleted += 1
                logger.info("[data_bus.sweep] deleted idle stream key_kind=%s bundle=%s deployed=%s",
                            kind, bundle_id, bundle_id in deployed)
                continue
            report.trimmed_entries[kind] += await _trim(redis, key, kind, now_ms=now_ms, retention=retention)
        except Exception:
            logger.warning("[data_bus.sweep] stream refused key_kind=%s bundle=%s", kind, bundle_id, exc_info=True)
    logger.info("[data_bus.sweep] tenant=%s project=%s streams=%s deleted=%s trimmed=%s deletes_allowed=%s",
                tenant, project, report.streams, report.deleted, report.trimmed_entries, report.deletes_allowed)
    return report


async def _trim(redis: Any, key: str, kind: str, *, now_ms: int, retention: int) -> int:
    limit = stream_module.DATA_BUS_TRIM_LIMIT
    if kind == "messages":
        removed = await redis.eval(stream_module._TRIM_SCRIPT, 1, key, retention * 1000, limit)
        return max(0, int(removed or 0))
    if kind == "results":
        boundary = now_ms - stream_module.RESULT_BODY_TTL_CAP_SECONDS * 1000
        return int(await redis.xtrim(key, minid=f"{boundary}-0", approximate=True, limit=limit) or 0)
    boundary = now_ms - stream_module.DATA_BUS_DLQ_RETENTION_SECONDS * 1000
    return int(await redis.xtrim(key, minid=f"{boundary}-0", approximate=False) or 0)

