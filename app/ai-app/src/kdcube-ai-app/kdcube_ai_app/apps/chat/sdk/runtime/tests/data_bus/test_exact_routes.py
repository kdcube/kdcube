"""``DataBusLiveSessionRegistry.exact_routes``: a principal's live exact routes, newest lease first, read only from
the records ingress wrote (a room opened for a person's request needs the Card's own socket before it sends)."""
from __future__ import annotations

import pytest

from kdcube_ai_app.apps.chat.sdk.runtime.data_bus import DataBusExactRouteError, DataBusLiveSessionRegistry
from kdcube_ai_app.apps.chat.sdk.runtime.tests.data_bus.test_exact_live_delivery import (  # noqa: F401
    AUTH, SCOPE, Wire, authority, register,
)
from kdcube_ai_app.apps.chat.sdk.runtime.tests.data_bus.test_live_sessions_many_redis import redis_db  # noqa: F401

ROUTE_SCOPE = {name: SCOPE[name] for name in ("tenant", "project", "bundle_id", "principal")}


@pytest.mark.asyncio
async def test_two_live_registrations_come_back_newest_lease_first(authority):
    registry = DataBusLiveSessionRegistry(Wire())
    first, _ = await register(registry, socket="socket-a", session="runtime-a")
    authority.clock[0] += 10
    second, _ = await register(registry, socket="socket-b", session="runtime-b")
    routes = await registry.exact_routes(**ROUTE_SCOPE)
    assert [route.socket_id for route in routes] == ["socket-b", "socket-a"]
    assert [route.registration_id for route in routes] == [second.registration_id, first.registration_id]
    assert routes[0].lease_expires_at > routes[1].lease_expires_at
    assert all(route.access_id == AUTH["access_id"] for route in routes)


@pytest.mark.asyncio
async def test_an_expired_or_replaced_registration_is_skipped(authority):
    wire = Wire()
    registry = DataBusLiveSessionRegistry(wire)
    await register(registry, socket="socket-a", session="runtime-a")
    authority.clock[0] += 10
    await register(registry, socket="socket-b", session="runtime-b")
    authority.clock[0] += 10
    await register(registry, socket="socket-c", session="runtime-c")
    # socket-c's record now belongs to another session (the socket was reused): its old index entry no longer binds
    record = wire.values[registry._socket_key("socket-c")]
    wire.values[registry._socket_key("socket-c")] = record.replace('"runtime-c"', '"runtime-z"')
    lease_ends = min(route.lease_expires_at for route in await registry.exact_routes(**ROUTE_SCOPE))
    assert [route.socket_id for route in await registry.exact_routes(**ROUTE_SCOPE)] == ["socket-b", "socket-a"]
    authority.clock[0] = lease_ends            # socket-a's lease ends first
    assert [route.socket_id for route in await registry.exact_routes(**ROUTE_SCOPE)] == ["socket-b"]


@pytest.mark.asyncio
async def test_another_principals_registration_never_appears(authority):
    registry = DataBusLiveSessionRegistry(Wire())
    await register(registry, socket="socket-a", session="runtime-a")
    other = dict(ROUTE_SCOPE, principal="card:access-b")
    assert await registry.exact_routes(**other) == ()
    other_bundle = dict(ROUTE_SCOPE, bundle_id="another@1-0")
    assert await registry.exact_routes(**other_bundle) == ()


@pytest.mark.asyncio
async def test_a_store_failure_raises_and_is_never_an_empty_answer(authority):
    wire = Wire()
    registry = DataBusLiveSessionRegistry(wire)
    await register(registry, socket="socket-a", session="runtime-a")

    async def down(*_args, **_kwargs):
        raise ConnectionError("redis down")

    wire.zrangebyscore = down
    with pytest.raises(DataBusExactRouteError) as refused:
        await registry.exact_routes(**ROUTE_SCOPE)
    assert refused.value.code == "exact_route_store_unavailable"

    wire2 = Wire()
    registry2 = DataBusLiveSessionRegistry(wire2)
    await register(registry2, socket="socket-a", session="runtime-a")
    wire2.get = down
    with pytest.raises(DataBusExactRouteError) as refused2:
        await registry2.exact_routes(**ROUTE_SCOPE)
    assert refused2.value.code == "exact_route_store_unavailable"


@pytest.mark.asyncio
async def test_it_writes_nothing(authority):
    wire = Wire()
    registry = DataBusLiveSessionRegistry(wire)
    await register(registry, socket="socket-a", session="runtime-a")
    before = (dict(wire.values), {key: dict(value) for key, value in wire.sorted.items()})
    await registry.exact_routes(**ROUTE_SCOPE)
    assert (wire.values, wire.sorted) == before


@pytest.mark.asyncio
async def test_on_a_real_redis_two_live_registrations_come_back_newest_lease_first(redis_db, authority):
    """The same as the first test on a disposable Redis (the read script runs for real); skipped without one.

    Real times: Redis expires the records by their absolute deadline, so the fixture's clock is set to now (read from
    datetime, since the fixture patches time.time) and moved 10 s between the two registrations, which makes the
    second lease end later, deterministically."""
    import uuid
    from datetime import datetime, timezone

    redis, tags = redis_db
    now = int(datetime.now(timezone.utc).timestamp())
    authority.clock[0] = now
    tag = f"exact-routes-{uuid.uuid4().hex}"
    tags.append(tag)
    registry = DataBusLiveSessionRegistry(redis)
    # the authority double vouches only for SCOPE's principal: keep it, and keep the keys apart by the fixture's tag in
    # the socket ids (the fixture's cleanup removes every key carrying it) and in the bundle id, which every key names
    scope = dict(SCOPE, bundle_id=f"{tag}@1-0")
    route_scope = {name: scope[name] for name in ROUTE_SCOPE}
    made = []
    for socket_id in (f"{tag}-a", f"{tag}-b"):
        made.append(await registry.register(**scope, session_id=f"runtime-{socket_id}", socket_id=socket_id,
                                            expires_at=now + 1200, authorization_scope=AUTH))
        authority.clock[0] += 10
    routes = await registry.exact_routes(**route_scope)
    assert [route.registration_id for route in routes] == [made[1].registration_id, made[0].registration_id]
    assert await registry.exact_routes(**dict(route_scope, principal="card:access-other")) == ()
