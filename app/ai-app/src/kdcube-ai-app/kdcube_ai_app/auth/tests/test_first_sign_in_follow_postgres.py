# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Taken off, a person's agents are held in Connection Hub; let in, only that hold goes. On PostgreSQL and Redis."""

from __future__ import annotations

import asyncio
import os
import time
from types import SimpleNamespace

import pytest
import pytest_asyncio

pytest.importorskip("connection_hub.delegated_credentials.cards.holds", reason="this Connection Hub can't hold a person yet")

from connection_hub.delegated_credentials.cards.cache import DelegatedCardRuntimeCache
from connection_hub.delegated_credentials.cards.holds import also_held_by, hold_grantor, rebuild_holds
from connection_hub.delegated_credentials.cards.store import BundleStorageDelegatedCardStore, subject_hash_for
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials import serving
from kdcube_ai_app.auth.bundle import first_sign_in_admin as admin
from kdcube_ai_app.auth.bundle import first_sign_in_follow as module
from kdcube_ai_app.auth.bundle.first_sign_in import FirstSignIn
from kdcube_ai_app.auth.bundle.first_sign_in_store import FirstSignInStore, platform_subject_forms
from kdcube_ai_app.auth.bundle.session_schema import TABLE_USERS
from kdcube_ai_app.auth.bundle.sessions import BundleSessionAuthority, BundleSessionError
from kdcube_ai_app.auth.tests.test_bound_session_issuance_store import store  # noqa: F401
from kdcube_ai_app.auth.AuthManager import AuthenticationError
from kdcube_ai_app.auth.bundle.login_lane import PlatformSessionBackend
from kdcube_ai_app.auth.bundle.platform_principal import PlatformPrincipalResolution
from kdcube_ai_app.auth.tests.test_platform_principal import _identity
from kdcube_ai_app.auth.tests.test_bundle_sessions import FakeRedis

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(not os.environ.get("REDIS_URL"), reason="REDIS_URL is not set")]
ACTOR, MAIL = "administrator@example.test", "person@example.test"
PERSON = "provider:one"


class _World:
    def __init__(self, sessions, people, redis, cards):
        self.sessions, self.people, self.redis, self.cards = sessions, people, redis, cards
        self.cache = DelegatedCardRuntimeCache(redis, tenant=people.tenant, project=people.project)
        self.authority = BundleSessionAuthority(
            tenant=people.tenant, project=people.project, authority_store=sessions, redis=FakeRedis(), secret="test")

    async def register(self, subject, mail, **more):
        provider, _, own = subject.rpartition(":")
        await self.authority.register_user(sub=subject, username=own, email=mail, provider=provider or "provider",
                                           provider_subject=own, **more)

    async def follow(self, people=None, *, only=None):
        return await module.follow(people or self.people, sessions=self.sessions, redis=self.redis, only=only)

    async def take_off(self, **who):
        async def end(accounts, **more):
            return sum([await self.sessions.invalidate_user(one, **({"only_off": True} | more)) for one in accounts])

        return await admin.take_off(self.people, ACTOR, end_sessions=end, follow=self.follow, **who)

    async def let_in(self, **who):
        return await admin.add_address(self.people, ACTOR, follow=self.follow, **who)

    async def held(self, subject):
        return await self.cache.grantor_is_held(subject_hash_for(subject))

    async def off(self, subject):
        async with self.sessions._pool.acquire() as connection:
            return await connection.fetchval(
                f"SELECT disabled FROM {self.sessions.schema}.{TABLE_USERS} WHERE subject = $1", subject)

    def has_file(self, subject):
        """The Hub's own durable note of this list's hold, whatever the list itself says now."""
        return (self.cards.root / "holds" / module.HOLD_SOURCE / f"{subject_hash_for(subject)}.json").exists()

    async def row(self, subject):
        return next(one for one in (await self.people.read_state())["people"] if one["person"] == subject)


@pytest_asyncio.fixture
async def world(store, tmp_path, monkeypatch):  # noqa: F811
    import redis.asyncio as redis_asyncio

    cards = BundleStorageDelegatedCardStore(tmp_path)
    monkeypatch.setattr(serving, "delegated_card_store", lambda **_scope: cards)
    people = FirstSignInStore(pool=store._pool, tenant=store.tenant, project=store.project)
    await people.ensure_schema()
    await people.seed(FirstSignIn(known_only=True, places=5))
    redis = redis_asyncio.from_url(os.environ["REDIS_URL"])
    made = _World(store, people, redis, cards)
    module.known_to_hub(people)
    await rebuild_holds(made.cache, cards)
    await made.register(PERSON, MAIL)
    try:
        yield made
    finally:
        also_held_by(module.HOLD_SOURCE, None)
        task = module._again.pop(people.schema, None)
        if task is not None:
            task.cancel()
        async for key in redis.scan_iter(f"{people.tenant}:*"):
            await redis.delete(key)
        await redis.aclose()


