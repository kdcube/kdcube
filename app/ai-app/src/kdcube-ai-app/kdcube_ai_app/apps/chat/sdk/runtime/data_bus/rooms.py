# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Data Bus rooms: two named live sockets exchange small messages through ingress.

A room is exact delivery made two-way. An application authorizes once, at open
and at each renewal, and the SDK stores a short-lived grant naming exactly two
members:

- ``card``: one delegated-Card Socket.IO registration (a ``DataBusExactRoute``,
  validated fresh at open and renewal);
- ``page``: one signed-in person's platform-session socket, which joins only
  with the room token returned to the application at open (handed to the page
  over the application's own same-origin HTTPS response) and from an Origin on
  the rooms allowlist.

Ingress then forwards each member's messages to the other over transient Redis
Pub/Sub: no Data Bus stream write, no handler run, nothing kept, no payload
logged. The grant is the only stored state; it holds no payload and only the
token's SHA-256.

Rooms are off by default. They are enabled by the descriptor-only service keys
``platform.services.{ingress,proc}.service.data_bus_rooms_enabled`` (no
environment fallback), after every replica carries this implementation.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
import uuid
from dataclasses import asdict, dataclass
from typing import Any, Mapping

from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.exact_route import (
    DataBusExactRoute, DataBusExactRouteError,
)

ROOM_SCHEMA = "kdcube.data_bus.room.v1"
ROOM_TTL_SECONDS = 45
"""A grant lapses this long after its last open or renewal, at the latest."""
ROOM_MESSAGE_MAX_BYTES = 16 * 1024
"""The largest encoded ``data`` one member sends in one room message."""
ROOM_AUTHORITY_RECHECK_SECONDS = 5
"""Ingress re-reads each member's authority at least this often while the room is used:
the bound within which a Card revocation, a Control narrowing or a sign-out closes it."""
ROOM_RATE_PER_SECOND = 64
ROOM_RATE_BURST = 256
ROOM_MESSAGE_EVENT = "data_bus.room.message"
ROOM_CLOSED_EVENT = "data_bus.room.closed"
"""Per member: sustained messages a second, and the burst above it."""

_KEY_PREFIX = "kdcube:data-bus-room"
_ROLES = ("page", "card")


def data_bus_rooms_enabled() -> bool:
    """Descriptor-only rollout gate: no environment fallback, false when absent."""
    from kdcube_ai_app.apps.chat.sdk.config import get_settings

    return get_settings().PLATFORM.SERVICE.DATA_BUS_ROOMS_ENABLED is True


class DataBusRoomError(RuntimeError):
    """A bounded reason safe for errors and logs; never includes input values."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def room_key(tenant: str, project: str, room_id: str) -> str:
    return f"{_KEY_PREFIX}:{tenant}:{project}:{room_id}"


def page_socket_key(tenant: str, project: str, room_id: str) -> str:
    """Which socket currently holds the page member (set by ingress at join)."""
    return f"{room_key(tenant, project, room_id)}:page-socket"


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _text(value: Any, *, limit: int = 2048) -> bool:
    return (type(value) is str and bool(value) and value == value.strip() and len(value) <= limit
            and not any(ord(char) < 32 for char in value))


@dataclass(frozen=True, slots=True)
class DataBusRoomPage:
    """The page member: a platform-session socket of this person, bound by the room token."""

    session_id: str
    user_id: str
    platform_session_id: str = ""

    def __post_init__(self) -> None:
        if not _text(self.session_id) or not _text(self.user_id):
            raise DataBusRoomError("room_member_invalid")
        if self.platform_session_id and not _text(self.platform_session_id):
            raise DataBusRoomError("room_member_invalid")


@dataclass(frozen=True, slots=True)
class DataBusRoomGrant:
    """The stored, non-secret grant. ``token_sha256`` binds the page member's join."""

    tenant: str
    project: str
    bundle_id: str
    room_id: str
    generation: int
    expires_at: int
    token_sha256: str
    page: DataBusRoomPage
    card: DataBusExactRoute

    def to_dict(self) -> dict[str, Any]:
        return {"schema": ROOM_SCHEMA, "tenant": self.tenant, "project": self.project,
                "bundle_id": self.bundle_id, "room_id": self.room_id, "generation": self.generation,
                "expires_at": self.expires_at, "token_sha256": self.token_sha256,
                "page": asdict(self.page), "card": self.card.to_dict()}

    @classmethod
    def from_mapping(cls, value: Any) -> DataBusRoomGrant:
        try:
            if not isinstance(value, Mapping) or value.get("schema") != ROOM_SCHEMA:
                raise DataBusRoomError("room_grant_invalid")
            page = value.get("page")
            if not isinstance(page, Mapping) or set(page) != set(DataBusRoomPage.__dataclass_fields__):
                raise DataBusRoomError("room_grant_invalid")
            grant = cls(
                tenant=value["tenant"], project=value["project"], bundle_id=value["bundle_id"],
                room_id=value["room_id"], generation=value["generation"], expires_at=value["expires_at"],
                token_sha256=value["token_sha256"], page=DataBusRoomPage(**page),
                card=DataBusExactRoute.from_mapping(value.get("card")),
            )
        except (DataBusRoomError, DataBusExactRouteError, KeyError, TypeError):
            raise DataBusRoomError("room_grant_invalid") from None
        if (not all(_text(getattr(grant, name)) for name in ("tenant", "project", "bundle_id", "room_id"))
                or type(grant.generation) is not int or grant.generation <= 0
                or type(grant.expires_at) is not int or grant.expires_at <= 0
                or type(grant.token_sha256) is not str or len(grant.token_sha256) != 64
                or (grant.card.tenant, grant.card.project, grant.card.bundle_id)
                != (grant.tenant, grant.project, grant.bundle_id)):
            raise DataBusRoomError("room_grant_invalid")
        return grant

    def token_matches(self, token: Any) -> bool:
        return type(token) is str and bool(token) and hmac.compare_digest(token_digest(token), self.token_sha256)


@dataclass(frozen=True, slots=True)
class DataBusRoomOpened:
    """What the application gets back: the grant, and the page's token (shown once, never stored)."""

    grant: DataBusRoomGrant
    page_token: str


async def require_current_page_session(*, gateway_session_manager: Any, tenant: str, project: str,
                                       page: DataBusRoomPage) -> int:
    """The page member's session is current; returns its credential's hard expiry (0 when unknown).

    Reads the session record and, when the session names its platform sign-in,
    the authoritative sign-in state (failing closed without that authority), so a
    sign-out or a disabled user ends the member. A session that names no platform
    sign-in is bounded by its session record alone.
    """
    try:
        session = await gateway_session_manager.get_session_by_id(page.session_id)
    except Exception:
        raise DataBusRoomError("room_page_authority_unavailable") from None
    if session is None or str(getattr(session, "user_id", "") or "") != page.user_id:
        raise DataBusRoomError("room_page_session_inactive")
    platform_session_id = str(getattr(session, "platform_session_id", "") or "")
    if page.platform_session_id and platform_session_id != page.platform_session_id:
        raise DataBusRoomError("room_page_session_inactive")
    if not platform_session_id:
        return 0
    from kdcube_ai_app.auth.session_authority_runtime import bundle_session_store_for

    try:
        store = bundle_session_store_for(tenant=tenant, project=project)
        if store is None:  # a session naming its sign-in has an authority to ask; without it, fail closed
            raise DataBusRoomError("room_page_authority_unavailable")
        state = await store.get_validation_state(platform_session_id)
    except DataBusRoomError:
        raise
    except Exception:
        raise DataBusRoomError("room_page_authority_unavailable") from None
    record = state.session if state is not None else None
    if (state is None or state.session_state != "active" or not isinstance(record, Mapping)
            or record.get("active") is not True or record.get("session_id") != platform_session_id
            or state.user_state != "active" or not state.user
            or state.user_disabled or state.user.get("disabled")):
        raise DataBusRoomError("room_page_session_inactive")
    expires = min(int(state.idle_expires_at or 0) or 2**62, int(state.hard_expires_at or 0) or 2**62)
    if expires <= int(time.time()):
        raise DataBusRoomError("room_page_session_expired")
    return 0 if expires == 2**62 else expires


class DataBusRoomRegistry:
    """Open, renew and close room grants. Proc-side; the caller has authorized the request."""

    def __init__(self, redis: Any, *, live_registry: Any = None, session_manager: Any = None,
                 ttl_seconds: int = ROOM_TTL_SECONDS) -> None:
        if redis is None:
            raise DataBusRoomError("room_store_unavailable")
        if not 0 < ttl_seconds <= ROOM_TTL_SECONDS:
            raise ValueError("Room grants live at most ROOM_TTL_SECONDS.")
        self.redis = redis
        self.ttl_seconds = ttl_seconds
        self.session_manager = session_manager
        if live_registry is None:
            from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.live_sessions import DataBusLiveSessionRegistry

            live_registry = DataBusLiveSessionRegistry(redis)
        self.live = live_registry

    async def _members_expiry(self, *, card: DataBusExactRoute, page: DataBusRoomPage) -> int:
        """Both members are current now; the grant never outlives either credential."""
        if not data_bus_rooms_enabled():
            raise DataBusRoomError("room_disabled")
        try:
            current = await self.live.validate_exact(card, tenant=card.tenant, project=card.project,
                                                     bundle_id=card.bundle_id, principal=card.principal)
        except DataBusExactRouteError as exc:
            raise DataBusRoomError(f"room_card_{exc.code}") from None
        caps = [int(time.time()) + self.ttl_seconds, current.expires_at, current.lease_expires_at]
        if self.session_manager is not None:
            page_expiry = await require_current_page_session(
                gateway_session_manager=self.session_manager, tenant=card.tenant, project=card.project, page=page)
            if page_expiry:
                caps.append(page_expiry)
        return min(caps)

    async def open(self, *, card: DataBusExactRoute, page: DataBusRoomPage) -> DataBusRoomOpened:
        """A new room (a new generation): the page's token is returned once and stored only as its hash."""
        expires_at = await self._members_expiry(card=card, page=page)
        token = secrets.token_urlsafe(32)
        grant = DataBusRoomGrant(tenant=card.tenant, project=card.project, bundle_id=card.bundle_id,
                                 room_id=uuid.uuid4().hex, generation=1, expires_at=expires_at,
                                 token_sha256=token_digest(token), page=page, card=card)
        await self._write(grant, create=True)
        return DataBusRoomOpened(grant=grant, page_token=token)

    async def renew(self, *, tenant: str, project: str, room_id: str, generation: int) -> DataBusRoomGrant:
        """Extend a live grant after the application re-authorized; both members are checked again."""
        grant = await self.read(tenant=tenant, project=project, room_id=room_id)
        if grant is None:
            raise DataBusRoomError("room_closed")
        if grant.generation != generation:
            raise DataBusRoomError("room_generation_stale")
        expires_at = await self._members_expiry(card=grant.card, page=grant.page)
        renewed = DataBusRoomGrant(**{**{name: getattr(grant, name) for name in DataBusRoomGrant.__dataclass_fields__},
                                      "expires_at": expires_at})
        await self._write(renewed, create=False)
        return renewed

    async def close(self, *, tenant: str, project: str, room_id: str, code: str = "room_closed",
                    relay: Any = None) -> bool:
        """Remove the grant at once; with ``relay`` (a ``ChatRelayCommunicator``) both members are told now.

        Without a relay, members stop at their next message or authority re-check.
        """
        grant = await self.read(tenant=tenant, project=project, room_id=room_id)
        raw = await self.redis.get(page_socket_key(tenant, project, room_id))
        page_sid = (raw.decode() if isinstance(raw, bytes) else raw) or ""
        removed = bool(await self.redis.delete(room_key(tenant, project, room_id)))
        await self.redis.delete(page_socket_key(tenant, project, room_id))
        if grant is None or relay is None:
            return removed
        targets = [("card", grant.card.session_id, grant.card.socket_id)]
        if page_sid:
            targets.append(("page", grant.page.session_id, page_sid))
        for role, session_id, target_sid in targets:
            envelope = {
                "room_binding": {"tenant": tenant, "project": project, "room_id": room_id,
                                 "generation": grant.generation, "to_role": role, "target_sid": target_sid,
                                 "close": code},
                "session_id": session_id, "target_sid": target_sid, "event": ROOM_CLOSED_EVENT, "data": {},
            }
            await relay.publish_guarded(session_id=session_id, tenant=tenant, project=project, message=envelope)
        return removed

    async def read(self, *, tenant: str, project: str, room_id: str) -> DataBusRoomGrant | None:
        raw = await self.redis.get(room_key(tenant, project, room_id))
        if raw is None:
            return None
        try:
            grant = DataBusRoomGrant.from_mapping(json.loads(raw))
        except (ValueError, TypeError):
            raise DataBusRoomError("room_grant_invalid") from None
        if (grant.tenant, grant.project, grant.room_id) != (tenant, project, room_id):
            raise DataBusRoomError("room_grant_invalid")
        return grant if grant.expires_at > int(time.time()) else None

    async def _write(self, grant: DataBusRoomGrant, *, create: bool) -> None:
        ttl_ms = (grant.expires_at - int(time.time())) * 1000
        if ttl_ms <= 0:
            raise DataBusRoomError("room_expired")
        value = json.dumps(grant.to_dict(), separators=(",", ":"), sort_keys=True)
        written = await self.redis.set(room_key(grant.tenant, grant.project, grant.room_id), value,
                                       px=ttl_ms, nx=create, xx=not create)
        if not written:
            raise DataBusRoomError("room_closed" if not create else "room_conflict")
