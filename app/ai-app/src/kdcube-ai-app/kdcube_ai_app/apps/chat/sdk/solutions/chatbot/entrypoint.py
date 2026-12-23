# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Elena Viter

# chat/sdk/solutions/chatbot/entrypoint.py

from __future__ import annotations

import asyncio
import importlib
import copy
import hashlib
import json
import os
import pathlib
import re
import shlex
import signal
import tempfile
import time
import traceback
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional

from kdcube_ai_app.apps.chat.emitters import (
    ChatCommunicator,
    build_comm_from_comm_context,
    build_relay_from_env,
)
from kdcube_ai_app.apps.chat.sdk.config import get_settings
from kdcube_ai_app.apps.chat.sdk.event_identity import DEFAULT_REACT_AGENT_ID, normalize_agent_id, index_agent_id
from kdcube_ai_app.apps.chat.sdk.infra.economics.policy import EconomicsLimitException
from kdcube_ai_app.apps.chat.sdk.protocol import ExternalEventPayload
from kdcube_ai_app.apps.chat.sdk.runtime.exec_runtime_config import normalize_exec_runtime_config
from kdcube_ai_app.apps.chat.sdk.runtime.local_sidecars import (
    LocalSidecarHandle,
    ensure_local_sidecar as ensure_runtime_local_sidecar,
    get_local_sidecar as get_runtime_local_sidecar,
    stop_local_sidecar as stop_runtime_local_sidecar,
    update_local_sidecar_runtime_metadata as update_runtime_local_sidecar_runtime_metadata,
)
from kdcube_ai_app.apps.chat.sdk.viz.patch_platform_dashboard import patch_dashboard
from kdcube_ai_app.apps.chat.sdk.solutions.chat import (
    DEFAULT_CHAT_WIDGET_ALIAS,
    apply_chat_widget_engine,
    default_chat_widget_config,
)
from kdcube_ai_app.infra.plugin.bundle_loader import (
    api,
    bundle_default_chat,
    on_reactive_event,
    start_bundle_background_task,
    ui_widget,
)
from kdcube_ai_app.infra.service_hub.inventory import (
    APP_STATE_KEYS,
    AgentLogger,
    Config,
    ModelServiceBase,
    _mid,
)
from kdcube_ai_app.tools.serialization import json_safe
from kdcube_ai_app.apps.chat.sdk.solutions.chatbot.turn_reporting import (
    _format_cost_table_markdown,
    _format_cost_summary_compact,
    _format_agent_breakdown_markdown,
)
from kdcube_ai_app.apps.chat.sdk.solutions.chatbot.reactive_lane import (
    finalize_reactive_event_lane,
)
from kdcube_ai_app.apps.chat.sdk.solutions.foreign_runtime.external_events import (
    folded_external_events_message_ids,
)
from kdcube_ai_app.storage.storage import create_storage_backend
from kdcube_ai_app.infra.accounting.calculator import RateCalculator
from kdcube_ai_app.apps.chat.sdk.viz.tsx_transpiler import ClientSideTSXTranspiler
from kdcube_ai_app.infra.service_hub.cache import create_kv_cache_from_env

_REQUEST_LOCAL_UNSET = object()


async def _terminate_ui_build_process(
    proc: asyncio.subprocess.Process,
    *,
    grace_seconds: float = 5.0,
) -> None:
    """Terminate and reap a UI build subprocess and its descendants."""
    if proc.returncode is not None:
        return

    def _signal_process_group(sig: int) -> None:
        try:
            os.killpg(proc.pid, sig)
            return
        except (AttributeError, OSError):
            pass
        try:
            if sig == signal.SIGTERM:
                proc.terminate()
            else:
                proc.kill()
        except OSError:
            pass

    _signal_process_group(signal.SIGTERM)
    try:
        await asyncio.wait_for(proc.wait(), timeout=max(0.1, float(grace_seconds)))
        return
    except asyncio.TimeoutError:
        pass

    _signal_process_group(signal.SIGKILL)
    try:
        await proc.wait()
    except OSError:
        pass


async def _communicate_ui_build_process(
    proc: asyncio.subprocess.Process,
    *,
    timeout_seconds: float,
) -> tuple[bytes, bytes]:
    try:
        return await asyncio.wait_for(
            proc.communicate(),
            timeout=max(0.1, float(timeout_seconds)),
        )
    except asyncio.TimeoutError as exc:
        await _terminate_ui_build_process(proc)
        raise TimeoutError(f"UI build timed out after {int(timeout_seconds)}s") from exc
    except BaseException:
        await _terminate_ui_build_process(proc)
        raise


