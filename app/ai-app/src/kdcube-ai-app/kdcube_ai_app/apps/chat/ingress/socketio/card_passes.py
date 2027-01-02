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

**The socket is told about its own pass**, so a client may answer a read from its own copy only when the
server would answer it too. Each is a ``chat_service`` frame to that socket alone, one per change of its pass and never
per command:

- ``kdcube.card_pass`` when it gets a pass: its number, the Card (``aid``, ``rev``), when it ends (``exp``), the
  resource, the Card's grants for it (``grants``, the ``g`` the pass signs), the operations it allows there (``ops``,
  as the worker selects them from the pass's operations) and, when the Card declares an application
  policy, the application operations it selects (``selected``; null without one), and, when the Card is bound to an
  application's Control and the binding checks out, that Control's issuer reference (``project``; left out
  otherwise). Never the pass, its signature or a key: the socket's own authenticated connection is what the client
  trusts.
- ``kdcube.card_pass_withdrawn`` with its number, before the pass is deleted here, whichever way it ends (a change,
  an ended Card, ``close_all``, a failed renewal, a pass that no longer fits, a close). A withdrawal that can't be sent
  closes the socket, so a client never holds a pass this process dropped; a ``card_pass`` that can't be sent changes
  nothing here, and the client, holding none, asks the server.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from typing import Any, Callable, Mapping

