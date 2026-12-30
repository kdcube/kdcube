# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The kept client with the real Amazon libraries, against a local server."""

from __future__ import annotations

import asyncio
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

pytest.importorskip("aioboto3")

from kdcube_ai_app.infra.aws import shared_clients  # noqa: E402
from kdcube_ai_app.storage.storage import S3StorageBackend  # noqa: E402

_BIG = 4_000_000


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        size = _BIG if "big" in self.path else 5
        self.send_response(200)
        self.send_header("Content-Length", str(size))
        self.end_headers()
        try:
            for _ in range(max(1, size // 100_000)):
                self.wfile.write(b"x" * min(size, 100_000))
        except OSError:
            pass

    def log_message(self, *_args):
        pass


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, *_args):
        pass


@pytest.fixture
def backend(monkeypatch):
    server = _Server(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    for name, value in {
        "AWS_ENDPOINT_URL": f"http://127.0.0.1:{server.server_port}", "AWS_DEFAULT_REGION": "eu-west-1",
        "AWS_ACCESS_KEY_ID": "synthetic", "AWS_SECRET_ACCESS_KEY": "synthetic", "AWS_EC2_METADATA_DISABLED": "true",
        "AWS_CONFIG_FILE": "/nonexistent", "AWS_SHARED_CREDENTIALS_FILE": "/nonexistent",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setattr(shared_clients, "_MAX_POOL_CONNECTIONS", 5)
    shared_clients._forget_all()
    yield S3StorageBackend("synthetic-bucket", skip_bucket_check=True)
    shared_clients._forget_all()
    server.shutdown()
    server.server_close()


@pytest.mark.asyncio
@pytest.mark.parametrize("closed_by_caller", [True, False])
async def test_downloads_left_halfway_never_use_up_the_connections(backend, closed_by_caller):
    for _ in range(12):  # more than twice the connections there are
        pieces = backend.iter_bytes_a("big", chunk_size=1000)
        await asyncio.wait_for(anext(pieces), 10)
        if closed_by_caller:
            await pieces.aclose()
        del pieces
        await asyncio.sleep(0)
    assert await asyncio.wait_for(backend.read_bytes_a("small"), 10) == b"xxxxx"
    await shared_clients.close_shared_async_clients()


@pytest.mark.asyncio
async def test_cancelled_reads_give_their_connection_back(backend):
    for _ in range(12):
        read = asyncio.create_task(backend.read_bytes_a("big"))
        await asyncio.sleep(0.005)
        read.cancel()
        await asyncio.gather(read, return_exceptions=True)
    assert await asyncio.wait_for(backend.read_bytes_a("small"), 10) == b"xxxxx"
    await shared_clients.close_shared_async_clients()
