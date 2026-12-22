# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The platform side of the server-held browser session: the session
authority's idle bound and sliding touch, the ``SessionBackend`` and
``LoginAttemptStore`` adapters, the gateway manager's slide, and the lane's
configuration from the platform provider config."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from connection_hub.server_side_login.cookies import StandardCookiePolicy
from connection_hub.server_side_login.flow import BrowserSessionFlow, LoginAttemptRejected
from connection_hub.server_side_login.model import LoginAttempt, SessionPolicy, VerifiedIdentity
from connection_hub.one_time_state import state_digest

from kdcube_ai_app.auth.AuthManager import AuthenticationError
from kdcube_ai_app.auth.bundle import BundleSessionAuthManager, BundleSessionAuthority
from kdcube_ai_app.auth.bundle.login_lane import (
    LOGIN_ROUTE,
    PlatformSessionBackend,
    RedisLoginAttemptStore,
    bundle_login_config,
    login_authenticator_is_oidc,
)
from kdcube_ai_app.auth.tests.test_bundle_sessions import FakeRedis


class Clock:
    def __init__(self, start: int = 1_800_000_000) -> None:
        self.now = start

    def __call__(self) -> float:
        return float(self.now)


class FakeUpstream:
    name = "fake-idp"

    def __init__(self, identity: VerifiedIdentity) -> None:
        self.identity = identity
        self.begun: list[LoginAttempt] = []

    async def begin(self, attempt: LoginAttempt) -> str:
        self.begun.append(attempt)
        return f"https://idp.example/authorize?state={attempt.state}"

    async def complete(self, params, attempt: LoginAttempt) -> VerifiedIdentity:
        assert params.get("state") == attempt.state
        return self.identity

    def logout_url(self, *, post_logout_redirect: str = "") -> str:
        return f"https://idp.example/logout?to={post_logout_redirect}"


def _authority(redis: FakeRedis | None = None) -> BundleSessionAuthority:
    return BundleSessionAuthority(tenant="t", project="p", redis=redis or FakeRedis(), secret="s3cret")


def _identity(**overrides) -> VerifiedIdentity:
    base = dict(provider="cognito", subject="abc-123", email="Person@Example.com", name="Person", email_verified=True, claims={"cognito:groups": ["staff"]})
    base.update(overrides)
    return VerifiedIdentity(**base)


def _attempt_store(authority: BundleSessionAuthority) -> RedisLoginAttemptStore:
    return RedisLoginAttemptStore(authority)


# ---- the authority: idle bound and touch ------------------------------------

@pytest.mark.asyncio
async def test_login_with_idle_bound_records_both_bounds_and_touch_slides_within_max(monkeypatch):
    clock = Clock()
    monkeypatch.setattr("kdcube_ai_app.auth.bundle.sessions.time.time", clock)
    redis = FakeRedis()
    authority = _authority(redis)
    await authority.register_user(sub="u1", username="u1")
    grant = await authority.login(sub="u1", ttl_seconds=3600 * 24, idle_ttl_seconds=600)

    record = json.loads(redis.values[authority._session_key(grant.session_id)])
    assert record["exp"] == clock.now + 600
    assert record["max_exp"] == clock.now + 3600 * 24
    assert record["last_seen"] == clock.now
    assert grant.claims["exp"] == clock.now + 3600 * 24, "the token carries the hard bound"
    assert grant.expires_at == clock.now + 600, "the grant reports the idle bound"

    clock.now += 300
    slid = await authority.touch(grant.session_id, expires_at=clock.now + 600, now=clock.now)
    assert slid is not None and slid["exp"] == clock.now + 600 and slid["last_seen"] == clock.now

    clock.now += 3600 * 23
    capped = await authority.touch(grant.session_id, expires_at=clock.now + 600, now=clock.now)
    assert capped is None, "the idle bound already passed: the session is gone"


