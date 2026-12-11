# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Elena Viter

# kdcube_ai_app/apps/chat/sdk/runtime/bootstrap.py
from __future__ import annotations
import os, logging

import os
import traceback
from dataclasses import asdict

import sys
import json
import base64
import importlib
import logging
from typing import Any, Dict, Optional
from contextvars import ContextVar

from kdcube_ai_app.apps.chat.emitters import (
    ChatRelayCommunicator,
    ChatCommunicator,
)
from kdcube_ai_app.apps.chat.sdk.config import get_settings
from kdcube_ai_app.apps.chat.sdk.runtime.tool_module_bindings import bind_module_target
from kdcube_ai_app.apps.chat.sdk.runtime.portable_spec import PortableSpec
from kdcube_ai_app.infra.service_hub.inventory import (
    ConfigRequest,
    create_workflow_config,
    ModelServiceBase,
)
from kdcube_ai_app.storage.storage import IStorageBackend

logger = logging.getLogger(__name__)

# Execution/runtime processes should keep Redis pools tiny.
if os.getenv("EXECUTION_MODE") or os.getenv("EXECUTION_ID") or os.getenv("EXECUTION_SANDBOX"):
    try:
        from kdcube_ai_app.infra.gateway.config import get_gateway_config, set_gateway_config
        cfg = get_gateway_config()
        pools_cfg = getattr(cfg, "pools", None)
        if pools_cfg is not None:
            # cap redis connections to 1 in execution runtimes
            pools_cfg.redis_max_connections = 1
            set_gateway_config(cfg)
    except Exception:
        pass

try:
    import cloudpickle
except Exception:  # pragma: no cover
    cloudpickle = None


# ---------------------------
# helpers for generic CV blob
# ---------------------------

_LEGACY_ENVELOPE_KINDS = frozenset({"json", "pickle_b64", "repr"})



def _mark_named_service_denials_unavailable() -> None:
    """The conversation's named-service denials did not reach this runtime."""
    try:
        from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers.client_tools import (
            mark_named_service_denials_unavailable,
        )
        mark_named_service_denials_unavailable()
    except Exception:
        print("named-service denials could not be marked unavailable", file=sys.stderr)

def _decode_value(packed: Any) -> Any:
    """The inverse of ``snapshot._encode_value``, which stores a value as plain JSON.

    The snapshot writes primitives, lists and dicts as they are, so the value is
    restored as it is. An older writer wrapped values as ``{"kind": ..., "data": ...}``;
    only that exact shape is unwrapped. Reading every dict through it returned
    ``dict.get("data")``, so every dict-valued ContextVar (the request trace and the
    bundle call context among them) came back as ``None``.
    """
    if (
        isinstance(packed, dict)
        and set(packed) == {"kind", "data"}
        and packed.get("kind") in _LEGACY_ENVELOPE_KINDS
    ):
        kind = packed["kind"]
        data = packed["data"]
        if kind == "pickle_b64" and cloudpickle is not None:
            return cloudpickle.loads(base64.b64decode(data.encode("ascii")))
        return data
    return packed


# ContextVars that bootstrap restores through their own module's restore
# (run_ctx, comm_ctx, accounting). The generic snapshot restore runs after those
# and must not overwrite them: in a sandbox child the dedicated restore sets the
# child's own values (run_ctx's output and work dirs come from the child's
# environment), and the generic snapshot only holds the parent's.
_DEDICATED_RESTORE_MODULES = (
    "kdcube_ai_app.apps.chat.sdk.runtime.run_ctx",
    "kdcube_ai_app.apps.chat.sdk.runtime.comm_ctx",
    "kdcube_ai_app.infra.accounting",
)


def _dedicated_contextvars() -> set[int]:
    owned: set[int] = set()
    for name in _DEDICATED_RESTORE_MODULES:
        module = sys.modules.get(name)
        if module is None:
            continue
        for value in vars(module).values():
            if isinstance(value, ContextVar):
                owned.add(id(value))
    return owned


