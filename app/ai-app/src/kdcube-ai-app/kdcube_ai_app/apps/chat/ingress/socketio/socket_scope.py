# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""What one live connection may be used for, decided by the credential it was opened with.

- The person's own sign-in opens an ordinary connection: everything.
- A delegated Card and an application's token for the Data Bus: the Data Bus only. Rooms and links decide further.
- A token for links (``allowed_transports: ["data_bus.link"]``): links of the purposes it names, and nothing else.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Mapping

CHAT = "chat"
DATA_BUS = "data_bus"
LINK = "data_bus.link"
TRANSPORTS = (DATA_BUS, LINK)
TRANSPORT_NOT_ALLOWED = "transport_not_allowed"
TOKEN_EXPIRED = "federated_token_expired"


def socket_scope(socket_session: Any) -> Mapping[str, Any] | None:
    """The credential's scope; None for a person's own sign-in."""
    scope = socket_session.get("data_bus_scope") if isinstance(socket_session, Mapping) else None
    return scope if isinstance(scope, Mapping) else None


def is_link_scope(scope: Any) -> bool:
    return isinstance(scope, Mapping) and scope.get("allowed_transports") == [LINK]


def transport_allowed(socket_session: Any, transport: str) -> bool:
    scope = socket_scope(socket_session)
    if scope is None:
        return True
    if is_link_scope(scope):
        return transport == LINK
    return transport != CHAT


def transport_refused() -> dict[str, Any]:
    return {"ok": False, "status": 403, "error": TRANSPORT_NOT_ALLOWED, "error_type": TRANSPORT_NOT_ALLOWED}


class LinkSocketEnds:
    """Closes each connection that a link token opened when the token's time is over, also when nothing is sent on it."""

    def __init__(self, sio: Any) -> None:
        self._sio = sio
        self._waiting: dict[str, asyncio.Task] = {}

    def started(self, sid: str, *, expires_at: int) -> None:
        self.stopped(sid)
        self._waiting[sid] = asyncio.create_task(self._end(sid, expires_at))

    def stopped(self, sid: str) -> None:
        task = self._waiting.pop(sid, None)
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    async def _end(self, sid: str, expires_at: int) -> None:
        while (left := expires_at - time.time()) > 0:
            await asyncio.sleep(left)
        await self._sio.disconnect(sid)
