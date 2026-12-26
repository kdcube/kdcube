# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Elena Viter

# infra/gateway/rate_limiter.py

import hashlib
import math
import time
import uuid
import logging
from dataclasses import dataclass

from kdcube_ai_app.auth.sessions import UserSession, UserType, RequestContext
from kdcube_ai_app.infra.gateway.config import GatewayConfiguration
from kdcube_ai_app.infra.gateway.definitions import GatewayError
from kdcube_ai_app.infra.gateway.thorttling import ThrottlingMonitor, ThrottlingReason
from kdcube_ai_app.infra.namespaces import REDIS, ns_key
from kdcube_ai_app.infra.redis.client import get_async_redis_client

logger = logging.getLogger(__name__)


# Counts and records one request atomically. Returns
# {admitted, burst_count, hour_count, freeing_score}, where the counts include
# this request when admitted and are the counts that refused it otherwise. A
# limit of -1 is unlimited. Nothing is written for a refused request.
#
# freeing_score is set only when the burst limit refuses: the score (the
# admission time) of the counted request whose departure from the window lets
# this request in. With n requests counted and a limit of L, n - L + 1 of them
# must leave, so it is the one at index n - L, oldest first. It is returned as
# a string, because Redis truncates a Lua number to an integer reply. Reading
# it in the same script costs no extra round trip, and an admitted request
# never reads it.
_ADMIT_SCRIPT = """
local burst_key = KEYS[1]
local hour_key = KEYS[2]
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local burst_limit = tonumber(ARGV[3])
local hour_limit = tonumber(ARGV[4])
local hour_ttl = tonumber(ARGV[5])
local member = ARGV[6]
redis.call('ZREMRANGEBYSCORE', burst_key, 0, now - window)
local burst = redis.call('ZCARD', burst_key) + 1
local hour = tonumber(redis.call('GET', hour_key) or '0') + 1
local burst_refused = burst_limit ~= -1 and burst > burst_limit
if burst_refused or (hour_limit ~= -1 and hour > hour_limit) then
  local freeing = ''
  if burst_refused then
    local index = burst - 1 - burst_limit
    local entry = redis.call('ZRANGE', burst_key, index, index, 'WITHSCORES')
    if entry[2] then
      freeing = entry[2]
    end
  end
  return {0, burst, hour, freeing}
end
redis.call('ZADD', burst_key, now, member)
redis.call('EXPIRE', burst_key, window)
redis.call('INCR', hour_key)
redis.call('EXPIRE', hour_key, hour_ttl)
return {1, burst, hour, ''}
"""


# A call a person makes by pressing something (gateway pressed_routes): the ordinary budget first, exactly
# as in _ADMIT_SCRIPT, and only when that refuses, the subject's small reserve. One atomic step, so calls
# at the same moment never pass either limit. The call is written to the one budget that admits it, and a
# refused call to none. Returns {admitted, burst, hour, freeing, by_reserve, reserve_burst, reserve_hour,
# reserve_freeing}; the reserve's fields are 0 and '' when it was not asked. The reserve's limits are
# always positive (pressed_routes never accepts -1).
_PRESSED_ADMIT_SCRIPT = """
local now = tonumber(ARGV[1])
local hour_ttl = tonumber(ARGV[2])
local member = ARGV[3]
local function look(burst_key, hour_key, window, burst_limit, hour_limit)
  redis.call('ZREMRANGEBYSCORE', burst_key, 0, now - window)
  local burst = redis.call('ZCARD', burst_key) + 1
  local hour = tonumber(redis.call('GET', hour_key) or '0') + 1
  local burst_refused = burst_limit ~= -1 and burst > burst_limit
  local freeing = ''
  if burst_refused then
    local index = burst - 1 - burst_limit
    local entry = redis.call('ZRANGE', burst_key, index, index, 'WITHSCORES')
    if entry[2] then
      freeing = entry[2]
    end
  end
  return not (burst_refused or (hour_limit ~= -1 and hour > hour_limit)), burst, hour, freeing
end
local function write(burst_key, hour_key, window)
  redis.call('ZADD', burst_key, now, member)
  redis.call('EXPIRE', burst_key, window)
  redis.call('INCR', hour_key)
  redis.call('EXPIRE', hour_key, hour_ttl)
end
local window = tonumber(ARGV[4])
local ok, burst, hour, freeing = look(KEYS[1], KEYS[2], window, tonumber(ARGV[5]), tonumber(ARGV[6]))
if ok then
  write(KEYS[1], KEYS[2], window)
  return {1, burst, hour, '', 0, 0, 0, ''}
end
local r_window = tonumber(ARGV[7])
local r_ok, r_burst, r_hour, r_freeing = look(KEYS[3], KEYS[4], r_window, tonumber(ARGV[8]), tonumber(ARGV[9]))
if r_ok then
  write(KEYS[3], KEYS[4], r_window)
  return {1, burst, hour, freeing, 1, r_burst, r_hour, ''}
end
return {0, burst, hour, freeing, 0, r_burst, r_hour, r_freeing}
"""


