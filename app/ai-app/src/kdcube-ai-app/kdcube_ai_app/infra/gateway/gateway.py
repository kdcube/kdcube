# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Elena Viter

# infra/gateway/gateway.py
"""
Simplified, framework-agnostic request gateway
"""
import time
from dataclasses import asdict
from typing import Dict, Any, Optional, List, Tuple
import logging
import os

from kdcube_ai_app.auth.AuthManager import AuthManager, AuthenticationError, RequirementBase, PRIVILEGED_ROLES, \
    PAID_ROLES, ensure_platform_registered_role
from kdcube_ai_app.infra.gateway.backpressure import BackpressureError, BackpressureManager, \
    create_atomic_backpressure_manager
from kdcube_ai_app.infra.gateway.circuit_breaker import CircuitBreakerError, CircuitState, \
    QueueAwareCircuitBreakerManager
from kdcube_ai_app.infra.gateway.definitions import DynamicCapacityCalculator
from kdcube_ai_app.infra.gateway.rate_limiter import RateLimitError, RateLimiter
from kdcube_ai_app.infra.gateway.thorttling import ThrottlingMonitor
from kdcube_ai_app.infra.gateway.config import GatewayConfiguration, validate_gateway_config
from kdcube_ai_app.auth.sessions import SessionManager, UserType, UserSession, RequestContext, session_user_data

logger = logging.getLogger(__name__)


def _auth_debug_enabled() -> bool:
    return os.getenv("AUTH_DEBUG", "").lower() in {"1", "true", "yes", "on"}


def _session_economics_user_id(user_data: Optional[Dict]) -> Optional[str]:
    if not user_data:
        return None
    authority = user_data.get("identity_authority")
    authority = authority if isinstance(authority, dict) else {}
    user_id = authority.get("economics_user_id") or user_data.get("user_id")
    normalized = str(user_id or "").strip()
    return normalized or None


