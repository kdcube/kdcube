# SPDX-License-Identifier: MIT

"""The reader's own task closes the last Card socket of a scope (close_all, and an ended Card), and a closed socket's
pass is never used again. The real ``_listen`` and ``_follow`` run, with a stand-in reader that gives one batch and a
disconnect that yields once, as a real one does (review of the first head: the reader cancelled itself mid-close).
"""

from __future__ import annotations

import asyncio

import pytest
from connection_hub.delegated_credentials.change_signal import AuthorityChange, ChangeBatch

from kdcube_ai_app.apps.chat.ingress.socketio import card_passes as passes_module
from kdcube_ai_app.apps.chat.ingress.socketio.card_passes import CardPasses
from kdcube_ai_app.apps.chat.ingress.socketio.tests.test_card_passes import (  # noqa: F401 (fixtures)
    CARD, OTHER, _Sio, _connect, _scope, card_reads, keys,
)


class _SlowSio(_Sio):
    async def disconnect(self, sid):
        await asyncio.sleep(0)
        self.closed.append(sid)


def _stream(batch):
    class _OneBatchReader:
        def __init__(self, *args, **kwargs):
            self.given = False

        def takes_commands(self):
            return True

        async def read(self, block_ms=0):
            if not self.given:
                self.given = True
                return batch
            await asyncio.sleep(3600)
    return _OneBatchReader


def _passes(sio, keys):
    async def the_keys():
        return keys

    return CardPasses(sio, lambda: None, keys=the_keys)


async def _settle():
    for _ in range(20):
        await asyncio.sleep(0.01)


@pytest.mark.parametrize("batch,sockets,expected", [
    (ChangeBatch((), close_all=True), [("socket-1", CARD), ("socket-2", OTHER)], ["socket-1", "socket-2"]),
    (ChangeBatch((), close_all=True), [("socket-1", CARD)], ["socket-1"]),
    (ChangeBatch((AuthorityChange(card=CARD, ended=True),)), [("socket-1", CARD)], ["socket-1"]),
])
async def test_the_reader_closes_every_socket_it_should(monkeypatch, keys, card_reads, batch, sockets, expected):
    monkeypatch.setattr(passes_module, "AuthorityChangeReader", _stream(batch))
    sio = _SlowSio()
    passes = _passes(sio, keys)
    for sid, access_id in sockets:
        await _connect(passes, sio, sid, access_id)
    await _settle()
    passes.stop()
    assert sorted(sio.closed) == expected
    assert all(passes_module.SESSION_PASS not in sio.sessions[sid] for sid in expected), "the pass went first"


async def test_an_ended_cards_socket_is_never_decided_on_its_pass_again(monkeypatch, keys, card_reads):
    monkeypatch.setattr(passes_module, "AuthorityChangeReader",
                        _stream(ChangeBatch((AuthorityChange(card=CARD, ended=True),))))
    sio = _SlowSio()
    passes = _passes(sio, keys)
    await _connect(passes, sio, "socket-1", CARD)
    await _settle()
    # Another Card of the same scope connects to this process: a new reader, current, with no change to give.
    monkeypatch.setattr(passes_module, "AuthorityChangeReader", _stream(ChangeBatch(())))
    await _connect(passes, sio, "socket-2", OTHER)
    card, token, rejection = await passes.pass_for_command(
        "socket-1", socket_session=sio.sessions["socket-1"], data_bus_scope=_scope(CARD))
    passes.stop()
    assert card is None and token is None, f"ended Card decided on its pass: card={card!r}"


async def test_a_pass_kept_in_a_session_this_process_no_longer_holds_is_not_used(keys, card_reads):
    sio = _Sio()
    passes = _passes(sio, keys)
    passes._listen = lambda scope: None
    await _connect(passes, sio, "socket-1", CARD)
    kept = dict(sio.sessions["socket-1"])
    passes.disconnected("socket-1")
    card, token, rejection = await passes.pass_for_command(
        "socket-1", socket_session=kept, data_bus_scope=_scope(CARD))
    assert (card, token, rejection) == (None, None, None), "checked on the Card"


async def test_one_reader_task_per_scope_when_a_socket_connects_while_the_last_one_closes(monkeypatch, keys,
                                                                                          card_reads):
    monkeypatch.setattr(passes_module, "AuthorityChangeReader", _stream(ChangeBatch((), close_all=True)))
    passes = None

    class _ReconnectingSio(_SlowSio):
        async def disconnect(self, sid):
            await super().disconnect(sid)
            if sid == "socket-1":
                monkeypatch.setattr(passes_module, "AuthorityChangeReader", _stream(ChangeBatch(())))
                await _connect(passes, self, "socket-2", OTHER)

    sio = _ReconnectingSio()
    passes = _passes(sio, keys)
    await _connect(passes, sio, "socket-1", CARD)
    await _settle()
    followers = [t for t in asyncio.all_tasks() if "_follow" in repr(t.get_coro())]
    passes.stop()
    await _settle()
    left = [t for t in asyncio.all_tasks() if "_follow" in repr(t.get_coro()) and not t.done()]
    assert len(followers) == 1 and not left, f"followers={len(followers)} left after stop={len(left)}"
