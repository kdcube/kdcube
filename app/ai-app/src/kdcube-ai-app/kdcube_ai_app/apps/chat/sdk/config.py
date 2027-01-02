# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

# chatbot/sdk/config.py
from __future__ import annotations
import os
import logging
from pathlib import Path
from typing import Any, Iterable
from pydantic import Field
from pydantic import BaseModel, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from functools import lru_cache
import yaml

from kdcube_ai_app.apps.chat.sdk.config_scopes import (
    PLATFORM_CONFIG, RUNTIME_CONFIG,
    _load_assembly_plain, _load_bundles_plain, _load_global_secret_plain, _parse_plain_key, _load_plain_yaml, _resolve_dotted_value,
    _descriptor_cache_token,
    LOGConfig, ServiceConfig, DataBusTimingConfig, DataBusTransientConfig, DataBusPresenceConfig,
    SocketIOConfig, AVConfig, HostedServicesConfig, MonitoringConfig,
    MetricsConfig, MetricsRuntimeConfig, MetricsProxyConfig, MetricsExportConfig,
    MetricsCloudWatchConfig, MetricsPrometheusConfig, MetricsServiceUpConfig,
    PyExecConfig, ExecConfig, ReactDebugConfig, AccountingConfig, GitBundlesConfig, ApplicationsConfig,
    PlatformConfig, IDPLocalConfig, IDPConfig, AuthConfig, CognitoTrustedProviderConfig,
    PlatformSessionsConfig, SessionAuthorityConfig, SessionsConfig, ServicesConfig,
    SIMPLE_IDP_STORE_PATH,
)
from connection_hub.authority_registry_config import (
    DEFAULT_PLATFORM_AUTHORITY_ID,
    DEFAULT_PLATFORM_PROVIDER_ID,
    authority_registry_config,
    platform_authority_auth_config,
    resolve_authority_provider_instance,
    resolve_platform_authority_provider,
)
from connection_hub.delegated_credentials.authority_config import (
    AUTHORITY_BACKEND_REDIS_MIGRATION_SOURCE,
)
from kdcube_ai_app.infra.props import get_props_manager
from kdcube_ai_app.infra.secrets import get_secrets_manager
from kdcube_ai_app.apps.chat.sdk.config_cache import (
    clear_config_cache,
    clear_secret_cache,
    drop_secret_cache,
    file_fingerprint,
    get_plain_cache,
    get_secret_cache,
    set_secret_cache,
)
from kdcube_ai_app.infra.secrets.manager import build_user_secret_key
from kdcube_ai_app.apps.chat.sdk.util import LINE_NUMBERS_LINES, normalize_line_numbers_mode

_SECRET_LOG = logging.getLogger("kdcube.settings.secrets")
_SECRET_LOGGED: set[str] = set()

_SECRET_ALIASES: dict[str, list[str]] = {
    "platform.services.openai.api_key": ["OPENAI_API_KEY"],
    "platform.services.anthropic.api_key": ["ANTHROPIC_API_KEY"],
    "platform.services.anthropic.claude_code_key": ["CLAUDE_CODE_KEY"],
    "platform.services.brave.api_key": ["BRAVE_API_KEY"],
    "platform.services.brave.api_comm_mid_key": ["BRAVE_API_COMM_MID_KEY"],
    "platform.services.google.api_key": ["GOOGLE_API_KEY", "GEMINI_API_KEY"],
    "platform.services.git.http_token": ["GIT_HTTP_TOKEN"],
    "platform.services.git.http_user": ["GIT_HTTP_USER"],
    "platform.services.openrouter.api_key": ["OPENROUTER_API_KEY"],
    "platform.services.serpapi.api_key": ["SERPAPI_API_KEY"],
    "platform.services.stripe.secret_key": ["STRIPE_SECRET_KEY", "STRIPE_API_KEY"],
    "platform.services.stripe.webhook_secret": ["STRIPE_WEBHOOK_SECRET"],
    "platform.services.huggingface.api_key": ["HUGGING_FACE_KEY", "HUGGINGFACE_API_KEY", "HUGGING_FACE_API_TOKEN"],
    "platform.services.firecrawl.api_key": ["FIRECRAWL_API_KEY"],
    "platform.services.email.password": ["EMAIL_PASSWORD"],
    "platform.auth.oidc.admin_email": ["OIDC_SERVICE_USER_EMAIL"],
    "platform.auth.oidc.admin_username": ["OIDC_SERVICE_ADMIN_USERNAME"],
    "platform.auth.oidc.admin_password": ["OIDC_SERVICE_ADMIN_PASSWORD"],
}
_LEGACY_SECRET_TO_CANON: dict[str, str] = {
    legacy: canon for canon, aliases in _SECRET_ALIASES.items() for legacy in aliases
}
_PG_SSL_MODES = {"disable", "allow", "prefer", "require", "verify-ca", "verify-full"}


def _room_origins(value: Any) -> tuple[str, ...]:
    """Data Bus room Origins from the descriptor: exact non-empty strings; "*" and patterns are dropped."""
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(item.strip().rstrip("/") for item in value
                 if isinstance(item, str) and item.strip() and "*" not in item)


MAX_TRUSTED_PROXY_HOPS = 10


