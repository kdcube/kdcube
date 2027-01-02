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
from kdcube_ai_app.ops.person_data import CLEAR, DELETE, KEEP, Declaration, Match, Rule, Table
from kdcube_ai_app.ops.person_data.account import AccountHold
from kdcube_ai_app.ops.person_data.part import Part, PersonDataContext, joined, part_of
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
        return await delete_person(self.connection, places={self.schema: places}, found=found or await self.find(),
                                   stores=[self.store], holds=[self.hold], settle_seconds=0, **more)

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


async def test_a_removed_sign_in_keeps_its_mark_and_an_account_only_switched_off_does_not(world):
    """The platform's own removal writes the mark; what an older version only marked as deleted still holds the person."""
    from kdcube_ai_app.auth.bundle.session_store import PostgresBundleSessionStore, RemovedIdentity

    class _OneConnection:
        def acquire(self):
            return self

        async def __aenter__(self):
            return world.connection

        async def __aexit__(self, *_):
            return None

    await PostgresBundleSessionStore(pg_pool=_OneConnection(), **world.scope).remove_user(
        "google:ann", identities=[RemovedIdentity("issuer", "google", "ann", delete_upstream=True)], requested_by="app@1-0")
    row = f"SELECT state, record FROM {world.schema}.{TABLE_USERS} WHERE subject = $1"
    mark = dict(await world.connection.fetchrow(row, "google:ann"))
    report = await world.delete()
    assert report.done and report.agents == 1 and report.after.rows[TABLE_USERS] == {KEEP: 1}
    assert dict(await world.connection.fetchrow(row, "google:ann")) == mark
    assert await world.connection.fetchrow(row, "agent:1") is None

    await world.user("google:cora", "cora@example.org")
    await world.connection.execute(f"UPDATE {world.schema}.{TABLE_USERS} SET state = 'deleted' WHERE subject = 'google:cora'")
    assert (await world.delete(await world.find("google:cora"))).done
    assert await world.connection.fetchrow(row, "google:cora") is None


async def test_where_they_sign_in_is_named_also_without_an_account(world):
    assert (await world.find()).provider == "google"
    assert (await world.find("cognito:nobody")).provider == "cognito"


