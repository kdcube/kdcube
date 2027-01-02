# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

# chat/proc/web_app.py
"""
Processor service: runs the queue processor and exposes minimal integrations API.
"""
import asyncio
import faulthandler
import logging
import os
import signal
import sys
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv, find_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import JSONResponse
from starlette.datastructures import MutableHeaders

# Default component identity for shared .env usage
os.environ.setdefault("GATEWAY_COMPONENT", "proc")

_ENV_DIR = Path(__file__).resolve().parent
_CONFIG_DIR = os.environ.get("KDCUBE_CONFIG_DIR")
_IN_CONTAINER = Path("/.dockerenv").exists()

if _CONFIG_DIR:
    _CONFIG_ENV = Path(_CONFIG_DIR) / ".env.proc"
    if _CONFIG_ENV.exists():
        load_dotenv(_CONFIG_ENV, override=True)
elif not _IN_CONTAINER:
    # Local dev only (avoid overriding compose envs in containers).
    load_dotenv(_ENV_DIR / ".env.proc", override=True)

if not _IN_CONTAINER:
    load_dotenv(find_dotenv(usecwd=False))

# Ensure per-replica instance id is set (do not override explicit env)
os.environ.setdefault("INSTANCE_ID", f"proc-{uuid.uuid4().hex[:8]}")

from kdcube_ai_app.apps.utils.private_errors import told_to_caller
from kdcube_ai_app.apps.utils.cors import configure_cors
from kdcube_ai_app.apps.middleware.count_after_proof import count_if_not_counted
from kdcube_ai_app.apps.middleware.gateway_policy import STATE_PRESSED_ROUTE
from kdcube_ai_app.apps.middleware.request_trace import RequestTraceMiddleware, shared_cacheable
from kdcube_ai_app.apps.utils.request_trace import update_trace
from kdcube_ai_app.apps.middleware.gateway import (
    STATE_FLAG,
    STATE_AUTH_MODE,
    STATE_SESSION,
    STATE_USER_TYPE,
    bind_stream_id_to_request_state,
)
from kdcube_ai_app.apps.middleware.token_extract import extract_auth_tokens_from_query_params
from kdcube_ai_app.apps.middleware.asset_route import (
    STATE_ASSET_ROUTE,
    AssetRefusal,
    AssetRoute,
    match_asset_route,
)
from kdcube_ai_app.apps.chat.proc.rest.integrations.asset_serving import asset_response
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.request_auth import (
    CONNECTION_HUB_DELEGATED_BEARER_ONLY,
)
from kdcube_ai_app.infra.gateway.config import (
    get_gateway_config,
    apply_gateway_config_from_cache,
    apply_gateway_config_from_env,
    should_force_gateway_config_from_env,
    subscribe_gateway_config_updates,
    GatewayConfigFactory,
    gateway_config_cache_key,
)
from kdcube_ai_app.infra.gateway.backpressure import create_atomic_chat_queue_manager
from kdcube_ai_app.infra.aws.shared_clients import close_shared_async_clients
from kdcube_ai_app.infra.plugin.bundle_loader import BundleSpec
from kdcube_ai_app.infra.rendering.link_preview import close_shared_link_preview
from kdcube_ai_app.infra.rendering.shared_browser import close_shared_browser

from kdcube_ai_app.apps.chat.emitters import ChatRelayCommunicator
from kdcube_ai_app.apps.chat.ingress.chat_submitter import ChatIngressSubmitter
from kdcube_ai_app.apps.chat.ingress.resolvers import (
    get_fastapi_adapter,
    get_fast_api_accounting_binder,
    INSTANCE_ID,
    CHAT_APP_PORT,
    CHAT_PROCESSOR_PORT,
    REDIS_URL,
    get_pg_pool,
    get_conversation_system,
    get_shared_async_redis_client,
    close_redis_clients,
    get_redis_monitor_instance,
    get_heartbeats_mgr_and_middleware,
    get_external_request_processor,
    service_health_checker,
)
from kdcube_ai_app.apps.chat.sdk.config import get_settings, log_secret_statuses_async
from kdcube_ai_app.apps.chat.sdk.infra.economics.policy import EconomicsLimitException
from kdcube_ai_app.apps.chat.sdk.runtime.local_sidecars import shutdown_all_local_sidecars
from kdcube_ai_app.apps.chat.proc.app_lifecycle import ProcApplicationLifecycle
from kdcube_ai_app.apps.chat.proc.rest.integrations import mount_integrations_routers
from kdcube_ai_app.apps.chat.proc.rest.integrations.application_site_readiness import (
    browser_wait_response,
)
from kdcube_ai_app.infra.plugin.bundle_store import (
    load_registry as load_bundle_runtime_registry,
    resolve_bundle_spec_from_store,
)
from kdcube_ai_app.infra.plugin.app_readiness import (
    ApplicationNotReadyError,
    application_readiness_registry,
)
from kdcube_ai_app.infra.availability.shutdown_diagnostics import (
    install_uvicorn_shutdown_diagnostics,
    log_shutdown_diagnostics,
)
from kdcube_ai_app.infra.availability.leaving import AnswerWhileLeaving, close_listeners_with_workers

# Ensure per-replica instance id is set (do not override explicit env)
os.environ.setdefault("INSTANCE_ID", f"proc-{uuid.uuid4().hex[:8]}")

import kdcube_ai_app.apps.utils.logging_config as logging_config
logging_config.configure_logging()
get_settings.cache_clear()
logger = logging.getLogger("ChatProc.WebApp")


