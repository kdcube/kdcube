# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Elena Viter

from __future__ import annotations

import logging
from typing import Any, Dict

from kdcube_ai_app.apps.chat.sdk.protocol import ExternalEventPayload
from kdcube_ai_app.apps.chat.sdk.solutions.chatbot.entrypoint import BaseEntrypoint
from kdcube_ai_app.apps.chat.sdk.config import get_settings
from kdcube_ai_app.infra.plugin.bundle_loader import bundle_entrypoint, cron
from kdcube_ai_app.infra.service_hub.inventory import Config


BUNDLE_ID = "kdcube.admin"

logger = logging.getLogger(__name__)


@bundle_entrypoint(name=BUNDLE_ID, version="1.0.0", priority=100)
class AdminBundleEntrypoint(BaseEntrypoint):
    """Built-in admin-only bundle used as a safe default for UI access."""

    BUNDLE_ID = BUNDLE_ID

    def __init__(
        self,
        config: Config,
        pg_pool: Any = None,
        redis: Any = None,
        comm_context: ExternalEventPayload = None,
    ):
        super().__init__(
            config=config,
            pg_pool=pg_pool,
            redis=redis,
            comm_context=comm_context,
        )

    @property
    def configuration(self) -> Dict[str, Any]:
        return dict(super().configuration)

    async def execute_core(self, *, state: Dict[str, Any], thread_id: str, params: Dict[str, Any]):
        return {
            "final_answer": (
                "**Admin bundle active.**\n\n"
                "No valid default AI bundle is configured.\n"
                "Use the **AI Bundles** admin panel to set or add a default bundle."
            )
        }

    @cron(alias="conversation-archive", cron_expression="20 2 * * *", span="system")
    async def archive_conversations(self) -> None:
        """Move conversation index rows older than the hot window to the cold tier.

        Once a day, one instance per tenant and project. On by default; the
        assembly property routines.conversation_store.archive_enabled: false
        turns it off. The window is routines.conversation_store.hot_days
        (default 14).
        Every step is recorded in conv_archive_batches, so a run that stops
        resumes on the next one.
        """
        from kdcube_ai_app.apps.chat.sdk.context.vector.conv_index import ConvIndex
        from kdcube_ai_app.apps.chat.sdk.context.vector.conv_retention import hot_cutoff, valid_hot_days

        settings = get_settings()
        expiry_policy = getattr(settings, "CONVERSATION_MESSAGE_EXPIRY", None)
        if not settings.CONVERSATION_ARCHIVE_ENABLED:
            # Turned off by the assembly property
            # routines.conversation_store.archive_enabled: false.
            logger.info("[conversation-archive] off (routines.conversation_store.archive_enabled is false)")
            if expiry_policy is not None:
                await self._expire_app_messages(settings, expiry_policy)
            return
        hot_days = valid_hot_days(settings.CONVERSATION_HOT_DAYS)
        if hot_days is None:
            # Never fall back to another window: a typo must not archive the wrong rows.
            logger.error(
                "[conversation-archive] invalid hot_days %r (routines.conversation_store.hot_days or "
                "CONVERSATION_HOT_DAYS must be a whole number >= 1); nothing archived",
                settings.CONVERSATION_HOT_DAYS,
            )
            return
        index = ConvIndex(pool=self.pg_pool)
        if index._pool is None:
            await index.init()
        try:
            retention = index.retention()
            if retention is None:
                logger.warning("[conversation-archive] cold tier unavailable; nothing archived")
                return
            cutoff = hot_cutoff(hot_days)
            summary = await retention.archive_before(cutoff)
            stuck = summary.get("stuck", 0)
            logger.log(
                logging.WARNING if stuck else logging.INFO,
                "[conversation-archive] cutoff=%s hot_days=%s resumed=%s batches=%s rows=%s stuck=%s%s",
                cutoff.isoformat(), hot_days,
                summary["resumed"], summary["batches"], summary["rows"], stuck,
                f" stuck_batches={','.join(summary.get('stuck_batches') or [])}" if stuck else "",
            )
        finally:
            await index.close()
        if expiry_policy is not None:
            await self._expire_app_messages(settings, expiry_policy)

    async def _expire_app_messages(self, settings: Any, policy: Any) -> None:
        """Run the assembly's optional single-app expiry after the archive pass."""
        from kdcube_ai_app.apps.chat.sdk.context.vector.conv_retention import hot_cutoff, valid_hot_days
        from kdcube_ai_app.apps.chat.sdk.solutions.conversation.message_expiry import expire_app_messages

        if not isinstance(policy, dict):
            logger.error("[app-message-expiry] message_expiry must be a mapping")
            return
        bundle_id = policy.get("bundle_id")
        keep_days = valid_hot_days(policy.get("keep_days"))
        max_days = valid_hot_days(policy.get("max_days"))
        mode = policy.get("mode", "count")
        if (not isinstance(bundle_id, str) or not bundle_id or bundle_id.strip() != bundle_id
                or keep_days is None or max_days is None or mode not in ("count", "delete")):
            logger.error("[app-message-expiry] use one bundle_id, positive keep_days and max_days, and count or delete mode")
            return
        if mode == "delete" and self.redis is None:
            logger.warning("[app-message-expiry] Redis unavailable")
            return
        client = await self.get_ctx_client()
        retention = client.idx.retention(store=client.store) if client is not None else None
        if retention is None:
            logger.warning("[app-message-expiry] conversation storage unavailable")
            return
        summary = await expire_app_messages(
            retention=retention, redis=self.redis, tenant=settings.TENANT, project=settings.PROJECT,
            bundle_id=bundle_id, cutoff=hot_cutoff(keep_days), max_days=max_days, count_only=mode == "count",
        )
        logger.info("[app-message-expiry] bundle=%s mode=%s counts=%s", bundle_id, mode, summary)

    @cron(alias="conversation-deletion-resume", cron_expression="*/10 * * * *", span="system")
    async def finish_unfinished_conversation_deletions(self) -> None:
        """Finish conversation deletions that were recorded but did not complete.

        Every ten minutes, one instance per tenant and project. Such a
        conversation is hidden from its user and frozen until its deletion
        completes. Always on: unlike the archive, a deletion a user asked for
        must finish.
        """
        from kdcube_ai_app.apps.chat.sdk.solutions.conversation.deletion_resume import (
            finish_unfinished_conversation_deletions,
        )

        settings = get_settings()
        if self.redis is None:
            logger.warning("[conversation-deletion-resume] no Redis; nothing finished")
            return
        client = await self.get_ctx_client()
        if client is None:
            logger.warning("[conversation-deletion-resume] conversation index unavailable; nothing finished")
            return
        summary = await finish_unfinished_conversation_deletions(
            ctx_client=client, redis=self.redis, tenant=settings.TENANT, project=settings.PROJECT,
        )
        if summary["found"]:
            logger.info("[conversation-deletion-resume] found=%s finished=%s incomplete=%s turn_running=%s stopped=%s",
                        summary["found"], summary["finished"], summary["incomplete"], summary["turn_running"],
                        summary["stopped"])
