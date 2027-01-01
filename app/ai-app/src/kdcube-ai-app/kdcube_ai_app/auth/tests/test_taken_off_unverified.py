# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""An address taken off refuses a sign-in with that address, verified or not (no database: a stub connection)."""

import pytest

from kdcube_ai_app.auth.bundle.first_sign_in_store import FirstSignInStore


class _Connection:
    def __init__(self, kept_out_addresses):
        self.kept_out = set(kept_out_addresses)

    async def fetchrow(self, sql, *args):
        if "first_sign_in_people" in sql:
            return None
        if "first_sign_in_addresses" in sql and args and args[0] in self.kept_out:
            return {"?column?": 1}
        return None


class _Acquire:
    def __init__(self, connection):
        self.connection = connection

    async def __aenter__(self):
        return self.connection

    async def __aexit__(self, *_exc):
        return False


class _Pool:
    def __init__(self, connection):
        self.connection = connection

    def acquire(self):
        return _Acquire(self.connection)


def _store(kept_out):
    return FirstSignInStore(pool=_Pool(_Connection(kept_out)), tenant="tenant", project="project")


@pytest.mark.asyncio
async def test_a_taken_off_address_refuses_an_unverified_sign_in_with_it():
    store = _store({"second@example.test"})
    assert await store.taken_off(subject="cognito:legacy-account", email="second@example.test",
                                 email_verified=False) is True


@pytest.mark.asyncio
async def test_an_address_not_taken_off_is_not_refused():
    store = _store({"second@example.test"})
    assert await store.taken_off(subject="cognito:legacy-account", email="other@example.test",
                                 email_verified=False) is False
