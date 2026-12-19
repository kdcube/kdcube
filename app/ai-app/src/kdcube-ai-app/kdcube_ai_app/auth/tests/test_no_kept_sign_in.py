# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A verified user is never kept: each call verifies the access token again."""

import pytest

from kdcube_ai_app.auth.AuthManager import AuthenticationError
from kdcube_ai_app.auth.OAuthManager import OAuth2Config, OAuthManager


class _Manager(OAuthManager):
    def __init__(self):
        super().__init__(OAuth2Config(
            oauth2_issuer="https://issuer.example", oauth2_audience="app-client",
            oauth2_jwks_url="https://issuer.example/jwks", verification_method="jwks"))
        self.access_valid = True
        self.verified = 0

    async def _jwt_verify(self, token, *, audience=None, verify_audience=False):
        if token == "id":
            return {"sub": "user-1", "username": "user", "email": "u@example.com", "exp": 4102444800}
        self.verified += 1
        if not self.access_valid:
            raise AuthenticationError("Token expired")
        return {"sub": "user-1", "username": "user", "roles": ["member"], "exp": 4102444800}


@pytest.mark.asyncio
async def test_each_call_verifies_the_access_token():
    manager = _Manager()
    await manager.authenticate("access")
    await manager.authenticate("access")
    assert manager.verified == 2


@pytest.mark.asyncio
async def test_an_expired_access_token_is_refused_while_the_id_token_lives():
    manager = _Manager()
    user = await manager.authenticate_with_both("access", "id")
    assert user.email == "u@example.com"
    manager.access_valid = False
    with pytest.raises(AuthenticationError):
        await manager.authenticate_with_both("access", "id")
    with pytest.raises(AuthenticationError):
        await manager.authenticate("access")
