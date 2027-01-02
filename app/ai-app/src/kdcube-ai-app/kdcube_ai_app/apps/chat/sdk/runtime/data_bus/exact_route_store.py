# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""One atomic shared-store observation of a socket record and its lease index."""

from __future__ import annotations

from typing import Any

from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.exact_route import DataBusExactRouteError

READ_EXACT_ROUTE = """
-- data_bus.read_exact_route.v1
if redis.call('TYPE', KEYS[1]).ok ~= 'string' then return {'exact_registration_mismatch'} end
if redis.call('TYPE', KEYS[2]).ok ~= 'zset' then return {'exact_transport_lease_expired'} end
local raw = redis.call('GET', KEYS[1])
local ok, record = pcall(cjson.decode, raw)
if not ok or type(record) ~= 'table' then return {'exact_route_invalid'} end
if record.registration_id ~= ARGV[1] or record.lease_index_key ~= KEYS[2]
    or record.lease_member ~= ARGV[2] then return {'exact_registration_mismatch'} end
local score = redis.call('ZSCORE', KEYS[2], ARGV[2])
local expiry = tonumber(record.lease_expires_at)
local credential_expiry = tonumber(record.expires_at)
if record.connection_rights_closed_at or record.connection_rights_refused
    or not score or not expiry or not credential_expiry
    or tonumber(score) ~= (record.lease_index_score or expiry)
    or expiry <= tonumber(ARGV[3]) or expiry > credential_expiry then
    return {'exact_transport_lease_expired'}
end
return {'ok', raw}
"""


async def read_exact_record(redis: Any, *, socket_key: str, index_key: str,
                            registration_id: str, member: str, now: int) -> str | bytes:
    result = await redis.eval(READ_EXACT_ROUTE, 2, socket_key, index_key,
                              registration_id, member, now)
    if not isinstance(result, (list, tuple)) or not result:
        raise DataBusExactRouteError("exact_route_store_unavailable")
    reason = result[0].decode("ascii") if isinstance(result[0], bytes) else result[0]
    if reason == "ok" and len(result) == 2:
        return result[1]
    # Redis returns only these constants; malformed results cannot become log text.
    if reason not in {"exact_registration_mismatch", "exact_transport_lease_expired", "exact_route_invalid"}:
        reason = "exact_route_store_unavailable"
    raise DataBusExactRouteError(reason)
