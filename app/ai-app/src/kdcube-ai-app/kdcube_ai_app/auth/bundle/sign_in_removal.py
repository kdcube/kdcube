# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Remove one person's sign-in for good.

One operation for every app and every kind of sign-in::

    await remove_sign_in(platform_user_id)

It cannot be undone. In this order:

1. The person is blocked: a lasting mark, every session ended, what the rows
   held about them erased, and their identity links removed. From here on no
   old sign-in works, a half-finished one included.
2. Their Cognito user, if they have one in this deployment's pool, is disabled,
   signed out everywhere and deleted last.

A removal that stops raises ``SignInRemovalIncomplete``. Once step 1 is through
the person stays blocked, and the same call again finishes the rest; what is already gone counts
as done. Afterwards the mark holds the subject and the time, nothing else.
Somebody who signs up again is a new person with a new platform user id.

**Who may ask.** Only an app that ``auth.sign_in_removal.apps`` names, from its
own code on the server. The list is empty unless a deployment fills it, and then
everybody is refused. A request an agent makes for a person is refused too. There
is no HTTP route: whether *this* person may be removed is for the app to settle.

What other parts hold about the person (files, conversations, spending) is not
touched here.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Mapping, Protocol

from kdcube_ai_app.auth.bundle.login_lane import (
    BundleLoginConfig,
    bundle_login_config,
    platform_principal_resolver,
)
from kdcube_ai_app.auth.bundle.sessions import get_bundle_session_authority
from kdcube_ai_app.auth.implementations.cognito_user_removal import CognitoUserRemover

logger = logging.getLogger(__name__)

SETTING = "auth.sign_in_removal"


class SignInRemovalRefused(PermissionError):
    """Nothing was changed; ``code`` says why."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class SignInRemovalIncomplete(RuntimeError):
    """It stopped on the way. The same call again finishes it."""


@dataclass(frozen=True)
class SignInRemoval:
    removed_at: int
    #: Cognito users deleted by this call; one that was already gone is not counted.
    upstream_deleted: int = 0
    #: Cognito users in a pool that is not this deployment's: left as they are.
    upstream_elsewhere: int = 0


class UpstreamUserRemover(Protocol):
    async def remove(self, subject: str) -> bool: ...


def _str(value: Any) -> str:
    return str(value or "").strip()


def allowed_apps(settings: Any) -> frozenset[str]:
    """The apps that may ask; anything but a proper list allows nobody."""
    value = settings.plain(SETTING)
    apps = value.get("apps") if isinstance(value, Mapping) else None
    if not isinstance(apps, (list, tuple)):
        return frozenset()
    return frozenset(_str(app) for app in apps if isinstance(app, str) and _str(app))


def _require_caller(settings: Any) -> str:
    from kdcube_ai_app.apps.chat.sdk.infra.auth_context import AuthContext
    from kdcube_ai_app.apps.chat.sdk.runtime.comm_ctx import get_current_bundle_id

    app = _str(get_current_bundle_id())
    if not app or app not in allowed_apps(settings):
        raise SignInRemovalRefused("sign_in_removal_not_allowed")
    # A person's own browser session carries no delegated authority.
    if AuthContext.from_current_request_context().actor.get("identity_authority"):
        raise SignInRemovalRefused("sign_in_removal_not_for_agents")
    return app


def _cognito_subjects(
    config: BundleLoginConfig,
    user_id: str,
    user: Any | None,
    edges: list[dict[str, Any]],
) -> tuple[list[dict[str, str]], int]:
    """The person's users in this deployment's pool, and how many are elsewhere."""
    subjects: set[str] = set()
    elsewhere = 0
    provider, _, subject = user_id.partition(":")
    if provider == "cognito" and subject:
        subjects.add(subject)
    if user is not None and _str(user.provider).lower() == "cognito" and _str(user.provider_subject):
        subjects.add(_str(user.provider_subject))
    for edge in edges:
        actor = edge.get("from") or {}
        if _str(actor.get("provider")).lower() != "cognito":
            continue
        if _str(actor.get("authority_id")) in {config.issuer_url, "cognito"}:
            subjects.add(_str(actor.get("subject")))
        else:
            elsewhere += 1
            subjects.discard(_str(actor.get("subject")))
    return [
        {"issuer": config.issuer_url, "subject": value} for value in sorted(subjects) if value
    ], elsewhere


async def _erase_platform_sessions(settings: Any, user_id: str) -> None:
    from kdcube_ai_app.auth.sessions import SessionManager

    await SessionManager(
        settings.REDIS_URL, _str(settings.TENANT) or "default", _str(settings.PROJECT) or "default",
    ).erase_user(user_id)


async def remove_sign_in(
    user_id: str,
    *,
    settings: Any | None = None,
    remover: UpstreamUserRemover | None = None,
) -> SignInRemoval:
    from kdcube_ai_app.apps.chat.sdk.config import get_settings

    settings = settings or get_settings()
    app = _require_caller(settings)
    target = _str(user_id)
    if not target or target == "anonymous":
        raise SignInRemovalRefused("sign_in_removal_user_required")
    config = bundle_login_config(settings)
    authority = get_bundle_session_authority()
    store = authority._active_authority_store()  # noqa: SLF001 - same package
    if config is None or store is None:
        # Without the platform's own durable sessions nothing could keep an old
        # sign-in out, so the person would not be blocked.
        raise SignInRemovalRefused("sign_in_removal_not_supported")
    if remover is None and config.authenticator_kind == "cognito":
        try:
            remover = CognitoUserRemover(region=config.region, user_pool_id=config.user_pool_id)
        except ValueError as exc:
            raise SignInRemovalRefused("sign_in_removal_pool_unknown") from exc

    elsewhere = 0

    async def mark(edges: list[dict[str, Any]]):
        nonlocal elsewhere
        upstream: list[dict[str, str]] = []
        if config.authenticator_kind == "cognito":
            upstream, elsewhere = _cognito_subjects(
                config, target, await authority.get_user(target), edges,
            )
        return await store.remove_user(target, pending=upstream)

    resolver = platform_principal_resolver(config, settings=settings, authority=authority)
    deleted = 0
    try:
        removal = await resolver.forget(target, mark)
        await _erase_platform_sessions(settings, target)
        for row in removal.pending:
            if remover is None or row["issuer"] != config.issuer_url:
                raise RuntimeError("the pending Cognito user is not in the configured pool")
            deleted += int(await remover.remove(row["subject"]))
        # A request that was already past sign-in may have written its session again.
        await _erase_platform_sessions(settings, target)
        if removal.pending:
            await store.finish_removal(target)
    except Exception as exc:
        # The cause's text may name the person: only its kind goes any further.
        response = getattr(exc, "response", None)
        error = response.get("Error") if isinstance(response, Mapping) else None
        cause = _str((error or {}).get("Code")) or type(exc).__name__
        logger.error("Sign-in removal stopped app=%s cause=%s; repeat it to finish", app, cause)
        raise SignInRemovalIncomplete(f"sign_in_removal_incomplete: {cause}") from None
    logger.info("Sign-in removed for good app=%s upstream_deleted=%s", app, deleted)
    return SignInRemoval(
        removed_at=removal.removed_at, upstream_deleted=deleted, upstream_elsewhere=elsewhere,
    )


__all__ = [
    "SignInRemoval",
    "SignInRemovalIncomplete",
    "SignInRemovalRefused",
    "remove_sign_in",
]
