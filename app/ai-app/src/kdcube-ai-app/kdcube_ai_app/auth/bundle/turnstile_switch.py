# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Switch the Turnstile check at sign-in off for a while, without a new version of the settings.

``auth.turnstile`` is a descriptor setting, and the check fails closed: while
Cloudflare does not answer, nobody signs in with a password. Where the
settings are published by a pipeline, emptying ``site_key`` takes as long as
an update. This switch is the quick way for that time.

- It only switches the check **off**, and only until a set time (at most
  ``MAX_MINUTES``). Then the check is on again by itself. It never turns on a
  check the descriptor does not configure.
- The descriptor stays the configuration. The switch is one Redis value with
  an expiry. When it is missing, expired, malformed or unreadable, the
  descriptor decides: a lost switch never loses the check.
- Each ingress worker keeps the switch in memory and rereads it when the
  platform-settings channel says so, and each time that listener subscribes.
  A sign-in reads nothing more than before.
- Who switched it, when, until when and why is kept beside it (the last
  ``HISTORY_LENGTH`` changes) and written to the log.

An administrator uses ``/admin/sign-in/turnstile``. When no administrator is
signed in, somebody with access to the service's container uses::

    python -m kdcube_ai_app.auth.bundle.turnstile_switch off --minutes 60 --by "<who>" --reason "<why>"
    python -m kdcube_ai_app.auth.bundle.turnstile_switch on --by "<who>"
    python -m kdcube_ai_app.auth.bundle.turnstile_switch status
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from typing import Any, Callable

from kdcube_ai_app.infra.namespaces import CONFIG
from kdcube_ai_app.infra.platform_settings.updates import PlatformSettingsUpdate, publish_platform_settings_update

logger = logging.getLogger(__name__)

SECTION = "turnstile"
DEFAULT_MINUTES = 60
MAX_MINUTES = 24 * 60
HISTORY_LENGTH = 100
READ_TRIES = 3
#: Machines' clocks differ a little: the one that switched and the one that reads.
CLOCK_SLACK_SECONDS = 120


class TurnstileSwitchRefused(ValueError):
    """The change was not made; the text says why."""


def _state_key(tenant: str, project: str) -> str:
    return CONFIG.TURNSTILE_SWITCH.STATE_KEY_FMT.format(tenant=tenant, project=project)


def _history_key(tenant: str, project: str) -> str:
    return CONFIG.TURNSTILE_SWITCH.HISTORY_KEY_FMT.format(tenant=tenant, project=project)


def _iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat(timespec="seconds")


def _decode(raw: Any) -> Any:
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    return json.loads(raw)


def _off_until(raw: Any) -> float:
    """When the stored switch ends, or 0 when there is none that can be trusted."""
    if raw is None:
        return 0.0
    try:
        value = _decode(raw)["off_until"]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("off_until is not a number")
        return float(value)
    except Exception:  # noqa: BLE001 - a malformed switch is no switch: the descriptor decides
        logger.error("The stored Turnstile switch is malformed; the descriptor decides")
        return 0.0


def _is_off(until: float, now: float) -> bool:
    # An end further away than the longest one allowed did not come from the writer below.
    return 0.0 < until - now <= MAX_MINUTES * 60 + CLOCK_SLACK_SECONDS


class TurnstileSwitch:
    """This process's view of the switch, and the platform-settings handler that keeps it current."""

    def __init__(self, clock: Callable[[], float] = time.time, retry_seconds: float = 0.2) -> None:
        self._clock = clock
        self._retry_seconds = retry_seconds
        self._until = 0.0

    def is_off(self) -> bool:
        return _is_off(self._until, self._clock())

    async def reload(self, redis: Any, *, tenant: str, project: str) -> None:
        for attempt in range(1, READ_TRIES + 1):
            try:
                raw = await redis.get(_state_key(tenant, project))
                break
            except Exception:
                if attempt == READ_TRIES:
                    self._until = 0.0
                    logger.error("The Turnstile switch could not be read; the descriptor decides")
                    # On subscribe the listener tries again. On a notice it only logs: the check stays on in this
                    # worker until the next notice, so an administrator repeats the change.
                    raise
                await asyncio.sleep(self._retry_seconds)
        self._until = _off_until(raw)
        if self.is_off():
            logger.warning("Turnstile is switched off at sign-in until %s", _iso(self._until))

    def handler(self, redis: Any) -> Callable[[PlatformSettingsUpdate], Any]:
        async def handle(event: PlatformSettingsUpdate) -> None:
            await self.reload(redis, tenant=event.tenant, project=event.project)

        return handle


