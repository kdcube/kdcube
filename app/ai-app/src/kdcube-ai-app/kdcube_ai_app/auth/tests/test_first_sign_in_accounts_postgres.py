# SPDX-License-Identifier: MIT

"""The whole list of accounts on isolated PostgreSQL schemas, asked by a made-up app over HTTP. Every person is made up."""

from __future__ import annotations

import logging
import time

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, Request

from kdcube_ai_app.apps.chat.sdk.config import get_settings
from kdcube_ai_app.auth.bundle import first_sign_in_admin as admin
from kdcube_ai_app.auth.bundle.first_sign_in import FirstSignIn
from kdcube_ai_app.auth.bundle.first_sign_in_store import FirstSignInStore
from kdcube_ai_app.auth.sessions import UserSession, UserType
from kdcube_ai_app.auth.tests.test_bound_session_issuance_store import store

SUPER = "kdcube:role:super-admin"
ROBOT = "robot@example.test"
MEMBER, STRANGER = "provider:person-03", "provider:person-04"


@pytest_asyncio.fixture
async def signup_list(store):
    result = FirstSignInStore(pool=store._pool, tenant=store.tenant, project=store.project)
    await result.ensure_schema()
    await result.seed(FirstSignIn(known_only=True, places=50))
    return result


async def person(store, name, email, *, roles=(), verified=True, **more):
    await store.register_user(sub=name, now=int(time.time()), updates={
        "email": email, "roles": list(roles), "provider": "provider",
        "metadata": {} if verified is None else {"email_verified": verified}, **more})


async def read(signup_list, query="", page=1, own=frozenset({ROBOT})):
    return await admin.accounts(signup_list, "", query=query, page=page, server_accounts=own)


def rows(answer):
    return {row["address"] or row["accounts"][0]: row for row in answer["accounts"]}


@pytest_asyncio.fixture
async def made_up_app(store, signup_list, monkeypatch):
    """25 accounts, and an app whose own rule is: who is on its project's list may look."""
    for index in range(25):
        await person(store, f"provider:person-{index:02}", f"Person-{index:02}@Example.test",
                     roles=[SUPER] if index == 7 else ["kdcube:role:registered"])
    monkeypatch.setattr(admin, "_bound_store", lambda: signup_list)
    monkeypatch.setattr(admin, "_server_accounts", lambda: frozenset({"person-09@example.test"}))
    app, members = FastAPI(), {MEMBER}

    @app.middleware("http")
    async def platform(request: Request, call_next):
        who = request.cookies.get(get_settings().AUTH.AUTH_TOKEN_COOKIE_NAME)
        request.state.user_session = UserSession(
            session_id="s", user_type=UserType.REGISTERED if who else UserType.ANONYMOUS, user_id=who)
        return await call_next(request)

    @app.get("/who")
    async def who(request: Request, query: str = "", page: int = 1):
        return await admin.first_sign_in_for_app(
            request, "accounts", allowed=request.state.user_session.user_id in members,
            given={"query": query, "page": page})

    async def ask(who, headers=None, **params):
        cookies = {get_settings().AUTH.AUTH_TOKEN_COOKIE_NAME: who} if who else {}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://app.test",
                                     cookies=cookies, headers=headers) as client:
            return (await client.get("/who", params=params)).json()
    return ask