def _find_cv_in_child(entry: dict) -> Optional[ContextVar]:
    # Prefer exact module.attr match if present
    mod = entry.get("module")
    attr = entry.get("attr")
    if mod and attr:
        try:
            m = importlib.import_module(mod)
            maybe = getattr(m, attr, None)
            if isinstance(maybe, ContextVar):
                return maybe
        except Exception:
            pass

    # Fallback: scan by ContextVar.name
    want_name = entry.get("name")
    if want_name:
        for m in list(sys.modules.values()):
            if not m:
                continue
            try:
                for a, v in vars(m).items():
                    if isinstance(v, ContextVar) and getattr(v, "name", None) == want_name:
                        return v
            except Exception:
                continue
    return None


def restore_all_contextvars(snapshot: dict) -> dict:
    restored, missing = 0, 0
    dedicated = _dedicated_contextvars()
    for e in (snapshot or {}).get("entries", []):
        cv = _find_cv_in_child(e)
        if not cv:
            missing += 1
            continue
        if id(cv) in dedicated:
            continue  # restored by its own module's restore_ctxvars
        try:
            cv.set(_decode_value(e["value"]))
            restored += 1
        except Exception:
            missing += 1
    return {"restored": restored, "missing": missing}


# ---------------------------
# env / service / registry
# ---------------------------

def apply_env(env_map: Dict[str, str]):
    for k, v in (env_map or {}).items():
        try:
            os.environ[k] = v
        except Exception:
            pass


def make_model_service(spec: PortableSpec) -> ModelServiceBase:
    cfg_req = ConfigRequest(**asdict(spec.model_config))
    cfg = create_workflow_config(cfg_req)
    return ModelServiceBase(cfg)


def make_chat_comm(spec: PortableSpec) -> Optional[ChatCommunicator]:
    if not spec.comm:
        return None
    data_bus_spec = spec.comm.data_bus if isinstance(spec.comm.data_bus, dict) else {}
    redis_url = data_bus_spec.get("redis_url") if isinstance(data_bus_spec, dict) else None
    # ChatRelayCommunicator will pick redis URL from env (REDIS_URL) if not overridden.
    # When the parent exported an explicit Data Bus Redis URL, reuse it so
    # generated/isolated code publishes to the same durable stream fabric.
    relay = ChatRelayCommunicator(redis_url=redis_url, channel=spec.comm.channel)
    comm = ChatCommunicator(
        emitter=relay,
        service=spec.comm.service,
        conversation=spec.comm.conversation,
        room=spec.comm.room,
        target_sid=spec.comm.target_sid,
        user_id=spec.comm.user_id,
        user_type=spec.comm.user_type,
        tenant=spec.comm.tenant,
        project=spec.comm.project,
    )
    recording = spec.comm.recording or {}
    if isinstance(recording, dict) and recording.get("enabled"):
        scopes = recording.get("scopes")
        if isinstance(scopes, list) and scopes:
            first = True
            for rule in scopes:
                if not isinstance(rule, dict):
                    continue
                comm.record(
                    rule.get("filter"),
                    scope=rule.get("scope"),
                    mode="replace" if first else "append",
                    max_events=recording.get("max_events"),
                )
                first = False
        else:
            comm.record(
                recording.get("filter"),
                mode="replace",
                max_events=recording.get("max_events"),
            )
    return comm

def make_registry(spec: PortableSpec) -> Dict[str, Any]:
    """
    Build runtime registry objects inside the child process.
    Keep this lightweight; do not ship connection pools across processes.
    """
    reg: Dict[str, Any] = {}
    try:
        from kdcube_ai_app.apps.chat.sdk.retrieval.kb_client import KBClient
        reg["kb_client"] = KBClient(pool=None)  # lazy-init pool later
    except Exception:
        pass
    # Named-service client policy: without these, tools running in this child
    # see an empty config and collapse to the read-only defaults — a send/
    # upsert made from generated code would be denied while the same direct
    # call passes.
    ns_context = getattr(spec, "named_services_context", None)
    if isinstance(ns_context, dict):
        props = ns_context.get("bundle_props")
        if isinstance(props, dict) and props:
            reg["bundle_props"] = props
        client_id = str(ns_context.get("client_id") or "")
        if client_id:
            reg["client_id"] = client_id
    return reg


