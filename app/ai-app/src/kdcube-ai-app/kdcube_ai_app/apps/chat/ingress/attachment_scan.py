# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Apply the chat upload's optional scanner policy before storing attachments."""

import asyncio
import logging
from contextlib import contextmanager
from threading import BoundedSemaphore

from kdcube_ai_app.apps.chat.sdk.config_scopes import UncheckedChatAttachmentPolicy
from kdcube_ai_app.infra.gateway.safe_preflight import (
    AV_CLEAN,
    AV_INFECTED,
    AV_NOT_CHECKED,
    AV_SCANS_AT_ONCE,
    AVCheck,
    PreflightConfig,
    PreflightResult,
    av_check_bytes_async,
    preflight_async,
)

logger = logging.getLogger(__name__)

# Bound uploads retained by the opt-in check to two messages per scanner slot.
# The shared scanner still controls how many scans actually run.
MAX_CHAT_SCAN_MESSAGES = 2 * AV_SCANS_AT_ONCE
_chat_scan_messages = BoundedSemaphore(MAX_CHAT_SCAN_MESSAGES)


@contextmanager
def chat_scan_admission():
    admitted = _chat_scan_messages.acquire(blocking=False)
    try:
        yield admitted
    finally:
        if admitted:
            _chat_scan_messages.release()


class ChatAttachmentPreflight:
    """A message's shared scan deadline and its disposition for unchecked files."""

    def __init__(
        self, *, scan_enabled: bool, timeout_seconds: float, policy: UncheckedChatAttachmentPolicy | None
    ) -> None:
        self._policy = policy
        self._scan_enabled = scan_enabled
        self._options = PreflightConfig(av_scan=scan_enabled and policy is None, av_timeout_s=timeout_seconds)
        self._deadline = asyncio.get_running_loop().time() + timeout_seconds

    async def check(self, data: bytes, filename: str, mime: str) -> PreflightResult:
        result = await preflight_async(data, filename, mime, self._options)
        if self._policy is None or not result.allowed:
            return result

        scan = await self._scan(data)
        if scan.state == AV_INFECTED:
            return result.deny(f"AV detected malware: {scan.detail}")
        result.meta["av"] = AV_CLEAN if scan.state == AV_CLEAN else AV_NOT_CHECKED
        if result.meta["av"] == AV_NOT_CHECKED and self._policy == "refuse":
            return result.deny("av_not_checked")
        return result

    async def _scan(self, data: bytes) -> AVCheck:
        if not self._scan_enabled:
            return AVCheck(AV_NOT_CHECKED, "disabled")
        remaining = self._deadline - asyncio.get_running_loop().time()
        if remaining > 0:
            try:
                # The outer deadline also covers waiting for the scanner slot.
                async with asyncio.timeout_at(self._deadline):
                    return await av_check_bytes_async(data, remaining)
            except TimeoutError:
                pass
        logger.warning("Upload not checked by the virus scanner: chat attachment deadline (%d bytes)", len(data))
        return AVCheck(AV_NOT_CHECKED, "timeout")
