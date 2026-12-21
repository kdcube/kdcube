"""The series the scaling and pool alarms read get a sample every export, quiet minutes included."""

from __future__ import annotations

from kdcube_ai_app.apps.chat.ingress.sse.chat import SSEHub
from kdcube_ai_app.apps.metrics.export_metrics import extract_metrics
from kdcube_ai_app.infra.metrics.pressure import ingress_sse_pressure
from kdcube_ai_app.infra.metrics.system_monitoring import _sse_stats_from_heartbeats


def ingress(sse=None, status="healthy"):
    metadata = {} if sse is None else {"sse": dict(zip(("connections", "sessions", "max"), sse))}
    return {"status": status, "metadata": metadata}


def heartbeats(*processes):
    return {"instance-1": {"chat_rest": list(processes)}}


# ── SSE saturation ──────────────────────────────────────────────────────────


def test_sse_counts_are_summed_over_live_ingress_processes():
    reading = ingress_sse_pressure([ingress((3, 2, 200)), ingress((0, 0, 200)), ingress(status="stale")])
    assert reading == {"expected_processes": 2, "reporting_processes": 2,
                       "connections_total": 3.0, "sessions_total": 2.0, "max_total": 400.0}


def test_a_process_without_sse_counts_makes_the_reading_partial():
    reading = ingress_sse_pressure([ingress((3, 2, 200)), ingress()])
    assert reading == {"expected_processes": 2, "reporting_processes": 1}
    assert _sse_stats_from_heartbeats(heartbeats(ingress((3, 2, 200)), ingress())) is None


def test_quiet_ingress_still_gives_a_saturation_sample():
    # No stream opened or closed for minutes: the per-event stats keys have expired, the heartbeats still count.
    sse = _sse_stats_from_heartbeats(heartbeats(ingress((0, 0, 200)), ingress((0, 0, 200))))
    assert sse == {"total_connections": 0, "max_connections": 400, "sessions": 0, "processes": 2,
                   "source": "heartbeat"}
    metrics = extract_metrics({"sse_connections": sse}, None)
    assert metrics["ingress.sse.saturation_ratio"] == 0.0
    assert metrics["ingress.sse.saturation_percent"] == 0.0


def test_a_zero_global_total_is_not_replaced_by_the_local_one():
    sse = {"total_connections": 7, "max_connections": 200, "global_total_connections": 0,
           "global_max_connections": 400}
    assert extract_metrics({"sse_connections": sse}, None)["ingress.sse.saturation_ratio"] == 0.0


def test_the_hub_snapshot_counts_open_streams_without_awaiting():
    hub = SSEHub.__new__(SSEHub)
    hub._counts_by_tp = {("t", "p"): 2}
    hub._by_session = {("t", "p", "s1"): [object(), object()]}
    hub._resolve_max_connections = lambda: 200
    assert hub.stats_snapshot() == {"connections": 2, "sessions": 1, "max": 200}


# ── Queue wait p95 ──────────────────────────────────────────────────────────


def proc_with(queue_total, wait_1m):
    return {
        "enhanced_queue_stats": {"total_queue": queue_total},
        "components": {"proc": {"latency": {"queue_wait_ms": {"1m": wait_1m}}}},
    }


def test_an_idle_minute_with_an_empty_queue_sends_a_zero_wait():
    metrics = extract_metrics(None, proc_with(0, {"count": 0, "p95": None}))
    assert metrics["proc.queue.wait.p95_ms"] == 0.0


def test_queued_tasks_with_none_finished_leave_the_wait_missing():
    metrics = extract_metrics(None, proc_with(3, {"count": 0, "p95": None}))
    assert "proc.queue.wait.p95_ms" not in metrics


def test_a_measured_zero_wait_is_sent():
    metrics = extract_metrics(None, proc_with(0, {"count": 4, "p95": 0.0}))
    assert metrics["proc.queue.wait.p95_ms"] == 0.0


# ── Pool utilization ────────────────────────────────────────────────────────


def test_pool_utilization_is_the_fullest_pool_of_each_component():
    system = {"connection_pools": {"components": {
        "ingress": {
            "postgres": {"utilization_percent": 25.0},
            "postgres_sdk": {"utilization_percent": None},
            "redis": {"async": {"utilization_percent": 40.0, "reported_processes": 2},
                      "sync": {"utilization_percent": 0.0, "reported_processes": 0}},
        },
        "proc": {
            "postgres": {"utilization_percent": 10.0},
            "postgres_sdk": {"utilization_percent": 50.0},
            "redis": {"async": {"utilization_percent": 5.0, "reported_processes": 2}},
        },
    }}}
    metrics = extract_metrics(system, system)
    assert metrics["ingress.pools.utilization_percent"] == 40.0
    assert metrics["proc.pools.utilization_percent"] == 50.0


def test_no_pool_reading_sends_no_pool_utilization():
    system = {"connection_pools": {"components": {"ingress": {
        "postgres": {"utilization_percent": None}, "redis": {}}}}}
    assert "ingress.pools.utilization_percent" not in extract_metrics(system, system)
