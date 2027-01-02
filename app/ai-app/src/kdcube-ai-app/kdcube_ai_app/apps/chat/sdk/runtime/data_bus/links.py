# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Data Bus links: the server introduces two members, says who may connect, and says stop.

A link names exactly two members and one purpose. The ``owner`` is a delegated
Card: the machine that owns what the link reaches (a terminal, a file, an
inbox). The ``peer`` is one page of a signed-in person, or another Card. The
members use the link to exchange what they need to talk to each other directly,
and, where no direct way opens, content they encrypted themselves. The server
reads, keeps and logs none of it.

An application opens a link after its own rule allowed the request, renews it
while its rule still holds, and closes it. Ingress (``ingress/socketio/links.py``)
lets the two members join, forwards their messages, answers the owner's checks
and tells both when the link ends. Every one of those steps reads the members'
authority fresh: the live Card, and the person's sign-in. No answer is kept on
the server.

One Redis hash holds a link: its grant and the socket each member joined from.
It expires ``LINK_TTL_SECONDS`` after the last renewal. A link id is random and
never used again, so a closed link stays closed.

Links are off by default and enabled by the descriptor-only service keys
``platform.services.{ingress,proc}.service.data_bus_links_enabled``.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import time
import uuid
from dataclasses import asdict, dataclass
from typing import Any, Awaitable, Callable, Mapping, Sequence

from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.exact_route import DataBusExactRoute, DataBusExactRouteError
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.rooms import (
    DataBusRoomError, DataBusRoomPage, require_current_page_session, token_digest,
)

LINK_SCHEMA = "kdcube.data_bus.link.v1"
LINK_TTL_SECONDS = 45
"""A link ends this long after it was opened or last renewed, at the latest."""
LINK_CHECK_VALID_MS = 5000
"""How long the owner may act on one answered check, counted from the moment it asked."""
MAX_HELD_SECONDS = 600
"""The longest an application may let an owner go on without another answer from ``renew_held``."""
MAX_HELD_LINKS = 256
"""The most links one ``renew_held`` asks about: as many as one socket may be in."""
LINK_MESSAGE_MAX_BYTES = 16 * 1024
"""The largest encoded ``data`` of one message."""
LINK_RATE_PER_SECOND = 64
LINK_RATE_BURST = 256
"""Per member: sustained messages a second, and the burst above it."""
LINK_MESSAGE_EVENT = "data_bus.link.message"
LINK_PEER_JOINED_EVENT = "data_bus.link.peer_joined"
LINK_CLOSED_EVENT = "data_bus.link.closed"
OWNER, PEER = "owner", "peer"
# The Card is live (it is read first), but the credential its socket uses is not: renewed in place, replaced by a
# rotation, or between the two writes of a reconnect. Waited for once, then answered as ``_unavailable``: nothing is
# allowed meanwhile and the link does not end for it. It cannot be renewed either, so it ends by itself if it stays so.
_SETTLING = frozenset({"exact_credential_session_inactive", "exact_registration_mismatch",
                       "exact_credential_binding_missing"})
_SETTLE_SECONDS = 0.3

_JOIN = """
if redis.call('EXISTS', KEYS[1]) == 0 then return 0 end
redis.call('HSET', KEYS[1], ARGV[1], ARGV[2])
return 1
"""
_LEAVE = """
local held = redis.call('HGET', KEYS[1], ARGV[1])
if held == ARGV[2] then return redis.call('HDEL', KEYS[1], ARGV[1]) end
return 0
"""
_RENEW = """
if redis.call('EXISTS', KEYS[1]) == 0 then return 0 end
redis.call('HSET', KEYS[1], 'expires_at', ARGV[1])
redis.call('PEXPIRE', KEYS[1], ARGV[2])
return 1
"""


def data_bus_links_enabled() -> bool:
    """Descriptor-only switch: no environment fallback, false when absent."""
    from kdcube_ai_app.apps.chat.sdk.config import get_settings

    return get_settings().PLATFORM.SERVICE.DATA_BUS_LINKS_ENABLED is True


