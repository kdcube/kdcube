"""Exact rollout uses the same component-specific service resolver as the platform."""
from __future__ import annotations

import pytest

from kdcube_ai_app.apps.chat.sdk import config as sdk_config, config_scopes
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.exact_route import exact_delivery_enabled


@pytest.mark.parametrize("component", ["ingress", "proc"])
@pytest.mark.parametrize("descriptor,environment,expected", [
    (None, None, False),
    (None, "true", True),
    (None, "false", False),
    (True, None, True),
    (False, None, False),
    (True, "false", True),
    (False, "true", False),
])
def test_component_service_settings_resolve_descriptor_before_environment(
        monkeypatch, component, descriptor, environment, expected):
    key = f"platform.services.{component}.service.data_bus_exact_delivery_enabled"
    original = config_scopes._load_assembly_plain
    reads = []

    def read(path):
        if path == key:
            reads.append(path)
            return descriptor
        return original(path)

    monkeypatch.setattr(config_scopes, "_load_assembly_plain", read)
    if environment is None:
        monkeypatch.delenv("KDCUBE_DATA_BUS_EXACT_DELIVERY_ENABLED", raising=False)
    else:
        monkeypatch.setenv("KDCUBE_DATA_BUS_EXACT_DELIVERY_ENABLED", environment)
    settings = sdk_config.Settings(GATEWAY_COMPONENT=component, _env_file=None)
    monkeypatch.setattr(sdk_config, "get_settings", lambda: settings)
    assert reads == [key]
    assert settings.PLATFORM.SERVICE.DATA_BUS_EXACT_DELIVERY_ENABLED is expected
    assert exact_delivery_enabled() is expected


@pytest.mark.parametrize("component", ["ingress", "proc"])
def test_component_gate_does_not_read_another_services_descriptor(monkeypatch, component):
    original = config_scopes._load_assembly_plain
    keys = {
        "platform.services.ingress.service.data_bus_exact_delivery_enabled": True,
        "platform.services.proc.service.data_bus_exact_delivery_enabled": False,
    }
    monkeypatch.setattr(config_scopes, "_load_assembly_plain",
                        lambda path: keys[path] if path in keys else original(path))
    monkeypatch.delenv("KDCUBE_DATA_BUS_EXACT_DELIVERY_ENABLED", raising=False)
    settings = sdk_config.Settings(GATEWAY_COMPONENT=component, _env_file=None)
    monkeypatch.setattr(sdk_config, "get_settings", lambda: settings)
    assert exact_delivery_enabled() is (component == "ingress")


@pytest.mark.parametrize("component", ["ingress", "proc"])
@pytest.mark.parametrize("descriptor,expected", [(None, False), (False, False), ("true", False), (True, True)])
def test_rooms_are_enabled_only_by_the_descriptor_never_by_the_environment(monkeypatch, component, descriptor,
                                                                           expected):
    from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.rooms import data_bus_rooms_enabled

    key = f"platform.services.{component}.service.data_bus_rooms_enabled"
    original = sdk_config._load_assembly_plain
    monkeypatch.setattr(sdk_config, "_load_assembly_plain",
                        lambda path: descriptor if path == key else original(path))
    for name in ("KDCUBE_DATA_BUS_ROOMS_ENABLED", "DATA_BUS_ROOMS_ENABLED"):
        monkeypatch.setenv(name, "true")
    settings = sdk_config.Settings(GATEWAY_COMPONENT=component, _env_file=None)
    monkeypatch.setattr(sdk_config, "get_settings", lambda: settings)
    assert settings.PLATFORM.SERVICE.DATA_BUS_ROOMS_ENABLED is expected
    assert data_bus_rooms_enabled() is expected


@pytest.mark.parametrize("descriptor,expected", [
    (None, ()), ("https://a.example", ()), (["*"], ()), (["https://*.example"], ()),
    ([" https://a.example/ ", "", 7, "*"], ("https://a.example",)),
])
def test_room_origins_are_exact_values_and_never_a_wildcard(monkeypatch, descriptor, expected):
    key = "platform.services.ingress.service.data_bus_room_allowed_origins"
    original = sdk_config._load_assembly_plain
    monkeypatch.setattr(sdk_config, "_load_assembly_plain",
                        lambda path: descriptor if path == key else original(path))
    settings = sdk_config.Settings(GATEWAY_COMPONENT="ingress", _env_file=None)
    assert settings.PLATFORM.SERVICE.DATA_BUS_ROOM_ALLOWED_ORIGINS == expected
