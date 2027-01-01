# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Elena Viter
#
# chat/sdk/runtime/mcp/mcp_tools_subsystem.py

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Protocol

from kdcube_ai_app.apps.chat.sdk.runtime.mcp.mcp_adapter import (
    MCPAdapter,
    MCPAuthHeadersProvider,
    MCPServerSpec,
    MCPToolSchema,
    PythonSDKMCPAdapter,
)
from kdcube_ai_app.infra.service_hub.cache import (
    NamespacedKVCache,
    NamespacedKVCacheConfig,
    create_namespaced_kv_cache_from_config,
    ensure_namespaced_cache,
)
from kdcube_ai_app.infra.namespaces import REDIS
from kdcube_ai_app.apps.chat.sdk.config import get_settings, get_plain, get_secret
from kdcube_ai_app.apps.utils.outgoing_addresses import cut_addresses

logger = logging.getLogger(__name__)

_TRUSTED_PROCESS_AUTH_TYPE = "trusted_process"


@dataclass
class MCPToolSpec:
    server_id: str
    alias: Optional[str] = None
    tools: Optional[List[str]] = None  # None or ["*"] means all
    # Per-tool deny-list applied AFTER the allow filter (per-user selection can
    # subtract tools from a wildcard allow without knowing the full listing).
    denied_tools: Optional[List[str]] = None


class MCPAdapterFactory(Protocol):
    def __call__(self, server: MCPServerSpec) -> MCPAdapter:
        ...


def _parse_mcp_services_config(raw: Any) -> Dict[str, Dict[str, Any]]:
    if not raw:
        return {}
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except Exception:
            logger.warning("MCP services config is not valid JSON")
            return {}
    elif isinstance(raw, dict):
        data = raw
    else:
        return {}
    if isinstance(data, dict) and "servers" in data and isinstance(data["servers"], dict):
        return data["servers"]
    if isinstance(data, dict) and "mcpServers" in data and isinstance(data["mcpServers"], dict):
        return data["mcpServers"]
    if isinstance(data, dict):
        return data
    return {}


def _normalize_mcp_specs(raw_specs: List[Dict[str, Any]]) -> List[MCPToolSpec]:
    out: List[MCPToolSpec] = []
    for spec in raw_specs or []:
        if not isinstance(spec, dict):
            continue
        mcp_block = spec.get("mcp")
        server_id = None
        alias = None
        tools = None
        if isinstance(mcp_block, dict):
            server_id = mcp_block.get("server") or mcp_block.get("server_id")
            alias = mcp_block.get("alias") or spec.get("alias")
            tools = mcp_block.get("tools")
        elif isinstance(mcp_block, str):
            server_id = mcp_block
            alias = spec.get("alias")
            tools = spec.get("tools") or spec.get("tool_ids")
        else:
            server_id = spec.get("server_id") or spec.get("mcp_server") or spec.get("server")
            alias = spec.get("alias")
            tools = spec.get("tools") or spec.get("tool_ids")
        if not server_id:
            continue
        denied_raw = None
        if isinstance(mcp_block, dict):
            denied_raw = mcp_block.get("denied_tools") or mcp_block.get("denied")
        if denied_raw is None:
            denied_raw = spec.get("denied_tools") or spec.get("denied")
        denied_tools = [str(t) for t in denied_raw] if isinstance(denied_raw, (list, tuple, set)) else None
        out.append(MCPToolSpec(server_id=str(server_id), alias=alias, tools=tools, denied_tools=denied_tools))
    return out


def _uses_trusted_process_auth(auth: Any) -> bool:
    return bool(
        isinstance(auth, dict)
        and str(auth.get("type") or "").strip().lower()
        == _TRUSTED_PROCESS_AUTH_TYPE
    )


