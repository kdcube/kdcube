"""Processor pressure the autoscaler can see before a command is refused.

Two readings, taken by the metrics exporter once per export (a minute), never by the processes themselves:

- **The Data Bus.** Each processor process lists, in its heartbeat, the message streams it consumes (names only). The
  exporter reads each stream's consumer group once: how many messages were delivered and not yet acknowledged, the
  oldest of them, and the oldest message not yet delivered to the group at all.
- **The board's admission counters.** Each process that runs the board writes its own expiring snapshot
  (``kdcube:metrics:problem_board:pressure:v1:<process ref>``). The exporter reads exactly the
  snapshots of the processes whose heartbeat names that process ref: no key scan.

A value that could not be read is left out, never reported as 0: a missing series is its own alarm and vetoes
scale-in. Each reading also says how many sources reported against how many were expected, so a partial minute is
recognised as one.

Server cost: per agent per minute 0, per user 0, per change one deploy, per piece of work 0. Per minute, one
export: three Redis reads per Data Bus stream (a handful per deployment) and one MGET for every processor process.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

BOARD_PRESSURE_KEY = "kdcube:metrics:problem_board:pressure:v1"
BOARD_PRESSURE_FIELDS = ("busy_refusals", "work_slots_in_use", "work_slots_peak", "work_slots_capacity")


def _text(value: Any) -> str:
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", "replace")
    return "" if value is None else str(value)


def _id_ms(stream_id: Any) -> Optional[int]:
    text = _text(stream_id)
    head = text.split("-", 1)[0]
    if not head.isdigit():
        return None
    return int(head)


def _field(info: Mapping[Any, Any], name: str) -> Any:
    if name in info:
        return info[name]
    raw = name.encode()
    return info.get(raw)


def _live(processes: Iterable[Mapping[str, Any]]) -> List[Mapping[str, Any]]:
    return [p for p in processes if str(p.get("status") or "") != "stale"]


def stream_refs(processes: Iterable[Mapping[str, Any]]) -> List[Tuple[str, str]]:
    """The distinct (stream, group) pairs the live processor processes consume, from their heartbeats."""
    refs = set()
    for proc in _live(processes):
        meta = proc.get("metadata") or {}
        for item in meta.get("data_bus_streams") or []:
            if isinstance(item, Mapping) and item.get("stream") and item.get("group"):
                refs.add((str(item["stream"]), str(item["group"])))
    return sorted(refs)


async def _now_ms(redis: Any) -> int:
    seconds, micros = await redis.time()
    return int(seconds) * 1000 + int(micros) // 1000


async def _read_stream(redis: Any, stream: str, group: str, now_ms: int) -> Optional[Dict[str, Any]]:
    groups = await redis.xinfo_groups(stream)
    info = next((g for g in groups or [] if _text(_field(g, "name")) == group), None)
    if info is None:
        return None
    pending = int(_field(info, "pending") or 0)
    lag = _field(info, "lag")
    last_delivered = _text(_field(info, "last-delivered-id")) or "0-0"
    pending_oldest_ms: Optional[int] = None
    if pending:
        summary = await redis.xpending(stream, group)
        pending_oldest_ms = _id_ms(_field(summary or {}, "min"))
        if pending_oldest_ms is None:
            return None
    # The first entry after the group's last-delivered id is the oldest the group has not seen yet.
    first_unseen = await redis.xrange(stream, min=f"({last_delivered}", max="+", count=1)
    unseen_oldest_ms = _id_ms(first_unseen[0][0]) if first_unseen else None
    return {
        "pending": pending,
        "pending_oldest_age_ms": max(0, now_ms - pending_oldest_ms) if pending_oldest_ms is not None else 0,
        # Redis reports lag as nil when it cannot compute it; then the count is unknown, not 0
        "unseen": int(lag) if lag is not None else None,
        "unseen_oldest_age_ms": max(0, now_ms - unseen_oldest_ms) if unseen_oldest_ms is not None else 0,
    }


async def read_data_bus_pressure(redis: Any, processes: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """Pending and unseen Data Bus messages across the streams the processors consume; a stream that can't be read
    makes the reading incomplete, and an incomplete reading carries no totals."""
    refs = stream_refs(processes)
    result: Dict[str, Any] = {"expected_streams": len(refs), "reporting_streams": 0}
    if not refs:
        return result
    try:
        now_ms = await _now_ms(redis)
    except Exception:
        logger.warning("[metrics.pressure] Redis TIME failed; Data Bus pressure left out", exc_info=True)
        return result
    rows = []
    for stream, group in refs:
        try:
            row = await _read_stream(redis, stream, group, now_ms)
        except Exception:
            logger.warning("[metrics.pressure] Data Bus stream unreadable stream=%s", stream, exc_info=True)
            row = None
        if row is not None:
            rows.append(row)
    result["reporting_streams"] = len(rows)
    if len(rows) != len(refs):
        return result
    result["pending_total"] = sum(r["pending"] for r in rows)
    result["pending_oldest_age_ms"] = max(r["pending_oldest_age_ms"] for r in rows)
    result["unseen_oldest_age_ms"] = max(r["unseen_oldest_age_ms"] for r in rows)
    if all(r["unseen"] is not None for r in rows):
        result["unseen_total"] = sum(r["unseen"] for r in rows)
    return result


def board_pressure_keys(processes: Iterable[Mapping[str, Any]], *, prefix: str) -> List[str]:
    refs = sorted({str((p.get("metadata") or {}).get("process_ref") or "") for p in _live(processes)} - {""})
    return [f"{prefix}:{BOARD_PRESSURE_KEY}:{ref}" for ref in refs]


async def read_board_pressure(redis: Any, processes: Sequence[Mapping[str, Any]], *, prefix: str) -> Dict[str, Any]:
    """The board's admission counters summed over the live processor processes, read by exact key."""
    keys = board_pressure_keys(processes, prefix=prefix)
    result: Dict[str, Any] = {"expected_processes": len(keys), "reporting_processes": 0}
    if not keys:
        return result
    try:
        raw = await redis.mget(keys)
    except Exception:
        logger.warning("[metrics.pressure] board pressure read failed", exc_info=True)
        return result
    samples = []
    for value in raw or []:
        if value is None:
            continue
        try:
            sample = json.loads(_text(value))
        except ValueError:
            continue
        if isinstance(sample, dict) and all(isinstance(sample.get(f), (int, float)) for f in BOARD_PRESSURE_FIELDS):
            samples.append(sample)
    result["reporting_processes"] = len(samples)
    if len(samples) != len(keys):
        return result
    for f in BOARD_PRESSURE_FIELDS:
        result[f] = sum(float(s[f]) for s in samples)
    return result


