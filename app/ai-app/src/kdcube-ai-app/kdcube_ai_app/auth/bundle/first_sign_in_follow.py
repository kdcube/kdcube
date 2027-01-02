# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""What follows a change of the first-sign-in list outside its own tables.

Somebody taken off loses their sessions, and Connection Hub holds them: no Card of theirs answers a call, and open
connections of their agents close. Letting them in lifts that hold, and only that one; Cards and logins are unchanged.

The list notes in the same transaction as the change that this is owed (``FirstSignInStore.settle``). It is done right
after the change, a take-off without waiting for anything owed for somebody else. What fails is tried again by this process, and by every process when it starts.

Connection Hub asks the list itself who is taken off whenever it writes its set of held people anew (``known_to_hub``).
So a take-off whose hold isn't in the Hub's files yet counts there too, also after Redis was lost.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from itertools import chain, repeat
from typing import Any

from kdcube_ai_app.auth.bundle.first_sign_in_store import FirstSignInStore, FirstSignInStoreError, Owed

logger = logging.getLogger(__name__)

# Connection Hub keeps the holds of each source apart: another source's hold stays when this list lets somebody in.
HOLD_SOURCE = "first-sign-in-list"
ONE_CHANGE_SECONDS = 5.0
AGAIN_SECONDS = (1.0, 2.0, 4.0, 8.0, 15.0, 30.0)  # then every 30 seconds

_again: dict[str, asyncio.Task[None]] = {}  # the list's schema -> the task that tries again


def _hub_holds() -> Any:
    """Connection Hub's part that holds a person; None with a version from before it had one."""
    try:
        from connection_hub.delegated_credentials.cards import holds
    except ImportError:
        return None
    return holds


def known_to_hub(store: FirstSignInStore) -> None:
    """From now on this process's Hub counts everybody the list has taken off as held. Before it answers a call.

    An older Connection Hub can't hold anybody. The server starts all the same: a take-off ends the person's own
    sessions, its answer says that their connections are still owed, and the first start with a newer one does it.
    """
    holds = _hub_holds()
    if holds is None:
        logger.error("This Connection Hub can't hold a person yet: agents of somebody taken off the first-sign-in list "
                     "keep their access until connection-hub is updated")
        return
    holds.also_held_by(HOLD_SOURCE, store.held_now)


async def follow(store: FirstSignInStore, *, sessions: Any, redis: Any, only: Iterable[str] | None = None) -> int:
    """Do what is owed now, with ``only`` just for these accounts. Returns how many changes are still owed, and tries those again by itself.

    ``sessions`` is the deployment's session store, ``redis`` the one its Cards are checked in.
    """
    try:
        left = await store.settle(lambda owed: asyncio.wait_for(
            _one(store, owed, sessions=sessions, redis=redis), ONE_CHANGE_SECONDS), only=only)
    except FirstSignInStoreError:
        left = 1  # nobody knows how many
    if left and _hub_holds() is not None:  # without it, trying again can't help before the next start
        _try_again(store, sessions=sessions, redis=redis)
    return left


async def _one(store: FirstSignInStore, owed: Owed, *, sessions: Any, redis: Any) -> None:
    from connection_hub.delegated_credentials.cards.cache import DelegatedCardRuntimeCache

    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.serving import (
        delegated_card_store,
    )

    holds = _hub_holds()
    if holds is None:
        raise RuntimeError("this Connection Hub can't hold a person")
    cards = delegated_card_store(tenant=store.tenant, project=store.project)
    if cards is None:
        raise RuntimeError("the Cards' storage is not available")
    cache = DelegatedCardRuntimeCache(redis, tenant=store.tenant, project=store.project)
    if owed.kept_out:
        await holds.hold_grantor(cache, cards, subjects=owed.forms, source=HOLD_SOURCE)
        await sessions.invalidate_user(owed.subject, only_off=True)
    elif owed.forms:
        await holds.lift_grantor(cache, cards, subjects=owed.forms, source=HOLD_SOURCE)


def _try_again(store: FirstSignInStore, *, sessions: Any, redis: Any) -> None:
    running = _again.get(store.schema)
    if running is not None and not running.done():
        return

    async def until_done() -> None:
        for pause in chain(AGAIN_SECONDS, repeat(AGAIN_SECONDS[-1])):
            await asyncio.sleep(pause)
            try:
                if not await store.settle(lambda owed: asyncio.wait_for(
                        _one(store, owed, sessions=sessions, redis=redis), ONE_CHANGE_SECONDS)):
                    return
            except FirstSignInStoreError:
                continue

    _again[store.schema] = asyncio.create_task(until_done())


__all__ = ["HOLD_SOURCE", "follow", "known_to_hub"]