@pytest.mark.asyncio
async def test_touch_never_moves_past_the_hard_bound(monkeypatch):
    clock = Clock()
    monkeypatch.setattr("kdcube_ai_app.auth.bundle.sessions.time.time", clock)
    authority = _authority()
    await authority.register_user(sub="u1", username="u1")
    grant = await authority.login(sub="u1", ttl_seconds=1000, idle_ttl_seconds=800)
    record = await authority.touch(grant.session_id, expires_at=clock.now + 5000, now=clock.now + 100)
    assert record["exp"] == clock.now + 1000


@pytest.mark.asyncio
async def test_validate_token_exposes_the_live_record():
    authority = _authority()
    await authority.register_user(sub="u1", username="u1")
    grant = await authority.login(sub="u1", ttl_seconds=1000, idle_ttl_seconds=800)
    verification = await authority.validate_token(grant.token)
    assert verification.record["session_id"] == grant.session_id
    assert verification.record["max_exp"] - verification.record["exp"] == 200


# ---- the gateway manager slides ----------------------------------------------

@pytest.mark.asyncio
async def test_auth_manager_slides_after_the_touch_interval(monkeypatch):
    clock = Clock()
    monkeypatch.setattr("kdcube_ai_app.auth.bundle.sessions.time.time", clock)
    redis = FakeRedis()
    authority = _authority(redis)
    await authority.register_user(sub="u1", username="u1", roles=["r"])
    policy = SessionPolicy(idle_ttl_seconds=600, max_ttl_seconds=3600, touch_interval_seconds=60)
    grant = await authority.login(sub="u1", ttl_seconds=policy.max_ttl_seconds, idle_ttl_seconds=policy.idle_ttl_seconds)
    manager = BundleSessionAuthManager(authority=authority, sliding=policy)
    key = authority._session_key(grant.session_id)

    clock.now += 30
    await manager.authenticate(grant.token)
    assert json.loads(redis.values[key])["exp"] == grant.expires_at, "inside the interval: no touch"

    clock.now += 60
    user = await manager.authenticate(grant.token)
    assert user.roles == ["r"]
    assert json.loads(redis.values[key])["exp"] == clock.now + 600, "past the interval: slid to idle from now"

    fixed = BundleSessionAuthManager(authority=authority)
    clock.now += 120
    await fixed.authenticate(grant.token)
    assert json.loads(redis.values[key])["exp"] == clock.now - 120 + 600, "no policy: no slide"


# ---- the adapters under the package flow --------------------------------------