def bind_into_module(module, *, svc: ModelServiceBase, registry: Any = None, integrations: Dict[str, Any] | None = None):
    # bind at the module level
    _bind_target(module, svc=svc, registry=registry, integrations=integrations)


class _LocalFSBackend:
    """
    Minimal backend with write_text(rel_path, content), used by FileAccountingStorage.
    It writes under base_dir (defaults to env KDCUBE_STORAGE_PATH or /tmp/kdcube).
    """
    def __init__(self, base_dir: Optional[str] = None):
        _settings = get_settings()
        # self.base_dir = base_dir or os.environ.get("KDCUBE_STORAGE_PATH") or "/tmp/kdcube"
        self.base_dir = base_dir or _settings.STORAGE_PATH or "/tmp/kdcube"

    def write_text(self, path: str, content: str, encoding: str = "utf-8") -> None:
        from pathlib import Path
        p = Path(self.base_dir) / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding=encoding)

def _make_storage_backend_from_spec(spec: PortableSpec) -> IStorageBackend|_LocalFSBackend:
    storage_path = None
    try:
        from kdcube_ai_app.storage.storage import create_storage_backend

        storage_path = (
            (spec.accounting_storage or {}).get("storage_path")
            or get_settings().STORAGE_PATH
            or os.environ.get("KDCUBE_STORAGE_PATH")
        )
        logger.info(f"[Bootstrap._make_storage_backend_from_spec]. Using accounting storage path: {storage_path}")
        if storage_path:
            kdcube_storage_backend = create_storage_backend(storage_path, **{})
            return kdcube_storage_backend

    except Exception:
        print(traceback.format_exc(), file=sys.stderr)
    return _LocalFSBackend(storage_path)

# -----------------------------------
# bootstrap (called from child)
# -----------------------------------

def _bind_target(target, *, svc, registry=None, integrations=None):
    try:
        bind_module_target(
            target,
            svc=svc,
            registry=registry,
            integrations=integrations,
        )
    except Exception:
        pass


def _build_integrations_from_spec(spec: PortableSpec) -> Dict[str, Any] | None:
    if not spec.integrations:
        return None
    integrations: Dict[str, Any] = dict(spec.integrations.__dict__ or {})
    cache_cfg = integrations.get("kv_cache")
    if cache_cfg:
        try:
            from kdcube_ai_app.infra.service_hub.cache import create_kv_cache_from_config
            integrations["kv_cache"] = create_kv_cache_from_config(cache_cfg)
        except Exception:
            integrations["kv_cache"] = None
    return integrations

def _load_runtime_globals_from_env() -> Dict[str, Any]:
    raw = os.environ.get("RUNTIME_GLOBALS_JSON") or ""
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}

