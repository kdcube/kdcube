# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

from __future__ import annotations

import json
import logging
import mimetypes
import pathlib
import sys
from typing import Annotated, Any, Dict, Iterable, Mapping
from urllib.parse import unquote, urlparse

from kdcube_ai_app.apps.chat.sdk.event_identity import DEFAULT_REACT_AGENT_ID, normalize_agent_id
from kdcube_ai_app.apps.chat.sdk.runtime.tool_traits import normalize_tool_traits
from kdcube_ai_app.apps.chat.sdk.runtime.workdir_discovery import resolve_output_dir, resolve_workdir
from kdcube_ai_app.apps.chat.sdk.runtime.harness.workspace.references import (
    build_logical_artifact_path,
    split_physical_artifact_path,
)
from kdcube_ai_app.apps.chat.sdk.solutions.widgets.named_service_search import NamedServiceSearchResultsWidget

# Absolute imports only (SDK rule): the tool subsystem loads this module from its
# file path as a dynamic copy, and a relative import would then load a second copy
# of each sibling with its own module state, such as the per-turn deny ContextVars
# that BaseWorkflow sets on the canonical client_tools.
from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers.client_tools import (
    control_denied_named_service_entries,
    denied_named_service_entries,
    denied_named_service_namespaces,
    inherited_denied_named_service_entries,
    inherited_named_service_namespace_denied,
    named_service_namespace_client_tools_config,
    named_service_namespace_provider_configs,
    named_service_namespaces,
)
from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers.consent import (
    raise_named_service_consent_demand as _raise_named_service_consent_demand,
)
from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers.discovery import get_current_named_service_discovery
from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers.transports.api_client import NamedServiceEndpoint, call_named_service_endpoint
from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers.types import (
    OBJECT_ACTION,
    OBJECT_DELETE,
    OBJECT_GET,
    OBJECT_HOST_FILE,
    OBJECT_LIST,
    OBJECT_SCHEMA,
    OBJECT_SEARCH,
    OBJECT_UPSERT,
    PROVIDER_ABOUT,
    NamedServiceRequest,
    NamedServiceSearchScope,
    normalize_search_scopes,
    namespace_for_ref,
)


REGISTRY: Dict[str, Any] = {}
LOGGER = logging.getLogger("kdcube.sdk.named_services.tools")

_DEFAULT_READ_OPERATIONS = frozenset({
    PROVIDER_ABOUT,
    OBJECT_LIST,
    OBJECT_SEARCH,
    OBJECT_GET,
    OBJECT_SCHEMA,
})
_TOOL_OPERATIONS = {
    "provider_about": PROVIDER_ABOUT,
    "list_objects": OBJECT_LIST,
    "search_objects": OBJECT_SEARCH,
    "get_object": OBJECT_GET,
    "host_file": OBJECT_HOST_FILE,
    "object_schema": OBJECT_SCHEMA,
    "object_action": OBJECT_ACTION,
    "upsert_object": OBJECT_UPSERT,
    "delete_object": OBJECT_DELETE,
}


def bind_registry(registry: Mapping[str, Any] | None) -> None:
    global REGISTRY
    REGISTRY = dict(registry or {})


def _ok(payload: Mapping[str, Any]) -> Dict[str, Any]:
    return {"ok": True, **dict(payload or {})}


def _error(code: str, message: str, fix: Dict[str, Any] | None = None, **details: Any) -> Dict[str, Any]:
    payload: Dict[str, Any] = {"ok": False, "error": code, "message": message}
    if details:
        payload["details"] = {k: v for k, v in details.items() if v not in (None, "")}
    if fix:
        payload["fix"] = dict(fix)
    return payload


def _user_toggle_fix(
    namespace: str,
    entry_label: str | None,
    *,
    operation: str | None = None,
    inherited: bool = False,
) -> Dict[str, Any]:
    """The caller's own selection leaves the entry off — user-fixable in the
    capability picker (Capabilities). Without an entry label the whole service
    is off.

    ``inherited`` says the conversation started with the entry off (its
    starting value came from the Agent Card defaults) and nobody changed it
    here, so the summary never claims the user turned it off. The surface
    names the service and, with ``operation``, its ``<namespace>/<operation>``
    entry, so the picker opens that row rather than only the service card.
    """
    subject = entry_label or f"the '{namespace}' service"
    service = f" for the '{namespace}' service" if entry_label else ""
    if inherited:
        summary = (
            f"{subject[:1].upper()}{subject[1:]} is not enabled{service} in this conversation: "
            "it started without it, from your Agent Card defaults. "
            "Turn it on in Capabilities and retry."
        )
    else:
        summary = f"You have turned off {subject}{service} in Capabilities. Re-enable it there and retry."
    entries = [namespace]
    if operation:
        entries.append(f"{namespace}/{operation}")
    return {
        "actor": "user",
        "summary": summary,
        "surface": {"kind": "capabilities", "section": "services", "entries": entries},
    }


def _admin_grant_fix(namespace: str, operation: str) -> Dict[str, Any]:
    """The app's agent inventory does not grant the operation — admin-fixable
    in the descriptor. No UI affordance exists for the current user, so the
    summary carries the whole fix (no false affordance)."""
    return {
        "actor": "admin",
        "summary": (
            f"The app's configuration does not grant '{operation}' on the "
            f"'{namespace}' service to agent '{_client_id()}'. An app admin can "
            f"allow it under the agent's service configuration "
            f"(namespaces.{namespace}.allowed)."
        ),
    }


def _agent_reroute_fix(note: Mapping[str, Any]) -> Dict[str, Any]:
    """The config excludes the operation ON PURPOSE and declares the working
    alternative (`namespaces.<ns>.excluded.<op>.agent_hint`). The fix belongs
    to the AGENT: the summary is the model's reroute instruction for this
    same turn. No surface — there is nothing for the user to change, so chat
    raises no banner for actor `agent`."""
    fix: Dict[str, Any] = {
        "actor": "agent",
        "summary": str(note.get("agent_hint") or "").strip(),
    }
    reason = str(note.get("reason") or "").strip()
    if reason:
        fix["reason"] = reason
    return fix


def _declared_exclusion_note(policy: Mapping[str, Any], operation: str) -> Mapping[str, Any]:
    """The declared exclusion note for an operation, when the consumer config
    carries one (empty mapping otherwise)."""
    raw = policy.get("excluded_operations")
    if not isinstance(raw, Mapping):
        return {}
    note = raw.get(operation)
    return note if isinstance(note, Mapping) else {}


def _client_id() -> str:
    explicit = REGISTRY.get("client_id")
    if explicit:
        return normalize_agent_id(explicit)
    comm_context = REGISTRY.get("comm_context")
    event = getattr(comm_context, "event", None) if comm_context is not None else None
    return normalize_agent_id(getattr(event, "agent_id", None), default=DEFAULT_REACT_AGENT_ID)


def _bundle_props() -> Mapping[str, Any]:
    props = REGISTRY.get("bundle_props")
    return props if isinstance(props, Mapping) else {}


