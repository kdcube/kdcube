# SPDX-License-Identifier: MIT

"""A command through the door, with real Cards in Redis: a change of a Card or its Control decides the very next one."""

from __future__ import annotations

import dataclasses
import json
import os
import time
import uuid

import pytest

pytest.importorskip("connection_hub.delegated_credentials.cards.holds", reason="this Connection Hub can't hold a person yet")

from connection_hub.delegated_credentials.cards.cache import HOLDS_KNOWN, DelegatedCardRuntimeCache
from connection_hub.delegated_credentials.cards.model import CardAuthority, ControlCardBinding, NamedServiceSelection
from connection_hub.delegated_credentials.controls.model import new_credentialless_card

from kdcube_ai_app.apps.chat.ingress.socketio.data_bus import publish as pub
from kdcube_ai_app.apps.chat.ingress.socketio.tests.test_data_bus_publish import (
    _app, _patch_registered_bundle, _socket_session,
)
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus import worker as worker_module
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.worker import _DelegatedCardDenial, _resolve_live_delegated_actor

pytestmark = pytest.mark.skipif(
    os.environ.get("CONNECTION_HUB_TEST_DISPOSABLE_REDIS") != "1" or not os.environ.get("REDIS_URL"),
    reason="needs a disposable Redis: CONNECTION_HUB_TEST_DISPOSABLE_REDIS=1 and REDIS_URL",
)

RESOURCE, CARD, LATER = "https://service.example.test/mcp", "aut_0123456789abcdef", int(time.time()) + 3600
OPERATIONS = tuple(f"made.up.{n}" for n in range(60))


class _World:
    def __init__(self, redis):
        self.redis, self.tenant = redis, f"t{uuid.uuid4().hex[:10]}"
        self.cache = DelegatedCardRuntimeCache(redis, tenant=self.tenant, project="p")
        seed = CardAuthority(
            access_id="seed", client_id="seed", grantor_subject="owner", delegate_subject="agent", source="manual",
            card_kind="automation", resource_grants={RESOURCE: ("use",)}, resource_operations={RESOURCE: OPERATIONS},
            named_service_operations=NamedServiceSelection.exact({}), identity_scope="grantor", expires_at=LATER)
        self.control = new_credentialless_card(
            grantor_subject="owner", catalog_version="c", control_id="ctl_0123456789abcdef", issuer_ref="issuer",
            issuer_kind="service", initial_selection=seed, now=1)
        self.card = dataclasses.replace(
            seed, access_id=CARD, client_id="client", created_at=1, control_card=ControlCardBinding(
                control_id=self.control.access_id, issuer_ref="issuer", issuer_kind="service",
                control_revision=self.control.card_revision))

    async def start(self):
        await self.redis.set(self.cache.projection_epoch_key(), (await self.redis.info("server"))["run_id"])
        await self.redis.sadd(self.cache.holds_key(), HOLDS_KNOWN)
        await self.save(self.card)
        await self.save(self.control)
        return self

    async def save(self, card):
        assert await self.cache.commit_projection(card, mutation_id=uuid.uuid4().hex, ttl_seconds=600)

    async def actor(self, *operations):
        """The sender as a handler gets it that names these operations, or the whole actor without names."""
        return (await _resolve_live_delegated_actor(
            self.redis, tenant=self.tenant, project="p", operations=operations or None, actor={
                "user_id": "owner", "identity_authority": {"delegated_resource": RESOURCE, "delegated_card_binding": {
                    "access_id": CARD, "client_id": "client", "grantor_user_id": "owner",
                    "delegate_identity": "agent"}}}))["identity_authority"]

    async def command(self):
        session = {**_socket_session(), "tenant": self.tenant, "project": "p", "data_bus_scope": {
            "credential_kind": "delegated_card", "tenant": self.tenant, "project": "p", "bundle_id": "task-tracker@1-0",
            "resource": RESOURCE, "access_id": CARD, "client_id": "client", "grantor_user_id": "owner",
            "delegate_identity": "agent", "expires_at": LATER}}
        return await pub.DataBusSocketIOIngress(app=_app(self.redis)).handle_publish(
            sid="socket-1", socket_session=session, data={"bundle_id": "task-tracker@1-0", "messages": [
                {"subject": "made.up", "object_ref": "thing:1", "idempotency_key": uuid.uuid4().hex, "payload": {}}]})


@pytest.fixture
async def world(monkeypatch):
    import redis.asyncio as redis_asyncio

    _patch_registered_bundle(monkeypatch)
    for module in (pub, worker_module):
        monkeypatch.setattr(module, "delegated_card_store", lambda **scope: None)
    redis = redis_asyncio.from_url(os.environ["REDIS_URL"])
    yield await _World(redis).start()
    await redis.aclose()


async def _allowed_twice(world):
    for _ in range(2):  # the first check prepares the records, the second one is the short one
        assert (await world.command())["status"] == "accepted"
    for card in (world.card, world.control):
        assert "who" in json.loads(await world.redis.get(world.cache.card_key(card.access_id)))


@pytest.mark.asyncio
async def test_a_withdrawn_card_is_refused_at_the_next_command(world):
    await _allowed_twice(world)
    assert await world.cache.commit_tombstone(
        CARD, card_revision=world.card.card_revision + 1, mutation_id="m", ttl_seconds=600)
    ack = await world.command()
    assert ack["status"] == "rejected" and ack["rejected"][0]["error_type"].startswith("delegated_card_")


@pytest.mark.asyncio
async def test_a_changed_control_decides_the_next_command(world):
    await _allowed_twice(world)
    await world.save(dataclasses.replace(
        world.control, card_revision=world.control.card_revision + 1, resource_grants={}, resource_operations={}))
    ack = await world.command()
    assert ack["status"] == "rejected" and ack["rejected"][0]["error_type"] == "delegated_resource_not_granted"
    await world.save(dataclasses.replace(world.control, card_revision=world.control.card_revision + 2))
    assert (await world.command())["status"] == "accepted"


@pytest.mark.asyncio
async def test_a_stored_message_has_no_operation_of_the_card(world):
    await _allowed_twice(world)
    keys = [key async for key in world.redis.scan_iter(match=f"*{world.tenant}*messages")]
    assert keys
    stored = b"".join([repr(await world.redis.xrange(key)).encode() for key in keys])
    assert b"thing:1" in stored and b"made.up.1" not in stored


@pytest.mark.asyncio
async def test_a_handler_that_names_its_operations_is_decided_by_the_cards_as_they_are_now(world):
    whole = await world.actor()
    assert set(whole["operations"]) == set(OPERATIONS)
    for _ in range(2):
        named = await world.actor("made.up.1", "not.held")
        assert named.pop("operations_asked") == ["made.up.1", "not.held"]
        assert named["operations"] == ["made.up.1"] and named["resource_operations"] == {RESOURCE: ["made.up.1"]}
        lists = ("operations", "resource_operations")
        assert {k: v for k, v in named.items() if k not in lists} == {k: v for k, v in whole.items() if k not in lists}
    await world.save(dataclasses.replace(
        world.control, card_revision=world.control.card_revision + 1, resource_operations={RESOURCE: OPERATIONS[2:]}))
    assert (await world.actor("made.up.1", "made.up.2"))["operations"] == ["made.up.2"]
    assert await world.cache.commit_tombstone(
        CARD, card_revision=world.card.card_revision + 1, mutation_id="m", ttl_seconds=600)
    with pytest.raises(_DelegatedCardDenial):
        await world.actor("made.up.2")
