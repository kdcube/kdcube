# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Data Bus links on ingress: join, forward, check and stop. The registry is ``sdk/runtime/data_bus/links.py``.

Events (client to ingress), each answered with ``{ok: true, ...}`` or ``{ok: false, error: <code>}``:

- ``data_bus.link.join`` ``{link_id, token?}``: a page presents the token from the application's HTTPS response; a
  Card is recognized by its live registration.
- ``data_bus.link.send`` ``{link_id, n?, data}``: forwarded to the other member.
- ``data_bus.link.check`` ``{link_id, q}``: the owner asks whether it may go on. The answer repeats ``q`` and counts
  for ``valid_ms`` from the moment the owner asked.

Events (ingress to client): ``data_bus.link.message`` ``{link_id, from, n, data}``, ``data_bus.link.peer_joined``
``{link_id}`` and ``data_bus.link.closed`` ``{link_id, code}``, which is final.

Every join, send and check reads the link and both members' authority from their source; nothing about them is
remembered between two requests. A refused authority closes the link for both. An authority that does not answer
allows nothing and ends nothing (a code ending in ``_unavailable``).

When Connection Hub announces a changed Card or Control, the replica that holds the owner's socket checks the links
concerned at once. That makes a stop faster; the owner's own checks are what bounds it.

A link that nobody renews or closes is gone from the store without a word. Every replica looks for the links it holds
whose time is over, and tells its member.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from dataclasses import dataclass, field
from typing import Any, Mapping

from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.links import (
    LINK_CHECK_VALID_MS, LINK_CLOSED_EVENT, LINK_MESSAGE_EVENT, LINK_MESSAGE_MAX_BYTES, LINK_PEER_JOINED_EVENT,
    LINK_RATE_BURST, LINK_RATE_PER_SECOND, OWNER, PEER, DataBusLink, DataBusLinkError, DataBusLinkRegistry,
    DataBusLinkSocket, authority_changed_channel, data_bus_links_enabled, publish_to_member,
)

LOGGER = logging.getLogger("kdcube.data_bus.links")
MAX_LINKS_PER_SOCKET = 256
# A change that can concern any Card is spread over this long, so that many links do not all read at once.
SPREAD_SECONDS = 0.5
_CHECKS_AT_ONCE = 8
_RESUBSCRIBE_SECONDS = 1.0
EXPIRY_SWEEP_SECONDS = 5.0
# One member's messages wait for each other, so that they leave in the order they came; at most this many.
MAX_WAITING_SENDS = LINK_RATE_BURST


@dataclass(slots=True)
class LinkMember:
    tenant: str
    project: str
    link_id: str
    role: str
    session_id: str
    access_ids: frozenset[str]
    expires_at: int  # as last read; only says when to look again, never that the link lives
    sending: asyncio.Lock = field(default_factory=asyncio.Lock)
    waiting: int = 0
    tokens: float = float(LINK_RATE_BURST)
    filled_at: float = field(default_factory=time.monotonic)

    def take(self, now: float) -> bool:
        self.tokens = min(float(LINK_RATE_BURST), self.tokens + (now - self.filled_at) * LINK_RATE_PER_SECOND)
        self.filled_at = now
        if self.tokens < 1:
            return False
        self.tokens -= 1
        return True


def _refuse(code: str, **more: Any) -> dict[str, Any]:
    LOGGER.info("Data Bus link refused reason=%s", code)
    return {"ok": False, "error": code, **more}


