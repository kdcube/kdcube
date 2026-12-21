"""W472: staged files on a real S3 backend, through real boto clients, across two processes.

``S3StorageBackend.write_bytes`` read ``meta`` without its ``None`` guard, so every staged save on S3 failed, and
``save_staged`` reported the failure as a missing file. The in-memory tests never reached that method. Here a small
loopback S3 server (standard library only) answers the calls staging makes, so the sync ``boto3`` and the async
``aioboto3`` clients run unchanged against it.
"""
import os
import subprocess
import sys
import threading
import urllib.parse
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from xml.etree import ElementTree
from xml.sax.saxutils import escape

import pytest

pytest.importorskip("boto3")
pytest.importorskip("aioboto3")

from kdcube_ai_app.apps.chat.sdk.integrations import file_staging as staging  # noqa: E402
from kdcube_ai_app.storage.storage import StorageUnavailableError  # noqa: E402

BUCKET = "staging-bucket"
OWNER = SimpleNamespace(user_id="user-a", tenant="tenant-a", project="project-a")


class _S3(BaseHTTPRequestHandler):
    """Path-style S3: HEAD bucket, PUT (If-None-Match), GET, HEAD, DELETE object, ListObjectsV2, DeleteObjects."""
    protocol_version = "HTTP/1.1"   # answers Expect: 100-continue, which aiobotocore waits for
    objects: dict = {}
    fail_put = None   # (status, code) to answer every PutObject with, or None
    lock = threading.Lock()

    def log_message(self, *_args):
        pass

    def _split(self):
        url = urllib.parse.urlsplit(self.path)
        parts = url.path.lstrip("/").split("/", 1)
        return parts[0], urllib.parse.unquote(parts[1]) if len(parts) > 1 else "", urllib.parse.parse_qs(url.query)

    def _send(self, status, body=b"", headers=None):
        self.send_response(status)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _error(self, status, code):
        body = f"<Error><Code>{code}</Code><Message>{code}</Message></Error>".encode()
        self._send(status, body, {"Content-Type": "application/xml"})

    def _body(self):
        data = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if "aws-chunked" in (self.headers.get("Content-Encoding") or ""):
            out, rest = b"", data
            while rest:
                line, _, rest = rest.partition(b"\r\n")
                size = int(line.split(b";")[0], 16)
                if size == 0:
                    break
                out, rest = out + rest[:size], rest[size + 2:]
            data = out
        return data

    def do_HEAD(self):
        _bucket, key, _q = self._split()
        if not key:
            return self._send(200)
        with self.lock:
            data = self.objects.get(key)
        if data is None:
            return self._send(404)
        self._send(200, b"", {"Content-Length": str(len(data)), "ETag": '"e"',
                              "Last-Modified": formatdate(usegmt=True)})

    def do_PUT(self):
        _bucket, key, _q = self._split()
        data = self._body()
        if self.fail_put:
            return self._error(*self.fail_put)
        with self.lock:
            if self.headers.get("If-None-Match") == "*" and key in self.objects:
                return self._error(412, "PreconditionFailed")
            self.objects[key] = data
        self._send(200, b"", {"ETag": '"e"'})

    def do_GET(self):
        _bucket, key, query = self._split()
        if key:
            with self.lock:
                data = self.objects.get(key)
            if data is None:
                return self._error(404, "NoSuchKey")
            return self._send(200, data, {"Content-Type": "application/octet-stream", "ETag": '"e"',
                                          "Last-Modified": formatdate(usegmt=True)})
        prefix = (query.get("prefix") or [""])[0]
        with self.lock:
            keys = sorted(k for k in self.objects if k.startswith(prefix))
        items = "".join(f"<Contents><Key>{escape(k)}</Key><Size>{len(self.objects.get(k, b''))}</Size>"
                        f"<ETag>\"e\"</ETag><LastModified>2026-12-21T00:00:00.000Z</LastModified></Contents>"
                        for k in keys)
        body = (f'<?xml version="1.0" encoding="UTF-8"?><ListBucketResult><Name>{BUCKET}</Name>'
                f"<Prefix>{escape(prefix)}</Prefix><KeyCount>{len(keys)}</KeyCount><MaxKeys>1000</MaxKeys>"
                f"<IsTruncated>false</IsTruncated>{items}</ListBucketResult>").encode()
        self._send(200, body, {"Content-Type": "application/xml"})

    def do_POST(self):   # DeleteObjects
        root = ElementTree.fromstring(self._body())
        keys = [e.text for e in root.iter() if e.tag.endswith("Key")]
        with self.lock:
            for k in keys:
                self.objects.pop(k, None)
        body = ("<DeleteResult>" + "".join(f"<Deleted><Key>{escape(k)}</Key></Deleted>" for k in keys)
                + "</DeleteResult>").encode()
        self._send(200, body, {"Content-Type": "application/xml"})

    def do_DELETE(self):
        _bucket, key, _q = self._split()
        with self.lock:
            self.objects.pop(key, None)
        self._send(204)