@pytest.mark.asyncio
async def test_flow_over_the_platform_backend_issues_a_platform_session(monkeypatch):
    clock = Clock()
    monkeypatch.setattr("kdcube_ai_app.auth.bundle.sessions.time.time", clock)
    monkeypatch.setattr("kdcube_ai_app.auth.bundle.login_lane.time.time", clock)
    redis = FakeRedis()
    authority = _authority(redis)
    policy = SessionPolicy(idle_ttl_seconds=600, max_ttl_seconds=3600, touch_interval_seconds=60, attempt_ttl_seconds=120)
    seen: list[VerifiedIdentity] = []

    def grants(identity: VerifiedIdentity, platform_user_id: str):
        seen.append(identity)
        assert platform_user_id == "cognito:abc-123"
        return ["member"], ["chat:use"], "test"

    backend = PlatformSessionBackend(authority, grants=grants, policy=policy)
    upstream = FakeUpstream(_identity())
    flow = BrowserSessionFlow(
        backend=backend,
        attempts=_attempt_store(authority),
        upstream=upstream,
        cookies=StandardCookiePolicy(session_name="__Secure-LATC", secure=True),
        policy=policy,
        clock=clock,
    )

    start = await flow.begin_login("/app?tab=2")
    assert start.redirect_url.endswith(start.attempt.state)
    attempt_key = authority._ns(
        f"kdcube:auth:browser-login:{state_digest(start.attempt.state)}"
    )
    assert attempt_key in redis.values
    assert start.attempt.state not in redis.values[attempt_key]
    assert start.attempt.code_verifier not in redis.values[attempt_key]

    done = await flow.complete_login({"state": start.attempt.state, "code": "c"}, attempt_binding=start.attempt.binding)
    assert done.redirect_to == "/app?tab=2"
    assert done.session.subject == "cognito:abc-123"
    assert done.session.user["email"] == "person@example.com"
    assert done.session.user["roles"] == ["member"] and done.session.user["permissions"] == ["chat:use"]
    assert done.session_cookie.name == "__Secure-LATC" and done.session_cookie.http_only
    assert done.session_cookie.max_age == policy.max_ttl_seconds
    assert attempt_key not in redis.values, "the attempt is one-time"
    assert seen and seen[0].canonical_subject == "cognito:abc-123"

    verification = await authority.validate_token(done.session.token)
    assert verification.user.sub == "cognito:abc-123"
    assert verification.record["exp"] == clock.now + 600 and verification.record["max_exp"] == clock.now + 3600
    assert verification.record["metadata"]["upstream"] == "fake-idp"

    with pytest.raises(LoginAttemptRejected):
        await flow.complete_login({"state": start.attempt.state, "code": "c"}, attempt_binding=start.attempt.binding)

    clock.now += 61
    state = await flow.validate_request(done.session.token)
    assert state is not None and state.expires_at == clock.now + 600
    assert state.user["username"] == "person@example.com"

    ended = await flow.logout(done.session.token, post_logout_redirect="https://site.example/")
    assert ended.ended and ended.upstream_logout_url == "https://idp.example/logout?to=https://site.example/"
    assert await flow.validate_request(done.session.token) is None


@pytest.mark.asyncio
async def test_attempt_store_take_is_get_and_delete_and_respects_expiry():
    redis = FakeRedis()
    authority = _authority(redis)
    store = _attempt_store(authority)
    live = LoginAttempt(state="s1", binding="b", nonce="n", code_verifier="v", next_path="/x", created_at=1, expires_at=int(time.time()) + 60)
    await store.put(live)
    assert (await store.take("s1")).next_path == "/x"
    assert await store.take("s1") is None
    stale = LoginAttempt(state="s2", binding="b", nonce="n", code_verifier="v", next_path="/x", created_at=1, expires_at=2)
    await store.put(stale)
    assert await store.take("s2") is None


@pytest.mark.asyncio
async def test_attempt_store_rejects_a_pointer_restored_from_an_older_redis_run():
    redis = FakeRedis()
    authority = _authority(redis)
    store = _attempt_store(authority)
    attempt = LoginAttempt(
        state="restored",
        binding="b",
        nonce="n",
        code_verifier="verifier-secret",
        next_path="/x",
        created_at=1,
        expires_at=int(time.time()) + 60,
    )
    await store.put(attempt)

    redis.run_id = "new-redis-run"

    assert await store.take(attempt.state) is None
    assert _payload_keys(redis) == []


def _payload_keys(redis: FakeRedis) -> list[str]:
    return [key for key in redis.values if ":payload:login-attempts:" in key]


@pytest.mark.asyncio
async def test_an_abandoned_attempt_leaves_only_redis_keys_that_expire_with_it():
    """Regression: an attempt nobody completes must not outlive itself.

    Before the fix each attempt's payload became a record in the deployment's
    secret manager (one AWS Secrets Manager secret per attempt on AWS), which
    has no expiry; the abandoned ones accumulated and were billed monthly.
    """
    redis = FakeRedis()
    authority = _authority(redis)
    store = _attempt_store(authority)
    ttl = 600
    attempt = LoginAttempt(
        state="abandoned-state",
        binding="b",
        nonce="nonce-value",
        code_verifier="verifier-value",
        next_path="/x",
        created_at=1,
        expires_at=int(time.time()) + ttl,
    )

    await store.put(attempt)

    written = list(redis.values)
    assert len(written) == 2
    pointer = authority._ns(f"kdcube:auth:browser-login:{state_digest(attempt.state)}")
    assert pointer in written
    assert len(_payload_keys(redis)) == 1
    for key in written:
        assert 0 < redis.ttls[key] <= ttl
        for plain in (attempt.state, attempt.nonce, attempt.code_verifier, attempt.next_path):
            assert plain not in redis.values[key]