async def _resolve_chat_bundle_spec(redis, *, tenant, project, bundle_id):
    """The chat request path's bundle spec; a pinned app this proc has not prepared refuses by name."""
    from kdcube_ai_app.infra.plugin.bundle_snapshot import BundleSnapshotError

    try:
        return await resolve_bundle_spec_from_store(redis, tenant=tenant, project=project, bundle_id=bundle_id)
    except BundleSnapshotError as exc:
        logger.warning("Pinned application source unavailable: bundle=%s code=%s reason=%s", bundle_id, exc.code, exc)
        raise HTTPException(status_code=503, detail={"code": exc.code, "message": str(exc)}) from exc


def _is_bundle_mcp_route(path: str) -> bool:
    if not path.startswith("/api/integrations/bundles/"):
        return False
    return "/mcp/" in path


def _install_crash_logging() -> None:
    try:
        faulthandler.enable(all_threads=True)
    except Exception:
        logger.warning("Failed to enable faulthandler", exc_info=True)

    # Do NOT register SIGTERM here.
    # Uvicorn / the process supervisor should own SIGTERM for graceful shutdown.
    for sig in (signal.SIGABRT, signal.SIGSEGV):
        try:
            faulthandler.register(sig, all_threads=True)
        except Exception:
            # Some signals may not be supported on all platforms.
            pass

    def _excepthook(exc_type, exc, tb):
        logger.critical("Unhandled exception", exc_info=(exc_type, exc, tb))

    sys.excepthook = _excepthook


_install_crash_logging()


def _get_uvicorn_workers_from_config() -> int:
    try:
        cfg = GatewayConfigFactory.create_from_env()
        return max(1, int(cfg.service_capacity.processes_per_instance))
    except Exception:
        logger.exception("Failed to resolve Uvicorn workers from gateway config; using 1")
        return 1


def _get_uvicorn_worker_healthcheck_timeout() -> int:
    """
    Maximum seconds Uvicorn waits for a worker to answer its startup healthcheck.

    Default to something much larger than Uvicorn's default because this app
    intentionally performs heavy per-worker lifespan initialization.
    """
    try:
        return max(5, int(os.getenv("UVICORN_TIMEOUT_WORKER_HEALTHCHECK", "60")))
    except Exception:
        logger.exception(
            "Invalid UVICORN_TIMEOUT_WORKER_HEALTHCHECK value; falling back to 60"
        )
        return 60


def _uvicorn_run_supports_timeout_worker_healthcheck(uvicorn_module) -> bool:
    try:
        import inspect
        return "timeout_worker_healthcheck" in inspect.signature(uvicorn_module.run).parameters
    except Exception:
        logger.exception("Failed to inspect uvicorn.run signature")
        return False


def _get_proc_container_stop_timeout_sec() -> int:
    """
    Effective task/container stop window from deployment configuration.

    This must match the ECS task definition stopTimeout. Task scale-in
    protection only delays selection for stop; once ECS starts shutdown, this
    window is still the hard upper bound.
    """
    try:
        return max(15, int(os.getenv("PROC_CONTAINER_STOP_TIMEOUT_SEC", "120")))
    except Exception:
        logger.exception(
            "Invalid PROC_CONTAINER_STOP_TIMEOUT_SEC value; falling back to 120"
        )
        return 120


def _get_proc_answer_while_leaving_sec() -> float:
    """
    How long a worker goes on answering requests after its stop signal.

    The proxy finds proc by its DNS name and keeps an address after the server behind it began to stop. Never more than
    a third of the stop window: the rest belongs to the running turns and the shutdown.
    """
    return min(
        get_settings().PLATFORM.SERVICE.ANSWER_WHILE_LEAVING_SEC,
        _get_proc_container_stop_timeout_sec() / 3,
    )


def _get_proc_graceful_shutdown_timeout_sec() -> int:
    """
    Uvicorn graceful shutdown budget, from the moment the worker stops answering.

    By default we keep a small buffer below the task/container stop window, less the time the worker went on
    answering, so the app shutdown path finishes before ECS hard-stops the container. Set
    PROC_UVICORN_GRACEFUL_SHUTDOWN_TIMEOUT_SEC explicitly only if deployment
    stopTimeout has been raised accordingly.
    """
    container_stop_timeout = _get_proc_container_stop_timeout_sec() - int(_get_proc_answer_while_leaving_sec())
    try:
        configured = os.getenv("PROC_UVICORN_GRACEFUL_SHUTDOWN_TIMEOUT_SEC")
        timeout = int(configured) if configured is not None else max(5, container_stop_timeout - 10)
    except Exception:
        logger.exception(
            "Invalid PROC_UVICORN_GRACEFUL_SHUTDOWN_TIMEOUT_SEC value; "
            "deriving from container stop timeout=%s",
            container_stop_timeout,
        )
        timeout = max(5, container_stop_timeout - 10)

    if timeout >= container_stop_timeout:
        adjusted = max(5, container_stop_timeout - 10)
        logger.warning(
            "PROC_UVICORN_GRACEFUL_SHUTDOWN_TIMEOUT_SEC=%s must stay below "
            "PROC_CONTAINER_STOP_TIMEOUT_SEC less the time of answering while leaving (%s); using %s",
            timeout,
            container_stop_timeout,
            adjusted,
        )
        return adjusted
    return max(5, timeout)


PROC_UVICORN_GRACEFUL_SHUTDOWN_TIMEOUT_SEC = _get_proc_graceful_shutdown_timeout_sec()


async def _safe_shutdown_step(name: str, coro, timeout: float = 5.0) -> None:
    try:
        await asyncio.wait_for(coro, timeout=timeout)
    except asyncio.TimeoutError:
        logger.warning("Shutdown step timed out: %s (>%ss)", name, timeout)
    except Exception:
        logger.exception("Shutdown step failed: %s", name)


