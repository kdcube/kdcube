"""The sign-in against a real MCP server, over https and at two addresses.

The other tests answer by hand, as their author expects a server to answer.
Here a server of the library we use answers, so a new version of it that no
longer takes our questions is seen here first.
"""

from __future__ import annotations

import asyncio
import datetime
import socket
import ssl
from urllib.parse import parse_qsl, urlsplit

import httpx2
import pytest
import uvicorn
from connection_hub.remote_mcp import RemoteMCPOAuthCredential
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.remote_mcp.host import (
    GuardedRemoteMCPNetworkBackend,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.remote_mcp.tests import (
    live_fixture_server,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.remote_mcp.tests.test_oauth_agreed_sign_in import (
    CALLBACK,
    OTHER,
    SERVER,
    _refused,
    _service,
    _start,
    _state,
)

NAMES = [urlsplit(one).hostname for one in (SERVER, OTHER)]


def _certificate(folder):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, NAMES[0])])
    now = datetime.datetime.now(datetime.timezone.utc)
    made = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName(one) for one in NAMES]),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(key, hashes.SHA256())
    )
    (folder / "server.crt").write_bytes(
        made.public_bytes(serialization.Encoding.PEM)
    )
    (folder / "server.key").write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return folder / "server.crt", folder / "server.key"


class _Here:
    """The network: whatever address was looked up, it leads to our server."""

    def __init__(self, inner, port):
        self.inner, self.port = inner, port

    async def connect_tcp(self, host, port, **more):
        assert port == 443
        return await self.inner.connect_tcp("127.0.0.1", self.port, **more)

    async def sleep(self, seconds):
        await self.inner.sleep(seconds)


@pytest.mark.asyncio
@pytest.mark.parametrize("open_list", ["1", ""], ids=["open", "closed"])
async def test_a_real_server_with_its_sign_in_at_another_address(
    tmp_path, monkeypatch, open_list
):
    for name, value in {
        "AUTH": "oauth",
        "PUBLIC_BASE": SERVER,
        "SIGN_IN_BASE": OTHER,
        "OPEN_LIST": open_list,
        "ACCESS_TTL": "60",
        "CLIENT_REGISTRATION": "dcr",
    }.items():
        monkeypatch.setenv(f"REMOTE_MCP_FIXTURE_{name}", value)
    certificate, key = _certificate(tmp_path)
    trusted = ssl.create_default_context(cafile=str(certificate))
    service, connectors, _ = _service(tmp_path, monkeypatch, None)

    def through_the_guard():
        transport = httpx2.AsyncHTTPTransport(
            verify=trusted, trust_env=False, retries=0
        )
        transport._pool._network_backend = GuardedRemoteMCPNetworkBackend(
            inner=_Here(
                transport._pool._network_backend, listening.getsockname()[1]
            ),
            endpoint_policy=service._endpoint_policy,
        )
        return transport

    monkeypatch.setattr(service, "_http_transport", through_the_guard)
    with socket.socket() as listening:
        listening.bind(("127.0.0.1", 0))
        served = uvicorn.Server(
            uvicorn.Config(
                live_fixture_server.build_app(),
                log_level="error",
                ssl_certfile=str(certificate),
                ssl_keyfile=str(key),
            )
        )
        running = asyncio.create_task(served.serve(sockets=[listening]))
        try:
            async with asyncio.timeout(30):
                while not served.started:
                    await asyncio.sleep(0.02)

                asked = await _refused(service)
                assert asked.reason == "oauth_sign_in_at_another_host"
                shown = {
                    name: asked.details[name]
                    for name in ("gets_access", "sign_in_origins")
                }
                assert shown == {"gets_access": SERVER, "sign_in_origins": [OTHER]}

                started = await _start(service, agreed_sign_in=shown)
                async with httpx2.AsyncClient(
                    transport=through_the_guard()
                ) as browser:
                    sent_back = await browser.get(started["authorize_url"])
                    said = dict(
                        parse_qsl(urlsplit(sent_back.headers["location"]).query)
                    )
                    assert said["state"] == _state(started)
                    await service.complete(
                        state=said["state"],
                        code=said["code"],
                        callback_url=CALLBACK,
                        issuer=said["iss"],
                    )
                    kept = RemoteMCPOAuthCredential.from_json(
                        connectors.calls[-1]["credential_value"]
                    )
                    called = [
                        (
                            await browser.post(
                                f"{SERVER}/mcp",
                                headers={
                                    "Accept": "application/json, text/event-stream",
                                    **more,
                                },
                                json={
                                    "jsonrpc": "2.0",
                                    "id": 1,
                                    "method": "tools/call",
                                    "params": {
                                        "name": "search",
                                        "arguments": {"query": "shelf"},
                                    },
                                },
                            )
                        ).status_code
                        for more in (
                            {},
                            {"Authorization": f"Bearer {kept.access_token}"},
                        )
                    ]
        finally:
            served.should_exit = True
            await running
    assert kept.agreed_sign_in_origins == (OTHER,)
    assert called == [401, 200]
