# SPDX-License-Identifier: MIT

"""A Card socket is told about its own pass, so a client answers a read from its copy only when the server would.

One test per condition the frames must meet: only to that socket; no bearer, the keys exact;
a withdrawal on every end of a pass, before it goes; ``exp`` in the frame; one frame per change, none per command; a
frame that can't be sent changes nothing here.
"""

from __future__ import annotations

import asyncio
import time

from connection_hub.delegated_credentials.change_signal import AuthorityChange, ChangeBatch

from kdcube_ai_app.apps.chat.ingress.socketio import card_passes as passes_module
from kdcube_ai_app.apps.chat.ingress.socketio.card_passes import (
    PASS_FRAME,
    PASS_WITHDRAWN_FRAME,
    SESSION_PASS,
    SESSION_PASS_NUMBER,
)
from kdcube_ai_app.apps.chat.ingress.socketio.tests.test_card_passes import (  # noqa: F401 - fixtures
    CARD,
    OTHER,
    RESOURCE,
    SCOPE,
    FakeRedis,
    _connect,
    _passes,
    _publish,
    _renewals_done,
    _Sio,
    card_reads,
    composed,
    keys,
)
from kdcube_ai_app.apps.chat.ingress.socketio.tests.test_data_bus_publish import _patch_registered_bundle
from kdcube_ai_app.apps.chat.sdk.runtime.tests.data_bus.test_card_pass import _Card

KEYS = {"n", "aid", "rev", "exp", "res", "grants", "ops", "selected"}


def _told(sio, sid=None):
    """The pass frames sent, as (type, data, to, room, the socket's pass then), for one socket or all."""
    return [(data["type"], data["data"], to, room, held) for event, data, to, room, held in sio.frames
            if event == "chat_service" and data["type"] in (PASS_FRAME, PASS_WITHDRAWN_FRAME)
            and (sid is None or to == sid)]


async def test_each_frame_goes_to_its_own_socket_only(keys, card_reads):
    sio = _Sio()
    passes = _passes(sio, keys)
    assert await _connect(passes, sio, "socket-1", CARD)
    assert await _connect(passes, sio, "socket-2", OTHER)
    await passes.apply(SCOPE, ChangeBatch((AuthorityChange(card=CARD),)))
    await _renewals_done(passes)
    assert all(to and room is None for _kind, _data, to, room, _held in _told(sio))
    assert [kind for kind, *_ in _told(sio, "socket-2")] == [PASS_FRAME], "the other Card's socket heard only its own"
    assert [kind for kind, *_ in _told(sio, "socket-1")] == [PASS_FRAME, PASS_WITHDRAWN_FRAME, PASS_FRAME]


async def test_the_frame_holds_what_a_read_is_decided_on_and_no_bearer(keys, card_reads):
    sio = _Sio()
    passes = _passes(sio, keys)
    await _connect(passes, sio, "socket-1")
    (kind, data, *_rest), = _told(sio)
    assert kind == PASS_FRAME and set(data) == KEYS
    token = sio.sessions["socket-1"][SESSION_PASS]
    flat = repr(data)
    assert token not in flat and token.split(".")[-1] not in flat, "neither the pass nor its signature"
    assert (data["n"], data["aid"], data["rev"], data["res"]) == (1, CARD, 7, RESOURCE)
    assert data["grants"] == ["use"]
    # As the worker selects them for this resource: what a command is decided on, with the grants.
    assert data["ops"] == ["made.up.read", "made.up.write"]
    # The stand-in Card declares an application policy: its selection is the "*" row, which it lacks, so none.
    assert data["selected"] == []


async def test_ops_are_the_cards_operations_for_this_resource_only(monkeypatch, keys):
    async def read(*args, **kwargs):
        return _Card(access_id=kwargs.get("access_id") or CARD, resource_operations={
            RESOURCE: ("made.up.read",), "https://other.example.test/mcp": ("other.write",)})

    monkeypatch.setattr(passes_module, "resolve_live_grant_composition", composed(read))
    monkeypatch.setattr(passes_module, "delegated_card_store", lambda **scope: None)
    sio = _Sio()
    await _connect(_passes(sio, keys), sio, "socket-1")
    assert _told(sio)[0][1]["ops"] == ["made.up.read"], "as the worker selects them: never another resource's"


async def test_a_card_without_an_application_policy_says_selected_null(monkeypatch, keys):
    async def read(*args, **kwargs):
        return _Card(access_id=kwargs.get("access_id") or CARD, properties={})

    monkeypatch.setattr(passes_module, "resolve_live_grant_composition", composed(read))
    monkeypatch.setattr(passes_module, "delegated_card_store", lambda **scope: None)
    sio = _Sio()
    await _connect(_passes(sio, keys), sio, "socket-1")
    assert _told(sio)[0][1]["selected"] is None


async def test_exp_is_when_the_pass_ends(keys, card_reads):
    sio = _Sio()
    before = int(time.time())
    await _connect(_passes(sio, keys), sio, "socket-1")
    end = _told(sio)[0][1]["exp"]
    assert before + 3600 <= end <= int(time.time()) + 3600, "the pass's hour: the stand-in Card lasts two"


