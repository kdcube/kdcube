# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Resolve verified sign-in identities to stable platform principals.

Connection Hub owns the durable identity edge. Redis is its shared serving
projection, so distributed workers do not read bundle storage on the normal
path. A new verified identity creates its own provider-prefixed principal;
another verified identity reaches that principal only through an explicit
edge. Whether a new identity may come in at all is the deployment's own rule
(``first_sign_in``), asked before anything is written.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Mapping

from connection_hub.hub.edge_cache import (
    ConnectionEdgeRuntimeCache,
    ConnectionEdgeRuntimeCacheError,
)
from connection_hub.hub.edges import (
    ConnectionEdgeStore,
    ConnectionEdgeStoreError,
    edge_actor,
    edge_target,
)
from connection_hub.server_side_login.model import VerifiedIdentity

from kdcube_ai_app.auth.AuthManager import AuthenticationError, User
from kdcube_ai_app.auth.addresses import address_key
from kdcube_ai_app.auth.bundle.first_sign_in import FirstSignInFull, FirstSignInRefused
from kdcube_ai_app.auth.bundle.first_sign_in_store import (
    REASON_ASKED,
    REASON_NO_PLACE_LEFT,
    REASON_NOT_INVITED,
    REASON_TAKEN_OFF,
    FirstSignInStore,
    FirstSignInStoreError,
)
from kdcube_ai_app.auth.bundle.sessions import BundleSessionAuthority, BundleSessionError

logger = logging.getLogger(__name__)

REQUEST_TIMEOUT_SECONDS = 2.0


def _str(value: Any) -> str:
    return str(value or "").strip()


@dataclass(frozen=True)
class PlatformPrincipalResolution:
    user_id: str
    source: str
    edge_id: str = ""


def identity_authority(identity: VerifiedIdentity, *, configured: str = "") -> str:
    """Return the verified issuer realm used with ``sub`` as identity."""

    claims = identity.claims if isinstance(identity.claims, Mapping) else {}
    return _str(claims.get("iss")) or _str(configured) or _str(identity.provider).lower()


def canonical_platform_user_id(*, provider: str, subject: str) -> str:
    provider_value = _str(provider).lower()
    subject_value = _str(subject)
    if not provider_value or not subject_value:
        raise AuthenticationError("Verified identity lacks provider or subject")
    return f"{provider_value}:{subject_value}"


