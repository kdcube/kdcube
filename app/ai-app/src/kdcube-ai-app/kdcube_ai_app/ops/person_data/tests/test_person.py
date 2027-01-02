# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""One made-up person is deleted whole, next to a second one, on a real PostgreSQL (``KDCUBE_TEST_POSTGRES_DSN``)."""

from __future__ import annotations

import json
import os
import uuid

import pytest

from kdcube_ai_app.auth.bundle.first_sign_in_store import list_schema, list_schema_sql
from kdcube_ai_app.auth.bundle.session_schema import TABLE_USERS, bundle_session_schema, bundle_session_schema_sql
from kdcube_ai_app.ops.person_data import CLEAR, DELETE, KEEP, Declaration
from kdcube_ai_app.ops.person_data.person import delete_person, find_person, look_at_person
from kdcube_ai_app.ops.person_data.platform import FIRST_SIGN_IN, SIGN_IN
from kdcube_ai_app.ops.person_data.remove import NOBODY, RemovalRefused

DSN = os.environ.get("KDCUBE_TEST_POSTGRES_DSN", "")
pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(not DSN, reason="needs KDCUBE_TEST_POSTGRES_DSN")]
PLACES = [Declaration("test", SIGN_IN + FIRST_SIGN_IN)]


class _Store:
    name, why = "box", "theirs"

    def __init__(self, things, log, fails=0):
        self.things, self.log, self.fails = things, log, fails

    async def count(self, person):
        return sum(thing in (person.subject, *person.agents) for thing in self.things)

    async def remove(self, person):
        self.log.append("files")
        if self.fails:
            self.fails -= 1
            raise OSError("the disk")
        before = len(self.things)
        self.things[:] = [thing for thing in self.things if thing not in (person.subject, *person.agents)]
        return before - len(self.things)


class _Hold:
    def __init__(self, log):
        self.log, self.held = log, set()

    async def hold(self, person):
        self.log.append("hold")
        self.held.add(person.subject)

    async def lift(self, person):
        self.log.append("lift")
        self.held.discard(person.subject)


class _World:
    def __init__(self, connection):
        self.connection, self.scope = connection, {"tenant": "t" + uuid.uuid4().hex[:8], "project": "p"}
        self.schema = bundle_session_schema(**self.scope)
        assert self.schema == list_schema(**self.scope)
        self.log = []
        self.store, self.hold = _Store(["google:ann", "agent:1", "google:bob"], self.log), _Hold(self.log)

    async def user(self, subject, mail="", confirmed="true", provider="google", own=None):
        record = {"provider": provider, "provider_subject": own or subject, "email": mail,
                  "metadata": {"email_verified": confirmed}}
        await self.connection.execute(
            f"INSERT INTO {self.schema}.{TABLE_USERS} (tenant, project, subject, record, revision, disabled,"
            " state, created_at, updated_at) VALUES ($1,$2,$3,$4::text::jsonb,1,FALSE,'active',now(),now())",
            self.scope["tenant"], self.scope["project"], subject, json.dumps(record))

    async def listed(self, subject, mail, by="google:bob", out=False):
        await self.connection.execute(
            f"INSERT INTO {self.schema}.first_sign_in_people (subject, email_norm, admitted_by, kept_out, kept_out_by)"
            " VALUES ($1,$2,'place',$3,$4)", subject, mail, out, by)

    async def find(self, subject="google:ann"):
        return await find_person(self.connection, subject=subject, **self.scope)

    async def delete(self, found=None, places=PLACES, **more):
        return await delete_person(self.connection, schema=self.schema, found=found or await self.find(),
                                   declarations=places, stores=[self.store], holds=[self.hold], settle_seconds=0, **more)

    async def everything(self):
        rows = {}
        for table in (TABLE_USERS, "first_sign_in_people", "first_sign_in_log"):
            rows[table] = [str(dict(row)) for row in await self.connection.fetch(
                f"SELECT * FROM {self.schema}.{table} t ORDER BY t::text")]
        return rows