class RequestGateway:
    """Main request gateway - orchestrates all components"""

    def __init__(self, gateway_config: GatewayConfiguration, auth_manager: AuthManager):
        # Validate configuration
        config_issues = validate_gateway_config(gateway_config)
        if config_issues:
            logger.warning(f"Gateway configuration issues: {config_issues}")

        self.gateway_config = gateway_config
        self.auth_manager = auth_manager

        # Initialize components with centralized config
        self.throttling_monitor = ThrottlingMonitor(gateway_config.redis_url,
                                                    gateway_config=gateway_config)
        self.session_manager = SessionManager(
            gateway_config.redis_url,
            tenant=gateway_config.tenant_id,
            project=gateway_config.project_id,
            session_ttl=gateway_config.redis.session_ttl
        )
        self.rate_limiter = RateLimiter(
            gateway_config.redis_url,
            gateway_config,
            self.throttling_monitor
        )
        self.backpressure_manager = create_atomic_backpressure_manager(gateway_config.redis_url,
                                                                       gateway_config,
                                                                       self.throttling_monitor)

        # Create dynamic capacity calculator (will be injected into backpressure manager)
        self.capacity_calculator = None  # Will be set after Redis is initialized

        # Circuit breaker manager with config
        self.circuit_manager = QueueAwareCircuitBreakerManager(
            gateway_config=gateway_config,
            throttling_monitor=self.throttling_monitor,
            backpressure_manager=self.backpressure_manager  # Pass backpressure manager
        )
        self._setup_circuit_breakers()
        self.econ_role_resolver = None
        self._post_session_create_hooks = []

    def set_econ_role_resolver(self, resolver):
        self.econ_role_resolver = resolver

    def register_post_session_create_hook(self, hook):
        """Register a general-purpose callback fired after a NEW session is created.

        Called as ``await hook(session)`` once per session CREATION (i.e. when
        ``session.is_new_session`` is set), for ALL session types — each handler
        decides whether to act (e.g. skip anonymous). Multiple handlers may be
        registered; they run inline in registration order. Non-fatal: a hook
        raising is logged and never blocks authentication. Keeps the generic
        gateway free of any domain (e.g. economics) dependency — the gateway only
        knows that a session was created, not what handlers do with it."""
        self._post_session_create_hooks.append(hook)

    async def get_or_create_session_with_econ_role(
            self,
            context: RequestContext,
            user_type: UserType,
            user_data: Optional[Dict] = None,
    ) -> UserSession:
        effective_user_type = user_type
        economics_user_id = _session_economics_user_id(user_data)
        if (
                self.econ_role_resolver
                and user_type != UserType.PRIVILEGED
                and economics_user_id
        ):
            try:
                new_role = await self.econ_role_resolver(economics_user_id)
                if new_role:
                    effective_user_type = new_role
            except Exception as e:
                logger.warning("Failed to pre-resolve economics role: %s", e)

        session = await self.session_manager.get_or_create_session(context, effective_user_type, user_data)

        if getattr(session, "is_new_session", False):
            for hook in self._post_session_create_hooks:
                try:
                    await hook(session)
                except Exception as e:
                    logger.warning("post-session-create hook failed: %s", e)

        return session

    async def _ensure_capacity_calculator(self):
        """Ensure capacity calculator is initialized with Redis client"""
        if self.capacity_calculator is None:
            await self.backpressure_manager.init_redis()
            self.capacity_calculator = DynamicCapacityCalculator(
                self.gateway_config,
                self.backpressure_manager.redis
            )
            # Inject into backpressure manager
            self.backpressure_manager.set_capacity_calculator(self.capacity_calculator)

    def _setup_circuit_breakers(self):
        """Setup circuit breakers with configuration"""
        from kdcube_ai_app.infra.gateway.circuit_breaker import CircuitBreakerConfig

        cb_config = self.gateway_config.circuit_breakers

        # Authentication circuit breaker
        auth_config = CircuitBreakerConfig(
            failure_threshold=cb_config.auth_failure_threshold,
            recovery_timeout=cb_config.auth_recovery_timeout,
            success_threshold=cb_config.auth_success_threshold,
            window_size=cb_config.auth_window_size,
            half_open_max_calls=cb_config.auth_half_open_max_calls
        )
        self.circuit_manager.get_circuit_breaker("authentication", auth_config)

        # Rate limiter circuit breaker
        rate_config = CircuitBreakerConfig(
            failure_threshold=cb_config.rate_limit_failure_threshold,
            recovery_timeout=cb_config.rate_limit_recovery_timeout,
            success_threshold=cb_config.rate_limit_success_threshold,
            window_size=cb_config.rate_limit_window_size,
            half_open_max_calls=cb_config.rate_limit_half_open_max_calls
        )
        self.circuit_manager.get_circuit_breaker("rate_limiter", rate_config)

        # Backpressure circuit breaker
        bp_config = CircuitBreakerConfig(
            failure_threshold=cb_config.backpressure_failure_threshold,
            recovery_timeout=cb_config.backpressure_recovery_timeout,
            success_threshold=cb_config.backpressure_success_threshold,
            window_size=cb_config.backpressure_window_size,
            half_open_max_calls=cb_config.backpressure_half_open_max_calls
        )
        self.circuit_manager.get_circuit_breaker("backpressure", bp_config)

    async def process_request(self,
                              context: RequestContext,
                              requirements: List[RequirementBase] = None,
                              endpoint: str = "/api/chat",
                              bypass_throttling: bool = False,
                              bypass_gate: bool = False,
                              bypass_backpressure: bool = False,
                              preauthenticated_session: UserSession | None = None,
                              rate_budget: str = "default") -> UserSession:
        """Process request through all gateway layers with optional bypass

        ``rate_budget="asset"`` counts the request on the registered build files' own finite budget
        (``RateLimiter.check_and_record_asset``) instead of the subject's main budget. That budget is
        never skipped: no throttling bypass and no admin exemption applies to it.

        ``rate_budget="pressed"`` counts the request on the main budget, and on the subject's small reserve
        when that is used up (gateway pressed_routes).

        ``rate_budget="after_proof"`` counts nothing here: the caller presents a credential that only the
        called address can prove, and is counted there by ``count_request``.
        """
        asset_budget = rate_budget == "asset"
        if asset_budget:
            bypass_gate = False
            bypass_throttling = False

        # Check if this is a privileged admin/monitoring endpoint
        is_admin_endpoint = any(endpoint.startswith(path) for path in [
            "/admin", "/monitoring", "/health", "/debug"
        ])

        # Get circuit breakers
        auth_circuit = self.circuit_manager.get_circuit_breaker("authentication")
        backpressure_circuit = self.circuit_manager.get_circuit_breaker("backpressure")

        session = None

        try:
            # Step 1: Authentication with circuit breaker
            try:
                if preauthenticated_session is not None:
                    session = preauthenticated_session
                else:
                    user_type, user_data = await self._authenticate(context)
                    session = await self.get_or_create_session_with_econ_role(context, user_type, user_data)

                # Check auth circuit breaker
                await auth_circuit.check_request_allowed(session)
                await auth_circuit.record_success()

            except Exception as e:
                await auth_circuit.record_failure("authentication_error")
                raise

            # Step 2: Authorization (if requirements specified)
            if requirements:
                user = session.to_user()
                for requirement in requirements:
                    validation_error = requirement.validate_requirement(user)
                    if validation_error:
                        from kdcube_ai_app.auth.AuthManager import AuthorizationError
                        raise AuthorizationError(
                            validation_error.message,
                            validation_error.code,
                            sign_in_required=(session.user_type == UserType.ANONYMOUS
                                              and not context.sign_in_check_unavailable),
                        )

            if bypass_gate:
                return session

            # Step 3: Check if privileged user on admin endpoint (bypass throttling)
            if (not asset_budget and is_admin_endpoint and
                session.user_type == UserType.PRIVILEGED and
                bypass_throttling):

                # logger.info(f"Bypassing throttling for privileged user on admin endpoint: {endpoint}")
                await self.throttling_monitor.record_request(session)
                return session

            # Step 4: Rate Limiting (skip when policy bypasses throttling; the asset budget is never skipped)
            if asset_budget or (
                rate_budget != "after_proof"
                and not bypass_throttling
                and not (is_admin_endpoint and session.user_type == UserType.PRIVILEGED)
            ):
                await self.count_request(session, context, endpoint, asset_budget=asset_budget,
                                         pressed=rate_budget == "pressed")

            # Step 5: Backpressure (skip for privileged on admin endpoints)
            if (asset_budget or not (is_admin_endpoint and session.user_type == UserType.PRIVILEGED)) \
                    and not bypass_backpressure:
                try:
                    await backpressure_circuit.check_request_allowed(session)
                    await self.backpressure_manager.check_capacity(session.user_type, session, context, endpoint)
                    await backpressure_circuit.record_success()

                except (BackpressureError, CircuitBreakerError) as e:
                    if isinstance(e, BackpressureError):
                        await backpressure_circuit.record_failure("backpressure_exceeded")
                    raise
                except Exception as e:
                    await backpressure_circuit.record_failure("backpressure_error")
                    raise

            # Step 6: Record successful request
            await self.throttling_monitor.record_request(session)
            return session

        except CircuitBreakerError as e:
            # Record circuit breaker event in throttling monitor
            if session:
                await self.circuit_manager.record_circuit_breaker_event(
                    e.circuit_name, session, context, endpoint, e.retry_after
                )
            raise

    async def count_request(self, session: UserSession, context: RequestContext, endpoint: str,
                            *, asset_budget: bool = False, pressed: bool = False) -> None:
        """Count one request on the budget of ``session``, or refuse it."""
        circuit = self.circuit_manager.get_circuit_breaker("rate_limiter")
        try:
            await circuit.check_request_allowed(session)
            if asset_budget:
                await self.rate_limiter.check_and_record_asset(session, context, endpoint)
            elif pressed:
                await self.rate_limiter.check_and_record(session, context, endpoint, pressed=True)
            else:
                await self.rate_limiter.check_and_record(session, context, endpoint)
            await circuit.record_success()
        except (RateLimitError, CircuitBreakerError):
            raise
        except Exception:
            await circuit.record_failure("rate_limit_error")
            raise

    async def get_throttling_stats(self) -> Dict[str, Any]:
        """Get throttling statistics"""
        stats = await self.throttling_monitor.get_throttling_stats()
        system_status = await self.get_system_status()

        return {
            "throttling": asdict(stats),
            "system": system_status
        }

    async def get_throttling_events(self, limit: int = 50) -> List[Dict]:
        """Get recent throttling events"""
        events = await self.throttling_monitor.get_recent_events(limit)
        return [asdict(event) for event in events]

    async def _authenticate(self, context: RequestContext) -> Tuple[UserType, Optional[Dict]]:
        """Authenticate request"""
        if not context.authorization_header or not self.auth_manager:
            if _auth_debug_enabled():
                logger.info(
                    "Gateway auth: missing auth header or auth manager (auth_header=%s auth_manager=%s)",
                    bool(context.authorization_header),
                    bool(self.auth_manager),
                )
            return UserType.ANONYMOUS, None

        try:
            # Extract token
            parts = context.authorization_header.split(" ", 1)
            if len(parts) != 2 or parts[0].lower() != "bearer":
                if _auth_debug_enabled():
                    logger.info("Gateway auth: malformed authorization header")
                return UserType.ANONYMOUS, None
            id_token = context.id_token

            token = parts[1]
            if _auth_debug_enabled():
                logger.info(
                    "Gateway auth: bearer=%s id_token=%s",
                    bool(token),
                    bool(id_token),
                )
            user = ensure_platform_registered_role(
                await self.auth_manager.authenticate_with_both(token, id_token)
            )
            if PRIVILEGED_ROLES & set(user.roles):
                user_type = UserType.PRIVILEGED
            elif PAID_ROLES & set(user.roles):
                user_type = UserType.PAID
            else:
                user_type = UserType.REGISTERED
            if _auth_debug_enabled():
                logger.info(
                    "Gateway auth result: user=%s roles=%s perms=%s type=%s",
                    getattr(user, "username", None),
                    len(user.roles or []),
                    len(user.permissions or []),
                    user_type.value,
                )
            return user_type, session_user_data(user)

        except AuthenticationError as ex:
            if _auth_debug_enabled():
                logger.info(
                    "Gateway auth rejected token; degrading to anonymous: %s",
                    str(ex),
                )
            return UserType.ANONYMOUS, None
        except Exception as ex:
            context.sign_in_check_unavailable = True
            logger.warning(
                "Gateway auth unexpected failure; degrading to anonymous: %s: %s",
                type(ex).__name__,
                str(ex),
                exc_info=_auth_debug_enabled(),
            )
            return UserType.ANONYMOUS, None

    async def get_system_status(self) -> Dict[str, Any]:
        """Get comprehensive system status with automatic capacity transparency"""
        await self._ensure_capacity_calculator()

        queue_stats = await self.backpressure_manager.get_queue_stats()

        # Get dynamic capacity data (automatically uses actual processes)
        capacity_data = await self.capacity_calculator.get_monitoring_data()

        base_status = {
            "timestamp": time.time(),

            # Automatically computed capacity info
            "capacity_transparency": capacity_data,

            # Gateway configuration (as before)
            "gateway_configuration": self.gateway_config.to_dict(),

            # Queue stats with enhanced capacity context
            "queue_stats": {
                "anonymous": queue_stats.anonymous_queue,
                "registered": queue_stats.registered_queue,
                "paid": queue_stats.paid_queue,
                "privileged": queue_stats.privileged_queue,
                "total": queue_stats.total_queue,
                "capacity_context": {
                    "base_capacity_per_instance": queue_stats.base_capacity_per_instance,
                    "alive_instances": queue_stats.alive_instances,
                    "instance_count": queue_stats.instance_count,
                    "weighted_max_capacity": queue_stats.weighted_max_capacity,
                    "pressure_ratio": queue_stats.pressure_ratio,
                    "accepting_anonymous": queue_stats.accepting_anonymous,
                    "accepting_registered": queue_stats.accepting_registered,
                    "accepting_paid": queue_stats.accepting_paid,
                    "accepting_privileged": queue_stats.accepting_privileged,
                    "thresholds": {
                        "anonymous_threshold": queue_stats.anonymous_threshold,
                        "registered_threshold": queue_stats.registered_threshold,
                        "paid_threshold": queue_stats.paid_threshold,
                        "hard_limit_threshold": queue_stats.hard_limit_threshold
                    }
                },
                "analytics": {
                    "avg_wait_times": queue_stats.avg_wait_times,
                    "throughput_metrics": queue_stats.throughput_metrics
                }
            },

            "rate_limits": {
                user_type.value: {
                    "requests_per_hour": config.requests_per_hour,
                    "burst_limit": config.burst_limit,
                    "burst_window": config.burst_window
                }
                for user_type, config in self.rate_limiter.limits.items()
            }
        }

        # Add circuit breaker stats
        circuit_stats = await self.circuit_manager.get_all_stats()
        circuit_summary = {
            "total_circuits": len(circuit_stats),
            "open_circuits": len([s for s in circuit_stats.values() if s.state == CircuitState.OPEN]),
            "half_open_circuits": len([s for s in circuit_stats.values() if s.state == CircuitState.HALF_OPEN]),
            "closed_circuits": len([s for s in circuit_stats.values() if s.state == CircuitState.CLOSED]),
        }

        # Convert stats to serializable format
        serializable_circuit_stats = {}
        for name, stats in circuit_stats.items():
            stats_dict = asdict(stats)
            stats_dict['state'] = stats.state.value
            serializable_circuit_stats[name] = stats_dict

        base_status.update({
            "circuit_breakers": {
                "summary": circuit_summary,
                "circuits": serializable_circuit_stats
            }
        })

        return base_status

    # Add method to refresh capacity if config changes
    def refresh_capacity_calculation(self):
        """Refresh capacity calculation (call when config changes)"""
        if self.capacity_calculator:
            self.capacity_calculator.refresh_cache()

# Factory function for easy setup with centralized config
def create_gateway_from_config(gateway_config: GatewayConfiguration, auth_manager: AuthManager) -> RequestGateway:
    """Create gateway from centralized configuration"""

    # Log configuration details
    logger.info(f"Creating gateway with profile: {gateway_config.profile.value}")
    logger.info(f"Service capacity: {gateway_config.service_capacity.concurrent_requests_per_instance} concurrent, "
                f"{gateway_config.service_capacity.avg_processing_time_seconds}s avg processing")
    anon = gateway_config.rate_limits.roles.get("anonymous")
    reg = gateway_config.rate_limits.roles.get("registered")
    logger.info(f"Rate limits - Anonymous: {anon.hourly if anon else 'n/a'}/hr, "
                f"Registered: {reg.hourly if reg else 'n/a'}/hr")

    # Validate configuration
    issues = validate_gateway_config(gateway_config)
    if issues:
        logger.warning(f"Configuration validation issues: {issues}")

    return RequestGateway(gateway_config, auth_manager)