def _json_object(value: Any, *, field_name: str) -> Dict[str, Any]:
    if value in (None, ""):
        return {}
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except Exception as exc:
            raise ValueError(f"{field_name} must be a JSON object") from exc
        if isinstance(parsed, Mapping):
            return dict(parsed)
    raise ValueError(f"{field_name} must be a JSON object")


def _json_list(value: Any, *, field_name: str) -> list[Any]:
    if value in (None, ""):
        return []
    if isinstance(value, list):
        return list(value)
    if isinstance(value, tuple):
        return list(value)
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except Exception as exc:
            raise ValueError(f"{field_name} must be a JSON list") from exc
        if isinstance(parsed, list):
            return list(parsed)
    raise ValueError(f"{field_name} must be a JSON list")


def _safe_filename(value: str, fallback: str = "attachment.bin") -> str:
    name = pathlib.PurePosixPath(str(value or "").replace("\\", "/")).name
    return name.strip() or fallback


def _is_nonlocal_ref(value: str) -> bool:
    raw = str(value or "").strip()
    if not raw or raw.startswith("file:"):
        return False
    scheme, sep, _ = raw.partition(":")
    if not sep:
        return False
    return scheme.isidentifier() and scheme.lower() == scheme


def _is_within(path: pathlib.Path, roots: list[pathlib.Path]) -> bool:
    try:
        resolved = path.resolve()
    except Exception:
        return False
    for root in roots:
        try:
            resolved.relative_to(root.resolve())
            return True
        except Exception:
            continue
    return False


def _logical_ref_from_physical_artifact_path(value: str) -> str:
    turn_id, namespace, relpath = split_physical_artifact_path(value)
    if turn_id and namespace and relpath:
        return build_logical_artifact_path(turn_id=turn_id, namespace=namespace, relpath=relpath)
    return ""


def _runtime_roots() -> list[pathlib.Path]:
    roots: list[pathlib.Path] = []
    for resolver in (resolve_output_dir, resolve_workdir):
        try:
            root = resolver()
        except Exception:
            continue
        if root not in roots:
            roots.append(root)
    return roots


def _host_file_payload(
    *,
    file_ref: str,
    filename: str = "",
    mime: str = "",
    description: str = "",
    extra_payload: Mapping[str, Any] | None = None,
) -> Dict[str, Any]:
    raw_ref = str(file_ref or "").strip()
    if not raw_ref:
        raise ValueError("file_ref is required")
    raw_filename = _safe_filename(filename or raw_ref)
    raw_mime = str(mime or "").strip()
    file_payload: Dict[str, Any] = {
        "ref": raw_ref,
        "filename": raw_filename,
        "mime": raw_mime,
        "description": str(description or "").strip(),
    }
    if _is_nonlocal_ref(raw_ref):
        return {"file": file_payload, **dict(extra_payload or {})}

    parsed = urlparse(raw_ref)
    if parsed.scheme == "file":
        candidate = pathlib.Path(unquote(parsed.path or ""))
    else:
        candidate = pathlib.Path(raw_ref)

    logical_ref = _logical_ref_from_physical_artifact_path(raw_ref)
    roots = _runtime_roots()
    if not roots:
        if logical_ref:
            file_payload["ref"] = logical_ref
            file_payload.setdefault("source", "artifact_ref")
            return {"file": file_payload, **dict(extra_payload or {})}
        raise ValueError("local file refs require a bound ReAct output/workdir context")

    candidates: list[pathlib.Path]
    if candidate.is_absolute():
        candidates = [candidate]
    else:
        candidates = [root / candidate for root in roots]

    selected = next((path.resolve() for path in candidates if path.exists() and path.is_file()), None)
    if selected is None:
        if logical_ref:
            file_payload["ref"] = logical_ref
            file_payload.setdefault("source", "artifact_ref")
            return {"file": file_payload, **dict(extra_payload or {})}
        raise FileNotFoundError(f"local file ref was not found in the runtime output/workdir: {raw_ref}")
    if not _is_within(selected, roots):
        raise PermissionError("local file refs must resolve under the current ReAct output/workdir roots")

    detected_mime = raw_mime or mimetypes.guess_type(selected.name)[0] or "application/octet-stream"
    file_payload.update({
        "local_path": str(selected),
        "filename": _safe_filename(filename or selected.name),
        "mime": detected_mime,
        "size_bytes": selected.stat().st_size,
        "source": "local_path",
    })
    return {"file": file_payload, **dict(extra_payload or {})}


def _normalize_namespace(namespace: Any) -> str:
    return str(namespace or "").strip().lower().rstrip(":")


def _base_namespace(namespace: Any) -> str:
    ns = _normalize_namespace(namespace)
    return namespace_for_ref(ns) or ns


def _client_namespace_policy(namespace: str) -> Mapping[str, Any]:
    return named_service_namespace_client_tools_config(
        _bundle_props(),
        namespace=_base_namespace(namespace),
        client_id=_client_id(),
    )


def _namespace_config(namespace: str) -> Mapping[str, Any]:
    raw = named_service_namespaces(_bundle_props()).get(_base_namespace(namespace))
    return raw if isinstance(raw, Mapping) else {}


def _allowed_values(raw: Any, defaults: frozenset[str]) -> frozenset[str]:
    if raw in (None, ""):
        return defaults
    if isinstance(raw, str):
        values = [raw]
    elif isinstance(raw, (list, tuple, set)):
        values = list(raw)
    else:
        return frozenset()
    normalized = {str(item or "").strip() for item in values if str(item or "").strip()}
    if "*" in normalized:
        return frozenset({"*"})
    return frozenset(normalized)


def _provider_declared_operations(namespace: str) -> set[str] | None:
    """Operations the discovered provider(s) declare for this namespace.

    ``None`` means no provider declaration is visible, so nothing restricts.
    Used to keep the tool catalog honest: a tool must never list a namespace
    whose provider does not serve that operation (the call would 404).
    """
    ns = _base_namespace(namespace)
    if not ns:
        return None
    declared: set[str] = set()
    found = False
    for entry in list(REGISTRY.get("named_service_discovery_entries") or ()):
        spec = getattr(entry, "spec", None)
        if spec is None and isinstance(entry, Mapping):
            spec = entry.get("spec") or entry
        if spec is None:
            continue
        if isinstance(spec, Mapping):
            spec_namespace = str(spec.get("namespace") or "")
            spec_namespaces = spec.get("namespaces") or ([spec_namespace] if spec_namespace else [])
            operations = spec.get("operations")
        else:
            spec_namespace = str(getattr(spec, "namespace", "") or "")
            spec_namespaces = getattr(spec, "namespaces", None) or ([spec_namespace] if spec_namespace else [])
            operations = getattr(spec, "operations", None)
        if ns not in {_base_namespace(str(item)) for item in (spec_namespaces or ())}:
            continue
        if isinstance(operations, Mapping):
            found = True
            declared.update(str(op) for op in operations.keys())
        elif operations:
            found = True
            declared.update(str(op) for op in operations)
    return declared if found else None


def _namespace_denied(namespace: str) -> bool:
    """The caller's own selection switched the whole service off this turn."""
    return _base_namespace(namespace) in denied_named_service_namespaces()


