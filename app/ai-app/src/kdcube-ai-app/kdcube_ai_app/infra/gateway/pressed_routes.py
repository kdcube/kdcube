# SPDX-License-Identifier: MIT
"""A small reserve for the calls a person makes by pressing something.

A page repeats its reads in the background, and those reads and a person's press share one request
budget. A deployment lists, in ``gateway.yaml`` under ``pressed_routes``, the exact addresses a person
presses. Such a call is counted on the ordinary budget first, like every other. Only when the ordinary
budget refuses it, a small reserve of the same subject is asked, so naming a route never refuses a call
that was answered before.

The block is off when it is absent or lists no route. When it lists one, every limit it gives is required
to be finite; an invalid block raises ``ValueError``, so the configuration is refused (at startup, or for a
live update, which then keeps the previous configuration). A role without a limit has no reserve.

Example::

    pressed_routes:
      proc:
        routes:
          - { bundle: some-app@1-0, public: consent/decision, method: POST }
          - { bundle: some-app@1-0, operation: confirm_order }
        limits:
          registered: { burst: 20, hourly: 200 }
          paid:       { burst: 20, hourly: 200 }
          privileged: { burst: 20, hourly: 200 }

An operation covers its ``POST`` and the ``GET .../csrf`` a browser sends before it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, FrozenSet, Mapping, Tuple

PRESSED_ROLES: Tuple[str, ...] = ("anonymous", "external", "registered", "paid", "privileged")
PUBLIC_METHODS: Tuple[str, ...] = ("GET", "POST")
DEFAULT_BURST_WINDOW = 60

_BUNDLE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9@._-]{0,127}")
_OPERATION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
# Plain segments only: no empty or dot segment, no encoding, no pattern.
_PUBLIC_PATH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*){0,15}")


@dataclass(frozen=True)
class PressedRoute:
    """One address of an app: a public path with its method, or an operation."""

    bundle: str
    public: str = ""
    method: str = ""
    operation: str = ""

    def calls(self) -> Tuple[Tuple[str, str], ...]:
        """The (method, path below the project's apps) pairs this route stands for."""
        if self.operation:
            path = f"{self.bundle}/operations/{self.operation}"
            return ("POST", path), ("GET", f"{path}/csrf")
        return ((self.method, f"{self.bundle}/public/{self.public}"),)

    def to_dict(self) -> Dict[str, str]:
        if self.operation:
            return {"bundle": self.bundle, "operation": self.operation}
        return {"bundle": self.bundle, "public": self.public, "method": self.method}


@dataclass(frozen=True)
class PressedLimit:
    burst: int
    hourly: int
    burst_window: int = DEFAULT_BURST_WINDOW


@dataclass(frozen=True)
class PressedRouteSettings:
    routes: Tuple[PressedRoute, ...] = ()
    limits: Mapping[str, PressedLimit] = field(default_factory=dict)
    _calls: FrozenSet[Tuple[str, str]] = field(init=False, repr=False, compare=False, default=frozenset())

    def __post_init__(self) -> None:
        object.__setattr__(self, "_calls", frozenset(call for route in self.routes for call in route.calls()))

    @property
    def enabled(self) -> bool:
        return bool(self.routes)

    def limit_for(self, role: str) -> PressedLimit | None:
        """The reserve of ``role``; None when it has none, and then the ordinary budget alone decides."""
        return self.limits.get(str(role or "").strip().lower())

    def names(self, method: str, path: str, *, tenant: str, project: str) -> bool:
        """Whether this call is a listed one.

        ``path`` is the decoded path, the one the router uses: a browser writes the ``@`` of an app's id as
        ``%40``. A match only opens a finite reserve; it changes nothing about sign-in, rights or routing.
        """
        if not self._calls or not tenant or not project:
            return False
        prefix = f"/api/integrations/bundles/{tenant}/{project}/"
        return path.startswith(prefix) and (method.upper(), path[len(prefix):]) in self._calls

    def to_dict(self) -> Dict[str, Any]:
        if not self.enabled:
            return {}
        return {
            "routes": [route.to_dict() for route in self.routes],
            "limits": {
                name: {"burst": limit.burst, "hourly": limit.hourly, "burst_window": limit.burst_window}
                for name, limit in self.limits.items()
            },
        }


def _positive_int(value: Any, *, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"pressed_routes: {where} must be a positive integer (never -1 or 0), got {value!r}")
    return value


def _text(item: Mapping[str, Any], key: str, pattern: re.Pattern, *, where: str) -> str:
    value = item.get(key)
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ValueError(f"pressed_routes: {where} has a missing or invalid '{key}': {value!r}")
    return value


def _no_other_keys(item: Mapping[str, Any], allowed: Tuple[str, ...], *, where: str) -> None:
    unknown = sorted(set(map(str, item)) - set(allowed))
    if unknown:
        raise ValueError(f"pressed_routes: {where} has unknown keys {unknown}; expected {list(allowed)}")


def _parse_route(item: Any, index: int) -> PressedRoute:
    where = f"routes[{index}]"
    if not isinstance(item, Mapping):
        raise ValueError(f"pressed_routes: {where} must be a mapping")
    if ("public" in item) == ("operation" in item):
        raise ValueError(f"pressed_routes: {where} needs either 'public' or 'operation'")
    bundle = _text(item, "bundle", _BUNDLE_ID, where=where)
    if "operation" in item:
        _no_other_keys(item, ("bundle", "operation"), where=where)
        return PressedRoute(bundle=bundle, operation=_text(item, "operation", _OPERATION, where=where))
    _no_other_keys(item, ("bundle", "public", "method"), where=where)
    method = item.get("method")
    if method not in PUBLIC_METHODS:
        raise ValueError(f"pressed_routes: {where} needs 'method', one of {list(PUBLIC_METHODS)}")
    return PressedRoute(bundle=bundle, public=_text(item, "public", _PUBLIC_PATH, where=where), method=method)


def _parse_limit(item: Any, name: str) -> PressedLimit:
    where = f"limits.{name}"
    if not isinstance(item, Mapping):
        raise ValueError(f"pressed_routes: {where} must be a mapping with burst and hourly")
    _no_other_keys(item, ("burst", "hourly", "burst_window"), where=where)
    return PressedLimit(
        burst=_positive_int(item.get("burst"), where=f"{where}.burst"),
        hourly=_positive_int(item.get("hourly"), where=f"{where}.hourly"),
        burst_window=_positive_int(item.get("burst_window", DEFAULT_BURST_WINDOW), where=f"{where}.burst_window"),
    )


def parse_pressed_routes(payload: Any) -> PressedRouteSettings:
    """Parse the component's ``pressed_routes`` block. Absent or without routes: off. Otherwise strict."""
    if payload is None:
        return PressedRouteSettings()
    if not isinstance(payload, Mapping):
        raise ValueError("pressed_routes must be a mapping")
    _no_other_keys(payload, ("routes", "limits"), where="the block")
    raw_routes = payload.get("routes") or []
    if not isinstance(raw_routes, list):
        raise ValueError("pressed_routes: routes must be a list")
    if not raw_routes:
        return PressedRouteSettings()
    routes = tuple(_parse_route(item, index) for index, item in enumerate(raw_routes))
    if len(set(routes)) != len(routes):
        raise ValueError("pressed_routes: routes must not repeat")
    raw_limits = payload.get("limits")
    if not isinstance(raw_limits, Mapping) or not raw_limits:
        raise ValueError("pressed_routes: limits are required when routes are listed")
    _no_other_keys(raw_limits, PRESSED_ROLES, where="limits")
    limits = {name: _parse_limit(raw_limits[name], name) for name in PRESSED_ROLES if name in raw_limits}
    return PressedRouteSettings(routes=routes, limits=limits)


__all__ = ["PRESSED_ROLES", "PressedLimit", "PressedRoute", "PressedRouteSettings", "parse_pressed_routes"]
