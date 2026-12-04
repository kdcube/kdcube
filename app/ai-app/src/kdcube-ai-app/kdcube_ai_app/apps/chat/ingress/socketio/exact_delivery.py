# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Final admission on the replica holding an exact live Data Bus socket."""

from __future__ import annotations

from typing import Any, Mapping

from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.exact_route import (
    DataBusExactRoute, DataBusExactRouteError,
)
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.live_sessions import DataBusLiveSessionRegistry


async def deliver_exact_live_message(handler: Any, message: Mapping[str, Any]) -> None:
    route = DataBusExactRoute.from_mapping(message.get("delivery_binding"))
    if (message.get("target_sid") != route.socket_id
            or message.get("session_id") != route.session_id
            or message.get("event") != "chat_service"):
        raise DataBusExactRouteError("exact_delivery_target_mismatch")

    def held_here() -> bool:
        # These maps select the holding replica; shared Redis and authoritative
        # session/Card reads below remain the routing and admission authority.
        return (handler._sid_to_session_id.get(route.socket_id) == route.session_id
                and handler._sid_to_tenant_project.get(route.socket_id) == {
                    "tenant": route.tenant, "project": route.project}
                and handler._live_leases is not None
                and handler._live_leases.registration_id(route.socket_id) == route.registration_id)

    if not held_here():
        return  # another subscribed replica owns this socket, or it disconnected
    registry = DataBusLiveSessionRegistry(getattr(handler.app.state, "redis_async", None))
    await registry.validate_exact(route, tenant=route.tenant, project=route.project,
                                  bundle_id=route.bundle_id, principal=route.principal)
    if not held_here():
        raise DataBusExactRouteError("exact_registration_mismatch")
    # All replicas may subscribe to a shared session channel. Only the holding
    # replica emits, bypassing Socket.IO's second Redis fan-out queue.
    await handler.sio.emit("chat_service", message.get("data") or {},
                           room=route.socket_id, ignore_queue=True)
