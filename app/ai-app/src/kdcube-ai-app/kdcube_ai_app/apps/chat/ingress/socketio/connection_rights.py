# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Notify this replica's affected sockets and close those that cannot confirm."""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from connection_hub.delegated_credentials.change_signal import authority_changes_stream

from kdcube_ai_app.apps.chat.ingress.socketio.live_lease import close_rights_transport
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.connection_rights import (
    ENDED_EVENT,
    RECEIPT_SECONDS,
    ConnectionRightChange,
    ConnectionRightsPublisher,
)
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.connection_rights_store import (
    RIGHTS_CLOSE_SPREAD_SECONDS, RIGHTS_OUTAGE_SECONDS, continuity_key,
)

_READ_BLOCK_MS = 1000
_IO_TIMEOUT = 5.0
_RETRY_SECONDS = 1.0
_OUTAGE_SECONDS = float(RIGHTS_OUTAGE_SECONDS)
_CLOSE_SPREAD_SECONDS = float(RIGHTS_CLOSE_SPREAD_SECONDS)
_BATCH = 256
_LOG = logging.getLogger(__name__)
_WRITE_RECEIPT = """
local clock = redis.call('TIME')
local now = tonumber(clock[1]) * 1000 + math.floor(tonumber(clock[2]) / 1000)
if ARGV[1] == '' then
    return redis.call('SET', KEYS[1], now, 'NX', 'EX', ARGV[3])
end
redis.call('HSETNX', KEYS[1], ARGV[1], cjson.encode({status = ARGV[2], at = now}))
return redis.call('EXPIRE', KEYS[1], ARGV[3])
"""
Scope = tuple[str, str]


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


@dataclass(slots=True)
class _Delivery:
    confirmation: asyncio.Future
    deadline: float
    task: asyncio.Task | None = None


@dataclass(slots=True)
class _Connection:
    sid: str
    registration: str
    bundle: str
    scope: Scope
    card: str
    deliveries: dict[str, _Delivery] = field(default_factory=dict)
    seen: set[str] = field(default_factory=set)
    capable: bool = False
    closing: bool = False


@dataclass(frozen=True, slots=True)
class _Receipt:
    bundle: str
    card: str
    registration: str
    change_id: str | None
    outcome: str


@dataclass(slots=True)
class _Reader:
    last_read: float
    cursor: str = "0-0"
    run: str | None = None
    continuity: bytes | str | None = None
    failed_closed: bool = False
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    connections: dict[str, _Connection] = field(default_factory=dict)
    receipts: deque[_Receipt] = field(default_factory=deque)
    task: asyncio.Task | None = None


