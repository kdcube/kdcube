# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A person's sign-in is removed for good (auth/bundle/sign_in_removal.py).

The stores are real PostgreSQL; the Cognito user pool is always a stand-in.
"""

from __future__ import annotations

import inspect
import json
import os
import time
import uuid
from types import SimpleNamespace

import pytest

from connection_hub.hub.edges import ConnectionEdgeStore
from connection_hub.server_side_login.model import LoginAttempt, SessionPolicy, VerifiedIdentity

from kdcube_ai_app.apps.chat.sdk.infra.auth_context import AuthContext, bind_auth_context
from kdcube_ai_app.apps.chat.sdk.runtime.comm_ctx import bind_current_bundle_id
from kdcube_ai_app.auth.bundle import sign_in_removal
from kdcube_ai_app.auth.bundle.login_lane import PlatformSessionBackend
from kdcube_ai_app.auth.bundle.platform_principal import PlatformPrincipalResolver, PlatformSignInRemoved
from kdcube_ai_app.auth.bundle.session_schema import TABLE_ISSUANCES, TABLE_SESSIONS, TABLE_USERS
from kdcube_ai_app.auth.bundle.session_store import PostgresBundleSessionStore
from kdcube_ai_app.auth.bundle.sessions import BundleSessionAuthority, BundleSessionInvalid
from kdcube_ai_app.auth.bundle.sign_in_removal import (
    SignInRemovalIncomplete,
    SignInRemovalRefused,
    remove_sign_in,
)
from kdcube_ai_app.auth.implementations.cognito import CognitoUser
from kdcube_ai_app.auth.implementations.cognito_user_removal import CognitoUserRemover
from kdcube_ai_app.auth.platform_session_schema import TABLE_PLATFORM_SESSIONS
from kdcube_ai_app.auth.platform_session_store import PostgresPlatformSessionStore
from kdcube_ai_app.auth.tests.test_bundle_sessions import FakeRedis

ISSUER = "https://cognito-idp.eu-west-1.amazonaws.com/eu-west-1_pool"
APP = "accounts@1-0"
PERSONAL = ("ada@example.test", "Ada Lovelace", "203.0.113.7")


class _Pool:
    """A user pool: subjects that exist, and what was asked of it."""

    def __init__(self, *subjects: str) -> None:
        self.users = set(subjects)
        self.calls: list[str] = []
        self.fail = False

    async def remove(self, subject: str) -> bool:
        self.calls.append(subject)
        if self.fail:
            raise ConnectionError("the pool does not answer for " + PERSONAL[0])
        found = subject in self.users
        self.users.discard(subject)
        return found


def _settings(apps=(APP,)):
    return SimpleNamespace(plain=lambda key, default=None: {"apps": list(apps)} if key == "auth.sign_in_removal" else default)


def _identity(subject: str = "sub-1", provider: str = "cognito", issuer: str = ISSUER) -> VerifiedIdentity:
    return VerifiedIdentity(
        provider=provider, subject=subject, email=PERSONAL[0], name=PERSONAL[1], claims={"iss": issuer},
    )


class _World:
    def __init__(self, pool, tmp_path, monkeypatch) -> None:
        tenant = f"removal-{uuid.uuid4().hex}"
        self.pg = pool
        self.store = PostgresBundleSessionStore(pg_pool=pool, tenant=tenant, project="p")
        self.platform = PostgresPlatformSessionStore(pg_pool=pool, tenant=tenant, project="p")
        self.authority = BundleSessionAuthority(
            tenant=tenant, project="p", redis=FakeRedis(), secret="secret", authority_store=self.store,
        )
        self.edges = ConnectionEdgeStore(tmp_path)
        self.config = SimpleNamespace(
            issuer_url=ISSUER, authenticator_kind="cognito", region="eu-west-1", user_pool_id="eu-west-1_pool",
        )
        self.resolver = PlatformPrincipalResolver(
            authority=self.authority, edge_store=self.edges, tenant=tenant, project="p",
            configured_authority_id=ISSUER,
        )
        self.backend = PlatformSessionBackend(
            self.authority, grants=lambda _identity, _user: (["kdcube:role:registered"], [], "test"),
            principal_resolver=self.resolver.resolve, policy=SessionPolicy(),
        )
        self.cognito = _Pool("sub-1")

        async def erase(_settings, user_id):
            await self.platform.erase_user(user_id)

        monkeypatch.setattr(sign_in_removal, "_settings", _settings)
        monkeypatch.setattr(sign_in_removal, "_cognito_remover", lambda _config: self.cognito)
        monkeypatch.setattr(sign_in_removal, "bundle_login_config", lambda _settings: self.config)
        monkeypatch.setattr(sign_in_removal, "get_bundle_session_authority", lambda: self.authority)
        monkeypatch.setattr(sign_in_removal, "platform_principal_resolver", lambda *_a, **_k: self.resolver)
        monkeypatch.setattr(sign_in_removal, "_erase_platform_sessions", erase)

    async def sign_in(self, identity: VerifiedIdentity | None = None, *, started_at: int | None = None):
        now = int(time.time())
        return await self.backend.login_or_register(
            identity or _identity(), expires_at=now + 600,
            metadata={"sign_in_started_at": started_at or now, "client_ip": PERSONAL[2]},
        )

    async def remove(self, user_id: str = "cognito:sub-1"):
        with bind_current_bundle_id(APP):
            return await remove_sign_in(user_id)

    async def rows(self, table: str, column: str, value: str) -> list[dict]:
        async with self.pg.acquire() as connection:
            return [dict(row) for row in await connection.fetch(
                f"SELECT * FROM {self.store.schema}.{table} WHERE {column} = $1", value,
            )]

    async def everything(self) -> str:
        async with self.pg.acquire() as connection:
            return "\n".join([
                str(dict(row))
                for table in (TABLE_USERS, TABLE_SESSIONS, TABLE_ISSUANCES, TABLE_PLATFORM_SESSIONS)
                for row in await connection.fetch(f"SELECT * FROM {self.store.schema}.{table}")
            ])


@pytest.fixture
async def world(tmp_path, monkeypatch):
    dsn = os.environ.get("KDCUBE_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("KDCUBE_TEST_POSTGRES_DSN is not set")
    import asyncpg

    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=3)
    made = _World(pool, tmp_path, monkeypatch)
    try:
        await made.store.ensure_schema()
        await made.platform.ensure_schema()
        yield made
    finally:
        async with pool.acquire() as connection:
            await connection.execute(f"DROP SCHEMA IF EXISTS {made.store.schema} CASCADE")
        await pool.close()


async def _platform_session(world: _World, user_id: str) -> None:
    now = time.time()
    await world.platform.get_or_create(
        authority_key=f"registered:{user_id}",
        candidate={
            "session_id": uuid.uuid4().hex, "user_type": "registered", "fingerprint": "fp", "user_id": user_id,
            "username": PERSONAL[1], "email": PERSONAL[0], "created_at": now, "last_seen": now,
            "request_context": {"client_ip": PERSONAL[2]},
        },
        user_data={"user_id": user_id, "email": PERSONAL[0], "username": PERSONAL[1]},
        request_context={"client_ip": PERSONAL[2]}, user_type="registered", ttl_seconds=600, now=now,
    )


@pytest.mark.asyncio
async def test_only_the_subject_and_the_time_stay(world):
    ended = await world.sign_in()
    await world.authority.logout(token=ended.token)
    session = await world.sign_in()
    await _platform_session(world, "cognito:sub-1")
    before = await world.everything()
    assert all(value in before for value in PERSONAL)

    result = await world.remove()

    after = await world.everything()
    assert not any(value in after for value in PERSONAL)
    [user] = await world.rows(TABLE_USERS, "subject", "cognito:sub-1")
    assert json.loads(user["record"]) == {"sub": "cognito:sub-1", "disabled": True}
    assert user["created_at"] == user["updated_at"] and user["state"] == "deleted"
    sessions = await world.rows(TABLE_SESSIONS, "subject", "cognito:sub-1")
    assert len(sessions) == 2
    assert all(json.loads(row["record"]) == {"sub": "cognito:sub-1"} for row in sessions)
    [platform] = await world.rows(TABLE_PLATFORM_SESSIONS, "user_id", "cognito:sub-1")
    assert json.loads(platform["record"]) == {"user_id": "cognito:sub-1"}
    assert platform["state"] == "revoked" and platform["fingerprint"] is None
    assert world.cognito.calls == ["sub-1"] and not world.cognito.users
    assert result.upstream_deleted == 1
    assert world.edges.list_edges(relationship="") == []
    with pytest.raises(BundleSessionInvalid):
        await world.authority.validate_token(session.token)


@pytest.mark.asyncio
async def test_a_sign_in_under_way_does_not_bring_the_person_back(world):
    await world.sign_in()
    # The person is already resolved, and the removal comes before the record is saved.
    resolved = await world.resolver.resolve(_identity())
    await world.remove()

    with pytest.raises(BundleSessionInvalid):
        await world.authority.login_or_register(sub=resolved.user_id, email=PERSONAL[0])
    # The whole old sign-in, however it says it began.
    for started_at in (int(time.time()) - 60, int(time.time()) + 60):
        with pytest.raises(PlatformSignInRemoved):
            await world.sign_in(started_at=started_at)
    # A Cognito token that has not run out yet, presented directly.
    with pytest.raises(PlatformSignInRemoved):
        await world.resolver.map_token_user(CognitoUser(sub="sub-1", username="a", issuer=ISSUER), provider="cognito")
    assert PERSONAL[0] not in await world.everything()


@pytest.mark.asyncio
async def test_a_first_sign_in_under_way_is_stopped_too(world):
    await world.remove()

    with pytest.raises(PlatformSignInRemoved):
        await world.sign_in()


@pytest.mark.asyncio
async def test_a_new_sign_up_with_the_same_address_is_a_new_person(world):
    old = await world.sign_in()
    # Another sign-in the old person had linked.
    world.edges.upsert_edge(from_provider="telegram", from_subject="42", to_user_id=old.subject)
    await world.remove()

    new = await world.sign_in(_identity("sub-2"))

    assert new.subject == "cognito:sub-2" != old.subject
    assert (await world.authority.validate_token(new.token)).user.sub == "cognito:sub-2"
    assert await world.authority.get_user(old.subject) is None
    # Cards, projects and records are held under the user id: nothing leads to the old one.
    assert world.edges.list_edges(target_user_id=old.subject, relationship="") == []
    assert world.edges.list_edges(source_provider="telegram", relationship="") == []


@pytest.mark.asyncio
async def test_a_provider_with_a_lasting_subject_gives_a_new_person_each_time(world):
    world.config.authenticator_kind = "oidc"
    google = _identity("g-1", provider="google", issuer="https://accounts.google.com")
    old = await world.sign_in(google)
    assert old.subject == "google:g-1"
    first = await world.remove(old.subject)

    with pytest.raises(PlatformSignInRemoved):
        await world.sign_in(google, started_at=first.removed_at)
    second = await world.sign_in(google, started_at=first.removed_at + 1)
    assert second.subject == f"google:g-1~{first.removed_at}"
    # The next sign-in finds the same new person.
    assert (await world.sign_in(google, started_at=first.removed_at + 2)).subject == second.subject

    # Removed once more, they come back as a third person, never as an earlier one.
    async with world.pg.acquire() as connection:
        await connection.execute(
            f"UPDATE {world.store.schema}.{TABLE_USERS} SET updated_at = updated_at - interval '100 seconds' "
            "WHERE subject = $1", old.subject,
        )
    middle = f"google:g-1~{first.removed_at - 100}"
    again = await world.store.remove_user(middle)
    world.edges.remove_edge(from_provider="google", from_subject="g-1")
    third = await world.authority.subject_for_sign_in(old.subject, started_at=again.removed_at + 1)
    assert third == f"google:g-1~{again.removed_at}"
    assert world.cognito.calls == []


@pytest.mark.asyncio
async def test_a_stopped_removal_leaves_the_person_blocked_and_can_be_repeated(world, caplog):
    session = await world.sign_in()
    world.cognito.fail = True
    caplog.set_level("INFO", logger=sign_in_removal.__name__)

    with pytest.raises(SignInRemovalIncomplete) as stopped:
        await world.remove()

    with pytest.raises(BundleSessionInvalid):
        await world.authority.validate_token(session.token)
    with pytest.raises(PlatformSignInRemoved):
        await world.sign_in()
    first = await world.store.get_removed_at("cognito:sub-1")

    world.cognito.fail = False
    done = await world.remove()
    assert done.upstream_deleted == 1 and done.removed_at == first
    [user] = await world.rows(TABLE_USERS, "subject", "cognito:sub-1")
    assert json.loads(user["record"]) == {"sub": "cognito:sub-1", "disabled": True}
    # Once more: already gone counts as done.
    again = await world.remove()
    assert again.upstream_deleted == 0 and again.removed_at == first

    lines = [record.getMessage() for record in caplog.records if record.name == sign_in_removal.__name__]
    assert len(lines) == 3 and "removed for good" in lines[1]
    assert not any(word in str(stopped.value) + "".join(lines) for word in (*PERSONAL, "sub-1"))


@pytest.mark.asyncio
async def test_a_removal_that_stops_before_the_links_are_gone_still_blocks(world, monkeypatch):
    await world.sign_in()

    def broken(**_kwargs):
        raise OSError("disk")

    with monkeypatch.context() as patch:
        patch.setattr(world.edges, "remove_edge", broken)
        with pytest.raises(SignInRemovalIncomplete):
            await world.remove()
    with pytest.raises(PlatformSignInRemoved):
        await world.sign_in()
    with pytest.raises(PlatformSignInRemoved):
        await world.resolver.map_token_user(CognitoUser(sub="sub-1", username="a", issuer=ISSUER), provider="cognito")

    assert (await world.remove()).upstream_deleted == 1
    assert world.edges.list_edges(relationship="") == []


@pytest.mark.asyncio
async def test_a_cognito_user_of_another_pool_is_left_and_counted(world):
    old = await world.sign_in()
    world.edges.upsert_edge(
        from_authority_id="https://other.example/pool", from_provider="cognito", from_subject="sub-9",
        to_user_id=old.subject,
    )

    result = await world.remove()

    assert result.upstream_elsewhere == 1 and world.cognito.calls == ["sub-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("app, apps", [
    (APP, ()), ("other@1-0", (APP,)), (None, (APP,)), (APP, APP),
])
async def test_nobody_may_ask_unless_the_settings_name_the_app(monkeypatch, app, apps):
    monkeypatch.setattr(sign_in_removal, "get_bundle_session_authority", lambda: pytest.fail("nothing may be touched"))
    settings = SimpleNamespace(plain=lambda _key, default=None: {"apps": apps} if apps else None)
    monkeypatch.setattr(sign_in_removal, "_settings", lambda: settings)
    with bind_current_bundle_id(app), pytest.raises(SignInRemovalRefused, match="not_allowed"):
        await remove_sign_in("cognito:sub-1")


@pytest.mark.asyncio
async def test_an_agents_request_is_refused_even_in_a_named_app(monkeypatch):
    monkeypatch.setattr(sign_in_removal, "get_bundle_session_authority", lambda: pytest.fail("nothing may be touched"))
    monkeypatch.setattr(sign_in_removal, "_settings", _settings)
    agent = AuthContext.from_mapping({"user_id": "u", "identity_authority": {"client_id": "agent"}})
    with bind_current_bundle_id(APP), bind_auth_context(agent):
        with pytest.raises(SignInRemovalRefused, match="not_for_agents"):
            await remove_sign_in("cognito:sub-1")


def test_an_app_cannot_bring_its_own_settings():
    assert list(inspect.signature(remove_sign_in).parameters) == ["user_id"]


def _token(subject: str) -> CognitoUser:
    return CognitoUser(sub=subject, username="a", issuer=ISSUER)


async def _all_refused(world: _World, *identities: VerifiedIdentity) -> None:
    for identity in identities:
        with pytest.raises(PlatformSignInRemoved):
            await world.sign_in(identity, started_at=int(time.time()) - 60)
        if identity.provider == "cognito":
            with pytest.raises(PlatformSignInRemoved):
                await world.resolver.map_token_user(_token(identity.subject), provider="cognito")
    after = await world.everything()
    assert not any(value in after for value in PERSONAL)


@pytest.mark.asyncio
async def test_an_account_with_the_older_kind_of_id_does_not_come_back(world):
    await world.authority.register_user(
        sub="sub-1", email=PERSONAL[0], provider="cognito", provider_subject="sub-1",
    )
    assert (await world.sign_in()).subject == "sub-1"

    assert (await world.remove("sub-1")).upstream_deleted == 1

    await _all_refused(world, _identity())
    assert (await world.sign_in(_identity("sub-2"))).subject == "cognito:sub-2"


@pytest.mark.asyncio
async def test_no_linked_identity_comes_back_with_an_old_sign_in(world):
    google = _identity("g-1", provider="google", issuer="https://accounts.google.com")
    # Both had an account of their own before they were linked.
    for identity in (_identity("sub-2"), google):
        await world.sign_in(identity)
    old = await world.sign_in()
    for edge in world.edges.list_edges(relationship=""):
        actor = edge["from"]
        if actor["subject"] == "sub-1":
            continue
        source = {f"from_{key}": actor[key] for key in ("authority_id", "provider", "subject")}
        world.edges.remove_edge(**source)
        moved = world.edges.upsert_edge(**source, to_user_id=old.subject)
        await world.resolver._publish(await world.resolver._cache(), moved)
    world.cognito.users.add("sub-2")

    assert (await world.remove()).upstream_deleted == 2

    await _all_refused(world, _identity(), _identity("sub-2"), google)
    # A later sign-up through Google works, and is not the earlier Google account either.
    again = await world.sign_in(google, started_at=int(time.time()) + 1)
    assert again.subject.startswith("google:g-1~")


@pytest.mark.asyncio
async def test_an_account_somebody_else_still_signs_in_to_goes_on(world):
    await world.sign_in(_identity("sub-2"))
    await world.sign_in()
    source = {"from_authority_id": ISSUER, "from_provider": "cognito", "from_subject": "sub-2"}
    world.edges.remove_edge(**source)
    world.edges.upsert_edge(**source, to_user_id="cognito:sub-1")
    telegram = _identity("42", provider="telegram", issuer="telegram")
    world.edges.upsert_edge(
        from_authority_id="telegram", from_provider="telegram", from_subject="42", to_user_id="cognito:sub-2",
    )

    await world.remove()

    assert (await world.sign_in(telegram)).subject == "cognito:sub-2"
    with pytest.raises(PlatformSignInRemoved):
        await world.resolver.map_token_user(_token("sub-2"), provider="cognito")


@pytest.mark.asyncio
@pytest.mark.parametrize("stopped", [False, True])
async def test_a_lock_that_ran_out_leaves_no_serving_copy(world, monkeypatch, stopped):
    await world.sign_in()
    remove_user = world.store.remove_user
    redis = await world.authority._redis_client()

    async def held_up(*args, **kwargs):
        # The lock runs out before the mark is written, and another request serves the link again.
        await redis.delete((await world.resolver._cache()).mutation_lock_key())
        assert await world.resolver.map_token_user(_token("sub-1"), provider="cognito")
        return await remove_user(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(world.store, "remove_user", held_up)
        if stopped:
            patch.setattr(world.edges, "remove_edge", lambda **_kwargs: {"ok": False})
            with pytest.raises(SignInRemovalIncomplete):
                await world.remove()
        else:
            await world.remove()
    if stopped:
        await world.remove()

    with pytest.raises(PlatformSignInRemoved):
        await world.resolver.map_token_user(_token("sub-1"), provider="cognito")


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["google:g-1", "telegram:42"])
async def test_repeating_a_finished_removal_leaves_the_new_person_alone(world, monkeypatch, name):
    """Through an app's own Google or Telegram login, which writes no identity link."""
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.authority_providers import bundle_login

    monkeypatch.setattr(bundle_login, "get_bundle_session_authority", lambda: world.authority)
    provider, _, subject = name.partition(":")

    async def app_login(started_at: int):
        sub = await bundle_login._subject_for_sign_in(name, started_at=started_at)
        return await world.authority.login_or_register(
            sub=sub, email=PERSONAL[0], provider=provider, provider_subject=subject,
        )

    old = await app_login(int(time.time()))
    assert old.user.sub == name
    await world.remove(name)
    async with world.pg.acquire() as connection:  # that was a while ago
        await connection.execute(
            f"UPDATE {world.store.schema}.{TABLE_USERS} SET updated_at = updated_at - interval '100 seconds'"
        )
    first = await world.remove(name)
    new = await app_login(first.removed_at + 1)
    assert new.user.sub == f"{name}~{first.removed_at}"

    for _ in range(2):
        assert (await world.remove(name)).removed_at == first.removed_at

    assert (await world.authority.validate_token(new.token)).user.sub == new.user.sub
    assert (await app_login(first.removed_at + 2)).user.sub == new.user.sub
    # The new person can be removed too, and comes back as a third one.
    second = await world.remove(new.user.sub)
    with pytest.raises(BundleSessionInvalid):
        await world.authority.validate_token(new.token)
    assert second.removed_at > first.removed_at
    third = await app_login(second.removed_at + 1)
    assert third.user.sub == f"{name}~{second.removed_at}"


