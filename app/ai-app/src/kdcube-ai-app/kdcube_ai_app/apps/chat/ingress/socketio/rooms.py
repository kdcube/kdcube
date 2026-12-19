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

Owner-browser joins advertise peer readiness. A Card's first authorized send
marks its current binding ready and signals waiting members. A browser that
joins later learns the current ready epoch in its join response.

Each send reads the grant (so a closed room stops at once) and caps size and
rate. A page's send reads its authority every time, because what it sends acts
on the Card's machine: the Card's and the person's sign-in. A Card's send
re-reads its own at least every ``ROOM_AUTHORITY_RECHECK_SECONDS``. The holding replica of the receiver checks
its local membership, and re-reads that member's authority on the same bound,
before emitting to that one socket. Nothing is stored and no payload is logged.
With ``data_bus_room_timing_enabled`` on, a send and a delivery each log at most
one timing line per room every ``ROOM_TIMING_SAMPLE_SECONDS`` (ids, the result
code and where the time went).

One socket may be a member of several rooms (up to ``MAX_ROOMS_PER_SOCKET``): a
page with two live terminals, or one Card socket serving several, joins each
room on the same connection. Membership, closing and final delivery are per
socket and room id, so joining one room never ends another.

A grant names the Card, not one of its sockets. The Card's own join binds the
socket it joins from (one compare-and-set on the grant, ``card_epoch`` one
higher); a later join of the same Card from a new socket moves the binding, and
the socket bound before can no longer send. A member whose socket's
registration ended (a reconnect, an ended lease) leaves locally, and a page
whose Card is between sockets is told ``room_peer_absent``: neither ends the
room, so the Card can join again. A refused or failed Card authority still ends
it for both members.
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
    ROOM_AUTHORITY_RECHECK_SECONDS, ROOM_CLOSED_EVENT, ROOM_MESSAGE_EVENT, ROOM_MESSAGE_MAX_BYTES, ROOM_PEER_READY_EVENT,
    ROOM_RATE_BURST, ROOM_RATE_PER_SECOND, DataBusRoomError, DataBusRoomGrant, DataBusRoomPage, DataBusRoomRegistry,
    data_bus_rooms_enabled, page_socket_key, require_current_page_session,
)

LOGGER = logging.getLogger("kdcube.data_bus.rooms")
PAGE_SOCKET_TTL_MS = 3600 * 1000
_MAX_PENDING_PER_SOCKET = 256
MAX_ROOMS_PER_SOCKET = 32
# How long a send or delivery of a socket waits for its in-place credential renewal to finish.
RENEWAL_WAIT_SECONDS = 2.0
# The member's registration ended (a reconnect, an ended lease): the room stays for the Card's next join.
_REGISTRATION_GONE = frozenset({"room_card_exact_registration_mismatch", "room_card_exact_transport_lease_expired"})
# An authority or store that did not answer: nothing ends, the member may try again.
_UNAVAILABLE = frozenset({"room_card_exact_route_store_unavailable", "room_card_exact_card_authority_unavailable",
                          "room_page_authority_unavailable"})
"""The most rooms one socket may be a member of at once; a join beyond it is refused with ``room_limit``."""
# At most one timing line per room and side (send, deliver) per this many seconds, when timing is on.
ROOM_TIMING_SAMPLE_SECONDS = 10.0
# The envelope key carrying the sender's publish time (epoch seconds) when timing is on; never part of ``data``.
_SENT_AT = "room_sent_at"
# Set on a queued delivery by ``submit`` (epoch seconds) and when ``_deliver`` emits it; internal only.
_RECEIVED_AT, _EMITTED = "_room_received_at", "_room_emitted"


def data_bus_room_timing_enabled() -> bool:
    """Descriptor-only switch for the sampled room timing lines; false when absent."""
    from kdcube_ai_app.apps.chat.sdk.config import get_settings

    return get_settings().PLATFORM.SERVICE.DATA_BUS_ROOM_TIMING_ENABLED is True
# How often the event-loop lag probe wakes; its overshoot is the loop's current lag.
LOOP_LAG_PROBE_SECONDS = 1.0


@dataclass(slots=True)
class _SendTiming:
    """Where one room message's time in ``send()`` went, in seconds; ids and timings only, never its data."""

    started: float
    room_id: str = ""
    role: str = ""
    renewal: float = 0.0
    recheck: float = 0.0
    redis: float = 0.0
    publish: float = 0.0
    stamp: bool = False