class PlatformPrincipalResolver:
    """Redis-first resolver with durable Connection Hub read-through."""

    def __init__(
        self,
        *,
        authority: BundleSessionAuthority,
        edge_store: ConnectionEdgeStore,
        tenant: str,
        project: str,
        configured_authority_id: str = "",
        sign_in_list: FirstSignInStore | None = None,
        open_sign_in: bool = False,
        never_kept_out: frozenset[str] = frozenset(),
    ) -> None:
        self._sign_in_list = sign_in_list
        self._never_kept_out = frozenset(address_key(one) for one in never_kept_out)
        self._open_sign_in = open_sign_in
        self._authority = authority
        self._edge_store = edge_store
        self._tenant = _str(tenant) or "default"
        self._project = _str(project) or "default"
        self._configured_authority_id = _str(configured_authority_id)

    async def _cache(self) -> ConnectionEdgeRuntimeCache:
        try:
            redis = await self._authority._redis_client()
        except Exception as exc:
            raise AuthenticationError("Platform identity cache is unavailable") from exc
        return ConnectionEdgeRuntimeCache(
            redis,
            tenant=self._tenant,
            project=self._project,
        )

    @staticmethod
    async def _read_cache(
        cache: ConnectionEdgeRuntimeCache,
        *,
        authority_id: str,
        subject: str,
    ) -> dict[str, Any] | None:
        try:
            return await cache.read(authority_id=authority_id, subject=subject)
        except Exception as exc:
            raise AuthenticationError("Platform identity cache is unavailable") from exc

    @asynccontextmanager
    async def _resolution_lock(
        self,
        cache: ConnectionEdgeRuntimeCache,
    ):
        try:
            async with cache.mutation_lock():
                yield
        except ConnectionEdgeRuntimeCacheError as exc:
            raise AuthenticationError("Platform identity cache is unavailable") from exc

    def _durable_edge(
        self,
        *,
        authority_id: str,
        provider: str,
        subject: str,
    ) -> Mapping[str, Any] | None:
        rows = self._edge_store.list_edges(
            source_provider=provider,
            source_subject=subject,
        )
        exact = [
            edge
            for edge in rows
            if _str(edge_actor(edge).get("authority_id")) == authority_id
        ]
        # Older manually-created edges used the provider as their authority.
        # Accept one only when it agrees with every exact candidate, then write
        # the issuer-scoped form below.
        compatible = [
            edge
            for edge in rows
            if _str(edge_actor(edge).get("authority_id")) == provider
        ]
        candidates = [*exact, *compatible]
        targets = {_str(edge_target(edge).get("user_id")) for edge in candidates}
        targets.discard("")
        if len(targets) > 1:
            raise ConnectionEdgeStoreError(
                "verified identity has conflicting platform targets"
            )
        if exact:
            return exact[0]
        return compatible[0] if compatible else None

    async def _legacy_user_id(self, identity: VerifiedIdentity) -> str:
        """Recognize only the old raw-sub record created by this authenticator."""

        try:
            user = await self._authority.get_user(_str(identity.subject))
        except BundleSessionError as exc:
            raise AuthenticationError("Platform user registry is unavailable") from exc
        if user is None:
            return ""
        if _str(user.provider_subject) != _str(identity.subject):
            return ""
        if _str(user.provider).lower() != _str(identity.provider).lower():
            return ""
        return _str(user.sub)

    async def _has_record(self, user_id: str) -> bool:
        """Whether the user registry knows them, for a person whose edge was taken away or lost."""

        try:
            return await self._authority.get_user(user_id) is not None
        except BundleSessionError as exc:
            raise AuthenticationError("Platform user registry is unavailable") from exc

    async def _publish(self, cache: ConnectionEdgeRuntimeCache, edge: Mapping[str, Any]) -> PlatformPrincipalResolution:
        try:
            payload = await cache.publish_edge(edge)
        except Exception as exc:
            raise AuthenticationError("Platform identity cache is unavailable") from exc
        return PlatformPrincipalResolution(
            user_id=_str(payload.get("platform_user_id")),
            source="connection_edge",
            edge_id=_str(payload.get("edge_id")),
        )

    def _protected(self, identity: VerifiedIdentity) -> bool:
        """A verified address the settings file never keeps out. Read at each sign-in; no list is asked for it, and
        it holds also when the list cannot answer. An unverified address never counts."""
        mail = address_key(identity.email)
        return identity.email_verified is True and bool(mail) and mail in self._never_kept_out

    async def resolve(self, identity: VerifiedIdentity) -> PlatformPrincipalResolution:
        """Every way out of the resolution goes through here, so no return can forget the list.

        The account the sign-in leads to is asked of the list too: a second address linked to a taken-off account is
        not let in as that account, whether the answer came from the cache, the edge or the older record.
        """
        try:
            resolution = await self._resolve_account(identity)
        except FirstSignInRefused as refused:
            # The decision is made and its lock is free. Whatever happens now, this sign-in stays refused.
            if await self._asked(identity, refused.reason):
                refused.reason = REASON_ASKED
            raise
        own = canonical_platform_user_id(provider=_str(identity.provider).lower(), subject=_str(identity.subject))
        if (self._sign_in_list is not None and resolution.user_id and resolution.user_id != own
                and not self._protected(identity)):
            await self._refuse_if_account_taken_off(identity, resolution.user_id)
        return resolution

    async def _asked(self, identity: VerifiedIdentity, reason: str) -> bool:
        """Whether the refused person's request now stands on the list, for the administrator to allow or refuse.

        Only for want of an invitation or a place, and only with a verified address. A list that is slow or cannot
        write leaves the refusal exactly as it was.
        """
        if (reason not in (REASON_NOT_INVITED, REASON_NO_PLACE_LEFT) or identity.email_verified is not True
                or self._sign_in_list is None):
            return False
        try:
            return await asyncio.wait_for(
                self._sign_in_list.ask_to_come_in(email=_str(identity.email)), REQUEST_TIMEOUT_SECONDS) is True
        except Exception as exc:  # noqa: BLE001 - kinds only in the log, never an address
            logger.warning("first sign-in: the request was not kept (%s)", type(exc).__name__)
            return False

    async def _resolve_account(self, identity: VerifiedIdentity) -> PlatformPrincipalResolution:
        provider = _str(identity.provider).lower()
        subject = _str(identity.subject)
        authority_id = identity_authority(
            identity,
            configured=self._configured_authority_id,
        )
        canonical = canonical_platform_user_id(provider=provider, subject=subject)
        if self._sign_in_list is not None and not self._protected(identity):
            await self._refuse_if_taken_off(identity, canonical)
        cache = await self._cache()

        cached = await self._read_cache(
            cache,
            authority_id=authority_id,
            subject=subject,
        )
        if cached is not None:
            return PlatformPrincipalResolution(
                user_id=_str(cached.get("platform_user_id")),
                source="connection_edge_cache",
                edge_id=_str(cached.get("edge_id")),
            )

        async with self._resolution_lock(cache):
            cached = await self._read_cache(
                cache,
                authority_id=authority_id,
                subject=subject,
            )
            if cached is not None:
                return PlatformPrincipalResolution(
                    user_id=_str(cached.get("platform_user_id")),
                    source="connection_edge_cache",
                    edge_id=_str(cached.get("edge_id")),
                )
            try:
                edge = await asyncio.to_thread(
                    self._durable_edge,
                    authority_id=authority_id,
                    provider=provider,
                    subject=subject,
                )
                if edge is not None:
                    target_user_id = _str(edge_target(edge).get("user_id"))
                    # Migrate provider-scoped legacy edges to the verified
                    # issuer realm while preserving their chosen principal.
                    if _str(edge_actor(edge).get("authority_id")) != authority_id:
                        edge = await asyncio.to_thread(
                            self._edge_store.upsert_edge,
                            from_authority_id=authority_id,
                            from_provider=provider,
                            from_subject=subject,
                            to_user_id=target_user_id,
                            created_by=target_user_id,
                            proof={"type": "verified_sign_in_edge_migration"},
                        )
                        await asyncio.to_thread(
                            self._edge_store.remove_edge,
                            from_authority_id=provider,
                            from_provider=provider,
                            from_subject=subject,
                            target_user_id=target_user_id,
                        )
                        await cache.remove(
                            authority_id=provider,
                            subject=subject,
                        )
                    return await self._publish(cache, edge)

                legacy_user_id = await self._legacy_user_id(identity)
                admission: dict[str, Any] = {}
                if not legacy_user_id:
                    admission = await self._admit_new_person(identity, canonical)
                target_user_id = legacy_user_id or canonical
                edge = await asyncio.to_thread(
                    self._edge_store.upsert_edge,
                    from_authority_id=authority_id,
                    from_provider=provider,
                    from_subject=subject,
                    to_user_id=target_user_id,
                    created_by=target_user_id,
                    proof={
                        "type": (
                            "verified_sign_in_legacy_transition"
                            if legacy_user_id
                            else "verified_first_sign_in"
                        )
                    },
                    metadata={"automatic": True, **admission},
                )
            except (ConnectionEdgeStoreError, OSError, ValueError) as exc:
                logger.error(
                    "Platform principal resolution failed provider=%s authority=%s",
                    provider,
                    authority_id,
                    exc_info=True,
                )
                raise AuthenticationError(
                    "Platform identity mapping is unavailable"
                ) from exc
            resolution = await self._publish(cache, edge)
            return PlatformPrincipalResolution(
                user_id=resolution.user_id,
                source=(
                    "legacy_platform_user"
                    if legacy_user_id
                    else "first_verified_sign_in"
                ),
                edge_id=resolution.edge_id,
            )

    async def _refuse_if_account_taken_off(self, identity: VerifiedIdentity, account: str) -> None:
        """Ask the list for the account this sign-in leads to, under the same address as the sign-in."""
        provider = _str(identity.provider).lower()
        candidates = [_str(account)]
        if ":" not in candidates[0] and provider:
            candidates.append(f"{provider}:{candidates[0]}")
        email = _str(identity.email).strip()
        for subject in candidates:
            try:
                taken = await self._sign_in_list.taken_off(
                    subject=subject,
                    email=email,
                    email_verified=identity.email_verified is True,
                )
            except FirstSignInStoreError:
                raise AuthenticationError("Platform identity mapping is unavailable") from None
            if taken:
                refused = FirstSignInRefused(email)
                refused.reason = REASON_TAKEN_OFF
                raise refused

    async def _refuse_if_taken_off(self, identity: VerifiedIdentity, canonical: str) -> None:
        email = _str(identity.email).strip()
        try:
            taken = await self._sign_in_list.taken_off(
                subject=canonical,
                email=email,
                email_verified=identity.email_verified is True,
            )
        except FirstSignInStoreError:
            raise AuthenticationError("Platform identity mapping is unavailable") from None
        if taken:
            refused = FirstSignInRefused(email)
            refused.reason = REASON_TAKEN_OFF
            raise refused

    async def _admit_new_person(self, identity: VerifiedIdentity, canonical: str) -> dict[str, Any]:
        """A person with no edge here: the first-sign-in list decides, under the resolution lock.

        Returns the marks for the new edge. A deployment without a list refuses every new person, and a list that
        cannot answer refuses with the unavailable error; nothing is written before the answer. A protected verified
        address is let in as listed, without asking the list.
        """
        if self._protected(identity):
            return {"admitted_by": "list"}
        if self._sign_in_list is None:
            if self._open_sign_in:
                # known_only is false here: nobody is kept out, and no list is asked, as before the list existed.
                return {}
            raise AuthenticationError("Platform identity mapping is unavailable")
        email = _str(identity.email).strip()
        try:
            decision = await self._sign_in_list.admit(
                subject=canonical,
                email=email,
                email_verified=identity.email_verified is True,
                known_here=await self._has_record(canonical),
            )
        except FirstSignInStoreError:
            raise AuthenticationError("Platform identity mapping is unavailable") from None
        if not decision.admitted:
            if decision.reason == REASON_NO_PLACE_LEFT:
                raise FirstSignInFull(email)
            refused = FirstSignInRefused(email)
            refused.reason = decision.reason
            raise refused
        return {"admitted_by": decision.admitted_by}

    async def map_token_user(
        self,
        user: User,
        *,
        provider: str,
        configured_authority_id: str = "",
    ) -> User:
        provider_subject = _str(getattr(user, "sub", None))
        source_authority = _str(getattr(user, "issuer", None)) or _str(
            configured_authority_id
        )
        identity = VerifiedIdentity(
            provider=_str(provider).lower(),
            subject=provider_subject,
            email=_str(getattr(user, "email", None)),
            email_verified=getattr(user, "email_verified", None) is True,
            name=_str(getattr(user, "name", None)),
            claims={"iss": source_authority},
        )
        resolution = await self.resolve(identity)
        mapped = user.model_copy(deep=True)
        setattr(mapped, "sub", resolution.user_id)
        return mapped


__all__ = [
    "PlatformPrincipalResolution",
    "PlatformPrincipalResolver",
    "canonical_platform_user_id",
    "identity_authority",
]
