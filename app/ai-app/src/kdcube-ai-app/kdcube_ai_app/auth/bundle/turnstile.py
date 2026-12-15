# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Cloudflare Turnstile for the platform's password sign-in.

When the deployment sets ``auth.turnstile.site_key`` in its assembly, the
password and reset steps of the server-side sign-in lane need a Turnstile
token from the page. Ingress checks the token with Cloudflare's Siteverify
before the authenticator is asked, so a script that skips the page never
reaches a password check:

- ``success`` must be true;
- ``hostname`` must be one of ``auth.turnstile.allowed_hostnames`` (when listed);
- ``action`` must equal ``auth.turnstile.action`` (when set).

The secret key is a secrets-store entry (``auth.turnstile.secret_ref``,
default ``platform.services.cloudflare_turnstile.secret_key``), resolved for
each check, so a rotated secret applies without a restart. Neither the token
nor the secret is logged.

The check fails closed: when Cloudflare cannot be reached in time, answers
something other than a verdict, or the secret cannot be resolved, the step is
refused with ``turnstile_unavailable``. A sign-in that Turnstile protects is
never let through unchecked.

Without ``site_key`` Turnstile is off and sign-in behaves as it did before.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Mapping

logger = logging.getLogger(__name__)

SITEVERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
DEFAULT_SECRET_REF = "platform.services.cloudflare_turnstile.secret_key"
DEFAULT_TIMEOUT_SECONDS = 5.0
#: The request field a page sends the widget's response in.
TOKEN_FIELD = "turnstileToken"
#: Cloudflare's documented maximum token length.
MAX_TOKEN_LENGTH = 2048

REASON_MISSING = "turnstile_missing"
REASON_FAILED = "turnstile_failed"
REASON_UNAVAILABLE = "turnstile_unavailable"


