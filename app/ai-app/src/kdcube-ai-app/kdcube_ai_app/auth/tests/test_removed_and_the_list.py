# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Somebody whose sign-in was removed comes back: a new person, about whom the first-sign-in list decides."""

import pytest

from kdcube_ai_app.auth.bundle.first_sign_in import FirstSignInRefused
from kdcube_ai_app.auth.bundle.first_sign_in_store import REASON_NOT_INVITED, REASON_TAKEN_OFF, Admission
from kdcube_ai_app.auth.bundle.platform_principal import PlatformSignInRemoved
from kdcube_ai_app.auth.bundle.sessions import BundleSessionUserRemoved
from kdcube_ai_app.auth.tests.test_platform_principal import _identity, _ListStub, _resolver

REMOVED_AT = 1000
OLD, NEW = "google:subject-1", f"google:subject-1~{REMOVED_AT}"


def _removed(tmp_path, listed):
    """The resolver of a deployment where the person behind ``OLD`` was removed at ``REMOVED_AT``."""
    resolver, authority, store, _redis = _resolver(tmp_path, sign_in_list=listed)

    async def subject_for_sign_in(sub, *, started_at):
        assert sub == OLD
        if started_at is None or started_at <= REMOVED_AT:
            raise BundleSessionUserRemoved("removed")
        return NEW

    authority.subject_for_sign_in = subject_for_sign_in
    return resolver, store


def _person():
    return _identity(provider="google")


@pytest.mark.asyncio
async def test_the_list_is_asked_about_the_new_person(tmp_path):
    listed = _ListStub()
    resolver, store = _removed(tmp_path, listed)

    found = await resolver.resolve(_person(), started_at=REMOVED_AT + 1)

    assert found.user_id == NEW
    assert [(asked["subject"], asked["known_here"]) for asked in listed.calls] == [(NEW, False)]
    assert [edge["metadata"]["admitted_by"] for edge in store.list_edges(target_user_id=NEW, relationship="")] == ["place"]


@pytest.mark.asyncio
async def test_an_earlier_admission_doesnt_bring_them_back(tmp_path):
    resolver, store = _removed(tmp_path, _ListStub(Admission(False, REASON_NOT_INVITED)))

    with pytest.raises(FirstSignInRefused) as refused:
        await resolver.resolve(_person(), started_at=REMOVED_AT + 1)
    assert refused.value.reason == REASON_NOT_INVITED
    assert not store.list_edges(target_user_id=NEW, relationship="")


@pytest.mark.asyncio
async def test_whoever_was_taken_off_stays_off_after_a_removal(tmp_path):
    class OldOneTakenOff(_ListStub):
        async def taken_off(self, *, subject, email, email_verified):
            return subject == OLD

    listed = OldOneTakenOff()
    resolver, store = _removed(tmp_path, listed)

    with pytest.raises(FirstSignInRefused) as refused:
        await resolver.resolve(_person(), started_at=REMOVED_AT + 1)
    assert refused.value.reason == REASON_TAKEN_OFF and listed.calls == []
    assert not store.list_edges(target_user_id=NEW, relationship="")


@pytest.mark.asyncio
@pytest.mark.parametrize("started_at", [None, REMOVED_AT])
async def test_an_old_sign_in_is_refused_before_the_list_gives_a_place(tmp_path, started_at):
    listed = _ListStub()
    resolver, _store = _removed(tmp_path, listed)

    with pytest.raises(PlatformSignInRemoved):
        await resolver.resolve(_person(), started_at=started_at)
    assert listed.calls == []
