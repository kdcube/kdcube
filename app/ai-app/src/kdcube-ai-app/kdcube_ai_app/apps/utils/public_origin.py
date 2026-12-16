"""The public origin a request was made on, for URLs that go back to a browser or a provider.

Callback URLs, redirect URIs, issuers and audience resources are built from it. The host
comes from the request's own ``Host`` header, which every proxy in front of kdcube sets to
the host the viewer used. A client-sent ``X-Forwarded-Host`` or ``Forwarded: host=`` is
never read: some proxy locations pass those through unchanged, so trusting them would let
the requester choose the host of a URL the platform mints. A deployment whose proxy chain
rewrites ``Host`` configures its public origin instead, and that configured value wins.

The scheme still comes from ``X-Forwarded-Proto``, which the proxies set on every
location, else the scheme the request arrived on. Only ``http`` and ``https`` are taken
from the header: any other value (``https://other.example/#``) would let the scheme
carry a host of the client's choosing into the URL.
"""

from __future__ import annotations

from typing import Any

_WEB_SCHEMES = frozenset({"http", "https"})


def _first_value(value: Any) -> str:
    return str(value or "").split(",", 1)[0].strip()


def _header(headers: Any, name: str) -> str:
    if headers is None:
        return ""
    try:
        value = headers.get(name)
    except Exception:
        value = None
    if value is None:
        try:
            lowered = name.lower()
            for key, item in headers.items():
                if str(key).lower() == lowered:
                    value = item
                    break
        except Exception:
            value = None
    return _first_value(value)


def trusted_request_host(request: Any) -> str:
    """The request's ``Host``, else the host of its URL; never a forwarded host."""
    if request is None:
        return ""
    host = _header(getattr(request, "headers", None), "host")
    if host:
        return host
    try:
        return str(request.url.netloc or "").strip()
    except Exception:
        return ""


def request_proto(request: Any) -> str:
    """``X-Forwarded-Proto`` when it is ``http`` or ``https``, else the request's own scheme."""
    if request is None:
        return ""
    proto = _header(getattr(request, "headers", None), "x-forwarded-proto").lower()
    if proto in _WEB_SCHEMES:
        return proto
    try:
        return str(request.url.scheme or "").strip().lower()
    except Exception:
        return ""


def trusted_public_origin(request: Any = None, *, configured: Any = "") -> str:
    """``scheme://host`` for URLs minted from this request, without a trailing slash.

    ``configured`` is the deployment's public origin or base URL when it has one, and it
    wins. Otherwise the host is the request's ``Host`` (see the module docstring). Returns
    "" when neither is known.
    """
    configured_origin = str(configured or "").strip().rstrip("/")
    if configured_origin:
        return configured_origin
    host = trusted_request_host(request)
    if not host:
        return ""
    proto = request_proto(request) or "http"
    return f"{proto}://{host}"


__all__ = ["request_proto", "trusted_public_origin", "trusted_request_host"]
