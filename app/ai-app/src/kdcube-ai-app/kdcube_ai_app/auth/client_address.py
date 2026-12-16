# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Elena Viter

"""The caller's network address, behind the platform's proxies.

The platform's nginx appends its own peer to ``X-Forwarded-For``, so the
rightmost entry is the one no client can forge; every entry left of it may be
the client's own invention. With ``trusted_proxy_hops`` proxies in front of
nginx (a load balancer, a tunnel; each appending its peer), the caller is that
many entries further left. A header shorter than that falls back to the
leftmost entry the trusted chain could have written, never further left.
Without the header the caller is the socket peer.

The hop count is the descriptor property
``platform.services.<component>.service.trusted_proxy_hops`` (default 0).
Every place that builds a ``RequestContext`` reads the address here, so the
anonymous session, and with it the rate-limit subject, belongs to the caller
rather than to the proxy in front of the service.
"""

from __future__ import annotations

import logging
from typing import Any, Mapping, Optional

logger = logging.getLogger(__name__)


def forwarded_client_address(forwarded_for: Optional[str], peer: Optional[str], trusted_proxy_hops: int = 0) -> str:
    """The caller's address from an ``X-Forwarded-For`` value and the socket peer."""
    entries = [e.strip() for e in str(forwarded_for or "").split(",") if e.strip()]
    if entries:
        try:
            hops = max(0, int(trusted_proxy_hops))
        except (TypeError, ValueError):
            hops = 0
        return entries[max(0, len(entries) - 1 - hops)]
    return str(peer or "")


def configured_trusted_proxy_hops() -> int:
    """This component's ``trusted_proxy_hops``; 0 when it can't be read."""
    try:
        from kdcube_ai_app.apps.chat.sdk.config import get_settings

        return int(get_settings().PLATFORM.SERVICE.TRUSTED_PROXY_HOPS)
    except Exception:  # noqa: BLE001 - an unreadable setting trusts no proxy
        logger.warning("trusted_proxy_hops could not be read; trusting no proxy beyond nginx", exc_info=True)
        return 0


def request_client_address(request: Any, trusted_proxy_hops: Optional[int] = None, *, default: str = "unknown") -> str:
    """The caller's address for a Starlette/FastAPI request."""
    hops = configured_trusted_proxy_hops() if trusted_proxy_hops is None else trusted_proxy_hops
    headers = getattr(request, "headers", None)
    forwarded = headers.get("x-forwarded-for") if headers is not None and hasattr(headers, "get") else None
    client = getattr(request, "client", None)
    peer = getattr(client, "host", None) if client is not None else None
    return forwarded_client_address(forwarded, peer, hops) or default


def environ_client_address(environ: Mapping[str, Any], trusted_proxy_hops: Optional[int] = None, *, default: str = "unknown") -> str:
    """The caller's address for an ASGI/WSGI-style environ (Socket.IO connect)."""
    hops = configured_trusted_proxy_hops() if trusted_proxy_hops is None else trusted_proxy_hops
    return forwarded_client_address(environ.get("HTTP_X_FORWARDED_FOR"), environ.get("REMOTE_ADDR"), hops) or default
