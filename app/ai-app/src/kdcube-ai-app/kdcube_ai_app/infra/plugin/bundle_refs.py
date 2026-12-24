# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Elena Viter
# kdcube_ai_app/infra/plugin/bundle_refs.py

from __future__ import annotations
import asyncio
import os
import time
from typing import Optional, Iterable, Set, Dict, Any

import kdcube_ai_app.infra.namespaces as namespaces
from kdcube_ai_app.apps.chat.sdk.config import get_settings

_LOCAL_ACTIVE: Dict[str, float] = {}


def _tp_from_env() -> tuple[str, str]:
    s = get_settings()
    tenant = s.TENANT or "default-tenant"
    project = s.PROJECT or "default-project"
    return tenant, project


def refs_key(tenant: Optional[str] = None, project: Optional[str] = None) -> str:
    t, p = tenant, project
    if not t or not p:
        t2, p2 = _tp_from_env()
        t = t or t2
        p = p or p2
    return namespaces.CONFIG.BUNDLES.ACTIVE_REFS_KEY_FMT.format(tenant=t, project=p)


def _ttl_seconds() -> int:
    return int(get_settings().PLATFORM.APPLICATIONS.BUNDLE_REF_TTL_SECONDS)


def _touch_local(path: str) -> None:
    if not path:
        return
    _LOCAL_ACTIVE[path] = time.time()


async def _touch_bundle_ref_remote(
    redis: Any,
    *,
    path: str,
    tenant: Optional[str] = None,
    project: Optional[str] = None,
    ttl_seconds: Optional[int] = None,
) -> None:
    if not path or redis is None:
        return
    ttl = _ttl_seconds() if ttl_seconds is None else int(ttl_seconds)
    key = refs_key(tenant, project)
    ts = time.time()
    try:
        await redis.zadd(key, {path: ts})
        if ttl > 0:
            await redis.expire(key, ttl * 2)
    except Exception:
        # best-effort tracking only
        return


def touch_bundle_ref_best_effort(
    redis: Any,
    *,
    path: str,
    tenant: Optional[str] = None,
    project: Optional[str] = None,
    ttl_seconds: Optional[int] = None,
) -> None:
    """
    Update local active refs immediately and schedule Redis tracking only when
    called from a thread that currently owns a running event loop.
    """
    if not path:
        return
    _touch_local(path)
    if redis is None:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    loop.create_task(
        _touch_bundle_ref_remote(
            redis,
            path=path,
            tenant=tenant,
            project=project,
            ttl_seconds=ttl_seconds,
        )
    )


def get_local_active_paths(*, ttl_seconds: Optional[int] = None) -> Set[str]:
    ttl = _ttl_seconds() if ttl_seconds is None else int(ttl_seconds)
    now = time.time()
    if ttl > 0:
        for p, ts in list(_LOCAL_ACTIVE.items()):
            if (now - ts) > ttl:
                _LOCAL_ACTIVE.pop(p, None)
    return set(_LOCAL_ACTIVE.keys())


async def touch_bundle_ref(
    redis: Any,
    *,
    path: str,
    tenant: Optional[str] = None,
    project: Optional[str] = None,
    ttl_seconds: Optional[int] = None,
) -> None:
    if not path:
        return
    _touch_local(path)
    await _touch_bundle_ref_remote(
        redis,
        path=path,
        tenant=tenant,
        project=project,
        ttl_seconds=ttl_seconds,
    )


async def get_active_paths(
    redis: Any,
    *,
    tenant: Optional[str] = None,
    project: Optional[str] = None,
    ttl_seconds: Optional[int] = None,
    strict: bool = False,
) -> Set[str]:
    """The folders some process ran lately. ``strict`` raises when Redis can't say, instead of naming only this
    process's own."""
    ttl = _ttl_seconds() if ttl_seconds is None else int(ttl_seconds)
    now = time.time()
    active = set(get_local_active_paths(ttl_seconds=ttl))
    if redis is None:
        return active
    key = refs_key(tenant, project)
    try:
        if ttl > 0:
            cutoff = now - ttl
            items = await redis.zrangebyscore(key, cutoff, "+inf")
        else:
            items = await redis.zrange(key, 0, -1)
        if items:
            if isinstance(items[0], bytes):
                items = [i.decode("utf-8") for i in items]
            active.update([i for i in items if isinstance(i, str) and i])
    except Exception:
        if strict:
            raise
    return active