@pytest.mark.asyncio
async def test_a_repeat_with_a_link_left_does_not_reach_a_new_account_either(world):
    """The first call stopped before the links were gone, and the identity signed up anew."""
    google = {"from_authority_id": "https://accounts.google.com", "from_provider": "google", "from_subject": "g-1"}
    old = await world.sign_in()
    world.edges.upsert_edge(**google, to_user_id=old.subject)
    removed = await world.remove()
    new = f"google:g-1~{removed.removed_at}"
    await world.authority.login_or_register(sub=new, provider="google", provider_subject="g-1")
    world.edges.upsert_edge(**google, to_user_id=old.subject)

    await world.remove()

    assert (await world.authority.get_user(new)) is not None


def test_the_attempt_store_tells_when_the_sign_in_began():
    import asyncio

    from kdcube_ai_app.auth.bundle.login_lane import SIGN_IN_STARTED_AT, RedisLoginAttemptStore

    class _Store:
        async def put(self, state, payload, *, ttl_seconds):
            self.payload = payload

        async def pop(self, state):
            return self.payload

    kept = _Store()
    attempts = RedisLoginAttemptStore(None)

    async def store():
        return kept

    attempts._store = store
    began = int(time.time()) - 5
    attempt = LoginAttempt("s", "b", "n", "v", "/", began, began + 600, "cognito", {"method": "password"})

    async def round_trip():
        await attempts.put(attempt)
        return await attempts.take("s")

    assert asyncio.run(round_trip()).metadata == {"method": "password", SIGN_IN_STARTED_AT: began}


