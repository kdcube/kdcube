# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""What a consent request may take from, and must prove about, the page it comes from."""
from __future__ import annotations

from collections.abc import Iterable
from urllib.parse import parse_qs, urlsplit

from fastapi import Request

from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.config import oauth_delegated_config
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.http.discovery import resolve_issuer


def _origin(url: str) -> tuple[str, str, int] | None:
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    if (
        scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        return None
    port = parsed.port
    effective_port = port if port is not None else (443 if scheme == "https" else 80)
    return scheme, parsed.hostname.lower(), effective_port


def authorize_referrer_params(
    request: Request, *, form_keys: Iterable[str],
) -> dict[str, str]:
    """Use the existing issuer policy, including its local/dev fallback.

    A configured request-local or app-level issuer remains authoritative behind
    a proxy. Caller-supplied Host and forwarded headers cannot replace it.
    Without a configured issuer, resolve_issuer supplies the ASGI request origin;
    this helper never interprets forwarded headers as a trust decision.
    """
    referrer = str(request.headers.get("referer") or request.headers.get("referrer") or "").strip()
    if not referrer:
        return {}
    try:
        expected = _origin(resolve_issuer(request))
        got = urlsplit(referrer)
        if expected is None or _origin(referrer) != expected:
            return {}
        if not got.path.rstrip("/").endswith("/oauth/authorize"):
            return {}
        parsed = parse_qs(got.query, keep_blank_values=True)
    except (TypeError, ValueError):
        return {}
    return {
        key: str(parsed[key][-1] or "")
        for key in form_keys
        if parsed.get(key)
    }


def consent_answer_refusal(request: Request) -> tuple[int, str] | None:
    """Why this answer to a consent request is not taken, or ``None``.

    A browser adds the session cookie by itself, so an answer that rests on the
    cookie must come from a page of this address. The browser says so in
    ``Sec-Fetch-Site``; one that sends none is compared by ``Origin`` with the
    public address the mount or the settings name. A mount without a configured
    one may name the address of the request: a foreign page cannot choose the
    ``Host`` its browser sends. An answer that says neither is refused. A caller
    with its own bearer has no such page.
    """
    if not str(request.headers.get("authorization") or "").lower().startswith("bearer "):
        site = str(request.headers.get("sec-fetch-site") or "").strip().lower()
        if site:
            own = site == "same-origin"
        else:
            configured = getattr(request.state, "oauth_delegated_issuer", None) or oauth_delegated_config(request).issuer
            try:
                expected = _origin(str(configured or ""))
                own = expected is not None and _origin(str(request.headers.get("origin") or "")) == expected
            except ValueError:
                own = False
        if not own:
            return 403, "oauth_consent_own_page_required"
    media_type = str(request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if media_type != "application/json":
        return 415, "oauth_consent_json_required"
    return None
