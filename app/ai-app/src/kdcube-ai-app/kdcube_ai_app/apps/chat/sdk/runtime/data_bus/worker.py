# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
from functools import partial
from dataclasses import dataclass, replace
from typing import Any, Dict, Mapping, Optional, Tuple

from connection_hub.delegated_credentials.live_grant import (
    LiveGrantCardError,
    live_grants_for_resource,
    resolve_live_grant_card,
    resolve_live_grant_for,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.card_pass import (
    PASS_FIELD,
    SENT_AT_FIELD,
    PassNotUsable,
    command_is_fresh,
    pass_keys,
    read_pass,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.serving import (
    delegated_card_store,
)
from connection_hub.delegated_credentials.resource_operations import (
    operations_for_resource,
)
from kdcube_ai_app.apps.chat.emitters import ChatCommunicator, ChatRelayCommunicator
from kdcube_ai_app.apps.chat.sdk.application_operations import (
    APPLICATION_OPERATION_POLICY_PROPERTY,
    ApplicationOperationPolicyError,
    application_operation_policy_declared,
    data_bus_application_operation_ref,
    delegated_application_operation_role,
    delegated_application_operation_selection,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_roles import (
    delegated_role_projection,
)
from kdcube_ai_app.auth.role_hierarchy import roles_satisfy_any
from kdcube_ai_app.apps.chat.sdk.identity_authority import PlatformAuthorityResolutionError
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.delegated_authority import cast_delegated_platform_actor
from kdcube_ai_app.apps.chat.sdk.protocol import (
    ConversationCtx,
    ExternalEventActor,
    ExternalEventMeta,
    ExternalEventPayload,
    ExternalEventRequest,
    ExternalEventRouting,
    ExternalEventUser,
    ServiceCtx,
)
from kdcube_ai_app.apps.chat.sdk.infra.auth_context import AUTH_CONTEXT_CV, AuthContext, bind_auth_context
from kdcube_ai_app.apps.chat.sdk.infra.bundle_operations import (
    bind_bundle_operation_caller,
    bind_bundle_operation_stream_caller,
    bind_bundle_named_service_caller,
    bind_bundle_tool_list_caller,
    make_local_bundle_operation_caller,
    make_local_bundle_operation_stream_caller,
    make_local_bundle_named_service_caller,
    make_local_bundle_tool_list_caller,
)
from kdcube_ai_app.apps.chat.sdk.runtime.comm_ctx import bind_current_request_context
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.actor_compaction import OPERATIONS_ASKED
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.handler_admission import (
    HANDLER_NOT_ADMITTED,
    LateAdmission,
    actor_before_admission,
    resolve_handler_admission,
)
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.locks import (
    RedisDataBusPartitionLocker,
    renew_lock_until_cancelled,
)
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.stream import (
    DATA_BUS_AUTOCLAIM_IDLE_MS,
    DataBusClaim,
    RedisDataBusStream,
)
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.timing import CAPTURE, CURRENT, Phase, Outcome, observe, drain_worker_timings
from kdcube_ai_app.apps.chat.sdk.data_bus_transient_config import (
    TRANSIENT_DEDUPE_SECONDS,
    resolve_transient_declaration,
    transient_gate,
)
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.types import (
    DATA_BUS_DELIVERY_TRANSIENT,
    DATA_BUS_HANDLER_TIMEOUT_PROPERTY,
    DATA_BUS_MESSAGE_SCHEMA,
    DATA_BUS_PRESENCE_HEARD_SCHEMA,
    DATA_BUS_PRESENCE_HEARD_SUBJECT,
    DATA_BUS_IDEMPOTENCY_REQUIRED,
    DATA_BUS_ORDERING_SERIAL_PER_PARTITION,
    DATA_BUS_PARTITION_OBJECT_REF,
    DataBusContext,
    DataBusHandlerSpec,
    DataBusMessage,
    DataBusReply,
    DataBusResult,
    application_handler_timeout,
    coerce_data_bus_result,
    data_bus_live_channel,
    data_bus_live_run_key,
    now_ms,
)
from kdcube_ai_app.apps.utils.private_errors import app_errors, error_kinds, is_private, told_to_caller
from kdcube_ai_app.infra.plugin.bundle_snapshot import pinned_snapshot_path, running_entry
from kdcube_ai_app.infra.plugin.bundle_loader import (
    BundleSpec,
    apply_bundle_overrides,
    get_workflow_instance_async,
    load_bundle_manifest,
)
from kdcube_ai_app.infra.plugin.app_readiness import (
    ApplicationNotReadyError,
    application_readiness_registry,
)

_log = logging.getLogger("kdcube.data_bus.worker")

DATA_BUS_CLAIM_BLOCK_MS = max(1, int(os.getenv("DATA_BUS_CLAIM_BLOCK_MS", "1000") or "1000"))
DATA_BUS_HANDLER_TIMEOUT_SECONDS = max(1, int(os.getenv("DATA_BUS_HANDLER_TIMEOUT_SECONDS", "120") or "120"))
DATA_BUS_MAX_RETRIES = max(0, int(os.getenv("DATA_BUS_MAX_RETRIES", "5") or "5"))
DATA_BUS_LOCK_MAX_RETRIES = max(1, int(os.getenv("DATA_BUS_LOCK_MAX_RETRIES", "100") or "100"))
DATA_BUS_LOCK_TTL_SECONDS = max(1, int(os.getenv("DATA_BUS_LOCK_TTL_SECONDS", "60") or "60"))
DATA_BUS_LOCK_RENEW_INTERVAL_SECONDS = max(
    0.1,
    float(os.getenv("DATA_BUS_LOCK_RENEW_INTERVAL_SECONDS", "10") or "10"),
)
DATA_BUS_LOCK_RETRY_SLEEP_SECONDS = max(
    0.0,
    float(os.getenv("DATA_BUS_LOCK_RETRY_SLEEP_SECONDS", "0.05") or "0.05"),
)
# How often a message in progress is kept owned by its consumer: well under the autoclaim idle time, so
# XAUTOCLAIM takes only messages whose worker really stopped.
DATA_BUS_CLAIM_KEEP_INTERVAL_SECONDS = max(0.2, min(20.0, DATA_BUS_AUTOCLAIM_IDLE_MS / 1000.0 / 3.0))
# On stop, how long a concurrent worker lets its in-flight messages finish before cancelling them (a
# cancelled message stays pending and is taken back by the next worker once the application is ready).
DATA_BUS_DRAIN_SECONDS = max(0.0, float(os.getenv("DATA_BUS_DRAIN_SECONDS", "30") or "30"))
# How many transient messages one application worker holds at once (running or waiting for a handler slot).
# Beyond it a transient message is dropped: the lane is at most once, and a backlog would only grow Redis's
# Pub/Sub output buffer for this connection.
DATA_BUS_TRANSIENT_MAX_PENDING = 1024
# How long one wait for a live-channel message lasts, so a stop is seen promptly.
DATA_BUS_TRANSIENT_POLL_SECONDS = 1.0
# The pauses before re-reading an application's props when the read fails and no earlier good read is kept.
DATA_BUS_PROPS_RETRY_DELAYS_SECONDS = (0.2, 0.5)
# How many deferred claims this process remembers per application while it is not ready. Beyond it a deferred
# claim is not remembered and waits for the autoclaim sweep, as every deferred claim did before.
DATA_BUS_DEFERRED_CLAIMS_MAX = 1000
# On a graceful process shutdown, how long the worker manager spends handing the messages this process holds but
# did not finish back to their groups (beyond it the rest wait for the autoclaim sweep, as before).
DATA_BUS_RELEASE_ON_SHUTDOWN_SECONDS = 3.0


@dataclass(frozen=True)
class DeferredClaim:
    """A message this process's consumer claimed and left pending because its application was not ready."""

    stream_key: str
    group_name: str
    consumer_name: str
    stream_id: str
    message_id: str


class DeferredClaims:
    """Per process, per application: the claims deferred while it was not ready, or cancelled while running (a
    reload), re-run as soon as it is ready.

    A deferred claim stays pending for the consumer that took it, and before this only the autoclaim sweep took it
    again, after DATA_BUS_AUTOCLAIM_IDLE_MS (60 s), which is as long as a client waits for the outcome. The worker
    takes the remembered ones back as soon as the readiness registry reports the application ready (within one claim
    wait, about 1 s), the remembered list is then cleared. It lives in the process, not in the worker, because a
    reload restarts the application's worker under the same consumer name. Bounded per application. A process
    restart would forget it, and the next process runs under another consumer name: on a graceful shutdown the
    worker manager releases every remembered claim to its group (RedisDataBusStream.release_own), so the next
    worker of any process takes it at once; after a crash the autoclaim sweep stays the fallback.
    """

    def __init__(self, limit: int = DATA_BUS_DEFERRED_CLAIMS_MAX) -> None:
        self.limit = max(0, int(limit))
        self._by_app: dict[tuple[str, str, str], dict[str, DeferredClaim]] = {}
        self._full_warned: set[tuple[str, str, str]] = set()

    def record(self, app: tuple[str, str, str], claim: DeferredClaim) -> bool:
        entries = self._by_app.setdefault(app, {})
        if claim.stream_id in entries:
            return True
        if len(entries) >= self.limit:
            if app not in self._full_warned:
                self._full_warned.add(app)
                _log.warning("[data_bus] Deferred claims not remembered beyond the limit; the autoclaim sweep takes "
                             "them: bundle=%s limit=%s", app[2], self.limit)
            return False
        entries[claim.stream_id] = claim
        return True

    def discard(self, app: tuple[str, str, str], stream_id: str) -> None:
        entries = self._by_app.get(app)
        if entries is not None:
            entries.pop(stream_id, None)
            if not entries:
                self.clear(app)

    def count(self, app: tuple[str, str, str]) -> int:
        return len(self._by_app.get(app) or ())

    def take(self, app: tuple[str, str, str]) -> list[DeferredClaim]:
        """Remove and return every remembered claim of ``app``, oldest first."""
        entries = self._by_app.pop(app, None) or {}
        self._full_warned.discard(app)
        return list(entries.values())

    def clear(self, app: tuple[str, str, str]) -> None:
        self._by_app.pop(app, None)
        self._full_warned.discard(app)

    def take_scope(self, tenant: str, project: str) -> list[tuple[tuple[str, str, str], DeferredClaim]]:
        """Remove and return every remembered claim of every application of one tenant and project."""
        taken: list[tuple[tuple[str, str, str], DeferredClaim]] = []
        for app in [key for key in self._by_app if key[0] == str(tenant) and key[1] == str(project)]:
            taken.extend((app, claim) for claim in self.take(app))
        return taken


deferred_claims = DeferredClaims()


def _payload_operation(message: DataBusMessage) -> str:
    """The operation a message names (payload ``operation``, for example ``control.pull``), for a log line; never
    any other part of the payload."""
    payload = message.payload if isinstance(message.payload, Mapping) else {}
    operation = payload.get("operation")
    if not isinstance(operation, str):
        return "-"
    operation = operation.strip()
    return operation[:120] if operation else "-"

_USER_TYPE_VISIBILITY_ORDER: dict[str, int] = {
    "anonymous": 0,
    "registered": 1,
    "paid": 2,
    "privileged": 3,
}


@dataclass(frozen=True)
class _DataBusWorkerKey:
    bundle_id: str


class _DelegatedCardDenial(Exception):
    def __init__(
        self,
        *,
        code: str,
        message: str,
        details: Mapping[str, Any],
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = dict(details)


def _actor_user_id(actor: Mapping[str, Any] | None) -> str | None:
    actor = actor or {}
    return actor.get("user_id") or actor.get("fingerprint")


def _actor_raw_roles(actor: Mapping[str, Any] | None) -> set[str]:
    return {
        role for role in ((actor or {}).get("roles") or [])
        if isinstance(role, str) and role.startswith("kdcube:role:")
    }


def _raw_roles_visible(required_roles: tuple[str, ...] | list[str] | None, actor: Mapping[str, Any] | None) -> bool:
    return roles_satisfy_any(_actor_raw_roles(actor), required_roles)


def _user_types_visible(
    required_user_types: tuple[str, ...] | list[str] | None,
    actor: Mapping[str, Any] | None,
) -> bool:
    user_types = tuple(
        str(user_type or "").strip().lower()
        for user_type in (required_user_types or ())
        if str(user_type or "").strip()
    )
    if not user_types:
        return True
    current = str((actor or {}).get("user_type") or "").strip().lower()
    if not current:
        return False
    current_rank = _USER_TYPE_VISIBILITY_ORDER.get(current)
    if current_rank is None:
        return current in set(user_types)
    thresholds = [
        _USER_TYPE_VISIBILITY_ORDER[user_type]
        for user_type in user_types
        if user_type in _USER_TYPE_VISIBILITY_ORDER
    ]
    if not thresholds:
        return current in set(user_types)
    return current_rank >= min(thresholds)


def _handler_visible(handler_spec: DataBusHandlerSpec, actor: Mapping[str, Any] | None) -> bool:
    return _user_types_visible(
        handler_spec.user_types,
        actor,
    ) and _raw_roles_visible(handler_spec.roles, actor)


def _delegated_card_context(
    actor: Mapping[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, Any], str] | None:
    authority = (
        dict((actor or {}).get("identity_authority") or {})
        if isinstance((actor or {}).get("identity_authority"), Mapping)
        else {}
    )
    binding = authority.get("delegated_card_binding")
    if not isinstance(binding, Mapping):
        return None
    binding = dict(binding)
    if not str(binding.get("access_id") or "").strip():
        return None
    resource = str(authority.get("delegated_resource") or "").strip()
    if not resource:
        raise _DelegatedCardDenial(
            code="delegated_card_scope_invalid",
            message="Delegated Card resource binding is missing",
            details={},
        )
    return authority, binding, resource


async def _card_from_pass(token: str, *, sent_at: Any, connection_id: str, access_id: str, resource: str,
                          binding: Mapping[str, Any]) -> Any:
    """The Card a command's pass holds, or None when the Card must be read: no pass, no key, a command that waited
    longer than ``PASS_FRESH_SECONDS``, or a pass that does not hold (logged with its code, never with the pass)."""
    if not token or not connection_id or not command_is_fresh(sent_at):
        return None
    keys = await pass_keys()
    if keys is None:
        return None
    try:
        return read_pass(keys, token, connection_id=connection_id, access_id=access_id, resource=resource,
                         client_id=str(binding.get("client_id") or "").strip(),
                         grantor_subject=str(binding.get("grantor_user_id") or "").strip(),
                         delegate_subject=str(binding.get("delegate_identity") or "").strip())
    except PassNotUsable as exc:
        _log.warning("[data_bus] Card pass not usable code=%s access_id=%s; reading the Card", exc.code, access_id)
        return None


def _own_operation(message: DataBusMessage, handler_spec: DataBusHandlerSpec) -> str:
    return data_bus_application_operation_ref(
        application_id=message.bundle_id, subject=handler_spec.subject, operation_id=handler_spec.operation_id)


async def _resolve_live_delegated_actor(
    redis: Any,
    *,
    tenant: str,
    project: str,
    actor: Mapping[str, Any] | None,
    operations: tuple[str, ...] | None = None,
    connection_id: str = "",
) -> dict[str, Any]:
    """Project the current effective Card onto a queued Data Bus actor.

    ``operations`` names the only ones the caller decides on; the actor then says so (``operations_asked``).

    A command of a Card socket carries the pass ingress issued that socket (``card_pass``). While the command is
    fresh, and the pass holds for ``connection_id``, this Card and this resource, the pass is the Card and nothing
    is read. Otherwise the Card is read, as for a command without a pass. The pass never reaches a handler.
    """

    current_actor = dict(actor or {})
    context = _delegated_card_context(current_actor)
    if context is None:
        return current_actor
    authority, binding, resource = context
    access_id = str(binding.get("access_id") or "").strip()
    token = str(authority.pop(PASS_FIELD, None) or "")
    sent_at = authority.pop(SENT_AT_FIELD, None)
    card = await _card_from_pass(token, sent_at=sent_at, connection_id=connection_id, access_id=access_id,
                                 resource=resource, binding=binding)
    try:
        read_card = resolve_live_grant_card if operations is None else partial(
            resolve_live_grant_for, operations=operations)
        card = card if card is not None else await read_card(
            redis,
            tenant=tenant,
            project=project,
            access_id=access_id,
            expected_client_id=str(binding.get("client_id") or "").strip(),
            expected_grantor_subject=str(
                binding.get("grantor_user_id") or ""
            ).strip(),
            expected_delegate_subject=str(
                binding.get("delegate_identity") or ""
            ).strip(),
            card_store=delegated_card_store(tenant=tenant, project=project),
        )
    except LiveGrantCardError as exc:
        raise _DelegatedCardDenial(
            code="delegated_card_unavailable",
            message="Current delegated Card state is unavailable",
            details={"reason": exc.reason},
        ) from exc
    except Exception as exc:
        _log.warning(
            "[data_bus] delegated Card lookup failed access_id=%s",
            access_id,
            exc_info=True,
        )
        raise _DelegatedCardDenial(
            code="delegated_card_unavailable",
            message="Current delegated Card state is unavailable",
            details={},
        ) from exc
    if card is None:
        raise _DelegatedCardDenial(
            code="delegated_card_not_active",
            message="Delegated Card is no longer active",
            details={},
        )
    grants = live_grants_for_resource(card, resource)
    if grants is None:
        raise _DelegatedCardDenial(
            code="delegated_resource_not_granted",
            message="Delegated Card no longer covers this resource",
            details={"resource": resource},
        )

    if operations is None:
        resource_operations, policies = card.resource_operations, getattr(card, "properties", None)
    else:
        # The roles of other operations are left out with the operations: their policy can only be read together.
        resource_operations, policies = card.resource_operations_among(operations), {}
        policy = card.application_policy_for("*")
        if policy is not None:
            known = resource_operations.get("*") or ()
            roles = policy.get("operation_roles") if isinstance(policy, Mapping) else None
            policies = {APPLICATION_OPERATION_POLICY_PROPERTY: {
                **policy, "operation_roles": {name: role for name, role in roles.items() if name in known},
            } if isinstance(roles, Mapping) else policy}
    selected = operations_for_resource(resource_operations, resource)
    role_projection = delegated_role_projection(
        grants,
        fallback_roles=current_actor.get("roles") or (),
    )
    if role_projection.selected_on_card:
        current_actor["roles"] = list(role_projection.roles)
        current_actor["permissions"] = list(grants)
        current_actor["user_type"] = role_projection.user_type
    authority.update(
        {
            "delegated_resource": resource,
            "grants": list(grants),
            "scopes": list(grants),
            "operations": list(selected),
            "resource_grants": {
                key: list(values)
                for key, values in card.resource_grants.items()
            },
            "resource_operations": {
                key: list(values)
                for key, values in resource_operations.items()
            },
            "roles": list(current_actor.get("roles") or []),
            "permissions": list(current_actor.get("permissions") or []),
            "delegated_roles_selected": role_projection.selected_on_card,
            "delegated_card_binding": {
                "schema": "connection_hub.delegated_card_binding.v1",
                "access_id": card.access_id,
                "client_id": card.client_id,
                "grantor_user_id": card.grantor_subject,
                "delegate_identity": card.delegate_subject,
                "card_revision": card.card_revision,
                "expires_at": card.expires_at,
            },
        }
    )
    if operations is None:
        authority.pop(OPERATIONS_ASKED, None)
    else:
        authority[OPERATIONS_ASKED] = sorted(operations)
    if application_operation_policy_declared(policies):
        raw_policy = policies.get(APPLICATION_OPERATION_POLICY_PROPERTY)
        authority[APPLICATION_OPERATION_POLICY_PROPERTY] = (
            dict(raw_policy) if isinstance(raw_policy, Mapping) else raw_policy
        )
    else:
        authority.pop(APPLICATION_OPERATION_POLICY_PROPERTY, None)
    current_actor["identity_authority"] = authority
    current_actor["rate_limit_subject"] = f"card:{card.access_id}"
    return current_actor


def _project_application_operation_actor(
    actor: Mapping[str, Any] | None,
    *,
    operation_ref: str,
) -> dict[str, Any]:
    """Narrow one Data Bus invocation to its selected operation role."""

    current_actor = dict(actor or {})
    authority = (
        dict(current_actor.get("identity_authority") or {})
        if isinstance(current_actor.get("identity_authority"), Mapping)
        else {}
    )
    role = delegated_application_operation_role(
        authority,
        operation_ref=operation_ref,
    )
    if not role:
        return current_actor
    role_projection = delegated_role_projection((role,))
    resource_grants = authority.get("resource_grants")
    resource_operations = authority.get("resource_operations")
    authority.update(
        {
            "application_operation": operation_ref,
            "card_resource_grants": (
                {
                    resource: list(values)
                    for resource, values in resource_grants.items()
                }
                if isinstance(resource_grants, Mapping)
                else {}
            ),
            "card_resource_operations": (
                {
                    resource: list(values)
                    for resource, values in resource_operations.items()
                }
                if isinstance(resource_operations, Mapping)
                else {}
            ),
            "grants": [role],
            "scopes": [role],
            "operations": [operation_ref],
            "resource_grants": {"*": [role]},
            "resource_operations": {"*": [operation_ref]},
            "roles": list(role_projection.roles),
            "permissions": [role],
            "delegated_roles_selected": True,
        }
    )
    current_actor.update(
        {
            "roles": list(role_projection.roles),
            "permissions": [role],
            "user_type": role_projection.user_type,
            "identity_authority": authority,
        }
    )
    return current_actor


def _make_comm_context(message: DataBusMessage) -> ExternalEventPayload:
    actor = message.actor or {}
    reply = message.reply or {}
    session_id = str(reply.get("session_id") or actor.get("session_id") or "data-bus")
    socket_id = str(reply.get("socket_id") or "").strip() or None
    request_id = str((message.trace or {}).get("request_id") or message.message_id)
    return ExternalEventPayload(
        meta=ExternalEventMeta(
            task_id=message.message_id,
            created_at=now_ms() / 1000.0,
            instance_id=os.getenv("INSTANCE_ID"),
        ),
        routing=ExternalEventRouting(
            bundle_id=message.bundle_id,
            session_id=session_id,
            conversation_id=session_id,
            turn_id=None,
            socket_id=socket_id,
        ),
        actor=ExternalEventActor(
            tenant_id=message.tenant,
            project_id=message.project,
        ),
        user=ExternalEventUser(
            user_type=str(actor.get("user_type") or "anonymous"),
            user_id=actor.get("user_id"),
            username=actor.get("username"),
            email=actor.get("email"),
            fingerprint=actor.get("fingerprint"),
            roles=list(actor.get("roles") or []),
            permissions=list(actor.get("permissions") or []),
            timezone=actor.get("timezone"),
            identity_authority=dict(actor.get("identity_authority") or {}),
        ),
        request=ExternalEventRequest(
            request_id=request_id,
            operation="data_bus",
            payload={
                "subject": message.subject,
                "message_id": message.message_id,
            },
        ),
    )


def _handler_auth_context(message: DataBusMessage, *, stream_id: str | None) -> AuthContext:
    """The auth context a handler runs with: the message's actor, as far as it is admitted."""
    return AuthContext.from_mapping(
        {
            "tenant": message.tenant,
            "project": message.project,
            "bundle_id": message.bundle_id,
            "stream_id": stream_id,
            "actor": dict(message.actor or {}),
            "request_id": message.message_id,
        },
        source="data_bus",
    )


def _make_reply_comm(
    *,
    message: DataBusMessage,
    relay: ChatRelayCommunicator,
) -> ChatCommunicator | None:
    reply = message.reply or {}
    session_id = str(reply.get("session_id") or (message.actor or {}).get("session_id") or "").strip()
    if not session_id:
        return None
    socket_id = str(reply.get("socket_id") or "").strip() or None
    request_id = str((message.trace or {}).get("request_id") or message.message_id)
    user_id = _actor_user_id(message.actor)
    service = ServiceCtx(
        request_id=request_id,
        tenant=message.tenant,
        project=message.project,
        user=user_id,
    )
    conversation = ConversationCtx(
        session_id=session_id,
        conversation_id=session_id,
        turn_id=None,
    )
    return ChatCommunicator(
        emitter=relay,
        service=service.model_dump(),
        conversation=conversation.model_dump(),
        room=session_id,
        target_sid=socket_id,
        tenant=message.tenant,
        project=message.project,
        user_id=(message.actor or {}).get("user_id"),
        user_type=(message.actor or {}).get("user_type"),
    )


async def _refresh_bundle_props(
    *,
    instance: Any,
    tenant: str,
    project: str,
    bundle_id: str,
) -> None:
    from kdcube_ai_app.infra.plugin.bundle_loader import load_saved_bundle_props

    try:
        await load_saved_bundle_props(instance, tenant=tenant, project=project, reason="data_bus")
    except Exception:
        _log.warning(
            "[data_bus] refresh_bundle_props failed for bundle=%s; proceeding with current props",
            bundle_id,
            exc_info=True,
        )


class DataBusBundleWorker:
    def __init__(
        self,
        *,
        redis: Any,
        redis_url: str | None,
        tenant: str,
        project: str,
        bundle_id: str,
        bundle_spec: BundleSpec,
        bundle_config: Any,
        handler_specs: Mapping[str, DataBusHandlerSpec],
        bundle_allowed_roles: tuple[str, ...] = (),
        instance_id: str,
        handler_timeout_seconds: float | None = None,
        transient_subjects: Any = None,
        handler_admitted: Any = None,
    ) -> None:
        self.redis = redis
        self.redis_url = redis_url
        self.tenant = tenant
        self.project = project
        self.bundle_id = bundle_id
        self.bundle_spec = bundle_spec
        self.bundle_config = bundle_config
        self.handler_specs = dict(handler_specs or {})
        self.bundle_allowed_roles = tuple(bundle_allowed_roles or ())
        self.instance_id = instance_id
        # The application's handler time limit (property data_bus.handler_timeout_seconds), else the default.
        self.handler_timeout_seconds = handler_timeout_seconds
        # The transient subjects proc resolved as active for this application (None: every transient handler).
        self._active_transient = None if transient_subjects is None else frozenset(transient_subjects)
        # The subjects whose handlers admit their messages themselves (none: the worker admits every message).
        self._handler_admitted = frozenset(handler_admitted or ())
        self.consumer_name = f"{instance_id or os.getpid()}:{os.getpid()}:{bundle_id}"
        self.stream = RedisDataBusStream(
            redis,
            tenant=tenant,
            project=project,
            bundle_id=bundle_id,
        )
        self.locker = RedisDataBusPartitionLocker(redis, ttl_seconds=DATA_BUS_LOCK_TTL_SECONDS)
        self.relay = ChatRelayCommunicator(redis_url=redis_url)
        self._stop_event = asyncio.Event()
        from kdcube_ai_app.apps.chat.sdk.config import get_settings

        CAPTURE.configure(get_settings().PLATFORM.SERVICE.DATA_BUS_TIMING)

    @property
    def capacity(self) -> int:
        """How many messages this application's worker runs at once: the largest max_concurrency (default 1)."""
        return max([1] + [int(getattr(spec, "max_concurrency", 1) or 1) for spec in self.handler_specs.values()])

    @property
    def transient_subjects(self) -> frozenset[str]:
        """The active transient subjects: handlers that declared delivery="transient" and that proc resolved as
        active (listed in the application's data_bus.transient_subjects). Only these are consumed from the live
        channel."""
        declared = frozenset(
            subject for subject, spec in (getattr(self, "handler_specs", None) or {}).items()
            if getattr(spec, "delivery", "durable") == DATA_BUS_DELIVERY_TRANSIENT
        )
        active = getattr(self, "_active_transient", None)
        return declared if active is None else declared & active

    @property
    def _transient_pending(self) -> set[asyncio.Task]:
        return self.__dict__.setdefault("_transient_pending_tasks", set())

    def _subject_slot(self, subject: str) -> asyncio.Semaphore:
        """Each handler runs at most its own max_concurrency messages at once."""
        slots = self.__dict__.setdefault("_subject_slots", {})
        if subject not in slots:
            spec = self.handler_specs.get(subject)
            slots[subject] = asyncio.Semaphore(max(1, int(getattr(spec, "max_concurrency", 1) or 1)))
        return slots[subject]

    async def run(self) -> None:
        await self.stream.ensure_group()
        _log.info(
            "[data_bus] Worker started: tenant=%s project=%s bundle=%s handlers=%s consumer=%s capacity=%s",
            self.tenant,
            self.project,
            self.bundle_id,
            sorted(self.handler_specs.keys()),
            self.consumer_name,
            self.capacity,
        )
        live_task: asyncio.Task | None = None
        if self.transient_subjects:
            if transient_gate().enabled:
                live_task = asyncio.create_task(self._run_live(), name=f"data-bus-live:{self.bundle_id}")
            else:
                _log.info("[data_bus] Transient lane is off on this service; transient handlers stay idle: "
                          "bundle=%s subjects=%s", self.bundle_id, sorted(self.transient_subjects))
        try:
            if self.capacity > 1:
                await self._run_concurrent()
                return
            while not self._stop_event.is_set():
                drain_worker_timings()
                try:
                    for ready_claim in await self._ready_deferred_claims():
                        await self._process_owned_claim(ready_claim)
                    claim = await self.stream.claim_next(
                        consumer_name=self.consumer_name,
                        count=1,
                        block_ms=DATA_BUS_CLAIM_BLOCK_MS,
                    )
                    if claim is None:
                        await asyncio.sleep(0)
                        continue
                    await self._process_owned_claim(claim)
                except asyncio.CancelledError:
                    break
                except Exception:
                    _log.warning("[data_bus] Worker loop failed: bundle=%s", self.bundle_id, exc_info=True)
                    await asyncio.sleep(0.5)
        finally:
            if live_task is not None:
                live_task.cancel()
                await asyncio.gather(live_task, return_exceptions=True)
            drain_worker_timings(stopping=True)
            _log.info("[data_bus] Worker stopped: bundle=%s", self.bundle_id)

    # ------------------------------------------------------------------------------------------------------------
    # The transient lane: the application's live Pub/Sub channel, at most once across replicas, stored nowhere.
    # ------------------------------------------------------------------------------------------------------------

    async def _run_live(self) -> None:
        """Subscribe to the application's live channel and dispatch its transient messages until stopped.

        Every proc replica subscribes and receives every message; ``_run_live_message`` lets exactly one run each.
        A lost subscription is re-made after a short pause; what was published meanwhile is lost (at most once).
        """
        channel = data_bus_live_channel(tenant=self.tenant, project=self.project, bundle_id=self.bundle_id)
        try:
            while not self._stop_event.is_set():
                pubsub = self.redis.pubsub()
                try:
                    await pubsub.subscribe(channel)
                    _log.info("[data_bus] Transient lane subscribed: bundle=%s subjects=%s consumer=%s",
                              self.bundle_id, sorted(self.transient_subjects), self.consumer_name)
                    while not self._stop_event.is_set():
                        item = await pubsub.get_message(ignore_subscribe_messages=True,
                                                        timeout=DATA_BUS_TRANSIENT_POLL_SECONDS)
                        if item and item.get("type") == "message":
                            self._dispatch_live(item.get("data"))
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    _log.warning("[data_bus] Transient lane subscription failed: bundle=%s error=%s",
                                 self.bundle_id, type(exc).__name__)
                    await asyncio.sleep(0.5)
                finally:
                    try:
                        await pubsub.unsubscribe(channel)
                    except Exception:
                        pass
                    closer = getattr(pubsub, "aclose", None) or getattr(pubsub, "close", None)
                    try:
                        result = closer() if closer else None
                        if inspect.isawaitable(result):
                            await result
                    except Exception:
                        pass
        finally:
            for task in set(self._transient_pending):
                task.cancel()
            if self._transient_pending:
                await asyncio.gather(*self._transient_pending, return_exceptions=True)

    def _live_message(self, raw: Any) -> DataBusMessage | None:
        """The handler message a live-channel envelope carries, or None when it is not for a transient handler here.

        Two envelopes travel on the channel: a client's transient publish (``kdcube.data_bus.message.v1``, built by
        ingress) and an ingress presence batch (``kdcube.data_bus.presence_heard.v1``), which becomes a message with
        subject ``data_bus.presence.heard`` and the batch's payload. Both need a ``message_id``; the presence subject
        is taken only from a presence batch, never from a client message.
        """
        try:
            data = json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw)
        except Exception:
            return None
        if not isinstance(data, Mapping):
            return None
        if (data.get("tenant"), data.get("project"), data.get("bundle_id")) != (
                self.tenant, self.project, self.bundle_id):
            return None
        message_id = str(data.get("message_id") or "").strip()
        subject = str(data.get("subject") or "").strip()
        if not message_id or subject not in self.transient_subjects:
            return None
        schema = data.get("schema")
        if schema == DATA_BUS_PRESENCE_HEARD_SCHEMA:
            if subject != DATA_BUS_PRESENCE_HEARD_SUBJECT or not isinstance(data.get("payload"), Mapping):
                return None
            return DataBusMessage(message_id=message_id, tenant=self.tenant, project=self.project,
                                  bundle_id=self.bundle_id, subject=subject, payload=dict(data["payload"]),
                                  schema=DATA_BUS_PRESENCE_HEARD_SCHEMA)
        if schema != DATA_BUS_MESSAGE_SCHEMA or subject == DATA_BUS_PRESENCE_HEARD_SUBJECT:
            return None
        try:
            return DataBusMessage.from_dict(data)
        except Exception:
            return None

    def _dispatch_live(self, raw: Any) -> None:
        message = self._live_message(raw)
        if message is None:
            return
        if len(self._transient_pending) >= DATA_BUS_TRANSIENT_MAX_PENDING:
            now = asyncio.get_running_loop().time()
            if now - self.__dict__.get("_transient_drop_warned_at", -60.0) >= 60:
                self.__dict__["_transient_drop_warned_at"] = now
                _log.warning("[data_bus] Transient message dropped: bundle=%s subject=%s pending=%s",
                             self.bundle_id, message.subject, len(self._transient_pending))
            return
        task = asyncio.create_task(self._run_live_message(message),
                                   name=f"data-bus-live:{self.bundle_id}:{message.message_id}")
        self._transient_pending.add(task)
        task.add_done_callback(self._transient_pending.discard)

    async def _run_live_message(self, message: DataBusMessage) -> None:
        """Run one transient message here if this replica is the first to mark it (SET NX EX), else skip it.

        No stream entry, result record, retry or DLQ. A refusal or a failure is logged without the payload and,
        for a client message, answered with one error reply; success sends no default reply (a handler may answer
        itself, for example with ``publish_exact``).
        """
        try:
            key = data_bus_live_run_key(tenant=message.tenant, project=message.project,
                                        bundle_id=message.bundle_id, message_id=message.message_id)
            if not await self.redis.set(key, self.consumer_name, nx=True, ex=TRANSIENT_DEDUPE_SECONDS):
                return
            handler_spec = self.handler_specs.get(message.subject)
            if handler_spec is None:
                return
            try:
                application_readiness_registry.require_ready(
                    tenant=message.tenant, project=message.project, application_id=message.bundle_id)
            except ApplicationNotReadyError:
                _log.info("[data_bus] Transient message dropped while the application is unavailable: "
                          "bundle=%s subject=%s message=%s", message.bundle_id, message.subject, message.message_id)
                return
            if message.schema != DATA_BUS_PRESENCE_HEARD_SCHEMA:
                # A presence batch comes from ingress itself and has no actor; a client message is admitted as
                # on the durable lane.
                message, rejection, _dlq_reason = await self._admit_message(message, handler_spec)
                if rejection is not None:
                    _log.info("[data_bus] Transient message refused: bundle=%s subject=%s message=%s code=%s",
                              message.bundle_id, message.subject, message.message_id,
                              (rejection.error or {}).get("code"))
                    await self._send_default_reply(message, rejection)
                    return
            claim = DataBusClaim(stream_key=data_bus_live_channel(tenant=message.tenant, project=message.project,
                                                                  bundle_id=message.bundle_id),
                                 stream_id=None, message=message, fields={}, consumer_name=self.consumer_name)
            async with self._subject_slot(message.subject):
                try:
                    await self._invoke_handler(claim, handler_spec)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    _log.warning("[data_bus] Transient handler failed: bundle=%s subject=%s message=%s error=%s",
                                 message.bundle_id, message.subject, message.message_id, type(exc).__name__)
                    if message.reply:
                        await self._send_default_reply(message, DataBusResult.error_result(
                            message, code="handler_error", message_text="Data Bus handler failed"))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _log.warning("[data_bus] Transient message failed: bundle=%s subject=%s message=%s error=%s",
                         message.bundle_id, message.subject, message.message_id, type(exc).__name__)

    async def _run_concurrent(self) -> None:
        """Claim whenever fewer than ``capacity`` messages are in progress; each runs in its own task.

        Partition locks still keep same-partition messages serial, and each handler keeps to its own
        max_concurrency. On stop, in-flight messages get DATA_BUS_DRAIN_SECONDS to finish; on cancel (a reload or
        shutdown) they are cancelled at once, as the serial loop's single message is. A cancelled message stays
        pending and is remembered, so the application's next worker takes it back as soon as it is ready.
        """
        slots = asyncio.Semaphore(self.capacity)
        in_flight: set[asyncio.Task] = set()
        cancelled = False
        pending_ready: list[DataBusClaim] = []
        try:
            while not self._stop_event.is_set():
                drain_worker_timings()
                if not pending_ready:
                    try:
                        pending_ready = await self._ready_deferred_claims()
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        _log.warning("[data_bus] Worker loop failed: bundle=%s", self.bundle_id, exc_info=True)
                await slots.acquire()
                if self._stop_event.is_set():
                    slots.release()
                    break
                if pending_ready:
                    ready_claim = pending_ready.pop(0)
                    task = asyncio.create_task(
                        self._run_claim_task(ready_claim, slots),
                        name=f"data-bus-claim:{self.bundle_id}:{ready_claim.stream_id}",
                    )
                    in_flight.add(task)
                    task.add_done_callback(in_flight.discard)
                    continue
                try:
                    claim = await self.stream.claim_next(
                        consumer_name=self.consumer_name,
                        count=1,
                        block_ms=DATA_BUS_CLAIM_BLOCK_MS,
                    )
                except asyncio.CancelledError:
                    slots.release()
                    raise
                except Exception:
                    slots.release()
                    _log.warning("[data_bus] Worker loop failed: bundle=%s", self.bundle_id, exc_info=True)
                    await asyncio.sleep(0.5)
                    continue
                if claim is None:
                    slots.release()
                    await asyncio.sleep(0)
                    continue
                task = asyncio.create_task(
                    self._run_claim_task(claim, slots),
                    name=f"data-bus-claim:{self.bundle_id}:{claim.stream_id}",
                )
                in_flight.add(task)
                task.add_done_callback(in_flight.discard)
        except asyncio.CancelledError:
            cancelled = True
        finally:
            # Taken back but not started (a stop or cancel): remembered again, for the next worker or the sweep.
            app = self._deferred_app_key()
            for claim in pending_ready:
                deferred_claims.record(app, DeferredClaim(
                    stream_key=claim.stream_key,
                    group_name=str(getattr(self.stream, "group_name", "") or ""),
                    consumer_name=claim.consumer_name,
                    stream_id=claim.stream_id,
                    message_id=claim.message.message_id,
                ))
            if in_flight and not cancelled and DATA_BUS_DRAIN_SECONDS > 0:
                await asyncio.wait(set(in_flight), timeout=DATA_BUS_DRAIN_SECONDS)
            for task in set(in_flight):
                task.cancel()
            if in_flight:
                await asyncio.gather(*in_flight, return_exceptions=True)

    async def _run_claim_task(self, claim: DataBusClaim, slots: asyncio.Semaphore) -> None:
        try:
            await self._process_owned_claim(claim, subject_slot=self._subject_slot(claim.message.subject))
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.warning("[data_bus] Worker loop failed: bundle=%s", self.bundle_id, exc_info=True)
        finally:
            slots.release()

    async def _process_owned_claim(self, claim: DataBusClaim, *, subject_slot: asyncio.Semaphore | None = None) -> None:
        """Process one claim while keeping it owned by this consumer, so XAUTOCLAIM never hands a message
        that is still running to another worker (a handler running past DATA_BUS_AUTOCLAIM_IDLE_MS used to)."""
        in_progress = self._in_progress_ids
        if claim.stream_id in in_progress:
            # Already running here (the autoclaim sweep and a re-run of a deferred claim both handed it over).
            return
        # However this claim came back (the autoclaim sweep, or a re-run), it is no longer only remembered.
        deferred_claims.discard(self._deferred_app_key(), claim.stream_id)
        in_progress.add(claim.stream_id)
        keeper = asyncio.create_task(self._keep_claim_owned(claim),
                                     name=f"data-bus-keep:{self.bundle_id}:{claim.stream_id}")
        try:
            if subject_slot is None:
                await self._process_claim(claim)
            else:
                async with subject_slot:
                    await self._process_claim(claim)
        except asyncio.CancelledError:
            # Cancelled while running (a reload or a stop): the message stays pending for this consumer name, which
            # the application's next worker keeps. Remembered like a deferred claim, it is taken back as soon as the
            # application is ready, instead of after DATA_BUS_AUTOCLAIM_IDLE_MS and the sweep. One already
            # acknowledged is not pending any more, and reclaim_own then returns nothing.
            self._remember_cancelled_claim(claim)
            raise
        finally:
            in_progress.discard(claim.stream_id)
            keeper.cancel()
            try:
                await keeper
            except asyncio.CancelledError:
                pass
            except Exception:
                _log.debug("[data_bus] Claim keeper ended with error", exc_info=True)

    def _remember_cancelled_claim(self, claim: DataBusClaim) -> None:
        if not claim.stream_id:
            return
        try:
            deferred_claims.record(self._deferred_app_key(), DeferredClaim(
                stream_key=claim.stream_key,
                group_name=str(getattr(getattr(self, "stream", None), "group_name", "") or ""),
                consumer_name=claim.consumer_name,
                stream_id=claim.stream_id,
                message_id=claim.message.message_id,
            ))
        except Exception:
            _log.debug("[data_bus] Could not remember a cancelled claim; the autoclaim sweep takes it", exc_info=True)

    @property
    def _in_progress_ids(self) -> set[str]:
        return self.__dict__.setdefault("_in_progress_stream_ids", set())

    def _deferred_app_key(self) -> tuple[str, str, str]:
        return (str(getattr(self, "tenant", "")), str(getattr(self, "project", "")),
                str(getattr(self, "bundle_id", "")))

    async def _ready_deferred_claims(self) -> list[DataBusClaim]:
        """The claims this process deferred for this application, taken back now that it is ready.

        Nothing is read when none is remembered (the steady state). While the application is still not ready they
        stay remembered. Each is taken back only if it is still pending for its own consumer, so a message another
        worker took meanwhile (the autoclaim sweep), or one already acknowledged, is not run again here.
        """
        app = self._deferred_app_key()
        if not deferred_claims.count(app):
            return []
        try:
            application_readiness_registry.require_ready(tenant=app[0], project=app[1], application_id=app[2])
        except ApplicationNotReadyError:
            return []
        claims: list[DataBusClaim] = []
        for deferred in deferred_claims.take(app):
            if (deferred.stream_id in self._in_progress_ids
                    or deferred.stream_key != getattr(self.stream, "messages_key", deferred.stream_key)):
                continue
            try:
                claim = await self.stream.reclaim_own(consumer_name=deferred.consumer_name,
                                                      stream_id=deferred.stream_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _log.warning("[data_bus] Could not take back a deferred claim; the autoclaim sweep takes it: "
                             "bundle=%s stream_id=%s error=%s", self.bundle_id, deferred.stream_id,
                             type(exc).__name__)
                continue
            if claim is not None:
                claims.append(claim)
        if claims:
            _log.info("[data_bus] Re-running deferred claims now that the application is ready: bundle=%s count=%s",
                      self.bundle_id, len(claims))
        return claims

    async def _keep_claim_owned(self, claim: DataBusClaim) -> None:
        while True:
            await asyncio.sleep(DATA_BUS_CLAIM_KEEP_INTERVAL_SECONDS)
            try:
                kept = await self.stream.keep_claim(claim)
            except asyncio.CancelledError:
                raise
            except Exception:
                _log.warning("[data_bus] Could not keep claim owned: bundle=%s stream_id=%s",
                             self.bundle_id, claim.stream_id, exc_info=True)
                continue
            if not kept:
                _log.warning("[data_bus] Claim no longer owned by this consumer: bundle=%s stream_id=%s consumer=%s",
                             self.bundle_id, claim.stream_id, claim.consumer_name)
                return

    def stop(self) -> None:
        self._stop_event.set()

    async def _process_claim(self, claim: DataBusClaim) -> None:
        if not CAPTURE.config.enabled:
            return await self._process_claim_without_timing(claim)
        # Only the existing typed retry counter is inspected, never payload.
        attempt = (claim.message.trace or {}).get("retry_count", 0)
        try:
            span = CAPTURE.begin(claim.message.message_id, attempt)
        except (Exception, asyncio.CancelledError):
            span = None
        token = CURRENT.set(span)
        try:
            observe(Phase.CLAIM)
            await self._process_claim_without_timing(claim)
        except asyncio.CancelledError:
            observe(Phase.FINISH, Outcome.CANCELLED)
            raise
        except Exception:
            observe(Phase.FINISH, Outcome.FAILED)
            raise
        else:
            observe(Phase.FINISH)
        finally:
            CURRENT.reset(token)

    async def _process_claim_without_timing(self, claim: DataBusClaim) -> None:
        message = claim.message
        try:
            observe(Phase.READINESS_START)
            application_readiness_registry.require_ready(
                tenant=message.tenant,
                project=message.project,
                application_id=message.bundle_id,
            )
        except ApplicationNotReadyError as exc:
            observe(Phase.READINESS_END, Outcome.DEFERRED)
            remembered = False
            if claim.stream_id:
                app = (str(message.tenant), str(message.project), str(message.bundle_id))
                remembered = deferred_claims.record(app, DeferredClaim(
                    stream_key=claim.stream_key,
                    group_name=str(getattr(getattr(self, "stream", None), "group_name", "") or ""),
                    consumer_name=claim.consumer_name,
                    stream_id=claim.stream_id,
                    message_id=message.message_id,
                ))
            _log.info(
                "[data_bus] Deferring claim while application is unavailable: "
                "bundle=%s subject=%s operation=%s message=%s state=%s rerun_on_ready=%s",
                message.bundle_id,
                message.subject,
                _payload_operation(message),
                message.message_id,
                exc.snapshot.state.value,
                remembered,
            )
            return
        observe(Phase.READINESS_END)
        handler_spec = self.handler_specs.get(message.subject)
        if handler_spec is None:
            result = DataBusResult.error_result(
                message,
                code="handler_not_found",
                message_text=f"No Data Bus handler registered for subject {message.subject}",
                status="rejected",
            )
            await self._complete_terminal_result(
                claim,
                result,
                dlq_reason="handler_not_found",
            )
            return
        if getattr(handler_spec, "delivery", "durable") == DATA_BUS_DELIVERY_TRANSIENT:
            # A transient handler runs only from the live channel. A stream entry for it (a property that omits
            # the subject, or a server-side publish) is acknowledged without running it, and nothing more is stored.
            _log.warning("[data_bus] Stream message for a transient handler not run: bundle=%s subject=%s message=%s "
                         "code=transient_handler_on_stream", message.bundle_id, message.subject, message.message_id)
            await self._send_default_reply(message, DataBusResult.error_result(
                message, code="transient_handler_on_stream",
                message_text="This subject is delivered on the transient lane only", status="rejected"))
            await self.stream.ack(claim)
            return
        admits_late = self._admits_late(message, handler_spec)
        if admits_late:
            # The handler admits this message itself, once, when it acts. What needs no Card is refused here.
            rejection, dlq_reason = self._missing_idempotency_key(message, handler_spec)
        else:
            message, rejection, dlq_reason = await self._admit_message(message, handler_spec)
        if message is not claim.message:
            claim = replace(claim, message=message)
        if rejection is not None:
            await self._complete_terminal_result(claim, rejection, dlq_reason=dlq_reason)
            return

        lock = None
        renew_task: asyncio.Task | None = None
        try:
            if handler_spec.ordering == DATA_BUS_ORDERING_SERIAL_PER_PARTITION:
                observe(Phase.LOCK_START)
                partition_key = self._partition_key(handler_spec, message)
                if not partition_key:
                    observe(Phase.LOCK_END, Outcome.REJECTED)
                    result = DataBusResult.error_result(
                        message,
                        code="partition_required",
                        message_text="Data Bus handler requires an object partition",
                        status="rejected",
                    )
                    await self._complete_terminal_result(
                        claim,
                        result,
                        dlq_reason="partition_required",
                    )
                    return
                lock = await self.locker.acquire(partition_key)
                if lock is None:
                    if DATA_BUS_LOCK_RETRY_SLEEP_SECONDS > 0:
                        await asyncio.sleep(DATA_BUS_LOCK_RETRY_SLEEP_SECONDS)
                        lock = await self.locker.acquire(partition_key)
                if lock is None:
                    retry_count = int((message.trace or {}).get("retry_count") or 0)
                    observe(Phase.LOCK_END, Outcome.RETRY)
                    if retry_count >= DATA_BUS_LOCK_MAX_RETRIES:
                        result = DataBusResult.error_result(
                            message,
                            code="partition_lock_busy",
                            message_text="Data Bus partition remained busy after the retry limit",
                            details={"retry_count": retry_count},
                        )
                        await self._complete_terminal_result(
                            claim,
                            result,
                            dlq_reason="partition_lock_busy",
                            dlq_details={"retry_count": retry_count},
                        )
                        return
                    await self.stream.requeue(
                        claim,
                        reason="partition_lock_busy",
                        max_retries=DATA_BUS_LOCK_MAX_RETRIES,
                    )
                    return
                renew_task = asyncio.create_task(
                    renew_lock_until_cancelled(
                        self.locker,
                        lock,
                        interval_seconds=DATA_BUS_LOCK_RENEW_INTERVAL_SECONDS,
                    ),
                    name=f"data-bus-lock-renew:{self.bundle_id}:{message.subject}",
                )
                observe(Phase.LOCK_END)

            try:
                observe(Phase.INVOKE_START)
                if admits_late:
                    result, reply_sent = await self._invoke_handler(claim, handler_spec, admits_late=True)
                else:
                    result, reply_sent = await self._invoke_handler(claim, handler_spec)
            except Exception as exc:
                observe(Phase.INVOKE_END, Outcome.FAILED)
                await self._handle_handler_failure(claim, exc)
                return
            observe(Phase.INVOKE_END)
            await self.stream.write_result(result, stream_id=claim.stream_id,
                                           wait_ms=(message.trace or {}).get("result_wait_ms"))
            if not reply_sent:
                await self._send_default_reply(message, result)
            await self.stream.ack(claim)
        finally:
            if renew_task is not None:
                renew_task.cancel()
                try:
                    await renew_task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    _log.debug("[data_bus] Lock renewal task ended with error", exc_info=True)
            if lock is not None:
                try:
                    await self.locker.release(lock)
                except Exception:
                    _log.debug("[data_bus] Failed to release partition lock: key=%s", lock.key, exc_info=True)

    def _admits_late(self, message: DataBusMessage, handler_spec: DataBusHandlerSpec) -> bool:
        """Whether this handler admits this message itself: its subject is active for that, and the sender has a
        Card to read. A malformed Card binding stays with the worker, which refuses it."""
        if handler_spec.subject not in (getattr(self, "_handler_admitted", None) or ()):
            return False
        try:
            return _delegated_card_context(message.actor) is not None
        except _DelegatedCardDenial:
            return False

    @staticmethod
    def _missing_idempotency_key(
        message: DataBusMessage, handler_spec: DataBusHandlerSpec,
    ) -> tuple[DataBusResult | None, str | None]:
        """The refusal and DLQ reason when the handler requires an idempotency key and the message has none."""
        if handler_spec.idempotency != DATA_BUS_IDEMPOTENCY_REQUIRED or message.idempotency_key:
            return None, None
        return DataBusResult.error_result(
            message,
            code="idempotency_key_required",
            message_text="Data Bus handler requires idempotency_key",
            status="rejected",
        ), "idempotency_key_required"

    async def _admit_message(
        self,
        message: DataBusMessage,
        handler_spec: DataBusHandlerSpec,
        operations: tuple[str, ...] | None = None,
    ) -> tuple[DataBusMessage, DataBusResult | None, str | None]:
        """The actor admission both lanes share: live delegated Card, application operation policy, native target
        authority, application and handler visibility, required idempotency key.

        ``operations`` are the only ones the handler decides on, when it named them. The operation of the handler
        itself is decided here, so it is asked as well.

        Returns the admitted message (its actor projected), or the message as far as it got with the rejection
        result and the DLQ reason the durable lane records.
        """
        if operations is not None and handler_spec.operation_id_explicit:
            operations = tuple(dict.fromkeys((*operations, _own_operation(message, handler_spec))))
        try:
            observe(Phase.AUTHORITY_START)
            current_actor = await _resolve_live_delegated_actor(
                getattr(self, "redis", None),
                tenant=message.tenant,
                project=message.project,
                actor=message.actor,
                operations=operations,
                connection_id=str((message.reply or {}).get("socket_id") or ""),
            )
        except _DelegatedCardDenial as exc:
            observe(Phase.AUTHORITY_END, Outcome.REJECTED)
            result = DataBusResult.error_result(
                message,
                code=exc.code,
                message_text=exc.message,
                details=exc.details,
                status="rejected",
            )
            return message, result, None
        observe(Phase.AUTHORITY_END)
        if current_actor != message.actor:
            message = replace(message, actor=current_actor)
        try:
            application_operations = delegated_application_operation_selection(
                (message.actor or {}).get("identity_authority")
            )
        except ApplicationOperationPolicyError as exc:
            result = DataBusResult.error_result(
                message,
                code="application_operation_policy_invalid",
                message_text="Data Bus application operation policy is invalid",
                details={"reason": exc.reason},
                status="rejected",
            )
            return message, result, None
        if application_operations is not None and handler_spec.operation_id_explicit:
            operation_ref = _own_operation(message, handler_spec)
            if operation_ref not in application_operations:
                result = DataBusResult.error_result(
                    message,
                    code="application_operation_not_granted",
                    message_text="Data Bus application operation is not granted",
                    details={"operation_ref": operation_ref},
                    status="rejected",
                )
                return message, result, None
            try:
                operation_actor = _project_application_operation_actor(
                    message.actor,
                    operation_ref=operation_ref,
                )
            except ApplicationOperationPolicyError as exc:
                result = DataBusResult.error_result(
                    message,
                    code="application_operation_policy_invalid",
                    message_text="Data Bus application operation policy is invalid",
                    details={"reason": exc.reason},
                    status="rejected",
                )
                return message, result, None
            message = replace(message, actor=operation_actor)
        try:
            native_actor = await cast_delegated_platform_actor(
                message.actor, tenant=message.tenant, project=message.project,
            )
        except PlatformAuthorityResolutionError as exc:
            result = DataBusResult.error_result(
                message, code=exc.reason,
                message_text="Native target authority does not admit this Data Bus invocation",
                details={"reason": exc.reason, "status_code": exc.status_code, "retryable": exc.status_code == 503},
                status="error" if exc.status_code == 503 else "rejected",
            )
            return message, result, None
        if native_actor != message.actor:
            message = replace(message, actor=native_actor)
        if not _raw_roles_visible(self.bundle_allowed_roles, message.actor):
            result = DataBusResult.error_result(
                message,
                code="bundle_not_visible",
                message_text="Data Bus bundle is not visible to this actor",
                status="rejected",
            )
            return message, result, None
        if not _handler_visible(handler_spec, message.actor):
            result = DataBusResult.error_result(
                message,
                code="handler_not_visible",
                message_text=f"Data Bus subject is not visible to this actor: {message.subject}",
                status="rejected",
            )
            return message, result, None
        rejection, dlq_reason = self._missing_idempotency_key(message, handler_spec)
        return message, rejection, dlq_reason

    async def _handle_handler_failure(
        self,
        claim: DataBusClaim,
        exc: Exception,
    ) -> None:
        message = claim.message
        retry_count = int((message.trace or {}).get("retry_count") or 0)
        if retry_count < DATA_BUS_MAX_RETRIES:
            _log.warning(
                "[data_bus] Handler failed; requeueing: bundle=%s subject=%s message=%s retry=%s",
                self.bundle_id,
                message.subject,
                message.message_id,
                retry_count + 1,
                exc_info=(type(exc), exc, exc.__traceback__),
            )
            await self.stream.requeue(
                claim,
                reason="handler_error",
                max_retries=DATA_BUS_MAX_RETRIES,
            )
            return
        result = DataBusResult.error_result(
            message,
            code="handler_error",
            message_text=told_to_caller(exc, message.subject),
            details={"stream_id": claim.stream_id, "retry_count": retry_count},
        )
        await self._complete_terminal_result(
            claim,
            result,
            dlq_reason="handler_error",
            dlq_details={"retry_count": retry_count,
                         "error": error_kinds(exc) if is_private(exc) else str(exc)},
        )

    async def _complete_terminal_result(
        self,
        claim: DataBusClaim,
        result: DataBusResult,
        *,
        dlq_reason: str | None = None,
        dlq_details: Mapping[str, Any] | None = None,
    ) -> None:
        message = claim.message
        await self.stream.write_result(result, stream_id=claim.stream_id,
                                       wait_ms=(message.trace or {}).get("result_wait_ms"))
        if dlq_reason:
            details = {"stream_id": claim.stream_id, **dict(dlq_details or {})}
            await self.stream.write_dlq(
                message,
                reason=dlq_reason,
                details=details,
            )
        error_code = ""
        if isinstance(result.error, Mapping):
            error_code = str(result.error.get("code") or "")
        _log.info(
            "[data_bus] Terminal claim result: bundle=%s subject=%s message=%s "
            "status=%s code=%s stream_id=%s",
            message.bundle_id,
            message.subject,
            message.message_id,
            result.status,
            error_code,
            claim.stream_id,
        )
        await self._send_default_reply(message, result)
        await self.stream.ack(claim)

    def _partition_key(self, handler_spec: DataBusHandlerSpec, message: DataBusMessage) -> str | None:
        if handler_spec.partition_by == DATA_BUS_PARTITION_OBJECT_REF:
            object_ref = str(message.object_ref or "").strip()
            if not object_ref:
                return None
            return f"{message.tenant}:{message.project}:{message.bundle_id}:{message.subject}:{object_ref}"
        return f"{message.tenant}:{message.project}:{message.bundle_id}:{message.subject}"

    async def _invoke_handler(
        self, claim: DataBusClaim, handler_spec: DataBusHandlerSpec, *, admits_late: bool = False,
    ) -> tuple[DataBusResult, bool]:
        observe(Phase.PREPARATION_START)
        message = claim.message
        if admits_late:
            # The claim keeps the message as it was queued: a retry starts from it, again without rights.
            message = replace(message, actor=actor_before_admission(message.actor))
        comm_context = _make_comm_context(message)
        pg_pool = None
        try:
            from kdcube_ai_app.apps.chat.ingress.resolvers import get_pg_pool
            pg_pool = await get_pg_pool()
        except Exception:
            _log.debug("[data_bus] pg_pool not available for bundle=%s", self.bundle_id, exc_info=True)

        instance, _ = await get_workflow_instance_async(
            self.bundle_spec,
            self.bundle_config,
            comm_context=comm_context,
            redis=getattr(self.bundle_config, "redis", None),
            pg_pool=pg_pool,
        )
        await _refresh_bundle_props(
            instance=instance,
            tenant=message.tenant,
            project=message.project,
            bundle_id=message.bundle_id,
        )

        fn = getattr(instance, handler_spec.method_name, None)
        if fn is None:
            raise RuntimeError(f"Data Bus handler method not found: {handler_spec.method_name}")

        reply_comm = _make_reply_comm(message=message, relay=self.relay)
        reply = DataBusReply(message=message, comm=reply_comm)
        auth_context = _handler_auth_context(message, stream_id=claim.stream_id)
        ctx = DataBusContext(
            tenant=message.tenant,
            project=message.project,
            bundle_id=message.bundle_id,
            actor=dict(message.actor or {}),
            auth_context=auth_context,
            bundle=instance,
            comm=reply_comm,
            reply=reply,
            stream_id=claim.stream_id,
            consumer_name=claim.consumer_name,
            handler=handler_spec,
        )
        late_admission = None
        if admits_late:
            def apply_actor(actor: dict[str, Any]) -> None:
                # Everything this run holds gets the same rights: the context, the bound auth context (in the task
                # that awaits ctx.admit()) and the one request context the callers below were made with.
                admitted = replace(message, actor=actor)
                fresh_auth_context = _handler_auth_context(admitted, stream_id=claim.stream_id)
                object.__setattr__(ctx, "actor", dict(actor))
                object.__setattr__(ctx, "auth_context", fresh_auth_context)
                AUTH_CONTEXT_CV.set(fresh_auth_context)
                comm_context.user = _make_comm_context(admitted).user
                if reply_comm is not None:
                    reply_comm.user_type = actor.get("user_type")

            async def admit_queued(operations: tuple[str, ...] | None) -> tuple[dict[str, Any] | None, DataBusResult | None]:
                admitted, rejection, _dlq_reason = await self._admit_message(
                    claim.message, handler_spec, operations)
                return dict(admitted.actor or {}), rejection

            late_admission = LateAdmission(sender=dict(message.actor), admit=admit_queued, apply=apply_actor)
            object.__setattr__(ctx, "late_admission", late_admission)
        named_service_caller = make_local_bundle_named_service_caller(
            redis=self.redis,
            pg_pool=pg_pool,
            comm_context=comm_context,
        )
        operation_caller = make_local_bundle_operation_caller(
            redis=self.redis,
            pg_pool=pg_pool,
            comm_context=comm_context,
        )
        operation_stream_caller = make_local_bundle_operation_stream_caller(
            redis=self.redis,
            pg_pool=pg_pool,
            comm_context=comm_context,
        )
        # Asking another app for its tools: as in an HTTP request, only for a message with a sender who is known.
        tool_list_caller = make_local_bundle_tool_list_caller(
            tenant=message.tenant, project=message.project, caller_bundle_id=message.bundle_id,
            redis=self.redis, pg_pool=pg_pool,
        ) if (message.actor or {}).get("user_id") else None
        with (
            bind_auth_context(auth_context),
            bind_current_request_context(
                comm_context,
                comm=reply_comm,
                bundle_id=message.bundle_id,
            ),
            bind_bundle_operation_caller(operation_caller),
            bind_bundle_operation_stream_caller(operation_stream_caller),
            bind_bundle_named_service_caller(named_service_caller),
            bind_bundle_tool_list_caller(tool_list_caller),
            app_errors(handler_spec.errors),
        ):
            observe(Phase.PREPARATION_END)
            observe(Phase.HANDLER_START)
            # The application's own timeout (data_bus.handler_timeout_seconds), else the platform default.
            timeout = float(getattr(self, "handler_timeout_seconds", None) or DATA_BUS_HANDLER_TIMEOUT_SECONDS)
            try:
                if inspect.iscoroutinefunction(fn):
                    result = await asyncio.wait_for(fn(ctx, message), timeout=timeout)
                else:
                    result = await asyncio.wait_for(
                        asyncio.to_thread(fn, ctx, message),
                        timeout=timeout,
                    )
                if inspect.isawaitable(result):
                    result = await asyncio.wait_for(result, timeout=timeout)
            except asyncio.CancelledError:
                observe(Phase.HANDLER_END, Outcome.CANCELLED)
                raise
            except Exception:
                observe(Phase.HANDLER_END, Outcome.FAILED)
                raise
            else:
                observe(Phase.HANDLER_END)
            result = coerce_data_bus_result(result, message)
            if (late_admission is not None and not late_admission.admitted
                    and result.status not in {"rejected", "error"}):
                _log.error("[data_bus] Handler answered %s without admitting its message; refused: bundle=%s "
                           "subject=%s message=%s code=%s", result.status, message.bundle_id, message.subject,
                           message.message_id, HANDLER_NOT_ADMITTED)
                result = DataBusResult.error_result(
                    message, code=HANDLER_NOT_ADMITTED, status="rejected",
                    message_text="The Data Bus handler did not admit this message")
            return result, reply.sent_count > 0

    async def _send_default_reply(self, message: DataBusMessage, result: DataBusResult) -> None:
        if not message.reply:
            observe(Phase.REPLY_END, Outcome.NO_ROUTE, message_id=message.message_id)
            return
        reply_comm = _make_reply_comm(message=message, relay=self.relay)
        reply = DataBusReply(message=message, comm=reply_comm)
        if result.status == "ok":
            await reply.ok(result.data)
        elif result.status == "conflict":
            await reply.conflict(result.data)
        elif result.error:
            await reply.error(
                str(result.error.get("code") or result.status or "error"),
                str(result.error.get("message") or "Data Bus handler failed"),
                result.error.get("details") if isinstance(result.error.get("details"), Mapping) else None,
            )


def _application_handler_timeout(bundle_id: str, props: Mapping[str, Any] | None) -> float | None:
    """The application's data_bus.handler_timeout_seconds property, or None for the platform default."""

    from kdcube_ai_app.infra.plugin.bundle_store import resolve_dot_path

    raw = resolve_dot_path(dict(props or {}), DATA_BUS_HANDLER_TIMEOUT_PROPERTY)
    if raw is None:
        return None
    seconds = application_handler_timeout(raw)
    if seconds is None:
        _log.warning("[data_bus] Ignoring %s=%r for bundle=%s: seconds above 0 and at most a day are accepted; "
                     "the default %ss applies", DATA_BUS_HANDLER_TIMEOUT_PROPERTY, raw, bundle_id,
                     DATA_BUS_HANDLER_TIMEOUT_SECONDS)
    return seconds


class DataBusRuntimeManager:
    def __init__(
        self,
        *,
        redis: Any,
        redis_url: Optional[str],
        tenant: str,
        project: str,
        instance_id: str,
    ) -> None:
        self._redis = redis
        self._redis_url = redis_url
        self._worker_redis = redis
        self._owns_worker_redis = False
        if redis_url:
            try:
                from kdcube_ai_app.infra.redis.client import create_async_redis_client
                self._worker_redis = create_async_redis_client(
                    redis_url,
                    client_name_kind="data_bus",
                )
                self._owns_worker_redis = True
            except Exception:
                _log.warning(
                    "[data_bus] Could not create dedicated worker Redis client; falling back to shared pool",
                    exc_info=True,
                )
                self._worker_redis = redis
        self._tenant = tenant
        self._project = project
        self._instance_id = instance_id
        self._workers: Dict[_DataBusWorkerKey, Tuple[asyncio.Task, str, DataBusBundleWorker]] = {}
        # Each application's last props read that succeeded, used when a later read fails.
        self._last_good_props: Dict[str, Dict[str, Any]] = {}
        # The apps deployed on this service as of the last reconcile, for the retention sweep (retention_sweep.py).
        self._deployed_bundle_ids: set[str] = set()
        self._sweep_task: Optional[asyncio.Task] = None
        _log.info(
            "[data_bus] Manager initialised: tenant=%s project=%s instance=%s",
            tenant,
            project,
            instance_id,
        )

    def stream_refs(self) -> list[dict[str, str]]:
        """The message streams and groups this process consumes, names only, for the metrics exporter."""
        refs = set()
        for _task, _signature, worker in self._workers.values():
            stream = getattr(worker, "stream", None)
            if stream is not None:
                refs.add((str(stream.messages_key), str(stream.group_name)))
        return [{"stream": stream, "group": group} for stream, group in sorted(refs)]

    async def reconcile(self, registry: Any) -> None:
        from kdcube_ai_app.apps.chat.sdk.runtime.bundle_scheduler import _make_headless_config, is_bundle_enabled
        from kdcube_ai_app.infra.plugin.app_readiness import (
            ApplicationNotReadyError,
            application_readiness_registry,
        )
        from kdcube_ai_app.infra.plugin.bundle_store import get_bundle_props

        desired: Dict[_DataBusWorkerKey, Tuple[str, BundleSpec, Any, Dict[str, DataBusHandlerSpec], Tuple[str, ...]]] = {}
        registered = {str(bundle_id) for bundle_id in (getattr(registry, "bundles", None) or {})}
        self._deployed_bundle_ids = set(registered)
        self._start_retention_sweep()
        for bundle_id, entry in (getattr(registry, "bundles", None) or {}).items():
            try:
                application_readiness_registry.require_ready(
                    tenant=self._tenant,
                    project=self._project,
                    application_id=bundle_id,
                )
            except ApplicationNotReadyError:
                _log.info(
                    "[data_bus] Application is not ready; handlers remain inactive: bundle=%s",
                    bundle_id,
                )
                continue
            entry = running_entry(entry, tenant=self._tenant, project=self._project)
            path = entry.path if hasattr(entry, "path") else entry.get("path", "")
            # A pinned app's consumers run its prepared snapshot; when it is not
            # ready they stay inactive with a log line, never on the mounted folder.
            try:
                snapshot_path = pinned_snapshot_path(entry, tenant=self._tenant, project=self._project)
            except Exception as exc:
                _log.warning(
                    "[data_bus] Pinned application source unavailable; handlers remain inactive: "
                    "bundle=%s code=%s reason=%s",
                    bundle_id,
                    getattr(exc, "code", type(exc).__name__),
                    exc,
                )
                continue
            if snapshot_path is not None:
                path = snapshot_path
            module = entry.module if hasattr(entry, "module") else entry.get("module")
            singleton = entry.singleton if hasattr(entry, "singleton") else entry.get("singleton", False)
            if not path:
                continue
            spec = BundleSpec(id=bundle_id, path=path, module=module, singleton=bool(singleton))
            try:
                manifest = load_bundle_manifest(spec, bundle_id=bundle_id)
            except Exception:
                _log.warning("[data_bus] Failed to load manifest for bundle=%s; skipping", bundle_id, exc_info=True)
                continue
            if not manifest.data_bus_handlers:
                continue
            props, props_known = await self._read_props(get_bundle_props, bundle_id)
            if not is_bundle_enabled(props):
                _log.info("[data_bus] Bundle disabled via enabled.bundle: bundle=%s", bundle_id)
                continue
            effective_manifest = apply_bundle_overrides(manifest, dict(props or {}))
            handler_specs = {handler.subject: handler for handler in effective_manifest.data_bus_handlers}
            # A mismatch leaves only the mismatched transient subjects inactive; durable handlers always run.
            active_transient, problems = resolve_transient_declaration(
                handler_specs.values(), props if props_known else None)
            for code, subject in problems:
                _log.warning("[data_bus] Transient subject inactive: bundle=%s subject=%s code=%s",
                             bundle_id, subject, code)
            handler_admitted, problems = resolve_handler_admission(handler_specs.values(), props)
            for code, subject in problems:
                _log.warning("[data_bus] The worker admits this subject: bundle=%s subject=%s code=%s",
                             bundle_id, subject, code)
            if not active_transient and all(
                    getattr(item, "delivery", "durable") == DATA_BUS_DELIVERY_TRANSIENT
                    for item in handler_specs.values()):
                _log.info("[data_bus] No active Data Bus handler; no worker: bundle=%s", bundle_id)
                continue
            bundle_allowed_roles = tuple(effective_manifest.allowed_roles or ())
            signature = "|".join(
                f"{item.subject}:{item.operation_id}:{item.method_name}:{item.partition_by}:{item.ordering}:{item.idempotency}:{','.join(item.user_types)}:{','.join(item.roles)}"
                f":{item.max_concurrency}:{getattr(item, 'delivery', 'durable')}"
                for item in sorted(handler_specs.values(), key=lambda spec_item: spec_item.subject)
            )
            if bundle_allowed_roles:
                signature = f"{signature}|bundle_roles={','.join(bundle_allowed_roles)}"
            # A change in the active transient subjects (a props read recovering, a fixed property) restarts it.
            signature = f"{signature}|transient={','.join(sorted(active_transient))}"
            if handler_admitted:
                signature = f"{signature}|handler_admitted={','.join(sorted(handler_admitted))}"
            handler_timeout = _application_handler_timeout(bundle_id, props)
            # Another version of the app loads from another folder: its worker must be a new one.
            signature = f"{signature}|path={path}"
            if handler_timeout is not None:
                # A changed timeout restarts this application's worker with it.
                signature = f"{signature}|handler_timeout={handler_timeout}"
            bundle_config = _make_headless_config(
                tenant=self._tenant,
                project=self._project,
                bundle_id=bundle_id,
                bundle_spec=spec,
                redis=self._redis,
                props=props,
            )
            if inspect.isawaitable(bundle_config):
                bundle_config = await bundle_config
            desired[_DataBusWorkerKey(bundle_id=bundle_id)] = (
                signature,
                spec,
                bundle_config,
                handler_specs,
                bundle_allowed_roles,
                handler_timeout,
                active_transient,
                handler_admitted,
            )

        for key in list(self._workers.keys()):
            task, old_signature, worker = self._workers[key]
            if key not in desired:
                _log.info("[data_bus] Cancelling removed worker: bundle=%s", key.bundle_id)
                worker.stop()
                task.cancel()
                del self._workers[key]
                if key.bundle_id not in registered:
                    # Removed from the registry: its remembered claims are not re-run here, as with remove_bundle.
                    # A claim cancelled in flight is remembered on the worker's way out, after this cancel, so they
                    # are cleared again once its task has ended. An application that is only not ready (a reload)
                    # keeps them: its next worker takes them back once it is ready.
                    self._forget_removed_claims(key.bundle_id)
                    task.add_done_callback(
                        lambda _task, bundle_id=key.bundle_id: self._forget_removed_claims(bundle_id))
            elif desired[key][0] != old_signature:
                _log.info("[data_bus] Handler signature changed; restarting worker: bundle=%s", key.bundle_id)
                worker.stop()
                task.cancel()
                del self._workers[key]

        for key, (signature, spec, bundle_config, handler_specs, bundle_allowed_roles, handler_timeout,
                  active_transient, handler_admitted) in desired.items():
            if key in self._workers:
                continue
            worker = DataBusBundleWorker(
                redis=self._worker_redis,
                redis_url=self._redis_url,
                tenant=self._tenant,
                project=self._project,
                bundle_id=key.bundle_id,
                bundle_spec=spec,
                bundle_config=bundle_config,
                handler_specs=handler_specs,
                bundle_allowed_roles=bundle_allowed_roles,
                instance_id=self._instance_id,
                handler_timeout_seconds=handler_timeout,
                transient_subjects=active_transient,
                handler_admitted=handler_admitted,
            )
            task = asyncio.create_task(worker.run(), name=f"data-bus:{key.bundle_id}")
            self._workers[key] = (task, signature, worker)
            _log.info("[data_bus] Worker scheduled: bundle=%s subjects=%s", key.bundle_id, sorted(handler_specs.keys()))

    async def _read_props(self, get_bundle_props: Any, bundle_id: str) -> tuple[Dict[str, Any], bool]:
        """The application's props and whether they are known.

        A failed read never stands for empty props: the last good read for this application is used when there is
        one, else the read is retried after each of DATA_BUS_PROPS_RETRY_DELAYS_SECONDS. When every attempt fails
        the props are unknown: the caller runs the durable handlers on ``{}`` (as before) and leaves every
        transient handler inactive until a later reconcile reads them.
        """
        last_good = self.__dict__.setdefault("_last_good_props", {})
        attempts = (0.0,) + tuple(DATA_BUS_PROPS_RETRY_DELAYS_SECONDS)
        for attempt, delay in enumerate(attempts):
            if delay:
                await asyncio.sleep(delay)
            try:
                props = await get_bundle_props(self._redis, tenant=self._tenant, project=self._project,
                                               bundle_id=bundle_id)
            except Exception as exc:
                if bundle_id in last_good:
                    _log.warning("[data_bus] Failed to load props; using the last good read: bundle=%s error=%s",
                                 bundle_id, type(exc).__name__)
                    return dict(last_good[bundle_id]), True
                if attempt == len(attempts) - 1:
                    _log.warning("[data_bus] Failed to load props; durable handlers only, transient handlers "
                                 "inactive: bundle=%s error=%s code=transient_props_unavailable",
                                 bundle_id, type(exc).__name__)
                continue
            props = dict(props or {})
            last_good[bundle_id] = props
            return props, True
        return {}, False

    async def remove_bundle(self, bundle_id: str) -> None:
        """Stop one bundle's Data Bus worker and retain all other workers."""
        normalized_id = str(bundle_id or "").strip()
        # A removed application's deferred claims are not re-run here; they stay pending as before. Cleared again
        # once its worker has stopped, since a claim cancelled in flight is remembered on the way out.
        app_key = (str(self._tenant), str(self._project), normalized_id)
        deferred_claims.clear(app_key)
        removed_tasks: list[asyncio.Task] = []
        for key in list(self._workers):
            if key.bundle_id != normalized_id:
                continue
            task, _signature, worker = self._workers.pop(key)
            worker.stop()
            task.cancel()
            removed_tasks.append(task)
            _log.info("[data_bus] Cancelling worker for removed bundle: bundle=%s", key.bundle_id)
        if removed_tasks:
            await asyncio.gather(*removed_tasks, return_exceptions=True)
        deferred_claims.clear(app_key)

    def _forget_removed_claims(self, bundle_id: str) -> None:
        """Clear a removed application's remembered claims, unless a worker for it runs again meanwhile."""
        if any(key.bundle_id == bundle_id for key in self._workers):
            return
        deferred_claims.clear((str(self._tenant), str(self._project), str(bundle_id)))

    async def _release_remembered_claims(self) -> None:
        """Hand every message this process holds but did not finish back to its group, for the next process.

        Called on shutdown once every worker has stopped: a claim cancelled in flight, or deferred while its
        application was not ready, is then remembered only in this process, which is about to exit, and the next
        process runs under another consumer name. Each is released (its idle time set to the autoclaim threshold)
        only while it is still pending for the consumer that took it, so the next worker of any process takes it
        at once instead of after DATA_BUS_AUTOCLAIM_IDLE_MS. Bounded by DATA_BUS_RELEASE_ON_SHUTDOWN_SECONDS; what is
        not released waits for the sweep, as before.
        """
        remembered = deferred_claims.take_scope(self._tenant, self._project)
        if not remembered:
            return
        streams: dict[str, RedisDataBusStream] = {}
        released = 0

        async def release_all() -> None:
            nonlocal released
            for app, claim in remembered:
                stream = streams.get(app[2])
                if stream is None:
                    stream = streams[app[2]] = RedisDataBusStream(
                        self._worker_redis, tenant=self._tenant, project=self._project, bundle_id=app[2])
                if claim.stream_key != stream.messages_key or claim.group_name != stream.group_name:
                    continue
                try:
                    if await stream.release_own(consumer_name=claim.consumer_name, stream_id=claim.stream_id):
                        released += 1
                except Exception as exc:
                    _log.warning("[data_bus] Could not release a claim on shutdown; the autoclaim sweep takes it: "
                                 "bundle=%s stream_id=%s error=%s", app[2], claim.stream_id, type(exc).__name__)

        try:
            await asyncio.wait_for(release_all(), timeout=DATA_BUS_RELEASE_ON_SHUTDOWN_SECONDS)
        except asyncio.TimeoutError:
            _log.warning("[data_bus] Releasing claims on shutdown took too long; the autoclaim sweep takes the rest: "
                         "released=%s remembered=%s", released, len(remembered))
        _log.info("[data_bus] Released unfinished claims for the next process: released=%s remembered=%s",
                  released, len(remembered))

    def _start_retention_sweep(self) -> None:
        if self._sweep_task is None or self._sweep_task.done():
            self._sweep_task = asyncio.create_task(self._retention_sweep_loop(), name="data-bus-retention-sweep")

    async def _retention_sweep_loop(self) -> None:
        """Every interval, one replica of this tenant and project holds every Data Bus stream to its age rule."""
        from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.retention_sweep import (
            DATA_BUS_SWEEP_INTERVAL_SECONDS,
            next_previous,
            sweep_data_bus_streams,
        )

        previous: Optional[set[str]] = None
        while True:
            deployed = set(self._deployed_bundle_ids)
            try:
                await sweep_data_bus_streams(self._redis, tenant=self._tenant, project=self._project,
                                             deployed_bundle_ids=deployed, previous_deployed_bundle_ids=previous)
                previous = next_previous(previous, deployed)
            except asyncio.CancelledError:
                raise
            except Exception:
                _log.warning("[data_bus.sweep] retention sweep failed; the next interval retries", exc_info=True)
            await asyncio.sleep(DATA_BUS_SWEEP_INTERVAL_SECONDS)

    async def shutdown(self) -> None:
        _log.info("[data_bus] Shutting down %d worker(s)", len(self._workers))
        if self._sweep_task is not None:
            self._sweep_task.cancel()
            await asyncio.gather(self._sweep_task, return_exceptions=True)
            self._sweep_task = None
        for _key, (task, _signature, worker) in list(self._workers.items()):
            worker.stop()
            task.cancel()
        if self._workers:
            await asyncio.gather(*[task for task, _signature, _worker in self._workers.values()], return_exceptions=True)
        self._workers.clear()
        try:
            await self._release_remembered_claims()
        except Exception:
            _log.warning("[data_bus] Releasing claims on shutdown failed; the autoclaim sweep takes them",
                         exc_info=True)
        if self._owns_worker_redis:
            try:
                await self._worker_redis.close()
            except Exception:
                _log.debug("[data_bus] Failed to close dedicated Redis client", exc_info=True)
        _log.info("[data_bus] Shutdown complete")
