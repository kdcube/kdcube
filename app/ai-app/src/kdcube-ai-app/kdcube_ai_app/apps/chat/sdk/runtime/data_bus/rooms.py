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
from dataclasses import asdict, dataclass, replace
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
"""Ingress reads a page's authority for each message it sends, and for a Card's output at least this often:
the bound within which a Card revocation, a Control narrowing or a sign-out stops output."""
ROOM_RATE_PER_SECOND = 64
ROOM_RATE_BURST = 256
ROOM_MESSAGE_EVENT = "data_bus.room.message"
ROOM_CLOSED_EVENT = "data_bus.room.closed"
ROOM_PEER_READY_EVENT = "data_bus.room.peer_ready"
"""Per member: sustained messages a second, and the burst above it."""

_KEY_PREFIX = "kdcube:data-bus-room"
# Both keys share a Redis hash slot. The grant owns the binding's lifetime.
_BIND_CARD = """
local ttl = redis.call('PTTL', KEYS[1])
if ttl <= 0 then return -1 end
local current = redis.call('GET', KEYS[2]) or ''
if current ~= ARGV[1] then return 0 end
if KEYS[3] and redis.call('GET', KEYS[3]) ~= ARGV[3] then return 0 end
redis.call('SET', KEYS[2], ARGV[2], 'PX', ttl)
return 1
"""
_RENEW_CARD = """
if not redis.call('SET', KEYS[1], ARGV[1], 'PX', ARGV[2], 'XX') then return 0 end
redis.call('PEXPIRE', KEYS[2], ARGV[2])
if KEYS[3] then redis.call('PEXPIRE', KEYS[3], ARGV[2]) end
return 1
"""
MAX_OWNER_CLIENTS = 16
_OWNER_CLIENT_RETRIES = 4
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


def card_socket_key(tenant: str, project: str, room_id: str) -> str:
    """The socket binding, colocated with the grant for atomic Redis operations."""
    return f"{{{room_key(tenant, project, room_id)}}}:card-socket"