async def test_every_end_of_a_pass_is_told_before_it_goes(monkeypatch, keys, card_reads):
    monkeypatch.setattr(passes_module.random, "uniform", lambda low, high: 0.0)
    ends = {
        "a changed Card": lambda passes: passes.apply(SCOPE, ChangeBatch((AuthorityChange(card=CARD),))),
        "an ended Card": lambda passes: passes.apply(SCOPE, ChangeBatch((AuthorityChange(card=CARD, ended=True),))),
        "close_all": lambda passes: passes.apply(SCOPE, ChangeBatch((), close_all=True)),
        "a close": lambda passes: passes._close("socket-1", reason="test"),
    }
    for name, end in ends.items():
        sio = _Sio()
        passes = _passes(sio, keys)
        await _connect(passes, sio, "socket-1")
        await end(passes)
        withdrawn = [frame for frame in _told(sio) if frame[0] == PASS_WITHDRAWN_FRAME]
        assert len(withdrawn) == 1, name
        _kind, data, _to, _room, held = withdrawn[0]
        assert data == {"n": 1}, name
        assert held, f"{name}: told while the pass was still kept here, never after"
        if passes._renewals:
            await _renewals_done(passes)


async def test_a_failed_renewal_and_a_pass_that_no_longer_fits_are_told(monkeypatch, keys, card_reads):
    sio = _Sio()
    passes = _passes(sio, keys)
    await _connect(passes, sio, "socket-1")

    async def broken(*args, **kwargs):
        raise RuntimeError("the Card store is down")

    monkeypatch.setattr(passes_module, "resolve_live_grant_composition", broken)
    passes._renew_later("socket-1", keys=keys, data_bus_scope=sio.sessions["socket-1"]["data_bus_scope"], delay=0.0)
    first = passes._renewals["socket-1"]
    await first
    assert passes._renewals["socket-1"] is not first, "the next try is planned"
    passes.disconnected("socket-1")
    assert [kind for kind, *_ in _told(sio)] == [PASS_FRAME, PASS_WITHDRAWN_FRAME]
    assert SESSION_PASS not in sio.sessions["socket-1"]

    sio = _Sio()
    passes = _passes(sio, keys)
    monkeypatch.setattr(passes_module, "resolve_live_grant_composition",
                        composed(lambda *a, **k: asyncio.sleep(0, _Card(access_id=CARD))))
    await _connect(passes, sio, "socket-1")
    monkeypatch.setattr(passes_module, "issue_pass", lambda *a, **k: None)  # a Card now Strict, or too long
    assert not await passes._issue("socket-1", keys=keys, data_bus_scope=sio.sessions["socket-1"]["data_bus_scope"])
    assert [(kind, data) for kind, data, *_ in _told(sio)][-1] == (PASS_WITHDRAWN_FRAME, {"n": 1})
    assert SESSION_PASS not in sio.sessions["socket-1"]


async def test_a_renewal_is_told_with_a_higher_number(keys, card_reads):
    sio = _Sio()
    passes = _passes(sio, keys)
    await _connect(passes, sio, "socket-1")
    await passes.apply(SCOPE, ChangeBatch((AuthorityChange(card=CARD),)))
    await _renewals_done(passes)
    numbers = [(kind, data["n"]) for kind, data, *_ in _told(sio)]
    assert numbers == [(PASS_FRAME, 1), (PASS_WITHDRAWN_FRAME, 1), (PASS_FRAME, 2)]
    assert sio.sessions["socket-1"][SESSION_PASS_NUMBER] == 2


async def test_commands_are_never_told(monkeypatch, keys, card_reads):
    _patch_registered_bundle(monkeypatch)
    sio = _Sio()
    passes = _passes(sio, keys)
    await _connect(passes, sio, "socket-1")
    told = len(_told(sio))
    redis = FakeRedis()
    for _ in range(3):
        await _publish(passes, sio, redis)
    assert len(_told(sio)) == told, "one frame per change of the pass, none per command"


async def test_a_frame_that_cant_be_sent_changes_nothing_here(keys, card_reads):
    class Deaf(_Sio):
        async def emit(self, *args, **kwargs):
            raise ConnectionError("gone")

    sio = Deaf()
    passes = _passes(sio, keys)
    assert await _connect(passes, sio, "socket-1"), "the pass is kept and used as before"
    assert sio.sessions["socket-1"][SESSION_PASS]
    assert sio.closed == []
    # A withdrawal that can't be told closes the socket: its client must never keep a pass this process dropped.
    await passes.apply(SCOPE, ChangeBatch((AuthorityChange(card=CARD),)))
    assert sio.closed == ["socket-1"] and not passes._held("socket-1"), "closed, and nothing is decided on it here"
    if passes._renewals:
        await _renewals_done(passes)