@pytest.mark.asyncio
async def test_a_completed_attempt_leaves_nothing_behind():
    redis = FakeRedis()
    authority = _authority(redis)
    store = _attempt_store(authority)
    attempt = LoginAttempt(state="done", binding="b", nonce="n", code_verifier="v", next_path="/x", created_at=1, expires_at=int(time.time()) + 60)
    await store.put(attempt)

    assert (await store.take("done")).code_verifier == "v"
    assert redis.values == {}


@pytest.mark.asyncio
async def test_an_attempt_started_before_the_redis_custody_is_refused_and_restarts():
    """An attempt whose payload was written to the secret provider by an older
    release cannot be completed after the move to Redis: the pointer is
    consumed, the attempt is unknown, and the browser starts a new sign-in."""
    from connection_hub.one_time_state import RedisRunBoundPointerStore, SecretBackedOneTimeStateStore

    from kdcube_ai_app.infra.secrets import InMemorySecretsManager, KDCubeEphemeralSecretStore

    redis = FakeRedis()
    authority = _authority(redis)
    legacy = SecretBackedOneTimeStateStore(
        pointers=RedisRunBoundPointerStore(redis, prefix=authority._ns("kdcube:auth:browser-login")),
        secrets=KDCubeEphemeralSecretStore(InMemorySecretsManager(), namespace="login-attempts"),
        purpose="browser-login",
    )
    await legacy.put("in-flight", {"state": "in-flight", "expires_at": int(time.time()) + 60}, ttl_seconds=60)

    assert await _attempt_store(authority).take("in-flight") is None
    assert redis.values == {}


class _UnreachableRedis:
    def __getattr__(self, name):
        from redis.exceptions import ConnectionError as RedisConnectionError

        def refuse(*_args, **_kwargs):
            raise RedisConnectionError("Connection refused")

        return refuse


@pytest.mark.asyncio
async def test_an_unreachable_store_raises_one_coded_safe_error():
    from kdcube_ai_app.auth.bundle.login_lane import LOGIN_ATTEMPT_STORE_UNAVAILABLE
    from kdcube_ai_app.infra.redis.one_time_state import OneTimeStateUnavailable

    store = _attempt_store(_authority(_UnreachableRedis()))
    attempt = LoginAttempt(state="s", binding="b", nonce="n", code_verifier="v", next_path="/x", created_at=1, expires_at=int(time.time()) + 60)

    for call in (lambda: store.put(attempt), lambda: store.take("s")):
        with pytest.raises(OneTimeStateUnavailable) as raised:
            await call()
        assert raised.value.code == LOGIN_ATTEMPT_STORE_UNAVAILABLE
        assert "Connection refused" not in str(raised.value) + raised.value.reason
        assert raised.value.__cause__ is not None


def test_the_login_lane_never_builds_a_secret_manager_store():
    import inspect

    from kdcube_ai_app.auth.bundle import login_lane

    source = inspect.getsource(login_lane)
    assert "ephemeral_secret_store" not in source
    assert "secret_store=" not in source


# ---- the lane's configuration ------------------------------------------------

