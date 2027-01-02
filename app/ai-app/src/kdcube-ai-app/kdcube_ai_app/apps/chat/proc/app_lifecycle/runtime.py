# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable, Iterable
from pathlib import Path
from typing import Any

from kdcube_ai_app.apps.chat.proc.app_deployment.coordinator import (
    app_source_fingerprint,
    deploy_loaded_bundle_app_resources,
    props_fingerprint,
    source_generation_for_spec,
)
from kdcube_ai_app.apps.chat.proc.app_deployment.deprovision import (
    deprovision_loaded_bundle_app_resources,
)
from kdcube_ai_app.apps.chat.proc.app_deployment.delegated_catalog import (
    authoritative_catalog_participant_ids,
    connection_hub_props_with_authoritative_catalog,
    publish_authoritative_delegated_catalog,
)
from kdcube_ai_app.apps.chat.proc.app_deployment.modes import (
    static_widget_runtime_generation,
)
from kdcube_ai_app.apps.chat.proc.app_deployment.storage import renew_version, resolve_app_storage_root
from kdcube_ai_app.apps.chat.proc.app_lifecycle.supervisor import (
    ApplicationLifecycleSupervisor,
    ApplicationPreparation,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.catalog.assembly import (
    CONNECTION_HUB_BUNDLE_ID,
)
from kdcube_ai_app.infra.plugin.app_readiness import (
    ApplicationLifecycleState,
    ApplicationReadinessMode,
    ApplicationReadinessRegistry,
    ServingVersion,
    application_readiness_registry,
    normalize_readiness_mode,
)
from kdcube_ai_app.infra.plugin.authority_discovery import (
    reconcile_authority_discovery,
)
from kdcube_ai_app.infra.plugin.bundle_loader import (
    BundleSpec,
    can_load_beside_another_version,
    evict_bundle_scope,
    invalidate_static_bundle_entrypoint_loads,
    load_bundle_for_deprovision_async,
    load_bundle_manifest,
    preload_bundle_async,
    stop_bundle_background_work,
)
from kdcube_ai_app.infra.plugin.bundle_registry import (
    ADMIN_BUNDLE_ID,
    resolve_git_bundle_entry_async,
    upsert_bundles_async,
)
from kdcube_ai_app.infra.plugin.bundle_refs import get_active_paths
from kdcube_ai_app.infra.plugin.bundle_snapshot import bundle_source_identity, fixed_source_key, prune_snapshots
from kdcube_ai_app.infra.plugin.bundle_store import (
    BundleEntry,
    BundlesRegistry,
    bundle_entry_to_spec,
    get_bundle_props_from_authority,
)
APP_PREPARATION_SCHEMA_VERSION = 1

# How long a replaced version's code stays loaded after the switch, for the calls that still run in it. Not a setting:
# a call that outlives it is told to come back, as after any reload (bundle_loader.evicted_generation_not_ready).
REPLACED_VERSION_GRACE_SECONDS = 60.0
# How often this process says which versions it serves, so that their pages stay (``app_deployment/storage.py`` keeps what
# was used within a day). One touch of a file for each app.
RENEW_SERVED_VERSIONS_SECONDS = 3600.0


def _stable_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), default=str)


def _explicitly_disabled(value: Any) -> bool:
    if isinstance(value, bool):
        return not value
    if isinstance(value, str):
        return value.strip().lower() in {"0", "false", "no", "off", "disabled"}
    return False


def _configured_widget_aliases(props: dict[str, Any] | None) -> list[str]:
    ui = props.get("ui") if isinstance(props, dict) else None
    widgets = ui.get("widgets") if isinstance(ui, dict) else None
    if not isinstance(widgets, dict):
        return []
    aliases: set[str] = set()
    for alias, config in widgets.items():
        normalized = str(alias or "").strip()
        if not normalized:
            continue
        if isinstance(config, dict) and _explicitly_disabled(config.get("enabled", True)):
            continue
        if not isinstance(config, dict) and _explicitly_disabled(config):
            continue
        aliases.add(normalized)
    return sorted(aliases)


