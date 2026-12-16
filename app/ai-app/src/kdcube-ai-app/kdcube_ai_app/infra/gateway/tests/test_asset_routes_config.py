# SPDX-License-Identifier: MIT
"""``asset_routes`` is explicit and finite, or off; a misconfiguration is refused, never unlimited."""

from __future__ import annotations

import copy
from types import SimpleNamespace

import pytest

from kdcube_ai_app.infra.gateway import config as gateway_config
from kdcube_ai_app.infra.gateway.asset_routes import AssetTarget, parse_asset_routes

LIMITS = {
    "anonymous": {"burst": 60, "hourly": 600},
    "external": {"burst": 60, "hourly": 600},
    "registered": {"burst": 120, "hourly": 2400},
    "paid": {"burst": 120, "hourly": 2400},
    "privileged": {"burst": 240, "hourly": 4800},
    "aggregate": {"burst": 3000, "hourly": 60000},
}
BLOCK = {
    "targets": [
        {"kind": "site", "site": "project-board"},
        {"kind": "widget", "bundle": "problem-board@1-0", "widget": "problem_board"},
        {"kind": "site_root", "host": "app.example.com", "site": "project-board"},
    ],
    "limits": LIMITS,
    "max_in_flight_per_process": 32,
}


def _block(**changes):
    block = copy.deepcopy(BLOCK)
    block.update(changes)
    return block


def test_a_valid_block_lists_exactly_its_targets_and_finite_limits():
    settings = parse_asset_routes(BLOCK)
    assert settings.enabled
    assert settings.targets == (
        AssetTarget(kind="site", site="project-board"),
        AssetTarget(kind="widget", bundle="problem-board@1-0", widget="problem_board"),
        AssetTarget(kind="site_root", host="app.example.com", site="project-board"),
    )
    assert settings.limit_for("registered").burst == 120
    assert settings.aggregate.hourly == 60000
    assert settings.max_in_flight_per_process == 32
    assert parse_asset_routes(settings.to_dict()) == settings


@pytest.mark.parametrize("payload", [None, {}, {"targets": []}])
def test_absent_or_empty_is_off_not_unlimited(payload):
    settings = parse_asset_routes(payload)
    assert not settings.enabled
    assert settings.limit_for("registered") is None
    assert settings.to_dict() == {}


@pytest.mark.parametrize(
    "mutate",
    [
        lambda b: b["limits"].pop("anonymous"),
        lambda b: b["limits"].pop("aggregate"),
        lambda b: b["limits"]["registered"].update(burst=-1),
        lambda b: b["limits"]["privileged"].update(hourly=-1),
        lambda b: b["limits"]["paid"].update(burst=0),
        lambda b: b["limits"]["paid"].update(hourly="100"),
        lambda b: b["limits"]["paid"].update(burst=True),
        lambda b: b["limits"].update(admin={"burst": 1, "hourly": 1}),
        lambda b: b.pop("limits"),
        lambda b: b.pop("max_in_flight_per_process"),
        lambda b: b.update(max_in_flight_per_process=-1),
        lambda b: b["targets"].append({"kind": "static", "bundle": "x"}),
        lambda b: b["targets"].append({"kind": "site", "site": "../x"}),
        lambda b: b["targets"].append({"kind": "widget", "bundle": "a/b", "widget": "w"}),
        lambda b: b["targets"].append({"kind": "site_root", "host": "app.example.com", "site": "other"}),
        lambda b: b["targets"].append({"kind": "site", "site": "project-board"}),
    ],
)
def test_an_invalid_block_is_refused(mutate):
    block = copy.deepcopy(BLOCK)
    mutate(block)
    with pytest.raises(ValueError):
        parse_asset_routes(block)


def _raw(asset_routes):
    return {"tenant": "t", "project": "p", "redis_url": "redis://localhost:1/0", "asset_routes": asset_routes}


def test_proc_reads_only_its_own_block_and_ingress_never_borrows_it():
    raw = _raw({"proc": BLOCK})
    assert gateway_config.parse_gateway_config_for_component(raw, "proc").asset_routes.enabled
    assert not gateway_config.parse_gateway_config_for_component(raw, "ingress").asset_routes.enabled


def test_an_invalid_block_refuses_the_whole_configuration():
    raw = _raw({"proc": _block(limits={**LIMITS, "registered": {"burst": -1, "hourly": 10}})})
    with pytest.raises(ValueError):
        gateway_config.parse_gateway_config_for_component(raw, "proc")


def test_the_cache_round_trip_and_a_live_update_keep_the_block():
    cfg = gateway_config.parse_gateway_config_for_component(_raw({"proc": BLOCK}), "proc")
    serialized = gateway_config._serialize_gateway_config(cfg)
    assert serialized["asset_routes"]["max_in_flight_per_process"] == 32
    again = gateway_config.parse_gateway_config_for_component(serialized, "proc")
    assert again.asset_routes == cfg.asset_routes

    current = gateway_config.parse_gateway_config_for_component(_raw(None), "proc")
    assert not current.asset_routes.enabled
    gateway = SimpleNamespace(
        gateway_config=current,
        rate_limiter=SimpleNamespace(),
        backpressure_manager=SimpleNamespace(),
        throttling_monitor=SimpleNamespace(),
        circuit_manager=SimpleNamespace(
            get_circuit_breaker=lambda name, cfg=None: SimpleNamespace(),
        ),
        refresh_capacity_calculation=lambda: None,
    )
    gateway_config.apply_gateway_config_snapshot(gateway, cfg)
    assert gateway.gateway_config.asset_routes == cfg.asset_routes
