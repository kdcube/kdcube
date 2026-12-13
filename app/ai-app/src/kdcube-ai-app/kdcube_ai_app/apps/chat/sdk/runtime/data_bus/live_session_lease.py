# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Bounded transport leases for live Data Bus routing metadata.

A lease proves recent transport liveness, not delegated authority. Publishers
still resolve the current Card and every parent Control before delivery.
"""

from __future__ import annotations

import json
import math
from typing import Any, Mapping

DEFAULT_TRANSPORT_LEASE_SECONDS = 75


def transport_lease_seconds(*, ping_interval: float, ping_timeout: float) -> int:
    """Allow three transport cycles, including the timeout/grace period."""
    values = (float(ping_interval), float(ping_timeout))
    if any(not math.isfinite(value) or value <= 0 for value in values):
        raise ValueError("Socket heartbeat intervals must be finite and positive.")
    return max(1, math.ceil(3 * max(values)))


def lease_deadline(*, now: int, credential_expires_at: int, lease_seconds: int) -> int:
    """Cap recent transport evidence at the already-admitted credential expiry."""
    if lease_seconds <= 0:
        raise ValueError("A live transport lease must have a positive duration.")
    if credential_expires_at <= now:
        raise ValueError("An expired credential cannot acquire a transport lease.")
    return min(credential_expires_at, now + lease_seconds)


def routing_member(*, session_id: str, socket_id: str) -> str:
    return json.dumps(
        {"session_id": str(session_id), "socket_id": str(socket_id)},
        ensure_ascii=True, sort_keys=True, separators=(",", ":"),
    )


# Writers supply keys derived by the scoped registry, never client-selected keys.
# Redis runs each script atomically. A registration generation prevents a late
# old connection's renewal or disconnect from changing a newer registration.
# An optional third key is the principal's "last seen" key: a successful
# registration or renewal writes the current unix seconds there with its own
# TTL, in the same round trip; a refused one leaves it untouched.
REGISTER_LEASE = """
-- data_bus.register_transport_lease.v2
local socket_type = redis.call('TYPE', KEYS[1]).ok
local index_type = redis.call('TYPE', KEYS[2]).ok
if socket_type ~= 'none' and socket_type ~= 'string' then return 0 end
if index_type ~= 'none' and index_type ~= 'zset' then return 0 end
redis.call('SETEX', KEYS[1], ARGV[1], ARGV[2])
redis.call('ZADD', KEYS[2], ARGV[3], ARGV[4])
redis.call('EXPIRE', KEYS[2], ARGV[5])
if KEYS[3] then redis.call('SET', KEYS[3], ARGV[6], 'EX', ARGV[7]) end
return 1
"""

RENEW_LEASE = """
-- data_bus.renew_transport_lease.v2
local socket_type = redis.call('TYPE', KEYS[1]).ok
local index_type = redis.call('TYPE', KEYS[2]).ok
if socket_type ~= 'string' then return 0 end
if index_type ~= 'none' and index_type ~= 'zset' then return 0 end
local raw = redis.call('GET', KEYS[1])
if not raw then return 0 end
local ok, record = pcall(cjson.decode, raw)
if not ok or type(record) ~= 'table' then return 0 end
if record.registration_id ~= ARGV[1] then return 0 end
local credential_expiry = tonumber(record.expires_at)
if not credential_expiry or credential_expiry <= tonumber(ARGV[2]) then return 0 end
if record.lease_index_key ~= KEYS[2] or record.lease_member ~= ARGV[3] then return 0 end
local expiry = math.min(credential_expiry, tonumber(ARGV[4]))
local ttl = expiry - tonumber(ARGV[2])
if ttl <= 0 then return 0 end
record.lease_expires_at = expiry
redis.call('SETEX', KEYS[1], ttl, cjson.encode(record))
redis.call('ZADD', KEYS[2], expiry, ARGV[3])
redis.call('EXPIRE', KEYS[2], ARGV[5])
if KEYS[3] then redis.call('SET', KEYS[3], ARGV[2], 'EX', ARGV[6]) end
return 1
"""

RELEASE_LEASE = """
-- data_bus.release_transport_lease.v1
local socket_type = redis.call('TYPE', KEYS[1]).ok
local index_type = redis.call('TYPE', KEYS[2]).ok
if socket_type ~= 'string' then return 0 end
if index_type ~= 'none' and index_type ~= 'zset' then return 0 end
local raw = redis.call('GET', KEYS[1])
if not raw or raw ~= ARGV[1] then return 0 end
redis.call('ZREM', KEYS[2], ARGV[2])
redis.call('DEL', KEYS[1])
return 1
"""

# In-place credential renewal of one live registration (W294). The socket,
# its routing member and its registration id stay; only the credential's
# expiry and credential session move, and only while the old credential is
# still in force. The Card binding (kind, access id, resource, client,
# grantor, delegate) must be unchanged, checked here as well as by the caller.
# Returns 1 applied, 0 registration gone or replaced, -1 old credential
# already expired, -2 binding mismatch, -3 new expiry not in the future,
# -4 new expiry earlier than the credential in force (a renewal never shortens it).
RENEW_CREDENTIAL = """
-- data_bus.renew_transport_credential.v1
local socket_type = redis.call('TYPE', KEYS[1]).ok
local index_type = redis.call('TYPE', KEYS[2]).ok
if socket_type ~= 'string' then return 0 end
if index_type ~= 'none' and index_type ~= 'zset' then return 0 end
local raw = redis.call('GET', KEYS[1])
if not raw then return 0 end
local ok, record = pcall(cjson.decode, raw)
if not ok or type(record) ~= 'table' then return 0 end
if record.registration_id ~= ARGV[1] then return 0 end
if record.lease_index_key ~= KEYS[2] or record.lease_member ~= ARGV[3] then return 0 end
local now = tonumber(ARGV[2])
local credential_expiry = tonumber(record.expires_at)
if not credential_expiry or credential_expiry <= now then return -1 end
local new_expiry = tonumber(ARGV[4])
if not new_expiry or new_expiry <= now then return -3 end
if new_expiry < credential_expiry then return -4 end
local auth = record.authorization
local ok2, renewed = pcall(cjson.decode, ARGV[5])
if type(auth) ~= 'table' or not ok2 or type(renewed) ~= 'table' then return -2 end
for _, name in ipairs({'credential_kind', 'access_id', 'resource', 'client_id', 'grantor_user_id', 'delegate_identity'}) do
  if auth[name] ~= renewed[name] then return -2 end
