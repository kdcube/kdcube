# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The address service: the right address back, nothing for anything else, and no address kept or logged."""

from __future__ import annotations

import asyncio
import errno
import ipaddress
import logging
import os
import socket
import struct

import pytest

from kdcube_ai_app.infra.address_service import server, stun
from kdcube_ai_app.infra.address_service.server import AddressProtocol, Answers, AddressServiceConfig, serve

TX = bytes(range(12))


def question(body: bytes = b"", *, kind: int = 1, cookie: int = stun.MAGIC_COOKIE, size: int | None = None) -> bytes:
    return struct.pack("!HHI", kind, len(body) if size is None else size, cookie) + TX + body


def read_address(reply: bytes) -> tuple[str, int]:
    """Written from the RFC, not from the code under test."""
    kind, size, cookie = struct.unpack_from("!HHI", reply)
    assert (kind, cookie, reply[8:20], size) == (0x0101, 0x2112A442, TX, len(reply) - 20)
    attr, length, _, family, port = struct.unpack_from("!HHBBH", reply, 20)
    assert attr == 0x0020
    raw = reply[28:20 + 4 + length]
    mask = b"\x21\x12\xa4\x42" + TX
    assert (family, len(raw)) in {(1, 4), (2, 16)}
    return str(ipaddress.ip_address(bytes(a ^ b for a, b in zip(raw, mask)))), port ^ 0x2112


def test_the_published_example_of_the_rfc_is_answered_byte_for_byte():
    # RFC 5769, sections 2.2 and 2.3: transaction id, address, port and the attribute's bytes.
    tx = bytes.fromhex("b7e7a701bc34d686fa87dfae")
    ask = struct.pack("!HHI", 1, 0, 0x2112A442) + tx
    assert stun.answer(ask, "192.0.2.1", 32853)[20:].hex() == "002000080001a147e112a643"
    assert stun.answer(ask, "2001:db8:1234:5678:11:2233:4455:6677", 32853)[20:].hex() == (
        "002000140002a1470113a9faa5d3f179bc25f4b5bed2b9d9")


@pytest.mark.parametrize("seen,told", [
    ("203.0.113.9", "203.0.113.9"),
    ("::ffff:203.0.113.9", "203.0.113.9"),
    ("2001:db8::7", "2001:db8::7"),
    ("fe80::1%en0", "fe80::1"),
])
def test_the_asker_gets_its_own_address_and_port(seen, told):
    assert read_address(stun.answer(question(), seen, 40001)) == (told, 40001)


@pytest.mark.parametrize("packet", [
    b"", b"x", question()[:19], question() + b"\0\0\0\0", question(size=4), question(b"\0\0\0", size=3),
    question(cookie=1), question(kind=0x0101), question(kind=0x0111), question(kind=0x0011), question(kind=0x0003),
    question(b"\x80\x22\0\x08abcd"), question(b"\x80\x22\xff\xffabcd"),
    question(b"\x80\x22\x02\x10" + b"a" * 528),
    b"GET / HTTP/1.1\r\nHost: x\r\n\r\n",
])
def test_everything_else_gets_no_answer(packet):
    assert stun.answer(packet, "203.0.113.9", 40001) is None


def test_random_packets_never_raise():
    for size in range(0, 600, 7):
        stun.answer(os.urandom(size), "203.0.113.9", 1)
        stun.answer(question(os.urandom(size)[:528 - 528 % 4 if size > 528 else size - size % 4]), "203.0.113.9", 1)


def test_what_must_be_understood_and_is_not_is_refused_by_name():
    reply = stun.answer(question(b"\0\x03\0\x04\0\0\0\x06"), "203.0.113.9", 40001)  # CHANGE-REQUEST of RFC 5780
    assert reply == struct.pack("!HHI", 0x0111, 16, 0x2112A442) + TX + bytes.fromhex("000900040000" "0414" "000a000200030000")


@pytest.mark.parametrize("body", [
    b"\x80\x22\0\x03abc\0", b"\x80\x28\0\x04abcd", b"\0\x06\0\x03a:b\0", b"\0\x08\0\x14" + b"m" * 20,
])
def test_a_name_a_proof_and_optional_words_do_not_change_the_answer(body):
    assert read_address(stun.answer(question(body), "203.0.113.9", 40001)) == ("203.0.113.9", 40001)


def test_an_answer_is_never_much_larger_than_its_question():
    many = b"".join(struct.pack("!HH", kind, 0) for kind in range(0x100, 0x100 + 100))
    for body in (b"", b"\0\x03\0\0", many):
        for host in ("203.0.113.9", "2001:db8::7"):
            assert len(stun.answer(question(body), host, 1)) <= len(question(body)) + 24


class Sent(asyncio.DatagramTransport):
    def __init__(self):
        super().__init__()
        self.to = []

    def sendto(self, data, addr=None):
        self.to.append(addr)


def test_the_limit_is_one_for_all_and_comes_back_with_time():
    now = [0.0]
    answers, sent = Answers(per_second=3, clock=lambda: now[0]), Sent()
    protocol, other = AddressProtocol(answers), AddressProtocol(answers)  # two ports, one limit
    protocol.connection_made(sent)
    other.connection_made(sent)
    for n in range(5):
        protocol.datagram_received(question(), (f"203.0.113.{n}", 5000))
        other.datagram_received(question(), (f"203.0.113.{n}", 5000))
    assert len(sent.to) == 3 and answers.counts() == {"answered": 3, "ignored": 0, "over_limit": 7}
    now[0] = 1.0
    for _ in range(10):
        protocol.datagram_received(question(), ("203.0.113.1", 5000))
    assert len(sent.to) == 6


