from __future__ import annotations

import json
from typing import Any, Dict, Optional

from kdcube_ai_app.infra.metrics.app_counters import app_counter_metrics


def parse_json_dict(raw: str) -> Dict[str, str]:
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items() if v is not None}
        if isinstance(data, list):
            parsed: Dict[str, str] = {}
            for item in data:
                if not isinstance(item, dict):
                    continue
                name = item.get("Name") or item.get("name")
                value = item.get("Value") or item.get("value")
                if name and value is not None:
                    parsed[str(name)] = str(value)
            if parsed:
                return parsed
    except Exception:
        return {}
    return {}


def service_up(ingress: Optional[Dict[str, Any]], proc: Optional[Dict[str, Any]], *,
               min_ingress: int, min_proc: int) -> Optional[float]:
    """1 when at least the configured number of processes of each watched service reports, otherwise 0.

    The minimum comes from the settings, not from the running instances: a server that is gone is missing from
    those too. None when nothing is watched or a watched service's reading is absent: absent is not "down".
    """
    watched = [(data, name, minimum) for data, name, minimum in
               ((ingress, "ingress", min_ingress), (proc, "proc", min_proc)) if minimum > 0]
    if not watched:
        return None
    up = True
    for data, name, minimum in watched:
        components = data.get("components") if isinstance(data, dict) else None
        entry = components.get(name) if isinstance(components, dict) else None
        if not isinstance(entry, dict) or not isinstance(entry.get("instances"), list):
            return None
        # A busy process still reports; only one whose heartbeat is too old counts as gone.
        reporting = sum(1 for instance in entry["instances"] for status in instance.get("statuses") or []
                        if status != "stale")
        up = up and reporting >= minimum
    return 1.0 if up else 0.0


