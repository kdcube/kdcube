"""The Data Bus message window comes from the service descriptor, with the environment as fallback."""
from __future__ import annotations

import pytest

from kdcube_ai_app.apps.chat.sdk import config as sdk_config, config_scopes
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus import stream as data_bus_stream


def _settings(monkeypatch, component, descriptor, environment):
    key = f"platform.services.{component}.service.data_bus_message_retention_seconds"
    original = config_scopes._load_assembly_plain
    monkeypatch.setattr(config_scopes, "_load_assembly_plain",
                        lambda path: descriptor if path == key else original(path))
    if environment is None:
        monkeypatch.delenv("DATA_BUS_MESSAGE_RETENTION_SECONDS", raising=False)
    else:
        monkeypatch.setenv("DATA_BUS_MESSAGE_RETENTION_SECONDS", environment)
    settings = sdk_config.Settings(GATEWAY_COMPONENT=component, _env_file=None)
    monkeypatch.setattr(sdk_config, "get_settings", lambda: settings)
    return settings


@pytest.mark.parametrize("component", ["ingress", "proc"])
@pytest.mark.parametrize("descriptor,environment,expected", [
    (None, None, 0),
    (3600, None, 3600),
    ("3600", None, 3600),
    (None, "7200", 7200),
    (3600, "7200", 3600),
    (0, "7200", 0),
    (-5, None, 0),
])
def test_retention_resolves_descriptor_then_environment_then_none(
        monkeypatch, component, descriptor, environment, expected):
    settings = _settings(monkeypatch, component, descriptor, environment)
    assert settings.PLATFORM.SERVICE.DATA_BUS_MESSAGE_RETENTION_SECONDS == expected
    assert data_bus_stream.configured_message_retention_seconds() == expected


def test_stream_takes_the_configured_window_unless_one_is_passed(monkeypatch):
    _settings(monkeypatch, "proc", 3600, None)
    configured = data_bus_stream.RedisDataBusStream(object(), tenant="t", project="p", bundle_id="b")
    explicit = data_bus_stream.RedisDataBusStream(object(), tenant="t", project="p", bundle_id="b",
                                                  message_retention_seconds=120)
    assert configured.message_retention_ms == 3_600_000
    assert explicit.message_retention_ms == 120_000
