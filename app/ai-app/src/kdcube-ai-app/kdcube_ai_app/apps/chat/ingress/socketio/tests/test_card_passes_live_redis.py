# SPDX-License-Identifier: MIT

"""Card passes with real Cards in a disposable Redis: the real change reader, the real Card reads, and the worker.

What is measured, not stood in for: the Card is read once at connect and for no command; a withdrawn Card closes its
socket, and a changed Control takes the socket's pass away and gives it a new one, each told through Connection Hub's
own change stream; how long a pass is; and how often the signing key is asked for.

The two Control cases fail while Connection Hub writes a Control Card's change as a Card's (``card=<control id>``):
no socket holds that Card, so no pass is renewed, and a Control that withdrew the grant still let the pass through.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import time
import uuid

import pytest

from kdcube_ai_app.apps.chat.ingress.socketio import card_passes as passes_module
from kdcube_ai_app.apps.chat.ingress.socketio.card_passes import SESSION_PASS, SESSION_PASS_NUMBER, CardPasses
from kdcube_ai_app.apps.chat.ingress.socketio.data_bus import publish as pub
from kdcube_ai_app.apps.chat.ingress.socketio.tests.test_card_passes import _Sio
from kdcube_ai_app.apps.chat.ingress.socketio.tests.test_data_bus_publish import (
    _app, _patch_registered_bundle, _socket_session,
)
from kdcube_ai_app.apps.chat.ingress.socketio.tests.test_data_bus_publish_live_card_redis import (
    CARD, LATER, RESOURCE, _World,
)
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus import worker as worker_module
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.worker import _resolve_live_delegated_actor
from kdcube_ai_app.apps.chat.sdk.runtime.tests.data_bus.test_card_pass import _pem

pytestmark = pytest.mark.skipif(
    os.environ.get("CONNECTION_HUB_TEST_DISPOSABLE_REDIS") != "1" or not os.environ.get("REDIS_URL"),
    reason="needs a disposable Redis: CONNECTION_HUB_TEST_DISPOSABLE_REDIS=1 and REDIS_URL",
)

SID = "socket-1"


def _counted(module, name, reads):
    real = getattr(module, name)

    async def read(*args, **kwargs):
        reads.append(f"{module.__name__.rsplit('.', 1)[-1]}.{name}")
        return await real(*args, **kwargs)

    return read


@pytest.fixture
async def live(monkeypatch):
    import redis.asyncio as redis_asyncio
    from cryptography.hazmat.primitives.asymmetric import ec

    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials import card_pass

    _patch_registered_bundle(monkeypatch)
    for module in (pub, worker_module, passes_module):
        monkeypatch.setattr(module, "delegated_card_store", lambda **scope: None)
    keys = card_pass._parse_keys(_pem(ec.generate_private_key(ec.SECP256R1())), "")
    asked: list[str] = []

    async def the_keys():
        asked.append("key")
        return keys

    monkeypatch.setattr(worker_module, "pass_keys", the_keys)
    reads: list[str] = []
    for module, name in ((passes_module, "resolve_live_grant_composition"), (pub, "resolve_live_grant_for"),
                         (worker_module, "resolve_live_grant_card"), (worker_module, "resolve_live_grant_for")):
        if hasattr(module, name):
            monkeypatch.setattr(module, name, _counted(module, name, reads))
    redis = redis_asyncio.from_url(os.environ["REDIS_URL"])
    world = await _World(redis).start()
    sio = _Sio()
    passes = CardPasses(sio, lambda: redis, keys=the_keys)
    scope = {"credential_kind": "delegated_card", "tenant": world.tenant, "project": "p",
             "bundle_id": "task-tracker@1-0", "resource": RESOURCE, "access_id": CARD, "client_id": "client",
             "grantor_user_id": "owner", "delegate_identity": "agent", "expires_at": LATER}
    sio.sessions[SID] = {**_socket_session(), "tenant": world.tenant, "project": "p", "data_bus_scope": scope}
    yield dataclasses.make_dataclass("Live", ["world", "sio", "passes", "scope", "reads", "asked", "keys"])(
        world, sio, passes, scope, reads, asked, keys)
    passes.stop()
    await redis.aclose()


async def _until(condition, seconds=8.0):
    started = time.monotonic()
    while not condition():
        if time.monotonic() - started > seconds:
            raise AssertionError("not within %.1f s" % seconds)
        await asyncio.sleep(0.02)
    return time.monotonic() - started


async def _connect(live):
    assert await live.passes.connected(SID, data_bus_scope=live.scope)
    reader = live.passes._readers[(live.world.tenant, "p")]
    await _until(reader.takes_commands)


async def _command(live):
    session = live.sio.sessions[SID]
    return await pub.DataBusSocketIOIngress(app=pub_app(live), card_passes=live.passes).handle_publish(
        sid=SID, socket_session=session, data={"bundle_id": "task-tracker@1-0", "messages": [
            {"subject": "made.up", "object_ref": "thing:1", "idempotency_key": uuid.uuid4().hex, "payload": {}}]})


def pub_app(live):
    return _app(live.world.redis)


async def _decided_by_the_worker(live):
    keys = [key async for key in live.world.redis.scan_iter(match=f"*{live.world.tenant}*messages")]
    entries = await live.world.redis.xrange(keys[0])
    record = json.loads(entries[-1][1][b"json"])
    return await _resolve_live_delegated_actor(
        live.world.redis, tenant=live.world.tenant, project="p", actor=record["actor"],
        connection_id=record["reply"]["socket_id"])


@pytest.mark.asyncio
async def test_with_real_cards_the_card_is_read_at_connect_and_for_no_command(live):
    await _connect(live)
    assert live.reads == ["card_passes.resolve_live_grant_composition"], live.reads
    token = live.sio.sessions[SID][SESSION_PASS]
    print(f"\nMEASURED pass_length_bytes={len(token.encode())}")
    for _ in range(20):
        assert (await _command(live))["status"] == "accepted"
    decided = await _decided_by_the_worker(live)
    assert decided["identity_authority"]["operations"], decided["identity_authority"]
    assert live.reads == ["card_passes.resolve_live_grant_composition"], "no Card read for 20 commands, nor by the worker"
    print(f"MEASURED key_asked_for={len(live.asked)} for 1 connect, 20 commands and 1 worker decision")


@pytest.mark.asyncio
async def test_with_real_cards_a_withdrawn_card_closes_its_socket_through_the_stream(live):
    await _connect(live)
    assert (await _command(live))["status"] == "accepted"
    started = time.monotonic()
    assert await live.world.cache.commit_tombstone(
        CARD, card_revision=live.world.card.card_revision + 1, mutation_id=uuid.uuid4().hex, ttl_seconds=600)
    await _until(lambda: SID in live.sio.closed)
    print(f"\nMEASURED withdrawn_card_closed_ms={round((time.monotonic() - started) * 1000)}")
    assert SESSION_PASS not in live.sio.sessions[SID]
    ack = await _command(live)
    assert ack["status"] == "rejected", "a closed socket's pass is never used"


@pytest.mark.asyncio
async def test_with_real_cards_a_changed_control_gives_the_socket_a_new_pass(live):
    await _connect(live)
    assert live.sio.sessions[SID][SESSION_PASS_NUMBER] == 1
    started = time.monotonic()
    await live.world.save(dataclasses.replace(
        live.world.control, card_revision=live.world.control.card_revision + 1))
    await _until(lambda: live.sio.sessions[SID].get(SESSION_PASS_NUMBER) == 2)
    print(f"\nMEASURED changed_control_new_pass_ms={round((time.monotonic() - started) * 1000)}")
    assert (await _command(live))["status"] == "accepted"
    assert live.sio.closed == []


@pytest.mark.asyncio
async def test_with_real_cards_a_control_that_withdraws_the_grant_decides_the_next_command(live):
    await _connect(live)
    assert (await _command(live))["status"] == "accepted"
    started = time.monotonic()
    await live.world.save(dataclasses.replace(
        live.world.control, card_revision=live.world.control.card_revision + 1, resource_grants={},
        resource_operations={}))
    # The old pass goes at once, and no new one is given: the Card no longer covers the resource.
    await _until(lambda: SESSION_PASS not in live.sio.sessions[SID] or SID in live.sio.closed)
    await asyncio.sleep(0.2)  # time for a renewal, which must give none
    print(f"\nMEASURED withdrawing_control_pass_gone_ms={round((time.monotonic() - started) * 1000)}"
          f" closed={SID in live.sio.closed} has_pass={SESSION_PASS in live.sio.sessions[SID]}")
    assert SESSION_PASS not in live.sio.sessions[SID]
    ack = await _command(live)
    assert ack["status"] == "rejected", ack
    print(f"MEASURED then rejected_as={ack['rejected'][0]['error_type']}")


@pytest.mark.asyncio
async def test_with_real_cards_a_control_in_a_change_gives_the_pass_after_it_with_no_warning(live, monkeypatch, caplog):
    """A bound Card read while its Control is under the change marker answers that the Control is unavailable: the
    socket stays on the Card without a warning, and gets its pass from the change's last entry."""
    monkeypatch.setattr(passes_module, "_retry_delay", lambda attempt: 0.3)
    caplog.set_level("INFO", logger="kdcube.data_bus.card_passes")
    await _connect(live)
    control, mutation = live.world.control, uuid.uuid4().hex
    assert await live.world.cache.claim_transition(
        control.access_id, mutation_id=mutation, expected_revision=control.card_revision, ttl_seconds=30,
        card_kind=control.card_kind)
    await _until(lambda: SESSION_PASS not in live.sio.sessions[SID])
    await asyncio.sleep(0.5)  # the renewal and a retry run while the Control is in its change
    assert SESSION_PASS not in live.sio.sessions[SID]
    ack = await _command(live)
    print(f"\nMEASURED during_control_change={ack['status']} {ack.get('rejected')}")
    # Checked on the Card meanwhile, which refuses while its Control is in a change (503: try again).
    assert ack["status"] == "rejected", ack
    assert (ack["rejected"][0]["status"], ack["rejected"][0]["error_type"]) == (503, "delegated_card_unavailable")
    started = time.monotonic()
    assert await live.world.cache.commit_projection(
        dataclasses.replace(control, card_revision=control.card_revision + 1), mutation_id=mutation, ttl_seconds=600)
    await _until(lambda: live.sio.sessions[SID].get(SESSION_PASS_NUMBER) == 2)
    print(f"\nMEASURED control_change_end_new_pass_ms={round((time.monotonic() - started) * 1000)}")
    assert not [r for r in caplog.records if r.levelname == "WARNING"], [r.getMessage() for r in caplog.records]
    assert live.sio.closed == []