@pytest.mark.asyncio
async def test_a_member_sees_all_25_ten_at_a_time_and_finds_one_by_its_address(made_up_app, caplog):
    caplog.set_level(logging.DEBUG)
    pages = [await made_up_app(MEMBER, page=page) for page in (1, 2, 3, 4)]
    assert [(one["total"], one["page_size"], len(one["accounts"])) for one in pages] == [
        (25, 10, 10), (25, 10, 10), (25, 10, 5), (25, 10, 0)]
    everybody = [row for one in pages for row in one["accounts"]]
    assert [row["address"] for row in everybody] == [f"person-{index:02}@example.test" for index in range(25)]
    assert all(row["signed_in"] and row["account_since"] and not row["kept_out"] for row in everybody)
    assert [row["address"] for row in everybody if row["administrator"]] == ["person-07@example.test"]
    assert [row["address"] for row in everybody if row["server_account"]] == ["person-09@example.test"]

    found = await made_up_app(MEMBER, query="PERSON-17@")
    assert (found["total"], [row["accounts"] for row in found["accounts"]]) == (1, [["provider:person-17"]])
    assert (await made_up_app(MEMBER, query="person-1"))["total"] == 10
    ours = [one.getMessage() for one in caplog.records if one.name.startswith("kdcube_ai_app")]
    assert not [line for line in ours if "@" in line or "person-" in line]


@pytest.mark.asyncio
async def test_somebody_the_app_does_not_know_gets_nothing(made_up_app):
    assert await made_up_app(STRANGER) == {"error": "not_allowed"}
    assert await made_up_app(None) == {"error": "not_allowed"}
    assert await made_up_app(MEMBER, headers={"Authorization": "Bearer made-up"}) == {"error": "own_browser_only"}


@pytest.mark.asyncio
async def test_who_never_signed_in_who_is_listed_and_who_is_kept_out(store, signup_list):
    await person(store, "provider:old", "old@example.test", verified=None)   # from before the list
    await signup_list.admit(subject="provider:new", email="new@example.test", email_verified=True, known_here=False)
    await person(store, "provider:new", "new@example.test")
    await signup_list.add_address(address="invited@example.test", actor="a@example.test")
    await person(store, "provider:gone", "gone@example.test")
    await admin.take_off(signup_list, "a@example.test", address="gone@example.test")
    await admin.take_off(signup_list, "a@example.test", address="never-here@example.test")

    got = await read(signup_list)
    said = {address: (row["signed_in"], row["listed"], row["kept_out"], bool(row["first_sign_in_at"]),
                      bool(row["account_since"])) for address, row in rows(got).items()}
    assert got["total"] == 5 and said == {
        "old@example.test": (True, False, False, False, True),
        "new@example.test": (True, False, False, True, True),
        "invited@example.test": (False, True, False, False, False),
        "gone@example.test": (True, False, True, False, True),
        "never-here@example.test": (False, False, True, False, False),
    }


@pytest.mark.asyncio
async def test_one_row_for_an_address_but_never_for_one_that_is_not_confirmed(store, signup_list):
    await person(store, "provider:a", "ann@example.test", roles=[SUPER])
    await person(store, "other:a", "ANN@example.test ")
    await person(store, "other:claims", "ann@example.test", verified=False)
    await person(store, "chat:1", None)
    await person(store, "chat:2", "")

    got = await read(signup_list)
    assert got["total"] == 4
    assert [(row["address"], row["accounts"], row["address_confirmed"], row["administrator"]) for row in got["accounts"]] == [
        ("ann@example.test", ["other:a", "provider:a"], True, True),
        ("ann@example.test", ["other:claims"], False, False),
        ("", ["chat:1"], False, False), ("", ["chat:2"], False, False)]
    # One of two accounts kept out: the person still comes in with the other.
    async with store._pool.acquire() as connection:
        await connection.execute(f"UPDATE {store.schema}.kdcube_bundle_session_users SET disabled = TRUE WHERE subject = 'other:a'")
    assert (await read(signup_list))["accounts"][0]["kept_out"] is False


@pytest.mark.asyncio
async def test_the_servers_own_account_is_marked_by_address_or_id_and_not_by_an_unconfirmed_claim(store, signup_list):
    await person(store, "provider:robot", ROBOT)
    await person(store, "other:claims", ROBOT, verified=False)
    await person(store, "chat:robot", None)
    await person(store, "provider:ann", "ann@example.test")
    got = await read(signup_list, own=frozenset({ROBOT, "chat:robot"}))
    assert sorted(row["accounts"][0] for row in got["accounts"] if row["server_account"]) == ["chat:robot", "provider:robot"]


