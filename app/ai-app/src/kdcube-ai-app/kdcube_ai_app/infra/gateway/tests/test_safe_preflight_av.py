"""An upload that no scanner has judged is told apart from a clean one, and a scanner that hangs holds up nobody else."""
from __future__ import annotations

import asyncio
import logging
import socket
import time
from types import SimpleNamespace

import pytest

from kdcube_ai_app.infra.gateway import safe_preflight as preflight

HANGS = object()


class Scanner:
    """Speaks clamd's INSTREAM protocol on a port of its own."""

    def __init__(self, answer, delay=0.0):
        self.answer, self.delay = answer, delay
        self.received, self.at_once, self.most_at_once = [], 0, 0

    async def __aenter__(self):
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *_):
        self.server.close()

    async def _serve(self, reader, writer):
        self.at_once += 1
        self.most_at_once = max(self.most_at_once, self.at_once)
        try:
            assert await reader.readline() == b"nINSTREAM\n"
            data = b""
            while size := int.from_bytes(await reader.readexactly(4), "big"):
                data += await reader.readexactly(size)
            self.received.append(data)
            await asyncio.sleep(self.delay)
            if self.answer is HANGS:
                await reader.read()  # until the caller gives up
            else:
                writer.write(self.answer)
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            self.at_once -= 1
            writer.close()


@pytest.fixture
def at_port(monkeypatch):
    monkeypatch.setattr(preflight, "_AV_UNIX_SOCKET", "/nowhere/clamd.ctl")

    def use(port):
        settings = SimpleNamespace(PLATFORM=SimpleNamespace(HOSTED_SERVICES=SimpleNamespace(
            AV=SimpleNamespace(CLAMAV_HOST="127.0.0.1", CLAMAV_PORT=port))))
        monkeypatch.setattr(preflight, "get_settings", lambda: settings)
    return use


def _upload(data=b"some text", *, av_scan=True, timeout=3.0):
    return preflight.preflight_async(data, "note.txt", "text/plain",
                                     preflight.PreflightConfig(av_scan=av_scan, av_timeout_s=timeout))


def _check(at_port, answer, *, data=b"some text", timeout=3.0):
    async def run():
        async with Scanner(answer) as scanner:
            at_port(scanner.port)
            return await _upload(data, timeout=timeout), scanner
    return asyncio.run(run())


@pytest.mark.parametrize("answer, timeout, why", [
    (b"INSTREAM size limit exceeded. ERROR\n", 3.0, "scanner answered INSTREAM size limit exceeded. ERROR"),
    (b"stream: Heuristics.Limits.Exceeded.MaxFileSize FOUND\n", 3.0, "over the scanner's own limits"),
    (b"", 3.0, "scanner answered nothing"),
    (HANGS, 0.2, "timeout"),
])
def test_an_unscanned_upload_says_so_and_is_still_accepted(at_port, caplog, answer, timeout, why):
    with caplog.at_level(logging.WARNING, logger=preflight.__name__):
        result, _ = _check(at_port, answer, timeout=timeout)
    assert (result.allowed, result.reasons, result.meta["av"]) == (True, [], preflight.AV_NOT_CHECKED)
    assert [record.getMessage() for record in caplog.records if record.name == preflight.__name__] == [
        f"Upload not checked by the virus scanner: {why} (9 bytes)"]


def test_no_scanner_at_the_address(at_port, caplog):
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        at_port(free.getsockname()[1])
    result = asyncio.run(_upload())
    assert (result.allowed, result.meta["av"]) == (True, preflight.AV_NOT_CHECKED)
    assert "ConnectionRefusedError" in caplog.text


def test_a_clean_and_an_infected_upload(at_port):
    large = bytes(range(256)) * 1024  # several parts
    clean, scanner = _check(at_port, b"stream: OK\n", data=large)
    assert clean.meta["av"] == preflight.AV_CLEAN
    assert scanner.received == [large]
    infected, _ = _check(at_port, b"stream: Test-Signature FOUND\n")
    assert (infected.allowed, infected.meta["av"]) == (False, preflight.AV_INFECTED)
    assert infected.reasons == ["AV detected malware: Test-Signature"]


def test_a_hanging_scanner_holds_up_nobody_else(at_port):
    async def run():
        # The kernel accepts the first connections, then none: connecting itself hangs, as with a dead address.
        with socket.socket() as dead:
            dead.bind(("127.0.0.1", 0))
            dead.listen(0)
            at_port(dead.getsockname()[1])
            uploads = [asyncio.create_task(_upload(timeout=0.5)) for _ in range(40)]
            await asyncio.sleep(0.1)
            began = time.monotonic()
            await asyncio.get_running_loop().getaddrinfo("localhost", 80)
            await asyncio.to_thread(int)
            others = time.monotonic() - began
            results = await asyncio.gather(*uploads)
            return others, time.monotonic() - began, results
    others, all_of_them, results = asyncio.run(run())
    assert others < 0.3
    assert all_of_them < 1.5  # one wait for a turn and one scan, however many uploads there are
    assert {result.meta["av"] for result in results} == {preflight.AV_NOT_CHECKED}


def test_a_few_scans_at_once_and_the_rest_wait_their_turn(at_port):
    async def run():
        async with Scanner(b"stream: OK\n", delay=0.05) as scanner:
            at_port(scanner.port)
            return await asyncio.gather(*(_upload() for _ in range(20))), scanner.most_at_once
    results, most = asyncio.run(run())
    assert most == preflight.AV_SCANS_AT_ONCE
    assert {result.meta["av"] for result in results} == {preflight.AV_CLEAN}


def test_without_a_scan_the_answer_names_no_state():
    assert "av" not in asyncio.run(_upload(av_scan=False)).meta


@pytest.mark.parametrize("answer, expected", [
    (b"stream: Test-Signature FOUND\n", (True, "Test-Signature")),
    (b"stream: OK\n", (False, "")),
    (b"UNKNOWN COMMAND ERROR\n", (False, "")),
])
def test_the_older_answer_stays_as_it_was(at_port, answer, expected):
    async def run():
        async with Scanner(answer) as scanner:
            at_port(scanner.port)
            return await preflight.av_scan_bytes_async(b"some text", 3.0)
    assert asyncio.run(run()) == expected
