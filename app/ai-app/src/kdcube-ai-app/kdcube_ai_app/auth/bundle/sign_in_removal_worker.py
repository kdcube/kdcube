# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""``chat-ingress`` finishes the sign-in removals an app asked for.

The service that runs the apps blocks a person and leaves an open mark in the
users table (``sign_in_removal``). This service holds the AWS right to delete a
Cognito user and runs no app's code, so it does that part.

It looks for open marks when it starts, when its settings listener connects again
and when a message says there is one, never on a clock while nothing is open. It
checks again that the settings name the app on the mark, and deletes only the
exact subjects on it, in this deployment's own pool.

All apps share one process and one database, so this service cannot know for
certain which app wrote a mark. ``max_per_hour_per_process`` limits what a fault
there could do. The count is kept in this process, where no app can reach it.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from kdcube_ai_app.auth.bundle.login_lane import BundleLoginConfig
from kdcube_ai_app.auth.bundle.session_store import OpenRemoval
from kdcube_ai_app.auth.bundle.sign_in_removal import (
    SETTING,
    RemovalParts,
    allowed_apps,
    error_kind,
    own_realms,
)
from kdcube_ai_app.auth.implementations.cognito_user_removal import CognitoUserRemover
from kdcube_ai_app.infra.namespaces import ns_key

logger = logging.getLogger(__name__)

DEFAULT_MAX_PER_HOUR = 5
RETRY_SECONDS = (60, 300, 900, 3600)
#: Longer than one removal takes. Another process leaves it alone meanwhile.
CLAIM_SECONDS = 300
_LIMIT = 100


def max_per_hour(settings: Any) -> int:
    value = settings.plain(SETTING)
    given = value.get("max_per_hour_per_process") if isinstance(value, Mapping) else None
    if given is None:
        return DEFAULT_MAX_PER_HOUR
    # Anything that is not a plain number allows nothing.
    return max(0, given) if isinstance(given, int) and not isinstance(given, bool) else 0


class Allowance:
    """One deletion at the start, then more by and by, up to an hour's worth.

    A process that restarts again and again gets one each time, not an hour's worth.
    """

    def __init__(self, per_hour: int, clock: Callable[[], float]) -> None:
        self._per_hour, self._clock = per_hour, clock
        self._left, self._at = float(min(1, per_hour)), clock()

    def wait_seconds(self) -> float | None:
        """Until the next deletion is allowed; ``None``: never."""
        if self._per_hour <= 0:
            return None
        now = self._clock()
        self._left = min(self._per_hour, self._left + (now - self._at) * self._per_hour / 3600)
        self._at = now
        return 0.0 if self._left >= 1 - 1e-9 else (1 - self._left) * 3600 / self._per_hour

    def take(self) -> bool:
        if self.wait_seconds() != 0.0:
            return False
        self._left -= 1
        return True

    def give_back(self) -> None:
        self._left = min(self._per_hour, self._left + 1)


@dataclass
class _Try:
    count: int
    last: float
    not_before: float


def _cognito_remover(config: BundleLoginConfig) -> CognitoUserRemover:
    return CognitoUserRemover(region=config.region, user_pool_id=config.user_pool_id)


