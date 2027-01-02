# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Elena Viter

# chat/proc/rest/integrations/integrations.py
import asyncio
import time
import contextlib
import copy
import html
import inspect
import json
import logging
import os
import re
import traceback
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional, Dict, Any, Set, List, Tuple, Mapping
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from pydantic import BaseModel, ValidationError
from starlette.datastructures import UploadFile as StarletteUploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import ClientDisconnect

from kdcube_ai_app.infra.secrets import records as secret_records
from kdcube_ai_app.apps.utils.private_errors import (
    ERRORS_PRIVATE,
    app_errors,
    keep_server_errors_private,
    keep_stream_errors_private,
)
from kdcube_ai_app.apps.utils.request_trace import failed_answer, request_id_or_new
from kdcube_ai_app.apps.chat.emitters import build_comm_from_comm_context
from kdcube_ai_app.apps.chat.ingress.resolvers import (
    require_auth,
    auth_without_pressure,
    get_user_session_dependency,
)
from kdcube_ai_app.apps.middleware.count_after_proof import count_on_card, count_on_visitor
from kdcube_ai_app.apps.middleware.gateway import STATE_SESSION, STATE_STREAM_ID, extract_stream_id
from kdcube_ai_app.apps.middleware.request_trace import (
    STATE_RECEIVED_MONOTONIC,
    slow_request_threshold,
    timing_logger,
)
from kdcube_ai_app.auth.AuthManager import RequireRoles, RequireUser
from kdcube_ai_app.auth.role_hierarchy import roles_satisfy_any
from kdcube_ai_app.auth.sessions import RequestContext, UserSession, UserType
from kdcube_ai_app.apps.chat.sdk.config import get_settings
from kdcube_ai_app.infra.service_hub.inventory import (
    ConfigRequest,
    create_workflow_config,
    resolve_config_request_secrets,
)
from kdcube_ai_app.apps.chat.sdk.protocol import (
    ExternalEventPayload,
    ExternalEventRouting,
    ExternalEventActor,
    ExternalEventUser,
    ExternalEventRequest,
)
from kdcube_ai_app.apps.chat.sdk.runtime.comm_ctx import bind_current_request_context
from kdcube_ai_app.apps.chat.sdk.infra.auth_context import (
    AuthContext,
    PRINCIPAL_ANONYMOUS,
    bind_auth_context,
)
from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers.discovery import (
    RedisNamedServiceDiscovery,
    bind_named_service_discovery,
)
from kdcube_ai_app.apps.chat.proc.app_deployment.descriptor_controls import make_descriptor_control_publisher
from kdcube_ai_app.apps.chat.sdk.infra.descriptor_control_publisher import bind_descriptor_control_publisher
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.catalog.assembly import (
    CONNECTION_HUB_BUNDLE_ID,
)
from kdcube_ai_app.apps.chat.sdk.infra.bundle_operations import (
    BUNDLE_OPERATION_CALLER_NOT_ALLOWED,
    bind_peer_caller_bundle_id,
    peer_caller_allowed,
    service_call_context,
    service_call_session,
    BundleMCPCall,
    BundleMCPCaller,
    BundleMCPResult,
    BundleNamedServiceCall,
    BundleNamedServiceResult,
    BundleOperationCall,
    BundleOperationStreamCall,
    BundleOperationStreamResult,
    bind_bundle_mcp_caller,
    bind_bundle_tool_list_caller,
    make_local_bundle_tool_list_caller,
    bind_bundle_named_service_caller,
    bind_bundle_operation_caller,
    bind_bundle_operation_stream_caller,
    invoke_local_bundle_named_service,
    invoke_local_bundle_operation_stream,
)
from kdcube_ai_app.apps.chat.sdk.runtime.http_ops import (
    BundleBinaryResponse,
    BundleFileResponse,
    BundleStreamResponse,
    BundleUploadedFile,
)
from kdcube_ai_app.apps.chat.sdk.infra.control_plane.storage import summarize_registry_bundles
from kdcube_ai_app.infra.plugin.bundle_store import (
    load_registry,
    BundlesRegistry,
    describe_authoritative_bundle_store,
    resolve_bundle_spec_from_store,
    get_bundle_props as store_get_bundle_props,
    get_bundle_props_from_authority as store_read_bundle_props_from_authority,
    _get_bundle_props_from_authority as store_get_bundle_props_from_authority,
    patch_bundle_props as store_patch_bundle_props,
    put_bundle_props as store_put_bundle_props,
)
from kdcube_ai_app.infra.plugin.bundle_loader import (
    BundleSpec,
    APIEndpointSpec,
    BundleInterfaceManifest,
    MCPEndpointSpec,
    UIWidgetSpec,
    apply_api_overrides,
    apply_bundle_overrides,
    apply_mcp_overrides,
    apply_widget_overrides,
    bundle_default_chat,
    cache_key_for_spec,
    canonical_enabled_path,
    canonical_provider_surface_path,
    discover_bundle_interface_manifest,
    evict_bundle_scope,
    evicted_generation_not_ready,
    get_cached_manifest,
    get_workflow_instance,
    get_workflow_instance_async,
    load_bundle_manifest,
    provider_surface_auth,
    provider_surface_csrf,
    resolve_bundle_api_endpoint,
    resolve_bundle_mcp_endpoint,
)
from kdcube_ai_app.infra.plugin.app_readiness import (
    ApplicationNotReadyError,
    ApplicationReadinessSnapshot,
    application_readiness_registry,
)
from kdcube_ai_app.infra.plugin import ui_pages
from kdcube_ai_app.infra.plugin.bundle_registry import ADMIN_BUNDLE_ID
from kdcube_ai_app.apps.chat.sdk.solutions.chat import DEFAULT_CHAT_WIDGET_ALIAS
from kdcube_ai_app.apps.chat.proc.app_deployment.coordinator import (
    props_fingerprint,
    source_generation_for_spec,
)
from kdcube_ai_app.apps.chat.proc.app_deployment.delegated_catalog import (
    check_authoritative_delegated_catalog,
)
from kdcube_ai_app.apps.chat.proc.app_deployment.modes import static_widget_delivery_mode
from kdcube_ai_app.apps.chat.proc.app_deployment.properties_heal import request_properties_reprepare
from kdcube_ai_app.apps.chat.proc.app_deployment.policy import (
    enabled_section as _enabled_section,
    is_bundle_enabled,
    is_truthy_enabled as _is_truthy_enabled,
    is_widget_enabled,
    raw_static_widget_config as _raw_static_widget_config,
    static_widget_config as _static_widget_config,
    static_widget_explicitly_disabled as _static_widget_explicitly_disabled,
)
from kdcube_ai_app.apps.chat.proc.app_deployment.storage import (
    built_page_root,
    deployed_widget_target_is_file,
    load_deployment_manifest,
    read_deployed_widget_text,
    resolve_deployed_widget_target,
)
from kdcube_ai_app.apps.chat.sdk.solutions.sites import (
    ApplicationSiteCatalog,
    SITE_AUTH_PLATFORM_SESSION,
    SiteHostRefused,
    SiteRegistryError,
    application_site_catalog_runtime,
    request_site_host,
)
from kdcube_ai_app.apps.chat.sdk.application_operations import (
    api_application_operation_id,
    api_application_operation_ref,
    application_operation_ref,
    data_bus_application_operation_id,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.surface_guard import (
    DELEGATED_PROXY_MCP_AUTH_MODE,
    MANAGED_MCP_AUTH_MODE,
    authorize_delegated_application_operation_request,
    authorize_delegated_mcp_proxy_request,
    authorize_delegated_mcp_request,
    authorize_delegated_rest_request,
    delegated_mcp_runtime_projection,
    delegated_rest_runtime_projection,
    has_delegated_application_operation_card,
    mcp_auth_mode,
    rest_auth_mode,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.catalog.assembly import (
    CatalogAssemblyError,
)
from kdcube_ai_app.apps.chat.proc.rest.integrations.operation_csrf import (
    OPERATION_CSRF_HEADER,
    OPERATION_CSRF_TTL_SECONDS,
    authenticated_session_subject,
    consume_request_operation_csrf_token,
    mint_request_operation_csrf_token,
    request_uses_cookie_auth,
)
from kdcube_ai_app.apps.chat.proc.rest.integrations.browser_navigation_auth import (
    enforce_platform_session_user,
)
from kdcube_ai_app.apps.chat.proc.rest.integrations.widget_navigation_auth import (
    enforce_protected_widget_user,
)
from kdcube_ai_app.apps.chat.proc.rest.integrations.application_site_readiness import (
    application_site_wait_response,
)
from kdcube_ai_app.infra.secrets import (
    SecretsManagerError,
    SecretsManagerWriteError,
    build_user_secret_metadata_key,
    get_secrets_manager,
)
from kdcube_ai_app.infra.secrets.projections import (
    bundle_secret_inventory_key as _bundle_secrets_key,
    publish_bundle_secret_update as _publish_bundle_secrets_update,
    user_bundle_secret_inventory_key as _user_bundle_secrets_key,
)
import kdcube_ai_app.infra.namespaces as namespaces

logger = logging.getLogger("ChatProc.Integrations")

_HTML_HEAD_OPEN_RE = re.compile(r"(<head\b[^>]*>)", re.IGNORECASE)
_HTML_BODY_CLOSE_RE = re.compile(r"</body\s*>", re.IGNORECASE)

_KDCUBE_RESIZE_REPORTER_SCRIPT = (
    "<script data-kdcube-resize-reporter=\"true\">"
    "(function(){"
    "if(window.__kdcubeResizeReporterInstalled){return;}"
    "window.__kdcubeResizeReporterInstalled=true;"
    "var scheduled=false;"
    "var pendingSince=0;"
    "var stableTimer=null;"
    "var lastHeight=0,lastWidth=0,lastContentWidth=0,lastViewportWidth=0;"
    "var seq=0,lastReason='init';"
    "var stableDelay=80,maxWait=500;"
    "var minTrustedViewportWidth=280;"
    "var debugEnabled=false;"
    "try{debugEnabled=/[?&]kdcube_resize_debug=1(?:&|$)/.test(window.location.search)||(window.localStorage&&window.localStorage.getItem('kdcube.resize.debug')==='1');}catch(e){}"
    "function debug(label,payload){"
    "if(!debugEnabled||!window.console||!console.debug){return;}"
    "console.debug('[kdcube-resize]',label,payload||{});"
    "}"
    "function maxDim(name){"
    "var d=document.documentElement,b=document.body;"
    "return Math.max("
    "d?d['scroll'+name]:0,d?d['offset'+name]:0,d?d['client'+name]:0,"
    "b?b['scroll'+name]:0,b?b['offset'+name]:0,b?b['client'+name]:0"
    ");"
    "}"
    # contentHeight(): a height that can SHRINK. Measure the body box (+ its own
    # margins), NOT documentElement — documentElement.scroll/offset/clientHeight
    # are floored at the iframe viewport (scrollHeight >= clientHeight, and <html>
    # fills the frame), so once a tile grows it can never report smaller and the
    # host iframe stays oversized with an empty gap below the content. The body
    # box is content-sized (height:auto), so it tracks content down as well as up.
    # Apps that fill the frame on purpose (body{min-height:100vh}/height:100%)
    # keep a body box >= the viewport and are unaffected — they never shrink below
    # it. Width still uses maxDim (horizontal-overflow detection is unchanged).
    "function contentHeight(){"
    "var b=document.body,d=document.documentElement;"
    "if(!b){return d?Math.max(d.scrollHeight,d.offsetHeight,d.clientHeight):0;}"
    "var cs=null;try{cs=window.getComputedStyle?window.getComputedStyle(b):null;}catch(e){}"
    "var mt=cs?parseFloat(cs.marginTop)||0:0;"
    "var mb=cs?parseFloat(cs.marginBottom)||0:0;"
    "return Math.ceil(Math.max(b.offsetHeight,b.scrollHeight)+mt+mb);"
    "}"
    "function measure(){"
    "var d=document.documentElement,b=document.body;"
    "var viewportWidth=Math.max(window.innerWidth||0,d?d.clientWidth:0,b?b.clientWidth:0);"
    "var contentWidth=maxDim('Width');"
    "var height=contentHeight();"
    "var width=(contentWidth>viewportWidth+1)?contentWidth:0;"
    "return {height:height,width:width,contentWidth:contentWidth,viewportWidth:viewportWidth,trustedViewport:viewportWidth>=minTrustedViewportWidth,reason:lastReason};"
    "}"
    "function post(size){"
    "if(!window.parent||window.parent===window){debug('skip:no-parent',size);return;}"
    "var height=Math.ceil(Number(size&&size.height)||0);"
    "var width=Math.ceil(Number(size&&size.width)||0);"
    "var contentWidth=Math.ceil(Number(size&&size.contentWidth)||0);"
    "var viewportWidth=Math.ceil(Number(size&&size.viewportWidth)||0);"
    "if(size&&size.trustedViewport===false){debug('skip:untrusted-viewport',size);return;}"
    "if(height<=0){debug('skip:empty-height',size);return;}"
    "if(height===lastHeight&&width===lastWidth&&contentWidth===lastContentWidth&&viewportWidth===lastViewportWidth){debug('skip:duplicate',size);return;}"
    "lastHeight=height;lastWidth=width;lastContentWidth=contentWidth;lastViewportWidth=viewportWidth;"
    "var message={type:'kdcube-resize',height:height,width:width,contentWidth:contentWidth,viewportWidth:viewportWidth,seq:++seq,reason:String(size&&size.reason||lastReason||''),minTrustedViewportWidth:minTrustedViewportWidth};"
    "debug('post',message);"
    "window.parent.postMessage(message,'*');"
    "}"
    "function flush(){"
    "stableTimer=null;pendingSince=0;"
    "post(measure());"
    "}"
    "function report(){"
    "scheduled=false;"
    "if(!pendingSince){pendingSince=Date.now();}"
    "if(stableTimer){clearTimeout(stableTimer);}"
    "var delay=(Date.now()-pendingSince>=maxWait)?0:stableDelay;"
    "stableTimer=setTimeout(flush,delay);"
    "}"
    "function schedule(reason){"
    "if(reason){lastReason=String(reason);}"
    "if(scheduled){return;}"
    "scheduled=true;"
    "(window.requestAnimationFrame||function(fn){return setTimeout(fn,16);})(report);"
    "}"
    "window.addEventListener('load',function(){schedule('load');},{passive:true});"
    "window.addEventListener('resize',function(){schedule('window.resize');},{passive:true});"
    "document.addEventListener('DOMContentLoaded',function(){schedule('domcontentloaded');},{passive:true});"
    "window.addEventListener('message',function(event){"
    "var data=event.data||{};"
    "if(data.type!=='kdcube-resize'){return;}"
    "var frames=document.getElementsByTagName('iframe');"
    "for(var i=0;i<frames.length;i++){"
    "if(frames[i].contentWindow===event.source){"
    "var h=Number(data.height),w=Number(data.width);"
    "if(isFinite(h)&&h>0){frames[i].style.height=Math.ceil(h)+'px';}"
    "if(isFinite(w)&&w>0){frames[i].style.minWidth=Math.ceil(w)+'px';}"
    "break;"
    "}"
    "}"
    "schedule('child-message');"
    "});"
    "if(window.ResizeObserver){"
    "var ro=new ResizeObserver(function(){schedule('resize-observer');});"
    "if(document.documentElement){ro.observe(document.documentElement);}"
    "if(document.body){ro.observe(document.body);}"
    "}"
    "if(window.MutationObserver){"
    "var mo=new MutationObserver(function(){schedule('mutation-observer');});"
    "mo.observe(document.documentElement||document,{childList:true,subtree:true,attributes:true,characterData:true});"
    "}"
    "setTimeout(function(){schedule('timer:0');},0);setTimeout(function(){schedule('timer:250');},250);setTimeout(function(){schedule('timer:1000');},1000);"
    "})();"
    "</script>"
)


def _inject_kdcube_resize_reporter(content: str, *, base_href: str | None = None) -> str:
    injection_parts: List[str] = []
    if base_href:
        injection_parts.append(f"<base href=\"{html.escape(base_href, quote=True)}\">")
    if "data-kdcube-resize-reporter" not in content:
        injection_parts.append(_KDCUBE_RESIZE_REPORTER_SCRIPT)
    if not injection_parts:
        return content

    injection = "".join(injection_parts)
    if _HTML_HEAD_OPEN_RE.search(content):
        return _HTML_HEAD_OPEN_RE.sub(lambda match: f"{match.group(1)}{injection}", content, count=1)
    if _HTML_BODY_CLOSE_RE.search(content):
        return _HTML_BODY_CLOSE_RE.sub(lambda match: f"{injection}{match.group(0)}", content, count=1)
    return f"{injection}{content}"


def _inject_application_site_context(content: str, context: Mapping[str, Any]) -> str:
    payload = json.dumps(
        dict(context),
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).replace("<", "\\u003c")
    script = (
        '<script id="kdcube-site-context" type="application/json">'
        f"{payload}"
        "</script>"
    )
    if _HTML_HEAD_OPEN_RE.search(content):
        return _HTML_HEAD_OPEN_RE.sub(
            lambda match: f"{match.group(1)}{script}",
            content,
            count=1,
        )
    return f"{script}{content}"


_integrations_limit: Optional[int] = None
_integrations_semaphore = None

def is_api_enabled(props: Optional[Dict[str, Any]], spec: APIEndpointSpec) -> bool:
    """Resolve API enabled overrides.

    Canonical keys are route-aware: ``enabled.api["<route>.<alias>.<METHOD>"]``.
    The legacy ``enabled.api["<alias>.<METHOD>"]`` key remains as a fallback for
    already persisted descriptors.
    """
    sub = _enabled_section(props, "api")
    if sub is None:
        return True
    route_key = f"{spec.route}.{spec.alias}.{spec.http_method}"
    if route_key in sub:
        return _is_truthy_enabled(sub.get(route_key))
    return _is_truthy_enabled(sub.get(f"{spec.alias}.{spec.http_method}"))


def is_mcp_enabled(props: Optional[Dict[str, Any]], spec: MCPEndpointSpec) -> bool:
    """Resolve ``enabled.mcp.<alias>`` (nested)."""
    sub = _enabled_section(props, "mcp")
    if sub is None:
        return True
    return _is_truthy_enabled(sub.get(spec.alias))


def _resolve_integrations_limit() -> Optional[int]:
    # Prefer gateway config limits (component-aware).
    try:
        from kdcube_ai_app.infra.gateway.config import get_gateway_config
        cfg = get_gateway_config()
        limits_cfg = getattr(cfg, "limits", None)
        if limits_cfg and limits_cfg.max_integrations_ops_concurrency is not None:
            value = int(limits_cfg.max_integrations_ops_concurrency)
            return value if value > 0 else None
    except Exception:
        pass
    return None


def _get_integrations_semaphore():
    global _integrations_limit, _integrations_semaphore
    limit = _resolve_integrations_limit()
    if not limit:
        _integrations_limit = None
        _integrations_semaphore = None
        return None
    if _integrations_semaphore is None or _integrations_limit != limit:
        _integrations_limit = limit
        _integrations_semaphore = asyncio.Semaphore(limit)
    return _integrations_semaphore


def _get_app_redis(request: Request):
    redis = getattr(request.app.state, "redis_async", None)
    if redis is None:
        raise RuntimeError("redis_async is not initialized on app.state")
    return redis


def _get_app_pg_pool(request: Request):
    pg_pool = getattr(request.app.state, "pg_pool", None)
    if pg_pool is None:
        raise RuntimeError("pg_pool is not initialized on app.state")
    return pg_pool


def _request_stream_id(request: Request) -> Optional[str]:
    value = getattr(request.state, STATE_STREAM_ID, None)
    if isinstance(value, str):
        value = value.strip()
    if value:
        return value
    return extract_stream_id(request)


def _with_implicit_bundle_kwargs(
        extra: Optional[Dict[str, Any]],
        *,
        user_id: Optional[str],
        fingerprint: Optional[str],
) -> Dict[str, Any]:
    merged = dict(extra or {})
    if "user_id" not in merged:
        merged["user_id"] = user_id
    if "fingerprint" not in merged:
        merged["fingerprint"] = fingerprint
    return merged


def _deep_merge_bundle_props(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    out = copy.deepcopy(base or {})
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge_bundle_props(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def _effective_rest_bundle_props(
        *,
        workflow: Any,
        props: Dict[str, Any],
) -> Dict[str, Any]:
    """Merge code-owned defaults with descriptor-owned overrides.

    Direct API and MCP routes need this effective view before admission so
    policy declared by ``configuration_defaults()`` is enforced even when the
    descriptor carries no override. This helper is intentionally side-effect
    free; request hooks remain behind the authorization boundary.
    """
    defaults = copy.deepcopy(getattr(workflow, "bundle_props_defaults", None) or {})
    if not defaults:
        defaults = copy.deepcopy(getattr(workflow, "bundle_props", None) or {})

    merger = getattr(workflow, "_deep_merge_props", None)
    if callable(merger):
        return merger(defaults, props or {})
    return _deep_merge_bundle_props(defaults, props or {})


async def _apply_rest_bundle_props_to_workflow(
        *,
        workflow: Any,
        props: Dict[str, Any],
) -> Dict[str, Any]:
    """
    REST/MCP/widget calls bypass BaseEntrypoint.run(), so apply persisted
    bundle props explicitly before invoking decorated bundle methods.
    """
    merged = _effective_rest_bundle_props(workflow=workflow, props=props)

    try:
        setattr(workflow, "bundle_props", merged)
    except Exception:
        return merged

    for hook_name in ("_apply_bundle_props_overrides", "_sync_runtime_ctx_bundle_props"):
        hook = getattr(workflow, hook_name, None)
        if callable(hook):
            try:
                hook()
            except Exception:
                logger.debug("Bundle prop hook failed during REST apply: %s", hook_name, exc_info=True)
    # The public on_apply_props hook fires on every props application, this
    # non-turn surface included.
    invoke_on_apply = getattr(workflow, "_invoke_on_apply_props", None)
    if callable(invoke_on_apply):
        try:
            await invoke_on_apply()
        except Exception:
            logger.debug("on_apply_props failed during REST apply", exc_info=True)
    return getattr(workflow, "bundle_props", None) or merged


def _authoritative_bundle_props(
        *,
        tenant: str,
        project: str,
        bundle_id: str,
) -> Dict[str, Any]:
    """Read bundle props from descriptor authority, never from Redis.

    Request-time bundle interface, widget, API, and MCP serving must reflect the
    descriptor-backed bundle configuration that resolved the bundle, not a
    possibly stale Redis props cache. When no descriptor authority exists,
    callers fall back to code defaults by merging an empty props dict.
    """
    props = store_get_bundle_props_from_authority(
        tenant=tenant,
        project=project,
        bundle_id=bundle_id,
    )
    return dict(props or {})


def _clean_scope_value(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    cleaned = str(value).strip()
    return cleaned or None


def _resolve_path_scope(*, tenant: str, project: str) -> tuple[str, str]:
    settings = get_settings()
    tenant_id = _clean_scope_value(tenant)
    project_id = _clean_scope_value(project)
    if not tenant_id or not project_id:
        raise HTTPException(status_code=400, detail="Tenant/project scope is required")

    expected_tenant = _clean_scope_value(getattr(settings, "TENANT", None))
    expected_project = _clean_scope_value(getattr(settings, "PROJECT", None))
    if expected_tenant and tenant_id != expected_tenant:
        raise HTTPException(status_code=403, detail="Requested tenant is not served by this proc")
    if expected_project and project_id != expected_project:
        raise HTTPException(status_code=403, detail="Requested project is not served by this proc")
    return tenant_id, project_id


def _require_application_ready(
        *,
        tenant: str,
        project: str,
        application_id: str,
) -> ApplicationReadinessSnapshot | None:
    if application_id == ADMIN_BUNDLE_ID:
        return None
    return application_readiness_registry.require_ready(
        tenant=tenant,
        project=project,
        application_id=application_id,
    )


def _bind_route_scope_to_config_request(
        cfg_req: ConfigRequest,
        *,
        tenant: str,
        project: str,
) -> None:
    requested_tenant = _clean_scope_value(getattr(cfg_req, "tenant", None))
    requested_project = _clean_scope_value(getattr(cfg_req, "project", None))
    if requested_tenant and requested_tenant != tenant:
        raise HTTPException(status_code=400, detail="config_request.tenant must match the route tenant")
    if requested_project and requested_project != project:
        raise HTTPException(status_code=400, detail="config_request.project must match the route project")
    cfg_req.tenant = tenant
    cfg_req.project = project


def _build_rest_bundle_routing(*, request: Request, session_id: str, bundle_id: str) -> ExternalEventRouting:
    return ExternalEventRouting(
        session_id=session_id,
        bundle_id=bundle_id,
        socket_id=_request_stream_id(request),
    )


def _unpack_loaded_bundle_workflow(result: tuple[Any, ...]) -> tuple[Any, Any, str, str, Optional[ExternalEventPayload]]:
    if len(result) == 5:
        workflow, spec_resolved, tenant_id, project_id, comm_context = result
        return workflow, spec_resolved, tenant_id, project_id, comm_context
    if len(result) == 4:
        workflow, spec_resolved, tenant_id, project_id = result
        return workflow, spec_resolved, tenant_id, project_id, None
    raise ValueError(f"Unexpected _load_bundle_workflow result shape: {len(result)}")


def _resolve_bound_runtime_comm(*, workflow: Any, comm_context: Optional[ExternalEventPayload]):
    if comm_context is None:
        return None
    descriptor = getattr(type(workflow), "comm", None)
    if isinstance(descriptor, property):
        try:
            candidate = getattr(workflow, "comm")
            if candidate is not None:
                return candidate
        except Exception:
            pass
    try:
        return build_comm_from_comm_context(
            comm_context,
            event_filter=getattr(workflow, "_event_filter", None),
        )
    except Exception:
        return None


def _bind_proc_runtime_services_to_workflow(*, workflow: Any, request: Request) -> None:
    state = getattr(getattr(request, "app", None), "state", None)
    if state is None:
        state = getattr(router, "state", None)
    chat_submitter = getattr(state, "chat_submitter", None) if state is not None else None
    if chat_submitter is not None:
        try:
            setattr(workflow, "chat_submitter", chat_submitter)
        except Exception:
            logger.debug("Failed to bind chat_submitter to workflow", exc_info=True)


def _session_user_type(session: UserSession) -> str | None:
    value = str(getattr(getattr(session, "user_type", None), "value", "") or "").strip()
    return value or None


_USER_TYPE_VISIBILITY_ORDER: dict[str, int] = {
    "anonymous": 0,
    "registered": 1,
    "paid": 2,
    "privileged": 3,
}


def _user_types_visible(required_user_types: tuple[str, ...] | list[str] | None, session: UserSession) -> bool:
    user_types = tuple(
        str(user_type or "").strip().lower()
        for user_type in (required_user_types or ())
        if str(user_type or "").strip()
    )
    if not user_types:
        return True
    current = str(_session_user_type(session) or "").strip().lower()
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


def _visible_widget_specs(
        manifest: BundleInterfaceManifest,
        session: UserSession,
        props: Optional[Dict[str, Any]] = None,
) -> list[UIWidgetSpec]:
    """Return widget specs visible to ``session``, with bundle-props overrides applied."""
    out: list[UIWidgetSpec] = []
    for spec in manifest.ui_widgets:
        effective = apply_widget_overrides(spec, props or {})
        auth = provider_surface_auth(props, "widget", alias=effective.alias)
        if is_widget_enabled(props, effective) and _endpoint_visible(effective.user_types, effective.roles, session, auth):
            out.append(effective)
    return out


def _resolve_widget_spec(
        manifest: BundleInterfaceManifest,
        *,
        alias: str,
) -> UIWidgetSpec | None:
    for spec in manifest.ui_widgets:
        if spec.alias == alias:
            return spec
    return None


async def _reload_widget_manifest_after_miss(
        *,
        tenant: str,
        project: str,
        bundle_id: str,
        widget_alias: str,
        request: Request,
        session: UserSession,
        spec_resolved: Any,
        manifest: BundleInterfaceManifest,
):
    """Recover once from stale in-process bundle code/manifest state."""
    try:
        spec = BundleSpec(
            id=spec_resolved.id,
            path=spec_resolved.path,
            module=spec_resolved.module,
            singleton=bool(spec_resolved.singleton),
        )
        eviction = evict_bundle_scope(spec, drop_sys_modules=True)
        logger.warning(
            "Bundle widget lookup miss; evicted local bundle cache and retrying: "
            "tenant=%s project=%s bundle=%s widget=%s path=%s module=%s singleton=%s "
            "manifest_widgets_before=%s eviction=%s pid=%s",
            tenant,
            project,
            bundle_id,
            widget_alias,
            spec_resolved.path,
            spec_resolved.module,
            bool(spec_resolved.singleton),
            [spec.alias for spec in manifest.ui_widgets],
            eviction,
            os.getpid(),
        )
        payload = BundleSuggestionsRequest()
        workflow, retry_spec, tenant_id, project_id, comm_context = _unpack_loaded_bundle_workflow(
            await _load_bundle_workflow(
                tenant=tenant,
                project=project,
                bundle_id=bundle_id,
                payload=payload,
                request=request,
                session=session,
            )
        )
        retry_manifest = discover_bundle_interface_manifest(workflow, bundle_id=retry_spec.id)
        props = _authoritative_bundle_props(
            tenant=tenant_id,
            project=project_id,
            bundle_id=retry_spec.id,
        )
        workflow_props = await _apply_rest_bundle_props_to_workflow(workflow=workflow, props=props)
        widget_spec = _resolve_widget_spec(retry_manifest, alias=widget_alias)
        return workflow, retry_spec, tenant_id, project_id, comm_context, retry_manifest, props, workflow_props, widget_spec
    except Exception:
        logger.warning(
            "Bundle widget lookup retry failed: tenant=%s project=%s bundle=%s widget=%s pid=%s",
            tenant,
            project,
            bundle_id,
            widget_alias,
            os.getpid(),
            exc_info=True,
        )
        return None


def _visible_api_specs(
        manifest: BundleInterfaceManifest,
        session: UserSession,
        props: Optional[Dict[str, Any]] = None,
) -> list[APIEndpointSpec]:
    """Return API specs visible to ``session``, with bundle-props overrides applied."""
    out: list[APIEndpointSpec] = []
    for spec in manifest.api_endpoints:
        effective = apply_api_overrides(spec, props or {})
        auth = provider_surface_auth(
            props,
            "api",
            alias=effective.alias,
            http_method=effective.http_method,
            route=effective.route,
        )
        if is_api_enabled(props, effective) and _endpoint_visible(effective.user_types, effective.roles, session, auth):
            out.append(effective)
    return out


def _visible_mcp_specs(
        manifest: BundleInterfaceManifest,
        session: UserSession,
        props: Optional[Dict[str, Any]] = None,
) -> list[MCPEndpointSpec]:
    """Return MCP specs with bundle-props overrides applied (no visibility filtering)."""
    del session
    out: list[MCPEndpointSpec] = []
    for spec in manifest.mcp_endpoints:
        effective = apply_mcp_overrides(spec, props or {})
        if is_mcp_enabled(props, effective):
            out.append(effective)
    return out


def _user_raw_roles(session: UserSession) -> set[str]:
    """Raw (externally defined) roles: kdcube:role:* entries from session.roles."""
    return {
        r for r in (session.roles or [])
        if isinstance(r, str) and r.startswith("kdcube:role:")
    }


def _raw_roles_visible(required_roles: tuple[str, ...] | list[str] | None, session: UserSession) -> bool:
    return roles_satisfy_any(_user_raw_roles(session), required_roles)


def _policy_list(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return tuple(item.strip() for item in value.replace(",", " ").split() if item.strip())
    if isinstance(value, (list, tuple, set)):
        return tuple(str(item).strip() for item in value if str(item).strip())
    return ()


def _session_authority(session: UserSession) -> dict[str, Any]:
    authority = getattr(session, "identity_authority", None)
    return dict(authority) if isinstance(authority, Mapping) else {}


def _authority_grants(authority: Mapping[str, Any]) -> set[str]:
    grants: set[str] = set()
    grants.update(_policy_list(authority.get("grants")))
    grants.update(_policy_list(authority.get("scopes")))
    credential = authority.get("credential")
    if isinstance(credential, Mapping):
        attrs = credential.get("attrs")
        if isinstance(attrs, Mapping):
            grants.update(_policy_list(attrs.get("grants")))
            grants.update(_policy_list(attrs.get("scopes")))
            grants.update(_policy_list(attrs.get("scope")))
    return grants


def _authority_policy_visible(auth: Mapping[str, Any] | None, session: UserSession) -> bool:
    if not isinstance(auth, Mapping):
        return True
    required_authority = str(auth.get("authority_id") or auth.get("authority") or "").strip()
    required_grants = set(_policy_list(auth.get("grants") or auth.get("scopes") or auth.get("required_grants")))
    if not required_authority and not required_grants:
        return True
    authority = _session_authority(session)
    if required_authority:
        session_authority = str(
            authority.get("authority_id")
            or authority.get("issuer_authority_id")
            or authority.get("authority")
            or ""
        ).strip()
        if session_authority != required_authority:
            return False
    if required_grants and not _authority_grants(authority).issuperset(required_grants):
        return False
    return True


def _endpoint_visible(
        required_user_types: tuple[str, ...] | list[str] | None,
        required_roles: tuple[str, ...] | list[str] | None,
        session: UserSession,
        auth: Mapping[str, Any] | None = None,
) -> bool:
    return (
        _user_types_visible(required_user_types, session)
        and _raw_roles_visible(required_roles, session)
        and _authority_policy_visible(auth, session)
    )


def _bundle_allowed_for_session(
        manifest: "BundleInterfaceManifest | None",
        session: UserSession,
        props: Optional[Dict[str, Any]] = None,
) -> bool:
    """Bundle-level access check based on allowed_roles declared on @bundle_entrypoint.
    No allowed_roles (empty) means the bundle is visible to all authenticated users.
    When props are provided, provider-surface descriptor policy is applied first."""
    if manifest is None:
        return True
    effective = apply_bundle_overrides(manifest, props or {})
    return _raw_roles_visible(effective.allowed_roles, session)


router = APIRouter()
admin_router = APIRouter()
internal_router = APIRouter()

_LOCALHOST = {"127.0.0.1", "::1"}


class BundleSuggestionsRequest(BaseModel):
    conversation_id: Optional[str] = None
    bundle_id: Optional[str] = None
    config_request: Optional[ConfigRequest] = None
    data: Optional[Dict[str, Any]] = None


_BUNDLE_REQUEST_RESERVED_KEYS = {"conversation_id", "bundle_id", "config_request", "data"}


def _normalize_bundle_request_body(raw_body: Any) -> Dict[str, Any]:
    if not isinstance(raw_body, dict):
        return {}

    payload_data = dict(raw_body)
    extra = {
        key: value
        for key, value in payload_data.items()
        if key not in _BUNDLE_REQUEST_RESERVED_KEYS
    }
    if not extra:
        return payload_data

    normalized = {
        key: value
        for key, value in payload_data.items()
        if key in _BUNDLE_REQUEST_RESERVED_KEYS
    }
    existing_data = normalized.get("data")
    if existing_data is None:
        normalized["data"] = extra
        return normalized
    if isinstance(existing_data, dict):
        normalized["data"] = {**extra, **existing_data}
        return normalized
    return normalized


def _attachment_headers(*, filename: Optional[str], headers: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    out = dict(headers or {})
    if filename and "content-disposition" not in {str(key).lower(): value for key, value in out.items()}:
        out["Content-Disposition"] = f'attachment; filename="{filename}"'
    return out


def _coerce_bundle_http_response(result: Any):
    if isinstance(result, Response):
        return result
    if isinstance(result, BundleBinaryResponse):
        return Response(
            content=result.content,
            media_type=result.media_type,
            headers=_attachment_headers(filename=result.filename, headers=result.headers),
            status_code=result.status_code,
        )
    if isinstance(result, BundleFileResponse):
        return FileResponse(
            result.path,
            media_type=result.media_type,
            filename=result.filename,
            headers=_attachment_headers(filename=result.filename, headers=result.headers),
            status_code=result.status_code,
        )
    if isinstance(result, BundleStreamResponse):
        return StreamingResponse(
            result.chunks,
            media_type=result.media_type,
            headers=_attachment_headers(filename=result.filename, headers=result.headers),
            status_code=result.status_code,
        )
    return None


def _head_response_from(response: Response) -> Response:
    """Return HEAD-compatible headers/status without the GET body."""
    return Response(
        content=b"",
        status_code=response.status_code,
        headers=dict(response.headers),
        media_type=None,
        background=response.background,
    )


def _coerce_bundle_mcp_asgi_app(result: Any, *, transport: str):
    if transport == "streamable-http" and hasattr(result, "streamable_http_app"):
        app_factory = result.streamable_http_app
        # ANSWER JSON, NOT AN EVENT STREAM. Streamable-HTTP lets a server reply
        # to a plain request/response call either way, and the SDK's default is
        # an `text/event-stream` body carrying exactly one message. That stream
        # is what breaks in the field: a tunnel/CDN/HTTP2 edge in front of the
        # deployment can deliver every byte and still close the stream badly
        # (`PROTOCOL_ERROR`), and the MCP client then reports the response as
        # LOST while the server's own log shows a happy 200. Nothing here needs
        # server-initiated messages, so ask for the framing that has no stream
        # to mishandle.
        kwargs: Dict[str, Any] = {}
        if _callable_accepts_kwarg(app_factory, "stateless_http"):
            kwargs["stateless_http"] = True
        if _callable_accepts_kwarg(app_factory, "json_response"):
            kwargs["json_response"] = True
        return app_factory(**kwargs) if kwargs else app_factory()
    if callable(result):
        return result
    raise RuntimeError(
        f"Bundle MCP endpoint must return an MCPServer or ASGI app for transport={transport}"
    )


def _build_mcp_dispatch_path(*, transport: str, mcp_path: str) -> str:
    suffix = str(mcp_path or "").strip("/")
    if transport == "streamable-http":
        return "/mcp" if not suffix else f"/mcp/{suffix}"
    raise RuntimeError(f"Unsupported MCP transport: {transport}")


def _filtered_proxy_headers(headers: httpx.Headers) -> Dict[str, str]:
    blocked = {"content-length", "transfer-encoding", "connection"}
    return {k: v for k, v in headers.items() if k.lower() not in blocked}


def _mcp_jsonrpc_method(body: bytes) -> str:
    try:
        payload = json.loads(body.decode("utf-8"))
    except Exception:
        return ""
    if isinstance(payload, Mapping):
        return str(payload.get("method") or "")
    return ""


def _mcp_application_not_ready_payload(
        body: bytes,
        *,
        diagnosis: Mapping[str, Any],
) -> Dict[str, Any] | List[Dict[str, Any]] | None:
    try:
        request_payload = json.loads(body.decode("utf-8"))
    except Exception:
        return None

    def _error_for(item: Any) -> Dict[str, Any] | None:
        if not isinstance(item, Mapping) or "id" not in item:
            return None
        return {
            "jsonrpc": "2.0",
            "id": item.get("id"),
            "error": {
                "code": -32001,
                "message": "Application is not ready",
                "data": dict(diagnosis),
            },
        }

    if isinstance(request_payload, list):
        errors = [error for item in request_payload if (error := _error_for(item)) is not None]
        return errors or None
    return _error_for(request_payload)


async def _mcp_application_not_ready_response(
        request: Request,
        exc: ApplicationNotReadyError,
) -> Response:
    try:
        body = await request.body()
    except ClientDisconnect:
        # The client stopped waiting before the app was ready. Nobody is left to
        # answer: record a client disconnect (499), not a server error.
        logger.info(
            "MCP client disconnected while the application was not ready path=%s application=%s",
            request.url.path,
            exc.public_payload.get("application_id"),
        )
        return Response(status_code=499)
    protocol_payload = _mcp_application_not_ready_payload(
        body,
        diagnosis=exc.public_payload,
    )
    return JSONResponse(
        status_code=503,
        content=protocol_payload or exc.public_payload,
        headers={"Retry-After": "2"},
    )


_MCP_SAFE_ARGUMENT_KEYS = {
    "account_id",
    "action",
    "connector_app_id",
    "cursor",
    "kind",
    "limit",
    "namespace",
    "object_ref",
    "operation",
    "provider_id",
    "resource",
    "tool",
}
_MCP_SENSITIVE_ARGUMENT_FRAGMENTS = {
    "api_key",
    "apikey",
    "app_password",
    "assertion",
    "authorization",
    "client_secret",
    "code",
    "credential",
    "password",
    "refresh_token",
    "secret",
    "token",
}


def _short_log_text(value: Any, *, limit: int = 180) -> str:
    text = str(value).replace("\n", "\\n")
    if len(text) <= limit:
        return text
    return f"{text[:limit]}...<len={len(text)}>"


def _safe_mcp_argument_value(key: str, value: Any) -> Any:
    lowered = key.lower()
    if any(fragment in lowered for fragment in _MCP_SENSITIVE_ARGUMENT_FRAGMENTS):
        return "<redacted>"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _short_log_text(value)
    if isinstance(value, Mapping):
        keys = [str(k) for k in list(value.keys())[:8]]
        suffix = "" if len(value) <= 8 else f", +{len(value) - 8}"
        return f"<object keys={keys}{suffix}>"
    if isinstance(value, (list, tuple, set)):
        return f"<{type(value).__name__} len={len(value)}>"
    return f"<{type(value).__name__}>"


def _mcp_tools_call_summary(payload: Mapping[str, Any]) -> dict[str, Any]:
    params = payload.get("params")
    if not isinstance(params, Mapping):
        return {}
    tool_name = str(params.get("name") or "").strip()
    arguments = params.get("arguments")
    if not isinstance(arguments, Mapping):
        return {
            "tool_name": tool_name or "<unknown>",
            "arg_keys": [],
            "safe_args": {},
        }
    arg_keys = sorted(str(key) for key in arguments.keys())
    safe_args = {
        key: _safe_mcp_argument_value(key, arguments.get(key))
        for key in arg_keys
        if key in _MCP_SAFE_ARGUMENT_KEYS
    }
    return {
        "tool_name": tool_name or "<unknown>",
        "arg_keys": arg_keys,
        "safe_args": safe_args,
    }


def _mcp_request_summary(body: bytes) -> dict[str, Any]:
    if not body:
        return {"method": "", "body_bytes": 0}
    try:
        payload = json.loads(body.decode("utf-8"))
    except Exception:
        return {"method": "", "body_bytes": len(body), "json_parse": "failed"}
    if isinstance(payload, list):
        methods: list[str] = []
        tools: list[str] = []
        for item in payload[:12]:
            if not isinstance(item, Mapping):
                continue
            method = str(item.get("method") or "")
            if method:
                methods.append(method)
            if method == "tools/call":
                tool = _mcp_tools_call_summary(item).get("tool_name")
                if tool:
                    tools.append(str(tool))
        return {
            "method": "<batch>",
            "body_bytes": len(body),
            "batch_count": len(payload),
            "methods": methods,
            "tools": tools,
        }
    if not isinstance(payload, Mapping):
        return {"method": "", "body_bytes": len(body), "json_type": type(payload).__name__}
    method = str(payload.get("method") or "")
    summary: dict[str, Any] = {"method": method, "body_bytes": len(body)}
    if method == "tools/call":
        summary.update(_mcp_tools_call_summary(payload))
    return summary


def _log_bundle_mcp_request(
        *,
        transport: str,
        mcp_path: str,
        body: bytes,
) -> None:
    summary = _mcp_request_summary(body)
    if summary.get("method") == "tools/call":
        logger.info(
            "Bundle MCP request method=%s transport=%s path=%s body_bytes=%s tool=%s arg_keys=%s safe_args=%s",
            summary.get("method") or "<unknown>",
            transport,
            mcp_path or "/",
            summary.get("body_bytes", 0),
            summary.get("tool_name") or "<unknown>",
            summary.get("arg_keys") or [],
            summary.get("safe_args") or {},
        )
        return
    if summary.get("method") == "<batch>":
        logger.info(
            "Bundle MCP request method=<batch> transport=%s path=%s body_bytes=%s batch_count=%s methods=%s tools=%s",
            transport,
            mcp_path or "/",
            summary.get("body_bytes", 0),
            summary.get("batch_count", 0),
            summary.get("methods") or [],
            summary.get("tools") or [],
        )
        return
    if summary.get("json_parse") == "failed":
        logger.info(
            "Bundle MCP request method=<unknown> transport=%s path=%s body_bytes=%s json_parse=failed",
            transport,
            mcp_path or "/",
            summary.get("body_bytes", 0),
        )
        return
    logger.info(
        "Bundle MCP request method=%s transport=%s path=%s body_bytes=%s",
        summary.get("method") or "<unknown>",
        transport,
        mcp_path or "/",
        summary.get("body_bytes", 0),
    )


def _mcp_response_payload(response: httpx.Response) -> Mapping[str, Any] | None:
    body = response.content or b""
    if not body or len(body) > 128_000:
        return None

    try:
        payload = response.json()
        return payload if isinstance(payload, Mapping) else None
    except Exception:
        pass

    content_type = response.headers.get("content-type", "")
    if "text/event-stream" not in content_type:
        return None

    try:
        text = body.decode("utf-8", errors="replace")
    except Exception:
        return None

    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data:
            continue
        try:
            payload = json.loads(data)
        except Exception:
            continue
        if isinstance(payload, Mapping):
            return payload
    return None


def _log_bundle_mcp_response(
        *,
        method: str,
        response: httpx.Response,
) -> None:
    content_type = response.headers.get("content-type", "")
    body = response.content or b""
    if method not in {"server/discover", "initialize", "tools/list", "tools/call"}:
        logger.debug(
            "Bundle MCP response method=%s status=%s content_type=%s body_bytes=%s",
            method or "<unknown>",
            response.status_code,
            content_type,
            len(body),
        )
        return

    tool_names: list[str] = []
    result_keys: list[str] = []
    is_error = False
    payload = _mcp_response_payload(response)
    if isinstance(payload, Mapping):
        is_error = bool(payload.get("error"))
        result = payload.get("result")
        if isinstance(result, Mapping):
            result_keys = [str(key) for key in result.keys()]
            tools = result.get("tools")
            if isinstance(tools, list):
                for tool in tools:
                    if isinstance(tool, Mapping):
                        name = str(tool.get("name") or "").strip()
                        if name:
                            tool_names.append(name)
    elif body:
        logger.info(
            "Bundle MCP response method=%s status=%s content_type=%s body_bytes=%s json_parse=failed",
            method,
            response.status_code,
            content_type,
            len(body),
        )
        return

    # A healthy discovery or call says nothing a reader can act on, and
    # tools/list repeats the whole catalogue on every request: for a bundle with
    # forty tools that is a kilobyte of names per line, many times a minute. The
    # count is enough to notice a catalogue that changed shape. Names, keys and
    # the rest stay one level down, and a response carrying an error is still
    # reported in full at info, because that one is worth reading.
    if is_error:
        logger.info(
            "Bundle MCP response method=%s status=%s content_type=%s body_bytes=%s error=%s result_keys=%s tool_count=%s tool_names=%s",
            method,
            response.status_code,
            content_type,
            len(body),
            is_error,
            result_keys,
            len(tool_names),
            tool_names,
        )
        return

    logger.debug(
        "Bundle MCP response method=%s status=%s content_type=%s body_bytes=%s result_keys=%s tool_count=%s tool_names=%s",
        method,
        response.status_code,
        content_type,
        len(body),
        result_keys,
        len(tool_names),
        tool_names,
    )


async def _dispatch_bundle_mcp_request(
        *,
        request: Request,
        mcp_app: Any,
        transport: str,
        mcp_path: str,
        body: bytes | None = None,
) -> Response:
    body = await request.body() if body is None else body
    method = _mcp_jsonrpc_method(body)
    dispatch_path = _build_mcp_dispatch_path(transport=transport, mcp_path=mcp_path)
    _log_bundle_mcp_request(transport=transport, mcp_path=mcp_path, body=body)
    headers = {
        key: value
        for key, value in request.headers.items()
        if key.lower() not in {"host", "content-length", "connection"}
    }
    params = list(request.query_params.multi_items())

    async with _bundle_mcp_lifespan_context(mcp_app):
        async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=mcp_app),
                base_url="http://127.0.0.1:8000",
        ) as client:
            response = await client.request(
                request.method,
                dispatch_path,
                params=params,
                headers=headers,
                content=body,
            )

    _log_bundle_mcp_response(method=method, response=response)
    response_headers = _filtered_proxy_headers(response.headers)
    # Stateless bundle surfaces do not synthesize Mcp-Session-Id. Any header
    # emitted by an explicitly stateful ASGI app is preserved above.
    content = response.content
    collapsed = _collapse_single_message_event_stream(
        content,
        content_type=response.headers.get("content-type", ""),
        accept=request.headers.get("accept", ""),
    )
    if collapsed is not None:
        content = collapsed
        response_headers = {
            key: value
            for key, value in response_headers.items()
            if key.lower() != "content-type"
        }
        response_headers["content-type"] = "application/json"
        logger.info(
            "Bundle MCP response method=%s reframed=event-stream->json body_bytes=%s "
            "(an event stream survives fewer hops than a JSON body)",
            method or "<unknown>",
            len(content),
        )
    return Response(
        content=content,
        status_code=response.status_code,
        headers=response_headers,
    )


def _collapse_single_message_event_stream(
        body: bytes,
        *,
        content_type: str,
        accept: str,
) -> bytes | None:
    """An SSE body carrying exactly ONE message, re-framed as plain JSON.

    The dispatch above buffers the sub-app's whole response before answering,
    so nothing is streaming by the time we get here — the event framing only
    survives as a shape for every hop in front of us to get wrong. A body with
    a single `data:` message loses nothing by becoming the JSON object it
    already contains; a body with several (progress notifications, say) is
    handed on untouched, because collapsing it WOULD drop messages.

    Returns None when the body must be passed through as it stands."""
    if "text/event-stream" not in str(content_type or "").lower():
        return None
    if "application/json" not in str(accept or "").lower():
        return None  # the caller asked for the stream framing specifically
    if not body or len(body) > 4_000_000:
        return None
    try:
        text = body.decode("utf-8")
    except Exception:
        return None

    payloads: list[Any] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith(":") or not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data:
            continue
        try:
            payloads.append(json.loads(data))
        except Exception:
            return None  # not something we understand well enough to reframe
    if len(payloads) != 1:
        return None
    try:
        return json.dumps(payloads[0]).encode("utf-8")
    except Exception:
        return None


@contextlib.asynccontextmanager
async def _bundle_mcp_lifespan_context(mcp_app: Any):
    lifespan_context = getattr(getattr(mcp_app, "router", None), "lifespan_context", None)
    if not callable(lifespan_context):
        yield
        return
    async with lifespan_context(mcp_app):
        yield


def _invalid_bundle_request() -> HTTPException:
    return HTTPException(status_code=400, detail={
        "code": "invalid_bundle_request",
        "message": "Expected a valid request envelope and metadata containing JSON objects.",
    })


def _validate_bundle_request_payload(raw: Any, *, normalize: bool = False) -> BundleSuggestionsRequest:
    if not isinstance(raw, dict):
        raise _invalid_bundle_request()
    try:
        return BundleSuggestionsRequest.model_validate(
            _normalize_bundle_request_body(raw) if normalize else raw,
        )
    except ValidationError as exc:
        # Validation errors can contain arbitrary input values; keep the HTTP reply bounded.
        raise _invalid_bundle_request() from exc


async def _parse_bundle_request_payload(request: Request) -> Tuple[BundleSuggestionsRequest, List[BundleUploadedFile]]:
    method = str(getattr(request, "method", "POST") or "POST").upper()
    if method == "GET":
        return BundleSuggestionsRequest(), []

    content_type = str(request.headers.get("content-type") or "").lower()
    is_json = (
        "application/json" in content_type
        or content_type.endswith("+json")
        or "+json;" in content_type
    )
    if is_json:
        body = await request.body()
        if not body or body.isspace():
            return BundleSuggestionsRequest(), []
        try:
            raw_body = await request.json()
        except (ValueError, RecursionError) as exc:
            raise _invalid_bundle_request() from exc
        return _validate_bundle_request_payload(raw_body, normalize=True), []

    if "multipart/form-data" not in content_type:
        # Form-url-encoded OAuth/authorization callbacks, webhooks with custom
        # bodies, and other protocol adapters own their raw Request parsing.
        return BundleSuggestionsRequest(), []

    try:
        form = await request.form()
    except StarletteHTTPException as exc:
        if exc.status_code != 400:
            raise
        raise _invalid_bundle_request() from exc
    except ValueError as exc:
        raise _invalid_bundle_request() from exc
    payload_data: Dict[str, Any] = {}
    payload_raw = form.get("payload")
    if isinstance(payload_raw, str) and payload_raw.strip():
        try:
            payload_data = json.loads(payload_raw)
        except (ValueError, RecursionError) as exc:
            raise _invalid_bundle_request() from exc
    else:
        data_raw = form.get("data")
        if isinstance(data_raw, str) and data_raw.strip():
            try:
                payload_data["data"] = json.loads(data_raw)
            except (ValueError, RecursionError) as exc:
                raise _invalid_bundle_request() from exc

        conversation_id = form.get("conversation_id")
        if isinstance(conversation_id, str) and conversation_id.strip():
            payload_data["conversation_id"] = conversation_id.strip()
        bundle_id = form.get("bundle_id")
        if isinstance(bundle_id, str) and bundle_id.strip():
            payload_data["bundle_id"] = bundle_id.strip()
        config_raw = form.get("config_request")
        if isinstance(config_raw, str) and config_raw.strip():
            try:
                payload_data["config_request"] = json.loads(config_raw)
            except (ValueError, RecursionError) as exc:
                raise _invalid_bundle_request() from exc

    payload = _validate_bundle_request_payload(payload_data)
    uploaded_files: List[BundleUploadedFile] = []
    for field_name, value in form.multi_items():
        if not isinstance(value, (UploadFile, StarletteUploadFile)):
            continue
        raw = await value.read()
        uploaded_files.append(
            BundleUploadedFile(
                filename=value.filename or "file",
                content_type=value.content_type or "application/octet-stream",
                content=raw or b"",
                field_name=str(field_name or "file"),
            )
        )

    return payload, uploaded_files


class AdminBundlesUpdateRequest(BaseModel):
    op: str = "merge"  # "replace" | "merge"
    bundles: Dict[str, Dict[str, Any]]
    default_bundle_id: Optional[str] = None
    tenant: Optional[str] = None
    project: Optional[str] = None


class BundlePropsUpdateRequest(BaseModel):
    tenant: Optional[str] = None
    project: Optional[str] = None
    op: str = "replace"  # "replace" | "merge"
    props: Dict[str, Any] = {}


class BundlePropsResetRequest(BaseModel):
    tenant: Optional[str] = None
    project: Optional[str] = None


class BundleSecretsUpdateRequest(BaseModel):
    tenant: Optional[str] = None
    project: Optional[str] = None
    mode: str = "set"  # set | clear
    secrets: Dict[str, Any] = {}


class UserBundleSecretsUpdateRequest(BaseModel):
    mode: str = "set"  # set | clear
    secrets: Dict[str, Any] = {}


class BundleCleanupRequest(BaseModel):
    drop_sys_modules: bool = True
    tenant: Optional[str] = None
    project: Optional[str] = None


class BundleReloadAuthorityRequest(BaseModel):
    tenant: Optional[str] = None
    project: Optional[str] = None
    bundle_id: Optional[str] = None
    # Activation at a commit: `commit` is the ref to load, pinned in
    # the bundle's repository here; `expected_commit` is the sha the caller
    # pinned, and a different pin is refused before anything is evicted.
    commit: Optional[str] = None
    expected_commit: Optional[str] = None
    # Prepare again only the apps whose source or configuration changed; the
    # others go on serving. Without it a reload of all apps prepares every app.
    only_changed: bool = False


class BundleRemoveRequest(BaseModel):
    tenant: Optional[str] = None
    project: Optional[str] = None
    bundle_id: str


class BundleDeprovisionRequest(BaseModel):
    tenant: Optional[str] = None
    project: Optional[str] = None
    bundle_id: str
    operation_id: str
    purge_data: bool = False


class BundleStatusRequest(BaseModel):
    tenant: Optional[str] = None
    project: Optional[str] = None
    bundle_id: Optional[str] = None
    bundle_ids: Optional[List[str]] = None  # explicit ids answered in one request; never a listing


class BundleCatalogCheckRequest(BaseModel):
    tenant: Optional[str] = None
    project: Optional[str] = None


class BundlePreparationRetryRequest(BaseModel):
    tenant: Optional[str] = None
    project: Optional[str] = None


def _application_preparation_diagnostic(
        *,
        tenant: str,
        project: str,
        application_id: str,
) -> Dict[str, Any] | None:
    snapshot = application_readiness_registry.snapshot(
        tenant=tenant,
        project=project,
        application_id=application_id,
    )
    return snapshot.diagnostic_payload() if snapshot is not None else None


def _bundles_channel(fmt: str, *, tenant: str, project: str) -> str:
    return fmt.format(tenant=tenant, project=project)


def _bundle_update_origin(settings: Any) -> Dict[str, Any]:
    """Identify the process that already applied a managed bundle mutation."""
    return {
        "origin_instance_id": str(getattr(settings, "INSTANCE_ID", "") or ""),
        "origin_process_id": os.getpid(),
    }


def _bundle_props_key(*, tenant: str, project: str, bundle_id: str) -> str:
    return namespaces.CONFIG.BUNDLES.PROPS_KEY_FMT.format(
        tenant=tenant,
        project=project,
        bundle_id=bundle_id,
    )


def _flatten_secrets(prefix: str, node: Any, out: Dict[str, str]) -> None:
    """Dotted keys to values; a secret record (``_secret: v1``) is one key with its value."""
    if node is None:
        return
    if secret_records.is_record(node):
        try:
            node = secret_records.record_value(node)
        except secret_records.SecretRecordError:
            # Never a malformed record's fields as values: the request is refused, naming only the key.
            raise HTTPException(status_code=400, detail=f"{secret_records.RECORD_INVALID}: {prefix}") from None
    if isinstance(node, dict):
        for key, value in node.items():
            if key is None:
                continue
            _flatten_secrets(f"{prefix}.{key}", value, out)
        return
    if isinstance(node, list):
        for idx, value in enumerate(node):
            _flatten_secrets(f"{prefix}.{idx}", value, out)
        return
    value = str(node).strip()
    if not value:
        return
    out[prefix] = value


def _flatten_secret_keys(prefix: str, node: Any, out: Set[str]) -> None:
    """Dotted key names; a secret record is one key."""
    if node is None:
        if prefix:
            out.add(prefix)
        return
    if secret_records.is_record(node):
        out.add(prefix)
        return
    if isinstance(node, dict):
        for key, value in node.items():
            if key is None:
                continue
            _flatten_secret_keys(f"{prefix}.{key}", value, out)
        return
    if isinstance(node, list):
        for idx, value in enumerate(node):
            _flatten_secret_keys(f"{prefix}.{idx}", value, out)
        return
    out.add(prefix)


def _deep_merge_props(base: Dict[str, Any], patch: Dict[str, Any]) -> Dict[str, Any]:
    merged: Dict[str, Any] = dict(base or {})
    for key, value in (patch or {}).items():
        base_value = merged.get(key)
        if isinstance(base_value, dict) and isinstance(value, dict):
            merged[key] = _deep_merge_props(base_value, value)
        else:
            merged[key] = value
    return merged


async def _resolve_bundle_spec_from_runtime(
        *,
        request: Request,
        tenant: str,
        project: str,
        bundle_id: Optional[str],
):
    from kdcube_ai_app.infra.plugin.bundle_snapshot import BundleSnapshotError

    try:
        return await resolve_bundle_spec_from_store(
            _get_app_redis(request),
            tenant=tenant,
            project=project,
            bundle_id=bundle_id,
        )
    except BundleSnapshotError as exc:
        # A pinned app whose snapshot is not prepared refuses; it never runs the mounted folder.
        logger.warning("Pinned application source unavailable: bundle=%s code=%s reason=%s", bundle_id, exc.code, exc)
        raise HTTPException(status_code=503, detail={"code": exc.code, "message": str(exc)}) from exc


def serving_generation(readiness: Any) -> Optional[str]:
    """The version whose pages this process serves: the prepared one, or the one before it until that is prepared."""
    if readiness is None:
        return None
    return readiness.desired_generation if readiness.ready else readiness.serving_generation


def running_site_spec(catalog: Any, site: Any) -> BundleSpec:
    """The code a site's pages run. The catalog names the wanted version; its present one may still be serving."""
    from kdcube_ai_app.infra.plugin.bundle_snapshot import running_entry

    target = {
        "id": site.application_id,
        "path": site.target.path,
        "module": site.target.module,
        "singleton": site.target.singleton,
    }
    entry = running_entry(target, tenant=catalog.tenant, project=catalog.project)
    return BundleSpec(
        id=site.application_id,
        path=entry["path"],
        module=entry.get("module"),
        singleton=bool(entry.get("singleton")),
    )


async def _load_bundle_props_defaults(
        *,
        bundle_id: str,
        tenant: str,
        project: str,
        request: Request,
        session: UserSession,
        evict_before_load: bool = True,
        run_lifecycle_hooks: bool = True,
        resolved_spec: Optional[BundleSpec] = None,
) -> Dict[str, Any]:
    spec_resolved = resolved_spec
    if spec_resolved is None:
        spec_resolved = await _resolve_bundle_spec_from_runtime(
            request=request,
            tenant=tenant,
            project=project,
            bundle_id=bundle_id,
        )
    if not spec_resolved:
        raise HTTPException(status_code=404, detail=f"Bundle {bundle_id} not found")

    try:
        wf_config = create_workflow_config(ConfigRequest())
    except Exception:
        wf_config = create_workflow_config(ConfigRequest.model_validate({"project": project}))

    spec = BundleSpec(
        id=spec_resolved.id,
        path=spec_resolved.path,
        module=spec_resolved.module,
        singleton=bool(spec_resolved.singleton),
    )
    if evict_before_load:
        # Reload bundle code for explicit "code defaults" reads/resets. Static
        # UI warmups pass evict_before_load=False so concurrent iframe/widget
        # requests do not cancel an in-flight on_bundle_load build.
        try:
            evict_bundle_scope(spec)
        except Exception:
            pass
    routing = _build_rest_bundle_routing(
        request=request,
        session_id=session.session_id,
        bundle_id=spec_resolved.id,
    )
    comm_context = ExternalEventPayload(
        request=ExternalEventRequest(request_id=request_id_or_new()),
        routing=routing,
        actor=ExternalEventActor(
            tenant_id=tenant,
            project_id=project,
        ),
        user=ExternalEventUser(
            user_type=session.user_type.value,
            user_id=session.user_id,
            username=session.username,
            email=session.email,
            fingerprint=session.fingerprint,
            roles=session.roles,
            permissions=session.permissions,
            timezone=session.request_context.user_timezone,
            utc_offset_min=session.request_context.user_utc_offset_min,
            identity_authority=dict(getattr(session, "identity_authority", None) or {}),
        ),
    )

    wf_config.ai_bundle_spec = spec_resolved
    redis = _get_app_redis(request)
    pg_pool = _get_app_pg_pool(request)
    if run_lifecycle_hooks:
        workflow, _mod = await get_workflow_instance_async(
            spec, wf_config, comm_context=comm_context, redis=redis, pg_pool=pg_pool,
        )
    else:
        workflow, _mod = get_workflow_instance(
            spec, wf_config, comm_context=comm_context, redis=redis, pg_pool=pg_pool,
        )
    defaults = getattr(workflow, "bundle_props_defaults", None) or {}
    defaults = dict(defaults)
    try:
        cfg = getattr(workflow, "configuration", None) or {}
        version = cfg.get("bundle_version")
        if not version:
            version = getattr(getattr(workflow, "config", None), "ai_bundle_spec", None)
            version = getattr(version, "version", None)
        if version:
            defaults["bundle_version"] = str(version)
    except Exception:
        pass
    try:
        if getattr(spec_resolved, "git_commit", None):
            defaults["git_commit"] = str(spec_resolved.git_commit)
        if getattr(spec_resolved, "ref", None):
            defaults["ref"] = str(spec_resolved.ref)
        if getattr(spec_resolved, "repo", None):
            defaults["repo"] = str(spec_resolved.repo)
    except Exception:
        pass
    return defaults


def _bundle_defaults_error_payload(bundle_id: str, exc: Exception) -> Dict[str, Any]:
    message = str(exc).strip() or exc.__class__.__name__
    return {
        "code": exc.__class__.__name__,
        "message": message,
        "where": "_load_bundle_props_defaults",
        "bundle_id": bundle_id,
        "managed": True,
    }


async def _get_bundle_manifest(
        *,
        bundle_id: str,
        tenant: str,
        project: str,
        request: Request,
        session: UserSession,
) -> Optional[BundleInterfaceManifest]:
    """
    Return BundleInterfaceManifest for bundle_id.
    Reads from _manifest_cache when available (populated by get_workflow_instance).
    Falls back to loading the bundle on-demand when the cache is cold.
    """
    spec_resolved = await _resolve_bundle_spec_from_runtime(
        request=request,
        tenant=tenant,
        project=project,
        bundle_id=bundle_id,
    )
    if not spec_resolved:
        return None
    spec = BundleSpec(
        id=spec_resolved.id,
        path=spec_resolved.path,
        module=spec_resolved.module,
        singleton=bool(spec_resolved.singleton),
    )
    cached = get_cached_manifest(spec)
    if cached is not None:
        return cached
    # Fallback: load module and discover class without instantiation.
    try:
        return load_bundle_manifest(spec, bundle_id=spec_resolved.id)
    except Exception:
        logger.warning("[bundle_manifest] Failed to load manifest for %s", bundle_id, exc_info=True)
        return None


def _api_spec_descriptor(
    spec: APIEndpointSpec,
    props: Optional[Dict[str, Any]],
    *,
    bundle_id: str,
) -> Dict[str, Any]:
    effective = apply_api_overrides(spec, props or {})
    operation_id, _ = api_application_operation_id(
        alias=spec.alias,
        method=spec.http_method,
        route=spec.route,
        operation_id=spec.operation_id,
    )
    csrf_override = provider_surface_csrf(
        props,
        alias=spec.alias,
        http_method=spec.http_method,
        route=spec.route,
    )
    auth = provider_surface_auth(
        props,
        "api",
        alias=spec.alias,
        http_method=spec.http_method,
        route=spec.route,
    ) or {}
    policy_path = canonical_provider_surface_path(
        "api",
        alias=spec.alias,
        http_method=spec.http_method,
        route=spec.route,
    )
    return {
        "alias": spec.alias,
        "operation_id": operation_id,
        "operation_ref": application_operation_ref(
            application_id=bundle_id,
            operation_id=operation_id,
        ),
        "operation_id_explicit": bool(spec.operation_id_explicit),
        "http_method": spec.http_method,
        "route": spec.route,
        "user_types": list(effective.user_types),
        "user_types_default": list(spec.user_types),
        "user_types_path": f"{policy_path}.visibility.user_types",
        "user_types_overridden": tuple(effective.user_types) != tuple(spec.user_types),
        "roles": list(effective.roles),
        "roles_default": list(spec.roles),
        "roles_path": f"{policy_path}.visibility.roles",
        "roles_overridden": tuple(effective.roles) != tuple(spec.roles),
        "csrf": bool(effective.csrf),
        "csrf_default": bool(spec.csrf),
        "csrf_path": f"{policy_path}.csrf",
        "csrf_overridden": csrf_override is not None,
        "auth": auth,
        "auth_path": f"{policy_path}.auth",
        "authority_id": str(auth.get("authority_id") or auth.get("authority") or ""),
        "grants": list(_policy_list(auth.get("grants") or auth.get("scopes") or auth.get("required_grants"))),
        "enabled_path": canonical_enabled_path(
            "api",
            alias=spec.alias,
            http_method=spec.http_method,
            route=spec.route,
        ),
    }


def _widget_spec_descriptor(spec: UIWidgetSpec, props: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    effective = apply_widget_overrides(spec, props or {})
    auth = provider_surface_auth(props, "widget", alias=spec.alias) or {}
    policy_path = canonical_provider_surface_path("widget", alias=spec.alias)
    return {
        "alias": spec.alias,
        "icon": spec.icon,
        "user_types": list(effective.user_types),
        "user_types_default": list(spec.user_types),
        "user_types_path": f"{policy_path}.visibility.user_types",
        "user_types_overridden": tuple(effective.user_types) != tuple(spec.user_types),
        "roles": list(effective.roles),
        "roles_default": list(spec.roles),
        "roles_path": f"{policy_path}.visibility.roles",
        "roles_overridden": tuple(effective.roles) != tuple(spec.roles),
        "auth": auth,
        "auth_path": f"{policy_path}.auth",
        "authority_id": str(auth.get("authority_id") or auth.get("authority") or ""),
        "grants": list(_policy_list(auth.get("grants") or auth.get("scopes") or auth.get("required_grants"))),
        "enabled_path": canonical_enabled_path("widget", alias=spec.alias),
    }


def _mcp_spec_descriptor(spec: MCPEndpointSpec, props: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    effective = apply_mcp_overrides(spec, props or {})
    policy_path = canonical_provider_surface_path("mcp", alias=spec.alias)
    auth = effective.auth if isinstance(effective.auth, Mapping) else {}
    return {
        "alias": spec.alias,
        "route": spec.route,
        "transport": effective.transport,
        "transport_default": spec.transport,
        "transport_config": spec.transport_config,
        "transport_overridden": effective.transport != spec.transport,
        "auth": effective.auth,
        "auth_default": spec.auth,
        "auth_path": f"{policy_path}.auth",
        "authority_id": str(auth.get("authority_id") or auth.get("authority") or ""),
        "grants": list(_policy_list(auth.get("grants") or auth.get("scopes") or auth.get("required_grants"))),
        "auth_mode": mcp_auth_mode(effective.auth),
        "auth_overridden": effective.auth != spec.auth,
        "enabled_path": canonical_enabled_path("mcp", alias=spec.alias),
    }


def _cron_spec_descriptor(spec, props: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Serialise a CronJobSpec, computing effective cron_expression / timezone
    after expr_config / tz_config overrides applied against bundle props."""
    from kdcube_ai_app.apps.chat.sdk.runtime.bundle_scheduler import (
        resolve_effective_cron,
        resolve_effective_timezone,
    )
    effective_cron = resolve_effective_cron(
        cron_expression=spec.cron_expression,
        expr_config=spec.expr_config,
        props=props or {},
    )
    effective_tz = resolve_effective_timezone(
        timezone_name=spec.timezone,
        tz_config=spec.tz_config,
        props=props or {},
    )
    default_tz = (str(spec.timezone).strip() if spec.timezone else "UTC") or "UTC"
    return {
        "method_name": spec.method_name,
        "alias": spec.alias,
        "cron_expression": effective_cron,
        "cron_expression_default": spec.cron_expression,
        "expr_config": spec.expr_config,
        "cron_expression_overridden": (
            spec.expr_config is not None and effective_cron != spec.cron_expression
        ),
        "timezone": effective_tz,
        "timezone_default": default_tz,
        "tz_config": spec.tz_config,
        "timezone_overridden": (
            spec.tz_config is not None and effective_tz != default_tz
        ),
        "span": spec.span,
        "enabled_path": canonical_enabled_path("cron", alias=spec.alias),
    }


def _authority_provider_spec_descriptor(spec) -> Dict[str, Any]:
    return {
        "method_name": spec.method_name,
        "authority_id": spec.authority_id,
        "authenticator_id": spec.authenticator_id,
        "credential_kinds": list(spec.credential_kinds),
        "audiences": list(spec.audiences),
        "label": spec.label,
        "transports": list(spec.transports),
    }


def _manifest_to_descriptor(
        manifest: BundleInterfaceManifest,
        props: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Serialise a full (unfiltered) manifest to a plain dict.

    When ``props`` is provided, effective values reflect descriptor-owned
    provider-surface policy; otherwise effective == decorator defaults.
    """
    effective = apply_bundle_overrides(manifest, props or {})
    return {
        "enabled_path": canonical_enabled_path("bundle"),
        "allowed_roles": list(effective.allowed_roles),
        "allowed_roles_default": list(manifest.allowed_roles),
        "allowed_roles_path": f"{canonical_provider_surface_path('bundle')}.visibility.allowed_roles",
        "allowed_roles_overridden": tuple(effective.allowed_roles) != tuple(manifest.allowed_roles),
        "apis": [
            _api_spec_descriptor(s, props, bundle_id=manifest.bundle_id)
            for s in manifest.api_endpoints
        ],
        "mcp_endpoints": [_mcp_spec_descriptor(s, props) for s in manifest.mcp_endpoints],
        "widgets": [_widget_spec_descriptor(s, props) for s in manifest.ui_widgets],
        "on_message": manifest.on_message.method_name if manifest.on_message else None,
        "default_chat": bool(effective.default_chat),
        "on_job": manifest.on_job.method_name if manifest.on_job else None,
        "scheduled_jobs": [_cron_spec_descriptor(s, props=props) for s in manifest.scheduled_jobs],
        "data_bus_handlers": [
            {
                "method_name": spec.method_name,
                "subject": spec.subject,
                "operation_id": data_bus_application_operation_id(
                    subject=spec.subject,
                    operation_id=spec.operation_id,
                )[0],
                "operation_ref": application_operation_ref(
                    application_id=manifest.bundle_id,
                    operation_id=data_bus_application_operation_id(
                        subject=spec.subject,
                        operation_id=spec.operation_id,
                    )[0],
                ),
                "operation_id_explicit": bool(spec.operation_id_explicit),
                "partition_by": spec.partition_by,
                "ordering": spec.ordering,
                "idempotency": spec.idempotency,
                "user_types": list(spec.user_types),
                "roles": list(spec.roles),
            }
            for spec in manifest.data_bus_handlers
        ],
        "authority_providers": [
            _authority_provider_spec_descriptor(spec)
            for spec in manifest.authority_providers
        ],
    }


def _manifest_to_descriptor_filtered(
        manifest: BundleInterfaceManifest,
        session: UserSession,
        props: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Serialise a manifest filtered to the endpoint visibility rules for session.

    Visibility is checked against the **effective** user_types/roles (after
    bundle-props overrides have been applied).
    """
    effective_manifest = apply_bundle_overrides(manifest, props or {})
    visible_api_descriptors: list[Dict[str, Any]] = []
    for spec in manifest.api_endpoints:
        effective = apply_api_overrides(spec, props or {})
        auth = provider_surface_auth(
            props,
            "api",
            alias=effective.alias,
            http_method=effective.http_method,
            route=effective.route,
        )
        if is_api_enabled(props, effective) and _endpoint_visible(effective.user_types, effective.roles, session, auth):
            visible_api_descriptors.append(
                _api_spec_descriptor(spec, props, bundle_id=manifest.bundle_id)
            )

    visible_widget_descriptors: list[Dict[str, Any]] = []
    for spec in manifest.ui_widgets:
        effective = apply_widget_overrides(spec, props or {})
        auth = provider_surface_auth(props, "widget", alias=effective.alias)
        if is_widget_enabled(props, effective) and _endpoint_visible(effective.user_types, effective.roles, session, auth):
            visible_widget_descriptors.append(_widget_spec_descriptor(spec, props))

    return {
        "enabled_path": canonical_enabled_path("bundle"),
        "allowed_roles": list(effective_manifest.allowed_roles),
        "apis": visible_api_descriptors,
        "mcp_endpoints": [
            _mcp_spec_descriptor(s, props)
            for s in manifest.mcp_endpoints
            if is_mcp_enabled(props, apply_mcp_overrides(s, props or {}))
        ],
        "widgets": visible_widget_descriptors,
        "on_message": manifest.on_message.method_name if manifest.on_message else None,
        "default_chat": bool(effective_manifest.default_chat),
        "on_job": manifest.on_job.method_name if manifest.on_job else None,
        "scheduled_jobs": [_cron_spec_descriptor(s, props=props) for s in manifest.scheduled_jobs],
        "data_bus_handlers": [
            {
                "method_name": spec.method_name,
                "subject": spec.subject,
                "partition_by": spec.partition_by,
                "ordering": spec.ordering,
                "idempotency": spec.idempotency,
                "user_types": list(spec.user_types),
                "roles": list(spec.roles),
            }
            for spec in manifest.data_bus_handlers
            if _endpoint_visible(spec.user_types, spec.roles, session)
        ],
        "authority_providers": [
            _authority_provider_spec_descriptor(spec)
            for spec in manifest.authority_providers
        ],
    }


@admin_router.get("/admin/integrations/bundles")
async def get_available_bundles(
        request: Request,
        tenant: Optional[str] = None,
        project: Optional[str] = None,
        session: UserSession = Depends(require_auth(RequireUser())),
):
    """Returns configured bundles for selection in the UI."""
    settings = get_settings()
    tenant_id = tenant or settings.TENANT
    project_id = project or settings.PROJECT
    try:
        redis = _get_app_redis(request)
        reg = await load_registry(redis, tenant_id, project_id)
    except Exception:
        raise HTTPException(status_code=503, detail="Failed to load bundles registry for tenant/project")

    bundles_out = {}
    for bid, entry in reg.bundles.items():
        manifest = await _get_bundle_manifest(
            bundle_id=bid,
            tenant=tenant_id,
            project=project_id,
            request=request,
            session=session,
        )
        descriptor: Dict[str, Any] = {
            "id": bid,
            "name": entry.name,
            "description": entry.description,
            "path": entry.path,
            "module": entry.module,
            "singleton": bool(entry.singleton),
            "version": getattr(entry, "version", None),
            "repo": getattr(entry, "repo", None),
            "ref": getattr(entry, "ref", None),
            "subdir": getattr(entry, "subdir", None),
            "git_commit": getattr(entry, "git_commit", None),
        }
        if manifest is not None:
            props = _authoritative_bundle_props(tenant=tenant_id, project=project_id, bundle_id=bid)
            descriptor.update(_manifest_to_descriptor(manifest, props=props))
        bundles_out[bid] = descriptor

    return {
        "tenant": tenant_id,
        "project": project_id,
        "available_bundles": bundles_out,
        "default_bundle_id": reg.default_bundle_id,
        "authority": describe_authoritative_bundle_store(tenant_id, project_id),
    }


@admin_router.get("/admin/integrations/bundles/storage-registry")
async def get_bundle_storage_registry(
        request: Request,
        tenant: Optional[str] = None,
        project: Optional[str] = None,
        session: UserSession = Depends(auth_without_pressure()),
):
    """Return active bundle registry fields used by storage operations."""
    del session
    settings = get_settings()
    tenant_id = tenant or settings.TENANT
    project_id = project or settings.PROJECT
    try:
        redis = _get_app_redis(request)
        reg = await load_registry(redis, tenant_id, project_id)
    except Exception:
        raise HTTPException(status_code=503, detail="Failed to load bundles registry for tenant/project")
    summary = summarize_registry_bundles(reg.bundles, default_bundle_id=reg.default_bundle_id)
    return {
        "tenant": tenant_id,
        "project": project_id,
        **summary,
        "authority": describe_authoritative_bundle_store(tenant_id, project_id),
    }


@router.get("/bundles")
async def get_bundles(
        request: Request,
        tenant: Optional[str] = None,
        project: Optional[str] = None,
        session: UserSession = Depends(require_auth(RequireUser())),
):
    """
    Non-admin bundle listing for registered users.
    Returns bundle descriptors with apis/widgets/on_message/on_job filtered by the
    caller's roles. Origin fields (path, module, repo, ref, subdir, git_commit)
    are omitted.
    """
    settings = get_settings()
    tenant_id = tenant or settings.TENANT
    project_id = project or settings.PROJECT
    try:
        redis = _get_app_redis(request)
        reg = await load_registry(redis, tenant_id, project_id)
    except Exception:
        raise HTTPException(status_code=503, detail="Failed to load bundles registry for tenant/project")

    bundles_out = {}
    for bid, entry in reg.bundles.items():
        manifest = await _get_bundle_manifest(
            bundle_id=bid,
            tenant=tenant_id,
            project=project_id,
            request=request,
            session=session,
        )
        props: Optional[Dict[str, Any]] = None
        if manifest is not None:
            props = _authoritative_bundle_props(tenant=tenant_id, project=project_id, bundle_id=bid)
            if not is_bundle_enabled(props):
                continue
        if not _bundle_allowed_for_session(manifest, session, props=props):
            continue
        descriptor: Dict[str, Any] = {
            "id": bid,
            "name": entry.name,
            "description": entry.description,
            "singleton": bool(entry.singleton),
            "version": getattr(entry, "version", None),
        }
        if manifest is not None:
            descriptor.update(_manifest_to_descriptor_filtered(manifest, session, props=props))
        bundles_out[bid] = descriptor

    return {
        "tenant": tenant_id,
        "project": project_id,
        "available_bundles": bundles_out,
        "default_bundle_id": reg.default_bundle_id,
    }


@admin_router.get("/admin/integrations/bundles/{bundle_id}/props")
async def get_bundle_props(
        bundle_id: str,
        request: Request,
        tenant: Optional[str] = None,
        project: Optional[str] = None,
        session: UserSession = Depends(auth_without_pressure()),
):
    settings = get_settings()
    tenant_id = tenant or settings.TENANT
    project_id = project or settings.PROJECT

    redis = _get_app_redis(request)
    props = await store_get_bundle_props(
        redis,
        tenant=tenant_id,
        project=project_id,
        bundle_id=bundle_id,
    )

    defaults_error: Optional[Dict[str, Any]] = None
    try:
        defaults = await _load_bundle_props_defaults(
            bundle_id=bundle_id,
            tenant=tenant_id,
            project=project_id,
            request=request,
            session=session,
            evict_before_load=False,
            run_lifecycle_hooks=False,
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning(
            "[bundle_props] Failed to load code defaults for bundle=%s tenant=%s project=%s",
            bundle_id,
            tenant_id,
            project_id,
            exc_info=True,
        )
        defaults = {}
        defaults_error = _bundle_defaults_error_payload(bundle_id, exc)
    if isinstance(defaults, dict) and "bundle_version" in defaults:
        props = dict(props)
        props["bundle_version"] = defaults.get("bundle_version")

    response = {
        "bundle_id": bundle_id,
        "tenant": tenant_id,
        "project": project_id,
        "props": props,
        "defaults": defaults,
    }
    if defaults_error:
        response["defaults_error"] = defaults_error
    return response


@admin_router.post("/admin/integrations/bundles/{bundle_id}/props", status_code=200)
async def set_bundle_props(
        bundle_id: str,
        payload: BundlePropsUpdateRequest,
        request: Request,
        session: UserSession = Depends(auth_without_pressure([
            RequireUser(),
            RequireRoles("kdcube:role:super-admin"),
        ])),
):
    settings = get_settings()
    tenant_id = payload.tenant or settings.TENANT
    project_id = payload.project or settings.PROJECT
    redis = _get_app_redis(request)
    props = dict(payload.props or {})
    props.pop("bundle_version", None)

    try:
        if payload.op == "merge":
            await store_patch_bundle_props(
                redis,
                tenant=tenant_id,
                project=project_id,
                bundle_id=bundle_id,
                props_patch=props,
                actor=session.username or session.user_id or "unknown",
                source="admin",
            )
        elif payload.op != "replace":
            raise HTTPException(status_code=400, detail="Invalid op; use 'replace' or 'merge'")
        else:
            await store_put_bundle_props(
                redis,
                tenant=tenant_id,
                project=project_id,
                bundle_id=bundle_id,
                props=props,
                actor=session.username or session.user_id or "unknown",
                source="admin",
            )
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve)) from ve
    except HTTPException:
        raise

    await _reconcile_local_application_lifecycle(
        request,
        tenant=tenant_id,
        project=project_id,
        force={bundle_id},
    )
    return {"status": "ok", "bundle_id": bundle_id, "tenant": tenant_id, "project": project_id}


@admin_router.post("/admin/integrations/bundles/{bundle_id}/props/reset-code", status_code=200)
async def reset_bundle_props_from_code(
        bundle_id: str,
        payload: BundlePropsResetRequest,
        request: Request,
        session: UserSession = Depends(auth_without_pressure()),
):
    settings = get_settings()
    tenant_id = payload.tenant or settings.TENANT
    project_id = payload.project or settings.PROJECT

    try:
        defaults = await _load_bundle_props_defaults(
            bundle_id=bundle_id,
            tenant=tenant_id,
            project=project_id,
            request=request,
            session=session,
            run_lifecycle_hooks=False,
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning(
            "[bundle_props] Reset from code failed while loading defaults for bundle=%s tenant=%s project=%s",
            bundle_id,
            tenant_id,
            project_id,
            exc_info=True,
        )
        raise HTTPException(
            status_code=422,
            detail={
                "message": "Failed to load bundle code defaults; persisted props were not changed.",
                "error": _bundle_defaults_error_payload(bundle_id, exc),
            },
        ) from exc

    redis = _get_app_redis(request)
    try:
        await store_put_bundle_props(
            redis,
            tenant=tenant_id,
            project=project_id,
            bundle_id=bundle_id,
            props=defaults,
            actor=session.username or session.user_id or "unknown",
            source="admin.reset-code",
        )
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve)) from ve

    await _reconcile_local_application_lifecycle(
        request,
        tenant=tenant_id,
        project=project_id,
        force={bundle_id},
    )
    return {"status": "ok", "bundle_id": bundle_id, "tenant": tenant_id, "project": project_id, "source": "code"}


@admin_router.post("/admin/integrations/bundles/{bundle_id}/secrets", status_code=200)
async def set_bundle_secrets(
        bundle_id: str,
        payload: BundleSecretsUpdateRequest,
        request: Request,
        session: UserSession = Depends(auth_without_pressure()),
):
    settings = get_settings()
    try:
        secrets_manager = get_secrets_manager(settings)
    except SecretsManagerError as exc:
        logger.error(
            "Bundle secrets provider initialization failed error_type=%s",
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=503,
            detail="Secrets provider is unavailable",
        ) from None
    if not secrets_manager.can_write():
        raise HTTPException(status_code=503, detail="Secrets provider is not configured for writes")

    tenant_id = payload.tenant or settings.TENANT
    project_id = payload.project or settings.PROJECT
    redis = _get_app_redis(request)

    mode = (payload.mode or "set").strip().lower()
    if mode not in {"set", "clear"}:
        raise HTTPException(status_code=400, detail="Invalid mode; use set or clear")

    flat: Dict[str, str] = {}
    keys: Set[str] = set()
    if mode == "set":
        _flatten_secrets(f"bundles.{bundle_id}.secrets", payload.secrets or {}, flat)
        keys = set(flat.keys())
    else:
        _flatten_secret_keys(f"bundles.{bundle_id}.secrets", payload.secrets or {}, keys)
        for key in keys:
            flat[key] = ""
    if not flat:
        return {"status": "ok", "bundle_id": bundle_id, "count": 0, "mode": mode}

    try:
        if mode == "set":
            await secrets_manager.set_many(flat)
        else:
            await secrets_manager.delete_many(keys)
    except SecretsManagerWriteError as exc:
        logger.error(
            "Bundle secrets mutation failed error_type=%s",
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=502,
            detail="Failed to store secrets",
        ) from None

    secrets_key = _bundle_secrets_key(tenant=tenant_id, project=project_id, bundle_id=bundle_id)
    metadata_key = f"bundles.{bundle_id}.secrets.__keys"
    stored_keys: Set[str] = set()
    inventory_state = "current"
    try:
        stored_keys = set(await secrets_manager.list_secret_keys(metadata_key))
    except SecretsManagerError as exc:
        inventory_state = "refresh_pending"
        logger.warning(
            "Failed to refresh bundle secret inventory after a committed mutation "
            "error_type=%s",
            type(exc).__name__,
        )

    try:
        if inventory_state == "current":
            await redis.set(secrets_key, json.dumps(sorted(stored_keys)))
        else:
            await redis.delete(secrets_key)
    except Exception:
        pass

    await _publish_bundle_secrets_update(
        redis,
        tenant=tenant_id,
        project=project_id,
        bundle_id=bundle_id,
        scope="bundle",
        mode=mode,
        keys=keys,
        actor=session.username or session.user_id or "unknown",
    )

    return {
        "status": "ok",
        "bundle_id": bundle_id,
        "tenant": tenant_id,
        "project": project_id,
        "count": len(flat),
        "keys": sorted(keys),
        "stored_keys": sorted(stored_keys),
        "inventory_state": inventory_state,
        "mode": mode,
    }


@admin_router.get("/admin/integrations/bundles/{bundle_id}/secrets")
async def get_bundle_secrets(
        bundle_id: str,
        request: Request,
        tenant: Optional[str] = None,
        project: Optional[str] = None,
        session: UserSession = Depends(auth_without_pressure()),
):
    settings = get_settings()
    tenant_id = tenant or settings.TENANT
    project_id = project or settings.PROJECT
    redis = _get_app_redis(request)
    secrets_key = _bundle_secrets_key(tenant=tenant_id, project=project_id, bundle_id=bundle_id)
    keys: list[str] = []
    raw = await redis.get(secrets_key)
    if raw:
        try:
            keys = json.loads(raw)
        except Exception:
            keys = []
    if not keys:
        # The provider derives inventory from committed values. ``__keys`` is
        # a compatibility selector, not a separately mutable secret.
        try:
            secrets_manager = get_secrets_manager(settings)
            keys = await secrets_manager.list_secret_keys(
                f"bundles.{bundle_id}.secrets.__keys"
            )
            await redis.set(secrets_key, json.dumps(keys))
        except SecretsManagerError as exc:
            raise HTTPException(
                status_code=503,
                detail="Secrets inventory is unavailable",
            ) from exc
    return {
        "bundle_id": bundle_id,
        "tenant": tenant_id,
        "project": project_id,
        "keys": keys or [],
    }


@router.post("/bundles/{tenant}/{project}/{bundle_id}/user-secrets", status_code=200)
async def set_current_user_bundle_secrets(
        tenant: str,
        project: str,
        bundle_id: str,
        payload: UserBundleSecretsUpdateRequest,
        request: Request,
        session: UserSession = Depends(require_auth(RequireUser())),
):
    user_id = str(session.user_id or "").strip()
    if not user_id:
        raise HTTPException(status_code=400, detail="Current user id is unavailable for user secrets")

    settings = get_settings()
    try:
        secrets_manager = get_secrets_manager(settings)
    except SecretsManagerError as exc:
        logger.error(
            "User secrets provider initialization failed error_type=%s",
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=503,
            detail="Secrets provider is unavailable",
        ) from None
    if not secrets_manager.can_write():
        raise HTTPException(status_code=503, detail="Secrets provider is not configured for writes")

    redis = _get_app_redis(request)
    mode = (payload.mode or "set").strip().lower()
    if mode not in {"set", "clear"}:
        raise HTTPException(status_code=400, detail="Invalid mode; use set or clear")

    flat: Dict[str, str] = {}
    keys: Set[str] = set()
    prefix_bundle_id = bundle_id
    if mode == "set":
        _flatten_secrets(
            f"users.{user_id}.bundles.{prefix_bundle_id}.secrets",
            payload.secrets or {},
            flat,
        )
        keys = set(flat.keys())
    else:
        _flatten_secret_keys(
            f"users.{user_id}.bundles.{prefix_bundle_id}.secrets",
            payload.secrets or {},
            keys,
        )
        for key in keys:
            flat[key] = ""
    if not flat:
        return {"status": "ok", "bundle_id": bundle_id, "user_id": user_id, "count": 0, "mode": mode}

    try:
        if mode == "set":
            await secrets_manager.set_many(flat)
        else:
            await secrets_manager.delete_many(keys)
    except SecretsManagerWriteError as exc:
        logger.error(
            "User secrets mutation failed error_type=%s",
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=502,
            detail="Failed to store user secrets",
        ) from None

    secrets_key = _user_bundle_secrets_key(
        tenant=tenant,
        project=project,
        bundle_id=bundle_id,
        user_id=user_id,
    )
    metadata_key = build_user_secret_metadata_key(user_id=user_id, bundle_id=bundle_id)
    stored_keys: Set[str] = set()
    inventory_state = "current"
    try:
        stored_keys = set(await secrets_manager.list_secret_keys(metadata_key))
    except SecretsManagerError as exc:
        inventory_state = "refresh_pending"
        logger.warning(
            "Failed to refresh user secret inventory after a committed mutation "
            "error_type=%s",
            type(exc).__name__,
        )

    try:
        if inventory_state == "current":
            await redis.set(secrets_key, json.dumps(sorted(stored_keys)))
        else:
            await redis.delete(secrets_key)
    except Exception:
        pass

    await _publish_bundle_secrets_update(
        redis,
        tenant=tenant,
        project=project,
        bundle_id=bundle_id,
        scope="user",
        mode=mode,
        keys=keys,
        actor=session.username or session.user_id or "unknown",
        user_id=user_id,
    )

    return {
        "status": "ok",
        "bundle_id": bundle_id,
        "tenant": tenant,
        "project": project,
        "user_id": user_id,
        "count": len(flat),
        "inventory_state": inventory_state,
        "mode": mode,
    }


@admin_router.post("/admin/integrations/bundles", status_code=200)
async def admin_set_bundles(
        payload: AdminBundlesUpdateRequest,
        request: Request,
        session: UserSession = Depends(auth_without_pressure()),
):
    return await _do_set_bundles(payload, request, session)


@internal_router.post("/internal/bundles/update", status_code=200)
async def internal_set_bundles(payload: AdminBundlesUpdateRequest, request: Request):
    """
    Localhost-only bundle update endpoint for CI automation (ecs-bundles-update GA).
    Reachable only via ECS Exec (curl localhost:8020/internal/bundles/update).
    Refuses all connections that did not originate from 127.0.0.1 / ::1.
    """
    client_ip = request.client.host if request.client else ""
    if client_ip not in _LOCALHOST:
        raise HTTPException(status_code=403, detail="Internal endpoint: localhost only")
    # Delegate to the same logic used by the admin endpoint, synthesising
    # a minimal session so the audit field in the Redis message is meaningful.
    from kdcube_ai_app.auth.sessions import UserSession, UserType
    automation_session = UserSession(
        session_id="internal-automation",
        user_type=UserType.PRIVILEGED,
        user_id="ci-automation",
        username="ci-automation",
        roles=[],
        permissions=[],
    )
    return await _do_set_bundles(payload, request, automation_session)


@internal_router.post("/internal/bundles/status", status_code=200)
async def internal_bundle_status(payload: BundleStatusRequest, request: Request):
    """
    Localhost-only bundle status endpoint for CLI diagnostics.

    This is intentionally not a user-facing discovery API. It accepts one
    explicit bundle id (``bundle_id``), or several explicit ids (``bundle_ids``,
    answered as ``{"bundles": {id: <the same per-bundle payload>}}`` in one
    request, so a caller attesting every app stays within the gateway's
    anonymous burst limit). It never lists other bundles, and is guarded by
    the same localhost-only check as the internal reload endpoint.
    """
    client_ip = request.client.host if request.client else ""
    if client_ip not in _LOCALHOST:
        raise HTTPException(status_code=403, detail="Internal endpoint: localhost only")

    settings = get_settings()
    tenant_id = payload.tenant or settings.TENANT
    project_id = payload.project or settings.PROJECT
    many = list(dict.fromkeys(str(item or "").strip() for item in (payload.bundle_ids or []) if str(item or "").strip()))
    if many:
        if len(many) > MAX_STATUS_BUNDLE_IDS:
            raise HTTPException(status_code=400, detail=f"at most {MAX_STATUS_BUNDLE_IDS} bundle_ids per request")
        return {
            "status": "ok",
            "tenant": tenant_id,
            "project": project_id,
            "bundles": {
                item: await _internal_bundle_status_one(request, tenant_id=tenant_id, project_id=project_id,
                                                        bundle_id=item)
                for item in many
            },
        }
    bundle_id = str(payload.bundle_id or "").strip()
    if not bundle_id:
        raise HTTPException(status_code=400, detail="bundle_id or bundle_ids is required")
    return await _internal_bundle_status_one(request, tenant_id=tenant_id, project_id=project_id, bundle_id=bundle_id)


MAX_STATUS_BUNDLE_IDS = 64


async def _internal_bundle_status_one(request: Request, *, tenant_id: str, project_id: str, bundle_id: str) -> dict:
    """One bundle's status, for ``internal_bundle_status`` (single or batched)."""
    settings = get_settings()
    preparation = _application_preparation_diagnostic(
        tenant=tenant_id,
        project=project_id,
        application_id=bundle_id,
    )

    redis = _get_app_redis(request)
    try:
        reg = await load_registry(redis, tenant_id, project_id)
    except Exception as exc:
        return {
            "status": "error",
            "tenant": tenant_id,
            "project": project_id,
            "bundle_id": bundle_id,
            "declared": False,
            "loaded": False,
            "preparation": preparation,
            "last_error": {
                "type": type(exc).__name__,
                "message": str(exc),
                "where": "load_registry",
            },
            "authority": describe_authoritative_bundle_store(tenant_id, project_id),
        }

    entry = reg.bundles.get(bundle_id)
    entry_dict = entry.model_dump(mode="json") if entry is not None else None

    # Status is observational. It must not import the authoritative path: that
    # would only prove what this process can load now and could replace the
    # very cache whose deployed vintage the operator is trying to inspect.
    from kdcube_ai_app.infra.plugin.bundle_registry import get_all as get_process_registry
    from kdcube_ai_app.infra.plugin.bundle_storage import bundle_storage_dir

    process_entry = get_process_registry().get(bundle_id)
    lifecycle = getattr(request.app.state, "application_lifecycle", None)
    loaded_source_reader = getattr(lifecycle, "loaded_source_diagnostic", None)
    loaded_diagnostic = (
        loaded_source_reader(bundle_id) if callable(loaded_source_reader) else None
    )
    loaded_path = str(
        (loaded_diagnostic or {}).get("path")
        or (process_entry or {}).get("path")
        or ""
    ).strip()
    try:
        path_exists = bool(loaded_path and Path(loaded_path).exists())
    except Exception:
        path_exists = False

    storage_root = bundle_storage_dir(
        bundle_id=bundle_id,
        tenant=tenant_id,
        project=project_id,
        ensure=False,
    )
    widget_manifest = await load_deployment_manifest(
        storage_root,
        serving_generation(application_readiness_registry.snapshot(
            tenant=tenant_id, project=project_id, application_id=bundle_id)),
    )
    widget = None
    if widget_manifest is not None:
        widget = {
            "source": dict(widget_manifest.source or {}),
            "source_generation": widget_manifest.source_generation,
            "application_generation": widget_manifest.application_generation,
            "deployment_signature": widget_manifest.deployment_signature,
            "widgets": sorted(widget_manifest.widgets),
        }

    # What this process's request path, peer calls and Data Bus load for the app (this
    # process only; another proc process answers for itself).
    from kdcube_ai_app.infra.plugin.bundle_snapshot import pinned_snapshot_path

    prepared = application_readiness_registry.snapshot(tenant=tenant_id, project=project_id, application_id=bundle_id)
    serving = application_readiness_registry.serving_version(
        tenant=tenant_id, project=project_id, application_id=bundle_id
    )
    consumers: Dict[str, Any] = {
        "scope": "this process",
        "pid": os.getpid(),
        "prepared_commit": getattr(prepared, "prepared_source_commit", None),
        "path": None,
        "refused": None,
    }
    if entry is not None:
        try:
            consumers["path"] = (
                getattr(serving, "path", None)
                or pinned_snapshot_path(entry, tenant=tenant_id, project=project_id)
                or str(entry.path or "")
            )
        except Exception as exc:
            consumers["refused"] = str(getattr(exc, "code", "") or type(exc).__name__)

    return {
        "status": "ok",
        "tenant": tenant_id,
        "project": project_id,
        "bundle_id": bundle_id,
        "declared": entry is not None,
        "loaded": loaded_diagnostic is not None,
        "consumers": consumers,
        "entry": entry_dict,
        "process_entry": process_entry,
        "source": (loaded_diagnostic or {}).get("source"),
        "path_exists": path_exists,
        "preparation": preparation,
        "process": {
            "component": "chat-proc",
            "instance_id": str(getattr(settings, "INSTANCE_ID", "") or ""),
            "pid": os.getpid(),
            "loaded": loaded_diagnostic,
        },
        "widget": widget,
        "authority": describe_authoritative_bundle_store(tenant_id, project_id),
    }


@internal_router.post("/internal/bundles/catalog/check", status_code=200)
async def internal_delegated_catalog_check(
        payload: BundleCatalogCheckRequest,
        request: Request,
):
    """Compare app-owned declarations with the catalog serving requests."""
    client_ip = request.client.host if request.client else ""
    if client_ip not in _LOCALHOST:
        raise HTTPException(status_code=403, detail="Internal endpoint: localhost only")

    settings = get_settings()
    tenant_id = payload.tenant or settings.TENANT
    project_id = payload.project or settings.PROJECT
    redis = _get_app_redis(request)
    try:
        registry = await load_registry(redis, tenant_id, project_id)
        result = await check_authoritative_delegated_catalog(
            registry=registry,
            tenant=tenant_id,
            project=project_id,
            pg_pool=_get_app_pg_pool(request),
            redis=redis,
        )
    except CatalogAssemblyError as exc:
        result = {
            "schema": "kdcube.delegated-catalog-check.v1",
            "status": "invalid",
            "in_sync": False,
            "contributors": list(exc.owners),
            "differences": [
                {
                    "kind": "declaration_error",
                    **exc.to_dict(),
                }
            ],
        }
    except Exception as exc:
        logger.exception("Delegated catalog check failed")
        result = {
            "schema": "kdcube.delegated-catalog-check.v1",
            "status": "unavailable",
            "in_sync": False,
            "contributors": [],
            "differences": [],
            "reason": f"{type(exc).__name__}: {exc}",
        }
    return {
        "tenant": tenant_id,
        "project": project_id,
        **result,
    }


async def _retry_application_preparation(
        *,
        request: Request,
        tenant: str,
        project: str,
        application_id: str,
) -> Dict[str, Any]:
    settings = get_settings()
    if tenant != settings.TENANT or project != settings.PROJECT:
        raise HTTPException(
            status_code=409,
            detail="Application preparation is process-local to the configured tenant/project",
        )
    lifecycle = getattr(request.app.state, "application_lifecycle", None)
    if lifecycle is None:
        raise HTTPException(status_code=503, detail="Application lifecycle supervisor is not running")
    try:
        await lifecycle.retry(application_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    await asyncio.sleep(0)
    return {
        "status": "accepted",
        "tenant": tenant,
        "project": project,
        "application_id": application_id,
        "preparation": _application_preparation_diagnostic(
            tenant=tenant,
            project=project,
            application_id=application_id,
        ),
    }


@admin_router.post(
    "/admin/integrations/bundles/{bundle_id}/preparation/retry",
    status_code=202,
)
async def admin_retry_application_preparation(
        bundle_id: str,
        request: Request,
        payload: BundlePreparationRetryRequest | None = None,
        session: UserSession = Depends(auth_without_pressure()),
):
    del session
    settings = get_settings()
    return await _retry_application_preparation(
        request=request,
        tenant=(payload.tenant if payload else None) or settings.TENANT,
        project=(payload.project if payload else None) or settings.PROJECT,
        application_id=str(bundle_id or "").strip(),
    )


@admin_router.get("/admin/integrations/applications/readiness", status_code=200)
async def admin_application_readiness(
        tenant: Optional[str] = None,
        project: Optional[str] = None,
        session: UserSession = Depends(auth_without_pressure()),
):
    del session
    settings = get_settings()
    tenant_id = tenant or settings.TENANT
    project_id = project or settings.PROJECT
    aggregate = application_readiness_registry.aggregate(
        tenant=tenant_id,
        project=project_id,
    )
    snapshots = application_readiness_registry.scope_snapshots(
        tenant=tenant_id,
        project=project_id,
    )
    return {
        "tenant": tenant_id,
        "project": project_id,
        "aggregate": aggregate.diagnostic_payload(),
        "applications": {
            application_id: snapshot.diagnostic_payload()
            for application_id, snapshot in snapshots.items()
        },
    }


@internal_router.post("/internal/bundles/retry-preparation", status_code=202)
async def internal_retry_application_preparation(
        payload: BundleStatusRequest,
        request: Request,
):
    client_ip = request.client.host if request.client else ""
    if client_ip not in _LOCALHOST:
        raise HTTPException(status_code=403, detail="Internal endpoint: localhost only")
    settings = get_settings()
    return await _retry_application_preparation(
        request=request,
        tenant=payload.tenant or settings.TENANT,
        project=payload.project or settings.PROJECT,
        application_id=str(payload.bundle_id or "").strip(),
    )


async def _versions_kept_serving(
        request: Request,
        *,
        tenant: str,
        project: str,
        registry: BundlesRegistry,
        bundle_ids: Set[str] | List[str],
) -> Set[str]:
    """The changed apps whose present version answers until the new one is prepared (ProcApplicationLifecycle)."""
    settings = get_settings()
    lifecycle = getattr(request.app.state, "application_lifecycle", None)
    if lifecycle is None or tenant != settings.TENANT or project != settings.PROJECT:
        return set()
    return await lifecycle.versions_kept_serving(registry, set(bundle_ids))


def _evict_changed_bundle(request: Request, spec: BundleSpec, *, kept_serving: Set[str]) -> Dict[str, int]:
    """Drop a changed app's code, except of the version that goes on answering."""
    if spec.id in kept_serving:
        return request.app.state.application_lifecycle.evict_unless_serving(spec)
    from kdcube_ai_app.infra.plugin.bundle_loader import evict_bundle_scope

    return evict_bundle_scope(spec, drop_sys_modules=True)


async def _reconcile_local_application_lifecycle(
        request: Request,
        *,
        tenant: str,
        project: str,
        registry: BundlesRegistry | None = None,
        force: Set[str] | List[str] | None = None,
        keep_serving: Set[str] | None = None,
) -> None:
    """Publish changed desired state without making the admin request own preparation."""
    settings = get_settings()
    if tenant != settings.TENANT or project != settings.PROJECT:
        return
    lifecycle = getattr(request.app.state, "application_lifecycle", None)
    if lifecycle is None:
        return
    desired = registry or await load_registry(_get_app_redis(request), tenant, project)
    await lifecycle.reconcile(
        desired,
        force={str(value).strip() for value in (force or ()) if str(value).strip()},
        keep_serving=keep_serving,
    )


async def _publish_authority_discovery_change(
        request: Request,
        *,
        tenant: str,
        project: str,
        registry: BundlesRegistry,
) -> None:
    """Publish one source-owned authority generation from the origin process."""

    settings = get_settings()
    if tenant == settings.TENANT and project == settings.PROJECT:
        lifecycle = getattr(request.app.state, "application_lifecycle", None)
        if lifecycle is not None:
            await lifecycle.publish_authority_discovery_change(registry)
            return

    from kdcube_ai_app.infra.plugin.authority_discovery import (
        reconcile_authority_discovery,
    )

    await reconcile_authority_discovery(
        registry=registry,
        tenant=tenant,
        project=project,
        redis=_get_app_redis(request),
        invalidate_on_failure=True,
        logger=logger,
    )


async def _do_set_bundles(
        payload: AdminBundlesUpdateRequest,
        request: Request,
        session: UserSession,
):
    """Shared implementation for admin and internal bundle update endpoints."""
    settings = get_settings()
    tenant_id = payload.tenant or settings.TENANT
    project_id = payload.project or settings.PROJECT
    from kdcube_ai_app.infra.plugin.bundle_registry import (
        set_registry_async,
    )
    from kdcube_ai_app.infra.plugin.bundle_loader import (
        BundleSpec,
        invalidate_static_bundle_entrypoint_loads,
    )
    from kdcube_ai_app.apps.chat.sdk.runtime.local_sidecars import stop_local_sidecars_for_bundle_ids
    from kdcube_ai_app.infra.plugin.bundle_store import (
        load_registry as store_load,
        save_registry as store_save,
        apply_update as store_apply,
        _split_bundles_and_props as store_split_bundles_and_props,
        _apply_bundle_props as store_apply_bundle_props,
        _sync_bundle_props_authoritative as store_sync_bundle_props_authoritative,
    )

    redis = _get_app_redis(request)
    try:
        bundles_patch, props_map = store_split_bundles_and_props(payload.bundles or {})
        current = await store_load(redis, tenant_id, project_id)
        updated = store_apply(current, payload.op, bundles_patch, payload.default_bundle_id)
        if payload.op == "replace":
            changed_bundle_ids = {
                str(bundle_id).strip()
                for bundle_id in set(current.bundles or {}) | set(updated.bundles or {})
                if str(bundle_id).strip()
            }
        elif payload.op == "merge":
            changed_bundle_ids = {
                str(bundle_id).strip()
                for bundle_id in bundles_patch
                if str(bundle_id).strip()
            }
        else:
            raise HTTPException(status_code=400, detail="Invalid op; use 'replace' or 'merge'")
        await store_save(
            redis,
            updated,
            tenant_id,
            project_id,
            props_map=props_map,
            replace=(payload.op == "replace"),
        )
        await _publish_authority_discovery_change(
            request,
            tenant=tenant_id,
            project=project_id,
            registry=updated,
        )
        if payload.op == "replace":
            await store_sync_bundle_props_authoritative(
                redis,
                tenant=tenant_id,
                project=project_id,
                props_map=props_map,
            )
        elif props_map:
            await store_apply_bundle_props(
                redis,
                tenant=tenant_id,
                project=project_id,
                props_map=props_map,
            )
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))

    reg = {bid: be.model_dump() for bid, be in updated.bundles.items()}
    default_id = updated.default_bundle_id
    kept_serving = await _versions_kept_serving(
        request, tenant=tenant_id, project=project_id, registry=updated, bundle_ids=changed_bundle_ids
    )
    if tenant_id == settings.TENANT and project_id == settings.PROJECT:
        await set_registry_async(
            reg,
            default_id,
            resolve_git=False,
            source="admin.save",
        )
        stopped_sidecars = stop_local_sidecars_for_bundle_ids(
            bundle_ids=set(changed_bundle_ids) - kept_serving,
            tenant=tenant_id,
            project=project_id,
            terminate_timeout_sec=2.0,
            kill_timeout_sec=1.0,
        )
        if stopped_sidecars:
            logger.info(
                "[bundle.reload] stopped local sidecars for updated bundles: tenant=%s project=%s count=%s bundles=%s",
                tenant_id,
                project_id,
                stopped_sidecars,
                list((payload.bundles or {}).keys()),
            )
        for bundle_id in sorted(changed_bundle_ids):
            entry = (updated.bundles or {}).get(bundle_id) or (current.bundles or {}).get(bundle_id)
            if entry is None:
                continue
            _evict_changed_bundle(
                request,
                BundleSpec(
                    id=bundle_id,
                    path=entry.path,
                    module=entry.module,
                    singleton=bool(entry.singleton),
                ),
                kept_serving=kept_serving,
            )
            if bundle_id in kept_serving:
                continue
            invalidate_static_bundle_entrypoint_loads(
                bundle_id=bundle_id,
                tenant=tenant_id,
                project=project_id,
            )

    await _reconcile_local_application_lifecycle(
        request,
        tenant=tenant_id,
        project=project_id,
        registry=updated,
        force=changed_bundle_ids,
        keep_serving=kept_serving,
    )
    try:
        msg = {
            "type": "bundles.update",
            "op": payload.op,
            "bundles": bundles_patch,
            "changed_bundle_ids": sorted(changed_bundle_ids),
            "default_bundle_id": payload.default_bundle_id,
            "tenant": tenant_id,
            "project": project_id,
            "updated_by": session.username or session.user_id or "unknown",
            "ts": datetime.utcnow().isoformat() + "Z",
            **_bundle_update_origin(settings),
        }
        await redis.publish(
            _bundles_channel(namespaces.CONFIG.BUNDLES.UPDATE_CHANNEL, tenant=tenant_id, project=project_id),
            json.dumps(msg, ensure_ascii=False),
        )
    except Exception as e:
        logger.error("Failed to publish config update: %s", e)

    return {"status": "ok", "default_bundle_id": default_id, "count": len(reg)}


async def _do_reload_bundles_from_authority(
        request: Request,
        session: UserSession,
        payload: Optional[BundleReloadAuthorityRequest] = None,
):
    settings = get_settings()
    from kdcube_ai_app.infra.plugin.bundle_store import (
        BundleActivationConfig,
        forget_descriptor_registry,
        reload_registry_from_authority,
    )

    # A reload is a configuration change; the parsed descriptor registry is dropped.
    forget_descriptor_registry()
    from kdcube_ai_app.infra.plugin.bundle_registry import get_all as get_registry_entries, set_registry_async
    from kdcube_ai_app.infra.plugin.bundle_snapshot import BundleSnapshotError, prepare_activation
    from kdcube_ai_app.infra.plugin.bundle_loader import (
        BundleSpec,
        clear_bundle_loader_caches,
        invalidate_static_bundle_entrypoint_loads,
    )
    from kdcube_ai_app.apps.chat.sdk.runtime.local_sidecars import stop_local_sidecars_for_bundle_ids

    tenant_id = (payload.tenant if payload else None) or settings.TENANT
    project_id = (payload.project if payload else None) or settings.PROJECT
    requested_bundle_id = str((payload.bundle_id if payload else "") or "").strip() or None
    requested_commit = str((payload.commit if payload else "") or "").strip() or None
    expected_commit = str((payload.expected_commit if payload else "") or "").strip() or None
    if (requested_commit or expected_commit) and not requested_bundle_id:
        raise HTTPException(
            status_code=400,
            detail={"code": "bundle_activation_requires_bundle_id", "message": "An activation at a commit names one bundle."},
        )
    only_changed = bool(payload and payload.only_changed)
    if only_changed and requested_bundle_id:
        raise HTTPException(
            status_code=400,
            detail={"code": "bundle_reload_only_changed_is_for_all", "message": "A reload of one bundle always prepares it."},
        )
    redis = _get_app_redis(request)
    authority = describe_authoritative_bundle_store(tenant_id, project_id)
    logger.info(
        "[bundle.reload] requested: tenant=%s project=%s bundle=%s commit=%s expected=%s authority=%s pid=%s user=%s",
        tenant_id,
        project_id,
        requested_bundle_id or "<all>",
        requested_commit or "<none>",
        expected_commit or "<none>",
        authority,
        os.getpid(),
        session.username or session.user_id or "unknown",
    )

    try:
        reg = await reload_registry_from_authority(redis, tenant_id, project_id)
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))

    target_entry = None
    activation_source: dict[str, Any] | None = None
    if requested_bundle_id:
        target_entry = reg.bundles.get(requested_bundle_id)
        if target_entry is None:
            raise HTTPException(
                status_code=400,
                detail=f"Bundle '{requested_bundle_id}' is not present in the active descriptor",
            )
        logger.info(
            "[bundle.reload] target resolved: tenant=%s project=%s bundle=%s path=%s module=%s singleton=%s pid=%s",
            tenant_id,
            project_id,
            requested_bundle_id,
            target_entry.path,
            target_entry.module,
            bool(target_entry.singleton),
            os.getpid(),
        )
        # Pin, fence and materialize before anything is evicted: a refused
        # activation leaves the running bundle exactly as it was.
        try:
            activation_commit, activation_source = await prepare_activation(
                target_entry.model_dump(),
                commit=requested_commit,
                expected_commit=expected_commit,
            )
        except BundleSnapshotError as exc:
            status = 409 if exc.code == "bundle_activation_commit_mismatch" else 400
            logger.warning(
                "[bundle.reload] activation refused: tenant=%s project=%s bundle=%s code=%s detail=%s",
                tenant_id,
                project_id,
                requested_bundle_id,
                exc.code,
                exc.details,
            )
            raise HTTPException(status_code=status, detail={"code": exc.code, "message": str(exc), **exc.details})
        if activation_commit:
            declared = target_entry.activation or BundleActivationConfig()
            target_entry = target_entry.model_copy(
                update={"activation": BundleActivationConfig(commit=activation_commit, require_commit=declared.require_commit)}
            )
            reg.bundles[requested_bundle_id] = target_entry
        logger.info(
            "[bundle.reload] activation source: tenant=%s project=%s bundle=%s mode=%s commit=%s path=%s pid=%s",
            tenant_id,
            project_id,
            requested_bundle_id,
            activation_source.get("mode"),
            activation_source.get("commit") or activation_source.get("head") or "<none>",
            activation_source.get("path"),
            os.getpid(),
        )

    await _publish_authority_discovery_change(
        request,
        tenant=tenant_id,
        project=project_id,
        registry=reg,
    )

    bundles_dict = {bid: entry.model_dump() for bid, entry in reg.bundles.items()}
    changed_bundle_ids = (
        [requested_bundle_id]
        if requested_bundle_id
        else sorted(str(bid).strip() for bid in bundles_dict.keys() if str(bid).strip())
    )
    if only_changed:
        lifecycle = getattr(request.app.state, "application_lifecycle", None)
        if lifecycle is not None and tenant_id == settings.TENANT and project_id == settings.PROJECT:
            changed_bundle_ids = sorted(await lifecycle.changed_application_ids(reg))
        else:
            # This process can't tell what changed, so nothing is left out.
            only_changed = False
    eviction_result: dict[str, int] | None = None
    # A reload of everything starts everything anew; one of named or of changed apps lets each app answer until its
    # new version is prepared, where that version has a folder of its own.
    kept_serving: Set[str] = set()
    if requested_bundle_id or only_changed:
        kept_serving = await _versions_kept_serving(
            request, tenant=tenant_id, project=project_id, registry=reg, bundle_ids=changed_bundle_ids
        )
    if tenant_id == settings.TENANT and project_id == settings.PROJECT:
        # The path this process loaded last time may differ from the
        # descriptor path (a snapshot), and eviction is keyed by path.
        registry_before = get_registry_entries()
        previously_loaded = dict(registry_before.get(requested_bundle_id) or {}) if requested_bundle_id else {}
        await set_registry_async(
            bundles_dict,
            reg.default_bundle_id,
            resolve_git=False,
            source="admin.reload-authority",
        )
        target_bundle_ids = set(changed_bundle_ids) - kept_serving
        stopped_sidecars = stop_local_sidecars_for_bundle_ids(
            bundle_ids=target_bundle_ids,
            tenant=tenant_id,
            project=project_id,
            terminate_timeout_sec=2.0,
            kill_timeout_sec=1.0,
        )
        if stopped_sidecars:
            logger.info(
                "[bundle.reload] stopped local sidecars during reload-authority: tenant=%s project=%s count=%s bundles=%s",
                tenant_id,
                project_id,
                stopped_sidecars,
                sorted(target_bundle_ids),
            )
        if target_entry is not None:
            target_payload = target_entry.model_dump()
            target_spec = BundleSpec(
                id=str(target_payload.get("id") or requested_bundle_id),
                path=target_payload.get("path"),
                module=target_payload.get("module"),
                singleton=bool(target_payload.get("singleton")),
            )
            eviction_result = _evict_changed_bundle(request, target_spec, kept_serving=kept_serving)
            previous_path = str(previously_loaded.get("path") or "").strip()
            if previous_path and previous_path != str(target_payload.get("path") or ""):
                previous_eviction = _evict_changed_bundle(
                    request,
                    BundleSpec(
                        id=target_spec.id,
                        path=previous_path,
                        module=str(previously_loaded.get("module") or target_payload.get("module") or "") or None,
                        singleton=bool(previously_loaded.get("singleton", target_payload.get("singleton"))),
                    ),
                    kept_serving=kept_serving,
                )
                eviction_result = {
                    key: int(eviction_result.get(key, 0)) + int(previous_eviction.get(key, 0))
                    for key in set(eviction_result) | set(previous_eviction)
                }
                logger.info(
                    "[bundle.reload] evicted previously loaded path too: bundle=%s previous_path=%s eviction=%s",
                    requested_bundle_id,
                    previous_path,
                    previous_eviction,
                )
            if requested_bundle_id not in kept_serving:
                invalidate_static_bundle_entrypoint_loads(
                    bundle_id=requested_bundle_id,
                    tenant=tenant_id,
                    project=project_id,
                )
            logger.info(
                "[bundle.reload] local bundle eviction complete: tenant=%s project=%s bundle=%s pid=%s eviction=%s",
                tenant_id,
                project_id,
                requested_bundle_id,
                os.getpid(),
                eviction_result,
            )
        elif only_changed:
            for changed_id in changed_bundle_ids:
                # Eviction is keyed by path: drop what was loaded and what the descriptor names now.
                for entry in (registry_before.get(changed_id), get_registry_entries().get(changed_id)):
                    if entry and str(entry.get("path") or "").strip():
                        _evict_changed_bundle(
                            request,
                            BundleSpec(
                                id=changed_id,
                                path=entry.get("path"),
                                module=entry.get("module"),
                                singleton=bool(entry.get("singleton")),
                            ),
                            kept_serving=kept_serving,
                        )
                if changed_id in kept_serving:
                    continue
                invalidate_static_bundle_entrypoint_loads(
                    bundle_id=changed_id,
                    tenant=tenant_id,
                    project=project_id,
                )
            logger.info(
                "[bundle.reload] only changed bundles evicted: tenant=%s project=%s changed=%s of=%s pid=%s",
                tenant_id,
                project_id,
                changed_bundle_ids,
                len(bundles_dict),
                os.getpid(),
            )
        else:
            clear_bundle_loader_caches()
            logger.info(
                "[bundle.reload] local cache clear complete: tenant=%s project=%s bundle=<all> pid=%s",
                tenant_id,
                project_id,
                os.getpid(),
            )

    if tenant_id == settings.TENANT and project_id == settings.PROJECT:
        lifecycle = getattr(request.app.state, "application_lifecycle", None)
        if lifecycle is not None:
            await lifecycle.reconcile(reg, force=set(changed_bundle_ids), keep_serving=kept_serving)
    msg = {
        "type": "bundles.update",
        "op": "replace",
        "bundles": bundles_dict,
        "changed_bundle_ids": changed_bundle_ids,
        "default_bundle_id": reg.default_bundle_id,
        "tenant": tenant_id,
        "project": project_id,
        "updated_by": session.username or session.user_id or "unknown",
        "ts": datetime.utcnow().isoformat() + "Z",
        **_bundle_update_origin(settings),
    }
    reload_channel = _bundles_channel(namespaces.CONFIG.BUNDLES.UPDATE_CHANNEL, tenant=tenant_id, project=project_id)
    receivers = await redis.publish(
        reload_channel,
        json.dumps(msg, ensure_ascii=False),
    )
    logger.info(
        "[bundle.reload] broadcast sent: tenant=%s project=%s changed_bundles=%s channel=%s receivers=%s pid=%s",
        tenant_id,
        project_id,
        changed_bundle_ids,
        reload_channel,
        receivers,
        os.getpid(),
    )

    return {
        "status": "ok",
        "source": "authority",
        "default_bundle_id": reg.default_bundle_id,
        "count": len(reg.bundles),
        "bundle_id": requested_bundle_id,
        "authority": authority,
        "eviction": eviction_result,
        "changed_bundle_ids": changed_bundle_ids,
        # Their present version answers until the new one is prepared.
        "kept_serving_bundle_ids": sorted(kept_serving),
        "broadcast_receivers": receivers,
        # What this activation loads: a snapshot named by commit, or the
        # mounted tree with its head and dirty state at the moment of the read.
        "activation": activation_source,
    }


async def _do_remove_bundle_from_authority(
        request: Request,
        session: UserSession,
        payload: BundleRemoveRequest,
):
    """Retire one descriptor-absent bundle and preserve sibling runtime state."""
    settings = get_settings()
    tenant_id = payload.tenant or settings.TENANT
    project_id = payload.project or settings.PROJECT
    bundle_id = str(payload.bundle_id or "").strip()
    if not bundle_id:
        raise HTTPException(status_code=400, detail="bundle_id is required")

    from kdcube_ai_app.apps.chat.sdk.runtime.local_sidecars import stop_local_sidecars_for_bundle_ids
    from kdcube_ai_app.infra.plugin.bundle_loader import (
        BundleSpec,
        evict_bundle_scope,
        invalidate_static_bundle_entrypoint_loads,
    )
    from kdcube_ai_app.infra.plugin.bundle_registry import get_all, set_registry_async
    from kdcube_ai_app.infra.plugin.bundle_store import (
        BundleStillDeclaredError,
        sync_registry_after_bundle_removal,
    )

    redis = _get_app_redis(request)
    previous_entry = None
    if tenant_id == settings.TENANT and project_id == settings.PROJECT:
        previous_entry = get_all().get(bundle_id)

    # Replace the aggregate registry snapshot and delete only this bundle's
    # property cache. Lifecycle work remains scoped to bundle_id.
    try:
        registry = await sync_registry_after_bundle_removal(
            redis,
            tenant=tenant_id,
            project=project_id,
            bundle_id=bundle_id,
        )
    except BundleStillDeclaredError as exc:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Bundle '{bundle_id}' is still present in the authoritative descriptor; "
                "remove the descriptor entry before retiring its runtime state."
            ),
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    await _publish_authority_discovery_change(
        request,
        tenant=tenant_id,
        project=project_id,
        registry=registry,
    )

    bundles_dict = {
        current_id: entry.model_dump()
        for current_id, entry in (registry.bundles or {}).items()
    }
    eviction_result: dict[str, int] | None = None
    stopped_sidecars = 0
    if tenant_id == settings.TENANT and project_id == settings.PROJECT:
        await set_registry_async(
            bundles_dict,
            registry.default_bundle_id,
            resolve_git=False,
            source="admin.remove-authority",
        )
        stopped_sidecars = stop_local_sidecars_for_bundle_ids(
            bundle_ids={bundle_id},
            tenant=tenant_id,
            project=project_id,
            terminate_timeout_sec=2.0,
            kill_timeout_sec=1.0,
        )
        if isinstance(previous_entry, dict):
            try:
                eviction_result = evict_bundle_scope(
                    BundleSpec(
                        id=bundle_id,
                        path=str(previous_entry.get("path") or ""),
                        module=previous_entry.get("module"),
                        singleton=bool(previous_entry.get("singleton")),
                    ),
                    drop_sys_modules=True,
                )
            except Exception:
                logger.warning(
                    "[bundle.remove] failed to evict previous bundle scope: tenant=%s project=%s bundle=%s",
                    tenant_id,
                    project_id,
                    bundle_id,
                    exc_info=True,
                )
        invalidate_static_bundle_entrypoint_loads(
            bundle_id=bundle_id,
            tenant=tenant_id,
            project=project_id,
        )
        lifecycle = getattr(request.app.state, "application_lifecycle", None)
        if lifecycle is not None:
            await lifecycle.retire(bundle_id, registry)

    message = {
        "type": "bundles.update",
        "op": "remove",
        "bundles": {},
        "changed_bundle_ids": [bundle_id],
        "default_bundle_id": registry.default_bundle_id,
        "tenant": tenant_id,
        "project": project_id,
        "updated_by": session.username or session.user_id or "unknown",
        "ts": datetime.utcnow().isoformat() + "Z",
        **_bundle_update_origin(settings),
    }
    reload_channel = _bundles_channel(
        namespaces.CONFIG.BUNDLES.UPDATE_CHANNEL,
        tenant=tenant_id,
        project=project_id,
    )
    receivers = await redis.publish(
        reload_channel,
        json.dumps(message, ensure_ascii=False),
    )
    logger.info(
        "[bundle.remove] retired: tenant=%s project=%s bundle=%s sidecars=%s receivers=%s",
        tenant_id,
        project_id,
        bundle_id,
        stopped_sidecars,
        receivers,
    )
    return {
        "status": "ok",
        "source": "authority",
        "operation": "remove",
        "bundle_id": bundle_id,
        "authority": describe_authoritative_bundle_store(tenant_id, project_id),
        "eviction": eviction_result,
        "stopped_sidecars": stopped_sidecars,
        "changed_bundle_ids": [bundle_id],
        "broadcast_receivers": receivers,
    }


async def _do_deprovision_bundle(
    request: Request,
    payload: BundleDeprovisionRequest,
) -> dict[str, Any]:
    """Run app-owned cleanup while its source and descriptor authority remain."""
    settings = get_settings()
    tenant_id = payload.tenant or settings.TENANT
    project_id = payload.project or settings.PROJECT
    bundle_id = str(payload.bundle_id or "").strip()
    operation_id = str(payload.operation_id or "").strip()
    if not bundle_id:
        raise HTTPException(status_code=400, detail="bundle_id is required")
    if not operation_id:
        raise HTTPException(status_code=400, detail="operation_id is required")
    if tenant_id != settings.TENANT or project_id != settings.PROJECT:
        raise HTTPException(
            status_code=409,
            detail="App deprovision must run in the target tenant/project runtime",
        )

    redis = _get_app_redis(request)
    authority_registry = await load_registry(redis, tenant_id, project_id)
    authority_entry = (authority_registry.bundles or {}).get(bundle_id)
    if authority_entry is None:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Bundle '{bundle_id}' is absent from descriptor authority; "
                "app deprovision must run before descriptor removal."
            ),
        )
    if authority_registry.default_bundle_id == bundle_id:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Bundle '{bundle_id}' is the default bundle. "
                "Select another default_bundle_id before deprovisioning it."
            ),
        )

    from kdcube_ai_app.apps.chat.proc.app_deployment.deprovision import (
        AppDeprovisionError,
    )
    from kdcube_ai_app.apps.chat.sdk.runtime.local_sidecars import (
        stop_local_sidecars_for_bundle_ids,
    )
    from kdcube_ai_app.infra.plugin.bundle_registry import get_all

    current_entry = get_all().get(bundle_id) or authority_entry
    lifecycle = getattr(request.app.state, "application_lifecycle", None)
    if lifecycle is None:
        raise HTTPException(
            status_code=503,
            detail="Application lifecycle supervisor is not running",
        )

    async def _quiesce_runtime() -> dict[str, Any]:
        processor_result: dict[str, Any] = {}
        processor = getattr(request.app.state, "processor", None)
        if processor is not None:
            processor_result = await processor.quiesce_application_runtime(bundle_id)
        stopped_sidecars = await asyncio.to_thread(
            stop_local_sidecars_for_bundle_ids,
            bundle_ids={bundle_id},
            tenant=tenant_id,
            project=project_id,
            terminate_timeout_sec=2.0,
            kill_timeout_sec=1.0,
        )
        return {**processor_result, "stopped_sidecars": stopped_sidecars}

    try:
        result = await lifecycle.deprovision(
            current_entry,
            operation_id=operation_id,
            purge_data=bool(payload.purge_data),
            quiesce_runtime=_quiesce_runtime,
        )
    except KeyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except TimeoutError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "app_deprovision_in_progress",
                "bundle_id": bundle_id,
                "operation_id": operation_id,
                "message": str(exc),
            },
        ) from exc
    except AppDeprovisionError as exc:
        raise HTTPException(
            status_code=500,
            detail={
                "code": "app_deprovision_failed",
                "bundle_id": bundle_id,
                "operation_id": operation_id,
                "message": str(exc),
            },
        ) from exc
    except (RuntimeError, TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=500,
            detail={
                "code": "app_deprovision_failed",
                "bundle_id": bundle_id,
                "operation_id": operation_id,
                "message": str(exc),
            },
        ) from exc

    return {
        "status": "ok",
        "source": "authority",
        "operation": "deprovision",
        **result,
    }


