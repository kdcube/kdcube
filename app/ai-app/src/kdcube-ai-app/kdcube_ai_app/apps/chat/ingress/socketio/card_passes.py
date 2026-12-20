# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The passes of an ingress process's own Card sockets, kept true by the stream of authority changes.

A socket signed in with a Card gets a pass when it connects (``card_pass.issue_pass``), kept in that socket's own
session: a process knows its own connections, nothing else. Each command of the socket carries the pass, so neither
ingress nor the worker reads the Card for it.

One ``AuthorityChangeReader`` per scope (tenant and project) follows the stream while this process holds a Card socket
of the scope:

- a change that ended a Card closes that Card's sockets;
- a change of a Card, or of a Control (which may concern any Card under it), takes the pass of the sockets concerned
  away at once, and gives each a new one read from the Card again, spread over ``RENEW_SPREAD_SECONDS``; meanwhile
  their commands are checked on the Card;
- ``close_all`` (Redis restarted, or a gap the stream no longer covers) closes every Card socket of the scope;
- while the reader is not current (``takes_commands`` false), a command gets a retryable answer and is never dropped.

What is remembered here is only which sockets this process holds; the pass itself is in the socket's session, and the
Card stays in Redis. Without a signing key nothing is issued, and the commands are checked on the Card as before.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from typing import Any, Callable, Mapping