class SignInRemovalWorker:
    def __init__(self, settings: Any, redis: Any, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._settings, self._redis, self._clock = settings, redis, clock
        self._allowance = Allowance(max_per_hour(settings), clock)
        self._tries: dict[str, _Try] = {}
        self._remover: Any | None = None
        self._wake = asyncio.Event()
        self._limit_said = False

    @staticmethod
    def wanted(settings: Any) -> bool:
        return bool(allowed_apps(settings))

    def look(self, _update: Any = None) -> None:
        """Somebody asked, or a message may have been missed."""
        # An app that asks again need not wait out a long pause.
        for tried in self._tries.values():
            tried.not_before = min(tried.not_before, tried.last + RETRY_SECONDS[0])
        self._wake.set()

    async def run(self) -> None:
        while True:
            self._wake.clear()
            try:
                pause = await self.work()
            except Exception as exc:  # noqa: BLE001 - the marks stay open
                logger.error("Open sign-in removals could not be read cause=%s", error_kind(exc))
                pause = RETRY_SECONDS[0]
            try:
                await asyncio.wait_for(self._wake.wait(), None if pause is None else max(1.0, pause))
            except asyncio.TimeoutError:
                pass

    async def work(self) -> float | None:
        """Finish what can be finished; the seconds until something is due, ``None`` when nothing is."""

        parts = RemovalParts.of(self._settings)
        if parts is None:
            return None
        apps = allowed_apps(self._settings)
        rows = await parts.store.open_removals(limit=_LIMIT)
        self._tries = {row.subject: self._tries[row.subject] for row in rows if row.subject in self._tries}
        due: list[float] = [self._clock() + RETRY_SECONDS[-1]] if len(rows) == _LIMIT else []
        waiting = refused = 0
        for row in rows:
            now = self._clock()
            if row.requested_by not in apps:
                refused += 1
                continue
            tried = self._tries.get(row.subject)
            if tried is not None and tried.not_before > now:
                due.append(tried.not_before)
                continue
            if self._to_delete(parts, row) and (pause := self._allowance.wait_seconds()) != 0.0:
                waiting += 1
                if pause is not None:
                    due.append(now + pause)
                continue
            claim = self._claim_key(row.subject)
            if not await self._redis.set(claim, "1", nx=True, ex=CLAIM_SECONDS):
                due.append(now + CLAIM_SECONDS)
                continue
            try:
                if not await self._finish(parts, row):
                    waiting += 1
                    due.append(self._clock() + (self._allowance.wait_seconds() or RETRY_SECONDS[-1]))
            except Exception as exc:  # noqa: BLE001 - one removal does not stop the others
                count = tried.count + 1 if tried is not None else 1
                pause = RETRY_SECONDS[min(count, len(RETRY_SECONDS)) - 1]
                now = self._clock()
                self._tries[row.subject] = _Try(count, now, now + pause)
                due.append(now + pause)
                logger.error(
                    "Sign-in removal stopped app=%s cause=%s; next try in %s s", row.requested_by, error_kind(exc), pause,
                )
            finally:
                await self._redis.delete(claim)
        if refused:
            logger.error("ALARM: %s open sign-in removals name an app that may not ask; left alone", refused)
        if waiting and not self._limit_said:
            logger.error(
                "ALARM: the limit of sign-in removals is reached (max_per_hour_per_process); %s waiting", waiting,
            )
        self._limit_said = bool(waiting)
        return max(0.0, min(due) - self._clock()) if due else None

    def _claim_key(self, subject: str) -> str:
        digest = hashlib.sha256(subject.encode("utf-8")).hexdigest()
        return ns_key(
            f"kdcube:auth:sign-in-removal:claim:{digest}",
            tenant=self._settings.TENANT, project=self._settings.PROJECT,
        )

    @staticmethod
    def _to_delete(parts: RemovalParts, row: OpenRemoval) -> list[str]:
        return sorted({
            identity.subject for identity in row.identities
            if identity.delete_upstream and identity.provider == "cognito"
            and identity.authority_id in own_realms(parts.config)
        })

    async def _finish(self, parts: RemovalParts, row: OpenRemoval) -> bool:
        """``False`` when the limit is reached before the last user is deleted."""

        # The other service may have stopped anywhere, so its part is done again first.
        removal = await parts.block(row.subject, app=row.requested_by, marked=row.identities)
        deleted = 0
        for subject in self._to_delete(parts, OpenRemoval(row.subject, row.requested_by, removal.identities)):
            if not self._allowance.take():
                return False
            if self._remover is None:
                self._remover = _cognito_remover(parts.config)
            if await self._remover.remove(subject):
                deleted += 1
            else:
                self._allowance.give_back()
            await parts.store.upstream_deleted(row.subject, subject)
        # A request that was already past sign-in may have written its session again.
        await parts.erase_platform_sessions(row.subject, removal.identities)
        await parts.store.finish_removal(row.subject)
        logger.info("Sign-in removed for good app=%s upstream_deleted=%s", row.requested_by, deleted)
        return True


__all__ = ["Allowance", "SignInRemovalWorker", "max_per_hour"]
