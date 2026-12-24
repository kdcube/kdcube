# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Remove one person's sign-in for good.

One operation for every app and every kind of sign-in::

    await remove_sign_in(platform_user_id)

It cannot be undone. In this order:

1. Here, in the service that runs the apps, the person is blocked: a lasting mark
   for them and for every identity they signed in with, every session ended, what
   the rows held about them erased, their identity links removed. From here on no
   old sign-in works, a half-finished one included.
2. Their Cognito user, if they have one in this deployment's pool, is disabled,
   signed out everywhere and deleted last. ``chat-ingress`` does that
   (``sign_in_removal_worker``): this service has no right to. The open mark is
   the request; the Redis message only says that there is one.

A removal that stops raises ``SignInRemovalIncomplete``; the same call again goes
on. With ``finished=False`` the person is blocked and the deletion comes later by
itself. Afterwards the marks hold the subject and the time, nothing else. Somebody
who signs up again is a new person with a new platform user id.

**Who may ask.** Only an app that ``auth.sign_in_removal.apps`` names, from its
own code on the server. The list is empty unless a deployment fills it, and then
everybody is refused. A request an agent makes for a person is refused too. There
is no HTTP route: whether *this* person may be removed is for the app to settle.

What other parts hold about the person (files, conversations, spending) is not
touched here.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from kdcube_ai_app.auth.bundle.login_lane import (
    BundleLoginConfig,
    bundle_login_config,
    platform_principal_resolver,
)
from kdcube_ai_app.auth.bundle.platform_principal import PlatformPrincipalResolver
from kdcube_ai_app.auth.bundle.session_store import BundleUserRemoval, RemovedIdentity
from kdcube_ai_app.auth.bundle.sessions import get_bundle_session_authority

logger = logging.getLogger(__name__)

SETTING = "auth.sign_in_removal"
#: The section of the platform-settings channel that says "look for open removals".
SECTION = "sign_in_removal"
WAIT_SECONDS = 10.0
_LOOK_SECONDS = 1.0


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
    #: ``False``: the person is blocked, and their Cognito user is still to be deleted.
    finished: bool
    #: Cognito users in a pool that is not this deployment's: left as they are.
    upstream_elsewhere: int = 0


def _str(value: Any) -> str:
    return str(value or "").strip()


def _settings() -> Any:
    from kdcube_ai_app.apps.chat.sdk.config import get_settings

    return get_settings()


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


def own_realms(config: BundleLoginConfig) -> frozenset[str]:
    """The names this deployment's user pool has on an identity link; the second is the older one."""
    return frozenset({config.issuer_url, "cognito"})


def _identity(edge: Mapping[str, Any]) -> tuple[str, str, str]:
    actor = edge.get("from") or {}
    return _str(actor.get("authority_id")), _str(actor.get("provider")).lower(), _str(actor.get("subject"))


async def _identities(
    config: BundleLoginConfig,
    resolver: PlatformPrincipalResolver,
    user_id: str,
    user: Any | None,
    edges: list[dict[str, Any]],
    removed_at: int | None,
    marked: Iterable[RemovedIdentity] = (),
) -> list[RemovedIdentity]:
    """Every identity of the person: the linked ones, and those their record and id name.

    ``removed_at`` is set when this removal is repeated. The first call wrote down
    the former accounts. Looking for them again would find whoever has signed up
    under the old name since, so only an identity still linked is looked at.
    """
    linked = {key for key in map(_identity, edges) if key[1] and key[2]}
    named = set()
    if user is not None:
        named.add((_str(user.provider).lower(), _str(user.provider_subject)))
    provider, _, subject = user_id.partition(":")
    named.add((provider.lower(), subject.partition("~")[0]))
    known = {key[1:] for key in linked} | {(row.provider, row.subject) for row in marked}
    own = {(config.issuer_url, *key) for key in named if all(key) and key not in known}
    return [
        RemovedIdentity(
            authority_id=authority_id,
            provider=provider,
            subject=subject,
            account=(
                await resolver.former_account(
                    provider=provider, subject=subject, linked_to=user_id, removed_at=removed_at,
                )
                if removed_at is None or (authority_id, provider, subject) in linked
                else ""
            ),
            delete_upstream=(
                config.authenticator_kind == "cognito" and provider == "cognito" and authority_id in own_realms(config)
            ),
            linked=(authority_id, provider, subject) in linked,
        )
        for authority_id, provider, subject in sorted(linked | own)
    ]