def extract_metrics(ingress: Optional[Dict[str, Any]], proc: Optional[Dict[str, Any]]) -> Dict[str, float]:
    metrics: Dict[str, float] = {}

    def _num(val: Any) -> Optional[float]:
        if isinstance(val, (int, float)):
            return float(val)
        return None

    def _nested_num(data: Optional[Dict[str, Any]], *path: str) -> Optional[float]:
        cur: Any = data
        for key in path:
            if not isinstance(cur, dict):
                return None
            cur = cur.get(key)
        return _num(cur)

    def _nested_dict(data: Optional[Dict[str, Any]], *path: str) -> Optional[Dict[str, Any]]:
        cur: Any = data
        for key in path:
            if not isinstance(cur, dict):
                return None
            cur = cur.get(key)
        return cur if isinstance(cur, dict) else None

    def _first_num(*values: Any) -> Optional[float]:
        # The first number, 0 included: a quiet minute is a reading, not a missing one.
        for value in values:
            num = _num(value)
            if num is not None:
                return num
        return None

    def _latency_window_p95(data: Optional[Dict[str, Any]], metric_key: str) -> Optional[float]:
        # Current system monitoring shape is windowed:
        # components.proc.latency.<metric>.1m.p95
        # Keep compatibility with the older flat shape:
        # components.proc.latency.<metric>.p95
        return _first_num(
            _nested_num(data, "components", "proc", "latency", metric_key, "1m", "p95"),
            _nested_num(data, "components", "proc", "latency", metric_key, "p95"),
        )

    def _latency_window_count(data: Optional[Dict[str, Any]], metric_key: str) -> Optional[float]:
        return _nested_num(data, "components", "proc", "latency", metric_key, "1m", "count")

    if isinstance(ingress, dict) and isinstance(ingress.get("sse_connections"), dict):
        sse = ingress.get("sse_connections") or {}
        total = _first_num(sse.get("global_total_connections"), sse.get("total_connections"))
        max_conn = _first_num(sse.get("global_max_connections"), sse.get("max_connections"))
        sessions = _first_num(sse.get("global_sessions"), sse.get("sessions"))
        if total is not None:
            metrics["ingress.sse.total_connections"] = total
        if max_conn is not None:
            metrics["ingress.sse.max_connections"] = max_conn
        if sessions is not None:
            metrics["ingress.sse.sessions"] = sessions
        if total is not None and max_conn and max_conn > 0:
            metrics["ingress.sse.saturation_percent"] = (total / max_conn) * 100.0
            metrics["ingress.sse.saturation_ratio"] = total / max_conn

    if isinstance(proc, dict):
        queue_total = _num((proc.get("enhanced_queue_stats") or {}).get("total_queue"))
        queue_util = _num(proc.get("queue_utilization"))
        pressure_ratio = _num((proc.get("capacity_info") or {}).get("pressure_ratio"))
        wait_times = (proc.get("queue_analytics") or {}).get("wait_times") or {}
        queue_wait_p95_ms = _latency_window_p95(proc, "queue_wait_ms")
        if queue_wait_p95_ms is None and _latency_window_count(proc, "queue_wait_ms") == 0 and queue_total == 0:
            # No task finished in the last minute and none is queued: nothing waited, so the wait is 0. With tasks
            # queued and none finished, the reading stays missing; the queue utilization alarm covers that backlog.
            queue_wait_p95_ms = 0.0
        exec_p95_ms = _latency_window_p95(proc, "exec_ms")
        queue_depth_1m = _nested_num(proc, "components", "proc", "queue", "windows", "depth", "1m")
        queue_pressure_1m = _nested_num(proc, "components", "proc", "queue", "windows", "pressure_ratio", "1m")

        if queue_total is not None:
            metrics["proc.queue.total"] = queue_total
        if queue_util is not None:
            metrics["proc.queue.utilization_percent"] = queue_util
            metrics["proc.queue.utilization_ratio"] = queue_util / 100.0
        if pressure_ratio is not None:
            metrics["proc.pressure_ratio_percent"] = pressure_ratio * 100.0
            metrics["proc.queue.pressure_ratio"] = pressure_ratio
        if queue_wait_p95_ms is not None:
            metrics["proc.queue.wait.p95_ms"] = queue_wait_p95_ms
        if exec_p95_ms is not None:
            metrics["proc.exec.p95_ms"] = exec_p95_ms
        if queue_depth_1m is not None:
            metrics["proc.queue.depth.1m"] = queue_depth_1m
        if queue_pressure_1m is not None:
            metrics["proc.queue.pressure_ratio.1m"] = queue_pressure_1m

        for role in ("registered", "paid", "privileged", "anonymous"):
            w = _num(wait_times.get(role))
            if w is not None:
                metrics[f"proc.queue.avg_wait_seconds.{role}"] = w

    # Connection pool utilization per component: the fullest of its pools (the gateway's Postgres pool, the SDK's
    # Postgres pools, each Redis client), summed over the component's processes. Sent only when a process reported.
    pools_by_component = _nested_dict(proc, "connection_pools", "components") or _nested_dict(
        ingress, "connection_pools", "components")
    for comp in ("ingress", "proc"):
        agg = (pools_by_component or {}).get(comp)
        if not isinstance(agg, dict):
            continue
        utils = []
        for key in ("postgres", "postgres_sdk"):
            entry = agg.get(key)
            if isinstance(entry, dict):
                utils.append(_num(entry.get("utilization_percent")))
        for entry in (agg.get("redis") or {}).values():
            if isinstance(entry, dict) and (_num(entry.get("reported_processes")) or 0) > 0:
                utils.append(_num(entry.get("utilization_percent")))
        utils = [u for u in utils if u is not None]
        if utils:
            metrics[f"{comp}.pools.utilization_percent"] = max(utils)

    # The Data Bus backlog and the board's admission counters. Each reading names how many
    # sources reported against how many were expected; a partial reading sends those two counts and nothing else, so
    # the alarm reads its series as missing (a scale-in veto), never as a quiet zero.
    data_bus = _nested_dict(proc, "components", "proc", "data_bus")
    if data_bus is not None:
        expected, reporting = _num(data_bus.get("expected_streams")), _num(data_bus.get("reporting_streams"))
        if expected is not None and reporting is not None:
            metrics["data_bus.expected_streams"] = expected
            metrics["data_bus.reporting_streams"] = reporting
            if expected > 0 and reporting == expected:
                for key, name in (("pending_total", "data_bus.pending.total"),
                                  ("pending_oldest_age_ms", "data_bus.pending.oldest_age_ms"),
                                  ("unseen_total", "data_bus.unseen.total"),
                                  ("unseen_oldest_age_ms", "data_bus.unseen.oldest_age_ms")):
                    value = _num(data_bus.get(key))
                    if value is not None:
                        metrics[name] = value
    sockets = _nested_dict(ingress, "components", "ingress", "socketio")
    if sockets is not None:
        expected, reporting = _num(sockets.get("expected_processes")), _num(sockets.get("reporting_processes"))
        if expected is not None and reporting is not None:
            metrics["ingress.socketio.expected_processes"] = expected
            metrics["ingress.socketio.reporting_processes"] = reporting
            if expected > 0 and reporting == expected:
                for key, name in (("sockets_total", "ingress.socketio.sockets.total"),
                                  ("sockets_max_per_process", "ingress.socketio.sockets.max_per_process"),
                                  ("event_loop_lag_max_ms", "ingress.event_loop.lag.max_ms")):
                    value = _num(sockets.get(key))
                    if value is not None:
                        metrics[name] = value
    board = _nested_dict(proc, "components", "proc", "board_pressure")
    if board is not None:
        expected, reporting = _num(board.get("expected_processes")), _num(board.get("reporting_processes"))
        if expected is not None and reporting is not None:
            metrics["board.pressure.expected_processes"] = expected
            metrics["board.pressure.reporting_processes"] = reporting
            if expected > 0 and reporting == expected:
                for key in ("busy_refusals", "work_slots_in_use", "work_slots_peak", "work_slots_capacity"):
                    value = _num(board.get(key))
                    if value is not None:
                        metrics[f"board.pressure.{key}"] = value

    if isinstance(proc, dict) and "throttling_stats" in proc:
        ts = proc.get("throttling_stats") or {}
    elif isinstance(ingress, dict) and "throttling_stats" in ingress:
        ts = ingress.get("throttling_stats") or {}
    else:
        ts = None

    if ts:
        rate_429 = _num(ts.get("rate_limit_429"))
        back_503 = _num(ts.get("backpressure_503"))
        if rate_429 is not None:
            metrics["throttling.rate_limit_429"] = rate_429
        if back_503 is not None:
            metrics["throttling.backpressure_503"] = back_503

    proc_entry = _nested_dict(proc, "components", "proc") or {}
    return app_counter_metrics(proc_entry.get("app_counters"), metrics)
