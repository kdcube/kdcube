# SPDX-License-Identifier: MIT
"""Registered application build files with their own finite request budget.

A deployment lists, in ``gateway.yaml`` under ``asset_routes``, the exact
targets whose hashed build files (``.../assets/<file>``) are counted on a
separate budget instead of the subject's main request budget. Nothing is
derived from the URL shape alone: a target that is not listed keeps the
ordinary route and the main budget.

The block is all or nothing. When it is absent, or lists no target, the feature
is off and every request takes the ordinary route. When it lists a target, every
limit below is required and finite; an invalid block raises ``ValueError`` so
the configuration is refused (at startup, or for a live update, which then keeps
the previous configuration). A misconfiguration never yields an unlimited route.

Example::

    asset_routes:
      proc:
        targets:
          - { kind: site, site: project-board }
          - { kind: widget, bundle: problem-board@1-0, widget: problem_board }
          - { kind: site_root, host: app.example.com, site: project-board }
        limits:
          anonymous:  { burst: 60,   hourly: 600 }
          external:   { burst: 60,   hourly: 600 }
          registered: { burst: 120,  hourly: 2400 }
          paid:       { burst: 120,  hourly: 2400 }
          privileged: { burst: 240,  hourly: 4800 }
          aggregate:  { burst: 3000, hourly: 60000 }
        max_in_flight_per_process: 32
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, Mapping, Tuple

ASSET_ROLES: Tuple[str, ...] = ("anonymous", "external", "registered", "paid", "privileged")
AGGREGATE_KEY = "aggregate"
TARGET_KINDS: Tuple[str, ...] = ("site", "site_root", "widget")
DEFAULT_BURST_WINDOW = 60

# The same shapes the platform accepts for these identifiers: no slash, no dot segments, no encoding.
_SITE_ALIAS = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_BUNDLE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9@._-]{0,127}$")
_WIDGET_ALIAS = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_HOST = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$")


@dataclass(frozen=True)
class AssetTarget:
    """One registered build: a site by alias, a site served at the root for one host, or a widget."""

    kind: str
    site: str = ""
    host: str = ""
    bundle: str = ""
    widget: str = ""

    def to_dict(self) -> Dict[str, str]:
        if self.kind == "site":
            return {"kind": self.kind, "site": self.site}
        if self.kind == "site_root":
            return {"kind": self.kind, "host": self.host, "site": self.site}
        return {"kind": self.kind, "bundle": self.bundle, "widget": self.widget}


@dataclass(frozen=True)
class AssetLimit:
    burst: int
    hourly: int
    burst_window: int = DEFAULT_BURST_WINDOW


@dataclass
class AssetRouteSettings:
    targets: Tuple[AssetTarget, ...] = ()
    limits: Dict[str, AssetLimit] = field(default_factory=dict)
    max_in_flight_per_process: int = 0

    @property
    def enabled(self) -> bool:
        return bool(self.targets)

    def limit_for(self, role: str) -> AssetLimit | None:
        """The finite limit of ``role``; None when the role has none, which callers must refuse."""
        return self.limits.get(str(role or "").strip().lower())

    @property
    def aggregate(self) -> AssetLimit | None:
        return self.limits.get(AGGREGATE_KEY)

    def to_dict(self) -> Dict[str, Any]:
        if not self.enabled:
            return {}
        return {
            "targets": [target.to_dict() for target in self.targets],
            "limits": {
                name: {"burst": limit.burst, "hourly": limit.hourly, "burst_window": limit.burst_window}
                for name, limit in self.limits.items()
            },
            "max_in_flight_per_process": self.max_in_flight_per_process,
        }


def _positive_int(value: Any, *, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"asset_routes: {where} must be a positive integer, got {value!r}")
    if value <= 0:
        raise ValueError(f"asset_routes: {where} must be a positive integer (never -1 or 0), got {value}")
    return value


def _text(item: Mapping[str, Any], key: str, pattern: re.Pattern, *, where: str, lower: bool = False) -> str:
    raw = item.get(key)
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"asset_routes: {where} needs '{key}'")
    value = raw.strip().lower() if lower else raw.strip()
    if not pattern.match(value):
        raise ValueError(f"asset_routes: {where} has an invalid '{key}': {raw!r}")
    return value


def _parse_target(item: Any, index: int) -> AssetTarget:
    where = f"targets[{index}]"
    if not isinstance(item, Mapping):
        raise ValueError(f"asset_routes: {where} must be a mapping")
    kind = str(item.get("kind") or "").strip()
    if kind not in TARGET_KINDS:
        raise ValueError(f"asset_routes: {where} has an unknown kind {kind!r}; expected one of {TARGET_KINDS}")
    if kind == "site":
        return AssetTarget(kind=kind, site=_text(item, "site", _SITE_ALIAS, where=where, lower=True))
    if kind == "site_root":
        return AssetTarget(
            kind=kind,
            host=_text(item, "host", _HOST, where=where, lower=True),
            site=_text(item, "site", _SITE_ALIAS, where=where, lower=True),
        )
    return AssetTarget(
        kind=kind,
        bundle=_text(item, "bundle", _BUNDLE_ID, where=where),
        widget=_text(item, "widget", _WIDGET_ALIAS, where=where),
    )


def _parse_limit(item: Any, name: str) -> AssetLimit:
    where = f"limits.{name}"
    if not isinstance(item, Mapping):
        raise ValueError(f"asset_routes: {where} is required (burst and hourly)")
    return AssetLimit(
        burst=_positive_int(item.get("burst"), where=f"{where}.burst"),
        hourly=_positive_int(item.get("hourly"), where=f"{where}.hourly"),
        burst_window=_positive_int(item.get("burst_window", DEFAULT_BURST_WINDOW), where=f"{where}.burst_window"),
    )


def parse_asset_routes(payload: Any) -> AssetRouteSettings:
    """Parse the component's ``asset_routes`` block. Absent or without targets: off. Otherwise strict."""
    if payload is None:
        return AssetRouteSettings()
    if not isinstance(payload, Mapping):
        raise ValueError("asset_routes must be a mapping")
    raw_targets = payload.get("targets") or []
    if not isinstance(raw_targets, list):
        raise ValueError("asset_routes: targets must be a list")
    if not raw_targets:
        return AssetRouteSettings()
    targets = tuple(_parse_target(item, index) for index, item in enumerate(raw_targets))
    if len(set(targets)) != len(targets):
        raise ValueError("asset_routes: targets must not repeat")
    roots = [target.host for target in targets if target.kind == "site_root"]
    if len(set(roots)) != len(roots):
        raise ValueError("asset_routes: a host may be bound to one site_root target only")

    raw_limits = payload.get("limits")
    if not isinstance(raw_limits, Mapping):
        raise ValueError("asset_routes: limits are required when targets are listed")
    unknown = sorted(set(map(str, raw_limits)) - set(ASSET_ROLES) - {AGGREGATE_KEY})
    if unknown:
        raise ValueError(f"asset_routes: unknown limits {unknown}; expected {list(ASSET_ROLES) + [AGGREGATE_KEY]}")
    limits = {name: _parse_limit(raw_limits.get(name), name) for name in (*ASSET_ROLES, AGGREGATE_KEY)}
    max_in_flight = _positive_int(payload.get("max_in_flight_per_process"), where="max_in_flight_per_process")
    return AssetRouteSettings(targets=targets, limits=limits, max_in_flight_per_process=max_in_flight)


__all__ = [
    "AGGREGATE_KEY",
    "ASSET_ROLES",
    "AssetLimit",
    "AssetRouteSettings",
    "AssetTarget",
    "TARGET_KINDS",
    "parse_asset_routes",
]