async def _erase_platform_sessions(settings: Any, user_id: str) -> None:
    from kdcube_ai_app.auth.sessions import SessionManager

    await SessionManager(
        settings.REDIS_URL, _str(settings.TENANT) or "default", _str(settings.PROJECT) or "default",
    ).erase_user(user_id)


def error_kind(exc: Exception) -> str:
    """What went wrong without its text, which may name the person."""
    response = getattr(exc, "response", None)
    error = response.get("Error") if isinstance(response, Mapping) else None
    return _str((error or {}).get("Code")) or type(exc).__name__


@dataclass(frozen=True)
class RemovalParts:
    """What both services use for a removal."""

    settings: Any
    config: BundleLoginConfig
    authority: Any
    store: Any
    resolver: PlatformPrincipalResolver

    @classmethod
    def of(cls, settings: Any) -> "RemovalParts | None":
        config = bundle_login_config(settings)
        authority = get_bundle_session_authority()
        store = authority._active_authority_store()  # noqa: SLF001 - same package
        if config is None or store is None:
            return None
        return cls(
            settings, config, authority, store,
            platform_principal_resolver(config, settings=settings, authority=authority),
        )

    async def block(
        self, user_id: str, *, app: str, marked: Iterable[RemovedIdentity] = (),
    ) -> BundleUserRemoval:
        """Step 1. Safe to repeat; ``marked`` are the identities an earlier call wrote down."""

        async def mark(edges: list[dict[str, Any]]) -> BundleUserRemoval:
            user = await self.authority.get_user(user_id)
            removed_at = await self.store.get_removed_at(user_id)
            return await self.store.remove_user(
                user_id,
                identities=await _identities(self.config, self.resolver, user_id, user, edges, removed_at, marked),
                requested_by=app,
            )

        removal = await self.resolver.forget(user_id, mark)
        await self.erase_platform_sessions(user_id, removal.identities)
        return removal

    async def erase_platform_sessions(self, user_id: str, identities: Iterable[RemovedIdentity]) -> None:
        for account in sorted({user_id, *(row.account for row in identities)} - {""}):
            await _erase_platform_sessions(self.settings, account)


async def _say_open(settings: Any) -> None:
    from kdcube_ai_app.infra.platform_settings.updates import publish_platform_settings_update
    from kdcube_ai_app.infra.redis.client import get_async_redis_client

    await publish_platform_settings_update(
        get_async_redis_client(settings.REDIS_URL),
        tenant=_str(settings.TENANT), project=_str(settings.PROJECT),
        section=SECTION, scope="open", actor="runtime",
    )


async def _wait_until_finished(store: Any, user_id: str) -> bool:
    for _ in range(int(WAIT_SECONDS / _LOOK_SECONDS)):
        if not await store.is_removal_open(user_id):
            return True
        await asyncio.sleep(_LOOK_SECONDS)
    return not await store.is_removal_open(user_id)


async def remove_sign_in(user_id: str) -> SignInRemoval:
    settings = _settings()
    app = _require_caller(settings)
    target = _str(user_id)
    if not target or target == "anonymous":
        raise SignInRemovalRefused("sign_in_removal_user_required")
    parts = RemovalParts.of(settings)
    if parts is None:
        # Without the platform's own durable sessions nothing could keep an old
        # sign-in out, so the person would not be blocked.
        raise SignInRemovalRefused("sign_in_removal_not_supported")
    try:
        removal = await parts.block(target, app=app)
        if any(row.delete_upstream for row in removal.identities):
            await _say_open(settings)
            finished = await _wait_until_finished(parts.store, target)
        else:
            await parts.store.finish_removal(target)
            finished = True
    except Exception as exc:
        cause = error_kind(exc)
        logger.error("Sign-in removal stopped app=%s cause=%s; repeat it to finish", app, cause)
        raise SignInRemovalIncomplete(f"sign_in_removal_incomplete: {cause}") from None
    logger.info("Sign-in removed app=%s finished=%s", app, finished)
    return SignInRemoval(
        removed_at=removal.removed_at, finished=finished, upstream_elsewhere=len({
            row.subject for row in removal.identities
            if row.provider == "cognito" and row.authority_id not in own_realms(parts.config)
        }),
    )


__all__ = [
    "SignInRemoval",
    "SignInRemovalIncomplete",
    "SignInRemovalRefused",
    "remove_sign_in",
]