def _build_tool_subsystem_from_runtime_globals(
        *,
        runtime_globals: Dict[str, Any] | None,
        svc: ModelServiceBase,
        comm: ChatCommunicator,
        registry: Any | None,
        integrations: Dict[str, Any] | None,
        hosting_service: Any | None = None,
) -> Any | None:
    try:
        from kdcube_ai_app.infra.plugin.bundle_registry import BundleSpec
        from kdcube_ai_app.apps.chat.sdk.runtime.tool_subsystem import ToolSubsystem
    except Exception:
        return None

    rg = runtime_globals or {}
    if not rg:
        rg = _load_runtime_globals_from_env()
    if not rg:
        return None

    bundle_dict = rg.get("BUNDLE_SPEC")
    if not isinstance(bundle_dict, dict):
        return None

    try:
        bundle_spec = BundleSpec(**bundle_dict)
    except Exception:
        return None

    raw_tool_specs = rg.get("RAW_TOOL_SPECS")
    if not isinstance(raw_tool_specs, list):
        raw_tool_specs = []

    event_specs = rg.get("EVENT_SOURCE_SPECS")
    if not isinstance(event_specs, list):
        event_specs = []

    ctx_client = None
    if isinstance(integrations, dict):
        ctx_client = integrations.get("ctx_client")

    mcp_subsystem = None
    mcp_specs = rg.get("MCP_TOOL_SPECS")
    if isinstance(mcp_specs, list) and mcp_specs:
        try:
            from kdcube_ai_app.apps.chat.sdk.runtime.mcp.mcp_tools_subsystem import MCPToolsSubsystem
            mcp_services = rg.get("MCP_SERVICES")
            mcp_subsystem = MCPToolsSubsystem(
                bundle_id=bundle_spec.id,
                mcp_tool_specs=mcp_specs,
                cache=(integrations or {}).get("kv_cache") if isinstance(integrations, dict) else None,
                services_config=mcp_services if isinstance(mcp_services, dict) and mcp_services else None,
                env_json=os.environ.get("MCP_SERVICES") or "",
            )
        except Exception:
            mcp_subsystem = None

    try:
        return ToolSubsystem(
            service=svc,
            comm=comm,
            logger=logger,
            bundle_spec=bundle_spec,
            context_rag_client=ctx_client,
            registry=registry,
            raw_tool_specs=raw_tool_specs,
            tool_runtime=rg.get("TOOL_RUNTIME") if isinstance(rg.get("TOOL_RUNTIME"), dict) else None,
            tool_traits=rg.get("TOOL_TRAITS") if isinstance(rg.get("TOOL_TRAITS"), dict) else None,
            allowed_tool_names_by_alias=(
                rg.get("ALLOWED_TOOL_NAMES_BY_ALIAS")
                if isinstance(rg.get("ALLOWED_TOOL_NAMES_BY_ALIAS"), dict)
                else None
            ),
            event_specs=event_specs,
            mcp_subsystem=mcp_subsystem,
            hosting_service=hosting_service,
        )
    except Exception:
        return None


def _make_hosting_service_for_runtime(comm: ChatCommunicator | None) -> Any | None:
    if comm is None:
        return None
    try:
        from kdcube_ai_app.apps.chat.sdk.storage.conversation_store import ConversationStore
        from kdcube_ai_app.apps.chat.sdk.runtime.harness.workspace.hosting import ApplicationHostingService

        storage_path = get_settings().STORAGE_PATH
        if not storage_path:
            return None
        return ApplicationHostingService(
            store=ConversationStore(storage_path),
            comm=comm,
            logger=logger,
        )
    except Exception:
        logger.debug("failed to create runtime hosting service", exc_info=True)
        return None


