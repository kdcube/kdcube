# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

from __future__ import annotations

from contextvars import ContextVar

import re
from typing import Any, Iterable, Mapping, Sequence

from kdcube_ai_app.apps.chat.sdk.event_identity import normalize_agent_id


NAMED_SERVICE_TOOLS_MODULE = "kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers.tools"
NAMED_SERVICE_TOOLS_ALIAS = "named_services"
DEFAULT_AGENT_TOOLS_ID = "default_agent"

# Per-turn deny sets from the conversation's capability selection.
#
# `BaseWorkflow.apply_user_agent_selection` writes them at the start of every
# turn: the namespaces turned off as a whole, and per namespace the operation
# tokens (`object.search`) and action keys (`object.action.send`) turned off.
# `named_service_namespaces`, the per-client tools-config lookup and the grammar
# tools' dispatch (`_operation_allowed` / `_action_allowed`) read them, so a
# denied namespace leaves the roster and a denied operation is uncallable.
#
# They travel in the bundle call context (`runtime/comm_ctx.py`), the portable
# request-scoped carrier: a tools module loaded as a dynamic copy reads the same
# value, and a subprocess or ISO runtime restores it with the comm context
# (docs/runtime/cross-runtime-context-README.md). The carrier holds JSON only,
# so the sets are stored as sorted lists and rebuilt as frozensets on read.
NAMED_SERVICE_DENIALS_CONTEXT_KEY = "named_service_denials"


def _normalize_namespace_key(namespace: Any) -> str:
    return str(namespace or "").strip().lower().rstrip(":")


# Set in an isolated runtime whose call context could not be restored: the
# conversation's denials are unknown there, so named-service calls they govern
# refuse instead of running with none.
_DENIALS_UNAVAILABLE = ContextVar("named_service_denials_unavailable", default=False)


def mark_named_service_denials_unavailable() -> None:
    _DENIALS_UNAVAILABLE.set(True)


def named_service_denials_unavailable() -> bool:
    return bool(_DENIALS_UNAVAILABLE.get())


def _read_denials() -> Mapping[str, Any]:
    from kdcube_ai_app.apps.chat.sdk.runtime.comm_ctx import get_current_bundle_call_context

    value = get_current_bundle_call_context().get(NAMED_SERVICE_DENIALS_CONTEXT_KEY)
    return value if isinstance(value, Mapping) else {}


def _write_denials(part: str, value: Any) -> None:
    from kdcube_ai_app.apps.chat.sdk.runtime.comm_ctx import update_current_bundle_call_context

    denials = dict(_read_denials())
    if value:
        denials[part] = value
    else:
        denials.pop(part, None)
    update_current_bundle_call_context({NAMED_SERVICE_DENIALS_CONTEXT_KEY: denials})


def set_denied_named_service_namespaces(namespaces: Iterable[str] | None) -> None:
    normalized = sorted(
        {_normalize_namespace_key(ns) for ns in (namespaces or ()) if _normalize_namespace_key(ns)}
    )
    _write_denials("namespaces", normalized)


def denied_named_service_namespaces() -> frozenset[str]:
    values = _read_denials().get("namespaces")
    return frozenset(str(v) for v in values) if isinstance(values, list) else frozenset()


def set_denied_named_service_entries(entries: Mapping[str, Iterable[str]] | None) -> None:
    normalized: dict[str, list[str]] = {}
    for namespace, keys in (entries or {}).items():
        ns = _normalize_namespace_key(namespace)
        clean = sorted({str(key or "").strip() for key in (keys or ()) if str(key or "").strip()})
        if ns and clean:
            normalized[ns] = clean
    _write_denials("entries", normalized)


def denied_named_service_entries(namespace: str) -> frozenset[str]:
    entries = _read_denials().get("entries")
    if not isinstance(entries, Mapping):
        return frozenset()
    values = entries.get(_normalize_namespace_key(namespace))
    return frozenset(str(v) for v in values) if isinstance(values, list) else frozenset()