# The registered build files' own budget (gateway asset_routes): one atomic step over the subject's
# burst and hourly counts and the deployment-wide aggregate burst and hourly counts. All four are
# checked before anything is written, so a refusal by any of them (the aggregate included) records
# nothing in any bucket. Returns {admitted, subject_burst, subject_hour, aggregate_burst,
# aggregate_hour, refused_by, freeing_score}; refused_by is '' when admitted, else one of
# aggregate_burst, aggregate_hour, burst, hour. Limits are always positive here (asset_routes never
# accepts -1), and freeing_score is set for a burst refusal as in _ADMIT_SCRIPT.
_ASSET_ADMIT_SCRIPT = """
local subject_burst_key = KEYS[1]
local subject_hour_key = KEYS[2]
local aggregate_burst_key = KEYS[3]
local aggregate_hour_key = KEYS[4]
local now = tonumber(ARGV[1])
local subject_window = tonumber(ARGV[2])
local subject_burst_limit = tonumber(ARGV[3])
local subject_hour_limit = tonumber(ARGV[4])
local aggregate_window = tonumber(ARGV[5])
local aggregate_burst_limit = tonumber(ARGV[6])
local aggregate_hour_limit = tonumber(ARGV[7])
local hour_ttl = tonumber(ARGV[8])
local member = ARGV[9]
redis.call('ZREMRANGEBYSCORE', subject_burst_key, 0, now - subject_window)
redis.call('ZREMRANGEBYSCORE', aggregate_burst_key, 0, now - aggregate_window)
local subject_burst = redis.call('ZCARD', subject_burst_key) + 1
local subject_hour = tonumber(redis.call('GET', subject_hour_key) or '0') + 1
local aggregate_burst = redis.call('ZCARD', aggregate_burst_key) + 1
local aggregate_hour = tonumber(redis.call('GET', aggregate_hour_key) or '0') + 1
local refused_by = ''
local freeing = ''
if aggregate_burst > aggregate_burst_limit then
  refused_by = 'aggregate_burst'
  local index = aggregate_burst - 1 - aggregate_burst_limit
  local entry = redis.call('ZRANGE', aggregate_burst_key, index, index, 'WITHSCORES')
  if entry[2] then freeing = entry[2] end
elseif aggregate_hour > aggregate_hour_limit then
  refused_by = 'aggregate_hour'
elseif subject_burst > subject_burst_limit then
  refused_by = 'burst'
  local index = subject_burst - 1 - subject_burst_limit
  local entry = redis.call('ZRANGE', subject_burst_key, index, index, 'WITHSCORES')
  if entry[2] then freeing = entry[2] end
elseif subject_hour > subject_hour_limit then
  refused_by = 'hour'
end
if refused_by ~= '' then
  return {0, subject_burst, subject_hour, aggregate_burst, aggregate_hour, refused_by, freeing}
end
redis.call('ZADD', subject_burst_key, now, member)
redis.call('EXPIRE', subject_burst_key, subject_window)
redis.call('INCR', subject_hour_key)
redis.call('EXPIRE', subject_hour_key, hour_ttl)
redis.call('ZADD', aggregate_burst_key, now, member)
redis.call('EXPIRE', aggregate_burst_key, aggregate_window)
redis.call('INCR', aggregate_hour_key)
redis.call('EXPIRE', aggregate_hour_key, hour_ttl)
return {1, subject_burst, subject_hour, aggregate_burst, aggregate_hour, '', ''}
"""


def _seconds_until(moment: float, now: float) -> int:
    """Whole seconds from now until moment, rounded up, at least 1."""

    return max(1, math.ceil(moment - now))


def burst_retry_after(freeing_score, burst_window: int, now: float) -> int:
    """Seconds until the burst window frees the slot a refused request needs.

    The window drops a request once ``now - burst_window`` reaches its score,
    so the slot frees at ``freeing_score + burst_window``. Without a score (the
    window emptied between the count and the read, or a limit of 0) the whole
    window is the honest bound.
    """

    try:
        score = float(freeing_score)
    except (TypeError, ValueError):
        return max(1, int(burst_window))
    return _seconds_until(score + burst_window, now)


