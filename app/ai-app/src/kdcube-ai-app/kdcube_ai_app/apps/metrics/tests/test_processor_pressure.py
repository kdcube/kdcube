"""The processors' Data Bus backlog and the board's admission counters reach the exporter, and a partial reading
is sent as missing, never as a quiet zero."""
from __future__ import annotations

import asyncio
import json

from kdcube_ai_app.apps.metrics.export_metrics import extract_metrics
from kdcube_ai_app.infra.metrics.pressure import (
    BOARD_PRESSURE_KEY,
    read_board_pressure,
    read_data_bus_pressure,
    stream_refs,
)

NOW_MS = 1_766_000_000_000
BOARD = "kdcube:data-bus:t:p:board:messages"
GROUP = "kdcube:data-bus:t:p:board:handlers"
OTHER = "kdcube:data-bus:t:p:other:messages"
OTHER_GROUP = "kdcube:data-bus:t:p:other:handlers"


class FakeRedis:
    """The replies redis-py gives for XINFO GROUPS, XPENDING (summary), XRANGE, TIME and MGET (bytes values)."""

    def __init__(self, streams=None, values=None, broken=()):
        self.streams = streams or {}
        self.values = values or {}
        self.broken = set(broken)
        self.calls = []

    async def time(self):
        return NOW_MS // 1000, (NOW_MS % 1000) * 1000

    async def xinfo_groups(self, key):
        self.calls.append(("xinfo", key))
        if key in self.broken:
            raise RuntimeError("NOGROUP")
        s = self.streams[key]
        return [{"name": s["group"].encode(), "pending": s["pending"], "lag": s.get("lag"),
                 "last-delivered-id": s["last"].encode()}]

    async def xpending(self, key, group):
        self.calls.append(("xpending", key))
        s = self.streams[key]
        return {"pending": s["pending"], "min": s["pel_min"].encode() if s["pending"] else None}

    async def xrange(self, key, min, max, count):
        self.calls.append(("xrange", key, min))
        assert min == f"({self.streams[key]['last']}" and max == "+" and count == 1
        first = self.streams[key].get("first_unseen")
        return [(first.encode(), {b"json": b"{}"})] if first else []

    async def mget(self, keys):
        self.calls.append(("mget", tuple(keys)))
        return [self.values.get(k) for k in keys]


def proc(*streams, ref="kdcube:host-a:11", status="healthy"):
    return {"status": status, "metadata": {"process_ref": ref,
                                           "data_bus_streams": [{"stream": s, "group": g} for s, g in streams]}}


def run(coro):
    return asyncio.run(coro)


def test_two_processes_on_one_stream_read_it_once():
    procs = [proc((BOARD, GROUP)), proc((BOARD, GROUP), ref="kdcube:host-b:12"), proc((OTHER, OTHER_GROUP), status="stale")]
    assert stream_refs(procs) == [(BOARD, GROUP)]


def test_backlog_ages_come_from_the_oldest_pending_and_the_first_unseen_entry():
    redis = FakeRedis({BOARD: {"group": GROUP, "pending": 3, "lag": 5, "last": f"{NOW_MS - 2000}-0",
                               "pel_min": f"{NOW_MS - 9000}-0", "first_unseen": f"{NOW_MS - 1500}-3"}})
    got = run(read_data_bus_pressure(redis, [proc((BOARD, GROUP))]))
    assert got == {"expected_streams": 1, "reporting_streams": 1, "pending_total": 3, "pending_oldest_age_ms": 9000,
                   "unseen_total": 5, "unseen_oldest_age_ms": 1500}


def test_an_empty_stream_is_a_read_zero_and_an_unknown_lag_leaves_the_count_out():
    redis = FakeRedis({BOARD: {"group": GROUP, "pending": 0, "lag": None, "last": f"{NOW_MS}-0"}})
    got = run(read_data_bus_pressure(redis, [proc((BOARD, GROUP))]))
    assert got["pending_total"] == 0 and got["pending_oldest_age_ms"] == 0 and got["unseen_oldest_age_ms"] == 0
    assert "unseen_total" not in got
    assert ("xpending", BOARD) not in redis.calls   # nothing pending: no XPENDING


def test_a_stream_that_cannot_be_read_leaves_every_total_out():
    redis = FakeRedis({BOARD: {"group": GROUP, "pending": 1, "lag": 0, "last": "1-0", "pel_min": "1-0"}},
                      broken=[OTHER])
    got = run(read_data_bus_pressure(redis, [proc((BOARD, GROUP), (OTHER, OTHER_GROUP))]))
    assert got == {"expected_streams": 2, "reporting_streams": 1}


