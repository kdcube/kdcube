"""An application's own counters: its settings declare them, the application gives numbers, the exporter adds them up."""
from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.sdk.solutions.chatbot.entrypoint import BaseEntrypoint
from kdcube_ai_app.apps.metrics.export_metrics import extract_metrics
from kdcube_ai_app.infra.metrics import app_counters
from kdcube_ai_app.infra.metrics.app_counters import (
    APP_COUNTERS_KEY,
    AppCountersError,
    declared_counters,
    open_app_counters,
    opened_counters,
    read_app_counters,
)

APP = "orders@1-0"
SETTINGS = {"metrics": {"counters": {"places_taken": "sum", "oldest_wait_ms": "max"}, "export_prefix": "orders.load"}}
SAMPLE = {"places_taken": 3, "oldest_wait_ms": 40}


@pytest.fixture(autouse=True)
def _nothing_opened(monkeypatch):
    monkeypatch.setattr(app_counters, "_OPENED", {})


@pytest.fixture
def written(monkeypatch):
    rows = []

    async def write(application, payload):
        rows.append((application, json.loads(payload)))

    monkeypatch.setattr(app_counters, "_write_snapshot", write)
    return rows


class FakeRedis:
    def __init__(self, values=None, broken=False):
        self.values, self.broken, self.calls = values or {}, broken, []

    async def mget(self, keys):
        self.calls.append(tuple(keys))
        if self.broken:
            raise RuntimeError("down")
        return [self.values.get(key) for key in keys]


def heartbeat(ref, *props, app=APP, status="healthy"):
    entries = [declared_counters(app, one).to_heartbeat() for one in props]
    return {"status": status, "metadata": {"process_ref": ref, "app_counters": entries}}


def key(ref, app=APP):
    return f"t:p:{APP_COUNTERS_KEY}:{app}:{ref}"


def read(redis, *processes):
    return asyncio.run(read_app_counters(redis, processes, prefix="t:p"))


def export(readings, **older):
    entry = {"app_counters": readings, **older}
    data = {"components": {"proc": entry}}
    return extract_metrics(data, data)


def test_the_entrypoint_opens_what_its_settings_declare(written):
    entrypoint = SimpleNamespace(bundle_props=SETTINGS, _named_services_bundle_id=lambda: APP)
    counters = BaseEntrypoint.app_counters(entrypoint)
    assert counters.names == ("oldest_wait_ms", "places_taken")
    assert opened_counters() == [{"application": APP, "prefix": "orders.load",
                                  "counters": {"places_taken": "sum", "oldest_wait_ms": "max"}}]
    assert asyncio.run(counters.publish(SAMPLE)) is True
    assert written == [(APP, SAMPLE)]   # the platform names the application, the application gives numbers


def test_without_a_declaration_nothing_is_written_or_expected(written):
    counters = open_app_counters(APP, {})
    assert asyncio.run(counters.publish(SAMPLE)) is False
    assert (written, opened_counters(), counters.names) == ([], [], ())


def test_settings_that_no_longer_declare_counters_and_a_removed_application_are_expected_no_longer():
    open_app_counters(APP, SETTINGS)
    open_app_counters(APP, {})
    assert opened_counters() == []
    open_app_counters(APP, SETTINGS)
    app_counters.forget_other_applications([APP])
    assert [row["application"] for row in opened_counters()] == [APP]
    app_counters.forget_other_applications(["billing@1-0"])
    assert opened_counters() == []


@pytest.mark.parametrize("metrics", [
    "on",
    {"counters": ["places"]},
    {"counters": {}},
    {"counters": {f"c{i}": "sum" for i in range(app_counters.MAX_COUNTERS + 1)}},
    {"counters": {"Places Taken": "sum"}},
    {"counters": {"expected_processes": "sum"}},
    {"counters": {"places": "average"}},
    {"counters": {"places": ["sum"]}},
    {"counters": {"places": "sum"}, "export_prefix": "orders"},
    {"counters": {"places": "sum"}, "export_prefix": 7},
    {"export_prefix": "orders.load"},
    # the platform's own names, and another application's default
    *({"counters": {"places": "sum"}, "export_prefix": f"{own}.load"}
      for own in ("proc", "ingress", "data_bus", "throttling", "app")),
])
def test_a_declaration_that_cannot_be_used_counts_as_none_and_is_said(metrics, caplog, written):
    with pytest.raises(AppCountersError):
        declared_counters(APP, {"metrics": metrics})
    open_app_counters(APP, SETTINGS)
    with caplog.at_level(logging.WARNING):
        counters = open_app_counters(APP, {"metrics": metrics})   # the application goes on
    assert "Declaration ignored" in caplog.text
    assert opened_counters() == [] and asyncio.run(counters.publish(SAMPLE)) is False and written == []


@pytest.mark.parametrize("values", [
    {"places_taken": 1}, {**SAMPLE, "more": 1}, {**SAMPLE, "places_taken": True}, {**SAMPLE, "places_taken": "a name"},
    {**SAMPLE, "places_taken": float("nan")},
])
def test_a_snapshot_is_exactly_the_declared_counters_and_numbers_only(values, written):
    with pytest.raises(AppCountersError) as caught:
        asyncio.run(open_app_counters(APP, SETTINGS).publish(values))
    assert written == [] and "a name" not in str(caught.value)


