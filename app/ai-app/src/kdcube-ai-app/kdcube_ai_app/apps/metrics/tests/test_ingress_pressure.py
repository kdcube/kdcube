"""socket.io sockets per ingress process and the event loop's lateness reach the exporter; a partial reading is sent
as missing, never as a quiet zero."""
from __future__ import annotations

import asyncio

from kdcube_ai_app.apps.metrics.export_metrics import extract_metrics
from kdcube_ai_app.infra.metrics.loop_lag import EventLoopLag
from kdcube_ai_app.infra.metrics.pressure import ingress_socket_pressure


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_the_worst_lateness_of_the_window_is_reported_and_older_samples_drop_out():
    clock = Clock()
    lag = EventLoopLag(interval=0.5, window=60, clock=clock)
    assert lag.snapshot() == {}
    lag.record(1000.0, 0.250)
    clock.now = 1030.0
    lag.record(1030.0, 0.002)
    assert lag.snapshot() == {"max_ms": 250.0, "last_ms": 2.0, "window_seconds": 60}
    clock.now = 1070.0
    lag.record(1070.0, -0.001)   # an early wake is no lateness
    assert lag.snapshot() == {"max_ms": 2.0, "last_ms": 0.0, "window_seconds": 60}


def test_the_monitor_measures_a_blocked_loop():
    async def scenario():
        lag = EventLoopLag(interval=0.01, window=60)
        lag.start()
        await asyncio.sleep(0.03)
        import time
        time.sleep(0.12)          # the loop is blocked, as by a long synchronous step
        await asyncio.sleep(0.03)
        await lag.stop()
        return lag.snapshot()

    got = asyncio.run(scenario())
    assert got["max_ms"] >= 80


def ingress(sockets=None, lag=None, status="healthy"):
    meta = {}
    if sockets is not None:
        meta["socketio"] = {"sockets": sockets}
    if lag is not None:
        meta["event_loop_lag"] = {"max_ms": lag, "last_ms": 0.0, "window_seconds": 60}
    return {"status": status, "metadata": meta}


def test_sockets_and_lag_are_summed_and_maxed_over_live_processes():
    got = ingress_socket_pressure([ingress(120, 3.5), ingress(480, 41.0), ingress(9, 900.0, status="stale")])
    assert got == {"expected_processes": 2, "reporting_processes": 2, "sockets_total": 600.0,
                   "sockets_max_per_process": 480.0, "event_loop_lag_max_ms": 41.0}


def test_a_process_without_its_counts_makes_the_reading_partial():
    assert ingress_socket_pressure([ingress(120, 3.5), ingress(lag=2.0)]) == {
        "expected_processes": 2, "reporting_processes": 1}
    assert ingress_socket_pressure([]) == {"expected_processes": 0, "reporting_processes": 0}


def test_the_exporter_sends_complete_ingress_readings_and_only_counts_of_partial_ones():
    full = {"components": {"ingress": {"socketio": {"expected_processes": 2, "reporting_processes": 2,
                                                     "sockets_total": 600.0, "sockets_max_per_process": 480.0,
                                                     "event_loop_lag_max_ms": 41.0}}}}
    m = extract_metrics(full, None)
    assert m["ingress.socketio.sockets.total"] == 600.0 and m["ingress.socketio.sockets.max_per_process"] == 480.0
    assert m["ingress.event_loop.lag.max_ms"] == 41.0 and m["ingress.socketio.reporting_processes"] == 2
    partial = {"components": {"ingress": {"socketio": {"expected_processes": 2, "reporting_processes": 1}}}}
    m = extract_metrics(partial, None)
    assert {k for k in m if k.startswith("ingress.socketio") or k.startswith("ingress.event_loop")} == {
        "ingress.socketio.expected_processes", "ingress.socketio.reporting_processes"}
