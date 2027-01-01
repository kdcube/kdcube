# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Renew routing leases from the owning Socket.IO transport's liveness.

The same process-local view feeds Data Bus presence: every ``heard_seconds``
each ingress replica publishes, per opted-in app, one
``data_bus.presence.heard`` batch naming the principals whose socket on this
replica is healthy now, an empty list included: each batch is also the
listener's clock, so the last relay leaving shows as an empty batch.
Batches are Pub/Sub only; nothing is stored.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import math
import time
import uuid
from time import monotonic
from typing import Any

from engineio.packet import CLOSE, Packet

from kdcube_ai_app.apps.chat.sdk.config import get_settings
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.types import (
    DATA_BUS_PRESENCE_HEARD_SCHEMA,
    DATA_BUS_PRESENCE_HEARD_SUBJECT,
    data_bus_live_channel,
)
from kdcube_ai_app.infra.metrics.pool_stats import redis_pool_stats
from kdcube_ai_app.infra.plugin.bundle_store import get_bundle_props, load_registry, resolve_dot_path
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.live_session_lease import (
    transport_lease_seconds,
)
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.live_sessions import (
    DataBusLiveSession,
    DataBusLiveSessionRegistry,
)

logger = logging.getLogger(__name__)

PRESENCE_HEARD_EVENT = DATA_BUS_PRESENCE_HEARD_SUBJECT
PRESENCE_HEARD_SCHEMA = DATA_BUS_PRESENCE_HEARD_SCHEMA
# App property that opts an app into presence batches.
PRESENCE_HEARD_PROP = "data_bus.presence_heard"
# A pong may arrive this long after the ping interval before renewal stops.
PONG_GRACE_SECONDS = 1.0


async def close_rights_transport(sio: Any, sid: str) -> None:
    """Stop the Engine.IO transport and its pings even if disconnect hooks wait."""
    eio = getattr(sio, "eio", None)
    if eio is None:
        await sio.disconnect(sid, ignore_queue=True)
        return
    eio_sid = sio.manager.eio_sid_from_sid(sid, "/")
    socket = eio.sockets.get(eio_sid)
    if socket is None or socket.closed:
        return
    # Engine.IO's writer is independent of Socket.IO's disconnect hooks. Send
    # CLOSE before running them, and let close() set closing before they yield.
    socket.queue.put_nowait(Packet(CLOSE))
    await socket.close(wait=False, abort=True)