def bootstrap_bind_all(spec_json: str, *,
                       module_names: list[str],
                       bootstrap_env: bool = True) -> dict:
    """
    Single-shot bootstrap:
      - apply env and restore ContextVars once
      - build services/registry once
      - bind into every module in module_names (module and module.tools)
      - rebuild communicator once
    Safe to call multiple times (binders are idempotent).
    """
    spec = PortableSpec.from_json(spec_json)

    # 1) env passthrough
    if bootstrap_env:
        try:
            apply_env(spec.env_passthrough)
        except Exception:
            print("apply_env failed", file=sys.stderr)

    # 2) Best-effort generic ContextVar snapshot first. The dedicated pockets
    #    below (run_ctx, accounting, comm_ctx) restore after it, so they keep
    #    the last word on the ContextVars they own.
    if spec.cv_snapshot:
        try:
            for e in (spec.cv_snapshot or {}).get("entries", []):
                mod = (e or {}).get("module")
                if mod:
                    try:
                        importlib.import_module(mod)
                    except Exception:
                        pass
        except Exception:
            pass
        try:
            restore_all_contextvars(spec.cv_snapshot)
        except Exception:
            print("generic CV restore failed", file=sys.stderr)

    # 3) run_ctx/accounting CVs
    try:
        from kdcube_ai_app.apps.chat.sdk.runtime import run_ctx as _run_ctx
        if hasattr(_run_ctx, "restore_ctxvars_from_env"):
            _run_ctx.restore_ctxvars_from_env()
        if spec.contextvars and spec.contextvars.get("run_ctx"):
            _run_ctx.restore_ctxvars(spec.contextvars["run_ctx"])
    except Exception:
        print("run_ctx restore failed", file=sys.stderr)

    try:
        from kdcube_ai_app.infra import accounting as _acct
        storage_backend = _make_storage_backend_from_spec(spec)
        snap = (spec.contextvars or {}).get("accounting") or {}
        _acct.restore_ctxvars(snap, storage_backend=storage_backend, enabled=True)
    except Exception:
        print("accounting restore failed", file=sys.stderr)

    try:
        from kdcube_ai_app.apps.chat.sdk.runtime import comm_ctx as _comm_ctx
        if spec.contextvars and spec.contextvars.get("comm_ctx"):
            _comm_ctx.restore_ctxvars(spec.contextvars["comm_ctx"])
    except Exception:
        print("comm_ctx restore failed", file=sys.stderr)
        _mark_named_service_denials_unavailable()

    # 4) make services/registry once
    try:
        # model_config may be a pydantic model or a plain dict
        mc = spec.model_config
        if hasattr(mc, "model_dump"):
            cfg_req = ConfigRequest(**mc.model_dump())
        elif isinstance(mc, dict):
            cfg_req = ConfigRequest(**mc)
        else:
            # last resort: dataclass-like
            from dataclasses import asdict as _asdict
            cfg_req = ConfigRequest(**_asdict(mc))
        cfg = create_workflow_config(cfg_req)
        svc = ModelServiceBase(cfg)
    except Exception:
        print("make_model_service failed", file=sys.stderr)
        raise

    try:
        registry = make_registry(spec)
    except Exception:
        registry = {}

    # 5) communicator once (needed for tool subsystem)
    comm = None
    try:
        comm = make_chat_comm(spec)
        if comm:
            from kdcube_ai_app.apps.chat.sdk.runtime.comm_ctx import set_comm
            set_comm(comm)
    except Exception:
        print("make_chat_comm failed", file=sys.stderr)

    # 6) Build integrations + tool subsystem
    integrations = _build_integrations_from_spec(spec)
    hosting_service = _make_hosting_service_for_runtime(comm)
    try:
        if comm:
            tool_subsystem = _build_tool_subsystem_from_runtime_globals(
                runtime_globals=None,
                svc=svc,
                comm=comm,
                registry=registry,
                integrations=integrations,
                hosting_service=hosting_service,
            )
            if tool_subsystem is not None:
                if integrations is None:
                    integrations = {}
                integrations["tool_subsystem"] = tool_subsystem
    except Exception:
        pass

    # 7) bind into every module (module and module.tools)
    for name in module_names or []:
        try:
            m = importlib.import_module(name)
            bind_into_module(
                m,
                svc=svc,
                registry=registry,
                integrations=integrations,
            )
        except Exception:
            print(f"bind_into_module failed for {name}", file=sys.stderr)

    return {"ok": True}

