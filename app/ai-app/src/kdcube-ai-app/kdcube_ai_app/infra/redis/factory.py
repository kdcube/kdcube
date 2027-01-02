# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Redis client factory.

This module is intentionally additive for now. Runtime code can keep using the
existing helpers in ``infra.redis.client`` while we make Redis topology an
explicit factory concern before integrating cluster-aware behavior.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import os
import socket
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Dict, Iterable, Optional, Tuple

from redis.exceptions import TimeoutError as RedisTimeoutError

from kdcube_ai_app.infra.redis.pool import open_async_redis_client

logger = logging.getLogger(__name__)


DEFAULT_REDIS_CONNECT_TIMEOUT_SEC = 5.0
DEFAULT_REDIS_HEALTH_CHECK_INTERVAL_SEC = 30
DEFAULT_REDIS_SOCKET_KEEPALIVE = True
# A connection whose other end is gone without a word (a network that was cut, a server that was replaced) is given up
# after this long. The system's own limit is about a quarter of an hour, and a command waits that long: no heartbeat,
# no scheduled job, every request refused, while the container still counts as healthy.
DEFAULT_REDIS_SILENCE_LIMIT_SEC = 20


class RedisTopology(str, Enum):
    """Redis deployment topology understood by the factory."""

    STANDALONE = "standalone"
    CLUSTER = "cluster"


class RedisClientRuntime(str, Enum):
    """Python client runtime shape."""

    ASYNC = "async"


class RedisFactoryError(RuntimeError):
    """Base factory error."""


class RedisTopologyNotImplementedError(RedisFactoryError):
    """Raised when a declared topology is not wired in this build yet."""


def _sanitize_client_name(raw: str) -> str:
    safe = "".join(ch if (ch.isalnum() or ch in {"-", "_", ":", "."}) else "_" for ch in raw)
    return safe[:128]


def build_redis_client_name(kind: str) -> str:
    return _sanitize_client_name(f"{redis_client_name_prefix()}:{kind}")


def redis_client_name_prefix() -> str:
    # Container PIDs repeat across services. Keep the hostname in the name so
    # server-side socket counts can be attributed to the owning container.
    host = _sanitize_client_name(socket.gethostname())[:64] or "local"
    return f"kdcube:{host}:{os.getpid()}"


def safe_redis_url(url: str) -> str:
    if not url:
        return url
    try:
        if "://" not in url:
            return url
        scheme, rest = url.split("://", 1)
        if "@" not in rest:
            return url
        creds, host = rest.split("@", 1)
        if ":" in creds:
            return f"{scheme}://***:***@{host}"
        return f"{scheme}://***@{host}"
    except Exception:
        return url


def normalize_redis_topology(value: RedisTopology | str | None) -> RedisTopology:
    raw = str(value.value if isinstance(value, RedisTopology) else (value or "")).strip().lower()
    if raw == RedisTopology.STANDALONE.value:
        return RedisTopology.STANDALONE
    if raw == RedisTopology.CLUSTER.value:
        return RedisTopology.CLUSTER
    raise RedisFactoryError(f"Unsupported Redis topology: {value!r}")


def normalize_redis_runtime(value: RedisClientRuntime | str) -> RedisClientRuntime:
    raw = str(value.value if isinstance(value, RedisClientRuntime) else value).strip().lower()
    return RedisClientRuntime(raw)


def _normalize_extra_options(extra_options: Iterable[Tuple[str, Any]] | None) -> Tuple[Tuple[str, Any], ...]:
    if not extra_options:
        return ()
    return tuple(sorted((str(k), v) for k, v in extra_options))


