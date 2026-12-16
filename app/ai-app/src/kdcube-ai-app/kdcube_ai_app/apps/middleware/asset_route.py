# SPDX-License-Identifier: MIT
"""The one decision whether a request is a registered build file (the ``ASSET`` route).

``match_asset_route`` runs once per request, in proc's gateway middleware, on the raw
request path as received. Its result is stored on ``request.state`` and is the only
input of both the gateway's classification (``GatewayPolicyResolver.resolve``) and the
asset handler, so the two can never disagree, and a request decided ``ASSET`` never
reaches the router's catch-all routes (the site's SPA fallback, the widget payload).

Results:

- ``None``: no registered prefix matches the raw path literally. The request takes the
  ordinary route, unchanged. An encoded variant of a registered prefix is not a match.
- ``AssetRefusal``: a registered prefix matches but the rest is not exactly one plain
  file name, or the request is otherwise ambiguous. Answered at once, never re-routed.
- ``AssetRoute``: the target and the file name the asset handler serves.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Mapping

from kdcube_ai_app.infra.gateway.asset_routes import AssetRouteSettings, AssetTarget

STATE_ASSET_ROUTE = "kdcube_asset_route"

# Vite's hashed build output: one segment, no dot segment, no encoding.
_FILE_NAME = re.compile(rb"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_INTEGRATIONS = b"/api/integrations/"


@dataclass(frozen=True)
class AssetRoute:
    target: AssetTarget
    file_name: str
    method: str


@dataclass(frozen=True)
class AssetRefusal:
    status_code: int
    detail: str


def _prefix(target: AssetTarget, *, tenant: str, project: str) -> bytes:
    if target.kind == "site":
        return f"/api/integrations/sites/{target.site}/assets/".encode("ascii")
    if target.kind == "site_root":
        return b"/api/integrations/site-root/assets/"
    return (
        f"/api/integrations/bundles/{tenant}/{project}/{target.bundle}/widgets/{target.widget}/assets/"
    ).encode("ascii")


def _header_values(scope: Mapping, name: bytes) -> list[bytes]:
    return [value for key, value in (scope.get("headers") or ()) if key.lower() == name]


def _normalize_host(value: bytes) -> str:
    text = value.decode("latin-1").strip().lower()
    if text.startswith("["):  # an IPv6 literal is never a registered host
        return text
    return text.split(":", 1)[0]


def _site_root_target(scope: Mapping, targets: Iterable[AssetTarget]) -> AssetTarget | AssetRefusal | None:
    """The site_root target bound to the request's Host header, if any.

    The host is read from ``Host`` only. A request whose ``X-Forwarded-Host`` differs from it
    is refused rather than re-bound: on proxies that do not set that header, the client's own
    value would otherwise choose the site.
    """
    hosts = _header_values(scope, b"host")
    if len(hosts) != 1:
        return None if not hosts else AssetRefusal(400, "Ambiguous Host")
    host = _normalize_host(hosts[0])
    target = next((item for item in targets if item.kind == "site_root" and item.host == host), None)
    if target is None:
        return None
    forwarded = _header_values(scope, b"x-forwarded-host")
    if any(_normalize_host(value) != host for value in forwarded):
        return AssetRefusal(400, "X-Forwarded-Host does not match Host")
    return target


def match_asset_route(
    scope: Mapping,
    settings: AssetRouteSettings | None,
    *,
    tenant: str,
    project: str,
) -> AssetRoute | AssetRefusal | None:
    if settings is None or not settings.enabled or scope.get("type") != "http":
        return None
    raw_path = scope.get("raw_path")
    if not isinstance(raw_path, (bytes, bytearray)) or not raw_path.startswith(_INTEGRATIONS):
        return None
    raw_path = bytes(raw_path)

    matched: AssetTarget | None = None
    tail = b""
    for target in settings.targets:
        prefix = _prefix(target, tenant=tenant, project=project)
        if raw_path.startswith(prefix):
            if target.kind == "site_root":
                bound = _site_root_target(scope, settings.targets)
                if bound is None:
                    return None
                if isinstance(bound, AssetRefusal):
                    return bound
                target = bound
            matched, tail = target, raw_path[len(prefix):]
            break
    if matched is None:
        return None

    if not _FILE_NAME.fullmatch(tail):
        return AssetRefusal(400, "Invalid asset path")
    if scope.get("query_string"):
        return AssetRefusal(400, "Asset requests take no query string")
    try:
        if scope.get("path") != raw_path.decode("ascii"):
            return AssetRefusal(400, "Invalid asset path")
    except UnicodeDecodeError:
        return AssetRefusal(400, "Invalid asset path")
    method = str(scope.get("method") or "").upper()
    if method not in ("GET", "HEAD"):
        return AssetRefusal(405, "Method not allowed")
    return AssetRoute(target=matched, file_name=tail.decode("ascii"), method=method)


__all__ = ["AssetRefusal", "AssetRoute", "STATE_ASSET_ROUTE", "match_asset_route"]