def bootstrap_from_spec(spec_json: str, *, tool_module, bootstrap_env: bool = False) -> Dict[str, Any]:
    """
    Child-side bootstrap. Safe to call multiple times (idempotent-ish).
    - Applies env_passthrough
    - Restores run_ctx/accounting CVs (and best-effort generic CV snapshot)
    - Rebuilds ModelService + registry, binds them into tool_module
    - Rebuilds communicator and sets COMM_CV
    """
    # Parse spec
    spec = PortableSpec.from_json(spec_json)

    # 1) ENV first for child-runtime bootstrap only. OUTPUT_DIR/WORKDIR are
    # copied into run_ctx below; SDK code should read OUTDIR_CV/WORKDIR_CV, not
    # process-global env, after bootstrap completes.
    if bootstrap_env:
        try:
            apply_env(spec.env_passthrough)
            print(f"env_passthrough restore done")
        except Exception:
            print(f"apply_env failed {traceback.format_exc()}", file=sys.stderr)

    # 2) Best-effort generic ContextVar snapshot first. The dedicated pockets
    #    below (run_ctx, accounting, comm_ctx) restore after it, so they keep
    #    the last word on the ContextVars they own.
    if spec.cv_snapshot:
        # Preload declaring modules to improve attr-based resolution
        try:
            for e in (spec.cv_snapshot or {}).get("entries", []):
                mod = (e or {}).get("module")
                if mod:
                    try:
                        importlib.import_module(mod)
                    except Exception:
                        pass
        except Exception:
            pass
        try:
            stats = restore_all_contextvars(spec.cv_snapshot)
            # optional debug:
            # logger.debug("Generic CV restore: %s", stats)
        except Exception:
            print("generic CV restore failed", file=sys.stderr)

    # 3) Module-specific ContextVars restoration
    #    2.1 run_ctx: fallback from env → OUTDIR_CV/WORKDIR_CV, then restore snapshot
    try:
        from kdcube_ai_app.apps.chat.sdk.runtime import run_ctx as _run_ctx
        # at child-runtime bootstrap, copy OUTPUT_DIR / WORKDIR into CVs if empty
        if hasattr(_run_ctx, "restore_ctxvars_from_env"):
            _run_ctx.restore_ctxvars_from_env()
        # then restore the parent snapshot (OUTDIR_CV/WORKDIR_CV/SOURCE_ID_CV)
        if spec.contextvars and spec.contextvars.get("run_ctx"):
            _run_ctx.restore_ctxvars(spec.contextvars["run_ctx"])
        print(f"run_ctx restore done")
    except Exception:
        print(f"run_ctx restore failed {traceback.format_exc()}", file=sys.stderr)

    #    2.2 accounting: reconstruct a fresh AccountingContext and init storage
    try:
        from kdcube_ai_app.infra import accounting as _acct
        storage_backend = _make_storage_backend_from_spec(spec)
        snap = (spec.contextvars or {}).get("accounting") or {}
        _acct.restore_ctxvars(snap, storage_backend=storage_backend, enabled=True)
        print(f"acct restore done")
    except Exception:
        print(f"accounting restore failed {traceback.format_exc()}", file=sys.stderr)

    #    2.3 comm_ctx: restore BUNDLE_ID_CV so get_secret("b:...") resolves bundle-level keys
    try:
        from kdcube_ai_app.apps.chat.sdk.runtime import comm_ctx as _comm_ctx
        if spec.contextvars and spec.contextvars.get("comm_ctx"):
            _comm_ctx.restore_ctxvars(spec.contextvars["comm_ctx"])
            print(f"comm_ctx restore done")
    except Exception:
        print(f"comm_ctx restore failed {traceback.format_exc()}", file=sys.stderr)
        _mark_named_service_denials_unavailable()

    # 4) Build services/registry/integrations; bind into tool module
    try:
        svc = make_model_service(spec)
        print("Model service initialized")
    except Exception as e:
        print(f"make_model_service failed {traceback.format_exc()}", file=sys.stderr)
        raise

    try:
        registry = make_registry(spec)
    except Exception:
        registry = {}

    # 5) Rebuild communicator and set COMM_CV (optional)
    comm = None
    try:
        comm = make_chat_comm(spec)
        if comm:
            from kdcube_ai_app.apps.chat.sdk.runtime.comm_ctx import set_comm
            set_comm(comm)
    except Exception:
        logger.exception(f"make_chat_comm / set_comm failed {traceback.format_exc()}")

    integrations = _build_integrations_from_spec(spec)
    hosting_service = _make_hosting_service_for_runtime(comm)
    try:
        if comm:
            tool_subsystem = _build_tool_subsystem_from_runtime_globals(
                runtime_globals=None,
                svc=svc,
                comm=comm,
                registry=registry,
                integrations=integrations,
                hosting_service=hosting_service,
            )
            if tool_subsystem is not None:
                if integrations is None:
                    integrations = {}
                integrations["tool_subsystem"] = tool_subsystem
    except Exception:
        pass

    try:
        bind_into_module(
            tool_module,
            svc=svc,
            registry=registry,
            integrations=integrations,
        )
    except Exception:
        logger.exception(f"bind_into_module failed {traceback.format_exc()}")

    return {"ok": True}