def _platform_auth(authenticator_type: str = "multi_cognito", **provider_extra):
    return {
        "auth_provider": "bundle",
        "authority_id": "kdcube.platform",
        "provider_id": "server_login",
        "authority": {"platform": True, "grants": {}},
        "provider": {
            "type": "bundle",
            "input": {"authenticator_ref": {"authority_id": "kdcube.platform", "provider_id": "cognito"}, "groups_claim": "cognito:groups", **provider_extra.pop("input", {})},
            "issuer": {"ttl_seconds": 7200, "max_ttl_seconds": 86400, "cookie": {"same_site": "lax"}},
            **provider_extra,
        },
        "login_authenticator": {
            "ok": True,
            "provider": {
                "type": authenticator_type,
                "authenticator": {
                    "type": "cognito_id_token",
                    "region": "eu-west-1",
                    "user_pool_id": "eu-west-1_POOL",
                    "app_client_id": "client-id",
                    "hosted_ui_domain": "https://auth.example.com",
                },
            },
        },
    }


def _settings(platform_auth):
    return SimpleNamespace(
        connection_hub_platform_auth_config=lambda: platform_auth,
        AUTH=SimpleNamespace(AUTH_TOKEN_COOKIE_NAME="__Secure-LATC"),
    )


def test_config_resolves_cognito_authenticator_from_the_registry():
    config = bundle_login_config(_settings(_platform_auth()))
    assert config is not None
    assert config.connection_hub_bundle_id == "connection-hub@1-0"
    assert config.issuer_url == "https://cognito-idp.eu-west-1.amazonaws.com/eu-west-1_POOL"
    assert config.client_id == "client-id"
    assert config.hosted_ui_domain == "https://auth.example.com"
    assert config.authenticator_kind == "cognito"
    assert config.policy.idle_ttl_seconds == 7200 and config.policy.max_ttl_seconds == 86400
    assert config.session_cookie_name == "__Secure-LATC"
    assert config.groups_claim == "cognito:groups"
    assert LOGIN_ROUTE == "/api/platform/session/login"


@pytest.mark.asyncio
@pytest.mark.parametrize("authenticator_type", ["multi_cognito", "oidc"])
@pytest.mark.parametrize("input_policy", [{}, {"select_account": False}, {"select_account": True}])
async def test_interactive_account_selection_policy_reaches_the_hosted_authorize_url(
    monkeypatch, authenticator_type, input_policy,
):
    from connection_hub.server_side_login.oidc import OidcEndpoints, pkce_challenge
    from kdcube_ai_app.auth.bundle import login_lane

    platform_auth = _platform_auth(authenticator_type=authenticator_type, input=input_policy)
    if authenticator_type == "oidc":
        platform_auth["login_authenticator"]["provider"]["authenticator"]["issuer"] = "https://idp.example.test"
    config = bundle_login_config(_settings(platform_auth))
    expected_selection = input_policy.get("select_account", False)
    assert config.select_account is expected_selection
    monkeypatch.setattr(login_lane, "_ENDPOINTS", {config.issuer_url: OidcEndpoints(
        authorization_endpoint="https://auth.example.test/oauth2/authorize",
        token_endpoint="https://auth.example.test/oauth2/token", issuer=config.issuer_url,
    )})
    flow = await login_lane._upstream(config, redirect_uri="https://app.test/api/platform/session/callback")
    attempt = LoginAttempt(state="st", binding="b", nonce="n", code_verifier="v" * 43,
                           next_path="/", created_at=0, expires_at=999)
    query = parse_qs(urlsplit(await flow.begin(attempt)).query)
    if expected_selection:
        assert query["prompt"] == ["select_account"]
    else:
        assert "prompt" not in query
    assert "identity_provider" not in query and "login_hint" not in query
    assert query["state"] == ["st"] and query["nonce"] == ["n"]
    assert query["client_id"] == [config.client_id]
    assert query["redirect_uri"] == ["https://app.test/api/platform/session/callback"]
    assert query["code_challenge"] == [pkce_challenge(attempt.code_verifier)]
    assert query["code_challenge_method"] == ["S256"]


def _with_sign_in(**sign_in):
    platform_auth = _platform_auth()
    platform_auth["provider"]["issuer"]["sign_in"] = sign_in
    return _settings(platform_auth)


