# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Trusted application API for announcing changes to opaque connection rights."""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal, TypedDict

from connection_hub.delegated_credentials.change_signal import CHANGES_KEPT_SECONDS, authority_changes_stream

from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.connection_rights_store import (
    CONTINUITY_WAIT_MS, RIGHTS_CONTINUITY, continuity_key,
)
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.live_session_lease import MAX_CONNECTION_RIGHTS_SILENCE_SECONDS
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.live_sessions import DataBusLiveSessionRegistry, LIVE_SESSION_SCHEMA

CAPABILITY = "data_bus.connection_rights.v1"
ENDED_EVENT = "kdcube.connection_rights_ended"
CONFIRM_EVENT = "kdcube.connection_rights_confirmed"
RECEIPT_SECONDS = 24 * 60 * 60
MAX_RIGHTS = 100
_MAX_NUMBER = (1 << 53) - 1  # Keep the application number exact for JavaScript clients.
_OPAQUE = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_ID = re.compile(r"[a-f0-9]{32}\Z")
Rights = tuple[str, ...] | Literal["all"]


class ConnectionRightOutcome(TypedDict):
    status: Literal["confirmed", "closed"]
    at: str


class ConnectionRightsContinuityPending(RuntimeError):
    """Keep the original outbox ID pending and retry once continuity is settled."""


def _right(value: Any) -> bool:
    return isinstance(value, str) and value != "all" and _OPAQUE.fullmatch(value) is not None


def _id(value: Any) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def _card(value: str) -> str:
    if not isinstance(value, str) or not _OPAQUE.fullmatch(value):
        raise ValueError("Invalid target Card identifier")
    return value


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else value