def _begin_leaving(app: FastAPI) -> None:
    """The stop signal arrived: no new turn from the queue, and /health says so. Requests are still answered."""
    app.state.leaving = True
    processor = getattr(app.state, "processor", None)
    if processor is not None:
        processor.stop_claiming()


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info(
        "Proc lifespan startup begin: port=%s pid=%s workers_cfg=%s reload_env=%s",
        CHAT_PROCESSOR_PORT,
        os.getpid(),
        _get_uvicorn_workers_from_config(),
        get_settings().PLATFORM.SERVICE.UVICORN_RELOAD,
    )
    app.state.shutting_down = False
    app.state.draining = False
    app.state.leaving = False
    answer_while_leaving = AnswerWhileLeaving(
        seconds=_get_proc_answer_while_leaving_sec(), on_leaving=lambda: _begin_leaving(app), logger=logger)
    answer_while_leaving.install()

    # Platform key presence, read through the selected secrets provider (never a value).
    await log_secret_statuses_async(force=True)

    try:
        # Gateway adapter (used by integrations auth)
        app.state.gateway_adapter = get_fastapi_adapter()
        settings = get_settings()
        if should_force_gateway_config_from_env():
            await apply_gateway_config_from_env(
                gateway_adapter=app.state.gateway_adapter,
                tenant=settings.TENANT,
                project=settings.PROJECT,
                redis_url=REDIS_URL,
            )
            app.state.gateway_config_source = "env (forced)"
            logger.info(
                "Gateway config source: env (forced) tenant=%s project=%s",
                settings.TENANT,
                settings.PROJECT,
            )
        else:
            cache_applied = await apply_gateway_config_from_cache(
                gateway_adapter=app.state.gateway_adapter,
                tenant=settings.TENANT,
                project=settings.PROJECT,
                redis_url=REDIS_URL,
            )
            if cache_applied:
                app.state.gateway_config_source = "redis-cache"
                logger.info(
                    "Gateway config source: redis-cache tenant=%s project=%s key=%s",
                    settings.TENANT,
                    settings.PROJECT,
                    gateway_config_cache_key(tenant=settings.TENANT, project=settings.PROJECT),
                )
            else:
                source = "env"
                if os.getenv("GATEWAY_CONFIG_JSON"):
                    source = "env (GATEWAY_CONFIG_JSON)"
                app.state.gateway_config_source = source
                logger.info(
                    "Gateway config source: %s tenant=%s project=%s",
                    source,
                    settings.TENANT,
                    settings.PROJECT,
                )
        # Redis clients may be touched while loading gateway config from cache.
        # Reset them here so the steady-state pool is recreated from the final config.
        await close_redis_clients()
        app.state.gateway_config_stop = asyncio.Event()
        app.state.gateway_config_task = asyncio.create_task(
            subscribe_gateway_config_updates(
                gateway_adapter=app.state.gateway_adapter,
                tenant=settings.TENANT,
                project=settings.PROJECT,
                redis_url=REDIS_URL,
                stop_event=app.state.gateway_config_stop,
            )
        )
        gateway_config = get_gateway_config()
        app.state.chat_queue_manager = create_atomic_chat_queue_manager(
            gateway_config.redis_url,
            gateway_config,
            app.state.gateway_adapter.gateway.throttling_monitor,
        )
        app.state.acc_binder = get_fast_api_accounting_binder()
    except Exception:
        logger.exception("Proc lifespan startup failed during gateway initialization")
        raise

    # Shared Redis pools + monitor
    try:
        app.state.redis_async = get_shared_async_redis_client()
        app.state.redis_async_decode = None
        app.state.redis_sync = None
        app.state.application_site_catalog_stop = asyncio.Event()
        app.state.application_site_catalog_task = None
        logger.info("Redis pool ready (shared async only)")
    except Exception:
        logger.exception("Failed to initialize shared async Redis pool")
        raise
    try:
        app.state.redis_monitor = await get_redis_monitor_instance()
    except Exception:
        logger.exception("Failed to start Redis connection monitor")
        raise

    # Relay communicator (processor publishes through it)
    app.state.chat_comm = ChatRelayCommunicator(redis_url=REDIS_URL, channel="chat.events")

    # Postgres
    app.state.pg_pool = await get_pg_pool()
    from kdcube_ai_app.auth.session_authority_runtime import (
        prepare_configured_session_authority,
    )

    app.state.session_authority = await prepare_configured_session_authority(
        pg_pool=app.state.pg_pool,
        settings=settings,
        redis=app.state.redis_async,
    )

    try:
        from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.authentication_surface import (
            maybe_install_connection_hub_authentication_surface,
        )

        maybe_install_connection_hub_authentication_surface(
            app.state.gateway_adapter,
            redis=getattr(app.state, "redis_async", None),
            pg_pool=app.state.pg_pool,
            tenant=settings.TENANT,
            project=settings.PROJECT,
        )
    except Exception as e:
        logger.warning("Failed to install Connection Hub authentication surface: %s", e)

    try:
        from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.serving import (
            install_delegated_serving_resolvers,
        )

        await install_delegated_serving_resolvers(
            app,
            redis=getattr(app.state, "redis_async", None),
            tenant=settings.TENANT,
            project=settings.PROJECT,
        )
    except Exception as e:
        logger.warning("Failed to install delegated serving resolvers: %s", e)

    try:
        from kdcube_ai_app.apps.middleware.economics_role import EconomicsRoleResolver
        _econ_role_resolver = EconomicsRoleResolver(
            pg_pool=app.state.pg_pool,
            tenant=settings.TENANT,
            project=settings.PROJECT,
        )
        app.state.gateway_adapter.set_econ_role_resolver(
            _econ_role_resolver.resolve_role_for_user_id
        )
        app.state.gateway_adapter.register_post_session_create_hook(
            _econ_role_resolver.ensure_baseline_subscription_for_session
        )
    except Exception as e:
        logger.warning("Failed to attach economics role resolver: %s", e)

    port = CHAT_PROCESSOR_PORT

    async def agentic_app_func(comm_context: "ExternalEventPayload"):
        """
        Entry-point invoked by the processor.
        """
        import inspect
        from kdcube_ai_app.infra.plugin.bundle_loader import get_workflow_instance_async, run_background_job
        from kdcube_ai_app.infra.jobs.stream import BACKGROUND_JOB_OPERATION
        from kdcube_ai_app.infra.service_hub.inventory import (
            ConfigRequest,
            create_workflow_config,
            resolve_config_request_secrets,
        )

        bundle_id = comm_context.routing.bundle_id
        tenant_id = getattr(getattr(comm_context, "actor", None), "tenant_id", None) or get_settings().TENANT
        project_id = getattr(getattr(comm_context, "actor", None), "project_id", None) or get_settings().PROJECT
        cfg_req = ConfigRequest(**(comm_context.config.values or {}))
        cfg_req = await resolve_config_request_secrets(cfg_req, bundle_id=bundle_id)
        wf_config = create_workflow_config(cfg_req)
        spec_resolved = await _resolve_chat_bundle_spec(
            app.state.redis_async,
            tenant=tenant_id,
            project=project_id,
            bundle_id=bundle_id,
        )
        if not spec_resolved:
            raise HTTPException(status_code=404, detail=f"Bundle {bundle_id} not found")

        wf_config.ai_bundle_spec = spec_resolved
        spec = BundleSpec(
            id=spec_resolved.id,
            path=spec_resolved.path,
            module=spec_resolved.module,
            singleton=bool(spec_resolved.singleton),
        )
        try:
            workflow, _ = await get_workflow_instance_async(
                spec=spec,
                config=wf_config,
                comm_context=comm_context,
                pg_pool=app.state.pg_pool,
                redis=app.state.redis_async,
            )
        except ApplicationNotReadyError:
            raise
        except Exception as e:
            logger.exception(
                "Failed to load requested bundle: bundle=%s tenant=%s project=%s",
                getattr(spec_resolved, "id", bundle_id),
                tenant_id,
                project_id,
            )
            raise RuntimeError(
                f"Bundle {getattr(spec_resolved, 'id', bundle_id)} failed to load: "
                f"{type(e).__name__}: {e}"
            ) from e

        request_payload = comm_context.request.payload if isinstance(comm_context.request.payload, dict) else {}
        request_external_events = list(comm_context.request.external_events or [])
        state = {
            "request_id": comm_context.request.request_id,
            "tenant": comm_context.actor.tenant_id,
            "project": comm_context.actor.project_id,
            "user": comm_context.user.user_id,
            "user_type": comm_context.user.user_type,
            "session_id": comm_context.routing.session_id,
            "conversation_id": (comm_context.routing.conversation_id or comm_context.routing.session_id),
            "external_events": request_external_events,
            "turn_id": comm_context.routing.turn_id,
            "history": comm_context.request.chat_history or [],
            "final_answer": "",
            "followups": [],
            "step_logs": [],
            "start_time": comm_context.meta.created_at,
        }
        if hasattr(workflow, "set_state"):
            maybe = workflow.set_state(state)
            if inspect.isawaitable(maybe):
                await maybe

        async def _call_turn_completed_hook(
                *,
                status: str,
                result: dict | None = None,
                error: BaseException | None = None,
                reason: str | None = None,
        ) -> None:
            hook = getattr(workflow, "on_turn_completed", None)
            if not callable(hook):
                return
            kwargs = {
                "state": state,
                "result": result,
                "error": error,
                "status": status,
                "reason": reason,
                "comm_context": comm_context,
                "command": command,
            }
            try:
                sig = inspect.signature(hook)
                params_sig = sig.parameters
                accepts_kwargs = any(
                    p.kind == inspect.Parameter.VAR_KEYWORD
                    for p in params_sig.values()
                )
                if not accepts_kwargs:
                    kwargs = {k: v for k, v in kwargs.items() if k in params_sig}
            except Exception:
                pass
            try:
                maybe = hook(**kwargs)
                if inspect.isawaitable(maybe):
                    await asyncio.wait_for(maybe, timeout=10.0)
            except Exception:
                logger.warning("Bundle on_turn_completed hook failed", exc_info=True)

        params = dict(request_payload)
        params.setdefault("external_events", request_external_events)
        command = comm_context.request.operation or params.pop("command", None)

        result = None
        hook_status = "completed"
        hook_error = None
        hook_reason = None
        try:
            if command == BACKGROUND_JOB_OPERATION:
                result = await run_background_job(
                    workflow, bundle_id=bundle_id, tenant=tenant_id, project=project_id, params=params,
                )
            else:
                fn = getattr(workflow, command) if (command and hasattr(workflow, command)) else workflow.run
                if inspect.iscoroutinefunction(fn):
                    result = await fn(**params)
                else:
                    result = await asyncio.to_thread(fn, **params)
                    if inspect.isawaitable(result):
                        result = await result
            hook_status = "completed"
            return result or {}
        except asyncio.CancelledError as e:
            hook_status = "cancelled"
            hook_error = e
            hook_reason = "task_cancelled"
            raise
        except Exception as e:
            hook_status = "error"
            hook_error = e
            hook_reason = type(e).__name__
            logger.exception("The app's work failed: bundle=%s command=%s", bundle_id, command)
            if not isinstance(e, EconomicsLimitException):
                result = {"error_message": told_to_caller(e, "This work"), "final_answer": "An error occurred."}
                return result
        finally:
            await _call_turn_completed_hook(
                status=hook_status,
                result=result if isinstance(result, dict) else None,
                error=hook_error,
                reason=hook_reason,
            )

    try:
        # The lifespan below uses this name for the shared async client (the
        # application lifecycle, the request processor, the bundle registry).
        redis_async = app.state.redis_async
        from kdcube_ai_app.infra.redis.client import get_health_redis_client

        app.state.redis_health = get_health_redis_client(REDIS_URL)
        from kdcube_ai_app.infra.metrics.pool_stats import build_pool_metadata

        def _heartbeat_metadata():
            metadata = build_pool_metadata(
                pg_pool=app.state.pg_pool,
                redis_clients={
                    "async": app.state.redis_async,
                    "health": app.state.redis_health,
                },
            )
            processor = getattr(app.state, "processor", None)
            if processor is not None:
                metadata["processor"] = processor.get_runtime_metadata()
            # The process's Redis identity, so the metrics exporter reads this process's own pressure snapshots
            # by exact key (the board writes kdcube:metrics:problem_board:pressure:v1:<process_ref>), never by a scan
            from kdcube_ai_app.infra.redis.factory import redis_client_name_prefix

            metadata["process_ref"] = redis_client_name_prefix()
            return metadata

        middleware, heartbeat_manager = get_heartbeats_mgr_and_middleware(
            service_type="chat",
            service_name="proc",
            port=port,
            redis_client=app.state.redis_async,
            heartbeat_redis_client=app.state.redis_health,
            metadata_provider=_heartbeat_metadata,
        )
        health_checker = service_health_checker(middleware)

        app.state.middleware = middleware
        app.state.heartbeat_manager = heartbeat_manager
        app.state.health_checker = health_checker

        conversation_browser, conversation_index, conversation_store = await get_conversation_system(app.state.pg_pool)
        app.state.conversation_browser = conversation_browser
        app.state.conversation_index = conversation_index
        app.state.conversation_store = conversation_store
        app.state.chat_submitter = ChatIngressSubmitter(app=app)

        applications_config = settings.PLATFORM.APPLICATIONS
        app.state.application_lifecycle = ProcApplicationLifecycle(
            tenant=settings.TENANT,
            project=settings.PROJECT,
            redis=redis_async,
            pg_pool=app.state.pg_pool,
            concurrency=applications_config.APPLICATION_PREPARATION_CONCURRENCY,
            retry_initial_seconds=applications_config.APPLICATION_PREPARATION_RETRY_INITIAL_SECONDS,
            retry_max_seconds=applications_config.APPLICATION_PREPARATION_RETRY_MAX_SECONDS,
            logger=logger,
        )

        processor = get_external_request_processor(
            middleware,
            agentic_app_func,
            app,
            redis=redis_async,
            application_lifecycle=app.state.application_lifecycle,
        )
        app.state.processor = processor
        heartbeat_manager.load_provider = processor.get_current_load

        async def _application_ready(preparation) -> None:
            await processor.reconcile_application_runtime(
                f"application-ready:{preparation.application_id}"
            )

        app.state.application_lifecycle.set_ready_callback(_application_ready)

        await heartbeat_manager.start_heartbeat(interval=10)
        reg = None
        try:
            from kdcube_ai_app.infra.plugin.bundle_store import load_registry as _load_store_registry
            from kdcube_ai_app.infra.plugin.bundle_store import force_env_reset_if_requested
            from kdcube_ai_app.infra.plugin.bundle_registry import (
                get_all as _get_mem_registry,
                set_registry_async as _set_mem_registry,
            )
            try:
                reg = await force_env_reset_if_requested(
                    redis_async,
                    tenant=settings.TENANT,
                    project=settings.PROJECT,
                    actor="startup-env",
                )
            except Exception as e:
                logger.warning("Bundle env reset failed; falling back to Redis. %s", e)
                reg = None
            if not reg:
                reg = await _load_store_registry(redis_async)
            bundles_dict = {bid: entry.model_dump() for bid, entry in reg.bundles.items()}
            await _set_mem_registry(
                bundles_dict,
                reg.default_bundle_id,
                resolve_git=False,
                source="proc.startup",
            )
            from kdcube_ai_app.apps.chat.sdk.solutions.sites import (
                application_site_catalog_runtime,
                refresh_application_site_catalog,
                subscribe_application_site_catalog_updates,
            )

            site_catalog = await refresh_application_site_catalog(
                redis_async,
                tenant=settings.TENANT,
                project=settings.PROJECT,
                applications=_get_mem_registry(),
                runtime=application_site_catalog_runtime,
                route_prefix=settings.plain("proxy.route_prefix"),
            )
            app.state.application_site_catalog_task = asyncio.create_task(
                subscribe_application_site_catalog_updates(
                    redis_async,
                    tenant=settings.TENANT,
                    project=settings.PROJECT,
                    runtime=application_site_catalog_runtime,
                    stop_event=app.state.application_site_catalog_stop,
                ),
                name="application-site-catalog-listener",
            )
            logger.info(
                "Bundles registry loaded from active registry: %s items (default=%s); "
                "application sites=%s revision=%s",
                len(bundles_dict),
                reg.default_bundle_id,
                len(site_catalog.sites),
                site_catalog.revision,
            )
        except Exception as e:
            logger.warning(
                "Failed to load bundles registry from active registry; using env-only registry. %s",
                e,
            )

        if reg is None:
            reg = await load_bundle_runtime_registry(
                redis_async,
                settings.TENANT,
                settings.PROJECT,
            )
        await app.state.application_lifecycle.reconcile(reg)

        await processor.start_processing()
    except Exception:
        logger.exception("Could not start processor service")
        raise

    # Bundle cleanup loop (proc only)
    try:
        from kdcube_ai_app.apps.chat.ingress.opex import routines as opex_routines
        app.state.bundle_cleanup_task = asyncio.create_task(opex_routines.bundle_cleanup_loop())
        logger.info("[Bundles] Cleanup task started (proc)")
    except Exception:
        logger.exception("Failed to start bundle cleanup loop")

    # Started once startup has succeeded, so a failed startup leaves no task.
    from kdcube_ai_app.apps.utils.loop_lag import start_loop_lag_watch
    app.state.loop_lag_task = start_loop_lag_watch("chat-proc")

    yield

    # The server stopped answering (or was told not to go on): from here on every request gets 503.
    answer_while_leaving.uninstall()
    app.state.draining = True
    app.state.shutting_down = True
    if getattr(app.state, "loop_lag_task", None):
        app.state.loop_lag_task.cancel()
        app.state.loop_lag_task = None
    if getattr(app.state, "processor", None):
        logger.info(
            "Starting processor drain: metadata=%s",
            app.state.processor.get_runtime_metadata(),
        )
        await app.state.processor.stop_processing()
    if getattr(app.state, "heartbeat_manager", None):
        await _safe_shutdown_step("heartbeat.stop", app.state.heartbeat_manager.stop_heartbeat(), timeout=5.0)
    if getattr(app.state, "gateway_config_stop", None):
        app.state.gateway_config_stop.set()
    if getattr(app.state, "gateway_config_task", None):
        await _safe_shutdown_step("gateway_config_task", app.state.gateway_config_task, timeout=5.0)
    if getattr(app.state, "bundle_cleanup_task", None):
        app.state.bundle_cleanup_task.cancel()
        try:
            await app.state.bundle_cleanup_task
        except asyncio.CancelledError:
            pass
        app.state.bundle_cleanup_task = None
    if getattr(app.state, "application_site_catalog_stop", None):
        app.state.application_site_catalog_stop.set()
    if getattr(app.state, "application_site_catalog_task", None):
        await _safe_shutdown_step(
            "application_site_catalog_task",
            app.state.application_site_catalog_task,
            timeout=5.0,
        )
        app.state.application_site_catalog_task = None
    if getattr(app.state, "application_lifecycle", None):
        await _safe_shutdown_step(
            "application_lifecycle.shutdown",
            app.state.application_lifecycle.shutdown(),
            timeout=20.0,
        )
    await _safe_shutdown_step(
        "bundle_sidecars.shutdown",
        shutdown_all_local_sidecars(terminate_timeout_sec=10.0, kill_timeout_sec=3.0),
        timeout=20.0,
    )
    if hasattr(app.state, "redis_monitor"):
        await _safe_shutdown_step("redis_monitor.stop", app.state.redis_monitor.stop(), timeout=5.0)
    if hasattr(app.state, "pg_pool"):
        await _safe_shutdown_step("pg_pool.close", app.state.pg_pool.close(), timeout=10.0)
    if hasattr(app.state, "redis_async"):
        await _safe_shutdown_step("redis_clients.close", close_redis_clients(), timeout=5.0)
    await _safe_shutdown_step("aws_clients.close", close_shared_async_clients(), timeout=5.0)
    await close_shared_link_preview()
    await close_shared_browser()
    logger.info("Chat processor service stopped")


