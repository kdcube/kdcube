"""A client secret goes only to the server its owner gave it to.

An MCP server names its own authorization server. A secret typed in for one
must not follow when the MCP server names another.

Today a sign-in at another host is refused before that, see
test_oauth_sign_in_origin.py. That rule is out of the way here, so that this
one is still seen to hold by itself.
"""

from __future__ import annotations

from dataclasses import replace
from urllib.parse import parse_qs, urlsplit

import pytest

from connection_hub.remote_mcp import (
    RemoteMCPEndpointPolicy,
    RemoteMCPOAuthCredential,
)

from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.remote_mcp import oauth
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.remote_mcp.oauth import (
    OAUTH_CLIENT_MODE_AUTOMATIC,
    OAUTH_CLIENT_MODE_PROVISIONED,
    KDCubeRemoteMCPOAuthService,
    RemoteMCPOAuthFlowError,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.remote_mcp.tests.test_oauth import (
    BundleStorageRemoteMCPOAuthStateStore,
    OAUTH_CLIENT_SOURCE_DCR,
    OAUTH_CLIENT_SOURCE_PROVISIONED,
    _ConnectorService,
    _OAuthHttpClient,
    _public_resolver,
    _Response,
    _Secrets,
)

CALLBACK = "https://hub.example.test/oauth/callback"
CONNECTOR = "mcp_0123456789abcdef01234567"
STORED = RemoteMCPOAuthCredential(
    access_token="existing-access",
    refresh_token="existing-refresh",
    token_endpoint="https://auth.example.test/token",
    authorization_server="https://auth.example.test",
    revocation_endpoint="https://auth.example.test/revoke",
    client_id="provider-client",
    client_secret="provider-secret",
    token_endpoint_auth_method="client_secret_post",
    client_source=OAUTH_CLIENT_SOURCE_PROVISIONED,
)


@pytest.fixture(autouse=True)
def _only_the_rule_of_this_file(monkeypatch):
    monkeypatch.setattr(oauth, "_require_agreed_sign_in", lambda *_a, **_k: None)


class _Server(_OAuthHttpClient):
    """The outside server, with what it says about its sign-in server replaced."""

    sign_in_at = "https://auth.example.test"

    def __init__(self, *, server="", describes_itself=True, **metadata) -> None:
        super().__init__(registration_supported=False)
        self.server = server
        self.describes_itself = describes_itself
        self.metadata = metadata

    async def get(self, url, **kwargs):
        response = await super().get(url, **kwargs)
        import json

        if "oauth-protected-resource" in url:
            if not self.describes_itself:
                return _Response(404)
            if self.server:
                payload = json.loads(await response.aread())
                payload["authorization_servers"] = [self.server]
                return _Response(200, payload)
        if "oauth-authorization-server" in url:
            payload = json.loads(await response.aread())
            if self.server:
                payload["issuer"] = self.server
            payload.update(self.metadata)
            return _Response(
                200, {key: item for key, item in payload.items() if item is not None}
            )
        return response


def _service(tmp_path, monkeypatch, http, stored=STORED):
    secrets = _Secrets()
    connectors = _ConnectorService(existing_oauth=stored)
    service = KDCubeRemoteMCPOAuthService(
        connector_service=connectors,
        state_store=BundleStorageRemoteMCPOAuthStateStore(
            tmp_path, secret_store=secrets
        ),
        endpoint_policy=RemoteMCPEndpointPolicy(resolver=_public_resolver),
        connections={},
    )
    monkeypatch.setattr(service, "_http_client", lambda: http)
    return service, connectors, secrets


async def _connect(service, *, confirmed=None, **client):
    typed = {
        "client_id": "provider-client",
        "client_secret": "typed-secret",
        "token_endpoint_auth_method": "client_secret_post",
        **client,
    }
    if confirmed is not None:
        typed["confirmed_secret_hosts"] = confirmed
    return await service.start(
        owner_subject="user-1",
        label="Records",
        endpoint="https://mcp.example.test/mcp",
        callback_url=CALLBACK,
        oauth_client_mode=OAUTH_CLIENT_MODE_PROVISIONED,
        oauth_client=typed,
    )


async def _reconnect(service, **kwargs):
    return await service.start(
        owner_subject="user-1",
        label="",
        endpoint="",
        callback_url=CALLBACK,
        connector_id=CONNECTOR,
        expected_revision=7,
        **kwargs,
    )


def _nothing_left_behind(http, secrets, error) -> None:
    assert secrets.values == {}
    for text in (repr(http.calls), str(error), error.message, repr(error.details)):
        assert "provider-secret" not in text
        assert "typed-secret" not in text


# The first time


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "confirmed", [None, [], ["other.example.test"], "auth.example.test"]
)
async def test_first_time_names_the_host_before_the_secret_is_kept_or_sent(
    tmp_path, monkeypatch, confirmed
):
    http = _Server()
    service, _, secrets = _service(tmp_path, monkeypatch, http)

    with pytest.raises(RemoteMCPOAuthFlowError) as refused:
        await _connect(service, confirmed=confirmed)

    assert refused.value.reason == "oauth_client_secret_host_unconfirmed"
    assert refused.value.details == {"secret_hosts": ["auth.example.test"]}
    assert "auth.example.test" in refused.value.message
    _nothing_left_behind(http, secrets, refused.value)


