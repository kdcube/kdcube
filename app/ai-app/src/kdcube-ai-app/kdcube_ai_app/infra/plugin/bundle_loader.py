# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Elena Viter

# infra/plugin/bundle_loader.py
from __future__ import annotations

import importlib
import importlib.util
import logging
import os
import sys
import inspect
import types
import asyncio
import contextvars
import copy
import functools
import hashlib
import json
import pickle
import shutil
import subprocess
import threading
import traceback
import time
import dataclasses
from datetime import datetime as _datetime, timezone as _timezone
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable, Optional, Tuple, Any, Dict, List, Mapping

from kdcube_ai_app.apps.chat.sdk.application_operations import (
    api_application_operation_id,
    data_bus_application_operation_id,
)
from kdcube_ai_app.apps.chat.sdk.protocol import (
    ExternalEventActor,
    ExternalEventPayload,
    ExternalEventRequest,
    ExternalEventRouting,
    ExternalEventUser,
)
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.types import (
    DATA_BUS_ADMISSION_MODES as _DATA_BUS_ADMISSION_MODES,
    DATA_BUS_DELIVERY_MODES as _DATA_BUS_DELIVERY_MODES,
    DataBusHandlerSpec,
    validate_handler_admission,
    validate_handler_delivery_values,
    validate_handler_runtime_values,
    validate_handler_spec_values,
)
from kdcube_ai_app.apps.utils.private_errors import ERRORS_LOGGED, app_errors, error_mode
from kdcube_ai_app.infra.plugin.app_readiness import (
    ApplicationLifecycleState,
    ApplicationNotReadyError,
    ApplicationReadinessMode,
    ApplicationReadinessSnapshot,
    application_readiness_registry,
)
from kdcube_ai_app.infra.plugin.bundle_registry import ADMIN_BUNDLE_ID, BundleSpec
from kdcube_ai_app.infra.service_hub.inventory import AgentLogger
_log = logging.getLogger("kdcube.plugin.loader")

# --------------------------------------------------------------------------------------
# Public decorators — mark the bundle entrypoint/factory and optional surfaces
# --------------------------------------------------------------------------------------

# Preferred neutral metadata. A bundle entrypoint may expose chat/message
# handling, APIs, MCP, UI widgets, cron, jobs, or only lifecycle/storage work.
BUNDLE_ENTRYPOINT_ROLE_ATTR = "__bundle_entrypoint_role__"
BUNDLE_ENTRYPOINT_META_ATTR = "__bundle_entrypoint_meta__"

# Backward-compatible metadata used by older bundle code. Keep these stable so
# existing bundles and tests that introspect the old names continue to work.
AGENTIC_ROLE_ATTR = "__agentic_role__"
AGENTIC_META_ATTR = "__agentic_meta__"
BUNDLE_ID_ATTR = "__bundle_id__"
API_METHOD_ATTR = "__bundle_api_method__"
MCP_ENDPOINT_ATTR = "__bundle_mcp_endpoint__"
UI_WIDGET_ATTR = "__bundle_ui_widget__"
ON_MESSAGE_ATTR = "__bundle_on_message__"
ON_JOB_ATTR = "__bundle_on_job__"
PROCESS_OFFLINE_EVENTS_ATTR = "__bundle_process_offline_events__"
UI_MAIN_ATTR = "__bundle_ui_main__"
CRON_JOB_ATTR = "__bundle_cron_job__"
DATA_BUS_HANDLER_ATTR = "__bundle_data_bus_handler__"
AUTHORITY_PROVIDER_ATTR = "__bundle_authority_provider__"
PUBLIC_CONTENT_ATTR = "__bundle_public_content__"
PUBLIC_CONTENT_SEARCH_ATTR = "__bundle_public_content_search__"
BUNDLE_VENV_ATTR = "__bundle_venv__"
_BUNDLE_VENV_EXEC_ENV = "KDCUBE_BUNDLE_VENV_EXEC"
_BUNDLE_VENV_STAMP_FILE = ".kdcube_venv_stamp.json"
_BUNDLE_VENV_RUNTIME_PTH = "kdcube_runtime_overlay.pth"
_bundle_venv_locks: Dict[str, threading.Lock] = {}
_bundle_venv_locks_guard = threading.Lock()
_bundle_declared_id_cache: Dict[str, str] = {}
_bundle_declared_id_lock = threading.Lock()
_BUNDLE_VENV_STRIP_ENV_PREFIXES = ("PYCHARM", "PYDEVD", "IDE_")
_BUNDLE_VENV_STRIP_ENV_KEYS = {
    "VIRTUAL_ENV",
    "PYTHONHOME",
    "PYTHONPATH",
    "PYTHONSTARTUP",
    "PYTHONINSPECT",
    "PYTHONBREAKPOINT",
    "__PYVENV_LAUNCHER__",
}


CALLER_PROOF_SERVICE = "service"


def _normalize_caller_proof(
        value: Any,
        *,
        alias: str,
        route: str,
        user_types: Any = (),
        user_types_config: Any = None,
        roles: Any = (),
        roles_config: Any = None,
) -> str:
    """The declared caller proof, or ValueError where the declaration could widen access.

    Only an operation that a stranger already reaches may declare it: the signature is then the one thing that
    protects it, and skipping the surrounding request's checks gives a caller nothing it did not have.
    """
    proof = str(value or "").strip()
    if not proof:
        return ""
    if proof != CALLER_PROOF_SERVICE:
        raise ValueError(f"caller_proof of operation {alias} must be {CALLER_PROOF_SERVICE!r}")
    if route != "public":
        raise ValueError(f"caller_proof={proof!r} needs the public route (operation {alias}, route {route})")
    if user_types or user_types_config or roles or roles_config:
        raise ValueError(f"caller_proof={proof!r} cannot be combined with user types or roles (operation {alias})")
    return proof


@dataclass(frozen=True)
class APIEndpointSpec:
    method_name: str
    alias: str
    operation_id: str = ""
    operation_id_explicit: bool = False
    http_method: str = "POST"
    route: str = "operations"
    user_types: tuple[str, ...] = ()
    user_types_config: str | None = None
    roles: tuple[str, ...] = ()
    roles_config: str | None = None
    csrf: bool = False
    # Bundle ids allowed to call this operation as a platform peer call; empty means any caller
    # as before. A literal list is set by the decorator; props cannot widen it on their own.
    peer_callers: tuple[str, ...] = ()
    # A dot path in the application's props naming more allowed callers. Declaring it makes the operation
    # peer-only even when the configured list is missing, empty or invalid (fail closed); the effective list is the
    # literal list plus the configured one.
    peer_callers_config: str | None = None
    # "service": the operation proves its caller by the calling application's own signature, so a call between two
    # applications is made as the calling application, never as the person or agent of the surrounding request.
    caller_proof: str = ""
    # What the platform does with the text of this method's errors (kdcube_ai_app.apps.utils.private_errors).
    errors: str = ERRORS_LOGGED

    @property
    def service_proved(self) -> bool:
        """A platform peer call to this operation carries no person, agent, bearer or request."""
        return self.caller_proof == CALLER_PROOF_SERVICE

    @property
    def peer_only(self) -> bool:
        """Only listed platform peers may call this operation (direct HTTP and MCP requests are refused)."""
        return bool(self.peer_callers) or bool(self.peer_callers_config)


@dataclass(frozen=True)
class PublicContentSpec:
    """Declares one public content alias on an app entrypoint.

    The decorated provider method returns the app's current
    ``PublicContentItem`` list for the alias (full-sync source used when the
    durable registry needs seeding). Runtime lifecycle (publish/update/
    retract) goes through the SDK ``PublicContentRegistry``. Exposure is
    explicit and item-state driven — this surface has no per-user audience
    selectors.
    """

    method_name: str
    alias: str
    schema_type: str = "Article"


@dataclass(frozen=True)
class PublicContentSearchSpec:
    """Declares the search hook for one public content alias.

    The decorated async method receives ``query`` (the visitor's search text),
    ``prefix`` (the catalog slug prefix being searched, empty for alias-wide),
    and ``limit``, and returns an ordered list of result slugs (strings, or
    dicts carrying a ``slug`` key). The platform maps the slugs onto the hot
    alias index — only published items the index knows are served — and
    renders the catalog result page from those bounded records.
    """

    method_name: str
    alias: str


@dataclass(frozen=True)
class MCPEndpointSpec:
    method_name: str
    alias: str
    route: str = "operations"
    transport: str = "streamable-http"
    transport_config: str | None = None
    auth: dict[str, Any] | None = None
    auth_config: str | None = None
    # What the platform does with the text of this method's errors (kdcube_ai_app.apps.utils.private_errors).
    errors: str = ERRORS_LOGGED
    tells_apps_its_tools: bool = False


@dataclass(frozen=True)
class UIWidgetSpec:
    method_name: str
    alias: str
    icon: dict[str, str]
    user_types: tuple[str, ...] = ()
    user_types_config: str | None = None
    roles: tuple[str, ...] = ()
    roles_config: str | None = None
    # What the platform does with the text of this method's errors (kdcube_ai_app.apps.utils.private_errors).
    errors: str = ERRORS_LOGGED


@dataclass(frozen=True)
class OnMessageSpec:
    method_name: str


@dataclass(frozen=True)
class OnJobSpec:
    method_name: str
    # What the platform does with the text of this method's errors (kdcube_ai_app.apps.utils.private_errors).
    errors: str = ERRORS_LOGGED


@dataclass(frozen=True)
class ProcessOfflineEventsSpec:
    method_name: str


@dataclass(frozen=True)
class UIMainSpec:
    method_name: str


@dataclass(frozen=True)
class CronJobSpec:
    method_name: str
    alias: str = ""
    cron_expression: str | None = None
    expr_config: str | None = None
    timezone: str | None = None
    tz_config: str | None = None
    span: str = "system"
    # What the platform does with the text of this method's errors (kdcube_ai_app.apps.utils.private_errors).
    errors: str = ERRORS_LOGGED


@dataclass(frozen=True)
class AuthorityProviderDeclarationSpec:
    method_name: str
    authority_id: str
    authenticator_id: str = ""
    credential_kinds: tuple[str, ...] = ()
    audiences: tuple[str, ...] = ()
    label: str = ""
    transports: tuple[str, ...] = ("local",)


@dataclass(frozen=True)
class BundleInterfaceManifest:
    bundle_id: str
    allowed_roles: tuple[str, ...] = ()
    allowed_roles_config: str | None = None
    ui_widgets: tuple[UIWidgetSpec, ...] = ()
    api_endpoints: tuple[APIEndpointSpec, ...] = ()
    mcp_endpoints: tuple[MCPEndpointSpec, ...] = ()
    ui_main: UIMainSpec | None = None
    on_message: OnMessageSpec | None = None
    # Whether the app serves the default chat surface: the descriptor declares
    # it (surfaces.as_provider.bundle.default_chat) AND a reactive entrypoint
    # exists to serve it. Set by apply_bundle_overrides; the code-derived
    # manifest alone carries no chat intent.
    default_chat: bool = False
    on_job: OnJobSpec | None = None
    process_offline_events: ProcessOfflineEventsSpec | None = None
    scheduled_jobs: tuple[CronJobSpec, ...] = ()
    data_bus_handlers: tuple[DataBusHandlerSpec, ...] = ()
    authority_providers: tuple[AuthorityProviderDeclarationSpec, ...] = ()
    public_content: tuple[PublicContentSpec, ...] = ()
    public_content_search: tuple[PublicContentSearchSpec, ...] = ()


_VALID_ENABLED_KINDS: frozenset = frozenset({"bundle", "api", "mcp", "widget", "cron"})

_BUNDLE_ENTRYPOINT_CLASS_ROLE = "entrypoint_class"
_BUNDLE_ENTRYPOINT_FACTORY_ROLE = "entrypoint_factory"
_LEGACY_WORKFLOW_CLASS_ROLE = "workflow_class"
_LEGACY_WORKFLOW_FACTORY_ROLE = "workflow_factory"


def _set_bundle_entrypoint_metadata(target: Any, *, role: str, meta: dict[str, Any]) -> Any:
    """Attach preferred bundle-entrypoint metadata and legacy aliases."""
    if role not in {_BUNDLE_ENTRYPOINT_CLASS_ROLE, _BUNDLE_ENTRYPOINT_FACTORY_ROLE}:
        raise ValueError(f"Unsupported bundle entrypoint role: {role!r}")
    normalized_meta = dict(meta or {})
    setattr(target, BUNDLE_ENTRYPOINT_ROLE_ATTR, role)
    setattr(target, BUNDLE_ENTRYPOINT_META_ATTR, normalized_meta)
    legacy_role = (
        _LEGACY_WORKFLOW_FACTORY_ROLE
        if role == _BUNDLE_ENTRYPOINT_FACTORY_ROLE
        else _LEGACY_WORKFLOW_CLASS_ROLE
    )
    setattr(target, AGENTIC_ROLE_ATTR, legacy_role)
    setattr(target, AGENTIC_META_ATTR, normalized_meta)
    return target


def _get_bundle_entrypoint_role_and_meta(obj: Any) -> tuple[str | None, dict[str, Any]]:
    """Read preferred bundle-entrypoint metadata, falling back to legacy names."""
    role = getattr(obj, BUNDLE_ENTRYPOINT_ROLE_ATTR, None)
    meta = getattr(obj, BUNDLE_ENTRYPOINT_META_ATTR, None)
    if role:
        return str(role), dict(meta or {})

    legacy_role = getattr(obj, AGENTIC_ROLE_ATTR, None)
    legacy_meta = dict(getattr(obj, AGENTIC_META_ATTR, {}) or {})
    if legacy_role == _LEGACY_WORKFLOW_CLASS_ROLE:
        return _BUNDLE_ENTRYPOINT_CLASS_ROLE, legacy_meta
    if legacy_role == _LEGACY_WORKFLOW_FACTORY_ROLE:
        return _BUNDLE_ENTRYPOINT_FACTORY_ROLE, legacy_meta
    return None, {}


def _get_bundle_entrypoint_meta(obj: Any) -> dict[str, Any]:
    return _get_bundle_entrypoint_role_and_meta(obj)[1]


def _is_equivalent_decorator_spec(value: Any, cls: type, required_fields: tuple[str, ...]) -> bool:
    """Accept decorator specs created before a module reload.

    Proc intentionally keeps many bundles in one Python process. During hot
    reloads or path-collision recovery, a bundle may import decorator classes
    from a different in-memory instance of this module. The attribute payload is
    still a dataclass with the same spec name and fields, but `isinstance`
    against the current class returns false.
    """
    if isinstance(value, cls):
        return True
    if value is None:
        return False
    if type(value).__name__ != cls.__name__:
        return False
    if not dataclasses.is_dataclass(value):
        return False
    return all(hasattr(value, field) for field in required_fields)


def _declared_errors(spec: Any) -> str:
    """``errors`` of a declaration, also of one made by another instance of this module, which may be older."""
    return error_mode(getattr(spec, "errors", ERRORS_LOGGED))


def _coerce_mcp_auth_spec(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, Mapping):
        return dict(value)
    if dataclasses.is_dataclass(value):
        try:
            return dataclasses.asdict(value)
        except Exception:
            return None
    return None


def canonical_enabled_path(
        kind: str,
        *,
        alias: str | None = None,
        http_method: str | None = None,
        route: str | None = None,
) -> str:
    """Return the canonical bundle-props dot-path for a feature switch.

    Mapping:
      - kind="bundle"           -> "enabled.bundle"
      - kind="api"              -> "enabled.api.<route>.<alias>.<METHOD>"
        (flat key under ``enabled.api`` whose name is the literal string
        ``<route>.<alias>.<METHOD>``; if ``<alias>`` itself contains dots they
        remain part of the same flat key)
      - kind in {mcp, widget, cron} -> "enabled.<kind>.<alias>"
        (alias is a single map key under ``enabled.<kind>``, dots in the alias
        are part of that key)

    The returned string is for display; runtime gating uses direct dict lookup
    at the section level, so dots in the alias are treated as literal
    characters in the key, not path separators.
    """
    norm_kind = str(kind or "").strip().lower()
    if norm_kind not in _VALID_ENABLED_KINDS:
        raise ValueError(f"Unsupported enabled kind: {kind!r}")
    if norm_kind == "bundle":
        return "enabled.bundle"
    norm_alias = str(alias or "").strip()
    if not norm_alias:
        raise ValueError(f"alias is required for enabled kind {norm_kind!r}")
    if norm_kind == "api":
        norm_method = str(http_method or "").strip().upper()
        if not norm_method:
            raise ValueError("http_method is required for enabled kind 'api'")
        norm_route = _normalize_api_route(route or "operations")
        return f"enabled.api.{norm_route}.{norm_alias}.{norm_method}"
    return f"enabled.{norm_kind}.{norm_alias}"


def canonical_provider_surface_path(
        kind: str,
        *,
        alias: str | None = None,
        http_method: str | None = None,
        route: str | None = None,
) -> str:
    """Return the canonical provider-surface descriptor path.

    This path describes surfaces the bundle exposes to the platform. API paths
    are route/method aware because the same alias can be exposed on both
    ``operations`` and ``public`` routes.
    """

    norm_kind = str(kind or "").strip().lower()
    if norm_kind == "bundle":
        return "surfaces.as_provider.bundle"
    norm_alias = str(alias or "").strip()
    if not norm_alias:
        raise ValueError(f"alias is required for provider surface kind {norm_kind!r}")
    if norm_kind == "api":
        norm_method = str(http_method or "").strip().upper()
        if not norm_method:
            raise ValueError("http_method is required for provider surface kind 'api'")
        norm_route = _normalize_api_route(route or "operations")
        return f"surfaces.as_provider.api.{norm_route}.{norm_alias}.{norm_method}"
    if norm_kind in {"widget", "mcp", "cron"}:
        return f"surfaces.as_provider.{norm_kind}.{norm_alias}"
    raise ValueError(f"Unsupported provider surface kind: {kind!r}")