def _operation_allowed(namespace: str, operation: str) -> bool:
    # Per-user selection: a switched-off service, or a denied operation, is
    # uncallable this turn.
    if _namespace_denied(namespace):
        return False
    if operation in denied_named_service_entries(namespace):
        return False
    # The provider's own declaration bounds everything: an operation it does
    # not serve stays out of the catalog regardless of client policy.
    declared = _provider_declared_operations(namespace)
    if declared is not None and operation not in declared:
        return False
    policy = _client_namespace_policy(namespace)
    allowed = _allowed_values(policy.get("allowed_operations"), _DEFAULT_READ_OPERATIONS)
    if "*" in allowed or operation in allowed:
        return True
    # A namespace that lists exact actions without the parent still takes
    # the action call; `_descriptor_action_list` then admits only those actions.
    return operation == OBJECT_ACTION and any(
        value.startswith(f"{OBJECT_ACTION}.") for value in allowed
    )


def _descriptor_action_list(namespace: str) -> frozenset[str] | None:
    """The actions an agent's configuration lists for a namespace.

    ``None`` when the configuration allows every action: ``*`` or the parent
    ``object.action``, with or without exact actions beside it. Otherwise the
    listed ``object.action.<name>`` names are the agent's ceiling.
    """
    policy = _client_namespace_policy(namespace)
    allowed = _allowed_values(policy.get("allowed_operations"), _DEFAULT_READ_OPERATIONS)
    if "*" in allowed or OBJECT_ACTION in allowed:
        return None
    prefix = f"{OBJECT_ACTION}."
    listed = {value[len(prefix):] for value in allowed if value.startswith(prefix)}
    return frozenset(listed) if listed else None


def _operation_applicable_namespaces(namespaces: list[str], operation: str) -> list[str]:
    applicable: list[str] = []
    for namespace in namespaces:
        ns = _normalize_namespace(namespace)
        if ns and _operation_allowed(ns, operation) and ns not in applicable:
            applicable.append(ns)
    return applicable


def _search_scope_to_dict(scope: NamedServiceSearchScope) -> Dict[str, Any]:
    return scope.to_dict()


def _add_search_scopes(
    target: Dict[str, list[Dict[str, Any]]],
    *,
    base_namespace: str,
    raw_scopes: Any,
) -> None:
    base_ns = _base_namespace(base_namespace)
    if not base_ns:
        return
    bucket = target.setdefault(base_ns, [])
    seen = {str(item.get("namespace") or "") for item in bucket if isinstance(item, Mapping)}
    for scope in normalize_search_scopes(raw_scopes, default_namespace=base_ns):
        if scope.namespace in seen:
            continue
        seen.add(scope.namespace)
        bucket.append(_search_scope_to_dict(scope))


def _snapshot_search_scopes() -> Dict[str, list[Dict[str, Any]]]:
    """Return provider-declared search scopes available without provider I/O."""

    out: Dict[str, list[Dict[str, Any]]] = {}
    registry_scopes = REGISTRY.get("named_service_search_scopes")
    if isinstance(registry_scopes, Mapping):
        for namespace, raw_scopes in registry_scopes.items():
            _add_search_scopes(out, base_namespace=str(namespace), raw_scopes=raw_scopes)

    discovery_entries = list(REGISTRY.get("named_service_discovery_entries") or ())
    for entry in discovery_entries:
        spec = getattr(entry, "spec", None)
        if spec is None and isinstance(entry, Mapping):
            spec = entry.get("spec") or entry
        namespaces = getattr(spec, "namespaces", None)
        search_scopes = getattr(spec, "search_scopes", None)
        if isinstance(spec, Mapping):
            namespaces = spec.get("namespaces") or ([spec.get("namespace")] if spec.get("namespace") else [])
            search_scopes = spec.get("search_scopes") or spec.get("searchScopes")
        for namespace in namespaces or ():
            _add_search_scopes(out, base_namespace=str(namespace), raw_scopes=search_scopes)

    for namespace, namespace_cfg in named_service_namespaces(_bundle_props()).items():
        if isinstance(namespace_cfg, Mapping):
            _add_search_scopes(
                out,
                base_namespace=namespace,
                raw_scopes=namespace_cfg.get("search_scopes") or namespace_cfg.get("searchScopes"),
            )
        for provider_config in named_service_namespace_provider_configs(_bundle_props(), namespace=namespace):
            _add_search_scopes(
                out,
                base_namespace=str(provider_config.get("namespace") or namespace),
                raw_scopes=provider_config.get("search_scopes") or provider_config.get("searchScopes"),
            )
    result = {namespace: scopes for namespace, scopes in out.items() if scopes}
    try:
        entry_summaries: list[str] = []
        for entry in discovery_entries:
            spec = getattr(entry, "spec", None)
            if spec is None and isinstance(entry, Mapping):
                spec = entry.get("spec") or entry
            provider_id = (
                str(getattr(spec, "provider_id", "") or "")
                if spec is not None and not isinstance(spec, Mapping)
                else str((spec or {}).get("provider_id") or "")
            )
            scopes = (
                getattr(spec, "search_scopes", None)
                if spec is not None and not isinstance(spec, Mapping)
                else (spec or {}).get("search_scopes") or (spec or {}).get("searchScopes")
            )
            scope_names = [
                str(getattr(scope, "namespace", "") or (scope.get("namespace") if isinstance(scope, Mapping) else "") or "")
                for scope in (scopes or ())
                if str(getattr(scope, "namespace", "") or (scope.get("namespace") if isinstance(scope, Mapping) else "") or "").strip()
            ]
            entry_summaries.append(f"{provider_id or '<no-provider>'}:{scope_names}")
        LOGGER.info(
            "[named_services.tools.search_scopes] registry_keys=%s discovery_entries=%s entry_scopes=%s result_counts=%s",
            sorted(str(key) for key in REGISTRY.keys()),
            len(discovery_entries),
            entry_summaries,
            {namespace: len(scopes) for namespace, scopes in result.items()},
        )
    except Exception:
        LOGGER.debug("failed to log named-service search-scope snapshot", exc_info=True)
    return result


def _snapshot_tool_traits_by_namespace(
    *,
    tool_name: str,
    namespaces: list[str],
) -> Dict[str, Dict[str, Any]]:
    """Return namespace-specific effective trait overrides for one tool."""

    tool_key = str(tool_name or "").strip()
    if not tool_key:
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for namespace in namespaces:
        ns = _base_namespace(namespace)
        if not ns:
            continue
        policy = named_service_namespace_client_tools_config(
            _bundle_props(),
            namespace=ns,
            client_id=_client_id(),
        )
        raw_tool_traits = policy.get("tool_traits") if isinstance(policy, Mapping) else None
        if not isinstance(raw_tool_traits, Mapping):
            continue
        traits = normalize_tool_traits(raw_tool_traits.get(tool_key) or {})
        if traits:
            out[ns] = traits
    return out


def _action_allowed(namespace: str, action: str) -> bool:
    """Named actions ride `object.action`; the per-user selection denies one
    action name via the `object.action.<name>` key — this dispatch check is
    the enforcement mechanism (config expresses operations, not action
    names)."""
    if _namespace_denied(namespace):
        return False
    return f"{OBJECT_ACTION}.{str(action or '').strip()}" not in denied_named_service_entries(namespace)


