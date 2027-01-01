# SPDX-License-Identifier: MIT
"""Day-scan behavior of AccountingAggregator: bounded-concurrency reads produce
the same daily aggregate as the previous sequential loop, and a recompute pass
overwrites a stale partial aggregate (the intra-day today-refresh contract)."""
from __future__ import annotations

import asyncio
import json
from datetime import date

import pytest

from kdcube_ai_app.infra.accounting.aggregator import AccountingAggregator
from kdcube_ai_app.storage.storage import StorageUnavailableError, create_storage_backend


def _event(user, model, inp, out, ts):
    return {
        "event_id": f"ev-{user}-{model}-{ts}",
        "timestamp": ts,
        "service_type": "llm",
        "provider": "anthropic",
        "model_or_service": model,
        "user_id": user,
        "context": {"user_id": user},
        "usage": {"input_tokens": inp, "output_tokens": out, "requests": 1},
        "metadata": {"agent_name": "main"},
    }


def _write_raw(backend_root, tenant, project, day_label, events):
    day_dir = backend_root / "accounting" / tenant / project / day_label / "llm" / "grp"
    day_dir.mkdir(parents=True, exist_ok=True)
    for i, ev in enumerate(events):
        (day_dir / f"e{i}.json").write_text(json.dumps(ev))


@pytest.fixture()
def storage(tmp_path):
    return tmp_path, create_storage_backend(f"file://{tmp_path}")


def test_day_scan_aggregates_all_users_with_bounded_reads(storage):
    root, backend = storage
    events = (
        [_event("alice", "claude-sonnet-4-5", 100, 10, f"2026-07-21T0{h}:00:00Z") for h in range(5)]
        + [_event("bob", "claude-opus-4-8", 200, 20, "2026-07-21T09:00:00Z")]
    )
    _write_raw(root, "t", "p", "2026.07.21", events)

    agg = AccountingAggregator(backend, read_concurrency=4)
    result = asyncio.run(agg.aggregate_daily_for_project(tenant_id="t", project_id="p", day=date(2026, 7, 21)))

    assert result is not None
    users = json.loads((root / "analytics/t/p/accounting/daily/2026/07/21/users.json").read_text())
    per_user = {u["user_id"]: u for u in users["users"]}
    assert set(per_user) == {"alice", "bob"}
    assert per_user["alice"]["event_count"] == 5
    assert per_user["alice"]["total"]["input_tokens"] == 500
    assert per_user["bob"]["total"]["output_tokens"] == 20
    bob_models = {r["model"] for r in per_user["bob"]["rollup"]}
    assert bob_models == {"claude-opus-4-8"}


def test_recompute_overwrites_partial_day(storage):
    """The today-refresh contract: a second aggregation pass with more events
    must replace the earlier (partial) aggregate, not be skipped."""
    root, backend = storage
    _write_raw(root, "t", "p", "2026.07.21", [_event("alice", "claude-sonnet-4-5", 100, 10, "2026-07-21T08:00:00Z")])
    agg = AccountingAggregator(backend, read_concurrency=4)

    asyncio.run(agg.aggregate_daily_range_for_project(
        tenant_id="t", project_id="p", date_from="2026-07-21", date_to="2026-07-21", skip_existing=True))
    users1 = {u["user_id"]: u for u in json.loads((root / "analytics/t/p/accounting/daily/2026/07/21/users.json").read_text())["users"]}
    assert users1["alice"]["event_count"] == 1

    # more spend arrives during the day
    _write_raw(root, "t", "p", "2026.07.21", [
        _event("alice", "claude-sonnet-4-5", 100, 10, "2026-07-21T08:00:00Z"),
        _event("alice", "claude-sonnet-4-5", 300, 30, "2026-07-21T11:00:00Z"),
    ])

    # skip_existing=True would keep the stale aggregate...
    asyncio.run(agg.aggregate_daily_range_for_project(
        tenant_id="t", project_id="p", date_from="2026-07-21", date_to="2026-07-21", skip_existing=True))
    stale = {u["user_id"]: u for u in json.loads((root / "analytics/t/p/accounting/daily/2026/07/21/users.json").read_text())["users"]}
    assert stale["alice"]["event_count"] == 1

    # ...recompute (skip_existing=False) refreshes it
    asyncio.run(agg.aggregate_daily_range_for_project(
        tenant_id="t", project_id="p", date_from="2026-07-21", date_to="2026-07-21", skip_existing=False))
    fresh = {u["user_id"]: u for u in json.loads((root / "analytics/t/p/accounting/daily/2026/07/21/users.json").read_text())["users"]}
    assert fresh["alice"]["event_count"] == 2
    assert fresh["alice"]["total"]["input_tokens"] == 400


