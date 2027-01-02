# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The first-sign-in list as the sign-in reaches it: unbound means unavailable, never open."""

import pytest

from kdcube_ai_app.auth.bundle.first_sign_in_store import REASON_UNAVAILABLE, FirstSignInStoreError
from kdcube_ai_app.auth.session_authority_runtime import (
    BoundFirstSignInList,
    reset_session_authority_runtime_for_tests,
)


@pytest.mark.asyncio
async def test_unbound_list_refuses_admission_as_unavailable():
    reset_session_authority_runtime_for_tests()
    bound = BoundFirstSignInList(tenant="tenant", project="project")

    with pytest.raises(FirstSignInStoreError) as refused:
        await bound.admit(subject="cognito:subject-1", email="p@example.test", email_verified=True,
                          known_here=False)

    assert refused.value.args == (REASON_UNAVAILABLE,)


@pytest.mark.asyncio
async def test_unbound_list_refuses_the_taken_off_read_as_unavailable():
    reset_session_authority_runtime_for_tests()
    bound = BoundFirstSignInList(tenant="tenant", project="project")

    with pytest.raises(FirstSignInStoreError) as refused:
        await bound.taken_off(subject="cognito:subject-1", email="p@example.test", email_verified=True)

    assert refused.value.args == (REASON_UNAVAILABLE,)
