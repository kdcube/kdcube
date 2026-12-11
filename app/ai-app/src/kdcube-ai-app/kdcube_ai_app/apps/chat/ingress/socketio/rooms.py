# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Data Bus rooms on ingress: join, forward and final delivery for the two members.

Events (client to ingress):

- ``data_bus.room.join`` ``{room_id, token?}``: a page member presents the room
  token from the application's HTTPS response; a Card member is bound by its
  live registration and needs none.
- ``data_bus.room.send`` ``{room_id, n?, data}``: forwarded to the other member.

Events (ingress to client): ``data_bus.room.message`` ``{room_id, generation, from, n, data}``
and ``data_bus.room.closed`` ``{room_id, code}``.

Each send reads the grant (so a closed room stops at once), caps size and rate,
and re-reads the sender's authority at least every
``ROOM_AUTHORITY_RECHECK_SECONDS``. The holding replica of the receiver checks
its local membership, and re-reads that member's authority on the same bound,
before emitting to that one socket. Nothing is stored and no payload is logged.

One socket may be a member of several rooms (up to ``MAX_ROOMS_PER_SOCKET``): a
page with two live terminals, or one Card socket serving several, joins each
room on the same connection. Membership, closing and final delivery are per
socket and room id, so joining one room never ends another.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Mapping

from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.exact_route import DataBusExactRouteError
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.rooms import (
    ROOM_AUTHORITY_RECHECK_SECONDS, ROOM_CLOSED_EVENT, ROOM_MESSAGE_EVENT, ROOM_MESSAGE_MAX_BYTES,
    ROOM_RATE_BURST, ROOM_RATE_PER_SECOND, DataBusRoomError, DataBusRoomGrant, DataBusRoomRegistry,
    data_bus_rooms_enabled, page_socket_key, require_current_page_session,
)

LOGGER = logging.getLogger("kdcube.data_bus.rooms")
PAGE_SOCKET_TTL_MS = 3600 * 1000
_MAX_PENDING_PER_SOCKET = 256
MAX_ROOMS_PER_SOCKET = 32
"""The most rooms one socket may be a member of at once; a join beyond it is refused with ``room_limit``."""


@dataclass(slots=True)
class RoomMember:
    tenant: str
    project: str
    room_id: str
    generation: int
    role: str
    expires_at: int
    checked_at: float
    tokens: float = float(ROOM_RATE_BURST)
    filled_at: float = field(default_factory=time.monotonic)

    def take(self, now: float, *, rate: float, burst: float) -> bool:
        self.tokens = min(burst, self.tokens + (now - self.filled_at) * rate)
        self.filled_at = now
        if self.tokens < 1:
            return False
        self.tokens -= 1
        return True


def _refuse(code: str) -> dict[str, Any]:
    LOGGER.info("Data Bus room refused reason=%s", code)
    return {"ok": False, "error": code}