def test_the_sign_in_page_url_is_read_and_empty_by_default():
    assert bundle_login_config(_settings(_platform_auth())).sign_in_page_url == ""
    config = bundle_login_config(_with_sign_in(page_url="/api/integrations/bundles/t/p/app@1-0/public/sign_in?x=1"))
    assert config.sign_in_page_url == "/api/integrations/bundles/t/p/app@1-0/public/sign_in?x=1"


@pytest.mark.parametrize("value", [
    "https://evil.example.test/sign-in", "//evil.example.test/sign-in", "/\\evil.example.test",
    "sign-in", "javascript:alert(1)", "/sign-in\nLocation: x",
])
def test_a_sign_in_page_url_off_this_origin_is_refused(value):
    with pytest.raises(ValueError, match="issuer.sign_in.page_url must be a same-origin path"):
        bundle_login_config(_with_sign_in(page_url=value))


@pytest.mark.parametrize("value", ["true", "false", 1, 0, None])
def test_interactive_account_selection_policy_requires_a_boolean(value):
    with pytest.raises(ValueError, match="input.select_account must be a boolean"):
        bundle_login_config(_settings(_platform_auth(input={"select_account": value})))


def test_grants_lookup_uses_the_same_subject_as_direct_cognito(monkeypatch):
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.authority_providers import bundle_login
    from kdcube_ai_app.auth.bundle.login_lane import grants_resolver

    seen = {}

    def resolve_platform_grants(**kwargs):
        seen.update(kwargs)
        return ["member"], [], "test"

    monkeypatch.setattr(bundle_login, "resolve_platform_grants", resolve_platform_grants)
    resolve = grants_resolver(bundle_login_config(_settings(_platform_auth())))

    roles, permissions, source = resolve(_identity(), "cognito:abc-123")

    assert (roles, permissions, source) == (["member", "staff"], [], "test")
    assert seen["sub"] == "cognito:abc-123"
    assert seen["provider"] == "cognito" and seen["provider_subject"] == "abc-123"


def test_config_is_absent_without_a_bundle_provider_or_oidc_authenticator():
    assert login_authenticator_is_oidc({"auth_provider": "cognito"}) is False
    assert bundle_login_config(_settings({"auth_provider": "cognito"})) is None
    no_authenticator = _platform_auth()
    no_authenticator["login_authenticator"] = {}
    assert login_authenticator_is_oidc(no_authenticator) is False
    assert bundle_login_config(_settings(no_authenticator)) is None
    assert login_authenticator_is_oidc(_platform_auth()) is True


def test_config_max_ttl_is_never_below_idle_ttl():
    platform_auth = _platform_auth()
    platform_auth["provider"]["issuer"] = {"ttl_seconds": 7200, "max_ttl_seconds": 60}
    config = bundle_login_config(_settings(platform_auth))
    assert config.policy.max_ttl_seconds == 7200


# ---- a host that keeps its own login: tokens beside the session ---------------

class _Rejecting:
    async def authenticate(self, token):
        raise AssertionError("must not be called")

    async def authenticate_with_both(self, access_token, id_token):
        raise AssertionError("must not be called")


class _TokenManager:
    def __init__(self):
        self.calls = []

    async def authenticate(self, token):
        self.calls.append(("one", token, None)); return SimpleNamespace(sub="jwt-user")

    async def authenticate_with_both(self, access_token, id_token):
        self.calls.append(("both", access_token, id_token)); return SimpleNamespace(sub="jwt-user")


