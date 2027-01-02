# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The look before one person's data is deleted, on a real PostgreSQL (``KDCUBE_TEST_POSTGRES_DSN``)."""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import uuid

import pytest

from kdcube_ai_app.ops.person_data import (CLEAR, DELETE, KEEP, Declaration, Match, PersonIdentities, Rule, Table,
                                           Via, look)
from kdcube_ai_app.ops.person_data.declaration import ADDRESS, HASH, PERSON
from kdcube_ai_app.ops.person_data.platform import PLATFORM

DSN = os.environ.get("KDCUBE_TEST_POSTGRES_DSN", "")
pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(not DSN, reason="needs KDCUBE_TEST_POSTGRES_DSN")]

ANN = PersonIdentities("ann-1", ("agent:x:ann-1",), ("Ann@Example.org",))
OWN = Rule(DELETE, "their own", (Match("owner"),))


class _Database:
    def __init__(self, connection, schema):
        self.connection, self.schema = connection, schema

    async def run(self, statement, *arguments):
        await self.connection.execute(statement.replace("@.", f"{self.schema}."), *arguments)

    async def look(self, *tables, person=ANN, **more):
        return await look(self.connection, schema=self.schema, person=person,
                          declarations=[Declaration("test", tables, **more)])


@pytest.fixture
async def database():
    asyncpg = pytest.importorskip("asyncpg")
    connection = await asyncpg.connect(DSN)
    schema = f"person_look_{uuid.uuid4().hex[:12]}"
    await connection.execute(f"CREATE SCHEMA {schema}")
    try:
        yield _Database(connection, schema)
    finally:
        await connection.execute(f"DROP SCHEMA {schema} CASCADE")
        await connection.close()


async def test_counts_the_person_and_their_agents_and_nobody_with_a_similar_id(database):
    await database.run("CREATE TABLE @.notes (owner text, body text)")
    await database.run("INSERT INTO @.notes VALUES ('ann-1','a'),('agent:x:ann-1','b'),('ann-10','c'),"
                       "('agent:y:ann-1','not a recorded agent'),('bob','nothing'),(NULL,'nobody')")
    result = await database.look(Table("notes", (OWN,), ("body",)))
    assert result.complete
    assert result.rows == {"notes": {DELETE: 2}}


async def test_a_name_inside_somebody_elses_text_is_reported_and_not_counted_for_deletion(database):
    await database.run("CREATE TABLE @.notes (owner text, body text)")
    await database.run("INSERT INTO @.notes VALUES ('bob','write to ANN@example.org'),('ann-1','I am ann-1')")
    result = await database.look(Table("notes", (OWN,), ("body",)))
    assert result.rows == {"notes": {DELETE: 1}}
    assert result.mentioned == {"notes.body": 1}
    assert result.complete


async def test_an_undeclared_table_column_or_type_makes_the_look_incomplete(database):
    await database.run("CREATE TYPE @.mood AS ENUM ('good')")
    await database.run("CREATE TABLE @.notes (owner text, body text, felt @.mood, n int, at timestamptz)")
    await database.run("CREATE TABLE @.surprise (x text)")
    await database.run("CREATE VIEW @.seen AS SELECT owner FROM @.notes")
    result = await database.look(Table("notes", (OWN,)))
    assert result.unknown_tables == ["surprise"]
    assert result.unknown_columns == ["notes.body", "notes.felt"]
    assert not result.complete


async def test_a_find_in_a_column_declared_to_name_nobody_is_a_fault(database):
    await database.run("CREATE TABLE @.sums (kind text, dim text)")
    await database.run("INSERT INTO @.sums VALUES ('user','ann-1')")
    result = await database.look(Table("sums", (), (), ("kind", "dim")))
    assert result.wrongly_never == ["sums.dim"]
    assert not result.complete


async def test_a_declared_column_that_is_missing_is_incomplete_and_a_missing_table_is_only_named(database):
    await database.run("CREATE TABLE @.notes (owner text)")
    result = await database.look(Table("notes", (OWN,), ("body",)), Table("later", (OWN,)))
    assert result.missing_columns == ["notes.body"]
    assert result.missing_tables == ["later"]
    assert not result.complete
    assert (await database.look(Table("notes", (OWN,)), Table("later", (OWN,)))).complete


async def test_json_is_read_as_an_object_and_as_a_text_inside_json(database):
    await database.run("CREATE TABLE @.log (what jsonb)")
    line = json.dumps({"address": "ann@example.org", "deep": {"id": "ann-1"}})
    await database.run("INSERT INTO @.log VALUES ($1::jsonb), (to_jsonb($1::text)), ('\"plain\"'), ('[1]'), ('null')",
                       line)
    for match in (Match("what", ("address",), ADDRESS), Match("what", ("deep", "id"))):
        result = await database.look(Table("log", (Rule(CLEAR, "the log stays", (match,)),)))
        assert result.rows == {"log": {CLEAR: 2}}, match


async def test_an_address_is_found_however_it_was_written(database):
    await database.run("CREATE TABLE @.asked (address text)")
    await database.run("INSERT INTO @.asked VALUES ('ANN@example.ORG'),('ann@example.org'),('joann@example.org')")
    result = await database.look(Table("asked", (Rule(DELETE, "theirs", (Match("address", form=ADDRESS),)),)))
    assert result.rows == {"asked": {DELETE: 2}}


