# SPDX-License-Identifier: MIT

"""Requests to come in, on isolated PostgreSQL schemas: who was refused, and what the administrator answers."""

from __future__ import annotations

import asyncio

import pytest
import pytest_asyncio

from kdcube_ai_app.auth.bundle import first_sign_in_admin as admin
from kdcube_ai_app.auth.bundle.first_sign_in import FirstSignIn, FirstSignInRefused
from kdcube_ai_app.auth.bundle.first_sign_in_store import FirstSignInStore
from kdcube_ai_app.auth.tests.test_bound_session_issuance_store import store
from kdcube_ai_app.auth.tests.test_platform_principal import _identity, _resolver

ACTOR = "administrator@example.test"
VISITOR = "visitor@example.test"


@pytest_asyncio.fixture
async def signup_list(store):
    result = FirstSignInStore(pool=store._pool, tenant=store.tenant, project=store.project, max_open_requests=3)
    await result.ensure_schema()
    await result.seed(FirstSignIn(known_only=True))
    return result


def servers(signup_list, count):
    """The same list as so many servers see it."""
    return [FirstSignInStore(pool=signup_list._pool, tenant=signup_list.tenant, project=signup_list.project,
                             max_open_requests=3) for _ in range(count)]


async def run(signup_list, sql, *args):
    async with signup_list._pool.acquire() as connection:
        return await connection.fetch(sql.format(schema=signup_list.schema), *args)


async def sign_in(tmp_path, signup_list, email=VISITOR, *, subject=None, verified=True):
    """The real way in, up to the account: the reason of a refusal, or the empty text."""
    resolver, *_ = _resolver(tmp_path, sign_in_list=signup_list)
    try:
        await resolver.resolve(_identity(subject=subject or email, email=email, email_verified=verified))
    except FirstSignInRefused as refused:
        return refused.reason
    return ""


@pytest.mark.asyncio
async def test_a_refused_visitor_stands_there_once_and_comes_in_after_the_yes(tmp_path, signup_list):
    assert await sign_in(tmp_path, signup_list) == "asked"
    await run(signup_list, "UPDATE {schema}.first_sign_in_requests SET last_at = now() - interval '2 minutes'")
    assert await sign_in(tmp_path, signup_list, VISITOR.upper(), subject=VISITOR) == "asked"
    assert await sign_in(tmp_path, signup_list) == "asked"
    state = await admin.state(signup_list, ACTOR)
    assert [(one["address"], one["tries"], one["state"]) for one in state["requests"]] == [(VISITOR, 2, "open")]
    assert (state["requests_total"], state["requests_full"], state["taken"], state["people"]) == (1, False, 0, [])
    assert set(state["requests"][0]) == {"address", "first", "last", "tries", "state"}

    answer = await admin.add_address(signup_list, ACTOR, address=VISITOR)
    assert answer["requests"] == [] and answer["addresses"][0]["address"] == VISITOR
    assert await sign_in(tmp_path, signup_list) == ""
    assert (await admin.state(signup_list, ACTOR))["requests"] == []


@pytest.mark.asyncio
async def test_a_refused_request_stays_refused_until_the_administrator_lets_them_in(tmp_path, signup_list):
    assert await sign_in(tmp_path, signup_list) == "asked"
    answer = await admin.refuse(signup_list, ACTOR, address=VISITOR)
    assert [one["state"] for one in answer["requests"]] == ["refused"] and answer["requests_total"] == 0
    assert answer["log"][0]["what"] == {"kind": "request_refused"}
    assert await sign_in(tmp_path, signup_list) == "not_invited"
    again = await admin.refuse(signup_list, ACTOR, address=VISITOR)
    assert len(again["log"]) == len(answer["log"])
    assert await admin.refuse(signup_list, ACTOR, address="nobody@example.test") == {"error": "unknown_request"}
    assert await admin.refuse(signup_list, ACTOR, address="nobody") == {"error": "address_invalid"}
    await admin.add_address(signup_list, ACTOR, address=VISITOR)
    assert await sign_in(tmp_path, signup_list) == ""


@pytest.mark.asyncio
async def test_the_limit_holds_with_many_at_once_and_nobody_is_pushed_out(tmp_path, signup_list):
    addresses = [f"visitor-{index}@example.test" for index in range(12)]
    kept = await asyncio.gather(*(server.ask_to_come_in(email=one)
                                  for server, one in zip(servers(signup_list, 12), addresses)))
    state = await admin.state(signup_list, ACTOR)
    assert sum(kept) == 3 and (state["requests_total"], state["requests_full"]) == (3, True)
    standing = {one["address"] for one in state["requests"]}
    assert await sign_in(tmp_path, signup_list, "late@example.test") == "not_invited"
    assert {one["address"] for one in (await admin.state(signup_list, ACTOR))["requests"]} == standing
    await admin.refuse(signup_list, ACTOR, address=sorted(standing)[0])
    assert await sign_in(tmp_path, signup_list, "late@example.test") == "asked"


