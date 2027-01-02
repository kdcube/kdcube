# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""With a Connection Hub that can't hold a person yet, the server starts, and a take-off says what is still owed."""

from __future__ import annotations

import logging
import sys
from types import SimpleNamespace

import pytest

from kdcube_ai_app.auth.bundle import first_sign_in_follow as module
from kdcube_ai_app.auth.bundle.first_sign_in_store import Owed


class _List:
    """A list that owes one take-off. Like the real one, it counts what ``follow`` could not do."""

    tenant, project, schema = "tenant-a", "project-a", "schema-a"

    def __init__(self):
        self.errors = []

    async def held_now(self):
        return []

    async def settle(self, follow, *, only=None):
        try:
            await follow(Owed("provider:one", frozenset({"provider:one"}), True))
        except Exception as exc:  # noqa: BLE001
            self.errors.append(exc)
            return 1
        return 0


@pytest.fixture
def older_hub(monkeypatch):
    from connection_hub.delegated_credentials import cards

    monkeypatch.delattr(cards, "holds", raising=False)
    monkeypatch.setitem(sys.modules, "connection_hub.delegated_credentials.cards.holds", None)
    monkeypatch.setattr(module, "_again", {})


def test_the_start_goes_on_and_the_log_says_why(older_hub, caplog):
    with caplog.at_level(logging.ERROR):
        module.known_to_hub(_List())
    assert "connection-hub is updated" in caplog.text


@pytest.mark.asyncio
async def test_the_change_stays_owed_and_is_not_tried_again_in_vain(older_hub):
    people, ended = _List(), []

    async def invalidate_user(subject, **_):
        ended.append(subject)

    left = await module.follow(people, sessions=SimpleNamespace(invalidate_user=invalidate_user), redis=object())
    assert left == 1 and len(people.errors) == 1 and isinstance(people.errors[0], RuntimeError)
    assert not module._again