def hourly_retry_after(now: float) -> int:
    """Seconds until the hourly bucket of ``now`` ends and a new one starts.

    The hourly count is a fixed bucket per clock hour (``now // 3600``), so the
    budget comes back at the next hour boundary.
    """

    return _seconds_until((math.floor(now / 3600) + 1) * 3600, now)


def _try_again(seconds: int) -> str:
    """When to try again, in words a person reads."""

    if seconds <= 90:
        return f"Try again in {seconds} second{'' if seconds == 1 else 's'}."
    return f"Try again in {math.ceil(seconds / 60)} minutes."



def rate_limit_subject(session: UserSession) -> str:
    """Return the stable subject that owns this request budget."""

    subject = str(getattr(session, "rate_limit_subject", None) or "").strip()
    return subject or str(session.session_id)


def _subject_digest(subject: str) -> str:
    """A short, stable digest of a budget subject for logs, never the raw id."""

    return hashlib.sha256(str(subject).encode("utf-8")).hexdigest()[:12]


class RateLimitError(GatewayError):
    """Rate limit exceeded"""
    def __init__(self, message: str, retry_after: int = 3600, session: UserSession = None):
        super().__init__(message, 429, retry_after, session)


class AssetBudgetUnavailableError(GatewayError):
    """The asset budget cannot be checked (no limit for the role, or its store failed): refused, never unlimited."""
    def __init__(self, message: str, retry_after: int = 5, session: UserSession = None):
        super().__init__(message, 503, retry_after, session)


@dataclass
class RateLimitConfig:
    """Rate limit configuration"""
    requests_per_hour: int
    burst_limit: int
    burst_window: int = 60  # seconds


