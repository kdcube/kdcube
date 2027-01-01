# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Continuity markers shared by the routing lease and authority-change publisher."""

MAX_RIGHTS_LEASE_SECONDS = 75
MAX_CLIENT_SILENCE_SECONDS = 45
# Allow a full transport lease and client silence plus the stream reader's
# outage and close spread. An old owner cannot extend a lost registration.
RIGHTS_OUTAGE_SECONDS = 30
RIGHTS_CLOSE_SPREAD_SECONDS = 3
CONTINUITY_WAIT_MS = 1000 * (MAX_RIGHTS_LEASE_SECONDS + MAX_CLIENT_SILENCE_SECONDS
                             + RIGHTS_OUTAGE_SECONDS + RIGHTS_CLOSE_SPREAD_SECONDS)


def continuity_key(tenant: str, project: str) -> str:
    return f"{tenant}:{project}:kdcube:connection-rights:continuity"


# Called only by application operations and new registrations. The existing
# renewal uses ZADD XX for capable routes, so a deleted index or member cannot
# be recreated by an old owner. A sentinel at score +inf identifies an index even
# when it was intentionally rebuilt without a single live registration.
RIGHTS_INDEX = """
-- Keep retained members beyond Unix timestamps used by ordinary routing
-- cleanup. The rights scripts prune this range using the Redis clock.
local rights_index_base = 4398046511104
"""

RIGHTS_CLOCK = """
local function rights_now()
    local t = redis.call('TIME')
    return tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
end
"""

RIGHTS_COVERAGE = """
local function extend_coverage(scope_key, index, marker, seconds)
    local until_ms = seconds * 1000
    if marker.covered_until < until_ms then
        marker.covered_until = until_ms
        redis.call('HSET', scope_key, index, cjson.encode(marker))
    end
end
"""

RIGHTS_CONTINUITY = RIGHTS_INDEX + RIGHTS_CLOCK + r"""
local function rights_continuity(index, scope_key, nonce, wait_ms)
    local now = rights_now()
    local run = string.match(redis.call('INFO', 'server'), 'run_id:([^\r\n]+)')
    if not run then error('connection_rights_redis_run_unknown') end
    local raw_scope = redis.call('HGET', scope_key, 'state')
    local scope = raw_scope and cjson.decode(raw_scope)
    if not scope or scope.run ~= run then
        scope = {run = run, generation = nonce, ready_at = now + wait_ms}
        redis.call('DEL', scope_key)
        redis.call('HSET', scope_key, 'state', cjson.encode(scope))
    end
    -- Keep index markers in the same Redis key as scope state. Redis cannot
    -- evict one marker independently of the scope-wide recovery fence.
    local raw_marker = redis.call('HGET', scope_key, index)
    local marker = raw_marker and cjson.decode(raw_marker)
    if not marker or redis.call('ZSCORE', index, marker.member) ~= 'inf' then
        local prefix = 'kdcube.rights:' .. scope.generation .. ':'
        local ready_at = math.max(scope.ready_at, marker and marker.ready_at or 0)
        local uncertain = marker and marker.covered_until > now
        for _, member in ipairs(redis.call('ZRANGEBYSCORE', index, '+inf', '+inf')) do
            uncertain = uncertain or string.sub(member, 1, #prefix) == prefix
        end
        if uncertain then ready_at = math.max(ready_at, now + wait_ms) end
        marker = {generation = nonce, member = prefix .. nonce, ready_at = ready_at, covered_until = 0}
        redis.call('ZREMRANGEBYSCORE', index, '+inf', '+inf')
        redis.call('ZADD', index, '+inf', marker.member)
        redis.call('EXPIRE', index, 3600)
        redis.call('HSET', scope_key, index, cjson.encode(marker))
    end
    redis.call('ZREMRANGEBYSCORE', index, rights_index_base, rights_index_base + math.floor(now / 1000))
    return marker, now >= math.max(scope.ready_at, marker.ready_at), scope.generation
end
"""
