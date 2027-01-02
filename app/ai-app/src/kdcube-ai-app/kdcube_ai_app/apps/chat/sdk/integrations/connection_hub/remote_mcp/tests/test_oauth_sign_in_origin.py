"""A sign-in uses the MCP server's own origin, or the ones its person agreed to.

An MCP server names its sign-in addresses itself. A person must not agree at
one service while another gets the code, or the access that comes of it,
without having been told who gets it.
"""

from __future__ import annotations

import json
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest

from connection_hub.remote_mcp import RemoteMCPEndpointPolicy

from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.remote_mcp import oauth
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.remote_mcp.oauth import (
    KDCubeRemoteMCPOAuthService,
    RemoteMCPOAuthFlowError,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.remote_mcp.tests.test_oauth import (
    BundleStorageRemoteMCPOAuthStateStore,
    _ConnectorService,
    _public_resolver,
    _Secrets,
)

SERVER = "https://tools.example.test"
OTHER = "https://login.example.test"
CALLBACK = "https://hub.example.test/oauth/callback"


class _Outside:
    """A made-up server and a sign-in service that belongs to somebody else."""

    def __init__(self, *, resource=True, named=SERVER, issuer=SERVER, **addresses):
        self.resource = resource
        self.named = named
        self.document = {
            "issuer": issuer,
            "authorization_endpoint": f"{SERVER}/authorize",
            "token_endpoint": f"{SERVER}/token",
            "registration_endpoint": f"{SERVER}/register",
            "response_types_supported": ["code"],
            "code_challenge_methods_supported": ["S256"],
            **addresses,
        }
        self.sent: list[tuple[str, str]] = []

    def __call__(self, request):
        url = str(request.url)
        if request.method == "POST":
            self.sent.append((url, request.content.decode()))
        if url == f"{SERVER}/mcp":
            return httpx2.Response(401, headers={"WWW-Authenticate": "Bearer"})
        if "oauth-protected-resource" in url and self.resource:
            return httpx2.Response(
                200,
                json={
                    "resource": f"{SERVER}/mcp",
                    "authorization_servers": [self.named],
                },
            )
        if "oauth-authorization-server" in url:
            return httpx2.Response(200, json=self.document)
        if url.endswith("/register"):
            return httpx2.Response(
                201, json={**json.loads(request.content), "client_id": "client"}
            )
        if url.endswith("/token"):
            return httpx2.Response(
                200, json={"access_token": "access-value", "token_type": "Bearer"}
            )
        return httpx2.Response(404)


def _service(tmp_path, monkeypatch, outside):
    connectors = _ConnectorService()
    secrets = _Secrets()
    service = KDCubeRemoteMCPOAuthService(
        connector_service=connectors,
        state_store=BundleStorageRemoteMCPOAuthStateStore(
            tmp_path, secret_store=secrets
        ),
        endpoint_policy=RemoteMCPEndpointPolicy(resolver=_public_resolver),
        connections={},
    )
    monkeypatch.setattr(
        service, "_http_transport", lambda: httpx2.MockTransport(outside)
    )
    return service, connectors, secrets


async def _start(service):
    return await service.start(
        owner_subject="user-1",
        label="Tools",
        endpoint=f"{SERVER}/mcp",
        callback_url=CALLBACK,
    )


def _state(started):
    return parse_qs(urlsplit(started["authorize_url"]).query)["state"][0]


FOREIGN = {
    "no resource document, another issuer": {
        "resource": False,
        "issuer": OTHER,
        "authorization_endpoint": f"{OTHER}/authorize",
        "registration_endpoint": f"{OTHER}/register",
    },
    "own issuer, another sign-in page": {
        "authorization_endpoint": f"{OTHER}/authorize",
        "registration_endpoint": f"{OTHER}/register",
    },
    "everything at the other service": {
        "named": OTHER,
        "issuer": OTHER,
        "authorization_endpoint": f"{OTHER}/authorize",
        "token_endpoint": f"{OTHER}/token",
        "registration_endpoint": f"{OTHER}/register",
    },
    "only the token address": {"token_endpoint": f"{OTHER}/token"},
    "only the registration": {"registration_endpoint": f"{OTHER}/register"},
    "only the withdrawal": {"revocation_endpoint": f"{OTHER}/revoke"},
    "another port": {"token_endpoint": f"{SERVER}:8443/token"},
}


@pytest.mark.asyncio
@pytest.mark.parametrize("says", FOREIGN.values(), ids=FOREIGN.keys())
async def test_a_sign_in_at_another_origin_is_refused_before_anything_is_sent(
    tmp_path, monkeypatch, says
):
    outside = _Outside(**says)
    service, connectors, secrets = _service(tmp_path, monkeypatch, outside)

    with pytest.raises(RemoteMCPOAuthFlowError) as refused:
        await _start(service)

    assert refused.value.reason == "oauth_sign_in_at_another_host"
    assert "tools.example.test" in refused.value.message
    assert refused.value.details["sign_in_host"] in refused.value.message
    # Only the first question to the server itself: nothing registered or kept.
    assert [url for url, _ in outside.sent] == [f"{SERVER}/mcp"]
    assert secrets.values == {} and connectors.calls == []


@pytest.mark.asyncio
async def test_a_named_server_with_another_issuer_stays_refused(tmp_path, monkeypatch):
    outside = _Outside(issuer=OTHER, authorization_endpoint=f"{OTHER}/authorize")
    service, _, _ = _service(tmp_path, monkeypatch, outside)

    with pytest.raises(RemoteMCPOAuthFlowError) as refused:
        await _start(service)

    assert refused.value.reason == "oauth_authorization_server_issuer_mismatch"


@pytest.mark.parametrize(
    "address, same",
    [
        (f"{SERVER}/token", True),
        ("https://TOOLS.example.test:443/token", True),
        ("http://tools.example.test/token", False),
        ("https://tools.example.test.other.test/token", False),
        ("https://tools.example.test@login.example.test/token", False),
        ("not an address", False),
        ("", True),
    ],
)
def test_what_counts_as_the_same_origin(address, same):
    def check():
        oauth._require_agreed_sign_in(
            oauth._sign_in_addresses(
                endpoint=f"{SERVER}/mcp",
                authorization_server=SERVER,
                authorization_endpoint=f"{SERVER}/authorize",
                token_endpoint=address,
                registration_endpoint="",
                revocation_endpoint="",
            ),
            agreed=None,
            own_hosts=frozenset({"hub.example.test"}),
        )

    if same:
        check()
        return
    with pytest.raises(RemoteMCPOAuthFlowError):
        check()


@pytest.mark.asyncio
@pytest.mark.parametrize("resource", [True, False])
async def test_a_server_that_signs_in_at_its_own_address_connects(
    tmp_path, monkeypatch, resource
):
    outside = _Outside(resource=resource)
    service, connectors, _ = _service(tmp_path, monkeypatch, outside)

    started = await _start(service)
    await service.complete(
        state=_state(started), code="the-code", callback_url=CALLBACK, issuer=SERVER
    )

    assert started["authorize_url"].startswith(f"{SERVER}/authorize?")
    assert connectors.calls[-1]["endpoint"] == f"{SERVER}/mcp"


@pytest.mark.asyncio
async def test_a_sign_in_begun_before_the_rule_never_sends_its_code(
    tmp_path, monkeypatch
):
    outside = _Outside(
        authorization_endpoint=f"{OTHER}/authorize",
        registration_endpoint=f"{OTHER}/register",
    )
    service, connectors, _ = _service(tmp_path, monkeypatch, outside)
    with monkeypatch.context() as before:
        before.setattr(oauth, "_require_agreed_sign_in", lambda *_a, **_k: None)
        started = await _start(service)

    with pytest.raises(RemoteMCPOAuthFlowError) as refused:
        await service.complete(
            state=_state(started), code="the-code", callback_url=CALLBACK
        )

    assert refused.value.reason == "oauth_sign_in_at_another_host"
    assert "the-code" not in repr(outside.sent)
    assert connectors.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer, reason",
    [
        (
            {"content": b"x" * (oauth.MAX_OAUTH_RESPONSE_BYTES + 1)},
            "oauth_response_too_large",
        ),
        (
            {"content": b"", "headers": {"Content-Encoding": "gzip"}},
            "oauth_response_encoding_unsupported",
        ),
    ],
)
async def test_an_answer_is_read_only_up_to_the_limit(
    tmp_path, monkeypatch, answer, reason
):
    service, _, _ = _service(
        tmp_path, monkeypatch, lambda _request: httpx2.Response(401, **answer)
    )

    with pytest.raises(RemoteMCPOAuthFlowError) as refused:
        await _start(service)

    assert refused.value.reason == reason