def _endpoint(namespace: str) -> NamedServiceEndpoint | Dict[str, Any]:
    base_ns = _base_namespace(namespace)
    namespace_cfg = _namespace_config(base_ns)
    if not namespace_cfg:
        return _error(
            "named_service_namespace_not_configured",
            f"Namespace {base_ns!r} is not configured under named_services.namespaces.",
            namespace=base_ns,
            requested_namespace=namespace,
        )
    policy = _client_namespace_policy(base_ns)
    if not policy:
        return _error(
            "named_service_client_namespace_not_allowed",
            f"Client {_client_id()!r} is not configured to use namespace {base_ns!r}.",
            fix={
                "actor": "admin",
                "summary": (
                    f"The app's configuration does not connect the '{base_ns}' service "
                    f"to agent '{_client_id()}'. An app admin can add it under the "
                    "agent's named-service namespaces."
                ),
            },
            namespace=base_ns,
            requested_namespace=namespace,
            client_id=_client_id(),
        )
    provider_configs = named_service_namespace_provider_configs(_bundle_props(), namespace=base_ns)
    if not provider_configs:
        return NamedServiceEndpoint(namespace=base_ns)
    return NamedServiceEndpoint.from_provider_configs(provider_configs, namespace=base_ns)


def _clean_text(value: Any) -> str:
    return str(value or "").strip()


def _ceiling_allows(ceiling: Iterable[str], operation: str) -> bool:
    """The configuration ceiling's answer for one operation, by the gate's rule.

    Listed ``object.action.<name>`` entries imply the action call itself.
    """
    values = set(ceiling)
    if "*" in values or operation in values:
        return True
    return operation == OBJECT_ACTION and any(str(value).startswith(f"{OBJECT_ACTION}.") for value in values)


def _gate_unavailable(reason: str, namespace: str, operation: str) -> Dict[str, Any]:
    """Current authority could not be established: refuse, retryably.

    An agent turn whose delegated boundary cannot be read must not proceed on
    the connected-account boundary alone.
    """
    from connection_hub.delegated_credentials.catalog.authorization import (
        catalog_unavailable_denial,
    )

    payload = catalog_unavailable_denial(reason)
    payload["ret"].update({"namespace": namespace, "operation": operation})
    return payload


def _agent_call_turn(ctx: Any) -> Dict[str, str]:
    """The conversation turn this agent call names, ``{}`` outside a conversation.

    The ids come from the restored request context, in the host and in an
    isolated runtime alike. A saved automation run names none (Card
    defaults). A context that names a conversation but no turn is refused
    rather than admitted with the Card's defaults.
    """
    from kdcube_ai_app.apps.chat.sdk.runtime.agent_capability_control import turn_is_automation_execution

    routing = getattr(ctx, "routing", None)
    conversation_id = _clean_text(getattr(routing, "conversation_id", ""))
    turn_id = _clean_text(getattr(routing, "turn_id", ""))
    if not conversation_id or turn_is_automation_execution():
        return {}
    if not turn_id:
        raise _TurnUnnamed()
    return {"conversation_id": conversation_id, "turn_id": turn_id}


class _TurnUnnamed(RuntimeError):
    code = "conversation_turn_incomplete"


