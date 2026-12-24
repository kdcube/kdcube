# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Throttling for the platform's own sign-in page: the password, challenge and
reset steps, per client address and per account.

The platform session routes skip the gateway's request throttling, so these
steps count their own attempts. Each key allows ``limit`` attempts in a fixed
window; past it the step answers ``try_later`` without calling the
authenticator. A step the authenticator accepts gives its own count back to the
address, so many people who sign in behind one address do not stop each other;
the account keeps its count. An attempt refused for its address asked the
authenticator nothing and is not counted: people who press the button at the same
moment and try again would otherwise keep the address closed for themselves.
Accounts are counted by a hash of the lower-cased email, so the counters never
hold an address in clear.

Counters live in Redis when the ingress has one, shared by every replica, and
fall back to this process's memory when Redis is not reachable: a sign-in is
never refused because a counter could not be read.
"""

from __future__ import annotations

import hashlib
import logging
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)

KEY_PREFIX = "kdcube:platform-sign-in:throttle"


@dataclass(frozen=True)
class ThrottleRule:
    limit: int
    window_seconds: int


#: Attempts per client address and per account. A person who mistypes a few
#: times is never stopped; a script trying many passwords or many accounts is.
DEFAULT_RULES = {
    "address": ThrottleRule(limit=30, window_seconds=600),
    "account": ThrottleRule(limit=10, window_seconds=900),
    "reset": ThrottleRule(limit=5, window_seconds=3600),
}


def account_key(email: str) -> str:
    return hashlib.sha256(str(email or "").strip().lower().encode("utf-8")).hexdigest()[:32]


class MemoryCounters:
    """Fixed-window counters in this process."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._windows: dict[str, tuple[int, int]] = {}

    async def hit(self, key: str, window_seconds: int) -> int:
        window = int(self._clock()) // max(1, window_seconds)
        current, count = self._windows.get(key, (window, 0))
        count = count + 1 if current == window else 1
        self._windows[key] = (window, count)
        if len(self._windows) > 50_000:
            stale = [name for name, (seen, _count) in self._windows.items() if seen < window]
            for name in stale:
                self._windows.pop(name, None)
        return count

    async def give_back(self, key: str, window_seconds: int, window: int) -> None:
        """Take one count off ``key`` in the window it was counted in; nothing when that window is over."""
        current, count = self._windows.get(key, (window, 0))
        if current == window and count > 0:
            self._windows[key] = (window, count - 1)

    def window(self, window_seconds: int) -> int:
        return int(self._clock()) // max(1, window_seconds)


class RedisCounters:
    """Fixed-window counters in Redis (``INCR`` then ``EXPIRE`` on first hit)."""

    def __init__(self, client: Any, clock: Callable[[], float] = time.time) -> None:
        self._client = client
        self._clock = clock

    async def hit(self, key: str, window_seconds: int) -> int:
        window = int(self._clock()) // max(1, window_seconds)
        name = f"{KEY_PREFIX}:{key}:{window}"
        count = int(await self._client.incr(name))
        if count == 1:
            await self._client.expire(name, window_seconds + 5)
        return count

    async def give_back(self, key: str, window_seconds: int, window: int) -> None:
        """Take one count off ``key`` in the window it was counted in; nothing when that window is over."""
        name = f"{KEY_PREFIX}:{key}:{window}"
        if int(await self._client.decr(name)) < 0:
            # The window's counter had run out, and DECR made a new one that would never end.
            await self._client.delete(name)

    def window(self, window_seconds: int) -> int:
        return int(self._clock()) // max(1, window_seconds)


@dataclass(frozen=True)
class AddressAttempt:
    """One counted attempt of a client address."""

    allowed: bool
    store: Any
    key: str
    window_seconds: int
    window: int

    async def give_back(self) -> None:
        """The authenticator accepted this step, or was never asked: it does not count against the address."""
        try:
            await self.store.give_back(self.key, self.window_seconds, self.window)
        except Exception:  # noqa: BLE001 - the attempt stays counted; a sign-in never fails for it
            logger.warning("sign-in throttle: an attempt stays counted", exc_info=True)