# The part of that deny-set the agent's Control decides (operations or actions
# the Control excludes), as opposed to the user's own toggles. A denial's fix
# follows its source: the Control's is the administrator's, and when both deny
# the Control's wins. Set beside the deny-set in apply_user_agent_selection.
_NAMED_SERVICE_CONTROL_DENY_CV: ContextVar[Mapping[str, frozenset[str]] | None] = ContextVar(
    "kdcube_named_service_control_entry_deny", default=None
)


def set_control_denied_named_service_entries(entries: Mapping[str, Iterable[str]] | None) -> None:
    normalized: dict[str, frozenset[str]] = {}
    for namespace, keys in dict(entries or {}).items():
        ns = str(namespace or "").strip().lower().rstrip(":")
        clean = frozenset(str(key or "").strip() for key in (keys or ()) if str(key or "").strip())
        if ns and clean:
            normalized[ns] = clean
    _NAMED_SERVICE_CONTROL_DENY_CV.set(normalized or None)


def control_denied_named_service_entries(namespace: str) -> frozenset[str]:
    entries = _NAMED_SERVICE_CONTROL_DENY_CV.get() or {}
    return entries.get(str(namespace or "").strip().lower().rstrip(":")) or frozenset()


# The part of that deny-set the conversation inherited: what its starting
# value (the Agent Card defaults when it began) already left off, and the
# conversation has not changed since. Only the refusal's wording depends on it
# ("not enabled in this conversation" rather than "you have turned off"); it
# never changes what is denied. Set beside the deny-set in
# apply_user_agent_selection.
_NAMED_SERVICE_INHERITED_DENY_CV: ContextVar[Mapping[str, Any] | None] = ContextVar(
    "kdcube_named_service_inherited_deny", default=None
)


def set_inherited_named_service_denials(
    namespaces: Iterable[str] | None,
    entries: Mapping[str, Iterable[str]] | None,
) -> None:
    normalized: dict[str, frozenset[str]] = {}
    for namespace, keys in dict(entries or {}).items():
        ns = str(namespace or "").strip().lower().rstrip(":")
        clean = frozenset(str(key or "").strip() for key in (keys or ()) if str(key or "").strip())
        if ns and clean:
            normalized[ns] = clean
    names = frozenset(
        str(ns or "").strip().lower().rstrip(":") for ns in (namespaces or ()) if str(ns or "").strip()
    )
    _NAMED_SERVICE_INHERITED_DENY_CV.set(
        {"namespaces": names, "entries": normalized} if (names or normalized) else None
    )


def inherited_denied_named_service_entries(namespace: str) -> frozenset[str]:
    state = _NAMED_SERVICE_INHERITED_DENY_CV.get() or {}
    entries = state.get("entries") or {}
    return entries.get(str(namespace or "").strip().lower().rstrip(":")) or frozenset()


def inherited_named_service_namespace_denied(namespace: str) -> bool:
    state = _NAMED_SERVICE_INHERITED_DENY_CV.get() or {}
    return str(namespace or "").strip().lower().rstrip(":") in (state.get("namespaces") or frozenset())


def _get_path(data: Mapping[str, Any] | None, path: str, default: Any = None) -> Any:
    cur: Any = data
    for part in path.split("."):
        if not isinstance(cur, Mapping) or part not in cur:
            return default
        cur = cur[part]
    return cur


def _safe_key(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]+", "_", str(value or "").strip()).strip("_")


def client_config_keys(client_id: Any) -> list[str]:
    normalized = normalize_agent_id(client_id)
    keys: list[str] = []
    for key in (normalized, _safe_key(normalized)):
        if key and key not in keys:
            keys.append(key)
    for key in ("default_client", "default"):
        if key not in keys:
            keys.append(key)
    return keys


def named_services_config(bundle_props: Mapping[str, Any] | None) -> Mapping[str, Any]:
    raw = _get_path(bundle_props or {}, "named_services", {})
    return raw if isinstance(raw, Mapping) else {}


def _as_consumer_config(bundle_props: Mapping[str, Any] | None) -> Mapping[str, Any]:
    raw = _get_path(bundle_props or {}, "surfaces.as_consumer", {})
    return raw if isinstance(raw, Mapping) else {}


def _as_consumer_agents(bundle_props: Mapping[str, Any] | None) -> Mapping[str, Any]:
    raw = _get_path(_as_consumer_config(bundle_props), "agents", {})
    return raw if isinstance(raw, Mapping) else {}


