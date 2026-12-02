# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Expire browser cookies so the browser actually drops them.

A browser removes a cookie only when an expired ``Set-Cookie`` matches its
name, domain and path, and it ignores any ``Set-Cookie`` for a ``__Secure-``
or ``__Host-`` name that lacks ``Secure``. A bare ``delete_cookie(name)``
therefore leaves the platform's ``__Secure-`` session cookies in place after
sign-out. This helper writes each expiry with the attributes the cookie can
have been set with.
"""

from __future__ import annotations

from typing import Any, Iterable

_SECURE_PREFIXES = ("__Secure-", "__Host-")


def requires_secure(name: str) -> bool:
    """Whether the browser accepts this cookie name only with ``Secure``."""
    return str(name or "").startswith(_SECURE_PREFIXES)


def is_secure_origin(origin: str) -> bool:
    return str(origin or "").lower().startswith("https://")


def request_is_secure(request: Any) -> bool:
    """Whether the browser reached us over HTTPS: the trusted proxy's
    forwarded protocol first, else the request's own scheme."""
    forwarded = str(request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return (forwarded or str(request.url.scheme or "").lower()) == "https"


def expire_cookies(
    response: Any,
    names: Iterable[str],
    *,
    secure: bool = False,
    same_site: str = "lax",
    domain: str = "",
    path: str = "/",
) -> list[str]:
    """Expire each named cookie on ``response``; return the names expired.

    ``secure`` is forced on for ``__Secure-`` and ``__Host-`` names. When a
    ``domain`` is configured, the cookie may exist host-only or on that
    domain, so both expiries are written (a ``__Host-`` cookie never has a
    domain). ``same_site`` does not take part in matching; it is written so the
    expiry is a valid cookie in browsers that check it.
    """
    expired: list[str] = []
    for name in sorted({str(item).strip() for item in names if str(item or "").strip()}):
        cookie_secure = bool(secure) or requires_secure(name)
        domains: list[str | None] = [None]
        if domain and not name.startswith("__Host-"):
            domains.append(domain)
        for cookie_domain in domains:
            response.delete_cookie(
                name,
                path=path,
                domain=cookie_domain,
                secure=cookie_secure,
                samesite=same_site,
            )
        expired.append(name)
    return expired


__all__ = ["expire_cookies", "is_secure_origin", "request_is_secure", "requires_secure"]