@pytest.fixture
def s3(monkeypatch):
    _S3.objects, _S3.fail_put = {}, None
    server = ThreadingHTTPServer(("127.0.0.1", 0), _S3)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    env = {
        "AWS_ENDPOINT_URL_S3": f"http://127.0.0.1:{server.server_address[1]}",
        "AWS_ACCESS_KEY_ID": "loopback", "AWS_SECRET_ACCESS_KEY": "loopback", "AWS_DEFAULT_REGION": "us-east-1",
        "AWS_REQUEST_CHECKSUM_CALCULATION": "when_required", "AWS_RESPONSE_CHECKSUM_VALIDATION": "when_required",
        "AWS_MAX_ATTEMPTS": "1", "AWS_CONFIG_FILE": os.devnull, "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setattr(staging, "_shared_areas", {}, raising=False)
    yield SimpleNamespace(server=server, env=env)
    server.shutdown()
    server.server_close()


STORAGE_PATH = f"s3://{BUCKET}/deployment"

_OTHER_PROCESS = """
import sys
from types import SimpleNamespace
from kdcube_ai_app.apps.chat.sdk.integrations import file_staging as staging
owner = SimpleNamespace(user_id="user-a", tenant="tenant-a", project="project-a")
area = staging.staging_root(sys.argv[1])
name, data = staging.load_staged(area, sys.argv[2], owner=owner)
staging.delete_staged(area, sys.argv[2], owner=owner)
print(name, data.decode())
"""


def test_a_staged_file_is_saved_on_s3_and_finalized_by_another_process(s3):
    area = staging.staging_root(STORAGE_PATH)
    ref = staging.new_staged_ref("report.pdf")
    staging.create_slot(area, ref, OWNER)                       # async client: create-only PUT
    staging.save_staged(area, ref, b"pdf bytes", owner=None)    # sync client: PUT with no meta (the W472 crash)
    assert any(k.endswith("/report.pdf") for k in _S3.objects), sorted(_S3.objects)

    env = {**os.environ, **s3.env, "PYTHONPATH": os.pathsep.join(sys.path)}
    done = subprocess.run([sys.executable, "-c", _OTHER_PROCESS, STORAGE_PATH, ref],
                          env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.split() == ["report.pdf", "pdf", "bytes"]
    assert not [k for k in _S3.objects if staging._STAGING_DIRNAME in k], sorted(_S3.objects)   # consumed

    with pytest.raises(FileNotFoundError):
        staging.load_staged(area, ref, owner=OWNER)


def test_s3_writes_with_no_meta_from_every_writer(s3):
    from kdcube_ai_app.storage.storage import create_storage_backend
    import asyncio

    backend = create_storage_backend(STORAGE_PATH)
    backend.write_bytes("a/plain", b"one")
    backend.write_text("a/text.txt", "two")
    asyncio.run(backend.write_bytes_a("a/async", b"three"))
    assert backend.read_bytes("a/plain") == b"one"
    assert backend.read_text("a/text.txt") == "two"
    assert backend.read_bytes("a/async") == b"three"


@pytest.mark.parametrize("status,code,retryable", [(503, "SlowDown", True), (403, "AccessDenied", False)])
def test_a_failed_s3_write_is_unavailable_never_missing(s3, status, code, retryable):
    area = staging.staging_root(STORAGE_PATH)
    ref = staging.new_staged_ref("image.png")
    staging.create_slot(area, ref, OWNER)
    _S3.fail_put = (status, code)

    with pytest.raises(StorageUnavailableError) as raised:
        staging.save_staged(area, ref, b"image", owner=OWNER)
    assert raised.value.code == code
    assert raised.value.retryable is retryable