# As python-socketio 5.13 / engineio 4.15: a
# closed socket's session can't be read or saved, and one socket that can't be told never stops a change for the others.
class EngineIoLike(_Sio):
    """As python-socketio 5.13 / engineio 4.15: a closed socket's session can't be read or saved; socket-1 is deaf."""

    async def emit(self, event, data=None, *, to=None, room=None, **kwargs):
        if to == "socket-1" and (data or {}).get("type") == PASS_WITHDRAWN_FRAME:
            raise ConnectionError("gone")
        await super().emit(event, data, to=to, room=room, **kwargs)

    async def get_session(self, sid):
        if sid in self.closed:
            raise KeyError("Session is disconnected")
        return await super().get_session(sid)

    async def save_session(self, sid, session):
        if sid in self.closed:
            raise KeyError("Session is disconnected")
        await super().save_session(sid, session)


async def test_one_deaf_socket_does_not_stop_the_change_for_the_others(monkeypatch, keys, card_reads):
    monkeypatch.setattr(passes_module.random, "uniform", lambda low, high: 0.0)
    sio = EngineIoLike()
    passes = _passes(sio, keys)
    assert await _connect(passes, sio, "socket-1")
    assert await _connect(passes, sio, "socket-2")
    await passes.apply(SCOPE, ChangeBatch((AuthorityChange(card=CARD),)))  # must not raise
    assert sio.closed == ["socket-1"]
    told_2 = [data["type"] for event, data, to, room, held in sio.frames if to == "socket-2"]
    assert PASS_WITHDRAWN_FRAME in told_2, "socket-2 must still hear its withdrawal"
    if passes._renewals:
        await _renewals_done(passes)
    assert sio.sessions["socket-2"].get(SESSION_PASS), "socket-2 gets its new pass"


async def test_a_close_of_a_deaf_socket_still_forgets_it(keys, card_reads):
    sio = EngineIoLike()
    passes = _passes(sio, keys)
    assert await _connect(passes, sio, "socket-1")
    await passes._close("socket-1", reason="test")  # must not raise
    assert not passes._held("socket-1")


PROJECT = "work:project:project-a"


def _bound(monkeypatch, project=PROJECT, **binding):
    """The Card bound to ``project``'s application Control; ``binding`` changes one coordinate of the Card's binding."""
    async def read(*args, **kwargs):
        return _Card(access_id=kwargs.get("access_id") or CARD)

    compose = composed(read, project=project)

    async def composition(*args, **kwargs):
        result = await compose(*args, **kwargs)
        if binding and result is not None:
            fields = {**vars(result.caller_card.control_card), **binding}
            result.caller_card.control_card = type(result.caller_card.control_card)(**fields)
        return result

    monkeypatch.setattr(passes_module, "resolve_live_grant_composition", composition)
    monkeypatch.setattr(passes_module, "delegated_card_store", lambda **scope: None)


async def test_a_card_bound_to_a_project_control_is_told_that_project_to_its_socket_only(monkeypatch, keys):
    _bound(monkeypatch)
    sio = _Sio()
    await _connect(_passes(sio, keys), sio, "socket-1")
    (kind, data, to, room, _held), = _told(sio)
    assert (kind, to, room) == (PASS_FRAME, "socket-1", None)
    assert set(data) == KEYS | {"project"} and data["project"] == PROJECT
    token = sio.sessions["socket-1"][SESSION_PASS]
    assert token not in repr(data) and token.split(".")[-1] not in repr(data), "still neither the pass nor its signature"


async def test_a_card_without_a_control_binding_is_told_no_project(keys, card_reads):
    sio = _Sio()
    await _connect(_passes(sio, keys), sio, "socket-1")
    assert "project" not in _told(sio)[0][1]


async def test_a_binding_that_does_not_check_out_is_told_no_project(monkeypatch, keys):
    cases = {
        "another Control": {"control_id": "control-elsewhere"},
        "another issuer reference": {"issuer_ref": "work:project:elsewhere"},
        "not an application's Control": {"issuer_kind": "kdcube_agent_descriptor"},
    }
    for name, binding in cases.items():
        _bound(monkeypatch, **binding)
        sio = _Sio()
        await _connect(_passes(sio, keys), sio, "socket-1")
        assert "project" not in _told(sio)[0][1], name


async def test_a_withdrawn_binding_gives_a_new_frame_without_the_project(monkeypatch, keys):
    monkeypatch.setattr(passes_module.random, "uniform", lambda low, high: 0.0)
    _bound(monkeypatch)
    sio = _Sio()
    passes = _passes(sio, keys)
    await _connect(passes, sio, "socket-1")
    assert _told(sio)[0][1]["project"] == PROJECT

    _bound(monkeypatch, project="")  # the Card's Control binding ended: a Card change
    await passes.apply(SCOPE, ChangeBatch((AuthorityChange(card=CARD),)))
    await _renewals_done(passes)
    frames = _told(sio, "socket-1")
    assert [kind for kind, *_ in frames] == [PASS_FRAME, PASS_WITHDRAWN_FRAME, PASS_FRAME]
    assert frames[1][1] == {"n": 1} and frames[1][4], "the old pass, project and all, is withdrawn while still held"
    assert frames[2][1]["n"] == 2 and "project" not in frames[2][1]