def _provider_surface_node(
        props: Mapping[str, Any] | None,
        kind: str,
        *,
        alias: str | None = None,
        http_method: str | None = None,
        route: str | None = None,
) -> Mapping[str, Any] | None:
    if not isinstance(props, Mapping):
        return None
    surfaces = props.get("surfaces")
    if not isinstance(surfaces, Mapping):
        return None
    as_provider = surfaces.get("as_provider")
    if not isinstance(as_provider, Mapping):
        return None
    norm_kind = str(kind or "").strip().lower()
    if norm_kind == "bundle":
        node = as_provider.get("bundle")
        return node if isinstance(node, Mapping) else None
    section = as_provider.get(norm_kind)
    if not isinstance(section, Mapping):
        return None
    norm_alias = str(alias or "").strip()
    if not norm_alias:
        return None
    if norm_kind == "api":
        norm_route = _normalize_api_route(route or "operations")
        norm_method = str(http_method or "").strip().upper()
        node = section.get(norm_route)
        if not isinstance(node, Mapping):
            return None
        node = node.get(norm_alias)
        if not isinstance(node, Mapping):
            return None
        # Alias policy supplies defaults; method policy overrides individual
        # fields. This lets one alias carry shared auth while POST selects
        # CSRF, without either declaration hiding the other.
        alias_policy = {
            key: node[key]
            for key in ("visibility", "auth", "csrf")
            if key in node
        }
        method_node = node.get(norm_method)
        if isinstance(method_node, Mapping):
            return {**alias_policy, **method_node}
        return alias_policy or None
    node = section.get(norm_alias)
    return node if isinstance(node, Mapping) else None


def provider_surface_visibility(
        props: Mapping[str, Any] | None,
        kind: str,
        *,
        alias: str | None = None,
        http_method: str | None = None,
        route: str | None = None,
) -> dict[str, Any] | None:
    node = _provider_surface_node(
        props,
        kind,
        alias=alias,
        http_method=http_method,
        route=route,
    )
    raw = node.get("visibility") if isinstance(node, Mapping) else None
    return dict(raw) if isinstance(raw, Mapping) else None


def provider_surface_auth(
        props: Mapping[str, Any] | None,
        kind: str,
        *,
        alias: str | None = None,
        http_method: str | None = None,
        route: str | None = None,
) -> dict[str, Any] | None:
    node = _provider_surface_node(
        props,
        kind,
        alias=alias,
        http_method=http_method,
        route=route,
    )
    raw = node.get("auth") if isinstance(node, Mapping) else None
    return dict(raw) if isinstance(raw, Mapping) else None


def provider_surface_csrf(
        props: Mapping[str, Any] | None,
        *,
        alias: str,
        http_method: str,
        route: str,
) -> bool | None:
    """Return an explicit API CSRF override, preserving a missing value."""

    node = _provider_surface_node(
        props,
        "api",
        alias=alias,
        http_method=http_method,
        route=route,
    )
    return _coerce_bool_override(
        node.get("csrf") if isinstance(node, Mapping) else None
    )


def _resolve_override_value(config_path: str | None, props: dict[str, Any]) -> Any:
    """Resolve a ``*_config`` dot-path against bundle props, with descriptor-file
    fallback (mirrors ``resolve_effective_cron``).

    Returns ``None`` when ``config_path`` is empty or the path is unresolvable.
    """
    if not config_path:
        return None
    from kdcube_ai_app.infra.plugin.bundle_store import resolve_dot_path
    value = resolve_dot_path(props, config_path)
    if value is not None:
        return value
    try:
        from kdcube_ai_app.apps.chat.sdk.config import read_plain
        raw = read_plain(f"b:{config_path}", default=None)
        if raw is None:
            raw = read_plain(config_path, default=None)
        if raw is not None:
            return raw
    except Exception:
        pass
    return None


def _coerce_string_list_override(value: Any) -> tuple[str, ...] | None:
    """Coerce a resolved override into a tuple of strings.

    - ``None`` (path missing) -> ``None``
    - single string -> 1-tuple
    - list/tuple of strings -> tuple (empty list kept as empty tuple, intentional override)
    - anything else -> ``None`` (invalid type, caller falls back to default)
    """
    if value is None:
        return None
    if isinstance(value, str):
        return (value,)
    if isinstance(value, (list, tuple)):
        out: list[str] = []
        for item in value:
            if not isinstance(item, str):
                return None
            out.append(item)
        return tuple(out)
    return None


def _coerce_string_override(value: Any) -> str | None:
    """Coerce a resolved override into a non-blank string, or None on miss."""
    if value is None:
        return None
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _coerce_bool_override(value: Any) -> bool | None:
    """Keep explicit descriptor booleans distinct from a missing override."""
    return value if isinstance(value, bool) else None


def apply_api_overrides(spec: APIEndpointSpec, props: dict[str, Any]) -> APIEndpointSpec:
    """Apply descriptor-owned visibility and CSRF policy to an API surface."""
    visibility = provider_surface_visibility(
        props,
        "api",
        alias=spec.alias,
        http_method=spec.http_method,
        route=spec.route,
    )
    csrf = provider_surface_csrf(
        props,
        alias=spec.alias,
        http_method=spec.http_method,
        route=spec.route,
    )
    if visibility is not None:
        user_types = _coerce_string_list_override(visibility.get("user_types"))
        roles = _coerce_string_list_override(visibility.get("roles"))
    else:
        user_types = _coerce_string_list_override(_resolve_override_value(spec.user_types_config, props))
        roles = _coerce_string_list_override(_resolve_override_value(spec.roles_config, props))
    peer_callers = _configured_peer_callers(spec, props)
    if user_types is None and roles is None and csrf is None and peer_callers is None:
        return spec
    if csrf and (spec.http_method != "POST" or spec.route != "operations"):
        raise ValueError("csrf=True APIs must use POST on the operations route")
    return dataclasses.replace(
        spec,
        user_types=user_types if user_types is not None else spec.user_types,
        roles=roles if roles is not None else spec.roles,
        csrf=(
            csrf if csrf is not None else spec.csrf
        ),
        peer_callers=peer_callers if peer_callers is not None else spec.peer_callers,
    )


def _configured_peer_callers(spec: APIEndpointSpec, props: dict[str, Any]) -> tuple[str, ...] | None:
    """The literal peer_callers plus the ones the application's props name at peer_callers_config.

    None when the operation declares no configured source (nothing changes). A missing or invalid value adds no
    caller; the operation stays peer-only (spec.peer_only), so with no literal callers nobody may call it.
    """
    if not spec.peer_callers_config:
        return None
    raw = _resolve_override_value(spec.peer_callers_config, props)
    configured = _coerce_string_list_override(raw)
    if raw is not None and configured is None:
        _log.warning("[bundle_loader] Ignoring %s=%r for operation %s: a list of application ids is accepted; "
                       "only the declared peer_callers may call it", spec.peer_callers_config, raw, spec.alias)
    added = {item.strip() for item in (configured or ()) if item.strip()}
    return tuple(sorted(set(spec.peer_callers) | added))


def apply_widget_overrides(spec: UIWidgetSpec, props: dict[str, Any]) -> UIWidgetSpec:
    visibility = provider_surface_visibility(props, "widget", alias=spec.alias)
    if visibility is not None:
        user_types = _coerce_string_list_override(visibility.get("user_types"))
        roles = _coerce_string_list_override(visibility.get("roles"))
    else:
        user_types = _coerce_string_list_override(_resolve_override_value(spec.user_types_config, props))
        roles = _coerce_string_list_override(_resolve_override_value(spec.roles_config, props))
    if user_types is None and roles is None:
        return spec
    return dataclasses.replace(
        spec,
        user_types=user_types if user_types is not None else spec.user_types,
        roles=roles if roles is not None else spec.roles,
    )


def bundle_default_chat(props: Mapping[str, Any] | None) -> bool:
    """Whether the descriptor declares the app's chat surface.

    The declaration lives on the bundle provider-surface node:
    ``surfaces.as_provider.bundle.default_chat: true``. Absent means the app
    serves no conversation surface; the control plane draws its widget scene
    instead.
    """
    node = _provider_surface_node(props, "bundle")
    if not isinstance(node, Mapping):
        return False
    return bool(node.get("default_chat"))


def apply_bundle_overrides(manifest: BundleInterfaceManifest, props: dict[str, Any]) -> BundleInterfaceManifest:
    """Return a new BundleInterfaceManifest with descriptor-owned bundle policy applied.

    - ``allowed_roles``: overridden from props when configured.
    - ``default_chat``: declared via ``surfaces.as_provider.bundle.default_chat``
      and requires a reactive entrypoint to serve it.
    """
    visibility = provider_surface_visibility(props, "bundle")
    if visibility is not None:
        roles = _coerce_string_list_override(visibility.get("allowed_roles"))
    else:
        roles = _coerce_string_list_override(_resolve_override_value(manifest.allowed_roles_config, props))
    default_chat = bundle_default_chat(props) and manifest.on_message is not None
    replacements: dict[str, Any] = {}
    if roles is not None:
        replacements["allowed_roles"] = roles
    if default_chat != manifest.default_chat:
        replacements["default_chat"] = default_chat
    if not replacements:
        return manifest
    return dataclasses.replace(manifest, **replacements)


def apply_mcp_overrides(spec: MCPEndpointSpec, props: dict[str, Any]) -> MCPEndpointSpec:
    raw = _coerce_string_override(_resolve_override_value(spec.transport_config, props))
    provider_auth = provider_surface_auth(props, "mcp", alias=spec.alias)
    raw_auth = _coerce_mcp_auth_spec(
        provider_auth
        if provider_auth is not None
        else _resolve_override_value(
                spec.auth_config or f"mcp.{spec.alias}.auth",
                props,
        )
    )
    replacements: dict[str, Any] = {}
    if raw is None:
        pass
    else:
        try:
            replacements["transport"] = _normalize_mcp_transport(raw)
        except ValueError:
            # Invalid transport override -> keep decorator default. Caller may log.
            pass
    if raw_auth is not None:
        replacements["auth"] = raw_auth
    if not replacements:
        return spec
    return dataclasses.replace(spec, **replacements)


def _clean_alias(value: str | None, default: str) -> str:
    alias = str(value or "").strip()
    return alias or default


def _tuple_str(values: Any) -> tuple[str, ...]:
    if not values:
        return ()
    if isinstance(values, (str, bytes)):
        raw = [values]
    else:
        raw = list(values)
    out: list[str] = []
    for item in raw:
        text = str(item or "").strip()
        if text:
            out.append(text)
    return tuple(out)


def _merge_unique_strs(*groups: Any) -> tuple[str, ...]:
    out: list[str] = []
    seen: set[str] = set()
    for group in groups:
        for item in _tuple_str(group):
            if item in seen:
                continue
            seen.add(item)
            out.append(item)
    return tuple(out)


_LEGACY_RAW_ROLE_ALIASES: dict[str, str] = {
    "super-admin": "kdcube:role:super-admin",
}


