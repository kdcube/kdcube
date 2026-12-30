# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A person taken off stays off: a second sign-in linked to their account is refused as that account too."""

import pytest

from kdcube_ai_app.auth.AuthManager import AuthenticationError
from kdcube_ai_app.auth.tests.test_platform_principal import ISSUER, _identity, _resolver


class BySubject:  # noqa: D101
    """As the real store compares: the exact subject, or the verified address that was taken off."""

    def __init__(self, subject, email):
        self.subject, self.email, self.asked = subject, email, []

    async def admit(self, **_kwargs):
        raise AssertionError("a linked account is not a new person")

    async def taken_off(self, *, subject, email, email_verified):
        self.asked.append(subject)
        return subject == self.subject or (email_verified and email.lower() == self.email)


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["google:first-subject", "subject-raw"])
async def test_a_second_sign_in_linked_to_a_taken_off_account_is_refused(tmp_path, target):
    listed = BySubject(target, "first@example.test")
    resolver, _authority, store, _redis = _resolver(tmp_path, sign_in_list=listed)
    store.upsert_edge(from_authority_id=ISSUER, from_provider="cognito", from_subject="subject-1",
                      to_user_id=target, proof={"type": "verified_link"})

    with pytest.raises(AuthenticationError):
        await resolver.resolve(_identity(email="second@example.test"))
    assert target in listed.asked or f"cognito:{target}" in listed.asked