@admin_router.post("/admin/integrations/bundles/reload-authority", status_code=200)
async def admin_reload_bundles_from_authority(
        request: Request,
        session: UserSession = Depends(auth_without_pressure()),
        payload: Optional[BundleReloadAuthorityRequest] = None,
):
    return await _do_reload_bundles_from_authority(request, session, payload)


@internal_router.post("/internal/bundles/reload-authority", status_code=200)
async def internal_reload_bundles_from_authority(payload: Optional[BundleReloadAuthorityRequest], request: Request):
    """
    Localhost-only bundle authority reload for local development / CLI automation.
    Re-applies the current bundles.yaml descriptor authority and clears bundle caches.
    """
    client_ip = request.client.host if request.client else ""
    if client_ip not in _LOCALHOST:
        raise HTTPException(status_code=403, detail="Internal endpoint: localhost only")
    from kdcube_ai_app.auth.sessions import UserSession, UserType
    automation_session = UserSession(
        session_id="internal-automation",
        user_type=UserType.PRIVILEGED,
        user_id="cli-local",
        username="cli-local",
        roles=[],
        permissions=[],
    )
    return await _do_reload_bundles_from_authority(request, automation_session, payload)


@internal_router.post("/internal/bundles/remove", status_code=200)
async def internal_remove_bundle(payload: BundleRemoveRequest, request: Request):
    """Retire one bundle already removed from descriptor authority."""
    client_ip = request.client.host if request.client else ""
    if client_ip not in _LOCALHOST:
        raise HTTPException(status_code=403, detail="Internal endpoint: localhost only")
    from kdcube_ai_app.infra.plugin.bundle_store import forget_descriptor_registry

    forget_descriptor_registry()  # removing a bundle is a configuration change
    automation_session = UserSession(
        session_id="internal-automation",
        user_type=UserType.PRIVILEGED,
        user_id="cli-local",
        username="cli-local",
        roles=[],
        permissions=[],
    )
    return await _do_remove_bundle_from_authority(request, automation_session, payload)