def test_board_snapshots_are_read_by_each_live_process_ref_and_summed():
    prefix = "t:p"
    sample = {"publisher_epoch": "e", "sampled_at_unix_seconds": 1.0, "window_seconds": 60.0, "busy_refusals": 2,
              "busy_refusals_total": 9, "work_slots_in_use": 3, "work_slots_peak": 7, "work_slots_capacity": 7}
    a, b = f"{prefix}:{BOARD_PRESSURE_KEY}:kdcube:host-a:11", f"{prefix}:{BOARD_PRESSURE_KEY}:kdcube:host-b:12"
    redis = FakeRedis(values={a: json.dumps(sample).encode(), b: json.dumps({**sample, "busy_refusals": 0}).encode()})
    procs = [proc(), proc(ref="kdcube:host-b:12"), proc(ref="kdcube:host-c:13", status="stale")]
    got = run(read_board_pressure(redis, procs, prefix=prefix))
    assert redis.calls == [("mget", (a, b))]   # exact keys, no scan; the stale process is not expected
    assert got == {"expected_processes": 2, "reporting_processes": 2, "busy_refusals": 2.0, "work_slots_in_use": 6.0,
                   "work_slots_peak": 14.0, "work_slots_capacity": 14.0}


def test_a_process_without_a_snapshot_makes_the_board_reading_partial():
    prefix = "t:p"
    a = f"{prefix}:{BOARD_PRESSURE_KEY}:kdcube:host-a:11"
    sample = {"busy_refusals": 0, "work_slots_in_use": 0, "work_slots_peak": 0, "work_slots_capacity": 7}
    redis = FakeRedis(values={a: json.dumps(sample).encode()})
    got = run(read_board_pressure(redis, [proc(), proc(ref="kdcube:host-b:12")], prefix=prefix))
    assert got == {"expected_processes": 2, "reporting_processes": 1}


def system(data_bus=None, board=None):
    entry = {}
    if data_bus is not None:
        entry["data_bus"] = data_bus
    if board is not None:
        entry["board_pressure"] = board
    return {"components": {"proc": entry}}


def test_the_exporter_sends_a_complete_reading_with_its_counts():
    data = system({"expected_streams": 1, "reporting_streams": 1, "pending_total": 0, "pending_oldest_age_ms": 0,
                   "unseen_oldest_age_ms": 0},
                  {"expected_processes": 2, "reporting_processes": 2, "busy_refusals": 1.0, "work_slots_in_use": 6.0,
                   "work_slots_peak": 14.0, "work_slots_capacity": 14.0})
    m = extract_metrics(data, data)
    assert m["data_bus.pending.total"] == 0 and m["data_bus.pending.oldest_age_ms"] == 0
    assert m["data_bus.unseen.oldest_age_ms"] == 0 and "data_bus.unseen.total" not in m
    assert m["data_bus.reporting_streams"] == m["data_bus.expected_streams"] == 1
    assert m["board.pressure.busy_refusals"] == 1.0 and m["board.pressure.work_slots_in_use"] == 6.0
    assert m["board.pressure.reporting_processes"] == m["board.pressure.expected_processes"] == 2


def test_the_exporter_sends_only_the_counts_of_a_partial_reading():
    data = system({"expected_streams": 2, "reporting_streams": 1},
                  {"expected_processes": 2, "reporting_processes": 1})
    m = extract_metrics(data, data)
    assert {k for k in m if k.startswith(("data_bus.", "board."))} == {
        "data_bus.expected_streams", "data_bus.reporting_streams",
        "board.pressure.expected_processes", "board.pressure.reporting_processes"}


def test_no_processor_sends_no_board_or_data_bus_series():
    m = extract_metrics({}, {})
    assert not [k for k in m if k.startswith(("data_bus.", "board."))]


def test_the_data_bus_manager_lists_each_stream_it_consumes_once():
    from types import SimpleNamespace

    from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.worker import DataBusRuntimeManager

    manager = DataBusRuntimeManager.__new__(DataBusRuntimeManager)
    worker = lambda key, group: SimpleNamespace(stream=SimpleNamespace(messages_key=key, group_name=group))
    manager._workers = {"b": (None, "s", worker(BOARD, GROUP)), "o": (None, "s", worker(OTHER, OTHER_GROUP)),
                        "x": (None, "s", SimpleNamespace())}
    assert manager.stream_refs() == [{"stream": BOARD, "group": GROUP}, {"stream": OTHER, "group": OTHER_GROUP}]