app = FastAPI(
    title="Chat Processor Service",
    description="Queue processor + integrations",
    lifespan=lifespan,
)


@app.exception_handler(ApplicationNotReadyError)
async def application_not_ready_handler(
    request: Request,
    exc: ApplicationNotReadyError,
):
    page = browser_wait_response(request, exc.public_payload)
    if page is not None:
        page.headers.update(_proc_debug_headers())
        return page
    return JSONResponse(
        status_code=503,
        content=exc.public_payload,
        headers={"Retry-After": "2", **_proc_debug_headers()},
    )


@app.exception_handler(HTTPException)
async def http_error_handler(request: Request, exc: HTTPException):
    """A route may say itself that its app is not ready (a widget's outdated build): the same page for a person."""
    page = browser_wait_response(request, exc.detail) if exc.status_code == 503 else None
    return page if page is not None else await http_exception_handler(request, exc)


def _proc_debug_headers() -> dict[str, str]:
    settings = get_settings()
    aggregate = application_readiness_registry.aggregate(
        tenant=settings.TENANT,
        project=settings.PROJECT,
    )
    return {
        "X-KDCube-Proc-Instance": str(INSTANCE_ID),
        "X-KDCube-Worker-Pid": str(os.getpid()),
        "X-KDCube-Bundles-Preload-Ready": str(aggregate.ready).lower(),
        "X-KDCube-Applications-Ready": str(aggregate.ready).lower(),
    }