def test_the_processes_are_added_up_as_declared_by_exact_key():
    redis = FakeRedis({key("a"): json.dumps(SAMPLE).encode(), key("b"): b'{"places_taken": 4, "oldest_wait_ms": 7}'})
    readings = read(redis, heartbeat("a", SETTINGS), heartbeat("b", SETTINGS), heartbeat("old", SETTINGS, status="stale"),
                    heartbeat("without"))
    assert redis.calls == [(key("a"), key("b"))]   # one read, no scan; only processes that opened the counters
    assert export(readings) == {"orders.load.expected_processes": 2, "orders.load.reporting_processes": 2,
                                "orders.load.places_taken": 7, "orders.load.oldest_wait_ms": 40}


@pytest.mark.parametrize("second", [None, b"not json", b'{"places_taken": 1}', b'{"places_taken": 1, "oldest_wait_ms": null}'])
def test_a_partial_minute_sends_only_the_two_counts(second):
    redis = FakeRedis({key("a"): json.dumps(SAMPLE).encode(), key("b"): second})
    assert export(read(redis, heartbeat("a", SETTINGS), heartbeat("b", SETTINGS))) == {
        "orders.load.expected_processes": 2, "orders.load.reporting_processes": 1}


def test_a_failed_read_and_two_settings_side_by_side_send_no_values():
    nobody = {"orders.load.expected_processes": 1, "orders.load.reporting_processes": 0}
    assert export(read(FakeRedis(broken=True), heartbeat("a", SETTINGS))) == nobody
    changed = {"metrics": {**SETTINGS["metrics"], "counters": {"places_taken": "max", "oldest_wait_ms": "max"}}}
    redis = FakeRedis({key("a"): json.dumps(SAMPLE), key("b"): json.dumps(SAMPLE)})
    mixed = export(read(redis, heartbeat("a", SETTINGS), heartbeat("b", changed)))
    assert mixed == {**nobody, "orders.load.expected_processes": 2} and redis.calls == []


def test_an_entry_in_a_heartbeat_that_cannot_be_used_is_left_out():
    broken = heartbeat("a", SETTINGS)
    broken["metadata"]["app_counters"][0]["prefix"] = "proc.queue"
    broken["metadata"]["app_counters"].append("text")
    assert read(FakeRedis(), broken) == []


def test_without_a_prefix_the_name_comes_from_the_application():
    plain = {"metrics": {"counters": {"places": "sum"}}}
    readings = read(FakeRedis({key("a"): b'{"places": 2}'}), heartbeat("a", plain))
    assert export(readings)["app.orders_1_0.places"] == 2


def test_two_applications_with_one_prefix_are_not_mixed():
    other = "billing@1-0"
    redis = FakeRedis({key("a"): json.dumps(SAMPLE), key("a", other): json.dumps(SAMPLE)})
    process = heartbeat("a", SETTINGS)
    process["metadata"]["app_counters"] += heartbeat("a", SETTINGS, app=other)["metadata"]["app_counters"]
    assert export(read(redis, process)) == {}


def test_an_older_way_to_the_same_names_holds_until_the_application_reports():
    older = {"board_pressure": {"expected_processes": 1, "reporting_processes": 1, "busy_refusals": 1.0,
                                "work_slots_in_use": 2.0, "work_slots_peak": 3.0, "work_slots_capacity": 7.0}}
    before = export([], **older)
    prefix = next(iter(before)).rsplit(".", 1)[0]
    same = {"metrics": {"counters": {"work_slots_peak": "sum"}, "export_prefix": prefix}}
    silent = read(FakeRedis(), heartbeat("a", same))
    assert export(silent, **older) == before
    reporting = read(FakeRedis({key("a"): b'{"work_slots_peak": 5}'}), heartbeat("a", same))
    assert export(reporting, **older) == {f"{prefix}.expected_processes": 1, f"{prefix}.reporting_processes": 1,
                                          f"{prefix}.work_slots_peak": 5}


def test_the_snapshot_is_written_under_the_key_the_exporter_reads(monkeypatch):
    from kdcube_ai_app.apps.chat.sdk import config
    from kdcube_ai_app.infra.redis import client, factory

    kept = {}

    class Redis(FakeRedis):
        async def set(self, name, payload, ex):
            kept[name] = (payload, ex)

    monkeypatch.setattr(config, "get_settings", lambda: SimpleNamespace(TENANT="t", PROJECT="p", REDIS_URL="redis://x"))
    monkeypatch.setattr(client, "get_async_redis_client", lambda _url: Redis())
    monkeypatch.setattr(factory, "redis_client_name_prefix", lambda: "kdcube:host:1")
    asyncio.run(open_app_counters(APP, SETTINGS).publish(SAMPLE))
    [(name, (payload, seconds))] = kept.items()
    assert name == key("kdcube:host:1") and seconds == app_counters.SNAPSHOT_TTL_SECONDS
    assert export(read(FakeRedis({name: payload}), heartbeat("kdcube:host:1", SETTINGS)))["orders.load.places_taken"] == 3