class _LoopLagProbe:
    """A cheap periodic probe of the running event loop's lag.

    Time spent before ``send()`` starts (frame decode, queueing behind other work on a busy loop) is not visible
    from inside it; the probe's last overshoot past its sleep is the loop's current lag.
    """

    def __init__(self, interval: float = LOOP_LAG_PROBE_SECONDS) -> None:
        self.interval = interval
        self.lag_ms = 0.0
        self._task: asyncio.Task | None = None

    def ensure_started(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._task is not None and not self._task.done() and self._task.get_loop() is loop:
            return
        self._task = loop.create_task(self._run())

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            expected = loop.time() + self.interval
            await asyncio.sleep(self.interval)
            self.lag_ms = max(0.0, (loop.time() - expected) * 1000.0)

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None


@dataclass(slots=True)
class RoomMember:
    tenant: str
    project: str
    room_id: str
    generation: int
    role: str
    expires_at: int
    checked_at: float
    card_epoch: int = 0
    owner_clients: bool = False
    owner_client_id: str = ""
    owner_client_generation: str = ""
    owner_peer_epoch: bool = False
    owner_page: DataBusRoomPage | None = None
    owner_client_expires_at: int = 0
    owner_client_checked_at: float = 0.0
    owner_snapshot: int | None = None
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
                 allowed_origins: tuple[str, ...] | None = None, live_registry: Any = None,
                 timing_sample_seconds: float = ROOM_TIMING_SAMPLE_SECONDS,
                 timing_enabled: bool | None = None) -> None:
        self.handler = handler
        self._live_registry = live_registry
        self.recheck_seconds = recheck_seconds
        self.rate_per_second, self.burst = rate_per_second, burst
        self._allowed_origins = allowed_origins
        # socket id -> room id -> its membership: one socket may be in several rooms
        self.members: dict[str, dict[str, RoomMember]] = {}
        self._queues: dict[str, deque] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        # socket id -> set while an in-place credential renewal of that socket runs
        self._renewing: dict[str, asyncio.Event] = {}
        # (side, room id) -> monotonic time of its last timing line; pruned when no socket here holds the room
        self.timing_sample_seconds = timing_sample_seconds
        self._timing_enabled = timing_enabled
        self._timing_logged: dict[tuple[str, str], float] = {}
        self._loop_lag = _LoopLagProbe()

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

    # ---------- in-place credential renewal ----------

    def begin_renewal(self, sid: str) -> None:
        """Hold this socket's sends and deliveries while its registration and room bindings move together."""
        self._renewing.setdefault(sid, asyncio.Event())

    def end_renewal(self, sid: str) -> None:
        event = self._renewing.pop(sid, None)
        if event is not None:
            event.set()

    async def _await_renewal(self, sid: str) -> None:
        """A send or delivery of a socket being renewed waits for the switch, never longer than the bound."""
        event = self._renewing.get(sid)
        if event is None:
            return
        try:
            await asyncio.wait_for(event.wait(), timeout=RENEWAL_WAIT_SECONDS)
        except asyncio.TimeoutError:
            LOGGER.warning("Data Bus room renewal wait exceeded reason=room_renewal_slow")

    async def credential_renewed(self, sid: str, *, previous: Any, route: Any) -> int:
        """Re-bind every room this socket holds as the Card to the same registration's renewed route.

        Membership, generation, ``card_epoch`` and the senders' sequence stay. A
        room the socket no longer holds is left as it is; a closed room is left
        here. Returns how many bindings moved.
        """
        moved = 0
        for room_id, member in tuple(self.members.get(sid, {}).items()):
            if member.role != "card":
                continue
            registry = self._registry()
            try:
                grant = await registry.read(tenant=member.tenant, project=member.project, room_id=room_id)
                if grant is None or grant.generation != member.generation:
                    await self._close_local(sid, room_id, "room_closed")
                    continue
                if grant.card_epoch != member.card_epoch or grant.card.socket_id != sid:
                    continue
                await registry.rebind_renewed_card(grant=grant, previous=previous, route=route)
            except DataBusRoomError as exc:
                LOGGER.warning("Data Bus room renewal rebind refused reason=%s", exc.code)
                continue
            except Exception:
                LOGGER.warning("Data Bus room renewal rebind unavailable")
                continue
            member.checked_at = time.monotonic()
            moved += 1
        return moved

    async def _check_member(self, socket_id: str, member: RoomMember, grant: DataBusRoomGrant) -> None:
        """The room's authority, fresh: the Card's (its registration, session and authority) on either member's
        check, since a revoked Card ends the room for both; for a page member also the person's sign-in."""
        try:
            live = self._registry().live
            if member.role == "page":
                await live.validate_room_card_authority(grant.card)
            else:
                await live.validate_exact(grant.card, tenant=grant.tenant, project=grant.project,
                                          bundle_id=grant.bundle_id, principal=grant.card.principal)
        except DataBusExactRouteError as exc:
            raise DataBusRoomError(f"room_card_{exc.code}") from None
        if member.role == "page":
            await require_current_page_session(gateway_session_manager=self._session_manager(),
                                               tenant=grant.tenant, project=grant.project,
                                               page=member.owner_page or grant.page)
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
        self._prune_timing(room_id)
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
            if role == "card":
                grant = await self._bind_card(sid=sid, socket_session=socket_session, grant=grant)
            member = RoomMember(tenant=tenant, project=project, room_id=room_id, generation=grant.generation,
                                role=role, expires_at=grant.expires_at, checked_at=0.0,
                                card_epoch=grant.card_epoch, owner_clients=grant.owner_clients)
            if role == "page" and grant.owner_clients:
                client_id = data.get("member_id")
                if not isinstance(client_id, str) or not client_id:
                    return _refuse("room_member_mismatch")
                record = (await self._registry().read_owner_clients(grant))["members"].get(client_id)
                if record is None:
                    return _refuse("room_member_mismatch")
                member.owner_page = DataBusRoomPage(**record["page"])
                user_session = socket_session.get("user_session") or {}
                if (user_session.get("session_id") != member.owner_page.session_id
                        or str(user_session.get("user_id") or "") != member.owner_page.user_id):
                    return _refuse("room_member_mismatch")
                await self._check_member(sid, member, grant)
                record = await self._registry().bind_owner_client(
                    grant, member_id=client_id, token=data.get("token"), sid=sid, page=member.owner_page,
                    relay=self.handler._comm, peer_epoch=data.get("peer_epoch") is True,
                )
                member.owner_client_id = client_id
                member.owner_client_generation = record["generation"]
                member.owner_peer_epoch = record.get("peer_epoch") is True
                member.owner_client_expires_at = record["expires_at"]
                member.owner_client_checked_at = time.monotonic()
                incumbent = self.member(sid, room_id)
                if (incumbent is not None
                        and incumbent.owner_client_generation == member.owner_client_generation):
                    member.owner_snapshot = incumbent.owner_snapshot
            else:
                await self._check_member(sid, member, grant)
            if role == "page" and not grant.owner_clients:
                # Where the Card's messages go: this socket, for the room's life at most.
                await self.redis.set(page_socket_key(tenant, project, room_id), sid, px=PAGE_SOCKET_TTL_MS)
        except DataBusRoomError as exc:
            return _refuse(exc.code)
        except Exception:
            return _refuse("room_unavailable")
        self.members.setdefault(sid, {})[room_id] = member
        ready = {}
        if member.owner_client_id:
            ready = {"peer_readiness": True}
            if member.owner_peer_epoch:
                ready["peer_epoch"] = True
            # Install locally first. A concurrent Card send can now find this member, or this read sees its marker.
            try:
                registry = self._registry()
                current = await registry.read(tenant=tenant, project=project, room_id=room_id)
                if (current is not None and current.generation == member.generation and current.card_ready
                        and await registry.live.exact_registered(current.card)):
                    ready["card_ready_epoch"] = current.card_epoch
            except Exception:
                LOGGER.warning("Data Bus room peer readiness unavailable at join")
        return {"ok": True, "room_id": room_id, "role": role, "generation": grant.generation,
                "expires_at": grant.expires_at, **ready,
                **({"member_id": member.owner_client_id, "member_generation": member.owner_client_generation}
                   if member.owner_client_id else {})}

    def _role(self, *, sid: str, socket_session: Mapping[str, Any], grant: DataBusRoomGrant,
              data: Mapping[str, Any]) -> str:
        scope = socket_session.get("data_bus_scope")
        user_session = socket_session.get("user_session") or {}
        if isinstance(scope, Mapping):
            # A Card member: a delegated-Card socket of this app; _bind_card checks it is the grant's Card.
            if (scope.get("credential_kind") != "delegated_card"
                    or not socket_session.get("data_bus_registration_id")
                    or not user_session.get("session_id")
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
        if grant.owner_clients:
            return "page"  # Membership and token are bound by the caller before admission.
        if not grant.token_matches(data.get("token")):
            raise DataBusRoomError("room_token_invalid")
        if (user_session.get("session_id") != grant.page.session_id
                or str(user_session.get("user_id") or "") != grant.page.user_id):
            raise DataBusRoomError("room_member_mismatch")
        return "page"

    async def _bind_card(self, *, sid: str, socket_session: Mapping[str, Any],
                         grant: DataBusRoomGrant) -> DataBusRoomGrant:
        """This socket's own live registration, read from what ingress recorded at connect, binds the room.

        The registration must belong to the grant's Card (its principal's lease index, the record's principal and
        access id): any other Card or credential is ``room_member_mismatch``. Its authority is checked now.
        """
        user_session = socket_session.get("user_session") or {}
        try:
            route = await self._registry().live.exact_route(
                tenant=grant.tenant, project=grant.project, bundle_id=grant.bundle_id,
                principal=grant.card.principal, session_id=str(user_session.get("session_id") or ""),
                socket_id=sid, registration_id=str(socket_session.get("data_bus_registration_id") or ""))
        except DataBusExactRouteError as exc:
            if exc.code in {"exact_registration_mismatch", "exact_credential_binding_missing",
                            "exact_route_principal_mismatch", "exact_route_scope_mismatch"}:
                raise DataBusRoomError("room_member_mismatch") from None
            raise DataBusRoomError(f"room_card_{exc.code}") from None
        return await self._registry().bind_card(grant=grant, route=route)

    async def _member_failed(self, sid: str, member: RoomMember, code: str) -> str:
        """What a failed authority check of a member ends; returns the code the member is told."""
        if code in _UNAVAILABLE or code in {"room_snapshot_required", "room_snapshot_stale", "room_members_changed"}:
            return code
        if code in _REGISTRATION_GONE:
            if member.role == "card":
                await self._close_local(sid, member.room_id, code)
                return code
            return "room_peer_absent"
        if code.startswith("room_page_") and member.owner_client_id:
            await self._close_local(sid, member.room_id, code)
        elif code.startswith("room_card_") or code.startswith("room_page_"):
            await self._close_room(sid, member, code)
        else:
            await self._close_local(sid, member.room_id, code)
        return code

    # ---------- send ----------

    async def send(self, *, sid: str, data: Any) -> dict[str, Any]:
        """Forward one room message. With room timing on, it stamps the envelope with its publish time and logs at
        most one send timing line per room per ``timing_sample_seconds``."""
        timing = _SendTiming(started=time.monotonic(), stamp=self.timing_enabled())
        if timing.stamp:
            self._loop_lag.ensure_started()
        result = await self._send(sid=sid, data=data, timing=timing)
        if timing.stamp:
            self._log_send_timing(timing, result)
        return result

    def timing_enabled(self) -> bool:
        if self._timing_enabled is not None:
            return self._timing_enabled
        return data_bus_room_timing_enabled()

    def _room_held(self, room_id: str) -> bool:
        return any(room_id in rooms for rooms in self.members.values())

    def _prune_timing(self, room_id: str) -> None:
        if not self._room_held(room_id):
            for side in ("send", "deliver"):
                self._timing_logged.pop((side, room_id), None)

    def _timing_due(self, side: str, room_id: str) -> bool:
        """The per-room, per-side sampler: true at most once per ``timing_sample_seconds``."""
        now = time.monotonic()
        last = self._timing_logged.get((side, room_id))
        if last is not None and now - last < self.timing_sample_seconds:
            return False
        if self._room_held(room_id):
            self._timing_logged[(side, room_id)] = now
        else:
            self._timing_logged.pop((side, room_id), None)
        return True

    def _log_send_timing(self, timing: _SendTiming, result: Mapping[str, Any]) -> None:
        """Where one send's time went. Only ids, the result code and timings are logged."""
        if not timing.room_id:
            return  # not a member of a room here: nothing to attribute, and no client-chosen key is kept
        if not self._timing_due("send", timing.room_id):
            return
        send = time.monotonic() - timing.started - timing.renewal
        LOGGER.info(
            "Data Bus room send timing room_id=%s from=%s result=%s send_ms=%.1f renewal_wait_ms=%.1f "
            "recheck_ms=%.1f redis_ms=%.1f publish_ms=%.1f loop_lag_ms=%.1f",
            timing.room_id, timing.role, "ok" if result.get("ok") else result.get("error", "room_unavailable"),
            send * 1000.0, timing.renewal * 1000.0, timing.recheck * 1000.0,
            timing.redis * 1000.0, timing.publish * 1000.0, self._loop_lag.lag_ms,
        )

    def _log_deliver_timing(self, sid: str, message: Mapping[str, Any], started: float, deliver: float,
                            result: str) -> None:
        """Where one delivery's time went on the receiving ingress: the Pub/Sub hop (sender's stamp to this
        replica's ``submit``, one host clock on a single-host runtime), the per-socket queue, and ``_deliver``."""
        binding = message.get("room_binding") or {}
        room_id = binding.get("room_id")
        member = self.member(sid, room_id)
        role = member.role if member is not None else binding.get("to_role")
        if not isinstance(room_id, str) or role not in ("page", "card"):
            return
        if not self._timing_due("deliver", room_id):
            return
        sent_at, received_at = message.get(_SENT_AT), message.get(_RECEIVED_AT)
        pubsub = (received_at - sent_at) if isinstance(sent_at, (int, float)) and isinstance(
            received_at, (int, float)) else float("nan")
        queue = (started - received_at) if isinstance(received_at, (int, float)) else float("nan")
        LOGGER.info(
            "Data Bus room deliver timing room_id=%s to=%s result=%s pubsub_ms=%.1f queue_ms=%.1f deliver_ms=%.1f "
            "loop_lag_ms=%.1f",
            room_id, role, result, pubsub * 1000.0, queue * 1000.0, deliver * 1000.0, self._loop_lag.lag_ms,
        )

    def _send_check_due(self, member: RoomMember) -> bool:
        """A page's message acts on the Card's machine, so its authority (the Card's and the person's sign-in) is
        read for each one. The Card's own output is checked on the amortized bound."""
        return member.role == "page" or time.monotonic() - member.checked_at >= self.recheck_seconds

    async def _send(self, *, sid: str, data: Any, timing: _SendTiming) -> dict[str, Any]:
        t0 = time.monotonic()
        await self._await_renewal(sid)
        timing.renewal += time.monotonic() - t0
        member = self.member(sid, data.get("room_id")) if isinstance(data, Mapping) else None
        if member is None:
            return _refuse("room_not_joined")
        timing.room_id, timing.role = member.room_id, member.role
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
            registry = self._registry()
            location = dict(tenant=member.tenant, project=member.project, room_id=member.room_id)
            t0 = time.monotonic()
            if member.owner_clients:
                grant, clients = await registry.read_owner_room(**location)
            else:
                grant, clients = await registry.read(**location), None
            timing.redis += time.monotonic() - t0
            if grant is None or grant.generation != member.generation:
                await self._close_local(sid, member.room_id, "room_closed")
                return _refuse("room_closed")
            if member.role == "card" and (grant.card_epoch != member.card_epoch or grant.card.socket_id != sid):
                # The Card joined again from another socket: this one no longer holds the room.
                await self._close_local(sid, member.room_id, "room_member_moved")
                return _refuse("room_member_moved")
            member.expires_at = grant.expires_at
            if clients is not None:
                if self._send_check_due(member):
                    t0 = time.monotonic()
                    try:
                        await self._check_member(sid, member, grant)
                    finally:
                        timing.recheck += time.monotonic() - t0
                # An owner room's delivery step (its client-state update and publishes) counts as publish_ms.
                t0 = time.monotonic()
                try:
                    return await self._send_owner_room(sid, member, grant, clients, data, json.loads(body),
                                                       stamp=timing.stamp)
                finally:
                    timing.publish += time.monotonic() - t0
            if member.role == "page" and grant.card_epoch > 0:
                t0 = time.monotonic()
                registered = await self._registry().live.exact_registered(grant.card)
                timing.redis += time.monotonic() - t0
                if not registered:
                    # The relay's socket is gone (its ingress restarted, or it disconnected): the page is told,
                    # never answered ok for a message nobody holds. The room stays until the app closes or
                    # re-grants it.
                    return _refuse("room_peer_absent")
            if self._send_check_due(member):
                t0 = time.monotonic()
                try:
                    await self._check_member(sid, member, grant)
                finally:
                    timing.recheck += time.monotonic() - t0
            if member.role == "page" and grant.card_epoch == 0:
                return _refuse("room_peer_absent")  # the Card has not joined yet: nothing to send to
            if member.role == "page":
                to_role, session_id, target_sid = "card", grant.card.session_id, grant.card.socket_id
            else:
                to_role, session_id = "page", grant.page.session_id
                t0 = time.monotonic()
                raw = await self.redis.get(page_socket_key(member.tenant, member.project, member.room_id))
                timing.redis += time.monotonic() - t0
                target_sid = raw.decode() if isinstance(raw, bytes) else raw
                if not target_sid:
                    return _refuse("room_peer_absent")
            envelope = {
                "room_binding": {"tenant": member.tenant, "project": member.project, "room_id": member.room_id,
                                 "generation": member.generation, "to_role": to_role, "target_sid": target_sid,
                                 "card_epoch": grant.card_epoch},
                "session_id": session_id, "target_sid": target_sid, "event": ROOM_MESSAGE_EVENT,
                "data": {"room_id": member.room_id, "generation": member.generation, "from": member.role, "n": n,
                         "data": json.loads(body)},
            }
            t0 = time.monotonic()
            if timing.stamp:
                envelope[_SENT_AT] = time.time()
            receivers = await self.handler._comm.publish_guarded(
                session_id=session_id, tenant=member.tenant, project=member.project, message=envelope)
            timing.publish += time.monotonic() - t0
        except DataBusRoomError as exc:
            return _refuse(await self._member_failed(sid, member, exc.code))
        except Exception:
            return _refuse("room_unavailable")
        if not receivers:
            return _refuse("room_peer_absent")
        return {"ok": True}

    @staticmethod
    def _current_owner_client(state: Mapping[str, Any], member_id: str, generation: str,
                              sid: str | None = None) -> dict[str, Any] | None:
        record = state["members"].get(member_id)
        if (state["closing"] or record is None or record["generation"] != generation
                or record["expires_at"] <= int(time.time()) or (sid is not None and record["sid"] != sid)):
            return None
        return record

    @staticmethod
    def _owner_ready(record: Mapping[str, Any], grant: DataBusRoomGrant) -> bool:
        return record["ready"] and (
            not record.get("peer_epoch") or record.get("snapshot_card_epoch") == grant.card_epoch
        )

    async def _send_owner_room(self, sid: str, member: RoomMember, grant: DataBusRoomGrant,
                               state: Mapping[str, Any], data: Mapping[str, Any], body: Any,
                               *, stamp: bool = False) -> dict[str, Any]:
        registry = self._registry()
        if state["closing"]:
            return _refuse("room_closed")
        n = data.get("n")
        targets = []
        if member.role == "page":
            record = self._current_owner_client(state, member.owner_client_id, member.owner_client_generation, sid)
            if record is None:
                return _refuse("room_member_moved")
            control = data.get("owner_client_control")
            peer_epoch = record.get("peer_epoch") is True
            if (control in ("snapshot_request", "ready") and (peer_epoch or "card_epoch" in data)
                    or control is None and peer_epoch):
                if data.get("member_generation") != member.owner_client_generation:
                    return _refuse("room_member_moved")
                epoch = data.get("card_epoch")
                if type(epoch) is not int or epoch != grant.card_epoch or not grant.card_ready:
                    return _refuse("room_peer_absent")
                if control == "ready" and not await registry.live.exact_registered(grant.card):
                    return _refuse("room_peer_absent")
            if control == "ready" and n is not None:
                await registry.update_owner_client(
                    grant, member_id=member.owner_client_id, generation=member.owner_client_generation,
                    snapshot=n, ready=True,
                )
                return {"ok": True}
            if control == "leave":
                closing = await registry.remove_owner_client(
                    grant=grant, member_id=member.owner_client_id, generation=member.owner_client_generation,
                    relay=self.handler._comm,
                )
                if closing:
                    await self._close_room(sid, member, "room_closed")
                else:
                    await self._close_local(sid, member.room_id, "room_member_left")
                return {"ok": True}
            if control == "renew":
                expires = await require_current_page_session(
                    gateway_session_manager=self._session_manager(), tenant=grant.tenant,
                    project=grant.project, page=member.owner_page,
                )
                await registry.update_owner_client(
                    grant, member_id=member.owner_client_id, generation=member.owner_client_generation,
                    expires_at=min(int(time.time()) + registry.ttl_seconds, expires or 2**62),
                )
                return {"ok": True}
            if control not in (None, "snapshot_request"):
                return _refuse("room_request_invalid")
            if control is None and not self._owner_ready(record, grant):
                return _refuse("room_snapshot_required")
            if grant.card_epoch == 0 or not await registry.live.exact_registered(grant.card):
                return _refuse("room_peer_absent")
            targets.append(("card", grant.card.session_id, grant.card.socket_id,
                            member.owner_client_id, member.owner_client_generation))
        else:
            snapshot_member = data.get("snapshot_member")
            snapshot_generation = data.get("snapshot_generation")
            if (n is None or (snapshot_member is not None
                    and (not isinstance(snapshot_member, str) or not isinstance(snapshot_generation, str)))):
                return _refuse("room_request_invalid")
            if snapshot_member is not None:
                record = self._current_owner_client(state, snapshot_member, snapshot_generation)
                if record is None or not record["sid"]:
                    return _refuse("room_member_moved")
                await registry.update_owner_client(
                    grant, member_id=snapshot_member, generation=snapshot_generation, snapshot=n,
                )
                targets.append(("page", record["page"]["session_id"], record["sid"],
                                snapshot_member, snapshot_generation))
            else:
                targets.extend(
                    ("page", record["page"]["session_id"], record["sid"], client_id, record["generation"])
                    for client_id, record in state["members"].items()
                    if record["sid"] and record["expires_at"] > int(time.time())
                )
            if not grant.card_ready:
                await self._signal_owner_card_ready(sid, member, grant)
        delivered = False
        for role, session_id, target_sid, client_id, client_generation in targets:
            envelope = {
                "room_binding": {"tenant": member.tenant, "project": member.project, "room_id": member.room_id,
                                 "generation": member.generation, "to_role": role, "target_sid": target_sid,
                                 "card_epoch": grant.card_epoch, "owner_client_id": client_id,
                                 "owner_client_generation": client_generation,
                                 "snapshot": member.role == "card" and data.get("snapshot_member") is not None,
                                 "snapshot_request": member.role == "page"
                                 and data.get("owner_client_control") == "snapshot_request"},
                "session_id": session_id, "target_sid": target_sid, "event": ROOM_MESSAGE_EVENT,
                "data": {"room_id": member.room_id, "generation": member.generation, "from": member.role, "n": n,
                         "data": body, "member_id": client_id, "member_generation": client_generation,
                         "card_epoch": grant.card_epoch,
                         **({"owner_client_control": "snapshot_request"}
                            if member.role == "page" and data.get("owner_client_control") == "snapshot_request" else {}),
                         **({"snapshot": True}
                            if member.role == "card" and data.get("snapshot_member") is not None else {})},
            }
            if stamp:
                envelope[_SENT_AT] = time.time()
            receivers = await self.handler._comm.publish_guarded(
                session_id=session_id, tenant=member.tenant, project=member.project, message=envelope,
            )
            delivered = delivered or bool(receivers)
        return {"ok": True} if delivered else _refuse("room_peer_absent")

    async def _signal_owner_card_ready(self, sid: str, member: RoomMember, grant: DataBusRoomGrant) -> None:
        # A registered Card can be admitted before its application handles the join acknowledgment.
        # Its first valid send proves the application has progressed past that boundary.
        registry = self._registry()
        await self._check_member(sid, member, grant)
        if self.member(sid, member.room_id) is not member or not await registry.mark_owner_card_ready(grant):
            return
        state = await registry.read_owner_clients(grant)
        for client_id, record in state["members"].items():
            generation, target_sid = record["generation"], record["sid"]
            if (not target_sid or self._owner_ready(record, grant)
                    or self._current_owner_client(state, client_id, generation, target_sid) is None):
                continue
            session_id = record["page"]["session_id"]
            envelope = {
                "room_binding": {"tenant": member.tenant, "project": member.project, "room_id": member.room_id,
                                 "generation": member.generation, "to_role": "page", "target_sid": target_sid,
                                 "card_epoch": grant.card_epoch, "owner_client_id": client_id,
                                 "owner_client_generation": generation, "peer_ready": True},
                "session_id": session_id, "target_sid": target_sid, "event": ROOM_PEER_READY_EVENT,
                "data": {"room_id": member.room_id, "generation": member.generation, "card_epoch": grant.card_epoch,
                         "member_id": client_id, "member_generation": generation},
            }
            await self.handler._comm.publish_guarded(
                session_id=session_id, tenant=member.tenant, project=member.project, message=envelope,
            )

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
        queued = dict(message)
        queued.pop(_RECEIVED_AT, None)
        queued.pop(_EMITTED, None)
        if _SENT_AT in queued:
            queued[_RECEIVED_AT] = time.time()
        queue.append(queued)
        if sid not in self._tasks:
            self._tasks[sid] = asyncio.create_task(self._drain(sid, queue))
        return True

    async def _drain(self, sid: str, queue: deque) -> None:
        try:
            while queue:
                message = queue.popleft()
                timed = _SENT_AT in message and self.timing_enabled()
                if timed:
                    self._loop_lag.ensure_started()
                started, t0, result = time.time(), time.monotonic(), "dropped"
                ended: float | None = None
                try:
                    await self._deliver(sid, message)
                    ended = time.monotonic()
                    if message.get(_EMITTED):
                        result = "ok"
                except asyncio.CancelledError:
                    raise
                except DataBusRoomError as exc:
                    ended, result = time.monotonic(), exc.code
                    room_id = str((message.get("room_binding") or {}).get("room_id") or "")
                    member = self.member(sid, room_id)
                    if member is not None:
                        await self._member_failed(sid, member, exc.code)
                    else:
                        await self._close_local(sid, room_id, exc.code)
                except Exception:
                    ended, result = time.monotonic(), "room_delivery_unavailable"
                    LOGGER.warning("Data Bus room refused reason=room_delivery_unavailable")
                if timed:
                    self._log_deliver_timing(sid, message, started, (ended or time.monotonic()) - t0, result)
        finally:
            queue.clear()
            self._queues.pop(sid, None)
            self._tasks.pop(sid, None)

    async def _deliver(self, sid: str, message: Mapping[str, Any]) -> None:
        await self._await_renewal(sid)
        binding = message["room_binding"]
        member = self.member(sid, binding.get("room_id"))
        if (member is None or binding.get("room_id") != member.room_id
                or binding.get("generation") != member.generation or binding.get("to_role") != member.role
                or binding.get("tenant") != member.tenant or binding.get("project") != member.project
                or (member.role == "card" and binding.get("card_epoch", member.card_epoch) != member.card_epoch)):
            return
        if binding.get("close"):
            if binding.get("owner_client_id") and (
                binding.get("owner_client_id"), binding.get("owner_client_generation")
            ) != (member.owner_client_id, member.owner_client_generation):
                return
            await self._close_local(sid, member.room_id, str(binding.get("close")))
            return
        if binding.get("peer_ready") is True:
            if member.role != "page" or not member.owner_clients:
                return
            if (binding.get("owner_client_id"), binding.get("owner_client_generation")) != (
                    member.owner_client_id, member.owner_client_generation):
                return
            registry = self._registry()
            grant, client = await self._owner_delivery_state(sid, member, binding)
            if (grant is None or client is None or self._owner_ready(client, grant) or not grant.card_ready
                    or grant.card_epoch != binding.get("card_epoch") or grant.card_epoch < member.card_epoch
                    or not await registry.live.exact_registered(grant.card)):
                return
            await self._check_member(sid, member, grant)
            if self.member(sid, member.room_id) is member:
                if member.owner_peer_epoch and grant.card_epoch > member.card_epoch:
                    member.owner_snapshot = None
                member.card_epoch = grant.card_epoch
                await self.handler.sio.emit(ROOM_PEER_READY_EVENT, message["data"], room=sid, ignore_queue=True)
            return
        owner_grant = None
        now = int(time.time())
        recheck = member.expires_at <= now or time.monotonic() - member.checked_at >= self.recheck_seconds
        if member.owner_clients:
            data = message.get("data") or {}
            if member.role == "card":
                owner_grant, _ = await self._owner_delivery_state(sid, member, binding)
                if owner_grant is None:
                    return
            else:
                if (binding.get("owner_client_id"), binding.get("owner_client_generation")) != (
                        member.owner_client_id, member.owner_client_generation):
                    return
                epoch = binding.get("card_epoch", 1)
                if type(epoch) is not int or epoch < member.card_epoch:
                    return
                if member.owner_peer_epoch and epoch > member.card_epoch and not binding.get("snapshot"):
                    return
                owner_recheck = (member.owner_client_expires_at <= now
                                 or time.monotonic() - member.owner_client_checked_at >= self.recheck_seconds)
                if recheck or owner_recheck or binding.get("snapshot"):
                    owner_grant, client = await self._owner_delivery_state(sid, member, binding)
                    if owner_grant is None or client is None:
                        await self._close_local(sid, member.room_id, "room_member_moved")
                        return
                    if binding.get("snapshot") and epoch != owner_grant.card_epoch:
                        return
                    await self._check_member(sid, member, owner_grant)
                    member.expires_at = owner_grant.expires_at
                    member.owner_client_expires_at = client["expires_at"]
                    member.owner_client_checked_at = time.monotonic()
                    if binding.get("snapshot"):
                        if (data.get("n") != client["snapshot"]
                                or client.get("snapshot_card_epoch", epoch) != epoch):
                            return
                        member.owner_snapshot = client["snapshot"]
                    recheck = False
                if not binding.get("snapshot"):
                    n = data.get("n")
                    if type(n) is not int or member.owner_snapshot is None or n <= member.owner_snapshot:
                        return
        if member.role == "card":
            # Input for the Card: one authoritative read per delivery. The sender may have queued this envelope
            # before another ingress moved the binding, and a stale receiver and a stale envelope can agree with
            # each other, but not with Redis.
            grant = owner_grant or await self._registry().read(
                tenant=member.tenant, project=member.project, room_id=member.room_id,
            )
            if grant is None or grant.generation != member.generation:
                raise DataBusRoomError("room_closed")
            if grant.card_epoch != member.card_epoch or grant.card.socket_id != sid:
                raise DataBusRoomError("room_member_moved")
            # Legacy publishers predate rebinding and can only speak for the first binding.
            if binding.get("card_epoch", 1) != grant.card_epoch:
                return
            if recheck:
                await self._check_member(sid, member, grant)
            member.expires_at = grant.expires_at
        else:
            # Output for the page (high rate): the newest Card epoch seen only moves forward. A frame from a newer
            # binding is accepted at once (the first screen after a reconnect is never dropped); a frame from an
            # older one, once a newer one was seen, is not. A frame queued at a valid send may still reach this
            # same authorized page before it sees the newer epoch. Authority is rechecked on the amortized bound.
            epoch = binding.get("card_epoch", 1)
            if type(epoch) is not int or epoch < member.card_epoch:
                return
            member.card_epoch = epoch
            if recheck:
                grant = await self._registry().read(
                    tenant=member.tenant, project=member.project, room_id=member.room_id,
                )
                if grant is None or grant.generation != member.generation:
                    raise DataBusRoomError("room_closed")
                await self._check_member(sid, member, grant)
                member.expires_at = grant.expires_at
        if self.member(sid, member.room_id) is not member:
            return
        if isinstance(message, dict):
            message[_EMITTED] = True
        await self.handler.sio.emit(ROOM_MESSAGE_EVENT, message.get("data") or {}, room=sid, ignore_queue=True)

    async def _owner_delivery_state(self, sid: str, member: RoomMember, binding: Mapping[str, Any]
                                    ) -> tuple[DataBusRoomGrant | None, dict[str, Any] | None]:
        client_id = binding.get("owner_client_id")
        generation = binding.get("owner_client_generation")
        if not isinstance(client_id, str) or not isinstance(generation, str):
            return None, None
        grant, state = await self._registry().read_owner_room(
            tenant=member.tenant, project=member.project, room_id=member.room_id,
        )
        if grant is None or grant.generation != member.generation:
            return None, None
        record = self._current_owner_client(state, client_id, generation, sid if member.role == "page" else None)
        if record is None:
            return None, None
        if member.role == "card" and not self._owner_ready(record, grant) and binding.get("snapshot_request") is not True:
            return None, None
        return grant, record

    async def disconnect_owner_clients(self, sid: str) -> None:
        """Invalidate a departing socket without deleting the membership it can reconnect to."""
        members = list(self.members.get(sid, {}).values())
        self.drop(sid)
        for member in members:
            if not member.owner_client_id:
                continue
            try:
                registry = self._registry()
                grant = await registry.read(tenant=member.tenant, project=member.project, room_id=member.room_id)
                if grant is not None and grant.generation == member.generation:
                    await registry.update_owner_client(
                        grant, member_id=member.owner_client_id,
                        generation=member.owner_client_generation, disconnect=True,
                    )
            except DataBusRoomError:
                continue
            except Exception:
                LOGGER.warning("Data Bus owner-client disconnect state unavailable")

    def drop(self, sid: str) -> None:
        """The socket disconnected: it leaves its rooms here; queued messages are discarded."""
        for room_id in tuple(self.members.pop(sid, {})):
            self._prune_timing(room_id)
        self.end_renewal(sid)
        task = self._tasks.pop(sid, None)
        if task is not None:
            task.cancel()
        self._queues.pop(sid, None)