@pytest.mark.asyncio
async def test_session_or_token_manager_dispatches_by_credential_shape():
    from kdcube_ai_app.auth.bundle import SessionOrTokenAuthManager

    authority = _authority()
    await authority.register_user(sub="u1", username="u1")
    grant = await authority.login(sub="u1", ttl_seconds=600)
    tokens = _TokenManager()
    mapped = []

    async def map_user(user):
        mapped.append(user.sub)
        user.sub = f"cognito:{user.sub}"
        return user

    manager = SessionOrTokenAuthManager(
        BundleSessionAuthManager(authority=authority),
        tokens,
        token_user_mapper=map_user,
    )

    assert (await manager.authenticate(grant.token)).sub == "u1"
    assert (await manager.authenticate_with_both(grant.token, "ignored-id")).sub == "u1"
    assert tokens.calls == []

    assert (await manager.authenticate_with_both("eyJhbGciOi.jwt.sig", "eyJ.id.sig")).sub == "cognito:jwt-user"
    assert tokens.calls[-1] == ("both", "eyJhbGciOi.jwt.sig", "eyJ.id.sig")
    assert (await manager.authenticate("eyJhbGciOi.jwt.sig")).sub == "cognito:jwt-user"
    assert mapped == ["jwt-user", "jwt-user"]

    only_session = SessionOrTokenAuthManager(BundleSessionAuthManager(authority=authority), None)
    with pytest.raises(AuthenticationError):
        await only_session.authenticate("eyJhbGciOi.jwt.sig")
    with pytest.raises(AuthenticationError):
        await manager.authenticate("")


def test_accepted_cognito_providers_come_from_the_lane_authenticator():
    from kdcube_ai_app.auth.bundle.login_lane import accepted_cognito_providers

    platform_auth = _platform_auth()
    platform_auth["login_authenticator"]["provider"]["authenticator"]["trusted_providers"] = [
        {"alias": "staging", "kind": "cognito", "region": "eu-west-1", "user_pool_id": "eu-west-1_OTHER", "app_client_id": "other-client"},
    ]
    seen = {}

    def resolve(**kwargs):
        seen.update(kwargs); return ["primary", "staging"]

    settings = _settings(platform_auth)
    settings._resolve_cognito_trusted_providers = resolve
    config = bundle_login_config(settings)
    assert accepted_cognito_providers(config, settings) == ["primary", "staging"]
    assert seen["primary_pool_id"] == "eu-west-1_POOL" and seen["primary_client_id"] == "client-id"
    assert seen["registry_providers"][0]["alias"] == "staging"

    platform_auth["provider"]["input"]["accept_authenticator_tokens"] = False
    assert accepted_cognito_providers(bundle_login_config(settings), settings) == []


@pytest.mark.asyncio
async def test_a_missing_session_secret_raises_the_same_coded_error():
    """The payload is sealed with the session signing secret; when it is not
    configured the store answers the coded outcome, not BundleSessionInvalid."""
    from kdcube_ai_app.auth.bundle.login_lane import LOGIN_ATTEMPT_STORE_UNAVAILABLE
    from kdcube_ai_app.auth.bundle.sessions import BundleSessionInvalid
    from kdcube_ai_app.infra.redis.one_time_state import OneTimeStateUnavailable

    authority = _authority(FakeRedis())

    async def missing_secret():
        raise BundleSessionInvalid("bundle session secret is not configured")

    authority._resolve_secret = missing_secret
    store = _attempt_store(authority)
    attempt = LoginAttempt(state="s", binding="b", nonce="n", code_verifier="v", next_path="/x", created_at=1, expires_at=int(time.time()) + 60)

    with pytest.raises(OneTimeStateUnavailable) as raised:
        await store.put(attempt)
    assert raised.value.code == LOGIN_ATTEMPT_STORE_UNAVAILABLE
    assert isinstance(raised.value.__cause__, BundleSessionInvalid)


# ---- the platform's own sign-in page (issuer.login_page) --------------------

def _with_issuer(platform_auth, **issuer):
    platform_auth["provider"]["issuer"].update(issuer)
    return platform_auth


