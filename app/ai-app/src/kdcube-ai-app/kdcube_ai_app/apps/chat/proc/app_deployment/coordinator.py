# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

from __future__ import annotations

import asyncio
import copy
import hashlib
import inspect
import json
import pathlib
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Mapping

from kdcube_ai_app.apps.chat.proc.app_deployment.models import (
    AppStaticSurfaceManifest,
    DeployedWidgetSurface,
)
from kdcube_ai_app.apps.chat.proc.app_deployment.modes import (
    static_widget_deployment_enabled,
    static_widget_runtime_generation,
)
from kdcube_ai_app.apps.chat.proc.app_deployment.policy import (
    is_bundle_enabled,
    is_widget_enabled,
    static_widget_config,
    static_widget_explicitly_disabled,
)
from kdcube_ai_app.apps.chat.proc.app_deployment.storage import (
    app_resources_signature_path,
    deployment_directory,
    deployment_manifest_ready,
    deployment_signature_path,
    keep_recent_versions,
    load_deployment_manifest,
    recorded_pages,
    renew_version,
    resolve_app_storage_root,
    write_deployment_manifest,
)
from kdcube_ai_app.apps.chat.sdk.config import get_settings
from kdcube_ai_app.apps.chat.sdk.runtime.agent_capability_control import LOADED_GENERATION_IS_CURRENT
from kdcube_ai_app.infra.plugin import ui_pages
from kdcube_ai_app.infra.plugin.bundle_loader import (
    BundleSpec,
    apply_bundle_overrides,
    apply_widget_overrides,
    discover_bundle_interface_manifest,
    preload_bundle_async,
    provider_surface_auth,
)
from kdcube_ai_app.infra.plugin.bundle_once import run_once_for_shared_bundle_storage
from kdcube_ai_app.infra.plugin.bundle_store import (
    bundle_entry_to_spec,
    get_bundle_props_from_authority,
)
from kdcube_ai_app.infra.service_hub.inventory import AgentLogger

DEPLOYMENT_SCHEMA_VERSION = 1


def _stable_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), default=str)


def props_fingerprint(props: Mapping[str, Any] | None) -> str:
    return hashlib.sha256(_stable_json(dict(props or {})).encode("utf-8")).hexdigest()


def _declared_activation_commit(spec: Any) -> str:
    commit = getattr(spec, "activation_commit", None)
    if not commit:
        commit = getattr(getattr(spec, "activation", None), "commit", None)
    return str(commit or "").strip()


def source_generation_for_spec(spec: Any) -> str:
    """The app's source generation from its declared coordinates.

    Every process computes the same value from the registry entry alone, on
    the deploy side and on any serving process (once a pinned
    app's widget was refused as ``deployment_manifest_mismatch`` because the
    deploy side hashed the snapshot path the activation loaded and the serving
    side the declared path). The location is the declared one (``mounted_path``
    when ``path`` is a snapshot), and a declared ``activation.commit`` joins the
    payload. An app without a pin keeps the generation it had.

    A commit that arrives only in a reload request (``kdcube bundle reload
    --commit`` without a descriptor pin) is not in the descriptor, so only a
    process whose lifecycle prepared that activation knows it
    (``_serving_source_generation`` reads that record). That is acceptable:
    such an activation is not durable, and a durable pin is written to the
    descriptor as the full commit.
    """
    payload = {
        "id": str(getattr(spec, "id", "") or ""),
        "path": str(getattr(spec, "mounted_path", "") or getattr(spec, "path", "") or ""),
        "module": str(getattr(spec, "module", "") or ""),
        "singleton": bool(getattr(spec, "singleton", False)),
        "repo": str(getattr(spec, "repo", "") or ""),
        "ref": str(getattr(spec, "ref", "") or ""),
        "subdir": str(getattr(spec, "subdir", "") or ""),
        "git_commit": str(getattr(spec, "git_commit", "") or ""),
    }
    activation_commit = _declared_activation_commit(spec)
    if activation_commit:
        payload["activation_commit"] = activation_commit
    return hashlib.sha256(_stable_json(payload).encode("utf-8")).hexdigest()[:24]