class BaseEntrypoint:
    """
    Minimal, reusable bundle entrypoint base.
    Intended to be subclassed by bundle-specific workflows.
    """

    BUNDLE_ID = "kdcube.bundle.base"

    # Platform-level defaults for events.record.*.
    # Overridden by assembly.yaml (a:events.record.*) and then by
    # per-bundle bundles.yaml (config.events.record.*).
    _PERSIST_EVENTS_DEFAULT: list[str] = ["accounting.usage", "chat.turn.summary"]
    _PERSIST_EVENTS_ENABLED_DEFAULT: bool = True
    _TELEMETRY_EVENTS_ENABLED_DEFAULT: bool = True
    # Dynamic conversation OBJECTS a turn emits through comm (not economics/stats):
    # citations, progress steps, follow-ups. React carries these in its rich turn
    # log; a framework-neutral turn does not, so we record them full-payload (they
    # carry refs/light metadata, not bytes) and persist them into the events
    # artifact the reload replays — so a reloaded lg-react turn shows the same
    # objects it showed live. Files/answer/user message ride the turn log itself.
    _CONVERSATION_EVENTS_DEFAULT: list[str] = ["chat.citations", "chat.step", "chat.followups"]

    def __init__(
        self,
        config: Config,
        pg_pool: Any = None,
        redis: Any = None,
        comm_context: ExternalEventPayload = None,
        event_filter: Optional[Any] = None,
        ctx_client: Optional[Any] = None,
    ):
        self.config = config
        self.settings = get_settings()
        self.pg_pool = pg_pool
        self.redis = redis
        self._comm_context: Optional[ExternalEventPayload] = comm_context
        self._event_filter = event_filter

        self._comm: Optional[ChatCommunicator] = None
        self._comm_context_cv: ContextVar[object] = ContextVar(
            f"bundle_comm_context_{id(self)}",
            default=_REQUEST_LOCAL_UNSET,
        )
        self._comm_cv: ContextVar[object] = ContextVar(
            f"bundle_comm_{id(self)}",
            default=_REQUEST_LOCAL_UNSET,
        )
        self._conv_idx = None
        self._kb = None
        self._store = None
        self.ctx_client = ctx_client
        self.bundle_props: Dict[str, Any] = {}
        self.bundle_props = dict(self.bundle_props_defaults or {})
        self.kv_cache = create_kv_cache_from_env()

        self.logger = AgentLogger(f"{self.BUNDLE_ID}.Workflow", config.log_level)

        if getattr(self, "ctx_client", None) is None:
            self.ctx_client = None

        self._apply_configuration_overrides()
        self._rebuild_models_service()

    @property
    def comm_context(self) -> Optional[ExternalEventPayload]:
        comm_context_cv = getattr(self, "_comm_context_cv", None)
        if comm_context_cv is not None:
            bound = comm_context_cv.get()
            if bound is not _REQUEST_LOCAL_UNSET:
                return bound
        return getattr(self, "_comm_context", None)

    @comm_context.setter
    def comm_context(self, value: Optional[ExternalEventPayload]) -> None:
        self._comm_context = value

    def rebind_request_context(
        self,
        *,
        comm_context: Optional[ExternalEventPayload] = None,
        pg_pool: Any = None,
        redis: Any = None,
    ) -> None:
        """
        Refresh request-bound state on cached singleton workflows.
        """
        if comm_context is not None:
            self._comm_context_cv.set(comm_context)
            self._comm_cv.set(None)
        if pg_pool is not None:
            self.pg_pool = pg_pool
        if redis is not None:
            self.redis = redis

    def remember_request_context(self) -> Callable[[], None]:
        """
        Return a function that puts this instance's request-bound state back as it is now.

        A shared (singleton) instance is rebound by every call that loads it. A call between two
        apps that comes back to an instance already serving this request uses this, so the outer
        handler finds its own context again.

        With no request bound there is no outer handler, and nothing is put back: unbinding would make
        ``comm_context`` fall back to whoever loaded the instance first, and a stream the call returned
        is read after the call has ended.
        """
        comm_context = self._comm_context_cv.get()
        comm = self._comm_cv.get()
        if comm_context is _REQUEST_LOCAL_UNSET:
            return lambda: None

        def restore() -> None:
            self._comm_context_cv.set(comm_context)
            self._comm_cv.set(comm)

        return restore

    @contextmanager
    def bind_request_context(
        self,
        *,
        comm_context: Optional[ExternalEventPayload] = None,
        comm: Any = _REQUEST_LOCAL_UNSET,
    ):
        """
        Temporarily bind request-scoped state for this entrypoint instance.

        Use this when bundle code intentionally scopes a nested run to a
        different user/conversation/turn. Unlike rebind_request_context(), this
        restores the previous task-local binding when the nested run exits.
        """
        comm_context_token = None
        comm_token = None
        try:
            if comm_context is not None:
                comm_context_token = self._comm_context_cv.set(comm_context)
                comm_token = self._comm_cv.set(None if comm is _REQUEST_LOCAL_UNSET else comm)
            elif comm is not _REQUEST_LOCAL_UNSET:
                comm_token = self._comm_cv.set(comm)
            yield self
        finally:
            if comm_token is not None:
                self._comm_cv.reset(comm_token)
            if comm_context_token is not None:
                self._comm_context_cv.reset(comm_context_token)

    # ---------- Common helpers ----------

    def _apply_configuration_overrides(self) -> None:
        configuration = self._resolve_configuration() or {}

        wf_roles = configuration.get("role_models") or {}
        if wf_roles:
            self.config.set_role_models({**(self.config.role_models or {}), **wf_roles})

        wf_embedding = configuration.get("embedding") or {}
        if wf_embedding:
            self.config.set_embedding(wf_embedding)

    def _rebuild_models_service(self) -> None:
        self.models_service = ModelServiceBase(self.config)

    @property
    def bundle_props_defaults(self) -> Dict[str, Any]:
        """
        Bundle-defined configuration defaults (without external overrides).
        """
        return self._configuration_without_overrides()

    def _configuration_without_overrides(self) -> Dict[str, Any]:
        prev_props = getattr(self, "bundle_props", None)
        try:
            self.bundle_props = {}
            config = self._resolve_configuration()
            return dict(config or {}) if isinstance(config, dict) else {}
        finally:
            if prev_props is None:
                try:
                    del self.bundle_props
                except AttributeError:
                    pass
            else:
                self.bundle_props = prev_props

    def _resolve_configuration(self) -> Any:
        """
        Resolve configuration defined as a @property or legacy method.
        Some bundles still implement configuration() as a method without @property.
        """
        config_attr = getattr(self, "configuration", None)
        if callable(config_attr):
            try:
                return config_attr()
            except TypeError:
                # In case a @property-like object is callable but expects no args
                return config_attr
        return config_attr

    def runtime_identity(self) -> Dict[str, str]:
        """
        Return request-bound runtime identity in the compact form used by SDK
        subsystems that need tenant/project/user-scoped storage.

        Prefer this over bundle-local helpers. The values come from the current
        request context when available, merged over the runtime ContextVar
        binding used by tools, jobs, and Data Bus handlers.
        """
        try:
            from kdcube_ai_app.apps.chat.sdk.runtime.comm_ctx import get_current_user_identity

            identity = dict(get_current_user_identity() or {})
        except Exception:
            identity = {}

        actor = getattr(self.comm_context, "actor", None)
        user_ctx = getattr(self.comm_context, "user", None)
        tenant = getattr(actor, "tenant_id", None) if actor is not None else None
        project = getattr(actor, "project_id", None) if actor is not None else None
        user_id = getattr(user_ctx, "user_id", None) if user_ctx is not None else None
        fingerprint = getattr(user_ctx, "fingerprint", None) if user_ctx is not None else None

        return {
            "tenant": str(tenant or identity.get("tenant_id") or identity.get("tenant") or "").strip(),
            "project": str(project or identity.get("project_id") or identity.get("project") or "").strip(),
            "user": str(user_id or identity.get("user_id") or "").strip(),
            "fingerprint": str(fingerprint or identity.get("fingerprint") or "").strip(),
        }

    def _react_event_sources(self) -> Any:
        """Return connected event-source policies/readers for ReAct helpers.

        Bundle assemblies that mount SDK components such as memory or canvas
        should override this and return an EventSourceSubsystem composed from
        those component modules. The base fallback intentionally stays empty so
        the shared preview operation still works for plain chat bundles.
        """

        return None

    def _react_debug_dir(self) -> Optional[Path]:
        storage_path = str(getattr(self.settings, "STORAGE_PATH", "") or "").strip()
        if not storage_path:
            return None
        return Path(storage_path) / "react-debug"

    def _react_preview_user_id(self, payload: Mapping[str, Any]) -> str:
        resolver = getattr(self, "_resolve_user_id", None)
        if callable(resolver):
            try:
                resolved = resolver(payload)
                if resolved:
                    return str(resolved)
            except Exception:
                pass
        ident = self.runtime_identity()
        return str(
            payload.get("user_id")
            or ident.get("user")
            or ident.get("fingerprint")
            or "anonymous"
        ).strip() or "anonymous"

    @api(method="POST", alias="react_context_preview", route="operations", user_types=())
    async def react_context_preview(self, data: Optional[Dict[str, Any]] = None, **kwargs: Any) -> Dict[str, Any]:
        """Render proposed `external_events[]` through ReAct event policies only.

        This powers the reusable chat widget dry-run context preview. It does
        not write conversation state and does not call the model.
        """

        payload: Dict[str, Any] = {}
        if isinstance(data, Mapping):
            nested = data.get("data")
            if isinstance(nested, Mapping):
                payload.update({str(k): v for k, v in nested.items()})
            else:
                payload.update({str(k): v for k, v in data.items()})
        for key, value in kwargs.items():
            if key not in {"request", "alias", "route", "endpoint_alias"} and value is not None:
                payload[key] = value
        try:
            from kdcube_ai_app.apps.chat.sdk.solutions.react.events import (
                render_external_events_preview_payload,
            )

            result = await render_external_events_preview_payload(
                payload,
                event_sources=self._react_event_sources(),
                runtime_identity=self.runtime_identity(),
                user_id=self._react_preview_user_id(payload),
                bundle_id=getattr(getattr(self, "config", None), "ai_bundle_spec", None).id
                if getattr(getattr(self, "config", None), "ai_bundle_spec", None) is not None
                else "",
                debug_dir=self._react_debug_dir(),
            )
            if not result.get("ok"):
                try:
                    self.logger.log(
                        f"[react_context_preview] failed: {result.get('error') or result.get('message')}",
                        "WARNING",
                    )
                except Exception:
                    pass
            return result
        except Exception as exc:
            try:
                self.logger.log(f"[react_context_preview] failed: {traceback.format_exc()}", "ERROR")
            except Exception:
                pass
            return {"ok": False, "error": str(exc), "status": 500}

    # -- per-user agent capability selection ----------------------------------
    # The descriptor Control Card is the live ceiling. An Agent Card supplies
    # starting defaults; each conversation stores its own selection anywhere
    # inside Control. PostgreSQL separately keeps model/prompt preferences and
    # conversation capability provenance.

    @staticmethod
    def _agent_selection_payload(data: Optional[Dict[str, Any]], kwargs: Dict[str, Any]) -> Dict[str, Any]:
        payload: Dict[str, Any] = {}
        if isinstance(data, Mapping):
            nested = data.get("data")
            source = nested if isinstance(nested, Mapping) else data
            payload.update({str(k): v for k, v in source.items()})
        for key, value in kwargs.items():
            if key not in {"request", "alias", "route", "endpoint_alias"} and value is not None:
                payload[key] = value
        return payload

    def _agent_selection_agent_id(self, payload: Mapping[str, Any]) -> str:
        agent_id = str(payload.get("agent") or payload.get("agent_id") or "").strip()
        if agent_id:
            return agent_id
        default_agent = self.bundle_prop("surfaces.as_consumer.default_agent", "")
        return str(default_agent or "").strip() or "main"

    def _agent_selection_identity(self) -> Dict[str, str]:
        identity = self.runtime_identity()
        bundle_id = str(getattr(getattr(self.config, "ai_bundle_spec", None), "id", "") or "")
        return {
            "tenant": identity.get("tenant") or self.settings.TENANT,
            "project": identity.get("project") or self.settings.PROJECT,
            "user_id": identity.get("user") or identity.get("fingerprint") or "anonymous",
            "bundle_id": bundle_id,
        }

    async def _register_conversation_for_capabilities(
        self, identity: Mapping[str, str], conversation_id: str,
    ) -> None:
        """Register the conversation before Connection Hub is asked to seed its slice.

        A pick can precede the first message; the Hub verifies the conversation
        (owner, application) in KDCube's registry once, when the slice is first
        seeded. An id this user already has in another application is refused.
        """
        from kdcube_ai_app.apps.chat.sdk.runtime.agent_capability_control import (
            AgentCapabilityControlUnavailable,
            conversation_deletion_gate,
        )

        # A conversation being deleted is never registered again: its state row
        # would outlive the deletion.
        refused, _epoch = await conversation_deletion_gate(
            self, user_id=str(identity.get("user_id") or ""), conversation_id=conversation_id)
        if refused is not None:
            raise AgentCapabilityControlUnavailable(
                refused["error"], retryable=bool(refused.get("retryable")),
                status=503 if refused.get("retryable") else 409)
        client = await self.get_ctx_client()
        if client is None:
            raise AgentCapabilityControlUnavailable("conversation_registry_unavailable", retryable=True, status=503)
        try:
            row = await client.register_conversation(
                tenant=str(identity.get("tenant") or ""),
                project=str(identity.get("project") or ""),
                user_id=str(identity.get("user_id") or ""),
                conversation_id=conversation_id,
                bundle_id=str(identity.get("bundle_id") or ""),
            )
        except Exception:
            raise AgentCapabilityControlUnavailable(
                "conversation_registry_unavailable", retryable=True, status=503,
            ) from None
        if not row:
            raise AgentCapabilityControlUnavailable("conversation_registry_unavailable", retryable=True, status=503)
        if str(row.get("bundle_id") or "") != str(identity.get("bundle_id") or ""):
            raise AgentCapabilityControlUnavailable(
                "conversation_application_mismatch", retryable=False, status=409,
            )

    def _agent_selection_store(self, identity: Mapping[str, str]):
        from kdcube_ai_app.apps.chat.sdk.solutions.user_settings import UserAgentSelectionStore

        if self.pg_pool is None:
            raise RuntimeError("agent selection requires pg_pool")
        return UserAgentSelectionStore(
            pg_pool=self.pg_pool,
            tenant=str(identity.get("tenant") or "default"),
            project=str(identity.get("project") or "default"),
        )

    def _agent_capability_selection_store(self, identity: Mapping[str, str]):
        from kdcube_ai_app.apps.chat.sdk.solutions.user_settings import (
            ConversationCapabilitySelectionStore,
        )

        if self.pg_pool is None:
            raise RuntimeError("conversation capability selection requires pg_pool")
        return ConversationCapabilitySelectionStore(
            pg_pool=self.pg_pool,
            tenant=str(identity.get("tenant") or "default"),
            project=str(identity.get("project") or "default"),
        )

    async def _stored_conversation_capability_disabled(
        self,
        *,
        identity: Mapping[str, str],
        catalog: Mapping[str, Any],
        agent_id: str,
        conversation_id: str,
    ) -> Dict[str, Any]:
        """Read an existing conversation narrowing without materializing it."""

        conversation = str(conversation_id or "").strip()
        if self.pg_pool is None or not conversation:
            return {}
        stored = await self._agent_capability_selection_store(identity).read_selection(
            user_id=str(identity.get("user_id") or ""),
            bundle_id=str(identity.get("bundle_id") or ""),
            agent_id=agent_id,
            conversation_id=conversation,
        )
        projection = (stored or {}).get("projection")
        if not isinstance(projection, Mapping):
            return {}
        from kdcube_ai_app.apps.chat.sdk.runtime.agent_capability_control import (
            disabled_from_projection,
        )

        return disabled_from_projection(catalog, projection)

    def _agent_capabilities_catalog(self, agent_id: str) -> Dict[str, Any]:
        from kdcube_ai_app.apps.chat.sdk.runtime.agent_inventory import agent_capabilities_catalog

        return agent_capabilities_catalog(
            self.bundle_props,
            agent_id,
            bundle_root=self._bundle_root(),
        )

    async def _agent_capabilities_catalog_enriched(
        self,
        agent_id: str,
        *,
        conversation_id: str = "",
    ) -> Dict[str, Any]:
        """The catalog plus best-effort per-tool MCP listings.

        Wildcard MCP servers get `tool_entries` from the runtime MCP
        subsystem's cached listing (short timeout; a failure keeps the
        server-level toggle only)."""
        from kdcube_ai_app.apps.chat.sdk.runtime.agent_inventory import enrich_catalog_mcp_tools

        catalog = self._agent_capabilities_catalog(agent_id)
        bundle_id = str(getattr(getattr(self.config, "ai_bundle_spec", None), "id", "") or "")
        try:
            timeout = float(self.bundle_prop("agents.capabilities.mcp_listing_timeout_seconds", 2.5) or 2.5)
        except Exception:
            timeout = 2.5
        catalog = await enrich_catalog_mcp_tools(
            catalog,
            self.bundle_props,
            bundle_id=bundle_id,
            timeout_seconds=timeout,
        )
        catalog = await self._attach_resident_resource_catalog(
            catalog,
            agent_id,
            conversation_id=conversation_id,
        )
        catalog = await self._attach_named_service_realms(catalog)
        catalog = await self._attach_claim_coverage(
            catalog,
            agent_id,
            conversation_id=conversation_id,
        )
        catalog = await self._attach_conversation_targets(catalog, agent_id)
        return await self._attach_delegated_mcp_consent(catalog, agent_id)

    async def _attach_conversation_targets(self, catalog: Dict[str, Any], agent_id: str) -> Dict[str, Any]:
        """Show the descriptor's target catalog; the live Card supplies selection."""
        if not any(row.get("namespace") == "conv" for row in catalog.get("named_services") or []):
            catalog["conversation_targets"] = []
            return catalog
        from connection_hub.delegated_credentials.application_resources import (
            application_resource,
        )

        identity = self._agent_selection_identity()
        tenant = str(identity.get("tenant") or "").strip()
        project = str(identity.get("project") or "").strip()
        own = self._named_services_bundle_id()
        rows: dict[str, dict[str, Any]] = {}
        for raw in catalog.get("conversation_targets") or []:
            if not isinstance(raw, Mapping):
                continue
            row = dict(raw)
            bundle_id = str(row.get("bundle_id") or "").strip()
            resource = str(row.get("resource") or "").strip()
            if not resource and bundle_id:
                resource = application_resource(
                    tenant=tenant,
                    project=project,
                    application=bundle_id,
                    agent="*",
                )
            if not resource:
                continue
            row["resource"] = resource
            rows[resource] = row
        if own:
            own_resource = application_resource(
                tenant=tenant,
                project=project,
                application=own,
                agent="*",
            )
            rows.setdefault(
                own_resource,
                {"bundle_id": own, "resource": own_resource},
            )
        catalog["conversation_targets"] = [rows[key] for key in sorted(rows)]
        return catalog

    RESIDENT_RESOURCE_CATALOG_BUDGET_SECONDS = 3.0

    async def _attach_resident_resource_catalog(
        self,
        catalog: Dict[str, Any],
        agent_id: str,
        *,
        conversation_id: str = "",
    ) -> Dict[str, Any]:
        """Attach current effective resources when the host supplies a loader."""

        loader = getattr(self, "resident_resource_facts_loader", None)
        fallback_catalog = copy.deepcopy(dict(catalog))
        rows = fallback_catalog.get("mcp")
        if isinstance(rows, list):
            fallback_catalog["mcp"] = [
                row
                for row in rows
                if not (
                    isinstance(row, Mapping)
                    and str(row.get("authority_source") or "").strip()
                    == "delegated_card"
                )
            ]
        try:
            from kdcube_ai_app.apps.chat.sdk.runtime.resident_resources import (
                attach_effective_resource_catalog,
                delegated_mcp_bindings_from_catalog,
                resident_agent_ceiling_from_bundle_props,
                resolve_current_resident_runtime_projection,
            )

            declared, _delegated_servers, _delegated_aliases = (
                delegated_mcp_bindings_from_catalog(catalog)
            )
            if (
                loader is None
                and not declared
                and not catalog.get("delegated_resource_families")
            ):
                return catalog
            identity = self._agent_selection_identity()
            grantor_subject = str(identity.get("user_id") or "").strip()
            application = str(identity.get("bundle_id") or "").strip()
            if not grantor_subject or not application:
                return fallback_catalog
            disabled = await self._stored_conversation_capability_disabled(
                identity=identity,
                catalog=catalog,
                agent_id=agent_id,
                conversation_id=conversation_id,
            )
            ceiling = resident_agent_ceiling_from_bundle_props(
                self.bundle_props,
                tenant=str(identity.get("tenant") or ""),
                project=str(identity.get("project") or ""),
                application=application,
                agent_id=agent_id,
                declared_resource_ids=declared,
            )
            if loader is None:
                if not ceiling.resource_families and not ceiling.declared_resource_ids:
                    return fallback_catalog
                from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.resident_gateway import (
                    build_resident_gateway_runtime_ports,
                )

                loader = build_resident_gateway_runtime_ports(
                    self,
                    tenant=ceiling.tenant,
                    project=ceiling.project,
                    application=ceiling.application,
                    agent_id=ceiling.agent_id,
                ).facts_loader
            resolved = await asyncio.wait_for(
                resolve_current_resident_runtime_projection(
                    loader=loader,
                    ceiling=ceiling,
                    grantor_subject=grantor_subject,
                    disabled_selection=disabled,
                ),
                timeout=self.RESIDENT_RESOURCE_CATALOG_BUDGET_SECONDS,
            )
            out = attach_effective_resource_catalog(catalog, resolved.inventory)
            out["resource_offers_by_access_id"] = {
                access_id: [item.to_dict() for item in resources]
                for access_id, resources in (
                    resolved.requestable_resources_by_access_id.items()
                )
            }
            out["resource_discovery_by_access_id"] = dict(
                resolved.requestable_discovery_by_access_id
            )
            return out
        except asyncio.TimeoutError:
            self.logger.log(
                "[agent_capabilities] resident resource resolution exceeded "
                f"{self.RESIDENT_RESOURCE_CATALOG_BUDGET_SECONDS}s; "
                "delegated resource rows stay unavailable",
                "WARNING",
            )
        except Exception:
            self.logger.log(
                "[agent_capabilities] resident resource resolution unavailable; "
                "delegated resource rows stay unavailable",
                "WARNING",
            )
        return fallback_catalog

    # Realm resolution rides the same fail-open discipline as coverage: the
    # menu renders with plain namespace rows on any miss.
    NAMED_SERVICE_REALM_BUDGET_SECONDS = 2.5

    async def _attach_named_service_realms(self, catalog: Dict[str, Any]) -> Dict[str, Any]:
        """What's INSIDE each configured namespace, for the picker UI.

        Per namespace: the realm's label/description, its named actions, the
        allowed operations with one-line descriptions, and the underlying
        provider claim requirements — sourced from the realm's discovery spec
        (the same declaration its claim resolution uses), scoped to the
        operations this agent's configuration allows."""
        try:
            from kdcube_ai_app.apps.chat.sdk.runtime.agent_inventory import (
                enrich_catalog_named_service_realms,
            )

            actor = getattr(self.comm_context, "actor", None)
            tenant = str(
                getattr(actor, "tenant_id", "")
                or getattr(getattr(self, "settings", None), "TENANT", "")
                or ""
            ).strip()
            project = str(
                getattr(actor, "project_id", "")
                or getattr(getattr(self, "settings", None), "PROJECT", "")
                or ""
            ).strip()
            return await asyncio.wait_for(
                enrich_catalog_named_service_realms(catalog, tenant=tenant, project=project),
                timeout=self.NAMED_SERVICE_REALM_BUDGET_SECONDS,
            )
        except asyncio.TimeoutError:
            self.logger.log(
                "[agent_capabilities] named-service realm resolution exceeded "
                f"{self.NAMED_SERVICE_REALM_BUDGET_SECONDS}s — namespace rows render plain",
                "WARNING",
            )
        except Exception:
            self.logger.log("[agent_capabilities] named-service realm resolution failed (fail-open)", "WARNING")
        return catalog

    # The menu inventory must render even when coverage cannot: the whole
    # decoration runs under this budget, rows simply omit consent state on a
    # miss (fail-open, warning logged).
    CLAIM_COVERAGE_BUDGET_SECONDS = 2.5

    async def _attach_claim_coverage(
        self,
        catalog: Dict[str, Any],
        agent_id: str,
        *,
        conversation_id: str = "",
    ) -> Dict[str, Any]:
        """Per-entry connected-account consent state for the picker UI.

        READ-ONLY (a menu render asks nothing): the tool descriptors' declared
        claims against the caller's connected accounts. Dotted policies land on
        the group's tool rows, bare-alias policies on the group header, and
        named-service policies on their namespace rows. Fail-open: any error
        keeps the catalog untouched."""
        try:
            from kdcube_ai_app.apps.chat.sdk.runtime.tool_config import (
                agent_tool_config_from_bundle_props,
            )
            from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_to_kdcube.consent_demand import (
                claim_coverage_for_policies,
            )
            from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.connection_edges import (
                connection_hub_bundle_id_from_entrypoint,
            )

            identity = self._agent_selection_identity()
            user_id = str(identity.get("user_id") or "").strip()
            policies = list(agent_tool_config_from_bundle_props(
                self.bundle_props, agent_id, bundle_root=self._bundle_root(),
            ).tool_claim_policies)
            # Realm-backed namespaces keep their claim requirements inside the
            # realm provider; the resolved realm view supplies them, so the
            # namespace rows get exactly the same coverage treatment as
            # dedicated tools. Effective claims recompute over the user's
            # NARROWED set — a denied operation/action drops the claims only
            # it carried, so consent never asks for what the user turned off.
            from kdcube_ai_app.apps.chat.sdk.runtime.agent_inventory import (
                namespace_claim_policies,
            )
            from connection_hub.delegated_to_kdcube.models import (
                ToolClaimPolicy,
            )

            disabled_selection: Dict[str, Any] = {}
            try:
                disabled_selection = await self._stored_conversation_capability_disabled(
                    identity=identity,
                    catalog=catalog,
                    agent_id=agent_id,
                    conversation_id=conversation_id,
                )
            except Exception:
                disabled_selection = {}
            for policy_cfg in namespace_claim_policies(catalog, disabled_selection):
                policies.append(ToolClaimPolicy.from_config(
                    str(policy_cfg.get("tool_name") or ""),
                    {"connected_accounts": policy_cfg.get("connected_accounts") or []},
                ))
            if not user_id or not policies:
                return catalog
            try:
                coverage = await asyncio.wait_for(
                    claim_coverage_for_policies(
                        user_id=user_id,
                        policies=policies,
                        connection_hub_bundle_id=connection_hub_bundle_id_from_entrypoint(self),
                    ),
                    timeout=self.CLAIM_COVERAGE_BUDGET_SECONDS,
                )
            except asyncio.TimeoutError:
                self.logger.log(
                    "[agent_capabilities] claim coverage exceeded "
                    f"{self.CLAIM_COVERAGE_BUDGET_SECONDS}s — menu renders without consent state",
                    "WARNING",
                )
                return catalog
            if not coverage:
                return catalog
            for group in catalog.get("tools") or []:
                alias = str(group.get("alias") or "")
                group_state = coverage.get(alias)
                if group_state:
                    group["consent"] = group_state
                for tool in group.get("tools") or []:
                    state = coverage.get(f"{alias}.{tool.get('name')}")
                    if state:
                        tool["consent"] = state
            for entry in catalog.get("named_services") or []:
                state = coverage.get(str(entry.get("alias") or "")) or coverage.get(
                    str(entry.get("namespace") or "")
                )
                if state:
                    entry["consent"] = state
        except Exception:
            self.logger.log("[agent_capabilities] claim coverage failed (fail-open)", "WARNING")
        return catalog

    # Same fail-open discipline as claim coverage: a delegated MCP row renders
    # as a plain toggle when the grant registry cannot be read in budget.
    DELEGATED_MCP_CONSENT_BUDGET_SECONDS = 2.5

    async def _attach_delegated_mcp_consent(self, catalog: Dict[str, Any], agent_id: str) -> Dict[str, Any]:
        """Per-entry PER-AGENT consent state for delegated MCP rows.

        A `delegated: true` MCP connection calls the KDCube surface as the
        signed-in user under a grant keyed to THIS agent's delegated-client
        identity. READ-ONLY probe of that grant record (no token leaves this
        process): `covered` when the grant exists, otherwise the claims are
        `unmet` and the row opens THIS hosted agent's Card review. The catalog
        never offers a separate resource-only grant for a hosted agent.
        Fail-open: any miss keeps the catalog untouched."""
        entries = [
            entry for entry in (catalog.get("mcp") or [])
            if isinstance(entry, dict) and entry.get("delegated") and entry.get("resource")
        ]
        if not entries:
            return catalog
        try:
            from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_mcp import (
                delegated_client_id_for_agent,
            )
            from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.automation_access import (
                read_agent_grant_record,
            )

            identity = self._agent_selection_identity()
            user_id = str(identity.get("user_id") or "").strip()
            redis = getattr(self, "redis", None)
            if not user_id or redis is None:
                return catalog
            actor = getattr(self.comm_context, "actor", None)
            tenant = str(
                getattr(actor, "tenant_id", "")
                or getattr(getattr(self, "settings", None), "TENANT", "")
                or ""
            ).strip()
            project = str(
                getattr(actor, "project_id", "")
                or getattr(getattr(self, "settings", None), "PROJECT", "")
                or ""
            ).strip()
            client_id = delegated_client_id_for_agent(self._named_services_bundle_id(), agent_id)

            async def _decorate() -> None:
                for entry in entries:
                    resource = str(entry.get("resource") or "")
                    claims = [str(c) for c in (entry.get("claims") or []) if str(c).strip()]
                    record = await read_agent_grant_record(
                        redis,
                        tenant=tenant,
                        project=project,
                        grantor_subject=user_id,
                        client_id=client_id,
                        resources=[resource],
                    )
                    covered = record is not None
                    entry["consent"] = {
                        "kind": "delegated_agent_grant",
                        "claims": claims,
                        "unmet": [] if covered else claims,
                        "covered": covered,
                        "resource": resource,
                        "agent_client_id": client_id,
                        "agent_card_consent": True,
                    }

            await asyncio.wait_for(_decorate(), timeout=self.DELEGATED_MCP_CONSENT_BUDGET_SECONDS)
        except asyncio.TimeoutError:
            self.logger.log(
                "[agent_capabilities] delegated MCP consent probe exceeded "
                f"{self.DELEGATED_MCP_CONSENT_BUDGET_SECONDS}s — rows render plain",
                "WARNING",
            )
        except Exception:
            self.logger.log("[agent_capabilities] delegated MCP consent probe failed (fail-open)", "WARNING")
        return catalog

    @api(method="POST", alias="agent_capabilities", route="operations", user_types=("registered", "paid", "privileged"))
    async def agent_capabilities(self, data: Optional[Dict[str, Any]] = None, **kwargs: Any) -> Dict[str, Any]:
        """The pickable inventory of one agent + the caller's current selection.

        Body: ``{"data": {"agent": "main", "conversation_id": "..."}}``
        (agent optional; defaults to the configured
        ``surfaces.as_consumer.default_agent``). With a conversation id, the
        response resolves and materializes that conversation's selection.
        """
        payload = self._agent_selection_payload(data, kwargs)
        agent_id = self._agent_selection_agent_id(payload)
        conversation_id = str(payload.get("conversation_id") or "").strip()
        caller_surface = str(payload.get("caller_surface") or "").strip()[:80] or "unspecified"
        expected_scope_by_surface = {
            "capabilities_widget": "agent_base",
            "chat_composer": "conversation",
        }
        expected_scope_kind = expected_scope_by_surface.get(caller_surface)

        def _log_request_scope(
            scope: Mapping[str, Any],
            *,
            outcome: str,
        ) -> None:
            self.logger.log(
                "[agent_capabilities] request_scope "
                + json.dumps(
                    {
                        "caller_surface": caller_surface,
                        "capabilities_editable": bool(
                            scope.get("capabilities_editable")
                        ),
                        "conversation_id": conversation_id or None,
                        "expected_capabilities_editable": (
                            True if expected_scope_kind is not None else None
                        ),
                        "expected_scope_kind": expected_scope_kind,
                        "outcome": outcome,
                        "scope_kind": str(scope.get("kind") or "unavailable"),
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                ),
                "INFO",
            )

        started_at = time.monotonic()
        try:
            descriptor_catalog_loader = getattr(
                self, "_agent_capabilities_catalog", None
            )
            descriptor_catalog = (
                descriptor_catalog_loader(agent_id)
                if callable(descriptor_catalog_loader)
                else None
            )
            catalog = await self._agent_capabilities_catalog_enriched(
                agent_id,
                conversation_id=conversation_id,
            )
            if descriptor_catalog is None:
                descriptor_catalog = catalog
        except Exception as exc:
            self.logger.log(f"[agent_capabilities] catalog failed: {traceback.format_exc()}", "ERROR")
            _log_request_scope({}, outcome="catalog_failed")
            return {"ok": False, "error": str(exc), "status": 500}
        self.logger.log(
            f"[agent_capabilities] catalog+coverage in {int((time.monotonic() - started_at) * 1000)}ms agent={agent_id}",
            "INFO",
        )
        selection: Dict[str, Any] = {"schema_version": 1, "disabled": {}}
        initial_disabled: Optional[Dict[str, Any]] = None
        identity = self._agent_selection_identity()
        try:
            if self.pg_pool is not None and identity.get("bundle_id"):
                store = self._agent_selection_store(identity)
                initial_disabled = await store.get_legacy_capability_seed(
                    user_id=identity["user_id"],
                    bundle_id=identity["bundle_id"],
                    agent_id=agent_id,
                )
                selection = await store.get_selection(
                    user_id=identity["user_id"],
                    bundle_id=identity["bundle_id"],
                    agent_id=agent_id,
                    conversation_id=conversation_id,
                    materialize=bool(conversation_id),
                )
        except Exception:
            self.logger.log(
                "[agent_capabilities] preference read failed; capability authority still resolves",
                "WARNING",
            )
        capability_control: Dict[str, Any] = {}
        try:
            from kdcube_ai_app.apps.chat.sdk.runtime.agent_capability_control import (
                agent_card_revision,
                annotate_capability_states,
                capability_preferences_from_projection,
                conversation_capability_projections,
                deny_all_capabilities,
                disabled_from_projection,
                missing_control_capabilities,
                sync_agent_capability_projection,
            )

            capability_control = await sync_agent_capability_projection(
                self,
                catalog=descriptor_catalog,
                agent_id=agent_id,
                initial_disabled=initial_disabled,
            )
            catalog = annotate_capability_states(
                catalog,
                capability_control.get("states"),
                capability_control.get("card_uncovered"),
            )
            catalog["missing_capabilities"] = missing_control_capabilities(
                capability_control
            )
            if capability_control.get("card_uncovered"):
                # The Agent Card the picker opens a consent for (rows marked needs_card_approval).
                from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_mcp import (
                    delegated_client_id_for_agent,
                )

                catalog["agent_card_client_id"] = delegated_client_id_for_agent(
                    str(identity.get("bundle_id") or ""), agent_id
                )
            card_projection = capability_control["projection"]
            card_revision = agent_card_revision(capability_control)
            card_disabled = disabled_from_projection(catalog, card_projection)
            conversation_selection: Optional[Dict[str, Any]] = None
            capability_source = "connection_hub_card"
            capability_scope = {
                "kind": "agent_base",
                "conversation_id": "",
                "capabilities_editable": True,
                "agent_card_revision": card_revision,
            }
            if conversation_id:
                capability_scope = {
                    "kind": "conversation",
                    "conversation_id": conversation_id,
                    "capabilities_editable": self.pg_pool is not None,
                }
                try:
                    if self.pg_pool is None:
                        raise RuntimeError(
                            "conversation capability selection requires pg_pool"
                        )
                    conversation_selection = await self._agent_capability_selection_store(
                        identity
                    ).get_selection(
                        user_id=identity["user_id"],
                        bundle_id=identity["bundle_id"],
                        agent_id=agent_id,
                        conversation_id=conversation_id,
                        base_projection=card_projection,
                        base_card_revision=card_revision,
                        materialize=True,
                    )
                    capability_scope["agent_card_revision"] = max(
                        0,
                        int(conversation_selection.get("base_card_revision") or 0),
                    )
                    capability_source = "conversation"
                except Exception as exc:
                    denied = deny_all_capabilities(
                        catalog=catalog,
                        tenant=str(identity.get("tenant") or ""),
                        project=str(identity.get("project") or ""),
                        application=str(identity.get("bundle_id") or ""),
                        agent_id=agent_id,
                    )
                    selection = {
                        **selection,
                        "disabled": denied,
                        "conversation_base_disabled": denied,
                        "agent_base_disabled": card_disabled,
                        "scope": {
                            **capability_scope,
                            "capabilities_editable": False,
                        },
                        "capability_source": "conversation_selection_unavailable",
                    }
                    capability_control = {
                        **capability_control,
                        "conversation_selection_error": str(exc)
                        or "conversation_capability_selection_unavailable",
                    }
                    self.logger.log(
                        "[agent_capabilities] conversation selection unavailable; "
                        "selectable capabilities are closed",
                        "WARNING",
                    )
            if selection.get("capability_source") != "conversation_selection_unavailable":
                live_base, effective_projection = conversation_capability_projections(
                    capability_control["authority"],
                    card_projection,
                    conversation_selection,
                )
                selection = {
                    **selection,
                    "disabled": disabled_from_projection(catalog, effective_projection),
                    "conversation_base_disabled": disabled_from_projection(
                        catalog,
                        live_base,
                    ),
                    "agent_base_disabled": card_disabled,
                    "scope": capability_scope,
                    "capability_source": capability_source,
                }
                card_preferences = capability_preferences_from_projection(
                    catalog,
                    live_base,
                )
                catalog["default_model"] = card_preferences["model"]
                profiles = catalog.get("instruction_profiles")
                if isinstance(profiles, dict):
                    profiles["default"] = card_preferences["instructions"]
                if not conversation_id:
                    selection["model"] = None
                    selection["instructions"] = None
        except Exception as exc:
            from kdcube_ai_app.apps.chat.sdk.runtime.agent_capability_control import (
                annotate_capability_states,
                deny_all_capabilities,
                unavailable_capability_states,
            )

            denied = deny_all_capabilities(
                catalog=catalog,
                tenant=str(identity.get("tenant") or ""),
                project=str(identity.get("project") or ""),
                application=str(identity.get("bundle_id") or ""),
                agent_id=agent_id,
            )
            selection = {
                **selection,
                "disabled": denied,
                "conversation_base_disabled": denied,
                "agent_base_disabled": denied,
                "scope": {
                    "kind": "conversation" if conversation_id else "agent_base",
                    "conversation_id": conversation_id,
                    "capabilities_editable": False,
                },
                "capability_source": "unavailable",
            }
            catalog = annotate_capability_states(
                catalog,
                unavailable_capability_states(
                    catalog,
                    tenant=str(identity.get("tenant") or ""),
                    project=str(identity.get("project") or ""),
                ),
            )
            from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.capability_errors import (
                capability_failure_from_exception, capability_failure_log,
            )

            capability_control = capability_failure_from_exception(exc)
            self.logger.log(
                "[agent_capabilities] " + capability_failure_log(capability_control),
                "WARNING",
            )
        cache_policy: Dict[str, Any] = {}
        try:
            from kdcube_ai_app.apps.chat.sdk.runtime.agent_inventory import (
                effective_selection_change_policy,
                react_selection_change_policy,
            )

            admin = react_selection_change_policy(self.bundle_props, agent_id)
            effective = effective_selection_change_policy(
                self.bundle_props, agent_id, selection.get("cache_policy"),
            )
            cache_policy = {
                "effective": effective,
                "allowed": admin["allowed"],
                "default": {k: admin[k] for k in ("model_switch", "capability_toggle")},
            }
        except Exception:
            self.logger.log("[agent_capabilities] cache policy resolve failed (fail-open)", "WARNING")
        resolved_scope = selection.get("scope")
        _log_request_scope(
            resolved_scope if isinstance(resolved_scope, Mapping) else {},
            outcome="ok",
        )
        return {
            "ok": True,
            "agent": agent_id,
            "capabilities": catalog,
            "selection": selection,
            "capability_control": capability_control,
            # The user-held cold-cache policy: effective per delta class, the
            # admin-allowed set, and the admin default (any pending deferred
            # delta rides selection.pending).
            "cache_policy": cache_policy,
        }

    @api(method="POST", alias="agent_selection_update", route="operations", user_types=("registered", "paid", "privileged"))
    async def agent_selection_update(self, data: Optional[Dict[str, Any]] = None, **kwargs: Any) -> Dict[str, Any]:
        """Merge-write partial selection toggles, clamped to the live inventory.

        Body: ``{"data": {"agent": "main", "disabled": {"tools": {"web_tools": true},
        "mcp": {}, "named_services": {}, "resources": {}, "skills": [...],
        "subagents": true}}}``.
        Per-key toggles: ``true``/name-list disables, ``false`` re-enables; keys
        absent from the patch keep their state. ``replace: true`` replaces the
        visible capability selection; preference fields change only when they
        are present. ``subagents`` is the one bare toggle (delegation on/off
        for this user; selectable only while the admin inventory offers it).

        The single model pick rides the same body: ``"model": {"provider": …,
        "model": …}`` sets it (clamped to the agent's ``supported_models``),
        and ``"model": null`` restores the administrator's descriptor default.
        Without a conversation id this changes the Agent Card default; with a
        conversation id it changes only that conversation.

        The instruction-profile pick rides the same body as an id:
        ``"instructions": "<profile_id>"`` sets it (clamped to the agent's
        declared ``instruction_profiles`` options), ``"instructions": null``
        restores the administrator's descriptor default. Without a conversation
        id this changes the Agent Card default; with one it changes only that
        conversation.

        The presentation-facet picks ride the same body as a facet map:
        ``"presentation": {"tool_catalog": "compact", "skills_form": "full"}``
        merges the named facets (values ``full`` | ``compact``),
        ``"presentation": null`` clears every facet back to the admin
        defaults; omitted keeps the stored picks.

        Cold-cache choices ride the same body too: ``"apply": "now" |
        "next_conversation" | "when_cold"`` (deferred choices park model,
        instruction, and presentation changes as a pending delta). Capability
        toggles update the named conversation when ``conversation_id`` is
        present. Without it they replace this user's Agent Card selection for
        the app and agent, within the current Control Card ceiling.
        ``conversation_id`` also anchors the preference next-conversation
        trigger, and
        ``"cache_policy": {"model_switch": …, "capability_toggle": …}``
        persists the user's standing policy (clamped to the admin-allowed set).
        """
        payload = self._agent_selection_payload(data, kwargs)
        agent_id = self._agent_selection_agent_id(payload)
        conversation_id = str(payload.get("conversation_id") or "").strip()
        patch = payload.get("disabled")
        has_model = "model" in payload
        has_instructions = "instructions" in payload
        has_presentation = "presentation" in payload
        raw_cache_policy = payload.get("cache_policy")
        updates_capabilities = isinstance(patch, Mapping)
        if (
            not isinstance(patch, Mapping)
            and not has_model
            and not has_instructions
            and not has_presentation
            and not isinstance(raw_cache_policy, Mapping)
        ):
            return {
                "ok": False,
                "error": "invalid_patch",
                "message": "body.data needs a disabled object, a model field, an instructions field, a presentation object, and/or a cache_policy object",
            }
        identity = self._agent_selection_identity()
        if not identity.get("bundle_id"):
            return {"ok": False, "error": "agent_capability_identity_missing"}
        updates_card_preferences = bool(
            not conversation_id and (has_model or has_instructions)
        )
        updates_stored_preferences = bool(
            has_presentation
            or isinstance(raw_cache_policy, Mapping)
            or (conversation_id and (has_model or has_instructions))
        )
        if (
            updates_stored_preferences
            or (updates_capabilities and bool(conversation_id))
        ) and self.pg_pool is None:
            return {"ok": False, "error": "storage_unavailable"}
        selection: Dict[str, Any] = {"schema_version": 1, "disabled": {}}
        capability_control: Dict[str, Any] = {}
        preference_update_applied = False
        capability_update_applied = False
        try:
            from kdcube_ai_app.apps.chat.sdk.runtime.agent_capability_control import (
                agent_card_revision,
                capability_preferences_from_projection,
                conversation_capability_projections,
                disabled_from_projection,
                replace_capability_preferences,
                selected_capabilities_from_disabled,
                sync_agent_capability_projection,
            )
            from kdcube_ai_app.apps.chat.sdk.runtime.agent_inventory import (
                clamp_cache_policy,
                clamp_selection,
            )
            from kdcube_ai_app.apps.chat.sdk.solutions.user_settings.agent_selection import (
                merge_selection_patch,
            )

            # Enriched so per-tool MCP denials clamp against the same listing
            # the picker showed.
            descriptor_catalog_loader = getattr(
                self, "_agent_capabilities_catalog", None
            )
            descriptor_catalog = (
                descriptor_catalog_loader(agent_id)
                if callable(descriptor_catalog_loader)
                else None
            )
            catalog = await self._agent_capabilities_catalog_enriched(
                agent_id,
                conversation_id=conversation_id,
            )
            if descriptor_catalog is None:
                descriptor_catalog = catalog
            store = None
            capability_store = None
            initial_disabled: Optional[Dict[str, Any]] = None
            if self.pg_pool is not None:
                capability_store = self._agent_capability_selection_store(identity)
                try:
                    store = self._agent_selection_store(identity)
                    await store.ensure_schema()
                    initial_disabled = await store.get_legacy_capability_seed(
                        user_id=identity["user_id"],
                        bundle_id=identity["bundle_id"],
                        agent_id=agent_id,
                    )
                    selection = await store.get_selection(
                        user_id=identity["user_id"],
                        bundle_id=identity["bundle_id"],
                        agent_id=agent_id,
                        conversation_id=conversation_id,
                        materialize=bool(conversation_id),
                    )
                except Exception:
                    if updates_stored_preferences:
                        raise
                    store = None
                    initial_disabled = None
                    self.logger.log(
                        "[agent_selection_update] preference store unavailable; "
                        "capability-only conversation update continues",
                        "WARNING",
                    )
            capability_control = await sync_agent_capability_projection(
                self,
                catalog=descriptor_catalog,
                agent_id=agent_id,
                initial_disabled=initial_disabled,
            )
            card_projection = capability_control["projection"]
            card_revision = agent_card_revision(capability_control)
            card_disabled = disabled_from_projection(catalog, card_projection)
            conversation_selection = None
            if conversation_id:
                assert capability_store is not None
                conversation_selection = await capability_store.get_selection(
                    user_id=identity["user_id"],
                    bundle_id=identity["bundle_id"],
                    agent_id=agent_id,
                    conversation_id=conversation_id,
                    base_projection=card_projection,
                    base_card_revision=card_revision,
                    materialize=True,
                )
            live_base, effective_projection = conversation_capability_projections(
                capability_control["authority"],
                card_projection,
                conversation_selection,
            )
            current_disabled = disabled_from_projection(catalog, effective_projection)
            if updates_stored_preferences:
                assert store is not None
                selection = await store.set_selection(
                    user_id=identity["user_id"],
                    bundle_id=identity["bundle_id"],
                    agent_id=agent_id,
                    patch=None,
                    catalog=catalog,
                    replace=False,
                    apply=str(payload.get("apply") or "now"),
                    conversation_id=conversation_id,
                    cache_policy=(
                        clamp_cache_policy(raw_cache_policy, self.bundle_props, agent_id)
                        if isinstance(raw_cache_policy, Mapping)
                        else None
                    ),
                    **({"model": payload.get("model")} if has_model else {}),
                    **({"instructions": payload.get("instructions")} if has_instructions else {}),
                    **({"presentation": payload.get("presentation")} if has_presentation else {}),
                )
                preference_update_applied = True
            if updates_capabilities or updates_card_preferences:
                target_disabled = merge_selection_patch(
                    {} if bool(payload.get("replace")) else current_disabled,
                    patch if updates_capabilities else None,
                )
                target_disabled = clamp_selection(target_disabled, catalog)
                selected_capabilities = (
                    selected_capabilities_from_disabled(
                        authority=capability_control["authority"],
                        catalog=catalog,
                        disabled=target_disabled,
                        existing_selection=card_projection,
                    )
                    if updates_capabilities
                    else card_projection
                )
                if updates_card_preferences:
                    selected_capabilities = replace_capability_preferences(
                        selected_capabilities,
                        catalog,
                        replace_model=has_model,
                        model=payload.get("model"),
                        replace_instructions=has_instructions,
                        instructions=payload.get("instructions"),
                    )
                if conversation_id:
                    assert capability_store is not None
                    # The conversation's slice in Connection Hub is the authority
                    # the guard applies; write it first, so a refusal (for example
                    # agent_authority_updating) leaves both records unchanged.
                    from kdcube_ai_app.apps.chat.sdk.runtime.agent_capability_control import (
                        write_conversation_capabilities,
                    )

                    await self._register_conversation_for_capabilities(identity, conversation_id)
                    await write_conversation_capabilities(
                        self, agent_id=agent_id, conversation_id=conversation_id,
                        selected_capabilities=selected_capabilities)
                    conversation_selection = await capability_store.set_projection(
                        user_id=identity["user_id"],
                        bundle_id=identity["bundle_id"],
                        agent_id=agent_id,
                        conversation_id=conversation_id,
                        base_projection=card_projection,
                        base_card_revision=card_revision,
                        projection=selected_capabilities,
                    )
                else:
                    capability_control = await sync_agent_capability_projection(
                        self,
                        catalog=descriptor_catalog,
                        agent_id=agent_id,
                        selected_capabilities=selected_capabilities,
                        replace_selection=True,
                    )
                    card_projection = capability_control["projection"]
                    card_revision = agent_card_revision(capability_control)
                    card_disabled = disabled_from_projection(
                        catalog,
                        card_projection,
                    )
                    conversation_selection = None
                capability_update_applied = True
                if updates_card_preferences:
                    preference_update_applied = True
                live_base, effective_projection = conversation_capability_projections(
                    capability_control["authority"],
                    card_projection,
                    conversation_selection,
                )
                current_disabled = disabled_from_projection(
                    catalog,
                    effective_projection,
                )
                if updates_card_preferences:
                    card_preferences = capability_preferences_from_projection(
                        catalog,
                        card_projection,
                    )
                    selection = {
                        **selection,
                        "model": card_preferences["model"],
                        "instructions": card_preferences["instructions"],
                    }
            selection = {
                **selection,
                "disabled": current_disabled,
                "conversation_base_disabled": disabled_from_projection(
                    catalog,
                    live_base,
                ),
                "agent_base_disabled": card_disabled,
                "scope": {
                    "kind": "conversation" if conversation_id else "agent_base",
                    "conversation_id": conversation_id,
                    "capabilities_editable": True,
                    "agent_card_revision": (
                        max(
                            0,
                            int(
                                (conversation_selection or {}).get(
                                    "base_card_revision"
                                )
                                or 0
                            ),
                        )
                        if conversation_id
                        else card_revision
                    ),
                },
                "capability_source": "conversation" if conversation_id else "connection_hub_card",
            }
        except Exception as exc:
            from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.capability_errors import (
                capability_failure_from_exception, capability_failure_log,
            )
            from kdcube_ai_app.apps.chat.sdk.runtime.agent_capability_control import AgentCapabilityControlUnavailable

            if isinstance(exc, AgentCapabilityControlUnavailable):
                failure = capability_failure_from_exception(exc)
                self.logger.log("[agent_selection_update] " + capability_failure_log(failure), "ERROR")
            else:
                # Existing selection/preference failures retain their API;
                # the descriptor sync boundary always raises the typed error.
                self.logger.log(f"[agent_selection_update] failed: {traceback.format_exc()}", "ERROR")
                failure = {"ok": False, "error": str(exc) or "agent_selection_update_failed", "status": 500}
            return {
                **failure,
                "preference_update_applied": preference_update_applied,
                "capability_update_applied": capability_update_applied,
                "selection": selection
                if preference_update_applied or capability_update_applied
                else None,
            }
        return {
            "ok": True,
            "agent": agent_id,
            "selection": selection,
            "capability_control": capability_control,
        }

    async def on_bundle_load(self, **kwargs) -> None:
        """
        Optional one-time hook called when the bundle is first loaded
        (per process, per tenant/project). Override in bundles that need
        to prepare local assets or indexes.

        Supported kwargs (pass only what you accept):
          - bundle_spec
          - agentic_spec
          - storage_root
          - config
          - comm_context
          - pg_pool
          - redis
          - logger
        """
        state = {
            "tenant": getattr(getattr(self.comm_context, "actor", None), "tenant_id", None),
            "project": getattr(getattr(self.comm_context, "actor", None), "project_id", None),
        }
        if state["tenant"] and state["project"]:
            await self.refresh_bundle_props(
                state=state,
                notify=False,
                reason="bundle.on_load",
            )
        if not self._ui_build_owned_by_app_deployment():
            await self._ensure_ui_build()
        await self._ensure_named_services_schema_indexes()
        await self._publish_named_services_discovery()
        await self._ensure_public_content_indexes()
        self._schedule_descriptor_control_ensure()
        return None

    def _ui_build_owned_by_app_deployment(self) -> bool:
        """Whether the app deployment, not this load hook, builds the widgets.

        Every request to this app on a process waits for its load hook, so a
        widget build here (npm install, tsc, vite) holds the first requests
        after a reload for tens of seconds. With static widget delivery
        ``shadow`` or ``deployed``, the deployment barrier already builds and
        publishes the widgets (``app_deployment/coordinator.py``), so the hook
        leaves them to it. ``legacy`` keeps building here: nothing else does.
        """
        from kdcube_ai_app.apps.chat.proc.app_deployment.modes import static_widget_deployment_enabled

        try:
            return static_widget_deployment_enabled(getattr(self, "settings", None))
        except Exception:
            self.logger.log(
                "[bundle.ui] widget delivery mode unreadable; the load hook builds the widgets:\n"
                + traceback.format_exc(),
                "WARNING",
            )
            return False

    def _schedule_descriptor_control_ensure(self) -> Any:
        """Keep this application's agents' descriptor Controls current, in the background.

        Scheduled, never awaited: Connection Hub's readiness must not gate
        this application's. The loader owns the task (cancelled on reload and
        shutdown); only processes that prepare applications register the
        implementation (``sdk/infra/descriptor_control_ensure.py``).
        """
        from kdcube_ai_app.apps.chat.sdk.infra.descriptor_control_ensure import get_descriptor_control_ensure

        ensure = get_descriptor_control_ensure()
        consumer = ((dict(self.bundle_props or {}).get("surfaces") or {}).get("as_consumer")) or {}
        agents = consumer.get("agents") if isinstance(consumer, dict) else None
        if ensure is None or not isinstance(agents, dict) or not agents:
            return None
        tenant = getattr(getattr(self.comm_context, "actor", None), "tenant_id", None)
        project = getattr(getattr(self.comm_context, "actor", None), "project_id", None)
        bundle_id = str(getattr(getattr(self.config, "ai_bundle_spec", None), "id", "") or "")
        if not (tenant and project and bundle_id):
            return None
        storage_root = self.bundle_storage_root()

        async def _ensure(scope: Any) -> Any:
            return await ensure(workflow=self, scope=scope, tenant=tenant, project=project, bundle_id=bundle_id,
                                storage_root=storage_root, redis=self.redis, pg_pool=self.pg_pool,
                                logger=self.logger)

        return start_bundle_background_task(_ensure, name=f"descriptor-control-ensure:{bundle_id}")

    async def on_app_deploy(self, **kwargs) -> None:
        """Optional fleet-coordinated application deployment hook.

        The proc deployment coordinator invokes this async hook once for a
        source/configuration generation across workers sharing bundle storage.
        Override it for idempotent deployment preparation that must complete
        before the prebuilt static-surface manifest is published. Per-process
        initialization remains in ``on_bundle_load``.
        """
        return None

    # -- public content (platform capability) --------------------------------

    async def _ensure_public_content_indexes(self) -> None:
        """Bring public-content hot indexes current for declared+enabled
        aliases. Delegates to the SDK service; guarded once-per-fleet, so the
        N-workers × M-instances load race costs one rebuild."""
        storage_root = self.bundle_storage_root()
        if not storage_root:
            return
        tenant = getattr(getattr(self.comm_context, "actor", None), "tenant_id", None)
        project = getattr(getattr(self.comm_context, "actor", None), "project_id", None)
        bundle_id = str(getattr(getattr(self.config, "ai_bundle_spec", None), "id", "") or "")
        if not (tenant and project and bundle_id):
            return
        from kdcube_ai_app.apps.chat.sdk.pub.service import ensure_public_content_ready

        try:
            await ensure_public_content_ready(
                workflow=self,
                tenant=tenant,
                project=project,
                bundle_id=bundle_id,
                props=self.bundle_props,
                hot_root=storage_root,
                logger=self.logger,
            )
        except Exception:
            self.logger.log("[bundle.public_content] ensure indexes failed (non-fatal)", "WARNING")

    # -- named services (platform capability) --------------------------------
    # Any bundle can publish named-service providers by overriding
    # `_named_service_providers()` (mixins call super() and append). The base
    # composes them into the registry and registers them for discovery on load;
    # bundles do not re-implement the registry/discovery/on_load plumbing.

    def _named_service_providers(self) -> list:
        """Named-service provider instances this bundle publishes. Default: none.

        Override and call `super()._named_service_providers()` to contribute."""
        return []

    def _named_services_bundle_id(self) -> str:
        bundle_spec = getattr(getattr(self, "config", None), "ai_bundle_spec", None)
        return str(getattr(bundle_spec, "id", None) or "").strip()

    def named_services(self):
        from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers.registry import (
            NamedServiceRegistry,
        )

        registry = NamedServiceRegistry()
        for provider in self._named_service_providers():
            if provider is not None:
                self._configure_named_service_schema_search(provider)
                registry.register(provider)
        return registry

    def _configure_named_service_schema_search(self, provider) -> None:
        configure = getattr(provider, "configure_schema_catalog_search", None)
        if not callable(configure):
            return
        from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers.schema_search import (
            DEFAULT_SCHEMA_VECTOR_BACKEND,
        )

        storage_root = self.bundle_storage_root()
        model_service = getattr(self, "models_service", None)
        vector_backend = str(
            self.bundle_prop(
                "named_services.schema_search.vector_backend",
                DEFAULT_SCHEMA_VECTOR_BACKEND,
            )
            or DEFAULT_SCHEMA_VECTOR_BACKEND
        )
        configure(
            storage_root=storage_root,
            model_service=model_service,
            vector_backend=vector_backend,
        )

    async def _ensure_named_services_schema_indexes(self) -> None:
        """Prepare provider capability indexes in shared bundle storage."""

        try:
            registry = self.named_services()
        except Exception:
            self.logger.log(
                "[named-services.schema] registry construction failed (non-fatal)",
                "WARNING",
            )
            return
        try:
            identity = self.runtime_identity() or {}
        except Exception:
            identity = {}
        from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers.types import (
            NamedServiceContext,
        )

        context = NamedServiceContext(
            tenant=str(identity.get("tenant") or ""),
            project=str(identity.get("project") or ""),
            bundle_id=self._named_services_bundle_id() or None,
        )
        for entry in registry.providers():
            provider = entry.provider
            self._configure_named_service_schema_search(provider)
            ensure = getattr(provider, "ensure_schema_catalog_index", None)
            if not callable(ensure):
                continue
            try:
                results = await ensure(context=context)
                if results:
                    vector_backends = sorted(
                        {
                            str(result.get("vector_backend") or "")
                            for result in results
                            if result.get("vector_backend")
                        }
                    )
                    self.logger.log(
                        "[named-services.schema] capability index ready "
                        f"provider={entry.spec.provider_id} indexes={len(results)} "
                        f"vector_backends={','.join(vector_backends) or 'none'}",
                        "INFO",
                    )
            except Exception:
                self.logger.log(
                    "[named-services.schema] capability index preparation failed "
                    f"provider={entry.spec.provider_id} (non-fatal)",
                    "WARNING",
                )

    async def _publish_named_services_discovery(self) -> None:
        # Discovery orchestration lives in the SDK named-services module; the base
        # only resolves identity and delegates. Uses the resolved registry so it
        # works whether the bundle contributes via `_named_service_providers()` or
        # overrides `named_services()` directly.
        from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers.discovery import (
            publish_registry_discovery,
        )

        # Canonical request-bound identity, with actor/settings as a fallback.
        try:
            ident = self.runtime_identity() or {}
        except Exception:
            ident = {}
        actor = getattr(getattr(self, "comm_context", None), "actor", None)
        settings = getattr(self, "settings", None)
        tenant = str(ident.get("tenant") or getattr(actor, "tenant_id", None) or getattr(settings, "TENANT", "") or "").strip()
        project = str(ident.get("project") or getattr(actor, "project_id", None) or getattr(settings, "PROJECT", "") or "").strip()
        await publish_registry_discovery(
            self.named_services(),
            redis=getattr(self, "redis", None),
            tenant=tenant,
            project=project,
            bundle_id=self._named_services_bundle_id(),
            logger=getattr(self, "logger", None),
        )

    async def on_props_changed(
        self,
        *,
        previous_props: Dict[str, Any],
        current_props: Dict[str, Any],
        reason: str = "refresh_bundle_props",
        tenant: Optional[str] = None,
        project: Optional[str] = None,
        updated_by: Optional[str] = None,
        source: Optional[str] = None,
    ) -> None:
        """
        Optional hook fired after effective bundle props changed for this bundle instance.

        Default behavior is no-op. Override in bundles that need to reconcile
        long-lived side effects when props change.
        """
        previous_ui = previous_props.get("ui") if isinstance(previous_props, dict) else None
        current_ui = current_props.get("ui") if isinstance(current_props, dict) else None
        if previous_ui != current_ui:
            bundle_id = getattr(getattr(self.config, "ai_bundle_spec", None), "id", None)
            current_widgets = []
            if isinstance(current_ui, dict):
                widgets = current_ui.get("widgets")
                if isinstance(widgets, dict):
                    current_widgets = sorted(str(alias) for alias in widgets.keys())
            self.logger.log(
                "[bundle.ui] props changed; reconciling UI builds "
                f"bundle={bundle_id} reason={reason} tenant={tenant} project={project} "
                f"ui_widgets={current_widgets}",
                "INFO",
            )
            await self._ensure_ui_build()
        return None

    @staticmethod
    def _ui_source_signature(root: pathlib.Path) -> str:
        ignored_dirs = {
            "node_modules",
            ".git",
            "dist",
            "build",
            ".vite",
            ".vite-temp",
            "_shared",
            "__pycache__",
        }
        ignored_suffixes = {".tsbuildinfo"}
        sha = hashlib.sha256()
        for path in sorted(root.rglob("*")):
            rel = path.relative_to(root)
            if any(part in ignored_dirs for part in rel.parts):
                continue
            if path.is_dir():
                continue
            if path.suffix in ignored_suffixes:
                continue
            if BaseEntrypoint._is_ui_generated_shadow_file(path):
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            sha.update(rel.as_posix().encode("utf-8"))
            sha.update(b"\0")
            sha.update(str(stat.st_size).encode("ascii"))
            sha.update(b"\0")
            sha.update(str(stat.st_mtime_ns).encode("ascii"))
            sha.update(b"\n")
        return sha.hexdigest()

    @staticmethod
    def _is_ui_generated_shadow_file(path: pathlib.Path) -> bool:
        """Return true for generated JS siblings that shadow TS/TSX source."""
        name = path.name
        parent = path.parent

        suffix = path.suffix
        if suffix in {".js", ".jsx"}:
            stem = path.stem
        elif name.endswith(".js.map"):
            stem = name[: -len(".js.map")]
        elif name.endswith(".jsx.map"):
            stem = name[: -len(".jsx.map")]
        else:
            return False

        return (parent / f"{stem}.ts").exists() or (parent / f"{stem}.tsx").exists()

    @staticmethod
    def _ui_copy_ignore_patterns():
        import shutil

        base_ignore = shutil.ignore_patterns(
            "node_modules",
            "dist",
            "build",
            ".vite",
            ".vite-temp",
            "_shared",
            ".react_workspace_git",
            ".git",
            "__pycache__",
            "*.tsbuildinfo",
        )

        def ignore_generated_shadow_files(directory: str, names: list[str]) -> set[str]:
            ignored = set(base_ignore(directory, names))
            parent = pathlib.Path(directory)
            for name in names:
                if BaseEntrypoint._is_ui_generated_shadow_file(parent / name):
                    ignored.add(name)
            return ignored

        return ignore_generated_shadow_files

    @staticmethod
    def _ui_config_enabled(cfg: Dict[str, Any]) -> bool:
        value = cfg.get("enabled", True)
        if isinstance(value, bool):
            return value
        if isinstance(value, int):
            return value != 0
        return str(value).strip().lower() not in {"false", "disable", "disabled", "off", "0"}

    @staticmethod
    def _prepare_ui_build_command(build_command: str, tmp_dest: pathlib.Path) -> str:
        """
        Resolve KDCube UI build placeholders without turning the output directory
        into a positional build argument.
        """
        placeholder = "<VI_BUILD_DEST_ABSOLUTE_PATH>"
        alt_placeholder = "<VITE_BUILD_DEST_ABSOLUTE_PATH>"
        placeholder_re = re.escape(placeholder)
        alt_placeholder_re = re.escape(alt_placeholder)
        quoted_placeholder_re = (
            rf"(?:{placeholder_re}|{alt_placeholder_re}|\"{placeholder_re}\"|'{placeholder_re}'|"
            rf"\"{alt_placeholder_re}\"|'{alt_placeholder_re}')"
        )
        tmp_dest_re = re.escape(str(tmp_dest))
        quoted_tmp_dest_re = rf"(?:{tmp_dest_re}|\"{tmp_dest_re}\"|'{tmp_dest_re}')"
        tmp_build_dir_arg_re = (
            rf"(?:{quoted_placeholder_re}|{quoted_tmp_dest_re}|"
            rf"\"[^\"]*\.ui\.build\.tmp\.[^\"]*\"|'[^']*\.ui\.build\.tmp\.[^']*'|"
            rf"\S*\.ui\.build\.tmp\.\S*)"
        )
        command = str(build_command or "").strip()

        for var_name in ("OUTDIR", "VI_BUILD_DEST_ABSOLUTE_PATH", "VITE_BUILD_DEST_ABSOLUTE_PATH"):
            command = re.sub(
                rf"(?<!\S){re.escape(var_name)}=(?:{quoted_placeholder_re}|{quoted_tmp_dest_re})\s+",
                "",
                command,
            )

        # If the temp output path is passed as a positional npm build argument,
        # npm appends it to the package script and Vite treats the output folder
        # as the project root. The runner provides this value through env.
        for separator in ("", r"\s+--"):
            command = re.sub(
                rf"(?<!\S)(npm\s+run\s+build){separator}\s+{tmp_build_dir_arg_re}(?=$|\s|[;&|])",
                r"\1",
                command,
            )

        return (
            command
            .replace(placeholder, shlex.quote(str(tmp_dest)))
            .replace(alt_placeholder, shlex.quote(str(tmp_dest)))
        )

    @staticmethod
    def _is_standard_npm_ui_build(command: str) -> bool:
        normalized = re.sub(r"\s+", " ", str(command or "").strip())
        return normalized == "npm install --no-package-lock && npm run build"

    @staticmethod
    def _npm_install_args_for_ui_build(command: str) -> Optional[list[str]]:
        """
        Recognize npm-install plus npm-run-build commands so the build script can
        be executed directly. This avoids npm appending descriptor/output args to
        the package script.
        """
        normalized = re.sub(r"\s+", " ", str(command or "").strip())
        parts = [part.strip() for part in normalized.split("&&", 1)]
        if len(parts) != 2:
            return None
        install_part, build_part = parts
        try:
            install_args = shlex.split(install_part)
            build_args = shlex.split(build_part)
        except ValueError:
            return None
        while build_args and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", build_args[0]):
            build_args.pop(0)
        if len(install_args) < 2 or install_args[:2] != ["npm", "install"]:
            return None
        if len(build_args) < 3 or build_args[:3] != ["npm", "run", "build"]:
            return None
        return install_args

    @staticmethod
    def _build_env_from_command(command: str) -> Dict[str, str]:
        """Lift inline ``VAR=val`` assignments on the BUILD step (after the last
        ``&&``) into env vars — e.g. ``… && VITE_CHAT_UI=package npm run build``.

        The direct-build path runs the package.json ``build`` script with a fixed
        env, so without lifting these they are silently dropped (which is why the
        chat engine switch never reached vite). OUTDIR-family is excluded — it is
        already injected into the build env explicitly.
        """
        skip = {"OUTDIR", "VI_BUILD_DEST_ABSOLUTE_PATH", "VITE_BUILD_DEST_ABSOLUTE_PATH", "VITE_APP_OUT_DIR"}
        normalized = re.sub(r"\s+", " ", str(command or "").strip())
        build_part = normalized.split("&&")[-1].strip()
        try:
            tokens = shlex.split(build_part)
        except ValueError:
            return {}
        out: Dict[str, str] = {}
        for token in tokens:
            match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", token)
            if not match:
                break  # first non-assignment token is the command itself
            if match.group(1) not in skip:
                out[match.group(1)] = match.group(2)
        return out

    def _resolve_ui_src_path(self, *, src_folder: str, bundle_root: str) -> pathlib.Path:
        raw = str(src_folder or "").strip()
        if raw.startswith("sdk://") or raw.startswith("bundle://"):
            return self._resolve_ui_shared_source_path(source=raw, bundle_root=bundle_root)
        src_path = pathlib.Path(src_folder)
        if not src_path.is_absolute():
            return (pathlib.Path(bundle_root) / src_folder).resolve()
        return src_path.resolve()

    @staticmethod
    def _sdk_source_root() -> pathlib.Path:
        return pathlib.Path(__file__).resolve().parents[2]

    @staticmethod
    def _npm_packages_root() -> pathlib.Path:
        # The standalone components library (@kdcube/components-*) ships INSIDE the
        # installed app tree, at <kdcube-ai-app>/npm/packages, so it is copied into
        # the runtime image by the same `COPY src/kdcube-ai-app/ .` that ships the
        # Python package. That makes the relative position identical in the repo and
        # in the container:
        #   repo:      .../src/kdcube-ai-app/npm/packages
        #   container: /app/npm/packages
        # The SDK root resolves to <kdcube-ai-app>/kdcube_ai_app/apps/chat/sdk, so
        # the kdcube-ai-app root is parents[3] and `npm` sits beside kdcube_ai_app.
        #
        # An explicit override wins (useful for unusual layouts / tests); otherwise
        # we probe the consistent location and fall back to the legacy sibling path
        # (app/ai-app/src/npm) so an un-migrated checkout still resolves locally.
        override = os.environ.get("KDCUBE_NPM_PACKAGES_ROOT")
        if override:
            return pathlib.Path(override).expanduser().resolve()
        sdk_root = pathlib.Path(__file__).resolve().parents[2]
        candidates = (
            sdk_root.parents[3] / "npm" / "packages",   # shipped: <kdcube-ai-app>/npm (== /app/npm)
            sdk_root.parents[4] / "npm" / "packages",   # legacy local sibling: app/ai-app/src/npm
        )
        for candidate in candidates:
            if candidate.exists():
                return candidate
        return candidates[0]

    def _resolve_ui_shared_source_path(self, *, source: str, bundle_root: str) -> pathlib.Path:
        raw = str(source or "").strip()
        if raw.startswith("sdk://"):
            rel = raw[len("sdk://"):].strip().lstrip("/")
            if not rel:
                raise ValueError("shared UI source sdk:// path is empty")
            root = self._sdk_source_root()
            resolved = (root / rel).resolve()
            try:
                resolved.relative_to(root)
            except ValueError as exc:
                raise ValueError(f"shared UI source escapes SDK root: {source!r}") from exc
            return resolved
        if raw.startswith("npm://"):
            # Standalone components library, e.g. npm://components-core/src ->
            # app/ai-app/src/npm/packages/components-core/src.
            rel = raw[len("npm://"):].strip().lstrip("/")
            if not rel:
                raise ValueError("shared UI source npm:// path is empty")
            root = self._npm_packages_root()
            resolved = (root / rel).resolve()
            try:
                resolved.relative_to(root)
            except ValueError as exc:
                raise ValueError(f"shared UI source escapes npm packages root: {source!r}") from exc
            return resolved
        if raw.startswith("bundle://"):
            rel = raw[len("bundle://"):].strip().lstrip("/")
            if not rel:
                raise ValueError("shared UI source bundle:// path is empty")
            return (pathlib.Path(bundle_root) / rel).resolve()
        path = pathlib.Path(raw)
        if path.is_absolute():
            return path.resolve()
        return (pathlib.Path(bundle_root) / raw).resolve()

    @staticmethod
    def _safe_ui_shared_target_path(target: str) -> pathlib.Path:
        normalized = str(target or "").strip().replace("\\", "/").strip("/")
        if not normalized:
            raise ValueError("shared UI target is empty")
        path = pathlib.PurePosixPath(normalized)
        if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
            raise ValueError(f"unsafe shared UI target path: {target!r}")
        return pathlib.Path(*path.parts)

    def _ui_shared_source_specs(self, *, cfg: Dict[str, Any], bundle_root: str) -> list[Dict[str, Any]]:
        raw_sources = cfg.get("shared_sources") or cfg.get("materialized_sources") or {}
        if not raw_sources:
            return []

        if isinstance(raw_sources, dict):
            items = list(raw_sources.items())
        elif isinstance(raw_sources, list):
            items = [(str(idx), item) for idx, item in enumerate(raw_sources)]
        else:
            raise ValueError("ui shared_sources must be a mapping or list")

        specs: list[Dict[str, Any]] = []
        for key, raw_spec in items:
            name = str(key or "shared").strip() or "shared"
            if isinstance(raw_spec, str):
                source = raw_spec
                target = f"_shared/{name}"
            elif isinstance(raw_spec, dict):
                source = str(
                    raw_spec.get("src_folder")
                    or raw_spec.get("source_dir")
                    or raw_spec.get("source")
                    or ""
                ).strip()
                target = str(raw_spec.get("target") or raw_spec.get("target_dir") or f"_shared/{name}").strip()
            else:
                raise ValueError(f"shared UI source {name!r} must be a path string or mapping")
            if not source:
                raise ValueError(f"shared UI source {name!r} has no source path")
            source_path = self._resolve_ui_shared_source_path(source=source, bundle_root=bundle_root)
            if not source_path.exists():
                raise FileNotFoundError(f"shared UI source {name!r} not found: {source}")
            if not source_path.is_dir():
                raise ValueError(f"shared UI source {name!r} must be a directory: {source_path}")
            specs.append({
                "name": name,
                "source": source,
                "src_path": source_path,
                "target_path": self._safe_ui_shared_target_path(target),
            })
        specs = self._with_implicit_ui_shared_sources(specs=specs, bundle_root=bundle_root)
        return specs

    def _with_implicit_ui_shared_sources(
        self,
        *,
        specs: list[Dict[str, Any]],
        bundle_root: str,
    ) -> list[Dict[str, Any]]:
        """Add source-level sibling dependencies for subpackage materialization.

        Some UI apps stage only a package subfolder, for example
        ``npm://components-core/src/scene`` -> ``_shared/components-core/scene``.
        The package source may still import sibling source folders such as
        ``../shared``. Materialize those source siblings next to the requested
        subfolder so the staged tree has the same relative layout as the package
        source tree.
        """
        out = list(specs)
        targets = {str(spec["target_path"]).replace("\\", "/") for spec in out}

        def add_implicit(*, base: Dict[str, Any], name: str, source: str, target: pathlib.Path) -> None:
            target_key = str(target).replace("\\", "/")
            if target_key in targets:
                return
            source_path = self._resolve_ui_shared_source_path(source=source, bundle_root=bundle_root)
            if not source_path.exists():
                return
            out.append({
                "name": f"{base['name']}:{name}",
                "source": source,
                "src_path": source_path,
                "target_path": target,
            })
            targets.add(target_key)

        for spec in specs:
            source = str(spec.get("source") or "").strip().replace("\\", "/").rstrip("/")
            if source in {
                "npm://components-core/src/chat",
                "npm://components-core/src/canvas",
                "npm://components-core/src/scene",
            }:
                add_implicit(
                    base=spec,
                    name="components-core-shared",
                    source="npm://components-core/src/shared",
                    target=spec["target_path"].parent / "shared",
                )
        return out

    def _compute_ui_build_signature(
        self,
        *,
        kind: str,
        cfg: Dict[str, Any],
    ) -> Optional[str]:
        """
        Compute the deterministic source-tree fingerprint used to decide
        whether a UI app needs rebuilding.

        Returns the same string `_ensure_static_ui_app_build` would compute
        for the same `(kind, cfg)`, or `None` when the build is disabled or
        prerequisites are missing — callers (route signature-aware short-
        circuit, build coordinator) treat `None` as "no opinion" and fall
        back to membership-based behaviour.

        Extracted from `_ensure_static_ui_app_build` so the route layer can
        cheaply compare signatures without invoking the build itself.
        """
        # Expand a config-driven `engine:` selector (chat widget) into the concrete
        # build_command + shared_sources; no-op for every other widget config.
        cfg = apply_chat_widget_engine(cfg)
        src_folder = str(cfg.get("src_folder") or cfg.get("source_dir") or "").strip()
        build_command = str(cfg.get("build_command") or "").strip()
        if not src_folder or not build_command:
            return None

        storage_root = self.bundle_storage_root()
        if not storage_root:
            return None

        bundle_root = self._bundle_root()
        if not bundle_root:
            return None

        src_path = self._resolve_ui_src_path(src_folder=src_folder, bundle_root=bundle_root)
        if not src_path.exists():
            return None

        shared_specs = self._ui_shared_source_specs(cfg=cfg, bundle_root=bundle_root)
        bundle_delivery_id = str(getattr(getattr(self.config, "ai_bundle_spec", None), "id", "") or "")
        source_signature_parts = [f"src:{src_path}:{self._ui_source_signature(src_path)}"]
        for spec in shared_specs:
            source_signature_parts.append(
                f"shared:{spec['name']}:{spec['src_path']}:{spec['target_path']}:{self._ui_source_signature(spec['src_path'])}"
            )
        source_signature = "|".join(source_signature_parts)
        return f"{kind}|{src_path}|{build_command}|{bundle_delivery_id}|{source_signature}"

    def _effective_ui_widget_cfgs(self) -> Dict[str, Any]:
        """Configured ``ui.widgets`` plus the reserved default-chat widget.

        A descriptor that declares ``surfaces.as_provider.bundle.default_chat``
        serves the SDK chat widget under the ``chat`` alias; an explicit
        ``ui.widgets.chat`` entry wins over the default build config.
        """
        ui_cfg = (self.bundle_props or {}).get("ui") or {}
        widget_cfgs = ui_cfg.get("widgets") if isinstance(ui_cfg, dict) else None
        out: Dict[str, Any] = dict(widget_cfgs) if isinstance(widget_cfgs, dict) else {}
        if DEFAULT_CHAT_WIDGET_ALIAS not in out and bundle_default_chat(self.bundle_props):
            out[DEFAULT_CHAT_WIDGET_ALIAS] = default_chat_widget_config()
        return out

    def compute_ui_main_view_signature(self) -> Optional[str]:
        """Public source-fingerprint accessor for the main-view UI build.

        Returns `None` when main-view is not configured for build. Used by
        the static-asset route to decide whether the cached build is still
        current without invoking the build coroutine.
        """
        ui_cfg = (self.bundle_props or {}).get("ui") or {}
        main_view = ui_cfg.get("main_view") or {}
        if not isinstance(main_view, dict) or not self._ui_config_enabled(main_view):
            return None
        return self._compute_ui_build_signature(kind="main-view", cfg=main_view)

    def compute_ui_widget_signature(self, alias: str) -> Optional[str]:
        """Public source-fingerprint accessor for a widget UI build.

        Returns `None` when the widget is not configured for build, the
        alias is unknown, or the build is disabled.
        """
        safe_alias = str(alias or "").strip().replace("/", "_")
        if not safe_alias:
            return None
        cfg = self._effective_ui_widget_cfgs().get(safe_alias)
        if not isinstance(cfg, dict) or not self._ui_config_enabled(cfg):
            return None
        return self._compute_ui_build_signature(kind=f"widget:{safe_alias}", cfg=cfg)

    async def _ensure_static_ui_app_build(
        self,
        *,
        kind: str,
        cfg: Dict[str, Any],
        build_dest: pathlib.Path,
        signature_path: pathlib.Path,
        operation: str,
    ) -> None:
        import shutil
        import traceback as _tb
        import uuid as _uuid

        from kdcube_ai_app.infra.plugin.bundle_once import run_once_for_shared_bundle_storage

        # Config-driven `engine:` → build_command + shared_sources (chat widget);
        # no-op for other widgets. Mirrors compute_ui_widget_signature so the
        # signature and the build agree on the expanded command.
        cfg = apply_chat_widget_engine(cfg)
        src_folder = str(cfg.get("src_folder") or cfg.get("source_dir") or "").strip()
        build_command = str(cfg.get("build_command") or "").strip()

        if not src_folder or not build_command:
            return

        storage_root = self.bundle_storage_root()
        if not storage_root:
            self.logger.log(f"[bundle.ui] {kind} build skipped: storage_root unavailable", "WARNING")
            return

        bundle_root = self._bundle_root()
        if not bundle_root:
            self.logger.log(f"[bundle.ui] {kind} build skipped: bundle_root unavailable", "WARNING")
            return

        src_path = self._resolve_ui_src_path(src_folder=src_folder, bundle_root=bundle_root)

        if not src_path.exists():
            self.logger.log(f"[bundle.ui] {kind} build skipped: src_folder not found: {src_folder!r}", "WARNING")
            return

        shared_specs = self._ui_shared_source_specs(cfg=cfg, bundle_root=bundle_root)
        build_dest.parent.mkdir(parents=True, exist_ok=True)
        signature_path.parent.mkdir(parents=True, exist_ok=True)

        bundle_delivery_id = str(getattr(getattr(self.config, "ai_bundle_spec", None), "id", "") or "")
        signature = self._compute_ui_build_signature(kind=kind, cfg=cfg)
        if signature is None:
            # Should not happen given the early returns above, but stay defensive
            # in case prerequisites change between the early-return checks and
            # signature computation.
            self.logger.log(f"[bundle.ui] {kind} build skipped: signature unavailable", "WARNING")
            return

        cleanup_paths: list[pathlib.Path] = []

        async def _build_ui() -> None:
            tmp_dest = storage_root / f".ui.build.tmp.{os.getpid()}.{_uuid.uuid4().hex}"
            work_root = pathlib.Path(
                os.environ.get("BUNDLE_UI_BUILD_WORK_ROOT")
                or (pathlib.Path(tempfile.gettempdir()) / "kdcube-ui-build")
            ).expanduser()
            work_root.mkdir(parents=True, exist_ok=True)
            tmp_src = work_root / f"{operation}.{os.getpid()}.{_uuid.uuid4().hex}"
            previous_dest = storage_root / f".ui.previous.{os.getpid()}.{_uuid.uuid4().hex}"
            cleanup_paths.extend((tmp_dest, tmp_src, previous_dest))
            swapped_old = False
            # Filesystem materialization is offloaded to worker threads so the
            # copy/rmtree work never blocks the event loop. A blocked loop here
            # starves the once-lock heartbeat (lock_age climbs) and freezes every
            # other widget/request in the proc until the build finishes.
            await asyncio.to_thread(shutil.rmtree, tmp_dest, ignore_errors=True)
            await asyncio.to_thread(shutil.rmtree, tmp_src, ignore_errors=True)
            tmp_dest.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(
                shutil.copytree,
                src_path,
                tmp_src,
                ignore=self._ui_copy_ignore_patterns(),
            )
            tmp_src_resolved = tmp_src.resolve()
            for spec in shared_specs:
                shared_target = (tmp_src / spec["target_path"]).resolve()
                try:
                    shared_target.relative_to(tmp_src_resolved)
                except ValueError as exc:
                    raise ValueError(f"shared UI target escapes build workspace: {spec['target_path']}") from exc
                await asyncio.to_thread(shutil.rmtree, shared_target, ignore_errors=True)
                shared_target.parent.mkdir(parents=True, exist_ok=True)
                await asyncio.to_thread(
                    shutil.copytree,
                    spec["src_path"],
                    shared_target,
                    ignore=self._ui_copy_ignore_patterns(),
                )
                self.logger.log(
                    f"[bundle.ui] {kind} materialized shared source {spec['name']}: "
                    f"{spec['src_path']} -> {shared_target}",
                    "INFO",
                )
            final_command = self._prepare_ui_build_command(build_command=build_command, tmp_dest=tmp_dest)
            self.logger.log(
                f"[bundle.ui] {kind} build start: src={src_path} build_src={tmp_src} dest={build_dest}",
                "INFO",
            )

            env = os.environ.copy()
            env["OUTDIR"] = str(tmp_dest)
            env["VI_BUILD_DEST_ABSOLUTE_PATH"] = str(tmp_dest)
            env["VITE_BUILD_DEST_ABSOLUTE_PATH"] = str(tmp_dest)
            env["VITE_APP_OUT_DIR"] = str(tmp_dest)
            for env_key in list(env.keys()):
                if env_key.startswith("npm_"):
                    env.pop(env_key, None)
            if bundle_delivery_id:
                env["VI_BUNDLE_ID"] = bundle_delivery_id
                env["VITE_BUNDLE_ID"] = bundle_delivery_id
            nvm_bin = os.path.expanduser("~/.nvm/versions/node")
            if os.path.exists(nvm_bin):
                for version_dir in sorted(os.listdir(nvm_bin), reverse=True):
                    bin_path = os.path.join(nvm_bin, version_dir, "bin")
                    if os.path.exists(os.path.join(bin_path, "npm")):
                        env["PATH"] = bin_path + ":" + env.get("PATH", "")
                        break
            env["PATH"] = str(tmp_src / "node_modules" / ".bin") + ":" + env.get("PATH", "")
            # Lift inline build-step env (e.g. VITE_CHAT_UI=package) into the
            # subprocess env. The direct-build path runs the package.json script,
            # so inline assignments on `npm run build` would otherwise be lost.
            for _env_key, _env_val in self._build_env_from_command(final_command).items():
                env[_env_key] = _env_val

            async def _run_build_process(args: Optional[list[str]] = None, shell_command: Optional[str] = None):
                if args:
                    self.logger.log(f"[bundle.ui] {kind} build command: {' '.join(args)}", "INFO")
                    proc = await asyncio.create_subprocess_exec(
                        *args,
                        cwd=str(tmp_src),
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        env=env,
                        start_new_session=True,
                    )
                else:
                    self.logger.log(f"[bundle.ui] {kind} build command: {shell_command}", "INFO")
                    proc = await asyncio.create_subprocess_shell(
                        str(shell_command or ""),
                        cwd=str(tmp_src),
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        env=env,
                        start_new_session=True,
                    )
                build_timeout_seconds = max(
                    30,
                    int(os.environ.get("BUNDLE_UI_BUILD_TIMEOUT_SECONDS", "600") or "600"),
                )
                stdout_b, stderr_b = await _communicate_ui_build_process(
                    proc,
                    timeout_seconds=build_timeout_seconds,
                )
                return (
                    int(proc.returncode or 0),
                    stdout_b.decode("utf-8", errors="replace") if stdout_b else "",
                    stderr_b.decode("utf-8", errors="replace") if stderr_b else "",
                )

            stdout_parts: list[str] = []
            stderr_parts: list[str] = []
            exit_code = 0
            npm_install_args = self._npm_install_args_for_ui_build(final_command)
            if npm_install_args:
                exit_code, stdout, stderr = await _run_build_process(args=npm_install_args)
                stdout_parts.append(stdout)
                stderr_parts.append(stderr)
                if exit_code == 0:
                    package_json = tmp_src / "package.json"
                    try:
                        scripts = json.loads(package_json.read_text(encoding="utf-8")).get("scripts") or {}
                        build_script = str(scripts.get("build") or "").strip()
                    except Exception as exc:
                        raise RuntimeError(f"UI build failed: unable to read scripts.build from {package_json}: {exc}") from exc
                    if not build_script:
                        raise RuntimeError(f"UI build failed: scripts.build missing in {package_json}")
                    build_script = self._prepare_ui_build_command(build_command=build_script, tmp_dest=tmp_dest)
                    exit_code, stdout, stderr = await _run_build_process(shell_command=build_script)
                    stdout_parts.append(stdout)
                    stderr_parts.append(stderr)
            else:
                exit_code, stdout, stderr = await _run_build_process(shell_command=final_command)
                stdout_parts.append(stdout)
                stderr_parts.append(stderr)

            stdout = "\n".join(part for part in stdout_parts if part)
            stderr = "\n".join(part for part in stderr_parts if part)
            if exit_code != 0:
                build_output = "\n".join(part for part in [stderr.strip(), stdout.strip()] if part)
                raise RuntimeError(f"UI build failed (exit={exit_code}):\n{build_output[-4000:]}")
            if not (tmp_dest / "index.html").exists():
                raise RuntimeError(f"UI build failed: index.html missing in temp output {tmp_dest}")

            await asyncio.to_thread(shutil.rmtree, previous_dest, ignore_errors=True)
            if build_dest.exists():
                build_dest.rename(previous_dest)
                swapped_old = True
            try:
                tmp_dest.rename(build_dest)
            except Exception:
                if swapped_old and previous_dest.exists() and not build_dest.exists():
                    previous_dest.rename(build_dest)
                raise

            await asyncio.to_thread(shutil.rmtree, previous_dest, ignore_errors=True)
            self.logger.log(
                f"[bundle.ui] {kind} build done: dest={build_dest} index_html={(build_dest / 'index.html').exists()}",
                "INFO",
            )

        try:
            await run_once_for_shared_bundle_storage(
                storage_root=storage_root,
                operation=operation,
                signature_path=signature_path,
                signature=signature,
                ready=lambda: (build_dest / "index.html").exists(),
                action=_build_ui,
                logger=self.logger,
                owner_metadata={
                    "bundle_id": bundle_delivery_id,
                    "kind": kind,
                    "src": str(src_path),
                    "dest": str(build_dest),
                },
                lock_wait_seconds=max(1, int(os.environ.get("BUNDLE_UI_BUILD_LOCK_WAIT_SECONDS", "600") or "600")),
                lock_ttl_seconds=max(30, int(os.environ.get("BUNDLE_UI_BUILD_LOCK_TTL_SECONDS", "300") or "300")),
                allow_existing_on_timeout=False,
                allow_existing_while_locked=False,
                log_prefix="[bundle.ui]",
            )
        except TimeoutError as exc:
            self.logger.log(f"[bundle.ui] {kind} build failed: {exc}", "ERROR")
            raise
        except Exception:
            self.logger.log(f"[bundle.ui] {kind} build failed:\n{_tb.format_exc()}", "ERROR")
            raise
        finally:
            for cleanup_path in cleanup_paths:
                await asyncio.to_thread(shutil.rmtree, cleanup_path, ignore_errors=True)

    def _active_ui_widget_aliases(self, widget_cfgs: Any) -> set[str]:
        aliases: set[str] = set()
        if not isinstance(widget_cfgs, dict):
            return aliases
        for alias, raw_cfg in widget_cfgs.items():
            if not isinstance(raw_cfg, dict) or not self._ui_config_enabled(raw_cfg):
                continue
            safe_alias = str(alias or "").strip().replace("/", "_")
            if safe_alias:
                aliases.add(safe_alias)
        return aliases

    def _cleanup_stale_ui_widget_storage(self, *, storage_root: pathlib.Path, active_aliases: set[str]) -> None:
        import shutil

        widgets_root = storage_root / "ui" / "widgets"
        signatures_root = storage_root / ".ui.widgets"

        if widgets_root.exists():
            try:
                for child in widgets_root.iterdir():
                    if child.name in active_aliases:
                        continue
                    if child.is_dir():
                        shutil.rmtree(child, ignore_errors=True)
                        self.logger.log(
                            f"[bundle.ui] stale widget output removed: alias={child.name} path={child}",
                            "INFO",
                        )
                    elif child.is_file():
                        child.unlink(missing_ok=True)
                        self.logger.log(
                            f"[bundle.ui] stale widget file removed: alias={child.name} path={child}",
                            "INFO",
                        )
            except Exception:
                self.logger.log(f"[bundle.ui] stale widget output cleanup failed:\n{traceback.format_exc()}", "WARNING")

        if signatures_root.exists():
            try:
                for sig in signatures_root.iterdir():
                    if not sig.is_file() or not sig.name.endswith(".signature"):
                        continue
                    alias = sig.name[: -len(".signature")]
                    if alias in active_aliases:
                        continue
                    sig.unlink(missing_ok=True)
                    self.logger.log(
                        f"[bundle.ui] stale widget signature removed: alias={alias} path={sig}",
                        "INFO",
                    )
            except Exception:
                self.logger.log(f"[bundle.ui] stale widget signature cleanup failed:\n{traceback.format_exc()}", "WARNING")

    async def _ensure_ui_build(self) -> None:
        """
        Build configured custom UI apps from source folders.

        Supported config:
        - `ui.main_view.src_folder/build_command` -> <bundle_storage_root>/ui
        - `ui.widgets.<alias>.src_folder/build_command`
          -> <bundle_storage_root>/ui/widgets/<alias>
        - optional `shared_sources` on any UI app copies extra source folders
          into the temporary build workspace, for example:
          `shared_sources.memory_widget.src_folder=sdk://context/memory/ui/widget/memories`
          and `shared_sources.memory_widget.target=_shared/memory-widget`.

        Uses a signature that includes source tree metadata to skip rebuilding when nothing changed.
        Bundles can override this method to customise the build behaviour.
        """
        ui_cfg = (self.bundle_props or {}).get("ui") or {}
        main_view = ui_cfg.get("main_view") or {}
        widget_cfgs = self._effective_ui_widget_cfgs()

        storage_root = self.bundle_storage_root()
        if not storage_root:
            self.logger.log("[bundle.ui] build skipped: storage_root unavailable", "WARNING")
            return

        active_widget_aliases = self._active_ui_widget_aliases(widget_cfgs)
        # Synchronous iterdir/rmtree over (EFS) storage; offload so it never blocks
        # the event loop (same hazard as the build materialization).
        await asyncio.to_thread(
            self._cleanup_stale_ui_widget_storage,
            storage_root=storage_root,
            active_aliases=active_widget_aliases,
        )

        if not main_view and not widget_cfgs:
            return

        if isinstance(main_view, dict) and self._ui_config_enabled(main_view):
            await self._ensure_static_ui_app_build(
                kind="main-view",
                cfg=main_view,
                build_dest=storage_root / "ui",
                signature_path=storage_root / ".ui.signature",
                operation="ui-main-view",
            )

        if isinstance(widget_cfgs, dict):
            for alias, raw_cfg in sorted(widget_cfgs.items()):
                if not isinstance(raw_cfg, dict) or not self._ui_config_enabled(raw_cfg):
                    continue
                safe_alias = str(alias or "").strip().replace("/", "_")
                if not safe_alias:
                    continue
                await self._ensure_static_ui_app_build(
                    kind=f"widget:{safe_alias}",
                    cfg=raw_cfg,
                    build_dest=storage_root / "ui" / "widgets" / safe_alias,
                    signature_path=storage_root / ".ui.widgets" / f"{safe_alias}.signature",
                    operation=f"ui-widget-{safe_alias}",
                )

    def bundle_storage_root(self) -> Optional[pathlib.Path]:
        """
        Resolve the shared storage root for this bundle (if configured).
        Uses tenant/project if available so storage is isolated per tenant/project.
        """
        try:
            from kdcube_ai_app.infra.plugin.bundle_storage import storage_for_spec
            tenant = getattr(getattr(self.comm_context, "actor", None), "tenant_id", None)
            project = getattr(getattr(self.comm_context, "actor", None), "project_id", None)
            return storage_for_spec(
                spec=getattr(self.config, "ai_bundle_spec", None),
                tenant=tenant,
                project=project,
                ensure=True,
            )
        except Exception:
            return None

    def _bundle_runtime_scope(self) -> tuple[str, str, str]:
        bundle_spec = getattr(self.config, "ai_bundle_spec", None)
        bundle_id = str(getattr(bundle_spec, "id", None) or self.BUNDLE_ID or "").strip()
        tenant = str(getattr(getattr(self.comm_context, "actor", None), "tenant_id", None) or "").strip()
        project = str(getattr(getattr(self.comm_context, "actor", None), "project_id", None) or "").strip()
        return bundle_id, tenant, project

    def get_local_sidecar(self, name: str) -> Optional[LocalSidecarHandle]:
        bundle_id, tenant, project = self._bundle_runtime_scope()
        if not bundle_id:
            return None
        return get_runtime_local_sidecar(
            bundle_id=bundle_id,
            tenant=tenant,
            project=project,
            name=name,
        )

    def ensure_local_sidecar(
        self,
        *,
        name: str,
        command: list[str] | tuple[str, ...],
        cwd: str | os.PathLike[str] | None = None,
        env: Optional[Dict[str, Any]] = None,
        host: str = "127.0.0.1",
        port: Optional[int] = 0,
        ready_path: Optional[str] = None,
        ready_timeout_sec: float = 30.0,
        startup_fingerprint: Optional[str] = None,
        runtime_metadata: Optional[Dict[str, Any]] = None,
    ) -> LocalSidecarHandle:
        """
        Ensure a process-local sidecar service is running for this bundle scope.

        The sidecar is shared only within the current proc worker for the
        bundle/tenant/project triple and is terminated automatically during proc
        lifespan shutdown.
        """
        bundle_id, tenant, project = self._bundle_runtime_scope()
        if not bundle_id:
            raise RuntimeError("Bundle id is unavailable for local sidecar startup")

        bundle_root = self._bundle_root()
        storage_root = self.bundle_storage_root()
        merged_env: Dict[str, Any] = {
            "KDCUBE_BUNDLE_ID": bundle_id,
            "KDCUBE_TENANT": tenant,
            "KDCUBE_PROJECT": project,
        }
        if bundle_root:
            merged_env["KDCUBE_BUNDLE_ROOT"] = bundle_root
        if storage_root:
            merged_env["KDCUBE_BUNDLE_STORAGE_ROOT"] = str(storage_root)
        if env:
            merged_env.update(env)

        effective_cwd = cwd or bundle_root
        return ensure_runtime_local_sidecar(
            bundle_id=bundle_id,
            tenant=tenant,
            project=project,
            name=name,
            command=list(command),
            cwd=effective_cwd,
            env={str(k): str(v) for k, v in merged_env.items() if v is not None},
            host=host,
            port=port,
            ready_path=ready_path,
            ready_timeout_sec=ready_timeout_sec,
            startup_fingerprint=startup_fingerprint,
            runtime_metadata=runtime_metadata,
        )

    def stop_local_sidecar(self, name: str) -> None:
        bundle_id, tenant, project = self._bundle_runtime_scope()
        if not bundle_id:
            return
        stop_runtime_local_sidecar(
            bundle_id=bundle_id,
            tenant=tenant,
            project=project,
            name=name,
        )

    def update_local_sidecar_runtime_metadata(
        self,
        name: str,
        *,
        runtime_metadata: Optional[Dict[str, Any]] = None,
    ) -> Optional[LocalSidecarHandle]:
        bundle_id, tenant, project = self._bundle_runtime_scope()
        if not bundle_id:
            return None
        return update_runtime_local_sidecar_runtime_metadata(
            bundle_id=bundle_id,
            tenant=tenant,
            project=project,
            name=name,
            runtime_metadata=runtime_metadata or {},
        )

    @staticmethod
    def get_prop_path(data: Dict[str, Any], path: str, default: Any = None) -> Any:
        if not path:
            return default
        cur: Any = data
        for part in path.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return default
            cur = cur[part]
        return cur

    def bundle_prop(self, path: str, default: Any = None) -> Any:
        return self.get_prop_path(self.bundle_props or {}, path, default)

    def _deep_merge_props(self, base: Dict[str, Any], patch: Dict[str, Any]) -> Dict[str, Any]:
        merged: Dict[str, Any] = dict(base or {})
        for key, value in (patch or {}).items():
            base_value = merged.get(key)
            if isinstance(base_value, dict) and isinstance(value, dict):
                merged[key] = self._deep_merge_props(base_value, value)
            else:
                merged[key] = value
        return merged

    def _apply_bundle_props_overrides(self) -> None:
        """
        Apply runtime overrides from bundle props (Redis / admin UI / bundles.yaml).
        These are evaluated after refresh_bundle_props() and may override
        configuration-based defaults for this bundle instance.

        Platform-interpreted paths only. Bundle-specific config application
        belongs in the public :meth:`on_apply_props` template hook — do not
        override this method in bundle code.
        """
        props = self.bundle_props or {}

        role_models = self.get_prop_path(props, "role_models")
        changed = False
        if isinstance(role_models, dict) and role_models:
            self.config.set_role_models({**(self.config.role_models or {}), **role_models})
            changed = True

        embedding = self.get_prop_path(props, "embedding")
        if isinstance(embedding, dict) and embedding:
            self.config.set_embedding(embedding)
            changed = True

        # Locally served models: `services.llm.custom` is a reserved
        # platform-interpreted prop — the shared endpoint and optional
        # per-model serving overrides configure the platform's own
        # Config/model-router state, exactly like role_models. The
        # gateway key is NOT read here: it is a bundle secret
        # (services.llm.custom.api_key) resolved at the construction moment
        # by resolve_config_request_secrets.
        custom_llm = self.get_prop_path(props, "services.llm.custom")
        if isinstance(custom_llm, dict) and custom_llm:
            endpoint = str(custom_llm.get("endpoint") or "").strip()
            if endpoint and (
                self.config.custom_model_endpoint != endpoint
                or not self.config.use_custom_endpoint
            ):
                self.config.custom_model_endpoint = endpoint
                self.config.use_custom_endpoint = True
                changed = True
            try:
                parsed_num_ctx = int(custom_llm.get("num_ctx") or 0)
            except (TypeError, ValueError):
                parsed_num_ctx = 0
            num_ctx = parsed_num_ctx if parsed_num_ctx > 0 else None
            if getattr(self.config, "custom_model_num_ctx", None) != num_ctx:
                self.config.custom_model_num_ctx = num_ctx
                changed = True
            raw_models = custom_llm.get("model_overrides") or {}
            if isinstance(raw_models, Mapping):
                previous = dict(getattr(self.config, "custom_model_overrides", None) or {})
                self.config.set_custom_model_overrides(raw_models)
                if self.config.custom_model_overrides != previous:
                    changed = True

        if changed and hasattr(self, "models_service"):
            self._rebuild_models_service()

    async def on_apply_props(self, props: Dict[str, Any]) -> bool | None:
        """
        Public template hook for bundle-specific config application.

        Called on every props application, on every surface — the turn door's
        ``refresh_bundle_props(...)`` and the REST/widget/MCP/local-operation
        apply paths alike — AFTER the platform has merged effective props and
        applied the platform-interpreted paths (``role_models``, ``embedding``,
        ``services.llm.custom``) — the one moment a bundle may map its own
        props onto runtime objects such as ``self.config``. Async, so secrets
        and other awaitable lookups are
        available; no ``super()`` call is required (the base implementation
        is a no-op); return ``True`` when the change must rebuild the models
        service and the base takes care of it.

        Do not override ``_apply_bundle_props_overrides`` for this — that
        method is platform-internal, synchronous, and forgetting its
        ``super()`` call silently disables role_models/embedding application.
        """
        return None

    async def _invoke_on_apply_props(self) -> None:
        # Props are applied on every request on the REST, MCP and widget paths.
        # An app that keeps the base no-op hook gets nothing from the call, so
        # it skips the deep copy of its whole props tree as well.
        if type(self).on_apply_props is BaseEntrypoint.on_apply_props:
            return
        changed = await self.on_apply_props(copy.deepcopy(self.bundle_props or {}))
        if changed and hasattr(self, "models_service"):
            self._rebuild_models_service()

    def _sync_runtime_ctx_bundle_props(self) -> None:
        runtime_ctx = getattr(self, "runtime_ctx", None)
        if runtime_ctx is None:
            return
        raw = self.get_prop_path(self.bundle_props or {}, "execution.runtime", default=None)
        if raw is None:
            raw = self.get_prop_path(self.bundle_props or {}, "exec_runtime")
        runtime_ctx.bundle_props = copy.deepcopy(self.bundle_props or {})
        runtime_ctx.exec_runtime = copy.deepcopy(normalize_exec_runtime_config(raw))

    async def refresh_bundle_props(
        self,
        *,
        state: Dict[str, Any],
        notify: bool = True,
        reason: str = "refresh_bundle_props",
        updated_by: Optional[str] = None,
        source: Optional[str] = None,
    ) -> Dict[str, Any]:
        # The snapshot only feeds on_props_changed, so a silent refresh (the
        # Data Bus worker refreshes before every handler with notify=False)
        # skips the deep copy.
        previous_props = copy.deepcopy(self.bundle_props or {}) if notify else None
        defaults = dict(self.bundle_props_defaults or {})
        if not self.kv_cache and not self.redis:
            self.bundle_props = defaults
            self._apply_bundle_props_overrides()
            await self._invoke_on_apply_props()
            self._sync_runtime_ctx_bundle_props()
            if notify and previous_props != self.bundle_props:
                await self.on_props_changed(
                    previous_props=previous_props,
                    current_props=copy.deepcopy(self.bundle_props),
                    reason=reason,
                    tenant=state.get("tenant"),
                    project=state.get("project"),
                    updated_by=updated_by,
                    source=source,
                )
            return self.bundle_props

        tenant = state.get("tenant")
        project = state.get("project")
        if not tenant or not project:
            self.bundle_props = defaults
            self._sync_runtime_ctx_bundle_props()
            if notify and previous_props != self.bundle_props:
                await self.on_props_changed(
                    previous_props=previous_props,
                    current_props=copy.deepcopy(self.bundle_props),
                    reason=reason,
                    tenant=tenant,
                    project=project,
                    updated_by=updated_by,
                    source=source,
                )
            return self.bundle_props

        bundle_id = getattr(getattr(self.config, "ai_bundle_spec", None), "id", None)
        if not bundle_id:
            self.bundle_props = defaults
            self._sync_runtime_ctx_bundle_props()
            if notify and previous_props != self.bundle_props:
                await self.on_props_changed(
                    previous_props=previous_props,
                    current_props=copy.deepcopy(self.bundle_props),
                    reason=reason,
                    tenant=tenant,
                    project=project,
                    updated_by=updated_by,
                    source=source,
                )
            return self.bundle_props

        from kdcube_ai_app.infra import namespaces

        key = namespaces.CONFIG.BUNDLES.PROPS_KEY_FMT.format(
            tenant=tenant,
            project=project,
            bundle_id=bundle_id,
        )
        overrides: Dict[str, Any] = {}
        if self.redis is not None:
            from kdcube_ai_app.infra.plugin.bundle_store import get_bundle_props as _get_bundle_props
            overrides = await _get_bundle_props(
                self.redis,
                tenant=tenant,
                project=project,
                bundle_id=bundle_id,
            )
        if not overrides and self.kv_cache:
            overrides = await self.kv_cache.get_json(key) or {}
        if overrides:
            defaults = self._deep_merge_props(defaults, overrides)

        self.bundle_props = defaults
        self._apply_bundle_props_overrides()
        await self._invoke_on_apply_props()
        self._sync_runtime_ctx_bundle_props()
        if notify and previous_props != self.bundle_props:
            await self.on_props_changed(
                previous_props=previous_props,
                current_props=copy.deepcopy(self.bundle_props),
                reason=reason,
                tenant=tenant,
                project=project,
                updated_by=updated_by,
                source=source,
            )
        return self.bundle_props

    @property
    def comm(self) -> ChatCommunicator:
        comm_cv = getattr(self, "_comm_cv", None)
        bound_comm = comm_cv.get() if comm_cv is not None else _REQUEST_LOCAL_UNSET
        if bound_comm is not _REQUEST_LOCAL_UNSET:
            if bound_comm is not None:
                return bound_comm
        elif getattr(self, "_comm", None):
            return self._comm

        current_comm_context = self.comm_context
        if not current_comm_context:
            raise RuntimeError("Workflow cannot build communicator: task missing")
        built = build_comm_from_comm_context(
            current_comm_context,
            relay=build_relay_from_env(),
            event_filter=self._event_filter,
        )
        if bound_comm is not _REQUEST_LOCAL_UNSET:
            if comm_cv is not None:
                comm_cv.set(built)
        else:
            self._comm = built
        return built

    @classmethod
    def project_app_state(cls, state: Dict[str, Any]) -> Dict[str, Any]:
        out = {"context": {"bundle": cls.BUNDLE_ID}}
        for k in APP_STATE_KEYS:
            out[k] = json_safe(state.get(k))
        return out

    @staticmethod
    def user_type_from_comm_ctx(comm: ChatCommunicator) -> str:
        user_obj = (comm.service or {}).get("user_obj") or {}
        return user_obj.get("user_type") or "anonymous"

    def _current_agent_id(self) -> str:
        try:
            runtime_agent_id = getattr(getattr(self, "runtime_ctx", None), "agent_id", None)
            comm_agent_id = getattr(getattr(getattr(self, "comm_context", None), "event", None), "agent_id", None)
            service_agent_id = None
            try:
                service_agent_id = (getattr(self, "comm", None).service or {}).get("agent_id")
            except Exception:
                service_agent_id = None
            return normalize_agent_id(
                runtime_agent_id or comm_agent_id or service_agent_id,
                default=DEFAULT_REACT_AGENT_ID,
            )
        except Exception:
            return DEFAULT_REACT_AGENT_ID

    @staticmethod
    def create_initial_state(payload: Dict[str, Any]) -> Dict[str, Any]:
        agent_id = normalize_agent_id(payload.get("agent_id"), default=DEFAULT_REACT_AGENT_ID)
        return {
            "request_id": payload.get("request_id") or _mid("req"),
            "tenant": payload.get("tenant"),
            "project": payload.get("project"),
            "user": payload.get("user"),
            "identity_authority": dict(payload.get("identity_authority") or {}) if isinstance(payload.get("identity_authority"), Mapping) else {},
            "agent_id": agent_id,
            "session_id": payload.get("session_id"),
            "conversation_id": payload.get("conversation_id"),
            "external_events": payload.get("external_events") or [],
            "step_logs": [],
            "start_time": time.time(),
        }

    def set_state(self, state: Dict[str, Any]) -> None:
        self._app_state = dict(state or {})
        self._turn_id = self._app_state.get("turn_id")

    async def execute_core(self, *, state: Dict[str, Any], thread_id: str, params: Dict[str, Any]):
        raise NotImplementedError("execute_core() must be implemented by subclasses")

    def _events_record_config(self, section: str) -> dict:
        """Resolve events.record.<section> config: field-level merge of assembly defaults and bundle props.

        Assembly sets the platform baseline. Bundle props override individual fields
        (enabled, selector) without replacing the entire section. selector is replaced
        as a whole when present in bundle props — lists are not concatenated.
        """
        from kdcube_ai_app.apps.chat.sdk.config_scopes import _load_assembly_plain
        assembly = _load_assembly_plain(f"events.record.{section}") or {}
        bundle = self.get_prop_path(self.bundle_props or {}, f"events.record.{section}") or {}
        if not bundle:
            return assembly
        return {**assembly, **bundle}

    def _persist_events_config(self) -> dict:
        return self._events_record_config("persist")

    def _telemetry_events_config(self) -> dict:
        return self._events_record_config("telemetry")

    def _persist_event_types(self) -> list[str]:
        cfg = self._persist_events_config()
        selector = cfg.get("selector")
        if isinstance(selector, list) and selector:
            return [str(t) for t in selector if t]
        return list(self._PERSIST_EVENTS_DEFAULT)

    def _persist_events_enabled(self) -> bool:
        cfg = self._persist_events_config()
        v = cfg.get("enabled")
        if v is None:
            return self._PERSIST_EVENTS_ENABLED_DEFAULT
        return bool(v)

    def _telemetry_event_types(self) -> list[str]:
        from kdcube_ai_app.apps.chat.sdk.comm.sink.telemetry import STATS_COMM_EVENT_TYPES
        cfg = self._telemetry_events_config()
        selector = cfg.get("selector")
        if isinstance(selector, list) and selector:
            return [str(t) for t in selector if t]
        return list(STATS_COMM_EVENT_TYPES)

    def _telemetry_events_enabled(self) -> bool:
        cfg = self._telemetry_events_config()
        v = cfg.get("enabled")
        if v is None:
            return self._TELEMETRY_EVENTS_ENABLED_DEFAULT
        return bool(v)

    def _build_telemetry_selector(self) -> dict:
        """Build a comm recording selector from events.record.telemetry config."""
        from kdcube_ai_app.apps.chat.sdk.comm.sink.telemetry import STATS_COMM_DATA_KEYS
        return {
            "include": {"types": self._telemetry_event_types()},
            "privacy": {"data_keys": STATS_COMM_DATA_KEYS},
        }

    def _conversation_event_types(self) -> list[str]:
        """Dynamic conversation-object event types to capture full-payload for
        reload (citations, steps, followups). Bundle props may override via
        events.record.persist.conversation_selector."""
        cfg = self._persist_events_config()
        selector = cfg.get("conversation_selector")
        if isinstance(selector, list):
            return [str(t) for t in selector if t]
        return list(self._CONVERSATION_EVENTS_DEFAULT)

    def _start_persist_events_recording(self) -> None:
        if not self._persist_events_enabled():
            return
        step_types = self._persist_event_types()
        if not step_types:
            return
        from kdcube_ai_app.apps.chat.sdk.comm.sink.telemetry import STATS_COMM_DATA_KEYS
        # Economics/timing events — stats-only privacy (the $ badge + elapsed time).
        self.comm.record(
            {
                "include": {"types": step_types},
                "privacy": {"data_keys": STATS_COMM_DATA_KEYS + ["elapsed_ms"]},
            },
            scope={"owner": "persist_events"},
        )
        # Dynamic conversation objects (citations/steps/followups) — FULL payload,
        # no stats privacy, so the refs/metadata survive to replay on reload. Only
        # persisted for framework-neutral turns (see `_save_events_artifact`), so a
        # React turn — whose rich turn log already carries these — never double-renders.
        conv_types = self._conversation_event_types()
        if conv_types:
            self.comm.record(
                {"include": {"types": conv_types}},
                scope={"owner": "persist_conversation_events"},
            )

    async def pre_run_hook(self, *, state: Dict[str, Any]) -> None:
        self._start_persist_events_recording()

    async def post_run_hook(self, *, state: Dict[str, Any], result: Dict[str, Any]) -> None:
        return None

    async def on_turn_completed(
        self,
        *,
        state: Dict[str, Any],
        result: Optional[Dict[str, Any]] = None,
        error: Optional[BaseException] = None,
        status: str = "completed",
        reason: Optional[str] = None,
        **kwargs,
    ) -> None:
        """
        Optional per-turn finalization hook.

        The proc runner calls this after the bundle handler exits, errors, or is
        cancelled. Keep implementations fast and idempotent (overrides chain
        ``super()``); platform cleanup such as browser-session cleanup also
        runs independently.
        """
        await self._report_failed_subagent_turn(
            status=status,
            error=error,
            reason=reason,
            comm_context=kwargs.get("comm_context"),
        )
        return None

    async def _report_failed_subagent_turn(
        self,
        *,
        status: str,
        error: Optional[BaseException],
        reason: Optional[str],
        comm_context: Any = None,
    ) -> None:
        """A subagent charter turn that dies BEFORE its workflow reports —
        e.g. an economics denial raised inside run(), ahead of any workflow
        construction — still authors ``subagent.failed`` to the parent lane
        with the denial reason. Failures are authored, never silenced.

        Turns whose workflow already reported (converged or failed) are
        skipped via the process-local published registry; cancelled turns
        stay quiet (the inflight recovery requeues them)."""
        if status != "error" or error is None:
            return
        try:
            from kdcube_ai_app.apps.chat.sdk.solutions.react.subagents.child_turn import (
                charter_turn_context,
                completion_already_published,
                publish_child_completion,
            )

            payload = comm_context or self.comm_context
            context = charter_turn_context(payload)
            if context is None:
                return
            routing = getattr(payload, "routing", None)
            child_conversation_id = (
                str(getattr(routing, "conversation_id", "") or "")
                or context.child_conversation_id
            )
            child_turn_id = (
                str(getattr(routing, "turn_id", "") or "") or context.child_turn_id
            )
            if completion_already_published(child_conversation_id, child_turn_id):
                return
            redis = getattr(self, "redis", None)
            if redis is None:
                self.logger.log(
                    "[react.subagents] cannot author subagent.failed for a denied "
                    "charter turn: redis unavailable",
                    "ERROR",
                )
                return
            failure_reason = str(error) or str(reason or "") or "turn failed before running"
            await publish_child_completion(
                redis=redis,
                runtime_ctx=None,
                context=context,
                child_payload=payload,
                ok=False,
                reason=failure_reason,
            )
            self.logger.log(
                f"[react.subagents] authored subagent.failed for a turn that died "
                f"before its workflow reported: conversation={child_conversation_id} "
                f"reason={failure_reason!r}",
                "WARNING",
            )
        except Exception:
            self.logger.log(
                "[react.subagents] failed-turn report failed\n" + traceback.format_exc(),
                "ERROR",
            )

    async def report_turn_error(
        self,
        *,
        state: Dict[str, Any],
        exc: Exception,
        title: str = "Turn Error",
        step: str = "turn",
        agent: str = "turn.error",
        final_answer: Optional[str] = "An error occurred.",
    ) -> None:
        """
        Emit a user-visible error envelope and preserve turn-level error state.

        This is intended for bundle-local failures so the client receives a
        proper `chat.error` event instead of only a diagnostic step.
        """
        if isinstance(exc, EconomicsLimitException):
            raise exc

        message = str(exc)
        traceback_text = "".join(
            traceback.format_exception(type(exc), exc, exc.__traceback__)
        )
        self.logger.log(traceback_text, "ERROR")

        state["error_message"] = message
        if final_answer and not state.get("final_answer"):
            state["final_answer"] = final_answer

        payload = {
            "error": message,
            "error_message": message,
            "error_type": type(exc).__name__,
        }

        error_emitted = False
        try:
            await self.comm.error(
                message=message,
                data=payload,
                agent=agent,
                step=step,
                title=title,
            )
            error_emitted = True
        except Exception as emit_exc:
            emit_traceback = "".join(
                traceback.format_exception(
                    type(emit_exc), emit_exc, emit_exc.__traceback__
                )
            )
            self.logger.log(
                f"Failed to emit chat.error for bundle failure:\n{emit_traceback}",
                "ERROR",
            )

        if not error_emitted:
            try:
                await self.comm.step(
                    step=step,
                    status="error",
                    title=title,
                    data=payload,
                    markdown=f"**Error:** {message}",
                )
            except Exception as emit_exc:
                emit_traceback = "".join(
                    traceback.format_exception(
                        type(emit_exc), emit_exc, emit_exc.__traceback__
                    )
                )
                self.logger.log(
                    f"Failed to emit diagnostic chat.step for bundle failure:\n{emit_traceback}",
                    "ERROR",
                )

    @on_reactive_event
    async def run(self, **params) -> Dict[str, Any]:
        state = dict(getattr(self, "_app_state", {}) or {})
        self._turn_id = self._turn_id or _mid("turn")
        state["turn_id"] = self._turn_id
        if "external_events" in params:
            state["external_events"] = params.get("external_events") or []

        # Framework-neutral conversation recording: start each turn with a clean
        # "no turn log written yet" flag. Whoever persists a turn log this turn —
        # the React workflow's finish_turn, or the fallback at the end of run() —
        # marks it; the fallback records a minimal log only when nothing else did.
        from kdcube_ai_app.apps.chat.sdk.solutions.conversation.record import (
            reset_turn_log_recorded,
            reset_turn_error_surfaced,
        )
        reset_turn_log_recorded()
        reset_turn_error_surfaced()

        tenant = state.get("tenant")
        project = state.get("project")
        user_id = state.get("user") or state.get("fingerprint")
        accounting_label = "anonymous" if not user_id or user_id == "anonymous" else "registered"
        thread_id = state.get("conversation_id") or state.get("session_id") or "default"
        turn_id = state.get("turn_id")
        agent_id = normalize_agent_id(
            state.get("agent_id")
            or getattr(getattr(getattr(self, "comm_context", None), "event", None), "agent_id", None),
            default=DEFAULT_REACT_AGENT_ID,
        )
        state["agent_id"] = agent_id
        bundle_id = str(getattr(getattr(self.config, "ai_bundle_spec", None), "id", "") or getattr(self, "BUNDLE_ID", "") or "")
        request_id = (
            state.get("request_id")
            or getattr(getattr(getattr(self, "comm_context", None), "request", None), "request_id", None)
            or _mid("req")
        )
        timezone = (
            state.get("timezone")
            or getattr(getattr(getattr(self, "comm_context", None), "user", None), "timezone", None)
        )
        tenant = tenant or getattr(self.config, "tenant", None) or self.settings.TENANT
        project = project or getattr(self.config, "project", None) or self.settings.PROJECT

        from kdcube_ai_app.infra.accounting import AccountingSystem, _get_storage, with_accounting

        storage = _get_storage()
        if storage is None or storage.__class__.__name__ == "NoOpAccountingStorage":
            AccountingSystem.init_storage(create_storage_backend(get_settings().STORAGE_PATH), enabled=True)

        async with with_accounting(
            bundle_id or "chat.orchestrator",
            user_id=user_id,
            session_id=state.get("session_id") or thread_id,
            user_type=accounting_label,
            tenant_id=tenant,
            project_id=project,
            request_id=request_id,
            app_bundle_id=bundle_id,
            agent_id=agent_id,
            timezone=timezone,
            conversation_id=thread_id,
            turn_id=turn_id,
            metadata={
                "conversation_id": thread_id,
                "turn_id": turn_id,
                "bundle_id": bundle_id,
                "agent_id": agent_id,
                "entrypoint": self.__class__.__name__,
            },
        ):
            await self.refresh_bundle_props(state=state)
            await self.pre_run_hook(state=state)

            # This @on_reactive_event door owns finalizing the reactive-event
            # lane reservation the wakeup dispatch set. The release is a
            # state-conditional invariant that lives in reactive_lane; it runs on
            # SUCCESS and ERROR, and is inert when execute_core already released
            # the lane itself (the ReAct/BaseWorkflow path) — no agent-type check.
            # Skipped on cancel so a cancelled turn stays on the recovery path.
            turn_cancelled = False
            try:
                result = await self.execute_core(state=state, thread_id=thread_id, params=params)
                result = result or {}

                usage_from = datetime.utcnow().date().isoformat()
                await self.run_accounting(
                    tenant=tenant,
                    project=project,
                    user_id=user_id,
                    user_type=accounting_label,
                    thread_id=thread_id,
                    turn_id=turn_id,
                    usage_from=usage_from,
                )

                await self.post_run_hook(state=state, result=result)
                await self._record_turn_log_fallback(
                    result=result,
                    state=state,
                    tenant=tenant,
                    project=project,
                    user_id=user_id,
                    user_type=accounting_label,
                    thread_id=thread_id,
                    turn_id=turn_id,
                    bundle_id=bundle_id,
                    agent_id=agent_id,
                )
                return self.project_app_state(result)
            except asyncio.CancelledError:
                turn_cancelled = True
                raise
            except EconomicsLimitException:
                # Economics denials carry their own client event + processor
                # contract; leave them untouched.
                raise
            except Exception as e:
                # Backstop: a turn that raised without surfacing its own failure
                # (e.g. a non-React execute_core) gets a user-visible chat.error
                # and a FAILED turn-log so it saves + reloads as an error turn.
                # Inert when the framework already surfaced (React marks the flag).
                await self._surface_turn_failure(
                    state=state,
                    exc=e,
                    tenant=tenant,
                    project=project,
                    user_id=user_id,
                    user_type=accounting_label,
                    thread_id=thread_id,
                    turn_id=turn_id,
                    bundle_id=bundle_id,
                    agent_id=agent_id,
                )
                raise
            finally:
                if not turn_cancelled:
                    await finalize_reactive_event_lane(
                        redis=getattr(self, "redis", None),
                        comm_context=self.comm_context,
                        turn_id=str(turn_id or ""),
                        consumed_event_ids=folded_external_events_message_ids(state),
                    )

    async def _record_turn_log_fallback(
        self,
        *,
        result: Dict[str, Any],
        state: Optional[Dict[str, Any]] = None,
        tenant: Optional[str],
        project: Optional[str],
        user_id: Optional[str],
        user_type: str,
        thread_id: str,
        turn_id: Optional[str],
        bundle_id: str,
        agent_id: Optional[str],
    ) -> None:
        """Record a minimal turn log when nothing else did this turn.

        The React workflow writes a rich turn log at finish_turn; a bundle that
        serves turns with any other framework via ``execute_core`` writes none,
        so its assistant answer would leave no fetchable conversation record.
        This is the framework-neutral fallback: the platform (this app base)
        records a minimal ``assistant.completion`` log for any turn that produced
        a final answer without recording one. It runs in the turn's own async
        context, so the per-turn flag set by whoever wrote a log is visible here;
        it is a no-op when a log already exists or there is no answer. Recording
        never fails the turn.
        """
        from kdcube_ai_app.apps.chat.sdk.solutions.conversation.record import (
            record_minimal_turn_log_if_absent,
            turn_log_was_recorded,
        )

        _already = turn_log_was_recorded()
        final_answer = str((result or {}).get("final_answer") or "").strip()
        # First-turn conversation title (set on `result`/`state` by a bundle's
        # execute_core). Threaded through so the recorder persists it onto the
        # conversation timeline the conversation list reads. Empty on later turns.
        # The title may be stashed on either side: a rich harness returns it on
        # `result`, while a run-to-completion turn names the conversation BEFORE
        # the agent runs (so the name survives a failed turn) and leaves it on
        # `state`. Reading only one of the two is why hosted-runtime
        # conversations listed as "Untitled conversation" while their live header
        # showed the generated name.
        conversation_title = str(
            (result or {}).get("conversation_title")
            or (state or {}).get("conversation_title")
            or ""
        ).strip()
        try:
            self.logger.log(
                f"[turn-log-fallback] enter conversation={thread_id} turn={turn_id} "
                f"already_recorded={_already} final_answer_len={len(final_answer)} "
                f"title={conversation_title!r} pg_pool={'set' if self.pg_pool else 'NONE'}",
                "INFO",
            )
        except Exception:
            pass
        if _already:
            return
        if not final_answer:
            return
        # So a run-to-completion turn reloads like React: recover the user's message,
        # its attachments, and any assistant-hosted files from the turn's inputs/outputs
        # and record them as turn-log blocks (the reload reader rebuilds the user bubble
        # + file cards from these). All best-effort — never fail the turn on recovery.
        user_prompt_text = ""
        user_event_type = "event.user.prompt"
        user_attachments: list = []
        user_events: list = []
        user_messages: list = []
        batch_id = ""
        assistant_files: list = []
        try:
            from kdcube_ai_app.apps.chat.sdk.protocol import (
                external_events_text,
                hosted_external_event_attachments,
            )
            events = [e for e in ((state or {}).get("external_events") or []) if isinstance(e, dict)]
            user_prompt_text = external_events_text(events) or ""
            # EVERY message this turn folded, not just the first. A turn now
            # carries the messages that queued while the previous one ran, and
            # each was its own bubble when it was sent — recording one would
            # make the rest disappear on reload after having been read live.
            from kdcube_ai_app.apps.chat.sdk.solutions.conversation.record import (
                user_messages_from_folded_events,
            )
            user_messages = user_messages_from_folded_events(
                events, fallback_text=user_prompt_text,
            )
            for event in events:
                event_type = str(event.get("type") or "").strip()
                if event_type in {"event.user.prompt", "event.user.followup", "event.user.steer"}:
                    user_event_type = event_type
                    break
            user_attachments = list(hosted_external_event_attachments(events) or [])
            # The CONTEXT OBJECTS the user sent with the message — a pinned post,
            # a canvas object, anything a surface attached. They arrive as events
            # and are recorded AS EVENTS, so the reloaded chip is the live thing
            # again: it carries its own ref and opens through the same resolver.
            # Recording a summary instead would reload as prose nobody can click.
            user_events = list(events)
            for event in events:
                candidate = str(event.get("batch_id") or (event.get("payload") or {}).get("batch_id") or "").strip()
                if candidate:
                    batch_id = candidate
                    break
            try:
                event_types = [str(e.get("type") or "") for e in events]
                self.logger.log(
                    f"[turn-log-fallback] recovered user input conversation={thread_id} turn={turn_id} "
                    f"events={len(events)} event_types={json.dumps(event_types[:12], ensure_ascii=False)} "
                    f"user_event_type={user_event_type} prompt_len={len(user_prompt_text)} "
                    f"messages={len(user_messages)} "
                    f"attachments={len(user_attachments)} batch_id={batch_id or '-'}",
                    "INFO",
                )
            except Exception:
                pass
        except Exception:
            user_prompt_text, user_event_type, user_attachments, user_events = user_prompt_text, user_event_type, [], []
        # Assistant files: a bundle that hosts files (e.g. code exec) surfaces them on
        # `state["hosted_files"]` or `result["files"]` (compact rows: rn/hosted_uri/
        # logical_path/mime/filename).
        try:
            raw_files = (state or {}).get("hosted_files") or (result or {}).get("files") or []
            assistant_files = [f for f in raw_files if isinstance(f, dict)]
        except Exception:
            assistant_files = []
        from kdcube_ai_app.apps.chat.sdk.runtime.harness.timeline.contributions import (
            staged_turn_summary,
        )

        turn_summary_contribution = staged_turn_summary(
            state,
            turn_id=str(turn_id or ""),
        )
        try:
            client = await self.get_ctx_client()
            if client is None:
                try:
                    self.logger.log(
                        f"[turn-log-fallback] SKIP no ctx client "
                        f"(pg_pool={'set' if self.pg_pool else 'NONE'}) conversation={thread_id}",
                        "WARNING",
                    )
                except Exception:
                    pass
                return
            wrote_turn_log = await record_minimal_turn_log_if_absent(
                conversation_client=client,
                tenant=tenant,
                project=project,
                user=user_id,
                user_type=user_type,
                conversation_id=thread_id,
                turn_id=turn_id,
                bundle_id=bundle_id,
                agent_id=agent_id,
                final_answer=final_answer,
                steps=(result or {}).get("step_logs") or None,
                conversation_title=conversation_title or None,
                user_prompt_text=user_prompt_text,
                user_event_type=user_event_type,
                user_attachments=user_attachments,
                user_events=user_events,
                user_messages=user_messages,
                batch_id=batch_id,
                assistant_files=assistant_files,
                turn_summary_contribution=turn_summary_contribution,
            )
            try:
                self.logger.log(
                    f"[turn-log-fallback] recorded conversation={thread_id} turn={turn_id} "
                    f"wrote={wrote_turn_log} user_event_type={user_event_type} "
                    f"prompt_len={len(user_prompt_text)} attachments={len(user_attachments)} "
                    f"summary={bool(turn_summary_contribution)} "
                    f"title={conversation_title!r}",
                    "INFO",
                )
            except Exception:
                pass
        except Exception:
            try:
                self.logger.log(
                    f"Framework-neutral turn-log recording failed "
                    f"(conversation={thread_id} turn={turn_id})",
                    "WARNING",
                )
            except Exception:
                pass

    async def _surface_turn_failure(
        self,
        *,
        state: Dict[str, Any],
        exc: BaseException,
        tenant: Optional[str],
        project: Optional[str],
        user_id: Optional[str],
        user_type: str,
        thread_id: str,
        turn_id: Optional[str],
        bundle_id: str,
        agent_id: Optional[str],
    ) -> None:
        """Backstop for a turn that raised without surfacing its own failure.

        A non-React ``execute_core`` (LangGraph, raw calls) that crashes
        propagates a bare exception: the processor logs it but returns a silent
        error result, so the client sees a blank "completed" turn and the
        conversation saves nothing. This backstop emits the platform's
        user-visible ``chat.error`` (via :meth:`report_turn_error`, the same
        convention React uses) and records a minimal FAILED turn log so the turn
        reloads as an error.

        It is inert for a turn that already surfaced its own failure: the
        React/BaseWorkflow error handler emits its ``chat.error`` and rolls the
        turn back, marking the per-turn flag — the backstop then stays out of the
        way (no double emit, no re-recording a rolled-back turn). Cancellations
        and economics denials keep their own paths and are never handled here.
        Never fails the turn.
        """
        from kdcube_ai_app.apps.chat.sdk.solutions.conversation.record import (
            mark_turn_error_surfaced,
            turn_error_was_surfaced,
        )

        if isinstance(exc, (asyncio.CancelledError, EconomicsLimitException)):
            return
        if turn_error_was_surfaced():
            return

        report_exc = exc if isinstance(exc, Exception) else RuntimeError(str(exc))
        try:
            await self.report_turn_error(state=state, exc=report_exc, title="Turn Error")
        except EconomicsLimitException:
            raise
        except Exception:
            try:
                self.logger.log(
                    "Turn-failure backstop failed to emit chat.error\n"
                    + traceback.format_exc(),
                    "ERROR",
                )
            except Exception:
                pass
        mark_turn_error_surfaced()

        await self._record_failed_turn_log(
            exc=exc,
            state=state,
            tenant=tenant,
            project=project,
            user_id=user_id,
            user_type=user_type,
            thread_id=thread_id,
            turn_id=turn_id,
            bundle_id=bundle_id,
            agent_id=agent_id,
        )

    async def _record_failed_turn_log(
        self,
        *,
        exc: BaseException,
        state: Optional[Dict[str, Any]] = None,
        tenant: Optional[str],
        project: Optional[str],
        user_id: Optional[str],
        user_type: str,
        thread_id: str,
        turn_id: Optional[str],
        bundle_id: str,
        agent_id: Optional[str],
    ) -> None:
        """Record a minimal FAILED turn log when nothing else did this turn.

        The failure sibling of :meth:`_record_turn_log_fallback`: persists the
        error as an ``assistant.completion`` block (marked ``error``) so a crashed
        turn is still saved and reloadable as an errored turn. No-op when a log
        already exists. Recording never fails the turn.
        """
        from kdcube_ai_app.apps.chat.sdk.solutions.conversation.record import (
            record_error_turn_log_if_absent,
            turn_log_was_recorded,
        )

        if turn_log_was_recorded():
            return
        user_prompt_text = ""
        user_event_type = "event.user.prompt"
        user_attachments: list = []
        user_events: list = []
        user_messages: list = []
        batch_id = ""
        try:
            from kdcube_ai_app.apps.chat.sdk.protocol import (
                external_events_text,
                hosted_external_event_attachments,
            )
            events = [e for e in ((state or {}).get("external_events") or []) if isinstance(e, dict)]
            user_prompt_text = external_events_text(events) or ""
            # EVERY message this turn folded, not just the first. A turn now
            # carries the messages that queued while the previous one ran, and
            # each was its own bubble when it was sent — recording one would
            # make the rest disappear on reload after having been read live.
            from kdcube_ai_app.apps.chat.sdk.solutions.conversation.record import (
                user_messages_from_folded_events,
            )
            user_messages = user_messages_from_folded_events(
                events, fallback_text=user_prompt_text,
            )
            for event in events:
                event_type = str(event.get("type") or "").strip()
                if event_type in {"event.user.prompt", "event.user.followup", "event.user.steer"}:
                    user_event_type = event_type
                    break
            user_attachments = list(hosted_external_event_attachments(events) or [])
            user_events = list(events)
            for event in events:
                payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
                candidate = str(event.get("batch_id") or payload.get("batch_id") or "").strip()
                if candidate:
                    batch_id = candidate
                    break
            try:
                self.logger.log(
                    f"[turn-log-failure] recovered user input conversation={thread_id} turn={turn_id} "
                    f"events={len(events)} user_event_type={user_event_type} "
                    f"prompt_len={len(user_prompt_text)} attachments={len(user_attachments)} "
                    f"batch_id={batch_id or '-'}",
                    "INFO",
                )
            except Exception:
                pass
        except Exception:
            user_prompt_text, user_event_type, user_attachments, user_events = (
                user_prompt_text,
                user_event_type,
                [],
                [],
            )
        try:
            client = await self.get_ctx_client()
            if client is None:
                return
            await record_error_turn_log_if_absent(
                conversation_client=client,
                tenant=tenant,
                project=project,
                user=user_id,
                user_type=user_type,
                conversation_id=thread_id,
                turn_id=turn_id,
                bundle_id=bundle_id,
                agent_id=agent_id,
                error_message=str(exc),
                error_type=type(exc).__name__,
                user_prompt_text=user_prompt_text,
                user_event_type=user_event_type,
                user_attachments=user_attachments,
                user_events=user_events,
                user_messages=user_messages,
                batch_id=batch_id,
            )
        except Exception:
            try:
                self.logger.log(
                    f"Framework-neutral failed-turn-log recording failed "
                    f"(conversation={thread_id} turn={turn_id})",
                    "WARNING",
                )
            except Exception:
                pass

    def _bundle_root(self) -> Optional[str]:
        spec = getattr(self.config, "ai_bundle_spec", None)
        module = getattr(spec, "module", None)
        path = getattr(spec, "path", None)
        if spec and module and path:
            from kdcube_ai_app.infra.plugin.bundle_registry import resolve_bundle_root
            return str(resolve_bundle_root(path, module))
        return None

    def _ensure_privileged(self, *, user_id: Optional[str], feature: str) -> Optional[str]:
        user_type = self.user_type_from_comm_ctx(self.comm)
        if user_type not in ("privileged",):
            self.logger.log(
                f"[{feature}]. User {user_id} with type [{user_type}] has no permission to access {feature}",
                "WARN",
            )
            return None
        return user_type

    def _render_dashboard_html(
        self,
        *,
        content: str,
        title: str,
    ) -> str:
        transpiler = ClientSideTSXTranspiler()
        return transpiler.tsx_to_html(content, title=title)

    @ui_widget(
        icon={
            "tailwind": "heroicons-outline:chat-bubble-left-right",
            "lucide": "MessagesSquare",
        },
        alias=DEFAULT_CHAT_WIDGET_ALIAS,
        user_types=(),
    )
    def default_chat_widget(self, **kwargs):
        """The app's declared chat surface, served as a normal bundle widget.

        Available when the descriptor declares
        ``surfaces.as_provider.bundle.default_chat``; the built SDK chat widget
        (``sdk://solutions/chat/ui/widget``) replaces this fallback once the
        static build completes.
        """
        del kwargs
        return [
            "<div style=\"font-family:system-ui,sans-serif;padding:16px\">"
            "The chat widget is built from sdk://solutions/chat/ui/widget; "
            "reload once the build completes."
            "</div>"
        ]

    @api(route="operations", user_types=("privileged",))
    @ui_widget(
        icon={
            "tailwind": "heroicons-outline:currency-dollar",
            "lucide": "CircleDollarSign",
        },
        alias="opex",
        user_types=("privileged",),
    )
    def opex(self, user_id: Optional[str] = None, **kwargs):
        user_type = self._ensure_privileged(user_id=user_id, feature="opex")
        if not user_type:
            return ["<p>No permission.</p>"]
        self.logger.log(f"[opex]. Generating Opex Report for user {user_id} ({user_type})")

        bundle_root = self._bundle_root()
        default_content = "<p>No opex available.</p>"
        default_html = f"<div style='margin: 0; position: absolute'>{default_content}</div>"

        if bundle_root:
            try:
                cp_mod = importlib.import_module("kdcube_ai_app.apps.chat.ingress.opex")
                fallback_path = Path(cp_mod.__file__).parent / "OpexDashboard.tsx"
                content = fallback_path.read_text(encoding="utf-8")
                output_content = patch_dashboard(
                    input_content=content,
                    base_url=f"http://localhost:{get_settings().CHAT_APP_PORT}",
                    access_token=None,
                    default_tenant=self.settings.TENANT,
                    default_project=self.settings.PROJECT,
                    default_app_bundle_id=self.config.ai_bundle_spec.id,
                )
                html = self._render_dashboard_html(content=output_content, title="OPEX")
                return [html]
            except Exception:
                self.logger.log(f"Error loading opex by user {user_id}: {traceback.format_exc()}", "ERROR")
        return [default_html]

    @api(route="operations", user_types=())
    @ui_widget(
        icon={
            "tailwind": "heroicons-outline:credit-card",
            "lucide": "CreditCard",
        },
        alias="economic_usage",
        user_types=(),
    )
    def economic_usage(self, user_id: Optional[str] = None, **kwargs):
        user_type = self.user_type_from_comm_ctx(self.comm)
        if user_type == "anonymous":
            return ["<p>No permission. Please log in.</p>"]

        self.logger.log(f"[economic_usage]. Generating User Billing Dashboard for user {user_id} ({user_type})")

        default_content = "<p>No user billing interface available.</p>"
        default_html = f"<div style='margin: 0; position: absolute'>{default_content}</div>"

        try:
            economics_mod = importlib.import_module("kdcube_ai_app.apps.chat.ingress.economics")
            fallback_path = Path(economics_mod.__file__).parent / "UserBillingDashboard.tsx"
            content = fallback_path.read_text(encoding="utf-8")

            output_content = patch_dashboard(
                input_content=content,
                base_url=f"http://localhost:{get_settings().CHAT_APP_PORT}",
                access_token=None,
                default_tenant=self.settings.TENANT,
                default_project=self.settings.PROJECT,
                default_app_bundle_id=self.config.ai_bundle_spec.id,
            )
            html = self._render_dashboard_html(content=output_content, title="Billing & Plans")
            return [html]
        except Exception:
            self.logger.log(f"Error loading economic_usage by user {user_id}: {traceback.format_exc()}", "ERROR")
        return [default_html]

    def configuration_defaults(self) -> Dict[str, Any]:
        sonnet_45 = "claude-sonnet-4-5-20250929"
        sonnet_46 = "claude-sonnet-4-6"
        haiku_3 = "claude-3-5-haiku-20241022"
        haiku_4 = "claude-haiku-4-5-20251001"


        return {
            "role_models": {
                "ctx.reconciler":  {"provider": "anthropic", "model": haiku_4},
                "turn.summary": {"provider": "anthropic", "model": haiku_4},
                "attachment.summary": {"provider": "anthropic", "model": haiku_4},
                "format_fixer": {"provider": "anthropic", "model": haiku_3},

                "solver.tool_router": {"provider": "anthropic", "model": haiku_4},
                "solver.solvability": {"provider": "anthropic", "model": haiku_4},
                "solver.codegen": {"provider": "anthropic", "model": sonnet_45},
                "solver.coordinator": {"provider": "anthropic", "model": sonnet_45},
                "solver.unified-planner": {"provider": "anthropic", "model": sonnet_45},
                "solver.react.decision": {"provider": "anthropic", "model": sonnet_45},
                "solver.react.decision.strong": {"provider": "anthropic", "model": sonnet_45},
                "solver.react.decision.regular": {"provider": "anthropic", "model": haiku_4},
                "solver.react.v2.decision.v2.strong": {"provider": "anthropic", "model": sonnet_46}, # Solver — hard reasoning
                "solver.react.v2.decision.v2.regular": {"provider": "anthropic", "model": haiku_4},  # Solver — routine steps
                "solver.react.summary": {"provider": "anthropic", "model": haiku_4},
                "context.compaction.summary": {"provider": "anthropic", "model": sonnet_46},
                "context.compaction.turn_prefix": {"provider": "anthropic", "model": sonnet_46},

                "tool.generator": {"provider": "anthropic", "model": sonnet_45},
                "tool.generator.strong": {"provider": "anthropic", "model": sonnet_45},
                "tool.generator.regular": {"provider": "anthropic", "model": haiku_4},

                "tool.source.reconciler": {"provider": "anthropic", "model": haiku_4},
                "tool.sources.filter.by.content": {"provider": "anthropic", "model": haiku_4},
                "tool.sources.filter.by.content.and.segment": {"provider": "anthropic", "model": haiku_4},
            },
            "embedding": {
                "provider": "openai",
                "model": "text-embedding-3-small",
            },
        }

    @property
    def configuration(self) -> Dict[str, Any]:
        """
        Effective configuration = defaults (base + subclass) deep-merged with
        external bundle props overrides.
        """
        base = self.configuration_defaults() or {}
        overrides = self.bundle_props or {}
        return self._deep_merge_props(base, overrides)
    async def apply_accounting(
        self,
        tenant: str,
        project: str,
        user_id: str,
        user_type: str,
        thread_id: str,
        turn_id: str,
        usage_from: str,
        emit_turn_event: bool = True,
    ):
        """Calculate and report turn costs using calculator."""
        settings = get_settings()
        kdcube_path = settings.STORAGE_PATH
        backend = create_storage_backend(kdcube_path)
        calc = RateCalculator(backend, base_path="accounting")
        bundle_id = self.config.ai_bundle_spec.id

        from datetime import datetime
        try:
            date_to = datetime.utcnow().date().isoformat()
        except Exception:
            date_to = usage_from

        self.logger.log(
            f"[apply_accounting]. tenant={tenant};project={project};user_id={user_id};"
            f"conversation_id={thread_id};turn_id={turn_id};usage_from={usage_from};"
            f"date_to={date_to};bundle_id={bundle_id};"
        )
        from kdcube_ai_app.infra.accounting.usage import llm_reference_service
        ref_provider, ref_model = llm_reference_service()

        result = await calc.calculate_turn_costs(
            tenant_id=tenant,
            project_id=project,
            conversation_id=thread_id,
            turn_id=turn_id,
            app_bundle_id=bundle_id,
            date_from=usage_from,
            date_to=date_to,
            service_types=["llm", "embedding", "web_search"],
            use_memory_cache=True,
            ref_provider=ref_provider,
            ref_model=ref_model,
        )

        cost_total_usd = result["cost_total_usd"]
        cost_breakdown = result["cost_breakdown"]
        agent_costs = result["agent_costs"]
        token_summary = result["token_summary"]

        weighted_tokens = token_summary["weighted_tokens"]
        ranked_tokens = (
            token_summary.get("billable_equivalent_tokens")
            or token_summary.get("llm_equivalent_tokens")
            or token_summary["weighted_tokens"]
        )
        agent_id = self._current_agent_id()

        self.logger.log(
            f"[Conversation id: {thread_id}; Turn id: {turn_id}] "
            f"Token breakdown - Uncached: {token_summary['llm_input_sum']}, "
            f"Cache write: {token_summary['llm_cache_creation_sum']}, "
            f"Cache read: {token_summary['llm_cache_read_sum']}, "
            f"Output: {token_summary['llm_output_sum']}, "
            f"Total input: {token_summary['total_input_tokens']}"
        )
        self.logger.log(
            f"[Conversation id: {thread_id}; Turn id: {turn_id}] "
            f"Weighted tokens (LLM only): {weighted_tokens}; Billable equivalent tokens: {ranked_tokens}"
        )
        self.logger.log(
            f"[Conversation id: {thread_id}; Turn id: {turn_id}] "
            f"Estimated spend (with cache): {cost_total_usd:.6f} USD; "
            f"breakdown: {json.dumps(cost_breakdown, ensure_ascii=False)}"
        )
        self.logger.log(
            f"[Conversation id: {thread_id}; Turn id: {turn_id}] "
            f"Cost by agent: {json.dumps({k: v['total_cost_usd'] for k, v in agent_costs.items()}, ensure_ascii=False)}"
        )

        # ── subagent spend attribution ────────────────────────────────────
        # Helper (subagent) turns settle their own economics under the CHILD
        # conversation; the usage EVENTS keep that spend attributable on the
        # parent's views: a child turn's event carries the parent backref
        # (+ helper marker), and a parent continuation turn computes the
        # completed helpers' spend so its event can present
        # "turn total X, of which helpers Y" — distinguishable, never mixed
        # into this turn's own settlement figures (ranked_tokens stay own).
        usage_metadata: Dict[str, Any] = {
            "agent_id": agent_id,
            "bundle_id": bundle_id,
            "conversation_id": thread_id,
            "turn_id": turn_id,
        }
        helpers_block = None
        try:
            from kdcube_ai_app.apps.chat.sdk.solutions.react.subagents.spend import (
                build_helpers_block,
                completed_helper_refs,
                subagent_usage_metadata,
            )

            helper_marker = subagent_usage_metadata(self.comm_context)
            if helper_marker:
                usage_metadata.update(helper_marker)
            helper_items = []
            for ref in completed_helper_refs(self.comm_context):
                child_turn = str(ref.get("child_turn_id") or "").strip()
                if not child_turn:
                    continue
                child_costs = await calc.calculate_turn_costs(
                    tenant_id=tenant,
                    project_id=project,
                    conversation_id=ref["child_conversation_id"],
                    turn_id=child_turn,
                    app_bundle_id=bundle_id,
                    date_from=usage_from,
                    date_to=date_to,
                    service_types=["llm", "embedding", "web_search"],
                    use_memory_cache=True,
                    ref_provider=ref_provider,
                    ref_model=ref_model,
                )
                child_tokens = child_costs.get("token_summary") or {}
                helper_items.append({
                    **ref,
                    "cost_usd": float(child_costs.get("cost_total_usd") or 0.0),
                    "weighted_tokens": int(child_tokens.get("weighted_tokens") or 0),
                })
            helpers_block = build_helpers_block(helper_items)
        except Exception:
            self.logger.log(traceback.format_exc(), "WARNING")

        cost_markdown = _format_cost_table_markdown(
            cost_breakdown=cost_breakdown,
            total_cost=cost_total_usd,
            show_detailed=True,
        )
        agent_markdown = _format_agent_breakdown_markdown(agent_costs, cost_total_usd)
        full_markdown = cost_markdown + "\n\n" + agent_markdown
        if helpers_block:
            full_markdown += (
                f"\n\n**Helpers:** ${helpers_block['cost_total_usd']:.6f} "
                f"across {helpers_block['count']} subagent turn(s)."
            )

        compact_summary = _format_cost_summary_compact(
            cost_breakdown=cost_breakdown,
            total_cost=cost_total_usd,
            weighted_tokens=weighted_tokens,
            total_input_tokens=token_summary["total_input_tokens"],
            llm_output_sum=token_summary["llm_output_sum"],
        )

        usage_event_data = {
            "breakdown": cost_breakdown,
            "cost_total_usd": cost_total_usd,
            "weighted_tokens": weighted_tokens,
            "ranked_tokens": ranked_tokens,
            "total_input_tokens": token_summary["total_input_tokens"],
            "llm_output_sum": token_summary["llm_output_sum"],
            "summary": compact_summary,
            "agent_costs": agent_costs,
            "metadata": dict(usage_metadata),
            # Completed subagent spend delivered by this turn, kept separate
            # from this turn's own figures: turn total X, of which helpers Y.
            **({"helpers": helpers_block} if helpers_block else {}),
        }

        if emit_turn_event:
            await self.comm.event(
                agent=agent_id,
                type="accounting.usage",
                title=f"💰 Turn Cost: ${cost_total_usd:.6f}",
                step="accounting",
                data=dict(usage_event_data),
                markdown=full_markdown,
                status="completed",
            )

        await self.comm.service_event(
            type="accounting.usage",
            step="accounting",
            status="completed",
            title=f"💰 Turn Cost: ${cost_total_usd:.6f}",
            data=dict(usage_event_data),
            agent=agent_id,
            markdown=full_markdown,
            broadcast=True,
        )

        return ranked_tokens, result

    async def run_accounting(
        self,
        tenant: str,
        project: str,
        user_id: str,
        user_type: str,
        thread_id: str,
        turn_id: str,
        usage_from: str,
        emit_turn_event: bool = True,
    ):
        return await self.apply_accounting(
            tenant=tenant,
            project=project,
            user_id=user_id,
            user_type=user_type,
            thread_id=thread_id,
            turn_id=turn_id,
            usage_from=usage_from,
            emit_turn_event=emit_turn_event,
        )

    # ---------- Optional SDK services ----------

    async def get_conv_index(self):
        if self._conv_idx is not None:
            return self._conv_idx
        if not self.pg_pool:
            return None
        from kdcube_ai_app.apps.chat.sdk.context.vector.conv_index import ConvIndex

        self._conv_idx = ConvIndex(pool=self.pg_pool)
        await self._conv_idx.init()
        return self._conv_idx

    async def get_kb_client(self):
        if self._kb is not None:
            return self._kb
        if not self.pg_pool:
            return None
        from kdcube_ai_app.apps.chat.sdk.retrieval.kb_client import KBClient

        self._kb = KBClient(pool=self.pg_pool)
        await self._kb.init()
        return self._kb

    async def get_ctx_client(self):
        if self.ctx_client is not None:
            return self.ctx_client
        conv_idx = await self.get_conv_index()
        if conv_idx is None:
            return None
        if self._store is None:
            from kdcube_ai_app.apps.chat.sdk.storage.conversation_store import ConversationStore

            self._store = ConversationStore(self.settings.STORAGE_PATH)
        from kdcube_ai_app.apps.chat.sdk.solutions.conversation.ctx_rag import ContextRAGClient

        self.ctx_client = ContextRAGClient(
            conv_idx=conv_idx,
            store=self._store,
            model_service=self.models_service,
        )
        return self.ctx_client

    async def _persist_stream_artifacts_fallback(self, *, state: Dict[str, Any]) -> None:
        """Persist this turn's canvas/tool/subsystem delta aggregates as the
        `conv.artifacts.stream` artifact for a FRAMEWORK-NEUTRAL turn — the exec
        widget's `code_exec.*` stream is the flagship case: without this the
        panel renders live and vanishes on reload (the client replays the
        artifact's rows as synthetic completed deltas).

        State-conditional, inert on the React path twice over: a rich-log turn
        is skipped by `rich_turn_log_was_recorded()`, and React's own
        `BaseWorkflow._persist_stream_artifacts` has already saved AND CLEARED
        the aggregates inside `execute_core` — there is nothing left to export.
        Same builder as React (`build_stream_artifact_payload`), so the stored
        shape is identical. Best-effort: any failure logs and the turn stands."""
        try:
            from kdcube_ai_app.apps.chat.sdk.solutions.conversation.record import (
                persist_stream_artifacts,
                rich_turn_log_was_recorded,
            )
            if rich_turn_log_was_recorded():
                return
            conversation_id = str(state.get("conversation_id") or state.get("session_id") or "").strip()
            turn_id = str(state.get("turn_id") or getattr(self, "_turn_id", None) or "").strip()
            if not (conversation_id and turn_id):
                return
            ctx_client = await self.get_ctx_client()
            if ctx_client is None:
                return
            tenant = state.get("tenant") or getattr(self.config, "tenant", None) or self.settings.TENANT
            project = state.get("project") or getattr(self.config, "project", None) or self.settings.PROJECT
            user_id = state.get("user") or state.get("fingerprint") or ""
            storage_label = "anonymous" if not user_id or user_id == "anonymous" else "registered"
            bundle_id = str(getattr(getattr(self.config, "ai_bundle_spec", None), "id", "") or "")
            if not (tenant and project and user_id):
                return
            agent_id = index_agent_id(
                getattr(getattr(self, "runtime_ctx", None), "agent_id", None)
                or state.get("agent_id")
            )
            await persist_stream_artifacts(
                comm=self.comm,
                ctx_client=ctx_client,
                tenant=tenant, project=project,
                user_id=user_id, user_type=storage_label,
                conversation_id=conversation_id, turn_id=turn_id,
                bundle_id=bundle_id, agent_id=agent_id,
            )
        except Exception:
            self.logger.log(traceback.format_exc(), "WARNING")

    async def _save_events_artifact(self, *, state: Dict[str, Any]) -> None:
        try:
            if not self._persist_events_enabled():
                return
            step_types = self._persist_event_types()
            if not step_types:
                return
            ctx_client = await self.get_ctx_client()
            if ctx_client is None:
                return
            tenant = state.get("tenant") or getattr(self.config, "tenant", None) or self.settings.TENANT
            project = state.get("project") or getattr(self.config, "project", None) or self.settings.PROJECT
            user_id = state.get("user") or state.get("fingerprint") or ""
            storage_label = "anonymous" if not user_id or user_id == "anonymous" else "registered"
            conversation_id = state.get("conversation_id") or state.get("session_id") or ""
            turn_id = state.get("turn_id") or getattr(self, "_turn_id", None) or ""
            bundle_id = str(getattr(getattr(self.config, "ai_bundle_spec", None), "id", "") or "")
            if not (tenant and project and user_id and conversation_id and turn_id):
                return
            # A framework that wrote its own rich turn log (React) already carries
            # citations/steps/followups in that log — persist only economics here to
            # avoid double-rendering them on reload. A framework-neutral turn wrote no
            # such log, so ALSO persist the recorded conversation objects; the reload
            # replays them and the client renders them exactly as it did live.
            from kdcube_ai_app.apps.chat.sdk.solutions.conversation.record import rich_turn_log_was_recorded
            export_types = list(step_types)
            if not rich_turn_log_was_recorded():
                export_types = export_types + [
                    t for t in self._conversation_event_types() if t not in export_types
                ]
            raw_items = self.comm.export_recorded_events({"include": {"types": export_types}})
            # accounting.usage is emitted on both comm.event() (chat_step) and
            # comm.service_event() (chat_service). Drop the chat_service copy to
            # avoid duplicates while keeping all other chat_service events intact
            # (e.g. react.tool.call is only emitted via service_event).
            step_items = [
                item for item in raw_items
                if not (
                    item.get("type") == "accounting.usage"
                    and item.get("route_key") == "chat_service"
                )
            ]
            if not step_items:
                return
            agent_id = index_agent_id(
                getattr(getattr(self, "runtime_ctx", None), "agent_id", None)
                or state.get("agent_id")
            )
            await ctx_client.save_artifact(
                kind="conv.artifacts.events",
                tenant=tenant, project=project,
                turn_id=turn_id,
                user_id=user_id,
                conversation_id=conversation_id,
                bundle_id=bundle_id,
                agent_id=agent_id,
                user_type=storage_label,
                content={"version": "v1", "items": step_items},
                extra_tags=["conversation", "events"],
            )
        except Exception:
            self.logger.log(traceback.format_exc(), "WARNING")

    async def close_optional_services(self) -> None:
        if self._kb:
            try:
                await self._kb.close()
            except Exception:
                pass
        if self._conv_idx:
            try:
                await self._conv_idx.close()
            except Exception:
                pass
        self._store = None

        self._kb = None
        self._conv_idx = None
