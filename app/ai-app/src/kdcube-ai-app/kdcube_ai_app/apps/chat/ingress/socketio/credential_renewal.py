# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""In-place renewal of a delegated Card's credential on a live Data Bus socket (W294).

Event (client to ingress): ``data_bus.credential.renew``
``{delegated_bearer_token, delegated_resource}``, acknowledged with
``{ok: true, expires_at}`` or ``{ok: false, code}``. Ingress advertises it in
``session_info.capabilities`` as ``data_bus.credential_renew.v1``.

The socket stays connected and keeps its SID, registration id, rooms,
``card_epoch`` and the members' sequence, so an open terminal loses no input.
Everything the binding names comes from what ingress recorded at connect, never
from the payload: tenant, project, app, resource, the Card principal, access id,
client, grantor, delegate, user session and transport registration. The new
bearer is admitted exactly as at connect and must name that same binding and an
active credential. Only then the registration's credential expiry and credential
session move, in one Redis script, and each room the socket holds as the Card is
re-bound to the renewed route. A refusal changes nothing: the old, still-valid
authority stays in force until its own expiry.
"""

from __future__ import annotations

import dataclasses
import logging
import time
from typing import Any, Mapping

from kdcube_ai_app.apps.chat.ingress.socketio.delegated_data_bus_auth import (
    admit_delegated_data_bus_bearer,
)
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.exact_route import (
    DataBusExactRouteError,
    require_current_credential_session,
)
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.live_sessions import (
    DataBusLiveSessionRegistry,
)
from kdcube_ai_app.auth.sessions import RequestContext

LOGGER = logging.getLogger("kdcube.data_bus.credential_renewal")

CREDENTIAL_RENEW_EVENT = "data_bus.credential.renew"
CREDENTIAL_RENEW_CAPABILITY = "data_bus.credential_renew.v1"

# The Card binding a renewal must keep, as ingress recorded it at connect.
_BINDING_FIELDS = ("tenant", "project", "bundle_id", "resource", "access_id", "client_id",
                   "grantor_user_id", "delegate_identity")
_LEASE_REASONS = {
    "registration_gone": "renew_registration_mismatch",
    "credential_expired": "renew_credential_expired",
    "binding_mismatch": "renew_scope_mismatch",
    "expiry_invalid": "renew_credential_expired",
    "expiry_earlier": "renew_credential_earlier",
}


class CredentialRenewalError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _refuse(code: str) -> dict[str, Any]:
    return {"ok": False, "code": code}


def _principal(session: Any) -> str:
    return str(getattr(session, "rate_limit_subject", None) or getattr(session, "user_id", None) or "").strip()


class CardCredentialRenewal:
    """Per ingress process: renews the credential of the delegated-Card sockets it holds."""

    def __init__(self, handler: Any) -> None:
        self.handler = handler
        self._inflight: set[str] = set()

    @property
    def redis(self) -> Any:
        return getattr(getattr(self.handler.app, "state", None), "redis_async", None)

    async def renew(self, sid: str, data: Any) -> dict[str, Any]:
        if sid in self._inflight:
            return _refuse("renew_in_progress")
        self._inflight.add(sid)
        try:
            return await self._renew(sid, data)
        except CredentialRenewalError as exc:
            LOGGER.info("Data Bus credential renewal refused reason=%s", exc.code)
            return _refuse(exc.code)
        except Exception as exc:  # noqa: BLE001 - nothing was applied that the old state does not cover
            LOGGER.warning("Data Bus credential renewal unavailable error_type=%s", type(exc).__name__[:64])
            return _refuse("renew_authority_unavailable")
        finally:
            self._inflight.discard(sid)

    async def _renew(self, sid: str, data: Any) -> dict[str, Any]:
        if not isinstance(data, Mapping):
            raise CredentialRenewalError("renew_request_invalid")
        bearer = data.get("delegated_bearer_token")
        resource = data.get("delegated_resource")
        if not isinstance(bearer, str) or not bearer.strip() or not isinstance(resource, str) or not resource.strip():
            raise CredentialRenewalError("renew_request_invalid")
        socket_session = await self.handler.sio.get_session(sid)
        scope = socket_session.get("data_bus_scope") if isinstance(socket_session, Mapping) else None
        registration_id = str((socket_session or {}).get("data_bus_registration_id") or "")
        user_session = (socket_session or {}).get("user_session") or {}
        if (not isinstance(scope, Mapping) or scope.get("credential_kind") != "delegated_card"
                or not registration_id or not user_session.get("session_id")):
            raise CredentialRenewalError("renew_not_supported")
        leases = getattr(self.handler, "_live_leases", None)
        live_session = leases.session(sid) if leases is not None else None
        if live_session is None or live_session.registration_id != registration_id:
            raise CredentialRenewalError("renew_registration_mismatch")
        if self.redis is None:
            raise CredentialRenewalError("renew_authority_unavailable")
        tenant, project, bundle_id = (str(scope.get(name) or "") for name in ("tenant", "project", "bundle_id"))

        # 1) The new bearer, admitted exactly as at connect, for the binding recorded at connect.
        stored = (socket_session or {}).get("request_context") or {}
        context = RequestContext(
            client_ip=str(stored.get("client_ip") or "socket.io"),
            user_agent=str(stored.get("user_agent") or ""),
            authorization_header=None,
        )
        try:
            admission = await admit_delegated_data_bus_bearer(
                app=self.handler.app, gateway_adapter=self.handler.gateway_adapter,
                tenant=tenant, project=project, bundle_id=bundle_id, resource=resource,
                bearer_token=bearer, context=context,
            )
        except ValueError:
            raise CredentialRenewalError("renew_scope_mismatch") from None
        except PermissionError as exc:
            raise CredentialRenewalError(
                "renew_credential_expired" if "expired" in str(exc) else "renew_credential_refused") from None
        except RuntimeError:
            raise CredentialRenewalError("renew_authority_unavailable") from None
        renewed = admission.scope
        if any(str(renewed.get(name) or "") != str(scope.get(name) or "") for name in _BINDING_FIELDS):
            raise CredentialRenewalError("renew_scope_mismatch")
        session = admission.session
        if _principal(session) != live_session.principal:
            raise CredentialRenewalError("renew_scope_mismatch")
        if str(getattr(session, "session_id", "") or "") != live_session.session_id:
            # Another user session would move the routing member: renew by a new socket instead.
            raise CredentialRenewalError("renew_session_changed")
        expires_at = int(renewed.get("expires_at") or 0)
        if expires_at <= int(time.time()):
            raise CredentialRenewalError("renew_credential_expired")

        # 2) The route it replaces, and the renewed route checked before anything is written.
        registry = DataBusLiveSessionRegistry(self.redis, lease_seconds=leases.lease_seconds)
        coordinates = dict(tenant=tenant, project=project, bundle_id=bundle_id, principal=live_session.principal,
                           session_id=live_session.session_id, socket_id=sid, registration_id=registration_id)
        try:
            previous = await registry.registered_route(**coordinates)
        except DataBusExactRouteError as exc:
            raise CredentialRenewalError(
                "renew_authority_unavailable" if exc.code == "exact_route_store_unavailable"
                else "renew_registration_mismatch") from None
        prospective = dataclasses.replace(
            previous, credential_session_id=str(renewed.get("credential_session_id") or ""), expires_at=expires_at)
        if expires_at < previous.expires_at:
            # A renewal never shortens the credential in force: the renewed route must stay the same
            # registration (``same_registration``), which rooms and held exact routes rely on. The
            # lease script checks it again atomically against the live record.
            raise CredentialRenewalError("renew_credential_earlier")
        try:
            await require_current_credential_session(prospective)
        except DataBusExactRouteError as exc:
            raise CredentialRenewalError(
                "renew_authority_unavailable" if exc.code == "exact_credential_authority_unavailable"
                else "renew_credential_refused") from None

        # 3) Apply: the registration, then the rooms, while this socket's room traffic waits.
        rooms = getattr(self.handler, "_rooms", None)
        if rooms is not None:
            rooms.begin_renewal(sid)
        try:
            authorization = {name: str(renewed.get(name) or "") for name in (
                "access_id", "resource", "client_id", "grantor_user_id", "delegate_identity",
                "credential_session_id")}
            authorization["credential_kind"] = "delegated_card"
            reason = await registry.renew_credential(
                tenant=tenant, project=project, bundle_id=bundle_id, session=live_session,
                expires_at=expires_at, authorization=authorization)
            if reason is not None:
                raise CredentialRenewalError(_LEASE_REASONS.get(reason, "renew_registration_mismatch"))
            leases.credential_renewed(sid, expires_at=expires_at)
            route = await registry.registered_route(**coordinates)
            moved = 0
            if rooms is not None:
                moved = await rooms.credential_renewed(sid, previous=previous, route=route)
            new_scope = dict(scope)
            new_scope["expires_at"] = expires_at
            if renewed.get("credential_session_id"):
                new_scope["credential_session_id"] = str(renewed["credential_session_id"])
            else:
                new_scope.pop("credential_session_id", None)
            updated = dict(socket_session)
            updated["data_bus_scope"] = new_scope
            updated["user_session"] = session.serialize_to_dict()
            await self.handler.sio.save_session(sid, updated)
        finally:
            if rooms is not None:
                rooms.end_renewal(sid)
        LOGGER.info("Data Bus credential renewed in place rooms=%s", moved)
        return {"ok": True, "expires_at": expires_at}


__all__ = [
    "CREDENTIAL_RENEW_CAPABILITY",
    "CREDENTIAL_RENEW_EVENT",
    "CardCredentialRenewal",
    "CredentialRenewalError",
]