def owner_clients_key(tenant: str, project: str, room_id: str) -> str:
    return f"{{{room_key(tenant, project, room_id)}}}:owner-clients"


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
    card_epoch: int = 0
    """Which join of the Card holds the room. ``0``: the Card has not joined yet, and ``card`` names only the Card
    (its principal, access id and authority, from the route the application opened with); no message or close is
    sent to its socket. Each join of the Card from another live registration binds ``card`` to that socket and
    adds one, so a socket bound before cannot send."""

    owner_clients: bool = False
    card_ready: bool = False  # Stored on the exact Card binding after its first authorized room send.

    def to_dict(self) -> dict[str, Any]:
        return {"schema": ROOM_SCHEMA, "tenant": self.tenant, "project": self.project,
                "bundle_id": self.bundle_id, "room_id": self.room_id, "generation": self.generation,
                "expires_at": self.expires_at, "token_sha256": self.token_sha256,
                "page": asdict(self.page), "card": self.card.to_dict(), "card_epoch": self.card_epoch,
                **({"owner_clients": True} if self.owner_clients else {})}

    def same_card(self, route: DataBusExactRoute) -> bool:
        """Whether a route is a registration of the Card this grant names (never which socket)."""
        return (type(route) is DataBusExactRoute
                and (route.tenant, route.project, route.bundle_id, route.principal, route.access_id)
                == (self.tenant, self.project, self.bundle_id, self.card.principal, self.card.access_id))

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
                # A grant written before card_epoch existed named one socket, which its Card joined from.
                card_epoch=value.get("card_epoch", 1),
                owner_clients=value.get("owner_clients", False),
            )
        except (DataBusRoomError, DataBusExactRouteError, KeyError, TypeError):
            raise DataBusRoomError("room_grant_invalid") from None
        if (not all(_text(getattr(grant, name)) for name in ("tenant", "project", "bundle_id", "room_id"))
                or type(grant.generation) is not int or grant.generation <= 0
                or type(grant.expires_at) is not int or grant.expires_at <= 0
                or type(grant.owner_clients) is not bool
                or type(grant.card_epoch) is not int or grant.card_epoch < 0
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

    async def _members_expiry(self, *, card: DataBusExactRoute, page: DataBusRoomPage | None,
                              opening: bool = False) -> int:
        """Both members are current now; the grant never outlives either credential."""
        if not data_bus_rooms_enabled():
            raise DataBusRoomError("room_disabled")
        try:
            if opening:
                await self.live.validate_exact(card, tenant=card.tenant, project=card.project,
                                               bundle_id=card.bundle_id, principal=card.principal)
            else:
                await self.live.validate_room_card_authority(card)
        except DataBusExactRouteError as exc:
            raise DataBusRoomError(f"room_card_{exc.code}") from None
        caps = [int(time.time()) + self.ttl_seconds, card.expires_at]
        if self.session_manager is not None and page is not None:
            page_expiry = await require_current_page_session(
                gateway_session_manager=self.session_manager, tenant=card.tenant, project=card.project, page=page)
            if page_expiry:
                caps.append(page_expiry)
        return min(caps)

    async def open(self, *, card: DataBusExactRoute, page: DataBusRoomPage) -> DataBusRoomOpened:
        """Open a room using its existing exact-route contract."""
        return await self._open(card=card, page=page, card_epoch=1)

    async def _open(self, *, card: DataBusExactRoute, page: DataBusRoomPage,
                    card_epoch: int, owner_clients: bool = False) -> DataBusRoomOpened:
        expires_at = await self._members_expiry(card=card, page=None if owner_clients else page, opening=True)
        if owner_clients:
            if self.session_manager is None:
                raise DataBusRoomError("room_page_authority_unavailable")
            await require_current_page_session(
                gateway_session_manager=self.session_manager, tenant=card.tenant, project=card.project, page=page,
            )
        token = secrets.token_urlsafe(32)
        grant = DataBusRoomGrant(tenant=card.tenant, project=card.project, bundle_id=card.bundle_id,
                                 room_id=uuid.uuid4().hex, generation=1, expires_at=expires_at,
                                 token_sha256=token_digest(token), page=page, card=card, card_epoch=card_epoch,
                                 owner_clients=owner_clients)
        await self._write(grant, create=True)
        return DataBusRoomOpened(grant=grant, page_token=token)

    async def open_for_principal(self, *, tenant: str, project: str, bundle_id: str, principal: str,
                                 page: DataBusRoomPage, owner_clients: bool = False) -> DataBusRoomOpened:
        """``open`` naming the Card by its principal alone: any live registration of it serves as its authority.

        No socket is chosen here; the Card's join binds one. ``room_card_absent`` when the Card has no live
        registration in this scope.
        """
        if owner_clients and any("{" in value or "}" in value for value in (tenant, project)):
            raise DataBusRoomError("room_scope_invalid")
        try:
            routes = await self.live.exact_routes(tenant=tenant, project=project, bundle_id=bundle_id,
                                                  principal=principal)
        except DataBusExactRouteError as exc:
            raise DataBusRoomError(f"room_card_{exc.code}") from None
        if not routes:
            raise DataBusRoomError("room_card_absent")
        return await self._open(card=routes[0], page=page, card_epoch=0, owner_clients=owner_clients)

    async def bind_card(self, *, grant: DataBusRoomGrant, route: DataBusExactRoute) -> DataBusRoomGrant:
        """Bind a live registration if the Card has no live incumbent."""
        key = room_key(grant.tenant, grant.project, grant.room_id)
        binding_key = card_socket_key(grant.tenant, grant.project, grant.room_id)
        current, raw_binding, _ = await self._read_with_binding(
            tenant=grant.tenant, project=grant.project, room_id=grant.room_id)
        if current is None:
            raise DataBusRoomError("room_closed")
        if current.generation != grant.generation:
            raise DataBusRoomError("room_generation_stale")
        if not current.same_card(route):
            raise DataBusRoomError("room_member_mismatch")
        if current.card_epoch > 0:
            if current.card.same_binding(route):
                return current
            if await self.live.exact_registered(current.card):
                raise DataBusRoomError("room_card_bound")
        bound = replace(current, card=route, card_epoch=current.card_epoch + 1, card_ready=False)
        value = json.dumps({"card": route.to_dict(), "epoch": bound.card_epoch}, separators=(",", ":"), sort_keys=True)
        changed = await self.redis.eval(_BIND_CARD, 2, key, binding_key, raw_binding or "", value)
        if changed == -1:
            raise DataBusRoomError("room_closed")
        if changed != 1:
            raise DataBusRoomError("room_card_rebind_conflict")
        return bound

    async def rebind_renewed_card(self, *, grant: DataBusRoomGrant, previous: DataBusExactRoute,
                                  route: DataBusExactRoute) -> DataBusRoomGrant:
        """Point the binding at the same registration's renewed credential.

        An in-place renewal keeps the socket, registration, epoch and readiness.
        Only a binding that still names ``previous`` (this socket and
        registration) moves; any other state is ``room_card_rebind_conflict``.
        """
        if (route.socket_id, route.registration_id, route.session_id) != (
                previous.socket_id, previous.registration_id, previous.session_id):
            raise DataBusRoomError("room_card_rebind_conflict")
        key = room_key(grant.tenant, grant.project, grant.room_id)
        binding_key = card_socket_key(grant.tenant, grant.project, grant.room_id)
        # A concurrent first send can set readiness once for this epoch.
        for _ in range(2):
            current, raw_binding, _ = await self._read_with_binding(
                tenant=grant.tenant, project=grant.project, room_id=grant.room_id)
            if current is None:
                raise DataBusRoomError("room_closed")
            if current.generation != grant.generation:
                raise DataBusRoomError("room_generation_stale")
            if not current.same_card(route):
                raise DataBusRoomError("room_member_mismatch")
            if current.card_epoch <= 0 or current.card_epoch != grant.card_epoch:
                raise DataBusRoomError("room_card_rebind_conflict")
            if current.card.same_binding(route):
                return current
            if not current.card.same_binding(previous):
                raise DataBusRoomError("room_card_rebind_conflict")
            bound = replace(current, card=route)
            row = {"card": route.to_dict(), "epoch": bound.card_epoch}
            if bound.card_ready:
                row["ready"] = True
            value = json.dumps(row, separators=(",", ":"), sort_keys=True)
            changed = await self.redis.eval(_BIND_CARD, 2, key, binding_key, raw_binding or "", value)
            if changed == -1:
                raise DataBusRoomError("room_closed")
            if changed == 1:
                return bound
        raise DataBusRoomError("room_card_rebind_conflict")

    async def mark_owner_card_ready(self, grant: DataBusRoomGrant) -> bool:
        """Mark the live owner-room binding once, under the same CAS and expiry as the binding."""
        key = room_key(grant.tenant, grant.project, grant.room_id)
        binding_key = card_socket_key(grant.tenant, grant.project, grant.room_id)
        for _ in range(2):
            current, binding, _ = await self._read_with_binding(
                tenant=grant.tenant, project=grant.project, room_id=grant.room_id,
            )
            if (current is None or not current.owner_clients or not binding or current.card_ready
                    or current.generation != grant.generation or current.card_epoch != grant.card_epoch
                    or not grant.card.same_registration(current.card)):
                return False
            value = json.dumps({**json.loads(binding), "ready": True}, separators=(",", ":"), sort_keys=True)
            changed = await self.redis.eval(_BIND_CARD, 2, key, binding_key, binding, value)
            if changed != 0:
                return changed == 1
        return False

    async def renew(self, *, tenant: str, project: str, room_id: str, generation: int) -> DataBusRoomGrant:
        """Extend a live grant after the application re-authorized; both members are checked again."""
        grant, _, original = await self._read_with_binding(tenant=tenant, project=project, room_id=room_id)
        if grant is None or original is None:
            raise DataBusRoomError("room_closed")
        if grant.generation != generation:
            raise DataBusRoomError("room_generation_stale")
        expires_at = await self._members_expiry(card=grant.card, page=None if grant.owner_clients else grant.page)
        # Only the grant's expiry writer runs here. It never writes the Card binding.
        await self._write(replace(original, expires_at=expires_at), create=False)
        return replace(grant, expires_at=expires_at)

    async def close(self, *, tenant: str, project: str, room_id: str, code: str = "room_closed",
                    relay: Any = None) -> bool:
        """Remove the grant at once; with ``relay`` (a ``ChatRelayCommunicator``) both members are told now.

        Without a relay, members stop at their next message or authority re-check.
        """
        grant = await self.read(tenant=tenant, project=project, room_id=room_id)
        clients = await self.read_owner_clients(grant) if grant is not None and grant.owner_clients else None
        raw = await self.redis.get(page_socket_key(tenant, project, room_id))
        page_sid = (raw.decode() if isinstance(raw, bytes) else raw) or ""
        removed = bool(await self.redis.delete(room_key(tenant, project, room_id)))
        await self.redis.delete(page_socket_key(tenant, project, room_id))
        await self.redis.delete(card_socket_key(tenant, project, room_id))
        if clients is not None:
            await self.redis.delete(owner_clients_key(tenant, project, room_id))
        if grant is None or relay is None:
            return removed
        targets = [("card", grant.card.session_id, grant.card.socket_id)] if grant.card_epoch > 0 else []
        if clients is not None:
            targets.extend(
                ("page", record["page"]["session_id"], record["sid"])
                for record in clients["members"].values() if record["sid"]
            )
        elif page_sid:
            targets.append(("page", grant.page.session_id, page_sid))
        for role, session_id, target_sid in targets:
            envelope = {
                "room_binding": {"tenant": tenant, "project": project, "room_id": room_id,
                                 "generation": grant.generation, "to_role": role, "target_sid": target_sid,
                                 "card_epoch": grant.card_epoch, "close": code},
                "session_id": session_id, "target_sid": target_sid, "event": ROOM_CLOSED_EVENT, "data": {},
            }
            await relay.publish_guarded(session_id=session_id, tenant=tenant, project=project, message=envelope)
        return removed

    async def read(self, *, tenant: str, project: str, room_id: str) -> DataBusRoomGrant | None:
        grant, _, _ = await self._read_with_binding(tenant=tenant, project=project, room_id=room_id)
        return grant

    async def _read_with_binding(self, *, tenant: str, project: str, room_id: str
                                 ) -> tuple[DataBusRoomGrant | None, str | bytes | None, DataBusRoomGrant | None]:
        raw, binding = await self.redis.mget(room_key(tenant, project, room_id),
                                            card_socket_key(tenant, project, room_id))
        grant = self._decode_grant(raw, tenant=tenant, project=project, room_id=room_id)
        return self._apply_card_binding(grant, binding)

    @staticmethod
    def _apply_card_binding(grant: DataBusRoomGrant | None, binding: str | bytes | None
                            ) -> tuple[DataBusRoomGrant | None, str | bytes | None, DataBusRoomGrant | None]:
        if grant is None or binding is None:
            return grant, binding, grant
        try:
            row = json.loads(binding)
            route = DataBusExactRoute.from_mapping(row["card"])
            epoch = row["epoch"]
            if not grant.same_card(route) or type(epoch) is not int or epoch < grant.card_epoch:
                raise DataBusRoomError("room_grant_invalid")
            # A binding at the declaration's own epoch is an in-place renewal of the
            # declared registration (``rebind_renewed_card`` on an ``open()`` room,
            # declared at epoch 1). Any other registration, a rejoin included, must
            # still exceed the declaration's epoch, so old joins stay fenced.
            if epoch == grant.card_epoch and not (grant.card_epoch > 0 and grant.card.same_registration(route)):
                raise DataBusRoomError("room_grant_invalid")
        except (ValueError, TypeError, KeyError, DataBusExactRouteError):
            raise DataBusRoomError("room_grant_invalid") from None
        return replace(grant, card=route, card_epoch=epoch, card_ready=row.get("ready") is True), binding, grant

    @staticmethod
    def _decode_grant(raw: Any, *, tenant: str, project: str, room_id: str) -> DataBusRoomGrant | None:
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
        key = room_key(grant.tenant, grant.project, grant.room_id)
        if create:
            if not await self.redis.set(key, value, px=ttl_ms, nx=True):
                raise DataBusRoomError("room_conflict")
        else:
            binding_keys = [key, card_socket_key(grant.tenant, grant.project, grant.room_id)]
            if grant.owner_clients:
                binding_keys.append(owner_clients_key(grant.tenant, grant.project, grant.room_id))
            if not await self.redis.eval(_RENEW_CARD, len(binding_keys), *binding_keys, value, ttl_ms):
                raise DataBusRoomError("room_closed")

    async def read_owner_room(self, *, tenant: str, project: str, room_id: str
                              ) -> tuple[DataBusRoomGrant | None, dict[str, Any]]:
        raw, binding, clients = await self.redis.mget(
            room_key(tenant, project, room_id), card_socket_key(tenant, project, room_id),
            owner_clients_key(tenant, project, room_id),
        )
        grant = self._decode_grant(raw, tenant=tenant, project=project, room_id=room_id)
        if grant is not None and not grant.owner_clients:
            raise DataBusRoomError("room_owner_clients_required")
        current, _, _ = self._apply_card_binding(grant, binding)
        return current, self._decode_owner_clients(clients)

    async def read_owner_clients(self, grant: DataBusRoomGrant) -> dict[str, Any]:
        state, _ = await self._read_owner_clients(grant)
        return state

    async def _read_owner_clients(self, grant: DataBusRoomGrant) -> tuple[dict[str, Any], str | bytes | None]:
        if not grant.owner_clients:
            raise DataBusRoomError("room_owner_clients_required")
        raw = await self.redis.get(owner_clients_key(grant.tenant, grant.project, grant.room_id))
        return self._decode_owner_clients(raw), raw

    @staticmethod
    def _decode_owner_clients(raw: str | bytes | None) -> dict[str, Any]:
        if raw is None:
            return {"closing": False, "members": {}}
        try:
            state = json.loads(raw)
            if type(state["closing"]) is not bool or not isinstance(state["members"], dict):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            raise DataBusRoomError("room_members_invalid") from None
        return state

    async def _mutate_owner_clients(self, grant: DataBusRoomGrant, change: Any, *, fence_card: bool = False) -> Any:
        key = room_key(grant.tenant, grant.project, grant.room_id)
        members_key = owner_clients_key(grant.tenant, grant.project, grant.room_id)
        for _ in range(_OWNER_CLIENT_RETRIES):
            keys = [key, members_key]
            binding_args = []
            if fence_card:
                current, binding, _ = await self._read_with_binding(
                    tenant=grant.tenant, project=grant.project, room_id=grant.room_id,
                )
                if current is None or current.generation != grant.generation:
                    raise DataBusRoomError("room_closed")
                if not binding or current.card_epoch != grant.card_epoch or not grant.card.same_registration(current.card):
                    raise DataBusRoomError("room_snapshot_stale")
                keys.append(card_socket_key(grant.tenant, grant.project, grant.room_id))
                binding_args.append(binding)
            state, raw = await self._read_owner_clients(grant)
            if state["closing"]:
                raise DataBusRoomError("room_closed")
            now = int(time.time())
            state["members"] = {
                member_id: member for member_id, member in state["members"].items()
                if member["expires_at"] > now
            }
            result = change(state)
            updated = await self.redis.eval(
                _BIND_CARD, len(keys), *keys, raw or "",
                json.dumps(state, separators=(",", ":"), sort_keys=True), *binding_args,
            )
            if updated == -1:
                raise DataBusRoomError("room_closed")
            if updated == 1:
                return result
        raise DataBusRoomError("room_members_changed")

    async def close_owner_room_if_empty(self, *, grant: DataBusRoomGrant, relay: Any = None) -> bool:
        """Close a shared room after all browser memberships have expired or left."""
        def mark_empty(state: dict[str, Any]) -> bool:
            state["closing"] = not state["members"]
            return state["closing"]

        if not await self._mutate_owner_clients(grant, mark_empty):
            return False
        return await self.close(tenant=grant.tenant, project=grant.project, room_id=grant.room_id, relay=relay)

    async def add_owner_client(self, *, grant: DataBusRoomGrant, page: DataBusRoomPage,
                               member_id: str, token: str, relay: Any = None,
                               expected_generation: str | None = None) -> dict[str, Any]:
        """Register a browser or replace the membership generation observed by the caller."""
        if page.user_id != grant.page.user_id:
            raise DataBusRoomError("room_member_mismatch")
        if not _text(member_id, limit=128) or not _text(token, limit=256) or len(token) < 32:
            raise DataBusRoomError("room_request_invalid")
        if self.session_manager is None:
            raise DataBusRoomError("room_page_authority_unavailable")
        expiry = await require_current_page_session(
            gateway_session_manager=self.session_manager, tenant=grant.tenant, project=grant.project, page=page,
        )
        expires_at = min(int(time.time()) + self.ttl_seconds, expiry or 2**62)
        credential = token_digest(token)

        def add(state: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
            members = state["members"]
            current = members.get(member_id)
            page_record = asdict(page)
            if current is not None:
                if current["page"]["user_id"] != page.user_id:
                    raise DataBusRoomError("room_member_mismatch")
                if current["page"] == page_record and hmac.compare_digest(current["token_sha256"], credential):
                    return current, None
                if current["generation"] != expected_generation:
                    raise DataBusRoomError("room_member_moved")
            elif expected_generation is not None:
                raise DataBusRoomError("room_member_moved")
            elif len(members) >= MAX_OWNER_CLIENTS:
                raise DataBusRoomError("room_client_limit")
            members[member_id] = {
                "page": page_record, "token_sha256": credential, "expires_at": expires_at,
                "generation": secrets.token_hex(16), "sid": "", "snapshot": None, "ready": False,
            }
            return members[member_id], current

        member, displaced = await self._mutate_owner_clients(grant, add)
        if displaced is not None:
            await self._notify_owner_client_removed(grant, member_id, displaced, relay)
        return {"member_id": member_id, "member_generation": member["generation"],
                "expires_at": member["expires_at"]}

    async def bind_owner_client(self, grant: DataBusRoomGrant, *, member_id: str,
                                token: Any, sid: str, page: DataBusRoomPage,
                                relay: Any = None, peer_epoch: bool = False) -> dict[str, Any]:
        def bind(state: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
            member = state["members"].get(member_id)
            if member is None or member["page"] != asdict(page):
                raise DataBusRoomError("room_member_mismatch")
            if type(token) is not str or not hmac.compare_digest(token_digest(token), member["token_sha256"]):
                raise DataBusRoomError("room_token_invalid")
            displaced = None
            if member["sid"] != sid:
                displaced = dict(member)
                member.update(sid=sid, generation=secrets.token_hex(16), snapshot=None, ready=False,
                              peer_epoch=peer_epoch)
                member.pop("snapshot_card_epoch", None)
            elif peer_epoch:
                member["peer_epoch"] = True
            return member, displaced

        member, displaced = await self._mutate_owner_clients(grant, bind)
        if displaced is not None:
            await self._notify_owner_client_removed(grant, member_id, displaced, relay)
        return member

    async def remove_owner_client(self, *, grant: DataBusRoomGrant, member_id: str,
                                  generation: str, relay: Any = None) -> bool:
        """Remove exactly this generation and tell its socket; return whether the room is closing."""
        def remove(state: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
            record = state["members"].get(member_id)
            if record is None or record["generation"] != generation:
                raise DataBusRoomError("room_member_moved")
            del state["members"][member_id]
            state["closing"] = not state["members"]
            return state["closing"], record

        closing, record = await self._mutate_owner_clients(grant, remove)
        await self._notify_owner_client_removed(grant, member_id, record, relay)
        return closing

    async def _notify_owner_client_removed(self, grant: DataBusRoomGrant, member_id: str,
                                           record: Mapping[str, Any], relay: Any) -> None:
        sid = record["sid"]
        if not sid or relay is None:
            return
        session_id = record["page"]["session_id"]
        envelope = {
            "room_binding": {"tenant": grant.tenant, "project": grant.project, "room_id": grant.room_id,
                             "generation": grant.generation, "to_role": "page", "target_sid": sid,
                             "owner_client_id": member_id, "owner_client_generation": record["generation"],
                             "close": "room_member_removed"},
            "session_id": session_id, "target_sid": sid, "event": ROOM_CLOSED_EVENT, "data": {},
        }
        try:
            await relay.publish_guarded(
                session_id=session_id, tenant=grant.tenant, project=grant.project, message=envelope,
            )
        except Exception:
            # Final delivery rechecks authority within the existing bound even if notification is lost.
            pass

    async def update_owner_client(self, grant: DataBusRoomGrant, *, member_id: str, generation: str,
                                  snapshot: int | None = None, ready: bool = False,
                                  disconnect: bool = False,
                                  expires_at: int | None = None, new_token: str | None = None) -> bool:
        """Condition lifecycle changes on the exact browser membership generation."""
        if new_token is not None and (not _text(new_token, limit=256) or len(new_token) < 32):
            raise DataBusRoomError("room_request_invalid")

        def update(state: dict[str, Any]) -> bool:
            members = state["members"]
            member = members.get(member_id)
            if member is None or member["generation"] != generation:
                raise DataBusRoomError("room_member_moved")
            if disconnect or new_token is not None:
                member.update(sid="", generation=secrets.token_hex(16), snapshot=None, ready=False)
                member.pop("snapshot_card_epoch", None)
                if new_token is not None:
                    member["token_sha256"] = token_digest(new_token)
            elif ready:
                if (snapshot is None or member["snapshot"] != snapshot
                        or member.get("snapshot_card_epoch", grant.card_epoch) != grant.card_epoch):
                    raise DataBusRoomError("room_snapshot_required")
                member["ready"] = True
            elif snapshot is not None:
                same_epoch = member.get("snapshot_card_epoch", grant.card_epoch) == grant.card_epoch
                if same_epoch and member["snapshot"] is not None and snapshot < member["snapshot"]:
                    raise DataBusRoomError("room_snapshot_stale")
                if not same_epoch or snapshot != member["snapshot"]:
                    member.update(snapshot=snapshot, ready=False)
                member["snapshot_card_epoch"] = grant.card_epoch
            elif expires_at is not None:
                member["expires_at"] = expires_at
            return state["closing"]

        return await self._mutate_owner_clients(grant, update, fence_card=snapshot is not None and grant.card_epoch > 0)