async def _agent_grant_admission(
    base_ns: str,
    operation: str,
    tool_name: str,
) -> tuple[Any | None, Dict[str, Any] | None]:
    """Resolve delegated authority for one native named-service invocation."""

    try:
        from kdcube_ai_app.apps.chat.sdk.infra.bundle_operations import (
            call_bundle_named_service,
            get_current_bundle_named_service_caller,
        )
        from kdcube_ai_app.apps.chat.sdk.runtime.comm_ctx import (
            get_current_request_context,
            get_current_user_identity,
        )
        from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.connection_edges import (
            DEFAULT_CONNECTION_HUB_BUNDLE_ID,
        )
        from connection_hub.contract import (
            AGENT_GRANT_CHECK,
            NAMESPACE as CONNECTIONS_NAMESPACE,
        )
        from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_mcp import (
            delegated_client_id_for_agent,
        )
        from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.named_service_admission import (
            native_agent_admission_from_state,
            native_agent_admission_selector,
        )
        from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers.admission import (
            NamedServiceAdmission,
        )
        from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers.types import (
            NamedServiceResponse,
        )

        identity = get_current_user_identity() or {}
        user_id = str(identity.get("user_id") or "").strip()
        bundle_id = str(identity.get("bundle_id") or "").strip()
        ctx = get_current_request_context()
        agent_id = str(
            getattr(getattr(ctx, "event", None), "agent_id", "") or ""
        ).strip()
        if not user_id or not bundle_id or not agent_id:
            return None, _error(
                "delegated_named_service_identity_missing",
                "A native named-service invocation requires restored user, bundle, and agent identity.",
                namespace=base_ns,
                operation=operation,
            )

        client_id = delegated_client_id_for_agent(bundle_id, agent_id)
        try:
            turn = _agent_call_turn(ctx)
        except _TurnUnnamed as unnamed:
            # A call made in a conversation is never admitted with the Card's wider defaults.
            return None, _error(
                unnamed.code,
                "This call names a conversation but not its turn.",
                namespace=base_ns,
                operation=operation,
                retryable=False,
            )
        selector = native_agent_admission_selector(
            source_bundle_id=bundle_id,
            source_agent_id=agent_id,
            client_id=client_id,
            grantor_user_id=user_id,
            **turn,
        )
        if get_current_bundle_named_service_caller() is None:
            return NamedServiceAdmission.delegated(selector=selector), None

        result = await call_bundle_named_service(
            bundle_id=DEFAULT_CONNECTION_HUB_BUNDLE_ID,
            request={
                "namespace": CONNECTIONS_NAMESPACE,
                "operation": AGENT_GRANT_CHECK,
                "payload": {
                    "client_id": client_id,
                    "namespace": base_ns,
                    "operation": operation,
                    **turn,
                },
            },
        )
        value = getattr(result, "value", None)
        response = NamedServiceResponse.coerce(value) if value is not None else None
        if response is None or not response.ok:
            return None, _gate_unavailable("agent_grant_check_failed", base_ns, operation)
        state = dict(response.object or {})
        unavailable = _clean_text(state.get("unavailable"))
        if unavailable:
            return None, _gate_unavailable(unavailable, base_ns, operation)
        turn_error = _clean_text(state.get("turn_error"))
        if turn_error:
            # The conversation's narrowing could not be applied; consent cannot fix that.
            return None, _error(
                turn_error,
                "This call's conversation turn could not be confirmed with Connection Hub.",
                namespace=base_ns,
                operation=operation,
                retryable=state.get("retryable") is True,
            )
        removed = state.get("removed")
        if isinstance(removed, Mapping):
            LOGGER.warning(
                "Named-service agent gate: capability no longer available\n"
                "  namespace: %s\n  operation: %s\n  tool: %s",
                base_ns,
                operation,
                tool_name,
            )
            return None, dict(removed)
        if not state.get("governed"):
            return None, _error(
                "delegated_named_service_not_governed",
                "The active delegated-service catalog does not publish this named-service capability.",
                namespace=base_ns,
                operation=operation,
            )
        if state.get("granted"):
            return native_agent_admission_from_state(
                selector=selector,
                state=state,
            ), None

        gate_claims = [str(c) for c in (state.get("claims") or [])]
        # What the card actually lacks, not everything the operation declares:
        # a demand that re-asks for held claims is deduplicated away and the
        # caller learns nothing.
        missing_claims = [str(c) for c in (state.get("missing_claims") or [])] or gate_claims
        not_granted = state.get("not_granted")
        if isinstance(not_granted, Mapping):
            recovery = ((not_granted.get("ret") or {}).get("recovery") or {}) if isinstance(
                not_granted.get("ret"), Mapping) else {}
            if isinstance(recovery, Mapping) and recovery.get("request_user_consent") is False:
                # Connection Hub attributes the refusal to a card no user
                # consent can change (the agent's Control). Announcing a consent
                # demand would put an unsatisfiable "Review agent access" banner
                # in the chat; the refusal goes back as the Hub wrote it.
                LOGGER.warning(
                    "Named-service agent gate: operation blocked by a card consent cannot change\n"
                    "  namespace: %s\n  operation: %s\n  tool: %s\n  agent_client: %s",
                    base_ns, operation, tool_name, client_id,
                )
                return None, dict(not_granted)
            # Claims are held; only the card's own boundary excludes the
            # operation. The demand names it, and approval grants that one.
            from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.mcp_consent import (
                announce_agent_consent as _announce,
                mcp_consent_from_denial as _consent_from_denial,
            )

            boundary_consent = _consent_from_denial(
                {"status": 403, "reason": "capability_not_granted"},
                resource=str(state.get("resource") or ""),
                claims=[str(c) for c in (state.get("missing_claims") or [])],
                tool_name=base_ns,
                agent_client_id=client_id,
                namespace=base_ns,
                operation=operation,
            )
            await _announce(boundary_consent)
            LOGGER.warning(
                "Named-service agent gate: operation not covered by the card\n"
                "  namespace: %s\n  operation: %s\n  tool: %s\n  agent_client: %s",
                base_ns, operation, tool_name, client_id,
            )
            refused = dict(not_granted)
            refused["consent"] = boundary_consent.consent
            return None, refused
        # Demand ordering (operator ruling 2026-07-25): when this operation is
        # account-backed and the user has ZERO connected accounts on the
        # backing provider, the CONNECT demand leads — the guided plan ends in
        # the agent-grant hand-off. Granting the agent first would bind
        # nothing. Fail-safe: any state-read failure keeps the agent-grant
        # demand below.
        try:
            from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.consent_denial import (
                connect_first_denial_for_identity,
            )

            connect_first = await connect_first_denial_for_identity(
                grantor_user_id=user_id,
                agent_client_id=client_id,
                agent_resource=str(state.get("resource") or ""),
                namespace=base_ns,
                tool=tool_name,
                operation=operation,
                required=gate_claims,
                missing=missing_claims,
                tenant=str(identity.get("tenant_id") or ""),
                project=str(identity.get("project_id") or ""),
            )
        except Exception:
            LOGGER.warning(
                "[agent-gate] connect-first shaping raised (namespace=%s operation=%s) - "
                "falling back to agent-grant demand",
                base_ns, operation, exc_info=True,
            )
            connect_first = None
        LOGGER.info(
            "[agent-gate] namespace=%s operation=%s user=%s tenant=%s project=%s gate_claims=%s "
            "missing_claims=%s connect_first=%s",
            base_ns, operation, user_id or "<EMPTY>",
            str(identity.get("tenant_id") or "") or "<EMPTY>",
            str(identity.get("project_id") or "") or "<EMPTY>",
            gate_claims, missing_claims,
            "SET" if connect_first is not None else "None(->agent-grant)",
        )
        if connect_first is not None:
            from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers.consent import (
                raise_named_service_consent_demand,
            )

            await raise_named_service_consent_demand(
                connect_first, namespace=base_ns, tool_name=tool_name,
            )
            LOGGER.info(
                "Named-service agent gate: connect-first demand\n"
                "  namespace: %s\n  operation: %s\n  tool: %s\n  agent_client: %s\n  provider: %s",
                base_ns, operation, tool_name, client_id, connect_first.get("provider_id"),
            )
            return None, connect_first
        from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.mcp_consent import (
            announce_agent_consent,
            mcp_consent_from_denial,
        )

        consent = mcp_consent_from_denial(
            {"status": 403, "reason": "authority_mismatch"},
            resource=str(state.get("resource") or ""),
            claims=missing_claims,
            tool_name=base_ns,
            agent_client_id=client_id,
            namespace=base_ns,
            operation=operation,
        )
        await announce_agent_consent(consent)
        LOGGER.info(
            "Named-service agent gate: consent pending\n"
            "  namespace: %s\n  operation: %s\n  tool: %s\n  agent_client: %s",
            base_ns, operation, tool_name, client_id,
        )
        return None, consent.to_tool_result()
    except Exception:
        LOGGER.warning(
            "Named-service agent gate could not establish current authority\n"
            "  namespace: %s\n  operation: %s",
            base_ns, operation, exc_info=True,
        )
        return None, _gate_unavailable(
            "agent_grant_check_unavailable", base_ns, operation
        )


