# SPDX-License-Identifier: MIT

"""The whole list of accounts, and the list for an app that has checked the person itself: who may ask, and for what."""


from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.sdk.config import get_settings
from kdcube_ai_app.auth.bundle import first_sign_in_admin as admin
from kdcube_ai_app.auth.bundle.first_sign_in import first_sign_in, server_accounts
from kdcube_ai_app.auth.role_hierarchy import SUPER_ADMIN_ROLE
from kdcube_ai_app.auth.sessions import UserSession, UserType
from kdcube_ai_app.auth.tests.test_first_sign_in_admin_inner import ACTOR, FakeStore
from kdcube_ai_app.auth.tests.test_first_sign_in_admin_request import _request


class AccountsStore(FakeStore):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.asked = []

    async def read_accounts(self, **asked):
        self._check()
        self.asked.append(asked)
        return {"total": 0, "page": asked["page"], "page_size": 10, "accounts": []}


def browser(*, email=ACTOR, user_id="provider:one", user_type=UserType.REGISTERED, headers=(), cookie=True):
    """A request as an app gets it from the platform: the person's session stands on it."""
    name = get_settings().AUTH.AUTH_TOKEN_COOKIE_NAME
    request = _request([*([(b"cookie", f"{name}=made-up".encode())] if cookie else []), *headers])
    request.state.user_session = UserSession(session_id="s", user_type=user_type, user_id=user_id, email=email)
    return request


@pytest.fixture
def store(monkeypatch):
    made = AccountsStore(people={"provider:two": "two@example.test"}, places=5)
    ended = []

    async def end_sessions(accounts, **_more):
        ended.append(list(accounts))
        return len(accounts)
    made.ended, made.followed = ended, []

    async def follow(of, *, only=None):
        made.followed.append(of)
        return 0
    monkeypatch.setattr(admin, "_follow", follow)
    monkeypatch.setattr(admin, "_bound_store", lambda: made)
    monkeypatch.setattr(admin, "_never_kept_out", lambda: frozenset({"founder@example.test"}))
    monkeypatch.setattr(admin, "_server_accounts", lambda: frozenset({"robot@example.test"}))
    monkeypatch.setattr(admin, "_end_sessions", end_sessions)
    return made


@pytest.mark.asyncio
async def test_a_person_the_app_has_checked_reads_the_accounts_without_being_the_platforms_administrator(store):
    got = await admin.first_sign_in_for_app(browser(), "accounts", allowed=True, given={"query": "two", "page": 2})
    assert got == {"total": 0, "page": 2, "page_size": 10, "accounts": []}
    assert store.asked == [{"query": "two", "page": 2, "administrator_role": "kdcube:role:super-admin",
                            "server_accounts": frozenset({"robot@example.test"})}]


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed", [False, None, 1, "yes"])
@pytest.mark.parametrize("action", ["state", "accounts", "add_address", "refuse", "set_places", "take_off"])
async def test_without_a_plain_yes_of_the_app_nothing_is_read_or_changed(monkeypatch, action, allowed):
    monkeypatch.setattr(admin, "_bound_store", lambda: pytest.fail("store touched"))
    assert await admin.first_sign_in_for_app(browser(), action, allowed=allowed) == {"error": "not_allowed"}


@pytest.mark.asyncio
@pytest.mark.parametrize("request_of", [
    lambda: browser(cookie=False),
    lambda: browser(headers=[(b"authorization", b"Bearer made-up")]),
    lambda: browser(user_type=UserType.ANONYMOUS),
    lambda: browser(user_id=None),
    lambda: _request(),
], ids=["no-cookie", "a-bearer-beside-the-cookie", "nobody-signed-in", "no-account", "no-session"])
async def test_the_apps_yes_never_replaces_the_persons_own_signed_in_browser(monkeypatch, request_of):
    monkeypatch.setattr(admin, "_bound_store", lambda: pytest.fail("store touched"))
    got = await admin.first_sign_in_for_app(request_of(), "accounts", allowed=True)
    assert got == {"error": "own_browser_only"}


@pytest.mark.asyncio
@pytest.mark.parametrize("door", ["app", "signed call"])
async def test_the_agents_of_a_person_follow_through_every_door(store, signed, door):
    async def ask(action):
        given = {"person": "provider:two"}
        if door == "app":
            return await admin.first_sign_in_for_app(browser(), action, allowed=True, given=given)
        return await admin.first_sign_in_for_signed_call(action, **SIGNED, given=given)

    assert "error" not in await ask("take_off") and store.followed == [store]
    assert "error" not in await ask("add_address") and store.followed == [store, store]


@pytest.mark.asyncio
@pytest.mark.parametrize("action,given", [
    ("take_off", {"address": "founder@example.test", "protected": frozenset()}),
    ("take_off", {"address": "two@example.test", "actor_subject": "provider:somebody"}),
    ("take_off", {"address": "two@example.test", "end_sessions": None}),
    ("accounts", {"server_accounts": frozenset()}),
    ("state", {"address": "two@example.test"}),
    ("delete_everybody", {}),
])
async def test_an_app_gives_only_the_fields_of_the_action(store, action, given):
    assert await admin.first_sign_in_for_app(browser(), action, allowed=True, given=given) == {"error": "not_allowed"}
    assert store.addresses == {} and store.kept_out == set() and store.ended == []


