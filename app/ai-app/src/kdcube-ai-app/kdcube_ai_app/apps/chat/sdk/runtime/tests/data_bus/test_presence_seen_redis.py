"""P9: "last seen" for a principal, kept as one timestamp key with a TTL.

A board shows "last seen 2 minutes ago" for a relay that went away, without
Postgres: the live-session registry writes
``kdcube:data-bus-live:{tenant}:{project}:{bundle}:seen:{sha256(principal)}``
(unix seconds) in the same Redis round trip as each registration and each
successful renewal, with a TTL from the descriptor
``platform.services.ingress.service.data_bus_presence.seen_ttl_seconds``
(default 3600). ``DataBusLiveSessionPublisher.last_seen_many(principals)``
reads it with one MGET per 64 principals.

The Redis tests use a disposable Redis (``W812_LEASE_TEST_REDIS_PORT``, db 15)
and skip without it, as the live-session suite does; the round-trip count and
the key shape are checked without Redis.
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import time
import uuid

import pytest

from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.live_sessions import (
    DataBusLiveSessionPublisher,
    DataBusLiveSessionRegistry,
)
from kdcube_ai_app.apps.chat.sdk.runtime.tests.data_bus.two_lanes_support import (  # noqa: F401
    descriptor,
    redis_db,
    services,
)

PROJECT = "project"
BUNDLE = "bundle@1-0"


def seen_key(tenant: str, principal: str) -> str:
    digest = hashlib.sha256(principal.encode("utf-8")).hexdigest()
    return f"kdcube:data-bus-live:{tenant}:{PROJECT}:{BUNDLE}:seen:{digest}"


def _tenant(tags: list[str]) -> str:
    tag = uuid.uuid4().hex
    tags.append(tag)
    return f"t-{tag}"


class _RoundTrips:
    """Delegates to the real client and counts round trips: each command, or one pipeline execute."""

    def __init__(self, redis):
        self._redis, self.count = redis, 0

    def __getattr__(self, name):
        attribute = getattr(self._redis, name)
        if name == "pipeline":
            def pipeline(*args, **kwargs):
                real = attribute(*args, **kwargs)
                outer = self

                class _Pipe:
                    def __getattr__(self, item):
                        value = getattr(real, item)
                        if item != "execute":
                            return value

                        async def execute(*a, **kw):
                            outer.count += 1
                            return await value(*a, **kw)
                        return execute

                return _Pipe()
            return pipeline
        if not callable(attribute):
            return attribute

        async def command(*args, **kwargs):
            self.count += 1
            return await attribute(*args, **kwargs)
        return command


@pytest.mark.asyncio
async def test_p9_register_and_renew_write_the_seen_time_in_the_same_round_trip(redis_db, descriptor):
    """P9: a relay that connects and stays connected moves its "last seen" forward with each renewal."""
    descriptor({}, component="ingress")
    redis, tags = redis_db
    tenant = _tenant(tags)
    counted = _RoundTrips(redis)
    registry = DataBusLiveSessionRegistry(counted)
    before = int(time.time())
    live = await registry.register(tenant=tenant, project=PROJECT, bundle_id=BUNDLE, principal="card:relay",
                                   session_id="s-relay", socket_id=f"{tags[0]}-sid",
                                   expires_at=before + 20000)
    assert counted.count == 1, "the seen key is written in the registration's own round trip"
    first = await redis.get(seen_key(tenant, "card:relay"))
    assert first is not None and before <= int(first) <= int(time.time())
    ttl = await redis.ttl(seen_key(tenant, "card:relay"))
    assert 3500 < ttl <= 3600, "the default seen TTL is 3600 seconds"

    await asyncio.sleep(1.1)
    counted.count = 0
    assert await registry.renew(tenant=tenant, project=PROJECT, bundle_id=BUNDLE, session=live)
    assert counted.count == 1, "the seen key is written in the renewal's own round trip"
    renewed = await redis.get(seen_key(tenant, "card:relay"))
    assert int(renewed) > int(first), "a successful renewal moves the seen time forward"


@pytest.mark.asyncio
async def test_p9_a_refused_renewal_does_not_move_the_seen_time(redis_db, descriptor):
    """P9: a renewal the registry refuses (an old registration) is not evidence of being seen."""
    descriptor({}, component="ingress")
    redis, tags = redis_db
    tenant = _tenant(tags)
    registry = DataBusLiveSessionRegistry(redis)
    live = await registry.register(tenant=tenant, project=PROJECT, bundle_id=BUNDLE, principal="card:relay",
                                   session_id="s-relay", socket_id=f"{tags[0]}-sid",
                                   expires_at=int(time.time()) + 20000)
    first = await redis.get(seen_key(tenant, "card:relay"))
    assert first is not None
    await asyncio.sleep(1.1)
    stale = type(live)(live.principal, live.session_id, live.socket_id, live.expires_at, "another-registration")
    assert not await registry.renew(tenant=tenant, project=PROJECT, bundle_id=BUNDLE, session=stale)
    assert await redis.get(seen_key(tenant, "card:relay")) == first


@pytest.mark.asyncio
async def test_p9_the_seen_key_expires_after_the_descriptor_ttl(redis_db, descriptor):
    """P9: an operator shortens how long "last seen" is remembered, in the descriptor only."""
    descriptor(services(ingress={"data_bus_presence": {"seen_ttl_seconds": 2}}), component="ingress")
    redis, tags = redis_db
    tenant = _tenant(tags)
    registry = DataBusLiveSessionRegistry(redis)
    await registry.register(tenant=tenant, project=PROJECT, bundle_id=BUNDLE, principal="card:relay",
                            session_id="s-relay", socket_id=f"{tags[0]}-sid", expires_at=int(time.time()) + 20000)
    assert 0 < await redis.ttl(seen_key(tenant, "card:relay")) <= 2
    await asyncio.sleep(3.1)
    assert await redis.get(seen_key(tenant, "card:relay")) is None


@pytest.mark.asyncio
async def test_p9_last_seen_many_reads_what_registration_wrote(redis_db, descriptor):
    """P9: the board asks for many principals at once and gets seconds, or None for one never seen."""
    descriptor({}, component="ingress")
    redis, tags = redis_db
    tenant = _tenant(tags)
    registry = DataBusLiveSessionRegistry(redis)
    before = int(time.time())
    await registry.register(tenant=tenant, project=PROJECT, bundle_id=BUNDLE, principal="card:a",
                            session_id="s-a", socket_id=f"{tags[0]}-a", expires_at=before + 20000)
    publisher = DataBusLiveSessionPublisher(redis=redis, tenant=tenant, project=PROJECT, bundle_id=BUNDLE,
                                            relay=object())
    seen = await publisher.last_seen_many(["card:a", "card:never", "card:a"])
    assert set(seen) == {"card:a", "card:never"}
    assert type(seen["card:a"]) is int and before <= seen["card:a"] <= int(time.time())
    assert seen["card:never"] is None


class _MgetRedis:
    """Seen keys only; counts round trips (a direct command or one pipeline execute) and MGET sizes."""

    def __init__(self, values: dict[str, bytes]):
        self.values, self.round_trips, self.mget_sizes = values, 0, []

    def _mget(self, args):
        keys = list(args[0]) if len(args) == 1 and isinstance(args[0], (list, tuple)) else list(args)
        self.mget_sizes.append(len(keys))
        return [self.values.get(key) for key in keys]

    async def mget(self, *args):
        self.round_trips += 1
        return self._mget(args)

    def pipeline(self, *args, **kwargs):
        outer, calls = self, []

        class _Pipe:
            def mget(self, *a):
                calls.append(a)
                return self

            async def execute(self, *a, **kw):
                outer.round_trips += 1
                return [outer._mget(call) for call in calls]

        return _Pipe()


@pytest.mark.asyncio
async def test_p9_last_seen_many_over_500_principals_takes_one_round_trip_per_64():
    """P9: a board with 500 relays reads every "last seen" in 8 MGETs of at most 64 keys, not 500 GETs."""
    principals = [f"card:p{n}" for n in range(500)]
    values = {seen_key("t", p): str(1_700_000_000 + n).encode() for n, p in enumerate(principals) if n % 3}
    redis = _MgetRedis(values)
    publisher = DataBusLiveSessionPublisher(redis=redis, tenant="t", project=PROJECT, bundle_id=BUNDLE,
                                            relay=object())
    seen = await publisher.last_seen_many(principals)
    assert redis.round_trips == math.ceil(500 / 64) == 8
    assert max(redis.mget_sizes) <= 64 and sum(redis.mget_sizes) == 500
    assert seen == {p: (1_700_000_000 + n if n % 3 else None) for n, p in enumerate(principals)}


@pytest.mark.asyncio
async def test_p9_last_seen_many_of_nothing_sends_nothing():
    """P9: an empty board costs no Redis call."""
    redis = _MgetRedis({})
    publisher = DataBusLiveSessionPublisher(redis=redis, tenant="t", project=PROJECT, bundle_id=BUNDLE,
                                            relay=object())
    assert await publisher.last_seen_many([]) == {}
    assert redis.round_trips == 0
