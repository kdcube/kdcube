"""W470: /metrics/combined answered 500 in Redis mode on the circuit breakers' stats objects."""
import json
import time

import pytest
from fastapi.encoders import jsonable_encoder
from fastapi.testclient import TestClient

from kdcube_ai_app.apps.metrics import web_app
from kdcube_ai_app.infra.gateway.circuit_breaker import CircuitBreakerStats, CircuitState


def _stats(state=CircuitState.OPEN) -> CircuitBreakerStats:
    now = time.time()
    return CircuitBreakerStats(
        name="chat", state=state, failure_count=3, success_count=1, last_failure_time=now,
        last_success_time=None, total_requests=10, total_failures=3, opened_at=now, last_state_change=now,
        consecutive_failures=3, consecutive_successes=0, current_window_failures=2, half_open_calls=0)


def test_a_stats_object_is_plain_json_and_reads_as_fastapis_encoder_gives_it():
    stats = _stats()
    plain = stats.to_dict()
    assert json.loads(json.dumps(plain)) == plain
    assert plain["state"] == "open"
    assert plain == jsonable_encoder(stats)   # /metrics/ingress/system answers the same values as before


def _client(monkeypatch, system):
    async def collect(_app):
        return system
    monkeypatch.setattr(web_app, "METRICS_MODE", "redis")
    monkeypatch.setattr(web_app, "_collect_system_redis", collect)
    return TestClient(web_app.app)   # no `with`: the lifespan (Redis, exporters) is not started


@pytest.mark.parametrize("shape", ["stats-objects", "plain"])
def test_combined_answers_200_with_the_circuit_breakers_as_plain_json(monkeypatch, shape):
    # stats-objects: as compute_system_monitoring returned them before W470; plain: as it returns them now
    stats = _stats()
    circuit_breakers = {"chat": stats if shape == "stats-objects" else stats.to_dict()}
    response = _client(monkeypatch, {"circuit_breakers": circuit_breakers}).get("/metrics/combined")

    assert response.status_code == 200
    body = response.json()
    assert body["mode"] == "redis"
    assert body["system"]["circuit_breakers"]["chat"]["state"] == "open"
    assert body["system"]["circuit_breakers"]["chat"]["failure_count"] == 3


def test_compute_system_monitoring_turns_the_stats_into_plain_values():
    """The source change: every reader of compute_system_monitoring, the ingress monitoring endpoint included."""
    import inspect

    from kdcube_ai_app.infra.metrics import system_monitoring

    source = inspect.getsource(system_monitoring.compute_system_monitoring)
    assert "stats.to_dict()" in source and "get_all_stats()" in source