async def test_taken_off_both_forms_are_held_and_let_in_frees_them(world):
    said = await world.take_off(address=MAIL)
    assert said["failed_step"] is None and said["person"]["was_in"]
    assert (await world.held("provider:one"), await world.held("one"), await world.held("two")) == (True, True, False)
    assert await world.off(PERSON) is True and (await world.row(PERSON))["unfinished"] is False
    assert "error" not in await world.let_in(address=MAIL)
    assert (await world.held("provider:one"), await world.held("one")) == (False, False)
    assert await world.off(PERSON) is False


async def test_letting_in_leaves_an_account_off_that_was_off_for_another_reason(world):
    await world.register("provider:off", "off@example.test", disabled=True)
    await world.take_off(address="off@example.test")
    await world.take_off(address="off@example.test")  # pressed twice: the first press's note stays
    await world.let_in(address="off@example.test")
    assert await world.off("provider:off") is True
    await world.take_off(address=MAIL)
    await world.take_off(address=MAIL)
    await world.let_in(address=MAIL)
    assert await world.off(PERSON) is False


async def test_letting_in_leaves_the_hold_of_another_source(world):
    await hold_grantor(world.cache, world.cards, subjects=[PERSON], source="another-app")
    await world.take_off(address=MAIL)
    await world.let_in(address=MAIL)
    assert await world.held(PERSON) is True and await world.held("one") is False


async def test_what_fails_stays_owed_is_shown_and_the_next_start_does_it(world, monkeypatch):
    with monkeypatch.context() as broken:
        broken.setattr(serving, "delegated_card_store", lambda **_scope: None)
        said = await world.take_off(address=MAIL)
    assert said["failed_step"] == "connections" and said["person"]["was_in"]
    assert await world.held(PERSON) is False and (await world.row(PERSON))["unfinished"] is True
    started = FirstSignInStore(pool=world.sessions._pool, tenant=world.people.tenant, project=world.people.project)
    await started.ensure_schema()
    assert await world.follow(started) == 0
    assert await world.held(PERSON) is True and (await world.row(PERSON))["unfinished"] is False


async def test_what_fails_is_tried_again_without_another_press_or_start(world, monkeypatch):
    monkeypatch.setattr(module, "AGAIN_SECONDS", (0.01,))
    with monkeypatch.context() as broken:
        broken.setattr(serving, "delegated_card_store", lambda **_scope: None)
        assert (await world.take_off(address=MAIL))["failed_step"] == "connections"
    await asyncio.wait_for(module._again[world.people.schema], 10)
    assert await world.held(PERSON) is True and (await world.row(PERSON))["unfinished"] is False


async def test_a_hold_lost_with_redis_before_its_file_is_made_again_from_the_list(world, monkeypatch):
    from connection_hub.delegated_credentials.cards import holds

    async def full(*_args):
        raise OSError("no space")

    with monkeypatch.context() as broken:
        broken.setattr(holds, "write_json_atomic", full)
        assert (await world.take_off(address=MAIL))["failed_step"] == "connections"
    await world.redis.delete(world.cache.holds_key())
    await rebuild_holds(world.cache, world.cards)
    assert await world.held(PERSON) is True and await world.held("one") is True  # the file never came to be; the list says it
    assert not list((world.cards.root / "holds").rglob("*.json"))
    assert await world.follow() == 0
    assert await world.held(PERSON) is True


async def test_while_the_list_cannot_be_read_nobody_is_called_free(world, monkeypatch):
    async def away():
        raise OSError("no database")

    await world.redis.delete(world.cache.holds_key())
    with monkeypatch.context() as broken:
        broken.setattr(world.people, "held_now", away)
        module.known_to_hub(world.people)
        with pytest.raises(OSError):
            await rebuild_holds(world.cache, world.cards)
    assert await world.held(PERSON) is None
    module.known_to_hub(world.people)
    await rebuild_holds(world.cache, world.cards)
    assert await world.held(PERSON) is False