from connection_hub.delegated_credentials.change_signal import AuthorityChangeReader
from connection_hub.delegated_credentials.resource_operations import operations_for_resource
from connection_hub.delegated_credentials.live_grant import (
    AUTHORITY_UPDATE_REASONS,
    LiveGrantCardError,
    live_grants_for_resource,
    resolve_live_grant_composition,
)
from kdcube_ai_app.apps.chat.sdk.application_operations import APPLICATION_OPERATION_POLICY_PROPERTY
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.card_pass import (
    PassCard,
    PassKeys,
    PassNotUsable,
    issue_pass,
    pass_end,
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
# The frames that tell a socket about its own pass, as the type of a ``chat_service`` event.
PASS_FRAME = "kdcube.card_pass"
PASS_WITHDRAWN_FRAME = "kdcube.card_pass_withdrawn"
# The new passes a change gives are spread over this long, so that the Cards are not all read at once.
RENEW_SPREAD_SECONDS = 3.0
# A Card in the middle of a change ("updating") gives no pass yet: the socket stays on the Card, and its pass is asked
# again when the change's last entry comes, and after these waits, in case that entry never does. The first ones are
# short, because most changes are; then it is a Card change marker's lifetime (Connection Hub's 15 s), until a crashed
# change is over at the latest (its ``AUTHORITY_UPDATE_RETRY_SECONDS``, 120 s). What lasts longer is an outage: the
# socket asks once a minute, for as long as it is open.
UPDATING_RETRY_DELAYS = (1.0, 2.0, 4.0, 8.0, *(15.0,) * 7)
STILL_UPDATING_RETRY_SECONDS = 60.0
# The answers of a Card read while the Card, or its Control, is in a change: Connection Hub's own list, and three it
# does not hold in every version. A published Card version whose effects are not all recorded yet answers
# ``card_version_effects_pending``; a Control that changed between the two reads of one check answers
# ``control_card_dependency_changed``. A bound Card's Control read under its marker answers
# ``control_card_lookup_unavailable`` (Connection Hub wraps what the Control's read raised), so a real outage of that
# read is asked again too.
_UPDATING = AUTHORITY_UPDATE_REASONS | {"card_version_effects_pending", "control_card_dependency_changed",
                                        "control_card_lookup_unavailable"}
# The person may not use the deployment now (Connection Hub's ``cards/holds.py``). Their Card is unchanged, but none of
# their connections stays open.
_GRANTOR_HELD = "grantor_held"
_READ_BLOCK_MS = 5000
_RETRY_SECONDS = 1.0
Scope = tuple[str, str]  # (tenant, project)


# The issuer kind of a Control an application issues for one of its own scopes (Connection Hub's
# ``ControlCardBinding.issuer_kind``); only such a Control's issuer reference is told as ``project``.
APPLICATION_ISSUER_KIND = "application"


def _bound_project(composition: Any) -> str:
    """The issuer reference of the application Control the Card is bound to, when the binding checks out; else "".

    Read from the same composition as the Effective Card, as an application checks it: the Card's binding names
    this Control (its id), both name the same issuer reference, and both are of the application kind.
    """
    caller, control = getattr(composition, "caller_card", None), getattr(composition, "control_card", None)
    binding = getattr(caller, "control_card", None)
    if control is None or binding is None:
        return ""
    reference = _text(getattr(binding, "issuer_ref", ""))
    if (not reference or _text(getattr(binding, "control_id", "")) != _text(getattr(control, "access_id", ""))
            or _text(getattr(control, "issuer_ref", "")) != reference
            or _text(getattr(binding, "issuer_kind", "")) != APPLICATION_ISSUER_KIND
            or _text(getattr(control, "issuer_kind", "")) != APPLICATION_ISSUER_KIND):
        return ""
    return reference


def _pass_facts(card: Any, grants: Any, *, resource: str, number: int, end: int, project: str = "") -> dict[str, Any]:
    """What a socket is told of its new pass: what a read is decided on, never the pass itself."""
    properties = dict(getattr(card, "properties", None) or {})
    resource_operations = getattr(card, "resource_operations", None) or {}
    selected = (list(resource_operations.get("*") or ())
                if APPLICATION_OPERATION_POLICY_PROPERTY in properties else None)
    # ``ops`` is what the Data Bus worker decides a command on (``operations_for_resource`` for this resource, the
    # same call as ``_delegated_card_actor``): an application allows an operation only when it is in that list and
    # its grants are in ``grants``. Without it a client can't decide as the server does.
    facts = {"n": int(number), "aid": _text(card.access_id), "rev": int(card.card_revision), "exp": int(end),
             "res": resource, "grants": [str(grant) for grant in grants],
             "ops": [str(operation) for operation in operations_for_resource(resource_operations, resource)],
             "selected": selected}
    if project:
        facts["project"] = project
    return facts


def _retry_delay(attempt: int) -> float:
    """The wait before the next try after ``attempt`` earlier ones."""
    return UPDATING_RETRY_DELAYS[attempt] if attempt < len(UPDATING_RETRY_DELAYS) else STILL_UPDATING_RETRY_SECONDS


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
        self._renewals: dict[str, asyncio.Task] = {}  # sid -> its one planned renewal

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
        issued = await self._issue(sid, keys=keys, data_bus_scope=data_bus_scope)
        if issued is None and self._held(sid) and sid not in self._renewals:
            # A change's entry may have planned a sooner renewal meanwhile, or the socket may be gone.
            self._renew_later(sid, keys=keys, data_bus_scope=data_bus_scope, delay=_retry_delay(0), attempt=1)
        return bool(issued)

    def _held(self, sid: str) -> bool:
        return any(sid in sockets for sockets in self._sockets.values())

    def disconnected(self, sid: str) -> None:
        renewal = self._renewals.pop(sid, None)
        if renewal is not None and renewal is not asyncio.current_task():
            renewal.cancel()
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
        for task in [*self._tasks.values(), *self._renewals.values()]:
            task.cancel()
        self._tasks.clear()
        self._readers.clear()
        self._renewals.clear()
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
            if sid not in self._renewals:
                # Only one: each command of a busy socket would otherwise cancel the renewal the one before planned.
                self._renew_later(sid, keys=keys, data_bus_scope=data_bus_scope, delay=0.0)
            return None, None, None
        return card, token, None

    # ---------- passes ----------

    async def _issue(self, sid: str, *, keys: PassKeys, data_bus_scope: Mapping[str, Any]) -> bool | None:
        """Give the socket a new pass: True; False when none is given; None while its Card is in a change."""
        tenant, project = _text(data_bus_scope.get("tenant")), _text(data_bus_scope.get("project"))
        try:
            composition = await resolve_live_grant_composition(
                self._redis(), tenant=tenant, project=project, access_id=_text(data_bus_scope.get("access_id")),
                expected_client_id=_text(data_bus_scope.get("client_id")),
                expected_grantor_subject=_text(data_bus_scope.get("grantor_user_id")),
                expected_delegate_subject=_text(data_bus_scope.get("delegate_identity")),
                card_store=delegated_card_store(tenant=tenant, project=project))
        except LiveGrantCardError as exc:
            if exc.reason == _GRANTOR_HELD:
                await self._close(sid, reason=exc.reason)
                return False
            await self._forget_pass(sid)
            if exc.reason in _UPDATING:
                LOGGER.debug("[card_passes] Card in a change sid=%s reason=%s; no pass yet", sid, exc.reason)
                return None
            LOGGER.warning("[card_passes] Card unavailable for a pass sid=%s reason=%s", sid, exc.reason)
            return False
        card = getattr(composition, "effective_card", None) if composition is not None else None
        if card is None:
            await self._close(sid, reason="card_ended")
            return False
        resource = _text(data_bus_scope.get("resource"))
        grants = live_grants_for_resource(card, resource)
        if grants is None:
            # Its Controls no longer allow the resource: no pass, so each command is refused on the Card as it is.
            LOGGER.info("[card_passes] Card no longer covers the resource sid=%s; no pass", sid)
            await self._forget_pass(sid)
            return False
        session = dict(await self._sio.get_session(sid) or {})
        number = int(session.get(SESSION_PASS_NUMBER) or 0) + 1
        moment = int(time.time())
        token = issue_pass(keys, card, connection_id=sid, resource=resource, number=number, now=moment)
        if token is None:
            LOGGER.info("[card_passes] no pass fits sid=%s; its commands are checked on the Card", sid)
            if session.get(SESSION_PASS) is not None and not await self._withdrawn(sid, session):
                return False  # it couldn't be told, so it is closed: a closed socket's session can't be saved
            session.pop(SESSION_PASS, None)
        else:
            session[SESSION_PASS], session[SESSION_PASS_NUMBER] = token, number
        await self._sio.save_session(sid, session)
        if token is not None:
            # After it is kept here, so the socket never hears of a pass this process doesn't hold.
            await self._tell(sid, PASS_FRAME, _pass_facts(card, grants, resource=resource, number=number,
                                                          end=pass_end(card, moment),
                                                          project=_bound_project(composition)))
        return token is not None

    async def _forget_pass(self, sid: str) -> None:
        try:
            session = dict(await self._sio.get_session(sid) or {})
        except Exception:  # noqa: BLE001 - the socket may be gone
            return
        if session.get(SESSION_PASS) is None:
            return
        # The socket hears it before the pass goes here, so it never holds a pass this process dropped.
        if not await self._withdrawn(sid, session):
            return  # closed: its session, pass and all, went with it, and engineio refuses to save it
        session.pop(SESSION_PASS, None)
        try:
            await self._sio.save_session(sid, session)
        except Exception:  # noqa: BLE001 - the socket went meanwhile, and its session with it
            LOGGER.debug("[card_passes] save_session failed sid=%s", sid, exc_info=True)

    async def _withdrawn(self, sid: str, session: Mapping[str, Any]) -> bool:
        """Tell the socket its pass is taken away; False when it couldn't be told and is closed (it reconnects with
        no pass), so its session is no longer there to save."""
        if await self._tell(sid, PASS_WITHDRAWN_FRAME, {"n": int(session.get(SESSION_PASS_NUMBER) or 0)}):
            return True
        self.disconnected(sid)
        try:
            await self._sio.disconnect(sid)
        except Exception:  # noqa: BLE001 - it may be gone already
            LOGGER.debug("[card_passes] disconnect failed sid=%s", sid, exc_info=True)
        return False

    async def _tell(self, sid: str, kind: str, data: Mapping[str, Any]) -> bool:
        """Send one frame about the socket's own pass to that socket only, from this process, which holds it."""
        try:
            await self._sio.emit("chat_service", {"type": kind, "data": dict(data)}, to=sid, ignore_queue=True)
        except Exception:  # noqa: BLE001 - nothing here depends on it
            LOGGER.warning("[card_passes] telling the socket failed sid=%s frame=%s", sid, kind, exc_info=True)
            return False
        return True

    def _renew_later(self, sid: str, *, keys: PassKeys, data_bus_scope: Mapping[str, Any], delay: float,
                     attempt: int = 0) -> None:
        """Plan the socket's one renewal. A newer change plans it again in its place, so a change that gives two
        entries (its start and its end) reads the Card once. While the Card is in a change, or can't be read, it plans
        the next try, until the socket closes; ``attempt`` counts them."""

        async def renew() -> None:
            if delay:
                await asyncio.sleep(delay)
            try:
                issued = await self._issue(sid, keys=keys, data_bus_scope=data_bus_scope)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the socket keeps no pass; its commands are checked on the Card
                LOGGER.warning("[card_passes] pass renewal failed sid=%s", sid, exc_info=True)
                await self._forget_pass(sid)
                issued = None
            if self._renewals.get(sid) is task:
                del self._renewals[sid]
                # Planned while the socket closed, a try ends here: ``disconnected`` has already run and cancels nothing.
                if issued is None and self._held(sid):
                    if attempt == len(UPDATING_RETRY_DELAYS):
                        LOGGER.warning("[card_passes] still no pass sid=%s after %s tries; asking every %.0f s",
                                       sid, attempt, STILL_UPDATING_RETRY_SECONDS)
                    self._renew_later(sid, keys=keys, data_bus_scope=data_bus_scope, delay=_retry_delay(attempt),
                                      attempt=attempt + 1)

        planned = self._renewals.pop(sid, None)
        if planned is not None and planned is not asyncio.current_task():
            planned.cancel()
        task = asyncio.create_task(renew())
        self._renewals[sid] = task

    async def _close(self, sid: str, *, reason: str) -> None:
        LOGGER.info("[card_passes] closing sid=%s reason=%s", sid, reason)
        # The pass goes first and the socket stops counting as held, so nothing can be decided on it while it closes.
        await self._forget_pass(sid)
        self.disconnected(sid)
        try:
            await self._sio.disconnect(sid)
        except Exception:  # noqa: BLE001 - it may be gone already
            LOGGER.debug("[card_passes] disconnect failed sid=%s", sid, exc_info=True)

    async def _close_quietly(self, sid: str, *, reason: str) -> None:
        """Close one socket of a change; a failure there never stops the change for the others, or the reader."""
        try:
            await self._close(sid, reason=reason)
        except Exception:  # noqa: BLE001
            LOGGER.warning("[card_passes] closing failed sid=%s reason=%s", sid, reason, exc_info=True)
            self.disconnected(sid)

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
                await self._close_quietly(sid, reason="changes_may_be_missed")
            return
        ended = {change.card for change in batch.changes if change.ended and change.card}
        changed = {change.card for change in batch.changes if change.card and not change.ended}
        everyone = any(not change.card for change in batch.changes)  # a Control, or any Card of the scope
        for sid, access_id in sockets.items():
            if access_id in ended:
                await self._close_quietly(sid, reason="card_ended")
        concerned = [sid for sid, access_id in sockets.items()
                     if access_id not in ended and (everyone or access_id in changed)]
        if not concerned:
            return
        keys = await self._keys()
        for sid in concerned:
            # The old pass goes at once: until the new one is there, this socket's commands are checked on the Card.
            try:
                await self._forget_pass(sid)
            except Exception:  # noqa: BLE001 - one socket never stops the change for the others, or the scope's reader
                LOGGER.warning("[card_passes] taking the pass away failed sid=%s; closing it", sid, exc_info=True)
                await self._close_quietly(sid, reason="pass_not_taken_away")
                continue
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


__all__ = ["CardPasses", "PASS_FRAME", "PASS_WITHDRAWN_FRAME", "RENEW_SPREAD_SECONDS", "SESSION_PASS",
           "SESSION_PASS_NUMBER"]