@internal_router.post("/internal/bundles/deprovision", status_code=200)
async def internal_deprovision_bundle(payload: BundleDeprovisionRequest, request: Request):
    """Run one declared bundle's guarded app-owned cleanup before removal."""
    client_ip = request.client.host if request.client else ""
    if client_ip not in _LOCALHOST:
        raise HTTPException(status_code=403, detail="Internal endpoint: localhost only")
    return await _do_deprovision_bundle(request, payload)


@admin_router.post("/admin/integrations/bundles/cleanup", status_code=200)
async def admin_cleanup_bundles(
        payload: BundleCleanupRequest,
        request: Request,
        session: UserSession = Depends(auth_without_pressure()),
):
    settings = get_settings()
    tenant_id = payload.tenant or settings.TENANT
    project_id = payload.project or settings.PROJECT
    from kdcube_ai_app.infra.plugin.bundle_loader import evict_inactive_specs, BundleSpec

    result = {"status": "ok"}
    redis = _get_app_redis(request)

    if tenant_id == settings.TENANT and project_id == settings.PROJECT:
        active_specs = []
        try:
            current = await load_registry(redis, tenant_id, project_id)
        except Exception:
            current = BundlesRegistry()
        for _bid, entry in (current.bundles or {}).items():
            try:
                active_specs.append(
                    BundleSpec(
                        id=_bid,
                        path=entry.path,
                        module=entry.module,
                        singleton=bool(entry.singleton),
                    )
                )
            except Exception:
                continue
        lifecycle = getattr(request.app.state, "application_lifecycle", None)
        if lifecycle is not None:
            active_specs.extend(lifecycle.serving_specs())

        result = evict_inactive_specs(
            active_specs=active_specs,
            drop_sys_modules=bool(payload.drop_sys_modules),
        )
        result["status"] = "ok"

    try:
        msg = {
            "type": "bundles.cleanup",
            "drop_sys_modules": bool(payload.drop_sys_modules),
            "tenant": tenant_id,
            "project": project_id,
            "updated_by": session.username or session.user_id or "unknown",
            "ts": datetime.utcnow().isoformat() + "Z",
        }
        await redis.publish(
            _bundles_channel(namespaces.CONFIG.BUNDLES.CLEANUP_CHANNEL, tenant=tenant_id, project=project_id),
            json.dumps(msg, ensure_ascii=False),
        )
    except Exception as e:
        logger.error("Failed to publish bundles cleanup: %s", e)

    return result


