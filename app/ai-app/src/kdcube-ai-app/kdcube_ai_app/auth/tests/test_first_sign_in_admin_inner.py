# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The inner layer of the first-sign-in administration, against a fake store (no database)."""

import pytest

from kdcube_ai_app.auth.bundle import first_sign_in_admin as admin
from kdcube_ai_app.auth.bundle.first_sign_in_store import FirstSignInStoreError, FirstSignInStoreUncertain

ACTOR = "admin@example.test"


class FakeStore:
    def __init__(self, *, people=None, places=None, fail=False, uncertain=False):
        self.people = dict(people or {})  # subject -> email
        self.addresses = {}               # address -> state
        self.kept_out = set()             # subjects taken off
        self.places = places
        self.fail, self.uncertain = fail, uncertain

    def _check(self):
        if self.fail:
            raise FirstSignInStoreError("unavailable")
        if self.uncertain:
            raise FirstSignInStoreUncertain()

    async def add_address(self, *, address, actor):
        self._check()
        if address in self.addresses:
            return {"added": False, "cleared": 0}
        self.addresses[address] = "listed"
        return {"added": True, "cleared": 0, "state": await self.read_state()}

    async def let_in_person(self, *, subject, actor):
        self._check()
        if subject not in self.people:
            return {"outcome": "unknown_person"}
        if self.places is None or self.taken_count() >= self.places:
            return {"outcome": "no_place_left"}
        self.kept_out.discard(subject)
        return {"outcome": "let_in", "state": await self.read_state()}

    def taken_count(self):
        return len([one for one in self.people if one not in self.kept_out])

    async def set_places(self, *, places, actor):
        self._check()
        self.places = places
        return {"state": await self.read_state()}

    async def take_off(self, *, subject, address, subjects, actor):
        self._check()
        if address is not None:
            self.addresses[address] = "kept_out"
            self.kept_out.update(subjects)
            return {"address": {"address": address, "invited": False, "kept_out_now": True},
                    "person": {"was_in": False, "count": 0}, "place_freed": False,
                    "state": await self.read_state()}
        if subject not in self.people:
            return {"error": "unknown_person"}
        self.kept_out.update(subjects)
        return {"person": {"was_in": True, "count": 1}, "place_freed": False, "state": await self.read_state()}

    async def email_of(self, subject):
        self._check()
        return self.people.get(subject)

    async def end_late_sessions(self, address, accounts):
        return len(accounts) if self.addresses.get(address) == "kept_out" else 0

    async def accounts_for_email(self, email):
        self._check()
        return [one for one, mail in self.people.items() if mail == email]

    async def person_known(self, subject):
        self._check()
        return subject in self.people

    async def mails_of(self, accounts):
        self._check()
        return sorted({self.people[one] for one in accounts if one in self.people})

    async def read_state(self):
        self._check()
        return {"places": self.places, "taken": 0, "free": self.places or 0, "since": None,
                "addresses": [{"address": a, "state": s, "who": ACTOR, "when": None}
                              for a, s in self.addresses.items()],
                "people": [], "log": []}


@pytest.mark.asyncio
async def test_adding_an_address_answers_the_state_and_a_second_time_is_already_there():
    store = FakeStore()
    got = await admin.add_address(store, ACTOR, address="Ana@Example.test")
    assert got["addresses"][0]["address"] == "ana@example.test"
    assert await admin.add_address(store, ACTOR, address="ana@example.test") == {"error": "already_there"}


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["", "no-at-sign", "@example.test", "ana@", "a b@example.test"])
async def test_an_invalid_address_is_refused(bad):
    assert await admin.add_address(FakeStore(), ACTOR, address=bad) == {"error": "address_invalid"}


@pytest.mark.asyncio
async def test_letting_one_person_in_again_needs_a_place_else_no_place_left():
    store = FakeStore(people={"cognito:ana": "ana@example.test"}, places=1)
    store.kept_out.add("cognito:ana")  # taken off: she takes a place only if one is free
    assert "places" in await admin.add_address(store, ACTOR, person="cognito:ana")
    store.let_in_person = lambda **_kw: _async({"outcome": "no_place_left"})
    assert await admin.add_address(store, ACTOR, person="cognito:ana") == {"error": "no_place_left"}


async def _async(value):
    return value


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [-1, True, 1.5, "3", None, admin.MAX_PLACES + 1])
async def test_invalid_places_are_refused_with_places_invalid(bad):
    assert await admin.set_places(FakeStore(), ACTOR, places=bad) == {"error": "places_invalid"}


@pytest.mark.asyncio
async def test_setting_places_answers_the_state():
    store = FakeStore()
    got = await admin.set_places(store, ACTOR, places=50)
    assert got["places"] == 50 and store.places == 50


@pytest.mark.asyncio
async def test_taking_off_an_address_answers_its_parts_and_the_state_flat():
    async def ended(accounts, **_more):
        return len(accounts)
    got = await admin.take_off(FakeStore(), ACTOR, address="ana@example.test", end_sessions=ended)
    assert got["address"]["kept_out_now"] is True
    assert got["sessions_ended"] == 0 and got["failed_step"] is None
    assert "outcome" not in got and "added" not in got and "state" not in got
    assert "places" in got and "free" in got


@pytest.mark.asyncio
async def test_a_failed_session_ending_keeps_the_marks_and_says_sessions():
    async def broken(accounts, **_more):
        raise RuntimeError("down")
    store = FakeStore(people={"cognito:ana": "ana@example.test"})
    got = await admin.take_off(store, ACTOR, address="ana@example.test", end_sessions=broken)
    assert got["failed_step"] == "sessions" and got["address"]["kept_out_now"] is True
    assert store.addresses["ana@example.test"] == "kept_out"


@pytest.mark.asyncio
async def test_you_cannot_take_yourself_off():
    assert await admin.take_off(FakeStore(), ACTOR, address=ACTOR) == {"error": "yourself"}


@pytest.mark.asyncio
async def test_taking_off_an_unknown_person_is_refused():
    assert await admin.take_off(FakeStore(), ACTOR, person="nobody") == {"error": "unknown_person"}


@pytest.mark.asyncio
async def test_a_store_that_cannot_answer_is_unavailable_and_an_unknown_outcome_is_raised():
    assert await admin.set_places(FakeStore(fail=True), ACTOR, places=3) == {"error": "unavailable"}
    with pytest.raises(FirstSignInStoreUncertain):
        await admin.set_places(FakeStore(uncertain=True), ACTOR, places=3)


@pytest.mark.asyncio
async def test_a_saved_change_answers_its_new_state_flat():
    got = await admin.set_places(FakeStore(), ACTOR, places=3)
    assert got["places"] == 3 and "outcome" not in got and "state" not in got and "error" not in got


@pytest.mark.asyncio
async def test_exactly_one_of_address_and_person_or_address_invalid():
    store = FakeStore(people={"cognito:ana": "ana@example.test"})
    assert await admin.add_address(store, ACTOR) == {"error": "address_invalid"}
    assert await admin.add_address(store, ACTOR, address="ana@example.test", person="cognito:ana") == \
        {"error": "address_invalid"}
    assert await admin.take_off(store, ACTOR) == {"error": "address_invalid"}


@pytest.mark.asyncio
async def test_a_protected_person_cannot_be_taken_off():
    store = FakeStore(people={"cognito:founder": "founder@example.test"})
    got = await admin.take_off(store, ACTOR, person="cognito:founder",
                               protected=frozenset({"founder@example.test"}))
    assert got == {"error": "protected"}
