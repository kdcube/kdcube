# SPDX-License-Identifier: MIT
"""``pressed_routes`` names exact addresses and finite reserves, or is off; a misconfiguration is refused."""

from __future__ import annotations

import copy
from types import SimpleNamespace

import pytest

from kdcube_ai_app.infra.gateway import config as gateway_config
from kdcube_ai_app.infra.gateway.pressed_routes import parse_pressed_routes

BLOCK = {
    "routes": [
        {"bundle": "shop@1-0", "public": "consent/decision", "method": "POST"},
        {"bundle": "shop@1-0", "operation": "confirm_order"},
    ],
    "limits": {"registered": {"burst": 20, "hourly": 200}, "paid": {"burst": 20, "hourly": 200}},
}
APPS = "/api/integrations/bundles/t/p/"


def _names(settings, method, path, *, tenant="t", project="p"):
    return settings.names(method, path, tenant=tenant, project=project)


def test_a_listed_address_is_named_with_its_method_and_an_operation_with_its_csrf_read():
    settings = parse_pressed_routes(BLOCK)
    assert settings.enabled
    assert _names(settings, "POST", APPS + "shop@1-0/public/consent/decision")
    assert _names(settings, "POST", APPS + "shop@1-0/operations/confirm_order")
    assert _names(settings, "GET", APPS + "shop@1-0/operations/confirm_order/csrf")
    assert parse_pressed_routes(settings.to_dict()) == settings


@pytest.mark.parametrize(
    "method, path",
    [
        ("GET", APPS + "shop@1-0/public/consent/decision"),
        ("GET", APPS + "shop@1-0/operations/confirm_order"),
        ("POST", APPS + "shop@1-0/operations/confirm_order/csrf"),
        ("POST", APPS + "shop@1-0/operations/confirm_order_list"),
        ("POST", APPS + "shop@1-0/public/consent/decision/more"),
        ("POST", APPS + "shop@1-0/public/consent"),
        ("POST", APPS + "other@1-0/operations/confirm_order"),
        ("POST", "/api/integrations/bundles/t/other/shop@1-0/operations/confirm_order"),
        ("POST", "/elsewhere" + APPS + "shop@1-0/operations/confirm_order"),
    ],
)
def test_every_other_call_is_not_named(method, path):
    assert not _names(parse_pressed_routes(BLOCK), method, path)


def test_without_a_tenant_or_project_nothing_is_named():
    settings = parse_pressed_routes(BLOCK)
    path = "/api/integrations/bundles///shop@1-0/operations/confirm_order"
    assert not _names(settings, "POST", path, tenant="", project="")


@pytest.mark.parametrize("payload", [None, {}, {"routes": []}])
def test_absent_or_empty_is_off(payload):
    settings = parse_pressed_routes(payload)
    assert not settings.enabled
    assert settings.limit_for("registered") is None
    assert settings.to_dict() == {}


def test_a_role_without_a_limit_has_no_reserve():
    settings = parse_pressed_routes(BLOCK)
    assert settings.limit_for("registered").burst == 20
    assert settings.limit_for("anonymous") is None


@pytest.mark.parametrize(
    "mutate",
    [
        lambda b: b.pop("limits"),
        lambda b: b.update(limits={}),
        lambda b: b["limits"]["paid"].update(burst=-1),
        lambda b: b["limits"]["paid"].update(hourly=0),
        lambda b: b["limits"]["paid"].update(burst="20"),
        lambda b: b["limits"]["paid"].update(burst=True),
        lambda b: b["limits"]["paid"].pop("hourly"),
        lambda b: b["limits"].update(admin={"burst": 1, "hourly": 1}),
        lambda b: b.update(targets=[]),
        lambda b: b["routes"].append({"bundle": "shop@1-0", "operation": "confirm_order"}),
        lambda b: b["routes"].append({"bundle": "shop@1-0"}),
        lambda b: b["routes"].append({"bundle": "shop@1-0", "operation": "x", "public": "y", "method": "POST"}),
        lambda b: b["routes"].append({"bundle": "shop@1-0", "operation": "x", "method": "POST"}),
        lambda b: b["routes"].append({"bundle": "shop@1-0", "operation": ".*"}),
        lambda b: b["routes"].append({"bundle": "a/b", "operation": "x"}),
        lambda b: b["routes"].append({"bundle": "shop@1-0", "public": "a/../b", "method": "POST"}),
        lambda b: b["routes"].append({"bundle": "shop@1-0", "public": "/a", "method": "POST"}),
        lambda b: b["routes"].append({"bundle": "shop@1-0", "public": "a", "method": "DELETE"}),
        lambda b: b["routes"].append({"bundle": "shop@1-0", "public": "a"}),
        lambda b: b["routes"].append("shop"),
    ],
)
def test_an_invalid_block_is_refused(mutate):
    block = copy.deepcopy(BLOCK)
    mutate(block)
    with pytest.raises(ValueError):
        parse_pressed_routes(block)


def _raw(pressed_routes):
    return {"tenant": "t", "project": "p", "redis_url": "redis://localhost:1/0", "pressed_routes": pressed_routes}


def test_proc_reads_its_own_block_and_an_invalid_one_refuses_the_configuration():
    raw = _raw({"proc": BLOCK})
    assert gateway_config.parse_gateway_config_for_component(raw, "proc").pressed_routes.enabled
    assert not gateway_config.parse_gateway_config_for_component(raw, "ingress").pressed_routes.enabled
    with pytest.raises(ValueError):
        gateway_config.parse_gateway_config_for_component(_raw({"proc": {**BLOCK, "limits": {}}}), "proc")


def test_the_cache_round_trip_and_a_live_update_keep_the_block():
    cfg = gateway_config.parse_gateway_config_for_component(_raw({"proc": BLOCK}), "proc")
    again = gateway_config.parse_gateway_config_for_component(gateway_config._serialize_gateway_config(cfg), "proc")
    assert again.pressed_routes == cfg.pressed_routes
    assert cfg.to_dict()["pressed_routes"]["routes"] == BLOCK["routes"]

    gateway = SimpleNamespace(
        gateway_config=gateway_config.parse_gateway_config_for_component(_raw(None), "proc"),
        rate_limiter=SimpleNamespace(),
        backpressure_manager=SimpleNamespace(),
        throttling_monitor=SimpleNamespace(),
        circuit_manager=SimpleNamespace(get_circuit_breaker=lambda name, cfg=None: SimpleNamespace()),
        refresh_capacity_calculation=lambda: None,
    )
    assert not gateway.gateway_config.pressed_routes.enabled
    gateway_config.apply_gateway_config_snapshot(gateway, cfg)
    assert gateway.gateway_config.pressed_routes == cfg.pressed_routes
