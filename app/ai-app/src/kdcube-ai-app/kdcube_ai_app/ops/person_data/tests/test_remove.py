# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""One person's rows go, everybody else's stay as they were, on a real PostgreSQL (``KDCUBE_TEST_POSTGRES_DSN``)."""

from __future__ import annotations

import hashlib
import json

import pytest

from kdcube_ai_app.ops.person_data import (CLEAR, DELETE, KEEP, Declaration, Match, PersonIdentities, Rule, Table,
                                           Via, remove_rows)
from kdcube_ai_app.ops.person_data.declaration import ADDRESS, HASH
from kdcube_ai_app.ops.person_data.remove import NOBODY, RemovalRefused
from kdcube_ai_app.ops.person_data.tests.test_look import ANN, OWN, database, pytestmark  # noqa: F401


async def _remove(database, *tables, person=ANN):
    return await remove_rows(database.connection, schema=database.schema, person=person,
                             declarations=[Declaration("test", tables)])


async def _all(database, table, order="1"):
    rows = await database.connection.fetch(f"SELECT * FROM {database.schema}.{table} ORDER BY {order}")
    return [tuple(row) for row in rows]


async def test_their_rows_go_and_nobody_elses_and_a_second_run_finds_nothing(database):
    await database.run("CREATE TABLE @.notes (owner text, body text)")
    await database.run("INSERT INTO @.notes VALUES ('ann-1','a'),('agent:x:ann-1','b'),('ann-10','c'),"
                       "('agent:y:ann-1','d'),('bob','about ann-1'),(NULL,'e')")
    table = Table("notes", (OWN,), ("body",))
    others = [row for row in await _all(database, "notes", "2") if row[1] not in ("a", "b")]
    assert (await _remove(database, table)).deleted == {"notes": 2}
    assert await _all(database, "notes", "2") == others
    again = await _remove(database, table)
    assert (again.deleted, again.cleared) == ({}, {})


async def test_what_hangs_on_their_rows_goes_first_over_two_steps_and_with_foreign_keys(database):
    await database.run("CREATE TABLE @.cards (id int PRIMARY KEY, owner_hash text)")
    await database.run("CREATE TABLE @.keys (id text PRIMARY KEY, card int REFERENCES @.cards)")
    await database.run("CREATE TABLE @.uses (key text REFERENCES @.keys, what text)")
    await database.run("INSERT INTO @.cards VALUES (1,$1),(2,'other')", hashlib.sha256(b"ann-1").hexdigest())
    await database.run("INSERT INTO @.keys VALUES ('k1',1),('k2',2)")
    await database.run("INSERT INTO @.uses VALUES ('k1','a'),('k1','b'),('k2','c')")
    removed = await _remove(
        database,
        Table("cards", (Rule(DELETE, "theirs", (Match("owner_hash", form=HASH),)),)),
        Table("keys", (Rule(DELETE, "hangs", (Via("card", "cards", "id"),)),), ("id",)),
        Table("uses", (Rule(DELETE, "hangs", (Via("key", "keys", "id"),)),), ("what",)))
    assert removed.deleted == {"cards": 1, "keys": 1, "uses": 2}
    assert await _all(database, "uses") == [("k2", "c")]


async def test_a_row_that_stays_loses_the_name_everywhere_in_it_and_a_longer_id_is_left_alone(database):
    await database.run("CREATE TABLE @.log (who text, what jsonb, wrapped jsonb, tags text[], path text, n int)")
    line = {"address": "Ann@Example.org", "deep": [{"id": "ann-1"}, "ann-10", "xann-1"], "count": 3}
    await database.run("INSERT INTO @.log VALUES ('ann-1',$1::jsonb,to_jsonb($1::text),$2,'a/ann-1/ann-10/f.txt',7),"
                       "('bob',$1::jsonb,to_jsonb($1::text),$2,'a/ann-1/f.txt',8)",
                       json.dumps(line), ["ann-1", "joann@example.org", "ann@example.org.uk"])
    bob = (await _all(database, "log", "n"))[1]
    removed = await _remove(database, Table(
        "log", (Rule(CLEAR, "the log stays", (Match("who"),)),), ("what", "wrapped", "tags", "path")))
    assert (removed.cleared, removed.deleted) == ({"log": 1}, {})
    who, what, wrapped, tags, path, n = (await _all(database, "log", "n"))[0]
    expected = {"address": NOBODY, "deep": [{"id": NOBODY}, "ann-10", "xann-1"], "count": 3}
    assert (who, json.loads(what), json.loads(json.loads(wrapped)), n) == (NOBODY, expected, expected, 7)
    assert (tags, path) == ([NOBODY, "joann@example.org", "ann@example.org.uk"], f"a/{NOBODY}/ann-10/f.txt")
    assert (await _all(database, "log", "n"))[1] == bob


async def test_the_first_rule_decides_also_when_a_later_one_would_fit_after_the_change(database):
    await database.run("CREATE TABLE @.people (owner text, by_whom text, out boolean, n int)")
    await database.run("INSERT INTO @.people VALUES ('ann-1','ann-1',true,1),('ann-1','ann-1',false,2),"
                       "('bob','ann-1',false,3),('bob','eve',false,4)")
    removed = await _remove(database, Table("people", (
        Rule(KEEP, "stays out", (Match("owner"),), (("out", "true"),)),
        Rule(CLEAR, "pressed", (Match("by_whom"),)), OWN)))
    assert (removed.deleted, removed.cleared) == ({}, {"people": 2})
    assert await _all(database, "people", "n") == [
        ("ann-1", "ann-1", True, 1), (NOBODY, NOBODY, False, 2), ("bob", NOBODY, False, 3), ("bob", "eve", False, 4)]