end
if auth.credential_kind ~= 'delegated_card' then return -2 end
if renewed.credential_session_id and renewed.credential_session_id ~= '' then
  auth.credential_session_id = renewed.credential_session_id
else
  auth.credential_session_id = nil
end
record.authorization = auth
record.expires_at = new_expiry
local expiry = math.min(new_expiry, now + tonumber(ARGV[6]))
local ttl = expiry - now
if ttl <= 0 then return -3 end
record.lease_expires_at = expiry
redis.call('SETEX', KEYS[1], ttl, cjson.encode(record))
redis.call('ZADD', KEYS[2], expiry, ARGV[3])
redis.call('EXPIRE', KEYS[2], ARGV[7])
return 1
"""

RENEW_CREDENTIAL_RESULTS = {
    1: None,
    0: "registration_gone",
    -1: "credential_expired",
    -2: "binding_mismatch",
    -3: "expiry_invalid",
    -4: "expiry_earlier",
}

PRUNE_MISSING_MEMBER = """
-- data_bus.prune_missing_transport_member.v1
if redis.call('EXISTS', KEYS[1]) ~= 0 then return 0 end
if redis.call('TYPE', KEYS[2]).ok ~= 'zset' then return 0 end
return redis.call('ZREM', KEYS[2], ARGV[1])
"""

PRUNE_MISMATCHED_MEMBER = """
-- data_bus.prune_mismatched_transport_member.v1
if redis.call('TYPE', KEYS[1]).ok ~= 'string' then return 0 end
if redis.call('TYPE', KEYS[2]).ok ~= 'zset' then return 0 end
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
return redis.call('ZREM', KEYS[2], ARGV[2])
"""


def _seen_args(seen_key: str | None, seen_ttl: int | None) -> tuple[list[str], list[int]]:
    """The optional "last seen" key and its TTL, appended to a lease script call."""
    if seen_key is None:
        return [], []
    if type(seen_ttl) is not int or seen_ttl <= 0:
        raise ValueError("A last-seen key needs a positive integer TTL.")
    return [seen_key], [seen_ttl]


async def register_lease(
    redis: Any, *, socket_key: str, index_key: str, member: str,
    record: Mapping[str, Any], now: int, lease_seconds: int, index_ttl: int,
    seen_key: str | None = None, seen_ttl: int | None = None,
) -> int:
    expiry = lease_deadline(
        now=now, credential_expires_at=int(record["expires_at"]),
        lease_seconds=lease_seconds,
    )
    value = dict(record)
    value.update(lease_expires_at=expiry, lease_index_key=index_key, lease_member=member)
    raw = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    seen_keys, seen_ttls = _seen_args(seen_key, seen_ttl)
    applied = await redis.eval(
        REGISTER_LEASE, 2 + len(seen_keys), socket_key, index_key, *seen_keys,
        expiry - now, raw, expiry, member, max(index_ttl, lease_seconds),
        *([now] if seen_keys else []), *seen_ttls,
    )
    if not applied:
        raise ValueError("Live transport routing keys have incompatible types.")
    return expiry


async def renew_lease(
    redis: Any, *, socket_key: str, index_key: str, member: str,
    registration_id: str, now: int, lease_seconds: int, index_ttl: int,
    seen_key: str | None = None, seen_ttl: int | None = None,
) -> bool:
    if lease_seconds <= 0:
        raise ValueError("A live transport lease must have a positive duration.")
    seen_keys, seen_ttls = _seen_args(seen_key, seen_ttl)
    return bool(await redis.eval(
        RENEW_LEASE, 2 + len(seen_keys), socket_key, index_key, *seen_keys,
        registration_id, now, member, now + lease_seconds,
        max(index_ttl, lease_seconds), *seen_ttls,
    ))


async def renew_credential_lease(
    redis: Any, *, socket_key: str, index_key: str, member: str, registration_id: str,
    now: int, expires_at: int, authorization: Mapping[str, Any], lease_seconds: int, index_ttl: int,
) -> str | None:
    """Apply an in-place credential renewal; None when applied, else the refusal reason."""
    if lease_seconds <= 0:
        raise ValueError("A live transport lease must have a positive duration.")
    raw_auth = json.dumps(dict(authorization), ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    result = await redis.eval(
        RENEW_CREDENTIAL, 2, socket_key, index_key,
        registration_id, now, member, int(expires_at), raw_auth, lease_seconds,
        max(index_ttl, lease_seconds),
    )
    try:
        return RENEW_CREDENTIAL_RESULTS[int(result)]
    except (KeyError, TypeError, ValueError):
        return "registration_gone"


async def release_lease(
    redis: Any, *, socket_key: str, index_key: str, member: str, raw_record: str | bytes,
) -> bool:
    return bool(await redis.eval(
        RELEASE_LEASE, 2, socket_key, index_key, raw_record, member,
    ))


async def prune_missing_member(
    redis: Any, *, socket_key: str, index_key: str, member: str,
) -> bool:
    return bool(await redis.eval(
        PRUNE_MISSING_MEMBER, 2, socket_key, index_key, member,
    ))


async def prune_mismatched_member(
    redis: Any, *, socket_key: str, index_key: str, member: str, raw_record: str | bytes,
) -> bool:
    return bool(await redis.eval(
        PRUNE_MISMATCHED_MEMBER, 2, socket_key, index_key, raw_record, member,
    ))