async def validate_prepared_application_manifest(
    *,
    application_id: str,
    spec: BundleSpec,
    tenant: str,
    project: str,
    logger: logging.Logger,
    evict: Callable[[BundleSpec], dict[str, int]] = evict_bundle_scope,
) -> None:
    """Prove that this process can discover each configured static UI surface."""
    props = await get_bundle_props_from_authority(
        tenant=tenant,
        project=project,
        bundle_id=application_id,
    ) or {}
    expected_widgets = _configured_widget_aliases(dict(props))
    manifest = load_bundle_manifest(spec, bundle_id=application_id)
    discovered_widgets = sorted({item.alias for item in manifest.ui_widgets})
    missing_widgets = sorted(set(expected_widgets) - set(discovered_widgets))

    if missing_widgets:
        evicted = evict(spec)
        logger.warning(
            "Application manifest mismatch; evicted local caches and retrying discovery: "
            "application=%s expected_widgets=%s discovered_widgets=%s evicted=%s",
            application_id,
            expected_widgets,
            discovered_widgets,
            evicted,
        )
        manifest = load_bundle_manifest(spec, bundle_id=application_id)
        discovered_widgets = sorted({item.alias for item in manifest.ui_widgets})
        missing_widgets = sorted(set(expected_widgets) - set(discovered_widgets))

    if missing_widgets:
        raise RuntimeError(
            "Configured static widget aliases are not declared with @ui_widget: "
            f"application={application_id} missing={missing_widgets} "
            f"configured={expected_widgets} discovered={discovered_widgets} path={spec.path}"
        )


def _readiness_mode(entry: BundleEntry) -> ApplicationReadinessMode:
    service = getattr(entry, "service", None)
    return normalize_readiness_mode(getattr(service, "readiness", None))


def _application_generation(
    *,
    entry: BundleEntry,
    source_fingerprint: str,
    descriptor_props_fingerprint: str,
) -> str:
    payload = {
        "schema_version": APP_PREPARATION_SCHEMA_VERSION,
        "id": entry.id,
        "path": entry.path,
        "module": entry.module,
        "singleton": bool(entry.singleton),
        "repo": entry.repo,
        "ref": entry.ref,
        "subdir": entry.subdir,
        "git_commit": entry.git_commit,
        "source_fingerprint": source_fingerprint,
        "descriptor_props_fingerprint": descriptor_props_fingerprint,
        "runtime_generation": static_widget_runtime_generation(),
    }
    # An activation at a commit is its own generation: two activations of the
    # same mounted tree at different commits must not share one. Added only
    # when set, so entries without it keep the generation they had.
    activation_commit = str(getattr(entry.activation, "commit", None) or "").strip() if entry.activation else ""
    if activation_commit:
        payload["activation_commit"] = activation_commit
    return hashlib.sha256(_stable_json(payload).encode("utf-8")).hexdigest()[:24]


def _version_spec(version: ServingVersion) -> BundleSpec:
    return BundleSpec(
        id=str(version.entry.get("id") or ""),
        path=version.path,
        module=version.entry.get("module"),
        singleton=bool(version.entry.get("singleton")),
    )


