# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""KDCube's adapter for the server-side login lane.

The session itself (one HttpOnly cookie, a one-time browser-bound login
attempt, sliding renewal, and the OIDC code flow) is
``connection_hub.server_side_login``, host-neutral. This module is the host:

- ``PlatformSessionBackend``: the package's ``SessionBackend`` over the
  platform session authority (``BundleSessionAuthority``): the Redis session
  registry, the platform user record, the ``kst1`` token, roles and
  permissions resolved through the Connection Hub authority registry's
  grants (``resolve_platform_grants``, the same rule the Google reference
  login applies).
- ``RedisLoginAttemptStore``: secret-backed one-time login attempts with a
  digest-only, Redis-run-bound pointer beside the sessions.
- ``platform_login_flow``: the flow assembled from the deployment's
  descriptors. The selected platform provider (``auth.connection_hub``) must
  be a server-side lane (``bundle``) whose ``input`` authenticator is a
  Cognito or OIDC provider; that authenticator's
  issuer, client id, secret reference and hosted UI come from the registry,
  never from the browser.

Nothing here is reachable from the browser but through the ingress router
(``apps/chat/ingress/platform_session.py``); the router is the only place
that knows FastAPI.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Mapping

from connection_hub.server_side_login.cookies import StandardCookiePolicy
from connection_hub.hub.edges import ConnectionEdgeStore
from connection_hub.server_side_login.flow import BrowserSessionFlow
from connection_hub.server_side_login.model import (
    IssuedSession,
    LoginAttempt,
    SessionPolicy,
    SessionState,
    VerifiedIdentity,
)
from connection_hub.server_side_login.oidc import OidcClientConfig, OidcCodeFlow, OidcEndpoints
from connection_hub.server_side_login.protocols import UpstreamIdentity
from connection_hub.one_time_state import (
    OneTimeStateError,
    RedisRunBoundPointerStore,
    SecretBackedOneTimeStateStore,
)

from kdcube_ai_app.auth.AuthManager import AuthenticationError
from kdcube_ai_app.auth.addresses import address_key
from kdcube_ai_app.auth.bundle.sign_in_look import SignInLook, sign_in_look
from kdcube_ai_app.auth.bundle.sessions import (
    BundleSessionAuthority,
    BundleSessionError,
    BundleSessionInvalid,
    BundleSessionUserRemoved,
    get_bundle_session_authority,
)
from kdcube_ai_app.infra.redis.one_time_state import (
    OneTimeStateUnavailable,
    RedisOneTimeStatePayloadStore,
    is_custody_failure,
)
from kdcube_ai_app.auth.bundle.first_sign_in import FirstSignIn, first_sign_in
from kdcube_ai_app.auth.bundle.platform_principal import (
    PlatformPrincipalResolution,
    PlatformPrincipalResolver,
    PlatformSignInRemoved,
    canonical_platform_user_id,
)
from kdcube_ai_app.apps.utils.public_origin import trusted_public_origin

logger = logging.getLogger(__name__)

LOGIN_ROUTE = "/api/platform/session/login"
CALLBACK_ROUTE = "/api/platform/session/callback"
# The one post-logout URL an identity provider needs per origin: the browser
# comes back here after the upstream sign-out and continues to the
# destination the logout carried in the return cookie.
SIGNED_OUT_ROUTE = "/api/platform/session/signed-out"
# The website's own sign-in page and its steps (issuer.login_page: own).
SIGN_IN_PAGE_ROUTE = "/api/platform/session/sign-in"
PASSWORD_ROUTE = "/api/platform/session/password"
CHALLENGE_ROUTE = "/api/platform/session/challenge"
RESET_ROUTE = "/api/platform/session/reset"
RESET_CONFIRM_ROUTE = "/api/platform/session/reset/confirm"
LOGIN_PAGES = ("hosted", "own")
RETURN_COOKIE_TTL_SECONDS = 300
LOGOUT_ROUTE = "/api/platform/logout"
PROFILE_ROUTE = "/profile"

BUNDLE_LOGIN_TYPES = {"bundle"}
OIDC_AUTHENTICATOR_TYPES = {"cognito", "multi_cognito", "multi-cognito", "cognito_id_token", "oidc"}

GrantsResolver = Callable[[VerifiedIdentity, str], tuple[list[str], list[str], str]]
#: ``resolve(identity, started_at=...)``: the person, given when the sign-in began.
PrincipalResolver = Callable[..., Awaitable[PlatformPrincipalResolution]]
#: The attempt's start, carried in its metadata from the attempt store to the backend.
SIGN_IN_STARTED_AT = "sign_in_started_at"