@pytest.mark.asyncio
async def test_a_removed_account_is_gone_and_another_tenants_account_is_never_here(store, signup_list):
    await person(store, "provider:removed", "removed@example.test")
    await person(store, "provider:stays", "stays@example.test")
    await store.delete_user("provider:removed")
    async with store._pool.acquire() as connection:
        await connection.execute(
            f"""INSERT INTO {store.schema}.kdcube_bundle_session_users (subject, tenant, project, record)
                VALUES ('provider:elsewhere', 'another', 'project', '{{"email": "elsewhere@example.test"}}')""")
    assert list(rows(await read(signup_list))) == ["stays@example.test"]


@pytest.mark.asyncio
@pytest.mark.parametrize("query,total", [("%", 0), ("_", 1), ("a_b", 1), ("'; --", 0), ("  A_B@ ", 1), ("\\", 0)])
async def test_the_search_is_taken_literally(store, signup_list, query, total):
    await person(store, "provider:1", "a_b@example.test")
    await person(store, "provider:2", "axb@example.test")
    assert (await read(signup_list, query))["total"] == total


@pytest.mark.asyncio
async def test_reading_changes_nothing_and_a_broken_table_is_unavailable(store, signup_list):
    await person(store, "provider:ann", "ann@example.test")

    async def everything():
        async with store._pool.acquire() as connection:
            return [[tuple(row) for row in await connection.fetch(f"SELECT * FROM {table}")] for table in (
                f"{store.schema}.kdcube_bundle_session_users", f"{signup_list.schema}.first_sign_in_people",
                f"{signup_list.schema}.first_sign_in_log")]
    before = await everything()
    await read(signup_list)
    assert await everything() == before
    async with store._pool.acquire() as connection:
        await connection.execute(f"ALTER TABLE {signup_list.schema}.first_sign_in_people RENAME TO elsewhere")
    assert await read(signup_list) == {"error": "unavailable"}


@pytest.mark.asyncio
async def test_a_signed_call_with_the_settings_and_the_accounts_as_they_really_are(store, signup_list, monkeypatch):
    """Only the platform's own settings file and the bound stores are replaced; roles, accounts and marks are real."""
    from kdcube_ai_app.auth import session_authority_runtime
    from kdcube_ai_app.auth.tests.test_login_lane import _platform_auth, _settings

    settings = _platform_auth(
        first_sign_in={"known_only": True, "never_kept_out": ["founder@example.test"]}, server_accounts=[ROBOT],
        grants={"assignable": {"roles": [SUPER]}})
    settings["authority"]["grants"] = {"subjects": {"provider:founder": {"roles": [SUPER]}}}
    monkeypatch.setattr(admin, "_platform_settings", lambda: _settings(settings))
    monkeypatch.setattr(admin, "_bound_store", lambda: signup_list)
    monkeypatch.setattr(session_authority_runtime, "bundle_session_store_for", lambda **_: store)

    async def call(action, **given):
        return await admin.first_sign_in_for_signed_call(
            action, proven=True, administrator="founder@example.test", noted_as="from our other server", given=given)
    assert await call("state") == {"error": "not_administrator", "why": "no_account"}
    await person(store, "provider:founder", "founder@example.test")
    await person(store, "provider:robot", ROBOT)
    await person(store, "provider:ann", "ann@example.test")
    assert [(row["address"], row["server_account"]) for row in (await call("accounts"))["accounts"]] == [
        ("ann@example.test", False), ("founder@example.test", False), (ROBOT, True)]
    assert (await call("take_off", address="ann@example.test"))["failed_step"] is None
    assert await call("take_off", person="provider:founder") == {"error": "protected"}
    state = await call("state")
    assert {row["who"] for row in state["log"]} - {""} == {"from our other server"}   # "": the list was set up
    settings["authority"]["grants"] = {}
    assert await call("state") == {"error": "not_administrator", "why": "no_role"}