def _normalize_visibility_selectors(
        *,
        user_types: Any = None,
        roles: Any = None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    resolved_user_types = list(_tuple_str(user_types))
    resolved_roles: list[str] = []

    for item in _tuple_str(roles):
        if item.startswith("kdcube:role:"):
            resolved_roles.append(item)
            continue
        mapped_role = _LEGACY_RAW_ROLE_ALIASES.get(item)
        if mapped_role:
            resolved_roles.append(mapped_role)
            continue
        # Backward compatibility: older bundles used roles= for inferred
        # internal user types. Preserve that behavior while exposing the new
        # explicit user_types= contract.
        resolved_user_types.append(item)

    return _merge_unique_strs(resolved_user_types), _merge_unique_strs(resolved_roles)


def _normalize_http_method(value: str | None) -> str:
    method = str(value or "POST").strip().upper() or "POST"
    if method not in {"GET", "POST"}:
        raise ValueError(f"Unsupported bundle api method: {method}")
    return method


def _normalize_api_route(value: str | None) -> str:
    route = str(value or "operations").strip().lower() or "operations"
    if route not in {"operations", "public"}:
        raise ValueError(f"Unsupported bundle api route: {route}")
    return route


def _normalize_mcp_transport(value: str | None) -> str:
    transport = str(value or "streamable-http").strip().lower() or "streamable-http"
    if transport in {"streamable_http", "http"}:
        transport = "streamable-http"
    if transport not in {"streamable-http"}:
        raise ValueError(f"Unsupported bundle MCP transport: {transport}")
    return transport


def _normalize_icon_spec(value: Any) -> dict[str, str]:
    if value is None:
        return {}
    if isinstance(value, str):
        text = value.strip()
        return {"tailwind": text} if text else {}
    if not isinstance(value, dict):
        raise ValueError("Bundle widget icon must be a string or a dict of provider -> icon name")
    out: dict[str, str] = {}
    for raw_key, raw_value in value.items():
        key = str(raw_key or "").strip().lower()
        if key == "lucid":
            key = "lucide"
        if key not in {"tailwind", "lucide"}:
            raise ValueError(f"Unsupported widget icon provider: {raw_key}")
        text = str(raw_value or "").strip()
        if text:
            out[key] = text
    return out

def bundle_entrypoint_factory(
        *,
        name: str | None = None,
        version: str | None = None,
        priority: int = 100,
        singleton: bool | None = None,
):
    """
    Mark a function as the bundle's entrypoint FACTORY.

    The returned object is the bundle runtime surface. It may expose
    @on_reactive_event, @api, @mcp, @ui_widget, @cron, @on_job, lifecycle hooks, or any
    subset of those surfaces. It does not imply that the bundle is an agentic
    workflow.

    Recommended signature (flexible):
        fn(config, *, comm_context=None, pg_pool=None, redis=None) -> entrypoint_instance
    Only the kwargs present in the function signature will be passed.
    """
    def _wrap(fn):
        return _set_bundle_entrypoint_metadata(fn, role=_BUNDLE_ENTRYPOINT_FACTORY_ROLE, meta={
            "name": name, "version": version, "priority": priority, "singleton": singleton
        })
    return _wrap


def bundle_entrypoint(
        *,
        name: str | None = None,
        version: str | None = None,
        priority: int = 100,
        allowed_roles: List[str] | Tuple[str, ...] | None = None,
        allowed_roles_config: str | None = None,
):
    """
    Mark a CLASS as the bundle's entrypoint CLASS.

    The entrypoint is the runtime-discoverable bundle surface. It may expose
    message handling, APIs, MCP, widgets, cron, jobs, lifecycle hooks, storage
    setup, or any combination of those surfaces. It does not imply that the
    bundle itself is a workflow; per-message agent orchestration belongs behind
    @on_reactive_event and may use BaseWorkflow internally.

    Recommended signature (flexible):
        class(config, *, comm_context=None, pg_pool=None, redis=None)
    Only the kwargs present in the __init__ signature will be passed.

    allowed_roles: optional list of non-derived (external) role names such as
        "kdcube:role:<custom-role>" that restrict bundle visibility in the
        bundle listing. Platform roles use the canonical authority hierarchy;
        custom roles require exact identity. Empty or None means visible to
        all authenticated users.

    Bundle-level feature gating uses the canonical bundle-props path
    ``enabled.bundle`` (resolved by the platform). When that value is falsy,
    all inbound routes for the bundle return 404 and scheduled jobs are not
    reconciled.
    """
    def _wrap(cls):
        return _set_bundle_entrypoint_metadata(cls, role=_BUNDLE_ENTRYPOINT_CLASS_ROLE, meta={
            "name": name, "version": version, "priority": priority,
            "allowed_roles": _tuple_str(allowed_roles),
            "allowed_roles_config": str(allowed_roles_config).strip() if allowed_roles_config else None,
        })
    return _wrap


def agentic_workflow_factory(**kwargs):
    """Backward-compatible alias for :func:`bundle_entrypoint_factory`."""
    return bundle_entrypoint_factory(**kwargs)


def agentic_workflow(**kwargs):
    """Backward-compatible alias for :func:`bundle_entrypoint`."""
    return bundle_entrypoint(**kwargs)


def bundle_id(id: str):
    """
    Declare the bundle's ID from within the class definition.

    Usage::

        @bundle_entrypoint(name="My Bundle")
        @bundle_id("my-bundle@1.0.0")
        class MyBundle:
            ...

    The decorated value is stored as ``cls.__bundle_id__`` and is picked up
    by ``discover_bundle_interface_manifest`` when no external bundle_id is
    supplied by the caller.  An explicit ``bundle_id`` passed to the
    discovery function always takes precedence.
    """
    def _wrap(cls):
        setattr(cls, BUNDLE_ID_ATTR, str(id).strip())
        return cls
    return _wrap


def api(
        *,
        method: str = "POST",
        alias: str | None = None,
        operation_id: str | None = None,
        route: str = "operations",
        csrf: bool = False,
        user_types: List[str] | Tuple[str, ...] | None = None,
        user_types_config: str | None = None,
        roles: List[str] | Tuple[str, ...] | None = None,
        roles_config: str | None = None,
        peer_callers: List[str] | Tuple[str, ...] | None = None,
        peer_callers_config: str | None = None,
        caller_proof: str | None = None,
        errors: str = ERRORS_LOGGED,
):
    """
    ``peer_callers`` names the bundles that may call this operation through a platform
    peer call. When set, any other caller, and every direct HTTP or MCP request, is refused 403
    ``bundle_operation_caller_not_allowed``.

    ``peer_callers_config`` is a dot path in the application's props that names more allowed
    callers, so the deployment, not the code, says which applications may call the operation. Declaring
    it makes the operation peer-only even when the configured value is missing, empty or invalid: nobody
    may call it then. Without it, props cannot add callers to a literal ``peer_callers`` list.

    ``caller_proof="service"`` declares that the handler authenticates the calling application itself, by a
    signature in the payload. A platform peer call to it is then made as that application: the surrounding
    request's delegated Card is not checked again, and the handler sees no request, bearer, person or agent. Only
    a ``public`` operation without user types and roles may declare it; a direct request is unchanged.

    ``user_types`` / ``roles`` / ``csrf`` are decorator defaults. The matching
    ``surfaces.as_provider.api`` descriptor node overrides them at request
    time. ``user_types_config`` / ``roles_config`` retain compatibility with
    direct dot-path overrides. Empty visibility lists mean "no restriction";
    absent or invalid descriptor values retain the decorator default.

    ``errors="private"`` keeps the text of this method's unexpected errors out of the log and out of the answer; the
    log then holds their kinds, the places in the code and the request's id. The default, ``"logged"``, writes them
    whole.
    """
    http_method = _normalize_http_method(method)
    resolved_route = _normalize_api_route(route)
    if csrf and (http_method != "POST" or resolved_route != "operations"):
        raise ValueError("csrf=True APIs must use POST on the operations route")
    resolved_user_types, resolved_roles = _normalize_visibility_selectors(
        user_types=user_types,
        roles=roles,
    )
    resolved_user_types_config = str(user_types_config).strip() if user_types_config else None
    resolved_roles_config = str(roles_config).strip() if roles_config else None
    if isinstance(peer_callers, str):
        raise ValueError("peer_callers is a list of bundle ids, not one string")
    resolved_peer_callers = tuple(sorted({str(item).strip() for item in (peer_callers or ()) if str(item).strip()}))
    if peer_callers_config is not None and (not isinstance(peer_callers_config, str) or not peer_callers_config.strip()):
        raise ValueError("peer_callers_config is a dot path into the application's props")
    resolved_peer_callers_config = peer_callers_config.strip() if peer_callers_config else None

    resolved_errors = error_mode(errors)

    def _wrap(fn):
        method_name = getattr(fn, "__name__", "api_method")
        resolved_alias = _clean_alias(alias, method_name)
        resolved_caller_proof = _normalize_caller_proof(
            caller_proof,
            alias=resolved_alias,
            route=resolved_route,
            user_types=resolved_user_types,
            user_types_config=resolved_user_types_config,
            roles=resolved_roles,
            roles_config=resolved_roles_config,
        )
        resolved_operation_id, operation_id_explicit = api_application_operation_id(
            alias=resolved_alias,
            method=http_method,
            route=resolved_route,
            operation_id=operation_id,
        )
        setattr(
            fn,
            API_METHOD_ATTR,
            APIEndpointSpec(
                method_name=method_name,
                alias=resolved_alias,
                operation_id=resolved_operation_id,
                operation_id_explicit=operation_id_explicit,
                http_method=http_method,
                route=resolved_route,
                csrf=bool(csrf),
                user_types=resolved_user_types,
                user_types_config=resolved_user_types_config,
                roles=resolved_roles,
                roles_config=resolved_roles_config,
                peer_callers=resolved_peer_callers,
                peer_callers_config=resolved_peer_callers_config,
                caller_proof=resolved_caller_proof,
                errors=resolved_errors,
            ),
        )
        return fn

    return _wrap


def public_content(
        *,
        alias: str | None = None,
        schema_type: str = "Article",
):
    """Declare a public content provider on an app entrypoint.

    The decorated async method returns the app's current
    ``list[PublicContentItem]`` for the alias — the full-sync source used to
    seed or resync the durable public-content registry. Runtime lifecycle
    (publish/update/retract) goes through the SDK ``PublicContentRegistry``;
    the platform renders and serves the discoverability artifacts (crawlable
    pages, JSON-LD, sitemap).

    Exposure is explicit: the alias must also be enabled in the app config
    public-content block. This surface is public-or-nothing — there are no
    per-user audience selectors here.
    """

    def _wrap(fn):
        method_name = getattr(fn, "__name__", "public_content")
        resolved_alias = _clean_alias(alias, method_name)
        setattr(
            fn,
            PUBLIC_CONTENT_ATTR,
            PublicContentSpec(
                method_name=method_name,
                alias=resolved_alias,
                schema_type=str(schema_type or "Article").strip() or "Article",
            ),
        )
        return fn

    return _wrap


def public_content_search(
        *,
        alias: str | None = None,
):
    """Declare the public content search hook for an alias.

    The decorated async method powers the ``?q=`` search on the alias's
    catalog pages. Signature contract::

        async def search(self, query: str, *, prefix: str = "", limit: int = 50)
            -> list[str] | list[dict]

    ``prefix`` is the catalog slug prefix being searched (e.g.
    ``kdcube/blogs``); the return value is an ordered list of item slugs
    (strings, or dicts with a ``slug`` key). The platform intersects the
    slugs with the hot alias index, so only published, indexed items render.
    When no hook is declared (or it raises) the catalog search degrades to a
    lexical match over the index entries.
    """

    def _wrap(fn):
        method_name = getattr(fn, "__name__", "public_content_search")
        resolved_alias = _clean_alias(alias, method_name)
        setattr(
            fn,
            PUBLIC_CONTENT_SEARCH_ATTR,
            PublicContentSearchSpec(
                method_name=method_name,
                alias=resolved_alias,
            ),
        )
        return fn

    return _wrap


def ui_widget(
        *,
        icon: str | Dict[str, str],
        alias: str | None = None,
        user_types: List[str] | Tuple[str, ...] | None = None,
        user_types_config: str | None = None,
        roles: List[str] | Tuple[str, ...] | None = None,
        roles_config: str | None = None,
        errors: str = ERRORS_LOGGED,
):
    """
    ``user_types`` / ``roles`` are decorator defaults. ``user_types_config`` /
    ``roles_config`` are dot-paths into bundle props; when set and resolvable,
    the resolved value overrides the decorator default at request time.

    ``errors="private"`` keeps the text of this method's unexpected errors out of the log and out of the answer; the
    log then holds their kinds, the places in the code and the request's id. The default, ``"logged"``, writes them
    whole.
    """
    resolved_user_types, resolved_roles = _normalize_visibility_selectors(
        user_types=user_types,
        roles=roles,
    )
    resolved_user_types_config = str(user_types_config).strip() if user_types_config else None
    resolved_roles_config = str(roles_config).strip() if roles_config else None

    resolved_errors = error_mode(errors)

    def _wrap(fn):
        method_name = getattr(fn, "__name__", "widget")
        resolved_alias = _clean_alias(alias, method_name)
        setattr(
            fn,
            UI_WIDGET_ATTR,
            UIWidgetSpec(
                method_name=method_name,
                alias=resolved_alias,
                icon=_normalize_icon_spec(icon),
                user_types=resolved_user_types,
                user_types_config=resolved_user_types_config,
                roles=resolved_roles,
                roles_config=resolved_roles_config,
                errors=resolved_errors,
            ),
        )
        return fn

    return _wrap


def mcp(
        *,
        alias: str | None = None,
        route: str = "operations",
        transport: str = "streamable-http",
        transport_config: str | None = None,
        auth: Dict[str, Any] | None = None,
        auth_config: str | None = None,
        user_types: List[str] | Tuple[str, ...] | None = None,
        roles: List[str] | Tuple[str, ...] | None = None,
        errors: str = ERRORS_LOGGED,
        tells_apps_its_tools: bool = False,
):
    """
    ``tells_apps_its_tools`` lets another app of the same tenant and project ask
    what this endpoint says about its tools (``call_bundle_tool_list``), without a
    person and without a right. Only for an endpoint whose list is the same for
    everybody: the method then runs with nobody's identity and without a request.

    ``transport`` is the decorator default. ``transport_config`` is a dot-path
    into bundle props; when set and resolvable, the resolved value overrides
    the decorator default at request time. Invalid transport values (not in
    the supported set) fall back silently to the decorator default.

    ``errors="private"`` keeps the text of this method's unexpected errors out of the log and out of the answer; the
    log then holds their kinds, the places in the code and the request's id. The default, ``"logged"``, writes them
    whole.
    """
    resolved_route = _normalize_api_route(route)
    resolved_transport = _normalize_mcp_transport(transport)
    if user_types or roles:
        raise ValueError(
            "@mcp(...) does not support proc-side visibility. "
            "Use auth/auth_config for MCP endpoint policy; bundle-local MCP apps may still "
            "perform domain-specific authorization after platform policy passes."
        )
    resolved_transport_config = str(transport_config).strip() if transport_config else None
    resolved_auth = _coerce_mcp_auth_spec(auth)
    resolved_auth_config = str(auth_config).strip() if auth_config else None

    resolved_errors = error_mode(errors)

    def _wrap(fn):
        method_name = getattr(fn, "__name__", "mcp")
        resolved_alias = _clean_alias(alias, method_name)
        setattr(
            fn,
            MCP_ENDPOINT_ATTR,
            MCPEndpointSpec(
                method_name=method_name,
                alias=resolved_alias,
                route=resolved_route,
                transport=resolved_transport,
                transport_config=resolved_transport_config,
                auth=resolved_auth,
                auth_config=resolved_auth_config,
                errors=resolved_errors,
                tells_apps_its_tools=tells_apps_its_tools is True,
            ),
        )
        return fn

    return _wrap


mcp_endpoint = mcp


def authority_provider(
        *,
        authority_id: str,
        authenticator_id: str | None = None,
        credential_kinds: List[str] | Tuple[str, ...] | None = None,
        audiences: List[str] | Tuple[str, ...] | None = None,
        label: str | None = None,
        transports: List[str] | Tuple[str, ...] | None = None,
):
    """Declare a bundle-local authority provider.

    The decorated async method is discoverable on proc where the bundle is
    loaded. Ingress may see the declaration metadata through the registry, but
    it must not import or execute the bundle-local verifier code.
    """
    resolved_authority_id = str(authority_id or "").strip()
    if not resolved_authority_id:
        raise ValueError("@authority_provider requires authority_id")
    resolved_authenticator_id = str(authenticator_id or "").strip()
    resolved_label = str(label or "").strip()
    resolved_transports = _tuple_str(transports) or ("local",)

    def _wrap(fn):
        method_name = getattr(fn, "__name__", "authority_provider")
        setattr(
            fn,
            AUTHORITY_PROVIDER_ATTR,
            AuthorityProviderDeclarationSpec(
                method_name=method_name,
                authority_id=resolved_authority_id,
                authenticator_id=resolved_authenticator_id,
                credential_kinds=_tuple_str(credential_kinds),
                audiences=_tuple_str(audiences),
                label=resolved_label,
                transports=resolved_transports,
            ),
        )
        return fn

    return _wrap


def on_reactive_event(fn):
    """
    Mark the bundle entrypoint method that receives conversation external events.

    A bundle has one discovered reactive entrypoint. If the bundle runs multiple
    internal agents, route inside this method using the event lane target:
    ``params["external_events"][].agent_id`` and/or the bound request context
    ``ExternalEventPayload.event.agent_id``. The platform partitions the
    conversation event lane by tenant/project/user/conversation/agent_id before
    this method is invoked.
    """
    setattr(
        fn,
        ON_MESSAGE_ATTR,
        OnMessageSpec(method_name=getattr(fn, "__name__", "run")),
    )
    return fn


def on_job(fn=None, *, errors: str = ERRORS_LOGGED):
    """Mark the method that runs the app's background jobs: ``@on_job``, or ``@on_job(errors="private")``."""
    resolved_errors = error_mode(errors)

    def _wrap(method):
        setattr(
            method,
            ON_JOB_ATTR,
            OnJobSpec(method_name=getattr(method, "__name__", "on_job"), errors=resolved_errors),
        )
        return method

    return _wrap if fn is None else _wrap(fn)


def process_offline_events(fn):
    """
    Mark an entrypoint method that materializes accepted external events while
    no live turn owns the target lane.

    The processor discovers this surface on the bundle entrypoint. The method
    is expected to drain/materialize non-reactive events for the supplied
    id-card and return before the first reactive event that must start normal
    turn processing.
    """

    setattr(
        fn,
        PROCESS_OFFLINE_EVENTS_ATTR,
        ProcessOfflineEventsSpec(method_name=getattr(fn, "__name__", "process_offline_events")),
    )
    return fn


def ui_main(fn):
    setattr(
        fn,
        UI_MAIN_ATTR,
        UIMainSpec(method_name=getattr(fn, "__name__", "main_ui")),
    )
    return fn


def venv(
        *,
        requirements: str = "requirements.txt",
        python: str | None = None,
        timeout_seconds: int | None = None,
):
    """Run the decorated callable inside a cached per-bundle venv subprocess."""

    meta = {
        "requirements": str(requirements or "requirements.txt").strip() or "requirements.txt",
        "python": str(python).strip() if python else None,
        "timeout_seconds": int(timeout_seconds) if timeout_seconds is not None else None,
    }

    def _wrap(fn):
        is_async = asyncio.iscoroutinefunction(fn)

        if is_async:
            @functools.wraps(fn)
            async def _async_wrapper(*args, **kwargs):
                if os.environ.get(_BUNDLE_VENV_EXEC_ENV) == "1":
                    return await fn(*args, **kwargs)
                return await asyncio.to_thread(_execute_in_bundle_venv, fn, meta, args, kwargs)

            setattr(_async_wrapper, BUNDLE_VENV_ATTR, meta)
            return _async_wrapper

        @functools.wraps(fn)
        def _sync_wrapper(*args, **kwargs):
            if os.environ.get(_BUNDLE_VENV_EXEC_ENV) == "1":
                return fn(*args, **kwargs)
            return _execute_in_bundle_venv(fn, meta, args, kwargs)

        setattr(_sync_wrapper, BUNDLE_VENV_ATTR, meta)
        return _sync_wrapper

    return _wrap


_VALID_CRON_SPANS = frozenset({"process", "instance", "system"})


def cron(
        *,
        alias: str | None = None,
        cron_expression: str | None = None,
        expr_config: str | None = None,
        timezone: str | None = None,
        tz_config: str | None = None,
        span: str = "system",
        errors: str = ERRORS_LOGGED,
):
    """
    Mark a bundle method as a scheduled job.

    Args:
        alias: human-readable job name used as a stable identifier. Defaults
            to the method name if not provided.
        cron_expression: inline cron expression, e.g. ``"*/15 * * * *"``.
        expr_config: dot-separated path into bundle props/config, e.g.
            ``"apps.app1.routines.cron"``. If provided, takes precedence over
            ``cron_expression`` at runtime. If the resolved value is missing,
            blank, or ``"disable"``, the job is not scheduled.
        timezone: IANA timezone used to interpret the cron expression,
            e.g. ``"Europe/Berlin"``. Defaults to UTC when omitted.
        tz_config: dot-separated path into bundle props/config for the
            timezone override. If provided and resolved to a non-blank string,
            it takes precedence over ``timezone`` at runtime.
        span: exclusivity level — one of ``"process"``, ``"instance"``,
            ``"system"``. Defaults to ``"system"``.
        errors: ``"private"`` keeps the text of the job's errors out of the log;
            ``"logged"`` (default) writes them whole.

    Feature gating uses the canonical bundle-props path
    ``enabled.cron.<alias>`` (resolved by the platform). When that value is
    falsy, the job is not scheduled. Bundle-level ``enabled.bundle = false``
    overrides per-job values.
    """
    span_norm = str(span).strip().lower() if span else "system"
    if span_norm not in _VALID_CRON_SPANS:
        raise ValueError(
            f"Invalid cron span: {span!r}. Must be one of: process, instance, system"
        )

    resolved_errors = error_mode(errors)

    def _wrap(fn):
        method_name = getattr(fn, "__name__", "cron_job")
        resolved_alias = _clean_alias(alias, method_name)
        if "." in resolved_alias:
            raise ValueError(
                f"@cron alias must not contain '.': {resolved_alias!r}. "
                f"Aliases are mapped to the canonical enabled path "
                f"'enabled.cron.<alias>'."
            )
        setattr(
            fn,
            CRON_JOB_ATTR,
            CronJobSpec(
                method_name=method_name,
                alias=resolved_alias,
                cron_expression=str(cron_expression).strip() if cron_expression is not None else None,
                expr_config=str(expr_config).strip() if expr_config is not None else None,
                timezone=str(timezone).strip() if timezone is not None else None,
                tz_config=str(tz_config).strip() if tz_config is not None else None,
                span=span_norm,
                errors=resolved_errors,
            ),
        )
        return fn

    return _wrap


# The values data_bus_handler(delivery=...) accepts. An application that must also load on an older platform reads
# it with getattr(bundle_loader, "DATA_BUS_DELIVERY_MODES", ()) before passing delivery=.
DATA_BUS_DELIVERY_MODES = _DATA_BUS_DELIVERY_MODES
# The same for admission=: a platform without it has no DATA_BUS_ADMISSION_MODES.
DATA_BUS_ADMISSION_MODES = _DATA_BUS_ADMISSION_MODES


def data_bus_handler(
        *,
        subject: str,
        operation_id: str | None = None,
        partition_by: str = "none",
        ordering: str = "parallel",
        idempotency: str = "optional",
        user_types: List[str] | Tuple[str, ...] | None = None,
        roles: List[str] | Tuple[str, ...] | None = None,
        max_concurrency: int = 1,
        delivery: str = "durable",
        admission: str = "worker",
        errors: str = ERRORS_LOGGED,
):
    """
    Mark a bundle method as a Data Bus subject handler.

    Data Bus handlers process durable, bundle-scoped inbound messages from the
    runtime-managed Redis Streams path. Data Bus routing is by ``subject``; when
    a handler needs serialized object mutation, use ``partition_by="object_ref"``
    with ``ordering="serial_per_partition"``. This is separate from conversation
    event lanes, which route agent-visible events by ``agent_id``.

    ``max_concurrency`` (default 1) lets one application worker run up to that many of this handler's messages at
    once; partition locks still keep same-partition messages serial. The handlers' time limit is the application's
    ``data_bus.handler_timeout_seconds`` property (default ``DATA_BUS_HANDLER_TIMEOUT_SECONDS``).

    ``delivery`` is one of ``DATA_BUS_DELIVERY_MODES``: ``"durable"`` (default, the stream above) or
    ``"transient"``: the message travels on the application's live Pub/Sub channel, runs at most once across proc
    replicas and is stored nowhere (no stream entry, result record, retry or DLQ). A transient subject must also be
    listed in the application's ``data_bus.transient_subjects`` property; on a mismatch proc leaves that subject
    inactive on the transient lane (the durable handlers keep running). Any other value is refused here.

    ``admission`` is one of ``DATA_BUS_ADMISSION_MODES``: ``"worker"`` (default) reads the sender's live Card before
    the handler runs; with ``"handler"`` the handler does it itself, once, with ``await ctx.admit()`` right before it
    acts, and has no rights until then. The subject must also be listed in the application's
    ``data_bus.handler_admitted_subjects`` property, else the worker admits as before. Durable async handlers only.

    ``errors="private"`` keeps the text of this method's unexpected errors out of the log and out of the answer; the
    log then holds their kinds, the places in the code and the request's id. The default, ``"logged"``, writes them
    whole.
    """
    resolved_max_concurrency = validate_handler_runtime_values(max_concurrency=max_concurrency)
    resolved_subject, resolved_partition_by, resolved_ordering, resolved_idempotency = (
        validate_handler_spec_values(
            subject=subject,
            partition_by=partition_by,
            ordering=ordering,
            idempotency=idempotency,
        )
    )
    resolved_delivery = validate_handler_delivery_values(delivery=delivery, ordering=resolved_ordering)
    resolved_user_types, resolved_roles = _normalize_visibility_selectors(
        user_types=user_types,
        roles=roles,
    )
    resolved_operation_id, operation_id_explicit = data_bus_application_operation_id(
        subject=resolved_subject,
        operation_id=operation_id,
    )

    resolved_errors = error_mode(errors)

    def _wrap(fn):
        method_name = getattr(fn, "__name__", "data_bus_handler")
        resolved_admission = validate_handler_admission(
            admission=admission, delivery=resolved_delivery, is_async=inspect.iscoroutinefunction(fn))
        setattr(
            fn,
            DATA_BUS_HANDLER_ATTR,
            DataBusHandlerSpec(
                method_name=method_name,
                subject=resolved_subject,
                operation_id=resolved_operation_id,
                operation_id_explicit=operation_id_explicit,
                partition_by=resolved_partition_by,
                ordering=resolved_ordering,
                idempotency=resolved_idempotency,
                user_types=resolved_user_types,
                roles=resolved_roles,
                max_concurrency=resolved_max_concurrency,
                delivery=resolved_delivery,
                admission=resolved_admission,
                errors=resolved_errors,
            ),
        )
        return fn

    return _wrap


def _sanitize_bundle_segment(raw: str) -> str:
    safe = "".join(ch if ch.isalnum() or ch in ("-", "_", ".") else "-" for ch in (raw or ""))
    safe = safe.strip("-_")
    return safe or "default"


def _resolve_bundle_root_for_callable(fn: Callable[..., Any]) -> Path:
    file_path = Path(inspect.getsourcefile(fn) or inspect.getfile(fn)).resolve()
    search_dir = file_path.parent
    for candidate in (search_dir, *search_dir.parents):
        if (candidate / "entrypoint.py").exists():
            return candidate.resolve()
    return search_dir.resolve()


def _resolve_bundle_module_name(bundle_root: Path, fn: Callable[..., Any]) -> str:
    file_path = Path(inspect.getsourcefile(fn) or inspect.getfile(fn)).resolve()
    rel = file_path.relative_to(bundle_root.resolve())
    if rel.name == "__init__.py":
        parts = rel.parts[:-1]
    else:
        parts = rel.with_suffix("").parts
    if not parts:
        raise ValueError(f"Cannot derive bundle module name for {file_path}")
    return ".".join(parts)


def _resolve_bundle_id_for_root(bundle_root: Path) -> str:
    key = str(bundle_root.resolve())
    with _bundle_declared_id_lock:
        cached = _bundle_declared_id_cache.get(key)
        if cached:
            return cached
    declared = get_declared_bundle_id(bundle_root, "entrypoint") or bundle_root.name
    resolved = str(declared or bundle_root.name).strip() or bundle_root.name
    with _bundle_declared_id_lock:
        _bundle_declared_id_cache[key] = resolved
    return resolved


def _bundle_venv_dir(bundle_id: str) -> Path:
    from kdcube_ai_app.infra.plugin.bundle_storage import resolve_bundle_storage_root

    return (resolve_bundle_storage_root() / "_bundle_venvs" / _sanitize_bundle_segment(bundle_id)).resolve()


def _bundle_venv_python_path(venv_dir: Path) -> Path:
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def _bundle_venv_stamp_path(venv_dir: Path) -> Path:
    return venv_dir / _BUNDLE_VENV_STAMP_FILE


def _bundle_requirements_hash(requirements_path: Path) -> str:
    if not requirements_path.exists():
        return "missing"
    return hashlib.sha256(requirements_path.read_bytes()).hexdigest()


def _read_bundle_venv_stamp(venv_dir: Path) -> dict[str, Any]:
    stamp_path = _bundle_venv_stamp_path(venv_dir)
    if not stamp_path.exists():
        return {}
    try:
        return json.loads(stamp_path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _write_bundle_venv_stamp(
    *,
    venv_dir: Path,
    bundle_id: str,
    requirements_path: Path,
    requirements_hash: str,
    base_python: str,
) -> None:
    stamp = {
        "bundle_id": bundle_id,
        "requirements_path": str(requirements_path),
        "requirements_hash": requirements_hash,
        "base_python": base_python,
        "built_at": int(time.time()),
        "build_id": time.time_ns(),
    }
    _bundle_venv_stamp_path(venv_dir).write_text(json.dumps(stamp, indent=2, sort_keys=True), encoding="utf-8")


def _current_runtime_site_paths() -> list[str]:
    try:
        import site as _site
    except Exception:
        return []
    paths: list[str] = []
    for raw in list(_site.getsitepackages()) + [_site.getusersitepackages()]:
        text = str(raw or "").strip()
        if not text:
            continue
        candidate = Path(text).expanduser()
        if candidate.exists():
            paths.append(str(candidate.resolve()))
    deduped: list[str] = []
    seen: set[str] = set()
    for item in paths:
        if item in seen:
            continue
        seen.add(item)
        deduped.append(item)
    return deduped


def _runtime_support_pythonpath() -> str:
    excluded = set(_current_runtime_site_paths())
    preferred_roots: list[str] = []
    package_root = str(Path(__file__).resolve().parents[3])
    preferred_roots.append(package_root)
    raw_env = os.environ.get("PYTHONPATH") or ""
    if raw_env:
        preferred_roots.extend([item for item in raw_env.split(os.pathsep) if item])

    deduped: list[str] = []
    seen: set[str] = set()
    for raw in preferred_roots:
        text = str(raw or "").strip()
        if not text:
            continue
        try:
            resolved = str(Path(text).expanduser().resolve())
        except Exception:
            resolved = text
        if resolved in excluded or resolved in seen:
            continue
        if resolved and Path(resolved).exists():
            seen.add(resolved)
            deduped.append(resolved)
    return os.pathsep.join(deduped)


def _bundle_venv_subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    pythonpath = _runtime_support_pythonpath()
    if pythonpath:
        env["PYTHONPATH"] = pythonpath
    env.pop(_BUNDLE_VENV_EXEC_ENV, None)
    return env


def _bundle_venv_build_env() -> dict[str, str]:
    """
    Environment for creating the bundle venv itself.

    Strip nested-venv and IDE/debugger variables so `python -m venv` and
    ensurepip do not inherit a contaminated launch environment from proc.
    """
    env = os.environ.copy()
    for key in list(env.keys()):
        if key in _BUNDLE_VENV_STRIP_ENV_KEYS or key.startswith(_BUNDLE_VENV_STRIP_ENV_PREFIXES):
            env.pop(key, None)
    env.pop(_BUNDLE_VENV_EXEC_ENV, None)
    return env


def _bundle_venv_base_python(meta: dict[str, Any]) -> str:
    requested = str(meta.get("python") or "").strip()
    if requested:
        return requested
    base = str(getattr(sys, "_base_executable", "") or "").strip()
    if base:
        return base
    return sys.executable


def _query_site_packages_for_python(python_executable: Path) -> list[Path]:
    proc = subprocess.run(
        [str(python_executable), "-c", "import json, site; print(json.dumps(site.getsitepackages()))"],
        capture_output=True,
        text=True,
        check=True,
    )
    data = json.loads(proc.stdout.strip() or "[]")
    return [Path(item).expanduser().resolve() for item in data if item]


def _write_runtime_overlay_pth(venv_python: Path) -> None:
    site_packages = _query_site_packages_for_python(venv_python)
    if not site_packages:
        return
    runtime_paths = _current_runtime_site_paths()
    content = "\n".join(runtime_paths) + ("\n" if runtime_paths else "")
    for site_dir in site_packages:
        site_dir.mkdir(parents=True, exist_ok=True)
        (site_dir / _BUNDLE_VENV_RUNTIME_PTH).write_text(content, encoding="utf-8")


def _primary_site_packages_for_venv(venv_python: Path) -> Path:
    site_packages = _query_site_packages_for_python(venv_python)
    if not site_packages:
        raise RuntimeError(f"Cannot resolve site-packages for bundle venv python: {venv_python}")
    return site_packages[0]


def _bundle_venv_lock(lock_key: str) -> threading.Lock:
    with _bundle_venv_locks_guard:
        lock = _bundle_venv_locks.get(lock_key)
        if lock is None:
            lock = threading.Lock()
            _bundle_venv_locks[lock_key] = lock
        return lock


def _run_checked_subprocess(
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    timeout: int | None = None,
    label: str,
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        stderr = (proc.stderr or "").strip()
        stdout = (proc.stdout or "").strip()
        details = stderr or stdout or f"exit code {proc.returncode}"
        _log.error(
            "[bundle.venv] subprocess failed: label=%s returncode=%s cmd=%r\nstdout:\n%s\nstderr:\n%s",
            label,
            proc.returncode,
            cmd,
            stdout or "<empty>",
            stderr or "<empty>",
        )
        raise RuntimeError(f"{label} failed: {details}")
    return proc


def _build_bundle_venv(
    *,
    venv_dir: Path,
    bundle_id: str,
    base_python: str,
    requirements_path: Path,
    requirements_hash: str,
) -> None:
    temp_dir = venv_dir.with_name(f"{venv_dir.name}.tmp-{os.getpid()}-{time.time_ns()}")
    if temp_dir.exists():
        shutil.rmtree(temp_dir, ignore_errors=True)
    try:
        _run_checked_subprocess(
            [base_python, "-m", "venv", "--without-pip", str(temp_dir)],
            env=_bundle_venv_build_env(),
            label=f"create bundle venv for {bundle_id}",
        )
        venv_python = _bundle_venv_python_path(temp_dir)
        _write_runtime_overlay_pth(venv_python)
        requirements_text = requirements_path.read_text(encoding="utf-8").strip() if requirements_path.exists() else ""
        if requirements_text:
            target_site = _primary_site_packages_for_venv(venv_python)
            _run_checked_subprocess(
                [
                    base_python,
                    "-m",
                    "pip",
                    "install",
                    "--disable-pip-version-check",
                    "--upgrade",
                    "--target",
                    str(target_site),
                    "-r",
                    str(requirements_path),
                ],
                env=_bundle_venv_build_env(),
                label=f"install bundle requirements for {bundle_id}",
            )
        if venv_dir.exists():
            shutil.rmtree(venv_dir, ignore_errors=True)
        temp_dir.replace(venv_dir)
        _write_bundle_venv_stamp(
            venv_dir=venv_dir,
            bundle_id=bundle_id,
            requirements_path=requirements_path,
            requirements_hash=requirements_hash,
            base_python=base_python,
        )
    except Exception:
        _log.exception("[bundle.venv] failed to build cached venv for bundle=%s path=%s", bundle_id, temp_dir)
        raise
    finally:
        if temp_dir.exists():
            shutil.rmtree(temp_dir, ignore_errors=True)


def _ensure_bundle_venv(
    *,
    bundle_id: str,
    requirements_path: Path,
    meta: dict[str, Any],
) -> Path:
    venv_dir = _bundle_venv_dir(bundle_id)
    requirements_hash = _bundle_requirements_hash(requirements_path)
    base_python = _bundle_venv_base_python(meta)
    lock = _bundle_venv_lock(str(venv_dir))
    with lock:
        stamp = _read_bundle_venv_stamp(venv_dir)
        venv_python = _bundle_venv_python_path(venv_dir)
        should_rebuild = (
            not venv_python.exists()
            or stamp.get("requirements_hash") != requirements_hash
        )
        if should_rebuild:
            venv_dir.parent.mkdir(parents=True, exist_ok=True)
            _build_bundle_venv(
                venv_dir=venv_dir,
                bundle_id=bundle_id,
                base_python=base_python,
                requirements_path=requirements_path,
                requirements_hash=requirements_hash,
            )
            venv_python = _bundle_venv_python_path(venv_dir)
        else:
            _write_runtime_overlay_pth(venv_python)
        return venv_python


def _resolve_bundle_callable_from_module(mod: types.ModuleType, qualname: str) -> Callable[..., Any]:
    if "<locals>" in qualname:
        raise ValueError(f"@venv does not support local nested callables: {qualname}")
    target: Any = mod
    for part in qualname.split("."):
        target = getattr(target, part)
    if not callable(target):
        raise TypeError(f"Resolved venv target is not callable: {qualname}")
    return target


def _resolve_bundle_callable(bundle_root: Path, module_name: str, qualname: str) -> Callable[..., Any]:
    mod = _load_module_from_dir(bundle_root, module_name)
    return _resolve_bundle_callable_from_module(mod, qualname)


def _venv_module_context(fn: Callable[..., Any]) -> tuple[Path, str, str | None]:
    """
    Return the module container root, module name relative to that root, and
    optional virtual root package used to import the callable.

    For normal bundle-local modules this resolves to:
      - container root = bundle root
      - module name = e.g. "service"

    For bundles loaded through a parent container plus a module like
    "user-mgmt@1-0.entrypoint", proc imports the callable from a module named
    "kdcube_bundle_<hash>.user-mgmt@1-0.service". In that case the child must
    recreate the same module path from the parent container root rather than
    re-importing from the concrete bundle root only.
    """
    file_path = Path(inspect.getsourcefile(fn) or inspect.getfile(fn)).resolve()
    bundle_root = _resolve_bundle_root_for_callable(fn)
    fn_module = str(getattr(fn, "__module__", "") or "").strip()
    if fn_module.startswith("kdcube_bundle_"):
        module_root = fn_module.split(".", 1)[0]
        suffix = fn_module[len(module_root) + 1 :] if len(fn_module) > len(module_root) else ""
        if suffix:
            parts = suffix.split(".")
            container_root = file_path.parents[len(parts) - 1]
            return container_root.resolve(), suffix, module_root
        return bundle_root, _resolve_bundle_module_name(bundle_root, fn), module_root
    if fn_module and fn_module != "__main__":
        parts = fn_module.split(".")
        container_root = file_path.parents[len(parts) - 1]
        return container_root.resolve(), fn_module, None
    return bundle_root, _resolve_bundle_module_name(bundle_root, fn), None


def _bundle_venv_entry_main() -> int:
    if len(sys.argv) != 5:
        raise SystemExit("usage: python -c ... <request.json> <args.pkl> <kwargs.pkl> <response.pkl>")
    request_path = Path(sys.argv[1]).resolve()
    args_path = Path(sys.argv[2]).resolve()
    kwargs_path = Path(sys.argv[3]).resolve()
    response_path = Path(sys.argv[4]).resolve()
    os.environ[_BUNDLE_VENV_EXEC_ENV] = "1"
    try:
        payload = json.loads(request_path.read_text(encoding="utf-8"))
        module_container_root = Path(
            str(payload.get("module_container_root") or payload["bundle_root"])
        ).resolve()
        module_name = str(payload["module_name"])
        module_root = str(payload.get("module_root") or "").strip() or None
        if module_root is None:
            root = str(module_container_root)
            if root not in sys.path:
                sys.path.insert(0, root)
        mod = (
            _load_module_from_dir_with_root(module_container_root, module_name, root_pkg=module_root)
            if module_root
            else _load_from_sys_with_path_on_syspath(module_container_root, module_name)
        )
        args = pickle.loads(args_path.read_bytes())
        kwargs = pickle.loads(kwargs_path.read_bytes())
        target = _resolve_bundle_callable_from_module(mod, str(payload["qualname"]))
        result = target(*args, **kwargs)
        if inspect.isawaitable(result):
            result = asyncio.run(result)
        envelope = {"ok": True, "result": result}
    except Exception as exc:
        envelope = {
            "ok": False,
            "error_type": exc.__class__.__name__,
            "message": str(exc),
            "traceback": traceback.format_exc(),
        }
    response_path.write_bytes(pickle.dumps(envelope, protocol=pickle.HIGHEST_PROTOCOL))
    return 0


def _execute_in_bundle_venv(
    fn: Callable[..., Any],
    meta: dict[str, Any],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> Any:
    bundle_root = _resolve_bundle_root_for_callable(fn)
    module_container_root, module_name, module_root = _venv_module_context(fn)
    bundle_id = _resolve_bundle_id_for_root(bundle_root)
    requirements_path = Path(str(meta.get("requirements") or "requirements.txt"))
    if not requirements_path.is_absolute():
        requirements_path = (bundle_root / requirements_path).resolve()
    timeout_seconds = meta.get("timeout_seconds")
    try:
        venv_python = _ensure_bundle_venv(
            bundle_id=bundle_id,
            requirements_path=requirements_path,
            meta=meta,
        )
    except Exception:
        _log.exception(
            "[bundle.venv] failed to prepare venv for bundle=%s callable=%s requirements=%s",
            bundle_id,
            fn.__qualname__,
            requirements_path,
        )
        raise
    try:
        args_payload = pickle.dumps(args, protocol=pickle.HIGHEST_PROTOCOL)
        kwargs_payload = pickle.dumps(kwargs, protocol=pickle.HIGHEST_PROTOCOL)
    except Exception as exc:
        raise TypeError(f"Arguments for @venv callable {fn.__qualname__} are not serializable: {exc}") from exc

    import tempfile

    with tempfile.TemporaryDirectory(prefix="bundle-venv-", dir=str(_bundle_venv_dir(bundle_id))) as temp_dir:
        temp_root = Path(temp_dir)
        request_path = temp_root / "request.json"
        args_path = temp_root / "args.pkl"
        kwargs_path = temp_root / "kwargs.pkl"
        response_path = temp_root / "response.pkl"
        request_path.write_text(
            json.dumps(
                {
                    "bundle_root": str(bundle_root),
                    "module_container_root": str(module_container_root),
                    "module_name": module_name,
                    "module_root": module_root,
                    "qualname": fn.__qualname__,
                },
                sort_keys=True,
            ),
            encoding="utf-8",
        )
        args_path.write_bytes(args_payload)
        kwargs_path.write_bytes(kwargs_payload)
        env = _bundle_venv_subprocess_env()
        env[_BUNDLE_VENV_EXEC_ENV] = "1"
        cmd = [
            str(venv_python),
            "-c",
            "from kdcube_ai_app.infra.plugin.bundle_loader import _bundle_venv_entry_main as _m; raise SystemExit(_m())",
            str(request_path),
            str(args_path),
            str(kwargs_path),
            str(response_path),
        ]
        try:
            _run_checked_subprocess(
                cmd,
                env=env,
                timeout=int(timeout_seconds) if timeout_seconds is not None else None,
                label=f"run bundle venv callable {bundle_id}:{fn.__qualname__}",
            )
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError(
                f"Timed out running @venv callable {bundle_id}:{fn.__qualname__} after {timeout_seconds} seconds"
            ) from exc
        if not response_path.exists():
            raise RuntimeError(f"No response produced by @venv callable {bundle_id}:{fn.__qualname__}")
        response = pickle.loads(response_path.read_bytes())
    if response.get("ok"):
        return response.get("result")
    _log.error(
        "[bundle.venv] callable failed in child: bundle=%s qualname=%s error_type=%s message=%s\n%s",
        bundle_id,
        fn.__qualname__,
        response.get("error_type"),
        response.get("message"),
        (response.get("traceback") or "").rstrip() or "<no traceback>",
    )
    raise RuntimeError(
        f"@venv callable failed: {response.get('error_type')}: {response.get('message')}\n"
        f"{response.get('traceback') or ''}".rstrip()
    )


# --------------------------------------------------------------------------------------
# Spec & caches
# --------------------------------------------------------------------------------------

# Backward-compatible public name. New code should use BundleSpec.
AgenticBundleSpec = BundleSpec

_module_cache: Dict[str, types.ModuleType] = {}
_singleton_cache: Dict[str, Tuple[Any, types.ModuleType]] = {}
_manifest_cache: Dict[str, "BundleInterfaceManifest"] = {}
_bundle_load_done: set[str] = set()
_bundle_load_inflight: set[str] = set()
_bundle_load_lock = threading.Lock()
_bundle_load_tasks: dict[str, asyncio.Task] = {}
_bundle_load_async_lock = asyncio.Lock()
# Static-entrypoint "done" set. The value stores the source signature at the
# time the build completed (or None for callers that don't supply one). This
# lets HTML-entrypoint requests detect a source change without waiting for an
# explicit `kdcube reload` — the route passes a `signature_provider`, and the
# short-circuit only fires when the provider reports the same signature that
# was captured at the previous successful build.
_bundle_static_entrypoint_load_done: dict[str, str | None] = {}
_bundle_static_entrypoint_load_tasks: dict[str, asyncio.Task] = {}
_bundle_static_entrypoint_load_lock = asyncio.Lock()


class BundleLoadInvalidatedError(RuntimeError):
    """The runtime invalidated an in-flight bundle load after a config change."""


def _is_base_workflow_subclass(target: Any) -> bool:
    """Best-effort check without importing the heavy workflow module here."""
    cls = target if inspect.isclass(target) else type(target)
    try:
        mro = inspect.getmro(cls)
    except Exception:
        return False
    for base in mro:
        if (
            getattr(base, "__name__", "") == "BaseWorkflow"
            and str(getattr(base, "__module__", "")).endswith(".solutions.chatbot.base_workflow")
        ):
            return True
    return False


def _raise_if_singleton_base_workflow(target: Any, *, spec: BundleSpec) -> None:
    if not _is_base_workflow_subclass(target):
        return
    raise TypeError(
        "Invalid singleton bundle entrypoint: BaseWorkflow subclasses are per-message orchestrators, "
        "not decorated singleton bundle entrypoints. Decorate a BaseEntrypoint-family class "
        "(BaseEntrypoint, BaseEntrypointWithEconomics, BaseEntrypointWithMemory, or "
        "BaseEntrypointWithEconomicsAndMemory) and create the BaseWorkflow subclass inside the "
        "entrypoint turn execution. "
        f"spec.path={spec.path!r} module={spec.module!r}"
    )


def _raise_if_singleton_proves_callers(instance: Any, *, spec: BundleSpec) -> None:
    """Refuse a shared instance with an operation that is called as the calling app (``caller_proof``).

    Such a call would rebind the instance to nobody while it may still serve the surrounding person's request.
    """
    target = type(instance)
    declared = sorted(
        name for name in dir(target)
        if getattr(getattr(getattr(target, name, None), API_METHOD_ATTR, None), "service_proved", False)
    )
    if declared:
        raise ValueError(
            f"An app kept as one shared instance (singleton) cannot declare caller_proof={CALLER_PROOF_SERVICE!r}: "
            f"app {spec.id or spec.path!r}, operations {', '.join(declared)}. Set singleton: false, or remove the "
            "declaration."
        )


# --------------------------------------------------------------------------------------
# Background work owned by one load of an application
# --------------------------------------------------------------------------------------
#
# ``on_bundle_load`` is awaited during preparation, so work that may wait on
# something outside the application (another application, a remote service)
# must not be awaited there. An application schedules it with
# :func:`start_bundle_background_task` instead: the loader holds a strong
# reference to the task, keyed by the load it belongs to, logs how it ended,
# and cancels it when that load is evicted (``evict_bundle_scope``, a reload)
# or the process shuts down (:func:`cancel_bundle_background_tasks`).
#
# A cancellation is a request, not a guarantee that the task has stopped: a
# task may be inside a call when its load is evicted. The task therefore
# receives its :class:`BundleBackgroundScope` and checks ``scope.is_current()``
# before each attempt and again right before it writes anything shared.
# Eviction cancels only these tasks and the load task it already cancels;
# never a caller awaiting the load.


@dataclass(frozen=True)
class BundleBackgroundScope:
    """The load a background task belongs to.

    ``is_current()`` stays true until that load is evicted or the loader's
    caches are cleared; a task whose scope is no longer current must end
    without writing.
    """

    cache_key: str
    load_key: str
    generation: int

    def is_current(self) -> bool:
        return _bundle_scope_generations.get(self.cache_key, 0) == self.generation


_bundle_scope_generations: dict[str, int] = {}
_bundle_background_tasks: dict[str, set[asyncio.Task]] = {}
_current_bundle_load_scope: contextvars.ContextVar[BundleBackgroundScope | None] = contextvars.ContextVar(
    "kdcube_current_bundle_load_scope", default=None
)


def _bundle_load_scope(spec: BundleSpec, comm_context: ExternalEventPayload) -> BundleBackgroundScope:
    cache_key = _cache_key(spec)
    return BundleBackgroundScope(
        cache_key=cache_key,
        load_key=_bundle_load_key(spec, comm_context),
        # Recorded, so a clear of every app's caches advances a scope that no
        # eviction has advanced yet.
        generation=_bundle_scope_generations.setdefault(cache_key, 0),
    )


def _advance_bundle_scope_generation(cache_key: str) -> None:
    _bundle_scope_generations[cache_key] = _bundle_scope_generations.get(cache_key, 0) + 1


def current_bundle_load_scope() -> BundleBackgroundScope | None:
    """The load whose ``on_bundle_load`` is running in this context, if any."""
    return _current_bundle_load_scope.get()


def _forget_bundle_background_task(load_key: str, task: asyncio.Task, name: str) -> None:
    owned = _bundle_background_tasks.get(load_key)
    if owned is not None:
        owned.discard(task)
        if not owned:
            _bundle_background_tasks.pop(load_key, None)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logging.getLogger("bundle.background").error(
            "[bundle.background] task failed: name=%s load=%s error=%s: %s",
            name, load_key, type(exc).__name__, exc,
        )


def start_bundle_background_task(
    work: Callable[[BundleBackgroundScope], Awaitable[Any]],
    *,
    name: str,
    scope: BundleBackgroundScope | None = None,
) -> asyncio.Task | None:
    """Run ``work(scope)`` in the background, owned by the current application load.

    Call it from ``on_bundle_load`` (or pass the ``scope`` explicitly). It
    returns ``None`` and starts nothing when there is no load in context, or
    when that load was evicted before the task could start, so a task never
    outlives the load that scheduled it. ``on_bundle_load`` must not await the
    returned task.
    """
    scope = scope or current_bundle_load_scope()
    if scope is None or not scope.is_current():
        return None
    task = asyncio.get_running_loop().create_task(work(scope), name=f"bundle-background:{name}")
    _bundle_background_tasks.setdefault(scope.load_key, set()).add(task)
    task.add_done_callback(lambda done: _forget_bundle_background_task(scope.load_key, done, name))
    return task


def bundle_background_task_count(load_key: str | None = None) -> int:
    """How many background tasks are registered (for one load, or in all)."""
    if load_key is not None:
        return len(_bundle_background_tasks.get(load_key, ()))
    return sum(len(tasks) for tasks in _bundle_background_tasks.values())


def _cancel_bundle_background_tasks_where(match: Callable[[str], bool]) -> list[asyncio.Task]:
    cancelled: list[asyncio.Task] = []
    for load_key in tuple(_bundle_background_tasks):
        if not match(load_key):
            continue
        for task in tuple(_bundle_background_tasks.get(load_key, ())):
            if not task.done():
                task.cancel()
                cancelled.append(task)
    return cancelled


async def cancel_bundle_background_tasks(
    *,
    tenant: str | None = None,
    project: str | None = None,
    timeout_seconds: float = 5.0,
) -> int:
    """Cancel the background tasks of every load (or of one tenant/project) and wait for them.

    Waits at most ``timeout_seconds``; a task still running then is logged by
    name and left to the event loop's own teardown. Returns how many tasks
    were cancelled.
    """
    suffix = f"::{tenant or 'default'}::{project or 'default'}" if tenant or project else ""
    tasks = _cancel_bundle_background_tasks_where(lambda load_key: not suffix or load_key.endswith(suffix))
    if not tasks:
        return 0
    _done, pending = await asyncio.wait(tasks, timeout=max(0.0, float(timeout_seconds)))
    for task in pending:
        logging.getLogger("bundle.background").warning(
            "[bundle.background] task still running after cancellation: %s", task.get_name(),
        )
    return len(tasks)


async def _cleanup_bundle_load_task(load_key: str, task: asyncio.Task) -> None:
    succeeded = False
    try:
        exc = task.exception()
    except BaseException:
        exc = None
    else:
        succeeded = exc is None

    async with _bundle_load_async_lock:
        if _bundle_load_tasks.get(load_key) is not task:
            return
        _bundle_load_tasks.pop(load_key, None)
        if succeeded:
            _bundle_load_done.add(load_key)
    with _bundle_load_lock:
        _bundle_load_inflight.discard(load_key)


def _schedule_bundle_load_cleanup(load_key: str, task: asyncio.Task) -> None:
    loop = asyncio.get_running_loop()

    def _on_done(done_task: asyncio.Task) -> None:
        try:
            loop.create_task(_cleanup_bundle_load_task(load_key, done_task))
        except RuntimeError:
            pass

    task.add_done_callback(_on_done)


async def _cleanup_static_entrypoint_load_task(
    load_key: str,
    task: asyncio.Task,
    *,
    captured_signature: str | None = None,
) -> None:
    """
    Remove a completed process-local static entrypoint load task.

    The identity check is important: invalidation or a retry may have already
    removed/replaced the task for this key. In that case this callback must not
    touch the newer state.

    `captured_signature` is the source signature observed at the moment the
    task was installed. We store it in `_done` on success so the next request
    can compare it against the current source signature and rebuild if they
    differ.
    """
    succeeded = False
    try:
        exc = task.exception()
    except BaseException:
        exc = None
    else:
        succeeded = exc is None

    async with _bundle_static_entrypoint_load_lock:
        if _bundle_static_entrypoint_load_tasks.get(load_key) is not task:
            return
        _bundle_static_entrypoint_load_tasks.pop(load_key, None)
        if succeeded:
            _bundle_static_entrypoint_load_done[load_key] = captured_signature


def _schedule_static_entrypoint_load_cleanup(
    load_key: str,
    task: asyncio.Task,
    *,
    captured_signature: str | None = None,
) -> None:
    loop = asyncio.get_running_loop()

    def _on_done(done_task: asyncio.Task) -> None:
        try:
            loop.create_task(
                _cleanup_static_entrypoint_load_task(
                    load_key,
                    done_task,
                    captured_signature=captured_signature,
                )
            )
        except RuntimeError:
            pass

    task.add_done_callback(_on_done)


def _cancel_task_if_pending(task: asyncio.Task | None) -> None:
    if task is None or task.done():
        return
    try:
        task.cancel()
    except Exception:
        pass

def _cache_key(spec: BundleSpec) -> str:
    return f"{spec.id}::{Path(spec.path).resolve()}::{spec.module or ''}"

def cache_key_for_spec(spec: BundleSpec) -> str:
    return _cache_key(spec)

def _tp_from_ctx(ctx: ExternalEventPayload) -> tuple[Optional[str], Optional[str]]:
    t = getattr(getattr(ctx, "actor", None), "tenant_id", None)
    p = getattr(getattr(ctx, "actor", None), "project_id", None)
    if not t or not p:
        t = t or getattr(getattr(ctx, "meta", None), "tenant", None)
        p = p or getattr(getattr(ctx, "meta", None), "project", None)
    return t, p

def _bundle_load_key(spec: BundleSpec, comm_context: ExternalEventPayload) -> str:
    t, p = _tp_from_ctx(comm_context)
    return f"{_cache_key(spec)}::{t or 'default'}::{p or 'default'}"

def is_static_bundle_entrypoint_path(path: str) -> bool:
    cleaned = (path or "index.html").strip().lstrip("/")
    if not cleaned or cleaned.endswith("/"):
        return True
    leaf = cleaned.rsplit("/", 1)[-1]
    return leaf == "index.html" or "." not in leaf

def peek_cached_singleton_for_spec(spec: BundleSpec) -> Optional[Any]:
    """
    Return the cached singleton bundle instance for `spec`, or `None` if the
    bundle has not been loaded yet in this process.

    Cheap lookup — does not trigger import, does not run `on_bundle_load`,
    does not touch the on-disk lock. Used by static-asset routes that want
    to consult a workflow's signature accessor (e.g. `compute_ui_widget_
    signature`) without paying the cost of a full bundle load on every
    HTML-entrypoint request.
    """
    try:
        cached = _singleton_cache.get(_cache_key(spec))
    except Exception:
        return None
    if not cached:
        return None
    instance, _mod = cached
    return instance


def static_bundle_entrypoint_load_key(
    *,
    tenant: str,
    project: str,
    bundle_id: str,
    storage_root: Any,
) -> str:
    storage = str(storage_root or "")
    return f"{tenant}::{project}::{bundle_id}::{storage}"

async def run_static_bundle_entrypoint_load_once(
    *,
    load_key: str,
    load_coro_factory: Callable[[], Any],
    signature_provider: Optional[Callable[[], Optional[str]]] = None,
) -> None:
    """
    Process-local coalescing for static main-view / widget entrypoint loads.

    The route remains a thin caller; bundle-load infra owns the "at most once
    per process" coordination. Cross-process work must still be guarded inside
    the bundle's on-load implementation, for example by storage signatures and
    storage-root locks (see `bundle_once.run_once_for_shared_bundle_storage`).

    Signature-aware short-circuit
    -----------------------------
    When `signature_provider` is supplied, the caller is asserting that the
    coalesced work is source-tree-driven and that a deterministic string
    fingerprint of that source tree is available. We then:

      - compute the current signature outside the lock (so concurrent HTML
        requests don't serialise on a 10–50 ms EFS walk),
      - inside the lock, short-circuit only when the stored signature for
        `load_key` equals the current one,
      - on a mismatch, drop the stale entry and fall through to install /
        await the build task,
      - on success, the cleanup callback writes the *captured-at-entry*
        signature back into `_done`.

    Callers that don't supply a provider keep the original semantics: any
    entry in `_done` short-circuits, regardless of value (the cleanup
    callback stores `None`).
    """
    current_signature: Optional[str] = None
    if signature_provider is not None:
        try:
            current_signature = signature_provider()
        except Exception:
            # A misbehaving provider must not break the request path. Treat
            # it the same as "no provider" for this call — the legacy
            # membership-based short-circuit still applies.
            current_signature = None

    async with _bundle_static_entrypoint_load_lock:
        if load_key in _bundle_static_entrypoint_load_done:
            cached_signature = _bundle_static_entrypoint_load_done[load_key]
            if current_signature is None or cached_signature == current_signature:
                return
            # Signature drift: source changed since the last successful build.
            # Drop the stale entry and fall through so a fresh task is
            # installed (the on-disk lock + signature inside
            # `run_once_for_shared_bundle_storage` arbitrates across workers).
            _bundle_static_entrypoint_load_done.pop(load_key, None)

        task = _bundle_static_entrypoint_load_tasks.get(load_key)
        if task is None:
            task = asyncio.create_task(load_coro_factory())
            _bundle_static_entrypoint_load_tasks[load_key] = task
            _schedule_static_entrypoint_load_cleanup(
                load_key,
                task,
                captured_signature=current_signature,
            )

    # Static UI entrypoint loads can be triggered by iframe/document
    # requests. A browser navigation or panel switch may cancel that
    # request, but the storage-scoped build must continue so the next
    # request sees a completed artifact instead of restarting the build.
    try:
        await asyncio.shield(task)
    finally:
        if task.done():
            await _cleanup_static_entrypoint_load_task(
                load_key,
                task,
                captured_signature=current_signature,
            )

def invalidate_static_bundle_entrypoint_loads(
    *,
    bundle_id: str | None = None,
    tenant: str | None = None,
    project: str | None = None,
) -> int:
    def _matches(key: str) -> bool:
        parts = key.split("::", 3)
        key_tenant = parts[0] if len(parts) > 0 else ""
        key_project = parts[1] if len(parts) > 1 else ""
        key_bundle_id = parts[2] if len(parts) > 2 else ""
        if tenant is not None and key_tenant != tenant:
            return False
        if project is not None and key_project != project:
            return False
        if bundle_id is not None and key_bundle_id != bundle_id:
            return False
        return True

    removed = 0
    for key in tuple(_bundle_static_entrypoint_load_done):
        if not _matches(key):
            continue
        _bundle_static_entrypoint_load_done.pop(key, None)
        removed += 1
    for key in tuple(_bundle_static_entrypoint_load_tasks):
        if not _matches(key):
            continue
        _cancel_task_if_pending(_bundle_static_entrypoint_load_tasks.pop(key, None))
        removed += 1
    return removed

async def _run_bundle_on_load_hook(
    *,
    instance: Any,
    mod: types.ModuleType,
    spec: BundleSpec,
    config: Any,
    comm_context: ExternalEventPayload,
    pg_pool: Optional[Any],
    redis: Optional[Any],
) -> None:
    hook = None
    if hasattr(instance, "on_bundle_load") and callable(getattr(instance, "on_bundle_load")):
        hook = getattr(instance, "on_bundle_load")
    elif hasattr(mod, "on_bundle_load") and callable(getattr(mod, "on_bundle_load")):
        hook = getattr(mod, "on_bundle_load")
    if hook is None:
        return

    logger = AgentLogger("bundle.on_load", getattr(config, "log_level", "INFO"))
    try:
        from kdcube_ai_app.infra.plugin.bundle_storage import storage_for_spec
    except Exception:
        storage_for_spec = None

    bundle_spec = getattr(config, "ai_bundle_spec", None)
    tenant, project = _tp_from_ctx(comm_context)
    bundle_id = getattr(bundle_spec, "id", None) or getattr(bundle_spec, "name", None) or spec.path
    storage_root = None
    if storage_for_spec is not None:
        try:
            storage_root = storage_for_spec(
                spec=bundle_spec,
                tenant=tenant,
                project=project,
                ensure=True,
            )
        except Exception:
            storage_root = None

    kwargs = {
        "bundle_spec": bundle_spec,
        "agentic_spec": spec,
        "storage_root": storage_root,
        "config": config,
        "comm_context": comm_context,
        "pg_pool": pg_pool,
        "redis": redis,
        "logger": logger,
    }
    call_kwargs = _select_supported_kwargs(hook, kwargs)
    logger.log(
        f"[bundle.on_load] start: bundle={bundle_id} tenant={tenant} project={project} storage={storage_root}",
        level="INFO",
    )
    if not inspect.iscoroutinefunction(hook):
        raise TypeError("bundle on_bundle_load hook must be declared with async def")
    # Background work the hook schedules belongs to this load: the scope is
    # captured when the hook starts, so an eviction during the hook makes it stale.
    scope_token = _current_bundle_load_scope.set(_bundle_load_scope(spec, comm_context))
    try:
        await hook(**call_kwargs)
    finally:
        _current_bundle_load_scope.reset(scope_token)
    logger.log(
        f"[bundle.on_load] done: bundle={bundle_id} tenant={tenant} project={project}",
        level="INFO",
    )


async def _maybe_run_bundle_on_load(
    *,
    instance: Any,
    mod: types.ModuleType,
    spec: BundleSpec,
    config: Any,
    comm_context: ExternalEventPayload,
    pg_pool: Optional[Any],
    redis: Optional[Any],
) -> None:
    hook = None
    if hasattr(instance, "on_bundle_load") and callable(getattr(instance, "on_bundle_load")):
        hook = getattr(instance, "on_bundle_load")
    elif hasattr(mod, "on_bundle_load") and callable(getattr(mod, "on_bundle_load")):
        hook = getattr(mod, "on_bundle_load")
    if hook is None:
        return

    key = _bundle_load_key(spec, comm_context)
    async with _bundle_load_async_lock:
        if key in _bundle_load_done:
            return
        task = _bundle_load_tasks.get(key)
        if task is None:
            with _bundle_load_lock:
                _bundle_load_inflight.add(key)
            task = asyncio.create_task(
                _run_bundle_on_load_hook(
                    instance=instance,
                    mod=mod,
                    spec=spec,
                    config=config,
                    comm_context=comm_context,
                    pg_pool=pg_pool,
                    redis=redis,
                )
            )
            _bundle_load_tasks[key] = task
            _schedule_bundle_load_cleanup(key, task)

    try:
        await asyncio.shield(task)
    except asyncio.CancelledError as exc:
        current_task = asyncio.current_task()
        if current_task is None or current_task.cancelling():
            raise
        bundle_id = str(getattr(getattr(config, "ai_bundle_spec", None), "id", None) or spec.id)
        logger = AgentLogger("bundle.on_load", getattr(config, "log_level", "INFO"))
        logger.log(
            f"[bundle.on_load] invalidated while running: bundle={bundle_id}",
            level="WARNING",
        )
        raise BundleLoadInvalidatedError(
            f"Bundle {bundle_id!r} changed while its on-load hook was running; retry against the current bundle generation"
        ) from exc
    except Exception:
        logger = AgentLogger("bundle.on_load", getattr(config, "log_level", "INFO"))
        logger.log("[bundle.on_load] hook failed:\n" + traceback.format_exc(), level="ERROR")
        raise
    finally:
        if task.done():
            await _cleanup_bundle_load_task(key, task)


def _props_change_comm_context(*, bundle_id: str, tenant: str, project: str) -> ExternalEventPayload:
    scope_id = f"bundle-props-update:{bundle_id}:{tenant}:{project}"
    return ExternalEventPayload(
        request=ExternalEventRequest(request_id=scope_id),
        routing=ExternalEventRouting(
            bundle_id=bundle_id,
            session_id=scope_id,
            conversation_id=scope_id,
            turn_id=f"bundle-props-update:{bundle_id}",
        ),
        actor=ExternalEventActor(
            tenant_id=tenant,
            project_id=project,
        ),
        user=ExternalEventUser(
            user_type="system",
            user_id="kdcube-system",
            username="kdcube-system",
            roles=[],
            permissions=[],
            timezone="UTC",
        ),
    )


async def notify_cached_bundle_props_changed(
    spec: "BundleSpec",
    *,
    bundle_id: str,
    tenant: str,
    project: str,
    updated_by: Optional[str] = None,
    source: Optional[str] = None,
    pg_pool: Optional[Any] = None,
    redis: Optional[Any] = None,
) -> bool:
    cached = _singleton_cache.get(_cache_key(spec))
    if not cached:
        return False

    instance, _mod = cached
    hook = getattr(instance, "on_props_changed", None)
    refresh = getattr(instance, "refresh_bundle_props", None)
    if not callable(hook) or not callable(refresh):
        return False
    if not inspect.iscoroutinefunction(hook):
        raise TypeError("bundle on_props_changed hook must be declared with async def")

    rebind = getattr(instance, "rebind_request_context", None)
    if callable(rebind):
        rebind(
            comm_context=_props_change_comm_context(
                bundle_id=bundle_id,
                tenant=tenant,
                project=project,
            ),
            pg_pool=pg_pool,
            redis=redis,
        )

    previous_props = copy.deepcopy(getattr(instance, "bundle_props", {}) or {})
    await refresh(
        state={"tenant": tenant, "project": project},
        notify=False,
    )
    current_props = copy.deepcopy(getattr(instance, "bundle_props", {}) or {})
    if previous_props == current_props:
        return False

    await hook(
        previous_props=previous_props,
        current_props=current_props,
        reason="bundles.props.update",
        tenant=tenant,
        project=project,
        updated_by=updated_by,
        source=source,
    )
    return True

# --------------------------------------------------------------------------------------
# Module loading
# --------------------------------------------------------------------------------------

def _load_module_from_file(path: Path, name_hint: str) -> types.ModuleType:
    mname = f"{name_hint}_{abs(hash(str(path)))}"
    spec = importlib.util.spec_from_file_location(mname, str(path))
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot create module spec from file: {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mname] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        if sys.modules.get(mname) is mod:
            sys.modules.pop(mname, None)
        raise
    return mod

def _ensure_virtual_package(root_name: str, path: Path) -> None:
    if root_name in sys.modules:
        return
    pkg = types.ModuleType(root_name)
    pkg.__path__ = [str(path.resolve())]
    pkg.__package__ = root_name
    sys.modules[root_name] = pkg

def _ensure_virtual_subpackages(root_name: str, path: Path, sub_pkg: str) -> None:
    if not sub_pkg:
        return
    curr = root_name
    base = path.resolve()
    for part in sub_pkg.split("."):
        curr = f"{curr}.{part}"
        base = base / part
        if curr in sys.modules:
            continue
        pkg = types.ModuleType(curr)
        pkg.__path__ = [str(base)]
        pkg.__package__ = curr
        sys.modules[curr] = pkg

def _bundle_virtual_root_package(container_path: Path) -> str:
    digest = hashlib.sha256(str(container_path.resolve()).encode("utf-8")).hexdigest()[:16]
    return f"kdcube_bundle_{digest}"


def _load_module_from_dir_with_root(container_path: Path, module: str, *, root_pkg: str) -> types.ModuleType:
    _ensure_virtual_package(root_pkg, container_path)
    sub_pkg = module.rsplit(".", 1)[0] if "." in module else ""
    _ensure_virtual_subpackages(root_pkg, container_path, sub_pkg)

    target = container_path / f"{module.replace('.', '/')}.py"
    if not target.exists() and "." in module:
        # Allow "folder.name.entrypoint" where folder contains dots or other separators.
        # Fallback: treat only the last segment as the module filename.
        alt_module = module.rsplit(".", 1)[-1]
        alt_target = container_path / f"{alt_module.replace('.', '/')}.py"
        if alt_target.exists():
            module = alt_module
            sub_pkg = ""
            target = alt_target
    if not target.exists():
        raise ImportError(f"Module file not found in bundle dir: {target}")

    full_name = f"{root_pkg}.{module}"
    existing = sys.modules.get(full_name)
    if isinstance(existing, types.ModuleType):
        return existing
    spec = importlib.util.spec_from_file_location(full_name, str(target))
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot create module spec from file: {target}")
    mod = importlib.util.module_from_spec(spec)
    mod.__package__ = f"{root_pkg}.{sub_pkg}" if sub_pkg else root_pkg
    sys.modules[full_name] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        if sys.modules.get(full_name) is mod:
            sys.modules.pop(full_name, None)
        raise
    return mod


def _load_module_from_dir(container_path: Path, module: str) -> types.ModuleType:
    return _load_module_from_dir_with_root(
        container_path,
        module,
        root_pkg=_bundle_virtual_root_package(container_path),
    )

def _load_package_root(pkg_dir: Path) -> types.ModuleType:
    if not (pkg_dir / "__init__.py").exists():
        raise ImportError(f"Directory is not a package (missing __init__.py): {pkg_dir}")
    parent = str(pkg_dir.parent.resolve())
    if parent not in sys.path:
        sys.path.insert(0, parent)
    pkg_name = pkg_dir.name.replace("-", "_")
    return importlib.import_module(pkg_name)

def _load_from_sys_with_path_on_syspath(container_path: Path, module: str) -> types.ModuleType:
    root = str(container_path.resolve())
    if root not in sys.path:
        sys.path.insert(0, root)
    try:
        mod = importlib.import_module(module)
        # Guard against sys.modules cache returning a module from a *different* bundle.
        # Multiple bundles can share the same module name (e.g. "entrypoint"); the first
        # one wins in sys.modules and all subsequent bundles get the wrong module back.
        # Verify the loaded module actually lives inside container_path.
        mod_file = getattr(mod, "__file__", None) or getattr(mod, "__path__", [None])[0]
        if mod_file and not str(Path(mod_file).resolve()).startswith(root + "/"):
            _log.info(
                "[bundle.loader] sys.modules collision: module=%r cached from %r, expected inside %r — reloading via direct file",
                module, mod_file, root,
            )
            return _load_module_from_dir(container_path, module)
        return mod
    except ModuleNotFoundError as e:
        # Only fallback if the *requested* module is missing.
        missing = (e.name or "").split(".")[0]
        if missing != (module.split(".")[0] if module else ""):
            raise
        return _load_module_from_dir(container_path, module)
    except ImportError as e:
        # If module was imported as top-level, relative imports may fail.
        if "attempted relative import with no known parent package" in str(e):
            return _load_module_from_dir(container_path, module)
        raise

def _resolve_module(spec: BundleSpec) -> types.ModuleType:
    key = _cache_key(spec)
    if key in _module_cache:
        return _module_cache[key]

    p = Path(spec.path)
    if not p.exists():
        raise FileNotFoundError(f"Agentic bundle path does not exist: {p}")

    if p.is_file():
        if p.suffix in {".zip", ".whl"}:
            if not spec.module:
                raise ImportError("For .zip/.whl bundles you must provide 'module' (e.g., 'example_bundle').")
            mod = _load_from_sys_with_path_on_syspath(p, spec.module)
        elif p.suffix == ".py":
            mod = _load_module_from_file(p, "agentic_bundle")
        else:
            raise ImportError(f"Unsupported file type for agentic bundle: {p}")
    else:
        # directory
        if spec.module:
            mod = _load_from_sys_with_path_on_syspath(p, spec.module)
        else:
            mod = _load_package_root(p)

    _module_cache[key] = mod
    return mod

# --------------------------------------------------------------------------------------
# Discovery (decorators ONLY)
# --------------------------------------------------------------------------------------

def _discover_decorated(mod: types.ModuleType):
    factories: List[Tuple[int, Dict[str, Any], Callable[..., Any]]] = []
    classes:   List[Tuple[int, Dict[str, Any], type]] = []

    for obj in vars(mod).values():
        role, meta = _get_bundle_entrypoint_role_and_meta(obj)
        prio = int(meta.get("priority", 100))

        if role == _BUNDLE_ENTRYPOINT_FACTORY_ROLE and callable(obj):
            factories.append((prio, meta, obj))  # fn(config, step_emitter, delta_emitter)
        elif role == _BUNDLE_ENTRYPOINT_CLASS_ROLE and isinstance(obj, type):
            classes.append((prio, meta, obj))    # class(config, step_emitter, delta_emitter)

    # sort by priority desc, then by name to stabilize
    factories.sort(key=lambda t: (-t[0], getattr(t[2], "__name__", "")))
    classes.sort(key=lambda t: (-t[0], getattr(t[2], "__name__", "")))
    # choose winner across factory/class by highest priority; tie → prefer factory
    winner_factory = factories[0] if factories else None
    winner_class   = classes[0] if classes else None

    if winner_factory and winner_class:
        if winner_factory[0] > winner_class[0]:
            chosen = ("factory", winner_factory[1], winner_factory[2])
        elif winner_class[0] > winner_factory[0]:
            chosen = ("class", winner_class[1], winner_class[2])
        else:
            chosen = ("factory", winner_factory[1], winner_factory[2])  # tie → factory
    elif winner_factory:
        chosen = ("factory", winner_factory[1], winner_factory[2])
    elif winner_class:
        chosen = ("class", winner_class[1], winner_class[2])
    else:
        chosen = None

    return chosen

def _select_supported_kwargs(symbol: Any, provided: Dict[str, Any]) -> Dict[str, Any]:
    """
    Return only those kwargs that the target symbol actually accepts.
    Works for functions and classes (uses __init__ for classes).
    """
    try:
        sig = inspect.signature(symbol if not isinstance(symbol, type) else symbol.__init__)
    except Exception:
        # if we can't introspect, be conservative
        return {}
    supported = {}
    for name in provided.keys():
        if name in sig.parameters:
            supported[name] = provided[name]
    return supported

def _instantiate_symbol(kind: str, symbol: Any, config: Any, extra_kwargs: Dict[str, Any]):
    """
    Instantiate a factory/class while passing only supported kwargs.
    """
    call_kwargs = _select_supported_kwargs(symbol, extra_kwargs)
    if kind == "factory":
        # factories are callables returning an instance
        return symbol(config, **call_kwargs)
    else:
        # classes to be constructed
        return symbol(config, **call_kwargs)

# --------------------------------------------------------------------------------------
# Declarative integration discovery
# --------------------------------------------------------------------------------------

def _iter_bundle_callable_members(target: Any):
    cls = target if isinstance(target, type) else target.__class__
    _bundle_attrs = (
        API_METHOD_ATTR,
        MCP_ENDPOINT_ATTR,
        UI_WIDGET_ATTR,
        ON_MESSAGE_ATTR,
        ON_JOB_ATTR,
        PROCESS_OFFLINE_EVENTS_ATTR,
        UI_MAIN_ATTR,
        CRON_JOB_ATTR,
        DATA_BUS_HANDLER_ATTR,
        AUTHORITY_PROVIDER_ATTR,
    )
    for name, member in inspect.getmembers(cls, predicate=callable):
        if name.startswith("__"):
            continue
        # If the member itself carries a bundle decorator attribute, yield it directly.
        # This handles @api as the outermost decorator (attribute lives on the wrapper,
        # not on the unwrapped function that inspect.unwrap would reach).
        if any(hasattr(member, attr) for attr in _bundle_attrs):
            yield name, member
            continue
        # Otherwise unwrap to find @api applied as an inner decorator beneath functools.wraps.
        try:
            fn = inspect.unwrap(member)
        except Exception:
            fn = member
        yield name, fn


def discover_bundle_interface_manifest(target: Any, *, bundle_id: str | None = None) -> BundleInterfaceManifest:
    cls = target if isinstance(target, type) else target.__class__
    resolved_bundle_id = str(
        bundle_id
        or getattr(cls, BUNDLE_ID_ATTR, None)
        or getattr(target, BUNDLE_ID_ATTR, None)
        or getattr(cls, "BUNDLE_ID", None)
        or getattr(target, "BUNDLE_ID", None)
        or ""
    ).strip()

    api_endpoints: list[APIEndpointSpec] = []
    mcp_endpoints: list[MCPEndpointSpec] = []
    ui_widgets: list[UIWidgetSpec] = []
    ui_main_spec: UIMainSpec | None = None
    on_message_spec: OnMessageSpec | None = None
    on_job_spec: OnJobSpec | None = None
    process_offline_events_spec: ProcessOfflineEventsSpec | None = None
    scheduled_jobs: list[CronJobSpec] = []
    data_bus_handlers: list[DataBusHandlerSpec] = []
    authority_providers: list[AuthorityProviderDeclarationSpec] = []
    public_content_specs: list[PublicContentSpec] = []
    public_content_search_specs: list[PublicContentSearchSpec] = []
    seen_api: set[tuple[str, str]] = set()
    seen_mcp: set[tuple[str, str]] = set()
    seen_widgets: set[str] = set()
    seen_data_bus_subjects: set[str] = set()
    seen_authority_providers: set[tuple[str, str]] = set()
    seen_public_content: set[str] = set()
    seen_public_content_search: set[str] = set()

    for member_name, fn in _iter_bundle_callable_members(target):
        api_spec = getattr(fn, API_METHOD_ATTR, None)
        if _is_equivalent_decorator_spec(
            api_spec,
            APIEndpointSpec,
            ("method_name", "alias", "http_method", "route"),
        ):
            resolved = APIEndpointSpec(
                method_name=member_name,
                alias=str(getattr(api_spec, "alias", "") or ""),
                operation_id=(
                    str(getattr(api_spec, "operation_id", "") or "")
                    or api_application_operation_id(
                        alias=getattr(api_spec, "alias", ""),
                        method=getattr(api_spec, "http_method", "POST"),
                        route=getattr(api_spec, "route", "operations"),
                    )[0]
                ),
                operation_id_explicit=bool(
                    getattr(api_spec, "operation_id_explicit", False)
                ),
                http_method=str(getattr(api_spec, "http_method", "POST") or "POST"),
                route=str(getattr(api_spec, "route", "operations") or "operations"),
                csrf=bool(getattr(api_spec, "csrf", False)),
                user_types=tuple(getattr(api_spec, "user_types", ()) or ()),
                user_types_config=getattr(api_spec, "user_types_config", None),
                roles=tuple(getattr(api_spec, "roles", ()) or ()),
                roles_config=getattr(api_spec, "roles_config", None),
                peer_callers=tuple(getattr(api_spec, "peer_callers", ()) or ()),
                peer_callers_config=getattr(api_spec, "peer_callers_config", None),
                caller_proof=str(getattr(api_spec, "caller_proof", "") or ""),
                errors=_declared_errors(api_spec),
            )
            api_key = (resolved.alias, resolved.http_method, resolved.route)
            if api_key in seen_api:
                raise ValueError(
                    f"Duplicate bundle api alias detected: {resolved.alias} "
                    f"[{resolved.http_method}] route={resolved.route}"
                )
            seen_api.add(api_key)
            api_endpoints.append(resolved)

        mcp_spec = getattr(fn, MCP_ENDPOINT_ATTR, None)
        if _is_equivalent_decorator_spec(
            mcp_spec,
            MCPEndpointSpec,
            ("method_name", "alias", "route", "transport"),
        ):
            resolved = MCPEndpointSpec(
                method_name=member_name,
                alias=str(getattr(mcp_spec, "alias", "") or ""),
                route=str(getattr(mcp_spec, "route", "operations") or "operations"),
                transport=str(getattr(mcp_spec, "transport", "streamable-http") or "streamable-http"),
                transport_config=getattr(mcp_spec, "transport_config", None),
                auth=_coerce_mcp_auth_spec(getattr(mcp_spec, "auth", None)),
                auth_config=getattr(mcp_spec, "auth_config", None),
                errors=_declared_errors(mcp_spec),
                tells_apps_its_tools=getattr(mcp_spec, "tells_apps_its_tools", False) is True,
            )
            mcp_key = (resolved.alias, resolved.route)
            if mcp_key in seen_mcp:
                raise ValueError(
                    f"Duplicate bundle MCP alias detected: {resolved.alias} "
                    f"route={resolved.route}"
                )
            seen_mcp.add(mcp_key)
            mcp_endpoints.append(resolved)

        widget_spec = getattr(fn, UI_WIDGET_ATTR, None)
        if _is_equivalent_decorator_spec(
            widget_spec,
            UIWidgetSpec,
            ("method_name", "alias", "icon"),
        ):
            resolved = UIWidgetSpec(
                method_name=member_name,
                alias=str(getattr(widget_spec, "alias", "") or ""),
                icon=dict(getattr(widget_spec, "icon", {}) or {}),
                user_types=tuple(getattr(widget_spec, "user_types", ()) or ()),
                user_types_config=getattr(widget_spec, "user_types_config", None),
                roles=tuple(getattr(widget_spec, "roles", ()) or ()),
                roles_config=getattr(widget_spec, "roles_config", None),
                errors=_declared_errors(widget_spec),
            )
            if resolved.alias in seen_widgets:
                raise ValueError(f"Duplicate bundle widget alias detected: {resolved.alias}")
            seen_widgets.add(resolved.alias)
            ui_widgets.append(resolved)

        current_ui_main = getattr(fn, UI_MAIN_ATTR, None)
        if _is_equivalent_decorator_spec(current_ui_main, UIMainSpec, ("method_name",)):
            resolved = UIMainSpec(method_name=member_name)
            if ui_main_spec and ui_main_spec.method_name != resolved.method_name:
                raise ValueError("Multiple @ui_main methods detected on bundle entrypoint")
            ui_main_spec = resolved

        current_on_message = getattr(fn, ON_MESSAGE_ATTR, None)
        if _is_equivalent_decorator_spec(current_on_message, OnMessageSpec, ("method_name",)):
            resolved = OnMessageSpec(method_name=member_name)
            if on_message_spec and on_message_spec.method_name != resolved.method_name:
                raise ValueError("Multiple @on_reactive_event methods detected on bundle entrypoint")
            on_message_spec = resolved

        current_on_job = getattr(fn, ON_JOB_ATTR, None)
        if _is_equivalent_decorator_spec(current_on_job, OnJobSpec, ("method_name",)):
            resolved = OnJobSpec(method_name=member_name, errors=_declared_errors(current_on_job))
            if on_job_spec and on_job_spec.method_name != resolved.method_name:
                raise ValueError("Multiple @on_job methods detected on bundle entrypoint")
            on_job_spec = resolved

        current_process_offline_events = getattr(fn, PROCESS_OFFLINE_EVENTS_ATTR, None)
        if _is_equivalent_decorator_spec(
            current_process_offline_events,
            ProcessOfflineEventsSpec,
            ("method_name",),
        ):
            resolved = ProcessOfflineEventsSpec(method_name=member_name)
            if (
                process_offline_events_spec
                and process_offline_events_spec.method_name != resolved.method_name
            ):
                raise ValueError("Multiple @process_offline_events methods detected on bundle entrypoint")
            process_offline_events_spec = resolved

        cron_spec = getattr(fn, CRON_JOB_ATTR, None)
        if _is_equivalent_decorator_spec(cron_spec, CronJobSpec, ("method_name", "alias", "span")):
            scheduled_jobs.append(CronJobSpec(
                method_name=member_name,
                alias=getattr(cron_spec, "alias", None) or member_name,
                cron_expression=getattr(cron_spec, "cron_expression", None),
                expr_config=getattr(cron_spec, "expr_config", None),
                timezone=getattr(cron_spec, "timezone", None),
                tz_config=getattr(cron_spec, "tz_config", None),
                span=str(getattr(cron_spec, "span", "system") or "system"),
                errors=_declared_errors(cron_spec),
            ))

        data_bus_spec = getattr(fn, DATA_BUS_HANDLER_ATTR, None)
        if _is_equivalent_decorator_spec(
            data_bus_spec,
            DataBusHandlerSpec,
            ("method_name", "subject", "partition_by", "ordering", "idempotency"),
        ):
            subject, partition_by, ordering, idempotency = validate_handler_spec_values(
                subject=str(getattr(data_bus_spec, "subject", "") or ""),
                partition_by=str(getattr(data_bus_spec, "partition_by", "none") or "none"),
                ordering=str(getattr(data_bus_spec, "ordering", "parallel") or "parallel"),
                idempotency=str(getattr(data_bus_spec, "idempotency", "optional") or "optional"),
            )
            if subject in seen_data_bus_subjects:
                raise ValueError(f"Duplicate Data Bus handler subject detected: {subject}")
            seen_data_bus_subjects.add(subject)
            data_bus_handlers.append(DataBusHandlerSpec(
                method_name=member_name,
                subject=subject,
                operation_id=(
                    str(getattr(data_bus_spec, "operation_id", "") or "")
                    or data_bus_application_operation_id(subject=subject)[0]
                ),
                operation_id_explicit=bool(
                    getattr(data_bus_spec, "operation_id_explicit", False)
                ),
                partition_by=partition_by,
                ordering=ordering,
                idempotency=idempotency,
                user_types=tuple(getattr(data_bus_spec, "user_types", ()) or ()),
                roles=tuple(getattr(data_bus_spec, "roles", ()) or ()),
                max_concurrency=int(getattr(data_bus_spec, "max_concurrency", 1) or 1),
                delivery=validate_handler_delivery_values(
                    delivery=getattr(data_bus_spec, "delivery", "durable"),
                    ordering=ordering,
                ),
                admission=validate_handler_admission(
                    admission=getattr(data_bus_spec, "admission", "worker"),
                    delivery=getattr(data_bus_spec, "delivery", "durable"),
                    is_async=inspect.iscoroutinefunction(fn),
                ),
                errors=_declared_errors(data_bus_spec),
            ))

        authority_spec = getattr(fn, AUTHORITY_PROVIDER_ATTR, None)
        if _is_equivalent_decorator_spec(
            authority_spec,
            AuthorityProviderDeclarationSpec,
            ("method_name", "authority_id"),
        ):
            resolved = AuthorityProviderDeclarationSpec(
                method_name=member_name,
                authority_id=str(getattr(authority_spec, "authority_id", "") or ""),
                authenticator_id=str(getattr(authority_spec, "authenticator_id", "") or ""),
                credential_kinds=tuple(getattr(authority_spec, "credential_kinds", ()) or ()),
                audiences=tuple(getattr(authority_spec, "audiences", ()) or ()),
                label=str(getattr(authority_spec, "label", "") or ""),
                transports=tuple(getattr(authority_spec, "transports", ()) or ("local",)),
            )
            authority_key = (resolved.authority_id, resolved.authenticator_id)
            if authority_key in seen_authority_providers:
                raise ValueError(
                    f"Duplicate bundle authority provider detected: "
                    f"{resolved.authority_id}/{resolved.authenticator_id}"
                )
            seen_authority_providers.add(authority_key)
            authority_providers.append(resolved)

        public_content_spec = getattr(fn, PUBLIC_CONTENT_ATTR, None)
        if _is_equivalent_decorator_spec(
            public_content_spec,
            PublicContentSpec,
            ("method_name", "alias", "schema_type"),
        ):
            resolved_pc_alias = str(getattr(public_content_spec, "alias", "") or "").strip()
            if resolved_pc_alias in seen_public_content:
                raise ValueError(f"Duplicate public content alias detected: {resolved_pc_alias}")
            seen_public_content.add(resolved_pc_alias)
            public_content_specs.append(PublicContentSpec(
                method_name=member_name,
                alias=resolved_pc_alias,
                schema_type=str(getattr(public_content_spec, "schema_type", "Article") or "Article"),
            ))

        public_content_search_spec = getattr(fn, PUBLIC_CONTENT_SEARCH_ATTR, None)
        if _is_equivalent_decorator_spec(
            public_content_search_spec,
            PublicContentSearchSpec,
            ("method_name", "alias"),
        ):
            resolved_pcs_alias = str(getattr(public_content_search_spec, "alias", "") or "").strip()
            if resolved_pcs_alias in seen_public_content_search:
                raise ValueError(
                    f"Duplicate public content search alias detected: {resolved_pcs_alias}"
                )
            seen_public_content_search.add(resolved_pcs_alias)
            public_content_search_specs.append(PublicContentSearchSpec(
                method_name=member_name,
                alias=resolved_pcs_alias,
            ))

    meta = _get_bundle_entrypoint_meta(cls)
    allowed_roles: tuple[str, ...] = _tuple_str(meta.get("allowed_roles"))
    allowed_roles_config: str | None = meta.get("allowed_roles_config") or None

    api_endpoints.sort(key=lambda item: (item.alias, item.route, item.http_method, item.method_name))
    mcp_endpoints.sort(key=lambda item: (item.alias, item.route, item.transport, item.method_name))
    ui_widgets.sort(key=lambda item: (item.alias, item.method_name))
    scheduled_jobs.sort(key=lambda item: (item.alias, item.method_name))
    data_bus_handlers.sort(key=lambda item: (item.subject, item.method_name))
    authority_providers.sort(key=lambda item: (item.authority_id, item.authenticator_id, item.method_name))
    public_content_specs.sort(key=lambda item: (item.alias, item.method_name))
    public_content_search_specs.sort(key=lambda item: (item.alias, item.method_name))
    return BundleInterfaceManifest(
        bundle_id=resolved_bundle_id,
        allowed_roles=allowed_roles,
        allowed_roles_config=allowed_roles_config,
        ui_widgets=tuple(ui_widgets),
        api_endpoints=tuple(api_endpoints),
        mcp_endpoints=tuple(mcp_endpoints),
        ui_main=ui_main_spec,
        on_message=on_message_spec,
        on_job=on_job_spec,
        process_offline_events=process_offline_events_spec,
        scheduled_jobs=tuple(scheduled_jobs),
        data_bus_handlers=tuple(data_bus_handlers),
        authority_providers=tuple(authority_providers),
        public_content=tuple(public_content_specs),
        public_content_search=tuple(public_content_search_specs),
    )


def resolve_bundle_api_endpoint(
        target: Any,
        *,
        alias: str,
        http_method: str = "POST",
        route: str = "operations",
        bundle_id: str | None = None,
) -> tuple[APIEndpointSpec | None, tuple[str, ...]]:
    manifest = discover_bundle_interface_manifest(target, bundle_id=bundle_id)
    resolved_method = _normalize_http_method(http_method)
    resolved_route = _normalize_api_route(route)
    candidates = [spec for spec in manifest.api_endpoints if spec.alias == alias and spec.route == resolved_route]
    if candidates:
        for spec in candidates:
            if spec.http_method == resolved_method:
                return spec, tuple(sorted({item.http_method for item in candidates}))
        return None, tuple(sorted({item.http_method for item in candidates}))
    return None, ()


def resolve_bundle_widget(
        target: Any,
        *,
        alias: str,
        bundle_id: str | None = None,
) -> UIWidgetSpec | None:
    manifest = discover_bundle_interface_manifest(target, bundle_id=bundle_id)
    for spec in manifest.ui_widgets:
        if spec.alias == alias:
            return spec
    return None


def resolve_bundle_mcp_endpoint(
        target: Any,
        *,
        alias: str,
        route: str = "operations",
        bundle_id: str | None = None,
) -> MCPEndpointSpec | None:
    manifest = discover_bundle_interface_manifest(target, bundle_id=bundle_id)
    resolved_route = _normalize_api_route(route)
    for spec in manifest.mcp_endpoints:
        if spec.alias == alias and spec.route == resolved_route:
            return spec
    return None


def resolve_bundle_message_method(
        target: Any,
        *,
        bundle_id: str | None = None,
) -> OnMessageSpec | None:
    return discover_bundle_interface_manifest(target, bundle_id=bundle_id).on_message


# --------------------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------------------

def get_workflow_instance(
        spec: BundleSpec,
        config: Any,
        *,
        comm_context: ExternalEventPayload,        # ← optional unified communicator
        pg_pool: Optional[Any] = None,             # ← optional DB pools
        redis: Optional[Any] = None,               # ← optional DB pools
) -> Tuple[Any, types.ModuleType]:
    """
    Load the bundle at 'spec', discover decorated symbols, instantiate a bundle
    entrypoint, and return (entrypoint_instance, module).

    This synchronous helper does not run lifecycle hooks. Runtime paths must use
    get_workflow_instance_async(), which awaits on_bundle_load().

    Notes:
    - ONLY decorated @bundle_entrypoint_factory / @bundle_entrypoint are recognized.
      Legacy @agentic_workflow_factory / @agentic_workflow aliases are still supported.
    - If both exist, the higher 'priority' wins (tie → factory wins).
    - Singleton is honored if:
        * spec.singleton is True, OR
        * the chosen factory has decorator meta singleton=True
    """
    key = _cache_key(spec)

    # Track active bundle references (best-effort, non-blocking)
    try:
        from kdcube_ai_app.infra.plugin.bundle_refs import touch_bundle_ref_best_effort

        if spec.path:
            t, p = _tp_from_ctx(comm_context)
            touch_bundle_ref_best_effort(redis, path=spec.path, tenant=t, project=p)
    except Exception:
        pass
    # singleton cache hit?
    if spec.singleton and key in _singleton_cache:
        inst, mod = _singleton_cache[key]
        _raise_if_singleton_base_workflow(inst, spec=spec)
        try:
            rebind = getattr(inst, "rebind_request_context", None)
            if callable(rebind):
                rebind(comm_context=comm_context, pg_pool=pg_pool, redis=redis)
        except Exception:
            pass
        return inst, mod

    mod = _resolve_module(spec)
    chosen = _discover_decorated(mod)

    if not chosen:
        raise AttributeError(
            f"No decorated bundle entrypoint found in module '{mod.__name__}'. "
            f"Use @bundle_entrypoint_factory or @bundle_entrypoint."
        )

    chosen_kind, meta, symbol = chosen

    # instantiate
    extra_kwargs = {
        "comm_context": comm_context,
        "pg_pool": pg_pool,
        "redis": redis,
    }

    if chosen_kind == "factory":
        instance = _instantiate_symbol("factory", symbol, config, extra_kwargs)
        dec_singleton = bool(meta.get("singleton"))
        final_singleton = bool(spec.singleton or dec_singleton)
    else:
        if spec.singleton:
            _raise_if_singleton_base_workflow(symbol, spec=spec)
        instance = _instantiate_symbol("class", symbol, config, extra_kwargs)
        final_singleton = bool(spec.singleton)
    if final_singleton:
        _raise_if_singleton_base_workflow(instance, spec=spec)
        _raise_if_singleton_proves_callers(instance, spec=spec)

    # Cache interface manifest (once per spec key — path::module)
    if key not in _manifest_cache:
        try:
            bundle_id_hint = getattr(getattr(config, "ai_bundle_spec", None), "id", None) or ""
            _manifest_cache[key] = discover_bundle_interface_manifest(
                instance, bundle_id=bundle_id_hint
            )
        except Exception:
            _log.warning("[manifest.cache] Failed to build manifest for key=%s", key, exc_info=True)

    if final_singleton:
        _singleton_cache[key] = (instance, mod)

    return instance, mod


def _invalidated_load_not_ready(
        *,
        tenant: str,
        project: str,
        application_id: str,
        error_code: str = "load_invalidated",
) -> ApplicationNotReadyError:
    """The not-ready answer for a request whose app load was invalidated mid-run.

    A reload of this app, or of another app in the same scope, can invalidate an
    on-load hook a request is waiting on (``BundleLoadInvalidatedError``). The
    app is being prepared again, so the request is told to come back, as for any
    app that is not ready yet (503 with Retry-After on every route), and its
    retry resolves the current generation afresh."""
    now = _datetime.now(_timezone.utc).isoformat()
    current = application_readiness_registry.snapshot(
        tenant=tenant,
        project=project,
        application_id=application_id,
    )
    if current is None:
        snapshot = ApplicationReadinessSnapshot(
            tenant=tenant,
            project=project,
            application_id=application_id,
            readiness=ApplicationReadinessMode.INDEPENDENT,
            state=ApplicationLifecycleState.PREPARING,
            desired_generation="invalidated",
            ready_generation=None,
            attempt=0,
            error_code=error_code,
            error_message=None,
            retry_at=None,
            started_at=None,
            finished_at=None,
            updated_at=now,
        )
    else:
        snapshot = dataclasses.replace(
            current,
            state=(
                ApplicationLifecycleState.PREPARING
                if current.state is ApplicationLifecycleState.READY
                else current.state
            ),
            ready_generation=(
                None if current.state is ApplicationLifecycleState.READY else current.ready_generation
            ),
            error_code=current.error_code or error_code,
            updated_at=now,
        )
    return ApplicationNotReadyError(snapshot)


def evicted_generation_not_ready(
        exc: BaseException,
        *,
        tenant: str,
        project: str,
        application_id: str,
) -> Optional[ApplicationNotReadyError]:
    """The not-ready answer for a call whose app generation was evicted under it, or None.

    A reload evicts the old generation's virtual package (``kdcube_bundle_*``)
    from ``sys.modules`` while calls admitted before it may still run that
    generation's code. Such a call's first function-level import of its own
    package then fails with ``ModuleNotFoundError`` naming the evicted package.
    That is not an app defect: the call is told the app is not ready (503 with
    Retry-After on every route), and its retry reaches the current generation.
    An import error inside a loaded package (it names the package or module
    that lacks the name), or for any other module, is the app's own and stays
    an error."""
    # Eviction always surfaces as "No module named 'kdcube_bundle_…'". A plain
    # ImportError naming the root ("cannot import name …") came from a loaded root.
    if not isinstance(exc, ModuleNotFoundError):
        return None
    if not (tenant and project and application_id):
        return None
    # The import failed on the virtual package itself: it was missing when the
    # call imported from it. A loaded generation never fails to import its own
    # root, and the reload's next generation may register the same root before
    # this runs, so the error's own name decides, not the current sys.modules.
    name = str(getattr(exc, "name", None) or "")
    if "." in name or not name.startswith("kdcube_bundle_"):
        return None
    _log.warning(
        "[bundle.loader] call hit an evicted app generation: app=%s tenant=%s project=%s module=%s",
        application_id,
        tenant,
        project,
        getattr(exc, "name", None),
    )
    return _invalidated_load_not_ready(
        tenant=tenant,
        project=project,
        application_id=application_id,
        error_code="generation_evicted",
    )


async def load_saved_bundle_props(instance: Any, *, tenant: Optional[str], project: Optional[str], reason: str) -> None:
    """Load an app's saved settings into an instance that will run a job, a scheduled method or a bus handler.

    A new instance holds only the app's built-in defaults. An app without ``refresh_bundle_props`` keeps what it has.
    A failure reaches the caller, which decides whether its work can run without the saved settings.
    """
    refresh = getattr(instance, "refresh_bundle_props", None)
    if not callable(refresh):
        return
    kwargs: Dict[str, Any] = {"state": {"tenant": tenant, "project": project}}
    try:
        params = inspect.signature(refresh).parameters
    except (TypeError, ValueError):
        params = {}
    accepts_kwargs = any(param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values())
    if accepts_kwargs or "notify" in params:
        kwargs["notify"] = False
    if accepts_kwargs or "reason" in params:
        kwargs["reason"] = reason
    result = refresh(**kwargs)
    if inspect.isawaitable(result):
        await result


async def run_background_job(
        workflow: Any,
        *,
        bundle_id: str,
        tenant: Optional[str],
        project: Optional[str],
        params: Dict[str, Any],
) -> Any:
    """Run an app's ``@on_job`` handler with the app's saved settings.

    When the settings cannot be loaded, the job fails before its handler runs. A handler on defaults could finish the
    work wrongly, and a finished job is not delivered again.
    """
    manifest = discover_bundle_interface_manifest(workflow, bundle_id=bundle_id)
    if manifest.on_job is None:
        raise RuntimeError(f"Bundle {bundle_id!r} does not implement @on_job")
    fn = getattr(workflow, manifest.on_job.method_name)
    if not inspect.iscoroutinefunction(fn):
        raise RuntimeError(f"Bundle {bundle_id!r} @on_job handler must be async")
    try:
        await load_saved_bundle_props(workflow, tenant=tenant, project=project, reason="background_job")
    except Exception as exc:
        raise RuntimeError(
            f"Bundle {bundle_id!r}: the saved settings could not be loaded, so its background job did not run"
        ) from exc
    with app_errors(manifest.on_job.errors):
        return await fn(**params)


async def get_workflow_instance_async(
        spec: BundleSpec,
        config: Any,
        *,
        comm_context: ExternalEventPayload,
        pg_pool: Optional[Any] = None,
        redis: Optional[Any] = None,
        enforce_application_readiness: bool = True,
) -> Tuple[Any, types.ModuleType]:
    """Async runtime loader that awaits bundle lifecycle hooks.

    With ``enforce_application_readiness`` (every request path), an app that is
    not ready raises ``ApplicationNotReadyError``, and so does a load whose
    on-load hook was invalidated while this caller waited on it: the app is
    being prepared again. Without it (the lifecycle supervisor),
    ``BundleLoadInvalidatedError`` reaches the caller, which retries itself."""
    tenant = project = ""
    if enforce_application_readiness and spec.id != ADMIN_BUNDLE_ID:
        actor = getattr(comm_context, "actor", None)
        tenant = str(
            getattr(actor, "tenant_id", None)
            or getattr(config, "tenant", None)
            or ""
        ).strip()
        project = str(
            getattr(actor, "project_id", None)
            or getattr(config, "project", None)
            or ""
        ).strip()
        if tenant and project:
            application_readiness_registry.require_ready(
                tenant=tenant,
                project=project,
                application_id=spec.id,
            )
    instance, mod = get_workflow_instance(
        spec,
        config,
        comm_context=comm_context,
        pg_pool=pg_pool,
        redis=redis,
    )
    try:
        await _maybe_run_bundle_on_load(
            instance=instance,
            mod=mod,
            spec=spec,
            config=config,
            comm_context=comm_context,
            pg_pool=pg_pool,
            redis=redis,
        )
    except BundleLoadInvalidatedError as exc:
        if not (tenant and project):
            raise
        raise _invalidated_load_not_ready(
            tenant=tenant,
            project=project,
            application_id=spec.id,
        ) from exc
    return instance, mod

class _StartupCommContext:
    """
    Minimal comm_context stub for supervised application preparation.
    """
    class _Actor:
        def __init__(self, tenant: str, project: str) -> None:
            self.tenant_id = tenant
            self.project_id = project

    def __init__(self, tenant: str, project: str) -> None:
        self.actor = self._Actor(tenant, project)


async def _lifecycle_workflow_config(
    spec: BundleSpec,
    bundle_spec: Any,
    *,
    tenant: str,
    project: str,
) -> tuple[Any, _StartupCommContext]:
    from kdcube_ai_app.infra.service_hub.inventory import (
        ConfigRequest,
        create_workflow_config,
        resolve_config_request_secrets,
    )

    comm_ctx = _StartupCommContext(tenant, project)
    bundle_id = str(getattr(bundle_spec, "id", "") or spec.id or "").strip()
    cfg_req = ConfigRequest(
        agentic_bundle_id=bundle_id or None,
        tenant=tenant,
        project=project,
    )
    cfg_req = await resolve_config_request_secrets(cfg_req, bundle_id=bundle_id or None)
    wf_config = create_workflow_config(cfg_req)
    wf_config.ai_bundle_spec = bundle_spec
    return wf_config, comm_ctx


async def load_bundle_for_deprovision_async(
    spec: BundleSpec,
    bundle_spec: Any,
    *,
    tenant: str,
    project: str,
    pg_pool: Optional[Any] = None,
    redis: Optional[Any] = None,
) -> tuple[Any, types.ModuleType]:
    """Load the installed app generation without running setup hooks."""
    wf_config, comm_ctx = await _lifecycle_workflow_config(
        spec,
        bundle_spec,
        tenant=tenant,
        project=project,
    )
    return get_workflow_instance(
        spec,
        wf_config,
        comm_context=comm_ctx,
        pg_pool=pg_pool,
        redis=redis,
    )


async def preload_bundle_async(
    spec: BundleSpec,
    bundle_spec: Any,
    *,
    tenant: str,
    project: str,
    pg_pool: Optional[Any] = None,
    redis: Optional[Any] = None,
) -> tuple[Any, types.ModuleType]:
    """
    Load one application in the current proc and await its on_bundle_load hook.

    The application lifecycle supervisor calls this for every desired app
    generation during startup and live reconciliation. Shared-resource
    completion never suppresses this process-local hook.

    Builds the same descriptor-resolved Config shape used by normal bundle
    operations, plus a minimal lifecycle comm_context. This ensures
    _bundle_load_key() produces the same key that real requests will use, so
    the hook is not re-run after this process admits the app.
    """
    wf_config, comm_ctx = await _lifecycle_workflow_config(
        spec,
        bundle_spec,
        tenant=tenant,
        project=project,
    )

    return await get_workflow_instance_async(
        spec,
        wf_config,
        comm_context=comm_ctx,
        pg_pool=pg_pool,
        redis=redis,
        enforce_application_readiness=False,
    )


def clear_bundle_loader_caches() -> None:
    """Utility for tests/dev hot-reload."""
    _module_cache.clear()
    _singleton_cache.clear()
    _manifest_cache.clear()
    with _bundle_load_lock:
        _bundle_load_done.clear()
        _bundle_load_inflight.clear()
    for task in tuple(_bundle_load_tasks.values()):
        _cancel_task_if_pending(task)
    _bundle_load_tasks.clear()
    # A load key is "<cache key>::<tenant>::<project>"; every scope's cache key
    # is also recorded when the scope is made.
    for cache_key in set(_bundle_scope_generations) | {
            item.rsplit("::", 2)[0] for item in _bundle_background_tasks}:
        _advance_bundle_scope_generation(cache_key)
    _cancel_bundle_background_tasks_where(lambda _load_key: True)
    _bundle_static_entrypoint_load_done.clear()
    for task in tuple(_bundle_static_entrypoint_load_tasks.values()):
        _cancel_task_if_pending(task)
    _bundle_static_entrypoint_load_tasks.clear()


# Backward-compatible public name. New code should use clear_bundle_loader_caches.
clear_agentic_caches = clear_bundle_loader_caches


# The platform's own top-level package. The built-in admin app's root is a
# folder of this package (kdcube_ai_app/infra/plugin), so a path match alone
# would remove the platform's own modules, the registry among them.
_PLATFORM_PACKAGE = __name__.split(".", 1)[0]


def _is_platform_module_name(mod_name: str) -> bool:
    """True for a module of the platform package itself, which app eviction never removes.

    App code is loaded under its own virtual package (``kdcube_bundle_*``) or a
    generated name, never as a platform module. Removing a platform module makes
    the next ``import`` build a second copy with empty module state (an empty app
    registry, empty descriptor caches) while code that imported it earlier keeps
    the first copy.
    """
    return mod_name == _PLATFORM_PACKAGE or mod_name.startswith(_PLATFORM_PACKAGE + ".")


def _module_matches_bundle_scope(
    mod: types.ModuleType,
    bundle_root: Path,
    resolved_folders: Optional[Dict[str, Path]] = None,
) -> bool:
    """Whether the module's file or package folder is inside the app's folder.

    ``resolved_folders`` is one caller's memory over a whole pass: thousands of modules share a few hundred folders,
    and following each path on disk again would hold up every request of the process.
    """
    resolved_folders = {} if resolved_folders is None else resolved_folders
    try:
        bundle_root = bundle_root.resolve()
    except Exception:
        bundle_root = Path(bundle_root)

    # Each as (folder, name in it); a package's own folder has no name.
    candidate_paths: list[tuple[Path, str]] = []
    mod_file = getattr(mod, "__file__", None)
    if mod_file:
        candidate_paths.append((Path(mod_file).parent, Path(mod_file).name))
    mod_path = getattr(mod, "__path__", None)
    if mod_path:
        try:
            iterator = iter(mod_path)
        except TypeError:
            iterator = ()
        for item in iterator:
            if item:
                candidate_paths.append((Path(item), ""))

    for folder, name in candidate_paths:
        key = str(folder)
        if key not in resolved_folders:
            try:
                resolved_folders[key] = folder.resolve()
            except Exception:
                resolved_folders[key] = folder
        resolved = resolved_folders[key] / name
        try:
            resolved.relative_to(bundle_root)
            return True
        except Exception:
            continue
    return False


def get_cached_manifest(spec: BundleSpec) -> "BundleInterfaceManifest | None":
    """Return the cached BundleInterfaceManifest for spec, or None if not yet loaded."""
    return _manifest_cache.get(_cache_key(spec))


def get_declared_bundle_id(path: "Path | str", module: str) -> "str | None":
    """
    Load the bundle module at ``path/module`` without instantiation and return
    the bundle ID declared via ``@bundle_id``, or ``None`` if the decorator is
    absent or the module cannot be loaded.
    """
    try:
        mod = _load_module_from_dir(Path(path), module)
        chosen = _discover_decorated(mod)
        if chosen:
            _, _, symbol = chosen
            declared = str(getattr(symbol, BUNDLE_ID_ATTR, None) or "").strip()
            return declared or None
    except Exception:
        return None
    return None


def load_bundle_manifest(
        spec: BundleSpec,
        *,
        bundle_id: str = "",
) -> "BundleInterfaceManifest":
    """
    Load (or reuse cached) module, discover the bundle entrypoint class via
    @bundle_entrypoint, and return its BundleInterfaceManifest.

    Deliberately avoids instantiating the workflow so it never needs
    DB connections, LLM keys, or a comm_context.  Safe to call from
    listing endpoints on a cold cache.

    Result is stored in _manifest_cache under the same key used by
    get_workflow_instance, so a later real request won't re-discover.
    """
    key = _cache_key(spec)
    if key in _manifest_cache:
        return _manifest_cache[key]

    mod = _resolve_module(spec)
    chosen = _discover_decorated(mod)
    if not chosen:
        raise AttributeError(
            f"No @bundle_entrypoint class found in module '{mod.__name__}'"
        )
    _, _, symbol = chosen  # (kind, meta, class_or_factory)
    manifest = discover_bundle_interface_manifest(symbol, bundle_id=bundle_id)
    _manifest_cache[key] = manifest
    return manifest

def evict_inactive_specs(
        *,
        active_specs: List[BundleSpec],
        drop_sys_modules: bool = True,
) -> Dict[str, int]:
    """
    Evict cached modules/singletons not present in active_specs.
    Optionally remove module entries from sys.modules (best-effort).
    """
    active_keys = {cache_key_for_spec(s) for s in (active_specs or [])}
    evicted_modules = 0
    evicted_singletons = 0
    sys_modules_deleted = 0

    for key in list(_singleton_cache.keys()):
        if key not in active_keys:
            _singleton_cache.pop(key, None)
            evicted_singletons += 1

    for key in list(_manifest_cache.keys()):
        if key not in active_keys:
            _manifest_cache.pop(key, None)

    for key, mod in list(_module_cache.items()):
        if key in active_keys:
            continue
        _module_cache.pop(key, None)
        evicted_modules += 1
        if drop_sys_modules and mod is not None:
            mod_name = getattr(mod, "__name__", None)
            mod_file = getattr(mod, "__file__", None) or ""
            mod_path_key = key.split("::")[0]
            if mod_name and not _is_platform_module_name(mod_name) and (
                mod_name.startswith("agentic_bundle_")
                or (mod_file and mod_path_key and str(mod_file).find(str(Path(mod_path_key))) >= 0)
            ):
                if sys.modules.pop(mod_name, None) is not None:
                    sys_modules_deleted += 1

    if drop_sys_modules:
        importlib.invalidate_caches()

    return {
        "evicted_modules": evicted_modules,
        "evicted_singletons": evicted_singletons,
        "sys_modules_deleted": sys_modules_deleted,
    }

def evict_spec(spec: BundleSpec, *, drop_sys_modules: bool = True) -> bool:
    """
    Evict a single spec from module/singleton caches.
    Returns True if a cached module was removed.
    """
    key = cache_key_for_spec(spec)
    removed = False
    mod = _module_cache.pop(key, None)
    if mod is not None:
        removed = True
        if drop_sys_modules:
            mod_name = getattr(mod, "__name__", None)
            mod_file = getattr(mod, "__file__", None) or ""
            mod_path_key = key.split("::")[0]
            if mod_name and not _is_platform_module_name(mod_name) and (
                mod_name.startswith("agentic_bundle_")
                or (mod_file and mod_path_key and str(mod_file).find(str(Path(mod_path_key))) >= 0)
            ):
                sys.modules.pop(mod_name, None)
    _singleton_cache.pop(key, None)
    if drop_sys_modules:
        importlib.invalidate_caches()
    return removed


def can_load_beside_another_version(spec: BundleSpec) -> bool:
    """Whether another version of this loaded app can be prepared while this one runs.

    Two things are shared by all versions of an app, so with either of them the versions follow one another:
    the app's own Python environment (one folder per app id, rebuilt for other requirements), and modules it imported
    by a plain name (``import services`` finds the one already in ``sys.modules``).
    """
    if _bundle_venv_dir(spec.id).exists():
        return False
    # Compared as text: this runs while the app answers, and there are thousands of modules.
    roots = tuple({f"{str(root).rstrip(os.sep)}{os.sep}" for root in (Path(spec.path), Path(spec.path).resolve())})
    return not any(
        isinstance(module, types.ModuleType)
        and not name.startswith("kdcube_bundle_")
        and str(getattr(module, "__file__", None) or "").startswith(roots)
        for name, module in list(sys.modules.items())
    )


def stop_bundle_background_work(spec: BundleSpec) -> int:
    """End what one version's ``on_bundle_load`` left running, and keep its code for calls that still run in it."""
    key = cache_key_for_spec(spec)
    _advance_bundle_scope_generation(key)
    return len(_cancel_bundle_background_tasks_where(lambda load_key: load_key.startswith(f"{key}::")))


def evict_bundle_scope(spec: BundleSpec, *, drop_sys_modules: bool = True) -> Dict[str, int]:
    """
    Evict one bundle from loader caches and remove all sys.modules entries that
    belong to the same bundle directory or its virtual package namespace.

    This is intended for dev hot-reload of a single bundle without disturbing
    unrelated bundles.
    """
    key = cache_key_for_spec(spec)
    bundle_root = Path(spec.path).resolve()
    evicted_modules = 0
    evicted_singletons = 0
    evicted_manifests = 0
    sys_modules_deleted = 0

    mod = _module_cache.pop(key, None)
    if mod is not None:
        evicted_modules = 1

    if _singleton_cache.pop(key, None) is not None:
        evicted_singletons = 1

    if _manifest_cache.pop(key, None) is not None:
        evicted_manifests = 1

    with _bundle_load_lock:
        prefix = f"{key}::"
        _bundle_load_done.difference_update(
            item for item in tuple(_bundle_load_done) if item.startswith(prefix)
        )
        _bundle_load_inflight.difference_update(
            item for item in tuple(_bundle_load_inflight) if item.startswith(prefix)
        )
    for item in tuple(_bundle_load_tasks):
        if item.startswith(f"{key}::"):
            _cancel_task_if_pending(_bundle_load_tasks.pop(item, None))
    # The evicted load's background work: stale from now on, and cancelled.
    _advance_bundle_scope_generation(key)
    _cancel_bundle_background_tasks_where(lambda load_key: load_key.startswith(f"{key}::"))

    if drop_sys_modules:
        virtual_roots: set[str] = set()
        if mod is not None:
            mod_name = getattr(mod, "__name__", None)
            if mod_name and mod_name.startswith("kdcube_bundle_"):
                virtual_roots.add(mod_name.split(".", 1)[0])

        to_delete: set[str] = set()
        resolved_folders: Dict[str, Path] = {}
        for mod_name, candidate in list(sys.modules.items()):
            if candidate is None:
                continue
            if any(mod_name == root or mod_name.startswith(root + ".") for root in virtual_roots):
                to_delete.add(mod_name)
                continue
            if _is_platform_module_name(mod_name):
                continue
            if isinstance(candidate, types.ModuleType) and _module_matches_bundle_scope(
                candidate, bundle_root, resolved_folders
            ):
                to_delete.add(mod_name)

        for mod_name in to_delete:
            if sys.modules.pop(mod_name, None) is not None:
                sys_modules_deleted += 1

        importlib.invalidate_caches()

    return {
        "evicted_modules": evicted_modules,
        "evicted_singletons": evicted_singletons,
        "evicted_manifests": evicted_manifests,
        "sys_modules_deleted": sys_modules_deleted,
    }