def _same_origin_path(value: str) -> bool:
    """A path on this origin: '/' then anything but a second '/' or a backslash,
    with no control characters, so a browser can't read it as another host."""
    return (
        value.startswith("/")
        and not value.startswith("//")
        and "\\" not in value
        and not any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)
    )


def _str(value: Any) -> str:
    return str(value or "").strip()


def _dict(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _int(value: Any, default: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def _platform_subject(identity: VerifiedIdentity) -> str:
    """Default principal for the first verified sign-in identity."""

    return canonical_platform_user_id(
        provider=identity.provider,
        subject=identity.subject,
    )


async def _default_principal_resolver(
    identity: VerifiedIdentity,
    *,
    started_at: int | None = None,
) -> PlatformPrincipalResolution:
    del started_at
    return PlatformPrincipalResolution(
        user_id=_platform_subject(identity),
        source="canonical_verified_identity",
    )


# ---- the backend over the platform session authority -------------------------

class PlatformSessionBackend:
    """``SessionBackend`` over ``BundleSessionAuthority``.

    ``grants`` decides the roles and permissions a verified identity gets on
    the platform user record; the flow never sees that decision.
    """

    def __init__(
        self,
        authority: BundleSessionAuthority,
        *,
        grants: GrantsResolver,
        principal_resolver: PrincipalResolver | None = None,
        policy: SessionPolicy,
        issued_by: str = "kdcube.platform.session",
        never_kept_out: frozenset[str] = frozenset(),
    ) -> None:
        self._authority = authority
        self._never_kept_out = frozenset(address_key(one) for one in never_kept_out)
        self._grants = grants
        self._principal_resolver = principal_resolver or _default_principal_resolver
        self._policy = policy
        self._issued_by = issued_by

    async def login_or_register(
        self,
        identity: VerifiedIdentity,
        *,
        expires_at: int,
        metadata: Mapping[str, Any] | None = None,
    ) -> IssuedSession:
        try:
            return await self._issue_session(identity, expires_at=expires_at, metadata=metadata)
        except BundleSessionInvalid:
            # Switched off between the check and the session: the check again says why. Never a server error.
            await self._principal_resolver(identity)
            raise AuthenticationError("Platform identity mapping is unavailable") from None

    async def _issue_session(
        self,
        identity: VerifiedIdentity,
        *,
        expires_at: int,
        metadata: Mapping[str, Any] | None = None,
    ) -> IssuedSession:
        now = int(time.time())
        facts = dict(metadata or {})
        started_at = _int(facts.pop(SIGN_IN_STARTED_AT, None), 0) or None
        principal = await self._principal_resolver(identity, started_at=started_at)
        sub = principal.user_id
        email = address_key(identity.email)
        username = email or f"{identity.provider}_{identity.subject}"
        roles, permissions, binding_source = self._grants(identity, sub)
        # A protected verified address is switched on at every sign-in; any other sign-in leaves the switch as it is.
        protected = identity.email_verified is True and bool(email) and email in self._never_kept_out
        login = self._authority.login_or_register(
            disabled=False if protected else None,
            sub=sub,
            username=username,
            email=email or None,
            name=identity.name or email or username,
            roles=roles,
            permissions=permissions,
            provider=identity.provider,
            provider_subject=identity.subject,
            metadata={
                "source": self._issued_by,
                "role_binding_source": binding_source,
                "principal_resolution_source": principal.source,
                "principal_edge_id": principal.edge_id,
                **{k: v for k, v in facts.items() if isinstance(v, (str, int, float, bool))},
                # The provider's verdict on the email, recorded only when it
                # gave one: an absent claim stays absent, so the session
                # reads it as unknown rather than as "not verified".
                **(
                    {"email_verified": identity.email_verified}
                    if isinstance(getattr(identity, "email_verified", None), bool)
                    else {}
                ),
            },
            ttl_seconds=self._policy.max_ttl_seconds,
            idle_ttl_seconds=max(1, int(expires_at) - now),
        )
        try:
            grant = await login
        except BundleSessionUserRemoved as exc:
            raise PlatformSignInRemoved("This account was deleted") from exc
        try:
            # The second look, after the session is made: taken off in the meantime ends it at once.
            await self._principal_resolver(identity)
        except AuthenticationError as exc:
            from kdcube_ai_app.auth.bundle.first_sign_in_store import REASON_TAKEN_OFF

            if getattr(exc, "reason", None) == REASON_TAKEN_OFF:
                # Taken off in the meantime: every session of the person ends.
                await self._authority.invalidate_user(sub)
            else:
                # Refused for any other reason, or the list could not answer: only the session just made ends.
                await self._authority.logout(session_id=grant.session_id)
            raise
        claims = dict(grant.claims or {})
        return IssuedSession(
            token=grant.token,
            session_id=grant.session_id,
            subject=sub,
            issued_at=int(claims.get("iat") or now),
            expires_at=int(grant.expires_at),
            user=grant.user.to_public_dict(),
        )

    @staticmethod
    def _state(record: Mapping[str, Any], user: Mapping[str, Any]) -> SessionState:
        issued_at = int(record.get("iat") or 0)
        return SessionState(
            session_id=_str(record.get("session_id")),
            subject=_str(record.get("sub")),
            issued_at=issued_at,
            expires_at=int(record.get("exp") or 0),
            last_seen_at=int(record.get("last_seen") or issued_at),
            provider=_str(record.get("provider")),
            provider_subject=_str(record.get("provider_subject")),
            user=dict(user),
        )

    async def validate(self, token: str, *, now: int) -> SessionState | None:
        try:
            verification = await self._authority.validate_token(token, now=now)
        except BundleSessionError:
            return None
        return self._state(verification.record, verification.user.to_public_dict())

    async def touch(self, session_id: str, *, expires_at: int, now: int) -> SessionState | None:
        record = await self._authority.touch(session_id, expires_at=expires_at, now=now)
        if record is None:
            return None
        user = await self._authority.get_user(_str(record.get("sub")))
        return self._state(record, user.to_public_dict() if user is not None else {})

    async def logout(self, token: str) -> bool:
        try:
            return bool(await self._authority.logout(token=token))
        except BundleSessionError:
            return False


# ---- one-time login attempts in Redis -----------------------------------------

LOGIN_ATTEMPT_NAMESPACE = "login-attempts"
LOGIN_ATTEMPT_STORE_UNAVAILABLE = "login_attempt_store_unavailable"
_LOGIN_ATTEMPT_STORE_REASON = (
    "The sign-in attempt could not be stored or read right now. Start the sign-in again."
)


def _attempt_store_unavailable(exc: BaseException, *, operation: str) -> OneTimeStateUnavailable:
    logger.warning(
        "[platform-session] login attempt store unavailable code=%s operation=%s error=%s",
        LOGIN_ATTEMPT_STORE_UNAVAILABLE,
        operation,
        type(exc).__name__,
    )
    return OneTimeStateUnavailable(LOGIN_ATTEMPT_STORE_UNAVAILABLE, reason=_LOGIN_ATTEMPT_STORE_REASON)


class RedisLoginAttemptStore:
    """``LoginAttemptStore`` with a run-bound Redis pointer and a sealed Redis
    payload that expires with the attempt.

    Most attempts are abandoned (a visitor opens the sign-in page and leaves),
    so nothing here may outlive the attempt or cost anything per record: the
    payload is never written to the deployment's secret manager.
    """

    def __init__(
        self, authority: BundleSessionAuthority, *, on_attempt_taken: Callable[[str], None] | None = None,
    ) -> None:
        self._authority = authority
        self._on_attempt_taken = on_attempt_taken

    async def _store(self) -> SecretBackedOneTimeStateStore:
        redis = await self._authority._redis_client()
        prefix = self._authority._ns("kdcube:auth:browser-login")
        return SecretBackedOneTimeStateStore(
            pointers=RedisRunBoundPointerStore(redis, prefix=prefix),
            secrets=RedisOneTimeStatePayloadStore(
                redis,
                prefix=prefix,
                namespace=LOGIN_ATTEMPT_NAMESPACE,
                seal_secret=self._authority._resolve_secret,
            ),
            purpose="browser-login",
        )

    async def put(self, attempt: LoginAttempt) -> None:
        ttl = max(1, int(attempt.expires_at) - int(time.time()))
        payload = {
            "state": attempt.state,
            "binding": attempt.binding,
            "nonce": attempt.nonce,
            "code_verifier": attempt.code_verifier,
            "next_path": attempt.next_path,
            "created_at": attempt.created_at,
            "expires_at": attempt.expires_at,
            "upstream": attempt.upstream,
            "metadata": dict(attempt.metadata or {}),
        }
        try:
            await (await self._store()).put(
                attempt.state,
                payload,
                ttl_seconds=ttl,
            )
        except Exception as exc:
            if is_custody_failure(exc, OneTimeStateError, BundleSessionInvalid):
                raise _attempt_store_unavailable(exc, operation="put") from exc
            raise

    async def take(self, state: str) -> LoginAttempt | None:
        """The attempt, once; ``None`` when it is unknown, used or expired.

        An attempt started before a deployment that changed the store (for
        example from the secret provider to Redis) is unknown here, so its
        callback is refused and the browser starts a new sign-in.
        """
        try:
            data = await (await self._store()).pop(_str(state))
        except Exception as exc:
            if is_custody_failure(exc, OneTimeStateError, BundleSessionInvalid):
                raise _attempt_store_unavailable(exc, operation="take") from exc
            raise
        if data is None:
            return None
        if int(data.get("expires_at") or 0) <= int(time.time()):
            return None
        attempt = LoginAttempt(
            state=_str(data.get("state")),
            binding=_str(data.get("binding")),
            nonce=_str(data.get("nonce")),
            code_verifier=_str(data.get("code_verifier")),
            next_path=_str(data.get("next_path")) or "/",
            created_at=int(data.get("created_at") or 0),
            expires_at=int(data.get("expires_at") or 0),
            upstream=_str(data.get("upstream")),
            metadata={
                **_dict(data.get("metadata")),
                SIGN_IN_STARTED_AT: int(data.get("created_at") or 0),
            },
        )
        if self._on_attempt_taken is not None:
            self._on_attempt_taken(attempt.next_path)
        return attempt


# ---- configuration from the deployment's descriptors --------------------------

@dataclass(frozen=True)
class BundleLoginConfig:
    """What the server-side login lane needs, resolved from the Connection Hub
    authority registry through the platform's selected provider."""

    connection_hub_bundle_id: str
    provider_id: str
    authority_id: str
    provider: dict[str, Any]
    authority: dict[str, Any]
    authenticator_type: str
    identity_provider: str
    issuer_url: str
    client_id: str
    client_secret_ref: str
    hosted_ui_domain: str
    scopes: tuple[str, ...]
    redirect_uri: str
    groups_claim: str
    policy: SessionPolicy
    cookie_secure: bool
    cookie_same_site: str
    cookie_domain: str
    session_cookie_name: str
    select_account: bool = False
    # issuer.login_page: "hosted" (the authenticator's own page, the default) or
    # "own" (the platform's sign-in page: password, challenges, reset; Cognito only).
    login_page: str = "hosted"
    # input.identity_providers: the authenticator's federated providers a sign-in
    # may go straight to, by the exact name the authenticator knows (Cognito:
    # "Google", or an OIDC provider's name such as "LinkedIn"). Empty: none.
    identity_providers: tuple[str, ...] = ()
    region: str = ""
    user_pool_id: str = ""
    # issuer.sign_in.*: what the own page shows (its title and the name an
    # authenticator app gives the account).
    sign_in_title: str = ""
    # issuer.sign_in.trusted_proxy_hops: how many proxies in front of the
    # platform's nginx append to X-Forwarded-For (a load balancer, a tunnel).
    # The sign-in throttle counts the address that many entries left of the one
    # nginx appended; 0 takes nginx's own entry, which no client can forge.
    trusted_proxy_hops: int = 0
    # issuer.sign_in.page_url: where the login route sends a browser to sign in
    # when the own page is on (issuer.login_page: own): a same-origin path, for
    # example an app's public sign-in operation that drives the password steps
    # itself. Empty: the platform's own page, SIGN_IN_PAGE_ROUTE.
    sign_in_page_url: str = ""
    # issuer.sign_in.name, .logo and .colors: the application's name, logo and
    # colours on the own sign-in page and the signed-out page (auth/bundle/sign_in_look.py).
    look: SignInLook = field(default_factory=SignInLook)
    # first_sign_in.*: who may sign in here for the first time (auth/bundle/first_sign_in.py).
    first_sign_in: FirstSignIn = field(default_factory=FirstSignIn)

    @property
    def authenticator_kind(self) -> str:
        return "cognito" if "cognito" in self.authenticator_type else "oidc"


def _cognito_issuer(authenticator: Mapping[str, Any]) -> str:
    explicit = _str(authenticator.get("issuer"))
    if explicit:
        return explicit
    region = _str(authenticator.get("region"))
    pool = _str(authenticator.get("user_pool_id") or authenticator.get("pool_id"))
    if region and pool:
        return f"https://cognito-idp.{region}.amazonaws.com/{pool}"
    return ""


def login_authenticator_is_oidc(platform_auth: Mapping[str, Any] | None) -> bool:
    """Whether the selected bundle lane uses a Cognito or OIDC authenticator."""
    if not isinstance(platform_auth, Mapping) or _str(platform_auth.get("auth_provider")) != "bundle":
        return False
    resolved = _dict(platform_auth.get("login_authenticator"))
    provider = _dict(resolved.get("provider"))
    provider_type = _str(provider.get("type") or resolved.get("provider_type")).lower().replace("-", "_")
    return bool(provider) and provider_type in {t.replace("-", "_") for t in OIDC_AUTHENTICATOR_TYPES}


_LANE_WARNING_EVERY_SECONDS = 60.0
_last_lane_warning: list[float | None] = [None]


def _warn_lane_unreadable() -> None:
    """The sign-in setting could not be read. Logged at warning, at most once a minute, without its details."""
    now = time.monotonic()
    last = _last_lane_warning[0]
    if last is not None and now - last < _LANE_WARNING_EVERY_SECONDS:
        return
    _last_lane_warning[0] = now
    logger.warning("Connection Hub platform provider lookup failed; pool tokens are refused until it reads again")


def bundle_login_config(settings: Any | None = None) -> BundleLoginConfig | None:
    """The lane's configuration, or ``None`` when this deployment does not
    select a bundle lane with an OIDC or Cognito authenticator."""
    from kdcube_ai_app.apps.chat.sdk.config import get_settings

    settings = settings or get_settings()
    try:
        platform_auth = settings.connection_hub_platform_auth_config()
    except Exception:  # noqa: BLE001 - unreadable: no lane, and the refusal of pool tokens is the same
        _warn_lane_unreadable()
        return None
    if not login_authenticator_is_oidc(platform_auth):
        return None
    provider = _dict(platform_auth.get("provider"))
    resolved_authenticator = _dict(platform_auth.get("login_authenticator"))
    authenticator_provider = _dict(resolved_authenticator.get("provider"))
    authenticator_type = _str(
        authenticator_provider.get("type") or resolved_authenticator.get("provider_type")
    ).lower().replace("-", "_")
    identity_provider = (
        "cognito"
        if "cognito" in authenticator_type
        else _str(resolved_authenticator.get("provider_type") or authenticator_type).lower()
    )
    authenticator = _dict(authenticator_provider.get("authenticator")) or authenticator_provider
    issuer_url = _cognito_issuer(authenticator) if "cognito" in authenticator_type else _str(authenticator.get("issuer"))
    client_id = _str(authenticator.get("app_client_id") or authenticator.get("client_id"))
    if not issuer_url or not client_id:
        logger.warning(
            "Platform server-side login %s: the authenticator lacks issuer or client id",
            platform_auth.get("provider_id"),
        )
        return None
    input_cfg = _dict(provider.get("input"))
    select_account = input_cfg.get("select_account", False)
    if not isinstance(select_account, bool):
        raise ValueError("input.select_account must be a boolean")
    raw_providers = input_cfg.get("identity_providers") or ()
    if not isinstance(raw_providers, (list, tuple)):
        raise ValueError("input.identity_providers must be a list of provider names")
    identity_providers = tuple(_str(name) for name in raw_providers if _str(name))
    issuer_cfg = _dict(provider.get("issuer"))
    login_page = (_str(issuer_cfg.get("login_page")) or "hosted").lower()
    if login_page not in LOGIN_PAGES:
        raise ValueError("issuer.login_page must be 'hosted' or 'own'")
    if login_page == "own" and "cognito" not in authenticator_type:
        raise ValueError("issuer.login_page 'own' needs a Cognito authenticator")
    sign_in_cfg = _dict(issuer_cfg.get("sign_in"))
    hops = sign_in_cfg.get("trusted_proxy_hops", 0)
    if isinstance(hops, bool) or not isinstance(hops, int) or not 0 <= hops <= 10:
        raise ValueError("issuer.sign_in.trusted_proxy_hops must be a whole number from 0 to 10")
    page_url = _str(sign_in_cfg.get("page_url"))
    if page_url and not _same_origin_path(page_url):
        raise ValueError(
            "issuer.sign_in.page_url must be a same-origin path starting with '/' "
            "(no scheme, host, '//' or backslash)"
        )
    cookie_cfg = _dict(issuer_cfg.get("cookie"))
    scopes = tuple(_str(s) for s in (input_cfg.get("scopes") or ("openid", "email", "profile")) if _str(s))
    return_origins = tuple(_str(o) for o in (issuer_cfg.get("return_origins") or ()) if _str(o))
    policy = SessionPolicy(
        return_origins=return_origins,
        idle_ttl_seconds=_int(issuer_cfg.get("ttl_seconds"), 12 * 3600),
        max_ttl_seconds=max(_int(issuer_cfg.get("max_ttl_seconds"), 7 * 24 * 3600), _int(issuer_cfg.get("ttl_seconds"), 12 * 3600)),
        touch_interval_seconds=_int(issuer_cfg.get("touch_interval_seconds"), 60),
        attempt_ttl_seconds=_int(issuer_cfg.get("attempt_ttl_seconds"), 600),
    )
    auth_cfg = getattr(settings, "AUTH", None)
    return BundleLoginConfig(
        connection_hub_bundle_id=_str(platform_auth.get("bundle_id")) or "connection-hub@1-0",
        provider_id=_str(platform_auth.get("provider_id")),
        authority_id=_str(platform_auth.get("authority_id")),
        provider=provider,
        authority=_dict(platform_auth.get("authority")),
        authenticator_type=authenticator_type,
        identity_provider=identity_provider or "oidc",
        issuer_url=issuer_url,
        client_id=client_id,
        client_secret_ref=_str(input_cfg.get("client_secret_ref") or authenticator.get("app_client_secret_ref") or authenticator.get("client_secret_ref")),
        hosted_ui_domain=_str(authenticator.get("hosted_ui_domain") or authenticator.get("hosted_ui")),
        scopes=scopes or ("openid", "email", "profile"),
        redirect_uri=_str(input_cfg.get("redirect_uri")),
        groups_claim=_str(input_cfg.get("groups_claim")),
        policy=policy,
        cookie_secure=bool(cookie_cfg.get("secure", True)),
        cookie_same_site=_str(cookie_cfg.get("same_site") or cookie_cfg.get("samesite") or "lax").lower(),
        cookie_domain=_str(cookie_cfg.get("domain")),
        session_cookie_name=_str(getattr(auth_cfg, "AUTH_TOKEN_COOKIE_NAME", "")) or "__Secure-LATC",
        select_account=select_account,
        login_page=login_page,
        identity_providers=identity_providers,
        region=_str(authenticator.get("region")),
        user_pool_id=_str(authenticator.get("user_pool_id") or authenticator.get("pool_id")),
        sign_in_title=_str(sign_in_cfg.get("title")),
        trusted_proxy_hops=hops,
        sign_in_page_url=page_url,
        look=sign_in_look(sign_in_cfg),
        first_sign_in=first_sign_in(provider),
    )


SITE_SIGN_IN_PATH = "/signin/"


def sign_in_bounce_path(settings: Any | None = None) -> str:
    """Where a signed-out browser navigation is sent to sign in: the
    platform's own login route when this deployment hosts the sign-in, else
    the application site's sign-in page. One constant, decided here."""
    try:
        configured = bundle_login_config(settings) is not None
    except Exception:  # noqa: BLE001 - no settings, no lane
        configured = False
    return LOGIN_ROUTE if configured else SITE_SIGN_IN_PATH


def accepted_cognito_providers(config: BundleLoginConfig, settings: Any | None = None) -> list[Any]:
    """The Cognito pools a token-bearing host may present tokens from on the
    server-side lane: the referenced authenticator and its
    ``trusted_providers`` rows, as ``CognitoTrustedProviderConfig`` values.
    Empty when the authenticator is not Cognito or the provider opts out with
    ``input.accept_authenticator_tokens: false``."""
    from kdcube_ai_app.apps.chat.sdk.config import get_settings

    if config.authenticator_kind != "cognito":
        return []
    input_cfg = _dict(config.provider.get("input"))
    if input_cfg.get("accept_authenticator_tokens") is False:
        return []
    resolved = _dict(_dict(settings_platform_auth(settings)).get("login_authenticator"))
    provider = _dict(resolved.get("provider"))
    authenticator = _dict(provider.get("authenticator")) or provider
    rows = authenticator.get("trusted_providers")
    resolver = (settings or get_settings())._resolve_cognito_trusted_providers
    return list(resolver(
        primary_region=_str(authenticator.get("region")) or None,
        primary_pool_id=_str(authenticator.get("user_pool_id") or authenticator.get("pool_id")) or None,
        primary_client_id=config.client_id or None,
        registry_providers=rows if isinstance(rows, list) else None,
    ))


def settings_platform_auth(settings: Any | None = None) -> Mapping[str, Any]:
    from kdcube_ai_app.apps.chat.sdk.config import get_settings

    try:
        result = (settings or get_settings()).connection_hub_platform_auth_config()
    except Exception:  # noqa: BLE001
        return {}
    return result if isinstance(result, Mapping) else {}


def sliding_policy(settings: Any | None = None) -> SessionPolicy | None:
    """The sliding policy for request-time validation, or ``None`` when the
    lane is not configured (sessions then keep their fixed expiry)."""
    config = bundle_login_config(settings)
    return config.policy if config is not None else None


def platform_principal_resolver(
    config: BundleLoginConfig,
    *,
    settings: Any,
    authority: BundleSessionAuthority,
) -> PlatformPrincipalResolver:
    """Build the shared edge resolver for this deployment and login lane."""

    from kdcube_ai_app.infra.plugin.bundle_storage import bundle_storage_dir

    tenant = _str(getattr(settings, "TENANT", "")) or "default"
    project = _str(getattr(settings, "PROJECT", "")) or "default"
    from kdcube_ai_app.auth.session_authority_runtime import BoundFirstSignInList

    return PlatformPrincipalResolver(
        authority=authority,
        edge_store=ConnectionEdgeStore(
            bundle_storage_dir(
                bundle_id=config.connection_hub_bundle_id,
                tenant=tenant,
                project=project,
                ensure=False,
            )
        ),
        tenant=tenant,
        project=project,
        configured_authority_id=config.issuer_url,
        sign_in_list=(
            BoundFirstSignInList(tenant=tenant, project=project)
            if config.first_sign_in.known_only
            else None
        ),
        open_sign_in=not config.first_sign_in.known_only,
        never_kept_out=config.first_sign_in.never_kept_out,
    )


def grants_resolver(config: BundleLoginConfig) -> GrantsResolver:
    """Roles and permissions for a verified identity: the authority registry's
    grants (subjects, bootstrap rules, defaults), plus the authenticator's group
    claim when the provider maps it (``input.groups_claim``)."""
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.authority_providers.bundle_login import (
        resolve_platform_grants,
    )

    def resolve(identity: VerifiedIdentity, platform_user_id: str) -> tuple[list[str], list[str], str]:
        roles, permissions, source = resolve_platform_grants(
            authority_cfg=config.authority,
            provider_cfg=config.provider,
            sub=platform_user_id,
            provider=identity.provider,
            provider_subject=identity.subject,
            verified_claims=identity.claims,
        )
        if config.groups_claim:
            groups = identity.claims.get(config.groups_claim)
            if isinstance(groups, (list, tuple)):
                for group in groups:
                    name = _str(group)
                    if name and name not in roles:
                        roles.append(name)
        return list(roles), list(permissions), source

    return resolve


_ENDPOINTS: dict[str, OidcEndpoints] = {}


async def _client_secret(config: BundleLoginConfig) -> str:
    from kdcube_ai_app.apps.chat.sdk.config import get_secret

    if not config.client_secret_ref:
        return ""
    return _str(await get_secret(config.client_secret_ref, default=None))


async def _upstream(config: BundleLoginConfig, *, redirect_uri: str, client_secret: str | None = None) -> UpstreamIdentity:
    if client_secret is None:
        client_secret = await _client_secret(config)
    extra_authorize_params = {"prompt": "select_account"} if config.select_account else {}
    if config.authenticator_kind == "cognito":
        client = OidcClientConfig.cognito(
            issuer=config.issuer_url,
            client_id=config.client_id,
            client_secret=client_secret,
            redirect_uri=redirect_uri,
            hosted_ui_domain=config.hosted_ui_domain,
            scopes=config.scopes,
            extra_authorize_params=extra_authorize_params,
            identity_providers=config.identity_providers,
        )
    else:
        client = OidcClientConfig(
            issuer=config.issuer_url,
            client_id=config.client_id,
            client_secret=client_secret,
            redirect_uri=redirect_uri,
            scopes=config.scopes,
            provider=config.identity_provider,
            extra_authorize_params=extra_authorize_params,
            identity_providers=config.identity_providers,
        )
    flow = OidcCodeFlow(client, verifier=_verifier_for(config), discover=None)
    cached = _ENDPOINTS.get(config.issuer_url)
    if cached is None:
        cached = await flow.endpoints()
        _ENDPOINTS[config.issuer_url] = cached
    else:
        flow._endpoints = cached  # noqa: SLF001 - one discovery per issuer per process
    return flow


_VERIFIERS: dict[str, Any] = {}


def _verifier_for(config: BundleLoginConfig) -> Any:
    from connection_hub.server_side_login.oidc_jwt import PyJwtVerifier

    verifier = _VERIFIERS.get(config.issuer_url)
    if verifier is None:
        endpoints = _ENDPOINTS.get(config.issuer_url)
        jwks_uri = endpoints.jwks_uri if endpoints is not None and endpoints.jwks_uri else f"{config.issuer_url.rstrip('/')}/.well-known/jwks.json"
        verifier = PyJwtVerifier(jwks_uri)
        _VERIFIERS[config.issuer_url] = verifier
    return verifier


def public_origin(request: Any) -> str:
    """The origin the browser used: the forwarded protocol and the request's
    ``Host``. A client-sent ``X-Forwarded-Host`` is never read (see
    ``kdcube_ai_app.apps.utils.public_origin``)."""
    return trusted_public_origin(request)


async def platform_login_flow(
    *, origin: str, settings: Any | None = None, on_attempt_taken: Callable[[str], None] | None = None,
) -> BrowserSessionFlow | None:
    """The flow for one request origin, or ``None`` when the lane is not
    configured. The redirect URI is the registry's when set, else this
    origin's callback route (the Cognito app client must list it)."""
    from kdcube_ai_app.apps.chat.sdk.config import get_settings
    config = bundle_login_config(settings)
    if config is None:
        return None
    settings = settings or get_settings()
    authority = get_bundle_session_authority()
    principal_resolver = platform_principal_resolver(
        config,
        settings=settings,
        authority=authority,
    )
    redirect_uri = config.redirect_uri or f"{origin.rstrip('/')}{CALLBACK_ROUTE}"
    client_secret = await _client_secret(config)
    upstream = await _upstream(config, redirect_uri=redirect_uri, client_secret=client_secret)
    cookies = StandardCookiePolicy(
        session_name=config.session_cookie_name,
        secure=config.cookie_secure,
        same_site=config.cookie_same_site,
        domain=config.cookie_domain,
    )
    backend = PlatformSessionBackend(
        authority,
        grants=grants_resolver(config),
        principal_resolver=principal_resolver.resolve,
        policy=config.policy,
        never_kept_out=config.first_sign_in.never_kept_out,
    )
    password = None
    if config.login_page == "own":
        from connection_hub.server_side_login.cognito_password import CognitoPasswordAuth, CognitoPasswordConfig

        # The same pool, client (and secret, sent as SECRET_HASH) and ID-token
        # verifier as the redirect lane: the same person is the same platform user.
        password = CognitoPasswordAuth(
            CognitoPasswordConfig(
                region=config.region,
                user_pool_id=config.user_pool_id,
                client_id=config.client_id,
                client_secret=client_secret,
                totp_issuer=config.sign_in_title or origin_host(origin),
            ),
            verifier=_verifier_for(config),
        )
    return BrowserSessionFlow(
        backend=backend,
        attempts=RedisLoginAttemptStore(authority, on_attempt_taken=on_attempt_taken),
        upstream=upstream,
        cookies=cookies,
        policy=config.policy,
        password=password,
    )


def origin_host(origin: str) -> str:
    from urllib.parse import urlsplit

    return urlsplit(origin).hostname or ""


__all__ = [
    "CALLBACK_ROUTE",
    "LOGIN_ROUTE",
    "LOGIN_ATTEMPT_STORE_UNAVAILABLE",
    "LOGOUT_ROUTE",
    "PROFILE_ROUTE",
    "RETURN_COOKIE_TTL_SECONDS",
    "SIGNED_OUT_ROUTE",
    "SIGN_IN_PAGE_ROUTE",
    "PASSWORD_ROUTE",
    "CHALLENGE_ROUTE",
    "RESET_ROUTE",
    "RESET_CONFIRM_ROUTE",
    "BUNDLE_LOGIN_TYPES",
    "BundleLoginConfig",
    "PlatformSessionBackend",
    "RedisLoginAttemptStore",
    "accepted_cognito_providers",
    "bundle_login_config",
    "grants_resolver",
    "platform_login_flow",
    "platform_principal_resolver",
    "public_origin",
    "sign_in_bounce_path",
    "settings_platform_auth",
    "sliding_policy",
    "login_authenticator_is_oidc",
]