def _utc(milliseconds: int) -> str:
    return datetime.fromtimestamp(milliseconds / 1000, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class ConnectionRightChange:
    """An outbox record. Persist it alongside the application's authority change."""

    id: str
    rights: Rights
    number: int

    def __post_init__(self) -> None:
        if not _id(self.id) or type(self.number) is not int or not 1 <= self.number <= _MAX_NUMBER:
            raise ValueError("Invalid connection-right change identifier or number")
        if self.rights == "all":
            return
        if (not isinstance(self.rights, (tuple, list)) or not 1 <= len(self.rights) <= MAX_RIGHTS
                or not all(_right(name) for name in self.rights) or len(set(self.rights)) != len(self.rights)):
            raise ValueError("Invalid connection rights")
        object.__setattr__(self, "rights", tuple(self.rights))

    @classmethod
    def new(cls, rights: Sequence[str] | Literal["all"], number: int) -> ConnectionRightChange:
        if isinstance(rights, str) and rights != "all":
            raise ValueError("Invalid connection rights")
        return cls(uuid.uuid4().hex, "all" if rights == "all" else tuple(rights), number)

    def record(self) -> dict[str, Any]:
        return {"id": self.id, "rights": "all" if self.rights == "all" else list(self.rights), "number": self.number}


# The lease index and the records it addresses are written by trusted ingress.
# Snapshot them in the same Redis operation that appends the authority change.
# The existing transport renewal preserves the capability field in the record.
_LINES = RIGHTS_CONTINUITY + """
local marker, ready = rights_continuity(KEYS[1], KEYS[3], ARGV[7], tonumber(ARGV[8]))
local generation = marker.generation

local function lines(index, socket_prefix, tenant, project, bundle, card, schema, silence, require_authorized)
    local clock = redis.call('TIME')
    local seconds = tonumber(clock[1])
    local now = seconds * 1000 + math.floor(tonumber(clock[2]) / 1000)
    local rows = redis.call('ZRANGEBYSCORE', index, rights_index_base, '+inf', 'WITHSCORES')
    local active, recent = {}, {}
    local incomplete = false
    for i = 1, #rows, 2 do
        local ok, member = pcall(cjson.decode, rows[i])
        if ok and type(member) == 'table' and type(member.socket_id) == 'string' then
            local raw = redis.call('GET', socket_prefix .. member.socket_id)
            local valid, route = pcall(cjson.decode, raw or '')
            if valid and type(route) == 'table' and route.schema == schema
                and route.tenant == tenant and route.project == project and route.bundle_id == bundle
                and route.principal == 'card:' .. card and route.connection_rights == true
                and route.connection_rights_generation == generation
                and route.socket_id == member.socket_id and route.session_id == member.session_id
                and route.lease_index_key == index and route.lease_member == rows[i]
                and route.lease_index_score == tonumber(rows[i + 1])
                and type(route.expires_at) == 'number' and type(route.lease_expires_at) == 'number'
                and route.lease_expires_at <= route.expires_at
                and type(route.authorization) == 'table' and route.authorization.credential_kind == 'delegated_card'
                and route.authorization.access_id == card and type(route.registration_id) == 'string' then
                if route.lease_expires_at > seconds and not route.connection_rights_closed_at then
                    if not require_authorized or not route.connection_rights_refused then
                        active[route.registration_id] = true
                    end
                elseif silence > 0 then
                    local ended = route.connection_rights_closed_at or route.lease_expires_at * 1000
                    if ended + (route.connection_rights_silence or 0) * 1000 > now then
                        recent[route.registration_id] = ended
                    end
                end
            else
                -- The retained membership outlives the transport and client
                -- silence. Until then an unreadable record is ambiguous.
                incomplete = true
            end
        end
    end
    return active, recent, incomplete
end
"""

_HAS_LINE = _LINES + """
if not ready then return 0 end
return next((lines(KEYS[1], ARGV[1], ARGV[2], ARGV[3], ARGV[4], ARGV[5], ARGV[6], 0, true))) and 1 or 0
"""

_ANNOUNCE = _LINES + """
if not ready then return false end
local raw = redis.call('GET', KEYS[4])
local snapshot = raw and cjson.decode(raw)
if snapshot and snapshot.generation == generation then return snapshot.entry end
local active, recent, incomplete = lines(
    KEYS[1], ARGV[1], ARGV[2], ARGV[3], ARGV[4], ARGV[5], ARGV[6], tonumber(ARGV[12]), false)
if incomplete then return false end
local registrations = {}
for id in pairs(active) do registrations[#registrations + 1] = id end
for id in pairs(recent) do registrations[#registrations + 1] = id end
table.sort(registrations)
local encoded = #registrations > 0 and cjson.encode(registrations) or '[]'
local oldest = math.max(0, rights_now() - tonumber(ARGV[9])) .. '-0'
local entry = redis.call('XADD', KEYS[2], 'MINID', '~', oldest, '*', 'card', ARGV[5],
    'ended', '0', 'rights_app', ARGV[4], 'rights_change', ARGV[10], 'rights_registrations', encoded)
redis.call('SET', KEYS[4], cjson.encode({
    entry = entry, generation = generation, registrations = registrations, recent = recent
}), 'EX', ARGV[11])
return entry
"""

_OUTCOMES = _LINES + """
local raw = redis.call('GET', KEYS[4])
if not raw or not ready then return false end
local snapshot = cjson.decode(raw)
if snapshot.generation ~= generation then return false end
local active, recent = lines(KEYS[1], ARGV[1], ARGV[2], ARGV[3], ARGV[4], ARGV[5], ARGV[6], tonumber(ARGV[10]), false)
local result = {}
local now = rights_now()
for id, ended in pairs(snapshot.recent or {}) do
    result[id] = {status = 'closed', at = ended}
end
for _, id in ipairs(snapshot.registrations) do
    local receipt = redis.call('HGET', KEYS[5], id)
    if receipt then
        result[id] = cjson.decode(receipt)
    elseif not result[id] then
        local closed = tonumber(redis.call('GET', ARGV[9] .. id)) or recent[id]
        result[id] = cjson.null
        if not closed and not active[id] then
            -- A missing route can still have an owner. Remember when we
            -- checked and wait out any undelivered transport and client silence.
            local field = 'missing:' .. id
            redis.call('HSETNX', KEYS[5], field, now)
            redis.call('EXPIRE', KEYS[5], ARGV[11])
            local missing_at = tonumber(redis.call('HGET', KEYS[5], field))
            if now - missing_at >= tonumber(ARGV[8]) then closed = missing_at end
        end
        if closed then
            result[id] = {status = 'closed', at = closed}
        end
    end
end
return cjson.encode(result)
"""


class ConnectionRightsPublisher:
    """Relay the application's committed authority changes and read shared receipts.

    Scope the publisher to the destination application from admitted authority
    or trusted application configuration. Routes prove transport liveness.
    The application owns the authority check and the grant it releases.
    """

    def __init__(self, redis: Any, *, tenant: str, project: str, bundle_id: str) -> None:
        if not all(isinstance(part, str) and part for part in (tenant, project, bundle_id)):
            raise ValueError("A tenant, project and application are required")
        self.redis = redis
        self.stream = authority_changes_stream(tenant, project)
        self.tenant, self.project, self.bundle_id = tenant, project, bundle_id
        self.prefix = f"{tenant}:{project}:kdcube:connection-rights:{bundle_id}"

    def _index(self, card: str) -> str:
        return DataBusLiveSessionRegistry._index_key(
            tenant=self.tenant, project=self.project, bundle_id=self.bundle_id, principal=f"card:{_card(card)}",
        )

    def _args(self, card: str) -> tuple[str | int, ...]:
        return (DataBusLiveSessionRegistry._socket_key(""), self.tenant, self.project, self.bundle_id,
                card, LIVE_SESSION_SCHEMA, uuid.uuid4().hex, CONTINUITY_WAIT_MS)

    def _keys(self, card: str) -> tuple[str, ...]:
        index = self._index(card)
        return index, self.stream, continuity_key(self.tenant, self.project)

    def _announcement_key(self, card: str, change_id: str) -> str:
        return f"{self.prefix}:announcement:{card}:{change_id}"

    def receipt_key(self, card: str, change_id: str) -> str:
        return f"{self.prefix}:receipt:{card}:{change_id}"

    def closed_key(self, registration_id: str) -> str:
        return f"{self.prefix}:closed:{registration_id}"

    async def has_live_line(self, *, card: str) -> bool:
        """Whether the Card has a live route advertising the rights protocol."""
        return bool(await self.redis.eval(_HAS_LINE, 3, *self._keys(card), *self._args(card)))

    async def announce(self, *, card: str, change: ConnectionRightChange) -> str:
        """Relay a committed outbox row and snapshot the Card's capable live registrations."""
        entry = await self.redis.eval(
            _ANNOUNCE, 4, *self._keys(card), self._announcement_key(card, change.id),
            *self._args(card), CHANGES_KEPT_SECONDS * 1000,
            json.dumps(change.record(), separators=(",", ":")), RECEIPT_SECONDS,
            MAX_CONNECTION_RIGHTS_SILENCE_SECONDS,
        )
        if entry is None:
            raise ConnectionRightsContinuityPending("Redis continuity is pending for this Card.")
        return _text(entry)

    async def outcomes(self, *, card: str, change_id: str) -> dict[str, ConnectionRightOutcome | None] | None:
        """Return the status of each registration present when the change was announced."""
        if not _id(change_id):
            raise ValueError("Invalid connection-right change identifier")
        answer = await self.redis.eval(
            _OUTCOMES, 5, *self._keys(card), self._announcement_key(card, change_id), self.receipt_key(card, change_id),
            *self._args(card), self.closed_key(""), MAX_CONNECTION_RIGHTS_SILENCE_SECONDS, RECEIPT_SECONDS,
        )
        if answer is None:
            return None
        return {registration: ({"status": value["status"], "at": _utc(value["at"])} if value is not None else None)
                for registration, value in json.loads(answer).items()}
