"""Shared helpers for the Data Bus two-lanes acceptance tests.

Two lanes: signals that are not stored (rooms, the transient lane, presence
events) and durable work (the stream, unchanged). These helpers serve the tests
written before those features, so each test reads its configuration and app
properties the way a running service does:

- ``descriptor``: writes a real ``assembly.yaml`` in a temporary folder, points
  the settings at it and clears the cached settings around the test. The
  configuration under test is descriptor-only; no Data Bus environment variable
  is set here.
- ``app_props``: the app's properties as the descriptor authority serves them
  (``get_bundle_props``), whichever module asks.
- ``redis_db``: re-exported from the live-session suite: a disposable Redis at
  ``W812_LEASE_TEST_REDIS_PORT``, database 15, skipped without it (never a
  running KDCube Redis).
"""

from __future__ import annotations

import itertools
import json
import os
import socket
from types import SimpleNamespace
from typing import Any, Iterable

import pytest
import yaml

from kdcube_ai_app.apps.chat.sdk import config as sdk_config
from kdcube_ai_app.apps.chat.sdk.runtime.tests.data_bus.test_live_sessions_many_redis import (  # noqa: F401
    redis_db,
)

PRESENCE_EVENT = "data_bus.presence.heard"
_counter = itertools.count()


def services(*, ingress: dict | None = None, proc: dict | None = None) -> dict:
    """An ``assembly.yaml`` tree with ``platform.services.<component>.service`` blocks."""
    tree: dict[str, Any] = {}
    for component, block in (("ingress", ingress), ("proc", proc)):
        if block is not None:
            tree[component] = {"service": dict(block)}
    return {"platform": {"services": tree}}


def merge(*trees: dict) -> dict:
    """Deep-merge descriptor trees (later wins)."""
    out: dict[str, Any] = {}
    for tree in trees:
        for key, value in (tree or {}).items():
            if isinstance(value, dict) and isinstance(out.get(key), dict):
                out[key] = merge(out[key], value)
            else:
                out[key] = value
    return out


@pytest.fixture
def descriptor(monkeypatch, tmp_path):
    """``apply(tree, component=...)``: the running service's descriptor and component; returns fresh settings."""

    def apply(tree: dict | None = None, *, component: str = "ingress"):
        path = tmp_path / f"assembly-{next(_counter)}.yaml"
        path.write_text(yaml.safe_dump(tree or {}))
        monkeypatch.setenv("ASSEMBLY_YAML_DESCRIPTOR_PATH", str(path))
        monkeypatch.setenv("GATEWAY_COMPONENT", component)
        sdk_config.get_settings.cache_clear()
        return sdk_config.get_settings()

    sdk_config.get_settings.cache_clear()
    yield apply
    sdk_config.get_settings.cache_clear()


def app_props(monkeypatch, props_by_bundle: dict[str, dict]) -> None:
    """Serve app properties from a stub descriptor authority, through the real ``get_bundle_props``."""
    from kdcube_ai_app.infra.plugin import bundle_store

    store = SimpleNamespace(
        load_bundle_props=lambda bundle_id: dict(props_by_bundle.get(bundle_id) or {}),
        descriptor_state_key=lambda: (0, 0),
    )
    monkeypatch.setattr(bundle_store, "_get_authoritative_bundle_store", lambda tenant, project: store)
    monkeypatch.setattr(bundle_store, "_claim_redis_writeback", lambda key, state: False)


def live_channel(tenant: str, project: str, bundle_id: str) -> str:
    return f"kdcube:data-bus:{tenant}:{project}:{bundle_id}:live"


def decode(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8")
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def presence_events(published: Iterable[tuple[str, Any]], channel: str) -> list[dict]:
    """The ``data_bus.presence.heard`` batch bodies published on ``channel``, in order.

    The envelope shape is the implementer's: the event name may be its
    ``subject``, ``event`` or ``type``, and the body its ``payload``, ``data``
    or the envelope itself.
    """
    found = []
    for target, raw in published:
        if target != channel:
            continue
        envelope = decode(raw)
        if not isinstance(envelope, dict):
            continue
        name = envelope.get("subject") or envelope.get("event") or envelope.get("type")
        if name != PRESENCE_EVENT:
            continue
        body = envelope.get("payload")
        if not isinstance(body, dict):
            body = envelope.get("data")
        found.append(body if isinstance(body, dict) else envelope)
    return found


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def redis_url() -> str:
    return f"redis://127.0.0.1:{os.environ['W812_LEASE_TEST_REDIS_PORT']}/15"


async def dump_redis(redis, match: str = "*") -> dict[str, Any]:
    """Every key matching ``match`` with its value, whatever its type (for "nothing stored" checks)."""
    out: dict[str, Any] = {}
    async for raw_key in redis.scan_iter(match=match, count=1000):
        key = raw_key.decode() if isinstance(raw_key, bytes) else raw_key
        kind = await redis.type(raw_key)
        kind = kind.decode() if isinstance(kind, bytes) else kind
        if kind == "string":
            value = await redis.get(raw_key)
        elif kind == "hash":
            value = await redis.hgetall(raw_key)
        elif kind == "list":
            value = await redis.lrange(raw_key, 0, -1)
        elif kind == "set":
            value = await redis.smembers(raw_key)
        elif kind == "zset":
            value = await redis.zrange(raw_key, 0, -1, withscores=True)
        elif kind == "stream":
            value = await redis.xrange(raw_key)
        else:
            value = None
        out[key] = (kind, value)
    return out


def contains(dumped: Any, marker: str) -> bool:
    return marker.encode() in repr(dumped).encode() or marker in repr(dumped)