allowed_origins = configure_cors(app)


@app.middleware("http")
async def gateway_middleware(request: Request, call_next):
    if getattr(request.app.state, "draining", False) and not request.url.path.startswith("/health"):
        return JSONResponse(
            status_code=503,
            content={"detail": "Service is draining", "status": "draining"},
        )
    if request.method == "OPTIONS" or request.url.path.startswith(("/health", "/docs", "/openapi.json", "/favicon.ico")):
        return await call_next(request)

    if getattr(request.state, STATE_FLAG, False):
        return await call_next(request)

    try:
        bind_stream_id_to_request_state(request)

        # Registered build files (gateway asset_routes): decided once, here, on the raw path; the gateway
        # classifies from this same decision and the file is served from it, never by the router.
        gateway_config = getattr(getattr(app.state.gateway_adapter, "gateway", None), "gateway_config", None)
        asset_route = match_asset_route(
            request.scope,
            getattr(gateway_config, "asset_routes", None),
            tenant=getattr(gateway_config, "tenant_id", ""),
            project=getattr(gateway_config, "project_id", ""),
        )
        if isinstance(asset_route, AssetRefusal):
            return JSONResponse(
                status_code=asset_route.status_code,
                content={"detail": asset_route.detail},
                headers={"Cache-Control": "no-store", **_proc_debug_headers()},
            )
        if isinstance(asset_route, AssetRoute):
            return await _serve_asset_route(request, asset_route, gateway_config)

        # What a person presses (gateway pressed_routes): the policy reads this, and the gateway then has a
        # small reserve for the call when background reads have used up the ordinary budget. The path is the
        # router's own: request.url.path ends at an encoded "?", which the router keeps in the path.
        pressed_routes = getattr(gateway_config, "pressed_routes", None)
        if pressed_routes is not None and pressed_routes.names(
            request.method, request.scope["path"], tenant=gateway_config.tenant_id, project=gateway_config.project_id,
        ):
            setattr(request.state, STATE_PRESSED_ROUTE, True)

        mcp_route = _is_bundle_mcp_route(request.url.path)

        # Inject auth tokens from query params if needed.
        # MCP routes intentionally do not use query-param auth or cookie fallback;
        # they are header-only JWT endpoints.
        if request.url.path.startswith("/api/integrations/") and not mcp_route:
            bearer_token, id_token = extract_auth_tokens_from_query_params(request.query_params)
            user_timezone = request.query_params.get("user_timezone")
            user_utc_offset_min = request.query_params.get("user_utc_offset_min")

            headers = MutableHeaders(scope=request.scope)
            if bearer_token and "authorization" not in {k.lower(): v for k, v in headers.items()}:
                headers["authorization"] = f"Bearer {bearer_token}"
            if id_token:
                headers[get_settings().AUTH.ID_TOKEN_HEADER_NAME] = id_token
            if user_timezone:
                headers[get_settings().RUNTIME_CONFIG.USER_TIMEZONE_HEADER_NAME] = user_timezone
            if user_utc_offset_min:
                headers[get_settings().RUNTIME_CONFIG.USER_UTC_OFFSET_MIN_HEADER_NAME] = user_utc_offset_min

        # MCP routes stay header-only (no cookies, no query-param auth), but
        # they DO consult the Connection Hub surface's delegated platform
        # BEARER branch — itself header-only by construction — so verified
        # delegated automation identities (kst1 session tokens bound to a
        # grant card) resolve instead of degrading to anonymous. Unknown or
        # invalid bearers keep resolving to the anonymous session and every
        # downstream gate stays fail-closed.
        session = await app.state.gateway_adapter.process_by_policy(
            request,
            header_only_auth=mcp_route,
            connection_hub=(CONNECTION_HUB_DELEGATED_BEARER_ONLY if mcp_route else None),
        )
        setattr(request.state, STATE_SESSION, session)
        update_trace(user_id=session.user_id, session_id=session.session_id)
        setattr(request.state, STATE_USER_TYPE, session.user_type.value)
        setattr(request.state, STATE_FLAG, True)
        setattr(request.state, STATE_AUTH_MODE, "headers_only" if mcp_route else "default")

        try:
            response = await call_next(request)
        finally:
            await count_if_not_counted(request)
        if shared_cacheable(response.headers.raw):
            # A shared cache may store this response and replay it to anyone (a public site or public
            # widget file): no header about this caller, its session or this process goes on it.
            return response
        response.headers["X-User-Type"] = session.user_type.value
        response.headers["X-Session-ID"] = session.session_id
        for key, value in _proc_debug_headers().items():
            response.headers[key] = value
        return response
    except RuntimeError as e:
        if str(e) == "No response returned.":
            logger.warning(
                "Request ended without response: method=%s path=%s pid=%s instance=%s applications_ready=%s",
                request.method,
                request.url.path,
                os.getpid(),
                INSTANCE_ID,
                application_readiness_registry.aggregate(
                    tenant=get_settings().TENANT,
                    project=get_settings().PROJECT,
                ).ready,
            )
            return JSONResponse(
                status_code=499,
                content={"detail": "Client disconnected before response was returned"},
                headers=_proc_debug_headers(),
            )
        raise
    except HTTPException as e:
        headers = {**_proc_debug_headers(), **(getattr(e, "headers", {}) or {})}
        return JSONResponse(
            status_code=e.status_code,
            content=e.detail if isinstance(e.detail, dict) else {"detail": e.detail},
            headers=headers,
        )