async def test_the_look_changes_nothing(world):
    before = await world.everything()
    report = await look_at_person(world.connection, places={world.schema: PLACES}, found=await world.find(),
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


async def _second_schema(world):
    """A schema of its own for one component's log, as an app may have one."""
    name = world.schema + "_log"
    await world.connection.execute(f'CREATE SCHEMA "{name}"')
    await world.connection.execute(f'CREATE TABLE "{name}".decisions (id text PRIMARY KEY, who text, note text)')
    await world.connection.execute(
        f'INSERT INTO "{name}".decisions VALUES ($1,$2,$3),($4,$5,$6)', "1", "google:ann", "x", "2", "google:bob",
        "asked by google:ann")
    return name


LOG = Declaration("log", (Table("decisions", (Rule(DELETE, "their own", (Match("who"),)),), ("note",), ("id",)),))


async def test_a_second_schema_goes_in_the_same_transaction_and_is_named_in_the_result(world):
    name = await _second_schema(world)
    try:
        places = {world.schema: PLACES, name: [LOG]}
        broken = {world.schema: PLACES, name: [Declaration("log", (*LOG.tables, Table("gone", LOG.tables[0].rules)))]}
        found, before = await world.find(), await world.everything()
        world.connection = _BreaksAt(world.connection, f'FROM "{name}"."decisions"')
        with pytest.raises(OSError):
            await _run(world, found, places)
        assert await world.everything() == before   # the first schema's rows came back
        world.connection = world.connection.real
        report = await _run(world, found, broken)
        assert report.done and report.removed.deleted[f"{name}.decisions"] == 1
        assert report.after.mentioned[f"{name}.decisions.note"] == 1 and f"{name}.gone" in report.after.missing_tables
        assert await world.connection.fetchval(f'SELECT string_agg(id, \',\') FROM "{name}".decisions') == "2"
    finally:
        await world.connection.execute(f'DROP SCHEMA "{name}" CASCADE')


class _BreaksAt:
    """The connection, until a row of the second schema is to be deleted."""

    def __init__(self, real, words):
        self.real, self.words = real, words

    def __getattr__(self, name):
        return getattr(self.real, name)

    async def fetchval(self, query, *arguments):
        if "DELETE" in query and self.words in query:
            raise OSError("the database")
        return await self.real.fetchval(query, *arguments)


async def _run(world, found, places):
    return await delete_person(world.connection, places=places, found=found, stores=[world.store], holds=[world.hold],
                               settle_seconds=0)


async def test_what_another_command_deletes_is_counted_apart_and_never_touched(world):
    await world.connection.execute(f"CREATE TABLE {world.schema}.other_things (who text, n int)")
    await world.connection.execute(f"INSERT INTO {world.schema}.other_things VALUES ('google:ann',1),('google:bob',2)")
    places = [*PLACES, Declaration("elsewhere", (), {"other_": "the other app's own command"})]
    report = await world.delete(places=places)
    assert report.done and report.after.elsewhere_rows == {"the other app's own command": 1}
    assert await world.connection.fetchval(f"SELECT count(*) FROM {world.schema}.other_things") == 2


async def test_the_accounts_are_off_before_the_sessions_end_and_nobody_elses(world):
    seen = []

    class Sessions:
        async def invalidate_user(self, subject):
            seen.append((subject, await world.connection.fetchval(
                f"SELECT disabled FROM {world.schema}.{TABLE_USERS} WHERE subject = $1", subject)))
            return 0

    hold = AccountHold(world.connection, Sessions(), **world.scope)
    await hold.hold((await world.find()).person)
    await hold.hold((await world.find()).person)
    assert seen == [("google:ann", True), ("agent:1", True)] * 2
    rows = await world.connection.fetch(
        f"SELECT subject, disabled, record->>'disabled' AS said, revision FROM {world.schema}.{TABLE_USERS} ORDER BY 1")
    assert [tuple(row) for row in rows] == [("agent:1", True, "true", 2), ("agent:2:google:ann", False, None, 1),
                                            ("google:ann", True, "true", 2), ("google:bob", False, None, 1)]


async def test_an_app_hands_in_its_part_and_one_that_says_nothing_is_named(world):
    class App:
        async def person_data(self, context):
            return Part(LOG, stores=[world.store], more_schemas=[f"{context.schema}_log"])

    context = PersonDataContext(**world.scope, schema=world.schema, pool=None, redis=None, settings=None)
    part = await part_of(App(), context)
    assert await part_of(object(), context) is None
    both = joined(world.schema, [Part(PLACES[0]), part], silent=["quiet"])
    assert both.places == {world.schema: (PLACES[0], LOG), world.schema + "_log": (LOG,)}
    assert (both.stores, both.silent) == ((world.store,), ("quiet",))
    with pytest.raises(ValueError, match="same name"):
        joined(world.schema, [part, part])


async def test_a_deployment_that_never_had_the_sign_in_list_finds_the_person_by_their_record(world):
    for table in ("first_sign_in_people", "first_sign_in_log"):
        await world.connection.execute(f"DROP TABLE {world.schema}.{table} CASCADE")
    found = await world.find()
    assert found.person.addresses == ("ann@example.org",) and found.person.agents == ("agent:1",)
    await world.user("google:cat", "ann@example.org")
    found = await world.find()
    assert found.person.addresses == () and found.shared_addresses == 1


async def test_accounts_go_after_the_sessions_that_point_to_them(world):
    """The account is declared first here; the database itself says which one has to go first."""
    for number, subject in enumerate(("google:ann", "agent:1", "google:bob")):
        await world.connection.execute(
            f"INSERT INTO {world.schema}.kdcube_bundle_sessions (session_id, subject, token_sha256, record,"
            " issued_at, idle_expires_at, hard_expires_at, last_seen_at)"
            " VALUES ($1,$2,$3,'{}'::jsonb,now(),now() + interval '1 hour',now() + interval '1 day',now())",
            f"s{number}", subject, str(number) * 64)
    report = await world.delete()
    assert report.done and report.removed.deleted["kdcube_bundle_sessions"] == 2
    assert [row["subject"] for row in await world.connection.fetch(
        f"SELECT subject FROM {world.schema}.kdcube_bundle_sessions")] == ["google:bob"]


async def test_an_agent_without_a_recorded_owner_is_found_by_its_id_and_only_by_its_own_person(world):
    for subject in ("ann", "google:ann", "x:ann"):
        if subject != "google:ann":
            await world.user(subject)
        await world.user(f"integration:app:{subject}", provider="integration")
        await world.connection.execute(
            f"UPDATE {world.schema}.{TABLE_USERS} SET record = record || '{{\"provider_subject\": null}}' "
            "WHERE subject = $1", f"integration:app:{subject}")
    await world.user("integration:app:lent:google:ann", provider="integration", own="google:bob")
    assert (await world.find("google:ann")).person.agents == ("agent:1", "integration:app:google:ann")
    assert (await world.find("ann")).person.agents == ("integration:app:ann",)
    assert (await world.find("x:ann")).person.agents == ("integration:app:x:ann",)
