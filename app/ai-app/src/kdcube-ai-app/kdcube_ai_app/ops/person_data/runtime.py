# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Puts the deletion together inside a running deployment: the platform's own part, and the part of every app."""

from __future__ import annotations

from typing import Any, Mapping

from kdcube_ai_app.apps.chat.sdk.context.vector.conv_cold import ConversationColdArchive
from kdcube_ai_app.apps.chat.sdk.context.vector.conv_retention import ConversationRetention
from kdcube_ai_app.apps.chat.sdk.storage.conversation_store import ConversationStore
from kdcube_ai_app.auth.session_authority_runtime import bundle_session_store_for, prepare_configured_session_authority
from kdcube_ai_app.infra.plugin.bundle_loader import BundleSpec, load_bundle_for_deprovision_async
from kdcube_ai_app.infra.plugin.bundle_store import BundleEntry, bundle_entry_to_spec, load_registry
from kdcube_ai_app.infra.plugin.bundle_registry import resolve_git_bundle_entry_async
from kdcube_ai_app.infra.secrets import get_secrets_manager
from kdcube_ai_app.storage.storage import create_storage_backend

from .account import AccountHold
from .conversations import Conversations
from .part import Part, Parts, PersonDataContext, joined, part_of
from .platform import PLATFORM, with_elsewhere
from .remove import RemovalRefused
from .stores import FolderStore, RedisStore, SecretStore, conversation_bases, platform_key_forms


async def platform_part(context: PersonDataContext) -> Part:
    settings, tenant, project = context.settings, context.tenant, context.project
    await prepare_configured_session_authority(pg_pool=context.pool, settings=settings, redis=context.redis)
    sessions = bundle_session_store_for(tenant=tenant, project=project)
    if sessions is None:
        raise RemovalRefused("the sessions of this deployment don't lie in its database, so they can't be ended here")
    store = ConversationStore(settings.STORAGE_PATH)
    archive = ConversationColdArchive(create_storage_backend(settings.STORAGE_PATH), tenant=tenant, project=project)
    retention = ConversationRetention(pool=context.pool, schema=context.schema, archive=archive, store=store)
    return Part(PLATFORM, holds=(AccountHold(context.pool, sessions, tenant, project),), stores=(
        # The archive first: it finds a conversation's files by its rows and records each before it goes.
        Conversations(retention, context.pool, context.schema),
        FolderStore(store.backend, conversation_bases(store.root_prefix, tenant, project)),
        SecretStore(get_secrets_manager(settings)),
        RedisStore(context.redis, platform_key_forms(tenant, project)),
    ))


async def open_parts(context: PersonDataContext, *, elsewhere: Mapping[str, str]) -> Parts:
    """An app that can't be loaded stops it: nobody would know what it keeps of the person."""
    parts, silent = [await platform_part(context)], []
    if elsewhere:
        parts.append(Part(with_elsewhere(dict(elsewhere))))
    registry = await load_registry(context.redis, context.tenant, context.project)
    for name in sorted(registry.bundles):
        entry = registry.bundles[name]
        entry = BundleEntry.model_validate(await resolve_git_bundle_entry_async(
            entry.id, entry.model_dump(mode="python", exclude_none=True), source="person-data"))
        app, _ = await load_bundle_for_deprovision_async(
            BundleSpec(id=entry.id, path=entry.path, module=entry.module, singleton=bool(entry.singleton)),
            bundle_entry_to_spec(entry), tenant=context.tenant, project=context.project, pg_pool=context.pool,
            redis=context.redis)
        part = await part_of(app, context)
        if part is None:
            silent.append(name)
        else:
            parts.append(part)
    return joined(context.schema, parts, silent)


__all__ = ["open_parts", "platform_part"]