def _said(error: BaseException, depth: int = 8) -> str:
    """The kinds and texts of an error and of those inside it, with addresses cut.

    A text can name the server's address, and that can be its key. The client
    runs in task groups, so the error that explains a fault is often inside one.
    """
    if depth and isinstance(error, BaseExceptionGroup):
        return "; ".join(_said(inner, depth - 1) for inner in error.exceptions)
    said = f"{type(error).__name__}: {cut_addresses(str(error))}"
    return f"{said} (from {_said(error.__cause__, depth - 1)})" if depth and error.__cause__ else said


class MCPToolsSubsystem:
    """
    MCP tools loader + cache manager. All MCP-specific logic lives here.
    """

    def __init__(
        self,
        *,
        bundle_id: str,
        mcp_tool_specs: List[Dict[str, Any]],
        adapter_factory: Optional[MCPAdapterFactory] = None,
        cache: Optional[Any] = None,
        services_config: Optional[Any] = None,
        env_json: Optional[str] = None,
        auth_headers_provider: Optional[MCPAuthHeadersProvider] = None,
    ):
        self.bundle_id = bundle_id or "default"
        self.adapter_factory = adapter_factory
        self._auth_headers_provider = auth_headers_provider
        self.mcp_specs = _normalize_mcp_specs(mcp_tool_specs)

        services_config = services_config if services_config is not None else (env_json or "")
        self._services_cfg = _parse_mcp_services_config(services_config)

        if cache is not None:
            try:
                settings = get_settings()
                namespace = f"{REDIS.CACHE.MCP}:{settings.TENANT}:{settings.PROJECT}:{self.bundle_id}"
                cache = ensure_namespaced_cache(
                    cache,
                    namespace=namespace,
                    tenant=settings.TENANT,
                    project=settings.PROJECT,
                    default_ttl_seconds=int(get_plain("a:platform.services.proc.tools.mcp_cache_ttl_seconds", 3600)),
                )
            except Exception:
                cache = None
        self.cache = cache or self._build_cache()

        self._tool_index: Dict[str, Dict[str, Any]] = {}
        self._alias_to_server: Dict[str, str] = {}
        for spec in self.mcp_specs:
            alias = spec.alias or f"mcp_{spec.server_id}"
            self._alias_to_server[alias] = spec.server_id

    def export_services_config(self) -> Dict[str, Any]:
        return {"mcpServers": copy.deepcopy(self._services_cfg or {})}

    def _build_cache(self) -> Optional[NamespacedKVCache]:
        try:
            settings = get_settings()
            tenant = settings.TENANT
            project = settings.PROJECT
            namespace = f"{REDIS.CACHE.MCP}:{tenant}:{project}:{self.bundle_id}"
            default_ttl = int(get_plain("a:platform.services.proc.tools.mcp_cache_ttl_seconds", 3600))
            cfg = NamespacedKVCacheConfig(
                redis_url=settings.REDIS_URL,
                namespace=namespace,
                tenant=tenant,
                project=project,
                default_ttl_seconds=default_ttl,
                decode_responses=True,
            )
            return create_namespaced_kv_cache_from_config(cfg)
        except Exception:
            return None

    def _server_spec(self, server_id: str) -> Optional[MCPServerSpec]:
        cfg = self._services_cfg.get(server_id) or {}
        if not isinstance(cfg, dict):
            return None
        transport = (cfg.get("transport") or "stdio").strip().lower()
        endpoint = cfg.get("endpoint") or cfg.get("url") or ""
        command = cfg.get("command")
        args = cfg.get("args") or []
        env = cfg.get("env") or None
        auth = cfg.get("auth") or cfg.get("credentials")
        protocol_mode = str(cfg.get("protocol_mode") or "auto").strip()
        read_timeout_raw = cfg.get("read_timeout_seconds")
        read_timeout_seconds = (
            float(read_timeout_raw)
            if read_timeout_raw is not None
            else None
        )

        if _is_interactive_auth(auth):
            return None

        trusted_process_auth = _uses_trusted_process_auth(auth)
        if trusted_process_auth and self._auth_headers_provider is None:
            logger.warning(
                "MCP server requires trusted-process authorization: %s",
                server_id,
            )
            return None

        if transport in {"stdio", "local"}:
            if not command:
                return None
        else:
            if not endpoint:
                return None

        return MCPServerSpec(
            server_id=server_id,
            display_name=str(cfg.get("name") or server_id),
            transport=transport,
            endpoint=str(endpoint or ""),
            command=str(command) if command else None,
            args=[str(x) for x in (args or [])],
            env=env if isinstance(env, dict) else None,
            auth_profile=auth if isinstance(auth, dict) else None,
            auth_headers_provider=(
                self._auth_headers_provider if trusted_process_auth else None
            ),
            protocol_mode=protocol_mode,
            read_timeout_seconds=read_timeout_seconds,
        )

    def _adapter_factory_for_server(self, server_id: str) -> Optional[MCPAdapterFactory]:
        if self.adapter_factory:
            return self.adapter_factory
        cfg = self._services_cfg.get(server_id) or {}
        if not isinstance(cfg, dict):
            return self._default_adapter_factory()
        path = cfg.get("adapter_factory") or cfg.get("adapter")
        if not path:
            return self._default_adapter_factory()
        try:
            if ":" in path:
                mod_name, attr = path.split(":", 1)
            else:
                mod_name, attr = path.rsplit(".", 1)
            mod = __import__(mod_name, fromlist=[attr])
            factory = getattr(mod, attr, None)
            if callable(factory):
                return factory
        except Exception:
            logger.exception("Failed to load MCP adapter factory: %s", path)
        return self._default_adapter_factory()

    def _default_adapter_factory(self) -> MCPAdapterFactory:
        def _factory(server: MCPServerSpec) -> MCPAdapter:
            return PythonSDKMCPAdapter(server)
        return _factory

    async def list_tools(self) -> List[MCPToolSchema]:
        if not self.mcp_specs:
            return []
        results: List[MCPToolSchema] = []
        for spec in self.mcp_specs:
            server = self._server_spec(spec.server_id)
            if not server:
                logger.warning("MCP server not configured: %s", spec.server_id)
                continue
            tools = await self._tools_for_server(server)
            if not tools:
                continue
            if spec.tools and "*" not in spec.tools:
                tools = [t for t in tools if t.id in set(spec.tools)]
            if spec.denied_tools:
                denied = set(spec.denied_tools)
                tools = [t for t in tools if t.id not in denied]
            results.extend(tools)
        return results

    async def build_tool_entries(self) -> List[Dict[str, Any]]:
        logger.info("MCP build_tool_entries: specs=%s", [s.server_id for s in self.mcp_specs])
        entries: List[Dict[str, Any]] = []
        for spec in self.mcp_specs:
            server = self._server_spec(spec.server_id)
            if not server:
                logger.warning("MCP build_tool_entries: server %s not resolved (missing config or interactive auth)", spec.server_id)
                continue
            logger.info("MCP build_tool_entries: loading tools for server=%s transport=%s", spec.server_id, server.transport)
            tools = await self._tools_for_server(server)
            logger.info("MCP build_tool_entries: server=%s returned %d tools", spec.server_id, len(tools))
            if spec.tools and "*" not in spec.tools:
                tools = [t for t in tools if t.id in set(spec.tools)]
            if spec.denied_tools:
                denied = set(spec.denied_tools)
                tools = [t for t in tools if t.id not in denied]
            alias = spec.alias or f"mcp_{spec.server_id}"
            for t in tools:
                params = _params_from_schema(t.params_schema)
                entry = _mk_mcp_entry(
                    alias=alias,
                    tool=t,
                    server_id=spec.server_id,
                    params=params,
                )
                entries.append(entry)
                self._tool_index[entry["id"]] = entry
        logger.info("MCP build_tool_entries: total %d entries: %s", len(entries), [e["id"] for e in entries])
        return entries

    async def call_tool(
        self,
        *,
        alias: str,
        tool_id: str,
        params: Dict[str, Any],
        trace_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        server_id = self._alias_to_server.get(alias)
        if not server_id:
            return {"error": f"Unknown MCP alias: {alias}"}
        server = self._server_spec(server_id)
        if not server:
            return {"error": f"MCP server not configured: {server_id}"}
        factory = self._adapter_factory_for_server(server_id)
        if not factory:
            return {"error": "No MCP adapter factory"}
        adapter = factory(server)
        try:
            return await adapter.call_tool(tool_id, params, trace_id=trace_id)
        except Exception as e:
            if server.auth_headers_provider is not None:
                logger.warning(
                    "MCP call_tool failed for trusted-process server=%s tool=%s",
                    server_id,
                    tool_id,
                )
                return {
                    "error": "MCP call_tool failed: authorized transport unavailable"
                }
            said = _said(e)
            logger.error("MCP call_tool failed for %s.%s: %s", server_id, tool_id, said)
            return {"error": f"MCP call_tool failed: {said}"}

    async def execute_tool(
        self,
        *,
        alias: str,
        tool_name: str,
        params: Dict[str, Any],
        trace_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        return await self.call_tool(alias=alias, tool_id=tool_name, params=params, trace_id=trace_id)

    async def _tools_for_server(self, server: MCPServerSpec) -> List[MCPToolSchema]:
        ttl = _ttl_for_server(self._services_cfg.get(server.server_id) or {})
        cache_key = await self._tools_cache_key(server) if ttl > 0 else ""
        cached = await self.cache.get_json(cache_key) if self.cache and cache_key else None
        if cached:
            logger.info("MCP _tools_for_server: server=%s cache hit (%d tools)", server.server_id, len(cached))
            return [MCPToolSchema(**t) for t in cached if isinstance(t, dict)]
        logger.info("MCP _tools_for_server: server=%s cache miss, calling adapter.list_tools()", server.server_id)
        factory = self._adapter_factory_for_server(server.server_id)
        if not factory:
            logger.warning("MCP _tools_for_server: no adapter factory for %s", server.server_id)
            return []
        adapter = factory(server)
        try:
            tools = await adapter.list_tools()
            logger.info("MCP _tools_for_server: server=%s list_tools returned %d tools: %s", server.server_id, len(tools), [t.id for t in tools])
        except Exception as e:
            if server.auth_headers_provider is not None:
                logger.warning(
                    "MCP list_tools failed for trusted-process server=%s",
                    server.server_id,
                )
                return []
            logger.error("MCP list_tools failed for %s: %s", server.server_id, _said(e))
            return []
        if self.cache and cache_key:
            await self.cache.set_json(cache_key, [t.__dict__ for t in tools], ttl_seconds=ttl)
            logger.info("MCP _tools_for_server: server=%s cached %d tools (ttl=%ds)", server.server_id, len(tools), ttl)
        elif ttl <= 0:
            logger.info("MCP _tools_for_server: server=%s cache disabled (ttl=%ds)", server.server_id, ttl)
        return tools

    async def _tools_cache_key(self, server: MCPServerSpec) -> str:
        """
        Cache tool catalogs by server connection plus auth fingerprint.

        Some MCP servers expose principal-scoped catalogs, so a server id alone
        is not enough. The raw token must not be stored in Redis keys or logs.
        """
        auth_headers = await _resolved_auth_headers_for_cache(server)
        auth = server.auth_profile if isinstance(server.auth_profile, dict) else {}
        key_payload = {
            "server_id": server.server_id,
            "transport": server.transport,
            "endpoint": server.endpoint,
            "command": server.command,
            "args": server.args,
            "auth_type": auth.get("type"),
            "auth_header_names": sorted(auth_headers.keys()),
            "auth_fingerprint": _json_hash(auth_headers) if auth_headers else "no-auth",
        }
        return f"{server.server_id}:tools:{_json_hash(key_payload)}"


def _ttl_for_server(cfg: Dict[str, Any]) -> int:
    ttl = cfg.get("ttl_seconds")
    if ttl is None:
        ttl = cfg.get("ttl")
    if ttl is None:
        ttl = 3600
    try:
        return int(ttl)
    except Exception:
        return 3600


def _json_hash(payload: Any, *, length: int = 24) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:length]


async def _resolved_auth_headers_for_cache(server: MCPServerSpec) -> Dict[str, str]:
    if server.auth_headers_provider is not None:
        return await PythonSDKMCPAdapter(server)._auth_headers()
    auth = server.auth_profile or {}
    if not isinstance(auth, dict):
        return {}
    auth_type = (auth.get("type") or "").strip().lower()
    if auth_type in {"oauth_gui", "oauth-gui", "interactive"}:
        return {}
    env_key = auth.get("env")
    secret_key = auth.get("secret")
    header = auth.get("header")
    token = None
    if secret_key:
        try:
            token = await get_secret(secret_key)
        except Exception:
            pass
    if not token and env_key:
        try:
            token = await get_secret(env_key)
        except Exception:
            token = os.environ.get(env_key)
    if not token:
        return {}
    if auth_type in {"bearer", "oauth"}:
        return {"Authorization": f"Bearer {token}"}
    if auth_type in {"api_key", "apikey", "key"}:
        return {str(header or "X-API-Key"): str(token)}
    if auth_type == "header" and header:
        return {str(header): str(token)}
    return {}


def _params_from_schema(schema: Dict[str, Any]) -> List[Dict[str, Any]]:
    params: List[Dict[str, Any]] = []
    if not isinstance(schema, dict):
        return params
    props = schema.get("properties") or {}
    required = set(schema.get("required") or [])
    if not isinstance(props, dict):
        return params
    for name, meta in props.items():
        if not isinstance(meta, dict):
            meta = {}
        annot = meta.get("type") or ""
        desc = meta.get("description") or ""
        if annot and desc:
            annot = f"{annot}, {desc}"
        params.append({
            "name": name,
            "annotation": annot,
            "default": None if name in required else meta.get("default"),
            "kind": "POSITIONAL_OR_KEYWORD",
            "required": bool(name in required),
        })
    return params


def _mk_mcp_entry(
    *,
    alias: str,
    tool: MCPToolSchema,
    server_id: str,
    params: List[Dict[str, Any]],
) -> Dict[str, Any]:
    args_doc = {}
    for p in params:
        type_hint = (p.get("annotation") or "any")
        if p.get("default") not in (None,):
            type_hint += f" (default={p['default']})"
        args_doc[p["name"]] = type_hint
    returns_doc = (tool.returns_schema or {}) if isinstance(tool.returns_schema, dict) else {}
    return {
        "id": f"mcp.{alias}.{tool.id}",
        "desc": tool.description or tool.name,
        "params": params,
        "import": f"mcp.{server_id}",
        "call_template": (
            f"mcp.{alias}.{tool.id}({', '.join([p['name']+'={'+p['name']+'}' for p in params])})"
            if params else f"mcp.{alias}.{tool.id}()"
        ),
        "is_async": True,
        "doc": {
            "purpose": tool.description or tool.name,
            "args": args_doc,
            "returns": returns_doc or "JSON (tool-specific)",
            "constraints": [],
            "examples": [],
        },
        "raw": {"mcp": {"server": server_id, "tool": tool.id}},
        "plugin": "mcp",
        "plugin_alias": alias,
    }


def _is_interactive_auth(auth: Any) -> bool:
    if not isinstance(auth, dict):
        return False
    auth_type = (auth.get("type") or "").strip().lower()
    return auth_type in {"oauth_gui", "oauth-gui", "interactive", "browser", "device_code"}
