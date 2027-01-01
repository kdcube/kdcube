# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""
Bundle-owned platform session auth.

Docs:
- repo:./app/ai-app/docs/service/auth/server-side-login-and-platform-session-README.md
- repo:./app/ai-app/docs/service/auth/auth-README.md
"""

from __future__ import annotations

import base64
import asyncio
import hashlib
import hmac
import json
import logging
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from typing import Any, Awaitable, Callable, Iterable, Mapping, Optional

from kdcube_ai_app.auth.AuthManager import AuthManager, AuthenticationError, User, email_verified_claim
from kdcube_ai_app.auth.bundle.session_store import BundleSessionStore, BundleUserRemoved
from kdcube_ai_app.auth.bundle.session_issuance import BoundIssuance, IssuanceContext
from kdcube_ai_app.auth.bundle.session_bound_issuer import IssuanceSecretCustody
from kdcube_ai_app.auth.bundle.session_planned_issuance import PreparedSessionSnapshot, TerminalIssuanceReceipt
from kdcube_ai_app.auth.session_authority_runtime import (
    bundle_session_store_for,
)
from kdcube_ai_app.infra.namespaces import ns_key
from kdcube_ai_app.infra.redis.client import get_async_redis_client

logger = logging.getLogger(__name__)

SESSION_TOKEN_SCHEMA = "kdcube.session_token.v1"
SESSION_TOKEN_PREFIX = "kst1"
BUNDLE_SESSION_SECRET_KEY = "platform.services.session_token.secret"
BUNDLE_SESSION_REDIS_BASE = "kdcube:auth:bundle-session"
BUNDLE_SESSION_DEFAULT_TTL_SECONDS = 12 * 3600
BUNDLE_SESSION_MAX_TTL_SECONDS = 7 * 24 * 3600
BUNDLE_SESSION_MUTATION_LOCK_TTL_SECONDS = 30
BUNDLE_SESSION_MUTATION_LOCK_WAIT_SECONDS = 5.0


class BundleSessionError(ValueError):
    """Base error for bundle-owned platform sessions."""


class BundleSessionInvalid(BundleSessionError):
    """The session token or backing session record is invalid."""


class BundleSessionUserRemoved(BundleSessionInvalid):
    """The person's sign-in was removed for good; this subject never signs in again."""


class BundleSessionExpired(BundleSessionInvalid):
    """The session token or backing session record is expired."""


@dataclass(frozen=True)
class BundleSessionUser:
    sub: str
    username: str | None = None
    email: str | None = None
    name: str | None = None
    roles: list[str] = field(default_factory=list)
    permissions: list[str] = field(default_factory=list)
    provider: str | None = None
    provider_subject: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    disabled: bool = False
    created_at: int = 0
    updated_at: int = 0

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> "BundleSessionUser":
        now = int(time.time())
        return cls(
            sub=str(data.get("sub") or "").strip(),
            username=_optional_str(data.get("username")),
            email=_optional_str(data.get("email")),
            name=_optional_str(data.get("name")),
            roles=_as_list(data.get("roles")),
            permissions=_as_list(data.get("permissions")),
            provider=_optional_str(data.get("provider")),
            provider_subject=_optional_str(data.get("provider_subject")),
            metadata=dict(data.get("metadata") or {}),
            disabled=bool(data.get("disabled") or False),
            created_at=int(data.get("created_at") or now),
            updated_at=int(data.get("updated_at") or now),
        )

    def to_public_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class BundleSessionGrant:
    token: str
    session_id: str
    user: BundleSessionUser
    claims: dict[str, Any]
    expires_at: int


@dataclass(frozen=True)
class BundleSessionVerification:
    session_id: str
    user: BundleSessionUser
    claims: dict[str, Any]
    # The live Redis record: ``iat``, ``exp`` (idle bound), ``max_exp`` (hard
    # bound), ``last_seen``. A sliding caller decides from it whether to touch.
    record: dict[str, Any] = field(default_factory=dict)


class BundleSessionAuthUser(User):
    sub: str | None = None
    # The bundle session (the platform sign-in) this request authenticated with.
    session_id: str | None = None


def _optional_str(value: Any) -> str | None:
    text = str(value or "").strip()
    return text or None


def _as_list(values: Iterable[Any] | None) -> list[str]:
    if isinstance(values, str):
        values = [values]
    return [str(value).strip() for value in (values or ()) if str(value).strip()]


_CREDENTIAL_CLAIM_SCHEMA = "kdcube.credential.v1"
_CREDENTIAL_CLAIM_KEYS = {
    "schema",
    "credential_id",
    "credential_kind",
    "issuer_authority_id",
    "issuer_authenticator_id",
    "subject",
    "tenant",
    "project",
    "audience",
    "session_id",
    "verified_authority",
    "attrs",
    "iat",
    "exp",
}