async def test_the_first_rule_that_fits_counts_so_a_row_is_counted_once(database):
    await database.run("CREATE TABLE @.people (owner text, by_whom text, out boolean, paid text)")
    await database.run("INSERT INTO @.people VALUES ('ann-1','ann-1',true,''),('ann-1','bob',false,''),"
                       "('bob','ann-1',true,''),('ann-1','',NULL,'invoice')")
    result = await database.look(Table("people", (
        Rule(KEEP, "stays out", (Match("owner"),), (("out", "true"),)),
        Rule(KEEP, "a payment", (Match("owner"),), (("paid", None),)),
        OWN, Rule(CLEAR, "pressed", (Match("by_whom"),)))))
    assert result.rows == {"people": {KEEP: 2, DELETE: 1, CLEAR: 1}}


async def test_rows_that_hang_on_theirs_are_followed_over_two_steps(database):
    await database.run("CREATE TABLE @.cards (id int, owner_hash text)")
    await database.run("CREATE TABLE @.keys (id text, card int)")
    await database.run("CREATE TABLE @.uses (key text, what text)")
    await database.run("INSERT INTO @.cards VALUES (1,$1),(2,'other')", hashlib.sha256(b"ann-1").hexdigest())
    await database.run("INSERT INTO @.keys VALUES ('k1',1),('k2',2)")
    await database.run("INSERT INTO @.uses VALUES ('k1','a'),('k1','b'),('k2','c'),(NULL,'d')")
    result = await database.look(
        Table("cards", (Rule(DELETE, "theirs", (Match("owner_hash", form=HASH),)),)),
        Table("keys", (Rule(DELETE, "hangs", (Via("card", "cards", "id"),)),), ("id",)),
        Table("uses", (Rule(DELETE, "hangs", (Via("key", "keys", "id"),)),), ("what",)))
    assert result.rows == {"cards": {DELETE: 1}, "keys": {DELETE: 1}, "uses": {DELETE: 2}}


async def test_a_packed_binary_column_is_searched_for_the_id_and_its_hash(database):
    await database.run("CREATE TABLE @.packed (document bytea)")
    await database.run("INSERT INTO @.packed VALUES ($1),($2),($3)", b'{"who":"ann-1"}',
                       hashlib.sha256(b"ann-1").hexdigest().encode(), b'{"who":"bob"}')
    result = await database.look(Table("packed", (), ("document",)))
    assert result.mentioned == {"packed.document": 2}


async def test_an_agents_id_does_not_count_where_only_the_person_is_meant(database):
    await database.run("CREATE TABLE @.accounts (record jsonb)")
    await database.run("""INSERT INTO @.accounts VALUES ('{"by":"ann-1"}'),('{"by":"agent:x:ann-1"}')""")
    result = await database.look(Table("accounts", (Rule(DELETE, "theirs", (Match("record", ("by",), PERSON),)),)))
    assert result.rows == {"accounts": {DELETE: 1}}


async def test_the_result_names_nobody_and_another_components_tables_are_said(database):
    await database.run("CREATE TABLE @.board_items (owner text)")
    await database.run("CREATE TABLE @.notes (owner text)")
    await database.run("INSERT INTO @.notes VALUES ('ann-1')")
    result = await database.look(Table("notes", (OWN,)), elsewhere={"board_": "the board"})
    assert result.elsewhere == {"the board": 1}
    told = json.dumps(result.to_dict()).lower()
    assert not [needle for needle in ANN.needles() if needle in told]


@pytest.mark.parametrize("given", [("",), (" ",), ("ann-1", ("",)), ("ann-1", (), (" ",))])
async def test_an_empty_identity_is_refused(given):
    with pytest.raises(ValueError):
        PersonIdentities(*given)


async def test_every_table_and_column_the_platform_makes_is_declared(database):
    """A new table or text column fails here until somebody says whether it can name a person."""
    import kdcube_ai_app
    from kdcube_ai_app.auth.bundle.first_sign_in_store import list_schema_sql
    from kdcube_ai_app.auth.bundle.session_schema import bundle_session_schema_sql
    from kdcube_ai_app.auth.platform_session_schema import platform_session_schema_sql

    sql = pathlib.Path(kdcube_ai_app.__file__).parent / "ops/deployment/sql/chatbot/deploy-kdcube-proj-schema.sql"
    await database.connection.execute("CREATE EXTENSION IF NOT EXISTS vector")
    await database.connection.execute(sql.read_text().replace("<SCHEMA>", database.schema))
    for made in (list_schema_sql, bundle_session_schema_sql, platform_session_schema_sql):
        await database.connection.execute(made(database.schema))
    result = await look(database.connection, schema=database.schema, person=ANN, declarations=[PLATFORM])
    assert result.complete, result.to_dict()
    assert result.rows == {}


async def test_rows_that_stay_on_purpose_are_counted_once_each_with_their_reason(database):
    await database.run("CREATE TABLE @.log (scope text, entry text)")
    await database.run("INSERT INTO @.log VALUES ('ann-1','by ann-1'),('x','for Ann@Example.org'),('bob','bob')")
    result = await database.look(Table("log", (), ("scope", "entry"), stays="it is sealed"))
    assert result.complete and result.total(DELETE) == 0
    assert result.stays == {"log": {"rows": 2, "why": "it is sealed"}}
    assert (await database.look(Table("log", (), ("scope", "entry")))).stays == {}