@pytest.fixture
async def world():
    asyncpg = pytest.importorskip("asyncpg")
    connection = await asyncpg.connect(DSN)
    it = _World(connection)
    await connection.execute(bundle_session_schema_sql(it.schema))
    await connection.execute(list_schema_sql(it.schema))
    try:
        await it.user("google:ann", "Ann@Example.org")
        await it.user("agent:1", provider="integration", own="google:ann")
        await it.listed("google:ann", "ann@example.org")
        await it.user("google:bob", "bob@example.org")
        await it.user("agent:2:google:ann", provider="integration", own="google:bob")
        await it.listed("google:bob", "bob@example.org", by="google:ann")
        yield it
    finally:
        await connection.execute(f"DROP SCHEMA {it.schema} CASCADE")
        await connection.close()


async def test_agents_are_theirs_by_the_recorded_owner_and_never_by_likeness(world):
    found = await world.find()
    assert (found.known, found.person.agents, found.person.addresses) == (True, ("agent:1",), ("ann@example.org",))


async def test_an_address_somebody_else_carries_too_is_left_alone_and_said(world):
    await world.user("linkedin:x", "ANN@example.org")
    found = await world.find()
    assert (found.person.addresses, found.shared_addresses) == ((), 1)


async def test_an_address_they_never_confirmed_is_not_theirs(world):
    await world.user("google:cora", "dora@example.org", confirmed="false")
    assert (await world.find("google:cora")).person.addresses == ()


async def test_the_look_changes_nothing(world):
    before = await world.everything()
    report = await look_at_person(world.connection, schema=world.schema, found=await world.find(), declarations=PLACES,
                                  stores=[world.store])
    assert (report.before.total(DELETE), report.before.total(CLEAR), report.outside_before) == (3, 1, {"box": 2})
    assert not report.done and await world.everything() == before and world.log == []


async def test_the_person_goes_whole_and_the_other_one_is_unchanged_but_for_their_name(world):
    bob = [row for row in (await world.everything())[TABLE_USERS] if "google:bob" in row]
    report = await world.delete()
    assert report.done
    assert (report.removed.deleted, report.removed.cleared) == (
        {TABLE_USERS: 2, "first_sign_in_people": 1}, {"first_sign_in_people": 1})
    assert (report.outside_removed, world.store.things) == ({"box": 2}, ["google:bob"])
    now = await world.everything()
    assert now[TABLE_USERS] == bob and len(bob) == 2
    assert len(now["first_sign_in_people"]) == 1 and NOBODY in now["first_sign_in_people"][0]
    assert world.log == ["hold", "files", "lift"]


async def test_a_second_run_finds_nothing(world):
    await world.delete()
    after = await world.everything()
    found = await world.find()
    report = await world.delete(found)
    assert (found.known, report.done, report.removed.deleted, report.removed.cleared, report.outside_removed) == (
        False, True, {}, {}, {"box": 0})
    assert await world.everything() == after


async def test_whoever_was_taken_off_keeps_the_one_entry_that_keeps_them_out(world):
    await world.connection.execute(
        f"UPDATE {world.schema}.first_sign_in_people SET kept_out = TRUE WHERE subject = 'google:ann'")
    report = await world.delete()
    assert report.done and report.after.total(KEEP) == 1


async def test_after_a_break_the_person_is_still_held_and_the_same_command_goes_on(world):
    world.store.fails = 1
    with pytest.raises(OSError):
        await world.delete()
    assert world.hold.held == {"google:ann"}
    found = await world.find()
    assert found.known and found.person.agents == ("agent:1",)   # the rows go last, so the way to everything is there
    assert (await world.delete(found)).done and world.hold.held == set()


async def test_what_was_written_just_before_the_hold_goes_with_a_further_try(world):
    remove, late = world.store.remove, ["google:ann"]

    async def remove_and_write(person):
        number = await remove(person)
        world.store.things += late
        late.clear()
        return number

    world.store.remove = remove_and_write
    report = await world.delete()
    assert report.done and report.outside_removed == {"box": 3} and world.log.count("files") == 2


async def test_when_something_keeps_coming_the_person_stays_held_and_it_is_not_called_done(world):
    remove = world.store.remove

    async def remove_and_write(person):
        number = await remove(person)
        world.store.things.append("google:ann")
        return number

    world.store.remove = remove_and_write
    report = await world.delete()
    assert not report.done and world.hold.held == {"google:ann"} and report.outside_after == {"box": 1}


async def test_an_undeclared_place_stops_it_before_the_hold(world):
    before = await world.everything()
    with pytest.raises(RemovalRefused):
        await world.delete(places=[Declaration("test", SIGN_IN)])
    assert await world.everything() == before and world.log == []
