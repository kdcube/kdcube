"""One failed round never silences the exporter; the optional service.up value and the additional regions."""
import asyncio
import sys
from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.metrics import web_app
from kdcube_ai_app.apps.metrics.export_metrics import service_up


def _app():
    return SimpleNamespace(state=SimpleNamespace(metrics_stop=asyncio.Event()))


def _run_loop(monkeypatch, collect, *, rounds, on_start=True):
    """Runs the scheduler until `rounds` rounds have been sent; returns what was sent."""
    sent = []

    async def scenario():
        app = _app()

        async def send(metrics):
            sent.append(metrics)
            if len(sent) >= rounds:
                app.state.metrics_stop.set()

        monkeypatch.setattr(web_app, "_collect_metrics", collect)
        monkeypatch.setattr(web_app, "_send_metrics", send)
        monkeypatch.setattr(web_app, "EXPORT_INTERVAL_SEC", 0.001)
        monkeypatch.setattr(web_app, "EXPORT_ON_START", on_start)
        await asyncio.wait_for(web_app._scheduler_loop(app), timeout=5)

    asyncio.run(scenario())
    return sent


@pytest.mark.parametrize("on_start", [True, False])
def test_the_next_round_goes_out_after_an_error(monkeypatch, on_start):
    calls = []

    async def collect(_app):
        calls.append(1)
        if len(calls) == 1:
            raise ConnectionError("made up")
        return {"round": float(len(calls))}

    assert _run_loop(monkeypatch, collect, rounds=2, on_start=on_start) == [{"round": 2.0}, {"round": 3.0}]


def test_the_next_round_goes_out_after_a_reading_that_hangs(monkeypatch):
    calls = []
    monkeypatch.setattr(web_app, "COLLECT_TIMEOUT_SEC", 0.05)

    async def collect(_app):
        calls.append(1)
        if len(calls) == 1:
            await asyncio.Event().wait()
        return {"round": float(len(calls))}

    assert _run_loop(monkeypatch, collect, rounds=1) == [{"round": 2.0}]


def test_stopping_the_service_still_ends_the_loop(monkeypatch):
    async def scenario():
        async def collect(_app):
            await asyncio.Event().wait()

        monkeypatch.setattr(web_app, "_collect_metrics", collect)
        monkeypatch.setattr(web_app, "EXPORT_ON_START", True)
        task = asyncio.create_task(web_app._scheduler_loop(_app()))
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)

    asyncio.run(scenario())


# ── Destinations ────────────────────────────────────────────────────────────


def _cloudwatch(monkeypatch, *, main="eu-west-1", also=(), broken=()):
    sent = {}

    class Client:
        def __init__(self, region):
            self.region = region

        def put_metric_data(self, Namespace, MetricData):
            if self.region in broken:
                raise RuntimeError(f"{self.region} is away")
            sent.setdefault(self.region, []).append({item["MetricName"]: item["Value"] for item in MetricData})

    monkeypatch.setitem(sys.modules, "boto3",
                        SimpleNamespace(client=lambda _name, region_name=None: Client(region_name)))
    monkeypatch.setattr(web_app, "CLOUDWATCH_ENABLED", True)
    monkeypatch.setattr(web_app, "CLOUDWATCH_REGION", main)
    monkeypatch.setattr(web_app, "CLOUDWATCH_ALSO_REGIONS", list(also))
    return sent


def test_without_the_setting_only_the_one_region_gets_the_metrics(monkeypatch):
    sent = _cloudwatch(monkeypatch)
    asyncio.run(web_app._send_metrics({"service.up": 1.0}))
    assert sent == {"eu-west-1": [{"service/up": 1.0}]}


def test_the_additional_regions_get_the_same_metrics_and_the_main_one_only_once(monkeypatch):
    sent = _cloudwatch(monkeypatch, also=["us-east-1", "eu-west-1"])
    asyncio.run(web_app._send_metrics({"service.up": 1.0, "proc.queue.total": 3.0}))
    same = {"service/up": 1.0, "proc/queue/total": 3.0}
    assert sent == {"eu-west-1": [same], "us-east-1": [same]}


@pytest.mark.parametrize("broken,left", [("eu-west-1", "us-east-1"), ("us-east-1", "eu-west-1")])
def test_a_failing_region_stops_no_other_destination_and_is_reported(monkeypatch, broken, left):
    sent = _cloudwatch(monkeypatch, also=["us-east-1"], broken=[broken])
    pushed = []

    async def push(metrics):
        pushed.append(metrics)

    monkeypatch.setattr(web_app, "_export_prometheus", push)
    with pytest.raises(RuntimeError, match=broken):   # so that /metrics/export never answers a false "ok"
        asyncio.run(web_app._send_metrics({"service.up": 1.0}))
    assert list(sent) == [left] and pushed == [{"service.up": 1.0}]


# ── service.up ──────────────────────────────────────────────────────────────


def _system(**instances):
    """_system(proc=[["healthy"], ["stale"]]): per component, its instances with their processes' statuses."""
    return {"components": {name: {"instances": [{"statuses": statuses} for statuses in value]}
                           for name, value in instances.items()}}


@pytest.mark.parametrize("ingress,proc,expected", [
    ([["healthy"]], [["healthy"], ["healthy"]], 1.0),
    ([["healthy"]], [["healthy", "degraded", "unhealthy"]], 1.0),   # busy processes report, and more than enough do
    ([["healthy"]], [["healthy"]], 0.0),                            # the second server left no trace
    ([["healthy"]], [["healthy"], ["stale"]], 0.0),
    ([], [["healthy"], ["healthy"]], 0.0),
])
def test_service_up_is_1_only_when_enough_processes_report(ingress, proc, expected):
    system = _system(ingress=ingress, proc=proc)
    assert service_up(system, system, min_ingress=1, min_proc=2) == expected


def test_service_up_is_left_out_without_a_minimum_or_without_a_reading():
    system = _system(ingress=[["healthy"]], proc=[["healthy"]])
    assert service_up(system, system, min_ingress=0, min_proc=0) is None
    assert service_up(system, None, min_ingress=1, min_proc=1) is None
    assert service_up({}, {}, min_ingress=1, min_proc=0) is None
    assert service_up(system, None, min_ingress=1, min_proc=0) == 1.0   # proc isn't watched, so it isn't missed


def test_the_exporter_sends_service_up_only_when_a_minimum_is_set(monkeypatch):
    system = _system(ingress=[["healthy"]], proc=[["healthy"]])
    assert (web_app.UP_MIN_INGRESS, web_app.UP_MIN_PROC, web_app.CLOUDWATCH_ALSO_REGIONS) == (0, 0, [])
    assert "service.up" not in web_app._metrics_from(system, system)
    monkeypatch.setattr(web_app, "UP_MIN_PROC", 1)
    assert web_app._metrics_from(system, system)["service.up"] == 1.0
