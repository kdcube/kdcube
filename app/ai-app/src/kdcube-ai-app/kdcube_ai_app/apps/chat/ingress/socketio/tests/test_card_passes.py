# SPDX-License-Identifier: MIT

"""Ingress's Card passes: a command through the door reads no Card, and the stream keeps the passes true.

The Card reads are counted at both ends (ingress and the worker), so "no read" is measured. The stream reader is a
stand-in that says what part 1's ``AuthorityChangeReader`` says: current or not, and what one read gave.
"""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import pytest
from connection_hub.delegated_credentials.change_signal import AuthorityChange, ChangeBatch
from connection_hub.delegated_credentials.live_grant import AUTHORITY_UPDATE_REASONS, AUTHORITY_UPDATE_RETRY_SECONDS

from kdcube_ai_app.apps.chat.ingress.socketio import card_passes as passes_module
from kdcube_ai_app.apps.chat.ingress.socketio.card_passes import SESSION_PASS, SESSION_PASS_NUMBER, CardPasses
from kdcube_ai_app.apps.chat.ingress.socketio.data_bus import publish as pub
from kdcube_ai_app.apps.chat.ingress.socketio.tests.test_data_bus_publish import (
    FakeRedis, _app, _patch_registered_bundle, _socket_session,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.card_pass import (
    PASS_FIELD,
    SENT_AT_FIELD,
    issue_pass,
    read_pass,
)
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus import worker as worker_module
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.worker import _resolve_live_delegated_actor
from kdcube_ai_app.apps.chat.sdk.runtime.tests.data_bus.test_card_pass import _Card, _pem

RESOURCE = "https://service.example.test/mcp"
CARD, OTHER = "aut_0123456789abcdef", "aut_fedcba9876543210"
SCOPE = ("tenant-a", "project-a")


class _Sio:
    """The sockets of one process: their sessions, and which were closed."""

    def __init__(self) -> None:
        self.sessions: dict[str, dict] = {}
        self.closed: list[str] = []
        self.frames: list[tuple] = []  # (event, data, to, room, the socket's pass when it was sent)

    async def emit(self, event, data=None, *, to=None, room=None, **kwargs):
        self.frames.append((event, data, to, room, (self.sessions.get(to) or {}).get(SESSION_PASS)))

    async def get_session(self, sid):
        return dict(self.sessions[sid])

    async def save_session(self, sid, session):
        self.sessions[sid] = dict(session)

    async def disconnect(self, sid):
        self.closed.append(sid)


class _Reader:
    def __init__(self, current: bool = True) -> None:
        self.current = current

    def takes_commands(self) -> bool:
        return self.current


def _scope(access_id: str = CARD) -> dict:
    return {"credential_kind": "delegated_card", "tenant": SCOPE[0], "project": SCOPE[1],
            "bundle_id": "task-tracker@1-0", "resource": RESOURCE, "access_id": access_id, "client_id": "client",
            "grantor_user_id": "owner", "delegate_identity": "agent", "expires_at": int(time.time()) + 3600}


@pytest.fixture
def keys():
    from cryptography.hazmat.primitives.asymmetric import ec

    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials import card_pass

    return card_pass._parse_keys(_pem(ec.generate_private_key(ec.SECP256R1())), "")


def composed(read, *, project: str = ""):
    """A Card read as Connection Hub's composition gives it: the Card is the Effective Card; bound to a project's
    application Control when ``project`` is named, else to none."""
    async def composition(*args, **kwargs):
        card = await read(*args, **kwargs)
        if card is None:
            return None
        if not project:
            return SimpleNamespace(caller_card=SimpleNamespace(control_card=None), control_card=None,
                                   effective_card=card)
        control_id = f"control-{project}"
        return SimpleNamespace(
            caller_card=SimpleNamespace(control_card=SimpleNamespace(
                control_id=control_id, issuer_ref=project, issuer_kind="application")),
            control_card=SimpleNamespace(access_id=control_id, issuer_ref=project, issuer_kind="application"),
            effective_card=card)

    return composition


@pytest.fixture
def card_reads(monkeypatch):
    counted: list[str] = []

    async def read(*args, **kwargs):
        counted.append(f"{kwargs.get('access_id')}")
        return _Card(access_id=kwargs.get("access_id") or CARD)

    monkeypatch.setattr(passes_module, "resolve_live_grant_composition", composed(read))
    monkeypatch.setattr(passes_module, "delegated_card_store", lambda **scope: None)
    monkeypatch.setattr(worker_module, "resolve_live_grant_card", read)
    monkeypatch.setattr(worker_module, "resolve_live_grant_for", read)
    monkeypatch.setattr(worker_module, "delegated_card_store", lambda **scope: None)
    monkeypatch.setattr(pub, "resolve_live_grant_for", read)
    return counted


def _passes(sio, keys, *, current: bool = True) -> CardPasses:
    async def the_keys():
        return keys

    passes = CardPasses(sio, lambda: None, keys=the_keys)
    passes._listen = lambda scope: passes._readers.setdefault(scope, _Reader(current))  # no task in a unit test
    return passes


async def _connect(passes, sio, sid, access_id=CARD):
    sio.sessions[sid] = {**_socket_session(), "data_bus_scope": _scope(access_id)}
    return await passes.connected(sid, data_bus_scope=_scope(access_id))


async def _publish(passes, sio, redis, sid="socket-1"):
    session = sio.sessions[sid]
    return await pub.DataBusSocketIOIngress(app=_app(redis), card_passes=passes).handle_publish(
        sid=sid, socket_session=session, data={"bundle_id": "task-tracker@1-0", "messages": [
            {"message_id": "m-1", "subject": "made.up", "object_ref": "thing:1", "idempotency_key": "op-1",
             "payload": {}}]})


async def test_a_command_with_its_sockets_pass_is_decided_without_a_card_read(monkeypatch, keys, card_reads):
    _patch_registered_bundle(monkeypatch)
    monkeypatch.setattr(worker_module, "pass_keys", lambda: asyncio.sleep(0, keys))
    sio, redis = _Sio(), FakeRedis()
    passes = _passes(sio, keys)
    assert await _connect(passes, sio, "socket-1")
    assert card_reads == [CARD], "the Card is read once, when the socket connects"
    assert sio.sessions["socket-1"][SESSION_PASS_NUMBER] == 1

    ack = await _publish(passes, sio, redis)
    assert ack["status"] == "accepted"
    assert card_reads == [CARD], "ingress read no Card for the command"
    record = json.loads(redis.streams["kdcube:data-bus:tenant-a:project-a:task-tracker@1-0:messages"][0][1]["json"])
    assert record["actor"]["identity_authority"][PASS_FIELD] == sio.sessions["socket-1"][SESSION_PASS]
    decided = await _resolve_live_delegated_actor(
        None, tenant=SCOPE[0], project=SCOPE[1], actor=record["actor"],
        connection_id=record["reply"]["socket_id"])
    assert card_reads == [CARD], "the worker read no Card either"
    assert PASS_FIELD not in decided["identity_authority"]
    assert SENT_AT_FIELD not in decided["identity_authority"]
    assert decided["identity_authority"]["operations"] == ["made.up.read", "made.up.write"]


async def test_while_the_changes_are_not_current_a_command_is_answered_to_retry(monkeypatch, keys, card_reads):
    _patch_registered_bundle(monkeypatch)
    sio, redis = _Sio(), FakeRedis()
    passes = _passes(sio, keys, current=False)
    await _connect(passes, sio, "socket-1")
    ack = await _publish(passes, sio, redis)
    assert ack["status"] == "rejected"
    rejection = ack["rejected"][0]
    assert (rejection["error_type"], rejection["status"], rejection["retryable"]) == (
        "delegated_card_unavailable", 503, True)
    assert not redis.streams, "never stored, never dropped silently: the client is told to send again"


async def test_without_a_key_the_socket_gets_no_pass_and_its_commands_read_the_card(monkeypatch, card_reads):
    _patch_registered_bundle(monkeypatch)
    sio, redis = _Sio(), FakeRedis()

    async def no_keys():
        return None

    passes = CardPasses(sio, lambda: None, keys=no_keys)
    assert not await _connect(passes, sio, "socket-1")
    assert SESSION_PASS not in sio.sessions["socket-1"] and card_reads == []
    assert (await _publish(passes, sio, redis))["status"] == "accepted"
    assert card_reads == [CARD], "today's check on the Card"


async def test_an_ended_card_closes_its_sockets_only(keys, card_reads):
    sio = _Sio()
    passes = _passes(sio, keys)
    await _connect(passes, sio, "socket-1")
    await _connect(passes, sio, "socket-2", OTHER)
    await passes.apply(SCOPE, ChangeBatch((AuthorityChange(card=CARD, ended=True),)))
    assert sio.closed == ["socket-1"]


async def test_a_possibly_missed_change_closes_every_card_socket_of_the_scope(keys, card_reads):
    sio = _Sio()
    passes = _passes(sio, keys)
    await _connect(passes, sio, "socket-1")
    await _connect(passes, sio, "socket-2", OTHER)
    await passes.apply(SCOPE, ChangeBatch((), close_all=True))
    assert sorted(sio.closed) == ["socket-1", "socket-2"]


async def test_a_changed_card_takes_its_pass_away_at_once_and_gives_a_new_one(keys, card_reads):
    sio = _Sio()
    passes = _passes(sio, keys)
    await _connect(passes, sio, "socket-1")
    await _connect(passes, sio, "socket-2", OTHER)
    unchanged = sio.sessions["socket-2"][SESSION_PASS]
    await passes.apply(SCOPE, ChangeBatch((AuthorityChange(card=CARD),)))
    assert SESSION_PASS not in sio.sessions["socket-1"], "until the new pass, its commands read the Card"
    await asyncio.gather(*passes._renewals.values())
    renewed = read_pass(keys, sio.sessions["socket-1"][SESSION_PASS], connection_id="socket-1", access_id=CARD,
                        resource=RESOURCE)
    assert renewed.number == 2
    assert sio.sessions["socket-2"][SESSION_PASS] == unchanged, "another Card's socket keeps its pass"
    assert sio.closed == []


async def test_a_changed_control_renews_every_card_socket_of_the_scope(monkeypatch, keys, card_reads):
    monkeypatch.setattr(passes_module.random, "uniform", lambda low, high: 0.0)
    sio = _Sio()
    passes = _passes(sio, keys)
    await _connect(passes, sio, "socket-1")
    await _connect(passes, sio, "socket-2", OTHER)
    await passes.apply(SCOPE, ChangeBatch((AuthorityChange(control="ctl_0123456789abcdef"),)))
    assert all(SESSION_PASS not in sio.sessions[sid] for sid in ("socket-1", "socket-2"))
    await asyncio.gather(*passes._renewals.values())
    assert [sio.sessions[sid][SESSION_PASS_NUMBER] for sid in ("socket-1", "socket-2")] == [2, 2]


async def test_a_card_that_is_gone_at_renewal_closes_its_socket(monkeypatch, keys, card_reads):
    sio = _Sio()
    passes = _passes(sio, keys)
    await _connect(passes, sio, "socket-1")

    async def gone(*args, **kwargs):
        return None

    monkeypatch.setattr(passes_module, "resolve_live_grant_composition", gone)
    await passes.apply(SCOPE, ChangeBatch((AuthorityChange(card=CARD),)))
    await asyncio.gather(*passes._renewals.values())
    assert sio.closed == ["socket-1"]


async def test_a_held_person_loses_their_connections_and_nobody_else_does(monkeypatch, keys, card_reads):
    """Connection Hub's entry for a hold names no Card, so every socket asks again; only the held person's closes."""
    monkeypatch.setattr(passes_module.random, "uniform", lambda low, high: 0.0)
    sio = _Sio()
    passes = _passes(sio, keys)
    await _connect(passes, sio, "socket-1")
    await _connect(passes, sio, "socket-2", OTHER)
    read = passes_module.resolve_live_grant_composition

    async def held(*args, **kwargs):
        if kwargs["access_id"] == CARD:
            raise passes_module.LiveGrantCardError("grantor_held")
        return await read(*args, **kwargs)

    monkeypatch.setattr(passes_module, "resolve_live_grant_composition", held)
    await passes.apply(SCOPE, ChangeBatch((AuthorityChange(),)))
    await _renewals_done(passes)
    assert sio.closed == ["socket-1"]
    assert sio.sessions["socket-2"][SESSION_PASS_NUMBER] == 2


async def test_a_change_that_gives_two_entries_reads_each_card_once(monkeypatch, keys, card_reads):
    """A change gives an entry when it begins and one at its last step: each socket's one planned renewal is planned
    again in its place, so the Card is read once, not twice."""
    monkeypatch.setattr(passes_module.random, "uniform", lambda low, high: 0.05)
    sio = _Sio()
    passes = _passes(sio, keys)
    await _connect(passes, sio, "socket-1")
    await _connect(passes, sio, "socket-2", OTHER)
    del card_reads[:]
    control = AuthorityChange(control="ctl_0123456789abcdef")
    await passes.apply(SCOPE, ChangeBatch((control,)))
    await passes.apply(SCOPE, ChangeBatch((control,)))
    assert len(passes._renewals) == 2
    await asyncio.gather(*passes._renewals.values())
    assert sorted(card_reads) == sorted([CARD, OTHER])
    assert [sio.sessions[sid][SESSION_PASS_NUMBER] for sid in ("socket-1", "socket-2")] == [2, 2]
    assert passes._renewals == {}


def _in_a_change(monkeypatch, times: int | None, reason: str = "card_updating",
                 error: Exception | None = None) -> list[int]:
    """The Card answers ``reason`` (or fails with ``error``) ``times`` times (always when None), then as it is."""
    monkeypatch.setattr(passes_module, "_retry_delay", lambda attempt: 0.001)
    read = passes_module.resolve_live_grant_composition
    asked = [0]

    async def updating(*args, **kwargs):
        asked[0] += 1
        if times is None or asked[0] <= times:
            raise error or passes_module.LiveGrantCardError(reason)
        return await read(*args, **kwargs)

    monkeypatch.setattr(passes_module, "resolve_live_grant_composition", updating)
    return asked


async def _renewals_done(passes) -> None:
    while passes._renewals:
        await asyncio.gather(*list(passes._renewals.values()))


async def test_a_card_in_a_change_gives_no_pass_yet_and_is_asked_again(monkeypatch, keys, card_reads):
    sio = _Sio()
    passes = _passes(sio, keys)
    await _connect(passes, sio, "socket-1")
    asked = _in_a_change(monkeypatch, 2)
    await passes.apply(SCOPE, ChangeBatch((AuthorityChange(card=CARD),)))
    await _renewals_done(passes)
    assert asked == [3]
    assert sio.sessions["socket-1"][SESSION_PASS_NUMBER] == 2
    assert sio.closed == []


@pytest.mark.parametrize("reason", sorted(AUTHORITY_UPDATE_REASONS | {
    "card_version_effects_pending", "control_card_dependency_changed", "control_card_lookup_unavailable"}))
async def test_every_reason_of_a_change_is_asked_again(monkeypatch, keys, card_reads, reason):
    sio = _Sio()
    passes = _passes(sio, keys)
    await _connect(passes, sio, "socket-1")
    asked = _in_a_change(monkeypatch, 1, reason)
    await passes.apply(SCOPE, ChangeBatch((AuthorityChange(card=CARD),)))
    await _renewals_done(passes)
    assert asked == [2]
    assert sio.sessions["socket-1"][SESSION_PASS_NUMBER] == 2


async def test_a_card_that_does_not_fit_is_not_asked_again(monkeypatch, keys, card_reads):
    sio = _Sio()
    passes = _passes(sio, keys)
    await _connect(passes, sio, "socket-1")
    asked = _in_a_change(monkeypatch, None, "client_id_mismatch")
    await passes.apply(SCOPE, ChangeBatch((AuthorityChange(card=CARD),)))
    await _renewals_done(passes)
    assert asked == [1]
    assert SESSION_PASS not in sio.sessions["socket-1"]


def test_the_waits_are_short_first_then_a_marker_s_lifetime_then_a_minute():
    waits = [passes_module._retry_delay(attempt) for attempt in range(14)]
    assert waits == [1, 2, 4, 8, 15, 15, 15, 15, 15, 15, 15, 60, 60, 60]
    assert sum(passes_module.UPDATING_RETRY_DELAYS) == AUTHORITY_UPDATE_RETRY_SECONDS


async def test_a_card_that_stays_in_a_change_is_asked_until_it_answers(monkeypatch, keys, card_reads, caplog):
    """A change that stopped before its last step writes no last entry. The socket stays on the Card (every command
    checked on it), asks on after the planned waits, says so once, and gets its pass when the Card answers."""
    sio = _Sio()
    passes = _passes(sio, keys)
    await _connect(passes, sio, "socket-1")
    tries = 2 * len(passes_module.UPDATING_RETRY_DELAYS)
    asked = _in_a_change(monkeypatch, tries)
    await passes.apply(SCOPE, ChangeBatch((AuthorityChange(card=CARD),)))
    assert SESSION_PASS not in sio.sessions["socket-1"]
    await _renewals_done(passes)
    assert asked == [tries + 1]
    assert sio.sessions["socket-1"][SESSION_PASS_NUMBER] == 2
    assert sio.closed == []
    assert len([record for record in caplog.records if "still no pass" in record.getMessage()]) == 1


async def test_a_closed_socket_is_not_asked_again(monkeypatch, keys, card_reads):
    sio = _Sio()
    passes = _passes(sio, keys)
    await _connect(passes, sio, "socket-1")
    asked = _in_a_change(monkeypatch, None)
    await passes.apply(SCOPE, ChangeBatch((AuthorityChange(card=CARD),)))
    while asked[0] < 3:
        await asyncio.sleep(0)
    passes.disconnected("socket-1")
    before = asked[0]
    await asyncio.sleep(0.02)
    assert asked == [before] and passes._renewals == {}


@pytest.mark.parametrize("way", ["command", "change"])
async def test_a_socket_that_closes_while_its_renewal_is_planned_is_asked_once_at_most(
        monkeypatch, keys, card_reads, way):
    """A command, or a change, waits for the keys before it plans the renewal. The socket closes in that wait."""
    sio = _Sio()
    passes = _passes(sio, keys)
    await _connect(passes, sio, "socket-1")
    asked = _in_a_change(monkeypatch, None)
    session = {**sio.sessions["socket-1"], SESSION_PASS: "an ended pass"}

    async def closed_meanwhile():
        passes.disconnected("socket-1")
        return keys

    monkeypatch.setattr(passes, "_keys", closed_meanwhile)
    if way == "command":
        await passes.pass_for_command("socket-1", socket_session=session, data_bus_scope=_scope())
    else:
        await passes.apply(SCOPE, ChangeBatch((AuthorityChange(card=CARD),)))
    planned = list(passes._renewals.values())
    assert planned, "the renewal was planned for the closed socket"
    await asyncio.gather(*planned)
    await asyncio.sleep(0.02)
    assert asked == [1] and passes._renewals == {}


async def test_a_read_that_fails_is_asked_again(monkeypatch, keys, card_reads):
    sio = _Sio()
    passes = _passes(sio, keys)
    await _connect(passes, sio, "socket-1")
    asked = _in_a_change(monkeypatch, 2, error=ConnectionError("no store"))
    await passes.apply(SCOPE, ChangeBatch((AuthorityChange(card=CARD),)))
    await _renewals_done(passes)
    assert asked == [3]
    assert sio.sessions["socket-1"][SESSION_PASS_NUMBER] == 2


async def test_a_socket_that_connects_while_its_card_is_in_a_change_gets_its_pass_after_it(
        monkeypatch, keys, card_reads):
    sio = _Sio()
    passes = _passes(sio, keys)
    asked = _in_a_change(monkeypatch, 1)
    assert await _connect(passes, sio, "socket-1") is False
    await _renewals_done(passes)
    assert asked == [2]
    assert sio.sessions["socket-1"][SESSION_PASS_NUMBER] == 1


async def test_a_busy_socket_with_an_ended_pass_is_renewed_once(monkeypatch, keys, card_reads):
    """Each command of a socket whose pass ended asks for its renewal: only the first plans one, so a later command
    never cancels it while it reads the Card."""
    sio = _Sio()
    passes = _passes(sio, keys)
    await _connect(passes, sio, "socket-1")
    del card_reads[:]
    read = passes_module.resolve_live_grant_composition

    started = []

    async def slow(*args, **kwargs):
        started.append(kwargs.get("access_id"))
        await asyncio.sleep(0.02)
        return await read(*args, **kwargs)

    old, real = sio.sessions["socket-1"][SESSION_PASS], passes_module.read_pass

    def ended(keys_, token, **kwargs):
        if token == old:
            raise passes_module.PassNotUsable("pass_expired")
        return real(keys_, token, **kwargs)

    monkeypatch.setattr(passes_module, "resolve_live_grant_composition", slow)
    monkeypatch.setattr(passes_module, "read_pass", ended)
    for _ in range(20):
        card, token, rejection = await passes.pass_for_command(
            "socket-1", socket_session=sio.sessions["socket-1"], data_bus_scope=_scope())
        assert rejection is None
        if token is not None:
            break  # the renewed pass
        await asyncio.sleep(0.005)
    assert token is not None, "renewed while its commands keep coming"
    assert started == [CARD] and card_reads == [CARD]
    assert sio.sessions["socket-1"][SESSION_PASS_NUMBER] == 2


async def test_a_connect_in_a_change_does_not_push_back_a_sooner_renewal_nor_plan_one_for_a_gone_socket(
        monkeypatch, keys, card_reads):
    sio = _Sio()
    passes = _passes(sio, keys)
    _in_a_change(monkeypatch, None)
    monkeypatch.setattr(passes_module, "_retry_delay", lambda attempt: 30.0)
    issue = passes._issue

    heard = []

    async def while_a_change_is_heard(sid, **kwargs):
        got = await issue(sid, **kwargs)
        if not heard:  # an entry of the change came meanwhile, once
            heard.append(sid)
            passes._renew_later(sid, delay=5.0, **kwargs)
        return got

    monkeypatch.setattr(passes, "_issue", while_a_change_is_heard)
    await _connect(passes, sio, "socket-1")
    assert heard == ["socket-1"]
    assert len(passes._renewals) == 1, "the connect planned nothing besides the sooner renewal"
    passes.stop()
    passes = _passes(sio, keys)
    issue = passes._issue

    async def and_gone(sid, **kwargs):
        got = await issue(sid, **kwargs)
        passes.disconnected(sid)
        return got

    monkeypatch.setattr(passes, "_issue", and_gone)
    await _connect(passes, sio, "socket-2", OTHER)
    assert "socket-2" not in passes._renewals
    passes.stop()


async def test_a_disconnected_socket_s_planned_renewal_is_cancelled(monkeypatch, keys, card_reads):
    monkeypatch.setattr(passes_module.random, "uniform", lambda low, high: 5.0)
    sio = _Sio()
    passes = _passes(sio, keys)
    await _connect(passes, sio, "socket-1")
    await _connect(passes, sio, "socket-2", OTHER)
    await passes.apply(SCOPE, ChangeBatch((AuthorityChange(control="ctl_0123456789abcdef"),)))
    planned = passes._renewals["socket-1"]
    passes.disconnected("socket-1")
    await asyncio.sleep(0)
    assert planned.cancelled() and "socket-1" not in passes._renewals
    passes.stop()


async def test_a_disconnected_socket_is_forgotten_and_the_last_one_stops_the_reader(keys, card_reads):
    sio = _Sio()
    passes = _passes(sio, keys)
    await _connect(passes, sio, "socket-1")
    assert SCOPE in passes._readers
    passes.disconnected("socket-1")
    assert SCOPE not in passes._readers and SCOPE not in passes._sockets


def test_the_pass_is_issued_for_the_socket_it_is_kept_with(keys):
    token = issue_pass(keys, _Card(), connection_id="socket-1", resource=RESOURCE, number=1)
    assert read_pass(keys, token, connection_id="socket-1", access_id=CARD, resource=RESOURCE).number == 1
    _ = SimpleNamespace  # the stand-ins above are all a unit test needs