class SignInThrottle:
    def __init__(
        self,
        counters: Any | None = None,
        *,
        rules: dict[str, ThrottleRule] | None = None,
        fallback: MemoryCounters | None = None,
        counters_factory: Callable[[], Awaitable[Any]] | None = None,
    ) -> None:
        self._counters = counters
        self._factory = counters_factory
        self._fallback = fallback or MemoryCounters()
        self._rules = {**DEFAULT_RULES, **dict(rules or {})}

    async def _store(self) -> Any:
        if self._counters is None and self._factory is not None:
            try:
                self._counters = await self._factory()
            except Exception:  # noqa: BLE001 - no Redis: count in memory
                logger.warning("sign-in throttle: Redis unavailable, counting in this process", exc_info=True)
                self._factory = None
        return self._counters or self._fallback

    async def _over(self, kind: str, key: str, *, count_refused: bool = True) -> bool:
        rule = self._rules[kind]
        store = await self._store()
        window = store.window(rule.window_seconds)
        try:
            count = await store.hit(f"{kind}:{key}", rule.window_seconds)
        except Exception:  # noqa: BLE001 - a counter that cannot be read never refuses a sign-in
            logger.warning("sign-in throttle: counter failed, counting in this process", exc_info=True)
            store = self._fallback
            window = store.window(rule.window_seconds)
            count = await store.hit(f"{kind}:{key}", rule.window_seconds)
        if count <= rule.limit:
            return False
        if not count_refused:
            await AddressAttempt(allowed=False, store=store, key=f"{kind}:{key}", window_seconds=rule.window_seconds,
                                 window=window).give_back()
        return True

    async def address_attempt(self, address: str) -> "AddressAttempt":
        """Count one attempt from a client address, to be given back when the authenticator accepts it."""
        key, rule = f"address:{address or 'unknown'}", self._rules["address"]
        store = await self._store()
        # Read before counting: at a window's edge the attempt may stay counted, but no other one is given back.
        window = store.window(rule.window_seconds)
        return AddressAttempt(allowed=await self.allow_address(address), store=store, key=key,
                              window_seconds=rule.window_seconds, window=window)

    async def allow(self, *, address: str, email: str = "", reset: bool = False) -> bool:
        """Count one attempt; ``False`` when the address or the account is past its limit."""
        over = not await self.allow_address(address)
        if email:
            over = not await self.allow_account(email, reset=reset) or over
        return not over

    async def allow_address(self, address: str) -> bool:
        """Count one attempt from a client address; ``False`` past its limit."""
        return not await self._over("address", address or "unknown", count_refused=False)

    async def allow_account(self, email: str, *, reset: bool = False) -> bool:
        """Count one attempt on an account (or one reset); ``False`` past its limit.

        Counted only for requests that already passed the step's other checks,
        so a script that cannot pass them cannot use up a person's attempts.
        """
        if not email:
            return True
        return not await self._over("reset" if reset else "account", account_key(email))


_DEFAULT: SignInThrottle | None = None


def default_throttle() -> SignInThrottle:
    """The ingress's throttle, on its Redis when configured."""
    global _DEFAULT
    if _DEFAULT is None:
        async def redis_counters() -> Any:
            from kdcube_ai_app.apps.chat.sdk.config import get_settings
            from kdcube_ai_app.infra.redis.client import get_async_redis_client

            url = str(getattr(get_settings(), "REDIS_URL", "") or "")
            if not url:
                raise RuntimeError("no REDIS_URL")
            return RedisCounters(get_async_redis_client(url))

        _DEFAULT = SignInThrottle(counters_factory=redis_counters)
    return _DEFAULT


__all__ = ["AddressAttempt", "DEFAULT_RULES", "MemoryCounters", "RedisCounters", "SignInThrottle", "ThrottleRule", "account_key", "default_throttle"]