async def _call(
    *,
    namespace: str,
    tool_name: str,
    operation: str,
    object_ref: str | None = None,
    object_kind: str | None = None,
    schema_path: str | None = None,
    schema_view: str | None = None,
    schema_operation: str | None = None,
    object_id: str | None = None,
    query: str | None = None,
    action: str | None = None,
    collection: str | None = None,
    cursor: str | None = None,
    limit: int | None = None,
    filters: Mapping[str, Any] | None = None,
    sort: list[Any] | None = None,
    include: list[Any] | None = None,
    object_payload: Mapping[str, Any] | None = None,
    base_revision: str | None = None,
    idempotency_key: str | None = None,
    payload: Mapping[str, Any] | None = None,
    search_mode: str | None = None,
) -> Dict[str, Any]:
    ns = _normalize_namespace(namespace)
    base_ns = _base_namespace(ns)
    if not ns:
        return _error("named_service_namespace_required", "namespace is required")
    from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers.client_tools import (
        named_service_denials_unavailable,
    )
    if named_service_denials_unavailable():
        # This isolated runtime did not receive the conversation's denials;
        # running the call without them could do what the conversation turned off.
        return _error(
            "named_service_denials_unavailable",
            "This runtime did not receive the conversation's settings for connected services; "
            "the call is refused. Run it again from the conversation.",
            namespace=base_ns, tool=tool_name,
        )
    if not _operation_allowed(base_ns, operation):
        # Every denial explains its own fix: the user's own toggle is
        # user-fixable in the picker ONLY when the config ceiling would allow
        # the operation once re-enabled; a DECLARED exclusion routes the
        # AGENT to the alternative path; otherwise the admin change is the fix.
        _policy = _client_namespace_policy(base_ns)
        _ceiling = _allowed_values(_policy.get("allowed_operations"), _DEFAULT_READ_OPERATIONS)
        config_allows = _ceiling_allows(_ceiling, operation)
        # The Control's denial is the administrator's to fix, and wins over the user's own,
        # a service the user switched off in Capabilities included.
        control_denied = operation in control_denied_named_service_entries(base_ns)
        service_off = not control_denied and _namespace_denied(base_ns)
        user_denied = service_off or (config_allows and not control_denied
                                      and operation in denied_named_service_entries(base_ns))
        exclusion_note = {} if user_denied else _declared_exclusion_note(_policy, operation)
        if service_off:
            fix = _user_toggle_fix(base_ns, None, inherited=inherited_named_service_namespace_denied(base_ns))
        elif user_denied:
            fix = _user_toggle_fix(
                base_ns, f"'{tool_name}'", operation=operation,
                inherited=operation in inherited_denied_named_service_entries(base_ns))
        elif str(exclusion_note.get("agent_hint") or "").strip():
            fix = _agent_reroute_fix(exclusion_note)
        else:
            fix = _admin_grant_fix(base_ns, operation)
        if service_off:
            message = f"The {base_ns!r} service is switched off in Capabilities for this conversation."
        elif fix.get("actor") == "agent":
            message = f"'{operation}' on namespace {base_ns!r} rides another path for this agent; fix.summary names it."
        else:
            message = f"Client {_client_id()!r} is not configured to call tool {tool_name!r} on namespace {base_ns!r}."
        return _error(
            "named_service_tool_not_allowed_for_client",
            message,
            fix=fix,
            namespace=base_ns,
            requested_namespace=ns,
            tool=tool_name,
            client_id=_client_id(),
        )
    listed_actions = _descriptor_action_list(base_ns) if operation == OBJECT_ACTION else None
    if action and listed_actions is not None and str(action).strip() not in listed_actions:
        # The agent's configuration lists its actions; this one is not among
        # them, so the fix is the app admin's, not the user's toggle.
        return _error(
            "named_service_action_not_allowed_for_client",
            f"Client {_client_id()!r} is not configured to call action {action!r} on namespace {base_ns!r}.",
            fix=_admin_grant_fix(base_ns, f"{OBJECT_ACTION}.{str(action).strip()}"),
            namespace=base_ns,
            requested_namespace=ns,
            action=action,
            client_id=_client_id(),
        )
    if action and not _action_allowed(base_ns, action):
        # The deny-set carries both the user's own toggles and the agent's
        # Control narrowing; the fix follows the source, the Control's first.
        action_key = f"{OBJECT_ACTION}.{str(action).strip()}"
        by_control = action_key in control_denied_named_service_entries(base_ns)
        return _error(
            "named_service_action_not_allowed_for_client",
            f"Client {_client_id()!r} is not configured to call action {action!r} on namespace {base_ns!r}.",
            fix=(_admin_grant_fix(base_ns, action_key) if by_control
                 else _user_toggle_fix(
                     base_ns, f"the '{action}' action", operation=action_key,
                     inherited=action_key in inherited_denied_named_service_entries(base_ns))),
            namespace=base_ns,
            requested_namespace=ns,
            action=action,
            client_id=_client_id(),
        )
    authorization_operation = (
        f"{OBJECT_ACTION}.{str(action or '').strip()}"
        if operation == OBJECT_ACTION and str(action or "").strip()
        else operation
    )
    admission, admission_denial = await _agent_grant_admission(
        base_ns,
        authorization_operation,
        tool_name,
    )
    if admission_denial is not None:
        return admission_denial
    if admission is None:
        return _gate_unavailable(
            "named_service_admission_unavailable",
            base_ns,
            authorization_operation,
        )
    endpoint = _endpoint(ns)
    if isinstance(endpoint, dict):
        LOGGER.warning(
            "Named-service client endpoint unavailable:\n"
            "  namespace: %s\n"
            "  operation: %s\n"
            "  client: %s\n"
            "  error: %s",
            ns,
            operation,
            _client_id(),
            endpoint.get("error"),
        )
        return endpoint

    LOGGER.info(
        "Named-service client request start:\n"
        "  namespace: %s\n"
        "  operation: %s\n"
        "  action: %s\n"
        "  client: %s\n"
        "  configured_endpoint:\n"
        "    transport: %s\n"
        "    explicit_bundle: %s\n"
        "    explicit_provider: %s\n"
        "    route: %s\n"
        "    provider_config_count: %s",
        ns,
        operation,
        action or "",
        _client_id(),
        endpoint.transport,
        endpoint.bundle_id or endpoint.module or "",
        endpoint.provider or "",
        endpoint.route,
        len(endpoint.provider_configs or ()),
    )
    request = NamedServiceRequest(
        operation=operation,
        provider=endpoint.provider,
        namespace=ns,
        object_ref=str(object_ref or "").strip() or None,
        object_kind=str(object_kind or "").strip() or None,
        schema_path=str(schema_path or "").strip() or None,
        schema_view=str(schema_view or "").strip() or None,
        schema_operation=str(schema_operation or "").strip() or None,
        object_id=str(object_id or "").strip() or None,
        collection=str(collection or "").strip() or None,
        cursor=str(cursor or "").strip() or None,
        limit=limit,
        query=str(query or "").strip() or None,
        search_mode=(
            str(search_mode or "").strip().lower()
            or (
                "hybrid"
                if operation == OBJECT_SEARCH or (operation == OBJECT_SCHEMA and query)
                else None
            )
        ),
        filters=dict(filters or {}),
        sort=list(sort or []),
        include=list(include or []),
        action=str(action or "").strip() or None,
        object=dict(object_payload or {}),
        base_revision=str(base_revision or "").strip() or None,
        idempotency_key=str(idempotency_key or "").strip() or None,
        context={
            "source": "named_services.client_tool",
            "client_id": _client_id(),
            "base_namespace": base_ns,
        },
        payload=dict(payload or {}),
    )
    LOGGER.info(
        "Named-service client discovery context:\n"
        "  namespace: %s\n"
        "  operation: %s\n"
        "  client: %s\n"
        "  bound: %s",
        ns,
        operation,
        _client_id(),
        get_current_named_service_discovery() is not None,
    )
    response = await call_named_service_endpoint(
        endpoint,
        request,
        admission=admission,
    )
    payload = response.to_dict()
    await _raise_named_service_consent_demand(payload, namespace=ns, tool_name=tool_name)
    log_fn = LOGGER.info if payload.get("ok") else LOGGER.warning
    log_fn(
        "Named-service client request complete:\n"
        "  namespace: %s\n"
        "  operation: %s\n"
        "  action: %s\n"
        "  client: %s\n"
        "  ok: %s\n"
        "  error: %s\n"
        "  status: %s",
        ns,
        operation,
        action or "",
        _client_id(),
        payload.get("ok"),
        (payload.get("error") or {}).get("code") if isinstance(payload.get("error"), Mapping) else "",
        response.status,
    )
    if payload.get("ok"):
        # A file object carrying a download URL is delivered to the user as a
        # chat file card (object ref, resolved at click time under the user's
        # session); the model-visible result keeps a delivery note instead of
        # the URL — signed links never ride the model's typing.
        from kdcube_ai_app.apps.chat.sdk.solutions.widgets.send_to_user import (
            deliver_result_files,
        )

        payload = await deliver_result_files(payload)
    return payload