class DataBusLinkError(RuntimeError):
    """A bounded reason safe for errors and logs; never includes input values."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)

    @property
    def unavailable(self) -> bool:
        """No answer, or a credential that is being replaced: nothing is allowed, and nothing ends."""
        return self.code.endswith("_unavailable")


def link_key(tenant: str, project: str, link_id: str) -> str:
    return f"kdcube:data-bus-link:{tenant}:{project}:{link_id}"


def authority_changed_channel(tenant: str, project: str) -> str:
    """Where Connection Hub announces that a Card or a Control was committed or revoked.

    The message is ``{"access_id": "..."}`` for one Card and ``{}`` for a change that can concern any Card. It
    carries no authority: whoever hears it reads the live Card again. It can be lost; a check never depends on it.
    """
    return f"{tenant}:{project}:kdcube:delegated-access:changed"


def _text(value: Any, *, limit: int = 2048) -> bool:
    return (type(value) is str and bool(value) and value == value.strip() and len(value) <= limit
            and not any(ord(char) < 32 for char in value))


def _decoded(value: Any) -> str:
    return value.decode("utf-8") if isinstance(value, (bytes, bytearray)) else str(value or "")


@dataclass(frozen=True, slots=True)
class DataBusLinkSocket:
    """The socket a member joined from."""

    session_id: str
    socket_id: str


def _socket_field(socket: DataBusLinkSocket) -> str:
    return json.dumps(asdict(socket), separators=(",", ":"))


@dataclass(frozen=True, slots=True)
class DataBusLink:
    """One link as stored: non-secret, without any content."""

    tenant: str
    project: str
    bundle_id: str
    link_id: str
    purpose: str
    about: str
    owner: DataBusExactRoute
    peer_card: DataBusExactRoute | None
    peer_page: DataBusRoomPage | None
    token_sha256: str
    expires_at: int
    owner_socket: DataBusLinkSocket | None = None
    peer_socket: DataBusLinkSocket | None = None
    scoped_page: bool = False

    def card(self, role: str) -> DataBusExactRoute | None:
        return self.owner if role == OWNER else self.peer_card

    def socket(self, role: str) -> DataBusLinkSocket | None:
        return self.owner_socket if role == OWNER else self.peer_socket

    def token_matches(self, token: Any) -> bool:
        return (type(token) is str and bool(token) and bool(self.token_sha256)
                and secrets.compare_digest(token_digest(token), self.token_sha256))


@dataclass(frozen=True, slots=True)
class DataBusLinkOpened:
    """What the application gets back. ``page_token`` is empty when the peer is a Card; it is never stored."""

    link: DataBusLink
    page_token: str


@dataclass(frozen=True, slots=True)
class DataBusLinkHeld:
    """One link in the answer of ``renew_held``."""

    link_id: str
    seconds: int
    """The owner may go on this long, counted from the moment it asked. 0: no new permission."""
    code: str = ""
    """Why not. A reason ending in ``_unavailable`` ends nothing: what was allowed before runs on to its own end.
    With any other reason the link has ended, and the owner stops at once."""


class _ReadOnce:
    """The live registry for one ``renew_held``: the links of one owner share its Card, and often a peer's.

    Each Card is read for the first link that needs it, and the others use that answer. It lives as long as the one
    call. A failed read is not kept, so a credential that is just being replaced is really read a second time.
    """

    def __init__(self, live: Any) -> None:
        self._live, self._reads = live, {}

    async def _once(self, key: tuple, read: Callable[[], Awaitable[Any]]) -> Any:
        task = self._reads.get(key)
        if task is None:
            task = self._reads[key] = asyncio.ensure_future(read())
        try:
            return await task
        except Exception:
            if self._reads.get(key) is task:
                del self._reads[key]
            raise

    async def exact_routes(self, **scope: str) -> Any:
        return await self._once(("routes", *sorted(scope.items())), lambda: self._live.exact_routes(**scope))

    async def validate_room_card_authority(self, route: DataBusExactRoute) -> None:
        await self._once(("card", route), lambda: self._live.validate_room_card_authority(route))


class DataBusLinkRegistry:
    """Open, read, renew, check and close links. The caller of ``open`` and ``renew`` has authorized the request."""

    def __init__(self, redis: Any, *, live_registry: Any = None, session_manager: Any = None) -> None:
        if redis is None:
            raise DataBusLinkError("link_store_unavailable")
        self.redis = redis
        self.session_manager = session_manager
        if live_registry is None:
            from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.live_sessions import DataBusLiveSessionRegistry

            live_registry = DataBusLiveSessionRegistry(redis)
        self.live = live_registry

    # ---------- the application's calls ----------

    async def open(self, *, tenant: str, project: str, bundle_id: str, owner: str, purpose: str,
                   about: str = "", peer_card: str = "", peer_page: DataBusRoomPage | None = None,
                   scoped_page: bool = False) -> DataBusLinkOpened:
        """Open a link between the owner's Card and one peer; Cards are named by principal (``card:<access id>``).

        ``purpose`` is the kind of use and ``about`` the one thing it was allowed for (this terminal, this project).
        Both are the application's words: each member gets them at its join and the owner again with every check, and
        the owner serves nothing else on this link. Both members are current now. ``link_owner_absent`` and
        ``link_peer_absent`` say that a Card has no live registration in this scope.

        ``scoped_page``: the page joins only from a connection opened with this application's token for links
        (``allowed_transports=("data_bus.link",)``) that names this purpose, never from an ordinary one.
        """
        if not data_bus_links_enabled():
            raise DataBusLinkError("link_disabled")
        if (not _text(purpose, limit=64) or (about and not _text(about, limit=512))
                or bool(peer_card) == (peer_page is not None) or owner == peer_card
                or type(scoped_page) is not bool or (scoped_page and peer_page is None)):
            raise DataBusLinkError("link_request_invalid")
        scope = dict(tenant=tenant, project=project, bundle_id=bundle_id)
        owner_route = await self._registered(OWNER, owner, **scope)
        peer_route = await self._registered(PEER, peer_card, **scope) if peer_card else None
        token = secrets.token_urlsafe(32) if peer_page is not None else ""
        link = DataBusLink(
            **scope, link_id=uuid.uuid4().hex, purpose=purpose, about=about, owner=owner_route, peer_card=peer_route,
            peer_page=peer_page, token_sha256=token_digest(token) if token else "", expires_at=0,
            scoped_page=scoped_page)
        expires_at = await self.require_authority(link)
        key = link_key(tenant, project, link.link_id)
        grant = {"schema": LINK_SCHEMA, "bundle_id": bundle_id, "purpose": purpose, "about": about,
                 "owner": owner_route.to_dict(), "peer_card": peer_route.to_dict() if peer_route else None,
                 "peer_page": asdict(peer_page) if peer_page is not None else None,
                 "token_sha256": link.token_sha256, **({"scoped_page": True} if scoped_page else {})}
        try:
            pipe = self.redis.pipeline(transaction=True)
            pipe.hset(key, mapping={"grant": json.dumps(grant, separators=(",", ":"), sort_keys=True),
                                    "expires_at": str(expires_at)})
            pipe.pexpire(key, max(1, (expires_at - int(time.time())) * 1000))
            await pipe.execute()
        except Exception:
            raise DataBusLinkError("link_store_unavailable") from None
        opened = await self.read(tenant=tenant, project=project, link_id=link.link_id)
        if opened is None:
            raise DataBusLinkError("link_store_unavailable")
        return DataBusLinkOpened(link=opened, page_token=token)

    async def renew(self, *, tenant: str, project: str, link_id: str) -> DataBusLink:
        """Keep a link for another ``LINK_TTL_SECONDS`` after the application's rule allowed it again."""
        if not data_bus_links_enabled():
            raise DataBusLinkError("link_disabled")
        link = await self.read(tenant=tenant, project=project, link_id=link_id)
        if link is None:
            raise DataBusLinkError("link_closed")
        expires_at = await self.require_authority(link)
        if not await self._keep(link, expires_at):
            raise DataBusLinkError("link_closed")
        current = await self.read(tenant=tenant, project=project, link_id=link_id)
        if current is None:
            raise DataBusLinkError("link_closed")
        return current

    async def renew_held(self, *, tenant: str, project: str, bundle_id: str, owner: str, link_ids: Sequence[str],
                         allowed: Callable[[DataBusLink], Awaitable[bool]], seconds: int, relay: Any = None,
                         ) -> tuple[DataBusLinkHeld, ...]:
        """Answer the owner for all links it holds, in one call, for example inside its regular report.

        ``owner`` is the Card that is signed in on this call; take it from the admitted message, never from what the
        message says. ``allowed`` is the application's own rule, applied again to every link. A link goes on for
        ``seconds``, at most ``MAX_HELD_SECONDS``, when the rule and both members' authority allow it now. A refused
        one ends here, and with ``relay`` both members are told. A link that is gone, or belongs to another owner or application, is
        ``link_closed``: the answer does not tell them apart.

        The owner may then go on without the server for that long. So a right that is taken away while the owner
        cannot be reached still works until its time is over, at most ``seconds`` after the owner asked.

        Name only links that are in use: each one named here stays, also when its other member is long gone.
        """
        if not data_bus_links_enabled():
            raise DataBusLinkError("link_disabled")
        ids = tuple(dict.fromkeys(link_ids))
        if type(seconds) is not int or not 0 < seconds <= MAX_HELD_SECONDS:
            raise DataBusLinkError("link_request_invalid")
        if len(ids) > MAX_HELD_LINKS or not all(_text(value) for value in (tenant, project, bundle_id, owner, *ids)):
            raise DataBusLinkError("link_request_invalid")
        if not ids:
            return ()
        try:
            pipe = self.redis.pipeline(transaction=False)
            for link_id in ids:
                pipe.hgetall(link_key(tenant, project, link_id))
            stored = await pipe.execute()
        except Exception:
            raise DataBusLinkError("link_store_unavailable") from None
        once = DataBusLinkRegistry(self.redis, live_registry=_ReadOnce(self.live), session_manager=self.session_manager)

        async def answer(link_id: str, raw: Any) -> DataBusLinkHeld:
            try:
                link = self._stored_link(tenant, project, link_id, raw)
                if link is None or link.bundle_id != bundle_id or link.owner.principal != owner:
                    return DataBusLinkHeld(link_id, 0, "link_closed")
                try:
                    if await allowed(link) is not True:
                        raise DataBusLinkError("link_not_allowed")
                    expires_at = await once.require_authority(link, seconds=seconds)
                except DataBusLinkError as exc:
                    if not exc.unavailable:
                        try:
                            await self.close(tenant=tenant, project=project, link_id=link_id, code=exc.code,
                                             relay=relay)
                        except Exception:  # noqa: BLE001 - the owner has to hear the refusal, not that closing failed
                            pass
                    raise
                left = expires_at - int(time.time())
                if left <= 0 or not await self._keep(link, expires_at):
                    return DataBusLinkHeld(link_id, 0, "link_closed")
                return DataBusLinkHeld(link_id, left)
            except DataBusLinkError as exc:
                return DataBusLinkHeld(link_id, 0, exc.code)
            except Exception:  # noqa: BLE001 - one link without an answer must not cost the others theirs
                return DataBusLinkHeld(link_id, 0, "link_rule_unavailable")

        return tuple(await asyncio.gather(*(answer(link_id, raw) for link_id, raw in zip(ids, stored))))

    async def _keep(self, link: DataBusLink, expires_at: int) -> bool:
        try:
            return await self.redis.eval(
                _RENEW, 1, link_key(link.tenant, link.project, link.link_id), str(expires_at),
                str(max(1, (expires_at - int(time.time())) * 1000))) == 1
        except Exception:
            raise DataBusLinkError("link_store_unavailable") from None

    async def close(self, *, tenant: str, project: str, link_id: str, code: str = "link_closed",
                    relay: Any = None) -> bool:
        """End a link. With ``relay`` (a ``ChatRelayCommunicator``) both members are told at once.

        Without one, or when that message is lost, the owner learns it from its next check and the peer from its
        next message.
        """
        link = await self.read(tenant=tenant, project=project, link_id=link_id)
        try:
            removed = bool(await self.redis.delete(link_key(tenant, project, link_id)))
        except Exception:
            raise DataBusLinkError("link_store_unavailable") from None
        if link is not None and removed and relay is not None:
            for role in (OWNER, PEER):
                await publish_to_member(relay, link, role, LINK_CLOSED_EVENT, {"code": code}, close=True)
        return removed

    # ---------- what ingress reads and writes ----------

    async def read(self, *, tenant: str, project: str, link_id: str) -> DataBusLink | None:
        if not all(_text(value) for value in (tenant, project, link_id)):
            raise DataBusLinkError("link_request_invalid")
        try:
            raw = await self.redis.hgetall(link_key(tenant, project, link_id))
        except Exception:
            raise DataBusLinkError("link_store_unavailable") from None
        return self._stored_link(tenant, project, link_id, raw)

    @staticmethod
    def _stored_link(tenant: str, project: str, link_id: str, raw: Any) -> DataBusLink | None:
        fields = {_decoded(name): _decoded(value) for name, value in (raw or {}).items()}
        if "grant" not in fields:
            return None
        try:
            grant = json.loads(fields["grant"])
            if grant["schema"] != LINK_SCHEMA:
                raise ValueError
            link = DataBusLink(
                tenant=tenant, project=project, bundle_id=grant["bundle_id"], link_id=link_id,
                purpose=grant["purpose"], about=grant["about"], owner=DataBusExactRoute.from_mapping(grant["owner"]),
                peer_card=DataBusExactRoute.from_mapping(grant["peer_card"]) if grant["peer_card"] else None,
                peer_page=DataBusRoomPage(**grant["peer_page"]) if grant["peer_page"] else None,
                token_sha256=grant["token_sha256"], expires_at=int(fields["expires_at"]),
                scoped_page=grant.get("scoped_page") is True,
                **{f"{role}_socket": DataBusLinkSocket(**json.loads(fields[role]))
                   for role in (OWNER, PEER) if role in fields})
        except (DataBusExactRouteError, DataBusRoomError, KeyError, TypeError, ValueError):
            raise DataBusLinkError("link_grant_invalid") from None
        return link if link.expires_at > int(time.time()) else None

    async def bind(self, link: DataBusLink, role: str, socket: DataBusLinkSocket) -> None:
        """This member's messages go to this socket from now on; a socket it joined from before holds nothing."""
        try:
            bound = await self.redis.eval(_JOIN, 1, link_key(link.tenant, link.project, link.link_id), role,
                                          _socket_field(socket))
        except Exception:
            raise DataBusLinkError("link_store_unavailable") from None
        if bound != 1:
            raise DataBusLinkError("link_closed")

    async def leave(self, *, tenant: str, project: str, link_id: str, role: str, socket: DataBusLinkSocket) -> None:
        """This socket is gone: nothing is sent to it. A socket the member joined from since is left alone."""
        try:
            await self.redis.eval(_LEAVE, 1, link_key(tenant, project, link_id), role, _socket_field(socket))
        except Exception:
            raise DataBusLinkError("link_store_unavailable") from None

    async def require_authority(self, link: DataBusLink, *, seconds: int = 0) -> int:
        """Both members' authority, read now; returns until when the link may live at most.

        At most is ``seconds`` from now, ``LINK_TTL_SECONDS`` when it is not given.

        Raises the first refusal. ``..._unavailable`` means that an authority did not answer.
        """
        caps = [int(time.time()) + (seconds or LINK_TTL_SECONDS)]
        for role in (OWNER, PEER):
            route = link.card(role)
            if route is not None:
                caps.append(await self._require_card(role, route, link.socket(role)))
        if link.peer_page is not None and self.session_manager is not None:
            try:
                page_expiry = await require_current_page_session(
                    gateway_session_manager=self.session_manager, tenant=link.tenant, project=link.project,
                    page=link.peer_page)
            except DataBusRoomError as exc:
                raise DataBusLinkError(f"link_{exc.code.removeprefix('room_')}") from None
            if page_expiry:
                caps.append(page_expiry)
        return min(caps)

    async def _require_card(self, role: str, route: DataBusExactRoute, joined: DataBusLinkSocket | None) -> int:
        try:
            try:
                return await self._card_now(route, joined)
            except DataBusExactRouteError as exc:
                if exc.code not in _SETTLING:
                    raise
            await asyncio.sleep(_SETTLE_SECONDS)
            return await self._card_now(route, joined)
        except DataBusExactRouteError as exc:
            code = "credential_unavailable" if exc.code in _SETTLING else exc.code
            raise DataBusLinkError(f"link_{role}_{code}") from None

    async def _card_now(self, route: DataBusExactRoute, joined: DataBusLinkSocket | None) -> int:
        """The Card is live now, with the credential it uses now.

        The socket this member joined from is judged by its own registration, whose credential may have been renewed
        in place since. While that socket is gone, the Card's newest registration speaks for it, and without any the
        credential the link was opened with.
        """
        routes = await self.live.exact_routes(
            tenant=route.tenant, project=route.project, bundle_id=route.bundle_id, principal=route.principal)
        current = next((item for item in routes if joined is not None and item.socket_id == joined.socket_id),
                       routes[0] if routes else route)
        await self.live.validate_room_card_authority(current)
        return current.expires_at

    async def _registered(self, role: str, principal: str, **scope: str) -> DataBusExactRoute:
        if not _text(principal):
            raise DataBusLinkError("link_request_invalid")
        try:
            routes = await self.live.exact_routes(principal=principal, **scope)
        except DataBusExactRouteError as exc:
            raise DataBusLinkError(f"link_{role}_{exc.code}") from None
        if not routes:
            raise DataBusLinkError(f"link_{role}_absent")
        return routes[0]


async def publish_to_member(relay: Any, link: DataBusLink, role: str, event: str, data: Mapping[str, Any], *,
                            close: bool = False) -> int:
    """One guarded envelope to the socket this member joined from; returns how many replicas received it."""
    target = link.socket(role)
    if target is None:
        return 0
    envelope = {
        "link_binding": {"tenant": link.tenant, "project": link.project, "link_id": link.link_id, "to": role,
                         "target_sid": target.socket_id, **({"close": True} if close else {})},
        "session_id": target.session_id, "target_sid": target.socket_id, "event": event,
        "data": {"link_id": link.link_id, **data},
    }
    return await relay.publish_guarded(session_id=target.session_id, tenant=link.tenant, project=link.project,
                                       message=envelope)