def _agent_config_keys(client_id: Any) -> list[str]:
    keys: list[str] = []
    raw = str(client_id or "").strip()
    if raw:
        keys.append(raw)
    normalized = normalize_agent_id(client_id)
    if normalized and normalized not in keys:
        keys.append(normalized)
    safe = _safe_key(normalized)
    if safe and safe not in keys:
        keys.append(safe)
    if DEFAULT_AGENT_TOOLS_ID not in keys:
        keys.append(DEFAULT_AGENT_TOOLS_ID)
    if "main" not in keys:
        keys.append("main")
    if "default" not in keys:
        keys.append("default")
    return keys


def _as_consumer_agent_config(
    bundle_props: Mapping[str, Any] | None,
    *,
    client_id: Any,
) -> Mapping[str, Any]:
    agents = _as_consumer_agents(bundle_props)
    for key in _agent_config_keys(client_id):
        raw = agents.get(key)
        if isinstance(raw, Mapping):
            return raw
    return {}


def _agent_tool_connections_from_surfaces(
    bundle_props: Mapping[str, Any] | None,
    *,
    client_id: Any,
) -> list[Mapping[str, Any]]:
    raw = _as_consumer_agent_config(bundle_props, client_id=client_id).get("tools")
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, Mapping)]


def _agent_event_sources_from_surfaces(
    bundle_props: Mapping[str, Any] | None,
    *,
    client_id: Any,
) -> list[Mapping[str, Any]]:
    raw = _as_consumer_agent_config(bundle_props, client_id=client_id).get("event_sources")
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, Mapping)]


def _ui_canvas_resolvers_from_surfaces(bundle_props: Mapping[str, Any] | None) -> list[Mapping[str, Any]]:
    raw = _get_path(_as_consumer_config(bundle_props), "ui.canvas.resolvers", [])
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, Mapping)]


def _namespace_from_value(value: Any) -> str:
    return str(value or "").strip().lower().rstrip(":")


def _merge_namespace_config(
    target: dict[str, dict[str, Any]],
    namespace: str,
    raw: Mapping[str, Any] | None = None,
) -> None:
    ns = _namespace_from_value(namespace)
    if not ns:
        return
    existing = target.setdefault(ns, {})
    if isinstance(raw, Mapping):
        for key, value in raw.items():
            if key not in existing:
                existing[key] = value
    existing.setdefault("_source", "surfaces.as_consumer")


def named_service_namespaces(bundle_props: Mapping[str, Any] | None) -> Mapping[str, Any]:
    raw = _get_path(named_services_config(bundle_props), "namespaces", {})
    namespaces: dict[str, dict[str, Any]] = {
        _namespace_from_value(namespace): dict(config)
        for namespace, config in (raw.items() if isinstance(raw, Mapping) else [])
        if _namespace_from_value(namespace) and isinstance(config, Mapping)
    }
    for agent in _as_consumer_agents(bundle_props).values():
        if not isinstance(agent, Mapping):
            continue
        tools = agent.get("tools")
        if isinstance(tools, list):
            for connection in tools:
                if not isinstance(connection, Mapping):
                    continue
                if str(connection.get("kind") or "python").strip().lower() != "named_service":
                    continue
                raw_namespaces = connection.get("namespaces")
                if not isinstance(raw_namespaces, Mapping):
                    continue
                for namespace, namespace_cfg in raw_namespaces.items():
                    _merge_namespace_config(
                        namespaces,
                        str(namespace),
                        namespace_cfg if isinstance(namespace_cfg, Mapping) else {},
                    )
        event_sources = agent.get("event_sources")
        if isinstance(event_sources, list):
            for event_source in event_sources:
                if not isinstance(event_source, Mapping):
                    continue
                if str(event_source.get("kind") or "").strip().lower() != "named_service":
                    continue
                _merge_namespace_config(namespaces, str(event_source.get("namespace") or ""), event_source)
    for resolver in _ui_canvas_resolvers_from_surfaces(bundle_props):
        if str(resolver.get("kind") or "").strip().lower() != "named_service":
            continue
        _merge_namespace_config(namespaces, str(resolver.get("namespace") or ""), resolver)
    denied = denied_named_service_namespaces()
    if denied:
        namespaces = {ns: cfg for ns, cfg in namespaces.items() if ns not in denied}
    return namespaces