@pytest.mark.asyncio
async def test_two_tries_at_the_same_moment_are_one_request(signup_list):
    assert await asyncio.gather(
        *(server.ask_to_come_in(email=VISITOR) for server in servers(signup_list, 6))) == [True] * 6
    assert (await admin.state(signup_list, ACTOR))["requests_total"] == 1


@pytest.mark.asyncio
async def test_no_request_without_a_confirmed_address_nor_after_being_taken_off(tmp_path, signup_list):
    assert await sign_in(tmp_path, signup_list, verified=False) == "email_not_confirmed"
    await admin.take_off(signup_list, ACTOR, address=VISITOR)
    assert await sign_in(tmp_path, signup_list) == "taken_off"
    assert await signup_list.ask_to_come_in(email=VISITOR) is False
    assert (await admin.state(signup_list, ACTOR))["requests"] == []


@pytest.mark.asyncio
async def test_taking_an_address_off_takes_its_request_away(tmp_path, signup_list):
    assert await sign_in(tmp_path, signup_list) == "asked"
    answer = await admin.take_off(signup_list, ACTOR, address=VISITOR)
    assert answer["requests"] == [] and await sign_in(tmp_path, signup_list) == "taken_off"


@pytest.mark.asyncio
async def test_no_place_left_asks_too_and_a_place_answers_the_request(tmp_path, signup_list):
    await admin.set_places(signup_list, ACTOR, places=1)
    assert await sign_in(tmp_path, signup_list, "first@example.test") == ""
    assert await sign_in(tmp_path, signup_list) == "asked"
    await admin.set_places(signup_list, ACTOR, places=2)
    assert await sign_in(tmp_path, signup_list) == ""
    assert (await admin.state(signup_list, ACTOR))["requests"] == []


@pytest.mark.asyncio
async def test_requests_go_after_thirty_days(tmp_path, signup_list):
    for address in ("old@example.test", "decided@example.test", "young@example.test"):
        assert await sign_in(tmp_path, signup_list, address) == "asked"
    await admin.refuse(signup_list, ACTOR, address="decided@example.test")
    await run(signup_list, """UPDATE {schema}.first_sign_in_requests SET last_at = now() - interval '31 days',
                              decided_at = decided_at - interval '31 days' WHERE address_norm <> 'young@example.test'""")
    assert [one["address"] for one in (await admin.state(signup_list, ACTOR))["requests"]] == ["young@example.test"]


@pytest.mark.asyncio
@pytest.mark.parametrize("harm", ["DROP TABLE {schema}.first_sign_in_requests",
                                  "ALTER TABLE {schema}.first_sign_in_requests ADD COLUMN broken INT NOT NULL"])
async def test_a_table_that_cannot_be_written_leaves_the_refusal_as_it_was(tmp_path, signup_list, harm):
    await run(signup_list, harm)
    assert await sign_in(tmp_path, signup_list) == "not_invited"
    assert await run(signup_list, "SELECT 1 FROM {schema}.first_sign_in_people") == []


@pytest.mark.asyncio
async def test_a_slow_table_leaves_the_refusal_as_it_was(tmp_path, signup_list, monkeypatch):
    from kdcube_ai_app.auth.bundle import platform_principal

    monkeypatch.setattr(platform_principal, "REQUEST_TIMEOUT_SECONDS", 0.2)
    async with signup_list._pool.acquire() as connection:
        async with connection.transaction():
            await connection.execute(f"LOCK TABLE {signup_list.schema}.first_sign_in_requests IN ACCESS EXCLUSIVE MODE")
            assert await sign_in(tmp_path, signup_list) == "not_invited"
    assert await sign_in(tmp_path, signup_list) == "asked"


@pytest.mark.asyncio
async def test_a_database_from_before_the_requests_gets_the_table_and_keeps_its_list(tmp_path, signup_list):
    await admin.add_address(signup_list, ACTOR, address="listed@example.test")
    await run(signup_list, "DROP TABLE {schema}.first_sign_in_requests")
    await signup_list.ensure_schema()
    state = await admin.state(signup_list, ACTOR)
    assert [one["address"] for one in state["addresses"]] == ["listed@example.test"] and state["requests"] == []
    assert await sign_in(tmp_path, signup_list) == "asked"