def test_the_login_page_is_the_authenticators_unless_the_lane_says_own():
    hosted = bundle_login_config(_settings(_platform_auth()))
    assert hosted.login_page == "hosted" and hosted.identity_providers == ()
    own = bundle_login_config(_settings(_with_issuer(
        _platform_auth(input={"identity_providers": ["Google", "LinkedIn"]}), login_page="own", sign_in={"title": "Sign in to the workspace"},
    )))
    assert own.login_page == "own"
    assert own.identity_providers == ("Google", "LinkedIn")
    assert own.region == "eu-west-1" and own.user_pool_id == "eu-west-1_POOL"
    assert own.sign_in_title == "Sign in to the workspace"
    assert own.trusted_proxy_hops == 0
    behind = bundle_login_config(_settings(_with_issuer(_platform_auth(), sign_in={"trusted_proxy_hops": 1})))
    assert behind.trusted_proxy_hops == 1


def test_the_lane_carries_the_pages_look_from_issuer_sign_in():
    from kdcube_ai_app.auth.bundle.sign_in_look import DEFAULT_COLORS, SignInLook

    assert bundle_login_config(_settings(_platform_auth())).look == SignInLook()
    looked = bundle_login_config(_settings(_with_issuer(_platform_auth(), login_page="own", sign_in={
        "title": "Sign in", "name": "Example App", "logo": "/sites/example/logo.svg", "colors": {"accent": "#3f6fc4"},
    })))
    assert looked.sign_in_title == "Sign in"
    assert looked.look.name == "Example App" and looked.look.logo == "/sites/example/logo.svg"
    assert looked.look.colors == {**DEFAULT_COLORS, "accent": "#3f6fc4"}


@pytest.mark.parametrize("issuer, input_cfg, message", [
    ({"login_page": "custom"}, {}, "issuer.login_page must be 'hosted' or 'own'"),
    ({}, {"identity_providers": "Google"}, "input.identity_providers must be a list"),
    ({"sign_in": {"trusted_proxy_hops": "1"}}, {}, "trusted_proxy_hops must be a whole number"),
    ({"sign_in": {"trusted_proxy_hops": -1}}, {}, "trusted_proxy_hops must be a whole number"),
])
def test_the_sign_in_settings_are_checked(issuer, input_cfg, message):
    with pytest.raises(ValueError, match=message):
        bundle_login_config(_settings(_with_issuer(_platform_auth(input=input_cfg), **issuer)))


def test_the_own_page_needs_a_cognito_authenticator():
    platform_auth = _with_issuer(_platform_auth(authenticator_type="oidc"), login_page="own")
    platform_auth["login_authenticator"]["provider"]["authenticator"]["issuer"] = "https://idp.example.test"
    with pytest.raises(ValueError, match="needs a Cognito authenticator"):
        bundle_login_config(_settings(platform_auth))


@pytest.mark.asyncio
async def test_a_listed_provider_reaches_the_authorize_url_only_when_asked(monkeypatch):
    from connection_hub.server_side_login.oidc import OidcEndpoints
    from kdcube_ai_app.auth.bundle import login_lane

    config = bundle_login_config(_settings(_platform_auth(input={"identity_providers": ["Google"], "select_account": True})))
    monkeypatch.setattr(login_lane, "_ENDPOINTS", {config.issuer_url: OidcEndpoints(
        authorization_endpoint="https://auth.example.test/oauth2/authorize",
        token_endpoint="https://auth.example.test/oauth2/token", issuer=config.issuer_url,
    )})
    flow = await login_lane._upstream(config, redirect_uri="https://app.test/api/platform/session/callback", client_secret="")
    assert flow.allows_identity_provider("Google") and not flow.allows_identity_provider("LinkedIn")
    attempt = LoginAttempt(state="st", binding="b", nonce="n", code_verifier="v" * 43, next_path="/",
                           created_at=0, expires_at=999, metadata={"identity_provider": "Google"})
    query = parse_qs(urlsplit(await flow.begin(attempt)).query)
    assert query["identity_provider"] == ["Google"] and query["prompt"] == ["select_account"]
