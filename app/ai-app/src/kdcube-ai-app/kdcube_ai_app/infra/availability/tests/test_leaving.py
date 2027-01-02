# SPDX-License-Identifier: MIT

"""A leaving server with two workers, as real processes: who calls it meets an answer or a refusal, never silence."""

from __future__ import annotations

import http.client
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

SOURCE_ROOT = Path(__file__).resolve().parents[4]
ANSWERS, TIDIES_UP = 2.0, 2.0

SERVER = '''
import asyncio, logging, os, sys
from contextlib import asynccontextmanager

from kdcube_ai_app.infra.availability.leaving import AnswerWhileLeaving, close_listeners_with_workers

log = logging.getLogger("leaving-test")
state = {"leaving": False}


@asynccontextmanager
async def lifespan(app):
    answering = None
    if os.environ["ANSWERS"] != "as before":
        answering = AnswerWhileLeaving(seconds=float(os.environ["ANSWERS"]),
                                       on_leaving=lambda: state.update(leaving=True), logger=log)
        answering.install()
    yield
    if answering is not None:
        answering.uninstall()
    await asyncio.sleep(float(os.environ["TIDIES_UP"]))


async def app(scope, receive, send):
    if scope["type"] == "lifespan":
        await receive()
        async with lifespan(app):
            await send({"type": "lifespan.startup.complete"})
            await receive()
        await send({"type": "lifespan.shutdown.complete"})
        return
    body = b"leaving" if state["leaving"] else b"here"
    await send({"type": "http.response.start", "status": 200, "headers": [(b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})


if __name__ == "__main__":
    import uvicorn
    if os.environ["ANSWERS"] != "as before":
        close_listeners_with_workers(log)
    uvicorn.run("leaving_server:app", host="127.0.0.1", port=int(sys.argv[1]), workers=2, log_level="warning")
'''


def _call(port: int) -> str:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=0.7)
    try:
        connection.request("GET", "/", headers={"Connection": "close"})
        return connection.getresponse().read().decode()
    except (ConnectionRefusedError, ConnectionResetError, http.client.RemoteDisconnected):
        return "refused"
    except (TimeoutError, socket.timeout):
        return "silence"
    finally:
        connection.close()


def _leave(tmp_path: Path, answers: str) -> list[tuple[float, str]]:
    """Start the server, send it the stop signal and call it until it has ended: (seconds since the signal, answer)."""
    (tmp_path / "leaving_server.py").write_text(SERVER, encoding="utf-8")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    environment = {**os.environ, "ANSWERS": answers, "TIDIES_UP": str(TIDIES_UP),
                   "PYTHONPATH": os.pathsep.join([str(tmp_path), str(SOURCE_ROOT), os.environ.get("PYTHONPATH", "")])}
    server = subprocess.Popen([sys.executable, str(tmp_path / "leaving_server.py"), str(port)], env=environment,
                              cwd=tmp_path)
    try:
        deadline = time.monotonic() + 30
        while _call(port) != "here":
            assert server.poll() is None and time.monotonic() < deadline, "the server did not start"
            time.sleep(0.1)
        time.sleep(0.5)  # the second worker
        server.send_signal(signal.SIGTERM)
        begin, seen = time.monotonic(), []
        while server.poll() is None:
            assert time.monotonic() - begin < 30, "the server did not end"
            at = time.monotonic() - begin
            seen.append((at, _call(port)))
            time.sleep(0.05)
        assert server.returncode in (0, -signal.SIGTERM)
        return seen
    finally:
        if server.poll() is None:
            server.kill()
            server.wait()


@pytest.mark.skipif(not hasattr(signal, "SIGKILL"), reason="POSIX signals")
def test_uvicorn_alone_leaves_callers_without_an_answer(tmp_path):
    """Why this exists. Does this fail one day, Uvicorn does it itself and the module can go."""
    assert "silence" in {answer for _at, answer in _leave(tmp_path, "as before")}


@pytest.mark.skipif(not hasattr(signal, "SIGKILL"), reason="POSIX signals")
def test_a_leaving_server_answers_and_then_refuses(tmp_path):
    seen = _leave(tmp_path, str(ANSWERS))
    answers = [answer for _at, answer in seen]
    assert "silence" not in answers
    assert {answer for at, answer in seen if at < ANSWERS - 0.2} <= {"here", "leaving"}
    assert "leaving" in answers and answers[-1] == "refused"
    first_refused = answers.index("refused")
    assert set(answers[first_refused:]) == {"refused"}, "the door opens and closes once"


@pytest.mark.skipif(not hasattr(signal, "SIGKILL"), reason="POSIX signals")
def test_zero_seconds_closes_the_door_at_once_and_never_hangs(tmp_path):
    answers = [answer for _at, answer in _leave(tmp_path, "0")]
    assert "silence" not in answers and answers[-1] == "refused"