class _NotFound(Exception):
    pass


class _CognitoClient:
    exceptions = SimpleNamespace(UserNotFoundException=_NotFound)

    def __init__(self, users: dict[str, str]) -> None:
        self.users = users  # subject -> username
        self.calls: list[tuple[str, str]] = []

    def list_users(self, *, UserPoolId, Filter, Limit):
        subject = Filter.removeprefix('sub = "').removesuffix('"')
        return {"Users": [{"Username": self.users[subject]}] if subject in self.users else []}

    def admin_get_user(self, *, UserPoolId, Username):
        raise _NotFound()

    def _call(self, name, username):
        self.calls.append((name, username))
        if username not in self.users.values():
            raise _NotFound()

    def admin_disable_user(self, *, UserPoolId, Username):
        self._call("disable", Username)

    def admin_user_global_sign_out(self, *, UserPoolId, Username):
        self._call("sign_out", Username)

    def admin_delete_user(self, *, UserPoolId, Username):
        self._call("delete", Username)
        self.users = {key: value for key, value in self.users.items() if value != Username}


@pytest.mark.asyncio
async def test_the_cognito_user_is_blocked_signed_out_and_deleted_last():
    client = _CognitoClient({"sub-1": "Google_123"})
    remover = CognitoUserRemover(region="r", user_pool_id="p", client=client)

    assert await remover.remove("sub-1") is True
    assert client.calls == [("disable", "Google_123"), ("sign_out", "Google_123"), ("delete", "Google_123")]
    assert await remover.remove("sub-1") is False
    with pytest.raises(ValueError):
        await remover.remove('x" or sub ^= "')