@pytest.mark.asyncio
@pytest.mark.parametrize("decision, next_sign_in", [("add_address", ""), ("take_off", "taken_off")])
async def test_a_decision_in_flight_leaves_no_open_request_behind(tmp_path, signup_list, monkeypatch, decision, next_sign_in):
    """The sign-in was refused already; the administrator's change of the same address is written but not committed."""
    written, may_commit = asyncio.Event(), asyncio.Event()
    log = signup_list._log

    async def held(connection, actor, what):
        await log(connection, actor, what)
        written.set()
        await may_commit.wait()

    monkeypatch.setattr(signup_list, "_log", held)
    deciding = asyncio.create_task(getattr(admin, decision)(signup_list, ACTOR, address=VISITOR))
    await asyncio.wait_for(written.wait(), 5)
    asking = asyncio.create_task(signup_list.ask_to_come_in(email=VISITOR))
    await asyncio.sleep(0.3)
    waited = not asking.done()
    may_commit.set()
    answer, asked = await asyncio.gather(deciding, asking)
    assert waited and asked is False and answer["requests"] == [] and answer["requests_total"] == 0
    assert await run(signup_list, "SELECT 1 FROM {schema}.first_sign_in_requests") == []
    assert await sign_in(tmp_path, signup_list) == next_sign_in


@pytest.mark.asyncio
async def test_many_decisions_and_requests_at_once_end_without_a_deadlock(signup_list):
    addresses = [f"visitor-{index}@example.test" for index in range(8)]
    steps = [step for one in addresses for step in (
        signup_list.ask_to_come_in(email=one), admin.add_address(signup_list, ACTOR, address=one),
        admin.refuse(signup_list, ACTOR, address=one), admin.state(signup_list, ACTOR))]
    answers = await asyncio.wait_for(asyncio.gather(*steps), 20)
    assert {"error": "unavailable"} not in answers
    state = await admin.state(signup_list, ACTOR)
    assert len(state["addresses"]) == 8 and state["requests"] == []


@pytest.mark.asyncio
async def test_the_administrator_decides_also_when_the_requests_cannot_be_reached(tmp_path, signup_list):
    await run(signup_list, "DROP TABLE {schema}.first_sign_in_requests")
    added = await admin.add_address(signup_list, ACTOR, address=VISITOR)
    assert added["addresses"][0]["address"] == VISITOR and "requests" not in added
    assert await sign_in(tmp_path, signup_list) == ""
    assert "error" not in await admin.set_places(signup_list, ACTOR, places=1)
    taken = await admin.take_off(signup_list, ACTOR, address=VISITOR)
    assert taken["address"]["kept_out_now"] is True and "requests" not in taken
    assert await sign_in(tmp_path, signup_list) == "taken_off"
    assert "requests" not in await admin.state(signup_list, ACTOR)


@pytest.mark.asyncio
async def test_a_blocked_request_table_holds_no_decision_up_for_long(signup_list, monkeypatch):
    from kdcube_ai_app.auth.bundle import first_sign_in_store

    monkeypatch.setattr(first_sign_in_store, "REQUESTS_WAIT_SECONDS", 0.2)
    async with signup_list._pool.acquire() as connection:
        async with connection.transaction():
            await connection.execute(f"LOCK TABLE {signup_list.schema}.first_sign_in_requests IN ACCESS EXCLUSIVE MODE")
            answer = await asyncio.wait_for(admin.take_off(signup_list, ACTOR, address=VISITOR), 5)
    assert answer["address"]["kept_out_now"] is True
    assert (await admin.state(signup_list, ACTOR))["addresses"][0]["state"] == "kept_out"


@pytest.mark.asyncio
async def test_a_wave_of_requests_holds_one_connection(signup_list):
    async with signup_list._pool.acquire() as holder:
        async with holder.transaction():
            await holder.execute(f"LOCK TABLE {signup_list.schema}.first_sign_in_requests IN ACCESS EXCLUSIVE MODE")
            wave = [asyncio.create_task(signup_list.ask_to_come_in(email=f"v{index}@example.test")) for index in range(30)]
            await asyncio.sleep(0.3)
            # Everybody else's sign-in still gets its answer at once, from the same pool.
            asked = await asyncio.wait_for(
                asyncio.gather(*(signup_list.taken_off(subject=f"s{index}", email="", email_verified=False)
                                 for index in range(6))), 1)
            for one in wave:
                one.cancel()
            await asyncio.gather(*wave, return_exceptions=True)
    assert asked == [False] * 6
    assert await signup_list.ask_to_come_in(email=VISITOR) is True


@pytest.mark.asyncio
async def test_a_person_taken_off_by_their_number_leaves_no_request(tmp_path, signup_list):
    await admin.set_places(signup_list, ACTOR, places=1)
    assert await sign_in(tmp_path, signup_list) == ""
    person = (await admin.state(signup_list, ACTOR))["people"][0]["person"]
    await admin.take_off(signup_list, ACTOR, person=person)
    assert await signup_list.ask_to_come_in(email=VISITOR) is False
    assert await sign_in(tmp_path, signup_list) == "taken_off"
