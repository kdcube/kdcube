# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A sign-in leaves the account's platform switch as it is. Only an explicit value changes it."""

from __future__ import annotations

import pytest

from kdcube_ai_app.auth.bundle.sessions import BundleSessionAuthority
from kdcube_ai_app.auth.tests.test_bundle_sessions import FakeRedis


@pytest.mark.asyncio
async def test_a_sign_in_leaves_a_switched_off_account_switched_off():
    authority = BundleSessionAuthority(tenant="tenant", project="project", redis=FakeRedis(), secret="secret")
    await authority.register_user(sub="cognito:ana", disabled=True)
    await authority.register_user(sub="cognito:ana")  # a sign-in names no switch
    assert (await authority.get_user("cognito:ana")).disabled is True
    await authority.register_user(sub="cognito:ana", disabled=False)
    assert (await authority.get_user("cognito:ana")).disabled is False


@pytest.mark.asyncio
async def test_a_new_account_starts_switched_on_only_when_told():
    authority = BundleSessionAuthority(tenant="tenant", project="project", redis=FakeRedis(), secret="secret")
    await authority.register_user(sub="cognito:bo")
    assert (await authority.get_user("cognito:bo")).disabled is False