def named_service_namespace_config(
    bundle_props: Mapping[str, Any] | None,
    *,
    namespace: str,
) -> Mapping[str, Any]:
    namespaces = named_service_namespaces(bundle_props)
    raw = namespaces.get(str(namespace or "").strip().lower().rstrip(":"))
    return raw if isinstance(raw, Mapping) else {}


def named_service_namespace_provider_configs_from_config(namespace_cfg: Mapping[str, Any] | None) -> list[Mapping[str, Any]]:
    raw = (namespace_cfg or {}).get("providers") if isinstance(namespace_cfg, Mapping) else None
    if isinstance(raw, list):
        return [dict(item) for item in raw if isinstance(item, Mapping)]
    return []


def named_service_namespace_provider_configs(
    bundle_props: Mapping[str, Any] | None,
    *,
    namespace: str,
) -> list[Mapping[str, Any]]:
    return named_service_namespace_provider_configs_from_config(
        named_service_namespace_config(bundle_props, namespace=namespace)
    )


def _agent_tool_connection_keys(client_id: Any) -> list[str]:
    keys: list[str] = []
    raw = str(client_id or "").strip()
    if raw:
        keys.append(raw)
    if DEFAULT_AGENT_TOOLS_ID not in keys:
        keys.append(DEFAULT_AGENT_TOOLS_ID)
    return keys


def _has_as_consumer_config(bundle_props: Mapping[str, Any] | None) -> bool:
    return bool(_as_consumer_config(bundle_props))


def _policy_mode(config: Mapping[str, Any], name: str) -> str:
    policies = config.get("policies")
    if not isinstance(policies, Mapping):
        return ""
    policy = policies.get(name)
    if not isinstance(policy, Mapping):
        return ""
    return str(policy.get("mode") or "").strip().lower()


def _policy_provider_enabled(config: Mapping[str, Any], name: str) -> bool:
    return _policy_mode(config, name) == "provider"


def normalize_named_service_excluded_notes(raw: Any) -> dict[str, dict[str, str]]:
    """The `excluded` block of a consumer namespace: op → note.

    A note documents an INTENTIONAL exclusion with its declared alternative::

        namespaces:
          task:
            allowed: [...]
            excluded:
              object.get:
                reason: "Reading rides the context tools — the agent pulls refs directly."
                agent_hint: "Pull the object's ref with react.pull; ..."

    `reason` is the human sentence the Capabilities card renders on the
    excluded row; `agent_hint` is the model-facing reroute instruction the
    dispatch denial carries (fix actor `agent`). A plain string value is a
    shared reason. Empty notes drop.
    """
    out: dict[str, dict[str, str]] = {}
    if not isinstance(raw, Mapping):
        return out
    for op, note in raw.items():
        op_key = str(op or "").strip()
        if not op_key:
            continue
        if isinstance(note, Mapping):
            reason = str(note.get("reason") or "").strip()
            agent_hint = str(note.get("agent_hint") or "").strip()
        elif isinstance(note, str):
            reason, agent_hint = note.strip(), ""
        else:
            continue
        if reason or agent_hint:
            out[op_key] = {
                **({"reason": reason} if reason else {}),
                **({"agent_hint": agent_hint} if agent_hint else {}),
            }
    return out


def _namespace_tools_config_from_raw(raw: Mapping[str, Any]) -> dict[str, Any]:
    """One consumer namespace block → the per-client tools policy dict."""
    out: dict[str, Any] = {}
    allowed_operations = raw.get("allowed") or raw.get("allowed_operations") or raw.get("operations")
    if isinstance(allowed_operations, Sequence) and not isinstance(allowed_operations, (str, bytes)):
        out["allowed_operations"] = [str(item) for item in allowed_operations if str(item or "").strip()]
    if isinstance(raw.get("tool_traits"), Mapping):
        out["tool_traits"] = dict(raw.get("tool_traits") or {})
    excluded = normalize_named_service_excluded_notes(raw.get("excluded"))
    if excluded:
        out["excluded_operations"] = excluded
    return out


