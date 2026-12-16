# SPDX-License-Identifier: MIT
"""The ASSET decision, made on what a real proxy forwards.

The decision is taken on the raw path and the Host header that reach proc, so what matters is
what each deployment's proxy sends for what a browser asks: its rewrites, its normalization of
encoded bytes and dot segments, its Host and X-Forwarded-Host handling. This test runs a proxy
configuration in a disposable container, in front of an upstream that applies proc's own
``match_asset_route`` to each request it receives, and checks the decision for each request a
client can send.

Opt-in, it needs Docker:

- ``KDCUBE_TEST_PROXY_CONFS``: proxy configurations to run, separated by ``os.pathsep``. A
  configuration with ``upstream`` blocks (a rendered compose proxy) gets its servers pointed at the
  test upstream. A resolver-based one (``set $upstream_chat_proc "<host>:<port>"``, the ECS
  templates) gets those values pointed at it, and its ``${ROUTE_PREFIX}``, ``${APP_DOMAIN}`` and
  ``${ALB_CIDR}`` substituted as its container's envsubst would.
- ``KDCUBE_TEST_PROXY_IMAGE``: the proxy image, default ``kdcube-web-proxy:latest``.
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import threading
import time
import urllib.parse
import uuid
from pathlib import Path

import pytest

from kdcube_ai_app.apps.middleware.asset_route import AssetRefusal, AssetRoute, match_asset_route
from kdcube_ai_app.infra.gateway.asset_routes import parse_asset_routes

CONFS = [Path(p) for p in os.getenv("KDCUBE_TEST_PROXY_CONFS", "").split(os.pathsep) if p]
IMAGE = os.getenv("KDCUBE_TEST_PROXY_IMAGE", "kdcube-web-proxy:latest")
HOST = "app.example.com"
SIGNED_IN_COOKIES = "__Secure-LATC=test; __Secure-LITC=test"

pytestmark = pytest.mark.skipif(not CONFS, reason="set KDCUBE_TEST_PROXY_CONFS (and have Docker) to run")

ROLE = {"burst": 10, "hourly": 100}
SETTINGS = parse_asset_routes({
    "targets": [
        {"kind": "site", "site": "project-board"},
        {"kind": "site_root", "host": HOST, "site": "project-board"},
        {"kind": "widget", "bundle": "problem-board@1-0", "widget": "problem_board"},
    ],
    "limits": {role: ROLE for role in ("anonymous", "external", "registered", "paid", "privileged", "aggregate")},
    "max_in_flight_per_process": 4,
})
WIDGET = "/api/integrations/bundles/tenant-a/project-a/problem-board@1-0/widgets/problem_board/assets/"


async def _upstream(scope, receive, send):
    """Answers every request with proc's decision on it, as JSON."""
    if scope["type"] == "lifespan":
        while (await receive())["type"] != "lifespan.shutdown":
            pass
        return
    decision = match_asset_route(scope, SETTINGS, tenant="tenant-a", project="project-a")
    if isinstance(decision, AssetRoute):
        verdict = {"asset": decision.target.kind, "file": decision.file_name}
    elif isinstance(decision, AssetRefusal):
        verdict = {"refused": decision.status_code}
    else:
        verdict = {"ordinary": True}
    headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in scope["headers"]}
    body = json.dumps({
        **verdict,
        "raw_path": scope.get("raw_path", b"").decode("latin-1"),
        "host": headers.get("host", ""),
        "forwarded_host": headers.get("x-forwarded-host", ""),
    }).encode()
    await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
    await send({"type": "http.response.body", "body": body})


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def upstream_port():
    import uvicorn

    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(_upstream, host="0.0.0.0", port=port, log_level="warning", lifespan="off"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    yield port
    server.should_exit = True
    thread.join(timeout=5)


def _gateway_ip() -> str:
    hosts = subprocess.run(
        ["docker", "run", "--rm", "--add-host=kdcube-test-upstream:host-gateway", "--entrypoint", "cat", IMAGE,
         "/etc/hosts"], capture_output=True, text=True, check=True, timeout=120,
    ).stdout
    return next(line.split()[0] for line in hosts.splitlines() if line.endswith("kdcube-test-upstream"))


def _runnable(conf: str, target: str) -> str:
    conf = re.sub(r"(upstream\s+\w+\s*\{[^}]*?server\s+)[^;\s]+(;)", rf"\g<1>{target}\g<2>", conf)
    conf = re.sub(r'(set\s+\$upstream_\w+\s+)"[^"]+"', rf'\g<1>"{target}"', conf)
    for name, value in (("ROUTE_PREFIX", "/platform"), ("APP_DOMAIN", f"{HOST} example.com"),
                        ("ALB_CIDR", "0.0.0.0/0")):
        conf = conf.replace("${" + name + "}", value)
    return conf


@pytest.fixture(scope="module", params=CONFS, ids=[p.name for p in CONFS])
def proxy(request, upstream_port, tmp_path_factory):
    rendered = tmp_path_factory.mktemp("proxy") / "nginx.conf"
    rendered.write_text(_runnable(request.param.read_text(), f"{_gateway_ip()}:{upstream_port}"))
    name = f"kdcube-asset-proxy-test-{uuid.uuid4().hex[:8]}"
    port = _free_port()
    subprocess.run(
        ["docker", "run", "--rm", "-d", "--name", name, "-p", f"127.0.0.1:{port}:80",
         "-v", f"{rendered}:/usr/local/openresty/nginx/conf/nginx.conf:ro", IMAGE],
        capture_output=True, text=True, check=True, timeout=120,
    )
    try:
        for _ in range(100):
            try:
                _send(port, "/health", HOST)
                break
            except (OSError, IndexError, ValueError):  # not listening yet, or closed before answering
                time.sleep(0.1)
        else:
            pytest.fail("the proxy did not answer within 10 s")
        yield port
    finally:
        logs = subprocess.run(["docker", "logs", name], capture_output=True, text=True).stderr
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        if "emerg" in logs:
            pytest.fail(f"the proxy refused its configuration: {logs[-2000:]}")


def _send(port: int, target: str, host: str, extra: dict[str, str] | None = None) -> tuple[int, dict]:
    """Sends ``target`` byte for byte (no client-side normalization) and returns the status and the JSON."""
    # A signed-in browser's cookies (dummy values): a delegated-auth proxy sends a request without
    # them to its sign-in service first, which this test does not run.
    lines = [f"GET {target} HTTP/1.1", f"Host: {host}", "Connection: close", f"Cookie: {SIGNED_IN_COOKIES}"]
    lines += [f"{k}: {v}" for k, v in (extra or {}).items()]
    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
        data = b""
        while chunk := sock.recv(65536):
            data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    status = int(head.split(b" ", 2)[1])
    if b"transfer-encoding: chunked" in head.lower():
        decoded, rest = b"", body
        while rest:
            size_line, _, rest = rest.partition(b"\r\n")
            size = int(size_line.split(b";")[0], 16)
            if size == 0:
                break
            decoded, rest = decoded + rest[:size], rest[size + 2:]
        body = decoded
    try:
        return status, json.loads(body)
    except ValueError:
        return status, {"proxy_body": body[:200].decode("latin-1", "replace")}


SITE_FILE = {"asset": "site", "file": "index-a1.js"}
ROOT_FILE = {"asset": "site_root", "file": "index-a1.js"}

CASES = [
    # (what the browser asks, Host, extra headers, what proc must decide)
    ("/sites/project-board/assets/index-a1.js", HOST, {}, SITE_FILE),
    ("/sites/project-board//assets/index-a1.js", HOST, {}, SITE_FILE),
    ("/sites/project%2Dboard/assets/index-a1.js", HOST, {}, SITE_FILE),
    ("/sites/project-board/assets/x/../index-a1.js", HOST, {}, SITE_FILE),
    ("/sites/project-board/assets/..%2Findex.html", HOST, {}, {"ordinary": True}),
    ("/sites/project-board/assets/a%2Fb.js", HOST, {}, {"refused": 400}),
    ("/sites/project-board/assets/index-a1.js?v=1", HOST, {}, {"refused": 400}),
    ("/sites/connections/assets/index-a1.js", HOST, {}, {"ordinary": True}),
    ("/api/integrations/sites/project-board/assets/index-a1.js", HOST, {}, SITE_FILE),
    ("/api/integrations/sites/project-board/assets/..%2Findex.html", HOST, {}, None),
    ("/assets/index-a1.js", HOST, {}, ROOT_FILE),
    ("/assets/index-a1.js", "APP.EXAMPLE.COM:443", {}, ROOT_FILE),
    ("/assets/index-a1.js", HOST, {"X-Forwarded-Host": "example.com"}, ROOT_FILE),
    ("/assets/index-a1.js", "example.com", {}, {"ordinary": True}),
    ("/assets/index-a1.js", "example.com", {"X-Forwarded-Host": HOST}, {"ordinary": True}),
    ("/api/integrations/site-root/assets/index-a1.js", HOST, {}, ROOT_FILE),
    ("/api/integrations/site-root/assets/index-a1.js", HOST, {"X-Forwarded-Host": "example.com"}, {"refused": 400}),
    ("/api/integrations/site-root/assets/index-a1.js", "example.com", {"X-Forwarded-Host": HOST}, None),
    (WIDGET + "w-b2.js", HOST, {}, {"asset": "widget", "file": "w-b2.js"}),
    (WIDGET.replace("@", "%40") + "w-b2.js", HOST, {}, None),
    (WIDGET + "%2e%2e", HOST, {}, None),
]


@pytest.mark.parametrize("target, host, extra, expected", CASES, ids=[f"{c[0]} host={c[1]}" for c in CASES])
def test_the_decision_on_what_the_proxy_forwards(proxy, target, host, extra, expected):
    status, seen = _send(proxy, target, host, extra)
    decision = {k: seen[k] for k in ("asset", "file", "refused", "ordinary") if k in seen}
    if expected is None:
        # Either way is safe, as long as no file other than one exact name is ever chosen: the proxy
        # may refuse the request itself, pass it raw (refused or ordinary at proc), or normalize it.
        assert status in (200, 400, 404), seen
        if "asset" in decision:
            assert re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", decision["file"]), seen
            assert decision["file"] not in ("index.html", "..")
        return
    assert status == 200, seen
    assert decision == expected, seen
    if "asset" in decision:
        # The file proc serves is the one the browser named.
        assert urllib.parse.unquote(target).rsplit("/", 1)[-1].split("?")[0] == decision["file"]