def test_usage_by_user_aggregates_only_never_raw_scans(storage):
    """Latency contract for user-facing spend views: with aggregates_only=True,
    a window with no aggregate coverage returns {} instead of falling back to
    the raw event scan (which reads every event file in the window)."""
    from kdcube_ai_app.infra.accounting.calculator import RateCalculator

    root, backend = storage
    # raw events exist, but NO aggregates were computed for this window
    _write_raw(root, "t", "p", "2026.07.21", [_event("alice", "claude-sonnet-4-5", 100, 10, "2026-07-21T08:00:00Z")])
    calc = RateCalculator(backend, base_path="accounting", agg_base="analytics")

    res = asyncio.run(calc.usage_by_user(
        tenant_id="t", project_id="p", date_from="2026-07-21", date_to="2026-07-21",
        aggregates_only=True))
    assert res == {}

    # once the day is aggregated, the same call serves data from aggregates
    agg = AccountingAggregator(backend)
    asyncio.run(agg.aggregate_daily_for_project(tenant_id="t", project_id="p", day=date(2026, 7, 21)))
    res2 = asyncio.run(calc.usage_by_user(
        tenant_id="t", project_id="p", date_from="2026-07-21", date_to="2026-07-21",
        aggregates_only=True))
    assert "alice" in res2 and res2["alice"]["rollup"]


def _event_for_app(user, bundle_id, model, inp, out, ts, cost=None):
    ev = _event(user, model, inp, out, ts)
    ev["event_id"] = f"ev-{user}-{bundle_id}-{model}-{ts}"
    ev["app_bundle_id"] = bundle_id
    if cost is not None:
        ev["usage"]["cost_usd"] = cost
    return ev


def test_day_scan_writes_per_app_aggregates(storage):
    """The app dimension: events group by their app_bundle_id into apps.json,
    and usage_by_app serves them from aggregates (keyed by the technical
    bundle id)."""
    from kdcube_ai_app.infra.accounting.calculator import RateCalculator

    root, backend = storage
    _write_raw(root, "t", "p", "2026.07.21", [
        _event_for_app("alice", "news@2026-05-20-12-05", "claude-opus-4-8", 100, 10, "2026-07-21T08:00:00Z"),
        _event_for_app("alice", "workspace@2026-03-31-13-36", "claude-sonnet-4-5", 200, 20, "2026-07-21T09:00:00Z"),
        _event_for_app("bob", "news@2026-05-20-12-05", "claude-opus-4-8", 300, 30, "2026-07-21T10:00:00Z"),
    ])
    agg = AccountingAggregator(backend)
    asyncio.run(agg.aggregate_daily_for_project(tenant_id="t", project_id="p", day=date(2026, 7, 21)))

    apps = json.loads((root / "analytics/t/p/accounting/daily/2026/07/21/apps.json").read_text())
    assert apps["dimension"] == "app"
    by_id = {a["bundle_id"]: a for a in apps["apps"]}
    assert set(by_id) == {"news@2026-05-20-12-05", "workspace@2026-03-31-13-36"}
    assert by_id["news@2026-05-20-12-05"]["event_count"] == 2
    assert by_id["news@2026-05-20-12-05"]["total"]["input_tokens"] == 400

    calc = RateCalculator(backend, base_path="accounting", agg_base="analytics")
    res = asyncio.run(calc.usage_by_app(
        tenant_id="t", project_id="p", date_from="2026-07-21", date_to="2026-07-21",
        aggregates_only=True))
    assert set(res) == {"news@2026-05-20-12-05", "workspace@2026-03-31-13-36"}
    assert res["news@2026-05-20-12-05"]["event_count"] == 2