def _index_html_response(
        content: str,
        request: Request,
        *,
        extra_headers: Optional[Mapping[str, str]] = None,
        cache_scope: str = "public",
        status_code: int = 200,
) -> Response:
    """Serve a (base-href-injected) index.html with an ETag so the browser can
    revalidate cheaply (a 304 with no body) instead of re-downloading the entry
    document on every reload. The hashed asset files it references are already
    immutable-cached; only this small entry needs revalidation, and its ETag
    changes when the build changes (the referenced asset hashes change with it)."""
    import hashlib
    if status_code != 200:
        # Not the page that was asked for: nothing a browser may confirm with a 304 later.
        cache_control = "no-cache" if cache_scope == "public" else "private, no-cache"
        return HTMLResponse(content=content, status_code=status_code,
                            headers={"Cache-Control": cache_control, **dict(extra_headers or {})})
    etag = '"' + hashlib.sha256(content.encode("utf-8")).hexdigest()[:32] + '"'
    cache_control = "no-cache" if cache_scope == "public" else "private, no-cache"
    headers = {"ETag": etag, "Cache-Control": cache_control}
    headers.update(dict(extra_headers or {}))
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return HTMLResponse(content=content, headers=headers)


def _inside(root: Path, file: Path, detail: str) -> Path:
    """The real path of a file to serve. Refused outside the built folder, a link that leads out of it included."""
    try:
        resolved = file.resolve()
        resolved.relative_to(root.resolve())
    except ValueError:
        raise HTTPException(status_code=400, detail=detail)
    return resolved


