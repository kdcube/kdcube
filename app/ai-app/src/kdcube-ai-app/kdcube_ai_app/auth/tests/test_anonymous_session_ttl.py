# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A session without a signed-in person lasts one hour after its last use; every other session keeps ``session_ttl``."""

from __future__ import annotations

import os
import uuid
from types import SimpleNamespace

import pytest
import pytest_asyncio
import redis.asyncio as redis_async

from kdcube_ai_app.apps.chat.ingress.ingress_core import owned_stream_session
from kdcube_ai_app.auth.sessions import ANONYMOUS_SESSION_TTL, RequestContext, SessionManager, UserType

DAY = 86400
VISITOR = RequestContext(client_ip="192.0.2.10", user_agent="browser-agent")
PERSON = {"user_id": "user-1", "username": "alice", "email": "alice@example.test"}

EVERYBODY = [
    (UserType.ANONYMOUS, None, ANONYMOUS_SESSION_TTL),
    (UserType.ANONYMOUS, {"user_id": "telegram-1"}, DAY),
    (UserType.EXTERNAL, {"user_id": "agent-1"}, DAY),
    (UserType.REGISTERED, PERSON, DAY),
    (UserType.PRIVILEGED, PERSON, DAY),
    (UserType.PAID, PERSON, DAY),
]


class RecordingStore:
    """The durable session store's calls, with the lifetime each one asks for."""

    def __init__(self):
        self.ttls = []

    async def get_or_create(self, *, candidate, ttl_seconds, **_):
        self.ttls.append(ttl_seconds)
        return SimpleNamespace(record=dict(candidate), created=True)

    async def update_session(self, record, *, ttl_seconds, now):
        self.ttls.append(ttl_seconds)
        return True


@pytest.mark.asyncio
@pytest.mark.parametrize("user_type, user_data, expected", EVERYBODY)
async def test_the_durable_store_is_asked_for_the_sessions_own_lifetime(user_type, user_data, expected):
    store = RecordingStore()
    manager = SessionManager("", "t", "p", session_ttl=DAY, authority_store=store)
    session = await manager.get_or_create_session(VISITOR, user_type, user_data)
    await manager.update_session(session)
    assert store.ttls == [expected, expected]


@pytest.mark.asyncio
async def test_a_shorter_session_ttl_still_wins():
    store = RecordingStore()
    await SessionManager("", "t", "p", session_ttl=60, authority_store=store).get_or_create_session(
        VISITOR, UserType.ANONYMOUS)
    assert store.ttls == [60]


@pytest_asyncio.fixture
async def manager():
    if not os.getenv("KDCUBE_TEST_REDIS_URL"):
        pytest.skip("requires a disposable Redis")
    manager = SessionManager(os.environ["KDCUBE_TEST_REDIS_URL"], f"t-{uuid.uuid4().hex[:8]}", "p", session_ttl=DAY)
    manager.redis = redis_async.from_url(os.environ["KDCUBE_TEST_REDIS_URL"])  # each test has an event loop of its own
    yield manager
    keys = [key async for key in manager.redis.scan_iter(match=f"{manager.SESSION_PREFIX}:*")]
    if keys:
        await manager.redis.delete(*keys)
    await manager.redis.aclose()


async def _keys(manager, session):
    index = f"{manager.SESSION_INDEX_PREFIX}:{session.session_id}"
    return [index, manager._as_str(await manager.redis.get(index))]


async def _seconds_pass(manager, seconds):
    """Every stored session as it is after ``seconds`` without a request."""
    async for key in manager.redis.scan_iter(match=f"{manager.SESSION_PREFIX}:*"):
        await manager.redis.expire(key, await manager.redis.ttl(key) - seconds)


@pytest.mark.asyncio
@pytest.mark.parametrize("user_type, user_data, expected", EVERYBODY)
async def test_redis_keeps_a_session_for_its_own_lifetime(manager, user_type, user_data, expected):
    session = await manager.get_or_create_session(VISITOR, user_type, user_data)
    for renew in (manager.get_or_create_session(VISITOR, user_type, user_data), manager.update_session(session)):
        await _seconds_pass(manager, 3000)
        await renew
        for key in await _keys(manager, session):
            assert expected - 5 <= await manager.redis.ttl(key) <= expected


@pytest.mark.asyncio
async def test_a_signed_in_page_open_for_longer_than_an_hour_goes_on(manager):
    page = await manager.get_or_create_session(VISITOR, UserType.REGISTERED, PERSON)
    await _seconds_pass(manager, 70 * 60)
    assert (await manager.get_session_by_id(page.session_id)).user_id == "user-1"
    again = await manager.get_or_create_session(VISITOR, UserType.REGISTERED, PERSON)
    assert (again.session_id, again.is_new_session) == (page.session_id, False)


@pytest.mark.asyncio
@pytest.mark.parametrize("minutes", [20, 70])
async def test_a_visitor_who_signs_in_gets_the_persons_own_session(manager, minutes):
    visitor = await manager.get_or_create_session(VISITOR, UserType.ANONYMOUS)
    elsewhere = await manager.get_or_create_session(
        RequestContext(client_ip="192.0.2.11", user_agent="phone"), UserType.REGISTERED, PERSON)
    await _seconds_pass(manager, minutes * 60)
    person = await manager.get_or_create_session(VISITOR, UserType.REGISTERED, PERSON)
    assert person.session_id == elsewhere.session_id  # nothing of a sign-in ever lives in the visitor's session
    assert person.session_id != visitor.session_id


@pytest.mark.asyncio
async def test_a_visitor_who_comes_back_later_gets_a_new_session_that_works(manager):
    before = await manager.get_or_create_session(VISITOR, UserType.ANONYMOUS)
    for _ in range(3):  # in use, it goes on past the hour
        await _seconds_pass(manager, 40 * 60)
        assert (await manager.get_or_create_session(VISITOR, UserType.ANONYMOUS)).session_id == before.session_id
    await _seconds_pass(manager, 70 * 60)
    assert await manager.get_session_by_id(before.session_id) is None
    after = await manager.get_or_create_session(VISITOR, UserType.ANONYMOUS)
    assert after.is_new_session and after.session_id != before.session_id
    stored = await manager.get_session_by_id(after.session_id)
    assert owned_stream_session(requested=stored, caller=after) is stored