async def test_an_account_switched_off_by_somebody_else_meanwhile_stays_off(world):
    await world.take_off(address=MAIL)
    await world.register(PERSON, MAIL, disabled=True)
    said = await world.let_in(address=MAIL)
    assert await world.off(PERSON) is True and said["still_off"] == 1
    assert await world.held(PERSON) is False


async def test_a_sign_in_or_a_change_of_the_name_leaves_the_note(world):
    await world.take_off(address=MAIL)
    await world.register(PERSON, MAIL, name="Another name")
    assert "still_off" not in await world.let_in(address=MAIL)
    assert await world.off(PERSON) is False


async def test_ids_of_two_providers_with_one_ending_stay_apart(world):
    await world.register("other:one", "second@example.test")
    await world.take_off(address=MAIL)
    assert (await world.held(PERSON), await world.held("other:one")) == (True, False)
    assert await world.held("one") is False  # it can be either of the two, so nobody loses an agent by it
    await world.take_off(address="second@example.test")
    await world.let_in(address=MAIL)
    assert (await world.held(PERSON), await world.held("other:one")) == (False, True)


async def test_one_person_under_both_forms_is_freed_only_when_neither_row_is_kept_out(world):
    await world.register("one", "old@example.test")
    await world.take_off(address=MAIL)
    await world.take_off(address="old@example.test")
    await world.let_in(address=MAIL)
    assert await world.held("one") is True and await world.held(PERSON) is True
    assert world.has_file("one")
    await world.let_in(address="old@example.test")
    assert await world.held("one") is False and await world.held(PERSON) is False


async def test_let_in_before_the_take_off_was_followed_ends_let_in(world, monkeypatch):
    with monkeypatch.context() as broken:
        broken.setattr(serving, "delegated_card_store", lambda **_scope: None)
        await world.take_off(address=MAIL)
    await world.let_in(address=MAIL)
    assert await world.held(PERSON) is False and (await world.row(PERSON))["unfinished"] is False


async def test_a_list_from_before_owes_its_holds_once(world):
    await world.take_off(address=MAIL)
    await world.register("provider:elsewhere", "elsewhere@example.test", disabled=True)  # off, and not by the list
    async with world.sessions._pool.acquire() as connection:
        await connection.execute(f"ALTER TABLE {world.people.schema}.first_sign_in_people "
                                 "DROP COLUMN pending")
        await connection.execute(f"UPDATE {world.sessions.schema}.{TABLE_USERS} SET record = record - 'disabled_by'")
    await world.redis.delete(world.cache.holds_key())
    for path in (world.cards.root / "holds").rglob("*.json"):
        path.unlink()
    await rebuild_holds(world.cache, world.cards)
    await world.people.ensure_schema()
    assert await world.follow() == 0 and await world.held(PERSON) is True
    assert world.has_file(PERSON) and world.has_file("one")
    await world.people.ensure_schema()
    assert (await world.row(PERSON))["unfinished"] is False  # the second start owes nothing
    said = await world.let_in(address=MAIL)  # the usual press brings back whom the older version took off
    assert await world.off(PERSON) is False and "still_off" not in said and await world.held(PERSON) is False
    async with world.sessions._pool.acquire() as connection:
        assert await connection.fetchval(f"SELECT record ? 'disabled_by' FROM {world.sessions.schema}.{TABLE_USERS} "
                                         "WHERE subject = 'provider:elsewhere'") is False
    assert await world.off("provider:elsewhere") is True


async def test_of_two_accounts_with_one_address_the_protected_one_stays(world):
    """The second account has a protected address of its own, and the shared one from the list's row."""
    await world.register("provider:two", "owner@example.test")
    assert (await world.people.admit(subject="provider:two", email=MAIL, email_verified=True, known_here=False)).admitted
    session = await world.authority.login(sub="provider:two", ttl_seconds=300)
    protected = frozenset({"owner@example.test"})
    said = await world.take_off(address=MAIL, protected=protected)
    assert "error" not in said and said["person"]["count"] == 1
    assert await world.held(PERSON) is True and await world.held("provider:two") is False
    assert await world.off("provider:two") is False and (await world.row("provider:two"))["kept_out"] is False
    assert await world.authority.validate_token(session.token)
    assert await world.take_off(person="provider:two", protected=protected) == {"error": "protected"}
    assert await world.take_off(address="owner@example.test", protected=protected) == {"error": "protected"}