async def provider_about(
    namespace: Annotated[str, "Configured named-service namespace, for example 'sensor'."],
) -> Annotated[Dict[str, Any], "Named service response envelope."]:
    """Describe a configured named-service provider."""

    return await _call(namespace=namespace, tool_name="provider_about", operation=PROVIDER_ABOUT)


async def list_objects(
    namespace: Annotated[str, "Configured named-service namespace or provider-declared scoped namespace, for example 'sensor' or 'sensor:temperature'."],
    collection: Annotated[str, "Optional namespace-service collection."] = "",
    cursor: Annotated[str, "Optional pagination cursor from a previous response."] = "",
    limit: Annotated[int, "Maximum objects to return. Keep this bounded."] = 20,
    filters: Annotated[str, "Optional JSON object with provider-specific filters."] = "",
) -> Annotated[Dict[str, Any], "Named service response envelope with items and next_cursor."]:
    """List objects from a configured named-service namespace."""

    try:
        parsed_filters = _json_object(filters, field_name="filters")
    except ValueError as exc:
        return _error("named_service_tool_params_invalid", str(exc))
    return await _call(
        namespace=namespace,
        tool_name="list_objects",
        operation=OBJECT_LIST,
        collection=collection,
        cursor=cursor,
        limit=max(1, min(int(limit or 20), 100)),
        filters=parsed_filters,
    )


async def search_objects(
    namespace: Annotated[str, "Configured named-service namespace or provider-declared searchable scoped namespace, for example 'sensor:temperature' or 'sensor:humidity:aggr'."],
    query: Annotated[str, "Semantic/lexical content query for matching indexed object text, labels, summaries, or provider-declared searchable fields. Do not use this for inventory/discovery of containers or boards; use list_objects/provider_about/object_schema when available."],
    limit: Annotated[int, "Maximum objects to return. Keep this bounded."] = 10,
    cursor: Annotated[str, "Optional pagination cursor from a previous response."] = "",
    filters: Annotated[str, "Optional JSON object with provider-specific filters."] = "",
) -> Annotated[Dict[str, Any], "Named service response envelope with matching items."]:
    """Search objects in a configured named-service namespace."""

    try:
        parsed_filters = _json_object(filters, field_name="filters")
    except ValueError as exc:
        return _error("named_service_tool_params_invalid", str(exc))
    result = await _call(
        namespace=namespace,
        tool_name="search_objects",
        operation=OBJECT_SEARCH,
        query=query,
        cursor=cursor,
        limit=max(1, min(int(limit or 10), 50)),
        filters=parsed_filters,
    )
    if result.get("ok"):
        try:
            from kdcube_ai_app.apps.chat.sdk.runtime import comm_ctx

            widget = NamedServiceSearchResultsWidget(
                emit_delta=comm_ctx.delta,
                artifact_name=f"named_service.search_results.{_base_namespace(namespace)}",
            )
            await widget.send_search_results(
                namespace=_base_namespace(namespace),
                search_scope=_normalize_namespace(namespace),
                query=str(query or "").strip(),
                filters=parsed_filters,
                result=result,
            )
        except Exception:
            LOGGER.warning(
                "Named-service search result subsystem emission failed",
                exc_info=True,
            )
    return result


async def get_object(
    namespace: Annotated[str, "Configured named-service namespace or provider-declared scoped namespace, for example 'sensor' or 'sensor:temperature'."],
    object_ref: Annotated[str, "Canonical namespace object ref, for example 'sensor:temperature:reading-123'."] = "",
    object_id: Annotated[str, "Owner-local object id when object_ref is not known."] = "",
    include: Annotated[str, "Optional JSON list of extra fields or relations to include."] = "",
    filters: Annotated[str, "Optional JSON object with provider-specific read filters, for example explicit spreadsheet ranges."] = "",
) -> Annotated[Dict[str, Any], "Named service response envelope with object."]:
    """Read one object from a configured named-service namespace."""

    try:
        parsed_include = _json_list(include, field_name="include")
        parsed_filters = _json_object(filters, field_name="filters")
    except ValueError as exc:
        return _error("named_service_tool_params_invalid", str(exc))
    return await _call(
        namespace=namespace,
        tool_name="get_object",
        operation=OBJECT_GET,
        object_ref=object_ref,
        object_id=object_id,
        include=parsed_include,
        filters=parsed_filters,
    )


async def host_file(
    namespace: Annotated[str, "Configured named-service namespace or provider-declared scoped namespace, for example 'sensor'."],
    file_ref: Annotated[str, "A conv:fi:/ef: artifact ref or a local file path under the current ReAct output/workdir."],
    object_ref: Annotated[str, "Optional namespace object/container ref, for example 'sensor:temperature:reading-123'."] = "",
    object_id: Annotated[str, "Optional namespace object/container id when object_ref is not known."] = "",
    filename: Annotated[str, "Optional filename override for the hosted file."] = "",
    mime: Annotated[str, "Optional MIME type override."] = "",
    description: Annotated[str, "Optional namespace-service-visible file description."] = "",
    payload: Annotated[str, "Optional JSON object with namespace-service-specific hosting options."] = "",
) -> Annotated[Dict[str, Any], "Named service response envelope with the hosted namespace object/ref."]:
    """Host one runtime file/ref in a configured named-service namespace."""

    try:
        parsed_payload = _json_object(payload, field_name="payload")
        hosting_payload = _host_file_payload(
            file_ref=file_ref,
            filename=filename,
            mime=mime,
            description=description,
            extra_payload=parsed_payload,
        )
    except Exception as exc:
        return _error("named_service_tool_params_invalid", str(exc))
    return await _call(
        namespace=namespace,
        tool_name="host_file",
        operation=OBJECT_HOST_FILE,
        object_ref=object_ref,
        object_id=object_id,
        payload=hosting_payload,
    )


async def object_schema(
    namespace: Annotated[
        str,
        "Configured named-service namespace or provider-declared scoped namespace.",
    ],
    object_kind: Annotated[
        str,
        "Object kind returned by the catalog, for example 'sensor.temperature'.",
    ] = "",
    object_ref: Annotated[
        str,
        "Canonical object ref whose provider-owned kind should select the schema.",
    ] = "",
    schema_path: Annotated[
        str,
        "SELECTOR. Catalog path returned by an earlier catalog view, for example '/documents/comments'.",
    ] = "",
    schema_view: Annotated[
        str,
        "Pass 'full' for the whole schema. The other views — catalog, search, kind, "
        "operation — are inferred from the selector you send, so leave this empty "
        "and send that selector instead.",
    ] = "",
    schema_operation: Annotated[
        str,
        "SELECTOR. Exact operation id from the catalog/kind view, such as object.search or object.action:reply.",
    ] = "",
    query: Annotated[
        str,
        "SELECTOR. Natural-language or lexical query over provider capabilities, not provider objects.",
    ] = "",
    search_mode: Annotated[
        str,
        "Capability search mode: hybrid, lexical, or semantic.",
    ] = "hybrid",
    limit: Annotated[
        int,
        "Maximum matching capability operations to return (1-50).",
    ] = 10,
) -> Annotated[
    Dict[str, Any],
    "Named service response envelope with a catalog node, capability matches, kind, operation, or full schema.",
]:
    """Explore or search a provider capability schema, then expand one contract.

    Send ONE selector per call — object_kind, object_ref, schema_path,
    schema_operation, or query. They pick different views, so combining them is
    refused rather than guessed.

    When upserting, honor each collection field's declared `update_strategy`: for `replace` send the
    full intended value, for `append`/`patch` send only the delta; scalar fields are set-if-provided.
    """

    payload: Dict[str, Any] = {}
    if object_kind:
        payload["object_kind"] = object_kind
    if object_ref:
        payload["object_ref"] = object_ref
    if schema_path:
        payload["schema_path"] = schema_path
    if schema_view:
        payload["schema_view"] = schema_view
    if schema_operation:
        payload["schema_operation"] = schema_operation
    if query:
        payload["query"] = query
        payload["search_mode"] = search_mode or "hybrid"
    return await _call(
        namespace=namespace,
        tool_name="object_schema",
        operation=OBJECT_SCHEMA,
        object_ref=object_ref,
        object_kind=object_kind,
        schema_path=schema_path,
        schema_view=schema_view,
        schema_operation=schema_operation,
        query=query,
        search_mode=search_mode,
        limit=max(1, min(int(limit or 10), 50)),
        payload=payload,
    )


