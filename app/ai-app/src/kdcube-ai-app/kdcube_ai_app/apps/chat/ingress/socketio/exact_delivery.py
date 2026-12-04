# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Final admission on the replica holding an exact live Data Bus socket."""

from __future__ import annotations

import asyncio
import json
import logging
from collections import deque
from typing import Any, Mapping

from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.exact_route import (
    DataBusExactRoute, DataBusExactRouteError, exact_delivery_enabled,
)
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.live_sessions import DataBusLiveSessionRegistry

LOGGER = logging.getLogger("kdcube.data_bus.exact_delivery")


def _held_here(handler: Any, route: DataBusExactRoute) -> bool:
    # Local maps select the holding replica; they never replace shared authority.
    return (handler._sid_to_session_id.get(route.socket_id) == route.session_id
            and handler._sid_to_tenant_project.get(route.socket_id) == {
                "tenant": route.tenant, "project": route.project}
            and handler._live_leases is not None
            and handler._live_leases.registration_id(route.socket_id) == route.registration_id)


class ExactLiveDeliveryQueue:
    """Bounded per-socket ordering without awaiting authority on the relay loop."""

    def __init__(self, handler: Any, *, max_pending: int = 256, max_per_socket: int = 16,
                 concurrency: int = 16, timeout_seconds: float = 2.0) -> None:
        if min(max_pending, max_per_socket, concurrency, timeout_seconds) <= 0:
            raise ValueError("Exact delivery limits must be positive.")
        self.handler = handler
        self.max_pending, self.max_per_socket = max_pending, max_per_socket
        self.timeout_seconds = timeout_seconds
        self._semaphore = asyncio.Semaphore(concurrency)
        self._queues: dict[str, deque] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self._socket_pending: dict[str, int] = {}
        self.pending_count = 0
        self._closed = False

    def submit(self, message: Mapping[str, Any]) -> bool:
        """Copy and queue synchronously; queued means neither admitted nor delivered."""
        try:
            if self._closed or not exact_delivery_enabled():
                raise DataBusExactRouteError("exact_delivery_disabled")
            route = DataBusExactRoute.from_mapping(message.get("delivery_binding"))
            if not _held_here(self.handler, route):
                return False
            sid = route.socket_id
            if (self.pending_count >= self.max_pending
                    or self._socket_pending.get(sid, 0) >= self.max_per_socket):
                raise DataBusExactRouteError("exact_delivery_overloaded")
            encoded = json.dumps(dict(message), allow_nan=False, ensure_ascii=True)
            # 64 KiB application data plus bounded routing and service envelopes.
            if len(encoded.encode("utf-8")) > 128 * 1024:
                raise DataBusExactRouteError("exact_delivery_envelope_too_large")
            private_message = json.loads(encoded)
        except DataBusExactRouteError as exc:
            LOGGER.warning("Exact delivery refused reason=%s", exc.code)
            return False
        except Exception:
            LOGGER.warning("Exact delivery refused reason=exact_delivery_envelope_invalid")
            return False
        queue = self._queues.setdefault(sid, deque())
        queue.append((asyncio.get_running_loop().time() + self.timeout_seconds, private_message))
        self.pending_count += 1
        self._socket_pending[sid] = self._socket_pending.get(sid, 0) + 1
        if sid not in self._tasks:
            self._tasks[sid] = asyncio.create_task(self._drain(sid, queue))
        return True

    def _release(self, sid: str, count: int = 1) -> None:
        self.pending_count -= count
        left = self._socket_pending.get(sid, 0) - count
        if left:
            self._socket_pending[sid] = left
        else:
            self._socket_pending.pop(sid, None)

    async def _deliver(self, message: Mapping[str, Any]) -> None:
        async with self._semaphore:
            # Recheck the rollout gate after waiting for concurrency, too.
            if not exact_delivery_enabled():
                raise DataBusExactRouteError("exact_delivery_disabled")
            await deliver_exact_live_message(self.handler, message)

    async def _drain(self, sid: str, queue: deque) -> None:
        try:
            while queue:
                deadline, message = queue.popleft()
                try:
                    remaining = deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        raise asyncio.TimeoutError()
                    await asyncio.wait_for(self._deliver(message), remaining)
                except asyncio.CancelledError:
                    raise
                except asyncio.TimeoutError:
                    LOGGER.warning("Exact delivery refused reason=exact_delivery_timeout")
                except DataBusExactRouteError as exc:
                    LOGGER.warning("Exact delivery refused reason=%s", exc.code)
                except Exception:
                    LOGGER.warning("Exact delivery refused reason=exact_delivery_unavailable")
                finally:
                    self._release(sid)
        finally:
            self._release(sid, len(queue))
            queue.clear()  # Discard payloads on shutdown/cancellation.
            self._queues.pop(sid, None)
            self._tasks.pop(sid, None)

    async def join(self) -> None:
        if self._tasks:
            await asyncio.gather(*list(self._tasks.values()))

    async def close(self) -> None:
        self._closed = True
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        # A task cancelled before its first instruction never reaches _drain's
        # finally block. Clear those queued payloads and reservations here too.
        self._queues.clear()
        self._tasks.clear()
        self._socket_pending.clear()
        self.pending_count = 0


async def deliver_exact_live_message(handler: Any, message: Mapping[str, Any]) -> None:
    if not exact_delivery_enabled():
        raise DataBusExactRouteError("exact_delivery_disabled")
    route = DataBusExactRoute.from_mapping(message.get("delivery_binding"))
    if (message.get("target_sid") != route.socket_id
            or message.get("session_id") != route.session_id
            or message.get("event") != "chat_service"):
        raise DataBusExactRouteError("exact_delivery_target_mismatch")

    if not _held_here(handler, route):
        return  # another subscribed replica owns this socket, or it disconnected
    registry = DataBusLiveSessionRegistry(getattr(handler.app.state, "redis_async", None))
    await registry.validate_exact(route, tenant=route.tenant, project=route.project,
                                  bundle_id=route.bundle_id, principal=route.principal)
    if not exact_delivery_enabled():
        raise DataBusExactRouteError("exact_delivery_disabled")
    if not _held_here(handler, route):
        raise DataBusExactRouteError("exact_registration_mismatch")
    # All replicas may subscribe to a shared session channel. Only the holding
    # replica emits, bypassing Socket.IO's second Redis fan-out queue.
    await handler.sio.emit("chat_service", message.get("data") or {},
                           room=route.socket_id, ignore_queue=True)
