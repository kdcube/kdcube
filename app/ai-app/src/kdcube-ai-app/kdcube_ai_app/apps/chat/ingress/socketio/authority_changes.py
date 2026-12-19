# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""What ingress does when Connection Hub announces a changed Card or Control.

``AuthorityChanges`` is the one subscription a replica has for a tenant and project, as long as somebody here needs
it. ``AccessChangedSockets`` passes the news on to the sockets that signed in with a Card, as the event
``delegated_card.changed`` ``{"access_id": "<id, or empty>"}``.

The event is a hint to ask again and never an answer: it has no right in it, nothing is read or stored for it, and it
can be lost or come twice. Off unless ``platform.services.ingress.service.data_bus_access_changed_enabled`` is true.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
from typing import Any, Callable, Mapping

from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.links import authority_changed_channel

LOGGER = logging.getLogger("kdcube.data_bus.authority_changes")
ACCESS_CHANGED_EVENT = "delegated_card.changed"
# Several changes of one Card within this time are one event.
GATHER_SECONDS = 0.2
# A change that can concern any Card is told over this long, so that the machines do not all ask at once.
SPREAD_SECONDS = 3.0
_RESUBSCRIBE_SECONDS = 1.0
Scope = tuple[str, str]  # (tenant, project)


class AuthorityChanges:
    """Per ingress process: hears the changes of a scope while one of its hearers wants them."""

    def __init__(self, redis: Callable[[], Any]) -> None:
        self._redis = redis
        self._hearers: list[tuple[Callable[[Scope], bool], Callable[[Scope, str], None]]] = []
        self._listeners: dict[Scope, asyncio.Task] = {}

    def add(self, *, wants: Callable[[Scope], bool], heard: Callable[[Scope, str], None]) -> None:
        """``heard`` gets the scope and the Card a change names, or an empty text when it can concern any Card."""
        self._hearers.append((wants, heard))

    def listen(self, scope: Scope) -> None:
        if scope not in self._listeners:
            self._listeners[scope] = asyncio.create_task(self._listen(scope))

    def stop(self) -> None:
        for task in self._listeners.values():
            task.cancel()
        self._listeners.clear()

    def _wanted(self, scope: Scope) -> bool:
        return any(wants(scope) for wants, _ in self._hearers)

    def _tell(self, scope: Scope, access_id: str) -> None:
        for wants, heard in self._hearers:
            if wants(scope):
                heard(scope, access_id)

    async def _listen(self, scope: Scope) -> None:
        channel, missed = authority_changed_channel(*scope), False
        try:
            while self._wanted(scope):
                pubsub = None
                try:
                    pubsub = self._redis().pubsub()
                    await pubsub.subscribe(channel)
                    if missed:
                        self._tell(scope, "")  # a change may have passed while nobody listened
                        missed = False
                    while self._wanted(scope):
                        message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=5.0)
                        if message is not None:
                            self._tell(scope, self._access_id(message.get("data")))
                except asyncio.CancelledError:
                    raise
                except Exception:
                    missed = True
                    LOGGER.warning("Data Bus authority change listener unavailable")
                    await asyncio.sleep(_RESUBSCRIBE_SECONDS)
                finally:
                    if pubsub is not None:
                        try:
                            await pubsub.aclose()
                        except Exception:  # noqa: BLE001 - the connection is gone already
                            pass
        finally:
            if self._listeners.get(scope) is asyncio.current_task():
                self._listeners.pop(scope, None)

    @staticmethod
    def _access_id(raw: Any) -> str:
        """The Card a change names; empty (any Card) when it names none or cannot be read."""
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            return ""
        access_id = value.get("access_id") if isinstance(value, Mapping) else None
        return access_id if isinstance(access_id, str) else ""


def access_changed_enabled() -> bool:
    from kdcube_ai_app.apps.chat.sdk.config import get_settings

    return get_settings().PLATFORM.SERVICE.DATA_BUS_ACCESS_CHANGED_ENABLED is True


class AccessChangedSockets:
    """Per ingress process: the sockets held here that signed in with a Card."""

    def __init__(self, sio: Any, changes: AuthorityChanges) -> None:
        self._sio, self._changes = sio, changes
        self._sockets: dict[str, tuple[Scope, str]] = {}  # socket id -> its scope and Card
        self._due: dict[str, asyncio.TimerHandle] = {}
        self._work: set[asyncio.Task] = set()
        changes.add(wants=self._wants, heard=self._heard)

    def connected(self, sid: str, *, tenant: str, project: str, data_bus_scope: Any) -> None:
        if (not isinstance(data_bus_scope, Mapping) or data_bus_scope.get("credential_kind") != "delegated_card"
                or not data_bus_scope.get("access_id") or not access_changed_enabled()):
            return
        self._sockets[sid] = ((tenant, project), str(data_bus_scope["access_id"]))
        self._changes.listen((tenant, project))

    def disconnected(self, sid: str) -> None:
        self._sockets.pop(sid, None)
        due = self._due.pop(sid, None)
        if due is not None:
            due.cancel()

    def stop(self) -> None:
        for sid in tuple(self._sockets):
            self.disconnected(sid)
        for task in self._work:
            task.cancel()

    def _wants(self, scope: Scope) -> bool:
        return any(held == scope for held, _ in self._sockets.values())

    def _heard(self, scope: Scope, access_id: str) -> None:
        loop = asyncio.get_running_loop()
        for sid, (held, card) in self._sockets.items():
            if held != scope or (access_id and access_id != card):
                continue
            at = loop.time() + (GATHER_SECONDS if access_id else random.uniform(GATHER_SECONDS, SPREAD_SECONDS))
            due = self._due.get(sid)
            if due is not None:
                if due.when() <= at:
                    continue  # the event that is due covers this change too
                due.cancel()
            self._due[sid] = loop.call_at(at, self._send, sid, access_id)

    def _send(self, sid: str, access_id: str) -> None:
        self._due.pop(sid, None)
        task = asyncio.create_task(self._emit(sid, access_id))
        self._work.add(task)
        task.add_done_callback(self._work.discard)

    async def _emit(self, sid: str, access_id: str) -> None:
        try:
            await self._sio.emit(ACCESS_CHANGED_EVENT, {"access_id": access_id}, room=sid, ignore_queue=True)
        except Exception as exc:  # noqa: BLE001 - a hint; whoever misses it asks by itself
            LOGGER.warning("Data Bus access change not told error_type=%s", type(exc).__name__)


__all__ = ["ACCESS_CHANGED_EVENT", "AccessChangedSockets", "AuthorityChanges", "access_changed_enabled"]