class DataBusRoomIngress:
    """Per ingress process: the members whose sockets this process holds."""

    def __init__(self, handler: Any, *, recheck_seconds: float = ROOM_AUTHORITY_RECHECK_SECONDS,
                 rate_per_second: float = ROOM_RATE_PER_SECOND, burst: float = ROOM_RATE_BURST,
                 allowed_origins: tuple[str, ...] | None = None, live_registry: Any = None) -> None:
        self.handler = handler
        self._live_registry = live_registry
        self.recheck_seconds = recheck_seconds
        self.rate_per_second, self.burst = rate_per_second, burst
        self._allowed_origins = allowed_origins
        # socket id -> room id -> its membership: one socket may be in several rooms
        self.members: dict[str, dict[str, RoomMember]] = {}
        self._queues: dict[str, deque] = {}
        self._tasks: dict[str, asyncio.Task] = {}

    # ---------- shared helpers ----------

    @property
    def redis(self) -> Any:
        return getattr(self.handler.app.state, "redis_async", None)

    def allowed_origins(self) -> tuple[str, ...]:
        if self._allowed_origins is not None:
            return self._allowed_origins
        from kdcube_ai_app.apps.chat.sdk.config import get_settings

        return tuple(get_settings().PLATFORM.SERVICE.DATA_BUS_ROOM_ALLOWED_ORIGINS or ())

    def _registry(self) -> DataBusRoomRegistry:
        return DataBusRoomRegistry(self.redis, live_registry=self._live_registry)

    def member(self, sid: Any, room_id: Any) -> RoomMember | None:
        """This socket's membership of that room, or None."""
        if not isinstance(sid, str) or not isinstance(room_id, str):
            return None
        return self.members.get(sid, {}).get(room_id)

    def _session_manager(self) -> Any:
        return self.handler.gateway_adapter.gateway.session_manager

    async def _check_member(self, socket_id: str, member: RoomMember, grant: DataBusRoomGrant) -> None:
        """The room's authority, fresh: the Card's (its registration, session and authority) on either member's
        check, since a revoked Card ends the room for both; for a page member also the person's sign-in."""
        try:
            await self._registry().live.validate_exact(
                grant.card, tenant=grant.tenant, project=grant.project,
                bundle_id=grant.bundle_id, principal=grant.card.principal)
        except DataBusExactRouteError as exc:
            raise DataBusRoomError(f"room_card_{exc.code}") from None
        if member.role == "page":
            await require_current_page_session(gateway_session_manager=self._session_manager(),
                                               tenant=grant.tenant, project=grant.project, page=grant.page)
        member.checked_at = time.monotonic()

    async def _close_room(self, socket_id: str, member: RoomMember, code: str) -> None:
        """End the room for both members: this socket now, the grant removed, and the other member told."""
        await self._close_local(socket_id, member.room_id, code)
        try:
            await self._registry().close(tenant=member.tenant, project=member.project, room_id=member.room_id,
                                         code=code, relay=self.handler._comm)
        except Exception:  # noqa: BLE001 - the other member then stops at its next send or authority re-check
            LOGGER.warning("Data Bus room close not relayed reason=%s", code)

    async def _close_local(self, socket_id: str, room_id: str, code: str) -> None:
        rooms_of = self.members.get(socket_id)
        member = rooms_of.pop(room_id, None) if rooms_of is not None else None
        if rooms_of is not None and not rooms_of:
            self.members.pop(socket_id, None)
        if member is None:
            return
        LOGGER.info("Data Bus room closed reason=%s role=%s", code, member.role)
        await self.handler.sio.emit(ROOM_CLOSED_EVENT, {"room_id": member.room_id, "code": code},
                                    room=socket_id, ignore_queue=True)

    # ---------- join ----------

    async def join(self, *, sid: str, socket_session: Mapping[str, Any], data: Any) -> dict[str, Any]:
        if not data_bus_rooms_enabled():
            return _refuse("room_disabled")
        if not isinstance(data, Mapping) or not isinstance(data.get("room_id"), str):
            return _refuse("room_request_invalid")
        tenant = str(socket_session.get("tenant") or "")
        project = str(socket_session.get("project") or "")
        room_id = data["room_id"]
        try:
            grant = await self._registry().read(tenant=tenant, project=project, room_id=room_id)
            if grant is None:
                return _refuse("room_closed")
            joined = self.members.get(sid, {})
            if room_id not in joined and len(joined) >= MAX_ROOMS_PER_SOCKET:
                return _refuse("room_limit")
            role = self._role(sid=sid, socket_session=socket_session, grant=grant, data=data)
            member = RoomMember(tenant=tenant, project=project, room_id=room_id, generation=grant.generation,
                                role=role, expires_at=grant.expires_at, checked_at=0.0)
            await self._check_member(sid, member, grant)
            if role == "page":
                # Where the Card's messages go: this socket, for the room's life at most.
                await self.redis.set(page_socket_key(tenant, project, room_id), sid, px=PAGE_SOCKET_TTL_MS)
        except DataBusRoomError as exc:
            return _refuse(exc.code)
        except Exception:
            return _refuse("room_unavailable")
        self.members.setdefault(sid, {})[room_id] = member
        return {"ok": True, "room_id": room_id, "role": role, "generation": grant.generation,
                "expires_at": grant.expires_at}

    def _role(self, *, sid: str, socket_session: Mapping[str, Any], grant: DataBusRoomGrant,
              data: Mapping[str, Any]) -> str:
        scope = socket_session.get("data_bus_scope")
        user_session = socket_session.get("user_session") or {}
        if isinstance(scope, Mapping):
            # A Card member: exactly the registration the grant names, on this socket.
            card = grant.card
            if (scope.get("credential_kind") != "delegated_card"
                    or socket_session.get("data_bus_registration_id") != card.registration_id
                    or sid != card.socket_id or user_session.get("session_id") != card.session_id
                    or socket_session.get("bundle_id") != grant.bundle_id):
                raise DataBusRoomError("room_member_mismatch")
            return "card"
        # A page member: the person's platform session, the room token, and an allowed Origin.
        origin = str(socket_session.get("origin") or "").rstrip("/")
        if not origin:
            raise DataBusRoomError("room_origin_missing")
        allowed = self.allowed_origins()
        if not allowed or "*" in allowed or origin not in allowed:
            raise DataBusRoomError("room_origin_not_allowed")
        if not grant.token_matches(data.get("token")):
            raise DataBusRoomError("room_token_invalid")
        if (user_session.get("session_id") != grant.page.session_id
                or str(user_session.get("user_id") or "") != grant.page.user_id):
            raise DataBusRoomError("room_member_mismatch")
        return "page"

    # ---------- send ----------

    async def send(self, *, sid: str, data: Any) -> dict[str, Any]:
        member = self.member(sid, data.get("room_id")) if isinstance(data, Mapping) else None
        if member is None:
            return _refuse("room_not_joined")
        if not data_bus_rooms_enabled():
            await self._close_local(sid, member.room_id, "room_disabled")
            return _refuse("room_disabled")
        if not member.take(time.monotonic(), rate=self.rate_per_second, burst=self.burst):
            return _refuse("room_rate_limited")
        n = data.get("n")
        if n is not None and (type(n) is not int or n < 0):
            return _refuse("room_request_invalid")
        try:
            body = json.dumps(data.get("data"), allow_nan=False, ensure_ascii=True, separators=(",", ":"))
        except (TypeError, ValueError):
            return _refuse("room_request_invalid")
        if len(body) > ROOM_MESSAGE_MAX_BYTES:
            return _refuse("room_message_too_large")
        try:
            grant = await self._registry().read(tenant=member.tenant, project=member.project, room_id=member.room_id)
            if grant is None or grant.generation != member.generation:
                await self._close_local(sid, member.room_id, "room_closed")
                return _refuse("room_closed")
            member.expires_at = grant.expires_at
            if member.role == "page" and not await self._registry().live.exact_registered(grant.card):
                # The relay's socket is gone (its ingress restarted, or it disconnected): the page is told, never
                # answered ok for a message nobody holds. The room stays until the app closes or re-grants it.
                return _refuse("room_peer_absent")
            if time.monotonic() - member.checked_at >= self.recheck_seconds:
                await self._check_member(sid, member, grant)
            if member.role == "page":
                to_role, session_id, target_sid = "card", grant.card.session_id, grant.card.socket_id
            else:
                to_role, session_id = "page", grant.page.session_id
                raw = await self.redis.get(page_socket_key(member.tenant, member.project, member.room_id))
                target_sid = raw.decode() if isinstance(raw, bytes) else raw
                if not target_sid:
                    return _refuse("room_peer_absent")
            envelope = {
                "room_binding": {"tenant": member.tenant, "project": member.project, "room_id": member.room_id,
                                 "generation": member.generation, "to_role": to_role, "target_sid": target_sid},
                "session_id": session_id, "target_sid": target_sid, "event": ROOM_MESSAGE_EVENT,
                "data": {"room_id": member.room_id, "generation": member.generation, "from": member.role, "n": n,
                         "data": json.loads(body)},
            }
            receivers = await self.handler._comm.publish_guarded(
                session_id=session_id, tenant=member.tenant, project=member.project, message=envelope)
        except DataBusRoomError as exc:
            if exc.code.startswith("room_card_") or exc.code.startswith("room_page_"):
                await self._close_room(sid, member, exc.code)
            else:
                await self._close_local(sid, member.room_id, exc.code)
            return _refuse(exc.code)
        except Exception:
            return _refuse("room_unavailable")
        if not receivers:
            return _refuse("room_peer_absent")
        return {"ok": True}

    # ---------- final delivery on the receiver's replica ----------

    def submit(self, message: Mapping[str, Any]) -> bool:
        """From the shared relay listener: queue in order per socket, never awaiting authority here."""
        binding = message.get("room_binding")
        if not isinstance(binding, Mapping):
            return False
        sid = binding.get("target_sid")
        member = self.member(sid, binding.get("room_id"))
        if member is None:
            return False  # another replica holds it, or it left the room
        queue = self._queues.setdefault(sid, deque())
        if len(queue) >= _MAX_PENDING_PER_SOCKET:
            LOGGER.warning("Data Bus room refused reason=room_delivery_overloaded")
            return False
        queue.append(dict(message))
        if sid not in self._tasks:
            self._tasks[sid] = asyncio.create_task(self._drain(sid, queue))
        return True

    async def _drain(self, sid: str, queue: deque) -> None:
        try:
            while queue:
                message = queue.popleft()
                try:
                    await self._deliver(sid, message)
                except asyncio.CancelledError:
                    raise
                except DataBusRoomError as exc:
                    room_id = str((message.get("room_binding") or {}).get("room_id") or "")
                    member = self.member(sid, room_id)
                    if member is not None and (exc.code.startswith("room_card_") or exc.code.startswith("room_page_")):
                        await self._close_room(sid, member, exc.code)
                    else:
                        await self._close_local(sid, room_id, exc.code)
                except Exception:
                    LOGGER.warning("Data Bus room refused reason=room_delivery_unavailable")
        finally:
            queue.clear()
            self._queues.pop(sid, None)
            self._tasks.pop(sid, None)

    async def _deliver(self, sid: str, message: Mapping[str, Any]) -> None:
        binding = message["room_binding"]
        member = self.member(sid, binding.get("room_id"))
        if (member is None or binding.get("room_id") != member.room_id
                or binding.get("generation") != member.generation or binding.get("to_role") != member.role
                or binding.get("tenant") != member.tenant or binding.get("project") != member.project):
            return
        if binding.get("close"):
            await self._close_local(sid, member.room_id, str(binding.get("close")))
            return
        if member.expires_at <= int(time.time()) or time.monotonic() - member.checked_at >= self.recheck_seconds:
            grant = await self._registry().read(tenant=member.tenant, project=member.project, room_id=member.room_id)
            if grant is None or grant.generation != member.generation:
                raise DataBusRoomError("room_closed")
            member.expires_at = grant.expires_at
            await self._check_member(sid, member, grant)
        if self.member(sid, member.room_id) is not member:
            return
        await self.handler.sio.emit(ROOM_MESSAGE_EVENT, message.get("data") or {}, room=sid, ignore_queue=True)

    def drop(self, sid: str) -> None:
        """The socket disconnected: it leaves its rooms here; queued messages are discarded."""
        self.members.pop(sid, None)
        task = self._tasks.pop(sid, None)
        if task is not None:
            task.cancel()
        self._queues.pop(sid, None)