class ConnectionRightSockets:
    """One reader per scope while this replica owns eligible connections."""

    def __init__(self, sio: Any, redis: Callable[[], Any], *, confirm_within: int = 5,
                 clock: Callable[[], float] = time.monotonic,
                 spread: Callable[[], float] = lambda: random.uniform(0, _CLOSE_SPREAD_SECONDS)) -> None:
        self._sio, self._redis = sio, redis
        self._confirm_within, self._clock, self._spread = confirm_within, clock, spread
        self._readers: dict[Scope, _Reader] = {}
        self._connections: dict[str, _Connection] = {}
        self._closing: set[asyncio.Task] = set()

    async def connected(self, sid: str, *, registration: str, scope: Scope, bundle: str, card: str) -> bool:
        """Install the exact local route and wait until this replica follows the stream."""
        if sid in self._connections:
            raise ValueError("The socket already has a connection-right registration")
        reader = self._readers.get(scope)
        if reader is None:
            reader = self._readers[scope] = _Reader(last_read=self._clock())
            reader.task = asyncio.create_task(self._follow(scope, reader))
        connection = _Connection(sid, registration, bundle, scope, card)
        self._connections[sid] = reader.connections[registration] = connection
        try:
            await asyncio.wait_for(reader.ready.wait(), timeout=_IO_TIMEOUT)
        except asyncio.CancelledError:
            self.disconnected(sid)
            raise
        except TimeoutError:
            self.disconnected(sid)
            return False
        connection.capable = self._connections.get(sid) is connection and reader.ready.is_set()
        if not connection.capable:
            self.disconnected(sid)
        return connection.capable

    def capable(self, sid: str) -> bool:
        connection = self._connections.get(sid)
        return bool(connection and connection.capable and not connection.closing
                    and self._readers[connection.scope].ready.is_set())

    def disconnected(self, sid: str) -> None:
        connection = self._connections.pop(sid, None)
        if connection is None:
            return
        reader = self._readers[connection.scope]
        reader.connections.pop(connection.registration)
        if connection.capable:
            self._record(reader, connection, None, "closed")
        for change_id, delivery in connection.deliveries.items():
            self._record(reader, connection, change_id, "closed")
            if delivery.task is not None and delivery.task is not asyncio.current_task():
                delivery.task.cancel()
        connection.deliveries.clear()

    def confirm(self, sid: str, answer: Any) -> None:
        """Accept only a timely affirmative reply from the exact live socket."""
        if (not isinstance(answer, Mapping) or set(answer) != {"id", "done"}
                or not isinstance(answer["id"], str) or answer["done"] is not True):
            return
        connection = self._connections.get(sid)
        if connection is None or connection.closing:
            return
        delivery = connection.deliveries.get(answer["id"])
        if (delivery is not None and not delivery.confirmation.done()
                and asyncio.get_running_loop().time() < delivery.deadline):
            connection.deliveries.pop(answer["id"])
            self._record(self._readers[connection.scope], connection, answer["id"], "confirmed")
            delivery.confirmation.set_result(None)

    async def stop(self) -> None:
        tasks = [reader.task for reader in self._readers.values() if reader.task is not None]
        tasks += list(self._closing)
        tasks += [delivery.task for connection in self._connections.values()
                  for delivery in connection.deliveries.values() if delivery.task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._readers.clear()
        self._connections.clear()
        self._closing.clear()

    @staticmethod
    def _record(reader: _Reader, connection: _Connection, change_id: str | None, outcome: str) -> None:
        reader.receipts.append(_Receipt(connection.bundle, connection.card, connection.registration,
                                        change_id, outcome))

    async def _flush(self, redis: Any, scope: Scope, reader: _Reader) -> None:
        if not reader.receipts:
            return
        count = min(len(reader.receipts), _BATCH)
        async with redis.pipeline(transaction=True) as batch:
            for i in range(count):
                receipt = reader.receipts[i]
                store = ConnectionRightsPublisher(redis, tenant=scope[0], project=scope[1], bundle_id=receipt.bundle)
                if receipt.change_id is None:
                    batch.eval(_WRITE_RECEIPT, 1, store.closed_key(receipt.registration), "", receipt.outcome,
                               RECEIPT_SECONDS)
                else:
                    key = store.receipt_key(receipt.card, receipt.change_id)
                    batch.eval(_WRITE_RECEIPT, 1, key, receipt.registration, receipt.outcome, RECEIPT_SECONDS)
            await batch.execute()
        for _ in range(count):
            reader.receipts.popleft()

    async def _follow(self, scope: Scope, reader: _Reader) -> None:
        stream = authority_changes_stream(*scope)
        try:
            while reader.connections or reader.receipts:
                left = _OUTAGE_SECONDS - (self._clock() - reader.last_read)
                if left <= 0 and not reader.failed_closed:
                    self._close_after_gap(reader)
                timeout = _IO_TIMEOUT if reader.failed_closed else min(_IO_TIMEOUT, left)
                try:
                    async with asyncio.timeout(timeout):
                        redis = self._redis()
                        reply = await redis.xread({stream: reader.cursor}, count=_BATCH,
                                                  block=None if reader.run is None else _READ_BLOCK_MS)
                        run = (await redis.info("server"))["run_id"]
                        continuity = await redis.hget(continuity_key(*scope), "state")
                    if ((reader.run is not None and run != reader.run)
                            or (reader.continuity is not None and continuity != reader.continuity)):
                        self._close_after_gap(reader)
                        reader.cursor = "0-0"
                    else:
                        self._apply(reader, reply)
                    reader.run = run
                    reader.continuity = continuity
                    reader.last_read = self._clock()
                    reader.failed_closed = False
                    reader.ready.set()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    reader.ready.clear()
                    left = _OUTAGE_SECONDS - (self._clock() - reader.last_read)
                    if left <= 0 and not reader.failed_closed:
                        _LOG.warning("Closing sockets after a connection-right stream outage")
                        self._close_after_gap(reader)
                    await asyncio.sleep(_RETRY_SECONDS if reader.failed_closed else min(_RETRY_SECONDS, max(0.0, left)))
                    continue
                try:
                    async with asyncio.timeout(_IO_TIMEOUT):
                        await self._flush(redis, scope, reader)
                except Exception:
                    # A receipt write failure keeps its batch queued. The stream
                    # read is still good, so continue consuming changes.
                    _LOG.warning("Connection-right receipts remain queued")
        finally:
            if self._readers.get(scope) is reader and not reader.connections:
                del self._readers[scope]

    def _close_after_gap(self, reader: _Reader) -> None:
        reader.failed_closed = True
        for connection in tuple(reader.connections.values()):
            if connection.capable:
                self._start_close(connection, delay=self._spread())

    def _apply(self, reader: _Reader, reply: Any) -> None:
        for _, entries in reply or ():
            for entry_id, fields in entries:
                reader.cursor = _text(entry_id)
                try:
                    data = {_text(k): _text(v) for k, v in fields.items()}
                    if "rights_change" not in data or not data.get("card") or data.get("ended") != "0":
                        continue
                    targets = json.loads(data["rights_registrations"])
                    if not isinstance(targets, list) or not all(isinstance(value, str) for value in targets):
                        raise ValueError("Invalid connection-right targets")
                    self._announce(reader, data["rights_app"], data["card"], targets,
                                   ConnectionRightChange(**json.loads(data["rights_change"])))
                except (KeyError, TypeError, ValueError):
                    _LOG.warning("Ignoring invalid connection-right stream entry")

    def _announce(self, reader: _Reader, bundle: str, card: str, registrations: list[str],
                  change: ConnectionRightChange) -> None:
        loop = asyncio.get_running_loop()
        for registration in registrations:
            connection = reader.connections.get(registration)
            if (connection is None or not connection.capable or connection.bundle != bundle or connection.card != card
                    or connection.closing or change.id in connection.seen):
                continue
            connection.seen.add(change.id)
            payload = {**change.record(), "confirm_within": self._confirm_within}
            delivery = _Delivery(loop.create_future(), loop.time() + self._confirm_within)
            connection.deliveries[change.id] = delivery
            delivery.task = asyncio.create_task(self._deliver(connection, payload, delivery))

    async def _deliver(self, connection: _Connection, payload: dict[str, Any], delivery: _Delivery) -> None:
        try:
            async with asyncio.timeout_at(delivery.deadline):
                await self._sio.emit(ENDED_EVENT, payload, to=connection.sid, ignore_queue=True)
                await delivery.confirmation
            return
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOG.debug("Connection-right notice did not receive confirmation", exc_info=True)
        await asyncio.sleep(max(0.0, delivery.deadline - asyncio.get_running_loop().time()))
        if connection.deliveries.get(payload["id"]) is delivery:
            self._start_close(connection)

    def _start_close(self, connection: _Connection, *, delay: float = 0) -> None:
        if connection.closing or self._connections.get(connection.sid) is not connection:
            return
        connection.closing = True
        task = asyncio.create_task(self._close(connection, delay))
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)

    async def _close(self, connection: _Connection, delay: float) -> None:
        if delay:
            await asyncio.sleep(delay)
        while self._connections.get(connection.sid) is connection:
            try:
                await close_rights_transport(self._sio, connection.sid)
            except Exception:
                _LOG.warning("Connection-right disconnect failed; retrying")
                await asyncio.sleep(_RETRY_SECONDS)
            else:
                self.disconnected(connection.sid)