class TurnstileRefused(Exception):
    """The step is refused; ``reason`` is the stable code the page receives."""

    def __init__(self, reason: str, *, status_code: int = 400, detail: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.status_code = status_code
        self.detail = detail


def _str(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _hostnames(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(name for name in (_str(item).lower() for item in value) if name)


@dataclass(frozen=True)
class TurnstileConfig:
    site_key: str
    secret_ref: str = DEFAULT_SECRET_REF
    allowed_hostnames: tuple[str, ...] = ()
    action: str = ""
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS

    def public(self) -> dict[str, str]:
        """What a sign-in page needs to render the widget."""
        data = {"siteKey": self.site_key}
        if self.action:
            data["action"] = self.action
        return data

    @classmethod
    def from_mapping(cls, value: Any) -> "TurnstileConfig | None":
        if not isinstance(value, Mapping):
            return None
        site_key = _str(value.get("site_key"))
        if not site_key:
            return None
        try:
            timeout = float(value.get("timeout_seconds") or DEFAULT_TIMEOUT_SECONDS)
        except (TypeError, ValueError):
            timeout = DEFAULT_TIMEOUT_SECONDS
        return cls(
            site_key=site_key,
            secret_ref=_str(value.get("secret_ref")) or DEFAULT_SECRET_REF,
            allowed_hostnames=_hostnames(value.get("allowed_hostnames")),
            action=_str(value.get("action")),
            timeout_seconds=max(0.5, min(timeout, 30.0)),
        )


def turnstile_config(settings: Any | None = None) -> TurnstileConfig | None:
    """The deployment's Turnstile settings, or ``None`` when Turnstile is off."""
    from kdcube_ai_app.apps.chat.sdk.config import get_settings

    try:
        value = (settings or get_settings()).plain("auth.turnstile")
    except Exception:  # noqa: BLE001 - no settings, no Turnstile
        logger.debug("auth.turnstile could not be read", exc_info=True)
        return None
    return TurnstileConfig.from_mapping(value)


SecretResolver = Callable[[str], Awaitable[Any]]
#: ``post(url, form, timeout_seconds)`` → ``(http status, decoded JSON body)``.
Poster = Callable[[str, Mapping[str, str], float], Awaitable[tuple[int, Any]]]


async def _resolve_secret(ref: str) -> Any:
    from kdcube_ai_app.apps.chat.sdk.config import get_secret

    return await get_secret(ref, default=None)


async def _httpx_post(url: str, form: Mapping[str, str], timeout_seconds: float) -> tuple[int, Any]:
    import httpx

    async with httpx.AsyncClient(timeout=timeout_seconds) as client:
        response = await client.post(url, data=dict(form))
    try:
        body = response.json()
    except ValueError:
        body = None
    return response.status_code, body


class TurnstileVerifier:
    """Checks one Turnstile token against Siteverify, or refuses."""

    def __init__(
        self,
        config: TurnstileConfig,
        *,
        resolve_secret: SecretResolver | None = None,
        post: Poster | None = None,
        url: str = SITEVERIFY_URL,
    ) -> None:
        self.config = config
        self._resolve_secret = resolve_secret or _resolve_secret
        self._post = post or _httpx_post
        self._url = url

    async def check(self, token: Any, *, remote_ip: str = "") -> None:
        token = token if isinstance(token, str) else ""
        token = token.strip()
        if not token or len(token) > MAX_TOKEN_LENGTH:
            raise TurnstileRefused(REASON_MISSING)
        try:
            secret = _str(await self._resolve_secret(self.config.secret_ref))
        except Exception:  # noqa: BLE001 - an unreadable secret is an unavailable check
            logger.error("Turnstile secret %s could not be resolved", self.config.secret_ref, exc_info=True)
            secret = ""
        if not secret:
            logger.error("Turnstile is on but its secret %s is not set; sign-in is refused", self.config.secret_ref)
            raise TurnstileRefused(REASON_UNAVAILABLE, status_code=503, detail="secret_unavailable")
        form = {"secret": secret, "response": token}
        if remote_ip:
            form["remoteip"] = remote_ip
        try:
            status, body = await self._post(self._url, form, self.config.timeout_seconds)
        except Exception as exc:  # noqa: BLE001 - timeouts and network errors fail closed
            logger.warning("Turnstile Siteverify did not answer: %s", type(exc).__name__)
            raise TurnstileRefused(REASON_UNAVAILABLE, status_code=503, detail="siteverify_unreachable") from None
        if status != 200 or not isinstance(body, Mapping) or not isinstance(body.get("success"), bool):
            logger.warning("Turnstile Siteverify answered HTTP %s without a verdict", status)
            raise TurnstileRefused(REASON_UNAVAILABLE, status_code=503, detail="siteverify_no_verdict")
        if not body["success"]:
            codes = [str(code) for code in body.get("error-codes") or []]
            if "internal-error" in codes:
                # Cloudflare's own failure, not the person's token: fail closed as unavailable.
                logger.warning("Turnstile Siteverify reported an internal error")
                raise TurnstileRefused(REASON_UNAVAILABLE, status_code=503, detail="siteverify_internal_error")
            logger.info("Turnstile refused the token: %s", ",".join(codes))
            raise TurnstileRefused(REASON_FAILED, detail="not_success")
        hostname = _str(body.get("hostname")).lower()
        if self.config.allowed_hostnames and hostname not in self.config.allowed_hostnames:
            logger.info("Turnstile token was issued for another hostname: %s", hostname or "(none)")
            raise TurnstileRefused(REASON_FAILED, detail="hostname_mismatch")
        if self.config.action and _str(body.get("action")) != self.config.action:
            logger.info("Turnstile token carries another action: %s", _str(body.get("action")) or "(none)")
            raise TurnstileRefused(REASON_FAILED, detail="action_mismatch")


def default_verifier(settings: Any | None = None) -> TurnstileVerifier | None:
    config = turnstile_config(settings)
    return TurnstileVerifier(config) if config is not None else None


__all__ = [
    "DEFAULT_SECRET_REF",
    "MAX_TOKEN_LENGTH",
    "REASON_FAILED",
    "REASON_MISSING",
    "REASON_UNAVAILABLE",
    "SITEVERIFY_URL",
    "TOKEN_FIELD",
    "TurnstileConfig",
    "TurnstileRefused",
    "TurnstileVerifier",
    "default_verifier",
    "turnstile_config",
]