async def serve_static_asset(
        tenant: str,
        project: str,
        bundle_id: str,
        request: Request,
        path: str = "index.html",
        base_href: Optional[str] = None,
        html_context: Optional[Mapping[str, Any]] = None,
        resolved_spec: Optional[BundleSpec] = None,
        cache_scope: str = "private",
        session: UserSession = Depends(require_auth(RequireUser())),
):
    """
        Serve static assets published by supervised application preparation.
        Files are read from the folder this version's main view was built into.

        URL: GET /api/integrations/static/{tenant}/{project}/{bundle_id}/{path}

        cache_scope says who may keep a copy: "public" only for what anyone may
        load (the public shell, a public site); "private", the default, for
        everything behind a sign-in, so a shared cache (a CDN, a proxy) never
        stores it and serves it to someone who has not signed in.
        """
    if cache_scope not in ("public", "private"):
        raise ValueError(f"cache_scope must be 'public' or 'private', not {cache_scope!r}")
    from fastapi.responses import FileResponse
    from kdcube_ai_app.infra.plugin.bundle_storage import storage_for_spec

    tenant_id, project_id = _resolve_path_scope(tenant=tenant, project=project)
    readiness = _require_application_ready(
        tenant=tenant_id,
        project=project_id,
        application_id=bundle_id,
    )
    spec = resolved_spec
    if spec is None:
        spec = await _resolve_bundle_spec_from_runtime(
            request=request,
            tenant=tenant_id,
            project=project_id,
            bundle_id=bundle_id,
        )
    if not spec:
        raise HTTPException(status_code=404, detail=f"Bundle '{bundle_id}' not found")

    storage_root = storage_for_spec(spec=spec, tenant=tenant_id, project=project_id, ensure=False)
    ui_root = await built_page_root(
        storage_root, page=ui_pages.MAIN_PAGE, application_generation=serving_generation(readiness),
    ) if storage_root else None

    if not ui_root or not ui_root.exists():
        if ui_root and not ui_root.name.startswith(".") and ui_pages.PAGES_DIRNAME in ui_root.parts:
            # This version has the page, and its folder is gone: no other version's page instead.
            raise HTTPException(status_code=503, detail={"code": "main_view_artifact_missing", "bundle_id": bundle_id})
        raise HTTPException(status_code=404, detail=f"Bundle '{bundle_id}' does not have a built UI")

    # Prevent path traversal
    ui_root = ui_root.resolve()
    target = _inside(ui_root, ui_root / path, "Invalid path")

    # Directory → try index.html
    if target.is_dir():
        target = target / "index.html"

    # A file of a page that came from a server of another version
    if not target.exists():
        other = await asyncio.to_thread(ui_pages.asset_of_another_build, storage_root, ui_pages.MAIN_PAGE, path)
        if other is not None:
            return FileResponse(
                str(other), headers={"Cache-Control": f"{cache_scope}, max-age=31536000, immutable"})

    status_code = 200
    if not target.exists():
        not_found_page = ui_root / "404.html"
        if html_context is not None and not_found_page.is_file():
            # A site that brings a 404.html is made of separate pages: an address that names no file is not found
            target, status_code = not_found_page, 404
        else:
            # Missing file → SPA fallback (client-side routing)
            target = ui_root / "index.html"
        if not target.exists():
            raise HTTPException(status_code=404, detail="Not found")

    # The file chosen instead of the one asked for may be a link, too
    _inside(ui_root, target, "Invalid path")

    # Site pages need a public base and runtime context on every HTML document;
    # regular app main views retain the historical index-only behavior.
    if target.name == "index.html" or (html_context is not None and target.suffix.lower() == ".html"):
        from fastapi.responses import HTMLResponse
        resolved_base = base_href or f"/api/integrations/static/{tenant}/{project}/{bundle_id}/"
        content = target.read_text(encoding="utf-8")
        content = _inject_kdcube_resize_reporter(content, base_href=resolved_base)
        if html_context is not None:
            content = _inject_application_site_context(content, html_context)
        return _index_html_response(content, request, cache_scope=cache_scope, status_code=status_code)

    rel_parts = target.relative_to(ui_root).parts
    if len(rel_parts) == 1:
        cache_control = "no-cache" if cache_scope == "public" else "private, no-cache"
    elif rel_parts[0] == "assets":
        cache_control = f"{cache_scope}, max-age=31536000, immutable"
    else:
        cache_control = f"{cache_scope}, max-age=3600"
    headers = {"Cache-Control": cache_control}

    return FileResponse(str(target), headers=headers)


@router.get("/static/{tenant}/{project}/{bundle_id}")
async def bundle_static_asset(
        tenant: str,
        project: str,
        bundle_id: str,
        request: Request,
        session: UserSession = Depends(require_auth(RequireUser())),
):
    return await serve_static_asset(tenant=tenant, project=project, bundle_id=bundle_id, request=request,
                                    session=session)

@router.get("/static/{tenant}/{project}/{bundle_id}/{path:path}")
async def bundle_static_asset(
        tenant: str,
        project: str,
        bundle_id: str,
        path: str,
        request: Request,
        session: UserSession = Depends(require_auth(RequireUser())),
):
    return await serve_static_asset(tenant=tenant, project=project, bundle_id=bundle_id, path=path, request=request,
                                    session=session)


# Public (no-auth) main-UI shell, mirroring /public/widgets. Serves the built
# SPA to anonymous visitors so a bundle's main view can be embedded on a public
# page (e.g. a landing site). The shell is not sensitive; data is still gated by
# the bundle's authed APIs, and the app resolves identity itself via /profile.
@router.get("/bundles/{tenant}/{project}/{bundle_id}/public/static")
async def bundle_static_asset_public(
        tenant: str,
        project: str,
        bundle_id: str,
        request: Request,
):
    return await serve_static_asset(
        tenant=tenant, project=project, bundle_id=bundle_id, request=request,
        base_href=f"/api/integrations/bundles/{tenant}/{project}/{bundle_id}/public/static/",
        cache_scope="public",
        session=_build_public_api_request_session(request),
    )


@router.get("/bundles/{tenant}/{project}/{bundle_id}/public/static/{path:path}")
async def bundle_static_asset_public_path(
        tenant: str,
        project: str,
        bundle_id: str,
        path: str,
        request: Request,
):
    return await serve_static_asset(
        tenant=tenant, project=project, bundle_id=bundle_id, path=path, request=request,
        base_href=f"/api/integrations/bundles/{tenant}/{project}/{bundle_id}/public/static/",
        cache_scope="public",
        session=_build_public_api_request_session(request),
    )


def _platform_chat_path() -> str:
    raw = str(get_settings().plain("proxy.route_prefix") or "/platform").strip()
    prefix = raw if raw.startswith("/") else f"/{raw}"
    prefix = prefix.rstrip("/") or "/"
    return "/chat" if prefix == "/" else f"{prefix}/chat"


async def _application_site_catalog(
    request: Request,
) -> ApplicationSiteCatalog:
    del request
    catalog = application_site_catalog_runtime.snapshot()
    if catalog is None:
        raise RuntimeError("application site catalog is not initialized")
    return catalog


def _application_site_path(path: str) -> str:
    """The part of the address after the site root, as the page sees it.

    A site is one page application: a sub-path that names no file is served
    the site's index.html and the page routes on it (a site that brings a
    404.html is served that page instead). The sub-path arrives in
    the injected site context, so the page reads it from there instead of
    parsing its own location against the public base. Root and the index
    document are the empty path.
    """

    value = str(path or "").strip("/")
    return "" if value in ("", "index.html") else value


def _redirect_to_site_host(target_host: str, path: str, request: Request) -> Response:
    """Sends a redirect host's request to the site's own host, with its path and query.

    The address leaves the scheme out, so the browser keeps the one it used: proc sees the proxy's, not the
    viewer's. Not stored anywhere: a shared cache that ignores the host would send the site's own visitors in a circle.
    """
    location = f"//{target_host}/{quote(path, safe='/')}"
    query = request.scope.get("query_string") or b""   # as sent: request.url reads a decoded ? in the path as a query
    if query:
        location += f"?{query.decode('latin-1')}"
    return RedirectResponse(url=location, status_code=301, headers={"Cache-Control": "no-store"})


async def _serve_application_site(
    *,
    request: Request,
    site_alias: str,
    path: str = "index.html",
    root_request: bool = False,
) -> Response:
    host = ""
    if not site_alias:
        # Root and clean paths are bound by the request host; an alias never is.
        try:
            host = request_site_host(request.scope.get("headers") or ())
        except SiteHostRefused as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        catalog = await _application_site_catalog(request)
        redirect_host = catalog.redirect_target(host)
        site = None if redirect_host else catalog.resolve(alias=site_alias, host=host)
        if site is None and site_alias:
            # A further name of a site answers its short paths, and nothing else of it.
            site = catalog.resolve_path_alias(alias=site_alias, path=path)
    except SiteRegistryError as exc:
        logger.error("Invalid application site registry: %s", exc)
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Failed to resolve application site")
        raise HTTPException(status_code=503, detail="Application site registry is unavailable") from exc

    if redirect_host:
        return _redirect_to_site_host(redirect_host, "" if root_request else path, request)

    if site is None:
        if not site_alias and root_request:
            return RedirectResponse(url=_platform_chat_path(), status_code=307)
        if not site_alias:
            raise HTTPException(status_code=404, detail="Application site path not found")
        raise HTTPException(status_code=404, detail=f"Application site '{site_alias}' not found")

    operation = site.operation_for(path)
    if operation:
        # A short path of the site: the same call as the operation's full public address, on the
        # same request, so its own visibility, limits and query apply. Before the site's sign-in
        # check, because the operation is public at its full address too, and may be the sign-in page.
        return await _call_bundle_op_limited(
            tenant=catalog.tenant,
            project=catalog.project,
            bundle_id=site.application_id,
            payload=BundleSuggestionsRequest(),
            uploaded_files=[],
            request=request,
            operation=operation,
            route="public",
            session=_build_public_api_request_session(request),
        )

    public_base = f"/sites/{site.alias}/" if site_alias else "/"
    if site.auth_mode == SITE_AUTH_PLATFORM_SESSION:
        # Return to the public address, not the proxied one proc sees. The
        # router hands over the decoded sub-path, so encode it again: a literal
        # ?, # or % must stay part of the path in the sign-in `next`.
        sub_path = str(path or "").lstrip("/") if _application_site_path(path) else ""
        sign_in = enforce_platform_session_user(
            request,
            _build_public_api_request_session(request),
            return_path=public_base + quote(sub_path, safe="/"),
        )
        if sign_in is not None:
            return sign_in

    if site.target is None or not site.target.path:
        raise HTTPException(
            status_code=503,
            detail=f"Application site owner '{site.application_id}' is unavailable",
        )
    site_spec = running_site_spec(catalog, site)

    try:
        return await serve_static_asset(
            tenant=catalog.tenant,
            project=catalog.project,
            bundle_id=site.application_id,
            path=path or "index.html",
            request=request,
            base_href=public_base,
            cache_scope="private" if site.auth_mode == SITE_AUTH_PLATFORM_SESSION else "public",
            html_context={
                "schema_version": 1,
                "tenant": catalog.tenant,
                "project": catalog.project,
                "application_id": site.application_id,
                "site_alias": site.alias,
                "public_base": public_base,
                "site_path": _application_site_path(path),
                "catalog_revision": catalog.revision,
            },
            resolved_spec=site_spec,
            session=_build_public_api_request_session(request),
        )
    except ApplicationNotReadyError as exc:
        return application_site_wait_response(snapshot=exc.snapshot)


@router.get("/site-root")
async def application_site_landing(request: Request):
    return await _serve_application_site(
        request=request,
        site_alias="",
        root_request=True,
    )


@router.get("/site-root/{path:path}")
async def application_site_landing_path(path: str, request: Request):
    return await _serve_application_site(
        request=request,
        site_alias="",
        path=path,
    )


_SITE_DISCOVERY_HEADERS = {"Cache-Control": "no-store"}


def _site_discovery_not_found() -> JSONResponse:
    # One answer for every site that is not discoverable (unknown alias,
    # disabled, not opted in, no target), so the route cannot tell them apart.
    return JSONResponse({"detail": "Not found"}, status_code=404, headers=_SITE_DISCOVERY_HEADERS)


@router.get("/sites/{site_alias}/.well-known/application")
async def application_site_discovery(site_alias: str, request: Request):
    """Public routing coordinates of an application site that opts in to discovery.

    A client given only a site's address (``/sites/{alias}``) learns which
    tenant, project and application serve it, and the path of the public MCP
    endpoint the site declares, on the same origin. The answer is the routing
    that endpoint's own address already exposes; it names no person, session, version or
    other site. It is answered before the site's sign-in check, reads no
    cookie or token, never redirects and is never cached. Only a site that
    declares ``ui.main_view.site.discovery.mcp_endpoint`` answers; every other
    alias gets the same 404.
    """

    try:
        catalog = await _application_site_catalog(request)
        site = catalog.resolve(alias=site_alias)
    except SiteRegistryError as exc:
        logger.error("Invalid application site registry: %s", exc)
        return JSONResponse(
            {"detail": "Application site registry is unavailable"},
            status_code=503,
            headers=_SITE_DISCOVERY_HEADERS,
        )
    except Exception:
        logger.exception("Failed to resolve application site for discovery")
        return JSONResponse(
            {"detail": "Application site registry is unavailable"},
            status_code=503,
            headers=_SITE_DISCOVERY_HEADERS,
        )

    if site is None or not site.discovery_mcp_endpoint or site.target is None or not site.target.path:
        return _site_discovery_not_found()

    tenant = catalog.tenant
    project = catalog.project
    return JSONResponse(
        {
            "schema_version": 1,
            "tenant": tenant,
            "project": project,
            "application_id": site.application_id,
            "site_alias": site.alias,
            "mcp_endpoint_path": (
                f"/api/integrations/bundles/{tenant}/{project}/{site.application_id}"
                f"/public/mcp/{site.discovery_mcp_endpoint}"
            ),
        },
        headers=_SITE_DISCOVERY_HEADERS,
    )


@router.get("/sites/{site_alias}")
async def application_site_root(site_alias: str, request: Request):
    return await _serve_application_site(
        request=request,
        site_alias=site_alias,
    )


@router.get("/sites/{site_alias}/{path:path}")
async def application_site_path(site_alias: str, path: str, request: Request):
    return await _serve_application_site(
        request=request,
        site_alias=site_alias,
        path=path,
    )


@router.post("/bundles/{tenant}/{project}/{bundle_id}/public/{operation}")
async def call_bundle_op_public(
        tenant: str,
        project: str,
        bundle_id: str,
        operation: str,
        request: Request,
):
    """
    Public (no authentication required) bundle operation endpoint.
    The bundle method must declare @api(route="public", ...) to be accessible.
    """
    payload, uploaded_files = await _parse_bundle_request_payload(request)
    return await _call_bundle_op_limited(
        tenant=tenant,
        project=project,
        bundle_id=bundle_id,
        payload=payload,
        uploaded_files=uploaded_files,
        request=request,
        operation=operation,
        route="public",
        session=_build_public_api_request_session(request),
    )


@router.api_route("/bundles/{tenant}/{project}/{bundle_id}/public/{operation}", methods=["GET", "HEAD"])
async def call_bundle_op_public_get(
        tenant: str,
        project: str,
        bundle_id: str,
        operation: str,
        request: Request,
):
    payload = BundleSuggestionsRequest()
    return await _call_bundle_op_limited(
        tenant=tenant,
        project=project,
        bundle_id=bundle_id,
        payload=payload,
        uploaded_files=[],
        request=request,
        operation=operation,
        route="public",
        session=_build_public_api_request_session(request),
    )


