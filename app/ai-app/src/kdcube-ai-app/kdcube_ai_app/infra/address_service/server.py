# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The process of the address service: UDP ports that answer, and one TCP port that says the process lives.

It runs on its own, next to the platform, and needs neither Redis nor a database. It holds no address: the limit on
answers is one for all askers together, so a flood with false senders can use up the answers but cannot make this
service a bigger source of traffic than the limit. Whoever gets no answer goes the way over the server.

Off by default; enabled by the descriptor-only key ``platform.services.address_service.service.enabled``.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import logging
import signal
import socket
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from kdcube_ai_app.infra.address_service.stun import answer

logger = logging.getLogger("kdcube.address_service")

CONFIG_KEY = "platform.services.address_service.service"
COUNT_EVERY_SECONDS = 300
PORTS_MAX = 4
_NO_IPV6 = frozenset({errno.EAFNOSUPPORT, errno.EADDRNOTAVAIL, errno.ENOPROTOOPT})
_ALIVE = b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 3\r\nConnection: close\r\n\r\nok\n"


def _whole(value: Any, low: int, high: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and low <= value <= high


@dataclass(frozen=True)
class AddressServiceConfig:
    enabled: bool = False
    ports: tuple[int, ...] = (3478,)
    health_port: int = 3480
    answers_per_second: int = 500

    @classmethod
    def from_mapping(cls, raw: Any) -> "AddressServiceConfig":
        """A value of the wrong kind stops the start; it is never read as something else."""
        if raw is None:
            return cls()
        if not isinstance(raw, Mapping):
            raise ValueError(f"{CONFIG_KEY} must be a mapping")
        enabled = raw.get("enabled", cls.enabled)
        if not isinstance(enabled, bool):
            raise ValueError(f"{CONFIG_KEY}.enabled must be true or false")
        ports = raw.get("ports", list(cls.ports))
        if (not isinstance(ports, list) or not 1 <= len(ports) <= PORTS_MAX or len(set(map(str, ports))) != len(ports)
                or not all(_whole(port, 1, 65535) for port in ports)):
            raise ValueError(f"{CONFIG_KEY}.ports must be a list of 1 to {PORTS_MAX} different port numbers")
        numbers = {}
        for name, high in (("health_port", 65535), ("answers_per_second", 100_000)):
            value = raw.get(name, getattr(cls, name))
            if not _whole(value, 1, high):
                raise ValueError(f"{CONFIG_KEY}.{name} must be a whole number from 1 to {high}")
            numbers[name] = value
        return cls(enabled=enabled, ports=tuple(ports), **numbers)


class Answers:
    """The one limit and the counts of all ports together. It knows no asker."""

    def __init__(self, *, per_second: int, clock: Callable[[], float] = time.monotonic) -> None:
        self._rate = float(per_second)
        self._left = self._rate
        self._clock = clock
        self._at = clock()
        self.answered = self.ignored = self.over_limit = 0

    def take(self) -> bool:
        now = self._clock()
        self._left = min(self._rate, self._left + max(0.0, now - self._at) * self._rate)
        self._at = now
        if self._left < 1:
            return False
        self._left -= 1
        return True

    def counts(self) -> dict[str, int]:
        return {"answered": self.answered, "ignored": self.ignored, "over_limit": self.over_limit}


class AddressProtocol(asyncio.DatagramProtocol):
    """Answers the questions of one port; it never holds or logs who asked."""

    def __init__(self, answers: Answers) -> None:
        self._answers = answers
        self._transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self._transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[Any, ...]) -> None:
        # Port 0 can't be answered, and the send would raise.
        reply = answer(data, addr[0], addr[1]) if addr[1] else None
        if reply is None:
            self._answers.ignored += 1
        elif not self._answers.take():
            self._answers.over_limit += 1
        else:
            self._transport.sendto(reply, addr)  # type: ignore[union-attr]
            self._answers.answered += 1

    def error_received(self, exc: Exception) -> None:
        """An asker that is gone; the next question is served as before."""


def open_udp_socket(port: int) -> socket.socket:
    """One socket for IPv6 and IPv4; IPv4 alone only where the machine has no IPv6. A taken port is an error."""
    try:
        return _bound(socket.AF_INET6, "::", port)
    except OSError as error:
        if error.errno not in _NO_IPV6:
            raise
    return _bound(socket.AF_INET, "0.0.0.0", port)


def _bound(family: int, host: str, port: int) -> socket.socket:
    sock = socket.socket(family, socket.SOCK_DGRAM)
    try:
        if family == socket.AF_INET6:
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        sock.setblocking(False)
        sock.bind((host, port))
        return sock
    except BaseException:
        sock.close()
        raise


async def _alive(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """A load balancer can't check a UDP port, so this one says that the same process and loop still run."""
    with contextlib.suppress(Exception):
        await asyncio.wait_for(reader.read(1024), timeout=2)
        writer.write(_ALIVE)
        await writer.drain()
    with contextlib.suppress(Exception):
        writer.close()


async def serve(config: AddressServiceConfig, *, stop: asyncio.Event,
                started: Callable[[Answers, list[int], asyncio.Server], None] | None = None) -> None:
    """Answer on every port until ``stop``. A port that can't be opened ends the start, also with others open."""
    answers = Answers(per_second=config.answers_per_second)
    loop = asyncio.get_running_loop()
    transports: list[asyncio.DatagramTransport] = []
    try:
        for port in config.ports:
            transport, _ = await loop.create_datagram_endpoint(
                lambda: AddressProtocol(answers), sock=open_udp_socket(port))
            transports.append(transport)
        health = await asyncio.start_server(_alive, host=None, port=config.health_port)
        async with health:
            logger.info("[address-service] answering on udp %s, alive on tcp %s", list(config.ports), config.health_port)
            if started is not None:
                started(answers, [item.get_extra_info("sockname")[1] for item in transports], health)
            while not stop.is_set():
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=COUNT_EVERY_SECONDS)
                logger.info("[address-service] since start: %s", answers.counts())
    finally:
        for transport in transports:
            transport.close()


async def run(config: AddressServiceConfig) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for name in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(name, stop.set)
    await serve(config, stop=stop)


def main() -> int:
    from kdcube_ai_app.apps.chat.sdk.config import get_plain

    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
    config = AddressServiceConfig.from_mapping(get_plain(CONFIG_KEY))
    if not config.enabled:
        logger.info("[address-service] off; %s.enabled is not true", CONFIG_KEY)
        return 0
    asyncio.run(run(config))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