def _app_source_fingerprint_sync(spec: Any) -> str:
    root = pathlib.Path(str(getattr(spec, "path", "") or ""))
    if not root.is_dir():
        return "unavailable"
    ignored_dirs = {
        ".git",
        ".vite",
        ".vite-temp",
        "__pycache__",
        "build",
        "dist",
        "node_modules",
    }
    sha = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        try:
            relative = path.relative_to(root)
        except ValueError:
            continue
        if any(part in ignored_dirs for part in relative.parts) or path.is_dir():
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        sha.update(relative.as_posix().encode("utf-8"))
        sha.update(b"\0")
        sha.update(str(stat.st_size).encode("ascii"))
        sha.update(b"\0")
        sha.update(str(stat.st_mtime_ns).encode("ascii"))
        sha.update(b"\n")
    return sha.hexdigest()


def mark_loaded_generation(workflow: Any, *, signature_path: pathlib.Path, generation: str) -> None:
    """Let the app's code ask whether it is still the current generation.

    The shared resource signature holds the generation the app's latest
    deployment reconciled. A reload imports the app's modules again, so its
    entrypoint is a new class; the mark is set on the class, which every
    instance of this generation shares and the next generation doesn't. An
    instance that outlived a reload (a turn still running on it) then answers
    False, even when only code changed and its props equal the authority's.
    """

    async def is_current() -> bool:
        try:
            current = await asyncio.to_thread(signature_path.read_text, encoding="utf-8")
        except OSError:
            return False
        return current.strip() == generation

    try:
        setattr(type(workflow), LOADED_GENERATION_IS_CURRENT, staticmethod(is_current))
    except (AttributeError, TypeError):
        pass  # a class that refuses attributes keeps the props comparison only


async def app_source_fingerprint(spec: Any) -> str:
    """Fingerprint app source without walking the tree on proc's event loop."""
    return await asyncio.to_thread(_app_source_fingerprint_sync, spec)


