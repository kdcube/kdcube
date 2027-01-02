# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

# chat/web_app.py
"""
FastAPI chat application with modular Socket.IO integration and gateway protection
"""
from functools import partial
import traceback
import faulthandler

import time
import logging
import os
import asyncio
import signal
import sys
import uuid
import json
import inspect

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from dotenv import load_dotenv, find_dotenv

# Default component identity for shared .env usage
os.environ.setdefault("GATEWAY_COMPONENT", "ingress")

_ENV_DIR = Path(__file__).resolve().parent
_CONFIG_DIR = os.environ.get("KDCUBE_CONFIG_DIR")
_IN_CONTAINER = Path("/.dockerenv").exists()

if _CONFIG_DIR:
    _CONFIG_ENV = Path(_CONFIG_DIR) / ".env.ingress"
    if _CONFIG_ENV.exists():
        load_dotenv(_CONFIG_ENV, override=True)
elif not _IN_CONTAINER:
    # Local dev only (avoid overriding compose envs in containers).
    load_dotenv(_ENV_DIR / ".env.ingress", override=True)

if not _IN_CONTAINER:
    load_dotenv(find_dotenv(usecwd=False))

from fastapi import FastAPI, HTTPException, Request, Depends
from fastapi.responses import JSONResponse

from kdcube_ai_app.apps.utils.cors import configure_cors

# Ensure per-replica instance id is set (do not override explicit env)
os.environ.setdefault("INSTANCE_ID", f"ingress-{uuid.uuid4().hex[:8]}")

import kdcube_ai_app.apps.utils.logging_config as logging_config
logging_config.configure_logging()
from kdcube_ai_app.apps.chat.sdk.config import get_settings, log_secret_statuses_async
get_settings.cache_clear()
try:
    # Ensure faulthandler is enabled in all processes (including Uvicorn workers).
    faulthandler.enable()
except Exception:
    logger = logging.getLogger(__name__)
    logger.warning("Failed to enable faulthandler at import time", exc_info=True)

from kdcube_ai_app.apps.chat.sdk.infra.economics.policy import EconomicsLimitException

from kdcube_ai_app.infra.aws.shared_clients import close_shared_async_clients
from kdcube_ai_app.infra.rendering.link_preview import close_shared_link_preview
from kdcube_ai_app.infra.rendering.shared_browser import close_shared_browser

from kdcube_ai_app.apps.chat.emitters import ChatRelayCommunicator

from kdcube_ai_app.apps.middleware.request_trace import RequestTraceMiddleware, shared_cacheable
from kdcube_ai_app.apps.utils.request_trace import FILE_CAPABILITY_PATH, logged_request_path, update_trace
from kdcube_ai_app.apps.middleware.gateway import (
    STATE_FLAG,
    STATE_SESSION,
    STATE_USER_TYPE,
    bind_stream_id_to_request_state,
)
from kdcube_ai_app.apps.middleware.platform_auth import platform_authenticator_provider
from kdcube_ai_app.auth.http_refusals import SignInRequired, sign_in_required_handler
from kdcube_ai_app.auth.platform_auth_reload import PlatformAuthSettingsHandler
from kdcube_ai_app.apps.middleware.token_extract import extract_auth_tokens_from_query_params
from starlette.datastructures import MutableHeaders
from kdcube_ai_app.infra.gateway.backpressure import create_atomic_chat_queue_manager
from kdcube_ai_app.infra.gateway.circuit_breaker import CircuitBreakerError
from kdcube_ai_app.infra.gateway.config import (
    get_gateway_config,
    apply_gateway_config_from_cache,
    apply_gateway_config_from_env,
    should_force_gateway_config_from_env,
    subscribe_gateway_config_updates,
    GatewayConfigFactory,
    gateway_config_cache_key,
)
from kdcube_ai_app.apps.chat.sdk.config import get_settings