def test_what_gets_no_answer_does_not_use_up_the_limit():
    answers, sent = Answers(per_second=1, clock=lambda: 0.0), Sent()
    protocol = AddressProtocol(answers)
    protocol.connection_made(sent)
    for _ in range(50):
        protocol.datagram_received(b"noise", ("203.0.113.1", 5000))
    protocol.datagram_received(question(), ("203.0.113.1", 0))
    protocol.datagram_received(question(), ("203.0.113.1", 5000))
    assert answers.counts() == {"answered": 1, "ignored": 51, "over_limit": 0}


def test_no_asker_is_kept():
    answers, sent = Answers(per_second=5), Sent()
    protocol = AddressProtocol(answers)
    protocol.connection_made(sent)
    protocol.datagram_received(question(), ("203.0.113.77", 5000))
    assert sent.to == [("203.0.113.77", 5000)]
    assert set(vars(protocol)) == {"_answers", "_transport"}
    assert all(isinstance(value, (int, float)) or name == "_clock" for name, value in vars(answers).items())


@pytest.mark.parametrize("raw,wanted", [
    (None, AddressServiceConfig()), ({}, AddressServiceConfig()),
    ({"enabled": True, "ports": [4000, 4001]}, AddressServiceConfig(enabled=True, ports=(4000, 4001))),
])
def test_it_is_off_unless_the_descriptor_says_true(raw, wanted):
    assert AddressServiceConfig.from_mapping(raw) == wanted
    assert AddressServiceConfig().enabled is False


@pytest.mark.parametrize("raw", [
    "on", {"enabled": "true"}, {"enabled": 1}, {"ports": 3478}, {"ports": []}, {"ports": [0]}, {"ports": ["3478"]}, {"ports": [True]}, {"ports": [3478, 3478]},
    {"ports": [1, 2, 3, 4, 5]}, {"health_port": 70000},
    {"answers_per_second": 0}, {"answers_per_second": 1.5},
])
def test_a_wrong_value_stops_the_start(raw):
    with pytest.raises(ValueError, match="address_service"):
        AddressServiceConfig.from_mapping(raw)


def test_switched_off_it_ends_without_opening_a_port(monkeypatch):
    from kdcube_ai_app.apps.chat.sdk import config as sdk_config

    monkeypatch.setattr(sdk_config, "get_plain", lambda key, default=None: None)
    monkeypatch.setattr(server, "open_udp_socket", lambda port: pytest.fail("opened a port"))
    assert server.main() == 0


def test_the_running_process_answers_over_both_families_and_says_it_lives(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    real = server.open_udp_socket
    monkeypatch.setattr(server, "open_udp_socket", lambda port: real(0))
    config = AddressServiceConfig(enabled=True, ports=(3478, 3479))
    object.__setattr__(config, "health_port", 0)

    def ask(family, host, port):
        with socket.socket(family, socket.SOCK_DGRAM) as sock:
            sock.settimeout(3)
            sock.sendto(b"noise", (host, port))
            sock.sendto(question(), (host, port))
            reply, sender = sock.recvfrom(600)
            assert sender[1] == port
            return read_address(reply), sock.getsockname()[1]

    async def scenario():
        stop, up = asyncio.Event(), asyncio.get_running_loop().create_future()
        task = asyncio.create_task(serve(config, stop=stop, started=lambda *a: up.set_result(a)))
        answers, ports, health = await asyncio.wait_for(up, 5)
        for family, host in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
            for udp in ports:
                (told, port), own = await asyncio.to_thread(ask, family, host, udp)
                assert (told, port) == (host, own)
        for own in [sock.getsockname() for sock in health.sockets]:
            reader, writer = await asyncio.open_connection("::1" if ":" in own[0] else "127.0.0.1", own[1])
            writer.write(b"GET / HTTP/1.1\r\n\r\n")
            assert (await asyncio.wait_for(reader.read(), 5)).startswith(b"HTTP/1.1 200 OK")
            writer.close()
        assert len(set(ports)) == 2 and answers.counts() == {"answered": 4, "ignored": 4, "over_limit": 0}
        stop.set()
        await asyncio.wait_for(task, 5)

    asyncio.run(scenario())
    assert "since start" in caplog.text
    assert "127.0.0.1" not in caplog.text and "::1" not in caplog.text


def test_a_port_that_is_taken_ends_the_start_and_leaves_no_other_open():
    with server.open_udp_socket(0) as free, server.open_udp_socket(0) as taken:
        first, second = free.getsockname()[1], taken.getsockname()[1]
        free.close()
        with pytest.raises(OSError):
            asyncio.run(asyncio.wait_for(
                serve(AddressServiceConfig(enabled=True, ports=(first, second)), stop=asyncio.Event()), 5))
        server.open_udp_socket(first).close()


@pytest.mark.parametrize("code,served", [(errno.EAFNOSUPPORT, True), (errno.EADDRNOTAVAIL, True), (errno.EADDRINUSE, False)])
def test_only_a_machine_without_ipv6_gets_ipv4_alone(monkeypatch, code, served):
    real = server._bound

    def bound(family, host, port):
        if family == socket.AF_INET6:
            raise OSError(code, "no")
        return real(family, host, port)

    monkeypatch.setattr(server, "_bound", bound)
    if not served:
        with pytest.raises(OSError):
            server.open_udp_socket(0)
        return
    with server.open_udp_socket(0) as sock:
        assert sock.family == socket.AF_INET