@router.post("/bundles/{tenant}/{project}/{bundle_id}/operations/{operation}")
async def call_bundle_op(
        tenant: str,
        project: str,
        bundle_id: str,
        operation: str,
        request: Request,
        # Operations require an authenticated registered user; role requirements
        # come ONLY from the operation's declared visibility (enforced in
        # _call_bundle_op_inner). Undeclared visibility means no role
        # restriction, so no admin default is injected here.
        session: UserSession = Depends(auth_without_pressure([RequireUser()])),
):
    """
    Load (or reuse singleton) bundle instance and call its operation (e.g. suggestions()).
    Returns generic JSON from the bundle.
    """
    payload, uploaded_files = await _parse_bundle_request_payload(request)
    return await _call_bundle_op_limited(
        tenant=tenant,
        project=project,
        bundle_id=bundle_id,
        payload=payload,
        uploaded_files=uploaded_files,
        request=request,
        operation=operation,
        route="operations",
        session=session,
    )


async def _bundle_operation_csrf_token(
        *,
        tenant: str,
        project: str,
        bundle_id: Optional[str],
        operation: str,
        request: Request,
        session: UserSession,
) -> JSONResponse:
    """Mint a token only when the resolved operation opts into CSRF checks; a slow one is logged by phase."""

    phases: Dict[str, float] = {"start": time.monotonic()}
    outcome = "error"
    try:
        response = await _bundle_operation_csrf_token_phases(
            tenant=tenant, project=project, bundle_id=bundle_id, operation=operation, request=request,
            session=session, phases=phases,
        )
        outcome = "ok"
        return response
    except HTTPException as exc:
        outcome = f"http_{int(exc.status_code)}"
        raise
    finally:
        _log_slow_request_phases(phases, request=request, names=CSRF_PHASES, kind="csrf",
                                 bundle_id=str(bundle_id or ""), operation=str(operation or ""), outcome=outcome)