from connection_hub.delegated_credentials.change_signal import AuthorityChangeReader
from connection_hub.delegated_credentials.live_grant import (
    LiveGrantCardError,
    live_grants_for_resource,
    resolve_live_grant_card,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.card_pass import (
    PassCard,
    PassKeys,
    PassNotUsable,
    issue_pass,
    pass_keys,
    read_pass,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.serving import (
    delegated_card_store,
)

LOGGER = logging.getLogger("kdcube.data_bus.card_passes")
# Where the pass lives in the socket's session, and its number (one more with each new pass of the socket).
SESSION_PASS = "card_pass"
SESSION_PASS_NUMBER = "card_pass_number"
# The new passes a change gives are spread over this long, so that the Cards are not all read at once.
RENEW_SPREAD_SECONDS = 3.0
_READ_BLOCK_MS = 5000
_RETRY_SECONDS = 1.0
Scope = tuple[str, str]  # (tenant, project)


def _text(value: Any) -> str:
    return str(value or "").strip()


class CardPasses:
    """Per ingress process: the Card sockets of each scope, their passes, and the reader that keeps them true."""

    def __init__(self, sio: Any, redis: Callable[[], Any], *, keys: Callable[[], Any] = pass_keys,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._sio = sio
        self._redis = redis
        self._keys = keys
        self._clock = clock
        self._sockets: dict[Scope, dict[str, str]] = {}  # scope -> sid -> access id
        self._readers: dict[Scope, AuthorityChangeReader] = {}
        self._tasks: dict[Scope, asyncio.Task] = {}
        self._renewing: set[asyncio.Task] = set()

    # ---------- the socket's lifecycle ----------

    async def connected(self, sid: str, *, data_bus_scope: Mapping[str, Any]) -> bool:
        """Issue the first pass of a Card socket. False when no pass is used for it (no key, or no pass fits)."""
        if _text(data_bus_scope.get("credential_kind")) != "delegated_card":
            return False
        keys = await self._keys()
        if keys is None:
            return False
        scope = (_text(data_bus_scope.get("tenant")), _text(data_bus_scope.get("project")))
        access_id = _text(data_bus_scope.get("access_id"))
        if not all(scope) or not access_id:
            return False
        self._sockets.setdefault(scope, {})[sid] = access_id
        self._listen(scope)
        return await self._issue(sid, keys=keys, data_bus_scope=data_bus_scope)

    def disconnected(self, sid: str) -> None:
        for scope, sockets in list(self._sockets.items()):
            if sockets.pop(sid, None) is not None and not sockets:
                self._sockets.pop(scope, None)
                task = self._tasks.pop(scope, None)
                # The reader's own task closing the scope's last socket ends by itself (``_follow`` sees no socket);
                # cancelling it here would cancel the close it is in the middle of.
                if task is not None and task is not asyncio.current_task():
                    task.cancel()
                self._readers.pop(scope, None)

    def stop(self) -> None:
        for task in [*self._tasks.values(), *self._renewing]:
            task.cancel()
        self._tasks.clear()
        self._readers.clear()
        self._renewing.clear()
        self._sockets.clear()

    # ---------- a command ----------

    async def pass_for_command(
        self, sid: str, *, socket_session: Mapping[str, Any], data_bus_scope: Mapping[str, Any],
    ) -> tuple[PassCard | None, str | None, dict[str, Any] | None]:
        """The socket's pass for a command: ``(card, token, None)``; ``(None, None, None)`` when the command is
        checked on the Card as before; ``(None, None, rejection)`` while the changes are not known to be current."""
        token = _text((socket_session or {}).get(SESSION_PASS))
        if not token:
            return None, None, None
        scope = (_text(data_bus_scope.get("tenant")), _text(data_bus_scope.get("project")))
        access_id = _text(data_bus_scope.get("access_id"))
        if not access_id or (self._sockets.get(scope) or {}).get(sid) != access_id:
            # A pass counts only for a socket this process still holds for that Card; a closed one is never trusted.
            return None, None, None
        reader = self._readers.get(scope)
        if reader is None or not reader.takes_commands():
            return None, None, {
                "index": None,
                "error": "current delegated Card state is unavailable",
                "error_type": "delegated_card_unavailable",
                "reason": "authority_changes_not_current",
                "retryable": True,
                "status": 503,
            }
        keys = await self._keys()
        if keys is None:
            return None, None, None
        try:
            card = read_pass(keys, token, connection_id=sid, access_id=access_id,
                             resource=_text(data_bus_scope.get("resource")),
                             client_id=_text(data_bus_scope.get("client_id")),
                             grantor_subject=_text(data_bus_scope.get("grantor_user_id")),
                             delegate_subject=_text(data_bus_scope.get("delegate_identity")))
        except PassNotUsable as exc:
            # An ended pass (its hour, or a rotated key) is renewed here; this command is checked on the Card.
            LOGGER.info("[card_passes] pass not usable sid=%s code=%s; renewing", sid, exc.code)
            self._renew_later(sid, keys=keys, data_bus_scope=data_bus_scope, delay=0.0)
            return None, None, None
        return card, token, None

    # ---------- passes ----------

    async def _issue(self, sid: str, *, keys: PassKeys, data_bus_scope: Mapping[str, Any]) -> bool:
        tenant, project = _text(data_bus_scope.get("tenant")), _text(data_bus_scope.get("project"))
        try:
            card = await resolve_live_grant_card(
                self._redis(), tenant=tenant, project=project, access_id=_text(data_bus_scope.get("access_id")),
                expected_client_id=_text(data_bus_scope.get("client_id")),
                expected_grantor_subject=_text(data_bus_scope.get("grantor_user_id")),
                expected_delegate_subject=_text(data_bus_scope.get("delegate_identity")),
                card_store=delegated_card_store(tenant=tenant, project=project))
        except LiveGrantCardError as exc:
            LOGGER.warning("[card_passes] Card unavailable for a pass sid=%s reason=%s", sid, exc.reason)
            await self._forget_pass(sid)
            return False
        if card is None:
            await self._close(sid, reason="card_ended")
            return False
        if live_grants_for_resource(card, _text(data_bus_scope.get("resource"))) is None:
            # Its Controls no longer allow the resource: no pass, so each command is refused on the Card as it is.
            LOGGER.info("[card_passes] Card no longer covers the resource sid=%s; no pass", sid)
            await self._forget_pass(sid)
            return False
        session = dict(await self._sio.get_session(sid) or {})
        number = int(session.get(SESSION_PASS_NUMBER) or 0) + 1
        token = issue_pass(keys, card, connection_id=sid, resource=_text(data_bus_scope.get("resource")),
                           number=number)
        if token is None:
            LOGGER.info("[card_passes] no pass fits sid=%s; its commands are checked on the Card", sid)
            session.pop(SESSION_PASS, None)
        else:
            session[SESSION_PASS], session[SESSION_PASS_NUMBER] = token, number
        await self._sio.save_session(sid, session)
        return token is not None

    async def _forget_pass(self, sid: str) -> None:
        try:
            session = dict(await self._sio.get_session(sid) or {})
        except Exception:  # noqa: BLE001 - the socket may be gone
            return
        if session.pop(SESSION_PASS, None) is not None:
            await self._sio.save_session(sid, session)

    def _renew_later(self, sid: str, *, keys: PassKeys, data_bus_scope: Mapping[str, Any], delay: float) -> None:
        async def renew() -> None:
            if delay:
                await asyncio.sleep(delay)
            try:
                await self._issue(sid, keys=keys, data_bus_scope=data_bus_scope)
            except Exception:  # noqa: BLE001 - the socket keeps no pass; its commands are checked on the Card
                LOGGER.warning("[card_passes] pass renewal failed sid=%s", sid, exc_info=True)
                await self._forget_pass(sid)

        task = asyncio.create_task(renew())
        self._renewing.add(task)
        task.add_done_callback(self._renewing.discard)

    async def _close(self, sid: str, *, reason: str) -> None:
        LOGGER.info("[card_passes] closing sid=%s reason=%s", sid, reason)
        # The pass goes first and the socket stops counting as held, so nothing can be decided on it while it closes.
        await self._forget_pass(sid)
        self.disconnected(sid)
        try:
            await self._sio.disconnect(sid)
        except Exception:  # noqa: BLE001 - it may be gone already
            LOGGER.debug("[card_passes] disconnect failed sid=%s", sid, exc_info=True)

    # ---------- the stream ----------

    def _listen(self, scope: Scope) -> None:
        if scope in self._tasks:
            return
        self._readers[scope] = AuthorityChangeReader(self._redis(), tenant=scope[0], project=scope[1],
                                                     clock=self._clock)
        self._tasks[scope] = asyncio.create_task(self._follow(scope))

    async def _follow(self, scope: Scope) -> None:
        # Only the scope's current task reads: after the scope emptied and filled again, a new task took over.
        while scope in self._sockets and self._tasks.get(scope) is asyncio.current_task():
            reader = self._readers.get(scope)
            if reader is None:
                return
            try:
                batch = await reader.read(block_ms=_READ_BLOCK_MS)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the reader remembers it, and takes no commands until it reads again
                LOGGER.warning("[card_passes] reading the changes failed tenant=%s project=%s", *scope, exc_info=True)
                await asyncio.sleep(_RETRY_SECONDS)
                continue
            await self.apply(scope, batch)

    async def apply(self, scope: Scope, batch: Any) -> None:
        """What one read of the stream means for this process's sockets of the scope."""
        sockets = dict(self._sockets.get(scope) or {})
        if not sockets:
            return
        if batch.close_all:
            for sid in sockets:
                await self._close(sid, reason="changes_may_be_missed")
            return
        ended = {change.card for change in batch.changes if change.ended and change.card}
        changed = {change.card for change in batch.changes if change.card and not change.ended}
        everyone = any(not change.card for change in batch.changes)  # a Control, or any Card of the scope
        for sid, access_id in sockets.items():
            if access_id in ended:
                await self._close(sid, reason="card_ended")
        concerned = [sid for sid, access_id in sockets.items()
                     if access_id not in ended and (everyone or access_id in changed)]
        if not concerned:
            return
        keys = await self._keys()
        for sid in concerned:
            # The old pass goes at once: until the new one is there, this socket's commands are checked on the Card.
            await self._forget_pass(sid)
            if keys is None:
                continue
            try:
                session = await self._sio.get_session(sid) or {}
            except Exception:  # noqa: BLE001 - the socket is gone
                continue
            data_bus_scope = session.get("data_bus_scope")
            if isinstance(data_bus_scope, Mapping):
                spread = random.uniform(0.0, RENEW_SPREAD_SECONDS) if len(concerned) > 1 else 0.0
                self._renew_later(sid, keys=keys, data_bus_scope=data_bus_scope, delay=spread)


__all__ = ["CardPasses", "RENEW_SPREAD_SECONDS", "SESSION_PASS", "SESSION_PASS_NUMBER"]