class DataBusLinkIngress:
    """Per ingress process: the link members whose sockets this process holds."""

    def __init__(self, handler: Any, *, allowed_origins: tuple[str, ...] | None = None,
                 live_registry: Any = None) -> None:
        self.handler = handler
        self._allowed_origins = allowed_origins
        self._live_registry = live_registry
        self.members: dict[str, dict[str, LinkMember]] = {}  # socket id -> link id -> membership
        self._listeners: dict[tuple[str, str], asyncio.Task] = {}  # (tenant, project) -> change listener
        self._spreading: set[tuple[str, str]] = set()
        self._work: set[asyncio.Task] = set()
        self._sweeper: asyncio.Task | None = None
        self._slots = asyncio.Semaphore(_CHECKS_AT_ONCE)

    @property
    def redis(self) -> Any:
        return getattr(self.handler.app.state, "redis_async", None)

    def _registry(self) -> DataBusLinkRegistry:
        return DataBusLinkRegistry(self.redis, live_registry=self._live_registry,
                                   session_manager=self.handler.gateway_adapter.gateway.session_manager)

    def allowed_origins(self) -> tuple[str, ...]:
        if self._allowed_origins is not None:
            return self._allowed_origins
        from kdcube_ai_app.apps.chat.sdk.config import get_settings

        return tuple(get_settings().PLATFORM.SERVICE.DATA_BUS_ROOM_ALLOWED_ORIGINS or ())

    def member(self, sid: Any, link_id: Any) -> LinkMember | None:
        if not isinstance(sid, str) or not isinstance(link_id, str):
            return None
        return self.members.get(sid, {}).get(link_id)

    # ---------- the three requests ----------

    async def join(self, *, sid: str, socket_session: Mapping[str, Any], data: Any) -> dict[str, Any]:
        if not data_bus_links_enabled():
            return _refuse("link_disabled")
        if not isinstance(data, Mapping) or not isinstance(data.get("link_id"), str):
            return _refuse("link_request_invalid")
        link_id = data["link_id"]
        session_id = str((socket_session.get("user_session") or {}).get("session_id") or "")
        try:
            registry = self._registry()
            link = await registry.read(tenant=str(socket_session.get("tenant") or ""),
                                       project=str(socket_session.get("project") or ""), link_id=link_id)
            if link is None:
                return _refuse("link_closed")
            joined = self.members.get(sid, {})
            if link_id not in joined and len(joined) >= MAX_LINKS_PER_SOCKET:
                return _refuse("link_limit")
            role = self._role(socket_session, link, data)
            await self._require_authority(registry, link)
            await registry.bind(link, role, DataBusLinkSocket(session_id=session_id, socket_id=sid))
            # The member is known here before the link is read again: of two members joining at once, at least the
            # later one sees the other.
            self._admit(sid, session_id, link, role)
            link = await registry.read(tenant=link.tenant, project=link.project, link_id=link_id)
            if link is None:
                self._forget(sid, link_id)
                return _refuse("link_closed")
            other = PEER if role == OWNER else OWNER
            present = bool(await publish_to_member(self.handler._comm, link, other, LINK_PEER_JOINED_EVENT, {}))
        except DataBusLinkError as exc:
            return _refuse(exc.code)
        except Exception:
            return _refuse("link_unavailable")
        return {"ok": True, "link_id": link_id, "role": role, "purpose": link.purpose, "about": link.about,
                "expires_at": link.expires_at, "peer_joined": present}

    async def send(self, *, sid: str, data: Any) -> dict[str, Any]:
        member = self.member(sid, data.get("link_id")) if isinstance(data, Mapping) else None
        if member is None:
            return _refuse("link_not_joined")
        if not member.take(time.monotonic()):
            return _refuse("link_rate_limited")
        n = data.get("n")
        if n is not None and (type(n) is not int or n < 0):
            return _refuse("link_request_invalid")
        try:
            size = len(json.dumps(data.get("data"), allow_nan=False, ensure_ascii=True, separators=(",", ":")))
        except (TypeError, ValueError):
            return _refuse("link_request_invalid")
        if size > LINK_MESSAGE_MAX_BYTES:
            return _refuse("link_message_too_large")
        if member.waiting >= MAX_WAITING_SENDS:
            return _refuse("link_rate_limited")
        # Nothing above waits: the messages of one member enter here in the order its socket sent them.
        member.waiting += 1
        try:
            async with member.sending:
                return await self._forward(sid, member, n, data.get("data"))
        finally:
            member.waiting -= 1

    async def _forward(self, sid: str, member: LinkMember, n: int | None, content: Any) -> dict[str, Any]:
        if self.member(sid, member.link_id) is not member:
            return _refuse("link_not_joined")  # ended, or joined again, while this message waited
        link, code = await self._allowed(sid, member)
        if link is None:
            return _refuse(code)
        other = PEER if member.role == OWNER else OWNER
        try:
            received = await publish_to_member(self.handler._comm, link, other, LINK_MESSAGE_EVENT,
                                               {"from": member.role, "n": n, "data": content})
        except Exception:
            return _refuse("link_unavailable")
        return {"ok": True} if received else _refuse("link_peer_absent")

    async def check(self, *, sid: str, data: Any) -> dict[str, Any]:
        member = self.member(sid, data.get("link_id")) if isinstance(data, Mapping) else None
        q = data.get("q") if isinstance(data, Mapping) else None
        if type(q) is not int or q < 0:
            return _refuse("link_request_invalid")
        if member is None:
            return _refuse("link_not_joined", q=q)
        if member.role != OWNER:
            return _refuse("link_check_owner_only", q=q)
        if not member.take(time.monotonic()):
            return _refuse("link_rate_limited", q=q)
        link, code = await self._allowed(sid, member)
        if link is None:
            return _refuse(code, q=q)
        return {"ok": True, "q": q, "link_id": link.link_id, "purpose": link.purpose, "about": link.about,
                "valid_ms": LINK_CHECK_VALID_MS, "expires_at": link.expires_at}

    async def _allowed(self, sid: str, member: LinkMember) -> tuple[DataBusLink | None, str]:
        """The link as it stands now and both members' authority, or the code that says why not."""
        if not data_bus_links_enabled():
            await self._end_here(sid, member.link_id, "link_disabled")
            return None, "link_disabled"
        await self._await_renewal(sid)
        registry = self._registry()
        try:
            link = await registry.read(tenant=member.tenant, project=member.project, link_id=member.link_id)
            if link is None:
                await self._end_here(sid, member.link_id, "link_closed")
                return None, "link_closed"
            held = link.socket(member.role)
            if held is None or held.socket_id != sid:
                self._forget(sid, member.link_id)  # this member joined again from another socket
                return None, "link_member_moved"
            member.expires_at = link.expires_at
            await self._require_authority(registry, link)
        except DataBusLinkError as exc:
            return None, exc.code
        except Exception:
            return None, "link_unavailable"
        return link, ""

    async def _require_authority(self, registry: DataBusLinkRegistry, link: DataBusLink) -> None:
        """Both authorities, fresh. A refusal ends the link for both members; no answer ends nothing."""
        try:
            await registry.require_authority(link)
        except DataBusLinkError as exc:
            if not exc.unavailable:
                try:
                    await registry.close(tenant=link.tenant, project=link.project, link_id=link.link_id,
                                         code=exc.code, relay=self.handler._comm)
                except Exception:  # noqa: BLE001 - this request is refused; the next one reads the same refusal
                    LOGGER.warning("Data Bus link close not relayed reason=%s", exc.code)
            raise

    async def _await_renewal(self, sid: str) -> None:
        """A credential of this socket that is being renewed in place is settled before its authority is read."""
        rooms = getattr(self.handler, "_rooms", None)
        if rooms is not None:
            await rooms._await_renewal(sid)

    def _role(self, socket_session: Mapping[str, Any], link: DataBusLink, data: Mapping[str, Any]) -> str:
        scope = socket_session.get("data_bus_scope")
        session = socket_session.get("user_session") or {}
        if isinstance(scope, Mapping):
            if (scope.get("credential_kind") != "delegated_card" or not session.get("session_id")
                    or not socket_session.get("data_bus_registration_id")
                    or socket_session.get("bundle_id") != link.bundle_id):
                raise DataBusLinkError("link_member_mismatch")
            for role in (OWNER, PEER):
                card = link.card(role)
                if card is not None and card.access_id == scope.get("access_id"):
                    return role
            raise DataBusLinkError("link_member_mismatch")
        if link.peer_page is None:
            raise DataBusLinkError("link_member_mismatch")
        origin = str(socket_session.get("origin") or "").rstrip("/")
        allowed = self.allowed_origins()
        if not origin or not allowed or "*" in allowed or origin not in allowed:
            raise DataBusLinkError("link_origin_not_allowed")
        if not link.token_matches(data.get("token")):
            raise DataBusLinkError("link_token_invalid")
        if (session.get("session_id") != link.peer_page.session_id
                or str(session.get("user_id") or "") != link.peer_page.user_id):
            raise DataBusLinkError("link_member_mismatch")
        return PEER

    # ---------- membership held here ----------

    def _admit(self, sid: str, session_id: str, link: DataBusLink, role: str) -> None:
        cards = (link.owner, link.peer_card)
        self.members.setdefault(sid, {})[link.link_id] = LinkMember(
            tenant=link.tenant, project=link.project, link_id=link.link_id, role=role,
            session_id=session_id, access_ids=frozenset(card.access_id for card in cards if card is not None),
            expires_at=link.expires_at)
        if self._sweeper is None:
            self._sweeper = asyncio.create_task(self._sweep())
        scope = (link.tenant, link.project)
        if role == OWNER and scope not in self._listeners:
            self._listeners[scope] = asyncio.create_task(self._listen(scope))

    def _forget(self, sid: str, link_id: str) -> bool:
        held = self.members.get(sid)
        if held is None or held.pop(link_id, None) is None:
            return False
        if not held:
            self.members.pop(sid, None)
        return True

    async def _end_here(self, sid: str, link_id: str, code: str) -> None:
        if self._forget(sid, link_id):
            await self.handler.sio.emit(LINK_CLOSED_EVENT, {"link_id": link_id, "code": code}, room=sid,
                                        ignore_queue=True)

    async def disconnected(self, sid: str) -> None:
        """The socket is gone. Its links stay, so that the member can join again from its next socket."""
        for member in self.members.pop(sid, {}).values():
            try:
                await self._registry().leave(
                    tenant=member.tenant, project=member.project, link_id=member.link_id, role=member.role,
                    socket=DataBusLinkSocket(session_id=member.session_id, socket_id=sid))
            except DataBusLinkError as exc:
                LOGGER.warning("Data Bus link leave not stored reason=%s", exc.code)

    def stop(self) -> None:
        for task in (*self._listeners.values(), *self._work, *([self._sweeper] if self._sweeper else [])):
            task.cancel()
        self._listeners.clear()
        self._sweeper = None

    async def deliver(self, message: Mapping[str, Any]) -> None:
        """From the shared relay listener, in the order sent. The sender's request read both authorities."""
        binding = message.get("link_binding")
        if not isinstance(binding, Mapping):
            return
        sid, link_id = binding.get("target_sid"), binding.get("link_id")
        member = self.member(sid, link_id)
        if (member is None or (member.tenant, member.project, member.role)
                != (binding.get("tenant"), binding.get("project"), binding.get("to"))):
            return
        if binding.get("close") is True:
            self._forget(sid, link_id)
        await self.handler.sio.emit(message.get("event"), message.get("data") or {}, room=sid, ignore_queue=True)

    # ---------- a link whose time is over ----------

    async def _sweep(self) -> None:
        """While links are held here: one read for each whose time, as last read, is over."""
        while self.members:
            await asyncio.sleep(EXPIRY_SWEEP_SECONDS)
            now = int(time.time())
            await asyncio.gather(*(self._look_again(sid, member) for sid, held in tuple(self.members.items())
                                   for member in tuple(held.values()) if member.expires_at <= now))
        self._sweeper = None

    async def _look_again(self, sid: str, member: LinkMember) -> None:
        async with self._slots:
            try:
                link = await self._registry().read(tenant=member.tenant, project=member.project,
                                                   link_id=member.link_id)
                if self.member(sid, member.link_id) is not member:
                    return
                if link is None:
                    await self._end_here(sid, member.link_id, "link_expired")
                elif (held := link.socket(member.role)) is None or held.socket_id != sid:
                    self._forget(sid, member.link_id)  # this member joined again from another socket
                else:
                    member.expires_at = link.expires_at
            except Exception as exc:  # noqa: BLE001 - the next sweep looks again
                LOGGER.warning("Data Bus link not looked at again error_type=%s", type(exc).__name__)

    # ---------- a changed Card or Control ----------

    def _owners(self, scope: tuple[str, str], access_id: str = "") -> list[tuple[str, LinkMember]]:
        return [(sid, member) for sid, held in self.members.items() for member in held.values()
                if member.role == OWNER and (member.tenant, member.project) == scope
                and (not access_id or access_id in member.access_ids)]

    async def _listen(self, scope: tuple[str, str]) -> None:
        """Hear this scope's changes while an owner's link of it is held here."""
        channel, missed = authority_changed_channel(*scope), False
        try:
            while self._owners(scope):
                pubsub = None
                try:
                    pubsub = self.redis.pubsub()
                    await pubsub.subscribe(channel)
                    if missed:
                        self._changed(scope, "")  # a change may have passed while nobody listened
                    while self._owners(scope):
                        message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=5.0)
                        if message is not None:
                            self._changed(scope, self._access_id(message.get("data")))
                except asyncio.CancelledError:
                    raise
                except Exception:
                    missed = True
                    LOGGER.warning("Data Bus link change listener unavailable")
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

    def _changed(self, scope: tuple[str, str], access_id: str) -> None:
        if not access_id:
            if scope in self._spreading:
                return
            self._spreading.add(scope)
        task = asyncio.create_task(self._recheck(scope, access_id))
        self._work.add(task)
        task.add_done_callback(self._work.discard)

    async def _recheck(self, scope: tuple[str, str], access_id: str) -> None:
        if not access_id:
            await asyncio.sleep(random.uniform(0, SPREAD_SECONDS))
            self._spreading.discard(scope)  # a change from here on is a new one
        await asyncio.gather(*(self._recheck_one(sid, member) for sid, member in self._owners(scope, access_id)))

    async def _recheck_one(self, sid: str, member: LinkMember) -> None:
        async with self._slots:
            await self._allowed(sid, member)