async def object_action(
    namespace: Annotated[str, "Configured named-service namespace or provider-declared scoped namespace, for example 'sensor' or 'sensor:temperature'."],
    object_ref: Annotated[str, "Canonical namespace object ref, for example 'sensor:temperature:reading-123'."],
    action: Annotated[str, "Bounded namespace action, for example preview, open, download, or describe."] = "preview",
    payload: Annotated[str, "Optional JSON object with namespace-service-specific action payload."] = "",
) -> Annotated[Dict[str, Any], "Named service response envelope with ret.object, ret.extra, or ret.ui_event."]:
    """Run a bounded action against one object in a configured namespace."""

    try:
        parsed_payload = _json_object(payload, field_name="payload")
    except ValueError as exc:
        return _error("named_service_tool_params_invalid", str(exc))
    return await _call(
        namespace=namespace,
        tool_name="object_action",
        operation=OBJECT_ACTION,
        object_ref=object_ref,
        action=action or "preview",
        payload=parsed_payload,
    )


async def upsert_object(
    namespace: Annotated[str, "Configured named-service namespace or provider-declared scoped namespace, for example 'sensor'."],
    object_json: Annotated[str, "Provider-schema JSON object to create or update."],
    object_ref: Annotated[str, "Canonical object ref when updating an existing object."] = "",
    object_id: Annotated[str, "Owner-local object id when object_ref is not known."] = "",
    base_revision: Annotated[str, "Optional expected revision for optimistic concurrency."] = "",
    idempotency_key: Annotated[str, "Optional client operation id for idempotent creates/updates."] = "",
) -> Annotated[Dict[str, Any], "Named service response envelope with object/revision."]:
    """Create or update an object when the client policy allows mutation.

    Honor each collection field's declared `update_strategy`: for `replace` send the full intended
    value, for `append`/`patch` send only the delta; scalar fields are set-if-provided.
    """

    try:
        parsed_object = _json_object(object_json, field_name="object_json")
    except ValueError as exc:
        return _error("named_service_tool_params_invalid", str(exc))
    return await _call(
        namespace=namespace,
        tool_name="upsert_object",
        operation=OBJECT_UPSERT,
        object_ref=object_ref,
        object_id=object_id,
        object_payload=parsed_object,
        base_revision=base_revision,
        idempotency_key=idempotency_key,
    )


async def delete_object(
    namespace: Annotated[str, "Configured named-service namespace or provider-declared scoped namespace, for example 'sensor'."],
    object_ref: Annotated[str, "Canonical object ref to delete or archive."],
    base_revision: Annotated[str, "Optional expected revision for optimistic concurrency."] = "",
    payload: Annotated[str, "Optional JSON object with provider-specific delete/archive options."] = "",
) -> Annotated[Dict[str, Any], "Named service response envelope."]:
    """Delete or archive an object when the client policy allows mutation."""

    try:
        parsed_payload = _json_object(payload, field_name="payload")
    except ValueError as exc:
        return _error("named_service_tool_params_invalid", str(exc))
    return await _call(
        namespace=namespace,
        tool_name="delete_object",
        operation=OBJECT_DELETE,
        object_ref=object_ref,
        base_revision=base_revision,
        payload=parsed_payload,
    )


def list_tools() -> Dict[str, Dict[str, Any]]:
    tools = {
        "provider_about": {
            "callable": provider_about,
            "description": "Describe a configured named-service provider available to this client.",
        },
        "list_objects": {
            "callable": list_objects,
            "description": "List objects from a configured named-service namespace with pagination.",
        },
        "search_objects": {
            "callable": search_objects,
            "description": "Search objects from a configured named-service namespace with cursor pagination. Uses provider hybrid search when available.",
        },
        "get_object": {
            "callable": get_object,
            "description": "Read one object from a configured named-service namespace by object_ref or object_id, with optional provider-specific filters.",
        },
        "host_file": {
            "callable": host_file,
            "description": "Host one runtime file/ref in a configured named-service namespace and return the provider-owned file object/ref.",
        },
        "object_schema": {
            "callable": object_schema,
            "description": (
                "Browse or search a provider capability catalog, then return "
                "one kind, one exact operation contract, or an explicit full schema."
            ),
        },
        "object_action": {
            "callable": object_action,
            "description": "Run a bounded provider action such as preview, open, or describe on one named-service object.",
        },
        "upsert_object": {
            "callable": upsert_object,
            "description": "Create or update one named-service object when this client's policy allows mutation.",
        },
        "delete_object": {
            "callable": delete_object,
            "description": "Delete or archive one named-service object when this client's policy allows mutation.",
        },
    }
    namespaces = [
        str(namespace or "").strip().lower().rstrip(":")
        for namespace in named_service_namespaces(_bundle_props())
        if str(namespace or "").strip()
    ]
    if not namespaces:
        return {}
    visible: Dict[str, Dict[str, Any]] = {}
    search_scopes_by_namespace = _snapshot_search_scopes()
    for tool_name, meta in tools.items():
        operation = _TOOL_OPERATIONS.get(tool_name)
        if not operation:
            continue
        applicable_namespaces = _operation_applicable_namespaces(namespaces, operation)
        if applicable_namespaces:
            tool_meta = {
                **meta,
                "namespaces_applicable": applicable_namespaces,
            }
            if tool_name == "search_objects":
                visible_search_scopes = {
                    namespace: search_scopes_by_namespace[namespace]
                    for namespace in applicable_namespaces
                    if search_scopes_by_namespace.get(namespace)
                }
                if visible_search_scopes:
                    tool_meta["search_scopes_by_namespace"] = visible_search_scopes
            tool_traits_by_namespace = _snapshot_tool_traits_by_namespace(
                tool_name=tool_name,
                namespaces=applicable_namespaces,
            )
            if tool_traits_by_namespace:
                tool_meta["tool_traits_by_namespace"] = tool_traits_by_namespace
            visible[tool_name] = {
                **tool_meta,
            }
    return visible


tools = sys.modules[__name__]