async def _serve_asset_route(request: Request, asset_route: AssetRoute, gateway_config):
    """The ASSET route inside the same session, gateway, gate and backpressure chain as every request.

    The gateway counts it on the asset budget (``rate_budget="asset"``) and refuses it with 429 or
    503 like any other request; HTTP errors raised here are answered by the caller.
    """
    setattr(request.state, STATE_ASSET_ROUTE, asset_route)
    session = await app.state.gateway_adapter.process_by_policy(request)
    setattr(request.state, STATE_SESSION, session)
    update_trace(user_id=session.user_id, session_id=session.session_id)
    setattr(request.state, STATE_USER_TYPE, session.user_type.value)
    setattr(request.state, STATE_FLAG, True)
    setattr(request.state, STATE_AUTH_MODE, "default")
    try:
        response = await asset_response(
            request,
            asset_route,
            session,
            tenant=gateway_config.tenant_id,
            project=gateway_config.project_id,
            max_in_flight=gateway_config.asset_routes.max_in_flight_per_process,
        )
    except ApplicationNotReadyError as exc:
        page = browser_wait_response(request, exc.public_payload)
        if page is not None:
            page.headers.update(_proc_debug_headers())
            return page
        return JSONResponse(
            status_code=503,
            content=exc.public_payload,
            headers={"Retry-After": "2", "Cache-Control": "no-store", **_proc_debug_headers()},
        )
    if response.shared_cacheable:
        # A public file is the same for everyone and any cache may replay it to anyone: no header about
        # this caller, its session or this process goes on it.
        return response
    response.headers["X-User-Type"] = session.user_type.value
    response.headers["X-Session-ID"] = session.session_id
    for key, value in _proc_debug_headers().items():
        response.headers[key] = value
    return response


