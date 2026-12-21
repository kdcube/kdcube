# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Postgres pools the SDK opens beside the gateway's: bounded, lazy and counted.

asyncpg's defaults open 10 connections per pool at creation and keep them. A process that initialises a few SDK
stores (memory, vector indexes, budgets, instructions) then holds tens of idle connections, and nothing reported
them. Every SDK pool is created here instead:

- **Bounded and lazy:** ``min_size`` 0 and ``max_size`` from the gateway's ``pools`` (``pg_pool_min_size`` /
  ``pg_pool_max_size``; 0 and 2 when unset), unless the caller passes its own.
- **Counted:** each pool is registered under its name, and :func:`sdk_pool_stats` reports every open one, for the
  process heartbeat (``pools.postgres_sdk``) and the DB connection estimate.

Server cost: none outside the process; the counts ride the heartbeat each process already sends.
"""
from __future__ import annotations

import threading
from typing import Any, Dict, List, Tuple

import asyncpg

DEFAULT_MIN_SIZE = 0
DEFAULT_MAX_SIZE = 2

_lock = threading.Lock()
_pools: List[Tuple[str, Any]] = []


def sdk_pool_bounds() -> Tuple[int, int]:
    """(min_size, max_size) for an SDK pool, from the gateway's ``pools`` when it sets them."""
    pool_min, pool_max = DEFAULT_MIN_SIZE, DEFAULT_MAX_SIZE
    try:
        from kdcube_ai_app.infra.gateway.config import get_gateway_config

        pools_cfg = getattr(get_gateway_config(), "pools", None)
        if pools_cfg is not None and pools_cfg.pg_pool_min_size is not None:
            pool_min = int(pools_cfg.pg_pool_min_size)
        if pools_cfg is not None and pools_cfg.pg_pool_max_size is not None:
            pool_max = int(pools_cfg.pg_pool_max_size)
    except Exception:
        pass
    pool_max = max(1, pool_max)
    return min(max(0, pool_min), pool_max), pool_max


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
