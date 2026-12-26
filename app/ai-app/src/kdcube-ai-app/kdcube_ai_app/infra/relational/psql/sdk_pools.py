# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Postgres pools the SDK opens beside the gateway's: bounded, lazy and counted.

asyncpg's defaults open 10 connections per pool at creation and keep them. A process that initialises a few SDK
stores (memory, vector indexes, budgets, instructions) then holds tens of idle connections, and nothing reported
them. Every SDK pool is created here instead:

- **Bounded and lazy:** ``min_size`` 0 and ``max_size`` from the gateway's ``pools.pg_sdk_pool_max_size`` (2 when
  unset), unless the caller passes its own. The gateway's own pool size (``pg_pool_max_size``) is not used: a
  process may open several SDK pools, so each must stay small.
- **Counted:** each pool is registered under its name, and :func:`sdk_pool_stats` reports every open one, for the
  process heartbeat (``pools.postgres_sdk``) and the DB connection estimate.
- **Named on the server:** every platform pool, SDK or not, sets ``application_name`` to
  ``kdcube-<component>-<site>`` (:func:`with_application_name`), so ``pg_stat_activity`` shows each pool's use
  against the engine's ``max_connections``. A caller's own ``application_name`` is kept.

Server cost: none outside the process; the counts ride the heartbeat each process already sends.
"""
from __future__ import annotations

import threading
from typing import Any, Dict, List, Tuple

import asyncpg

from kdcube_ai_app.infra.connection_context import connect_asyncpg

DEFAULT_MIN_SIZE = 0
DEFAULT_MAX_SIZE = 2
# PostgreSQL keeps NAMEDATALEN - 1 bytes of application_name and silently cuts the rest.
APPLICATION_NAME_MAX = 63

_lock = threading.Lock()
_pools: List[Tuple[str, Any]] = []


def sdk_pool_bounds() -> Tuple[int, int]:
    """(min_size, max_size) for an SDK pool: lazy (0), and at most ``pools.pg_sdk_pool_max_size`` (2 when unset)."""
    pool_max = DEFAULT_MAX_SIZE
    try:
        from kdcube_ai_app.infra.gateway.config import get_gateway_config

        pools_cfg = getattr(get_gateway_config(), "pools", None)
        configured = getattr(pools_cfg, "pg_sdk_pool_max_size", None) if pools_cfg is not None else None
        if configured is not None:
            pool_max = int(configured)
    except Exception:
        pass
    return DEFAULT_MIN_SIZE, max(1, pool_max)


def pool_application_name(site: str) -> str:
    """``kdcube-<component>-<site>``, at most 63 bytes: what ``pg_stat_activity`` shows for a pool's connections."""
    try:
        from kdcube_ai_app.infra.gateway.config import gateway_component

        component = gateway_component()
    except Exception:
        component = "unknown"
    name = f"kdcube-{component}-{site}"
    return name.encode("utf-8")[:APPLICATION_NAME_MAX].decode("utf-8", "ignore")


def with_application_name(kwargs: Dict[str, Any], site: str) -> Dict[str, Any]:
    """Add ``application_name`` to ``create_pool`` keyword arguments, unless the caller already set one."""
    server_settings = dict(kwargs.get("server_settings") or {})
    server_settings.setdefault("application_name", pool_application_name(site))
    kwargs["server_settings"] = server_settings
    return kwargs


def register_sdk_pool(name: str, pool: Any) -> Any:
    with _lock:
        _pools.append((name, pool))
    return pool


async def create_sdk_pool(name: str, **kwargs: Any) -> asyncpg.Pool:
    """``asyncpg.create_pool`` with SDK bounds and registration. ``name`` says which store owns the pool."""
    min_size, max_size = sdk_pool_bounds()
    kwargs.setdefault("min_size", min_size)
    kwargs.setdefault("max_size", max_size)
    if kwargs["min_size"] > kwargs["max_size"]:
        kwargs["min_size"] = kwargs["max_size"]
    with_application_name(kwargs, f"sdk-{name}")
    kwargs.setdefault("connect", connect_asyncpg)
    pool = await asyncpg.create_pool(**kwargs)
    return register_sdk_pool(name, pool)


def _closed(pool: Any) -> bool:
    try:
        if hasattr(pool, "is_closing") and pool.is_closing():
            return True
    except Exception:
        pass
    return bool(getattr(pool, "_closed", False))


def sdk_pool_stats() -> List[Dict[str, Any]]:
    """One entry per open SDK pool of this process: its name and ``pg_pool_stats``. Closed pools are dropped."""
    from kdcube_ai_app.infra.metrics.pool_stats import pg_pool_stats

    with _lock:
        _pools[:] = [(name, pool) for name, pool in _pools if not _closed(pool)]
        current = list(_pools)
    out: List[Dict[str, Any]] = []
    for name, pool in current:
        stats = pg_pool_stats(pool) or {}
        out.append({"name": name, **stats})
    return out


def _reset_for_tests() -> None:
    with _lock:
        _pools.clear()
