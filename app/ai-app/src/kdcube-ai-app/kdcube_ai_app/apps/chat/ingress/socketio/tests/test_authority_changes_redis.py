# SPDX-License-Identifier: MIT

"""A changed Card is told to the sockets that signed in with it: one small event, and nothing is read for it."""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.ingress.socketio import authority_changes as changes_module
from kdcube_ai_app.apps.chat.ingress.socketio.authority_changes import (
    ACCESS_CHANGED_EVENT, AccessChangedSockets, AuthorityChanges,
)
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.links import authority_changed_channel

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.environ.get("CONNECTION_HUB_TEST_DISPOSABLE_REDIS") != "1" or not os.environ.get("REDIS_URL"),
    reason="needs a disposable Redis: CONNECTION_HUB_TEST_DISPOSABLE_REDIS=1 and REDIS_URL",
)]


class _World:
    def __init__(self, redis):
        self.redis, self.tenant = redis, f"t{uuid.uuid4().hex[:10]}"
        self.told, self.commands, self.broken = [], [], False
        self.changes = AuthorityChanges(self.client)
        self.sockets = AccessChangedSockets(SimpleNamespace(emit=self.emit), self.changes)
        self.channel = authority_changed_channel(self.tenant, "p")

    def client(self):
        if self.broken:
            raise ConnectionError("away")
        return self.redis

    async def emit(self, event, data, *, room, ignore_queue):
        assert event == ACCESS_CHANGED_EVENT and ignore_queue is True
        self.told.append((room, data))

    def connect(self, sid, card, *, tenant="", kind="delegated_card"):
        self.sockets.connected(sid, tenant=tenant or self.tenant, project="p",
                               data_bus_scope={"credential_kind": kind, "access_id": card})

    async def subscribed(self, count=1):
        async with asyncio.timeout(8):
            while (await self.redis.pubsub_numsub(self.channel))[0][1] != count:
                await asyncio.sleep(0.02)

    async def announce(self, *cards):
        for card in cards:
            await self.redis.publish(self.channel, json.dumps({"access_id": card} if card else {}))


@pytest.fixture
async def world(monkeypatch):
    import redis.asyncio as redis_asyncio

    monkeypatch.setattr(changes_module, "access_changed_enabled", lambda: True)
    monkeypatch.setattr(changes_module, "GATHER_SECONDS", 0.1)
    monkeypatch.setattr(changes_module, "SPREAD_SECONDS", 0.5)
    monkeypatch.setattr(changes_module, "_RESUBSCRIBE_SECONDS", 0.1)
    redis = redis_asyncio.from_url(os.environ["REDIS_URL"])
    made = _World(redis)
    yield made
    made.sockets.stop()
    made.changes.stop()
    await redis.aclose()


async def test_a_change_of_one_card_is_told_to_its_sockets_and_to_no_other(world):
    for sid, card in (("a1", "a"), ("a2", "a"), ("b1", "b")):
        world.connect(sid, card)
    world.connect("page", "a", kind="browser")
    await world.subscribed()  # one subscription, however many sockets
    await world.announce("a", "a", "a", "nobody")
    await asyncio.sleep(0.3)
    assert sorted(world.told, key=str) == [("a1", {"access_id": "a"}), ("a2", {"access_id": "a"})]
    await world.announce("a")
    await asyncio.sleep(0.3)
    assert len(world.told) == 4  # a later change is told again


async def test_a_change_that_names_no_card_is_told_to_all_of_them_spread(world):
    for n in range(12):
        world.connect(f"s{n}", f"card{n}")
    await world.subscribed()
    await world.announce("")
    await asyncio.sleep(0.3)
    early = len(world.told)
    await asyncio.sleep(0.5)
    assert early < 12 and sorted(sid for sid, _ in world.told) == sorted(f"s{n}" for n in range(12))
    assert all(data == {"access_id": ""} for _, data in world.told)


async def test_a_named_change_does_not_wait_for_a_spread_one(world, monkeypatch):
    monkeypatch.setattr(changes_module, "SPREAD_SECONDS", 60.0)
    monkeypatch.setattr(changes_module.random, "uniform", lambda low, high: high)
    world.connect("a1", "a")
    world.connect("b1", "b")
    await world.subscribed()
    await world.announce("", "a")
    await asyncio.sleep(0.4)
    assert world.told == [("a1", {"access_id": "a"})]


async def test_after_a_gap_in_hearing_everybody_is_told_once(world):
    world.broken = True
    world.connect("a1", "a")
    await asyncio.sleep(0.2)
    world.broken = False
    await world.subscribed()
    await asyncio.sleep(0.8)
    assert world.told == [("a1", {"access_id": ""})]


async def test_a_socket_that_is_gone_is_not_told_and_the_subscription_ends_with_the_last_one(world):
    world.connect("a1", "a")
    world.connect("elsewhere", "a", tenant="another")
    await world.subscribed()
    await world.announce("a")
    await asyncio.sleep(0.03)
    world.sockets.disconnected("a1")
    await world.subscribed(0)
    assert world.told == []
    world.connect("a1", "a")
    await world.subscribed()


async def test_switched_off_nothing_is_heard_or_kept(world, monkeypatch):
    monkeypatch.setattr(changes_module, "access_changed_enabled", lambda: False)
    world.connect("a1", "a")
    await asyncio.sleep(0.2)
    assert (await world.redis.pubsub_numsub(world.channel))[0][1] == 0 and not world.sockets._sockets


async def test_connection_hubs_own_announcement_is_heard(world):
    from connection_hub.delegated_credentials.change_signal import announce_authority_changed

    world.connect("a1", "a")
    await world.subscribed()
    await announce_authority_changed(world.redis, tenant=world.tenant, project="p", access_id="a")
    await asyncio.sleep(0.3)
    assert world.told == [("a1", {"access_id": "a"})]