def _deep_merge_props(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(dict(base or {}))
    for key, value in dict(override or {}).items():
        if isinstance(value, Mapping) and isinstance(out.get(key), Mapping):
            out[key] = _deep_merge_props(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def _policy_values(value: Any) -> list[str]:
    if isinstance(value, str):
        return [item for item in value.replace(",", " ").split() if item]
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def _manifest_auth_policy(auth: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Keep only fields consumed by the request-time authorization check."""
    if not isinstance(auth, Mapping):
        return None
    authority_id = str(auth.get("authority_id") or auth.get("authority") or "").strip()
    grants = _policy_values(
        auth.get("grants") or auth.get("scopes") or auth.get("required_grants")
    )
    projected: dict[str, Any] = {}
    if authority_id:
        projected["authority_id"] = authority_id
    if grants:
        projected["grants"] = grants
    return projected or None


def apply_effective_props(workflow: Any, descriptor_props: Mapping[str, Any]) -> dict[str, Any]:
    defaults = copy.deepcopy(getattr(workflow, "bundle_props_defaults", None) or {})
    if not defaults:
        defaults = copy.deepcopy(getattr(workflow, "bundle_props", None) or {})
    merger = getattr(workflow, "_deep_merge_props", None)
    effective = (
        merger(defaults, dict(descriptor_props))
        if callable(merger)
        else _deep_merge_props(defaults, descriptor_props)
    )
    try:
        setattr(workflow, "bundle_props", effective)
    except Exception:
        return effective
    for hook_name in ("_apply_bundle_props_overrides", "_sync_runtime_ctx_bundle_props"):
        hook = getattr(workflow, hook_name, None)
        if callable(hook):
            hook()
    return dict(getattr(workflow, "bundle_props", None) or effective)


async def effective_props_now(
    workflow: Any,
    *,
    tenant: str,
    project: str,
    bundle_id: str,
    transform: Callable[[dict[str, Any]], Mapping[str, Any] | Awaitable[Mapping[str, Any]]] | None = None,
) -> dict[str, Any]:
    """The application's effective props as the authority holds them right now.

    The authority's props, merged with the application's code defaults through
    its loaded ``workflow``, then the application's own ``transform`` when it
    has one. A deployment and an on-demand publication read props this one way.
    """
    fresh = await get_bundle_props_from_authority(tenant=tenant, project=project, bundle_id=bundle_id) or {}
    reread = apply_effective_props(workflow, fresh)
    if transform is not None:
        transformed = transform(copy.deepcopy(reread))
        if inspect.isawaitable(transformed):
            transformed = await transformed
        if not isinstance(transformed, Mapping):
            raise TypeError("effective_props_transform must return a mapping")
        reread = apply_effective_props(workflow, transformed)
    return reread


def select_hook_kwargs(hook: Any, provided: dict[str, Any]) -> dict[str, Any]:
    try:
        signature = inspect.signature(hook)
    except (TypeError, ValueError):
        return {}
    if any(param.kind is inspect.Parameter.VAR_KEYWORD for param in signature.parameters.values()):
        return provided
    return {name: value for name, value in provided.items() if name in signature.parameters}


async def _invoke_on_app_deploy(
    *,
    workflow: Any,
    module: Any,
    bundle_spec: Any,
    agentic_spec: BundleSpec,
    storage_root: Any,
    tenant: str,
    project: str,
    props: dict[str, Any],
    pg_pool: Any,
    redis: Any,
    logger: AgentLogger,
    reread_props: Callable[[], Awaitable[dict[str, Any]]] | None = None,
) -> None:
    hook = getattr(workflow, "on_app_deploy", None)
    if not callable(hook):
        hook = getattr(module, "on_app_deploy", None)
    if not callable(hook):
        return
    if not inspect.iscoroutinefunction(hook):
        raise TypeError("bundle on_app_deploy hook must be declared with async def")
    kwargs = {
        "bundle_spec": bundle_spec,
        "agentic_spec": agentic_spec,
        "storage_root": storage_root,
        "tenant": tenant,
        "project": project,
        "props": copy.deepcopy(props),
        "pg_pool": pg_pool,
        "redis": redis,
        "logger": logger,
        "reread_props": reread_props,
    }
    await hook(**select_hook_kwargs(hook, kwargs))


STATIC_SURFACES_OPERATION = "app-deploy-static-surfaces"


def _page_relpath(page: str, build_signature: str | None) -> str:
    """The folder this version's page is built into. A page the SDK doesn't build lies where its app puts it."""
    return ui_pages.page_relpath(page, build_signature) if build_signature else ui_pages.earlier_relpath(page)


def _as_built_sync(storage_root: pathlib.Path, manifest: AppStaticSurfaceManifest) -> AppStaticSurfaceManifest:
    """The record with the folders that are there: an app with its own build step may still fill ``ui/``."""

    def found(page: str, relpath: str | None) -> str | None:
        earlier = ui_pages.earlier_relpath(page)
        if not ui_pages.has_page(storage_root, relpath) and ui_pages.has_page(storage_root, earlier):
            return earlier
        return relpath

    return manifest.model_copy(update={
        "main_view_relpath": found(ui_pages.MAIN_PAGE, manifest.main_view_relpath),
        "widgets": {
            alias: widget.model_copy(update={
                "artifact_relpath": found(ui_pages.widget_page(alias), widget.artifact_relpath)})
            for alias, widget in manifest.widgets.items()
        },
    })


def _main_view_relpath_sync(workflow: Any) -> str | None:
    compute_signature = getattr(workflow, "compute_ui_main_view_signature", None)
    signature = compute_signature() if callable(compute_signature) else None
    return ui_pages.page_relpath(ui_pages.MAIN_PAGE, signature) if signature else None


def _surface_projection_sync(
    *,
    workflow: Any,
    bundle_id: str,
    props: dict[str, Any],
) -> tuple[bool, list[str], dict[str, DeployedWidgetSurface]]:
    discovered = discover_bundle_interface_manifest(workflow, bundle_id=bundle_id)
    bundle_manifest = apply_bundle_overrides(discovered, props)
    widgets: dict[str, DeployedWidgetSurface] = {}
    for raw_widget in discovered.ui_widgets:
        widget = apply_widget_overrides(raw_widget, props)
        static_cfg = None
        if not static_widget_explicitly_disabled(props, widget_alias=widget.alias):
            static_cfg = static_widget_config(props, widget_alias=widget.alias)
        build_signature = None
        if static_cfg is not None:
            compute_signature = getattr(workflow, "compute_ui_widget_signature", None)
            if callable(compute_signature):
                build_signature = compute_signature(widget.alias)
        widgets[widget.alias] = DeployedWidgetSurface(
            alias=widget.alias,
            method_name=widget.method_name,
            icon=dict(widget.icon or {}),
            user_types=list(widget.user_types),
            roles=list(widget.roles),
            auth=_manifest_auth_policy(
                provider_surface_auth(props, "widget", alias=widget.alias)
            ),
            enabled=is_widget_enabled(props, widget),
            static=static_cfg is not None,
            artifact_relpath=(
                _page_relpath(ui_pages.widget_page(widget.alias), build_signature) if static_cfg is not None else None
            ),
            build_signature=build_signature,
        )
    return is_bundle_enabled(props), list(bundle_manifest.allowed_roles), widgets


async def _surface_projection(
    *,
    workflow: Any,
    bundle_id: str,
    props: dict[str, Any],
) -> tuple[bool, list[str], dict[str, DeployedWidgetSurface]]:
    return await asyncio.to_thread(
        _surface_projection_sync,
        workflow=workflow,
        bundle_id=bundle_id,
        props=props,
    )


async def deploy_loaded_bundle_app_resources(
    *,
    workflow: Any,
    module: Any,
    agentic_spec: BundleSpec,
    bundle_spec: Any,
    tenant: str,
    project: str,
    pg_pool: Any = None,
    redis: Any = None,
    application_generation: str | None = None,
    source_identity: Mapping[str, Any] | None = None,
    effective_props_transform: Callable[
        [dict[str, Any]], Awaitable[Mapping[str, Any]] | Mapping[str, Any]
    ]
    | None = None,
) -> AppStaticSurfaceManifest | None:
    """Reconcile the resources required by one desired app generation.

    ``on_app_deploy`` is the app-level resource barrier. Deployed static UI is
    one participant in that barrier and is skipped when its delivery mode is
    disabled; non-UI app resources still reconcile.
    """

    bundle_id = str(getattr(bundle_spec, "id", None) or agentic_spec.id).strip()
    descriptor_props = await get_bundle_props_from_authority(
        tenant=tenant,
        project=project,
        bundle_id=bundle_id,
    ) or {}
    effective_props = apply_effective_props(workflow, descriptor_props)
    if effective_props_transform is not None:
        transformed = effective_props_transform(copy.deepcopy(effective_props))
        if inspect.isawaitable(transformed):
            transformed = await transformed
        if not isinstance(transformed, Mapping):
            raise TypeError("effective_props_transform must return a mapping")
        effective_props = apply_effective_props(workflow, transformed)
    storage_root = await resolve_app_storage_root(
        spec=bundle_spec,
        tenant=tenant,
        project=project,
        ensure=True,
    )
    if storage_root is None:
        raise RuntimeError(f"Bundle storage is unavailable for app deployment: {bundle_id}")

    logger = AgentLogger("bundle.on_app_deploy", getattr(getattr(workflow, "config", None), "log_level", "INFO"))
    source_generation = source_generation_for_spec(bundle_spec)
    stable_source_identity = copy.deepcopy(dict(source_identity or {}))
    descriptor_props_hash = props_fingerprint(descriptor_props)
    source_fingerprint = await app_source_fingerprint(bundle_spec)
    resource_generation = hashlib.sha256(
        _stable_json(
            {
                "schema_version": DEPLOYMENT_SCHEMA_VERSION,
                "tenant": tenant,
                "project": project,
                "bundle_id": bundle_id,
                "source_generation": source_generation,
                "source": stable_source_identity,
                "app_source_fingerprint": source_fingerprint,
                "props_fingerprint": descriptor_props_hash,
                "runtime_generation": static_widget_runtime_generation(),
            }
        ).encode("utf-8")
    ).hexdigest()
    mark_loaded_generation(
        workflow, signature_path=app_resources_signature_path(storage_root), generation=resource_generation)
    settings = get_settings()
    lock_ttl = max(
        900,
        int(settings.PLATFORM.APPLICATIONS.BUNDLES_PRELOAD_LOCK_TTL_SECONDS),
        int(settings.PLATFORM.APPLICATIONS.BUNDLES_PRELOAD_BUNDLE_LOCK_TTL_SECONDS),
    )

    async def _reread_effective_props() -> dict[str, Any]:
        """The effective props as the authority holds them right now.

        Offered to hooks that publish shared state under a lock: the props may
        have moved between this reconcile reading them and the hook acquiring
        that lock.
        """
        return await effective_props_now(workflow, tenant=tenant, project=project, bundle_id=bundle_id,
                                         transform=effective_props_transform)

    async def _deploy_app_resources() -> None:
        await _invoke_on_app_deploy(
            workflow=workflow,
            module=module,
            bundle_spec=bundle_spec,
            agentic_spec=agentic_spec,
            storage_root=storage_root,
            tenant=tenant,
            project=project,
            props=effective_props,
            pg_pool=pg_pool,
            redis=redis,
            logger=logger,
            reread_props=_reread_effective_props,
        )
        # The application's agents' shared descriptor Controls, published
        # from the props re-read under this lock (never a user's sync).
        from kdcube_ai_app.apps.chat.proc.app_deployment.descriptor_controls import (
            DescriptorControlRefused,
            publish_agent_descriptor_controls,
        )

        # An unreachable Hub retries in the background and never holds the
        # application back; a refusal fails this phase, so no generation is
        # recorded as done with an unpublished descriptor.
        try:
            await publish_agent_descriptor_controls(
                workflow=workflow, tenant=tenant, project=project, bundle_id=bundle_id,
                props=await _reread_effective_props(), redis=redis, pg_pool=pg_pool, logger=logger,
                storage_root=storage_root, reread=_reread_effective_props)
        except DescriptorControlRefused:
            raise
        except Exception as exc:  # noqa: BLE001 - e.g. the publication lock: the next deployment or sync publishes
            logger.log(f"[bundle.deploy.descriptor-controls] skipped bundle={bundle_id}: {type(exc).__name__}",
                       "WARNING")

    await run_once_for_shared_bundle_storage(
        storage_root=storage_root,
        operation="app-deploy-resources",
        signature_path=app_resources_signature_path(storage_root),
        signature=resource_generation,
        ready=lambda: True,
        action=_deploy_app_resources,
        logger=logger,
        owner_metadata={
            "kind": "app-resources",
            "bundle_id": bundle_id,
            "tenant": tenant,
            "project": project,
        },
        lock_wait_seconds=float(lock_ttl),
        lock_ttl_seconds=float(lock_ttl),
        allow_existing_on_timeout=False,
        log_prefix="[bundle.deploy.resources]",
    )

    if not static_widget_deployment_enabled():
        return None

    return await _reconcile_static_surfaces(
        workflow=workflow,
        bundle_spec=bundle_spec,
        bundle_id=bundle_id,
        tenant=tenant,
        project=project,
        descriptor_props=descriptor_props,
        effective_props=effective_props,
        storage_root=storage_root,
        logger=logger,
        source_generation=source_generation,
        source_identity=stable_source_identity,
        application_generation=application_generation,
        source_fingerprint=source_fingerprint,
        descriptor_props_hash=descriptor_props_hash,
        lock_ttl=lock_ttl,
    )


async def _reconcile_static_surfaces(
    *,
    workflow: Any,
    bundle_spec: Any,
    bundle_id: str,
    tenant: str,
    project: str,
    descriptor_props: dict[str, Any],
    effective_props: dict[str, Any],
    storage_root: pathlib.Path,
    logger: AgentLogger,
    source_generation: str,
    source_identity: dict[str, Any],
    application_generation: str | None,
    source_fingerprint: str,
    descriptor_props_hash: str,
    lock_ttl: int,
) -> AppStaticSurfaceManifest | None:
    bundle_enabled, bundle_allowed_roles, widgets = await _surface_projection(
        workflow=workflow,
        bundle_id=bundle_id,
        props=effective_props,
    )
    signature_payload = {
        "schema_version": DEPLOYMENT_SCHEMA_VERSION,
        "tenant": tenant,
        "project": project,
        "bundle_id": bundle_id,
        "source_generation": source_generation,
        "source": source_identity,
        "application_generation": application_generation,
        "props_fingerprint": descriptor_props_hash,
        "bundle_enabled": bundle_enabled,
        "bundle_allowed_roles": bundle_allowed_roles,
        "main_view_relpath": await asyncio.to_thread(_main_view_relpath_sync, workflow),
        "widgets": {alias: surface.model_dump(mode="json") for alias, surface in sorted(widgets.items())},
    }
    deployment_signature = hashlib.sha256(
        _stable_json(
            {
                **signature_payload,
                "app_source_fingerprint": source_fingerprint,
                "runtime_generation": static_widget_runtime_generation(),
            }
        ).encode("utf-8")
    ).hexdigest()
    manifest = AppStaticSurfaceManifest(
        **signature_payload,
        deployment_signature=deployment_signature,
        generated_at=datetime.now(timezone.utc).isoformat(),
    )
    async def _deploy() -> None:
        logger.log(
            f"[bundle.deploy.ui] start: bundle={bundle_id} tenant={tenant} project={project}",
            level="INFO",
        )
        ensure_ui_build = getattr(workflow, "_ensure_ui_build", None)
        if callable(ensure_ui_build):
            result = ensure_ui_build()
            if inspect.isawaitable(result):
                await result
        # Last: whoever reads this record finds every page it names.
        await write_deployment_manifest(storage_root, await asyncio.to_thread(_as_built_sync, storage_root, manifest))
        logger.log(
            f"[bundle.deploy.ui] done: bundle={bundle_id} tenant={tenant} project={project} "
            f"widgets={sorted(widgets)} signature={deployment_signature[:12]}",
            level="INFO",
        )
        removed = await keep_recent_versions(storage_root, application_generation)
        if removed:
            logger.log(f"[bundle.deploy.ui] older versions removed: bundle={bundle_id} {removed}", level="INFO")

    async def _deployment_ready() -> bool:
        return await deployment_manifest_ready(
            storage_root,
            application_generation=application_generation,
            expected_signature=deployment_signature,
        )

    # Before the look whether it is there: a clean-up that runs now leaves it alone.
    await renew_version(storage_root, application_generation)
    await run_once_for_shared_bundle_storage(
        storage_root=storage_root,
        operation=STATIC_SURFACES_OPERATION,
        signature_path=deployment_signature_path(storage_root, application_generation),
        signature=deployment_signature,
        ready=_deployment_ready,
        action=_deploy,
        logger=logger,
        owner_metadata={
            "kind": "app-deployment",
            "bundle_id": bundle_id,
            "tenant": tenant,
            "project": project,
        },
        lock_wait_seconds=float(lock_ttl),
        lock_ttl_seconds=float(lock_ttl),
        allow_existing_on_timeout=False,
        log_prefix="[bundle.deploy]",
    )
    deployed = await load_deployment_manifest(storage_root, application_generation or "unversioned")
    if deployed is not None:
        await _serve_earlier_servers(
            storage_root=storage_root, pages=recorded_pages(deployed), bundle_id=bundle_id, logger=logger, lock_ttl=lock_ttl)
    return deployed


async def _serve_earlier_servers(
    *, storage_root: pathlib.Path, pages: dict[str, str], bundle_id: str, logger: AgentLogger, lock_ttl: int
) -> None:
    """A server from before pages had folders of their own may run beside this one, or come back: give it the files.

    At every preparation, because such a server empties its folder when it builds. Nothing to do costs one look.
    """
    async def _lay() -> None:
        refused = await asyncio.to_thread(ui_pages.lay_beside_earlier_pages, storage_root, pages)
        if refused:
            logger.log(f"[bundle.deploy.ui] files of an earlier server stay, with other content: bundle={bundle_id} {refused}",
                       level="WARNING")

    async def _complete() -> bool:
        return not await asyncio.to_thread(ui_pages.earlier_page_lacks_files, storage_root, pages)

    if await _complete():
        return
    await run_once_for_shared_bundle_storage(
        storage_root=storage_root,
        operation=STATIC_SURFACES_OPERATION,  # the same lock: that server takes it to build
        signature_path=deployment_directory(storage_root) / "beside-earlier-pages.v1.signature",
        signature="1",
        ready=_complete,
        action=_lay,
        logger=logger,
        owner_metadata={"kind": "app-deployment-beside-earlier", "bundle_id": bundle_id},
        lock_wait_seconds=float(lock_ttl),
        lock_ttl_seconds=float(lock_ttl),
        allow_existing_on_timeout=True,
        log_prefix="[bundle.deploy]",
    )


async def deploy_registry_bundle_app_resources(
    *,
    entry: Any,
    tenant: str,
    project: str,
    pg_pool: Any = None,
    redis: Any = None,
) -> AppStaticSurfaceManifest | None:
    """Load a registry app and reconcile its desired resource generation."""
    bundle_spec = bundle_entry_to_spec(entry)
    agentic_spec = BundleSpec(
        id=bundle_spec.id,
        path=bundle_spec.path,
        module=bundle_spec.module,
        singleton=bool(bundle_spec.singleton),
    )
    workflow, module = await preload_bundle_async(
        agentic_spec,
        bundle_spec,
        tenant=tenant,
        project=project,
        pg_pool=pg_pool,
        redis=redis,
    )
    return await deploy_loaded_bundle_app_resources(
        workflow=workflow,
        module=module,
        agentic_spec=agentic_spec,
        bundle_spec=bundle_spec,
        tenant=tenant,
        project=project,
        pg_pool=pg_pool,
        redis=redis,
    )