def ingress_sse_pressure(processes: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """Open SSE streams, sessions and the stream limit per ingress process, from the heartbeats.

    Expected is every live ingress process; one that sent no SSE counts makes the reading partial, and a partial
    reading carries only the two process counts."""
    live = _live(processes)
    result: Dict[str, Any] = {"expected_processes": len(live), "reporting_processes": 0}
    readings: List[Tuple[float, float, float]] = []
    for proc in live:
        sse = (proc.get("metadata") or {}).get("sse") or {}
        values = (sse.get("connections"), sse.get("sessions"), sse.get("max"))
        if all(isinstance(v, (int, float)) for v in values):
            readings.append(tuple(float(v) for v in values))
    result["reporting_processes"] = len(readings)
    if not live or len(readings) != len(live):
        return result
    result["connections_total"] = sum(r[0] for r in readings)
    result["sessions_total"] = sum(r[1] for r in readings)
    result["max_total"] = sum(r[2] for r in readings)
    return result


def ingress_socket_pressure(processes: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """socket.io sockets per ingress process and how late each process's event loop runs, from the heartbeats.

    Expected is every live ingress process; one that sent no socket count or no lag makes the reading partial."""
    live = _live(processes)
    result: Dict[str, Any] = {"expected_processes": len(live), "reporting_processes": 0}
    sockets: List[float] = []
    lags: List[float] = []
    for proc in live:
        meta = proc.get("metadata") or {}
        count = (meta.get("socketio") or {}).get("sockets")
        lag = (meta.get("event_loop_lag") or {}).get("max_ms")
        if isinstance(count, (int, float)) and isinstance(lag, (int, float)):
            sockets.append(float(count))
            lags.append(float(lag))
    result["reporting_processes"] = len(sockets)
    if not live or len(sockets) != len(live):
        return result
    result["sockets_total"] = sum(sockets)
    result["sockets_max_per_process"] = max(sockets)
    result["event_loop_lag_max_ms"] = max(lags)
    return result
