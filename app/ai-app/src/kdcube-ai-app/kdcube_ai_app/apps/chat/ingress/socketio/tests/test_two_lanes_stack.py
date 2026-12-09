"""Two-lanes stack runs (P1, P3b, P6, P10, P12, P13, P14): what needs a running KDCube with two ingress replicas.

Skipped unless the test runner sets ``KDCUBE_E2E_STACK_URL`` (only this file
reads it; product code never does). The stack is a disposable deployment on a
test host, never a shared development runtime, with the descriptor values
``data_bus_rooms_enabled: true`` (ingress and proc),
``data_bus_room_allowed_origins`` set to the test page's Origin,
``data_bus_transient.enabled: true`` (ingress and proc),
``socketio.ping_interval_seconds: 10`` and ``ping_timeout_seconds: 10``, at
least two ingress replicas behind the load balancer, and the test app with a
room-opening operation and ``data_bus.presence_heard: true``. Each run also
records Redis and ingress CPU, for the load decision on separate Data Bus
instances.

The unit-level halves of these checks run without a stack in
``test_data_bus_rooms.py``, ``test_data_bus_rooms_redis.py``,
``test_socketio_ping_settings.py`` and ``test_data_bus_presence_heard.py``.
Each placeholder fails if the stack is present but the run is not automated
yet, so a stack run never passes by doing nothing.
"""

from __future__ import annotations

import os

import pytest

STACK_URL = os.getenv("KDCUBE_E2E_STACK_URL", "")
pytestmark = [
    pytest.mark.stack,
    pytest.mark.skipif(not STACK_URL, reason="needs a running KDCube stack (KDCUBE_E2E_STACK_URL)"),
]


def _not_automated(steps: str) -> None:
    pytest.fail(f"stack run not automated yet against {STACK_URL}:\n{steps}")


def test_p1_stack_a_thousand_room_messages_store_nothing():
    """P1 on the stack: a room message reaches the other member and nothing is stored."""
    _not_automated(
        "1. Connect a Card socket (relay) and a page socket so they land on different ingress replicas.\n"
        "2. Open a room through the test app; join both; send 500 messages each way with a unique marker.\n"
        "3. Every message arrives once, in order per direction.\n"
        "4. Redis SCAN of keys and values: no new entry in any kdcube:data-bus:*:messages stream, no key holding\n"
        "   the marker; only kdcube:data-bus-room:* keys, each with a TTL.")


def test_p3b_stack_close_stops_both_replicas_within_1_s():
    """P3b on the stack: after close(..., relay=), the next send either way is refused within 1 s."""
    _not_automated(
        "1. Members on different ingress replicas, joined.\n"
        "2. The app calls DataBusRoomRegistry.close(..., relay=).\n"
        "3. Both clients receive data_bus.room.closed, and a data_bus.room.send from either is refused,\n"
        "   all within 1 s of the close call.")


def test_p6_stack_no_payload_in_any_log():
    """P6 on the stack: after P1, the ingress and proc logs contain none of P1's marker bytes."""
    _not_automated(
        "1. Run P1 with logging at INFO (and once at DEBUG) on every ingress and proc replica.\n"
        "2. Collect every replica's log for the run's interval, including the Socket.IO server logger.\n"
        "3. grep for the marker and the page token: zero lines.")


def test_p10_stack_a_half_open_drop_shows_as_gone_within_30_s():
    """P10 on the stack: with ping 10 s and 10 s, a socket whose network is cut (no FIN) leaves connected_many
    within 30 s."""
    _not_automated(
        "1. Connect a Card socket from a client host; confirm connected_many([principal]) is True.\n"
        "2. Drop the client's packets without closing TCP (for example a firewall DROP rule on the client).\n"
        "3. Poll connected_many every second: it turns False within 30 s; last_seen_many stops moving.")


def test_p12_stack_the_room_survives_an_ingress_restart():
    """P12 on the stack: with members on different replicas, restart one; within 10 s of the clients
    reconnecting and the board re-granting, messages flow again."""
    _not_automated(
        "1. Members on different ingress replicas, joined, messages flowing.\n"
        "2. Restart the relay's replica. The page's send is refused with room_peer_absent (never ok and lost).\n"
        "3. The relay reconnects (new registration); the app re-opens for it; both join.\n"
        "4. Messages flow both ways within 10 s of the re-grant.")


def test_p13_stack_healthy_relays_are_heard_every_batch():
    """P13 on the stack: each replica names its healthy relays every 5 s, and a cut relay leaves within 12 s."""
    _not_automated(
        "1. Subscribe to kdcube:data-bus:{t}:{p}:{bundle}:live.\n"
        "2. Connect Card sockets to both ingress replicas: each replica publishes one data_bus.presence.heard\n"
        "   {principals, at} every 5 s naming exactly the relays it holds.\n"
        "3. Cut one relay's network without closing TCP: it leaves the batches within 12 s of its last pong,\n"
        "   and its lease is no longer renewed (pong_stale).\n"
        "4. No stream entry or key holds a batch; with the property absent, nothing is published.")


def test_p14_stack_a_replica_killed_hard_falls_silent():
    """P14 on the stack: kill an ingress replica hard; its relays stop being heard at once, and a relay that
    reconnects elsewhere is heard within 5 s of reconnecting."""
    _not_automated(
        "1. Relays connected to both replicas; batches flowing from both.\n"
        "2. SIGKILL one ingress replica (no shutdown): no further batch names its relays.\n"
        "3. A relay reconnects to the surviving replica: it is in that replica's next batch, within 5 s.")