class ProcApplicationLifecycle:
    """Process-local app preparation, state publication, and supersession."""

    def __init__(
        self,
        *,
        tenant: str,
        project: str,
        redis: Any,
        pg_pool: Any,
        concurrency: int,
        retry_initial_seconds: float,
        retry_max_seconds: float,
        registry: ApplicationReadinessRegistry = application_readiness_registry,
        logger: logging.Logger | None = None,
    ) -> None:
        self.tenant = str(tenant).strip()
        self.project = str(project).strip()
        self.redis = redis
        self.pg_pool = pg_pool
        self.registry = registry
        self.logger = logger or logging.getLogger(__name__)
        self._reconcile_lock = asyncio.Lock()
        self._catalog_reconcile_lock = asyncio.Lock()
        self._last_registry: BundlesRegistry | None = None
        self._catalog_participants: set[str] = set()
        self._catalog_reconcile_error: Exception | None = None
        self._loaded_sources: dict[str, dict[str, Any]] = {}
        # Each app's files as the last reconcile read them, with the source they were read from.
        self._read_sources: dict[str, tuple[tuple[str, str], str]] = {}
        # Versions that were replaced and wait for their code to be dropped, by app and folder.
        self._replaced: dict[tuple[str, str], tuple[BundleSpec, asyncio.TimerHandle]] = {}
        self._served: dict[str, ServingVersion] = {}
        self._pruning: dict[str, asyncio.Task[None]] = {}
        self._page_storage: dict[str, Path] = {}
        self._renewing: asyncio.Task[None] | None = None
        self._ready_callback: Callable[[ApplicationPreparation], Awaitable[None]] | None = None
        self._authority_discovery_lock = asyncio.Lock()
        self._authority_discovery_registry_revision = 0
        # This process prepares applications, so their loads keep their
        # descriptor Controls current in the background (on_bundle_load).
        from kdcube_ai_app.apps.chat.proc.app_deployment.descriptor_controls import ensure_agent_descriptor_controls
        from kdcube_ai_app.apps.chat.sdk.infra.descriptor_control_ensure import register_descriptor_control_ensure

        register_descriptor_control_ensure(ensure_agent_descriptor_controls)
        self.supervisor = ApplicationLifecycleSupervisor(
            tenant=self.tenant,
            project=self.project,
            registry=registry,
            prepare=self._prepare,
            on_ready=self._notify_ready,
            concurrency=concurrency,
            retry_initial_seconds=retry_initial_seconds,
            retry_max_seconds=retry_max_seconds,
            logger=self.logger,
        )

    def set_ready_callback(
        self,
        callback: Callable[[ApplicationPreparation], Awaitable[None]] | None,
    ) -> None:
        self._ready_callback = callback

    async def _notify_ready(self, preparation: ApplicationPreparation) -> None:
        replaced = self._switch_served_version(preparation.application_id)
        try:
            if self._ready_callback is not None:
                await self._ready_callback(preparation)
        finally:
            if replaced is not None:
                self._drop_later(replaced)
            self._prune_later(preparation.application_id)

    def serving_version(self, application_id: str) -> ServingVersion | None:
        return self.registry.serving_version(
            tenant=self.tenant, project=self.project, application_id=application_id
        )

    def _switch_served_version(self, application_id: str) -> ServingVersion | None:
        """Note the version calls run since READY. Returns the one it replaced, whose background work ends here."""
        now_serving = self.serving_version(application_id)
        before = self._served.pop(application_id, None)
        if now_serving is not None:
            self._served[application_id] = now_serving
        if before is None or (now_serving is not None and now_serving.path == before.path):
            return None
        stopped = stop_bundle_background_work(_version_spec(before))
        invalidate_static_bundle_entrypoint_loads(
            bundle_id=application_id, tenant=self.tenant, project=self.project
        )
        self.logger.info(
            "Application switched to its new version: application=%s from=%s to=%s background_tasks_stopped=%s",
            application_id,
            before.path,
            now_serving.path if now_serving is not None else "<its declared folder>",
            stopped,
        )
        return before

    def _drop_later(self, version: ServingVersion) -> None:
        spec = _version_spec(version)
        key = (spec.id, spec.path)
        self._drop_replaced(*key)
        timer = asyncio.get_running_loop().call_later(REPLACED_VERSION_GRACE_SECONDS, self._drop_replaced, *key)
        self._replaced[key] = (spec, timer)

    def _prune_later(self, application_id: str) -> None:
        """An app that loads a commit of its folder leaves one exported folder per commit: remove the old ones."""
        serving = self.serving_version(application_id)
        if serving is None or serving.source_key[0] != "commit":
            return
        if (before := self._pruning.get(application_id)) is not None:
            before.cancel()
        self._pruning[application_id] = asyncio.create_task(self._prune(application_id))

    async def _prune(self, application_id: str) -> None:
        await asyncio.sleep(REPLACED_VERSION_GRACE_SECONDS)
        try:
            # Every process notes in Redis which folders its calls ran in the last hour. Unread, nothing goes.
            in_use = await get_active_paths(self.redis, tenant=self.tenant, project=self.project, strict=True)
            in_use |= {spec.path for spec in self.serving_specs()}
            removed = await asyncio.to_thread(prune_snapshots, application_id, in_use)
        except Exception:
            self.logger.warning("Old exported versions stay: application=%s", application_id, exc_info=True)
            return
        if removed:
            self.logger.info("Old exported versions removed: application=%s commits=%s", application_id, removed)

    async def _renew_served_versions(self) -> None:
        """Renew the version each app answers with now, the present one while a new one is prepared."""
        for application_id, storage_root in tuple(self._page_storage.items()):
            readiness = self.registry.snapshot(
                tenant=self.tenant, project=self.project, application_id=application_id)
            if readiness is None:
                continue
            generation = readiness.desired_generation if readiness.ready else readiness.serving_generation
            if generation:
                await renew_version(storage_root, generation)

    async def _keep_served_versions(self) -> None:
        while True:
            await asyncio.sleep(RENEW_SERVED_VERSIONS_SECONDS)
            try:
                await self._renew_served_versions()
            except Exception:
                self.logger.warning("Served versions were not renewed", exc_info=True)

    def _drop_replaced(self, application_id: str, path: str | None = None) -> None:
        """Drop the code of an app's replaced versions, or of the one in ``path``. Never of the one it serves."""
        for key in tuple(self._replaced):
            if key[0] != application_id or (path is not None and key[1] != path):
                continue
            spec, timer = self._replaced.pop(key)
            timer.cancel()
            serving = self.serving_version(application_id)
            if serving is None or serving.path != spec.path:
                evict_bundle_scope(spec, drop_sys_modules=True)

    def serving_specs(self) -> list[BundleSpec]:
        """The versions whose code must stay loaded: those that serve, and those replaced a moment ago."""
        return [_version_spec(version) for version in self._served.values()] + [
            spec for spec, _timer in self._replaced.values()
        ]

    def evict_unless_serving(self, spec: BundleSpec) -> dict[str, int]:
        """Drop one version's code for a reload, except when it is the version that goes on answering."""
        serving = self.serving_version(spec.id)
        if serving is not None and serving.path == str(spec.path or ""):
            return {}
        return evict_bundle_scope(spec, drop_sys_modules=True)

    async def versions_kept_serving(
        self,
        registry: BundlesRegistry,
        application_ids: Iterable[str],
        *,
        settings_only: bool = False,
    ) -> set[str]:
        """The apps among these whose present version goes on answering while the new one is prepared.

        Ask before anything of an app is evicted, and hand the answer to ``reconcile``. An app is kept when the version
        it serves lies in a folder of its own and the new one comes from another source, or when the change goes back to
        the version still serving. It is not kept when it runs a sidecar, has its own Python environment or imports its
        own modules by a plain name: those exist once per app, not once per version.

        ``settings_only`` says that nobody asked for a fresh load. An app whose source is the one it serves then keeps
        its code and goes on answering, with the settings as they are now: each call reads them.
        """
        from kdcube_ai_app.apps.chat.sdk.runtime.local_sidecars import has_running_local_sidecar

        kept: set[str] = set()
        for application_id in {str(value).strip() for value in application_ids}:
            entry = (registry.bundles or {}).get(application_id)
            serving = self.serving_version(application_id)
            if entry is None or serving is None or not Path(serving.path).exists():
                continue
            if settings_only and fixed_source_key(entry) == serving.source_key:
                kept.add(application_id)
                continue
            if has_running_local_sidecar(bundle_id=application_id, tenant=self.tenant, project=self.project):
                continue
            if not can_load_beside_another_version(_version_spec(serving)):
                continue
            if fixed_source_key(entry) == serving.source_key:
                snapshot = self.registry.snapshot(
                    tenant=self.tenant, project=self.project, application_id=application_id
                )
                if snapshot is None or snapshot.desired_generation == serving.generation:
                    continue
                if (await self._build_preparation(entry)).generation != serving.generation:
                    continue
            kept.add(application_id)
        return kept

    async def _source_fingerprints(self, entries: list[BundleEntry], *, settings_of: str | None) -> dict[str, str]:
        """Every app's file fingerprint for one reconcile, kept for the next one.

        ``settings_of`` names the only app whose settings changed. Then only its files are read, and the others keep
        the fingerprint of the last reconcile, if their source is still the same one.
        """

        async def one(entry: BundleEntry) -> tuple[tuple[str, str], str]:
            spec = bundle_entry_to_spec(entry)
            source = (str(entry.path or ""), source_generation_for_spec(spec))
            if settings_of is not None and entry.id != settings_of:
                kept = self._read_sources.get(entry.id)
                if kept is not None and kept[0] == source:
                    return kept
            return source, await app_source_fingerprint(spec)

        read = dict(zip((entry.id for entry in entries), await asyncio.gather(*(one(entry) for entry in entries))))
        # A folder that isn't there yet has nothing to keep: it is looked for again the next time.
        self._read_sources = {key: value for key, value in read.items() if value[1] != "unavailable"}
        return {key: fingerprint for key, (_source, fingerprint) in read.items()}

    async def _build_preparation(
        self, entry: BundleEntry, *, source_fingerprint: str | None = None
    ) -> ApplicationPreparation:
        configuration_read = True
        try:
            props = await get_bundle_props_from_authority(
                tenant=self.tenant,
                project=self.project,
                bundle_id=entry.id,
            ) or {}
            props_hash = props_fingerprint(dict(props))
        except Exception:
            self.logger.warning(
                "Could not fingerprint application properties; preparation will retry the authoritative read: "
                "application=%s",
                entry.id,
                exc_info=True,
            )
            props_hash = "unavailable"
            configuration_read = False

        source_hash = source_fingerprint
        if source_hash is None:
            source_hash = await app_source_fingerprint(bundle_entry_to_spec(entry))

        return ApplicationPreparation(
            application_id=entry.id,
            generation=_application_generation(
                entry=entry,
                source_fingerprint=source_hash,
                descriptor_props_fingerprint=props_hash,
            ),
            readiness=_readiness_mode(entry),
            payload=entry,
            configuration_read=configuration_read,
        )

    async def reconcile(
        self,
        registry: BundlesRegistry,
        *,
        force: Iterable[str] | None = None,
        keep_serving: Iterable[str] | None = None,
        settings_of: str | None = None,
    ) -> None:
        """Publish desired state and start, replace, or retain per-app tasks.

        ``keep_serving`` is the answer of ``versions_kept_serving``. A forced app that isn't in it stops answering now.
        For the others the same question is asked here: their settings can have changed without a message.

        ``settings_of`` names the app whose settings changed, when nothing else did. Every app's settings are read as
        always, but only that app's files. Files of another app that were edited in place, without a message, are then
        found by that app's own settings change, by a reload, or at the start.
        """
        async with self._reconcile_lock:
            self._last_registry = registry
            await self._reconcile_delegated_catalog(
                registry,
                reason="application_reconcile",
            )
            entries = [
                entry
                for application_id, entry in (registry.bundles or {}).items()
                if application_id != ADMIN_BUNDLE_ID
            ]
            sources = await self._source_fingerprints(entries, settings_of=settings_of)
            built = await asyncio.gather(
                *(self._build_preparation(entry, source_fingerprint=sources[entry.id]) for entry in entries),
            )
            preparations = {item.application_id: item for item in built}
            forced = {str(value).strip() for value in (force or ()) if str(value).strip()}
            kept = {str(value).strip() for value in (keep_serving or ())}
            kept |= await self.versions_kept_serving(registry, set(self._served) - forced, settings_only=True)
            for application_id in forced - kept:
                self._release_served_version(application_id)
            await self.supervisor.reconcile(preparations, force=forced, keep_serving=kept)
            for application_id in tuple(self._served):
                if self.serving_version(application_id) is None:
                    self._served.pop(application_id, None)

    def _release_served_version(self, application_id: str) -> None:
        """Stop serving an app's version now and drop its code, replaced versions included."""
        released = self.registry.release_serving(
            tenant=self.tenant, project=self.project, application_id=application_id
        )
        self._served.pop(application_id, None)
        self._drop_replaced(application_id)
        if released is not None:
            evict_bundle_scope(_version_spec(released), drop_sys_modules=True)

    async def changed_application_ids(self, registry: BundlesRegistry) -> set[str]:
        """The applications whose source or configuration is not what this process was last asked to prepare.

        One whose configuration can't be read counts as changed."""
        entries = [
            entry
            for application_id, entry in (registry.bundles or {}).items()
            if application_id != ADMIN_BUNDLE_ID
        ]
        built = await asyncio.gather(*(self._build_preparation(entry) for entry in entries))
        changed: set[str] = set()
        for preparation in built:
            snapshot = self.registry.snapshot(
                tenant=self.tenant,
                project=self.project,
                application_id=preparation.application_id,
            )
            if (
                snapshot is None
                or not preparation.configuration_read
                or snapshot.desired_generation != preparation.generation
            ):
                changed.add(preparation.application_id)
        return changed

    async def retire(self, application_id: str, registry: BundlesRegistry) -> None:
        """Retire one application while retaining all sibling lifecycle tasks."""
        async with self._reconcile_lock:
            self._last_registry = registry
            await self._reconcile_delegated_catalog(
                registry,
                reason=f"application_retire:{application_id}",
            )
            self._release_served_version(application_id)
            await self.supervisor.retire(application_id)
            self._loaded_sources.pop(application_id, None)
            self._page_storage.pop(application_id, None)

    async def _reconcile_delegated_catalog(
        self,
        registry: BundlesRegistry,
        *,
        reason: str,
    ) -> None:
        async with self._catalog_reconcile_lock:
            self._catalog_participants = {
                CONNECTION_HUB_BUNDLE_ID
            } if CONNECTION_HUB_BUNDLE_ID in registry.bundles else set()
            try:
                self._catalog_participants = await authoritative_catalog_participant_ids(
                    registry=registry,
                    tenant=self.tenant,
                    project=self.project,
                )
                result = await publish_authoritative_delegated_catalog(
                    registry=registry,
                    tenant=self.tenant,
                    project=self.project,
                    pg_pool=self.pg_pool,
                    redis=self.redis,
                    reason=reason,
                    logger=self.logger,
                )
            except Exception as exc:
                self._catalog_reconcile_error = exc
                self.logger.error(
                    "Delegated catalog reconciliation failed: participants=%s reason=%s error=%s",
                    sorted(self._catalog_participants),
                    reason,
                    exc,
                    exc_info=True,
                )
                return
            self._catalog_reconcile_error = None
            if result is not None:
                self.logger.info(
                    "Delegated catalog reconciled: version=%s created=%s contributors=%s reason=%s",
                    result.version,
                    result.created,
                    sorted(
                        self._catalog_participants.difference(
                            {CONNECTION_HUB_BUNDLE_ID}
                        )
                    ),
                    reason,
                )

    async def deprovision(
        self,
        entry: BundleEntry | dict[str, Any],
        *,
        operation_id: str,
        purge_data: bool,
        quiesce_runtime: Callable[[], Awaitable[dict[str, Any]]] | None = None,
    ) -> dict[str, Any]:
        """Close one app locally, then run its operation-coordinated cleanup hook."""
        bundle_entry = (
            entry if isinstance(entry, BundleEntry) else BundleEntry.model_validate(entry)
        )
        application_id = str(bundle_entry.id or "").strip()
        async with self._reconcile_lock:
            snapshot = self.registry.snapshot(
                tenant=self.tenant,
                project=self.project,
                application_id=application_id,
            )
            if snapshot is None:
                raise KeyError(f"Application {application_id!r} has no active lifecycle state")
            generation = snapshot.desired_generation
            self.registry.transition(
                tenant=self.tenant,
                project=self.project,
                application_id=application_id,
                generation=generation,
                state=ApplicationLifecycleState.DEPROVISIONING,
            )
            await self.supervisor.quiesce(application_id)

            try:
                quiesce_result = (
                    await quiesce_runtime() if quiesce_runtime is not None else {}
                )
                source_value = str(bundle_entry.path or "").strip()
                source_path = Path(source_value) if source_value else None
                if source_path is None or not source_path.exists():
                    raise RuntimeError(
                        f"Installed application source is unavailable: "
                        f"application={application_id} path={source_value!r}"
                    )
                bundle_spec = bundle_entry_to_spec(bundle_entry)
                agentic_spec = BundleSpec(
                    id=application_id,
                    path=bundle_entry.path,
                    module=bundle_entry.module,
                    singleton=bool(bundle_entry.singleton),
                )
                workflow, module = await load_bundle_for_deprovision_async(
                    agentic_spec,
                    bundle_spec,
                    tenant=self.tenant,
                    project=self.project,
                    pg_pool=self.pg_pool,
                    redis=self.redis,
                )
                result = await deprovision_loaded_bundle_app_resources(
                    workflow=workflow,
                    module=module,
                    agentic_spec=agentic_spec,
                    bundle_spec=bundle_spec,
                    tenant=self.tenant,
                    project=self.project,
                    operation_id=operation_id,
                    purge_data=purge_data,
                    pg_pool=self.pg_pool,
                    redis=self.redis,
                )
            except Exception as exc:
                self.registry.transition(
                    tenant=self.tenant,
                    project=self.project,
                    application_id=application_id,
                    generation=generation,
                    state=ApplicationLifecycleState.DEPROVISION_FAILED,
                    error=exc,
                )
                raise

            self._loaded_sources.pop(application_id, None)
            self._page_storage.pop(application_id, None)
            served = self._served.pop(application_id, None)
            self._drop_replaced(application_id)
            if served is not None:
                evict_bundle_scope(_version_spec(served), drop_sys_modules=True)
            return {**result, "quiesce": quiesce_result}

    async def retry(self, application_id: str) -> None:
        if self._last_registry is None:
            raise RuntimeError("Application lifecycle has not received a registry snapshot")
        normalized_id = str(application_id or "").strip()
        if normalized_id not in (self._last_registry.bundles or {}):
            raise KeyError(f"Application {normalized_id!r} is not configured")
        kept = await self.versions_kept_serving(self._last_registry, {normalized_id})
        await self.reconcile(self._last_registry, force={normalized_id}, keep_serving=kept)

    def loaded_source_diagnostic(self, application_id: str) -> dict[str, Any] | None:
        source = self._loaded_sources.get(str(application_id or "").strip())
        return copy.deepcopy(source) if source is not None else None

    async def _resolve_entry(self, entry: BundleEntry) -> tuple[BundleEntry, dict[str, Any]]:
        resolved = await resolve_git_bundle_entry_async(
            entry.id,
            entry.model_dump(mode="python", exclude_none=True),
            source="application.preparation",
        )
        resolved_entry = BundleEntry.model_validate(resolved)
        # The model carries the mounted path behind a snapshot, so the deploy
        # side names the app by its declared location (source_generation_for_spec).
        # The registry also keeps the `source` block naming what loads, so a
        # later reader can say which commit this process imported.
        registry_entry = {
            **resolved_entry.model_dump(mode="python", exclude_none=True),
            **{key: resolved[key] for key in ("mounted_path", "source") if resolved.get(key) is not None},
        }
        await upsert_bundles_async(
            {entry.id: registry_entry},
            None,
            resolve_git=False,
            source="application.preparation.resolved",
        )
        return resolved_entry, bundle_source_identity(
            resolved.get("source"),
            entry=registry_entry,
        )

    async def _prepare(self, preparation: ApplicationPreparation) -> None:
        entry = preparation.payload
        if not isinstance(entry, BundleEntry):
            entry = BundleEntry.model_validate(entry)
        resolved_entry, source_identity = await self._resolve_entry(entry)
        if (
            self._catalog_reconcile_error is not None
            and resolved_entry.id in self._catalog_participants
        ):
            if self._last_registry is not None:
                await self._reconcile_delegated_catalog(
                    self._last_registry,
                    reason=f"application_prepare_retry:{resolved_entry.id}",
                )
        if (
            self._catalog_reconcile_error is not None
            and resolved_entry.id in self._catalog_participants
        ):
            raise RuntimeError(
                "Delegated catalog is not ready for "
                f"{resolved_entry.id}: {self._catalog_reconcile_error}"
            ) from self._catalog_reconcile_error
        if not str(resolved_entry.path or "").strip() or not Path(resolved_entry.path).exists():
            raise RuntimeError(
                f"Application source is not materialized: application={resolved_entry.id} "
                f"path={resolved_entry.path!r}"
            )

        # A version replaced a moment ago is wanted again: load it afresh, before its timer would drop it.
        self._drop_replaced(resolved_entry.id, resolved_entry.path)
        bundle_spec = bundle_entry_to_spec(resolved_entry)
        spec = BundleSpec(
            id=resolved_entry.id,
            path=resolved_entry.path,
            module=resolved_entry.module,
            singleton=bool(resolved_entry.singleton),
        )
        workflow, module = await preload_bundle_async(
            spec,
            bundle_spec,
            tenant=self.tenant,
            project=self.project,
            pg_pool=self.pg_pool,
            redis=self.redis,
        )
        await validate_prepared_application_manifest(
            application_id=resolved_entry.id,
            spec=spec,
            tenant=self.tenant,
            project=self.project,
            logger=self.logger,
            evict=self.evict_unless_serving,
        )
        effective_props_transform = None
        if resolved_entry.id == CONNECTION_HUB_BUNDLE_ID:

            async def _effective_props_transform(
                effective_props: dict[str, Any],
            ) -> dict[str, Any]:
                if self._last_registry is None:
                    raise RuntimeError(
                        "Application lifecycle has no registry for delegated catalog assembly"
                    )
                return await connection_hub_props_with_authoritative_catalog(
                    effective_props,
                    registry=self._last_registry,
                    tenant=self.tenant,
                    project=self.project,
                    pg_pool=self.pg_pool,
                    redis=self.redis,
                )

            effective_props_transform = _effective_props_transform

        await deploy_loaded_bundle_app_resources(
            workflow=workflow,
            module=module,
            agentic_spec=spec,
            bundle_spec=bundle_spec,
            tenant=self.tenant,
            project=self.project,
            pg_pool=self.pg_pool,
            redis=self.redis,
            application_generation=preparation.generation,
            source_identity=source_identity,
            effective_props_transform=effective_props_transform,
        )
        storage_root = await resolve_app_storage_root(
            spec=bundle_spec, tenant=self.tenant, project=self.project, ensure=False)
        if storage_root is not None:
            self._page_storage[resolved_entry.id] = storage_root
            if self._renewing is None:
                self._renewing = asyncio.create_task(self._keep_served_versions())
        self._loaded_sources[resolved_entry.id] = {
            "source": source_identity,
            "source_generation": source_generation_for_spec(bundle_spec),
            "application_generation": preparation.generation,
            "path": resolved_entry.path,
        }
        # This process's request path, peer calls and Data Bus run what it imported here.
        pinned = bool(source_identity.get("mounted_path") and source_identity.get("commit"))
        self.registry.record_prepared_source(
            tenant=self.tenant,
            project=self.project,
            application_id=resolved_entry.id,
            generation=preparation.generation,
            path=resolved_entry.path if pinned else None,
            commit=str(source_identity.get("commit")) if pinned else None,
        )
        source_key = fixed_source_key(entry)
        if source_key is not None:
            self.registry.record_prepared_version(
                tenant=self.tenant,
                project=self.project,
                application_id=resolved_entry.id,
                version=ServingVersion(
                    generation=preparation.generation,
                    source_key=source_key,
                    entry=resolved_entry.model_dump(mode="python", exclude_none=True),
                ),
            )

    async def wait_for_current(self) -> None:
        await self.supervisor.wait_for_current()

    async def publish_authority_discovery_change(
        self,
        registry: BundlesRegistry,
    ) -> None:
        """Publish authority manifests at the registry-change boundary."""

        async with self._authority_discovery_lock:
            self._authority_discovery_registry_revision += 1
            await reconcile_authority_discovery(
                registry=registry,
                tenant=self.tenant,
                project=self.project,
                redis=self.redis,
                source_revision=self._authority_discovery_registry_revision,
                invalidate_on_failure=True,
                logger=self.logger,
            )

    async def shutdown(self) -> None:
        # Background work the applications scheduled from on_bundle_load ends
        # with the process, bounded, before preparation itself is cancelled.
        from kdcube_ai_app.infra.plugin.bundle_loader import cancel_bundle_background_tasks

        for _spec, timer in self._replaced.values():
            timer.cancel()
        self._replaced.clear()
        for task in self._pruning.values():
            task.cancel()
        if self._renewing is not None:
            self._renewing.cancel()
        await cancel_bundle_background_tasks(tenant=self.tenant, project=self.project)
        await self.supervisor.shutdown()