def test_cost_estimate_uses_reported_cost_without_price_entry():
    """A rollup line whose model has no price-table entry but carries reported
    cost (spent.cost_usd — e.g. a self-reporting runtime) must be priced at the
    reported amount, matching the settlement path — not $0."""
    from kdcube_ai_app.apps.chat.ingress.opex.opex import _compute_cost_estimate

    rollup = [
        {"service": "llm", "provider": "anthropic", "model": "unknown",
         "spent": {"input": 1000, "output": 100, "cost_usd": 0.305}},
        {"service": "llm", "provider": "nobody", "model": "no-price-no-cost",
         "spent": {"input": 1000, "output": 100}},
    ]
    est = _compute_cost_estimate(rollup)
    by_model = {b["model"]: b["cost_usd"] for b in est["breakdown"]}
    assert by_model["unknown"] == 0.305
    assert by_model["no-price-no-cost"] == 0.0
    assert abs(est["total_cost_usd"] - 0.305) < 1e-9


@pytest.mark.parametrize("failure", [StorageUnavailableError("x", retryable=True, code="SlowDown"), PermissionError("x"), OSError("x")],
                         ids=["store", "right", "disk"])
@pytest.mark.parametrize("folder", ["2026.07.21", "llm", "grp"])
def test_a_day_is_not_written_when_its_events_could_not_be_listed(storage, folder, failure):
    root, backend = storage
    _write_raw(root, "t", "p", "2026.07.21", [_event("alice", "claude-sonnet-4-5", 100, 10, "2026-07-21T01:00:00Z")])
    real = backend.list_dir_a

    async def list_dir_a(path):
        if path.endswith(folder):
            raise failure
        return await real(path)

    backend.list_dir_a = list_dir_a
    agg = AccountingAggregator(backend)
    with pytest.raises(type(failure)):
        asyncio.run(agg.aggregate_daily_for_project(tenant_id="t", project_id="p", day=date(2026, 7, 21)))
    assert not (root / "analytics").exists()


@pytest.mark.parametrize("failure, written", [
    (StorageUnavailableError("x", retryable=True, code="SlowDown"), False), (PermissionError("x"), False),
    (FileNotFoundError("x"), True), (UnicodeDecodeError("utf-8", b"x", 0, 1, "x"), True)], ids=["store", "right", "gone", "no text"])
def test_an_event_the_store_cannot_hand_over_leaves_the_day_unwritten_and_a_broken_one_is_left_out(storage, failure, written):
    root, backend = storage
    events = [_event(who, "claude-sonnet-4-5", 100, 10, f"2026-07-21T0{n}:00:00Z") for n, who in enumerate(("alice", "bob"), 1)]
    _write_raw(root, "t", "p", "2026.07.21", events)
    real, seen = backend.read_text_a, []

    async def read_text_a(path, *rest):
        if path.startswith("accounting/"):
            seen.append(path)
            if len(seen) == 1:
                raise failure
        return await real(path, *rest)

    backend.read_text_a = read_text_a
    day = AccountingAggregator(backend).aggregate_daily_for_project(tenant_id="t", project_id="p", day=date(2026, 7, 21))
    if written:
        asyncio.run(day)
    else:
        with pytest.raises(type(failure)):
            asyncio.run(day)
    assert seen and (root / "analytics").exists() is written


def test_a_turns_cost_is_still_answered_when_its_events_could_not_be_listed(storage, caplog):
    """The turn goes on; the log says that its usage is too low."""
    from kdcube_ai_app.infra.accounting.calculator import AccountingCalculator, AccountingQuery

    _, backend = storage

    async def unavailable(*_args):
        raise StorageUnavailableError("accounting", retryable=True, code="SlowDown")

    backend.list_dir_a = backend.list_with_prefix_a = unavailable
    calc = AccountingCalculator(backend, base_path="accounting")

    async def paths():
        query = AccountingQuery(tenant_id="t", project_id="p", user_id="u", conversation_id="c", turn_id="t1")
        return [p async for p in calc._iter_event_paths(query)] + [p async for p in calc._iter_files_in_group("g", query)]

    with caplog.at_level("ERROR"):
        assert asyncio.run(paths()) == []
    assert "usage is reported too low" in caplog.text
