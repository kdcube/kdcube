"""P8 (settings half): every new gate is off by default, and each knob is descriptor-only.

A platform release changes nothing until a descriptor turns a behaviour on.
With a stock (empty) descriptor:

- rooms are off (``data_bus_rooms_enabled``, the rooms draft's flat key);
- the transient lane is off (``platform.services.{ingress,proc}.service.data_bus_transient.enabled``);
- the seen key keeps 3600 s (``...ingress.service.data_bus_presence.seen_ttl_seconds``);
- Socket.IO keeps Engine.IO's 25 s / 20 s (``...ingress.service.socketio.ping_interval_seconds`` and
  ``ping_timeout_seconds``).

The settings are exposed as ``Settings.PLATFORM.SERVICE.DATA_BUS_TRANSIENT``,
``DATA_BUS_PRESENCE`` and ``SOCKETIO``, typed like ``DataBusTimingConfig``
(strict, failing closed, read by ``from_descriptor``), and an environment
variable of the same meaning changes nothing.
"""

from __future__ import annotations

import pytest

from kdcube_ai_app.apps.chat.sdk import config_scopes
from kdcube_ai_app.apps.chat.sdk.runtime.tests.data_bus.two_lanes_support import descriptor, services  # noqa: F401


@pytest.mark.parametrize("component", ["ingress", "proc"])
def test_p8_stock_descriptor_turns_every_new_behaviour_off(descriptor, component):
    """P8: with stock descriptors, rooms and the transient lane are off and the ping and seen TTL are today's."""
    settings = descriptor({}, component=component)
    service = settings.PLATFORM.SERVICE
    assert service.DATA_BUS_ROOMS_ENABLED is False
    assert service.DATA_BUS_LINKS_ENABLED is False
    assert service.DATA_BUS_TRANSIENT.enabled is False
    assert type(service.DATA_BUS_TRANSIENT.max_bytes) is int and service.DATA_BUS_TRANSIENT.max_bytes > 0
    if component == "ingress":
        assert service.DATA_BUS_PRESENCE.seen_ttl_seconds == 3600
        assert (service.SOCKETIO.ping_interval_seconds, service.SOCKETIO.ping_timeout_seconds) == (25, 20)


@pytest.mark.parametrize("component", ["ingress", "proc"])
def test_p8_each_component_reads_its_own_transient_gate(descriptor, component):
    """P8: the transient gate is per service; turning on ingress does not turn on proc."""
    settings = descriptor(services(ingress={"data_bus_transient": {"enabled": True, "max_bytes": 4096}}),
                          component=component)
    assert settings.PLATFORM.SERVICE.DATA_BUS_TRANSIENT.enabled is (component == "ingress")
    if component == "ingress":
        assert settings.PLATFORM.SERVICE.DATA_BUS_TRANSIENT.max_bytes == 4096


def test_p8_configured_presence_and_ping_are_read_from_the_descriptor(descriptor):
    settings = descriptor(services(ingress={
        "data_bus_presence": {"seen_ttl_seconds": 120},
        "socketio": {"ping_interval_seconds": 10, "ping_timeout_seconds": 10},
    }), component="ingress")
    assert settings.PLATFORM.SERVICE.DATA_BUS_PRESENCE.seen_ttl_seconds == 120
    assert settings.PLATFORM.SERVICE.SOCKETIO.ping_interval_seconds == 10
    assert settings.PLATFORM.SERVICE.SOCKETIO.ping_timeout_seconds == 10


def test_p8_hidden_environment_turns_nothing_on(descriptor, monkeypatch):
    """P8/P11: environment variables of the same meaning are ignored."""
    for name, value in {
        "DATA_BUS_TRANSIENT_ENABLED": "true", "KDCUBE_DATA_BUS_TRANSIENT_ENABLED": "true",
        "DATA_BUS_SEEN_TTL_SECONDS": "5", "SOCKETIO_PING_INTERVAL": "1", "PING_INTERVAL": "1",
        "DATA_BUS_ROOMS_ENABLED": "true", "KDCUBE_DATA_BUS_ROOMS_ENABLED": "true",
        "DATA_BUS_LINKS_ENABLED": "true", "KDCUBE_DATA_BUS_LINKS_ENABLED": "true",
    }.items():
        monkeypatch.setenv(name, value)
    service = descriptor({}, component="ingress").PLATFORM.SERVICE
    assert service.DATA_BUS_TRANSIENT.enabled is False
    assert service.DATA_BUS_ROOMS_ENABLED is False
    assert service.DATA_BUS_LINKS_ENABLED is False
    assert service.DATA_BUS_PRESENCE.seen_ttl_seconds == 3600
    assert service.SOCKETIO.ping_interval_seconds == 25


@pytest.mark.parametrize("name,fields", [
    ("DataBusTransientConfig", {"enabled": "yes"}),
    ("DataBusTransientConfig", {"enabled": True, "max_bytes": 0}),
    ("DataBusTransientConfig", {"extra": "marker"}),
    ("DataBusPresenceConfig", {"seen_ttl_seconds": 0}),
    ("DataBusPresenceConfig", {"seen_ttl_seconds": "3600"}),
    ("SocketIOConfig", {"ping_interval_seconds": 0}),
    ("SocketIOConfig", {"ping_timeout_seconds": -1}),
    ("SocketIOConfig", {"ping_interval_seconds": "10"}),
])
def test_p8_typed_settings_fail_closed(name, fields):
    """A malformed descriptor value is refused at startup, never coerced or ignored."""
    with pytest.raises(ValueError):
        getattr(config_scopes, name).model_validate(fields)


@pytest.mark.parametrize("name,path", [
    ("DataBusTransientConfig", "platform.services.proc.service.data_bus_transient"),
    ("DataBusPresenceConfig", "platform.services.ingress.service.data_bus_presence"),
    ("SocketIOConfig", "platform.services.ingress.service.socketio"),
])
def test_p8_typed_settings_read_only_their_descriptor_path(monkeypatch, name, path):
    reads = []

    def read(requested):
        reads.append(requested)
        return None

    monkeypatch.setattr(config_scopes, "_load_assembly_plain", read)
    getattr(config_scopes, name).from_descriptor(path)
    assert reads == [path]