def _named_service_namespace_agent_tools_config(
    bundle_props: Mapping[str, Any] | None,
    *,
    namespace: str,
    client_id: Any,
) -> Mapping[str, Any]:
    namespace_key = str(namespace or "").strip().lower().rstrip(":")
    for connection in _agent_tool_connections_from_surfaces(bundle_props, client_id=client_id):
        if str(connection.get("kind") or "python").strip().lower() != "named_service":
            continue
        namespaces = connection.get("namespaces")
        if not isinstance(namespaces, Mapping):
            continue
        raw = namespaces.get(namespace_key)
        if not isinstance(raw, Mapping):
            continue
        return _namespace_tools_config_from_raw(raw)

    agents = _get_path(bundle_props or {}, "tools.agents", {})
    if not isinstance(agents, Mapping):
        return {}
    for key in _agent_tool_connection_keys(client_id):
        connections = agents.get(key)
        if not isinstance(connections, list):
            continue
        for connection in connections:
            if not isinstance(connection, Mapping):
                continue
            if str(connection.get("kind") or "python").strip().lower() != "named_service":
                continue
            namespaces = connection.get("namespaces")
            if not isinstance(namespaces, Mapping):
                continue
            raw = namespaces.get(namespace_key)
            if not isinstance(raw, Mapping):
                continue
            return _namespace_tools_config_from_raw(raw)
    return {}


def named_service_namespace_client_tools_config(
    bundle_props: Mapping[str, Any] | None,
    *,
    namespace: str,
    client_id: Any,
) -> Mapping[str, Any]:
    # The agent-tools lookup below reads connections directly (not through
    # named_service_namespaces), so the per-turn deny-set must gate here too:
    # a denied namespace exposes no tool surface for the turn.
    if _namespace_from_value(namespace) in denied_named_service_namespaces():
        return {}
    configured = _named_service_namespace_agent_tools_config(
        bundle_props,
        namespace=namespace,
        client_id=client_id,
    )
    if configured:
        return configured
    namespace_cfg = named_service_namespace_config(bundle_props, namespace=namespace)
    clients = namespace_cfg.get("clients")
    if not isinstance(clients, Mapping):
        return {}
    for key in client_config_keys(client_id):
        raw = clients.get(key)
        if isinstance(raw, Mapping) and isinstance(raw.get("tools"), Mapping):
            return raw["tools"]
    return {}


def named_service_namespace_client_resolver_config(
    bundle_props: Mapping[str, Any] | None,
    *,
    namespace: str,
    client_id: Any,
) -> Mapping[str, Any]:
    if normalize_agent_id(client_id) == "canvas":
        namespace_key = str(namespace or "").strip().lower().rstrip(":")
        for resolver in _ui_canvas_resolvers_from_surfaces(bundle_props):
            if str(resolver.get("kind") or "").strip().lower() != "named_service":
                continue
            if _namespace_from_value(resolver.get("namespace")) != namespace_key:
                continue
            if resolver.get("enabled") is False:
                return {}
            return {
                "enabled": True,
                "allowed_operations": list(
                    resolver.get("allowed")
                    or resolver.get("allowed_operations")
                    or resolver.get("operations")
                    or ()
                ),
            }

    namespace_cfg = named_service_namespace_config(bundle_props, namespace=namespace)
    clients = namespace_cfg.get("clients")
    if not isinstance(clients, Mapping):
        return {}
    for key in client_config_keys(client_id):
        raw = clients.get(key)
        if isinstance(raw, Mapping) and isinstance(raw.get("resolver"), Mapping):
            return raw["resolver"]
    return {}


def client_has_named_service_tools(
    bundle_props: Mapping[str, Any] | None,
    *,
    client_id: Any,
) -> bool:
    for namespace in named_service_namespaces(bundle_props):
        tools = named_service_namespace_client_tools_config(
            bundle_props,
            namespace=namespace,
            client_id=client_id,
        )
        if isinstance(tools, Mapping) and bool(tools):
            return True
    return False