class RateLimiter:
    """Simple rate limiter"""

    def __init__(self, redis_url: str,
                 gateway_config: GatewayConfiguration,
                 monitor: ThrottlingMonitor):

        self.redis_url = redis_url
        self.redis = None
        self.gateway_config = gateway_config
        self.monitor = monitor
        # Rate-limit keys are tenant/project namespaced
        self.RATE_LIMIT_PREFIX = self.ns(REDIS.SYSTEM.RATE_LIMIT)

        self.limits = {}
        self._refresh_limits()

    def _refresh_limits(self):
        roles = self.gateway_config.rate_limits.roles
        def _rl(role: str, default: RateLimitConfig) -> RateLimitConfig:
            cfg = roles.get(role)
            if cfg:
                return RateLimitConfig(
                    requests_per_hour=cfg.hourly,
                    burst_limit=cfg.burst,
                    burst_window=cfg.burst_window
                )
            return default
        anonymous_limit = _rl("anonymous", RateLimitConfig(50, 5, 60))
        self.limits = {
            UserType.ANONYMOUS: anonymous_limit,
            UserType.EXTERNAL: _rl("external", anonymous_limit),
            UserType.REGISTERED: _rl("registered", RateLimitConfig(500, 20, 60)),
            UserType.PAID: _rl("paid", RateLimitConfig(1000, 50, 60)),
            UserType.PRIVILEGED: _rl("privileged", RateLimitConfig(-1, 100, 60)),
        }

    def ns(self, base: str) -> str:
        return ns_key(base, tenant=self.gateway_config.tenant_id, project=self.gateway_config.project_id)

    async def check_and_record_asset(self, session: UserSession, context: RequestContext, endpoint: str) -> None:
        """Count one request for a registered build file on its own finite budget, or refuse it.

        The subject's asset bucket and the deployment's aggregate bucket are checked and recorded in one
        atomic step (``_ASSET_ADMIT_SCRIPT``). A user type with no asset limit, or a failure of the
        store, refuses the request with 503: this budget never falls back to unlimited.
        """
        settings = getattr(self.gateway_config, "asset_routes", None)
        role = getattr(session.user_type, "value", str(session.user_type))
        limit = settings.limit_for(role) if settings is not None else None
        aggregate = settings.aggregate if settings is not None else None
        if limit is None or aggregate is None:
            logger.error("asset budget has no limit: user_type=%s endpoint=%s", role, endpoint)
            raise AssetBudgetUnavailableError("Asset budget is not configured for this user type", session=session)

        subject = rate_limit_subject(session)
        subject_key = f"{self.RATE_LIMIT_PREFIX}:{subject}:asset"
        aggregate_key = f"{self.RATE_LIMIT_PREFIX}:asset:aggregate"
        current_time = time.time()
        bucket = int(current_time // 3600)
        member = f"{current_time:.6f}:{uuid.uuid4().hex}"
        try:
            await self.init_redis()
            reply = await self.redis.eval(
                _ASSET_ADMIT_SCRIPT,
                4,
                f"{subject_key}:burst",
                f"{subject_key}:hour:{bucket}",
                f"{aggregate_key}:burst",
                f"{aggregate_key}:hour:{bucket}",
                current_time,
                limit.burst_window,
                limit.burst,
                limit.hourly,
                aggregate.burst_window,
                aggregate.burst,
                aggregate.hourly,
                self.gateway_config.redis.rate_limit_key_ttl,
                member,
            )
            admitted, subject_burst, subject_hour, aggregate_burst, aggregate_hour, refused_by, freeing = reply
        except Exception as exc:
            logger.error("asset budget store failed: endpoint=%s error=%s", endpoint, type(exc).__name__)
            raise AssetBudgetUnavailableError("Asset budget is unavailable", session=session) from exc

        if int(admitted):
            return
        if isinstance(refused_by, bytes):
            refused_by = refused_by.decode("utf-8", "replace")
        if isinstance(freeing, bytes):
            freeing = freeing.decode("utf-8", "replace")
        if refused_by == "aggregate_burst":
            retry_after = burst_retry_after(freeing, aggregate.burst_window, current_time)
            reason = ThrottlingReason.BURST_RATE_LIMIT
        elif refused_by == "burst":
            retry_after = burst_retry_after(freeing, limit.burst_window, current_time)
            reason = ThrottlingReason.BURST_RATE_LIMIT
        else:
            retry_after = hourly_retry_after(current_time)
            reason = ThrottlingReason.HOURLY_RATE_LIMIT
        logger.warning(
            "asset rate limit refused subject=%s user_type=%s endpoint=%s by=%s burst=%s/%s hour=%s/%s "
            "aggregate_burst=%s/%s aggregate_hour=%s/%s",
            _subject_digest(subject), role, endpoint, refused_by,
            int(subject_burst), limit.burst, int(subject_hour), limit.hourly,
            int(aggregate_burst), aggregate.burst, int(aggregate_hour), aggregate.hourly,
        )
        await self.monitor.record_throttling_event(
            reason=reason,
            session=session,
            context=context,
            endpoint=endpoint,
            retry_after=retry_after,
            additional_data={
                "rate_limit_stats": {
                    "budget": "asset",
                    "refused_by": refused_by,
                    "burst_count": int(subject_burst),
                    "burst_limit": limit.burst,
                    "hour_count": int(subject_hour),
                    "hour_limit": limit.hourly,
                    "aggregate_burst_count": int(aggregate_burst),
                    "aggregate_burst_limit": aggregate.burst,
                    "aggregate_hour_count": int(aggregate_hour),
                    "aggregate_hour_limit": aggregate.hourly,
                },
                "gateway_config": {
                    "profile": self.gateway_config.profile.value,
                    "user_type": role,
                },
            },
        )
        raise RateLimitError(f"Asset limit exceeded ({refused_by})", retry_after, session=session)

    async def init_redis(self):
        if not self.redis:
            self.redis = get_async_redis_client(self.redis_url)

    def _reserve_for(self, session: UserSession):
        """The reserve for what this session's person presses, or None when its role has none."""

        settings = getattr(self.gateway_config, "pressed_routes", None)
        return settings.limit_for(getattr(session.user_type, "value", session.user_type)) if settings else None

    async def check_and_record(self, session: UserSession, context: RequestContext, endpoint: str,
                               *, pressed: bool = False) -> None:
        """Count one request on the subject's budget, or refuse it.

        ``pressed`` marks a call a person makes by pressing something (gateway pressed_routes): when the
        ordinary budget refuses it, the subject's small reserve is asked before it is refused.
        """
        await self.init_redis()

        config = self.limits.get(session.user_type)
        if not config:
            return  # No limits configured

        rate_key = f"{self.RATE_LIMIT_PREFIX}:{rate_limit_subject(session)}"
        current_time = time.time()

        # One atomic step: prune the burst window, count it and the
        # hourly bucket, and record this request only when both limits admit
        # it. A refused request is never written, so a client retrying on 429
        # does not keep its own window full; members are unique, so two
        # requests in the same instant are both counted.
        burst_key = f"{rate_key}:burst"
        hour_key = f"{rate_key}:hour:{int(current_time // 3600)}"
        member = f"{current_time:.6f}:{uuid.uuid4().hex}"
        reserve = self._reserve_for(session) if pressed else None
        by_reserve, reserve_burst, reserve_hour, reserve_freeing = 0, 0, 0, ""
        if reserve is None:
            admitted, burst_count, hour_count, freeing_score = await self.redis.eval(
                _ADMIT_SCRIPT,
                2,
                burst_key,
                hour_key,
                current_time,
                config.burst_window,
                config.burst_limit,
                config.requests_per_hour,
                self.gateway_config.redis.rate_limit_key_ttl,
                member,
            )
        else:
            (admitted, burst_count, hour_count, freeing_score,
             by_reserve, reserve_burst, reserve_hour, reserve_freeing) = await self.redis.eval(
                _PRESSED_ADMIT_SCRIPT,
                4,
                burst_key,
                hour_key,
                f"{rate_key}:pressed:burst",
                f"{rate_key}:pressed:hour:{int(current_time // 3600)}",
                current_time,
                self.gateway_config.redis.rate_limit_key_ttl,
                member,
                config.burst_window,
                config.burst_limit,
                config.requests_per_hour,
                reserve.burst_window,
                reserve.burst,
                reserve.hourly,
            )
        burst_count = int(burst_count)
        hour_count = int(hour_count)
        if isinstance(freeing_score, bytes):
            freeing_score = freeing_score.decode("utf-8", "replace")
        if int(by_reserve):
            logger.info(
                "rate limit reserve used subject=%s user_type=%s endpoint=%s reserve_burst=%s/%s reserve_hour=%s/%s",
                _subject_digest(rate_limit_subject(session)), session.user_type.value, endpoint,
                int(reserve_burst), reserve.burst, int(reserve_hour), reserve.hourly,
            )
            return
        burst_refused = config.burst_limit != -1 and burst_count > config.burst_limit
        hour_refused = config.requests_per_hour != -1 and hour_count > config.requests_per_hour
        # Retry-After is the exact wait until this request would be admitted:
        # when both limits refuse, the later of the two moments.
        hour_wait = hourly_retry_after(current_time) if hour_refused else 0
        burst_wait = (
            burst_retry_after(freeing_score, config.burst_window, current_time) if burst_refused else 0
        )
        retry_after = max(burst_wait, hour_wait)
        when = ""
        if reserve is not None and not int(admitted):
            # Either budget lets the call through, so the wait is the shorter of the two.
            if isinstance(reserve_freeing, bytes):
                reserve_freeing = reserve_freeing.decode("utf-8", "replace")
            retry_after = min(retry_after, max(
                burst_retry_after(reserve_freeing, reserve.burst_window, current_time)
                if int(reserve_burst) > reserve.burst else 0,
                hourly_retry_after(current_time) if int(reserve_hour) > reserve.hourly else 0,
            ))
            # Clients recognise the refusal by its first words, so the sentence follows them.
            when = f". {_try_again(retry_after)}"
        if not int(admitted):
            # One line per refusal, so a burst can be traced to its
            # session and path without reading tokens, cookies or bodies.
            logger.warning(
                "rate limit refused subject=%s user_type=%s endpoint=%s burst=%s/%s hour=%s/%s",
                _subject_digest(rate_limit_subject(session)),
                session.user_type.value,
                endpoint,
                burst_count,
                config.burst_limit,
                hour_count,
                config.requests_per_hour,
            )

        # Check limits (your existing logic with monitoring)
        if burst_refused:
            # Record throttling event before raising error
            await self.monitor.record_throttling_event(
                reason=ThrottlingReason.BURST_RATE_LIMIT,
                session=session,
                context=context,
                endpoint=endpoint,
                retry_after=retry_after,
                additional_data={
                    'rate_limit_stats': {
                        'burst_count': burst_count,
                        'burst_limit': config.burst_limit,
                        'hour_count': hour_count,
                        'hour_limit': config.requests_per_hour
                    },
                    'gateway_config': {
                        'profile': self.gateway_config.profile.value,
                        'user_type': session.user_type.value
                    }
                }
            )
            raise RateLimitError(
                f"Burst limit exceeded ({burst_count}/{config.burst_limit}){when}",
                retry_after,
                session=session
            )

        if hour_refused:
            # Record throttling event before raising error
            await self.monitor.record_throttling_event(
                reason=ThrottlingReason.HOURLY_RATE_LIMIT,
                session=session,
                context=context,
                endpoint=endpoint,
                retry_after=retry_after,
                additional_data={
                    'rate_limit_stats': {
                        'hour_count': hour_count,
                        'hour_limit': config.requests_per_hour,
                        'burst_count': burst_count,
                        'burst_limit': config.burst_limit
                    },
                    'gateway_config': {
                        'profile': self.gateway_config.profile.value,
                        'user_type': session.user_type.value
                    }
                }
            )

            raise RateLimitError(
                f"Hourly limit exceeded ({hour_count}/{config.requests_per_hour}){when}",
                retry_after,
                session=session
            )