async def _until(said, seconds=5.0):
    """How long it took until ``said`` was true."""
    began = time.monotonic()
    while not await said():
        assert time.monotonic() - began < seconds
        await asyncio.sleep(0.01)
    return time.monotonic() - began


async def test_a_take_off_waits_for_nothing_owed_for_somebody_else(world, monkeypatch):
    """An older change hangs in the middle, with its lock held. The new one is held, answered and noted meanwhile."""
    one, hangs, go_on = module._one, asyncio.Event(), asyncio.Event()

    async def slow_for_the_old(store, owed, **more):
        if owed.subject == "provider:old":
            hangs.set()
            await go_on.wait()
        return await one(store, owed, **more)

    await world.register("provider:old", "old@example.test")
    monkeypatch.setattr(module, "_one", slow_for_the_old)
    await world.people.take_off(address="old@example.test", subject=None, subjects=["provider:old"], actor=ACTOR)
    backlog = asyncio.create_task(world.follow())
    await asyncio.wait_for(hangs.wait(), 5)
    began = time.monotonic()
    said = await world.take_off(address=MAIL)
    assert time.monotonic() - began < 2 and said["failed_step"] is None
    assert await world.held(PERSON) is True and (await world.row(PERSON))["unfinished"] is False
    assert not backlog.done() and await world.held("provider:old") is False
    go_on.set()
    assert await backlog == 0 and await world.held("provider:old") is True


async def test_all_accounts_of_an_address_are_held_at_once_even_when_files_and_sessions_are_slow(world, monkeypatch):
    from connection_hub.delegated_credentials.cards import holds

    everybody = [PERSON, *(f"provider:more-{number}" for number in range(11))]
    for subject in everybody[1:]:
        await world.register(subject, MAIL)
    write = holds.write_json_atomic

    async def slow(*given):
        await asyncio.sleep(0.5)
        await write(*given)

    async def slow_sessions(accounts, **_more):
        await asyncio.sleep(1)
        return 0

    monkeypatch.setattr(holds, "write_json_atomic", slow)
    press = asyncio.create_task(admin.take_off(
        world.people, ACTOR, address=MAIL, end_sessions=slow_sessions, follow=world.follow))

    async def all_held():
        return all([await world.held(form) for subject in everybody for form in platform_subject_forms(subject)])

    assert await _until(all_held) < 0.5 and not press.done()
    said = await press
    assert said["failed_step"] is None and said["person"]["count"] == 12
    assert all(world.has_file(subject) for subject in everybody)


async def test_a_let_in_after_a_slow_hold_has_the_last_word(world, monkeypatch):
    one, began, go_on = module._one, asyncio.Event(), asyncio.Event()

    async def slow_to_hold(store, owed, **more):
        if owed.kept_out:
            began.set()
            await go_on.wait()
        return await one(store, owed, **more)

    monkeypatch.setattr(module, "_one", slow_to_hold)
    press = asyncio.create_task(world.take_off(address=MAIL))
    await asyncio.wait_for(began.wait(), 5)
    let_in = asyncio.create_task(world.let_in(address=MAIL))
    await asyncio.sleep(0.2)
    assert not let_in.done()
    go_on.set()
    await asyncio.gather(press, let_in)
    assert await world.held(PERSON) is False and await world.held("one") is False
    assert not world.has_file(PERSON) and (await world.row(PERSON))["unfinished"] is False


async def test_the_id_alone_is_not_held_where_it_is_somebody_elses_account(world):
    await world.authority.register_user(sub="one", username="one", email="second@example.test", provider="other",
                                        provider_subject="one")
    await world.take_off(address=MAIL)
    await rebuild_holds(world.cache, world.cards)
    assert await world.held(PERSON) is True and await world.held("one") is False
    await world.take_off(address="second@example.test")
    await world.let_in(address=MAIL)
    assert await world.held(PERSON) is False and await world.held("one") is True and await world.held("other:one") is True