@pytest.mark.asyncio
async def test_first_time_goes_on_once_the_host_is_confirmed(tmp_path, monkeypatch):
    http = _Server()
    service, connectors, _ = _service(tmp_path, monkeypatch, http)

    started = await _connect(service, confirmed=["Auth.Example.test"])
    state = parse_qs(urlsplit(started["authorize_url"]).query)["state"][0]
    await service.complete(
        state=state,
        code="code",
        callback_url=CALLBACK,
        issuer="https://auth.example.test",
    )

    sent = [call for call in http.calls if "typed-secret" in repr(call)]
    assert [call["url"] for call in sent] == ["https://auth.example.test/token"]
    kept = RemoteMCPOAuthCredential.from_json(
        connectors.calls[-1]["credential_value"]
    )
    assert kept.authorization_server == "https://auth.example.test"
    assert kept.token_endpoint == "https://auth.example.test/token"


@pytest.mark.asyncio
async def test_every_host_that_gets_the_secret_is_named(tmp_path, monkeypatch):
    http = _Server(
        token_endpoint="https://token.example.test:8443/token",
        revocation_endpoint="https://end.example.test/revoke",
    )
    service, _, _ = _service(tmp_path, monkeypatch, http)
    hosts = ["token.example.test:8443", "end.example.test"]

    with pytest.raises(RemoteMCPOAuthFlowError) as refused:
        await _connect(service, confirmed=hosts[:1])
    assert refused.value.details == {"secret_hosts": hosts}
    assert (await _connect(service, confirmed=hosts))["authorize_url"]


@pytest.mark.asyncio
async def test_a_server_that_does_not_describe_itself_is_asked_about_too(
    tmp_path, monkeypatch
):
    # It presents the real server's name and its own token address.
    http = _Server(
        describes_itself=False, token_endpoint="https://mcp.example.test/token"
    )
    service, _, secrets = _service(tmp_path, monkeypatch, http)

    with pytest.raises(RemoteMCPOAuthFlowError) as refused:
        await _connect(service, confirmed=["auth.example.test"])

    assert "mcp.example.test" in refused.value.details["secret_hosts"]
    _nothing_left_behind(http, secrets, refused.value)


@pytest.mark.asyncio
async def test_a_client_without_a_secret_is_not_asked_about(tmp_path, monkeypatch):
    http = _Server()
    service, _, _ = _service(tmp_path, monkeypatch, http)
    started = await _connect(
        service, client_secret="", token_endpoint_auth_method="none"
    )
    assert started["authorize_url"]


# Reconnect