async def test_when_one_thing_cannot_be_done_nothing_is(database):
    await database.run("CREATE TABLE @.cards (id int PRIMARY KEY, owner text)")
    await database.run("CREATE TABLE @.held (card int REFERENCES @.cards)")
    await database.run("CREATE TABLE @.notes (owner text)")
    await database.run("INSERT INTO @.cards VALUES (1,'ann-1')")
    await database.run("INSERT INTO @.held VALUES (1)")
    await database.run("INSERT INTO @.notes VALUES ('ann-1')")
    with pytest.raises(Exception, match="foreign key"):
        await _remove(database, Table("notes", (OWN,)), Table("cards", (OWN,)), Table("held"))
    assert (await _all(database, "notes"), await _all(database, "cards")) == ([("ann-1",)], [(1, "ann-1")])


async def test_tables_that_hang_on_each_other_are_refused(database):
    with pytest.raises(RemovalRefused, match="a, b"):
        await _remove(database, Table("a", (Rule(DELETE, "x", (Via("i", "b", "i"),)),)),
                      Table("b", (Rule(DELETE, "x", (Via("i", "a", "i"),)),)))


async def test_rows_of_a_partitioned_table_are_found_in_each_part(database):
    await database.run("CREATE TABLE @.calls (day int, owner text) PARTITION BY LIST (day)")
    await database.run("CREATE TABLE @.calls_1 PARTITION OF @.calls FOR VALUES IN (1)")
    await database.run("CREATE TABLE @.calls_2 PARTITION OF @.calls FOR VALUES IN (2)")
    # The same place in both parts: only the part tells them apart.
    await database.run("INSERT INTO @.calls VALUES (1,'ann-1'),(1,'bob'),(2,'bob'),(2,'ann-1')")
    assert (await _remove(database, Table("calls", (OWN,)))).deleted == {"calls": 2}
    assert await _all(database, "calls") == [(1, "bob"), (2, "bob")]


async def test_a_name_in_a_kind_of_column_nobody_can_rewrite_stops_it(database):
    await database.run("CREATE TABLE @.odd (who text, seen xml)")
    await database.run("INSERT INTO @.odd VALUES ('ann-1','<a>ann-1</a>')")
    with pytest.raises(RemovalRefused, match="odd.seen"):
        await _remove(database, Table("odd", (Rule(CLEAR, "stays", (Match("who"),)),), ("seen",)))
    assert (await _all(database, "odd", "who"))[0][0] == "ann-1"


async def test_an_address_goes_however_it_was_written(database):
    await database.run("CREATE TABLE @.asked (address text, by_whom text)")
    await database.run("INSERT INTO @.asked VALUES ('ANN@example.ORG','bob'),('joann@example.org','Ann@example.org')")
    theirs = Rule(DELETE, "theirs", (Match("address", form=ADDRESS),))
    pressed = Rule(CLEAR, "pressed", (Match("by_whom", form=ADDRESS),))
    removed = await _remove(database, Table("asked", (theirs, pressed)))
    assert (removed.deleted, removed.cleared) == ({"asked": 1}, {"asked": 1})
    assert await _all(database, "asked") == [("joann@example.org", NOBODY)]


async def test_the_record_of_an_archived_file_stays_and_its_path_names_nobody_also_as_a_link(database):
    from kdcube_ai_app.ops.person_data.platform import CONVERSATIONS

    tables = [table for table in CONVERSATIONS if table.name.startswith("conv_archive_deletion")]
    await database.run("CREATE TABLE @.conv_archive_deletions (deletion_id text PRIMARY KEY, actor text, scope jsonb, "
                       "reason text, error text, state text)")
    await database.run("CREATE TABLE @.conv_archive_deletion_objects (deletion_id text REFERENCES "
                       "@.conv_archive_deletions, key text, kind text, sha256 text, state text, PRIMARY KEY (deletion_id, key))")
    await database.run("""INSERT INTO @.conv_archive_deletions VALUES ('d1','job','{"user_id":"google:1"}','','','completed'),
                       ('d2','job','{"user_id":"google:12"}','','','completed')""")
    await database.run("""INSERT INTO @.conv_archive_deletion_objects SELECT d, key, 'body', '', 'deleted' FROM (VALUES
                       ('d1','c/google:1/talk/a.json'),('d1','c/google:1/talk/b.json'),('d1','s3://b/google%3A1/talk/c.json'),
                       ('d2','c/google:12/talk/a.json'),('d2','s3://b/google%3A12/talk/c.json')) v(d, key)""")
    removed = await _remove(database, *tables, person=PersonIdentities("google:1"))
    assert removed.cleared == {"conv_archive_deletion_objects": 3, "conv_archive_deletions": 1}
    assert [row[1] for row in await _all(database, "conv_archive_deletion_objects", "1, 2")] == [
        f"c/{NOBODY}/talk/a.json", f"c/{NOBODY}/talk/b.json", f"s3://b/{NOBODY}/talk/c.json",
        "c/google:12/talk/a.json", "s3://b/google%3A12/talk/c.json"]
