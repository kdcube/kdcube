# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

from __future__ import annotations

import json
import logging
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Mapping

from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers.registry import NamedServiceRegistry
from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers.types import (
    NamedServiceProviderSpec,
    NamedServiceRequest,
    build_default_operations,
    normalize_search_scopes,
    namespace_for_ref,
)


NAMED_SERVICE_DISCOVERY_SCHEMA = "kdcube.named_service.discovery.v1"
DEFAULT_DISCOVERY_TTL_SECONDS = 0
LOGGER = logging.getLogger("kdcube.sdk.named_services.discovery")

_DISCOVERY_UNSET = object()
_DISCOVERY_CV: ContextVar[Any] = ContextVar("kdcube_named_service_discovery", default=_DISCOVERY_UNSET)


def _decode(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8")
    return str(value or "")


def _key_part(value: Any) -> str:
    text = str(value or "").strip()
    return "".join(ch if ch.isalnum() or ch in {"-", "_", ".", "@", ":"} else "_" for ch in text) or "_"


def _json_dumps(value: Mapping[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _report_list(values: Any) -> str:
    items = [str(item) for item in (values or ()) if str(item or "").strip()]
    if not items:
        return "    - <none>"
    return "\n".join(f"    - {item}" for item in items)


def _redis_client_from_settings() -> Any:
    from kdcube_ai_app.apps.chat.sdk.config import get_settings
    from kdcube_ai_app.infra.redis.client import get_async_redis_client

    return get_async_redis_client(get_settings().REDIS_URL)


def _portable_context_for_discovery(discovery: Any) -> dict[str, Any]:
    if isinstance(discovery, RedisNamedServiceDiscovery):
        return {
            "schema": NAMED_SERVICE_DISCOVERY_SCHEMA,
            "backend": "redis",
            "tenant": discovery.tenant,
            "project": discovery.project,
        }
    return {}


def _get_portable_context() -> dict[str, Any]:
    try:
        from kdcube_ai_app.apps.chat.sdk.runtime.comm_ctx import get_current_named_service_discovery_context

        value = get_current_named_service_discovery_context()
    except Exception:
        value = {}
    return dict(value or {}) if isinstance(value, Mapping) else {}


def _set_portable_context(context: Mapping[str, Any] | None) -> None:
    try:
        from kdcube_ai_app.apps.chat.sdk.runtime.comm_ctx import set_current_named_service_discovery_context

        set_current_named_service_discovery_context(context)
    except Exception:
        LOGGER.debug("Failed to bind named-service discovery portable context", exc_info=True)


def _discovery_from_portable_context() -> Any:
    context = _get_portable_context()
    if str(context.get("schema") or "") != NAMED_SERVICE_DISCOVERY_SCHEMA:
        return None
    if str(context.get("backend") or "") != "redis":
        return None
    tenant = str(context.get("tenant") or "").strip()
    project = str(context.get("project") or "").strip()
    if not tenant or not project:
        return None
    return RedisNamedServiceDiscovery(
        _redis_client_from_settings(),
        tenant=tenant,
        project=project,
    )


def _discovery_from_request_context() -> Any:
    try:
        from kdcube_ai_app.apps.chat.sdk.runtime.comm_ctx import get_current_request_context

        request_context = get_current_request_context()
    except Exception:
        request_context = None
    actor = getattr(request_context, "actor", None) if request_context is not None else None
    tenant = str(getattr(actor, "tenant_id", None) or "").strip()
    project = str(getattr(actor, "project_id", None) or "").strip()
    if not tenant or not project:
        return None
    return RedisNamedServiceDiscovery(
        _redis_client_from_settings(),
        tenant=tenant,
        project=project,
    )


def _object_kind_from_request(request: NamedServiceRequest) -> str:
    direct = str(request.object_kind or "").strip()
    if direct:
        return direct
    for source in (request.payload, request.object, request.filters):
        if not isinstance(source, Mapping):
            continue
        value = str(source.get("object_kind") or "").strip()
        if value:
            return value
    return ""


def _provider_priority(spec: NamedServiceProviderSpec) -> int:
    try:
        return int((spec.metadata or {}).get("priority") or 0)
    except Exception:
        return 0


def _normalize_provider_operations(value: Any) -> Mapping[str, Any]:
    if value in (None, ""):
        return build_default_operations()
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, (list, tuple, set)):
        return {str(item): {"transports": ["local"]} for item in value if str(item or "").strip()}
    return build_default_operations()


def _spec_from_provider_config(config: Mapping[str, Any], *, namespace: str = "") -> NamedServiceProviderSpec:
    cfg = dict(config or {})
    provider_id = str(cfg.get("provider_id") or cfg.get("provider") or cfg.get("id") or "").strip()
    return NamedServiceProviderSpec(
        provider_id=provider_id,
        bundle_id=str(cfg.get("bundle_id") or "").strip() or None,
        namespace=str(cfg.get("namespace") or namespace or "").strip().lower().rstrip(":") or None,
        namespaces=tuple(str(item).strip().lower().rstrip(":") for item in (cfg.get("namespaces") or ()) if str(item).strip()),
        refs=tuple(str(item).strip() for item in (cfg.get("refs") or ()) if str(item).strip()),
        object_kinds=tuple(str(item).strip() for item in (cfg.get("object_kinds") or ()) if str(item).strip()),
        search_scopes=normalize_search_scopes(
            cfg.get("search_scopes") or cfg.get("searchScopes"),
            default_namespace=str(cfg.get("namespace") or namespace or "").strip().lower().rstrip(":") or None,
        ),
        operations=_normalize_provider_operations(cfg.get("operations")),
        label=str(cfg.get("label") or "").strip() or None,
        description=str(cfg.get("description") or "").strip() or None,
        intro=str(cfg.get("intro") or "").strip(),
        metadata=dict(cfg.get("metadata") or {}),
    )


@dataclass(frozen=True)
class NamedServiceDiscoveryEntry:
    spec: NamedServiceProviderSpec
    endpoint: dict[str, Any] = field(default_factory=dict)
    registered_at: float = 0.0
    expires_at: float = 0.0
    schema: str = NAMED_SERVICE_DISCOVERY_SCHEMA

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "NamedServiceDiscoveryEntry":
        data = dict(value or {})
        return cls(
            spec=NamedServiceProviderSpec.from_dict(data.get("spec") or {}),
            endpoint=dict(data.get("endpoint") or {}),
            registered_at=float(data.get("registered_at") or 0.0),
            expires_at=float(data.get("expires_at") or 0.0),
            schema=str(data.get("schema") or NAMED_SERVICE_DISCOVERY_SCHEMA),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "spec": self.spec.to_dict(),
            "endpoint": dict(self.endpoint or {}),
            "registered_at": self.registered_at,
            "expires_at": self.expires_at,
        }


class RedisNamedServiceDiscovery:
    """Redis-backed named-service discovery table for one tenant/project."""

    def __init__(
        self,
        redis: Any,
        *,
        tenant: str,
        project: str,
        ttl_seconds: int | None = DEFAULT_DISCOVERY_TTL_SECONDS,
    ) -> None:
        self.redis = redis
        self.tenant = str(tenant or "").strip()
        self.project = str(project or "").strip()
        self.ttl_seconds = max(0, int(ttl_seconds if ttl_seconds is not None else DEFAULT_DISCOVERY_TTL_SECONDS))
        self._base = (
            f"kdcube:named_services:{_key_part(self.tenant)}:{_key_part(self.project)}"
        )

    def _provider_uid(self, *, bundle_id: str, provider_id: str) -> str:
        return f"{_key_part(bundle_id)}::{_key_part(provider_id)}"

    def _provider_key(self, uid: str) -> str:
        return f"{self._base}:provider:{uid}"

    def _bundle_provider_prefix(self, bundle_id: str) -> str:
        return f"{self._base}:provider:{_key_part(bundle_id)}::"

    def _all_key(self) -> str:
        return f"{self._base}:providers"

    def _namespace_key(self, namespace: str) -> str:
        return f"{self._base}:namespace:{_key_part(namespace)}"

    async def _installed_bundle_ids(self) -> set[str] | None:
        """The app ids this tenant/project can invoke now, or ``None`` when that is unknown.

        A record whose app is not among them can never be served: the local call
        resolves the provider's app from the same registry and fails with
        "Bundle ... not found". ``None`` (the registry could not be read, or is
        empty) disables every check below, so a registry hiccup never removes a
        live provider.
        """
        try:
            from kdcube_ai_app.infra.plugin.bundle_store import _reserved_bundle_ids, load_registry

            registry = await load_registry(self.redis, self.tenant or None, self.project or None)
            reserved = _reserved_bundle_ids()
        except Exception:
            LOGGER.warning(
                "Named-service discovery could not read the app registry: tenant=%s project=%s",
                self.tenant,
                self.project,
                exc_info=True,
            )
            return None
        installed = {str(bundle_id).strip() for bundle_id in (registry.bundles or {}) if str(bundle_id).strip()}
        # load_registry always merges the example apps and kdcube.admin, so a registry
        # that read no deployed app is never empty; one with nothing beyond those
        # reserved ids is treated as unknown, never as "no app is installed".
        return installed if installed - set(reserved or ()) else None

    @staticmethod
    def _entry_local_bundle_id(entry: NamedServiceDiscoveryEntry) -> str:
        """The app a record calls locally, or "" when it is served some other way."""
        endpoint = entry.endpoint or {}
        if str(endpoint.get("transport") or "bundle_registry").strip() != "bundle_registry":
            return ""
        return str(endpoint.get("bundle_id") or entry.spec.bundle_id or "").strip()

    async def _remove_withdrawn_app(self, entry: NamedServiceDiscoveryEntry, bundle_id: str) -> None:
        provider_key = self._provider_key(
            self._provider_uid(bundle_id=bundle_id, provider_id=entry.spec.provider_id)
        )
        LOGGER.warning(
            "Named-service discovery removes a record of an app that is no longer installed: "
            "tenant=%s project=%s bundle=%s provider=%s provider_key=%s",
            self.tenant,
            self.project,
            bundle_id,
            entry.spec.provider_id,
            provider_key,
        )
        await self._remove_provider_key(provider_key)

    async def prune_withdrawn_apps(
        self,
        installed: set[str] | None = None,
        *,
        keep_bundle_id: str = "",
    ) -> list[str]:
        """Remove every record whose app is no longer installed; return the removed app/provider pairs.

        Records never expire (the TTL defaults to 0), and an app prunes only its own
        withdrawn providers when it registers again. An app that is renamed or removed
        never registers again under its old id, so its records stayed forever and,
        tying with the live provider of the same spec, could win the tie.
        """
        installed = installed if installed is not None else await self._installed_bundle_ids()
        if not installed:
            return []
        keep = str(keep_bundle_id or "").strip()
        removed: list[str] = []
        for entry in await self.providers():
            bundle_id = self._entry_local_bundle_id(entry)
            if bundle_id and bundle_id != keep and bundle_id not in installed:
                await self._remove_withdrawn_app(entry, bundle_id)
                removed.append(f"{bundle_id}::{entry.spec.provider_id}")
        return removed

    async def register_registry(
        self,
        registry: NamedServiceRegistry,
        *,
        bundle_id: str,
        transport: str = "bundle_registry",
        registry_method: str = "named_services",
        ttl_seconds: int | None = None,
    ) -> list[NamedServiceDiscoveryEntry]:
        resolved_bundle_id = str(bundle_id or "").strip()
        if not resolved_bundle_id:
            raise ValueError("named-service discovery registration requires bundle_id")
        providers = registry.providers()
        expected_provider_keys = {
            self._provider_key(
                self._provider_uid(
                    bundle_id=resolved_bundle_id,
                    provider_id=provider.spec.provider_id,
                )
            )
            for provider in providers
        }
        entries: list[NamedServiceDiscoveryEntry] = []
        for provider in providers:
            entry = await self.register_provider(
                provider.spec,
                bundle_id=resolved_bundle_id,
                transport=transport,
                registry_method=registry_method,
                ttl_seconds=ttl_seconds,
            )
            entries.append(entry)
        await self._remove_withdrawn_bundle_providers(
            bundle_id=resolved_bundle_id,
            expected_provider_keys=expected_provider_keys,
        )
        # The registering app has just proved it is alive, even when it was loaded by
        # a path the registry does not list, so only other apps' records are pruned.
        await self.prune_withdrawn_apps(keep_bundle_id=resolved_bundle_id)
        return entries

    async def _remove_provider_key(self, provider_key: str) -> None:
        raw = await self.redis.get(provider_key)
        namespaces: tuple[str, ...] = ()
        if raw:
            try:
                entry = NamedServiceDiscoveryEntry.from_dict(json.loads(_decode(raw)))
                namespaces = tuple(entry.spec.namespaces or ())
            except Exception:
                LOGGER.warning(
                    "Named-service discovery could not decode withdrawn provider record: provider_key=%s",
                    provider_key,
                    exc_info=True,
                )
        for namespace in namespaces:
            await self.redis.srem(self._namespace_key(namespace), provider_key)
        await self.redis.srem(self._all_key(), provider_key)
        await self.redis.delete(provider_key)
        LOGGER.info(
            "Named-service discovery provider withdrawn:\n"
            "  scope: tenant=%s project=%s\n"
            "  provider_key: %s\n"
            "  namespaces:\n%s",
            self.tenant,
            self.project,
            provider_key,
            _report_list(namespaces),
        )

    async def _remove_withdrawn_bundle_providers(
        self,
        *,
        bundle_id: str,
        expected_provider_keys: set[str],
    ) -> None:
        prefix = self._bundle_provider_prefix(bundle_id)
        registered_provider_keys = {
            _decode(value)
            for value in (await self.redis.smembers(self._all_key()) or ())
            if _decode(value).startswith(prefix)
        }
        for provider_key in sorted(registered_provider_keys - expected_provider_keys):
            await self._remove_provider_key(provider_key)

    async def register_provider(
        self,
        spec: NamedServiceProviderSpec,
        *,
        bundle_id: str,
        transport: str = "bundle_registry",
        registry_method: str = "named_services",
        endpoint: Mapping[str, Any] | None = None,
        ttl_seconds: int | None = None,
    ) -> NamedServiceDiscoveryEntry:
        resolved_bundle_id = str(bundle_id or spec.bundle_id or "").strip()
        if not resolved_bundle_id:
            raise ValueError("named-service discovery registration requires bundle_id")
        ttl = max(0, int(ttl_seconds if ttl_seconds is not None else self.ttl_seconds))
        now = time.time()
        endpoint_payload = {
            "transport": str(transport or "bundle_registry").strip() or "bundle_registry",
            "bundle_id": resolved_bundle_id,
            "provider": spec.provider_id,
            "registry_method": str(registry_method or "named_services").strip() or "named_services",
        }
        endpoint_payload.update(dict(endpoint or {}))
        entry = NamedServiceDiscoveryEntry(
            spec=NamedServiceProviderSpec.from_dict({**spec.to_dict(), "bundle_id": resolved_bundle_id}),
            endpoint=endpoint_payload,
            registered_at=now,
            expires_at=now + ttl if ttl > 0 else 0.0,
        )
        uid = self._provider_uid(bundle_id=resolved_bundle_id, provider_id=spec.provider_id)
        provider_key = self._provider_key(uid)
        previous_raw = await self.redis.get(provider_key)
        previous_namespaces: set[str] = set()
        if previous_raw:
            try:
                previous_entry = NamedServiceDiscoveryEntry.from_dict(json.loads(_decode(previous_raw)))
                previous_namespaces = set(previous_entry.spec.namespaces or ())
            except Exception:
                LOGGER.warning(
                    "Named-service discovery could not decode replaced provider record: provider_key=%s",
                    provider_key,
                    exc_info=True,
                )
        current_namespaces = set(entry.spec.namespaces or ())
        for namespace in sorted(previous_namespaces - current_namespaces):
            await self.redis.srem(self._namespace_key(namespace), provider_key)
        await self.redis.set(provider_key, _json_dumps(entry.to_dict()), ex=ttl if ttl > 0 else None)
        await self.redis.sadd(self._all_key(), provider_key)
        if ttl > 0:
            await self.redis.expire(self._all_key(), ttl * 2)
        else:
            await self._persist_if_supported(self._all_key())
        for namespace in entry.spec.namespaces or ():
            ns_key = self._namespace_key(namespace)
            await self.redis.sadd(ns_key, provider_key)
            if ttl > 0:
                await self.redis.expire(ns_key, ttl * 2)
            else:
                await self._persist_if_supported(ns_key)
        LOGGER.info(
            "Named-service discovery provider registered:\n"
            "  scope: tenant=%s project=%s\n"
            "  provider: %s\n"
            "  bundle: %s\n"
            "  namespaces:\n%s\n"
            "  endpoint:\n"
            "    transport: %s\n"
            "    registry_method: %s\n"
            "    redis_key: %s\n"
            "  retention:\n"
            "    ttl_seconds: %s\n"
            "    expires_at: %s\n"
            "  refs:\n%s\n"
            "  object_kinds:\n%s\n"
            "  search_scopes:\n%s\n"
            "  operations:\n%s",
            self.tenant,
            self.project,
            spec.provider_id,
            resolved_bundle_id,
            _report_list(entry.spec.namespaces),
            endpoint_payload.get("transport") or "",
            endpoint_payload.get("registry_method") or "",
            provider_key,
            ttl,
            "persistent" if entry.expires_at <= 0 else entry.expires_at,
            _report_list(entry.spec.refs),
            _report_list(entry.spec.object_kinds),
            _report_list(scope.namespace for scope in (entry.spec.search_scopes or ())),
            _report_list(sorted((entry.spec.operations or {}).keys())),
        )
        return entry

    async def providers(self, *, namespace: str = "") -> list[NamedServiceDiscoveryEntry]:
        keys = await self._provider_keys(namespace=namespace)
        entries: list[NamedServiceDiscoveryEntry] = []
        missing = 0
        for key in keys:
            raw = await self.redis.get(key)
            if not raw:
                missing += 1
                continue
            try:
                entries.append(NamedServiceDiscoveryEntry.from_dict(json.loads(_decode(raw))))
            except Exception:
                LOGGER.warning(
                    "Named-service discovery skipped unreadable provider record: tenant=%s project=%s namespace=%s provider_key=%s",
                    self.tenant,
                    self.project,
                    namespace or "",
                    key,
                    exc_info=True,
                )
                continue
        # This runs per namespace on every discovery pass, so a deployment with
        # a dozen namespaces writes this block several times a minute, six lines
        # at a time, to report that nothing is wrong. A scan that found every
        # record it expected is the normal case and belongs at debug. A scan
        # that came up short is the one worth seeing, and it says so on one line
        # rather than six, because a reader scanning for trouble should not have
        # to read a paragraph to find the number that matters.
        if missing:
            LOGGER.warning(
                "Named-service discovery scan is missing records: "
                "tenant=%s project=%s namespace=%s provider_keys=%s usable=%s missing=%s",
                self.tenant,
                self.project,
                namespace or "<all>",
                len(keys),
                len(entries),
                missing,
            )
        else:
            LOGGER.debug(
                "Named-service discovery provider scan: "
                "tenant=%s project=%s namespace=%s provider_keys=%s usable=%s missing=0",
                self.tenant,
                self.project,
                namespace or "<all>",
                len(keys),
                len(entries),
            )
        return entries

    async def list_entries(self) -> list[NamedServiceDiscoveryEntry]:
        """Return all live provider entries for this tenant/project (canonical read)."""
        return await self.providers()

    async def entries_for_namespace(self, namespace: str) -> list[NamedServiceDiscoveryEntry]:
        """Return live provider entries that own ``namespace`` (canonical read)."""
        return await self.providers(namespace=str(namespace or "").strip().lower().rstrip(":"))

    async def namespace_intros(
        self,
        namespaces: Sequence[str] | None = None,
    ) -> dict[str, dict[str, str]]:
        """Return ``{base_namespace: {"intro","label"}}`` from live discovery entries.

        Canonical read for the ReAct namespace roster: each provider's ``spec.intro``
        (and ``spec.label`` fallback) is mapped to EVERY base namespace it owns
        (e.g. the memory provider owns both ``me`` and ``mem``). Reads only the
        existing ``:providers`` / ``:namespace:{ns}`` sets — no raw key scan.
        """
        wanted = [str(ns).strip().lower().rstrip(":") for ns in (namespaces or ()) if str(ns or "").strip()]
        entries: list[NamedServiceDiscoveryEntry] = []
        if wanted:
            seen: set[tuple[str, str]] = set()
            for ns in wanted:
                for entry in await self.entries_for_namespace(ns):
                    key = (entry.spec.bundle_id or "", entry.spec.provider_id)
                    if key in seen:
                        continue
                    seen.add(key)
                    entries.append(entry)
        else:
            entries = await self.list_entries()
        return intros_from_entries(entries)

    async def resolve(
        self,
        request: NamedServiceRequest,
        *,
        namespace: str = "",
        provider_id: str = "",
    ) -> NamedServiceDiscoveryEntry | None:
        ns = str(namespace or request.namespace or namespace_for_ref(request.object_ref) or "").strip().lower()
        provider = str(provider_id or request.provider or "").strip()
        object_ref = str(request.object_ref or "").strip()
        object_kind = _object_kind_from_request(request)
        candidates = await self.providers(namespace=ns)
        if not candidates and provider:
            candidates = await self.providers()
        filtered: list[NamedServiceDiscoveryEntry] = []
        for entry in candidates:
            spec = entry.spec
            if provider and spec.provider_id != provider:
                continue
            if request.operation and not spec.supports_operation(request.operation):
                continue
            if object_ref and not (spec.matches_ref(object_ref) or namespace_for_ref(object_ref) in set(spec.namespaces or ())):
                continue
            if object_kind and spec.object_kinds and object_kind not in set(spec.object_kinds or ()):
                continue
            filtered.append(entry)
        if filtered:
            installed = await self._installed_bundle_ids()
            if installed:
                live: list[NamedServiceDiscoveryEntry] = []
                for entry in filtered:
                    bundle_id = self._entry_local_bundle_id(entry)
                    if bundle_id and bundle_id not in installed:
                        # Skipped, never removed here: removal waits for a registration
                        # pass (prune_withdrawn_apps), which runs when an app loads and
                        # the registry is whole, so a registry read during startup can
                        # never delete a live provider's record.
                        LOGGER.info(
                            "Named-service discovery skips a record of an app that is not installed: "
                            "tenant=%s project=%s namespace=%s bundle=%s provider=%s",
                            self.tenant,
                            self.project,
                            ns,
                            bundle_id,
                            entry.spec.provider_id,
                        )
                        continue
                    live.append(entry)
                filtered = live
        filtered.sort(key=lambda entry: self._rank(entry, request=request, namespace=ns), reverse=True)
        return filtered[0] if filtered else None

    async def _provider_keys(self, *, namespace: str = "") -> list[str]:
        key = self._namespace_key(namespace) if namespace else self._all_key()
        raw = await self.redis.smembers(key)
        return sorted(_decode(item) for item in (raw or []) if _decode(item))

    async def _persist_if_supported(self, key: str) -> None:
        persist = getattr(self.redis, "persist", None)
        if callable(persist):
            await persist(key)

    def _rank(self, entry: NamedServiceDiscoveryEntry, *, request: NamedServiceRequest, namespace: str) -> tuple[int, int, int, str]:
        spec = entry.spec
        object_ref = str(request.object_ref or "").strip()
        ref_score = spec.match_score(object_ref) if object_ref else 0
        object_kind = _object_kind_from_request(request)
        kind_score = 1 if object_kind and object_kind in set(spec.object_kinds or ()) else 0
        namespace_score = 1 if namespace and namespace in set(spec.namespaces or ()) else 0
        return (ref_score, kind_score, namespace_score + _provider_priority(spec), spec.provider_id)


class ConfiguredNamedServiceDiscovery:
    """In-memory Named Service Discovery view built from explicit provider config."""

    def __init__(
        self,
        provider_configs: list[Mapping[str, Any]] | tuple[Mapping[str, Any], ...],
        *,
        namespace: str = "",
    ) -> None:
        self.namespace = str(namespace or "").strip().lower().rstrip(":")
        self._entries: list[NamedServiceDiscoveryEntry] = []
        for raw in provider_configs or ():
            if not isinstance(raw, Mapping):
                continue
            spec = _spec_from_provider_config(raw, namespace=self.namespace)
            endpoint = {
                "transport": str(raw.get("transport") or "bundle_registry").strip() or "bundle_registry",
                "bundle_id": str(raw.get("bundle_id") or spec.bundle_id or "").strip(),
                "provider": spec.provider_id,
                "operation": str(raw.get("operation") or "named_service").strip() or "named_service",
                "route": str(raw.get("route") or "operations").strip() or "operations",
                "registry_method": str(raw.get("registry_method") or "named_services").strip() or "named_services",
            }
            self._entries.append(
                NamedServiceDiscoveryEntry(
                    spec=spec,
                    endpoint={key: value for key, value in endpoint.items() if value not in (None, "")},
                )
            )

    async def list_entries(self) -> list[NamedServiceDiscoveryEntry]:
        return list(self._entries)

    async def entries_for_namespace(self, namespace: str) -> list[NamedServiceDiscoveryEntry]:
        ns = str(namespace or "").strip().lower().rstrip(":")
        return [entry for entry in self._entries if ns in set(entry.spec.namespaces or ())]

    async def namespace_intros(
        self,
        namespaces: Sequence[str] | None = None,
    ) -> dict[str, dict[str, str]]:
        wanted = {str(ns).strip().lower().rstrip(":") for ns in (namespaces or ()) if str(ns or "").strip()}
        if wanted:
            entries = [
                entry for entry in self._entries
                if wanted & set(entry.spec.namespaces or ())
            ]
        else:
            entries = list(self._entries)
        return intros_from_entries(entries)

    async def resolve(
        self,
        request: NamedServiceRequest,
        *,
        namespace: str = "",
        provider_id: str = "",
    ) -> NamedServiceDiscoveryEntry | None:
        ns = str(namespace or request.namespace or namespace_for_ref(request.object_ref) or self.namespace or "").strip().lower()
        provider = str(provider_id or request.provider or "").strip()
        object_ref = str(request.object_ref or "").strip()
        object_kind = _object_kind_from_request(request)
        filtered: list[NamedServiceDiscoveryEntry] = []
        for entry in self._entries:
            spec = entry.spec
            if provider and spec.provider_id != provider:
                continue
            if request.operation and not spec.supports_operation(request.operation):
                continue
            if ns and ns not in set(spec.namespaces or ()):
                continue
            if object_ref and not (spec.matches_ref(object_ref) or namespace_for_ref(object_ref) in set(spec.namespaces or ())):
                continue
            if object_kind and spec.object_kinds and object_kind not in set(spec.object_kinds or ()):
                continue
            filtered.append(entry)
        filtered.sort(key=lambda entry: self._rank(entry, request=request, namespace=ns), reverse=True)
        return filtered[0] if filtered else None

    def _rank(self, entry: NamedServiceDiscoveryEntry, *, request: NamedServiceRequest, namespace: str) -> tuple[int, int, int, str]:
        spec = entry.spec
        object_ref = str(request.object_ref or "").strip()
        ref_score = spec.match_score(object_ref) if object_ref else 0
        object_kind = _object_kind_from_request(request)
        kind_score = 1 if object_kind and object_kind in set(spec.object_kinds or ()) else 0
        namespace_score = 1 if namespace and namespace in set(spec.namespaces or ()) else 0
        return (ref_score, kind_score, namespace_score + _provider_priority(spec), spec.provider_id)


@contextmanager
def bind_named_service_discovery(discovery: Any):
    token = _DISCOVERY_CV.set(discovery)
    previous_portable_context = _get_portable_context()
    _set_portable_context(_portable_context_for_discovery(discovery))
    try:
        yield discovery
    finally:
        _set_portable_context(previous_portable_context)
        _DISCOVERY_CV.reset(token)


def get_current_named_service_discovery() -> Any:
    value = _DISCOVERY_CV.get()
    if value is not _DISCOVERY_UNSET:
        return value
    restored = _discovery_from_portable_context()
    if restored is not None:
        return restored
    return _discovery_from_request_context()


def _entry_intro_and_label(entry: Any) -> tuple[list[str], str, str]:
    spec = getattr(entry, "spec", None)
    if spec is None and isinstance(entry, Mapping):
        spec = entry.get("spec") or entry
    if spec is None:
        return [], "", ""
    if isinstance(spec, Mapping):
        raw_namespaces = spec.get("namespaces") or ([spec.get("namespace")] if spec.get("namespace") else [])
        intro = str(spec.get("intro") or "").strip()
        label = str(spec.get("label") or "").strip()
    else:
        raw_namespaces = list(getattr(spec, "namespaces", None) or ())
        if not raw_namespaces and getattr(spec, "namespace", None):
            raw_namespaces = [getattr(spec, "namespace")]
        intro = str(getattr(spec, "intro", "") or "").strip()
        label = str(getattr(spec, "label", "") or "").strip()
    namespaces = [namespace_for_ref(ns) or str(ns).strip().lower().rstrip(":") for ns in raw_namespaces if str(ns or "").strip()]
    return [ns for ns in namespaces if ns], intro, label


def intros_from_entries(entries: Sequence[Any]) -> dict[str, dict[str, str]]:
    """Build ``{base_namespace: {"intro","label"}}`` from discovery entries.

    Single mapping implementation shared by every discovery backend's
    ``namespace_intros``: each provider's intro/label is mapped to EVERY base
    namespace it owns.
    """
    out: dict[str, dict[str, str]] = {}
    for entry in entries or ():
        ns_list, intro, label = _entry_intro_and_label(entry)
        if not intro and not label:
            continue
        for namespace in ns_list:
            bucket = out.setdefault(namespace, {})
            if intro and not bucket.get("intro"):
                bucket["intro"] = intro
            if label and not bucket.get("label"):
                bucket["label"] = label
    return out


async def fetch_namespace_intros(
    discovery: Any,
    namespaces: Sequence[str] | None = None,
) -> dict[str, dict[str, str]]:
    """Return ``{base_namespace: {"intro","label"}}`` for discovered providers.

    Thin convenience that delegates to the discovery object's canonical
    ``namespace_intros`` read (the discovery module is the single place that knows
    how to read the registry). Safe to call with ``discovery is None`` (``{}``).
    """
    if discovery is None:
        return {}
    reader = getattr(discovery, "namespace_intros", None)
    if not callable(reader):
        return {}
    try:
        return await reader(namespaces)
    except Exception:
        LOGGER.debug("fetch_namespace_intros failed to query discovery", exc_info=True)
        return {}


async def publish_registry_discovery(
    registry: Any,
    *,
    redis: Any,
    tenant: str,
    project: str,
    bundle_id: str,
    logger: Any = None,
) -> list:
    """Publish the app's complete provider registry for cross-app discovery.

    The single place bundle entrypoints (via ``BaseEntrypoint``) and other callers
    publish a named-service registry. The publication is authoritative for this
    app: provider records omitted from the current registry are withdrawn.
    No-ops only when Redis or tenant/project/app identity is unavailable.
    """
    if redis is None or not tenant or not project or not bundle_id:
        return []
    entries = await RedisNamedServiceDiscovery(redis, tenant=tenant, project=project).register_registry(
        registry,
        bundle_id=bundle_id,
    )
    if logger is not None:
        try:
            logger.log(f"[named_services.discovery] registered providers={len(entries)} bundle={bundle_id}", "INFO")
        except Exception:
            pass
    return entries


__all__ = [
    "DEFAULT_DISCOVERY_TTL_SECONDS",
    "NAMED_SERVICE_DISCOVERY_SCHEMA",
    "ConfiguredNamedServiceDiscovery",
    "NamedServiceDiscoveryEntry",
    "RedisNamedServiceDiscovery",
    "bind_named_service_discovery",
    "fetch_namespace_intros",
    "get_current_named_service_discovery",
    "intros_from_entries",
    "publish_registry_discovery",
]