@pytest.mark.asyncio
async def test_the_protection_of_taking_off_holds_for_an_app_too(store):
    async def take_off(address, **who):
        return await admin.first_sign_in_for_app(browser(**who), "take_off", allowed=True, given={"address": address})
    assert await take_off("founder@example.test") == {"error": "protected"}
    assert await take_off(ACTOR) == {"error": "yourself"}
    # The same account under another address: the session's own subject counts.
    assert await take_off("two@example.test", user_id="provider:two") == {"error": "yourself"}
    assert store.addresses == {} and store.ended == []
    done = await take_off("two@example.test")
    assert done["failed_step"] is None and store.addresses == {"two@example.test": "kept_out"}
    assert store.ended == [["provider:two"], ["provider:two"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("action,setting", [("take_off", "_never_kept_out"), ("accounts", "_server_accounts")])
async def test_settings_that_cannot_be_read_are_unavailable(monkeypatch, store, action, setting):
    monkeypatch.setattr(admin, setting, lambda: None)
    given = {"address": "two@example.test"} if action == "take_off" else {}
    assert await admin.first_sign_in_for_app(browser(), action, allowed=True, given=given) == {"error": "unavailable"}
    assert store.addresses == {} and store.asked == []


@pytest.mark.asyncio
@pytest.mark.parametrize("given,error", [
    ({"page": 0}, "page_invalid"), ({"page": True}, "page_invalid"), ({"page": "2"}, "page_invalid"),
    ({"page": 10**9}, "page_invalid"), ({"query": "a" * 255}, "query_invalid"), ({"query": None}, "query_invalid"),
    ({"query": "a\x00"}, "query_invalid"),
])
async def test_a_page_or_a_search_that_is_none_is_said_and_not_asked(store, given, error):
    assert await admin.first_sign_in_for_app(browser(), "accounts", allowed=True, given=given) == {"error": error}
    assert store.asked == []


@pytest.mark.asyncio
async def test_a_list_that_cannot_answer_or_is_not_there_is_unavailable(monkeypatch, store):
    store.fail = True
    assert await admin.first_sign_in_for_app(browser(), "accounts", allowed=True) == {"error": "unavailable"}
    monkeypatch.setattr(admin, "_bound_store", lambda: None)
    assert await admin.first_sign_in_for_app(browser(), "accounts", allowed=True) == {"error": "unavailable"}


@pytest.mark.asyncio
async def test_the_platforms_own_way_still_asks_for_its_administrator(monkeypatch, store):
    assert await admin.first_sign_in_accounts(_request()) == {"error": "not_administrator"}
    assert store.asked == []

    async def administrator(_request):
        return True, ACTOR, None
    monkeypatch.setattr(admin, "_administrator", administrator)
    assert (await admin.first_sign_in_accounts(_request(), page=3))["page"] == 3


def test_the_servers_own_accounts_stand_beside_the_rule_and_let_nobody_in():
    entry = {"first_sign_in": {"known_only": True}, "server_accounts": [" Robot@Example.test ", "provider:Robot"]}
    assert server_accounts(entry) == {"Robot@Example.test", "robot@example.test", "provider:Robot"}
    assert first_sign_in(entry) == first_sign_in({"first_sign_in": {"known_only": True}})
    assert server_accounts({}) == server_accounts(None) == frozenset()
    for wrong in ("robot@example.test", [""], [7], {"a": 1}):
        with pytest.raises(ValueError):
            server_accounts({"server_accounts": wrong})


def test_the_servers_own_accounts_are_read_from_the_selected_entry(monkeypatch):
    from kdcube_ai_app.auth.tests.test_login_lane import _platform_auth, _settings

    monkeypatch.setattr(admin, "_platform_settings", lambda: _settings(_platform_auth(server_accounts=["robot@example.test"])))
    assert admin._server_accounts() == {"robot@example.test"}
    monkeypatch.setattr(admin, "_platform_settings", lambda: _settings(_platform_auth(server_accounts="robot")))
    assert admin._server_accounts() is None


SIGNED = {"proven": True, "administrator": "Founder@example.test", "noted_as": "from our other server"}


@pytest.fixture
def signed(monkeypatch, store):
    """The administrator of the settings has an account here. ``who.record`` is that account, ``who.grants`` its roles."""
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.authority_providers import bundle_login
    from kdcube_ai_app.auth import session_authority_runtime
    from kdcube_ai_app.auth.bundle import login_lane

    who = SimpleNamespace(grants=[SUPER_ADMIN_ROLE], groups_claim="", record={
        "sub": "provider:founder", "email": "founder@example.test", "roles": [], "metadata": {"email_verified": True}})
    store.people["provider:founder"] = "founder@example.test"

    class Sessions:
        async def get_user(self, account):
            return who.record if account == "provider:founder" else None
    monkeypatch.setattr(session_authority_runtime, "bundle_session_store_for", lambda **_: Sessions())
    monkeypatch.setattr(admin, "_platform_settings", lambda: None)
    monkeypatch.setattr(login_lane, "bundle_login_config", lambda _settings: SimpleNamespace(
        authority={}, provider={}, groups_claim=who.groups_claim))
    monkeypatch.setattr(bundle_login, "resolve_platform_grants", lambda **_: (who.grants, [], ""))
    return who


@pytest.mark.asyncio
async def test_a_signed_call_reads_and_changes_in_the_name_of_the_settings_administrator(store, signed):
    assert (await admin.first_sign_in_for_signed_call("accounts", **SIGNED, given={"page": 2}))["page"] == 2
    done = await admin.first_sign_in_for_signed_call("take_off", **SIGNED, given={"address": "two@example.test"})
    assert done["failed_step"] is None and store.addresses == {"two@example.test": "kept_out"}


@pytest.mark.asyncio
async def test_what_the_log_names_is_the_way_and_not_a_person(store, signed):
    noted = []

    async def add_address(*, address, actor):
        noted.append((address, actor))
        return {"added": True, "cleared": 0, "state": {}}
    store.add_address = add_address
    await admin.first_sign_in_for_signed_call("add_address", **SIGNED, given={"address": "new@example.test"})
    assert noted == [("new@example.test", "from our other server")]
    for wrong in ("", " ", None, "ana@example.test", "x" * 255):
        got = await admin.first_sign_in_for_signed_call("state", **{**SIGNED, "noted_as": wrong})
        assert got == {"error": "not_allowed"}


@pytest.mark.asyncio
@pytest.mark.parametrize("proven", [False, None, 1, "yes"])
async def test_a_call_the_app_has_not_proven_reaches_nothing(monkeypatch, proven):
    monkeypatch.setattr(admin, "_bound_store", lambda: pytest.fail("store touched"))
    assert await admin.first_sign_in_for_signed_call("state", **{**SIGNED, "proven": proven}) == {"error": "not_allowed"}


@pytest.mark.asyncio
@pytest.mark.parametrize("change,why", [
    ({"administrator": "two@example.test"}, "not_protected"), ({"administrator": ""}, "not_protected"),
    ({"record": None}, "no_account"), ({"disabled": True}, "switched_off"),
    ({"metadata": {"email_verified": False}}, "address_unconfirmed"), ({"metadata": {}}, "address_unconfirmed"),
    ({"email": "other@example.test"}, "address_unconfirmed"), ({"grants": []}, "no_role"),
])
async def test_without_a_protected_administrator_of_today_a_signed_call_reaches_nothing(store, signed, change, why):
    call = {**SIGNED, **{name: value for name, value in change.items() if name == "administrator"}}
    if "grants" in change:
        signed.grants, signed.record["roles"] = [], [SUPER_ADMIN_ROLE]   # what an old sign-in had doesn't count
    elif "record" in change:
        signed.record = None
    else:
        signed.record.update({name: value for name, value in change.items() if name != "administrator"})
    got = await admin.first_sign_in_for_signed_call("accounts", **call)
    assert got == {"error": "not_administrator", "why": why} and store.asked == []


@pytest.mark.asyncio
async def test_roles_from_a_group_count_as_of_the_last_sign_in(store, signed):
    signed.grants, signed.groups_claim, signed.record["roles"] = [], "groups", [SUPER_ADMIN_ROLE]
    assert (await admin.first_sign_in_for_signed_call("accounts", **SIGNED))["total"] == 0


@pytest.mark.asyncio
async def test_a_signed_call_never_changes_the_number_of_places(store, signed):
    """An action that is new for apps isn't open to signed calls either, until it is named for them too."""
    store.places = before = 3
    for given in ({"places": before + 1}, {"places": 0}, None):
        assert await admin.first_sign_in_for_signed_call("set_places", **SIGNED, given=given) == {"error": "not_allowed"}
    assert set(admin._FOR_APPS) - admin._FOR_SIGNED_CALLS == {"set_places"}
    assert store.places == before


@pytest.mark.asyncio
async def test_a_signed_call_never_takes_off_the_administrator_and_gives_no_protection(store, signed):
    async def call(**given):
        return await admin.first_sign_in_for_signed_call("take_off", **SIGNED, given=given)
    assert await call(address="founder@example.test") == {"error": "protected"}
    assert await call(person="provider:founder") == {"error": "protected"}
    assert await call(address="two@example.test", protected=frozenset()) == {"error": "not_allowed"}
    assert store.addresses == {} and store.ended == []


@pytest.mark.asyncio
async def test_an_administrator_that_cannot_be_read_is_unavailable(monkeypatch, store, signed):
    signed.record = {"metadata": 7, "email": "founder@example.test"}
    assert await admin.first_sign_in_for_signed_call("state", **SIGNED) == {"error": "unavailable"}
    monkeypatch.setattr(admin, "_never_kept_out", lambda: None)
    assert await admin.first_sign_in_for_signed_call("state", **SIGNED) == {"error": "unavailable"}
