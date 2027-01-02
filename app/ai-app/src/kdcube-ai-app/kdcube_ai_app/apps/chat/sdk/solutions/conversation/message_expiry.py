# SPDX-License-Identifier: MIT

"""Bounded expiry of the messages and bodies of a single application."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from kdcube_ai_app.apps.chat.sdk.context.vector.conv_retention import (
    ConversationDeleteBusy,
    ConversationDeleteIncomplete,
    ConversationRetention,
)
from kdcube_ai_app.apps.chat.sdk.runtime.conversation_lock import (
    ConversationLockHeld,
    conversation_lock_key,
    hold_conversation_lock,
)

logger = logging.getLogger(__name__)


async def expire_app_messages(
    *,
    retention: ConversationRetention,
    redis: Any,
    tenant: str,
    project: str,
    bundle_id: str,
    cutoff: datetime,
    max_days: int,
    count_only: bool,
) -> dict[str, int]:
    """Run one bounded pass, yielding to foreground turns and deletions."""
    counts = {"hot_rows": 0, "cold_rows": 0, "body_objects": 0, "attachment_objects": 0,
              "skipped_open_deletions": 0, "overdue_open_deletions": 0, "busy_turns": 0,
              "incomplete": 0, "stopped": 0}
    if count_only:
        try:
            counts.update(await retention.count_app_message_expiry(
                bundle_id=bundle_id, cutoff=cutoff, max_days=max_days,
            ))
        except ConversationDeleteBusy:
            counts["stopped"] = 1
        _warn_about_overdue(counts["overdue_open_deletions"])
        return counts
    window, candidates, deferred = await retention.plan_app_message_expiry(
        bundle_id=bundle_id, cutoff=cutoff, max_days=max_days,
    )
    counts.update(deferred)
    _warn_about_overdue(counts["overdue_open_deletions"])
    if window is None:
        return counts
    for user_id, conversation_id in candidates:
        try:
            async with hold_conversation_lock(
                redis,
                conversation_lock_key(tenant=tenant, project=project, user_id=user_id,
                                      conversation_id=conversation_id),
                owner="app-message-expiry",
            ):
                removed = await retention.delete_messages(
                    actor="system:app-message-expiry", user_id=user_id, conversation_id=conversation_id,
                    bundle_id=bundle_id, age_window=window, reason="app message expiry", lock_wait_s=0,
                    skip_open_deletion=True,
                )
            if removed.get("skipped_open_deletion"):
                counts["skipped_open_deletions"] += 1
                continue
            for key in ("hot_rows", "cold_rows", "body_objects", "attachment_objects"):
                counts[key] += removed[key]
        except ConversationLockHeld:
            counts["busy_turns"] += 1
        except ConversationDeleteIncomplete as exc:
            counts["incomplete"] += 1
            logger.info("[app-message-expiry] deletion %s remains open", exc.deletion_id)
        except ConversationDeleteBusy:
            counts["stopped"] = 1
            break
    return counts


def _warn_about_overdue(conversations: int) -> None:
    if conversations:
        logger.warning("[app-message-expiry] skipped conversations with a deletion open for 24 hours: conversations=%d",
                       conversations)