def connected_named_service_namespaces(
    bundle_props: Mapping[str, Any] | None,
    *,
    client_id: Any,
) -> list[str]:
    """Return the base namespaces this agent is connected to (tools/events/pull).

    A namespace is connected when the agent's ``as_consumer`` config exposes a
    named-service tool surface for it, or an enabled event-source / pull policy.
    This is the exact set the ReAct namespace roster should enumerate.
    """

    all_namespaces = named_service_namespaces(bundle_props or {})
    event_namespaces = named_service_agent_event_source_namespaces(bundle_props or {}, client_id=client_id)
    pull_namespaces = named_service_agent_pull_namespaces(bundle_props or {}, client_id=client_id)
    connected: list[str] = []
    for namespace in all_namespaces:
        tool_cfg = named_service_namespace_client_tools_config(
            bundle_props or {},
            namespace=str(namespace),
            client_id=client_id,
        )
        if tool_cfg or namespace in event_namespaces or namespace in pull_namespaces:
            connected.append(str(namespace))
    return sorted(dict.fromkeys(connected))


def render_named_service_namespace_roster(
    namespaces: Sequence[str],
    intros: Mapping[str, Mapping[str, str]] | None = None,
) -> str:
    """Render the ``Named-service namespaces available to this agent`` roster.

    Each connected namespace renders its published ``intro`` (falling back to the
    provider ``label``); when neither is known the bare namespace name is shown.
    """

    intros = intros or {}
    rows: list[str] = []
    for namespace in namespaces:
        info = intros.get(str(namespace)) or {}
        blurb = str(info.get("intro") or info.get("label") or "").strip()
        rows.append(f"- `{namespace}` — {blurb}" if blurb else f"- `{namespace}`")
    if not rows:
        return ""
    return (
        "Named-service namespaces available to this agent (pass one as the `namespace` argument):\n"
        + "\n".join(rows)
    )


def compose_named_service_react_instructions(
    bundle_props: Mapping[str, Any] | None,
    *,
    client_id: Any,
    intros: Mapping[str, Mapping[str, str]] | None = None,
) -> str:
    """Build the generic named-service ReAct block for any agent.

    Returns the static ``NAMED_SERVICES_REACT_ADDITIONAL_INSTRUCTIONS`` teaching
    block followed by the per-agent namespace roster (with intros). Empty string
    when the agent has no connected named-service namespaces.
    """

    namespaces = connected_named_service_namespaces(bundle_props, client_id=client_id)
    if not namespaces:
        return ""
    from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers.instructions import NAMED_SERVICES_REACT_ADDITIONAL_INSTRUCTIONS

    roster = render_named_service_namespace_roster(namespaces, intros)
    if not roster:
        return NAMED_SERVICES_REACT_ADDITIONAL_INSTRUCTIONS
    return f"{NAMED_SERVICES_REACT_ADDITIONAL_INSTRUCTIONS}\n\n{roster}"


def named_service_agent_event_source_namespaces(
    bundle_props: Mapping[str, Any] | None,
    *,
    client_id: Any,
) -> Mapping[str, Any]:
    """Return named-service namespaces with an enabled agent event-source surface."""

    legacy = named_service_namespaces(bundle_props)
    event_sources = _agent_event_sources_from_surfaces(bundle_props, client_id=client_id)
    if not event_sources:
        return {} if _has_as_consumer_config(bundle_props) else legacy
    selected: dict[str, dict[str, Any]] = {}
    for event_source in event_sources:
        if str(event_source.get("kind") or "").strip().lower() != "named_service":
            continue
        if event_source.get("enabled") is False:
            continue
        if not _policy_provider_enabled(event_source, "block_production"):
            continue
        namespace = _namespace_from_value(event_source.get("namespace"))
        if not namespace:
            continue
        merged = dict(legacy.get(namespace) or {})
        merged.update(dict(event_source))
        selected[namespace] = merged
    return selected