@pytest_asyncio.fixture
async def pressed(world, monkeypatch):
    """The world through the same two adapters as the administrator's press, with the sessions' copy in Redis between."""
    from kdcube_ai_app.auth import session_authority_runtime
    from kdcube_ai_app.auth.bundle.session_projection import ProjectedBundleSessionStore, RedisBundleSessionProjection
    from kdcube_ai_app.infra.redis import client

    world.sessions = ProjectedBundleSessionStore(authority=world.sessions, projection=RedisBundleSessionProjection(
        world.redis, tenant=world.people.tenant, project=world.people.project, generation_id="one"))
    world.authority = BundleSessionAuthority(
        tenant=world.people.tenant, project=world.people.project, authority_store=world.sessions, redis=FakeRedis(),
        secret="test")
    monkeypatch.setattr(session_authority_runtime, "bundle_session_store_for", lambda **_scope: world.sessions)
    monkeypatch.setattr(client, "get_async_redis_client", lambda *_given, **_more: world.redis)
    monkeypatch.setattr(admin, "_platform_settings", lambda: SimpleNamespace(REDIS_URL=""))

    async def press(**who):
        return await admin.take_off(world.people, ACTOR, end_sessions=admin._end_sessions, follow=admin._follow, **who)

    async def let_in(**who):
        return await admin.add_address(world.people, ACTOR, follow=admin._follow, **who)

    world.press, world.press_in = press, let_in
    return world


async def test_the_real_press_waits_for_nothing_owed_for_somebody_else(pressed, monkeypatch):
    one, asked = module._one, []

    async def never_for_the_old(store, owed, **more):
        asked.append(owed.subject)
        if owed.subject == "provider:old":
            await asyncio.Event().wait()
        return await one(store, owed, **more)

    await pressed.register("provider:old", "old@example.test")
    monkeypatch.setattr(module, "_one", never_for_the_old)
    await pressed.people.take_off(address="old@example.test", subject=None, subjects=["provider:old"], actor=ACTOR)
    backlog = asyncio.create_task(pressed.follow())
    await _until(lambda: _async(asked))
    session = await pressed.authority.login(sub=PERSON, ttl_seconds=300)
    began = time.monotonic()
    said = await pressed.press(address=MAIL)
    assert time.monotonic() - began < 2 and said["failed_step"] is None and said["sessions_ended"] == 1
    assert asked == ["provider:old", PERSON] and await pressed.held(PERSON) is True
    with pytest.raises(BundleSessionError):
        await pressed.authority.validate_token(session.token)
    backlog.cancel()


@pytest.mark.parametrize("late", ["the admin's own", "the one that follows"])
async def test_a_late_end_of_sessions_leaves_the_sign_in_after_a_let_in(pressed, monkeypatch, late):
    """The take-off is saved, its ending of the sessions hangs, and meanwhile the person is let in and signs in."""
    began, go_on, end = asyncio.Event(), asyncio.Event(), pressed.sessions.invalidate_user
    calls = []

    async def slow(subject, **more):
        calls.append(subject)
        if len(calls) == (1 if late == "the admin's own" else 2):
            began.set()
            await go_on.wait()
        return await end(subject, **more)

    old = await pressed.authority.login(sub=PERSON, ttl_seconds=300)
    monkeypatch.setattr(pressed.sessions, "invalidate_user", slow)
    if late == "the admin's own":
        press = asyncio.create_task(pressed.press(address=MAIL))
    else:
        await pressed.people.take_off(address=MAIL, subject=None, subjects=[PERSON], actor=ACTOR)
        calls.append("counted")
        press = asyncio.create_task(admin._follow(pressed.people, only=[PERSON]))
    await asyncio.wait_for(began.wait(), 5)
    let_in = asyncio.create_task(pressed.press_in(address=MAIL))
    await _until(lambda: _is_on(pressed))
    fresh = await pressed.authority.login(sub=PERSON, ttl_seconds=300)
    go_on.set()
    await asyncio.gather(press, let_in)
    assert await pressed.authority.validate_token(fresh.token)
    with pytest.raises(BundleSessionError):
        await pressed.authority.validate_token(old.token)
    assert await pressed.held(PERSON) is False


async def _async(value):
    return value


async def _is_on(world):
    async with world.people._pool.acquire() as connection:
        return await connection.fetchval(
            f"SELECT NOT disabled FROM {world.sessions._authority.schema}.{TABLE_USERS} WHERE subject = $1", PERSON)


async def test_somebody_who_signs_in_with_the_address_while_it_is_taken_off_loses_the_session(pressed, monkeypatch):
    look, sessions = pressed.people.accounts_for_email, []

    async def one_more(address):
        found = await look(address)
        if len(sessions) == 0 and await _is_marked(pressed, address):
            await pressed.register("provider:late", MAIL)
            sessions.append(await pressed.authority.login(sub="provider:late", ttl_seconds=300))
            found = await look(address)
        return found

    monkeypatch.setattr(pressed.people, "accounts_for_email", one_more)
    assert (await pressed.press(address=MAIL))["sessions_ended"] == 1
    with pytest.raises(BundleSessionError):
        await pressed.authority.validate_token(sessions[0].token)


