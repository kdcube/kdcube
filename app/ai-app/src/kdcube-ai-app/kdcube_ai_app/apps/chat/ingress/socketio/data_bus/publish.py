# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

from __future__ import annotations

import json
import logging
import time
from typing import Any, Mapping

from connection_hub.delegated_credentials.live_grant import (
    LiveGrantCardError,
    live_grants_for_resource,
    resolve_live_grant_for,
)
from kdcube_ai_app.apps.chat.ingress.socketio.socket_scope import DATA_BUS, TRANSPORT_NOT_ALLOWED, transport_allowed
from kdcube_ai_app.apps.utils.request_trace import normalize_request_id, request_id_or_new
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.card_pass import (
    PASS_FIELD,
    SENT_AT_FIELD,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.serving import (
    delegated_card_store,
)
from kdcube_ai_app.apps.chat.sdk.application_operations import APPLICATION_OPERATION_POLICY_PROPERTY
from kdcube_ai_app.apps.chat.sdk.config import get_settings
from kdcube_ai_app.apps.chat.sdk.data_bus_transient_config import (
    TRANSIENT_DISABLED,
    TRANSIENT_NO_SUBSCRIBER,
    TRANSIENT_PUBLISH_FAILED,
    TRANSIENT_TOO_LARGE,
    transient_subjects,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_roles import (
    delegated_role_projection,
)
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.stream import RedisDataBusStream
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.types import (
    DATA_BUS_INGRESS_SCHEMA,
    DATA_BUS_PRESENCE_HEARD_SUBJECT,
    DataBusMessage,
    data_bus_live_channel,
    ensure_json_object,
    ensure_json_serializable,
    normalize_optional_string,
    normalize_subject,
    timestamp_message_id,
    utc_now_iso,
)
from kdcube_ai_app.auth.sessions import UserSession, UserType
from kdcube_ai_app.infra.gateway.data_bus_limiter import (
    DataBusPublishLimitResult,
    check_data_bus_publish_limits,
)
from kdcube_ai_app.infra.plugin.bundle_store import get_bundle_props, load_registry

logger = logging.getLogger("kdcube.data_bus.socketio")

_DISABLED_VALUES = frozenset({"false", "disable", "disabled", "off", "0"})
# When each application's malformed transient_subjects was last reported (one warning a minute per application).
_MALFORMED_TRANSIENT_WARNED: dict[tuple[str, str, str], float] = {}


def _is_truthy_enabled(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value != 0
    return str(value).strip().lower() not in _DISABLED_VALUES


def _bundle_enabled(props: Mapping[str, Any] | None) -> bool:
    enabled = (props or {}).get("enabled")
    if not isinstance(enabled, Mapping):
        return True
    return _is_truthy_enabled(enabled.get("bundle"))


def _session_user_type(session: UserSession) -> str:
    value = getattr(getattr(session, "user_type", None), "value", None)
    return str(value or getattr(session, "user_type", "") or "").strip().lower()


def _session_from_socket_meta(socket_session: Mapping[str, Any] | None) -> UserSession:
    data = dict((socket_session or {}).get("user_session") or {})
    return UserSession(
        session_id=str(data.get("session_id") or "unknown"),
        user_type=UserType(data.get("user_type") or "anonymous"),
        fingerprint=data.get("fingerprint") or "unknown",
        user_id=data.get("user_id"),
        username=data.get("username"),
        email=data.get("email"),
        roles=list(data.get("roles") or []),
        permissions=list(data.get("permissions") or []),
        timezone=data.get("timezone") or "unknown",
        identity_authority=(
            dict(data.get("identity_authority"))
            if isinstance(data.get("identity_authority"), Mapping)
            else None
        ),
        rate_limit_subject=data.get("rate_limit_subject"),
    )


def _actor_from_session(session: UserSession) -> dict[str, Any]:
    return {
        "session_id": session.session_id,
        "user_type": _session_user_type(session),
        "user_id": session.user_id,
        "username": session.username,
        "email": session.email,
        "fingerprint": session.fingerprint,
        "roles": list(session.roles or []),
        "permissions": list(session.permissions or []),
        "timezone": session.timezone,
        "identity_authority": dict(session.identity_authority or {}),
        "rate_limit_subject": session.rate_limit_subject,
    }


async def _live_delegated_card(
    *,
    redis: Any,
    tenant: str,
    project: str,
    scope: Mapping[str, Any],
) -> tuple[Any | None, dict[str, Any] | None]:
    access_id = str(scope.get("access_id") or "").strip()
    resource = str(scope.get("resource") or "").strip()
    if not access_id or not resource:
        return None, {
            "index": None,
            "error": "delegated Card scope is incomplete",
            "error_type": "delegated_card_scope_invalid",
            "status": 401,
        }
    try:
        card = await resolve_live_grant_for(
            redis,
            operations=(),  # admission decides on none, and the worker reads the Card again for the handler
            tenant=tenant,
            project=project,
            access_id=access_id,
            expected_client_id=str(scope.get("client_id") or "").strip(),
            expected_grantor_subject=str(
                scope.get("grantor_user_id") or ""
            ).strip(),
            expected_delegate_subject=str(
                scope.get("delegate_identity") or ""
            ).strip(),
            card_store=delegated_card_store(tenant=tenant, project=project),
        )
    except LiveGrantCardError as exc:
        return None, {
            "index": None,
            "error": "current delegated Card state is unavailable",
            "error_type": "delegated_card_unavailable",
            "reason": exc.reason,
            "status": 503,
        }
    except Exception:
        logger.warning(
            "[data_bus.publish] delegated Card lookup failed access_id=%s",
            access_id,
            exc_info=True,
        )
        return None, {
            "index": None,
            "error": "current delegated Card state is unavailable",
            "error_type": "delegated_card_unavailable",
            "status": 503,
        }
    if card is None:
        return None, {
            "index": None,
            "error": "delegated Card is no longer active",
            "error_type": "delegated_card_not_active",
            "status": 403,
        }
    rejection = _not_covering(card, resource)
    return (None, rejection) if rejection is not None else (card, None)


def _not_covering(card: Any, resource: str) -> dict[str, Any] | None:
    """The rejection when ``card`` (read, or a socket's pass) no longer covers ``resource``; None when it does."""
    if live_grants_for_resource(card, resource) is None:
        return {
            "index": None,
            "error": "delegated Card no longer covers this resource",
            "error_type": "delegated_resource_not_granted",
            "status": 403,
        }
    return None


def _apply_live_delegated_card(
    session: UserSession,
    *,
    card: Any,
    resource: str,
) -> None:
    grants = live_grants_for_resource(card, resource) or ()
    role_projection = delegated_role_projection(
        grants,
        fallback_roles=session.roles,
    )
    if role_projection.selected_on_card:
        session.roles = list(role_projection.roles)
        session.permissions = list(grants)
        session.user_type = UserType(role_projection.user_type)
    # The actor carries no operation: the message is stored without any (``compact_card_actor``), and proc admits it on
    # the Card as it is then, on both lanes. What the socket session still holds from the sign-in goes as well.
    authority = {key: value for key, value in (session.identity_authority or {}).items()
                 if key not in {"operations", "resource_operations", APPLICATION_OPERATION_POLICY_PROPERTY}}
    authority.update(
        {
            "delegated_resource": resource,
            "grants": list(grants),
            "scopes": list(grants),
            "resource_grants": {
                key: list(values)
                for key, values in card.resource_grants.items()
            },
            "roles": list(session.roles or []),
            "permissions": list(session.permissions or []),
            "delegated_roles_selected": role_projection.selected_on_card,
            "delegated_card_binding": {
                "schema": "connection_hub.delegated_card_binding.v1",
                "access_id": card.access_id,
                "client_id": card.client_id,
                "grantor_user_id": card.grantor_subject,
                "delegate_identity": card.delegate_subject,
                "expires_at": card.expires_at,
            },
        }
    )
    session.identity_authority = authority
    session.rate_limit_subject = f"card:{card.access_id}"


class DataBusSocketIOIngress:
    def __init__(self, *, app: Any, redis: Any | None = None, card_passes: Any | None = None) -> None:
        self.app = app
        self.redis = redis
        # The Card passes of this process's sockets (``ingress.socketio.card_passes``); None checks on the Card.
        self.card_passes = card_passes

    def _redis(self) -> Any:
        redis = self.redis or getattr(getattr(self.app, "state", None), "redis_async", None)
        if redis is None:
            raise RuntimeError("redis_async is not initialized on app.state")
        return redis

    async def handle_publish(
        self,
        *,
        sid: str,
        socket_session: Mapping[str, Any] | None,
        data: Any,
        reply_transport: str = "socketio",
    ) -> dict[str, Any]:
        if not transport_allowed(socket_session, DATA_BUS):
            return self._ack(status="rejected", rejected=[{
                "index": None, "error": TRANSPORT_NOT_ALLOWED, "error_type": TRANSPORT_NOT_ALLOWED, "status": 403}])
        if not isinstance(data, Mapping):
            return self._ack(status="rejected", rejected=[{"index": None, "error": "payload must be an object"}])
        try:
            encoded_size = len(json.dumps(data, ensure_ascii=False).encode("utf-8"))
        except Exception:
            return self._ack(status="rejected", rejected=[{"index": None, "error": "payload must be JSON-serializable"}])

        bundle_id = str(data.get("bundle_id") or "").strip()
        if not bundle_id:
            return self._ack(status="rejected", rejected=[{"index": None, "error": "bundle_id is required"}])
        federated_claims = (socket_session or {}).get("federated_claims")
        data_bus_scope = (socket_session or {}).get("data_bus_scope")
        if not isinstance(data_bus_scope, Mapping) and isinstance(
            federated_claims, Mapping
        ):
            data_bus_scope = {
                "credential_kind": "derived_session",
                "bundle_id": federated_claims.get("bundle_id"),
                "expires_at": federated_claims.get("exp"),
            }
        if isinstance(data_bus_scope, Mapping):
            scope_kind = str(data_bus_scope.get("credential_kind") or "").strip()
            delegated_scope = scope_kind == "delegated_card"
            scoped_bundle_id = str(data_bus_scope.get("bundle_id") or "").strip()
            if scoped_bundle_id and scoped_bundle_id != bundle_id:
                return self._ack(status="rejected", rejected=[{
                    "index": None,
                    "error": (
                        "bundle_id is not allowed by the delegated Card"
                        if delegated_scope
                        else "bundle_id is not allowed by federated token"
                    ),
                }])
            try:
                expires_at = int(data_bus_scope.get("expires_at") or 0)
            except (TypeError, ValueError):
                expires_at = 0
            if expires_at <= int(time.time()):
                return self._ack(
                    status="rejected",
                    rejected=[{
                        "index": None,
                        "error": (
                            "delegated Card is expired"
                            if delegated_scope
                            else "federated Data Bus session is expired"
                        ),
                        "error_type": (
                            "delegated_card_expired"
                            if delegated_scope
                            else "federated_token_expired"
                        ),
                        "status": 401,
                    }],
                )
        messages = data.get("messages")
        if not isinstance(messages, list) or not messages:
            return self._ack(status="rejected", rejected=[{"index": None, "error": "messages[] is required"}])

        settings = get_settings()
        tenant = str((socket_session or {}).get("tenant") or settings.TENANT or "").strip()
        project = str((socket_session or {}).get("project") or settings.PROJECT or "").strip()
        if not tenant or not project:
            return self._ack(status="rejected", rejected=[{"index": None, "error": "tenant/project scope is required"}])

        session = _session_from_socket_meta(socket_session)
        if (
            isinstance(data_bus_scope, Mapping)
            and str(data_bus_scope.get("credential_kind") or "").strip()
            == "delegated_card"
        ):
            scoped_tenant = str(data_bus_scope.get("tenant") or "").strip()
            scoped_project = str(data_bus_scope.get("project") or "").strip()
            if (scoped_tenant, scoped_project) != (tenant, project):
                return self._ack(
                    status="rejected",
                    rejected=[{
                        "index": None,
                        "error": "tenant/project is not allowed by the delegated Card",
                        "error_type": "delegated_card_scope_mismatch",
                        "status": 403,
                    }],
                )
            card, token, rejection = None, None, None
            if self.card_passes is not None:
                # The socket's pass says what its Card allows, so nothing is read for the command.
                card, token, rejection = await self.card_passes.pass_for_command(
                    sid, socket_session=socket_session or {}, data_bus_scope=data_bus_scope)
                if rejection is None and card is not None:
                    # The same check as on a Card read: the pass holds what the Card and its Controls allow now.
                    rejection = _not_covering(card, str(data_bus_scope.get("resource") or "").strip())
                if rejection is not None:
                    return self._ack(status="rejected", rejected=[rejection])
            if card is None:
                card, rejection = await _live_delegated_card(
                    redis=self._redis(),
                    tenant=tenant,
                    project=project,
                    scope=data_bus_scope,
                )
                if rejection is not None:
                    return self._ack(status="rejected", rejected=[rejection])
            _apply_live_delegated_card(
                session,
                card=card,
                resource=str(data_bus_scope.get("resource") or "").strip(),
            )
            authority = dict(session.identity_authority or {})
            authority.pop(PASS_FIELD, None)
            authority.pop(SENT_AT_FIELD, None)
            if token:
                # The worker checks the pass instead of the Card while the command is fresh, on ingress's own clock.
                authority[PASS_FIELD], authority[SENT_AT_FIELD] = token, time.time()
            session.identity_authority = authority
        gateway_adapter = getattr(getattr(self.app, "state", None), "gateway_adapter", None)
        gateway_config = getattr(getattr(gateway_adapter, "gateway", None), "gateway_config", None)
        if gateway_config is None:
            logger.warning(
                "[data_bus.publish] rejected package because gateway configuration is unavailable tenant=%s project=%s bundle=%s sid=%s",
                tenant,
                project,
                bundle_id,
                sid,
            )
            return self._ack(
                status="rejected",
                rejected=[{
                    "index": None,
                    "error": "gateway configuration unavailable",
                    "error_type": "gateway_unavailable",
                    "status": 503,
                }],
            )
        limit_result = await check_data_bus_publish_limits(
            redis=self._redis(),
            gateway_config=gateway_config,
            session=session,
            package_bytes=encoded_size,
            message_count=len(messages),
        )
        if not limit_result.ok:
            return self._ack(status="rejected", rejected=[self._limit_rejection(limit_result)])

        try:
            await self._ensure_registered_bundle(
                tenant=tenant,
                project=project,
                bundle_id=bundle_id,
            )
        except ValueError as exc:
            return self._ack(status="rejected", rejected=[{"index": None, "error": str(exc)}])
        except Exception:
            logger.warning(
                "[data_bus.publish] Failed to resolve bundle registration tenant=%s project=%s bundle=%s",
                tenant,
                project,
                bundle_id,
                exc_info=True,
            )
            return self._ack(status="rejected", rejected=[{"index": None, "error": "bundle registration unavailable"}])

        props = await get_bundle_props(self._redis(), tenant=tenant, project=project, bundle_id=bundle_id)
        if not _bundle_enabled(props):
            return self._ack(status="rejected", rejected=[{"index": None, "error": "bundle is disabled"}])
        try:
            transient = transient_subjects(props)
        except ValueError:
            # A malformed declaration activates no transient subject (proc does the same), and never stops the
            # application's durable subjects.
            scope, now = (tenant, project, bundle_id), time.monotonic()
            if now - _MALFORMED_TRANSIENT_WARNED.get(scope, -60.0) >= 60.0:
                _MALFORMED_TRANSIENT_WARNED[scope] = now
                logger.warning(
                    "[data_bus.publish] malformed transient_subjects; no subject is transient "
                    "code=transient_subjects_invalid tenant=%s project=%s bundle=%s",
                    tenant,
                    project,
                    bundle_id,
                )
            transient = frozenset()
        stream = RedisDataBusStream(
            self._redis(),
            tenant=tenant,
            project=project,
            bundle_id=bundle_id,
        )
        accepted: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        for index, item in enumerate(messages):
            message = None
            try:
                message = self._normalize_message(
                    item,
                    index=index,
                    tenant=tenant,
                    project=project,
                    bundle_id=bundle_id,
                    session=session,
                    sid=sid,
                    reply_transport=reply_transport,
                    registration_id=(socket_session or {}).get("data_bus_registration_id"),
                )
                if message.subject == DATA_BUS_PRESENCE_HEARD_SUBJECT:
                    # Presence batches come from ingress itself; a client never speaks for other principals.
                    rejected.append({"index": index, "message_id": message.message_id,
                                     "error": "subject is reserved for the platform",
                                     "error_type": "subject_reserved"})
                    continue
                if message.subject in transient:
                    outcome = await self._publish_transient(message, index=index, sid=sid)
                    (accepted if "subscribers" in outcome else rejected).append(outcome)
                    continue
                result = await stream.publish(message)
                # One DEBUG line per accepted message; idle clients publish
                # several a second. Rejections are reported in the ack.
                logger.debug(
                    "[data_bus.publish] accepted tenant=%s project=%s bundle=%s subject=%s object_ref=%s "
                    "message_id=%s stream_id=%s sid=%s index=%s of=%s bytes=%s",
                    tenant,
                    project,
                    bundle_id,
                    message.subject,
                    message.object_ref,
                    result.message_id,
                    result.stream_id,
                    sid,
                    index,
                    len(messages),
                    encoded_size,
                )
                accepted.append({
                    "message_id": result.message_id,
                    "stream_id": result.stream_id,
                })
            except Exception as exc:
                if message is not None:
                    # A valid message the stream did not take (Redis down, stream
                    # error). The exception text may carry values, so only its class.
                    logger.warning(
                        "[data_bus.publish] stream write failed tenant=%s project=%s bundle=%s "
                        "message_id=%s sid=%s index=%s error=%s",
                        tenant,
                        project,
                        bundle_id,
                        message.message_id,
                        sid,
                        index,
                        type(exc).__name__,
                    )
                rejected.append({
                    "index": index,
                    "message_id": (
                        str(item.get("message_id"))
                        if isinstance(item, Mapping) and item.get("message_id")
                        else None
                    ),
                    "error": str(exc),
                })
        status = "accepted" if accepted and not rejected else "partial" if accepted else "rejected"
        return self._ack(status=status, accepted=accepted, rejected=rejected)

    async def _publish_transient(self, message: DataBusMessage, *, index: int, sid: str) -> dict[str, Any]:
        """PUBLISH one admitted message on the application's live channel; never XADD, never stored.

        Returns the accepted item (``message_id``, ``subscribers``) or the rejected item. Zero receivers is a
        refusal (``transient_no_subscriber``): the message is lost, and the sender is told so. Log lines carry the
        message id and subject, never the payload.
        """
        gate = get_settings().PLATFORM.SERVICE.DATA_BUS_TRANSIENT

        def refusal(error_type: str, error: str, **extra: Any) -> dict[str, Any]:
            return {"index": index, "message_id": message.message_id, "error": error, "error_type": error_type,
                    **extra}

        if not gate.enabled:
            return refusal(TRANSIENT_DISABLED, "the transient Data Bus lane is off on this service")
        payload_bytes = len(json.dumps(message.payload, ensure_ascii=False).encode("utf-8"))
        if payload_bytes > gate.max_bytes:
            return refusal(TRANSIENT_TOO_LARGE, "transient payload is over the size limit",
                           limit_value=gate.max_bytes, observed=payload_bytes)
        channel = data_bus_live_channel(tenant=message.tenant, project=message.project, bundle_id=message.bundle_id)
        try:
            receivers = int(await self._redis().publish(channel, message.to_json()) or 0)
        except Exception as exc:
            logger.warning(
                "[data_bus.publish] transient publish failed tenant=%s project=%s bundle=%s message_id=%s sid=%s "
                "index=%s error=%s",
                message.tenant, message.project, message.bundle_id, message.message_id, sid, index,
                type(exc).__name__,
            )
            return refusal(TRANSIENT_PUBLISH_FAILED, "transient publish failed")
        logger.debug(
            "[data_bus.publish] transient tenant=%s project=%s bundle=%s subject=%s message_id=%s sid=%s index=%s "
            "subscribers=%s",
            message.tenant, message.project, message.bundle_id, message.subject, message.message_id, sid, index,
            receivers,
        )
        if receivers <= 0:
            return refusal(TRANSIENT_NO_SUBSCRIBER, "no proc replica is subscribed; the message was not delivered")
        return {"message_id": message.message_id, "subscribers": receivers}

    async def _ensure_registered_bundle(
        self,
        *,
        tenant: str,
        project: str,
        bundle_id: str,
    ) -> None:
        """Verify stream ownership without importing processor-owned app code."""

        reg = await load_registry(self._redis(), tenant, project)
        entry = (getattr(reg, "bundles", None) or {}).get(bundle_id)
        if entry is None:
            raise ValueError("bundle not found")

    def _normalize_message(
        self,
        item: Any,
        *,
        index: int,
        tenant: str,
        project: str,
        bundle_id: str,
        session: UserSession,
        sid: str,
        reply_transport: str,
        registration_id: str | None = None,
    ) -> DataBusMessage:
        if not isinstance(item, Mapping):
            raise ValueError("message must be an object")
        subject = normalize_subject(item.get("subject"))

        object_ref = normalize_optional_string(item.get("object_ref"))
        idempotency_key = normalize_optional_string(item.get("idempotency_key"))

        payload = ensure_json_object(item.get("payload"), field_name="payload")
        ensure_json_serializable(payload, field_name="payload")

        client = item.get("client")
        trace = ensure_json_object(item.get("trace"), field_name="trace")
        # Only an in-process publisher waits for a stored result; a session gets its reply over the session.
        trace.pop("result_wait_ms", None)
        trace.update({
            # A client id only when well formed; else this event's bound id.
            "request_id": normalize_request_id(trace.get("request_id")) or request_id_or_new(),
            "client_message_index": index,
            "socket_id": sid,
        })
        if isinstance(client, Mapping):
            trace["client"] = dict(client)

        reply = {
            "transport": str(reply_transport or "socketio"),
            "session_id": session.session_id,
        }
        if sid:
            reply["socket_id"] = sid
            if reply_transport == "socketio" and registration_id:
                reply["registration_id"] = str(registration_id)
            if str(reply_transport or "").strip().lower() == "sse":
                reply["stream_id"] = sid

        return DataBusMessage(
            message_id=str(item.get("message_id") or timestamp_message_id()),
            tenant=tenant,
            project=project,
            bundle_id=bundle_id,
            subject=subject,
            object_ref=object_ref,
            idempotency_key=idempotency_key,
            actor=_actor_from_session(session),
            payload=payload,
            reply=reply,
            trace=trace,
            created_at=str(item.get("created_at") or utc_now_iso()),
        )

    @staticmethod
    def _ack(
        *,
        status: str,
        accepted: list[dict[str, Any]] | None = None,
        rejected: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        return {
            "schema": DATA_BUS_INGRESS_SCHEMA,
            "status": status,
            "accepted": accepted or [],
            "rejected": rejected or [],
        }

    @staticmethod
    def _limit_rejection(result: DataBusPublishLimitResult) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "index": None,
            "error": result.error,
            "error_type": result.error_type,
            "status": 429,
            "limit": result.limit,
            "limit_value": result.limit_value,
            "observed": result.observed,
            "window_seconds": result.window_seconds,
        }
        if result.retry_after is not None:
            payload["retry_after"] = result.retry_after
        if result.stats:
            payload["stats"] = dict(result.stats)
        return payload


def attach_data_bus_socketio_handlers(chat_handler: Any) -> None:
    sio = getattr(chat_handler, "sio", None)
    if sio is None:
        return
    passes = getattr(chat_handler, "_card_pass_sockets", None)
    ingress = DataBusSocketIOIngress(app=chat_handler.app, card_passes=passes() if callable(passes) else None)
    chat_handler._data_bus_ingress = ingress

    @sio.on("data_bus.publish")
    async def _on_data_bus_publish(sid, data):
        try:
            socket_session = await sio.get_session(sid)
        except Exception:
            socket_session = {}
        return await ingress.handle_publish(sid=sid, socket_session=socket_session or {}, data=data)