def _session_credential_claim(metadata: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(metadata, Mapping):
        return None
    credential = metadata.get("credential")
    if not isinstance(credential, Mapping):
        return None
    if credential.get("schema") != _CREDENTIAL_CLAIM_SCHEMA:
        return None
    claim = {
        key: credential[key]
        for key in _CREDENTIAL_CLAIM_KEYS
        if key in credential and credential[key] not in (None, "", [], {})
    }
    return claim or None


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64url_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode((data + padding).encode("ascii"))


def _compact_json(data: Mapping[str, Any]) -> str:
    return json.dumps(data, separators=(",", ":"), sort_keys=True)


def _secret_bytes(secret: str | bytes | None = None) -> bytes:
    if isinstance(secret, bytes):
        value = secret
    else:
        value = str(secret or "").encode("utf-8")
    if not value:
        raise BundleSessionInvalid(
            f"bundle session secret is not configured at {BUNDLE_SESSION_SECRET_KEY}"
        )
    return value


def _bounded_ttl(ttl_seconds: int | None) -> int:
    try:
        ttl = int(ttl_seconds or BUNDLE_SESSION_DEFAULT_TTL_SECONDS)
    except Exception as exc:
        raise BundleSessionInvalid("bundle session ttl must be an integer") from exc
    if ttl <= 0:
        raise BundleSessionInvalid("bundle session ttl must be positive")
    return min(ttl, BUNDLE_SESSION_MAX_TTL_SECONDS)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _hash_subject(sub: str) -> str:
    return hashlib.sha256(sub.encode("utf-8")).hexdigest()


def _make_token(claims: Mapping[str, Any], *, secret: str | bytes) -> str:
    body = _b64url_encode(_compact_json(claims).encode("utf-8"))
    sig = _b64url_encode(
        hmac.new(_secret_bytes(secret), body.encode("ascii"), hashlib.sha256).digest()
    )
    return f"{SESSION_TOKEN_PREFIX}.{body}.{sig}"


def _verify_token_signature(token: str, *, secret: str | bytes) -> dict[str, Any]:
    try:
        prefix, body, sig = str(token or "").strip().split(".", 2)
    except ValueError as exc:
        raise BundleSessionInvalid("bundle session token is malformed") from exc
    if prefix != SESSION_TOKEN_PREFIX or not body or not sig:
        raise BundleSessionInvalid("bundle session token is malformed")

    expected = _b64url_encode(
        hmac.new(_secret_bytes(secret), body.encode("ascii"), hashlib.sha256).digest()
    )
    if not hmac.compare_digest(sig, expected):
        raise BundleSessionInvalid("bundle session token signature is invalid")

    try:
        claims = json.loads(_b64url_decode(body).decode("utf-8"))
    except Exception as exc:
        raise BundleSessionInvalid("bundle session token payload is invalid") from exc
    if not isinstance(claims, dict):
        raise BundleSessionInvalid("bundle session token payload is invalid")
    if claims.get("schema") != SESSION_TOKEN_SCHEMA:
        raise BundleSessionInvalid("bundle session token schema is unsupported")
    return claims


class BundleSessionAuthority:
    """
    Async authority for bundle-owned platform login sessions.

    The configured authority store owns user profiles, active session records,
    and per-user token versions. The signed cookie token carries only enough
    data to locate and verify the backing session. Redis remains a bounded
    migration/test source when no durable store is supplied.
    """

    def __init__(
        self,
        *,
        tenant: str | None = None,
        project: str | None = None,
        redis: Any | None = None,
        redis_url: str | None = None,
        secret: str | bytes | None = None,
        authority_store: BundleSessionStore | None = None,
    ):
        self.tenant = tenant
        self.project = project
        self._redis = redis
        self._redis_url = redis_url
        self._secret = secret
        self._authority_store = authority_store

    def _active_authority_store(self) -> BundleSessionStore | None:
        if self._authority_store is not None:
            return self._authority_store
        return bundle_session_store_for(
            tenant=self.tenant,
            project=self.project,
        )

    def _ns(self, base: str) -> str:
        return ns_key(base, tenant=self.tenant, project=self.project)

    def _user_key(self, sub: str) -> str:
        return self._ns(f"{BUNDLE_SESSION_REDIS_BASE}:user:{sub}")

    def _session_key(self, session_id: str) -> str:
        return self._ns(f"{BUNDLE_SESSION_REDIS_BASE}:session:{session_id}")

    def _user_sessions_key(self, sub: str) -> str:
        return self._ns(f"{BUNDLE_SESSION_REDIS_BASE}:user-sessions:{sub}")

    def _user_version_key(self, sub: str) -> str:
        return self._ns(f"{BUNDLE_SESSION_REDIS_BASE}:user-version:{sub}")

    def _user_lock_key(self, sub: str) -> str:
        return self._ns(f"{BUNDLE_SESSION_REDIS_BASE}:lock:user:{_hash_subject(sub)}")

    async def _redis_client(self) -> Any:
        if self._redis is not None:
            return self._redis
        if not self._redis_url:
            from kdcube_ai_app.apps.chat.sdk.config import get_settings

            self._redis_url = get_settings().REDIS_URL
        if not self._redis_url:
            raise BundleSessionInvalid("redis url is required for bundle sessions")
        self._redis = get_async_redis_client(self._redis_url)
        return self._redis

    async def _resolve_secret(self) -> str | bytes:
        if self._secret is not None:
            return self._secret
        from kdcube_ai_app.apps.chat.sdk.config import get_secret

        resolved = await get_secret(BUNDLE_SESSION_SECRET_KEY, default=None)
        if not str(resolved or "").strip():
            raise BundleSessionInvalid(
                f"bundle session secret is not configured at {BUNDLE_SESSION_SECRET_KEY}"
            )
        self._secret = str(resolved).strip()
        return self._secret

    async def _get_json(self, key: str) -> dict[str, Any] | None:
        redis = await self._redis_client()
        raw = await redis.get(key)
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8")
        if not raw:
            return None
        try:
            value = json.loads(str(raw))
        except Exception as exc:
            raise BundleSessionInvalid(f"bundle session record is invalid at {key}") from exc
        if not isinstance(value, dict):
            raise BundleSessionInvalid(f"bundle session record is invalid at {key}")
        return value

    async def _set_json(self, key: str, value: Mapping[str, Any], *, ttl_seconds: int | None = None) -> None:
        redis = await self._redis_client()
        payload = json.dumps(dict(value), separators=(",", ":"), sort_keys=True)
        if ttl_seconds:
            await redis.setex(key, ttl_seconds, payload)
        else:
            await redis.set(key, payload)

    async def _current_version(self, sub: str) -> int:
        redis = await self._redis_client()
        key = self._user_version_key(sub)
        raw = await redis.get(key)
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8")
        if raw is None:
            await redis.set(key, "1")
            return 1
        try:
            return int(raw)
        except Exception as exc:
            raise BundleSessionInvalid("bundle session user version is invalid") from exc

    @asynccontextmanager
    async def _user_mutation_lock(self, sub: str):
        redis = await self._redis_client()
        lock_key = self._user_lock_key(sub)
        token = uuid.uuid4().hex
        deadline = time.monotonic() + BUNDLE_SESSION_MUTATION_LOCK_WAIT_SECONDS
        while True:
            acquired = await redis.set(
                lock_key,
                token,
                nx=True,
                ex=BUNDLE_SESSION_MUTATION_LOCK_TTL_SECONDS,
            )
            if acquired:
                break
            if time.monotonic() >= deadline:
                raise BundleSessionInvalid("timed out acquiring bundle session user mutation lock")
            await asyncio.sleep(0.05)
        try:
            yield
        finally:
            try:
                current = await redis.get(lock_key)
                if isinstance(current, (bytes, bytearray)):
                    current = current.decode("utf-8")
                if current == token:
                    await redis.delete(lock_key)
            except Exception:
                logger.warning("Failed to release bundle session user mutation lock key=%s", lock_key, exc_info=True)

    async def register_user(
        self,
        *,
        sub: str,
        username: str | None = None,
        email: str | None = None,
        name: str | None = None,
        roles: Iterable[str] | None = None,
        permissions: Iterable[str] | None = None,
        provider: str | None = None,
        provider_subject: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        disabled: bool | None = None,
    ) -> BundleSessionUser:
        """``disabled`` None keeps the record's switch as it is: a sign-in never switches an account on or off."""
        sub_value = str(sub or "").strip()
        if not sub_value:
            raise BundleSessionInvalid("bundle session user sub is required")

        authority_store = self._active_authority_store()
        if authority_store is not None:
            updates: dict[str, Any] = {} if disabled is None else {"disabled": bool(disabled)}
            optional_updates = {
                "username": username,
                "email": email,
                "name": name,
                "provider": provider,
                "provider_subject": provider_subject,
            }
            updates.update(
                {
                    key: value
                    for key, value in optional_updates.items()
                    if value is not None
                }
            )
            if roles is not None:
                updates["roles"] = _as_list(roles)
            if permissions is not None:
                updates["permissions"] = _as_list(permissions)
            if metadata is not None:
                updates["metadata"] = dict(metadata)
            try:
                record = await authority_store.register_user(
                    sub=sub_value,
                    updates=updates,
                    now=int(time.time()),
                )
            except BundleUserRemoved as exc:
                raise BundleSessionUserRemoved(
                    "bundle session user was removed"
                ) from exc
            user = BundleSessionUser.from_mapping(record)
            logger.info(
                "Bundle session user registered sub=%s provider=%s roles=%s",
                sub_value,
                user.provider,
                len(user.roles),
            )
            return user

        async with self._user_mutation_lock(sub_value):
            return await self._register_user_unlocked(
                sub=sub_value,
                username=username,
                email=email,
                name=name,
                roles=roles,
                permissions=permissions,
                provider=provider,
                provider_subject=provider_subject,
                metadata=metadata,
                disabled=disabled,
            )

    async def _register_user_unlocked(
        self,
        *,
        sub: str,
        username: str | None = None,
        email: str | None = None,
        name: str | None = None,
        roles: Iterable[str] | None = None,
        permissions: Iterable[str] | None = None,
        provider: str | None = None,
        provider_subject: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        disabled: bool | None = None,
    ) -> BundleSessionUser:
        sub_value = str(sub or "").strip()
        now = int(time.time())
        existing = await self._get_json(self._user_key(sub_value))
        created_at = int((existing or {}).get("created_at") or now)
        merged = {
            "sub": sub_value,
            "username": username if username is not None else (existing or {}).get("username"),
            "email": email if email is not None else (existing or {}).get("email"),
            "name": name if name is not None else (existing or {}).get("name"),
            "roles": _as_list(roles if roles is not None else (existing or {}).get("roles")),
            "permissions": _as_list(permissions if permissions is not None else (existing or {}).get("permissions")),
            "provider": provider if provider is not None else (existing or {}).get("provider"),
            "provider_subject": (
                provider_subject if provider_subject is not None else (existing or {}).get("provider_subject")
            ),
            "metadata": dict(metadata if metadata is not None else (existing or {}).get("metadata") or {}),
            "disabled": (
                bool((existing or {}).get("disabled")) if disabled is None else bool(disabled)
            ),
            "created_at": created_at,
            "updated_at": now,
        }
        user = BundleSessionUser.from_mapping(merged)
        await self._set_json(self._user_key(sub_value), user.to_public_dict())
        await self._current_version(sub_value)
        logger.info(
            "Bundle session user registered sub=%s provider=%s roles=%s",
            sub_value,
            user.provider,
            len(user.roles),
        )
        return user

    async def get_user(self, sub: str) -> BundleSessionUser | None:
        sub_value = str(sub or "").strip()
        if not sub_value:
            return None
        authority_store = self._active_authority_store()
        if authority_store is not None:
            data = await authority_store.get_user(sub_value)
            return BundleSessionUser.from_mapping(data) if data else None
        data = await self._get_json(self._user_key(sub_value))
        return BundleSessionUser.from_mapping(data) if data else None

    async def is_removed(self, sub: str) -> bool:
        """Whether this account's sign-in was removed for good."""
        store = self._active_authority_store()
        return store is not None and await store.get_removed_at(sub) is not None

    async def subject_for_sign_in(
        self,
        sub: str,
        *,
        started_at: int | None,
    ) -> str:
        """The subject a verified sign-in belongs to, after any removal.

        Some providers know a person by the same subject for ever, so somebody
        who was removed and signs up again arrives with the old one. They are a
        new person: their subject is the old one with the time of the removal,
        and nothing that belongs to the old subject reaches them. A sign-in that
        began before the removal, or whose beginning is unknown, is refused.
        """
        base = str(sub or "").strip()
        current = base
        store = self._active_authority_store()
        if store is None:
            return current
        while (removed_at := await store.get_removed_at(current, identity=True)) is not None:
            following = f"{base}~{removed_at}"
            if started_at is None or int(started_at) <= removed_at or following == current:
                raise BundleSessionUserRemoved("bundle session user was removed")
            current = following
        return current

    async def login(
        self,
        *,
        sub: str,
        provider: str | None = None,
        provider_subject: str | None = None,
        ttl_seconds: int | None = None,
        idle_ttl_seconds: int | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> BundleSessionGrant:
        sub_value = str(sub or "").strip()
        if not sub_value:
            raise BundleSessionInvalid("bundle session user sub is required")
        authority_store = self._active_authority_store()
        if authority_store is not None:
            return await self._login_durable(
                authority_store=authority_store,
                sub=sub_value,
                provider=provider,
                provider_subject=provider_subject,
                ttl_seconds=ttl_seconds,
                idle_ttl_seconds=idle_ttl_seconds,
                metadata=metadata,
            )
        async with self._user_mutation_lock(sub_value):
            return await self._login_unlocked(
                sub=sub_value,
                provider=provider,
                provider_subject=provider_subject,
                ttl_seconds=ttl_seconds,
                idle_ttl_seconds=idle_ttl_seconds,
                metadata=metadata,
            )

    async def issue_bound_session(
        self, context: IssuanceContext, *, user_id: str, roles: list[str],
        permissions: list[str], custody: IssuanceSecretCustody | None = None,
    ) -> BoundIssuance:
        """Issue/recover a trusted host's committed credential; the bearer is re-signed, never stored.

        Hosts validate actor, intent, effect and live target eligibility before
        this internal call. Request JSON never supplies that authority. Redis
        migration storage and ephemeral custody are not recovery backends.
        """
        from kdcube_ai_app.auth.bundle.session_bound_issuer import issue_bound_session

        async def sign(claims):
            return _make_token(claims, secret=await self._resolve_secret())

        return await issue_bound_session(
            context, tenant=self.tenant, project=self.project,
            store=self._active_authority_store(), user_id=user_id,
            roles=roles, permissions=permissions, sign=sign,
        )

    async def prepare_bound_session(
        self, context: object, *, user_id: str, roles: list[str],
        permissions: list[str], custody: IssuanceSecretCustody | None = None,
    ) -> BoundIssuance:
        """Prepare one trusted original plan while its session stays inactive."""
        from kdcube_ai_app.auth.bundle.session_planned_issuer import prepare_bound_session

        async def sign(claims):
            return _make_token(claims, secret=await self._resolve_secret())

        return await prepare_bound_session(
            context, tenant=self.tenant, project=self.project,
            store=self._active_authority_store(), user_id=user_id,
            roles=roles, permissions=permissions, sign=sign,
        )

    async def read_prepared_bound_session(
        self, context: object, *, user_id: str, roles: list[str], permissions: list[str],
    ) -> PreparedSessionSnapshot:
        """Read the original prepared receipt/time without key, custody or writes."""
        from kdcube_ai_app.auth.bundle.session_planned_issuer import read_prepared_bound_session

        return await read_prepared_bound_session(
            context, tenant=self.tenant, project=self.project,
            store=self._active_authority_store(), user_id=user_id,
            roles=roles, permissions=permissions,
        )

    async def activate_prepared_bound_session(
        self, context: object, *, custody: IssuanceSecretCustody | None = None,
    ) -> BoundIssuance:
        """Activate only the original prepared session's validated applied result."""
        from kdcube_ai_app.auth.bundle.session_planned_issuer import activate_prepared_bound_session

        async def sign(claims):
            return _make_token(claims, secret=await self._resolve_secret())

        return await activate_prepared_bound_session(
            context, tenant=self.tenant, project=self.project,
            store=self._active_authority_store(), sign=sign,
        )

    async def read_bound_session_bearer(self, context: object) -> str:
        """The applied original's bearer, re-signed from its stored claims; nothing is stored or logged."""
        from kdcube_ai_app.auth.bundle.session_planned_issuer import read_bound_session_bearer

        async def sign(claims):
            return _make_token(claims, secret=await self._resolve_secret())

        return await read_bound_session_bearer(
            context, tenant=self.tenant, project=self.project,
            store=self._active_authority_store(), sign=sign,
        )

    async def retire_prepared_bound_session(
        self, context: object, *, custody: IssuanceSecretCustody | None = None,
    ) -> TerminalIssuanceReceipt:
        """Retire only a never-active original after a trusted terminal result."""
        from kdcube_ai_app.auth.bundle.session_planned_issuer import retire_prepared_bound_session

        return await retire_prepared_bound_session(
            context, tenant=self.tenant, project=self.project,
            store=self._active_authority_store(),
        )

    async def _login_durable(
        self,
        *,
        authority_store: BundleSessionStore,
        sub: str,
        provider: str | None = None,
        provider_subject: str | None = None,
        ttl_seconds: int | None = None,
        idle_ttl_seconds: int | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> BundleSessionGrant:
        for _attempt in range(3):
            state = await authority_store.get_login_state(sub)
            if state is None:
                raise BundleSessionInvalid("bundle session user is not registered")
            user = BundleSessionUser.from_mapping(state.user)
            if user.disabled:
                raise BundleSessionInvalid("bundle session user is disabled")
            grant, record, ttl, idle = await self._new_session(
                user=user,
                version=state.version,
                provider=provider,
                provider_subject=provider_subject,
                ttl_seconds=ttl_seconds,
                idle_ttl_seconds=idle_ttl_seconds,
                metadata=metadata,
            )
            if await authority_store.issue_session(
                record,
                expected_version=state.version,
            ):
                logger.info(
                    "Bundle session login issued sub=%s session=%s ttl=%s idle=%s",
                    sub,
                    grant.session_id,
                    ttl,
                    idle,
                )
                return grant
        raise BundleSessionInvalid(
            "bundle session user changed while issuing the session"
        )

    async def _new_session(
        self,
        *,
        user: BundleSessionUser,
        version: int,
        provider: str | None,
        provider_subject: str | None,
        ttl_seconds: int | None,
        idle_ttl_seconds: int | None,
        metadata: Mapping[str, Any] | None,
    ) -> tuple[BundleSessionGrant, dict[str, Any], int, int]:
        ttl = _bounded_ttl(ttl_seconds)
        idle = min(_bounded_ttl(idle_ttl_seconds), ttl) if idle_ttl_seconds else ttl
        issued_at = int(time.time())
        expires_at = issued_at + ttl
        idle_expires_at = issued_at + idle
        session_id = f"bsn_{uuid.uuid4().hex}"
        session_record = {
            "schema": SESSION_TOKEN_SCHEMA,
            "session_id": session_id,
            "sub": user.sub,
            "provider": provider or user.provider,
            "provider_subject": provider_subject or user.provider_subject,
            "token_sha256": None,
            "version": version,
            "active": True,
            "metadata": dict(metadata or {}),
            "iat": issued_at,
            "exp": idle_expires_at,
            "max_exp": expires_at,
            "last_seen": issued_at,
        }
        claims = {
            "schema": SESSION_TOKEN_SCHEMA,
            "iss": "kdcube-bundle-session",
            "sid": session_id,
            "sub": user.sub,
            "provider": session_record["provider"],
            "provider_subject": session_record["provider_subject"],
            "ver": version,
            "iat": issued_at,
            "exp": expires_at,
        }
        credential_claim = _session_credential_claim(metadata)
        if credential_claim is not None:
            claims["credential"] = credential_claim
        secret = await self._resolve_secret()
        token = _make_token(claims, secret=secret)
        session_record["token_sha256"] = _hash_token(token)
        grant = BundleSessionGrant(
            token=token,
            session_id=session_id,
            user=user,
            claims=claims,
            expires_at=idle_expires_at,
        )
        return grant, session_record, ttl, idle

    async def _login_unlocked(
        self,
        *,
        sub: str,
        provider: str | None = None,
        provider_subject: str | None = None,
        ttl_seconds: int | None = None,
        idle_ttl_seconds: int | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> BundleSessionGrant:
        sub_value = str(sub or "").strip()
        user = await self.get_user(sub_value)
        if user is None:
            raise BundleSessionInvalid("bundle session user is not registered")
        if user.disabled:
            raise BundleSessionInvalid("bundle session user is disabled")

        version = await self._current_version(sub_value)
        grant, session_record, ttl, idle = await self._new_session(
            user=user,
            version=version,
            provider=provider,
            provider_subject=provider_subject,
            ttl_seconds=ttl_seconds,
            idle_ttl_seconds=idle_ttl_seconds,
            metadata=metadata,
        )

        redis = await self._redis_client()
        await self._set_json(
            self._session_key(grant.session_id),
            session_record,
            ttl_seconds=idle,
        )
        await redis.sadd(self._user_sessions_key(sub_value), grant.session_id)
        await redis.expire(self._user_sessions_key(sub_value), max(ttl, BUNDLE_SESSION_DEFAULT_TTL_SECONDS))
        logger.info(
            "Bundle session login issued sub=%s session=%s ttl=%s idle=%s",
            sub_value,
            grant.session_id,
            ttl,
            idle,
        )
        return grant


    async def login_or_register(
        self,
        *,
        sub: str,
        username: str | None = None,
        email: str | None = None,
        name: str | None = None,
        roles: Iterable[str] | None = None,
        permissions: Iterable[str] | None = None,
        provider: str | None = None,
        provider_subject: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        ttl_seconds: int | None = None,
        idle_ttl_seconds: int | None = None,
        disabled: bool | None = None,
    ) -> BundleSessionGrant:
        await self.register_user(
            sub=sub,
            username=username,
            email=email,
            name=name,
            roles=roles,
            permissions=permissions,
            provider=provider,
            provider_subject=provider_subject,
            metadata=metadata,
            disabled=disabled,
        )
        return await self.login(
            sub=sub,
            provider=provider,
            provider_subject=provider_subject,
            metadata=metadata,
            ttl_seconds=ttl_seconds,
            idle_ttl_seconds=idle_ttl_seconds,
        )

    async def touch(self, session_id: str, *, expires_at: int, now: int | None = None) -> dict[str, Any] | None:
        """Move a live session's idle expiry to ``expires_at`` (never past its
        hard bound) and record the request time. Returns the record, or
        ``None`` when the session is gone."""
        sid = str(session_id or "").strip()
        if not sid:
            return None
        current_time = int(time.time() if now is None else now)
        authority_store = self._active_authority_store()
        if authority_store is not None:
            return await authority_store.touch_session(
                sid,
                expires_at=int(expires_at),
                now=current_time,
            )
        record = await self._get_json(self._session_key(sid))
        if not record or not record.get("active", True):
            return None
        if int(record.get("exp") or 0) < current_time:
            return None
        hard_bound = int(record.get("max_exp") or record.get("exp") or 0)
        target = min(int(expires_at), hard_bound) if hard_bound else int(expires_at)
        record["exp"] = max(target, int(record.get("exp") or 0))
        record["last_seen"] = current_time
        ttl = max(1, record["exp"] - current_time)
        await self._set_json(self._session_key(sid), record, ttl_seconds=ttl)
        return record

    async def logout(self, *, token: str | None = None, session_id: str | None = None) -> bool:
        sid = str(session_id or "").strip()
        if not sid and token:
            secret = await self._resolve_secret()
            claims = _verify_token_signature(token, secret=secret)
            sid = str(claims.get("sid") or "").strip()
        if not sid:
            return False
        authority_store = self._active_authority_store()
        if authority_store is not None:
            removed = await authority_store.revoke_session(sid)
            logger.info(
                "Bundle session logout session=%s removed=%s",
                sid,
                removed,
            )
            return removed
        redis = await self._redis_client()
        removed = await redis.delete(self._session_key(sid))
        logger.info("Bundle session logout session=%s removed=%s", sid, bool(removed))
        return bool(removed)

    async def invalidate_user(self, sub: str) -> int:
        sub_value = str(sub or "").strip()
        if not sub_value:
            return 0
        authority_store = self._active_authority_store()
        if authority_store is not None:
            removed = await authority_store.invalidate_user(sub_value)
            logger.info(
                "Bundle session user invalidated sub=%s sessions_removed=%s",
                sub_value,
                removed,
            )
            return removed
        async with self._user_mutation_lock(sub_value):
            return await self._invalidate_user_unlocked(sub_value)

    async def _invalidate_user_unlocked(self, sub_value: str) -> int:
        redis = await self._redis_client()
        await redis.incr(self._user_version_key(sub_value))
        raw_sessions = await redis.smembers(self._user_sessions_key(sub_value))
        session_ids = [
            item.decode("utf-8") if isinstance(item, (bytes, bytearray)) else str(item)
            for item in (raw_sessions or [])
        ]
        removed = 0
        if session_ids:
            removed = int(await redis.delete(*[self._session_key(sid) for sid in session_ids]) or 0)
        await redis.delete(self._user_sessions_key(sub_value))
        logger.info("Bundle session user invalidated sub=%s sessions_removed=%s", sub_value, removed)
        return removed

    async def delete_user(self, sub: str) -> bool:
        sub_value = str(sub or "").strip()
        if not sub_value:
            return False
        authority_store = self._active_authority_store()
        if authority_store is not None:
            removed = await authority_store.delete_user(sub_value)
            logger.info(
                "Bundle session user deleted sub=%s removed=%s",
                sub_value,
                removed,
            )
            return removed
        async with self._user_mutation_lock(sub_value):
            await self._invalidate_user_unlocked(sub_value)
            redis = await self._redis_client()
            removed = await redis.delete(self._user_key(sub_value))
            logger.info("Bundle session user deleted sub=%s removed=%s", sub_value, bool(removed))
            return bool(removed)

    async def validate_token(self, token: str, *, now: int | None = None) -> BundleSessionVerification:
        secret = await self._resolve_secret()
        claims = _verify_token_signature(token, secret=secret)
        current_time = int(time.time() if now is None else now)
        try:
            expires_at = int(claims.get("exp") or 0)
        except Exception as exc:
            raise BundleSessionInvalid("bundle session token expiry is invalid") from exc
        if expires_at < current_time:
            raise BundleSessionExpired("bundle session token is expired")

        session_id = str(claims.get("sid") or "").strip()
        sub = str(claims.get("sub") or "").strip()
        if not session_id or not sub:
            raise BundleSessionInvalid("bundle session token subject/session is missing")

        authority_store = self._active_authority_store()
        if authority_store is not None:
            state = await authority_store.get_validation_state(session_id)
            if state is None or state.session_state != "active":
                raise BundleSessionInvalid("bundle session is not active")
            if (
                state.idle_expires_at < current_time
                or state.hard_expires_at < current_time
            ):
                raise BundleSessionExpired("bundle session record is expired")
            session_record = state.session
            if session_record.get("sub") != sub:
                raise BundleSessionInvalid("bundle session subject does not match")
            if session_record.get("token_sha256") != _hash_token(token):
                raise BundleSessionInvalid("bundle session token record does not match")
            if int(claims.get("ver") or 0) != state.version:
                raise BundleSessionInvalid("bundle session token was invalidated")
            if state.user_state != "active" or not state.user:
                raise BundleSessionInvalid("bundle session user is unavailable")
            user = BundleSessionUser.from_mapping(state.user)
            if state.user_disabled or user.disabled:
                raise BundleSessionInvalid("bundle session user is disabled")
            return BundleSessionVerification(
                session_id=session_id,
                user=user,
                claims=claims,
                record=dict(session_record),
            )

        session_record = await self._get_json(self._session_key(session_id))
        if not session_record or not session_record.get("active", True):
            raise BundleSessionInvalid("bundle session is not active")
        if session_record.get("sub") != sub:
            raise BundleSessionInvalid("bundle session subject does not match")
        if session_record.get("token_sha256") != _hash_token(token):
            raise BundleSessionInvalid("bundle session token record does not match")
        if int(session_record.get("exp") or 0) < current_time:
            raise BundleSessionExpired("bundle session record is expired")

        current_version = await self._current_version(sub)
        if int(claims.get("ver") or 0) != current_version:
            raise BundleSessionInvalid("bundle session token was invalidated")

        user = await self.get_user(sub)
        if user is None:
            raise BundleSessionInvalid("bundle session user is unavailable")
        if user.disabled:
            raise BundleSessionInvalid("bundle session user is disabled")
        return BundleSessionVerification(
            session_id=session_id, user=user, claims=claims, record=dict(session_record)
        )


_AUTHORITIES: dict[tuple[str | None, str | None, str | None], BundleSessionAuthority] = {}


def get_bundle_session_authority(
    *,
    tenant: str | None = None,
    project: str | None = None,
    redis: Any | None = None,
    redis_url: str | None = None,
    secret: str | bytes | None = None,
    authority_store: BundleSessionStore | None = None,
) -> BundleSessionAuthority:
    if redis is not None or secret is not None or authority_store is not None:
        return BundleSessionAuthority(
            tenant=tenant,
            project=project,
            redis=redis,
            redis_url=redis_url,
            secret=secret,
            authority_store=authority_store,
        )
    key = (tenant, project, redis_url)
    authority = _AUTHORITIES.get(key)
    if authority is None:
        authority = BundleSessionAuthority(tenant=tenant, project=project, redis_url=redis_url)
        _AUTHORITIES[key] = authority
    return authority


async def register_bundle_session_user(**kwargs: Any) -> BundleSessionUser:
    return await get_bundle_session_authority().register_user(**kwargs)


async def login_bundle_session(**kwargs: Any) -> BundleSessionGrant:
    return await get_bundle_session_authority().login(**kwargs)


async def login_or_register_bundle_session(**kwargs: Any) -> BundleSessionGrant:
    return await get_bundle_session_authority().login_or_register(**kwargs)


TokenUserMapper = Callable[[User], Awaitable[User]]


class SessionOrTokenAuthManager(AuthManager):
    """The platform authenticator on the session lane when a host may still
    bring its own tokens.

    A credential is dispatched by its shape: a ``kst1.`` token (the session
    cookie the platform sets) goes to the session authority; anything else
    (a Cognito access token in ``Authorization`` or in the token cookie, with
    its ID token) goes to the token manager built from the session provider's
    upstream Cognito pools. A website that keeps its own login therefore
    keeps working on a deployment that moved to the session lane, on the
    same origin through the token cookies it writes, or across origins
    through the headers it sends.
    """

    def __init__(
        self,
        session: BundleSessionAuthManager,
        tokens: AuthManager | None,
        *,
        token_user_mapper: TokenUserMapper | None = None,
        send_validation_error_details: bool = False,
    ):
        super().__init__(send_validation_error_details)
        self.session = session
        self.tokens = tokens
        self.token_user_mapper = token_user_mapper

    @staticmethod
    def is_session_token(token: str | None) -> bool:
        return str(token or "").strip().startswith(f"{SESSION_TOKEN_PREFIX}.")

    def _pick(self, token: str) -> AuthManager:
        if self.is_session_token(token) or self.tokens is None:
            return self.session
        return self.tokens

    async def _map_token_user(self, manager: AuthManager, user: User) -> User:
        if manager is self.tokens and self.token_user_mapper is not None:
            return await self.token_user_mapper(user)
        return user

    async def authenticate(self, token: str) -> User:
        if not token:
            raise AuthenticationError("No token provided")
        manager = self._pick(token)
        user = await manager.authenticate(token)
        return await self._map_token_user(manager, user)

    async def authenticate_with_both(self, access_token: str, id_token: str | None) -> User:
        if not access_token:
            raise AuthenticationError("No token provided")
        manager = self._pick(access_token)
        if manager is self.session:
            return await manager.authenticate(access_token)
        user = await manager.authenticate_with_both(access_token, id_token)
        return await self._map_token_user(manager, user)

    async def get_service_token(self) -> str:
        return await self.session.get_service_token()


async def touch_bundle_session(session_id: str, *, expires_at: int, now: int | None = None) -> dict[str, Any] | None:
    return await get_bundle_session_authority().touch(session_id, expires_at=expires_at, now=now)


async def logout_bundle_session(**kwargs: Any) -> bool:
    return await get_bundle_session_authority().logout(**kwargs)


async def invalidate_bundle_session_user(sub: str) -> int:
    return await get_bundle_session_authority().invalidate_user(sub)


async def delete_bundle_session_user(sub: str) -> bool:
    return await get_bundle_session_authority().delete_user(sub)


async def validate_bundle_session_token(token: str) -> BundleSessionVerification:
    return await get_bundle_session_authority().validate_token(token)


class BundleSessionAuthManager(AuthManager):
    """Gateway auth manager for bundle-owned platform session tokens."""

    def __init__(
        self,
        send_validation_error_details: bool = False,
        *,
        authority: BundleSessionAuthority | None = None,
        sliding: Any | None = None,
    ):
        super().__init__(send_validation_error_details)
        self.authority = authority or get_bundle_session_authority()
        # A ``SessionPolicy`` (idle_ttl_seconds, max_ttl_seconds,
        # touch_interval_seconds, expiry_after) when sessions slide on
        # activity; ``None`` keeps the fixed expiry a session was issued with.
        self.sliding = sliding

    async def _slide(self, verification: BundleSessionVerification, now: int) -> None:
        policy = self.sliding
        record = verification.record or {}
        if policy is None or not record:
            return
        last_seen = int(record.get("last_seen") or record.get("iat") or 0)
        if now - last_seen < int(getattr(policy, "touch_interval_seconds", 60)):
            return
        target = int(policy.expiry_after(now=now, issued_at=int(record.get("iat") or now)))
        if target <= int(record.get("exp") or 0):
            return
        try:
            await self.authority.touch(verification.session_id, expires_at=target, now=now)
        except Exception:  # noqa: BLE001 - a missed slide is not a failed request
            logger.debug("Bundle session slide skipped session=%s", verification.session_id, exc_info=True)

    async def authenticate(self, token: str) -> BundleSessionAuthUser:
        if not token:
            raise AuthenticationError("No token provided")
        now = int(time.time())
        try:
            verification = await self.authority.validate_token(token, now=now)
        except BundleSessionError as exc:
            raise AuthenticationError(str(exc)) from exc
        await self._slide(verification, now)
        user = verification.user
        return BundleSessionAuthUser(
            username=user.username or user.sub,
            email=user.email,
            # The login lane recorded the provider's verdict on the email in
            # the user's metadata at sign-in. A user registered before that
            # was recorded has no entry, and reads as None: unknown.
            email_verified=email_verified_claim(dict(user.metadata or {}).get("email_verified")),
            name=user.name or user.username,
            roles=list(user.roles or []),
            permissions=list(user.permissions or []),
            sub=user.sub,
            session_id=str(verification.session_id or "") or None,
        )

    async def get_service_token(self) -> str:
        return ""