class DataBusSocketLeases:
    """Process-local transport tasks; Redis carries cluster-visible routing."""

    def __init__(self, sio: Any) -> None:
        self.sio = sio
        self._tasks: dict[str, asyncio.Task] = {}
        self._sessions: dict[str, DataBusLiveSession] = {}
        # sid -> (tenant, project, bundle_id) of the lease, for presence batches.
        self._scopes: dict[str, tuple[str, str, str]] = {}
        self._next_heard_warning = float("-inf")

    def registration_id(self, sid: str) -> str | None:
        session = self._sessions.get(sid)
        return session.registration_id if session is not None else None

    def session(self, sid: str) -> DataBusLiveSession | None:
        return self._sessions.get(sid)

    def credential_renewed(self, sid: str, *, expires_at: int) -> None:
        """Record an in-place credential renewal for this socket's renewal task.

        The task keeps the same registration; the Redis record already carries the
        new expiry, so the next lease renewal extends past the old one.
        """
        session = self._sessions.get(sid)
        if session is not None:
            self._sessions[sid] = dataclasses.replace(session, expires_at=int(expires_at))

    @property
    def lease_seconds(self) -> int:
        return transport_lease_seconds(
            ping_interval=self.sio.eio.ping_interval,
            ping_timeout=self.sio.eio.ping_timeout,
        )

    async def start(
        self, *, registry: DataBusLiveSessionRegistry, session: DataBusLiveSession,
        tenant: str, project: str, bundle_id: str,
    ) -> None:
        await self.stop(session.socket_id)
        self._sessions[session.socket_id] = session
        self._scopes[session.socket_id] = (str(tenant), str(project), str(bundle_id))
        renew = self._renew_rights if session.connection_rights else self._renew
        task = asyncio.create_task(renew(
            registry=registry, session=session, tenant=tenant,
            project=project, bundle_id=bundle_id,
        ))
        self._tasks[session.socket_id] = task
        task.add_done_callback(lambda completed: self._consume_task_result(completed, registry))

    @staticmethod
    def _consume_task_result(task: asyncio.Task, registry: Any) -> None:
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            stats = redis_pool_stats(getattr(registry, "redis", None)) or {}
            logger.warning(
                "Data Bus transport lease task failed error_type=%s pool_max=%s in_use=%s available=%s",
                type(error).__name__, stats.get("max_connections"),
                stats.get("in_use"), stats.get("available"),
            )

    async def _transport_refusal_reason(self, sid: str) -> str | None:
        manager = self.sio.manager
        if not manager.is_connected(sid, "/"):
            return "namespace_disconnected"
        eio_sid = manager.eio_sid_from_sid(sid, "/")
        socket = self.sio.eio.sockets.get(eio_sid)
        if socket is None:
            return "socket_missing"
        if not socket.connected or socket.closed or socket.closing:
            return "socket_closed"
        if self._pong_stale(socket):
            return "pong_stale"
        # Engine.IO's own timeout test covers missing pong even when business
        # traffic is idle, and closes half-open transports through its handler.
        try:
            return None if await socket.check_ping_timeout() else "ping_timeout"
        except Exception as exc:
            logger.warning("Data Bus transport liveness unavailable: %s", type(exc).__name__[:64])
            return "liveness_unavailable"

    def _pong_stale(self, socket: Any) -> bool:
        """A ping still unanswered past the ping interval plus a grace second.

        Engine.IO records no pong time: it sets ``last_ping`` when it sends a
        ping and clears it when the pong arrives. An outstanding ping older
        than the interval means the peer stopped answering, so the socket is
        no longer evidence of a live relay, even before Engine.IO's own
        timeout closes it.
        """
        last_ping = getattr(socket, "last_ping", None)
        if isinstance(last_ping, bool) or not isinstance(last_ping, (int, float)) or not last_ping:
            return False
        try:
            limit = float(self.sio.eio.ping_interval) + PONG_GRACE_SECONDS
        except (TypeError, ValueError, AttributeError):
            return False
        if not math.isfinite(limit):
            return False
        return time.time() - float(last_ping) > limit

    async def _healthy(self, sid: str) -> bool:
        return await self._transport_refusal_reason(sid) is None

    async def _renew_rights(self, *, registry, session, tenant, project, bundle_id) -> None:
        sid = session.socket_id
        loop = asyncio.get_running_loop()
        deadline = session.connection_rights_deadline
        interval = max(1.0, min(self.sio.eio.ping_interval, self.sio.eio.ping_timeout, 25.0))
        next_warning = float("-inf")
        try:
            while deadline is not None and loop.time() < deadline:
                await asyncio.sleep(min(interval, max(0.0, deadline - loop.time())))
                if loop.time() >= deadline:
                    break
                try:
                    async with asyncio.timeout_at(deadline):
                        if await self._transport_refusal_reason(sid) is not None:
                            break
                        renewed_deadline = await registry.renew_deadline(
                            tenant=tenant, project=project, bundle_id=bundle_id, session=session,
                        )
                except Exception as exc:
                    if loop.time() >= next_warning:
                        logger.warning("Connection-right transport renewal unavailable: %s", type(exc).__name__)
                        next_warning = loop.time() + 60
                    continue
                if renewed_deadline is None or loop.time() >= deadline:
                    break
                deadline = renewed_deadline
            await close_rights_transport(self.sio, sid)
        finally:
            if self._tasks.get(sid) is asyncio.current_task():
                self._tasks.pop(sid, None)
                self._sessions.pop(sid, None)
                self._scopes.pop(sid, None)

    async def _renew(self, *, registry, session, tenant, project, bundle_id) -> None:
        sid = session.socket_id
        current = asyncio.current_task()
        interval = max(1.0, min(self.sio.eio.ping_interval, self.sio.eio.ping_timeout))
        next_lag_warning = next_error_warning = float("-inf")
        try:
            while True:
                # The connect callback must return before the first liveness
                # check; Socket.IO may still be finalizing the namespace.
                scheduled = monotonic() + interval
                await asyncio.sleep(interval)
                now = monotonic()
                # Saturate diagnostic values at one day; no identity or payload.
                lag_ms = min(86_400_000.0, max(0.0, now - scheduled) * 1000)
                if self._tasks.get(sid) is not current:
                    break
                if lag_ms >= interval * 1000 and now >= next_lag_warning:
                    logger.warning("Data Bus transport lease check delayed: reason=scheduling_lag lag_ms=%.0f lease_seconds=%s",
                                   lag_ms, self.lease_seconds)
                    next_lag_warning = now + 60
                reason = await self._transport_refusal_reason(sid)
                if reason is not None:
                    logger.info("Data Bus transport lease stopped: reason=%s lag_ms=%.0f lease_seconds=%s",
                                reason, lag_ms, self.lease_seconds)
                    break
                try:
                    renewed = await registry.renew(
                        tenant=tenant, project=project, bundle_id=bundle_id, session=session,
                    )
                except Exception as exc:
                    # An outage cannot extend the old lease. Try again while
                    # the transport is healthy; the Redis TTL remains bounded.
                    if now >= next_error_warning:
                        logger.warning("Data Bus transport lease renewal unavailable: reason=renewal_unavailable lag_ms=%.0f lease_seconds=%s error_type=%s",
                                       lag_ms, self.lease_seconds, type(exc).__name__[:64])
                        next_error_warning = now + 60
                    continue
                if not renewed:
                    # Never recreate a removed registration from an old task.
                    # A new connect re-admits credentials and creates a new SID.
                    if self._tasks.get(sid) is current:
                        logger.warning("Data Bus transport lease renewal refused: reason=registration_refused lag_ms=%.0f lease_seconds=%s",
                                       lag_ms, self.lease_seconds)
                        await self.sio.disconnect(sid)
                    break
        finally:
            if self._tasks.get(sid) is current:
                self._tasks.pop(sid, None)
                self._sessions.pop(sid, None)
                self._scopes.pop(sid, None)
            try:
                await registry.unregister(socket_id=sid, registration_id=session.registration_id)
            except Exception as exc:
                stats = redis_pool_stats(getattr(registry, "redis", None)) or {}
                logger.warning(
                    "Data Bus transport lease cleanup unavailable error_type=%s pool_max=%s in_use=%s available=%s",
                    type(exc).__name__, stats.get("max_connections"),
                    stats.get("in_use"), stats.get("available"),
                )

    async def stop(self, sid: str) -> None:
        task = self._tasks.pop(sid, None)
        self._sessions.pop(sid, None)
        self._scopes.pop(sid, None)
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def stop_all(self) -> None:
        for sid in tuple(self._tasks):
            session = self._sessions.get(sid)
            if session is not None and session.connection_rights:
                await close_rights_transport(self.sio, sid)
            await self.stop(sid)

    # ---------- presence batches ----------

    async def _heard_principals(self) -> dict[tuple[str, str, str], set[str]]:
        """Principals whose lease this replica holds and whose socket is healthy now, per app scope."""
        heard: dict[tuple[str, str, str], set[str]] = {}
        for sid, session in tuple(self._sessions.items()):
            task, scope = self._tasks.get(sid), self._scopes.get(sid)
            if task is None or task.done() or scope is None:
                continue
            if await self._transport_refusal_reason(sid) is not None:
                continue
            heard.setdefault(scope, set()).add(session.principal)
        return heard

    async def _presence_scopes(self, redis: Any, heard: dict) -> list[tuple[str, str, str]]:
        """Every app this replica reports on: its tenant/project's registered apps and its leases' apps."""
        # A held lease counts even when its socket is not healthy now: its app hears an empty batch.
        scopes = set(heard) | set(self._scopes.values())
        settings = get_settings()
        tenant, project = str(settings.TENANT or "").strip(), str(settings.PROJECT or "").strip()
        if tenant and project:
            try:
                registry = await load_registry(redis, tenant, project)
            except Exception as exc:
                self._warn_heard("registry_unavailable", exc)
            else:
                for bundle_id in (getattr(registry, "bundles", None) or {}):
                    scopes.add((tenant, project, str(bundle_id)))
        return sorted(scopes)

    async def publish_heard(self, *, redis: Any) -> int:
        """One presence pass: publish one batch per opted-in app, healthy principals here or none.

        Returns the number of batches published. Each opted-in app gets a
        batch every pass even when no socket for it is healthy on this replica
        (``principals: []``). Nothing is published while this service's
        transient gate (``data_bus_transient.enabled``) is off, nor for an app
        without the ``data_bus.presence_heard: true`` property.
        """
        if redis is None or not get_settings().PLATFORM.SERVICE.DATA_BUS_TRANSIENT.enabled:
            return 0
        published = 0
        at = int(time.time())
        heard = await self._heard_principals()
        for tenant, project, bundle_id in await self._presence_scopes(redis, heard):
            principals = heard.get((tenant, project, bundle_id), set())
            try:
                props = await get_bundle_props(redis, tenant=tenant, project=project, bundle_id=bundle_id)
            except Exception as exc:
                self._warn_heard("props_unavailable", exc)
                continue
            if resolve_dot_path(props or {}, PRESENCE_HEARD_PROP) is not True:
                continue
            message = {
                "schema": PRESENCE_HEARD_SCHEMA,
                # A fresh id per batch: the proc transient lane runs each batch once across replicas by this id.
                "message_id": f"presence_{uuid.uuid4().hex}",
                "subject": PRESENCE_HEARD_EVENT,
                "tenant": tenant,
                "project": project,
                "bundle_id": bundle_id,
                "payload": {"principals": sorted(principals), "at": at},
            }
            channel = data_bus_live_channel(tenant=tenant, project=project, bundle_id=bundle_id)
            try:
                await redis.publish(channel, json.dumps(message, ensure_ascii=False, separators=(",", ":")))
            except Exception as exc:
                self._warn_heard("publish_unavailable", exc)
                continue
            published += 1
        return published

    async def run_heard(self, *, redis: Any) -> None:
        """Publish presence batches every ``data_bus_presence.heard_seconds`` until cancelled."""
        next_at = monotonic()
        while True:
            try:
                await self.publish_heard(redis=redis)
            except Exception as exc:
                self._warn_heard("pass_failed", exc)
            period = get_settings().PLATFORM.SERVICE.DATA_BUS_PRESENCE.heard_seconds
            # A fixed schedule: a slow pass does not stretch later periods.
            next_at = max(next_at + period, monotonic())
            await asyncio.sleep(max(0.0, next_at - monotonic()))

    def _warn_heard(self, reason: str, exc: BaseException) -> None:
        now = monotonic()
        if now >= self._next_heard_warning:
            logger.warning("Data Bus presence batch skipped: reason=%s error_type=%s",
                           reason, type(exc).__name__[:64])
            self._next_heard_warning = now + 60
