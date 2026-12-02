# SPDX-License-Identifier: MIT
"""Token verification with real RS256 tokens and the installed PyJWT.

The other auth tests stub the decode step. These sign real tokens with a
generated RSA key and verify them through the code paths the platform uses:
Cognito (single and multi-provider) against a JWKS, and Google ID tokens
through ``PyJWKClient`` against a local JWKS server.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.server
import json
import threading
import time

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from kdcube_ai_app.apps.chat.sdk.config_scopes import CognitoTrustedProviderConfig
from kdcube_ai_app.apps.chat.sdk.integrations.google.oidc import GoogleTokenInvalid, verify_google_id_token
from kdcube_ai_app.auth.AuthManager import AuthenticationError
from kdcube_ai_app.auth.OAuthManager import OAuthManager
from kdcube_ai_app.auth.implementations.cognito import CognitoAuthManager
from kdcube_ai_app.auth.implementations.multi_cognito import MultiCognitoAuthManager

REGION, POOL, CLIENT = "eu-west-1", "eu-west-1_pool", "app-client"
ISSUER = f"https://cognito-idp.{REGION}.amazonaws.com/{POOL}"
KID = "key-1"


def _key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


SIGNING_KEY = _key()
OTHER_KEY = _key()


def _jwk(private_key, kid=KID) -> dict:
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk.update({"kid": kid, "alg": "RS256", "use": "sig"})
    return jwk


def _sign(claims: dict, *, key=SIGNING_KEY, kid=KID) -> str:
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": kid})


def _cognito_claims(token_use: str, **overrides) -> dict:
    now = int(time.time())
    claims = {"sub": "user-1", "iss": ISSUER, "token_use": token_use, "iat": now, "exp": now + 600,
              "cognito:username": "user-1"}
    if token_use == "access":
        claims.update({"client_id": CLIENT, "username": "user-1", "cognito:groups": ["kdcube:role:registered"]})
    else:
        claims.update({"aud": CLIENT, "email": "user@example.com"})
    claims.update(overrides)
    return claims


@pytest.fixture
def jwks(monkeypatch):
    keys = {"keys": [_jwk(SIGNING_KEY)]}

    async def get_jwks_keys(self):
        return keys

    monkeypatch.setattr(OAuthManager, "get_jwks_keys", get_jwks_keys)
    return keys


def _cognito() -> CognitoAuthManager:
    return CognitoAuthManager.from_values(region=REGION, pool_id=POOL, client_id=CLIENT)


@pytest.mark.asyncio
async def test_cognito_accepts_real_access_and_id_tokens(jwks):
    user = await _cognito().authenticate_with_both(_sign(_cognito_claims("access")), _sign(_cognito_claims("id")))

    assert user.sub == "user-1"


@pytest.mark.asyncio
@pytest.mark.parametrize("token_factory, reason", [
    (lambda: _sign(_cognito_claims("id"), key=OTHER_KEY), "signed by a key the JWKS does not hold"),
    (lambda: _sign(_cognito_claims("id", exp=int(time.time()) - 10)), "expired"),
    (lambda: _sign(_cognito_claims("id", iss="https://cognito-idp.eu-west-1.amazonaws.com/other")), "other issuer"),
    (lambda: _sign(_cognito_claims("id", aud="other-client")), "other audience"),
    (lambda: _sign(_cognito_claims("id"), kid="unknown"), "unknown kid"),
])
async def test_cognito_refuses_a_bad_id_token(jwks, token_factory, reason):
    # The verifier lets PyJWT's own refusals through; callers treat both as a failed sign-in.
    with pytest.raises((AuthenticationError, jwt.InvalidTokenError)):
        await _cognito()._verify_id_token(token_factory())


@pytest.mark.asyncio
async def test_cognito_refuses_an_hs256_token_keyed_with_the_public_key(jwks):
    # Algorithm confusion: an HMAC token whose secret is the public key. Signed
    # by hand, because PyJWT itself refuses to use a PEM key as an HMAC secret.
    public_pem = SIGNING_KEY.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    header = _b64({"alg": "HS256", "typ": "JWT", "kid": KID})
    payload = _b64(_cognito_claims("id"))
    signature = base64.urlsafe_b64encode(
        hmac.new(public_pem, f"{header}.{payload}".encode(), hashlib.sha256).digest()).rstrip(b"=").decode()

    with pytest.raises((AuthenticationError, jwt.InvalidTokenError)):
        await _cognito()._verify_id_token(f"{header}.{payload}.{signature}")


def _b64(obj: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(obj, separators=(",", ":")).encode()).rstrip(b"=").decode()


@pytest.mark.asyncio
async def test_multi_cognito_selects_the_provider_and_verifies_real_tokens(jwks):
    manager = MultiCognitoAuthManager([
        CognitoTrustedProviderConfig(alias="other", region=REGION, user_pool_id="eu-west-1_other",
                                     app_client_id="other-client"),
        CognitoTrustedProviderConfig(alias="demo", region=REGION, user_pool_id=POOL, app_client_id=CLIENT),
    ])

    user = await manager.authenticate_with_both(_sign(_cognito_claims("access")), _sign(_cognito_claims("id")))

    assert user.sub == "user-1" and user.identity_provider == "demo" and user.issuer == ISSUER


class _JwksServer:
    """A local JWKS endpoint, with a path that redirects to it."""

    def __init__(self, jwks: dict):
        body = json.dumps(jwks).encode()

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 - http.server API
                if self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", "/jwks")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        self.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.server.server_port}{path}"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_exc):
        self.server.shutdown()
        self.server.server_close()


def _google_claims(**overrides) -> dict:
    now = int(time.time())
    claims = {"iss": "https://accounts.google.com", "sub": "g-1", "aud": "google-client", "iat": now,
              "exp": now + 600, "email": "user@example.com", "email_verified": True}
    claims.update(overrides)
    return claims


def test_google_id_token_verifies_through_pyjwkclient():
    with _JwksServer({"keys": [_jwk(SIGNING_KEY)]}) as server:
        claims = verify_google_id_token(_sign(_google_claims()), client_id="google-client", jwks_url=server.url("/jwks"))

    assert claims["sub"] == "g-1"


def test_google_id_token_with_another_audience_is_refused():
    with _JwksServer({"keys": [_jwk(SIGNING_KEY)]}) as server, pytest.raises(GoogleTokenInvalid):
        verify_google_id_token(_sign(_google_claims(aud="other")), client_id="google-client",
                               jwks_url=server.url("/jwks"))


def test_google_jwks_is_not_fetched_through_a_redirect():
    # The pinned PyJWT's PyJWKClient does not follow redirects (2.10 did), so a
    # JWKS reached only through one is not trusted.
    with _JwksServer({"keys": [_jwk(SIGNING_KEY)]}) as server, pytest.raises(GoogleTokenInvalid):
        verify_google_id_token(_sign(_google_claims()), client_id="google-client", jwks_url=server.url("/redirect"))