def named_service_agent_pull_namespaces(
    bundle_props: Mapping[str, Any] | None,
    *,
    client_id: Any,
) -> Mapping[str, Any]:
    """Return named-service namespaces whose event-source pull policy is enabled."""

    selected: dict[str, dict[str, Any]] = {}
    event_sources = _agent_event_sources_from_surfaces(bundle_props, client_id=client_id)
    if not event_sources:
        return {} if _has_as_consumer_config(bundle_props) else named_service_namespaces(bundle_props)
    legacy = named_service_namespaces(bundle_props)
    for event_source in event_sources:
        if str(event_source.get("kind") or "").strip().lower() != "named_service":
            continue
        if event_source.get("enabled") is False:
            continue
        if not _policy_provider_enabled(event_source, "pull"):
            continue
        namespace = _namespace_from_value(event_source.get("namespace"))
        if not namespace:
            continue
        config = {**dict(legacy.get(namespace) or {}), **dict(event_source)}
        policies = config.get("policies")
        if not isinstance(policies, Mapping):
            continue
        pull = policies.get("pull")
        if not isinstance(pull, Mapping) or pull.get("mode") != "provider":
            continue
        merged = dict(config)
        merged["pull"] = dict(pull)
        selected[namespace] = merged
    return selected


def named_service_canvas_resolver_namespaces(bundle_props: Mapping[str, Any] | None) -> Mapping[str, Any]:
    """Return named-service namespaces with an enabled canvas resolver surface."""

    legacy_namespaces = named_service_namespaces(bundle_props)
    resolvers = _ui_canvas_resolvers_from_surfaces(bundle_props)
    if not resolvers:
        return {} if _has_as_consumer_config(bundle_props) else legacy_namespaces
    selected: dict[str, dict[str, Any]] = {}
    for resolver in resolvers:
        if str(resolver.get("kind") or "").strip().lower() != "named_service":
            continue
        if resolver.get("enabled") is False:
            continue
        namespace = _namespace_from_value(resolver.get("namespace"))
        if not namespace:
            continue
        merged = dict(legacy_namespaces.get(namespace) or {})
        merged.update(dict(resolver))
        clients = merged.setdefault("clients", {})
        if not isinstance(clients, dict):
            clients = {}
            merged["clients"] = clients
        canvas = clients.setdefault("canvas", {})
        if not isinstance(canvas, dict):
            canvas = {}
            clients["canvas"] = canvas
        resolver_cfg = canvas.setdefault("resolver", {})
        if not isinstance(resolver_cfg, dict):
            resolver_cfg = {}
            canvas["resolver"] = resolver_cfg
        resolver_cfg.setdefault("enabled", True)
        if resolver.get("allowed") is not None:
            resolver_cfg.setdefault("allowed_operations", list(resolver.get("allowed") or []))
        selected[namespace] = merged
    return selected


def named_service_tool_spec(alias: str = NAMED_SERVICE_TOOLS_ALIAS) -> dict[str, Any]:
    return {
        "module": NAMED_SERVICE_TOOLS_MODULE,
        "alias": alias,
        "use_sk": False,
    }


def extend_tool_specs_for_named_services(
    base_specs: Sequence[Mapping[str, Any]] | None,
    *,
    bundle_props: Mapping[str, Any] | None,
    client_id: Any,
    alias: str = NAMED_SERVICE_TOOLS_ALIAS,
) -> list[dict[str, Any]]:
    specs = [dict(spec) for spec in (base_specs or []) if isinstance(spec, Mapping)]
    if not client_has_named_service_tools(bundle_props, client_id=client_id):
        return specs
    if not any(str(spec.get("alias") or "").strip() == alias for spec in specs):
        specs.append(named_service_tool_spec(alias=alias))
    return specs


__all__ = [
    "NAMED_SERVICE_TOOLS_ALIAS",
    "NAMED_SERVICE_TOOLS_MODULE",
    "client_config_keys",
    "client_has_named_service_tools",
    "extend_tool_specs_for_named_services",
    "named_service_agent_event_source_namespaces",
    "named_service_agent_pull_namespaces",
    "named_service_canvas_resolver_namespaces",
    "named_service_namespace_client_tools_config",
    "named_service_namespace_client_resolver_config",
    "named_service_namespace_config",
    "named_service_namespace_provider_configs",
    "named_service_namespace_provider_configs_from_config",
    "named_service_namespaces",
    "named_services_config",
    "named_service_tool_spec",
]