# Outermost middleware (added last): binds the request id for everything the
# request runs, authentication and rejections included, and echoes it in the
# X-Request-ID response header. See docs/service/observability/request-tracing-README.md.
app.add_middleware(RequestTraceMiddleware)


@app.get("/health")
async def health():
    settings = get_settings()
    draining = getattr(app.state, "draining", False) or getattr(app.state, "leaving", False)
    aggregate = application_readiness_registry.aggregate(
        tenant=settings.TENANT,
        project=settings.PROJECT,
    )
    snapshots = application_readiness_registry.scope_snapshots(
        tenant=settings.TENANT,
        project=settings.PROJECT,
    )
    ready = aggregate.ready
    payload = {
        "status": "draining" if draining else ("ok" if ready else "not_ready"),
        "draining": draining,
        "service": "chat-proc",
        "instance_id": INSTANCE_ID,
        "applications_ready": aggregate.ready,
        **aggregate.diagnostic_payload(),
        "applications": {
            application_id: {
                "readiness": snapshot.readiness.value,
                "state": snapshot.state.value,
                "ready": snapshot.ready,
                "available": snapshot.available,
            }
            for application_id, snapshot in snapshots.items()
        },
    }
    if draining or not ready:
        return JSONResponse(status_code=503, content=payload)
    return payload