async def _is_marked(world, address):
    async with world.people._pool.acquire() as connection:
        return await connection.fetchval(
            f"SELECT 1 FROM {world.people.schema}.first_sign_in_addresses WHERE address_norm = $1 AND state = 'kept_out'",
            address) is not None


async def test_a_let_in_between_the_late_look_and_the_ending_keeps_the_new_session(pressed, monkeypatch):
    """Somebody without a mark is found, the address is let in, they sign in, and only then the ending comes."""
    look, fresh = pressed.people.accounts_for_email, []

    async def let_in_right_after(address):
        found = await look(address)
        if not fresh and await _is_marked(pressed, address):
            await pressed.register("provider:late", MAIL)
            found = await look(address)
            assert "error" not in await pressed.press_in(address=MAIL)
            fresh.append(await pressed.authority.login(sub="provider:late", ttl_seconds=300))
        return found

    monkeypatch.setattr(pressed.people, "accounts_for_email", let_in_right_after)
    await pressed.press(address=MAIL)
    assert fresh and await pressed.authority.validate_token(fresh[0].token)


async def test_a_slow_sign_in_that_is_refused_ends_only_its_own_session(pressed):
    """Made before the take-off, refused by its second look, and that refusal comes after a let-in and a new sign-in."""
    looks, fresh = [], []

    async def principal(_identity, **_more):
        looks.append(1)
        if len(looks) == 2:
            await pressed.press(address=MAIL)
            await pressed.press_in(address=MAIL)
            fresh.append(await pressed.authority.login(sub=PERSON, ttl_seconds=300))
            raise AuthenticationError("taken off when it looked")
        return PlatformPrincipalResolution(user_id=PERSON, source="test", edge_id="")

    made, login = [], pressed.authority.login_or_register

    async def noted(**given):
        made.append(await login(**given))
        return made[-1]

    pressed.authority.login_or_register = noted
    backend = PlatformSessionBackend(
        pressed.authority, grants=lambda *_: (["kdcube:role:registered"], [], "test"), principal_resolver=principal,
        policy=SimpleNamespace(max_ttl_seconds=3600), never_kept_out=frozenset())
    with pytest.raises(AuthenticationError):
        await backend.login_or_register(_identity(email=MAIL), expires_at=2**31)
    assert await pressed.authority.validate_token(fresh[0].token)
    with pytest.raises(BundleSessionError):
        await pressed.authority.validate_token(made[0].token)


async def test_two_workers_that_start_together_change_an_older_list_once(world):
    """And an account that somebody else had switched off as well keeps the older rule: the press lets it in."""
    await world.register("provider:both", "both@example.test", disabled=True)
    await world.take_off(address="both@example.test")
    async with world.sessions._pool.acquire() as connection:
        await connection.execute(f"ALTER TABLE {world.people.schema}.first_sign_in_people DROP COLUMN pending")
        await connection.execute(f"UPDATE {world.sessions.schema}.{TABLE_USERS} SET record = record - 'disabled_by'")
        row = f"SELECT revision, record->>'disabled_by' FROM {world.sessions.schema}.{TABLE_USERS} WHERE subject = $1"
        before = await connection.fetchval(row, "provider:both")
    workers = [FirstSignInStore(pool=world.sessions._pool, tenant=world.people.tenant, project=world.people.project)
               for _ in range(2)]
    await asyncio.gather(*(one.ensure_schema() for one in workers))
    async with world.sessions._pool.acquire() as connection:
        after = await connection.fetchrow(row, "provider:both")
    assert after[0] == before + 1 and after[1]
    assert await asyncio.gather(*(world.follow(one) for one in workers)) == [0, 0]
    assert await world.held("provider:both") is True
    assert "still_off" not in await world.let_in(address="both@example.test")
    assert await world.off("provider:both") is False and await world.held("provider:both") is False


async def test_the_forms_of_an_id():
    assert platform_subject_forms("provider:one") == {"provider:one", "one"}
    assert platform_subject_forms("one", provider="Provider") == {"provider:one", "one"}
    assert platform_subject_forms("one") == {"one"}