@dataclass(frozen=True)
class RedisClientRequest:
    """Immutable Redis client construction request.

    ``shared=True`` clients are cached by the factory. ``shared=False`` clients
    are always dedicated and suitable for blocking, pub/sub, or worker-local
    flows.
    """

    url: str
    runtime: RedisClientRuntime | str = RedisClientRuntime.ASYNC
    topology: RedisTopology | str = RedisTopology.STANDALONE
    decode_responses: bool = False
    max_connections: Optional[int] = None
    shared: bool = True
    client_name_kind: Optional[str] = None
    client_name: Optional[str] = None
    extra_options: Tuple[Tuple[str, Any], ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        object.__setattr__(self, "runtime", normalize_redis_runtime(self.runtime))
        object.__setattr__(self, "topology", normalize_redis_topology(self.topology))
        object.__setattr__(self, "extra_options", _normalize_extra_options(self.extra_options))


def _request_cache_key(request: RedisClientRequest) -> Tuple[Any, ...]:
    return (
        request.runtime.value,
        request.topology.value,
        request.url,
        request.decode_responses,
        request.max_connections,
        request.client_name_kind,
        request.client_name,
        tuple((k, repr(v)) for k, v in request.extra_options),
    )


def _bounded_first_exchange(limit: float) -> Callable[[Any], Any]:
    """Limit what redis-py sends and reads right after a connection opened (AUTH, CLIENT SETNAME, SELECT).

    ``socket_connect_timeout`` ends with the TCP handshake. A server that accepts and never answers held that first
    exchange without end, and in a pool without a cap every other caller with it, because redis-py keeps the pool's
    lock meanwhile. Later reads keep having no limit of their own: blocking commands need long ones.
    """

    async def connect(connection: Any) -> None:
        try:
            await asyncio.wait_for(connection.on_connect(), limit)
        except asyncio.TimeoutError as error:
            # A RedisError, so redis-py closes the connection and its retry policy applies.
            raise RedisTimeoutError("Timeout in the first exchange with the server") from error

    return connect


def _silence_limit(seconds: int) -> dict[int, int]:
    """Socket options that end a connection nobody acknowledges any more, whether something was sent on it or not.

    The other end's system acknowledges, not the Redis server: a blocking command or a long script is never cut short.
    Names a system doesn't have are left out; it then keeps its own limits.
    """
    half = max(1, seconds // 2)
    wanted = {
        "TCP_USER_TIMEOUT": seconds * 1000,  # something was sent
        "TCP_KEEPIDLE": half, "TCP_KEEPINTVL": max(1, half // 2), "TCP_KEEPCNT": 2,  # only waiting, as in a blocking read
    }
    return {getattr(socket, name): value for name, value in wanted.items() if hasattr(socket, name)}


def _set_shared_marker(client: Any, shared: bool) -> None:
    with contextlib.suppress(Exception):
        setattr(client, "_kdcube_shared", shared)


class RedisClientFactory:
    """Constructs Redis clients for the declared topology.

    The current implementation supports standalone Redis. Cluster mode is
    intentionally explicit and rejected until cross-slot key design is wired
    through the runtime.
    """

    def __init__(
        self,
        *,
        default_topology: RedisTopology | str | None = None,
        max_connections_resolver: Optional[Callable[[Optional[int]], Optional[int]]] = None,
        pool_wait_timeout_resolver: Optional[Callable[[Optional[float]], float]] = None,
    ) -> None:
        if default_topology is None:
            default_topology = RedisTopology.STANDALONE
        self.default_topology = normalize_redis_topology(default_topology)
        self._max_connections_resolver = max_connections_resolver or (lambda value: value)
        self._pool_wait_timeout_resolver = pool_wait_timeout_resolver or (lambda value: 5.0 if value is None else value)
        self._shared_async: Dict[Tuple[Any, ...], Any] = {}

    def request(
        self,
        url: str,
        *,
        runtime: RedisClientRuntime | str = RedisClientRuntime.ASYNC,
        topology: RedisTopology | str | None = None,
        decode_responses: bool = False,
        max_connections: Optional[int] = None,
        pool_wait_timeout_sec: Optional[float] = None,
        shared: bool = True,
        client_name_kind: Optional[str] = None,
        client_name: Optional[str] = None,
        **extra_options: Any,
    ) -> RedisClientRequest:
        resolved_max_connections = self._max_connections_resolver(max_connections)
        wait_timeout = self._pool_wait_timeout_resolver(pool_wait_timeout_sec)
        if not math.isfinite(wait_timeout) or wait_timeout <= 0:
            raise RedisFactoryError("Redis pool wait timeout must be positive and finite")
        extra_options["pool_wait_timeout_sec"] = wait_timeout
        return RedisClientRequest(
            url=url,
            runtime=runtime,
            topology=topology or self.default_topology,
            decode_responses=decode_responses,
            max_connections=resolved_max_connections,
            shared=shared,
            client_name_kind=client_name_kind,
            client_name=client_name,
            extra_options=tuple(extra_options.items()),
        )

    def client(self, request: RedisClientRequest) -> Any:
        if request.topology != RedisTopology.STANDALONE:
            raise RedisTopologyNotImplementedError(
                "Redis cluster topology is declared but the runtime is still using the standalone implementation"
            )

        if not request.shared:
            return self._open_standalone(request)

        cache = self._shared_async
        key = _request_cache_key(request)
        existing = cache.get(key)
        if existing is not None:
            return existing
        client = self._open_standalone(request)
        cache[key] = client
        return client

    def _open_standalone(self, request: RedisClientRequest) -> Any:
        options = self._client_options(request)
        client = open_async_redis_client(request.url, **options)
        _set_shared_marker(client, request.shared)
        logger.info(
            "Created %s %s Redis client topology=%s url=%s decode_responses=%s max_connections=%s client_name=%s",
            "shared" if request.shared else "dedicated",
            request.runtime.value,
            request.topology.value,
            safe_redis_url(request.url),
            request.decode_responses,
            request.max_connections,
            options.get("client_name"),
        )
        return client

    def _client_options(self, request: RedisClientRequest) -> dict[str, Any]:
        options = dict(request.extra_options)
        options["decode_responses"] = request.decode_responses
        if request.max_connections is not None:
            options["max_connections"] = request.max_connections
        options.setdefault("socket_connect_timeout", DEFAULT_REDIS_CONNECT_TIMEOUT_SEC)
        if options["socket_connect_timeout"] is not None:
            options.setdefault("redis_connect_func", _bounded_first_exchange(options["socket_connect_timeout"]))
        options.setdefault("health_check_interval", DEFAULT_REDIS_HEALTH_CHECK_INTERVAL_SEC)
        options.setdefault("socket_keepalive", DEFAULT_REDIS_SOCKET_KEEPALIVE)
        if options["socket_keepalive"]:
            options.setdefault("socket_keepalive_options", _silence_limit(DEFAULT_REDIS_SILENCE_LIMIT_SEC))
        options.setdefault("retry_on_timeout", True)
        options["client_name"] = request.client_name or options.get("client_name") or build_redis_client_name(
            request.client_name_kind
            or (
                f"{request.runtime.value}_decode"
                if request.decode_responses
                else request.runtime.value
            )
        )
        return options

    async def close_async_clients(self) -> None:
        for client in list(self._shared_async.values()):
            try:
                await client.close()
            except Exception:
                logger.debug("Failed to close shared async Redis client", exc_info=True)
        self._shared_async.clear()

    async def close(self) -> None:
        await self.close_async_clients()


_DEFAULT_FACTORY: RedisClientFactory | None = None


def get_redis_client_factory() -> RedisClientFactory:
    global _DEFAULT_FACTORY
    if _DEFAULT_FACTORY is None:
        _DEFAULT_FACTORY = RedisClientFactory()
    return _DEFAULT_FACTORY


async def close_redis_client_factory() -> None:
    global _DEFAULT_FACTORY
    if _DEFAULT_FACTORY is not None:
        await _DEFAULT_FACTORY.close()
        _DEFAULT_FACTORY = None