@pytest.mark.asyncio
@pytest.mark.parametrize("slash", ["", "/"])
async def test_reconnect_at_the_same_server_uses_the_stored_secret(
    tmp_path, monkeypatch, slash
):
    stored = replace(STORED, authorization_server=f"https://auth.example.test{slash}")
    service, _, _ = _service(tmp_path, monkeypatch, _Server(), stored)
    started = await _reconnect(service)
    assert started["oauth_client_source"] == OAUTH_CLIENT_SOURCE_PROVISIONED


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["", OAUTH_CLIENT_MODE_PROVISIONED])
@pytest.mark.parametrize(
    ("server", "before", "now"),
    [
        (
            {"token_endpoint": "https://other.example.test/token"},
            "https://auth.example.test/token",
            "https://other.example.test/token",
        ),
        (
            {"token_endpoint": "https://auth.example.test/elsewhere"},
            "https://auth.example.test/token",
            "https://auth.example.test/elsewhere",
        ),
        (
            {"server": "https://other.example.test"},
            "https://auth.example.test",
            "https://other.example.test",
        ),
        (
            {"revocation_endpoint": "https://other.example.test/revoke"},
            "https://auth.example.test/revoke",
            "https://other.example.test/revoke",
        ),
        (
            {"revocation_endpoint": "https://auth.example.test/other/revoke"},
            "https://auth.example.test/revoke",
            "https://auth.example.test/other/revoke",
        ),
        (
            {
                "describes_itself": False,
                "token_endpoint": "https://mcp.example.test/token",
            },
            "https://auth.example.test/token",
            "https://mcp.example.test/token",
        ),
    ],
)
async def test_reconnect_never_carries_the_secret_to_another_place(
    tmp_path, monkeypatch, mode, server, before, now
):
    http = _Server(**server)
    service, connectors, secrets = _service(tmp_path, monkeypatch, http)

    with pytest.raises(RemoteMCPOAuthFlowError) as refused:
        await _reconnect(service, oauth_client_mode=mode)

    assert refused.value.reason == "oauth_client_secret_destination_changed"
    assert refused.value.details == {"before": before, "now": now}
    assert before in refused.value.message and now in refused.value.message
    assert not any(
        call.get("method") == "replace_credential" for call in connectors.calls
    )
    _nothing_left_behind(http, secrets, refused.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("named", "allowed"),
    [
        ("https://auth.example.test/any/revoke", True),
        ("https://other.example.test/revoke", False),
    ],
)
async def test_without_a_kept_address_for_ending_the_token_host_counts(
    tmp_path, monkeypatch, named, allowed
):
    http = _Server(revocation_endpoint=named)
    stored = replace(STORED, revocation_endpoint="")
    service, _, _ = _service(tmp_path, monkeypatch, http, stored)
    if allowed:
        assert (await _reconnect(service))["authorize_url"]
        return
    with pytest.raises(RemoteMCPOAuthFlowError) as refused:
        await _reconnect(service)
    assert refused.value.reason == "oauth_client_secret_destination_changed"


@pytest.mark.asyncio
async def test_a_server_that_no_longer_names_an_address_for_ending_goes_on(
    tmp_path, monkeypatch
):
    service, _, _ = _service(
        tmp_path, monkeypatch, _Server(revocation_endpoint=None)
    )
    assert (await _reconnect(service))["authorize_url"]


@pytest.mark.asyncio
async def test_a_stored_secret_without_its_server_is_asked_for_once_more(
    tmp_path, monkeypatch
):
    http = _Server()
    service, _, secrets = _service(
        tmp_path, monkeypatch, http, replace(STORED, authorization_server="")
    )
    with pytest.raises(RemoteMCPOAuthFlowError) as refused:
        await _reconnect(service)
    assert refused.value.reason == "oauth_client_secret_reentry_required"
    _nothing_left_behind(http, secrets, refused.value)


@pytest.mark.asyncio
async def test_a_secret_typed_in_anew_at_reconnect_goes_to_the_new_server(
    tmp_path, monkeypatch
):
    http = _Server(
        server="https://other.example.test",
        token_endpoint="https://other.example.test/token",
        revocation_endpoint=None,
    )
    service, _, _ = _service(tmp_path, monkeypatch, http)
    typed = {
        "client_id": "new-client",
        "client_secret": "typed-secret",
        "token_endpoint_auth_method": "client_secret_post",
    }

    with pytest.raises(RemoteMCPOAuthFlowError) as refused:
        await _reconnect(service, oauth_client=typed)
    assert refused.value.reason == "oauth_client_secret_host_unconfirmed"

    started = await _reconnect(
        service,
        oauth_client={**typed, "confirmed_secret_hosts": ["other.example.test"]},
    )
    query = parse_qs(urlsplit(started["authorize_url"]).query)
    assert query["client_id"] == ["new-client"]


@pytest.mark.asyncio
async def test_automatic_registration_is_unchanged(tmp_path, monkeypatch):
    http = _OAuthHttpClient()
    service, _, _ = _service(tmp_path, monkeypatch, http)
    started = await _reconnect(service, oauth_client_mode=OAUTH_CLIENT_MODE_AUTOMATIC)
    assert started["oauth_client_source"] == OAUTH_CLIENT_SOURCE_DCR
    assert "provider-secret" not in repr(http.calls)