from kdcube_ai_app.apps.chat.ingress.resolvers import (
    get_auth_manager, get_fastapi_adapter, get_fast_api_accounting_binder, get_user_session_dependency, require_auth,
    INSTANCE_ID, CHAT_APP_PORT, REDIS_URL, _announce_startup,
    get_pg_pool, get_conversation_system, get_redis_clients, close_redis_clients, get_redis_monitor_instance,
    get_heartbeats_mgr_and_middleware, service_health_checker
)
from kdcube_ai_app.infra.metrics.rolling_stats import record_metric
from kdcube_ai_app.infra.namespaces import REDIS
from kdcube_ai_app.infra.platform_settings.updates import PlatformSettingsUpdateListener
from kdcube_ai_app.auth.bundle.sign_in_removal import SECTION as SIGN_IN_REMOVAL_SECTION
from kdcube_ai_app.auth.bundle.sign_in_removal_worker import SignInRemovalWorker
from kdcube_ai_app.auth.bundle.turnstile_switch import SECTION as TURNSTILE_SWITCH_SECTION, turnstile_switch
from kdcube_ai_app.infra.secrets.projections import apply_bundle_secret_update, bundle_secret_update_channel
from kdcube_ai_app.infra.availability.shutdown_diagnostics import (
    install_uvicorn_shutdown_diagnostics,
    log_shutdown_diagnostics,
)
from kdcube_ai_app.auth.AuthManager import RequireUser
from kdcube_ai_app.auth.sessions import UserType, UserSession
from kdcube_ai_app.apps.chat.reg import MODEL_CONFIGS, EMBEDDERS
from kdcube_ai_app.apps.chat.sdk.config import get_settings

from kdcube_ai_app.infra.service_hub.inventory import ConfigRequest

from kdcube_ai_app.apps.chat.ingress.socketio.chat import create_socketio_chat_handler
from kdcube_ai_app.apps.chat.ingress.person_traffic import PersonTraffic
from kdcube_ai_app.apps.chat.ingress.sse.chat import create_sse_router, SSEHub

logger = logging.getLogger(__name__)

def _install_crash_logging() -> None:
    """Ensure crashes in worker processes emit useful logs."""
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
        return "timeout_worker_healthcheck" in inspect.signature(uvicorn_module.run).parameters
    except Exception:
        logger.exception("Failed to inspect uvicorn.run signature")
        return False