_SWITCH = TurnstileSwitch()


def turnstile_switch() -> TurnstileSwitch:
    """The switch of this process."""
    return _SWITCH


async def set_turnstile_switch(
    redis: Any,
    *,
    tenant: str,
    project: str,
    off: bool,
    actor: str,
    minutes: int = DEFAULT_MINUTES,
    reason: str = "",
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Store the switch and its record together, then tell every ingress worker."""
    actor, reason = str(actor or "").strip()[:200], str(reason or "").strip()[:500]
    if not actor:
        raise TurnstileSwitchRefused("Name who switches it.")
    if off and (isinstance(minutes, bool) or not isinstance(minutes, int) or not 1 <= minutes <= MAX_MINUTES):
        raise TurnstileSwitchRefused(f"minutes must be a whole number from 1 to {MAX_MINUTES}.")
    now = clock()
    record: dict[str, Any] = {"state": "off" if off else "on", "by": actor, "at": _iso(now), "reason": reason}
    if off:
        record["until"] = _iso(now + minutes * 60)
    state_key, history_key = _state_key(tenant, project), _history_key(tenant, project)
    async with redis.pipeline(transaction=True) as batch:
        if off:
            batch.set(state_key, json.dumps({"off_until": now + minutes * 60}), ex=minutes * 60)
        else:
            batch.delete(state_key)
        batch.lpush(history_key, json.dumps(record))
        batch.ltrim(history_key, 0, HISTORY_LENGTH - 1)
        await batch.execute()
    logger.warning("Turnstile at sign-in switched %s by %s until %s: %s",
                   record["state"], actor, record.get("until", "-"), reason or "(no reason given)")
    event = await publish_platform_settings_update(
        redis, tenant=tenant, project=project, section=SECTION, scope="switch",
        changed=("auth.turnstile",), reason="turnstile-switch", actor=actor,
    )
    return {**record, "workers_told": event.subscriber_count or 0}


async def read_turnstile_switch(
    redis: Any, *, tenant: str, project: str, clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """What is stored now, and the last changes, newest first."""
    until = _off_until(await redis.get(_state_key(tenant, project)))
    history = []
    for raw in await redis.lrange(_history_key(tenant, project), 0, HISTORY_LENGTH - 1):
        try:
            history.append(_decode(raw))
        except (TypeError, ValueError):
            continue
    off = _is_off(until, clock())
    return {"switched_off": off, **({"until": _iso(until)} if off else {}), "history": history}


async def _command(args: argparse.Namespace) -> dict[str, Any]:
    from kdcube_ai_app.apps.chat.sdk.config import get_settings
    from kdcube_ai_app.infra.redis.client import get_async_redis_client

    settings = get_settings()
    redis = get_async_redis_client(settings.REDIS_URL)
    where = {"tenant": settings.TENANT, "project": settings.PROJECT}
    if args.action == "status":
        return await read_turnstile_switch(redis, **where)
    return await set_turnstile_switch(
        redis, **where, off=args.action == "off", actor=args.by, reason=args.reason,
        minutes=getattr(args, "minutes", DEFAULT_MINUTES),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="turnstile_switch", description="Switch the Turnstile check at sign-in off for a while.")
    actions = parser.add_subparsers(dest="action", required=True)
    for name in ("off", "on"):
        action = actions.add_parser(name)
        action.add_argument("--by", required=True, help="who switches it; kept in the record")
        action.add_argument("--reason", default="", help="why; kept in the record")
        if name == "off":
            action.add_argument("--minutes", type=int, default=DEFAULT_MINUTES, help=f"1 to {MAX_MINUTES}; then it is on again")
    actions.add_parser("status")
    try:
        answer = asyncio.run(_command(parser.parse_args(argv)))
    except TurnstileSwitchRefused as refused:
        print(json.dumps({"error": str(refused)}))
        return 2
    print(json.dumps(answer, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