def _trusted_proxy_hops(value: Any) -> int:
    """Proxies in front of nginx that append to X-Forwarded-For, from the descriptor.

    A whole number from 0 to ``MAX_TRUSTED_PROXY_HOPS``. Anything else is 0, the
    setting that trusts no proxy beyond nginx: a wrong value must never let a
    client choose its own address.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        if value is not None:
            logging.getLogger(__name__).warning(
                "trusted_proxy_hops must be a whole number from 0 to %s; using 0", MAX_TRUSTED_PROXY_HOPS)
        return 0
    if value < 0 or value > MAX_TRUSTED_PROXY_HOPS:
        logging.getLogger(__name__).warning(
            "trusted_proxy_hops=%s is outside 0..%s; using 0", value, MAX_TRUSTED_PROXY_HOPS)
        return 0
    return value


# A proxy that finds proc by name keeps an address for its own 10 s and, behind it, the resolver for the record's 10 s.
DEFAULT_ANSWER_WHILE_LEAVING_SEC = 25.0


def _log_seconds(value: Any, default: float, name: str) -> float:
    """A number of seconds, from the descriptor.

    Unset gives ``default``; a number gives itself, with zero or less meaning
    off (0.0). Anything else is logged and gives ``default``.
    """
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        logging.getLogger(__name__).warning(
            "%s must be a number of seconds; using %s", name, default)
        return default
    return float(value) if value > 0 else 0.0


def _settings_secret_scope(settings: Any) -> tuple[str, str]:
    return (
        str(getattr(settings, "TENANT", "") or "").strip(),
        str(getattr(settings, "PROJECT", "") or "").strip(),
    )


async def _file_validated_secret(manager: Any, cache_key: tuple[str, ...], provider_key: str, read) -> tuple[bool, str | None]:
    """A file-backed secret is cached with its source file's fingerprint and re-read the moment that file changes;
    a miss is never cached.
    Returns (handled, value); unhandled callers keep the time-bounded cache."""
    source = getattr(manager, "secret_source", None)
    path = source(provider_key) if callable(source) else None
    if path is None:
        return False, None
    # A platform key read from the local secrets yaml also carries their content hash, so a value or
    # a miss is kept exactly until either file's bytes change. Per-secret record files have no such signal:
    # their miss is decided by the file's existence on each lookup, as before.
    signal_of = getattr(manager, "secret_miss_signal", None)
    signal = signal_of(provider_key) if callable(signal_of) else None
    stat = file_fingerprint(path)
    before = (stat, signal) if signal is not None and stat is not None else stat
    if before is not None:
        hit, value = get_secret_cache(cache_key, fingerprint=before)
        if hit:
            return True, value
    try:
        value = await read()
    except Exception:
        value = None
    after_stat = file_fingerprint(path)
    after = (after_stat, signal_of(provider_key)) if signal is not None and after_stat is not None else after_stat
    if before is None or after != before or (value is None and signal is None):
        drop_secret_cache(cache_key)  # absent, changed while reading, or a miss without a content signal
        return True, value or None
    return True, set_secret_cache(cache_key, value, fingerprint=before, content_signal_miss=signal is not None)


async def _get_provider_secret_cached(settings: Any, provider_key: str) -> str | None:
    tenant, project = _settings_secret_scope(settings)
    cache_key = ("provider", tenant, project, provider_key)
    manager = get_secrets_manager(settings)
    handled, value = await _file_validated_secret(
        manager, cache_key, provider_key, lambda: manager.get_secret(provider_key))
    if handled:
        return value
    hit, value = get_secret_cache(cache_key)
    if hit:
        return value
    try:
        value = await manager.get_secret(provider_key)
    except Exception:
        value = None
    return set_secret_cache(cache_key, value)


async def _get_user_secret_cached(
    settings: Any,
    *,
    user_id: str,
    bundle_id: str | None,
    key: str,
) -> str | None:
    tenant, project = _settings_secret_scope(settings)
    cache_key = ("user", tenant, project, user_id, str(bundle_id or "").strip(), key)
    manager = get_secrets_manager(settings)

    def read():
        return manager.get_user_secret(user_id=user_id, bundle_id=bundle_id, key=key)

    try:
        provider_key = build_user_secret_key(user_id=user_id, key=key, bundle_id=bundle_id)
    except Exception:
        provider_key = None
    if provider_key is not None:
        handled, value = await _file_validated_secret(manager, cache_key, provider_key, read)
        if handled:
            return value
    hit, value = get_secret_cache(cache_key)
    if hit:
        return value
    try:
        value = await read()
    except Exception:
        value = None
    return set_secret_cache(cache_key, value)



def _secret_candidates(key: str) -> list[str]:
    if key in _SECRET_ALIASES:
        return [key, *_SECRET_ALIASES[key]]
    if key in _LEGACY_SECRET_TO_CANON:
        canon = _LEGACY_SECRET_TO_CANON[key]
        return [canon, *_SECRET_ALIASES.get(canon, [])]
    return [key]


def _provider_secret_key(key: str) -> str:
    raw = str(key or "").strip()
    return _LEGACY_SECRET_TO_CANON.get(raw, raw)


def _log_secret_status(key: str, value: str | None, source: str | None) -> None:
    if key in _SECRET_LOGGED:
        return
    _SECRET_LOGGED.add(key)
    if value:
        _SECRET_LOG.info("Secret %s loaded (%s)", key, source or "unknown")
    else:
        _SECRET_LOG.warning("Secret %s not set", key)


def _resolve_current_bundle_id() -> str | None:
    try:
        from kdcube_ai_app.apps.chat.sdk.runtime.comm_ctx import (
            get_current_bundle_id,
            get_current_request_context,
        )

        ctx = get_current_request_context()
    except Exception:
        ctx = None
        get_current_bundle_id = lambda: None  # type: ignore[assignment]
    if ctx is not None:
        bundle_id = str(getattr(getattr(ctx, "routing", None), "bundle_id", None) or "").strip()
        if bundle_id:
            return bundle_id
    bundle_id = str(get_current_bundle_id() or "").strip()
    if bundle_id:
        return bundle_id
    for env_key in ("KDCUBE_BUNDLE_ID", "AGENTIC_BUNDLE_ID", "BUNDLE_ID"):
        env_val = str(os.getenv(env_key) or "").strip()
        if env_val:
            return env_val
    return None


def _normalize_secret_lookup_key(key: str, *, bundle_id: str | None = None) -> str | None:
    raw = str(key or "").strip()
    if not raw:
        return raw
    if raw.startswith("a:") or raw.startswith("assembly:"):
        tail = raw.split(":", 1)[1].strip().strip(".")
        return f"platform.{tail}" if tail else raw
    if raw.startswith("b:") or raw.startswith("bundles:"):
        tail = raw.split(":", 1)[1].strip().strip(".")
        if not tail:
            return raw
        resolved_bundle_id = str(bundle_id or "").strip() or _resolve_current_bundle_id()
        if not resolved_bundle_id:
            _SECRET_LOG.warning("Bundle-scoped secret %s requested without bundle context", raw)
            return None
        return f"bundles.{resolved_bundle_id}.secrets.{tail}"
    if raw.startswith(("platform.", "bundles.", "users.")):
        return raw
    _SECRET_LOG.warning(
        "Unqualified secret key %s rejected; use platform.*, b:*, or u:*",
        raw,
    )
    return None


async def get_secret(
    key: str,
    default: str | None = None,
    *,
    user_id: str | None = None,
    bundle_id: str | None = None,
) -> str | None:
    raw_key = str(key or "").strip()
    if raw_key.startswith("u:") or raw_key.startswith("user:"):
        tail = raw_key.split(":", 1)[1].strip().strip(".")
        if not tail:
            return default
        resolved_user_id, resolved_bundle_id = _resolve_current_user_bundle_scope(
            user_id=user_id,
            bundle_id=bundle_id,
        )
        if not resolved_user_id:
            return default
        value = await _get_user_secret_cached(
            get_settings(),
            user_id=resolved_user_id,
            bundle_id=resolved_bundle_id,
            key=tail,
        )
        return value or default

    normalized_key = _normalize_secret_lookup_key(key, bundle_id=bundle_id)
    if normalized_key is None:
        return default
    settings = get_settings()
    for candidate in _secret_candidates(normalized_key):
        env_val = os.getenv(candidate)
        if env_val:
            return env_val
        if hasattr(settings, candidate):
            value = getattr(settings, candidate)
            if value:
                return value
        if candidate in _LEGACY_SECRET_TO_CANON:
            continue
        provider_key = _provider_secret_key(candidate)
        value = await _get_provider_secret_cached(settings, provider_key)
        if value:
            return value
    return default


def get_plain(key: str, default: Any = None) -> Any:
    return get_settings().plain(key, default=default)


def read_plain(key: str, default: Any = None) -> Any:
    return get_plain(key, default=default)


def _plain_or_settings(plain_key: str, settings_attr: str, default=None):
    value = read_plain(plain_key, default=None)
    if value is not None:
        return value
    return getattr(get_settings(), settings_attr, default)


def _resolve_current_user_bundle_scope(
    *,
    user_id: str | None = None,
    bundle_id: str | None = None,
) -> tuple[str | None, str | None]:
    resolved_user_id = str(user_id or "").strip() or None
    resolved_bundle_id = str(bundle_id or "").strip() or None
    from kdcube_ai_app.apps.chat.sdk.runtime.comm_ctx import get_current_request_context

    ctx = get_current_request_context()
    if ctx is not None:
        if resolved_user_id is None:
            resolved_user_id = str(getattr(getattr(ctx, "user", None), "user_id", None) or "").strip() or None
        if resolved_bundle_id is None:
            resolved_bundle_id = str(getattr(getattr(ctx, "routing", None), "bundle_id", None) or "").strip() or None
    if resolved_bundle_id is None:
        resolved_bundle_id = _resolve_current_bundle_id()
    return resolved_user_id, resolved_bundle_id


def _resolve_current_bundle_scope(
    *,
    bundle_id: str | None = None,
    tenant: str | None = None,
    project: str | None = None,
) -> tuple[str | None, str | None, str | None]:
    resolved_bundle_id = str(bundle_id or "").strip() or None
    resolved_tenant = str(tenant or "").strip() or None
    resolved_project = str(project or "").strip() or None

    from kdcube_ai_app.apps.chat.sdk.runtime.comm_ctx import get_current_request_context

    ctx = get_current_request_context()
    if ctx is not None:
        actor = getattr(ctx, "actor", None)
        if resolved_tenant is None:
            resolved_tenant = str(getattr(actor, "tenant_id", None) or "").strip() or None
        if resolved_project is None:
            resolved_project = str(getattr(actor, "project_id", None) or "").strip() or None
        if resolved_bundle_id is None:
            resolved_bundle_id = str(getattr(getattr(ctx, "routing", None), "bundle_id", None) or "").strip() or None

    if resolved_bundle_id is None:
        resolved_bundle_id = _resolve_current_bundle_id()

    settings = get_settings()
    if resolved_tenant is None:
        resolved_tenant = str(getattr(settings, "TENANT", None) or "").strip() or None
    if resolved_project is None:
        resolved_project = str(getattr(settings, "PROJECT", None) or "").strip() or None

    return resolved_bundle_id, resolved_tenant, resolved_project


def _set_nested_value(root: dict[str, Any], path: str, value: Any) -> None:
    parts = [part.strip() for part in str(path or "").split(".") if part.strip()]
    if not parts:
        raise ValueError("Bundle prop key path is empty")
    cursor = root
    for part in parts[:-1]:
        existing = cursor.get(part)
        if not isinstance(existing, dict):
            existing = {}
            cursor[part] = existing
        cursor = existing
    cursor[parts[-1]] = value


_PUBLISH_FAILURE_LOGGED = False


def _user_provider_key(user_id: str, bundle_id: str | None, key: str) -> str:
    tail = str(key or "").strip().strip(".")
    return (f"users.{user_id}.bundles.{bundle_id}.secrets.{tail}" if bundle_id
            else f"users.{user_id}.secrets.{tail}")


async def _publish_secret_write(
    *,
    scope: str,
    mode: str,
    bundle_id: str | None,
    key: str,
    user_id: str | None = None,
) -> None:
    """Tell every process that this secret changed, on the existing bundles.secrets.update channel.

    Operator (2026-10-09): the per-process secret cache must not stay stale on a cloud deployment, and "in
    proc we have the config changes listener". The SDK write helpers now publish the same event the admin
    REST paths do (infra.secrets.projections.publish_bundle_secret_update: identifiers only, never a value),
    so each process's config listener clears exactly that key (a bundle-less user key goes out with an empty
    bundle_id). The write already succeeded: a Redis or publish failure never fails it and is logged once,
    without values.
    """
    global _PUBLISH_FAILURE_LOGGED
    try:
        from kdcube_ai_app.infra.redis.client import get_async_redis_client
        from kdcube_ai_app.infra.secrets.projections import (
            invalidate_bundle_secret_inventory,
            publish_bundle_secret_update,
        )

        _bundle_id, tenant, project = _resolve_current_bundle_scope(bundle_id=bundle_id)
        if not tenant or not project:
            return
        redis = get_async_redis_client(get_settings().REDIS_URL)
        if bundle_id:  # the inventory projection is per bundle
            await invalidate_bundle_secret_inventory(
                redis, tenant=tenant, project=project, bundle_id=bundle_id, user_id=user_id or None,
            )
        await publish_bundle_secret_update(
            redis,
            tenant=tenant,
            project=project,
            bundle_id=bundle_id or "",
            scope=scope,
            mode=mode,
            keys={key},
            actor="sdk",
            user_id=user_id or None,
        )
    except Exception:
        if not _PUBLISH_FAILURE_LOGGED:
            _PUBLISH_FAILURE_LOGGED = True
            _SECRET_LOG.warning(
                "Secret change saved but not broadcast; other processes see it within the cache TTL "
                "scope=%s bundle=%s", scope, bundle_id,
            )


async def set_user_secret(
    key: str,
    value: str,
    *,
    bundle_id: str | None = None,
    user_id: str | None = None,
) -> None:
    resolved_user_id, resolved_bundle_id = _resolve_current_user_bundle_scope(
        user_id=user_id,
        bundle_id=bundle_id,
    )
    if not resolved_user_id:
        raise RuntimeError("Current user id is unavailable for user-scoped secret write")
    await get_secrets_manager(get_settings()).set_user_secret(
        user_id=resolved_user_id,
        bundle_id=resolved_bundle_id,
        key=key,
        value=value,
    )
    clear_secret_cache(user_id=resolved_user_id, bundle_id=resolved_bundle_id, key=key)
    await _publish_secret_write(
        scope="user", mode="set", bundle_id=resolved_bundle_id, user_id=resolved_user_id,
        key=_user_provider_key(resolved_user_id, resolved_bundle_id, key),
    )


async def set_bundle_secret(
    key: str,
    value: str,
    *,
    bundle_id: str | None = None,
) -> None:
    resolved_bundle_id, _tenant, _project = _resolve_current_bundle_scope(bundle_id=bundle_id)
    if not resolved_bundle_id:
        raise RuntimeError("Current bundle id is unavailable for bundle-scoped secret write")
    tail = str(key or "").strip().strip(".")
    if not tail:
        raise ValueError("Bundle secret key path is empty")
    secret_key = f"bundles.{resolved_bundle_id}.secrets.{tail}"
    await get_secrets_manager(get_settings()).set_secret(secret_key, value)
    clear_secret_cache(bundle_id=resolved_bundle_id, key=secret_key)
    await _publish_secret_write(scope="bundle", mode="set", bundle_id=resolved_bundle_id, key=secret_key)


async def delete_user_secret(
    key: str,
    *,
    bundle_id: str | None = None,
    user_id: str | None = None,
) -> None:
    resolved_user_id, resolved_bundle_id = _resolve_current_user_bundle_scope(
        user_id=user_id,
        bundle_id=bundle_id,
    )
    if not resolved_user_id:
        raise RuntimeError("Current user id is unavailable for user-scoped secret delete")
    await get_secrets_manager(get_settings()).delete_user_secret(
        user_id=resolved_user_id,
        bundle_id=resolved_bundle_id,
        key=key,
    )
    clear_secret_cache(user_id=resolved_user_id, bundle_id=resolved_bundle_id, key=key)
    await _publish_secret_write(
        scope="user", mode="clear", bundle_id=resolved_bundle_id, user_id=resolved_user_id,
        key=_user_provider_key(resolved_user_id, resolved_bundle_id, key),
    )


async def get_user_prop(
    key: str,
    *,
    bundle_id: str | None = None,
    user_id: str | None = None,
    default: Any = None,
) -> Any:
    resolved_user_id, resolved_bundle_id = _resolve_current_user_bundle_scope(
        user_id=user_id,
        bundle_id=bundle_id,
    )
    if not resolved_user_id or not resolved_bundle_id:
        return default
    try:
        value = await get_props_manager().get_user_prop(
            user_id=resolved_user_id,
            bundle_id=resolved_bundle_id,
            key=key,
        )
    except Exception:
        value = None
    return default if value is None else value


async def get_user_props(
    *,
    bundle_id: str | None = None,
    user_id: str | None = None,
) -> dict[str, Any]:
    resolved_user_id, resolved_bundle_id = _resolve_current_user_bundle_scope(
        user_id=user_id,
        bundle_id=bundle_id,
    )
    if not resolved_user_id or not resolved_bundle_id:
        return {}
    try:
        return await get_props_manager().list_user_props(
            user_id=resolved_user_id,
            bundle_id=resolved_bundle_id,
        )
    except Exception:
        return {}


async def set_user_prop(
    key: str,
    value: Any,
    *,
    bundle_id: str | None = None,
    user_id: str | None = None,
) -> None:
    resolved_user_id, resolved_bundle_id = _resolve_current_user_bundle_scope(
        user_id=user_id,
        bundle_id=bundle_id,
    )
    if not resolved_user_id:
        raise RuntimeError("Current user id is unavailable for user-scoped prop write")
    if not resolved_bundle_id:
        raise RuntimeError("Current bundle id is unavailable for user-scoped prop write")
    await get_props_manager().set_user_prop(
        user_id=resolved_user_id,
        bundle_id=resolved_bundle_id,
        key=key,
        value=value,
    )


async def set_bundle_prop(
    key: str,
    value: Any,
    *,
    bundle_id: str | None = None,
    tenant: str | None = None,
    project: str | None = None,
) -> None:
    tail = str(key or "").strip().strip(".")
    if not tail:
        raise ValueError("Bundle prop key path is empty")
    patch: dict[str, Any] = {}
    _set_nested_value(patch, tail, value)
    await set_bundle_props(
        patch,
        bundle_id=bundle_id,
        tenant=tenant,
        project=project,
    )


async def set_bundle_props(
    patch: dict[str, Any],
    *,
    bundle_id: str | None = None,
    tenant: str | None = None,
    project: str | None = None,
    replace: bool = False,
) -> None:
    resolved_bundle_id, resolved_tenant, resolved_project = _resolve_current_bundle_scope(
        bundle_id=bundle_id,
        tenant=tenant,
        project=project,
    )
    if not resolved_bundle_id:
        raise RuntimeError("Current bundle id is unavailable for bundle-scoped prop write")
    if not resolved_tenant:
        raise RuntimeError("Current tenant is unavailable for bundle-scoped prop write")
    if not resolved_project:
        raise RuntimeError("Current project is unavailable for bundle-scoped prop write")

    from kdcube_ai_app.infra.redis.client import get_async_redis_client
    from kdcube_ai_app.infra.plugin.bundle_store import (
        patch_bundle_props as _store_patch_bundle_props,
        put_bundle_props as _store_put_bundle_props,
    )

    if not isinstance(patch, dict):
        raise TypeError("Bundle props patch must be a dict")

    redis = get_async_redis_client(get_settings().REDIS_URL)
    if replace:
        props = dict(patch or {})
        await _store_put_bundle_props(
            redis,
            tenant=resolved_tenant,
            project=resolved_project,
            bundle_id=resolved_bundle_id,
            props=props,
        )
    else:
        await _store_patch_bundle_props(
            redis,
            tenant=resolved_tenant,
            project=resolved_project,
            bundle_id=resolved_bundle_id,
            props_patch=dict(patch or {}),
        )


async def delete_user_prop(
    key: str,
    *,
    bundle_id: str | None = None,
    user_id: str | None = None,
) -> None:
    resolved_user_id, resolved_bundle_id = _resolve_current_user_bundle_scope(
        user_id=user_id,
        bundle_id=bundle_id,
    )
    if not resolved_user_id:
        raise RuntimeError("Current user id is unavailable for user-scoped prop delete")
    if not resolved_bundle_id:
        raise RuntimeError("Current bundle id is unavailable for user-scoped prop delete")
    await get_props_manager().delete_user_prop(
        user_id=resolved_user_id,
        bundle_id=resolved_bundle_id,
        key=key,
    )



# The platform keys the startup status names, with the environment variable and
# settings attribute each may also come from. KDCube is configured by descriptors,
# so in a deployment these are normally empty and the selected provider holds the key.
_STATUS_SECRETS: tuple[tuple[str, str, str], ...] = (
    ("platform.services.openai.api_key", "OPENAI_API_KEY", "OPENAI_API_KEY"),
    ("platform.services.anthropic.api_key", "ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY"),
    ("platform.services.google.api_key", "GEMINI_API_KEY", "GOOGLE_API_KEY"),
    ("platform.services.brave.api_key", "BRAVE_API_KEY", "BRAVE_API_KEY"),
    ("platform.services.git.http_token", "GIT_HTTP_TOKEN", "GIT_HTTP_TOKEN"),
    ("platform.services.git.http_user", "GIT_HTTP_USER", "GIT_HTTP_USER"),
    ("platform.services.openrouter.api_key", "OPENROUTER_API_KEY", "OPENROUTER_API_KEY"),
)
_STATUS_PROVIDER_TIMEOUT_SECONDS = 5.0


def log_secret_statuses(force: bool = False) -> None:
    """Log which platform keys the environment or settings supply.

    This synchronous check cannot read the selected secrets provider, so a key it
    does not find is reported as left to the provider, never as "not set". The
    services call :func:`log_secret_statuses_async` at startup, which reads the
    provider too.
    """
    if force:
        _SECRET_LOGGED.clear()
    settings = get_settings()
    for key, env_name, attr in _STATUS_SECRETS:
        if key in _SECRET_LOGGED:
            continue
        if os.getenv(env_name):
            _log_secret_status(key, "present", "env")
        elif getattr(settings, attr, None):
            _log_secret_status(key, "present", "settings")
        else:
            _SECRET_LOG.info("Secret %s: not in the environment or settings; the secrets provider is read on use", key)


async def log_secret_statuses_async(force: bool = False) -> dict[str, str]:
    """Log each platform key's presence from the environment, settings, then the selected provider.

    Only presence is read and logged, never a value. The provider reads run
    together under one deadline, so a hung provider delays startup by at most
    that deadline. A provider that fails or does not answer in time is reported
    as unreadable, not as a missing key. Returns ``{key: source}`` where source is
    ``env``, ``settings``, ``provider``, ``absent`` or ``unreadable``.
    """
    import asyncio

    if force:
        _SECRET_LOGGED.clear()
    settings = get_settings()
    statuses: dict[str, str] = {}
    pending: list[str] = []
    for key, env_name, attr in _STATUS_SECRETS:
        if os.getenv(env_name):
            statuses[key] = "env"
        elif getattr(settings, attr, None):
            statuses[key] = "settings"
        else:
            pending.append(key)
    errors: dict[str, str] = {}
    if pending:
        try:
            manager = get_secrets_manager(settings)
            answers = await asyncio.wait_for(
                asyncio.gather(*(manager.get_secret(_provider_secret_key(key)) for key in pending),
                               return_exceptions=True),
                timeout=_STATUS_PROVIDER_TIMEOUT_SECONDS,
            )
        except Exception as exc:  # noqa: BLE001 - a status line must never stop startup
            answers = [exc] * len(pending)
        for key, answer in zip(pending, answers):
            if isinstance(answer, BaseException):
                statuses[key] = "unreadable"
                errors[key] = type(answer).__name__
            else:
                statuses[key] = "provider" if answer else "absent"
    for key, _env, _attr in _STATUS_SECRETS:
        status = statuses[key]
        if status == "unreadable":
            if key not in _SECRET_LOGGED:
                _SECRET_LOGGED.add(key)
                _SECRET_LOG.warning("Secret %s could not be read from the secrets provider (%s)", key, errors[key])
        elif status == "absent":
            _log_secret_status(key, None, None)
        else:
            _log_secret_status(key, "present", status)
    return statuses

class CorsConfig(BaseModel):
    allow_origins: list[str] = Field(default_factory=lambda: ["*"])
    allow_origin_regex: str | None = None
    allow_methods: list[str] = Field(default_factory=lambda: ["*"])
    allow_headers: list[str] = Field(default_factory=lambda: ["*"])
    allow_credentials: bool = True

    @field_validator("allow_origins", "allow_methods", "allow_headers", mode="before")
    @classmethod
    def _coerce_list(cls, v):
        if v is None:
            return ["*"]
        if isinstance(v, str):
            if v.strip() == "*":
                return ["*"]
            return [s.strip() for s in v.split(",") if s.strip()]
        if isinstance(v, list):
            return v
        return [str(v)]


class Settings(PLATFORM_CONFIG):
    # API
    PORT: int = 8011
    CHAT_APP_PORT: int = Field(default=8010)
    CHAT_PROCESSOR_PORT: int = Field(default=8020)
    METRICS_PORT: int = Field(default=8090)
    CORS_CONFIG: str | None = None
    CORS_CONFIG_OBJ: CorsConfig | None = None

    OPENAI_API_KEY: str | None = None
    ANTHROPIC_API_KEY: str | None = None
    GOOGLE_API_KEY: str | None = Field(default=None, alias="GEMINI_API_KEY")
    BRAVE_API_KEY: str | None = None
    GIT_HTTP_TOKEN: str | None = None
    GIT_HTTP_USER: str | None = None
    OPENROUTER_API_KEY: str | None = None
    OPENROUTER_BASE_URL: str | None = None
    CLAUDE_CODE_KEY: str | None = None
    SECRETS_PROVIDER: str | None = None
    SECRETS_SERVICE_BACKEND: str | None = None
    SECRETS_RUNTIME_ROOT: str | None = None
    SECRETS_RUNTIME_NAMESPACES: tuple[str, ...] = ()
    SECRETS_URL: str | None = None
    SECRETS_TOKEN: str | None = None
    SECRETS_ADMIN_TOKEN: str | None = None
    SECRETS_AWS_SM_PREFIX: str | None = None
    SECRETS_SM_PREFIX: str | None = None
    GLOBAL_SECRETS_YAML: str | None = None
    BUNDLE_SECRETS_YAML: str | None = None
    LINK_PREVIEW_ENABLED: bool = Field(default=True)

    # Nested config objects — populated in model_post_init.
    # Primary access: get_settings().PLATFORM.<sub>.<attr>
    #                 get_settings().AUTH.<attr>
    #                 get_settings().SERVICES.<attr>
    PLATFORM: Any = None
    AUTH: Any = None
    SERVICES: Any = None
    RUNTIME_CONFIG: Any = None

    # Postgres
    PGHOST: str = Field(default="localhost", alias="POSTGRES_HOST")
    PGPORT: int = Field(default=5434, alias="POSTGRES_PORT")
    PGDATABASE: str = Field(default="postgres", alias="POSTGRES_DATABASE")
    PGUSER: str = Field(default="postgres", alias="POSTGRES_USER")
    PGPASSWORD: str = Field(default="postgres", alias="POSTGRES_PASSWORD")
    PGSSL: bool = Field(default=False, alias="POSTGRES_SSL")
    PGSSL_MODE: str | None = Field(default=None, alias="POSTGRES_SSL_MODE")
    PGSSL_ROOT_CERT: str | None = Field(default=None, alias="POSTGRES_SSL_ROOT_CERT")

    # Neo4j
    NEO4J_URI: str = Field(default="bolt://neo4j:7687", alias="APP_NEO4J_URI")
    NEO4J_USER: str = Field(default="neo4j", alias="APP_NEO4J_USERNAME")
    NEO4J_PASSWORD: str = Field(default="neo4j", alias="APP_NEO4J_PASSWORD")
    APP_GRAPH_ENABLED: bool = Field(default=False, alias="APP_GRAPH_ENABLED")

    # S3
    AWS_REGION: str = "us-east-1"
    AWS_S3_BUCKET: str = "your-conv-bucket"
    AWS_PROFILE: str | None = None
    AWS_SHARED_CREDENTIALS_FILE: str | None = None
    AWS_CONFIG_FILE: str | None = None

    # Redis
    REDIS_URL: str = Field(default="redis://localhost:6379/0")
    REDIS_HOST: str = Field(default="localhost")
    REDIS_PORT: int = Field(default=6379)
    REDIS_PASSWORD: str | None = Field(default=None)
    REDIS_DB: int = Field(default=0)
    REDIS_TOPOLOGY: str = Field(default="standalone")

    STORAGE_PATH: str | None = Field(default=None, alias="KDCUBE_STORAGE_PATH")
    BUNDLE_STORAGE_URL: str | None = Field(default=None, alias="CB_BUNDLE_STORAGE_URL")
    HOST_KDCUBE_STORAGE_PATH: str | None = None
    HOST_BUNDLES_PATH: str | None = None
    HOST_MANAGED_BUNDLES_PATH: str | None = None
    HOST_BUNDLE_STORAGE_PATH: str | None = None
    HOST_EXEC_WORKSPACE_PATH: str | None = None
    HOST_REACT_DEBUG_PATH: str | None = None
    PLATFORM_DESCRIPTORS_DIR: str | None = None
    REACT_WORKSPACE_IMPLEMENTATION: str = Field(default="custom")
    REACT_WORKSPACE_GIT_REPO: str | None = None
    AI_REACT_AGENT_VERSION: str = Field(default="v2")
    AI_REACT_AGENT_MULTI_ACTION: str = Field(default="off")
    AI_REACT_MAX_ITERATIONS: int = Field(default=15)
    AI_REACT_CONTEXT_MAX_TOKENS: int | None = Field(default=80000)
    AI_REACT_READ_VISIBLE_MAX_TEXT_SYMBOLS: int = Field(default=48000)
    AI_REACT_READ_VISIBLE_MAX_TOKENS: int = Field(default=12000)
    AI_REACT_READ_VISIBLE_MAX_BYTES: int = Field(default=10 * 1024 * 1024)
    AI_REACT_READ_VISIBLE_CONTEXT_FRACTION: float = Field(default=0.15)
    AI_REACT_LINE_NUMBERS_MODE: str = Field(default=LINE_NUMBERS_LINES)
    AI_REACT_KNOWLEDGE_READ_VISIBLE_MAX_TEXT_SYMBOLS: int | None = Field(default=None)
    AI_REACT_KNOWLEDGE_READ_VISIBLE_MAX_TOKENS: int | None = Field(default=None)
    AI_REACT_KNOWLEDGE_READ_VISIBLE_MAX_BYTES: int | None = Field(default=None)
    AI_REACT_EXEC_TEXT_PREVIEW_MAX_SYMBOLS: int = Field(default=8000)
    AI_REACT_TOOL_RESULT_PREVIEW_MAX_TEXT_SYMBOLS: int = Field(default=12000)
    AI_REACT_CACHE_KEEP_RECENT_TURNS: int = Field(default=6)
    AI_REACT_CACHE_KEEP_RECENT_INTACT_TURNS: int = Field(default=1)
    AI_REACT_WORKING_SUMMARY_ENABLED: bool = Field(default=True)
    AI_REACT_PRUNED_TURN_SUMMARY_MODE: str = Field(default="working_summary")
    AI_REACT_RENDER_THINKING: bool = Field(default=True)
    AI_REACT_EVENT_SOURCE_PIPELINE_ENABLED: bool = Field(default=False)
    AI_REACT_DEBUG_TIMELINE: bool | None = Field(default=None)
    CLAUDE_CODE_SESSION_STORE_IMPLEMENTATION: str = Field(default="local")
    CLAUDE_CODE_SESSION_GIT_REPO: str | None = None

    TENANT: str = Field(default="home", alias="TENANT_ID")
    PROJECT: str = Field(default="default-project", alias="PROJECT_ID")
    INSTANCE_ID: str = Field(default="home-instance-1", alias="INSTANCE_ID")
    AUTH_PROVIDER: str | None = Field(default=None, alias="AUTH_PROVIDER")

    DEFAULT_MODEL_LLM_ID: str | None = Field(default="claude-3-7-sonnet-20250219", alias="DEFAULT_LLM_MODEL_ID")
    DEFAULT_EMBEDDER: str | None = "openai-text-embedding-3-small"

    # OPEX aggregation scheduler
    OPEX_AGG_CRON: str = Field(default="0 3 * * *")
    # Intra-day refresh: re-aggregates TODAY so spend reports read aggregates
    # only (no per-request raw scans for the current day). "off" disables.
    OPEX_TODAY_REFRESH_CRON: str = Field(default="7 * * * *")

    # Conversation store retention: rows of conv_messages older than
    # this many days move to the cold tier; assembly routines.conversation_store.hot_days.
    CONVERSATION_HOT_DAYS: int = Field(default=14)
    # On by default: the daily archive moves rows past the hot window to the
    # cold tier; assembly routines.conversation_store.archive_enabled: false turns it off.
    CONVERSATION_ARCHIVE_ENABLED: bool = Field(default=True)

    # Subscription rollover scheduler
    SUBSCRIPTION_ROLLOVER_ENABLED: bool = Field(default=True)
    SUBSCRIPTION_ROLLOVER_CRON: str = Field(default="15 * * * *")
    SUBSCRIPTION_ROLLOVER_LOCK_TTL_SECONDS: int = Field(default=900)
    SUBSCRIPTION_ROLLOVER_SWEEP_LIMIT: int = Field(default=500)

    # Stripe reconcile scheduler
    STRIPE_RECONCILE_ENABLED: bool = Field(default=True)
    STRIPE_RECONCILE_CRON: str = Field(default="45 * * * *")
    STRIPE_RECONCILE_LOCK_TTL_SECONDS: int = Field(default=900)

    # Bundle lifecycle settings — primary access via get_settings().PLATFORM.APPLICATIONS.*
    # Flat fields below are kept for backward-compat env-var reads on cloud deployments
    # where PLATFORM is not yet initialised (e.g. early startup checks).
    BUNDLE_CLEANUP_ENABLED: bool = Field(default=True)
    BUNDLE_CLEANUP_INTERVAL_SECONDS: int = Field(default=3600)
    BUNDLE_CLEANUP_LOCK_TTL_SECONDS: int = Field(default=900)
    BUNDLE_REF_TTL_SECONDS: int = Field(default=3600)
    BUNDLES_DESCRIPTOR_PROVIDER: str | None = None
    BUNDLES_PRELOAD_LOCK_TTL_SECONDS: int = Field(default=900)
    BUNDLES_PRELOAD_BUNDLE_LOCK_TTL_SECONDS: int = Field(default=300)
    BUNDLES_INCLUDE_EXAMPLES: bool = Field(default=True)
    BUNDLES_FORCE_ENV_ON_STARTUP: bool = Field(default=False)
    BUNDLES_FORCE_ENV_LOCK_TTL_SECONDS: int = Field(default=60)
    BUNDLES_PRELOAD_ON_START: bool = Field(default=False)
    BUNDLE_SCHEDULER_RECONCILE_INTERVAL_SECONDS: int = Field(default=60)

    # Email notifications (admin alerts for Stripe events)
    EMAIL_ENABLED: bool = Field(default=True)
    EMAIL_HOST: str | None = None
    EMAIL_PORT: int = Field(default=587)
    EMAIL_USER: str | None = None
    EMAIL_FROM: str | None = None
    EMAIL_TO: str = Field(default="ops@example.com")
    EMAIL_USE_TLS: bool = Field(default=True)

    # Solution workspace retention — set True to keep workdir/outdir after turn completes (debug).
    SOLUTION_RETAIN_TURN_WORKSPACE: bool = Field(default=False)

    def _resolve_sensitive_str(
        self,
        env_name: str,
        *,
        plain_path: str | None = None,
        secret_path: str | None = None,
        default: str | None = None,
    ) -> str | None:
        env_val = self._env_str(env_name)
        if env_val is not None:
            return env_val
        secret_lookup_path = secret_path or plain_path
        if secret_lookup_path:
            raw = _load_global_secret_plain(secret_lookup_path)
            if raw is not None:
                raw_str = str(raw).strip()
                if raw_str:
                    return raw_str
        if plain_path:
            raw = _load_assembly_plain(plain_path)
            if raw is not None:
                raw_str = str(raw).strip()
                if raw_str:
                    return raw_str
        return default

    def _resolve_auth_provider_from_assembly(self) -> str | None:
        auth_idp = (self._assembly_str("auth.idp") or "").strip().lower()
        if auth_idp in {"session", "bundle-session"}:
            raise ValueError(f"auth.idp `{auth_idp}` was removed; use `bundle`")
        if auth_idp in {"simple", "cognito", "multi-cognito", "cognito-multi", "bundle"}:
            if auth_idp == "cognito-multi":
                return "multi-cognito"
            return auth_idp

        auth_mode = (self._assembly_str("auth.type") or "").strip().lower()
        if auth_mode in {"session", "bundle-session"}:
            raise ValueError(f"auth.type `{auth_mode}` was removed; use `bundle`")
        if auth_mode == "simple":
            return "simple"
        if auth_mode in {"multi-cognito", "cognito-multi"}:
            return "multi-cognito"
        if auth_mode in {"cognito", "delegated"}:
            return "cognito"
        if auth_mode == "bundle":
            return "bundle"
        return None

    def _connection_hub_auth_ref(self) -> dict[str, Any]:
        raw = _load_assembly_plain("auth.connection_hub")
        if not isinstance(raw, dict):
            raw = _load_assembly_plain("auth.connectionHub")
        return dict(raw) if isinstance(raw, dict) else {}

    def _connection_hub_platform_provider_config(self) -> dict[str, Any]:
        ref = self._connection_hub_auth_ref()
        bundle_id = str(ref.get("bundle_id") or ref.get("bundleId") or "connection-hub@1-0").strip()
        authority_id = str(
            ref.get("authority_id")
            or ref.get("authorityId")
            or DEFAULT_PLATFORM_AUTHORITY_ID
        ).strip()
        provider_id = str(
            ref.get("provider_id")
            or ref.get("providerId")
            or DEFAULT_PLATFORM_PROVIDER_ID
        ).strip()
        provider_type = str(ref.get("provider_type") or ref.get("providerType") or "").strip()
        registry = authority_registry_config(
            {"authority_registry": _load_bundles_plain(f"{bundle_id}.authority_registry")}
        )
        if not registry:
            return {}
        resolved = resolve_platform_authority_provider(
            registry,
            authority_id=authority_id,
            provider_id=provider_id,
            provider_type=provider_type,
        )
        normalized = platform_authority_auth_config(resolved)
        provider = resolved.get("provider") if isinstance(resolved, dict) else None
        provider = dict(provider) if isinstance(provider, dict) else {}
        input_config = provider.get("input")
        input_config = dict(input_config) if isinstance(input_config, dict) else {}
        authenticator_ref = input_config.get("authenticator_ref")
        authenticator_ref = (
            dict(authenticator_ref) if isinstance(authenticator_ref, dict) else {}
        )
        login_authenticator = {}
        if authenticator_ref:
            authenticator_bundle_id = str(
                authenticator_ref.get("bundle_id") or bundle_id
            ).strip()
            authenticator_registry = registry
            if authenticator_bundle_id != bundle_id:
                authenticator_registry = authority_registry_config(
                    {
                        "authority_registry": _load_bundles_plain(
                            f"{authenticator_bundle_id}.authority_registry"
                        )
                    }
                )
            login_authenticator = resolve_authority_provider_instance(
                authenticator_registry,
                authority_id=str(
                    authenticator_ref.get("authority_id") or ""
                ).strip(),
                provider_id=str(
                    authenticator_ref.get("provider_id")
                    or authenticator_ref.get("authenticator_id")
                    or ""
                ).strip(),
            )
            if not login_authenticator.get("ok"):
                login_authenticator = {}
        return {
            **normalized,
            "bundle_id": bundle_id,
            "authority_id": str(resolved.get("authority_id") or "").strip(),
            "provider_id": str(resolved.get("provider_id") or "").strip(),
            "provider_type": str(resolved.get("provider_type") or "").strip(),
            "login_authenticator": login_authenticator,
        }

    def connection_hub_platform_auth_config(self) -> dict[str, Any]:
        """Return normalized platform auth config from the Connection Hub registry."""

        return self._connection_hub_platform_provider_config()

    def _connection_hub_auth_int(self, value: Any) -> int | None:
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def _resolve_cognito_trusted_providers(
        self,
        *,
        primary_region: str | None,
        primary_pool_id: str | None,
        primary_client_id: str | None,
        registry_providers: list[dict[str, Any]] | None = None,
    ) -> list[CognitoTrustedProviderConfig]:
        import json

        raw_providers: Any = None
        for env_name in ("AUTH_COGNITO_PROVIDERS_JSON", "COGNITO_TRUSTED_PROVIDERS_JSON"):
            env_val = self._env_str(env_name)
            if env_val:
                try:
                    raw_providers = json.loads(env_val)
                    break
                except Exception:
                    raw_providers = None
        if raw_providers is None and registry_providers:
            raw_providers = registry_providers
        if raw_providers is None:
            raw_providers = _load_assembly_plain("auth.providers")
        if raw_providers is None:
            raw_providers = _load_assembly_plain("auth.cognito.providers")

        providers: list[CognitoTrustedProviderConfig] = []

        def _add_provider(raw: Any, *, default_alias: str | None = None) -> None:
            if not isinstance(raw, dict):
                return
            kind = str(raw.get("kind") or "cognito").strip().lower()
            if kind not in {"cognito", "oidc-cognito"}:
                return
            data = {
                "alias": str(raw.get("alias") or raw.get("name") or default_alias or "").strip(),
                "kind": "cognito",
                "region": str(raw.get("region") or "").strip(),
                "user_pool_id": str(raw.get("user_pool_id") or raw.get("pool_id") or "").strip(),
                "app_client_id": str(raw.get("app_client_id") or raw.get("client_id") or "").strip(),
                "hosted_ui_domain": str(raw.get("hosted_ui_domain") or raw.get("hosted_ui") or "").strip() or None,
            }
            if not (data["alias"] and data["region"] and data["user_pool_id"] and data["app_client_id"]):
                return
            try:
                provider = CognitoTrustedProviderConfig(**data)
            except Exception:
                return
            providers.append(provider)

        if isinstance(raw_providers, dict):
            for alias, raw in raw_providers.items():
                _add_provider(raw, default_alias=str(alias))
        elif isinstance(raw_providers, list):
            for raw in raw_providers:
                _add_provider(raw)

        if primary_region and primary_pool_id and primary_client_id:
            primary = CognitoTrustedProviderConfig(
                alias="primary",
                kind="cognito",
                region=primary_region,
                user_pool_id=primary_pool_id,
                app_client_id=primary_client_id,
            )
            key = (primary.region, primary.user_pool_id, primary.app_client_id)
            if not any((p.region, p.user_pool_id, p.app_client_id) == key for p in providers):
                providers.insert(0, primary)

        deduped: list[CognitoTrustedProviderConfig] = []
        seen: set[tuple[str, str, str]] = set()
        for provider in providers:
            key = (provider.region, provider.user_pool_id, provider.app_client_id)
            if key in seen:
                continue
            seen.add(key)
            deduped.append(provider)
        return deduped

    def model_post_init(self, __context) -> None:
        descriptors_dir = str(getattr(self, "PLATFORM_DESCRIPTORS_DIR", None) or os.getenv("PLATFORM_DESCRIPTORS_DIR") or "").strip()
        descriptors_root = Path(descriptors_dir).expanduser() if descriptors_dir else None
        if descriptors_root is None:
            for env_name in (
                "ASSEMBLY_YAML_DESCRIPTOR_PATH",
                "BUNDLES_YAML_DESCRIPTOR_PATH",
                "GLOBAL_SECRETS_YAML",
                "BUNDLE_SECRETS_YAML",
            ):
                raw = str(os.getenv(env_name) or "").strip()
                if not raw:
                    continue
                if raw.startswith("file://"):
                    try:
                        from urllib.parse import unquote, urlparse

                        raw = unquote(urlparse(raw).path)
                    except Exception:
                        pass
                if raw.startswith("{") or raw.startswith("["):
                    continue
                candidate = Path(raw).expanduser()
                if candidate.name:
                    descriptors_root = candidate.parent
                    self.PLATFORM_DESCRIPTORS_DIR = str(descriptors_root)
                    break

        def _descriptor_file_uri(filename: str) -> str | None:
            if descriptors_root is None:
                return None
            return (descriptors_root / filename).resolve().as_uri()


        # 1. Override tenant/project from GATEWAY_CONFIG_JSON if present (backward compat).
        #    Track whether GATEWAY_CONFIG_JSON supplied them so assembly.yaml does not override.
        _gateway_json_set_tenant = False
        _gateway_json_set_project = False
        cfg_json = os.getenv("GATEWAY_CONFIG_JSON")
        if isinstance(cfg_json, str) and cfg_json.strip():
            try:
                import json
                cfg = json.loads(cfg_json)
                tenant = cfg.get("tenant_id") or cfg.get("tenant")
                project = cfg.get("project_id") or cfg.get("project")
                if tenant:
                    self.TENANT = tenant
                    _gateway_json_set_tenant = True
                if project:
                    self.PROJECT = project
                    _gateway_json_set_project = True
            except Exception:
                pass

        # 2. Parse CORS_CONFIG JSON (if provided); fall back to assembly cors.* section.
        if isinstance(self.CORS_CONFIG, str) and self.CORS_CONFIG.strip():
            try:
                import json
                self.CORS_CONFIG_OBJ = CorsConfig.model_validate(json.loads(self.CORS_CONFIG))
            except Exception:
                self.CORS_CONFIG_OBJ = None
        if self.CORS_CONFIG_OBJ is None:
            cors_data = _load_assembly_plain("cors")
            if cors_data and isinstance(cors_data, dict):
                try:
                    self.CORS_CONFIG_OBJ = CorsConfig.model_validate(cors_data)
                except Exception:
                    pass

        # 3. Read infra settings from assembly.yaml before building REDIS_URL,
        #    so the assembled values feed into the URL construction below.
        if not self._env_present("SECRETS_PROVIDER") and not self.SECRETS_PROVIDER:
            self.SECRETS_PROVIDER = self._assembly_str("secrets.provider")
        if (
            not self._env_present("SECRETS_SERVICE_BACKEND")
            and not self.SECRETS_SERVICE_BACKEND
        ):
            self.SECRETS_SERVICE_BACKEND = self._assembly_str(
                "secrets.service.backend"
            )
        if not self._env_present("SECRETS_URL") and not self.SECRETS_URL:
            self.SECRETS_URL = self._assembly_str("secrets.url")
        if (str(self.SECRETS_PROVIDER or "").strip().lower().replace("_", "-")
                in {"local", "service", "sidecar", "secrets-service"}
                and not str(self.SECRETS_URL or "").strip()):
            raise ValueError("secrets.url is required when secrets.provider is secrets-service")
        # Runtime custody roots and grants are operator descriptor policy;
        # ambient environment must not create or override that authority.
        self.SECRETS_RUNTIME_ROOT = self._assembly_str("secrets.runtime.root")
        # An absent section or omitted namespaces enroll the platform's own purposes; an explicit
        # list, [] included, is exact (the CLI projection's rule).
        from kdcube_ai_app.infra.secrets.runtime_contract import runtime_section_namespaces
        self.SECRETS_RUNTIME_NAMESPACES = runtime_section_namespaces(_load_assembly_plain("secrets.runtime"))
        if not self._env_present("SECRETS_TOKEN") and not self.SECRETS_TOKEN:
            self.SECRETS_TOKEN = self._assembly_str("secrets.token")
        if not self._env_present("SECRETS_ADMIN_TOKEN") and not self.SECRETS_ADMIN_TOKEN:
            self.SECRETS_ADMIN_TOKEN = self._assembly_str("secrets.admin_token")
        if not self._env_present("SECRETS_AWS_SM_PREFIX") and not self.SECRETS_AWS_SM_PREFIX:
            self.SECRETS_AWS_SM_PREFIX = self._assembly_str("secrets.aws_sm_prefix")
        if not self._env_present("SECRETS_SM_PREFIX") and not self.SECRETS_SM_PREFIX:
            self.SECRETS_SM_PREFIX = self._assembly_str("secrets.sm_prefix")
        if not self.SECRETS_AWS_SM_PREFIX and self.SECRETS_SM_PREFIX:
            self.SECRETS_AWS_SM_PREFIX = self.SECRETS_SM_PREFIX
        if not self.SECRETS_SM_PREFIX and self.SECRETS_AWS_SM_PREFIX:
            self.SECRETS_SM_PREFIX = self.SECRETS_AWS_SM_PREFIX

        if not self._env_present("GLOBAL_SECRETS_YAML") and not self.GLOBAL_SECRETS_YAML:
            self.GLOBAL_SECRETS_YAML = _descriptor_file_uri("secrets.yaml")
        if not self._env_present("BUNDLE_SECRETS_YAML") and not self.BUNDLE_SECRETS_YAML:
            self.BUNDLE_SECRETS_YAML = _descriptor_file_uri("bundles.secrets.yaml")

        if not self._env_present("POSTGRES_HOST"):
            val = self._assembly_str("infra.postgres.host")
            if val:
                self.PGHOST = val
        if not self._env_present("POSTGRES_PORT"):
            val = self._assembly_int("infra.postgres.port")
            if val is not None:
                self.PGPORT = val
        if not self._env_present("POSTGRES_USER"):
            val = self._assembly_str("infra.postgres.user")
            if val:
                self.PGUSER = val
        if not self._env_present("POSTGRES_PASSWORD"):
            pg_password = self._resolve_sensitive_str(
                "POSTGRES_PASSWORD",
                plain_path="infra.postgres.password",
                secret_path="platform.infra.postgres.password",
            )
            if pg_password is not None:
                self.PGPASSWORD = pg_password
        if not self._env_present("POSTGRES_DATABASE"):
            val = self._assembly_str("infra.postgres.database")
            if val:
                self.PGDATABASE = val
        if not self._env_present("POSTGRES_SSL"):
            val = self._assembly_bool("infra.postgres.postgres_ssl")
            if val is not None:
                self.PGSSL = val

        if not self._env_present("REDIS_HOST"):
            val = self._assembly_str("infra.redis.host")
            if val:
                self.REDIS_HOST = val
        if not self._env_present("REDIS_PORT"):
            val = self._assembly_int("infra.redis.port")
            if val is not None:
                self.REDIS_PORT = val
        if not self._env_present("REDIS_PASSWORD"):
            self.REDIS_PASSWORD = self._resolve_sensitive_str(
                "REDIS_PASSWORD",
                plain_path="infra.redis.password",
                secret_path="platform.infra.redis.password",
            )
        val = self._assembly_str("infra.redis.topology")
        if val:
            self.REDIS_TOPOLOGY = val

        # 4. Build REDIS_URL from components if not explicitly set in env.
        #    Must happen after infra reads so assembly.yaml host/port/password are reflected.
        if not os.getenv("REDIS_URL"):
            auth = f":{self.REDIS_PASSWORD}@" if self.REDIS_PASSWORD else ""
            self.REDIS_URL = f"redis://{auth}{self.REDIS_HOST}:{self.REDIS_PORT}/{self.REDIS_DB}"

        # 5. context: tenant/project from assembly.yaml when neither env var nor
        #    GATEWAY_CONFIG_JSON supplied them.
        if not self._env_present("TENANT_ID") and not _gateway_json_set_tenant:
            val = self._assembly_str("context.tenant")
            if val:
                self.TENANT = val
        if not self._env_present("PROJECT_ID") and not _gateway_json_set_project:
            val = self._assembly_str("context.project")
            if val:
                self.PROJECT = val

        platform_auth_cfg = self._connection_hub_platform_provider_config()

        # 6. auth provider
        if not self._env_present("AUTH_PROVIDER") and not self.AUTH_PROVIDER:
            self.AUTH_PROVIDER = (
                str(platform_auth_cfg.get("auth_provider") or "").strip()
                or self._resolve_auth_provider_from_assembly()
            )

        # 7. AWS settings
        if not self._env_present("AWS_REGION"):
            val = self._assembly_str("aws.aws_region")
            if val:
                self.AWS_REGION = val
        if not self._env_present("AWS_PROFILE") and not self.AWS_PROFILE:
            self.AWS_PROFILE = self._assembly_str("aws.aws_profile")

        # 8. Build PLATFORM nested config (per-service reads from assembly.yaml).
        component = (self.GATEWAY_COMPONENT or "").strip().lower()
        svc = f"platform.services.{component}"
        log_p = f"{svc}.log"
        svc_p = f"{svc}.service"
        av_p = f"{svc}.av"
        chat_attachment_scan = _load_assembly_plain(f"{av_p}.chat_attachment_scan")
        idp_p = f"{svc}.idp"
        mon_p = f"{svc}.monitoring"
        metrics_p = "platform.services.metrics"
        metrics_log_p = f"{metrics_p}.log"
        metrics_service_p = f"{metrics_p}.service"
        metrics_proxy_p = f"{metrics_p}.proxy"
        metrics_export_p = f"{metrics_p}.export"
        metrics_cloudwatch_p = f"{metrics_export_p}.cloudwatch"
        metrics_prometheus_p = f"{metrics_export_p}.prometheus"
        exec_p = f"{svc}.exec"
        bundles_p = f"{svc}.bundles"
        git_p = f"{bundles_p}.git"
        redis_pool_policy = {
            name.upper(): value
            for name in (
                "redis_pool_wait_timeout_sec", "redis_health_pool_wait_timeout_sec",
                "redis_health_pool_max_connections",
            )
            if (value := _load_assembly_plain(f"{svc_p}.{name}")) is not None
        }

        self.PLATFORM = PlatformConfig(
            LOG=LOGConfig(
                LOG_LEVEL=self._resolve_str("LOG_LEVEL", f"{log_p}.log_level", "INFO"),
                LOG_MAX_MB=self._resolve_int("LOG_MAX_MB", f"{log_p}.log_max_mb", 20),
                LOG_BACKUP_COUNT=self._resolve_int("LOG_BACKUP_COUNT", f"{log_p}.log_backup_count", 10),
                LOG_DIR=self._resolve_str("LOG_DIR", f"{log_p}.log_dir"),
                LOG_FILE_PREFIX=self._resolve_str("LOG_FILE_PREFIX", f"{log_p}.log_file_prefix"),
                LOG_FORMAT=self._resolve_str("LOG_FORMAT", f"{log_p}.log_format"),
                SLOW_REQUEST_SEC=_log_seconds(
                    _load_assembly_plain(f"{log_p}.slow_request_sec"), 1.0, "log.slow_request_sec"),
                LOOP_LAG_WARN_SEC=_log_seconds(
                    _load_assembly_plain(f"{log_p}.loop_lag_warn_sec"), 0.5, "log.loop_lag_warn_sec"),
            ),
            SERVICE=ServiceConfig(
                DATA_BUS_TIMING=DataBusTimingConfig.from_descriptor(f"{svc_p}.data_bus_timing"),
                DATA_BUS_TRANSIENT=DataBusTransientConfig.from_descriptor(f"{svc_p}.data_bus_transient"),
                DATA_BUS_PRESENCE=DataBusPresenceConfig.from_descriptor(f"{svc_p}.data_bus_presence"),
                SOCKETIO=SocketIOConfig.from_descriptor(f"{svc_p}.socketio"),
                DATA_BUS_EXACT_DELIVERY_ENABLED=self._resolve_bool(
                    "KDCUBE_DATA_BUS_EXACT_DELIVERY_ENABLED",
                    f"{svc_p}.data_bus_exact_delivery_enabled", False),
                DATA_BUS_MESSAGE_RETENTION_SECONDS=max(0, self._resolve_int(
                    "DATA_BUS_MESSAGE_RETENTION_SECONDS",
                    f"{svc_p}.data_bus_message_retention_seconds", 0)),
                DATA_BUS_ROOMS_ENABLED=_load_assembly_plain(f"{svc_p}.data_bus_rooms_enabled") is True,
                DATA_BUS_LINKS_ENABLED=_load_assembly_plain(f"{svc_p}.data_bus_links_enabled") is True,
                DATA_BUS_ACCESS_CHANGED_ENABLED=_load_assembly_plain(
                    f"{svc_p}.data_bus_access_changed_enabled") is True,
                DATA_BUS_ROOM_ALLOWED_ORIGINS=_room_origins(_load_assembly_plain(f"{svc_p}.data_bus_room_allowed_origins")),
                DATA_BUS_ROOM_TIMING_ENABLED=_load_assembly_plain(f"{svc_p}.data_bus_room_timing_enabled") is True,
                TRUSTED_PROXY_HOPS=_trusted_proxy_hops(_load_assembly_plain(f"{svc_p}.trusted_proxy_hops")),
                ANSWER_WHILE_LEAVING_SEC=_log_seconds(
                    _load_assembly_plain(f"{svc_p}.answer_while_leaving_sec"), DEFAULT_ANSWER_WHILE_LEAVING_SEC,
                    "service.answer_while_leaving_sec"),
                **redis_pool_policy,
                UVICORN_RELOAD=self._resolve_bool("UVICORN_RELOAD", f"{svc_p}.uvicorn_reload", False),
                HEARTBEAT_INTERVAL=self._resolve_int("HEARTBEAT_INTERVAL", f"{svc_p}.heartbeat_interval", 5),
                CB_RELAY_IDENTITY=self._resolve_str("CB_RELAY_IDENTITY", f"{svc_p}.cb_relay_identity"),
                GATEWAY_CONFIG_FORCE_ENV_ON_STARTUP=self._resolve_bool("GATEWAY_CONFIG_FORCE_ENV_ON_STARTUP", f"{svc_p}.gateway_config_force_env_on_startup", False),
                CHAT_SCHEDULER_BACKEND=self._resolve_str("CHAT_SCHEDULER_BACKEND", f"{svc_p}.chat_scheduler_backend", "legacy_lists"),
                CHAT_TASK_TIMEOUT_SEC=self._resolve_int("CHAT_TASK_TIMEOUT_SEC", f"{svc_p}.chat_task_timeout_sec", 600),
                CHAT_TASK_IDLE_TIMEOUT_SEC=self._resolve_int("CHAT_TASK_IDLE_TIMEOUT_SEC", f"{svc_p}.chat_task_idle_timeout_sec", 600),
                CHAT_TASK_MAX_WALL_TIME_SEC=self._resolve_int("CHAT_TASK_MAX_WALL_TIME_SEC", f"{svc_p}.chat_task_max_wall_time_sec", 2400),
                CHAT_TASK_WATCHDOG_POLL_INTERVAL_SEC=self._resolve_float("CHAT_TASK_WATCHDOG_POLL_INTERVAL_SEC", f"{svc_p}.chat_task_watchdog_poll_interval_sec", 1.0),
            ),
            HOSTED_SERVICES=HostedServicesConfig(
                AV=AVConfig(
                    APP_AV_SCAN=self._resolve_bool("APP_AV_SCAN", f"{av_p}.app_av_scan", True),
                    APP_AV_TIMEOUT_S=self._resolve_float("APP_AV_TIMEOUT_S", f"{av_p}.app_av_timeout_s", 3.0),
                    CLAMAV_HOST=self._resolve_str("CLAMAV_HOST", f"{av_p}.clamav_host", "localhost"),
                    CLAMAV_PORT=self._resolve_int("CLAMAV_PORT", f"{av_p}.clamav_port", 3310),
                    CHAT_ATTACHMENT_SCAN={} if chat_attachment_scan is None else chat_attachment_scan,
                ),
            ),
            MONITORING=MonitoringConfig(
                MONITORING_BURST_ENABLE=self._resolve_bool("MONITORING_BURST_ENABLE", f"{mon_p}.monitoring_burst_enable", True),
            ),
            METRICS=MetricsConfig(
                LOG=LOGConfig(
                    LOG_LEVEL=self._resolve_str("LOG_LEVEL", f"{metrics_log_p}.log_level", "INFO"),
                    LOG_MAX_MB=self._resolve_int("LOG_MAX_MB", f"{metrics_log_p}.log_max_mb", 20),
                    LOG_BACKUP_COUNT=self._resolve_int("LOG_BACKUP_COUNT", f"{metrics_log_p}.log_backup_count", 10),
                    LOG_DIR=self._resolve_str("LOG_DIR", f"{metrics_log_p}.log_dir"),
                    LOG_FILE_PREFIX=self._resolve_str("LOG_FILE_PREFIX", f"{metrics_log_p}.log_file_prefix", "metrics"),
                    LOG_FORMAT=self._resolve_str("LOG_FORMAT", f"{metrics_log_p}.log_format"),
                ),
                SERVICE=MetricsRuntimeConfig(
                    METRICS_MODE=(self._resolve_str("METRICS_MODE", f"{metrics_service_p}.metrics_mode", "redis") or "redis").strip().lower(),
                    METRICS_REQUEST_TIMEOUT_SEC=self._resolve_float("METRICS_REQUEST_TIMEOUT_SEC", f"{metrics_service_p}.metrics_request_timeout_sec", 5.0),
                    METRICS_ENABLE_PG_POOL=self._resolve_bool("METRICS_ENABLE_PG_POOL", f"{metrics_service_p}.metrics_enable_pg_pool", False),
                ),
                PROXY=MetricsProxyConfig(
                    METRICS_INGRESS_BASE_URL=self._resolve_str("METRICS_INGRESS_BASE_URL", f"{metrics_proxy_p}.metrics_ingress_base_url"),
                    METRICS_PROC_BASE_URL=self._resolve_str("METRICS_PROC_BASE_URL", f"{metrics_proxy_p}.metrics_proc_base_url"),
                    METRICS_AUTH_HEADER_NAME=self._resolve_str("METRICS_AUTH_HEADER_NAME", f"{metrics_proxy_p}.metrics_auth_header_name"),
                    METRICS_AUTH_HEADER_VALUE=self._resolve_str("METRICS_AUTH_HEADER_VALUE", f"{metrics_proxy_p}.metrics_auth_header_value"),
                    METRICS_HEADERS_JSON=self._resolve_str("METRICS_HEADERS_JSON", f"{metrics_proxy_p}.metrics_headers_json"),
                ),
                EXPORT=MetricsExportConfig(
                    METRICS_SCHEDULER_ENABLED=self._resolve_bool("METRICS_SCHEDULER_ENABLED", f"{metrics_export_p}.scheduler_enabled", False),
                    METRICS_EXPORT_INTERVAL_SEC=self._resolve_float("METRICS_EXPORT_INTERVAL_SEC", f"{metrics_export_p}.export_interval_sec", 30.0),
                    METRICS_EXPORT_ON_START=self._resolve_bool("METRICS_EXPORT_ON_START", f"{metrics_export_p}.export_on_start", True),
                    METRICS_RUN_ONCE=self._resolve_bool("METRICS_RUN_ONCE", f"{metrics_export_p}.run_once", False),
                    METRICS_MAPPING_JSON=self._resolve_str("METRICS_MAPPING_JSON", f"{metrics_export_p}.mapping_json"),
                    CLOUDWATCH=MetricsCloudWatchConfig(
                        METRICS_EXPORT_CLOUDWATCH=self._resolve_bool("METRICS_EXPORT_CLOUDWATCH", f"{metrics_cloudwatch_p}.enabled", False),
                        METRICS_CLOUDWATCH_NAMESPACE=self._resolve_str("METRICS_CLOUDWATCH_NAMESPACE", f"{metrics_cloudwatch_p}.namespace", "KDCube/Metrics"),
                        METRICS_CLOUDWATCH_REGION=self._resolve_str("METRICS_CLOUDWATCH_REGION", f"{metrics_cloudwatch_p}.region"),
                        METRICS_CLOUDWATCH_DIMENSIONS_JSON=self._resolve_str("METRICS_CLOUDWATCH_DIMENSIONS_JSON", f"{metrics_cloudwatch_p}.dimensions_json"),
                        ALSO_REGIONS=self._assembly_str_list(f"{metrics_cloudwatch_p}.also_regions"),
                    ),
                    PROMETHEUS=MetricsPrometheusConfig(
                        METRICS_EXPORT_PROMETHEUS_PUSH=self._resolve_bool("METRICS_EXPORT_PROMETHEUS_PUSH", f"{metrics_prometheus_p}.push_enabled", False),
                        METRICS_PROM_PUSHGATEWAY_URL=self._resolve_str("METRICS_PROM_PUSHGATEWAY_URL", f"{metrics_prometheus_p}.pushgateway_url"),
                        METRICS_PROM_JOB_NAME=self._resolve_str("METRICS_PROM_JOB_NAME", f"{metrics_prometheus_p}.job_name", "kdcube_metrics"),
                        METRICS_PROM_GROUPING_LABELS_JSON=self._resolve_str("METRICS_PROM_GROUPING_LABELS_JSON", f"{metrics_prometheus_p}.grouping_labels_json"),
                        METRICS_PROM_SCRAPE_TTL_SEC=self._resolve_float("METRICS_PROM_SCRAPE_TTL_SEC", f"{metrics_prometheus_p}.scrape_ttl_sec", 10.0),
                    ),
                    SERVICE_UP=MetricsServiceUpConfig(
                        MIN_INGRESS_PROCESSES=max(0, self._assembly_int(f"{metrics_export_p}.service_up.min_ingress_processes") or 0),
                        MIN_PROC_PROCESSES=max(0, self._assembly_int(f"{metrics_export_p}.service_up.min_proc_processes") or 0),
                    ),
                ),
            ),
            EXEC=ExecConfig(
                EXEC_WORKSPACE_ROOT=self._resolve_str("EXEC_WORKSPACE_ROOT", f"{exec_p}.exec_workspace_root"),
                PY=PyExecConfig(
                    PY_CODE_EXEC_IMAGE=self._resolve_str("PY_CODE_EXEC_IMAGE", f"{exec_p}.py_code_exec_image", "py-code-exec:latest"),
                    PY_CODE_EXEC_TIMEOUT=self._resolve_int("PY_CODE_EXEC_TIMEOUT", f"{exec_p}.py_code_exec_timeout", 600),
                    PY_CODE_EXEC_NETWORK_MODE=self._resolve_str("PY_CODE_EXEC_NETWORK_MODE", f"{exec_p}.py_code_exec_network_mode", "host"),
                    PY_CODE_EXEC_CONTAINER_STRATEGY=self._resolve_str("PY_CODE_EXEC_CONTAINER_STRATEGY", f"{exec_p}.py_code_exec_container_strategy", "split"),
                    EXEC_MAX_FILE_BYTES=self._assembly_str(f"{exec_p}.max_file_bytes") or "100m",
                    EXEC_MAX_WORKSPACE_DELTA_BYTES=self._assembly_str(f"{exec_p}.max_exec_workspace_delta_bytes") or "250m",
                    EXEC_MAX_WORKSPACE_BYTES=self._assembly_str(f"{exec_p}.max_workspace_bytes"),
                    EXEC_WORKSPACE_MONITOR_INTERVAL_S=self._assembly_float(f"{exec_p}.workspace_monitor_interval_s") or 0.5,
                ),
            ),
            REACT_DEBUG=ReactDebugConfig(
                REACT_DEBUG_ROOT=self._resolve_str(
                    "REACT_DEBUG_ROOT",
                    f"{svc}.react_debug.debug_root",
                ),
                REACT_DEBUG_KEEP_FILES=self._resolve_int(
                    "REACT_DEBUG_KEEP_FILES",
                    f"{svc}.react_debug.keep_files",
                    ReactDebugConfig().REACT_DEBUG_KEEP_FILES,
                ),
            ),
            ACCOUNTING=AccountingConfig(
                ACCOUNTING_SERVICES=self._resolve_str("ACCOUNTING_SERVICES", f"{svc}.tools.accounting_services"),
            ),
            APPLICATIONS=ApplicationsConfig(
                BUNDLES_ROOT=self._resolve_str("BUNDLES_ROOT", f"{bundles_p}.bundles_root", "/bundles"),
                MANAGED_BUNDLES_ROOT=self._resolve_str("MANAGED_BUNDLES_ROOT", f"{bundles_p}.managed_bundles_root", "/managed-bundles"),
                BUNDLE_STORAGE_ROOT=self._resolve_str("BUNDLE_STORAGE_ROOT", f"{bundles_p}.bundle_storage_root"),
                BUNDLES_DESCRIPTOR_PROVIDER=self._resolve_str("BUNDLES_DESCRIPTOR_PROVIDER", f"{bundles_p}.descriptor_provider"),
                BUNDLES_INCLUDE_EXAMPLES=self._resolve_bool("BUNDLES_INCLUDE_EXAMPLES", f"{bundles_p}.bundles_include_examples", True),
                ALLOWED_BUNDLE_IDS=self._assembly_bundle_allowlist(f"{bundles_p}.allowed_bundle_ids"),
                BUNDLE_CLEANUP_ENABLED=self._resolve_bool("BUNDLE_CLEANUP_ENABLED", f"{bundles_p}.bundle_cleanup_enabled", True),
                BUNDLE_CLEANUP_INTERVAL_SECONDS=self._resolve_int("BUNDLE_CLEANUP_INTERVAL_SECONDS", f"{bundles_p}.bundle_cleanup_interval_seconds", 3600),
                BUNDLE_CLEANUP_LOCK_TTL_SECONDS=self._resolve_int("BUNDLE_CLEANUP_LOCK_TTL_SECONDS", f"{bundles_p}.bundle_cleanup_lock_ttl_seconds", 900),
                BUNDLE_REF_TTL_SECONDS=self._resolve_int("BUNDLE_REF_TTL_SECONDS", f"{bundles_p}.bundle_ref_ttl_seconds", 3600),
                BUNDLES_FORCE_ENV_ON_STARTUP=self._resolve_bool("BUNDLES_FORCE_ENV_ON_STARTUP", f"{bundles_p}.bundles_force_env_on_startup", False),
                BUNDLES_FORCE_ENV_LOCK_TTL_SECONDS=self._resolve_int("BUNDLES_FORCE_ENV_LOCK_TTL_SECONDS", f"{bundles_p}.bundles_force_env_lock_ttl_seconds", 60),
                BUNDLES_PRELOAD_ON_START=self._resolve_bool("BUNDLES_PRELOAD_ON_START", f"{bundles_p}.bundles_preload_on_start", False),
                STATIC_WIDGET_DELIVERY_MODE=(
                    self._assembly_str(f"{bundles_p}.static_widget_delivery_mode") or "legacy"
                ).strip().lower(),
                BUNDLES_PRELOAD_LOCK_TTL_SECONDS=self._resolve_int("BUNDLES_PRELOAD_LOCK_TTL_SECONDS", f"{bundles_p}.bundles_preload_lock_ttl_seconds", 900),
                BUNDLES_PRELOAD_BUNDLE_LOCK_TTL_SECONDS=self._resolve_int("BUNDLES_PRELOAD_BUNDLE_LOCK_TTL_SECONDS", f"{bundles_p}.bundles_preload_bundle_lock_ttl_seconds", 300),
                APPLICATION_PREPARATION_CONCURRENCY=self._resolve_int("APPLICATION_PREPARATION_CONCURRENCY", f"{bundles_p}.application_preparation_concurrency", 4),
                APPLICATION_PREPARATION_RETRY_INITIAL_SECONDS=self._resolve_int("APPLICATION_PREPARATION_RETRY_INITIAL_SECONDS", f"{bundles_p}.application_preparation_retry_initial_seconds", 2),
                APPLICATION_PREPARATION_RETRY_MAX_SECONDS=self._resolve_int("APPLICATION_PREPARATION_RETRY_MAX_SECONDS", f"{bundles_p}.application_preparation_retry_max_seconds", 60),
                BUNDLE_SCHEDULER_RECONCILE_INTERVAL_SECONDS=self._resolve_int("BUNDLE_SCHEDULER_RECONCILE_INTERVAL_SECONDS", f"{bundles_p}.bundle_scheduler_reconcile_interval_seconds", 60),
                GIT=GitBundlesConfig(
                    BUNDLE_GIT_RESOLUTION_ENABLED=self._resolve_bool("BUNDLE_GIT_RESOLUTION_ENABLED", f"{git_p}.bundle_git_resolution_enabled", True),
                    BUNDLE_GIT_ATOMIC=self._resolve_bool("BUNDLE_GIT_ATOMIC", f"{git_p}.bundle_git_atomic", True),
                    BUNDLE_GIT_ALWAYS_PULL=self._resolve_bool("BUNDLE_GIT_ALWAYS_PULL", f"{git_p}.bundle_git_always_pull", False),
                    BUNDLE_GIT_REDIS_LOCK=self._resolve_bool("BUNDLE_GIT_REDIS_LOCK", f"{git_p}.bundle_git_redis_lock", True),
                    BUNDLE_GIT_REDIS_LOCK_TTL_SECONDS=self._resolve_int("BUNDLE_GIT_REDIS_LOCK_TTL_SECONDS", f"{git_p}.bundle_git_redis_lock_ttl_seconds", 300),
                    BUNDLE_GIT_REDIS_LOCK_WAIT_SECONDS=self._resolve_int("BUNDLE_GIT_REDIS_LOCK_WAIT_SECONDS", f"{git_p}.bundle_git_redis_lock_wait_seconds", 60),
                    BUNDLE_GIT_PREFETCH_ENABLED=self._resolve_bool("BUNDLE_GIT_PREFETCH_ENABLED", f"{git_p}.bundle_git_prefetch_enabled", True),
                    BUNDLE_GIT_PREFETCH_INTERVAL_SECONDS=self._resolve_int("BUNDLE_GIT_PREFETCH_INTERVAL_SECONDS", f"{git_p}.bundle_git_prefetch_interval_seconds", 15),
                    BUNDLE_GIT_FAIL_BACKOFF_SECONDS=self._resolve_int("BUNDLE_GIT_FAIL_BACKOFF_SECONDS", f"{git_p}.bundle_git_fail_backoff_seconds", 60),
                    BUNDLE_GIT_FAIL_MAX_BACKOFF_SECONDS=self._resolve_int("BUNDLE_GIT_FAIL_MAX_BACKOFF_SECONDS", f"{git_p}.bundle_git_fail_max_backoff_seconds", 300),
                    BUNDLE_GIT_KEEP=self._resolve_int("BUNDLE_GIT_KEEP", f"{git_p}.bundle_git_keep", 3),
                    BUNDLE_GIT_TTL_HOURS=self._resolve_int("BUNDLE_GIT_TTL_HOURS", f"{git_p}.bundle_git_ttl_hours", 0),
                    BUNDLE_GIT_COMMAND_TIMEOUT_SECONDS=self._resolve_int("BUNDLE_GIT_COMMAND_TIMEOUT_SECONDS", f"{git_p}.bundle_git_command_timeout_seconds", 120),
                    GIT_SSH_KEY_PATH=self._resolve_str("GIT_SSH_KEY_PATH", f"{git_p}.git_ssh_key_path"),
                    GIT_SSH_KNOWN_HOSTS=self._resolve_str("GIT_SSH_KNOWN_HOSTS", f"{git_p}.git_ssh_known_hosts"),
                    GIT_SSH_STRICT_HOST_KEY_CHECKING=self._resolve_str("GIT_SSH_STRICT_HOST_KEY_CHECKING", f"{git_p}.git_ssh_strict_host_key_checking", "yes"),
                ),
            ),
        )

        # Service port from assembly.yaml based on GATEWAY_COMPONENT.
        _port_key = {"ingress": "ports.ingress", "proc": "ports.proc",
                     "processor": "ports.proc", "metrics": "ports.metrics"}.get(component)
        if _port_key and not self._env_present("CHAT_APP_PORT") and not self._env_present("CHAT_PROCESSOR_PORT") \
                and not self._env_present("METRICS_PORT"):
            val = self._assembly_int(_port_key)
            if val is not None:
                self.PORT = val

        # CHAT_APP_PORT / CHAT_PROCESSOR_PORT — explicit per-service port fields (always from assembly).
        if not self._env_present("CHAT_APP_PORT"):
            val = self._assembly_int("ports.ingress")
            if val is not None:
                self.CHAT_APP_PORT = val
        if not self._env_present("CHAT_PROCESSOR_PORT"):
            val = self._assembly_int("ports.proc")
            if val is not None:
                self.CHAT_PROCESSOR_PORT = val
        if not self._env_present("METRICS_PORT"):
            val = self._assembly_int("ports.metrics")
            if val is not None:
                self.METRICS_PORT = val

        # Default LLM model (env: DEFAULT_LLM_MODEL_ID, assembly: models.default_llm_model_id).
        if not self._env_present("DEFAULT_LLM_MODEL_ID"):
            val = self._assembly_str("models.default_llm_model_id")
            if val:
                self.DEFAULT_MODEL_LLM_ID = val

        # 9. Storage / workspace settings from assembly.yaml.
        if not self._env_present("KDCUBE_STORAGE_PATH") and not self.STORAGE_PATH:
            self.STORAGE_PATH = self._assembly_str("storage.kdcube")
        if not self._env_present("CB_BUNDLE_STORAGE_URL") and not self.BUNDLE_STORAGE_URL:
            self.BUNDLE_STORAGE_URL = self._assembly_str("storage.bundles")
        if not self._env_present("HOST_KDCUBE_STORAGE_PATH") and not self.HOST_KDCUBE_STORAGE_PATH:
            self.HOST_KDCUBE_STORAGE_PATH = self._assembly_str("paths.host_kdcube_storage_path")
        if not self._env_present("HOST_BUNDLES_PATH") and not self.HOST_BUNDLES_PATH:
            self.HOST_BUNDLES_PATH = self._assembly_str("paths.host_bundles_path")
        if not self._env_present("HOST_MANAGED_BUNDLES_PATH") and not self.HOST_MANAGED_BUNDLES_PATH:
            self.HOST_MANAGED_BUNDLES_PATH = self._assembly_str("paths.host_managed_bundles_path")
        if not self._env_present("HOST_BUNDLE_STORAGE_PATH") and not self.HOST_BUNDLE_STORAGE_PATH:
            self.HOST_BUNDLE_STORAGE_PATH = self._assembly_str("paths.host_bundle_storage_path")
        if not self._env_present("HOST_EXEC_WORKSPACE_PATH") and not self.HOST_EXEC_WORKSPACE_PATH:
            self.HOST_EXEC_WORKSPACE_PATH = self._assembly_str("paths.host_exec_workspace_path")
        if not self._env_present("HOST_REACT_DEBUG_PATH") and not self.HOST_REACT_DEBUG_PATH:
            self.HOST_REACT_DEBUG_PATH = self._assembly_str("paths.host_react_debug_path")
        managed_root = str(self.PLATFORM.APPLICATIONS.MANAGED_BUNDLES_ROOT or "").strip()
        if not managed_root:
            managed_root = str(os.getenv("MANAGED_BUNDLES_ROOT") or "").strip() or "/managed-bundles"
            self.PLATFORM.APPLICATIONS.MANAGED_BUNDLES_ROOT = managed_root
        if not self._env_present("REACT_WORKSPACE_IMPLEMENTATION"):
            self.REACT_WORKSPACE_IMPLEMENTATION = str(
                self._assembly_str("storage.workspace.type") or self.REACT_WORKSPACE_IMPLEMENTATION
            )
        self.AI_REACT_AGENT_VERSION = (
            str(self._resolve_str("AI_REACT_AGENT_VERSION", "ai.react.react_agent_version", "v2") or "v2").strip().lower() or "v2"
        )
        if self.AI_REACT_AGENT_VERSION not in {"v2", "v3"}:
            self.AI_REACT_AGENT_VERSION = "v2"
        self.AI_REACT_AGENT_MULTI_ACTION = (
            self._resolve_str("AI_REACT_AGENT_MULTI_ACTION", "ai.react.react_agent_multiaction", "off") or "off"
        )
        self.AI_REACT_MAX_ITERATIONS = self._resolve_int(
            "AI_REACT_MAX_ITERATIONS",
            "ai.react.max_iterations",
            self.AI_REACT_MAX_ITERATIONS,
        )
        self.AI_REACT_CONTEXT_MAX_TOKENS = self._resolve_int(
            "AI_REACT_CONTEXT_MAX_TOKENS",
            "ai.react.context_max_tokens",
            self.AI_REACT_CONTEXT_MAX_TOKENS,
        )
        self.AI_REACT_READ_VISIBLE_MAX_TEXT_SYMBOLS = self._resolve_int(
            "AI_REACT_READ_VISIBLE_MAX_TEXT_SYMBOLS",
            "ai.react.read_visible_max_text_symbols",
            self.AI_REACT_READ_VISIBLE_MAX_TEXT_SYMBOLS,
        )
        self.AI_REACT_READ_VISIBLE_MAX_TOKENS = self._resolve_int(
            "AI_REACT_READ_VISIBLE_MAX_TOKENS",
            "ai.react.read_visible_max_tokens",
            self.AI_REACT_READ_VISIBLE_MAX_TOKENS,
        )
        self.AI_REACT_READ_VISIBLE_MAX_BYTES = self._resolve_int(
            "AI_REACT_READ_VISIBLE_MAX_BYTES",
            "ai.react.read_visible_max_bytes",
            self.AI_REACT_READ_VISIBLE_MAX_BYTES,
        )
        self.AI_REACT_READ_VISIBLE_CONTEXT_FRACTION = self._resolve_float(
            "AI_REACT_READ_VISIBLE_CONTEXT_FRACTION",
            "ai.react.read_visible_context_fraction",
            self.AI_REACT_READ_VISIBLE_CONTEXT_FRACTION,
        )
        self.AI_REACT_LINE_NUMBERS_MODE = normalize_line_numbers_mode(
            self._resolve_str(
                "AI_REACT_LINE_NUMBERS_MODE",
                "ai.react.line_numbers_mode",
                self.AI_REACT_LINE_NUMBERS_MODE,
            ),
            default=LINE_NUMBERS_LINES,
        )
        self.AI_REACT_KNOWLEDGE_READ_VISIBLE_MAX_TEXT_SYMBOLS = self._resolve_int(
            "AI_REACT_KNOWLEDGE_READ_VISIBLE_MAX_TEXT_SYMBOLS",
            "ai.react.knowledge_read_visible_max_text_symbols",
            self.AI_REACT_KNOWLEDGE_READ_VISIBLE_MAX_TEXT_SYMBOLS,
        )
        self.AI_REACT_KNOWLEDGE_READ_VISIBLE_MAX_TOKENS = self._resolve_int(
            "AI_REACT_KNOWLEDGE_READ_VISIBLE_MAX_TOKENS",
            "ai.react.knowledge_read_visible_max_tokens",
            self.AI_REACT_KNOWLEDGE_READ_VISIBLE_MAX_TOKENS,
        )
        self.AI_REACT_KNOWLEDGE_READ_VISIBLE_MAX_BYTES = self._resolve_int(
            "AI_REACT_KNOWLEDGE_READ_VISIBLE_MAX_BYTES",
            "ai.react.knowledge_read_visible_max_bytes",
            self.AI_REACT_KNOWLEDGE_READ_VISIBLE_MAX_BYTES,
        )
        self.AI_REACT_EXEC_TEXT_PREVIEW_MAX_SYMBOLS = self._resolve_int(
            "AI_REACT_EXEC_TEXT_PREVIEW_MAX_SYMBOLS",
            "ai.react.exec_text_preview_max_symbols",
            self.AI_REACT_EXEC_TEXT_PREVIEW_MAX_SYMBOLS,
        )
        self.AI_REACT_TOOL_RESULT_PREVIEW_MAX_TEXT_SYMBOLS = self._resolve_int(
            "AI_REACT_TOOL_RESULT_PREVIEW_MAX_TEXT_SYMBOLS",
            "ai.react.tool_result_preview_max_text_symbols",
            self.AI_REACT_TOOL_RESULT_PREVIEW_MAX_TEXT_SYMBOLS,
        )
        self.AI_REACT_CACHE_KEEP_RECENT_TURNS = self._resolve_int(
            "AI_REACT_CACHE_KEEP_RECENT_TURNS",
            "ai.react.cache_keep_recent_turns",
            self.AI_REACT_CACHE_KEEP_RECENT_TURNS,
        )
        self.AI_REACT_CACHE_KEEP_RECENT_INTACT_TURNS = self._resolve_int(
            "AI_REACT_CACHE_KEEP_RECENT_INTACT_TURNS",
            "ai.react.cache_keep_recent_intact_turns",
            self.AI_REACT_CACHE_KEEP_RECENT_INTACT_TURNS,
        )
        self.AI_REACT_WORKING_SUMMARY_ENABLED = self._resolve_bool(
            "AI_REACT_WORKING_SUMMARY_ENABLED",
            "ai.react.working_summary_enabled",
            self.AI_REACT_WORKING_SUMMARY_ENABLED,
        )
        self.AI_REACT_PRUNED_TURN_SUMMARY_MODE = (
            self._resolve_str(
                "AI_REACT_PRUNED_TURN_SUMMARY_MODE",
                "ai.react.pruned_turn_summary_mode",
                self.AI_REACT_PRUNED_TURN_SUMMARY_MODE,
            )
            or "working_summary"
        )
        self.AI_REACT_RENDER_THINKING = self._resolve_bool(
            "AI_REACT_RENDER_THINKING",
            "ai.react.render_thinking",
            self.AI_REACT_RENDER_THINKING,
        )
        self.AI_REACT_EVENT_SOURCE_PIPELINE_ENABLED = self._resolve_bool(
            "AI_REACT_EVENT_SOURCE_PIPELINE_ENABLED",
            "ai.react.event_source_pipeline_enabled",
            self.AI_REACT_EVENT_SOURCE_PIPELINE_ENABLED,
        )
        configured_debug_timeline = self._assembly_bool("ai.react.debug_timeline")
        if configured_debug_timeline is None and self._env_present("AI_REACT_DEBUG_TIMELINE"):
            configured_debug_timeline = self._env_bool("AI_REACT_DEBUG_TIMELINE")
        self.AI_REACT_DEBUG_TIMELINE = configured_debug_timeline
        if not self._env_present("REACT_WORKSPACE_GIT_REPO") and not self.REACT_WORKSPACE_GIT_REPO:
            self.REACT_WORKSPACE_GIT_REPO = self._assembly_str("storage.workspace.repo")
        if not self._env_present("CLAUDE_CODE_SESSION_STORE_IMPLEMENTATION"):
            self.CLAUDE_CODE_SESSION_STORE_IMPLEMENTATION = str(
                self._assembly_str("storage.claude_code_session.type")
                or self.CLAUDE_CODE_SESSION_STORE_IMPLEMENTATION
            )
        if not self._env_present("CLAUDE_CODE_SESSION_GIT_REPO") and not self.CLAUDE_CODE_SESSION_GIT_REPO:
            self.CLAUDE_CODE_SESSION_GIT_REPO = self._assembly_str("storage.claude_code_session.repo")

        # 10. Routines / scheduler settings from assembly.yaml.
        if not self._env_present("OPEX_AGG_CRON"):
            val = self._assembly_str("routines.opex.agg_cron")
            if val:
                self.OPEX_AGG_CRON = val
        if not self._env_present("OPEX_TODAY_REFRESH_CRON"):
            val = self._assembly_str("routines.opex.today_refresh_cron")
            if val:
                self.OPEX_TODAY_REFRESH_CRON = val
        if not self._env_present("SUBSCRIPTION_ROLLOVER_ENABLED"):
            val = self._assembly_bool("routines.economics.subscription_rollover_enabled")
            if val is not None:
                self.SUBSCRIPTION_ROLLOVER_ENABLED = val
        if not self._env_present("SUBSCRIPTION_ROLLOVER_CRON"):
            val = self._assembly_str("routines.economics.subscription_rollover_cron")
            if val:
                self.SUBSCRIPTION_ROLLOVER_CRON = val
        if not self._env_present("SUBSCRIPTION_ROLLOVER_LOCK_TTL_SECONDS"):
            val = self._assembly_int("routines.economics.subscription_rollover_lock_ttl_seconds")
            if val is not None:
                self.SUBSCRIPTION_ROLLOVER_LOCK_TTL_SECONDS = val
        if not self._env_present("SUBSCRIPTION_ROLLOVER_SWEEP_LIMIT"):
            val = self._assembly_int("routines.economics.subscription_rollover_sweep_limit")
            if val is not None:
                self.SUBSCRIPTION_ROLLOVER_SWEEP_LIMIT = val
        if not self._env_present("CONVERSATION_ARCHIVE_ENABLED"):
            val = self._assembly_bool("routines.conversation_store.archive_enabled")
            if val is not None:
                self.CONVERSATION_ARCHIVE_ENABLED = val
        if not self._env_present("CONVERSATION_HOT_DAYS"):
            # Strict: a value that is not a whole number is kept as given (never
            # replaced by the default) so the archive cron refuses to run on it.
            raw = _load_assembly_plain("routines.conversation_store.hot_days")
            if raw is not None:
                try:
                    if isinstance(raw, (bool, float)):
                        raise ValueError(raw)
                    self.CONVERSATION_HOT_DAYS = int(str(raw).strip())
                except (ValueError, TypeError):
                    logging.getLogger(__name__).error(
                        "invalid routines.conversation_store.hot_days %r: not a whole number of days", raw
                    )
                    self.CONVERSATION_HOT_DAYS = raw
        if not self._env_present("STRIPE_RECONCILE_ENABLED"):
            val = self._assembly_bool("routines.stripe.reconcile_enabled")
            if val is not None:
                self.STRIPE_RECONCILE_ENABLED = val
        if not self._env_present("STRIPE_RECONCILE_CRON"):
            val = self._assembly_str("routines.stripe.reconcile_cron")
            if val:
                self.STRIPE_RECONCILE_CRON = val
        if not self._env_present("STRIPE_RECONCILE_LOCK_TTL_SECONDS"):
            val = self._assembly_int("routines.stripe.reconcile_lock_ttl_seconds")
            if val is not None:
                self.STRIPE_RECONCILE_LOCK_TTL_SECONDS = val

        # 11. Email notification settings from assembly.yaml.
        if not self._env_present("EMAIL_ENABLED"):
            val = self._assembly_bool("notifications.email.enabled")
            if val is not None:
                self.EMAIL_ENABLED = val
        if not self._env_present("EMAIL_HOST") and not self.EMAIL_HOST:
            self.EMAIL_HOST = self._assembly_str("notifications.email.host")
        if not self._env_present("EMAIL_PORT"):
            val = self._assembly_int("notifications.email.port")
            if val is not None:
                self.EMAIL_PORT = val
        if not self._env_present("EMAIL_USER") and not self.EMAIL_USER:
            self.EMAIL_USER = self._assembly_str("notifications.email.user")
        if not self._env_present("EMAIL_FROM") and not self.EMAIL_FROM:
            self.EMAIL_FROM = self._assembly_str("notifications.email.from")
        if not self._env_present("EMAIL_TO"):
            val = self._assembly_str("notifications.email.to")
            if val:
                self.EMAIL_TO = val
        if not self._env_present("EMAIL_USE_TLS"):
            val = self._assembly_bool("notifications.email.use_tls")
            if val is not None:
                self.EMAIL_USE_TLS = val

        # 12. Secret-backed service credentials are resolved by await get_secret(...).
        # Settings construction stays synchronous and only reflects env/plain config,
        # so it reports no secret status: a key the selected provider holds is not
        # visible here. The services log the status at startup through the provider
        # (log_secret_statuses_async).
        if not self.GIT_HTTP_USER and self.GIT_HTTP_TOKEN:
            self.GIT_HTTP_USER = "x-access-token"
        if not self.OPENROUTER_BASE_URL:
            self.OPENROUTER_BASE_URL = os.getenv("OPENROUTER_BASE_URL") or "https://openrouter.ai/api/v1"

        # 13. Build AUTH config (env > Connection Hub authority registry > assembly.yaml > default).
        _cognito_region = (
            self._env_str("COGNITO_REGION")
            or str(platform_auth_cfg.get("region") or "").strip()
            or self._assembly_str("auth.cognito.region")
        )
        _cognito_user_pool_id = (
            self._env_str("COGNITO_USER_POOL_ID")
            or str(platform_auth_cfg.get("user_pool_id") or "").strip()
            or self._assembly_str("auth.cognito.user_pool_id")
        )
        _cognito_app_client_id = (
            self._env_str("COGNITO_APP_CLIENT_ID")
            or str(platform_auth_cfg.get("app_client_id") or "").strip()
            or self._assembly_str("auth.cognito.app_client_id")
        )
        _cognito_service_client_id = (
            self._env_str("COGNITO_SERVICE_CLIENT_ID")
            or str(platform_auth_cfg.get("service_client_id") or "").strip()
            or self._assembly_str("auth.cognito.service_client_id")
        )
        _cognito_trusted_providers = self._resolve_cognito_trusted_providers(
            primary_region=_cognito_region,
            primary_pool_id=_cognito_user_pool_id,
            primary_client_id=_cognito_app_client_id,
            registry_providers=platform_auth_cfg.get("trusted_providers") if isinstance(platform_auth_cfg.get("trusted_providers"), list) else None,
        )
        if (self.AUTH_PROVIDER or "").strip().lower() in {"", "cognito"} and len(_cognito_trusted_providers) > 1:
            self.AUTH_PROVIDER = "multi-cognito"
        self.AUTH = AuthConfig(
            COGNITO_REGION=_cognito_region,
            COGNITO_USER_POOL_ID=_cognito_user_pool_id,
            COGNITO_APP_CLIENT_ID=_cognito_app_client_id,
            COGNITO_SERVICE_CLIENT_ID=_cognito_service_client_id,
            COGNITO_TRUSTED_PROVIDERS=_cognito_trusted_providers,
            ID_TOKEN_HEADER_NAME=(
                self._env_str("ID_TOKEN_HEADER_NAME")
                or str(platform_auth_cfg.get("id_token_header_name") or "").strip()
                or self._assembly_str("auth.id_token_header_name")
                or "X-ID-Token"
            ),
            AUTH_TOKEN_COOKIE_NAME=(
                self._env_str("AUTH_TOKEN_COOKIE_NAME")
                or str(platform_auth_cfg.get("auth_token_cookie_name") or "").strip()
                or self._assembly_str("auth.auth_token_cookie_name")
                or "__Secure-LATC"
            ),
            ID_TOKEN_COOKIE_NAME=(
                self._env_str("ID_TOKEN_COOKIE_NAME")
                or str(platform_auth_cfg.get("id_token_cookie_name") or "").strip()
                or self._assembly_str("auth.id_token_cookie_name")
                or "__Secure-LITC"
            ),
            MASQUERADED_TOKEN_COOKIE_NAME=(
                self._env_str("MASQUERADED_TOKEN_COOKIE_NAME")
                or str(platform_auth_cfg.get("masqueraded_token_cookie_name") or "").strip()
                or self._assembly_str("auth.masqueraded_token_cookie_name")
                or "__Secure-LMTC"
            ),
            JWKS_CACHE_TTL_SECONDS=(
                self._env_int("JWKS_CACHE_TTL_SECONDS")
                or self._connection_hub_auth_int(platform_auth_cfg.get("jwks_cache_ttl_seconds"))
                or self._assembly_int("auth.jwks_cache_ttl_seconds")
                or 86400
            ),
            OIDC_SERVICE_USER_EMAIL=self._resolve_sensitive_str(
                "OIDC_SERVICE_USER_EMAIL",
                plain_path="auth.oidc.admin_email",
                secret_path="platform.auth.oidc.admin_email",
            ),
            OIDC_SERVICE_ADMIN_USERNAME=self._resolve_sensitive_str(
                "OIDC_SERVICE_ADMIN_USERNAME",
                plain_path="auth.oidc.admin_username",
                secret_path="platform.auth.oidc.admin_username",
            ),
            OIDC_SERVICE_ADMIN_PASSWORD=self._resolve_sensitive_str(
                "OIDC_SERVICE_ADMIN_PASSWORD",
                plain_path="auth.oidc.admin_password",
                secret_path="platform.auth.oidc.admin_password",
            ),
            IDP=IDPConfig(
                local=IDPLocalConfig(
                    # `simple` pins the store so ingress and proc cannot diverge;
                    # the per-service key stays readable for other providers.
                    IDP_DB_PATH=(
                        SIMPLE_IDP_STORE_PATH
                        if str(platform_auth_cfg.get("auth_provider") or "").strip().lower() == "simple"
                        else self._resolve_str("IDP_DB_PATH", f"{svc}.idp.idp_db_path")
                    ),
                    IDP_IMPORT_ENABLED=self._resolve_bool("IDP_IMPORT_ENABLED", f"{svc}.idp.idp_import_enabled", False),
                    IDP_IMPORT_RUN_AT=self._resolve_str("IDP_IMPORT_RUN_AT", f"{svc}.idp.idp_import_run_at"),
                    IDP_IMPORT_SCRIPT_PATH=self._resolve_str("IDP_IMPORT_SCRIPT_PATH", f"{svc}.idp.idp_import_script_path"),
                ),
            ),
            SESSIONS=SessionsConfig(
                PLATFORM=PlatformSessionsConfig(
                    BACKEND=(
                        self._assembly_str("auth.sessions.platform.backend")
                        or "authority"
                    ),
                ),
                AUTHORITY=SessionAuthorityConfig(
                    BACKEND=(
                        self._assembly_str("auth.sessions.authority.backend")
                        or AUTHORITY_BACKEND_REDIS_MIGRATION_SOURCE
                    ),
                    GENERATION_ID=(
                        self._assembly_str(
                            "auth.sessions.authority.generation_id"
                        )
                        or ""
                    ),
                ),
            ),
        )

        # 14. Build SERVICES config.
        self.SERVICES = ServicesConfig(
            DEFAULT_EMBEDDING_MODEL_ID=self._resolve_str("DEFAULT_EMBEDDING_MODEL_ID", "models.default_embedding_model_id"),
        )

        # 15. Build RUNTIME_CONFIG (request-context header names).
        # RUNTIME_CONFIG inherits PLATFORM_CONFIG (BaseSettings) so env vars are
        # picked up automatically by Pydantic — no manual resolution needed here.
        self.RUNTIME_CONFIG = RUNTIME_CONFIG()

    def current_assembly_bundle_allowlist(self) -> list[str] | None:
        """``allowed_bundle_ids`` as the assembly descriptor states it now.

        ``PLATFORM.APPLICATIONS.ALLOWED_BUNDLE_IDS`` is resolved once per process,
        so a process started before an assembly update keeps the older list.
        """
        component = (self.GATEWAY_COMPONENT or "").strip().lower()
        return self._assembly_bundle_allowlist(
            f"platform.services.{component}.bundles.allowed_bundle_ids"
        )

    def plain(self, key: str, default: Any = None) -> Any:
        path, dotted_path = _parse_plain_key(key)
        token = _descriptor_cache_token(path)
        if token is None:
            value = None
        else:
            path_str, mtime_ns, size = token
            value = get_plain_cache(
                path=path_str,
                mtime_ns=mtime_ns,
                size=size,
                dotted_path=dotted_path,
                loader=lambda: _resolve_dotted_value(_load_plain_yaml(path), dotted_path),
            )
        return default if value is None else value

@lru_cache()
def get_settings() -> Settings:
    return Settings()


def _export_env_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (list, tuple, set)):
        parts = [str(item).strip() for item in value if str(item).strip()]
        return ",".join(parts) if parts else None
    text = str(value).strip()
    return text or None


def export_managed_env(
    *,
    settings: Settings | None = None,
    keys: Iterable[str] | None = None,
) -> dict[str, str]:
    """
    Export the resolved platform settings as env-like key/value pairs.

    This is used by isolated/external runtimes that still consume a process-env
    contract internally, while the proc service itself may now be running from
    descriptors as the primary source of truth.
    """
    resolved = settings or get_settings()
    key_filter = {str(key) for key in (keys or []) if str(key).strip()} if keys is not None else None
    component = str(getattr(resolved, "GATEWAY_COMPONENT", None) or "proc").strip().lower() or "proc"
    fargate_root = f"platform.services.{component}.exec.fargate"
    exported: dict[str, str] = {}

    def _put(key: str, value: Any) -> None:
        if key_filter is not None and key not in key_filter:
            return
        text = _export_env_text(value)
        if text is not None:
            exported[key] = text

    _put("GATEWAY_COMPONENT", resolved.GATEWAY_COMPONENT)
    _put("AUTH_PROVIDER", resolved.AUTH_PROVIDER)
    _put("AWS_REGION", resolved.AWS_REGION)
    _put("AWS_DEFAULT_REGION", resolved.AWS_REGION)
    _put("AWS_PROFILE", resolved.AWS_PROFILE)
    _put("AWS_SHARED_CREDENTIALS_FILE", resolved.AWS_SHARED_CREDENTIALS_FILE)
    _put("AWS_CONFIG_FILE", resolved.AWS_CONFIG_FILE)
    _put("SECRETS_PROVIDER", resolved.SECRETS_PROVIDER)
    _put("SECRETS_SERVICE_BACKEND", resolved.SECRETS_SERVICE_BACKEND)
    _put("SECRETS_URL", resolved.SECRETS_URL)
    _put("SECRETS_TOKEN", resolved.SECRETS_TOKEN)
    _put("SECRETS_ADMIN_TOKEN", resolved.SECRETS_ADMIN_TOKEN)
    _put("SECRETS_AWS_SM_PREFIX", resolved.SECRETS_AWS_SM_PREFIX or resolved.SECRETS_SM_PREFIX)
    _put("SECRETS_SM_PREFIX", resolved.SECRETS_SM_PREFIX or resolved.SECRETS_AWS_SM_PREFIX)
    _put("SECRETS_AWS_REGION", resolved.AWS_REGION)
    _put("SECRETS_SM_REGION", resolved.AWS_REGION)
    _put("GLOBAL_SECRETS_YAML", resolved.GLOBAL_SECRETS_YAML)
    _put("BUNDLE_SECRETS_YAML", resolved.BUNDLE_SECRETS_YAML)
    _put("PLATFORM_DESCRIPTORS_DIR", resolved.PLATFORM_DESCRIPTORS_DIR)
    _put("REDIS_URL", resolved.REDIS_URL)
    _put("REDIS_TOPOLOGY", resolved.REDIS_TOPOLOGY)
    _put("TENANT_ID", resolved.TENANT)
    _put("PROJECT_ID", resolved.PROJECT)
    _put("INSTANCE_ID", resolved.INSTANCE_ID)
    _put("KDCUBE_STORAGE_PATH", resolved.STORAGE_PATH)
    _put("HOST_KDCUBE_STORAGE_PATH", resolved.HOST_KDCUBE_STORAGE_PATH)
    _put("HOST_BUNDLES_PATH", resolved.HOST_BUNDLES_PATH)
    _put("BUNDLES_ROOT", resolved.PLATFORM.APPLICATIONS.BUNDLES_ROOT)
    _put("BUNDLES_DESCRIPTOR_PROVIDER", resolved.PLATFORM.APPLICATIONS.BUNDLES_DESCRIPTOR_PROVIDER or resolved.BUNDLES_DESCRIPTOR_PROVIDER)
    _put("BUNDLE_SCHEDULER_RECONCILE_INTERVAL_SECONDS", resolved.PLATFORM.APPLICATIONS.BUNDLE_SCHEDULER_RECONCILE_INTERVAL_SECONDS)
    _put("HOST_MANAGED_BUNDLES_PATH", resolved.HOST_MANAGED_BUNDLES_PATH)
    _put("MANAGED_BUNDLES_ROOT", resolved.PLATFORM.APPLICATIONS.MANAGED_BUNDLES_ROOT)
    _put("HOST_BUNDLE_STORAGE_PATH", resolved.HOST_BUNDLE_STORAGE_PATH)
    _put("HOST_EXEC_WORKSPACE_PATH", resolved.HOST_EXEC_WORKSPACE_PATH)
    _put("HOST_REACT_DEBUG_PATH", resolved.HOST_REACT_DEBUG_PATH)
    _put("BUNDLE_STORAGE_ROOT", resolved.PLATFORM.APPLICATIONS.BUNDLE_STORAGE_ROOT)
    _put("REACT_WORKSPACE_IMPLEMENTATION", resolved.REACT_WORKSPACE_IMPLEMENTATION)
    _put("REACT_WORKSPACE_GIT_REPO", resolved.REACT_WORKSPACE_GIT_REPO)
    _put("PY_CODE_EXEC_IMAGE", resolved.PLATFORM.EXEC.PY.PY_CODE_EXEC_IMAGE)
    _put("PY_CODE_EXEC_TIMEOUT", resolved.PLATFORM.EXEC.PY.PY_CODE_EXEC_TIMEOUT)
    _put("PY_CODE_EXEC_NETWORK_MODE", resolved.PLATFORM.EXEC.PY.PY_CODE_EXEC_NETWORK_MODE)
    _put("PY_CODE_EXEC_CONTAINER_STRATEGY", resolved.PLATFORM.EXEC.PY.PY_CODE_EXEC_CONTAINER_STRATEGY)
    _put("EXEC_MAX_FILE_BYTES", resolved.PLATFORM.EXEC.PY.EXEC_MAX_FILE_BYTES)
    _put("EXEC_MAX_WORKSPACE_DELTA_BYTES", resolved.PLATFORM.EXEC.PY.EXEC_MAX_WORKSPACE_DELTA_BYTES)
    _put("EXEC_MAX_WORKSPACE_BYTES", resolved.PLATFORM.EXEC.PY.EXEC_MAX_WORKSPACE_BYTES)
    _put("EXEC_WORKSPACE_ROOT", resolved.PLATFORM.EXEC.EXEC_WORKSPACE_ROOT)
    _put("REACT_DEBUG_ROOT", resolved.PLATFORM.REACT_DEBUG.REACT_DEBUG_ROOT)
    _put("REACT_DEBUG_KEEP_FILES", resolved.PLATFORM.REACT_DEBUG.REACT_DEBUG_KEEP_FILES)
    _put("FARGATE_EXEC_ENABLED", resolved.plain(f"{fargate_root}.enabled"))
    _put("FARGATE_CLUSTER", resolved.plain(f"{fargate_root}.cluster"))
    _put("FARGATE_TASK_DEFINITION", resolved.plain(f"{fargate_root}.task_definition"))
    _put("FARGATE_CONTAINER_NAME", resolved.plain(f"{fargate_root}.container_name"))
    _put("FARGATE_SUBNETS", resolved.plain(f"{fargate_root}.subnets"))
    _put("FARGATE_SECURITY_GROUPS", resolved.plain(f"{fargate_root}.security_groups"))
    _put("FARGATE_ASSIGN_PUBLIC_IP", resolved.plain(f"{fargate_root}.assign_public_ip"))
    _put("FARGATE_LAUNCH_TYPE", resolved.plain(f"{fargate_root}.launch_type"))
    _put("FARGATE_PLATFORM_VERSION", resolved.plain(f"{fargate_root}.platform_version"))
    return exported


def resolve_asyncpg_ssl(settings: Settings | None = None) -> bool | str:
    settings = settings or get_settings()
    if not settings.PGSSL:
        return False

    mode = (settings.PGSSL_MODE or "").strip().lower().replace("_", "-") or "require"
    if mode not in _PG_SSL_MODES:
        raise ValueError(
            f"Unsupported POSTGRES_SSL_MODE={settings.PGSSL_MODE!r}; "
            f"expected one of {sorted(_PG_SSL_MODES)}"
        )

    # Let asyncpg honor libpq-compatible sslmode semantics. If an explicit CA
    # path is configured under our POSTGRES_* namespace, bridge it to the
    # environment name asyncpg already understands.
    if settings.PGSSL_ROOT_CERT and not os.getenv("PGSSLROOTCERT"):
        os.environ["PGSSLROOTCERT"] = settings.PGSSL_ROOT_CERT

    return mode
