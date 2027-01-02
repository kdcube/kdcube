# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The command: what it refuses, what it says, and that no output names the person."""

from __future__ import annotations

import io
import json

import pytest

from kdcube_ai_app.ops.person_data import Declaration
from kdcube_ai_app.ops.person_data import cli
from kdcube_ai_app.ops.person_data.part import Part, joined
from kdcube_ai_app.ops.person_data.person import BrokeOff
from kdcube_ai_app.ops.person_data.remove import RemovalRefused
from kdcube_ai_app.ops.person_data.stores import StoreRefused
from kdcube_ai_app.ops.person_data.tests.test_person import DSN, PLACES, world  # noqa: F401 - the same made-up people

needs_database = pytest.mark.skipif(not DSN, reason="needs KDCUBE_TEST_POSTGRES_DSN")


def _parts(world, *more):
    return joined(world.schema, [Part(PLACES[0], [world.store], [world.hold]), *more], silent=["quiet"])


async def _run(world, parts, subject="google:ann", **more):
    said = []
    code = await cli.run(world.connection, parts, **world.scope, subject=subject, say=said.append, settle_seconds=0,
                         **{"delete": False, **more})
    return code, said[0]


@needs_database
@pytest.mark.asyncio
async def test_look_says_the_number_that_delete_wants_and_nothing_names_them(world):  # noqa: F811
    before = await world.everything()
    code, said = await _run(world, _parts(world))
    assert (code, said["total"], said["apps_that_say_nothing"]) == (cli.LEFT, 6, ["quiet"])
    assert world.schema not in said["schemas_nobody_looked_into"]
    assert await world.everything() == before
    with pytest.raises(RemovalRefused, match="finds 6 now, not 5"):
        await _run(world, _parts(world), delete=True, expect=5)
    assert await world.everything() == before and world.log == []
    code, done = await _run(world, _parts(world), delete=True, expect=6)
    assert (code, done["done"]) == (cli.DONE, True)
    assert (await _run(world, _parts(world)))[0] == cli.DONE
    for name in ("google:ann", "agent:1", "ann@example.org", "google:bob"):
        assert name not in json.dumps([said, done]).lower()


@needs_database
@pytest.mark.asyncio
async def test_a_schema_nobody_speaks_of_is_named(world):  # noqa: F811
    await world.connection.execute(f"CREATE SCHEMA {world.schema}_more; CREATE TABLE {world.schema}_more.things (who text)")
    try:
        _, said = await _run(world, _parts(world))
        assert f"{world.schema}_more" in said["schemas_nobody_looked_into"]
    finally:
        await world.connection.execute(f"DROP SCHEMA {world.schema}_more CASCADE")


@needs_database
@pytest.mark.asyncio
async def test_while_another_command_hasnt_run_it_waits_for_a_word(world):  # noqa: F811
    await world.connection.execute(f"CREATE TABLE {world.schema}.other_things (who text)")
    await world.connection.execute(f"INSERT INTO {world.schema}.other_things VALUES ('google:ann')")
    parts = _parts(world, Part(Declaration("elsewhere", (), {"other_": "the other command"})))
    with pytest.raises(RemovalRefused, match="run that one first"):
        await _run(world, parts, delete=True, expect=6)
    assert world.log == []
    assert (await _run(world, parts, delete=True, expect=6, others_done=True))[0] == cli.DONE


@pytest.mark.parametrize("given", [["delete", "--tenant", "t", "--project", "p"],
                                   ["look", "--tenant", "t", "--project", "p", "--elsewhere", "x"],
                                   ["look", "--project", "p"]])
def test_half_a_command_is_no_command(given):
    with pytest.raises(SystemExit) as no:
        cli.main(given)
    assert no.value.code == cli.REFUSED


@pytest.mark.parametrize("raised, code, words", [
    (RemovalRefused("another tenant"), cli.REFUSED, "refused: another tenant"),
    (BrokeOff("a row"), cli.LEFT, "stays out"),
    (ValueError("google:ann is wrong"), cli.LEFT, "ValueError")])
def test_what_went_wrong_is_said_without_the_person(monkeypatch, capsys, raised, code, words):
    async def inside(known, subject):
        assert subject == "google:ann"
        raise raised

    monkeypatch.setattr(cli, "_inside", inside)
    monkeypatch.setattr("sys.stdin", io.StringIO("google:ann\n"))
    monkeypatch.setattr(cli.logging, "disable", lambda level: None)
    assert cli.main(["look", "--tenant", "t", "--project", "p"]) == code
    said = capsys.readouterr()
    assert words in said.err and "google:ann" not in said.err + said.out


@pytest.mark.parametrize("typed", ["", " \n", "google:ann google:bob"])
def test_no_id_or_two_are_refused(monkeypatch, typed):
    monkeypatch.setattr("sys.stdin", io.StringIO(typed))
    monkeypatch.setattr(cli.logging, "disable", lambda level: None)
    monkeypatch.setattr(cli, "_inside", lambda *_: pytest.fail("it went on"))
    assert cli.main(["look", "--tenant", "t", "--project", "p"]) == cli.REFUSED


@needs_database
@pytest.mark.asyncio
async def test_what_is_left_and_what_stops_after_the_hold_is_never_called_done(world):  # noqa: F811
    async def nothing(person):
        return 0

    world.store.remove = nothing
    code, said = await _run(world, _parts(world), delete=True, expect=6)
    assert (code, said["done"], said["outside_left"], said["deleted"]) == (cli.LEFT, False, {"box": 2}, {})

    async def refuses(person):
        raise StoreRefused("an id")

    world.store.remove = refuses
    with pytest.raises(BrokeOff, match="an id"):
        await _run(world, _parts(world), delete=True, expect=6)   # the same number: the agent is still known
    assert world.hold.held == {"google:ann"}


@needs_database
@pytest.mark.asyncio
async def test_files_kept_on_purpose_are_said_with_their_reason_also_when_all_else_is_gone(world):  # noqa: F811
    async def two(person):
        return 2
    world.store.mentioned, world.store.mentioned_why = two, "others lean on them"
    kept = {world.store.name: {"files": 2, "why": "others lean on them"}}
    _, said = await _run(world, _parts(world))
    code, done = await _run(world, _parts(world), delete=True, expect=said["total"])
    assert said["stays_with_their_name"] == done["stays_with_their_name"] == kept
    assert code == cli.DONE and done["done"]