async def _safe_shutdown_step(name: str, coro, timeout: float = 5.0) -> None:
    try:
        await asyncio.wait_for(coro, timeout=timeout)
    except asyncio.TimeoutError:
        logger.warning("Shutdown step timed out: %s (>%ss)", name, timeout)
    except Exception:
        logger.exception("Shutdown step failed: %s", name)

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Simplified lifespan management"""
    # Startup
    logger.info(
        "Lifespan startup begin: port=%s pid=%s workers_cfg=%s reload_env=%s",
        CHAT_APP_PORT,
        os.getpid(),
        _get_uvicorn_workers_from_config(),
        get_settings().PLATFORM.SERVICE.UVICORN_RELOAD,
    )

    # mark not shutting down yet
    app.state.shutting_down = False
    app.state.draining = False

    # Platform key presence, read through the selected secrets provider (never a value).
    await log_secret_statuses_async(force=True)

    try:
        # Initialize gateway adapter and store in app state
        app.state.gateway_adapter = get_fastapi_adapter()
        settings = get_settings()
        if settings.PLATFORM.SERVICE.GATEWAY_CONFIG_FORCE_ENV_ON_STARTUP or should_force_gateway_config_from_env():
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
            app.state.gateway_adapter.gateway.throttling_monitor  # Pass throttling monitor
        )
        app.state.acc_binder = get_fast_api_accounting_binder()
    except Exception:
        logger.exception("Lifespan startup failed during gateway initialization")
        raise

    # Pre-warm shared Redis pools (per-process) and keep references on app.state.
    try:
        app.state.redis_async, app.state.redis_async_decode, app.state.redis_sync = await get_redis_clients()
        logger.info("Redis pools ready (async/sync)")
    except Exception:
        logger.exception("Failed to initialize shared Redis pools")
        raise
    # Deletes the Cognito user of a removed person; off until the settings name an app that may ask.
    app.state.sign_in_removals = (
        SignInRemovalWorker(settings, app.state.redis_async) if SignInRemovalWorker.wanted(settings) else None
    )
    app.state.platform_settings_stop = asyncio.Event()
    app.state.platform_settings_listener = PlatformSettingsUpdateListener(
        app.state.redis_async,
        tenant=settings.TENANT,
        project=settings.PROJECT,
        handlers={
            "auth": PlatformAuthSettingsHandler(get_auth_manager()),
            TURNSTILE_SWITCH_SECTION: turnstile_switch().handler(app.state.redis_async),
            SIGN_IN_REMOVAL_SECTION: app.state.sign_in_removals and app.state.sign_in_removals.look,
        },
        stop_event=app.state.platform_settings_stop,
        # Operator 2026-10-09: every process that caches secrets hears bundles.secrets.update; ingress
        # reads secrets through the same SDK cache, so its existing listener clears the changed entry.
        channel_handlers={
            bundle_secret_update_channel(tenant=settings.TENANT, project=settings.PROJECT): partial(
                apply_bundle_secret_update, tenant=settings.TENANT, project=settings.PROJECT),
        },
    )
    app.state.platform_settings_task = asyncio.create_task(
        app.state.platform_settings_listener.run(),
        name="platform-settings-listener",
    )
    try:
        app.state.redis_monitor = await get_redis_monitor_instance()
    except Exception:
        logger.exception("Failed to start Redis connection monitor")
        raise

    # --- Heartbeats / processor (moved to proc service) ---
    # from kdcube_ai_app.apps.chat.ingress.resolvers import get_heartbeats_mgr_and_middleware, get_external_request_processor, \
    #     service_health_checker

    app.state.chat_comm = ChatRelayCommunicator(redis_url=REDIS_URL,
                                                channel="chat.events",
                                                )
    app.state.pg_pool = await get_pg_pool()
    from kdcube_ai_app.infra.redis.client import get_health_redis_client

    app.state.redis_health = get_health_redis_client(REDIS_URL)
    from kdcube_ai_app.auth.session_authority_runtime import (
        prepare_configured_session_authority,
    )

    app.state.session_authority = await prepare_configured_session_authority(
        pg_pool=app.state.pg_pool,
        settings=settings,
        redis=app.state.redis_async,
    )
    if app.state.sign_in_removals is not None:
        app.state.sign_in_removals_task = asyncio.create_task(
            app.state.sign_in_removals.run(), name="sign-in-removals",
        )
    try:
        from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.authentication_surface import (
            maybe_install_connection_hub_authentication_surface,
        )

        maybe_install_connection_hub_authentication_surface(
            app.state.gateway_adapter,
            redis=app.state.redis_async,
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
            pg_pool=getattr(app.state, "pg_pool", None),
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

    port = CHAT_APP_PORT
    process_id = os.getpid()

    # ================================
    # SOCKET.IO SETUP
    # ================================

    # Create modular Socket.IO chat handler. Share communicator & queue manager.
    socketio_handler = None
    try:
        socketio_handler = create_socketio_chat_handler(
            app=app,
            gateway_adapter=app.state.gateway_adapter,
            chat_queue_manager=app.state.chat_queue_manager,
            allowed_origins=allowed_origins,
            instance_id=INSTANCE_ID,
            redis_url=REDIS_URL,
            chat_comm=app.state.chat_comm,
        )

        # Mount Socket.IO app if available
        socket_asgi_app = socketio_handler.get_asgi_app()
        if socket_asgi_app:
            app.mount("/socket.io", socket_asgi_app)
            app.state.socketio_handler = socketio_handler
            logger.info("Socket.IO chat handler mounted successfully")
        else:
            logger.warning("Socket.IO not available - chat handler disabled")
            app.state.socketio_handler = None

    except Exception as e:
        logger.exception("Failed to setup Socket.IO chat handler: %s", e)
        app.state.socketio_handler = None

    # What is sent to each person, and the pages they may keep open; off unless limits.ingress.person_traffic is true.
    app.state.person_traffic = None
    if get_gateway_config().limits.person_traffic and getattr(app.state, "redis_async", None) is not None:
        app.state.person_traffic = PersonTraffic(app.state.redis_async)
        if app.state.socketio_handler is not None:
            app.state.person_traffic.watch(app.state.socketio_handler.sio.eio)
        app.state.person_traffic.start()

    app.state.sse_hub = SSEHub(
        app.state.chat_comm,
        redis=getattr(app.state, "redis_async", None),
        instance_id=INSTANCE_ID,
    )

    # Resync SSE relay subscriptions after Redis reconnects.
    if getattr(app.state, "redis_monitor", None):
        async def _on_redis_state(state: str, err: Exception | None):
            if state == "up":
                try:
                    await app.state.sse_hub.resync_relay(reason="redis_reconnect")
                except Exception:
                    logger.exception("[SSEHub] resync failed after Redis reconnect")

        app.state.redis_monitor.add_listener(_on_redis_state)
        app.state._redis_monitor_sse_cb = _on_redis_state

    # Mount SSE routes (same relay and queue manager as Socket.IO)
    try:
        await app.state.sse_hub.start()
        sse_router = create_sse_router(
            app=app,
            gateway_adapter=app.state.gateway_adapter,
            chat_queue_manager=app.state.chat_queue_manager,
            instance_id=INSTANCE_ID,
            redis_url=REDIS_URL,
        )
        sse_router.state = app.state
        app.include_router(sse_router, prefix="/sse", tags=["SSE"])
        logger.info("SSE routes mounted at /sse")
        app.state.sse_enabled = True
    except Exception as e:
        logger.error(f"Failed to mount SSE routes: {e}")
        app.state.sse_enabled = False

    try:
        redis_async = app.state.redis_async
        from kdcube_ai_app.infra.metrics.pool_stats import build_pool_metadata

        from kdcube_ai_app.infra.metrics.loop_lag import EventLoopLag

        # The ingress runs socket.io and the answer fan-out on this one loop: how many sockets it holds and how late it
        # runs ride the heartbeat it already sends, for the metrics exporter.
        app.state.event_loop_lag = EventLoopLag()
        app.state.event_loop_lag.start()

        def _heartbeat_metadata():
            metadata = build_pool_metadata(
                pg_pool=app.state.pg_pool,
                redis_clients={
                    "async": app.state.redis_async,
                    "async_decode": app.state.redis_async_decode,
                    "sync": app.state.redis_sync,
                    "health": app.state.redis_health,
                },
            )
            handler = getattr(app.state, "socketio_handler", None)
            sio = getattr(handler, "sio", None)
            engine = getattr(sio, "eio", None)
            if engine is not None:
                metadata["socketio"] = {"sockets": len(getattr(engine, "sockets", {}) or {})}
            lag = app.state.event_loop_lag.snapshot()
            if lag:
                metadata["event_loop_lag"] = lag
            sse_hub = getattr(app.state, "sse_hub", None)
            if sse_hub is not None:
                # Rides the heartbeat each process already sends; the per-event stats key expires between events.
                metadata["sse"] = sse_hub.stats_snapshot()
            return metadata

        middleware, heartbeat_manager = get_heartbeats_mgr_and_middleware(
            service_type="chat",
            service_name="rest",
            port=port,
            redis_client=app.state.redis_async,
            heartbeat_redis_client=app.state.redis_health,
            metadata_provider=_heartbeat_metadata,
        )
        health_checker = service_health_checker(middleware)

        # Store in app state for monitoring endpoints
        app.state.middleware = middleware
        app.state.heartbeat_manager = heartbeat_manager
        app.state.health_checker = health_checker

        # Reuse system components you already provision
        conversation_browser, conversation_index, conversation_store = await get_conversation_system(app.state.pg_pool)
        app.state.conversation_browser = conversation_browser
        app.state.conversation_index = conversation_index
        app.state.conversation_store = conversation_store
        # Start heartbeats for ingress processes
        await heartbeat_manager.start_heartbeat(interval=10)

        # Link-preview is lazy-initialized on first use; no pre-warm at ingress startup.
        app.state.link_preview_instance = None
        if socketio_handler is not None:
            try:
                await socketio_handler.start()  # communicator subscribes internally
            except Exception as e:
                logger.exception("Failed to start chat relay listener: %s", e)

        # Bundles registry is loaded on demand from the active runtime registry.
        #
        # await processor.start_processing()
        # await health_checker.start_monitoring()

        logger.info(f"Chat process {process_id} started with enhanced gateway")
        _announce_startup()

    except Exception as e:
        logger.exception("Could not start legacy middleware")
        raise

    logger.info("Lifespan startup complete: port=%s pid=%s", CHAT_APP_PORT, os.getpid())

    yield

    # mark shutdown so SSE generators can exit; mark draining so /health returns 503
    app.state.draining = True
    app.state.shutting_down = True

    # Shutdown
    try:
        if hasattr(app.state, "gateway_config_stop"):
            app.state.gateway_config_stop.set()
        if hasattr(app.state, "gateway_config_task"):
            app.state.gateway_config_task.cancel()
    except Exception:
        pass
    if hasattr(app.state, "sign_in_removals_task"):
        app.state.sign_in_removals_task.cancel()
    if hasattr(app.state, "platform_settings_stop"):
        app.state.platform_settings_stop.set()
    if hasattr(app.state, "platform_settings_task"):
        app.state.platform_settings_task.cancel()
        try:
            await app.state.platform_settings_task
        except asyncio.CancelledError:
            pass
    if getattr(app.state, "event_loop_lag", None) is not None:
        await _safe_shutdown_step("event_loop_lag.stop", app.state.event_loop_lag.stop(), timeout=2.0)
    if hasattr(app.state, "socketio_handler") and getattr(app.state.socketio_handler, "stop", None):
        await _safe_shutdown_step("socketio_handler.stop", app.state.socketio_handler.stop(), timeout=5.0)
    if hasattr(app.state, "sse_hub"):
        await _safe_shutdown_step("sse_hub.stop", app.state.sse_hub.stop(), timeout=5.0)
    if getattr(app.state, "person_traffic", None) is not None:
        await _safe_shutdown_step("person_traffic.stop", app.state.person_traffic.stop(), timeout=5.0)
    if hasattr(app.state, 'heartbeat_manager'):
        await _safe_shutdown_step("heartbeat_manager.stop_heartbeat", app.state.heartbeat_manager.stop_heartbeat(), timeout=5.0)
    if hasattr(app.state, 'processor'):
        await _safe_shutdown_step("processor.stop_processing", app.state.processor.stop_processing(), timeout=5.0)
    if hasattr(app.state, 'health_checker'):
        await app.state.health_checker.stop_monitoring()

    if hasattr(app.state, 'pg_pool'):
        await _safe_shutdown_step("pg_pool.close", app.state.pg_pool.close(), timeout=10.0)

    if hasattr(app.state, "redis_monitor"):
        await _safe_shutdown_step("redis_monitor.stop", app.state.redis_monitor.stop(), timeout=5.0)

    await _safe_shutdown_step("redis.close_all", close_redis_clients(), timeout=5.0)
    await _safe_shutdown_step("aws_clients.close", close_shared_async_clients(), timeout=5.0)
    await _safe_shutdown_step("link_preview.close", close_shared_link_preview(), timeout=5.0)
    await _safe_shutdown_step("shared_browser.close", close_shared_browser(), timeout=5.0)


    logger.info("Chat service stopped")


# Create FastAPI app
app = FastAPI(
    title="Chat API with Modular Socket.IO",
    description="Chat API with gateway integration and modular real-time Socket.IO streaming",
    lifespan=lifespan
)

app.add_exception_handler(SignInRequired, sign_in_required_handler)

# CORS middleware for React frontend
allowed_origins = configure_cors(app)

# ================================
# MIDDLEWARE
# ================================

@app.middleware("http")
async def gateway_middleware(request: Request, call_next):
    if getattr(request.app.state, "draining", False) and not request.url.path.startswith("/health"):
        return JSONResponse(
            status_code=503,
            content={"detail": "Service is draining", "status": "draining"},
        )
    if request.method == "OPTIONS" or request.url.path.startswith((
        "/api/cp-frontend-config",
        "/api/platform/session/",
        "/api/platform/logout",
        "/profile",
        "/monitoring",
        "/admin",
        "/health",
        "/docs",
        "/openapi.json",
        "/favicon.ico",
        # Connection Hub delegated-credential OAuth routes own their protocol
        # checks. Concrete MCP resources are bundle/proc surfaces, not ingress.
        "/.well-known/oauth-",
        "/oauth/",
    )):
        return await call_next(request)

    if getattr(request.state, STATE_FLAG, False):
        return await call_next(request)

    try:
        bind_stream_id_to_request_state(request)

        # FOR SSE: Check query params for auth tokens if headers are missing
        if request.url.path.startswith("/sse/"):
            bearer_token, id_token = extract_auth_tokens_from_query_params(request.query_params)
            user_timezone = request.query_params.get("user_timezone")
            user_utc_offset_min = request.query_params.get("user_utc_offset_min")

            # Inject into the request scope so downstream headers/cookies resolve correctly
            headers = MutableHeaders(scope=request.scope)
            if bearer_token and "authorization" not in {k.lower(): v for k, v in headers.items()}:
                headers["authorization"] = f"Bearer {bearer_token}"
            if id_token:
                headers[get_settings().AUTH.ID_TOKEN_HEADER_NAME] = id_token
            if user_timezone:
                headers[get_settings().RUNTIME_CONFIG.USER_TIMEZONE_HEADER_NAME] = user_timezone
            if user_utc_offset_min:
                headers[get_settings().RUNTIME_CONFIG.USER_UTC_OFFSET_MIN_HEADER_NAME] = user_utc_offset_min

        # session = await app.state.gateway_adapter.process_request(request, [])
        # A file address authorizes its own operation. The Hub's generic
        # authentication adapter can read a text or JSON body into its envelope.
        gateway_options = {"connection_hub": False} if request.url.path.startswith(FILE_CAPABILITY_PATH) else {}
        session = await app.state.gateway_adapter.process_by_policy(request, **gateway_options)
        setattr(request.state, STATE_SESSION, session)
        update_trace(user_id=session.user_id, session_id=session.session_id)
        setattr(request.state, STATE_USER_TYPE, session.user_type.value)
        setattr(request.state, STATE_FLAG, True)

        response = await call_next(request)

        if shared_cacheable(response.headers.raw):
            # A shared cache may store this response and replay it to anyone: no header about this caller.
            return response
        response.headers["X-User-Type"] = session.user_type.value
        response.headers["X-Session-ID"] = session.session_id
        return response
    except SignInRequired as e:
        return await sign_in_required_handler(request, e)
    except HTTPException as e:
        headers = getattr(e, "headers", {})
        return JSONResponse(
            status_code=e.status_code,
            content=e.detail if isinstance(e.detail, dict) else {" detail": e.detail},
            headers=headers
        )


@app.middleware("http")
async def ingress_latency_middleware(request: Request, call_next):
    if request.url.path.startswith(("/sse/", "/api/cp-frontend-config")):
        return await call_next(request)
    start = time.monotonic()
    response = await call_next(request)
    try:
        settings = get_settings()
        redis_client = getattr(request.app.state, "redis_async", None)
        if redis_client:
            ms = int((time.monotonic() - start) * 1000)
            await record_metric(
                redis_client,
                base=REDIS.METRICS.INGRESS_REST_MS,
                tenant=settings.TENANT,
                project=settings.PROJECT,
                component="ingress",
                value=float(ms),
            )
    except Exception:
        pass
    return response


# Outermost middleware (added last): binds the request id for everything the
# request runs, authentication and rejections included, and echoes it in the
# X-Request-ID response header. See docs/service/observability/request-tracing-README.md.
app.add_middleware(RequestTraceMiddleware)

# ================================
# ENDPOINTS
# ================================
@app.get("/")
async def root():
    """Root endpoint with API information"""
    socketio_enabled = hasattr(app.state, 'socketio_handler') and app.state.socketio_handler is not None

    return {
        "name": "KDCube AI App Platform",
        "version": "3.0.0",
        "description": "Self-hosted runtime for multi-user AI applications",
        "features": [],
        "available_models": list(MODEL_CONFIGS.keys()),
        "socketio_enabled": socketio_enabled,
        "endpoints": {},
    }

@app.get("/profile")
# think of replacing with auth_without_pressure
async def get_profile(session: UserSession = Depends(get_user_session_dependency())):
    """Get user profile - works for both anonymous and registered users"""
    def _user_type_value(user_type: Any) -> str:
        if isinstance(user_type, UserType):
            return user_type.value
        return str(user_type or "").split(".")[-1].lower()

    if os.getenv("AUTH_DEBUG", "").lower() in {"1", "true", "yes", "on"}:
        logger.info(
            "Profile session: type=%s user=%s roles=%s perms=%s session_id=%s",
            session.user_type.value if hasattr(session.user_type, "value") else session.user_type,
            session.username or session.user_id or session.fingerprint,
            len(session.roles or []),
            len(session.permissions or []),
            session.session_id,
            )
    user_type = _user_type_value(session.user_type)
    if user_type and user_type != UserType.ANONYMOUS.value:
        return {
            "user_type": user_type.upper(),
            "username": session.username,
            "user_id": session.user_id,
            # The address a person recognises themselves by; a site header
            # shows it instead of the subject id when it is known.
            "email": session.email,
            "roles": session.roles,
            "permissions": session.permissions,
            "session_id": session.session_id,
            "created_at": session.created_at
        }
    else:
        return {
            "user_type": UserType.ANONYMOUS.value.upper(),
            "fingerprint": session.fingerprint[:8] + "...",
            "session_id": session.session_id,
            "created_at": session.created_at
        }


@app.post("/api/platform/logout")
async def platform_logout(request: Request):
    settings = get_settings()
    auth_cfg = settings.AUTH
    provider = platform_authenticator_provider(settings)
    token = request.cookies.get(auth_cfg.AUTH_TOKEN_COOKIE_NAME)
    invalidated = False
    if token and provider == "bundle":
        try:
            from kdcube_ai_app.auth.bundle.sessions import logout_bundle_session
            invalidated = bool(await logout_bundle_session(token=token))
        except Exception:
            logger.warning("Failed to invalidate bundle platform session during logout", exc_info=True)

    # On the server-held session lane the upstream (Cognito's hosted UI, an
    # OIDC issuer) keeps its own sign-in; the browser navigates there next to
    # end it, then comes back to ``next``.
    # The identity provider gets one fixed post-logout URL per origin; the
    # destination travels in a short-lived return cookie the signed-out
    # route reads, so no per-page URL ever needs registering upstream.
    upstream_logout_url = ""
    return_cookie = None
    session_clear_cookie = None
    cookie_domain = ""
    cookie_same_site = "lax"
    if provider == "bundle":
        try:
            from kdcube_ai_app.auth.bundle.login_lane import (
                RETURN_COOKIE_TTL_SECONDS,
                SIGNED_OUT_ROUTE,
                platform_login_flow,
                public_origin,
            )
            from connection_hub.server_side_login.next_url import safe_next_target

            flow = await platform_login_flow(origin=public_origin(request))
            if flow is not None:
                # The lane's own session cookie, expired with the attributes it was set with.
                session_clear_cookie = flow.cookies.clear_session_cookie()
                cookie_domain = str(getattr(flow.cookies, "domain", "") or "")
                cookie_same_site = str(getattr(flow.cookies, "same_site", "") or "lax")
                next_raw = request.query_params.get("next")
                if not next_raw and "application/x-www-form-urlencoded" in (request.headers.get("content-type") or ""):
                    form = await request.form()
                    next_raw = form.get("next")
                origin = public_origin(request)
                upstream_logout_url = flow.upstream.logout_url(post_logout_redirect=f"{origin}{SIGNED_OUT_ROUTE}")
                if upstream_logout_url:
                    destination = safe_next_target(next_raw, allowed_origins=flow.policy.return_origins)
                    return_cookie = flow.cookies.return_cookie(destination, max_age=RETURN_COOKIE_TTL_SECONDS)
        except Exception:
            logger.debug("Upstream logout URL unavailable", exc_info=True)

    response = JSONResponse({"ok": True, "invalidated": invalidated, "upstreamLogoutUrl": upstream_logout_url})
    from kdcube_ai_app.apps.chat.ingress.platform_session import apply_cookie
    from kdcube_ai_app.auth.cookie_expiry import expire_cookies, request_is_secure

    if return_cookie is not None:
        apply_cookie(response, return_cookie)
    if session_clear_cookie is not None:
        apply_cookie(response, session_clear_cookie)
    # A bare delete_cookie(name) writes no Secure, and the browser ignores it
    # for the __Secure- names these cookies carry: sign-out then left a working
    # session in the browser. Expire them with matching attributes.
    expire_cookies(
        response,
        {
            auth_cfg.AUTH_TOKEN_COOKIE_NAME,
            auth_cfg.ID_TOKEN_COOKIE_NAME,
            auth_cfg.MASQUERADED_TOKEN_COOKIE_NAME,
        } - ({session_clear_cookie.name} if session_clear_cookie is not None else set()),
        secure=request_is_secure(request),
        same_site=cookie_same_site,
        domain=cookie_domain,
    )
    return response

# The platform's browser sign-in (server-held session): /api/platform/session/*.
from kdcube_ai_app.apps.chat.ingress.platform_session import create_platform_session_router

app.include_router(create_platform_session_router())

# ================================
# MONITORING ENDPOINTS
# ================================

@app.get("/health")
async def health_check():
    """Basic health check"""
    socketio_status = "enabled" if hasattr(app.state, 'socketio_handler') and app.state.socketio_handler else "disabled"
    sse_status = "enabled" if hasattr(app.state, 'sse_enabled') and app.state.sse_enabled else "disabled"
    draining = getattr(app.state, "draining", False)
    payload = {
        "status": "draining" if draining else "healthy",
        "draining": draining,
        "timestamp": time.time(),
        "instance_id": INSTANCE_ID,
        "port": CHAT_APP_PORT,
        "socketio_status": socketio_status,
        "sse_status": sse_status,
    }
    if draining:
        return JSONResponse(status_code=503, content=payload)
    return payload

@app.get("/debug/session")
async def debug_session(session: UserSession = Depends(require_auth(RequireUser()))):
    """Debug endpoint to see current session"""
    return {
        "session": session.__dict__,
        "user_type": session.user_type.value
    }

# ================================
# ERROR HANDLERS
# ================================

@app.exception_handler(Exception)
async def exception_handler(request: Request, exc: Exception):
    """Enhanced exception handler that records circuit breaker failures"""
    logger.exception("Unhandled exception in %s: %s", logged_request_path(request.url.path), exc)

    # Record failure in appropriate circuit breakers if it's a service error
    if hasattr(app.state, 'gateway_adapter'):
        try:
            # You could record failures in relevant circuit breakers here
            # based on the type of exception and endpoint
            pass
        except Exception as cb_error:
            logger.error(f"Error recording circuit breaker failure: {cb_error}")

    return JSONResponse(
        status_code=500,
        content={"detail": "Internal Server Error"},
    )


@app.exception_handler(CircuitBreakerError)
async def circuit_breaker_exception_handler(request: Request, exc: CircuitBreakerError):
    """Handle circuit breaker errors gracefully"""
    logger.warning("Circuit breaker %r blocked request to %s", exc.circuit_name, logged_request_path(request.url.path))

    return JSONResponse(
        status_code=503,
        content={
            "detail": "Service temporarily unavailable due to circuit breaker",
            "circuit_breaker": exc.circuit_name,
            "retry_after": exc.retry_after,
            "message": "The service is experiencing issues and is temporarily unavailable. Please try again later."
        },
        headers={"Retry-After": str(exc.retry_after)}
    )


# Mount monitoring routers
from kdcube_ai_app.apps.chat.ingress.monitoring import mount_monitoring_routers
mount_monitoring_routers(app)

# Mount integrations router (moved to chat-proc)
# from kdcube_ai_app.apps.chat.ingress.integrations import mount_integrations_routers
# mount_integrations_routers(app)

# Mount resources router
from kdcube_ai_app.apps.chat.ingress.resources import mount_resources_router
mount_resources_router(app)

# Mount conversations router
from kdcube_ai_app.apps.chat.ingress.conversations import mount_conversations_router
mount_conversations_router(app)

# Mount opex router
from kdcube_ai_app.apps.chat.ingress.opex import mount_opex_router
mount_opex_router(app)

# Mount Control Plane router
from kdcube_ai_app.apps.chat.ingress.control_plane import mount_control_plane_router
mount_control_plane_router(app)

# Mount Economics router
from kdcube_ai_app.apps.chat.ingress.economics import mount_economics_router
mount_economics_router(app)

# ================================
# RUN APPLICATION
# ================================

if __name__ == "__main__":
    import uvicorn

    # Enable faulthandler to capture native crashes and dump tracebacks.
    faulthandler.enable()
    install_uvicorn_shutdown_diagnostics(uvicorn, logger, component="chat-ingress")

    workers = _get_uvicorn_workers_from_config()
    reload_enabled = get_settings().PLATFORM.SERVICE.UVICORN_RELOAD
    worker_healthcheck_timeout = _get_uvicorn_worker_healthcheck_timeout()

    # Uvicorn requires an import string when using workers or reload.
    use_import_string = workers > 1 or reload_enabled
    app_target = "kdcube_ai_app.apps.chat.ingress.web_app:app" if use_import_string else app

    run_kwargs = {
        "host": "0.0.0.0",
        "port": CHAT_APP_PORT,
        "log_config": None,  # don't let Uvicorn install its own handlers
        "log_level": None,
        "timeout_keep_alive": 45,
        "timeout_graceful_shutdown": 15,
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
        "Starting Uvicorn: target=%s workers=%s reload=%s port=%s pid=%s "
        "worker_healthcheck_timeout=%s timeout_supported=%s",
        app_target,
        workers,
        reload_enabled,
        CHAT_APP_PORT,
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
            "chat-ingress",
            os.getpid(),
            elapsed,
            getattr(uvicorn, "__version__", "unknown"),
        )
        log_shutdown_diagnostics(
            logger,
            reason=f"chat-ingress:uvicorn.run.returned:elapsed={elapsed:.3f}s",
            include_traceback=True,
        )