async def _bundle_operation_csrf_token_phases(
        *,
        tenant: str,
        project: str,
        bundle_id: Optional[str],
        operation: str,
        request: Request,
        session: UserSession,
        phases: Dict[str, float],
) -> JSONResponse:
    workflow, spec_resolved, tenant_id, project_id, _comm_context = _unpack_loaded_bundle_workflow(
        await _load_bundle_workflow(
            tenant=tenant,
            project=project,
            bundle_id=bundle_id,
            payload=BundleSuggestionsRequest(),
            request=request,
            session=session,
            phases=phases,
        )
    )
    endpoint_spec, allowed_methods = resolve_bundle_api_endpoint(
        workflow,
        alias=operation,
        http_method="POST",
        route="operations",
        bundle_id=spec_resolved.id,
    )
    if endpoint_spec is None:
        if allowed_methods:
            raise HTTPException(
                status_code=405,
                detail=f"Bundle operation {operation} does not support POST. Allowed: {', '.join(allowed_methods)}",
            )
        raise HTTPException(status_code=404, detail=f"Bundle does not support operation {operation}")
    props = await store_read_bundle_props_from_authority(
        tenant=tenant_id,
        project=project_id,
        bundle_id=spec_resolved.id,
    ) or {}
    _mark_peer_phase(phases, "props")
    endpoint_spec = apply_api_overrides(endpoint_spec, props)
    endpoint_auth = provider_surface_auth(
        props,
        "api",
        alias=endpoint_spec.alias,
        http_method=endpoint_spec.http_method,
        route=endpoint_spec.route,
    )
    _ensure_operations_session_authorized(session)
    if not _endpoint_visible(endpoint_spec.user_types, endpoint_spec.roles, session, endpoint_auth):
        raise HTTPException(status_code=403, detail=f"Bundle operation {operation} is not visible to this user")
    if not is_bundle_enabled(props) or not is_api_enabled(props, endpoint_spec):
        raise HTTPException(status_code=404, detail=f"Bundle operation {operation} is not available")

    required = bool(endpoint_spec.csrf and request_uses_cookie_auth(request))
    payload: dict[str, Any] = {
        "csrf_required": required,
        "bundle_id": spec_resolved.id,
        "operation": endpoint_spec.alias,
    }
    if required:
        subject = authenticated_session_subject(session)
        if not subject:
            raise HTTPException(status_code=403, detail="Authenticated user identity is required.")
        try:
            payload["csrf_token"] = await mint_request_operation_csrf_token(
                request,
                subject=subject,
                tenant=tenant_id,
                project=project_id,
                bundle_id=spec_resolved.id,
                operation=endpoint_spec.alias,
                method="POST",
            )
        except Exception:
            logger.exception(
                "[operation-csrf] token mint failed tenant=%s project=%s bundle=%s operation=%s",
                tenant_id,
                project_id,
                spec_resolved.id,
                endpoint_spec.alias,
            )
            raise HTTPException(status_code=503, detail="Operation CSRF protection is unavailable.")
        payload["expires_in"] = OPERATION_CSRF_TTL_SECONDS
    _mark_peer_phase(phases, "mint")
    return JSONResponse(
        payload,
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


@router.get("/bundles/{tenant}/{project}/{bundle_id}/operations/{operation}/csrf")
async def get_bundle_operation_csrf_token(
        tenant: str,
        project: str,
        bundle_id: str,
        operation: str,
        request: Request,
        session: UserSession = Depends(auth_without_pressure([RequireUser()])),
):
    return await _bundle_operation_csrf_token(
        tenant=tenant,
        project=project,
        bundle_id=bundle_id,
        operation=operation,
        request=request,
        session=session,
    )


@router.get("/bundles/{tenant}/{project}/operations/{operation}/csrf")
async def get_default_bundle_operation_csrf_token(
        tenant: str,
        project: str,
        operation: str,
        request: Request,
        session: UserSession = Depends(auth_without_pressure([RequireUser()])),
):
    return await _bundle_operation_csrf_token(
        tenant=tenant,
        project=project,
        bundle_id=None,
        operation=operation,
        request=request,
        session=session,
    )


@router.post("/bundles/{tenant}/{project}/operations/{operation}")
async def call_bundle_op_default(
        tenant: str,
        project: str,
        operation: str,
        request: Request,
        session: UserSession = Depends(auth_without_pressure([RequireUser()])),
):
    payload, uploaded_files = await _parse_bundle_request_payload(request)
    return await _call_bundle_op_limited(
        tenant=tenant,
        project=project,
        bundle_id=None,
        payload=payload,
        uploaded_files=uploaded_files,
        request=request,
        operation=operation,
        route="operations",
        session=session,
    )


@router.get("/bundles/{tenant}/{project}/{bundle_id}")
async def get_bundle_interface(
        tenant: str,
        project: str,
        bundle_id: str,
        request: Request,
        session: UserSession = Depends(require_auth(RequireUser())),
):
    payload = BundleSuggestionsRequest()
    workflow, spec_resolved, tenant_id, project_id, _comm_context = _unpack_loaded_bundle_workflow(
        await _load_bundle_workflow(
            tenant=tenant,
            project=project,
            bundle_id=bundle_id,
            payload=payload,
            request=request,
            session=session,
        )
    )
    manifest = discover_bundle_interface_manifest(workflow, bundle_id=spec_resolved.id)
    props = _authoritative_bundle_props(
        tenant=tenant_id,
        project=project_id,
        bundle_id=spec_resolved.id,
    )
    workflow_props = await _apply_rest_bundle_props_to_workflow(workflow=workflow, props=props)
    visible_widgets = _visible_widget_specs(manifest, session, props=workflow_props)
    visible_apis = _visible_api_specs(manifest, session, props=workflow_props)
    visible_mcp_endpoints = _visible_mcp_specs(manifest, session, props=workflow_props)
    visible_data_bus_handlers = [
        spec for spec in manifest.data_bus_handlers
        if _endpoint_visible(spec.user_types, spec.roles, session)
    ]
    return {
        "status": "ok",
        "tenant": tenant_id,
        "project": project_id,
        "bundle_id": spec_resolved.id,
        "ui_widgets": [
            {
                "alias": spec.alias,
                "icon": spec.icon,
                "user_types": list(spec.user_types),
                "roles": list(spec.roles),
            }
            for spec in visible_widgets
        ],
        "api_endpoints": [
            {
                "alias": spec.alias,
                "http_method": spec.http_method,
                "route": spec.route,
                "user_types": list(spec.user_types),
                "roles": list(spec.roles),
            }
            for spec in visible_apis
        ],
        "mcp_endpoints": [
            {
                "alias": spec.alias,
                "route": spec.route,
                "transport": spec.transport,
            }
            for spec in visible_mcp_endpoints
        ],
        "ui_main": (
            {"method_name": manifest.ui_main.method_name}
            if manifest.ui_main
            else None
        ),
        "on_message": (
            {"method_name": manifest.on_message.method_name}
            if manifest.on_message
            else None
        ),
        "on_job": (
            {"method_name": manifest.on_job.method_name}
            if manifest.on_job
            else None
        ),
        "scheduled_jobs": [_cron_spec_descriptor(s, props=workflow_props) for s in manifest.scheduled_jobs],
        "data_bus_handlers": [
            {
                "subject": spec.subject,
                "partition_by": spec.partition_by,
                "ordering": spec.ordering,
                "idempotency": spec.idempotency,
                "user_types": list(spec.user_types),
                "roles": list(spec.roles),
            }
            for spec in visible_data_bus_handlers
        ],
        "authority_providers": [
            _authority_provider_spec_descriptor(spec)
            for spec in manifest.authority_providers
        ],
    }


@router.get("/bundles/{tenant}/{project}/{bundle_id}/widgets")
async def list_bundle_widgets(
        tenant: str,
        project: str,
        bundle_id: str,
        request: Request,
        session: UserSession = Depends(require_auth(RequireUser())),
):
    payload = BundleSuggestionsRequest()
    workflow, spec_resolved, tenant_id, project_id, _comm_context = _unpack_loaded_bundle_workflow(
        await _load_bundle_workflow(
            tenant=tenant,
            project=project,
            bundle_id=bundle_id,
            payload=payload,
            request=request,
            session=session,
        )
    )
    manifest = discover_bundle_interface_manifest(workflow, bundle_id=spec_resolved.id)
    props = _authoritative_bundle_props(
        tenant=tenant_id,
        project=project_id,
        bundle_id=spec_resolved.id,
    )
    workflow_props = await _apply_rest_bundle_props_to_workflow(workflow=workflow, props=props)
    return {
        "status": "ok",
        "tenant": tenant_id,
        "project": project_id,
        "bundle_id": spec_resolved.id,
        "ui_widgets": [
            {
                "alias": spec.alias,
                "icon": spec.icon,
                "user_types": list(spec.user_types),
                "roles": list(spec.roles),
            }
            for spec in _visible_widget_specs(manifest, session, props=workflow_props)
        ],
    }


async def _fetch_bundle_widget_payload(
        *,
        tenant: str,
        project: str,
        bundle_id: str,
        widget_alias: str,
        request: Request,
        session: UserSession,
        widget_path: str = "",
):
    payload = BundleSuggestionsRequest()
    workflow, spec_resolved, tenant_id, project_id, comm_context = _unpack_loaded_bundle_workflow(
        await _load_bundle_workflow(
            tenant=tenant,
            project=project,
            bundle_id=bundle_id,
            payload=payload,
            request=request,
            session=session,
        )
    )
    manifest = discover_bundle_interface_manifest(workflow, bundle_id=spec_resolved.id)
    props = _authoritative_bundle_props(
        tenant=tenant_id,
        project=project_id,
        bundle_id=spec_resolved.id,
    )
    workflow_props = await _apply_rest_bundle_props_to_workflow(workflow=workflow, props=props)
    widget_spec = _resolve_widget_spec(
        manifest,
        alias=widget_alias,
    )
    if widget_spec is None:
        retry = await _reload_widget_manifest_after_miss(
            tenant=tenant,
            project=project,
            bundle_id=bundle_id,
            widget_alias=widget_alias,
            request=request,
            session=session,
            spec_resolved=spec_resolved,
            manifest=manifest,
        )
        if retry is not None:
            (
                workflow,
                spec_resolved,
                tenant_id,
                project_id,
                comm_context,
                manifest,
                props,
                workflow_props,
                widget_spec,
            ) = retry
    if widget_spec is None:
        _log_bundle_widget_lookup_mismatch(
            tenant_id=tenant_id,
            project_id=project_id,
            requested_bundle_id=bundle_id,
            spec_resolved=spec_resolved,
            widget_alias=widget_alias,
            workflow=workflow,
        )
        raise HTTPException(status_code=404, detail=f"Bundle does not define widget {widget_alias}")

    if not is_bundle_enabled(workflow_props):
        raise HTTPException(status_code=404, detail=f"Bundle {spec_resolved.id} is disabled")
    if not _bundle_allowed_for_session(manifest, session, props=workflow_props):
        raise HTTPException(status_code=403, detail=f"Bundle {spec_resolved.id} is not visible to this user")
    widget_spec = apply_widget_overrides(widget_spec, workflow_props)
    widget_auth = provider_surface_auth(workflow_props, "widget", alias=widget_spec.alias)
    if not _endpoint_visible(widget_spec.user_types, widget_spec.roles, session, widget_auth):
        raise HTTPException(status_code=403, detail=f"Bundle widget {widget_alias} is not visible to this user")
    if not is_widget_enabled(workflow_props, widget_spec):
        raise HTTPException(status_code=404, detail=f"Bundle widget {widget_alias} is not available")

    widget_static_cfg = None
    if not _static_widget_explicitly_disabled(workflow_props, widget_alias=widget_spec.alias):
        widget_static_cfg = _static_widget_config(workflow_props, widget_alias=widget_spec.alias)
    if widget_static_cfg:
        result = [_static_widget_iframe_html(
            tenant=tenant_id,
            project=project_id,
            bundle_id=spec_resolved.id,
            widget_alias=widget_spec.alias,
            widget_path=widget_path,
        )]
        return {
            "status": "ok",
            "tenant": tenant_id,
            "project": project_id,
            "bundle_id": spec_resolved.id,
            "widget": {
                "alias": widget_spec.alias,
                "icon": widget_spec.icon,
                "user_types": list(widget_spec.user_types),
                "roles": list(widget_spec.roles),
            },
            widget_alias: result,
        }

    try:
        fn = getattr(workflow, widget_spec.method_name)
        extra = _with_implicit_bundle_kwargs(
            _get_query_kwargs(request),
            user_id=session.user_id or session.fingerprint,
            fingerprint=session.fingerprint,
        )
        cleaned_widget_path = str(widget_path or "").lstrip("/")
        if cleaned_widget_path:
            extra.setdefault("widget_path", cleaned_widget_path)
            extra.setdefault("path", cleaned_widget_path)
        runtime_comm = _resolve_bound_runtime_comm(workflow=workflow, comm_context=comm_context)
        with bind_current_request_context(comm_context, comm=runtime_comm), app_errors(widget_spec.errors):
            result = await _invoke_bundle_callable(fn, **extra)
    except HTTPException:
        raise
    except ApplicationNotReadyError:
        raise
    except Exception as e:
        _raise_if_evicted_generation(
            e,
            tenant=tenant_id,
            project=project_id,
            application_id=spec_resolved.id,
        )
        logger.exception(
            "Bundle widget failed tenant=%s project=%s bundle=%s widget=%s method=%s",
            tenant_id,
            project_id,
            spec_resolved.id,
            widget_alias,
            widget_spec.method_name,
        )
        raise HTTPException(status_code=500, detail=failed_answer(f"{widget_alias}()"))
    return {
        "status": "ok",
        "tenant": tenant_id,
        "project": project_id,
        "bundle_id": spec_resolved.id,
        "widget": {
            "alias": widget_spec.alias,
            "icon": widget_spec.icon,
            "user_types": list(widget_spec.user_types),
            "roles": list(widget_spec.roles),
        },
        widget_alias: result,
    }


def _log_bundle_widget_lookup_mismatch(
        *,
        tenant_id: str,
        project_id: str,
        requested_bundle_id: str | None,
        spec_resolved: Any,
        widget_alias: str,
        workflow: Any,
) -> None:
    spec = BundleSpec(
        id=spec_resolved.id,
        path=spec_resolved.path,
        module=spec_resolved.module,
        singleton=bool(spec_resolved.singleton),
    )
    cached_manifest = get_cached_manifest(spec)
    manifest = discover_bundle_interface_manifest(workflow, bundle_id=spec_resolved.id)
    raw_widget_members: list[dict[str, Any]] = []
    try:
        from kdcube_ai_app.infra.plugin.bundle_loader import UI_WIDGET_ATTR

        for name, member in inspect.getmembers(workflow.__class__, predicate=callable):
            attr = getattr(member, UI_WIDGET_ATTR, None)
            if attr is None:
                continue
            raw_widget_members.append(
                {
                    "method": name,
                    "alias": getattr(attr, "alias", None),
                    "attr_type": type(attr).__name__,
                    "attr_module": type(attr).__module__,
                    "attr_is_current_ui_widget_spec": isinstance(attr, UIWidgetSpec),
                }
            )
    except Exception:
        raw_widget_members = [{"error": traceback.format_exc(limit=2)}]
    logger.error(
        "Bundle widget lookup mismatch: tenant=%s project=%s requested_bundle=%s "
        "resolved_bundle=%s widget=%s path=%s module=%s singleton=%s "
        "workflow_class=%s workflow_module=%s workflow_file=%s "
        "manifest_widgets=%s cached_manifest_widgets=%s raw_widget_members=%s pid=%s",
        tenant_id,
        project_id,
        requested_bundle_id,
        spec_resolved.id,
        widget_alias,
        spec_resolved.path,
        spec_resolved.module,
        bool(spec_resolved.singleton),
        workflow.__class__.__name__,
        workflow.__class__.__module__,
        inspect.getsourcefile(workflow.__class__),
        [spec.alias for spec in manifest.ui_widgets],
        [spec.alias for spec in cached_manifest.ui_widgets] if cached_manifest is not None else None,
        raw_widget_members,
        os.getpid(),
    )


def _static_widget_iframe_html(
        *,
        tenant: str,
        project: str,
        bundle_id: str,
        widget_alias: str,
        widget_path: str = "",
) -> str:
    cleaned_path = str(widget_path or "index.html").strip().lstrip("/") or "index.html"
    src = (
        f"/api/integrations/bundles/{tenant}/{project}/{bundle_id}"
        f"/widgets/{widget_alias}/{cleaned_path}"
    )
    return (
        "<!doctype html><html><head><meta charset=\"utf-8\">"
        "<style>html,body,#root{margin:0;width:100%;height:100%;overflow:hidden}"
        "iframe{width:100%;height:100%;border:0;display:block}</style>"
        f"{_KDCUBE_RESIZE_REPORTER_SCRIPT}"
        "<script>"
        "(function(){"
        "var frame=null;"
        "var minTrustedViewportWidth=280;"
        "var seq=0;"
        "var debugEnabled=false;"
        "try{debugEnabled=/[?&]kdcube_resize_debug=1(?:&|$)/.test(window.location.search)||(window.localStorage&&window.localStorage.getItem('kdcube.resize.debug')==='1');}catch(e){}"
        "function debug(label,payload){if(!debugEnabled||!window.console||!console.debug){return;}console.debug('[kdcube-resize-wrapper]',label,payload||{});}"
        "function num(value){var n=Number(value);return isFinite(n)&&n>0?Math.ceil(n):0;}"
        "function ownSize(){"
        "var d=document.documentElement,b=document.body;"
        "var viewportWidth=Math.max(window.innerWidth||0,d?d.clientWidth:0,b?b.clientWidth:0);"
        "var contentWidth=Math.max(d?d.scrollWidth:0,d?d.offsetWidth:0,b?b.scrollWidth:0,b?b.offsetWidth:0);"
        "return {"
        "width:(contentWidth>viewportWidth+1)?contentWidth:0,"
        "contentWidth:contentWidth,"
        "viewportWidth:viewportWidth,"
        "trustedViewport:viewportWidth>=minTrustedViewportWidth,"
        "height:Math.max(d?d.scrollHeight:0,d?d.offsetHeight:0,d?d.clientHeight:0,b?b.scrollHeight:0,b?b.offsetHeight:0,b?b.clientHeight:0)"
        "};"
        "}"
        "function postResize(width,height){"
        "var size=ownSize();"
        "if(size.trustedViewport===false){debug('skip:untrusted-viewport',size);return;}"
        "var requestedWidth=Math.max(num(width),size.width);"
        "var message={type:'kdcube-resize',height:Math.max(num(height),size.height),width:requestedWidth,contentWidth:Math.max(requestedWidth,size.contentWidth),viewportWidth:size.viewportWidth,seq:++seq,reason:'static-widget-wrapper',minTrustedViewportWidth:minTrustedViewportWidth};"
        "debug('post',message);"
        "window.parent.postMessage(message,'*');"
        "}"
        "function applyChildSize(data){"
        "var h=num(data&&data.height),w=num(data&&data.width);"
        "if(h&&frame){frame.style.height=h+'px';}"
        "if(w&&frame){frame.style.minWidth=w+'px';}"
        "postResize(w,h);"
        "}"
        "function reportSameOriginFrame(){"
        "if(!frame){postResize(0,0);return;}"
        "try{"
        "var doc=frame.contentDocument||frame.contentWindow.document;"
        "var d=doc.documentElement,b=doc.body;"
        "var viewportWidth=Math.max(frame.clientWidth||0,d?d.clientWidth:0,b?b.clientWidth:0);"
        "var contentWidth=Math.max(d?d.scrollWidth:0,d?d.offsetWidth:0,b?b.scrollWidth:0,b?b.offsetWidth:0);"
        "applyChildSize({"
        "width:(contentWidth>viewportWidth+1)?contentWidth:0,"
        "height:Math.max(d?d.scrollHeight:0,d?d.offsetHeight:0,d?d.clientHeight:0,b?b.scrollHeight:0,b?b.offsetHeight:0,b?b.clientHeight:0)"
        "});"
        "}catch(e){postResize(0,0);}"
        "}"
        "window.addEventListener('DOMContentLoaded',function(){"
        "frame=document.getElementById('widget-frame');"
        "if(frame){frame.addEventListener('load',reportSameOriginFrame);}"
        "postResize(0,0);"
        "});"
        "window.addEventListener('resize',function(){postResize(0,0);},{passive:true});"
        "window.addEventListener('message',function(event){"
        "var data=event.data||{};"
        "if(data.type==='CONFIG_REQUEST'&&frame&&event.source===frame.contentWindow){window.parent.postMessage(data,'*');return;}"
        "if(data.type==='kdcube-resize'&&frame&&event.source===frame.contentWindow){applyChildSize(data);return;}"
        "if((data.type==='CONN_RESPONSE'||data.type==='CONFIG_RESPONSE')&&frame&&frame.contentWindow){frame.contentWindow.postMessage(data,'*');}"
        "});"
        "setTimeout(function(){postResize(0,0);},0);"
        "setTimeout(function(){postResize(0,0);},250);"
        "})();"
        "</script>"
        "</head><body><div id=\"root\">"
        f"<iframe id=\"widget-frame\" src=\"{html.escape(src, quote=True)}\" title=\"{html.escape(widget_alias, quote=True)}\"></iframe>"
        "</div></body></html>"
    )


_DEPLOYED_STATIC_WIDGET_MISS = object()


@dataclass(frozen=True)
class WidgetBuildRoot:
    """A widget's build directory (it holds ``index.html`` and ``assets/``), after the widget's checks passed.

    With ``storage_root`` and ``page``, a file it lacks is looked for in the page's other builds.
    """

    path: Path
    storage_root: Path | None = None
    page: str = ""


def _deployed_widget_unavailable(
        *,
        bundle_id: str,
        widget_alias: str,
        state: str,
        reason: str | None = None,
) -> HTTPException:
    detail = {
        "type": "application_not_ready",
        "application_id": bundle_id,
        "state": state,
        "retryable": True,
        "widget_alias": widget_alias,
    }
    if reason:
        detail["reason"] = reason
    return HTTPException(
        status_code=503,
        detail=detail,
        headers={"Retry-After": "2"},
    )


def _serving_source_generation(request: Request, entry: Any) -> str:
    """The generation this process expects the deployed widget to carry.

    The registry entry's declared coordinates give it in every process
    (``source_generation_for_spec``). A process whose lifecycle prepared an
    activation whose commit came only from a reload request holds that
    activation's generation, which the descriptor cannot give.
    """
    lifecycle = getattr(getattr(getattr(request, "app", None), "state", None), "application_lifecycle", None)
    reader = getattr(lifecycle, "loaded_source_diagnostic", None)
    loaded = reader(str(getattr(entry, "id", "") or "")) if callable(reader) else None
    prepared = str((loaded or {}).get("source_generation") or "")
    return prepared or source_generation_for_spec(entry)


async def _try_serve_deployed_static_widget_app(
        *,
        tenant: str,
        project: str,
        bundle_id: str,
        widget_alias: str,
        widget_path: str,
        request: Request,
        session: UserSession,
        public: bool = False,
        application_generation: str | None = None,
        present_generation: str | None = None,
        asset_root_only: bool = False,
):
    """Serve a predeployed widget without importing or instantiating the app.

    Each version has a record of its own. ``application_generation`` is the prepared version whose pages must be there;
    without it every record that doesn't match is a miss, and ``present_generation`` names the version that still
    answers while another one is prepared. With ``asset_root_only`` every check above the file lookup runs unchanged, and the widget's
    build root is returned (``WidgetBuildRoot``) instead of a file, for the asset route.

    A miss falls back to the legacy loader. A manifest policy denial remains a
    denial and never falls through to a less restrictive path.
    """
    from kdcube_ai_app.infra.plugin.bundle_storage import bundle_storage_dir

    tenant_id, project_id = _resolve_path_scope(tenant=tenant, project=project)
    registry = await load_registry(_get_app_redis(request), tenant_id, project_id)
    entry = (registry.bundles or {}).get(bundle_id)
    if entry is None:
        return _DEPLOYED_STATIC_WIDGET_MISS

    storage_root = bundle_storage_dir(
        bundle_id=bundle_id,
        tenant=tenant_id,
        project=project_id,
        ensure=False,
    )
    manifest = await load_deployment_manifest(storage_root, application_generation or present_generation)
    if manifest is None:
        if application_generation:
            raise _deployed_widget_unavailable(
                bundle_id=bundle_id,
                widget_alias=widget_alias,
                state="widget_artifact_missing",
            )
        return _DEPLOYED_STATIC_WIDGET_MISS
    if (
        manifest.schema_version != 1
        or manifest.tenant != tenant_id
        or manifest.project != project_id
        or manifest.bundle_id != bundle_id
        or manifest.source_generation != _serving_source_generation(request, entry)
    ):
        if application_generation:
            raise _deployed_widget_unavailable(
                bundle_id=bundle_id,
                widget_alias=widget_alias,
                state="widget_artifact_stale",
                reason="deployment_manifest_mismatch",
            )
        return _DEPLOYED_STATIC_WIDGET_MISS
    if (
        application_generation
        and manifest.application_generation != application_generation
    ):
        raise _deployed_widget_unavailable(
            bundle_id=bundle_id,
            widget_alias=widget_alias,
            state="widget_artifact_stale",
            reason="application_generation_mismatch",
        )

    props = await store_read_bundle_props_from_authority(
        tenant=tenant_id,
        project=project_id,
        bundle_id=bundle_id,
    ) or {}
    live_props_fingerprint = props_fingerprint(props)
    if manifest.props_fingerprint != live_props_fingerprint:
        if application_generation:
            # The properties changed after the app was prepared. A write that published no
            # update (a descriptor file edited in place) would leave the page refused until a
            # reload; ask once, across processes, for the app to be prepared again.
            await request_properties_reprepare(
                _get_app_redis(request),
                tenant=tenant_id,
                project=project_id,
                bundle_id=bundle_id,
                props_fingerprint=live_props_fingerprint,
            )
            if application_readiness_registry.serving_version(
                tenant=tenant_id, project=project_id, application_id=bundle_id
            ) is not None:
                # The version that serves answers, and decides who may see the page by the settings of now.
                return _DEPLOYED_STATIC_WIDGET_MISS
            raise _deployed_widget_unavailable(
                bundle_id=bundle_id,
                widget_alias=widget_alias,
                state="widget_artifact_stale",
                reason="application_properties_mismatch",
            )
        return _DEPLOYED_STATIC_WIDGET_MISS

    widget = manifest.widgets.get(widget_alias)
    if widget is None:
        return _DEPLOYED_STATIC_WIDGET_MISS
    if not manifest.bundle_enabled:
        raise HTTPException(status_code=404, detail=f"Bundle {bundle_id} is disabled")
    if not _raw_roles_visible(manifest.bundle_allowed_roles, session):
        raise HTTPException(status_code=403, detail=f"Bundle {bundle_id} is not visible to this user")
    if not _endpoint_visible(widget.user_types, widget.roles, session, widget.auth):
        raise HTTPException(status_code=403, detail=f"Bundle widget {widget_alias} is not visible to this user")
    if not widget.enabled:
        raise HTTPException(status_code=404, detail=f"Bundle widget {widget_alias} is not available")
    if not widget.static:
        return _DEPLOYED_STATIC_WIDGET_MISS
    if not widget.artifact_relpath:
        if application_generation:
            raise _deployed_widget_unavailable(
                bundle_id=bundle_id,
                widget_alias=widget_alias,
                state="widget_artifact_missing",
            )
        return _DEPLOYED_STATIC_WIDGET_MISS

    if asset_root_only:
        try:
            ui_root, _index = await resolve_deployed_widget_target(
                storage_root,
                artifact_relpath=widget.artifact_relpath,
                widget_path="index.html",
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid widget path") from exc
        return WidgetBuildRoot(ui_root, storage_root, ui_pages.widget_page(widget.alias))

    try:
        ui_root, target = await resolve_deployed_widget_target(
            storage_root,
            artifact_relpath=widget.artifact_relpath,
            widget_path=widget_path,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid widget path") from exc
    if target.name == "index.html":
        other = await asyncio.to_thread(
            _widget_asset_of_another_build, storage_root, ui_root, widget.alias, widget_path)
        target = other or target
    else:
        other = None
    if not await deployed_widget_target_is_file(target):
        if application_generation:
            raise _deployed_widget_unavailable(
                bundle_id=bundle_id,
                widget_alias=widget_alias,
                state="widget_artifact_missing",
            )
        return _DEPLOYED_STATIC_WIDGET_MISS

    delivery_headers = {
        "X-KDCube-Widget-Delivery": "deployed",
        "X-KDCube-App-Deployment": manifest.deployment_signature[:16],
    }
    if target.name == "index.html":
        base_route = "public/widgets" if public else "widgets"
        base_href = f"/api/integrations/bundles/{tenant}/{project}/{bundle_id}/{base_route}/{widget.alias}/"
        content = await read_deployed_widget_text(target)
        content = _inject_kdcube_resize_reporter(content, base_href=base_href)
        return _index_html_response(
            content,
            request,
            extra_headers={
                **delivery_headers,
                "Cache-Control": "no-cache" if public else "private, no-cache",
            },
        )

    rel_parts = target.relative_to(ui_root).parts if other is None else ("assets",)
    cache_scope = "public" if public else "private"
    headers = {**delivery_headers, "Cache-Control": f"{cache_scope}, max-age=3600"}
    if rel_parts and rel_parts[0] == "assets":
        headers["Cache-Control"] = f"{cache_scope}, max-age=31536000, immutable"
    return FileResponse(str(target), headers=headers)


def _widget_asset_of_another_build(
        storage_root: Path, ui_root: Path, widget_alias: str, widget_path: str) -> Path | None:
    """The file of a page that came from a server of another version, when this version's build lacks it."""
    path = str(widget_path or "").strip().lstrip("/")
    if not path.startswith("assets/") or (ui_root / path).exists():
        return None
    return ui_pages.asset_of_another_build(storage_root, ui_pages.widget_page(widget_alias), path)


async def _serve_legacy_static_widget_app(
        *,
        tenant: str,
        project: str,
        bundle_id: str,
        widget_alias: str,
        widget_path: str,
        request: Request,
        session: UserSession,
        public: bool = False,
        generation: str | None = None,
        asset_root_only: bool = False,
):
    from kdcube_ai_app.infra.plugin.bundle_storage import storage_for_spec

    payload = BundleSuggestionsRequest()
    workflow, spec_resolved, tenant_id, project_id, _comm_context = _unpack_loaded_bundle_workflow(
        await _load_bundle_workflow(
            tenant=tenant,
            project=project,
            bundle_id=bundle_id,
            payload=payload,
            request=request,
            session=session,
        )
    )
    manifest = discover_bundle_interface_manifest(workflow, bundle_id=spec_resolved.id)
    props = _authoritative_bundle_props(
        tenant=tenant_id,
        project=project_id,
        bundle_id=spec_resolved.id,
    )
    workflow_props = await _apply_rest_bundle_props_to_workflow(workflow=workflow, props=props)
    widget_spec = _resolve_widget_spec(
        manifest,
        alias=widget_alias,
    )
    if widget_spec is None:
        retry = await _reload_widget_manifest_after_miss(
            tenant=tenant,
            project=project,
            bundle_id=bundle_id,
            widget_alias=widget_alias,
            request=request,
            session=session,
            spec_resolved=spec_resolved,
            manifest=manifest,
        )
        if retry is not None:
            (
                workflow,
                spec_resolved,
                tenant_id,
                project_id,
                _comm_context,
                manifest,
                props,
                workflow_props,
                widget_spec,
            ) = retry
    if widget_spec is None:
        _log_bundle_widget_lookup_mismatch(
            tenant_id=tenant_id,
            project_id=project_id,
            requested_bundle_id=bundle_id,
            spec_resolved=spec_resolved,
            widget_alias=widget_alias,
            workflow=workflow,
        )
        raise HTTPException(status_code=404, detail=f"Bundle does not define widget {widget_alias}")

    if not is_bundle_enabled(workflow_props):
        raise HTTPException(status_code=404, detail=f"Bundle {spec_resolved.id} is disabled")
    if not _bundle_allowed_for_session(manifest, session, props=workflow_props):
        raise HTTPException(status_code=403, detail=f"Bundle {spec_resolved.id} is not visible to this user")
    widget_spec = apply_widget_overrides(widget_spec, workflow_props)
    widget_auth = provider_surface_auth(workflow_props, "widget", alias=widget_spec.alias)
    if not _endpoint_visible(widget_spec.user_types, widget_spec.roles, session, widget_auth):
        raise HTTPException(status_code=403, detail=f"Bundle widget {widget_alias} is not visible to this user")
    if not is_widget_enabled(workflow_props, widget_spec):
        raise HTTPException(status_code=404, detail=f"Bundle widget {widget_alias} is not available")
    widget_static_cfg = None
    if not _static_widget_explicitly_disabled(workflow_props, widget_alias=widget_spec.alias):
        widget_static_cfg = _static_widget_config(workflow_props, widget_alias=widget_spec.alias)
    if not widget_static_cfg:
        return None

    spec = spec_resolved

    storage_root = storage_for_spec(spec=spec, tenant=tenant_id, project=project_id, ensure=False)
    page = ui_pages.widget_page(widget_spec.alias)
    ui_root = await built_page_root(
        storage_root, page=page, application_generation=generation) if storage_root else None
    cleaned_path = str(widget_path or "index.html").strip().lstrip("/") or "index.html"

    if not ui_root or not ui_root.exists():
        raise HTTPException(status_code=404, detail=f"Bundle widget '{widget_alias}' does not have a built UI")
    if asset_root_only:
        return WidgetBuildRoot(ui_root, storage_root, page)

    target = _inside(ui_root, ui_root / cleaned_path, "Invalid widget path")

    if target.is_dir():
        target = target / "index.html"

    other = await asyncio.to_thread(
        _widget_asset_of_another_build, storage_root, ui_root, widget_spec.alias, cleaned_path)
    target = other or target
    if not target.exists():
        target = ui_root / "index.html"
        if not target.exists():
            raise HTTPException(status_code=404, detail="Not found")

    if other is None:   # a file of another version lies beside this build, and was looked up there without following a link
        _inside(ui_root, target, "Invalid widget path")
    if target.name == "index.html":
        base_route = "public/widgets" if public else "widgets"
        base_href = f"/api/integrations/bundles/{tenant}/{project}/{bundle_id}/{base_route}/{widget_spec.alias}/"
        content = target.read_text(encoding="utf-8")
        content = _inject_kdcube_resize_reporter(content, base_href=base_href)
        return _index_html_response(
            content,
            request,
            extra_headers={"Cache-Control": "no-cache" if public else "private, no-cache"},
        )

    rel_parts = target.relative_to(ui_root).parts if other is None else ("assets",)
    cache_scope = "public" if public else "private"
    headers = {"Cache-Control": f"{cache_scope}, max-age=3600"}
    if rel_parts and rel_parts[0] == "assets":
        headers = {"Cache-Control": f"{cache_scope}, max-age=31536000, immutable"}

    return FileResponse(str(target), headers=headers)


async def _serve_static_widget_app(
        *,
        tenant: str,
        project: str,
        bundle_id: str,
        widget_alias: str,
        widget_path: str,
        request: Request,
        session: UserSession,
        public: bool = False,
        asset_root_only: bool = False,
):
    tenant_id = str(tenant or "").strip()
    project_id = str(project or "").strip()
    readiness = _require_application_ready(
        tenant=tenant_id,
        project=project_id,
        application_id=bundle_id,
    )
    mode = static_widget_delivery_mode()
    if mode == "deployed":
        deployed_response = await _try_serve_deployed_static_widget_app(
            tenant=tenant,
            project=project,
            bundle_id=bundle_id,
            widget_alias=widget_alias,
            widget_path=widget_path,
            request=request,
            session=session,
            public=public,
            # While another version is prepared, the settings may already be the new ones: a record that doesn't match
            # then sends the page to the version that serves, never away.
            application_generation=(
                readiness.desired_generation if readiness is not None and readiness.ready else None
            ),
            present_generation=serving_generation(readiness),
            asset_root_only=asset_root_only,
        )
        if deployed_response is not _DEPLOYED_STATIC_WIDGET_MISS:
            return deployed_response

    response = await _serve_legacy_static_widget_app(
        tenant=tenant,
        project=project,
        bundle_id=bundle_id,
        widget_alias=widget_alias,
        widget_path=widget_path,
        request=request,
        session=session,
        public=public,
        generation=serving_generation(readiness),
        asset_root_only=asset_root_only,
    )
    if isinstance(response, Response):
        delivery = "legacy-shadow" if mode == "shadow" else "legacy"
        if mode == "deployed":
            delivery = "legacy-fallback"
        response.headers.setdefault("X-KDCube-Widget-Delivery", delivery)
    return response


def _widget_payload_content(payload: Dict[str, Any], widget_alias: str) -> str:
    value = payload.get(widget_alias)
    if isinstance(value, list):
        value = value[0] if value else ""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def _request_prefers_widget_html(request: Request) -> bool:
    accept = request.headers.get("accept", "").lower()
    return "text/html" in accept and "application/json" not in accept


@router.get("/bundles/{tenant}/{project}/{bundle_id}/widgets/{widget_alias}")
async def fetch_bundle_widget(
        tenant: str,
        project: str,
        bundle_id: str,
        widget_alias: str,
        request: Request,
        session: UserSession = Depends(get_user_session_dependency()),
):
    sign_in_response = enforce_protected_widget_user(request, session)
    if sign_in_response is not None:
        return sign_in_response

    if _request_prefers_widget_html(request):
        static_response = await _serve_static_widget_app(
            tenant=tenant,
            project=project,
            bundle_id=bundle_id,
            widget_alias=widget_alias,
            widget_path="index.html",
            request=request,
            session=session,
        )
        if static_response is not None:
            return static_response

    payload = await _fetch_bundle_widget_payload(
        tenant=tenant,
        project=project,
        bundle_id=bundle_id,
        widget_alias=widget_alias,
        request=request,
        session=session,
    )
    if _request_prefers_widget_html(request):
        return HTMLResponse(
            content=_inject_kdcube_resize_reporter(_widget_payload_content(payload, widget_alias)),
            headers={"Cache-Control": "no-cache"},
        )
    return payload


@router.get("/bundles/{tenant}/{project}/{bundle_id}/widgets/{widget_alias}/{widget_path:path}")
async def serve_bundle_widget_path(
        tenant: str,
        project: str,
        bundle_id: str,
        widget_alias: str,
        widget_path: str,
        request: Request,
        session: UserSession = Depends(get_user_session_dependency()),
):
    sign_in_response = enforce_protected_widget_user(request, session)
    if sign_in_response is not None:
        return sign_in_response

    static_response = await _serve_static_widget_app(
        tenant=tenant,
        project=project,
        bundle_id=bundle_id,
        widget_alias=widget_alias,
        widget_path=widget_path,
        request=request,
        session=session,
    )
    if static_response is not None:
        return static_response

    payload = await _fetch_bundle_widget_payload(
        tenant=tenant,
        project=project,
        bundle_id=bundle_id,
        widget_alias=widget_alias,
        widget_path=widget_path,
        request=request,
        session=session,
    )
    return HTMLResponse(
        content=_inject_kdcube_resize_reporter(_widget_payload_content(payload, widget_alias)),
        headers={"Cache-Control": "no-cache"},
    )


@router.get("/bundles/{tenant}/{project}/{bundle_id}/public/widgets/{widget_alias}")
async def fetch_public_static_bundle_widget(
        tenant: str,
        project: str,
        bundle_id: str,
        widget_alias: str,
        request: Request,
):
    static_response = await _serve_static_widget_app(
        tenant=tenant,
        project=project,
        bundle_id=bundle_id,
        widget_alias=widget_alias,
        widget_path="index.html",
        request=request,
        session=_build_public_api_request_session(request),
        public=True,
    )
    if static_response is None:
        raise HTTPException(status_code=404, detail=f"Bundle widget {widget_alias} does not define a public static app")
    return static_response


@router.get("/bundles/{tenant}/{project}/{bundle_id}/public/widgets/{widget_alias}/{widget_path:path}")
async def serve_public_static_bundle_widget_path(
        tenant: str,
        project: str,
        bundle_id: str,
        widget_alias: str,
        widget_path: str,
        request: Request,
):
    static_response = await _serve_static_widget_app(
        tenant=tenant,
        project=project,
        bundle_id=bundle_id,
        widget_alias=widget_alias,
        widget_path=widget_path,
        request=request,
        session=_build_public_api_request_session(request),
        public=True,
    )
    if static_response is None:
        raise HTTPException(status_code=404, detail=f"Bundle widget {widget_alias} does not define a public static app")
    return static_response


def _callable_accepts_kwarg(fn: Any, name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters.values()
    except Exception:
        return False
    return any(
        p.kind == inspect.Parameter.VAR_KEYWORD or p.name == name
        for p in params
    )


def _raise_if_evicted_generation(
        exc: BaseException,
        *,
        tenant: str,
        project: str,
        application_id: str,
) -> None:
    """Answer a call that ran into its evicted app generation as not ready (503), not as a failure."""
    not_ready = evicted_generation_not_ready(
        exc,
        tenant=tenant,
        project=project,
        application_id=application_id,
    )
    if not_ready is not None:
        raise not_ready from exc


async def _invoke_bundle_callable(fn: Any, **kwargs: Any) -> Any:
    if inspect.iscoroutinefunction(fn):
        return await fn(**kwargs)
    result = await asyncio.to_thread(fn, **kwargs)
    if inspect.isawaitable(result):
        return await result
    return result


def _coerce_optional_int(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except Exception:
        return None


def _build_mcp_request_session(request: Request) -> UserSession:
    settings = get_settings()
    auth_cfg = settings.AUTH
    runtime_cfg = settings.RUNTIME_CONFIG
    context = RequestContext(
        client_ip=request.client.host if request.client else "unknown",
        user_agent=request.headers.get("user-agent", ""),
        authorization_header=request.headers.get("authorization"),
        id_token=(
            request.headers.get(auth_cfg.ID_TOKEN_HEADER_NAME)
            or request.headers.get(auth_cfg.ID_TOKEN_HEADER_NAME.lower())
        ),
        user_timezone=(
            request.headers.get(runtime_cfg.USER_TIMEZONE_HEADER_NAME)
            or request.headers.get(runtime_cfg.USER_TIMEZONE_HEADER_NAME.lower())
        ),
        user_utc_offset_min=_coerce_optional_int(
            request.headers.get(runtime_cfg.USER_UTC_OFFSET_MIN_HEADER_NAME)
            or request.headers.get(runtime_cfg.USER_UTC_OFFSET_MIN_HEADER_NAME.lower())
        ),
    )
    return UserSession(
        session_id=str(uuid.uuid4()),
        user_type=UserType.ANONYMOUS,
        fingerprint=context.get_fingerprint(),
        roles=[],
        permissions=[],
        timezone=context.user_timezone,
        request_context=context,
    )


def _build_public_api_request_session(request: Request) -> UserSession:
    # `public` means authentication is optional, not that an identity already
    # verified by the gateway must be discarded.  The gateway stores its
    # resolved session on request.state before this router runs.  Preserve that
    # session so public app operations can distinguish an authenticated
    # platform caller from an anonymous or externally authenticated request.
    session = getattr(request.state, STATE_SESSION, None)
    if session is not None:
        return session
    return _build_mcp_request_session(request)


def _ensure_operations_session_authorized(session: UserSession) -> None:
    user_type = getattr(session, "user_type", None)
    user_type_value = getattr(user_type, "value", user_type)
    if str(user_type_value or "").lower() == UserType.ANONYMOUS.value:
        raise HTTPException(status_code=401, detail="User is required.")
    if not getattr(session, "roles", None):
        raise HTTPException(status_code=403, detail="User has no roles assigned.")


def _apply_delegated_mcp_runtime_projection(
    *,
    request: Request,
    session: UserSession,
    comm_context: ExternalEventPayload,
    bundle_id: str,
    endpoint_alias: str,
) -> None:
    projection = delegated_mcp_runtime_projection(request)
    if not projection:
        return

    user_id = str(projection.get("user_id") or "").strip()
    identity_authority = projection.get("identity_authority")
    if not user_id or not isinstance(identity_authority, Mapping):
        return

    roles = [str(item) for item in (projection.get("roles") or []) if str(item).strip()]
    permissions = [str(item) for item in (projection.get("permissions") or []) if str(item).strip()]
    username = str(projection.get("username") or projection.get("delegate_identity") or "").strip() or None
    user_type = str(projection.get("user_type") or UserType.EXTERNAL.value).strip() or UserType.EXTERNAL.value

    session.user_id = user_id
    session.username = username
    session.user_type = UserType(user_type)
    session.roles = roles
    session.permissions = permissions
    session.identity_authority = dict(identity_authority)

    # The projected identity must also be what bundle-side gates observe:
    # they read the request-attached session, not the route-local one. This
    # only ever runs after authorize_delegated_mcp_request accepted the
    # bearer, so the upgrade is strictly post-verification.
    setattr(request.state, STATE_SESSION, session)

    if comm_context is not None:
        user = getattr(comm_context, "user", None)
        if user is None:
            comm_context.user = ExternalEventUser(user_type=user_type, user_id=user_id)
            user = comm_context.user
        user.user_id = user_id
        user.username = username
        user.user_type = user_type
        user.roles = roles
        user.permissions = permissions
        user.identity_authority = dict(identity_authority)

    logger.info(
        "Managed MCP runtime projection applied tenant=%s project=%s bundle=%s endpoint=%s user_id=%s user_type=%s delegate=%s grantor=%s authority=%s grants=%s identity_scope=%s",
        getattr(getattr(comm_context, "actor", None), "tenant_id", None) or "",
        getattr(getattr(comm_context, "actor", None), "project_id", None) or "",
        bundle_id,
        endpoint_alias,
        user_id,
        user_type,
        projection.get("delegate_identity") or "",
        projection.get("grantor_user_id") or "",
        identity_authority.get("authority_id") or identity_authority.get("issuer_authority_id") or "",
        projection.get("grants") or [],
        projection.get("identity_scope") or "",
    )


def _apply_delegated_rest_runtime_projection(
    *,
    request: Request,
    session: UserSession,
    comm_context: ExternalEventPayload,
    bundle_id: str,
    operation: str,
) -> None:
    projection = delegated_rest_runtime_projection(
        request,
        request_resource="*",
        application_operation=operation,
    )
    if not projection:
        return

    user_id = str(projection.get("user_id") or "").strip()
    identity_authority = projection.get("identity_authority")
    if not user_id or not isinstance(identity_authority, Mapping):
        return

    roles = [str(item) for item in (projection.get("roles") or []) if str(item).strip()]
    permissions = [str(item) for item in (projection.get("permissions") or []) if str(item).strip()]
    username = str(projection.get("username") or projection.get("delegate_identity") or "").strip() or None
    user_type = str(projection.get("user_type") or UserType.EXTERNAL.value).strip() or UserType.EXTERNAL.value

    session.user_id = user_id
    session.username = username
    session.user_type = UserType(user_type)
    session.roles = roles
    session.permissions = permissions
    session.identity_authority = dict(identity_authority)

    if comm_context is not None:
        user = getattr(comm_context, "user", None)
        if user is None:
            comm_context.user = ExternalEventUser(user_type=user_type, user_id=user_id)
            user = comm_context.user
        user.user_id = user_id
        user.username = username
        user.user_type = user_type
        user.roles = roles
        user.permissions = permissions
        user.identity_authority = dict(identity_authority)

    logger.info(
        "Managed REST runtime projection applied tenant=%s project=%s bundle=%s operation=%s user_id=%s user_type=%s delegate=%s grantor=%s authority=%s grants=%s identity_scope=%s",
        getattr(getattr(comm_context, "actor", None), "tenant_id", None) or "",
        getattr(getattr(comm_context, "actor", None), "project_id", None) or "",
        bundle_id,
        operation,
        user_id,
        user_type,
        projection.get("delegate_identity") or "",
        projection.get("grantor_user_id") or "",
        identity_authority.get("authority_id") or identity_authority.get("issuer_authority_id") or "",
        projection.get("grants") or [],
        projection.get("identity_scope") or "",
    )


# Calls that by their nature never get an answer. Each one takes a place of the
# concurrency limit and keeps it, also after the client has gone: refused before
# a place is taken.
_MCP_NEVER_ENDING_METHODS = frozenset({"subscriptions/listen"})


async def _mcp_refusal_before_a_place(request: Request) -> Response | None:
    """Answer the MCP calls that would hold a place for ever; None for every other call.

    ``subscriptions/listen`` is answered with JSON-RPC "method not found". A POST
    without a JSON-RPC method, and a GET that asks for an event stream, are
    answered with 405: this server offers no such stream. An ordinary GET of the
    address (a browser's page) goes on as before.
    """
    if request.method == "POST":
        body = await request.body()  # a client that went away raises here, and is recorded as gone
        try:
            payload = json.loads(body.decode("utf-8"))
        except (ValueError, RecursionError):
            payload = None
        items = payload if isinstance(payload, list) else [payload]
        methods = [str(item.get("method") or "") for item in items if isinstance(item, Mapping)]
        methods = [m for m in methods if m]
        if any(m in _MCP_NEVER_ENDING_METHODS for m in methods):
            call_id = payload.get("id") if isinstance(payload, Mapping) else None
            return JSONResponse(
                {"jsonrpc": "2.0", "id": call_id, "error": {"code": -32601, "message": "Method not found"}},
            )
        if not methods:
            return Response(status_code=405, headers={"Allow": "POST"})
        return None
    if request.method == "GET" and "text/event-stream" in request.headers.get("accept", ""):
        return Response(status_code=405, headers={"Allow": "POST"})
    return None


async def _call_bundle_mcp_limited(
        *,
        tenant: str,
        project: str,
        bundle_id: str,
        request: Request,
        endpoint_alias: str,
        route: str,
        mcp_path: str,
        session: UserSession | None = None,
):
    refusal = await _mcp_refusal_before_a_place(request)
    if refusal is not None:
        return refusal
    resolved_session = session or _build_mcp_request_session(request)
    sem = _get_integrations_semaphore()
    try:
        if sem:
            async with sem:
                return await _call_bundle_mcp_inner(
                    tenant=tenant,
                    project=project,
                    bundle_id=bundle_id,
                    request=request,
                    endpoint_alias=endpoint_alias,
                    route=route,
                    mcp_path=mcp_path,
                    session=resolved_session,
                )
        return await _call_bundle_mcp_inner(
            tenant=tenant,
            project=project,
            bundle_id=bundle_id,
            request=request,
            endpoint_alias=endpoint_alias,
            route=route,
            mcp_path=mcp_path,
            session=resolved_session,
        )
    except ApplicationNotReadyError as exc:
        return await _mcp_application_not_ready_response(request, exc)


def _build_peer_bundle_mcp_caller(
        *,
        request: Request,
        session: UserSession,
        tenant_id: str,
        project_id: str,
        bundle_id: str,
        route: str,
        surface_alias: str,
) -> BundleMCPCaller:
    async def _call_peer_bundle_mcp(call: BundleMCPCall) -> BundleMCPResult:
        target_tenant = call.tenant or tenant_id
        target_project = call.project or project_id
        target = (
            target_tenant,
            target_project,
            call.bundle_id,
            call.route,
            call.endpoint_alias,
        )
        state = dict(request.scope.get("state") or {})
        chain = tuple(state.get("_kdcube_peer_mcp_chain") or ())
        current = (
            tenant_id,
            project_id,
            bundle_id,
            route,
            surface_alias,
        )
        if target in chain or target == current or len(chain) >= 8:
            raise RuntimeError("Peer bundle MCP call cycle detected")
        try:
            body = json.dumps(
                dict(call.message or {}),
                ensure_ascii=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise ValueError("Peer bundle MCP message must be JSON") from exc
        if len(body) > 1024 * 1024:
            raise ValueError("Peer bundle MCP message is too large")

        state["_kdcube_peer_mcp_chain"] = (*chain, current)
        peer_scope = dict(request.scope)
        peer_scope["method"] = "POST"
        route_prefix = "/public" if call.route == "public" else ""
        target_path = (
            f"/api/integrations/bundles/{target_tenant}/{target_project}/"
            f"{call.bundle_id}{route_prefix}/mcp/{call.endpoint_alias}"
        )
        if call.mcp_path:
            target_path = f"{target_path}/{call.mcp_path}"
        peer_scope["path"] = target_path
        peer_scope["raw_path"] = target_path.encode("utf-8")
        peer_scope["query_string"] = b""
        peer_scope["state"] = state
        # This is a new MCP hop with its own JSON-RPC envelope. Preserve the
        # authenticated request and tracing headers, but never project the
        # outer client's protocol/session/argument routing onto the peer.
        # A modern outer request paired with the minimal internal envelope is
        # otherwise rejected by the peer as a mismatched MCP request.
        representation_headers = {
            b"accept",
            b"connection",
            b"content-encoding",
            b"content-length",
            b"content-type",
            b"last-event-id",
            b"te",
            b"transfer-encoding",
        }
        headers = []
        for key, value in request.scope.get("headers", ()):
            normalized = key.lower()
            if normalized in representation_headers or normalized.startswith(
                b"mcp-"
            ):
                continue
            headers.append((key, value))
        headers.extend(
            (
                (b"accept", b"application/json"),
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
            )
        )
        peer_scope["headers"] = headers
        delivered = False

        async def _receive() -> dict[str, Any]:
            nonlocal delivered
            if delivered:
                return {"type": "http.request", "body": b"", "more_body": False}
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}

        peer_request = Request(peer_scope, _receive)
        response = await _call_bundle_mcp_inner(
            tenant=target_tenant,
            project=target_project,
            bundle_id=call.bundle_id,
            request=peer_request,
            endpoint_alias=call.endpoint_alias,
            route=call.route,
            mcp_path=call.mcp_path,
            session=session,
        )
        response_body = bytes(getattr(response, "body", b""))
        return BundleMCPResult(
            status_code=int(response.status_code),
            body=response_body,
            headers={
                "content-type": str(response.headers.get("content-type") or "")
            },
        )

    return _call_peer_bundle_mcp


async def _call_bundle_mcp_inner(
        *,
        tenant: str,
        project: str,
        bundle_id: str,
        request: Request,
        endpoint_alias: str,
        route: str,
        mcp_path: str,
        session: UserSession | None = None,
):
    resolved_session = session or _build_mcp_request_session(request)
    workflow, spec_resolved, tenant_id, project_id, comm_context = _unpack_loaded_bundle_workflow(
        await _load_bundle_workflow(
            tenant=tenant,
            project=project,
            bundle_id=bundle_id,
            payload=BundleSuggestionsRequest(),
            request=request,
            session=resolved_session,
        )
    )

    endpoint_spec = resolve_bundle_mcp_endpoint(
        workflow,
        alias=endpoint_alias,
        route=route,
        bundle_id=spec_resolved.id,
    )
    if endpoint_spec is None:
        raise HTTPException(status_code=404, detail=f"Bundle does not support MCP endpoint {endpoint_alias}")

    _props = _authoritative_bundle_props(
        tenant=tenant_id,
        project=project_id,
        bundle_id=spec_resolved.id,
    )
    effective_props = _effective_rest_bundle_props(
        workflow=workflow,
        props=_props,
    )
    endpoint_spec = apply_mcp_overrides(endpoint_spec, effective_props)
    if not is_bundle_enabled(effective_props):
        raise HTTPException(status_code=404, detail=f"Bundle {spec_resolved.id} is disabled")
    if not is_mcp_enabled(effective_props, endpoint_spec):
        raise HTTPException(status_code=404, detail=f"Bundle MCP endpoint {endpoint_alias} is not available")

    mcp_request_body: bytes | None = None
    endpoint_auth_mode = mcp_auth_mode(endpoint_spec.auth)
    if endpoint_auth_mode in {
        MANAGED_MCP_AUTH_MODE,
        DELEGATED_PROXY_MCP_AUTH_MODE,
    }:
        mcp_request_body = await request.body()
        if endpoint_auth_mode == DELEGATED_PROXY_MCP_AUTH_MODE:
            denial = await authorize_delegated_mcp_proxy_request(
                request=request,
                body=mcp_request_body,
                auth=endpoint_spec.auth,
            )
        else:
            denial = await authorize_delegated_mcp_request(
                request=request,
                body=mcp_request_body,
                auth=endpoint_spec.auth,
            )
        if denial is not None:
            await count_on_card(request)  # the visitor's, when the guard found no live Card
            return denial
        _apply_delegated_mcp_runtime_projection(
            request=request,
            session=resolved_session,
            comm_context=comm_context,
            bundle_id=spec_resolved.id,
            endpoint_alias=endpoint_alias,
        )
        await count_on_card(request, user_type=resolved_session.user_type)
    else:
        await count_on_visitor(request)

    await _apply_rest_bundle_props_to_workflow(workflow=workflow, props=_props)

    try:
        fn = getattr(workflow, endpoint_spec.method_name)
        extra: Dict[str, Any] = {}
        if _callable_accepts_kwarg(fn, "request"):
            extra["request"] = request
        if _callable_accepts_kwarg(fn, "alias"):
            extra["alias"] = endpoint_alias
        if _callable_accepts_kwarg(fn, "mcp_path"):
            extra["mcp_path"] = mcp_path
        runtime_comm = _resolve_bound_runtime_comm(workflow=workflow, comm_context=comm_context)

        async def _call_peer_bundle_operation(call: BundleOperationCall) -> Mapping[str, Any]:
            return await _call_bundle_op_inner(
                tenant=call.tenant or tenant_id,
                project=call.project or project_id,
                bundle_id=call.bundle_id,
                payload=BundleSuggestionsRequest(data=dict(call.data or {})),
                uploaded_files=[],
                request=request,
                operation=call.operation,
                route=call.route or "operations",
                session=resolved_session,
                method_override=call.http_method or "POST",
                _internal_peer_call=True,
                _peer_caller_bundle_id=spec_resolved.id,
            )

        peer_redis = _get_app_redis(request)

        async def _call_peer_bundle_operation_stream(call: BundleOperationStreamCall) -> BundleOperationStreamResult:
            return await invoke_local_bundle_operation_stream(
                call,
                comm_context=comm_context,
                redis=peer_redis,
                pg_pool=_get_app_pg_pool(request),
            )

        async def _call_peer_bundle_named_service(call: BundleNamedServiceCall) -> BundleNamedServiceResult:
            return await invoke_local_bundle_named_service(
                call,
                comm_context=comm_context,
                redis=peer_redis,
                pg_pool=_get_app_pg_pool(request),
            )

        _call_peer_bundle_mcp = _build_peer_bundle_mcp_caller(
            request=request,
            session=resolved_session,
            tenant_id=tenant_id,
            project_id=project_id,
            bundle_id=spec_resolved.id,
            route=route,
            surface_alias=endpoint_alias,
        )

        with (
            bind_current_request_context(comm_context, comm=runtime_comm),
            bind_named_service_discovery(
                RedisNamedServiceDiscovery(peer_redis, tenant=tenant_id, project=project_id)
            ),
            bind_bundle_named_service_caller(_call_peer_bundle_named_service),
            bind_bundle_mcp_caller(_call_peer_bundle_mcp),
            bind_bundle_tool_list_caller(make_local_bundle_tool_list_caller(
                tenant=tenant_id, project=project_id, caller_bundle_id=spec_resolved.id,
                redis=peer_redis, pg_pool=getattr(request.app.state, "pg_pool", None))),
            bind_bundle_operation_caller(_call_peer_bundle_operation),
            bind_bundle_operation_stream_caller(_call_peer_bundle_operation_stream),
            app_errors(endpoint_spec.errors),
        ):
            result = await _invoke_bundle_callable(fn, **extra)
            if endpoint_spec.errors == ERRORS_PRIVATE:
                keep_server_errors_private(result)
            mcp_app = _coerce_bundle_mcp_asgi_app(result, transport=endpoint_spec.transport)
            return await _dispatch_bundle_mcp_request(
                request=request,
                mcp_app=mcp_app,
                transport=endpoint_spec.transport,
                mcp_path=mcp_path,
                body=mcp_request_body,
            )
    except HTTPException:
        raise
    except ApplicationNotReadyError:
        raise
    except Exception as e:
        _raise_if_evicted_generation(
            e,
            tenant=tenant_id,
            project=project_id,
            application_id=spec_resolved.id,
        )
        logger.exception(
            "Bundle MCP endpoint failed tenant=%s project=%s bundle=%s route=%s endpoint=%s method=%s",
            tenant_id,
            project_id,
            spec_resolved.id,
            route,
            endpoint_alias,
            endpoint_spec.method_name,
        )
        raise HTTPException(status_code=500, detail=failed_answer(f"mcp/{endpoint_alias}"))


@router.api_route(
    "/bundles/{tenant}/{project}/{bundle_id}/mcp/{endpoint_alias}",
    methods=["GET", "POST"],
)
@router.api_route(
    "/bundles/{tenant}/{project}/{bundle_id}/mcp/{endpoint_alias}/{mcp_path:path}",
    methods=["GET", "POST"],
)
async def call_bundle_mcp(
        tenant: str,
        project: str,
        bundle_id: str,
        endpoint_alias: str,
        request: Request,
        mcp_path: str = "",
):
    return await _call_bundle_mcp_limited(
        tenant=tenant,
        project=project,
        bundle_id=bundle_id,
        request=request,
        endpoint_alias=endpoint_alias,
        route="operations",
        mcp_path=mcp_path,
    )


@router.api_route(
    "/bundles/{tenant}/{project}/{bundle_id}/public/mcp/{endpoint_alias}",
    methods=["GET", "POST"],
)
@router.api_route(
    "/bundles/{tenant}/{project}/{bundle_id}/public/mcp/{endpoint_alias}/{mcp_path:path}",
    methods=["GET", "POST"],
)
async def call_bundle_mcp_public(
        tenant: str,
        project: str,
        bundle_id: str,
        endpoint_alias: str,
        request: Request,
        mcp_path: str = "",
):
    return await _call_bundle_mcp_limited(
        tenant=tenant,
        project=project,
        bundle_id=bundle_id,
        request=request,
        endpoint_alias=endpoint_alias,
        route="public",
        mcp_path=mcp_path,
    )


# Generic public op route with a trailing sub-path: an op declared
# @api(route="public", ...) receives it as `path_tail` if it accepts that kwarg
# (otherwise the segment is ignored). Registered AFTER the concrete public
# sub-surfaces (static / widgets / mcp) so first-match keeps those routes;
# this catch-all only handles whatever they did not claim.
@router.post("/bundles/{tenant}/{project}/{bundle_id}/public/{operation}/{path_tail:path}")
async def call_bundle_op_public_with_path(
        tenant: str,
        project: str,
        bundle_id: str,
        operation: str,
        path_tail: str,
        request: Request,
):
    payload, uploaded_files = await _parse_bundle_request_payload(request)
    return await _call_bundle_op_limited(
        tenant=tenant,
        project=project,
        bundle_id=bundle_id,
        payload=payload,
        uploaded_files=uploaded_files,
        request=request,
        operation=operation,
        route="public",
        session=_build_public_api_request_session(request),
        path_tail=path_tail,
    )


@router.api_route("/bundles/{tenant}/{project}/{bundle_id}/public/{operation}/{path_tail:path}", methods=["GET", "HEAD"])
async def call_bundle_op_public_get_with_path(
        tenant: str,
        project: str,
        bundle_id: str,
        operation: str,
        path_tail: str,
        request: Request,
):
    payload = BundleSuggestionsRequest()
    return await _call_bundle_op_limited(
        tenant=tenant,
        project=project,
        bundle_id=bundle_id,
        payload=payload,
        uploaded_files=[],
        request=request,
        operation=operation,
        route="public",
        session=_build_public_api_request_session(request),
        path_tail=path_tail,
    )


@router.get("/bundles/{tenant}/{project}/{bundle_id}/operations/{operation}")
async def call_bundle_op_get(
        tenant: str,
        project: str,
        bundle_id: str,
        operation: str,
        request: Request,
        session: UserSession = Depends(auth_without_pressure([RequireUser()])),
):
    payload = BundleSuggestionsRequest()
    return await _call_bundle_op_limited(
        tenant=tenant,
        project=project,
        bundle_id=bundle_id,
        payload=payload,
        uploaded_files=[],
        request=request,
        operation=operation,
        route="operations",
        session=session,
    )


async def _call_bundle_op_limited(
        *,
        tenant: str,
        project: str,
        bundle_id: Optional[str],
        payload: BundleSuggestionsRequest,
        uploaded_files: Optional[List[BundleUploadedFile]] = None,
        request: Request,
        operation: str,
        route: str,
        session: UserSession,
        path_tail: Optional[str] = None,
):
    uploaded_files = list(uploaded_files or [])
    sem = _get_integrations_semaphore()
    if sem:
        async with sem:
            return await _call_bundle_op_inner(
                tenant=tenant,
                project=project,
                bundle_id=bundle_id,
                payload=payload,
                uploaded_files=uploaded_files,
                request=request,
                operation=operation,
                route=route,
                session=session,
                path_tail=path_tail,
            )
    return await _call_bundle_op_inner(
        tenant=tenant,
        project=project,
        bundle_id=bundle_id,
        payload=payload,
        uploaded_files=uploaded_files,
        request=request,
        operation=operation,
        route=route,
        session=session,
        path_tail=path_tail,
    )


async def _resolve_requested_bundle_id(
        *,
        path_bundle_id: Optional[str],
        payload: BundleSuggestionsRequest,
        request: Request,
        tenant: str,
        project: str,
) -> str:
    if path_bundle_id and str(path_bundle_id).strip():
        return str(path_bundle_id).strip()

    payload_bundle_id = str(payload.bundle_id or "").strip()
    if payload_bundle_id:
        return payload_bundle_id

    cfg_bundle_id = str(getattr(payload.config_request, "agentic_bundle_id", "") or "").strip()
    if cfg_bundle_id:
        return cfg_bundle_id

    reg = await load_registry(_get_app_redis(request), tenant, project)
    default_bundle_id = str(reg.default_bundle_id or "").strip()
    if default_bundle_id:
        return default_bundle_id

    raise HTTPException(status_code=404, detail="No bundle_id provided and no default bundle is configured")


def _get_query_kwargs(request: Request) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key in request.query_params.keys():
        values = request.query_params.getlist(key)
        if not values:
            continue
        out[key] = values[0] if len(values) == 1 else values
    return out


def _surrounding_comm_context(
        *,
        request: Request,
        session: UserSession,
        tenant_id: str,
        project_id: str,
        bundle_id: str,
        request_id: Optional[str] = None,
) -> ExternalEventPayload:
    """The runtime context of one call to an app under the request's own session."""
    return ExternalEventPayload(
        request=ExternalEventRequest(request_id=request_id or request_id_or_new()),
        routing=_build_rest_bundle_routing(
            request=request,
            session_id=session.session_id,
            bundle_id=bundle_id,
        ),
        actor=ExternalEventActor(
            tenant_id=tenant_id,
            project_id=project_id,
        ),
        user=ExternalEventUser(
            user_type=session.user_type.value,
            user_id=session.user_id,
            username=session.username,
            email=session.email,
            fingerprint=session.fingerprint,
            roles=session.roles,
            permissions=session.permissions,
            timezone=session.request_context.user_timezone,
            utc_offset_min=session.request_context.user_utc_offset_min,
            identity_authority=dict(getattr(session, "identity_authority", None) or {}),
        ),
    )


async def _load_bundle_workflow(
        *,
        tenant: str,
        project: str,
        bundle_id: Optional[str],
        payload: BundleSuggestionsRequest,
        request: Request,
        session: UserSession,
        phases: Optional[Dict[str, float]] = None,
        peer_operation: Optional[tuple[str, str, str]] = None,
) -> tuple[Any, Any, str, str, ExternalEventPayload]:
    """Load the app for one call, with the caller's identity in its context.

    ``peer_operation`` (alias, HTTP method, route) is set for a call between two apps. When that operation proves
    its caller by the calling app's signature, the instance and the returned context carry nobody's identity.
    """
    cfg_req = payload.config_request or ConfigRequest()
    tenant_id, project_id = _resolve_path_scope(tenant=tenant, project=project)
    _bind_route_scope_to_config_request(cfg_req, tenant=tenant_id, project=project_id)

    requested_bundle_id = await _resolve_requested_bundle_id(
        path_bundle_id=bundle_id,
        payload=payload,
        request=request,
        tenant=tenant_id,
        project=project_id,
    )
    cfg_req.agentic_bundle_id = requested_bundle_id
    cfg_req = await resolve_config_request_secrets(cfg_req, bundle_id=requested_bundle_id)
    _mark_peer_phase(phases, "secrets")
    # The id the trace middleware bound for this HTTP request, so the
    # operation's logs and outgoing calls stay on the caller's request id.
    request_id = request_id_or_new()

    spec_resolved = await _resolve_bundle_spec_from_runtime(
        request=request,
        tenant=tenant_id,
        project=project_id,
        bundle_id=cfg_req.agentic_bundle_id,
    )
    if not spec_resolved:
        raise HTTPException(status_code=404, detail=f"Bundle {cfg_req.agentic_bundle_id} not found")
    _mark_peer_phase(phases, "spec")

    wf_config = create_workflow_config(cfg_req)
    wf_config.ai_bundle_spec = spec_resolved

    spec = BundleSpec(
        id=spec_resolved.id,
        path=spec_resolved.path,
        module=spec_resolved.module,
        singleton=bool(spec_resolved.singleton),
    )
    comm_context = _surrounding_comm_context(
        request=request, session=session, tenant_id=tenant_id, project_id=project_id,
        bundle_id=spec_resolved.id, request_id=request_id,
    )

    redis = _get_app_redis(request)
    pg_pool = _get_app_pg_pool(request)
    try:
        workflow, _mod = await get_workflow_instance_async(
            spec, wf_config, comm_context=comm_context, redis=redis, pg_pool=pg_pool,
        )
        if peer_operation is not None and _peer_operation_service_proved(
                workflow, peer_operation, bundle_id=spec_resolved.id):
            comm_context = service_call_context(
                bundle_id=spec_resolved.id, tenant=tenant_id, project=project_id,
            )
            workflow, _mod = await get_workflow_instance_async(
                spec, wf_config, comm_context=comm_context, redis=redis, pg_pool=pg_pool,
            )
    except ApplicationNotReadyError:
        raise
    except Exception as e:
        logger.exception(
            "[call_bundle_op.%s.%s] Failed to load requested bundle id=%s spec=%s",
            tenant,
            project,
            spec_resolved.id,
            asdict(spec),
        )
        raise HTTPException(status_code=500, detail=failed_answer(f"Loading {spec_resolved.id}")) from e

    _bind_proc_runtime_services_to_workflow(workflow=workflow, request=request)
    _mark_peer_phase(phases, "instance")
    return workflow, spec_resolved, tenant_id, project_id, comm_context


def _peer_operation_service_proved(workflow: Any, operation: tuple[str, str, str], *, bundle_id: str) -> bool:
    """Whether a call between two apps reaches an operation that proves its caller by the calling app's signature."""
    alias, http_method, route = operation
    endpoint_spec, _allowed = resolve_bundle_api_endpoint(
        workflow, alias=alias, http_method=http_method, route=route, bundle_id=bundle_id,
    )
    return endpoint_spec is not None and endpoint_spec.service_proved


def _mark_peer_phase(phases: Optional[Dict[str, float]], name: str) -> None:
    """Record when a peer call's phase ended; a no-op outside a timed peer call."""
    if phases is not None:
        phases[name] = time.monotonic()


def _log_peer_call_phases(phases: Dict[str, float], *, bundle_id: str, operation: str, outcome: str) -> None:
    """One line per nested peer operation call, split at its phases, in ms.

    Each value is the time since the previous phase ended; a phase the call did not reach is -1.
    Only the target app id, its operation alias and a fixed outcome are named.
    """
    previous = phases["start"]
    values = []
    for name in ("secrets", "spec", "instance", "prep", "handler"):
        mark = phases.get(name)
        if mark is None:
            values.append(-1.0)
            continue
        values.append((mark - previous) * 1000.0)
        previous = mark
    logger.info(
        "[call_bundle_op.peer] bundle=%s operation=%s secrets_ms=%.1f spec_ms=%.1f instance_ms=%.1f "
        "prep_ms=%.1f handler_ms=%.1f total_ms=%.1f outcome=%s",
        bundle_id, operation, *values, (time.monotonic() - phases["start"]) * 1000.0, outcome,
    )


OPERATION_PHASES = ("secrets", "spec", "instance", "prep", "handler")
CSRF_PHASES = ("secrets", "spec", "instance", "props", "mint")


def _log_slow_request_phases(
        phases: Dict[str, float],
        *,
        request: Request,
        names: tuple[str, ...],
        kind: str,
        bundle_id: str,
        operation: str,
        outcome: str,
) -> None:
    """Split a slow direct request into its phases, in ms, on the request-timing logger.

    ``before_ms`` is the time from the request's arrival (the trace middleware's mark) to the handler's start:
    authentication, the body, and any wait for the event loop. Each phase is the time since the previous one ended;
    a phase the request did not reach is -1. Logged only when the request took ``log.slow_request_sec`` or more,
    so a fast request costs a few clock reads.
    """
    now = time.monotonic()
    state = getattr(request, "scope", {}).get("state") or {}
    received = state.get(STATE_RECEIVED_MONOTONIC) if isinstance(state, dict) else None
    arrived = float(received) if isinstance(received, (int, float)) else phases["start"]
    threshold = slow_request_threshold()
    if threshold <= 0 or now - arrived < threshold:
        return
    previous = phases["start"]
    values = []
    for name in names:
        mark = phases.get(name)
        if mark is None:
            values.append(f"{name}_ms=-1")
            continue
        values.append(f"{name}_ms={(mark - previous) * 1000.0:.1f}")
        previous = mark
    before = (phases["start"] - arrived) * 1000.0 if received is not None else -1.0
    timing_logger.info(
        "Slow request phases: kind=%s bundle=%s operation=%s before_ms=%.1f %s total_ms=%.1f outcome=%s",
        kind, bundle_id, operation, before, " ".join(values), (now - arrived) * 1000.0, outcome,
    )


PUBLIC_CONTENT_ROUTE_SEGMENT = "__content__"


async def _serve_public_content_route(
        *,
        workflow: Any,
        spec_resolved: Any,
        tenant_id: str,
        project_id: str,
        request: Request,
        path_tail: Optional[str],
):
    """Serve `public/__content__/…` for one app: descriptor list, per-alias
    sitemap.xml, or a crawlable item page (410 when retracted)."""
    from kdcube_ai_app.apps.chat.sdk.pub.service import serve_public_content

    props = _authoritative_bundle_props(
        tenant=tenant_id,
        project=project_id,
        bundle_id=spec_resolved.id,
    )
    if not is_bundle_enabled(props):
        raise HTTPException(status_code=404, detail=f"Bundle {spec_resolved.id} is disabled")

    hot_root = None
    storage_root_fn = getattr(workflow, "bundle_storage_root", None)
    if callable(storage_root_fn):
        try:
            hot_root = storage_root_fn()
        except Exception:
            hot_root = None
    if hot_root is None:
        from kdcube_ai_app.infra.plugin.bundle_storage import bundle_storage_dir

        hot_root = bundle_storage_dir(
            bundle_id=spec_resolved.id,
            tenant=tenant_id,
            project=project_id,
            ensure=True,
        )

    # Absolute URL of the __content__ route root — the canonical fallback when
    # the alias does not configure canonical_base.
    url_text = str(request.url)
    marker = f"/public/{PUBLIC_CONTENT_ROUTE_SEGMENT}"
    serving_base_url = url_text.split(marker)[0] + marker if marker in url_text else ""

    result = await serve_public_content(
        workflow=workflow,
        tenant=tenant_id,
        project=project_id,
        bundle_id=spec_resolved.id,
        props=props,
        hot_root=hot_root,
        path_tail=str(path_tail or ""),
        serving_base_url=serving_base_url,
        # Catalog pages read ?q= / ?offset= (search + pagination).
        query_params=dict(request.query_params),
        logger=getattr(workflow, "logger", None),
        # An item's film is fetched in byte ranges by the browser's video element.
        range_header=request.headers.get("range"),
    )
    response = _coerce_bundle_http_response(result)
    if str(getattr(request, "method", "") or "").upper() == "HEAD" and isinstance(response, Response):
        return _head_response_from(response)
    return response


async def _enforce_bundle_operation_csrf(
        *,
        endpoint_spec: APIEndpointSpec,
        request: Request,
        session: UserSession,
        tenant: str,
        project: str,
        bundle_id: str,
        request_method: str,
        internal_peer_call: bool,
) -> None:
    if (
        not endpoint_spec.csrf
        or endpoint_spec.route != "operations"
        or request_method != "POST"
        or internal_peer_call
        or not request_uses_cookie_auth(request)
    ):
        return
    subject = authenticated_session_subject(session)
    if not subject:
        raise HTTPException(status_code=403, detail="Authenticated user identity is required.")
    validation = await consume_request_operation_csrf_token(
        request,
        request.headers.get(OPERATION_CSRF_HEADER, ""),
        subject=subject,
        tenant=tenant,
        project=project,
        bundle_id=bundle_id,
        operation=endpoint_spec.alias,
        method=request_method,
    )
    if validation.ok:
        return
    logger.warning(
        "[operation-csrf] denied reason=%s tenant=%s project=%s bundle=%s operation=%s",
        validation.reason,
        tenant,
        project,
        bundle_id,
        endpoint_spec.alias,
    )
    if validation.reason == "store_unavailable":
        raise HTTPException(status_code=503, detail="Operation CSRF protection is unavailable.")
    raise HTTPException(status_code=403, detail="Operation CSRF token is missing, expired, or invalid.")


async def _call_bundle_op_inner(
        *,
        tenant: str,
        project: str,
        bundle_id: Optional[str],
        payload: BundleSuggestionsRequest,
        uploaded_files: Optional[List[BundleUploadedFile]] = None,
        request: Request,
        operation: str,
        route: str,
        session: UserSession,
        path_tail: Optional[str] = None,
        method_override: Optional[str] = None,
        _internal_peer_call: bool = False,
        _peer_caller_bundle_id: str = "",
):
    uploaded_files = list(uploaded_files or [])
    # Every call is timed by phase: a nested peer call always logs its split (the calling app waits on all of it),
    # a direct request only when it is slow.
    phases: Dict[str, float] = {"start": time.monotonic()}
    outcome = "error"
    try:
        result = await _call_bundle_op_phases(
            tenant=tenant, project=project, bundle_id=bundle_id, payload=payload,
            uploaded_files=uploaded_files, request=request, operation=operation, route=route,
            session=session, path_tail=path_tail, method_override=method_override,
            _internal_peer_call=_internal_peer_call, phases=phases,
            # Only a platform peer closure names a caller; a direct request has none.
            peer_caller_bundle_id=(_peer_caller_bundle_id if _internal_peer_call else ""),
        )
        outcome = "ok"
        return result
    except HTTPException as exc:
        outcome = f"http_{int(exc.status_code)}"
        raise
    finally:
        if _internal_peer_call:
            _log_peer_call_phases(phases, bundle_id=str(bundle_id or ""), operation=str(operation or ""),
                                  outcome=outcome)
        else:
            _log_slow_request_phases(phases, request=request, names=OPERATION_PHASES, kind="operation",
                                     bundle_id=str(bundle_id or ""), operation=str(operation or ""),
                                     outcome=outcome)


async def _call_bundle_op_phases(
        *,
        tenant: str,
        project: str,
        bundle_id: Optional[str],
        payload: BundleSuggestionsRequest,
        uploaded_files: List[BundleUploadedFile],
        request: Request,
        operation: str,
        route: str,
        session: UserSession,
        path_tail: Optional[str],
        method_override: Optional[str],
        _internal_peer_call: bool,
        phases: Optional[Dict[str, float]],
        peer_caller_bundle_id: str = "",
):
    request_method = str(method_override or getattr(request, "method", "POST") or "POST").upper()
    workflow, spec_resolved, tenant_id, project_id, comm_context = _unpack_loaded_bundle_workflow(
        await _load_bundle_workflow(
            tenant=tenant,
            project=project,
            bundle_id=bundle_id,
            payload=payload,
            request=request,
            session=session,
            phases=phases,
            peer_operation=((operation, request_method, route) if _internal_peer_call else None),
        )
    )

    # Reserved platform surface: crawlable public content (item pages, per-alias
    # sitemap.xml, sitemap descriptor list). Served by the platform from the
    # app's public-content registry — not an app-defined operation.
    if route == "public" and operation == PUBLIC_CONTENT_ROUTE_SEGMENT:
        return await _serve_public_content_route(
            workflow=workflow,
            spec_resolved=spec_resolved,
            tenant_id=tenant_id,
            project_id=project_id,
            request=request,
            path_tail=path_tail,
        )

    endpoint_spec, allowed_methods = resolve_bundle_api_endpoint(
        workflow,
        alias=operation,
        http_method=request_method,
        route=route,
        bundle_id=spec_resolved.id,
    )
    if endpoint_spec is None:
        if allowed_methods:
            raise HTTPException(
                status_code=405,
                detail=f"Bundle operation {operation} does not support {request_method}. Allowed: {', '.join(allowed_methods)}",
            )
        raise HTTPException(status_code=404, detail=f"Bundle does not support operation {operation}")
    # A call between two apps to an operation that authenticates the calling app itself is made as that app. The
    # Card of the surrounding request admitted that request; it says nothing about this call, and the call may be
    # part of a change that has reserved that very Card. ``session`` stays the surrounding one, for the calls the
    # handler makes in turn; the handler itself gets ``handler_session`` and no request.
    service_call = _internal_peer_call and endpoint_spec.service_proved
    handler_session = service_call_session() if service_call else session
    _props = _authoritative_bundle_props(
        tenant=tenant_id,
        project=project_id,
        bundle_id=spec_resolved.id,
    )
    effective_props = _effective_rest_bundle_props(
        workflow=workflow,
        props=_props,
    )
    endpoint_spec = apply_api_overrides(endpoint_spec, effective_props)
    endpoint_auth = provider_surface_auth(
        effective_props,
        "api",
        alias=endpoint_spec.alias,
        http_method=endpoint_spec.http_method,
        route=endpoint_spec.route,
    )
    application_operation = api_application_operation_ref(
        application_id=spec_resolved.id,
        alias=endpoint_spec.alias,
        method=endpoint_spec.http_method,
        route=endpoint_spec.route,
        operation_id=endpoint_spec.operation_id or None,
    )
    application_card = False
    if not service_call:
        denial = await authorize_delegated_application_operation_request(
            request=request,
            operation=application_operation,
            method=request_method,
        )
        if denial is not None:
            return denial
        application_card = has_delegated_application_operation_card(request)
    managed_rest_auth = rest_auth_mode(endpoint_auth) == "managed"
    if managed_rest_auth:
        denial = await authorize_delegated_rest_request(
            request=request,
            auth=endpoint_auth,
            operation=endpoint_spec.alias,
            method=request_method,
        )
        if denial is not None:
            if service_call:
                logger.warning(
                    "[call_bundle_op.peer] refused bundle=%s operation=%s: its settings add managed sign-in, "
                    "which a call proved by the calling application's signature does not carry",
                    spec_resolved.id, endpoint_spec.alias,
                )
            return denial
    elif route == "operations" and not _internal_peer_call:
        # Direct operations HTTP requests require an authenticated user. A
        # nested server-side app call has already crossed its caller's route
        # boundary; target visibility below remains authoritative for the peer
        # operation itself.
        _ensure_operations_session_authorized(session)
    if (application_card or managed_rest_auth) and not service_call:
        _apply_delegated_rest_runtime_projection(
            request=request,
            session=session,
            comm_context=comm_context,
            bundle_id=spec_resolved.id,
            operation=application_operation,
        )
    if not _endpoint_visible(endpoint_spec.user_types, endpoint_spec.roles, handler_session, endpoint_auth):
        raise HTTPException(status_code=403, detail=f"Bundle operation {operation} is not visible to this user")
    await _apply_rest_bundle_props_to_workflow(workflow=workflow, props=_props)
    if not is_bundle_enabled(effective_props):
        raise HTTPException(status_code=404, detail=f"Bundle {spec_resolved.id} is disabled")
    if not is_api_enabled(effective_props, endpoint_spec):
        raise HTTPException(status_code=404, detail=f"Bundle operation {operation} is not available")
    await _enforce_bundle_operation_csrf(
        endpoint_spec=endpoint_spec,
        request=request,
        session=session,
        tenant=tenant_id,
        project=project_id,
        bundle_id=spec_resolved.id,
        request_method=request_method,
        internal_peer_call=_internal_peer_call,
    )
    if not peer_caller_allowed(endpoint_spec, peer_caller_bundle_id):
        # Names only the caller bundle id, never the operation's own details.
        raise HTTPException(
            status_code=403,
            detail={"code": BUNDLE_OPERATION_CALLER_NOT_ALLOWED, "caller": peer_caller_bundle_id},
        )

    try:
        fn = getattr(workflow, endpoint_spec.method_name)
        extra = payload.data or {}
        if request_method == "GET" and not service_call:
            extra = _get_query_kwargs(request)
        elif uploaded_files:
            extra = dict(extra or {})
            extra["uploaded_files"] = uploaded_files
        if _callable_accepts_kwarg(fn, "request"):
            extra = dict(extra or {})
            extra["request"] = None if service_call else request
        if path_tail and _callable_accepts_kwarg(fn, "path_tail"):
            extra = dict(extra or {})
            extra["path_tail"] = path_tail
        extra = _with_implicit_bundle_kwargs(
            extra,
            user_id=handler_session.user_id or handler_session.fingerprint,
            fingerprint=handler_session.fingerprint,
        )
        # Streams and named services the handler calls in turn go out under the surrounding identity, as before.
        surrounding_context = (
            _surrounding_comm_context(
                request=request, session=session, tenant_id=tenant_id, project_id=project_id,
                bundle_id=spec_resolved.id,
            )
            if service_call else comm_context
        )
        runtime_comm = _resolve_bound_runtime_comm(workflow=workflow, comm_context=comm_context)

        async def _call_peer_bundle_operation(call: BundleOperationCall) -> Mapping[str, Any]:
            return await _call_bundle_op_inner(
                tenant=call.tenant or tenant_id,
                project=call.project or project_id,
                bundle_id=call.bundle_id,
                payload=BundleSuggestionsRequest(
                    conversation_id=payload.conversation_id,
                    data=dict(call.data or {}),
                ),
                uploaded_files=[],
                request=request,
                operation=call.operation,
                route=call.route or "operations",
                session=session,
                method_override=call.http_method or "POST",
                _internal_peer_call=True,
                _peer_caller_bundle_id=spec_resolved.id,
            )

        peer_redis = _get_app_redis(request)

        async def _call_peer_bundle_operation_stream(call: BundleOperationStreamCall) -> BundleOperationStreamResult:
            return await invoke_local_bundle_operation_stream(
                call,
                comm_context=surrounding_context,
                redis=peer_redis,
                pg_pool=_get_app_pg_pool(request),
            )

        async def _call_peer_bundle_named_service(call: BundleNamedServiceCall) -> BundleNamedServiceResult:
            return await invoke_local_bundle_named_service(
                call,
                comm_context=surrounding_context,
                redis=peer_redis,
                pg_pool=_get_app_pg_pool(request),
            )

        _call_peer_bundle_mcp = _build_peer_bundle_mcp_caller(
            request=request,
            session=session,
            tenant_id=tenant_id,
            project_id=project_id,
            bundle_id=spec_resolved.id,
            route=route,
            surface_alias=operation,
        )

        # The host built this context from the admitted session and resolved
        # realm (including a verified delegated projection, when present).
        # Bind a fresh identity for this invocation, rather than inheriting a
        # caller's context or reading identity from operation arguments.
        operation_auth_context = AuthContext.from_external_event_payload(
            comm_context,
            source="bundle_operation",
            principal_kind=(
                PRINCIPAL_ANONYMOUS if handler_session.user_type == UserType.ANONYMOUS else None
            ),
        )
        with (
            bind_auth_context(operation_auth_context),
            bind_current_request_context(comm_context, comm=runtime_comm),
            bind_named_service_discovery(
                RedisNamedServiceDiscovery(peer_redis, tenant=tenant_id, project=project_id)
            ),
            bind_bundle_named_service_caller(_call_peer_bundle_named_service),
            bind_bundle_mcp_caller(_call_peer_bundle_mcp),
            bind_bundle_tool_list_caller(make_local_bundle_tool_list_caller(
                tenant=tenant_id, project=project_id, caller_bundle_id=spec_resolved.id,
                redis=peer_redis, pg_pool=getattr(request.app.state, "pg_pool", None))),
            bind_bundle_operation_caller(_call_peer_bundle_operation),
            bind_bundle_operation_stream_caller(_call_peer_bundle_operation_stream),
            bind_peer_caller_bundle_id(peer_caller_bundle_id),
            # Only Connection Hub may ask for an agent's descriptor Control to be
            # published now; every other application sees the port unbound.
            bind_descriptor_control_publisher(
                make_descriptor_control_publisher(
                    tenant=tenant_id, project=project_id, redis=peer_redis,
                    pg_pool=lambda: _get_app_pg_pool(request))
                if spec_resolved.id == CONNECTION_HUB_BUNDLE_ID else None
            ),
            app_errors(endpoint_spec.errors),
        ):
            _mark_peer_phase(phases, "prep")
            result = await _invoke_bundle_callable(fn, **extra)
            _mark_peer_phase(phases, "handler")
            if endpoint_spec.errors == ERRORS_PRIVATE:
                result = keep_stream_errors_private(result)
    except HTTPException:
        raise
    except Exception as e:
        _raise_if_evicted_generation(
            e,
            tenant=tenant_id,
            project=project_id,
            application_id=spec_resolved.id,
        )
        logger.exception(
            "Bundle operation failed tenant=%s project=%s bundle=%s route=%s method=%s operation=%s endpoint=%s",
            tenant_id,
            project_id,
            spec_resolved.id,
            route,
            request_method,
            operation,
            endpoint_spec.method_name,
        )
        raise HTTPException(status_code=500, detail=failed_answer(f"{operation}()"))

    http_response = _coerce_bundle_http_response(result)
    if http_response is not None:
        return http_response

    return {
        "status": "ok",
        "tenant": tenant_id,
        "project": project_id,
        "bundle_id": spec_resolved.id,
        "conversation_id": payload.conversation_id,
        operation: result,
    }