@app.get("/health/live")
async def health_live():
    draining = getattr(app.state, "draining", False)
    payload = {
        "status": "draining" if draining else "ok",
        "draining": draining,
        "service": "chat-proc",
        "instance_id": INSTANCE_ID,
    }
    if draining:
        return JSONResponse(status_code=503, content=payload)
    return payload


@app.get("/monitoring/applications")
async def monitoring_applications():
    settings = get_settings()
    snapshots = application_readiness_registry.scope_snapshots(
        tenant=settings.TENANT,
        project=settings.PROJECT,
    )
    return {
        "tenant": settings.TENANT,
        "project": settings.PROJECT,
        "applications": {
            application_id: {
                "readiness": snapshot.readiness.value,
                "state": snapshot.state.value,
                "ready": snapshot.ready,
                "available": snapshot.available,
            }
            for application_id, snapshot in snapshots.items()
        },
    }


@app.get("/monitoring/processor")
async def monitoring_processor():
    processor = getattr(app.state, "processor", None)
    if processor is None:
        return JSONResponse(status_code=503, content={"status": "not_ready", "processor": None})
    return {
        "status": "ok",
        "service": "chat-proc",
        "instance_id": INSTANCE_ID,
        "processor": processor.get_runtime_metadata(),
    }


# Mount integrations API at /api/integrations
mount_integrations_routers(app)


if __name__ == "__main__":
    import uvicorn

    # Enable faulthandler to capture native crashes and dump tracebacks.
    faulthandler.enable()
    install_uvicorn_shutdown_diagnostics(uvicorn, logger, component="chat-proc")
    close_listeners_with_workers(logger)

    workers = _get_uvicorn_workers_from_config()
    reload_enabled = get_settings().PLATFORM.SERVICE.UVICORN_RELOAD
    worker_healthcheck_timeout = _get_uvicorn_worker_healthcheck_timeout()

    # Uvicorn requires an import string when using workers or reload.
    use_import_string = workers > 1 or reload_enabled
    app_target = "kdcube_ai_app.apps.chat.proc.web_app:app" if use_import_string else app

    run_kwargs = {
        "host": "0.0.0.0",
        "port": CHAT_PROCESSOR_PORT,
        "log_config": None,
        "log_level": None,
        "timeout_keep_alive": 45,
        "timeout_graceful_shutdown": PROC_UVICORN_GRACEFUL_SHUTDOWN_TIMEOUT_SEC,
    }

    if _uvicorn_run_supports_timeout_worker_healthcheck(uvicorn):
        run_kwargs["timeout_worker_healthcheck"] = worker_healthcheck_timeout
    else:
        logger.warning(
            "Installed uvicorn does not support timeout_worker_healthcheck; "
            "configured value=%s will be ignored",
            worker_healthcheck_timeout,
        )

    if use_import_string:
        run_kwargs["workers"] = workers
        if reload_enabled:
            run_kwargs["reload"] = True

    logger.info(
        "Starting Uvicorn (proc): target=%s workers=%s reload=%s port=%s pid=%s "
        "worker_healthcheck_timeout=%s timeout_supported=%s",
        app_target,
        workers,
        reload_enabled,
        CHAT_PROCESSOR_PORT,
        os.getpid(),
        worker_healthcheck_timeout,
        _uvicorn_run_supports_timeout_worker_healthcheck(uvicorn),
    )
    run_started_at = time.monotonic()
    try:
        uvicorn.run(app_target, **run_kwargs)
    finally:
        elapsed = time.monotonic() - run_started_at
        logger.warning(
            "uvicorn.run returned: component=%s pid=%s elapsed=%.3fs version=%s",
            "chat-proc",
            os.getpid(),
            elapsed,
            getattr(uvicorn, "__version__", "unknown"),
        )
        log_shutdown_diagnostics(
            logger,
            reason=f"chat-proc:uvicorn.run.returned:elapsed={elapsed:.3f}s",
            include_traceback=True,
        )
