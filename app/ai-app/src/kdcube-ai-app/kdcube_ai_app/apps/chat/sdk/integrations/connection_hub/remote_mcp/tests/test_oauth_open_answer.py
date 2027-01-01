"""A server that shows its tools to everybody can still have a sign-in.

Such a server answers the first request and refuses only the calls. It is
connected with its sign-in when it publishes one, and without one otherwise.
"""

from __future__ import annotations

import json
from urllib.parse import urlsplit

import httpx2
import pytest
from mcp_types.version import HANDSHAKE_PROTOCOL_VERSIONS

from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.remote_mcp.oauth import (
    RemoteMCPOAuthFlowError,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.remote_mcp.tests.test_oauth_sign_in_origin import (
    CALLBACK,
    OTHER,
    SERVER,
    _Outside,
    _service,
    _start,
    _state,
)


class _Open(_Outside):
    """It answers the first request with ``status``, whoever asks.

    As a real server does, it refuses a handshake of a version without one.
    """

    def __init__(self, *, status=200, described=None, **kwargs):
        super().__init__(**kwargs)
        self.status = status
        self.described = described
        self.asked: list[str] = []

    def __call__(self, request):
        url = str(request.url)
        self.asked.append(url)
        if url == f"{SERVER}/mcp":
            self.sent.append((url, request.content.decode()))
            said = json.loads(request.content)["params"]["protocolVersion"]
            if not (
                said in HANDSHAKE_PROTOCOL_VERSIONS
                and request.headers["MCP-Protocol-Version"] == said
            ):
                return httpx2.Response(400, json={"error": "no such handshake"})
            return httpx2.Response(
                self.status, json={"jsonrpc": "2.0", "id": "1", "result": {}}
            )
        if "oauth-protected-resource" in url and self.described is not None:
            return httpx2.Response(200, json=self.described)
        return super().__call__(request)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 400], ids=["answers", "knows no handshake"])
async def test_an_open_server_that_publishes_a_sign_in_is_connected_with_it(
    tmp_path, monkeypatch, status
):
    outside = _Open(status=status)
    service, connectors, _secrets = _service(tmp_path, monkeypatch, outside)
    started = await _start(service)
    assert urlsplit(started["authorize_url"]).path == "/authorize"
    done = await service.complete(
        state=_state(started), code="code", callback_url=CALLBACK
    )
    assert done["connector"]
    assert [url for url, _ in outside.sent] == [
        f"{SERVER}/mcp",
        f"{SERVER}/register",
        f"{SERVER}/token",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "described",
    [
        None,
        {"resource": f"{SERVER}/mcp"},
        {"resource": f"{SERVER}/mcp", "authorization_servers": []},
        {
            "resource": f"{SERVER}/another-server",
            "authorization_servers": [SERVER],
        },
        {"resource": f"{OTHER}/mcp", "authorization_servers": [OTHER]},
    ],
    ids=["nothing", "no server named", "an empty list", "a neighbour", "a stranger"],
)
@pytest.mark.parametrize("status", [200, 400])
async def test_an_open_server_without_a_sign_in_of_its_own_has_none(
    tmp_path, monkeypatch, described, status
):
    outside = _Open(resource=False, described=described, status=status)
    service, _connectors, _secrets = _service(tmp_path, monkeypatch, outside)
    with pytest.raises(RemoteMCPOAuthFlowError) as refused:
        await _start(service)
    assert refused.value.reason == "oauth_challenge_not_advertised"
    # Its host may run a sign-in for something else: that alone is no reason.
    assert not any("oauth-authorization-server" in url for url in outside.asked)
    assert [url for url, _ in outside.sent] == [f"{SERVER}/mcp"]


@pytest.mark.asyncio
async def test_an_open_server_is_held_to_its_own_address_too(tmp_path, monkeypatch):
    outside = _Open(token_endpoint=f"{OTHER}/token")
    service, _connectors, _secrets = _service(tmp_path, monkeypatch, outside)
    with pytest.raises(RemoteMCPOAuthFlowError) as refused:
        await _start(service)
    assert refused.value.reason == "oauth_sign_in_at_another_host"
    assert [url for url, _ in outside.sent] == [f"{SERVER}/mcp"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [204, 302, 403, 404, 500])
async def test_an_answer_that_is_no_answer_looks_for_no_sign_in(
    tmp_path, monkeypatch, status
):
    outside = _Open(status=status)
    service, _connectors, _secrets = _service(tmp_path, monkeypatch, outside)
    with pytest.raises(RemoteMCPOAuthFlowError) as refused:
        await _start(service)
    assert refused.value.reason == "oauth_challenge_not_advertised"
    assert outside.asked == [f"{SERVER}/mcp"]
