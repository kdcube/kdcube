"""A person agrees to where a sign-in at another origin goes, and who gets it.

The refusal names every origin; only exactly these, sent back, let the sign-in
begin. What was agreed is kept with the connection and holds for its renewals.
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import httpx2
import pytest

from connection_hub.remote_mcp import (
    RemoteMCPConnectorConflict,
    RemoteMCPCredential,
    RemoteMCPEndpointPolicy,
    RemoteMCPOAuthCredential,

)

from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.remote_mcp import (
    host,
    sign_in_addresses,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.remote_mcp.oauth import (
    KDCubeRemoteMCPOAuthService,
    RemoteMCPOAuthFlowError,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.remote_mcp.sign_in_addresses import (
    SignInAddresses,
    is_one_bare_host,
    may_go_on_using,
    origin_of,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.remote_mcp.tests.test_oauth import (
    BundleStorageRemoteMCPOAuthStateStore,
    _ConnectorService,
    _public_resolver,
    _Secrets,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.remote_mcp.tests.test_oauth_sign_in_origin import (
    CALLBACK,
    OTHER,
    SERVER,
    _Outside,
    _state,
)

THIRD = "https://api.example.test"
OURS = "https://hub.example.test"
ELSEWHERE = {
    "named": OTHER,
    "issuer": OTHER,
    "authorization_endpoint": f"{OTHER}/authorize",
    "token_endpoint": f"{THIRD}/token",
    "registration_endpoint": f"{THIRD}/register",
}
SHOWN = {"gets_access": SERVER, "sign_in_origins": [THIRD, OTHER]}


def _service(tmp_path, monkeypatch, outside, own_hosts=("hub.example.test",)):
    connectors, secrets = _ConnectorService(), _Secrets()
    service = KDCubeRemoteMCPOAuthService(
        connector_service=connectors,
        state_store=BundleStorageRemoteMCPOAuthStateStore(
            tmp_path, secret_store=secrets
        ),
        endpoint_policy=RemoteMCPEndpointPolicy(resolver=_public_resolver),
        connections={"project_servers": {"own_hosts": list(own_hosts)}},
    )
    monkeypatch.setattr(
        service, "_http_transport", lambda: httpx2.MockTransport(outside)
    )
    return service, connectors, secrets


async def _start(service, **more):
    return await service.start(
        owner_subject="user-1",
        label="Tools",
        endpoint=f"{SERVER}/mcp",
        callback_url=CALLBACK,
        **more,
    )


async def _refused(service, **more):
    with pytest.raises(RemoteMCPOAuthFlowError) as refused:
        await _start(service, **more)
    return refused.value


def _nothing_went_out(outside, secrets, connectors):
    assert [url for url, _ in outside.sent] == [f"{SERVER}/mcp"]
    assert secrets.values == {} and connectors.calls == []


@pytest.mark.asyncio
async def test_describe_names_destinations_without_registering_or_agreeing(tmp_path, monkeypatch):
    outside = _Outside(**ELSEWHERE)
    service, connectors, kept = _service(tmp_path, monkeypatch, outside)
    assert await service.describe(endpoint=f"{SERVER}/mcp") == {
        **SHOWN,
        "sign_in_host": "login.example.test",
        "secret_hosts": ["api.example.test"],
    }
    _nothing_went_out(outside, kept, connectors)
    assert not list(service._state_store.root.glob("*.json"))
    assert (await _refused(service)).reason == "oauth_sign_in_at_another_host"


@pytest.mark.asyncio
async def test_describe_refuses_the_platforms_own_login_destination(tmp_path, monkeypatch):
    outside = _Outside(**{**ELSEWHERE, "token_endpoint": f"{OURS}/token"})
    service, connectors, kept = _service(tmp_path, monkeypatch, outside)
    with pytest.raises(RemoteMCPOAuthFlowError, match="oauth_sign_in_at_our_own_address"):
        await service.describe(endpoint=f"{SERVER}/mcp")
    _nothing_went_out(outside, kept, connectors)


@pytest.mark.asyncio
async def test_the_refusal_names_every_host_and_who_gets_the_access(
    tmp_path, monkeypatch
):
    outside = _Outside(**ELSEWHERE)
    service, connectors, secrets = _service(tmp_path, monkeypatch, outside)

    refused = await _refused(service)

    assert refused.reason == "oauth_sign_in_at_another_host"
    assert {key: refused.details[key] for key in SHOWN} == SHOWN
    assert refused.message == (
        "You sign in at login.example.test. What you allow there goes to "
        "tools.example.test. It also uses api.example.test."
    )
    _nothing_went_out(outside, secrets, connectors)


@pytest.mark.asyncio
async def test_with_a_typed_in_secret_both_questions_come_at_once(
    tmp_path, monkeypatch
):
    outside = _Outside(**ELSEWHERE)
    service, connectors, secrets = _service(tmp_path, monkeypatch, outside)
    typed = {"client_id": "mine", "client_secret": "typed-in"}

    refused = await _refused(service, oauth_client=typed)
    assert refused.reason == "oauth_sign_in_at_another_host"
    assert refused.details["secret_hosts"] == ["api.example.test"]
    assert "secret_hosts" not in (await _refused(service)).details

    # Neither answer stands for the other.
    only_where = await _refused(service, oauth_client=typed, agreed_sign_in=SHOWN)
    assert only_where.reason == "oauth_client_secret_host_unconfirmed"
    both = {**typed, "confirmed_secret_hosts": refused.details["secret_hosts"]}
    only_secret = await _refused(service, oauth_client=both)
    assert only_secret.reason == "oauth_sign_in_at_another_host"
    assert not any("typed-in" in sent for _, sent in outside.sent)
    assert secrets.values == {} and connectors.calls == []

    started = await _start(service, oauth_client=both, agreed_sign_in=SHOWN)
    assert started["authorize_url"].startswith(f"{OTHER}/authorize?")


@pytest.mark.asyncio
async def test_an_agreement_holds_for_its_own_connection_only(tmp_path, monkeypatch):
    """Two services at one host, told apart by the path."""
    one = _Outside(**ELSEWHERE)

    def both(request):
        if request.url.path == "/mcp/neighbour":
            return httpx2.Response(401)
        return one(request)

    service, _, _ = _service(tmp_path, monkeypatch, both)
    started = await _start(service, agreed_sign_in=SHOWN)
    await service.complete(
        state=_state(started), code="the-code", callback_url=CALLBACK, issuer=OTHER
    )

    with pytest.raises(RemoteMCPOAuthFlowError) as refused:
        await service.start(
            owner_subject="user-1",
            label="The neighbour",
            endpoint=f"{SERVER}/mcp/neighbour",
            callback_url=CALLBACK,
        )
    assert refused.value.reason == "oauth_sign_in_at_another_host"


@pytest.mark.asyncio
async def test_what_was_shown_and_agreed_to_connects_and_is_kept(
    tmp_path, monkeypatch
):
    outside = _Outside(**ELSEWHERE)
    service, connectors, _ = _service(tmp_path, monkeypatch, outside)

    started = await _start(service, agreed_sign_in=SHOWN)
    await service.complete(
        state=_state(started), code="the-code", callback_url=CALLBACK, issuer=OTHER
    )

    assert started["authorize_url"].startswith(f"{OTHER}/authorize?")
    kept = RemoteMCPOAuthCredential.from_json(connectors.calls[-1]["credential_value"])
    assert set(kept.agreed_sign_in_origins) == {OTHER, THIRD}
    assert kept.token_endpoint == f"{THIRD}/token"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "agreed",
    [
        {},
        "yes",
        {**SHOWN, "gets_access": OTHER},
        {**SHOWN, "sign_in_origins": [OTHER]},
        {**SHOWN, "sign_in_origins": [OTHER, THIRD, SERVER]},
        {**SHOWN, "sign_in_origins": [OTHER, THIRD, THIRD]},
        {**SHOWN, "sign_in_origins": [OTHER, f"{THIRD}:8443"]},
        {**SHOWN, "sign_in_origins": [OTHER, "http://api.example.test"]},
        {**SHOWN, "sign_in_origins": f"{OTHER} {THIRD}"},
        {**SHOWN, "sign_in_origins": [OTHER, None]},
    ],
)
async def test_anything_but_exactly_what_was_shown_is_refused(
    tmp_path, monkeypatch, agreed
):
    outside = _Outside(**ELSEWHERE)
    service, connectors, secrets = _service(tmp_path, monkeypatch, outside)

    refused = await _refused(service, agreed_sign_in=agreed)

    assert refused.reason == "oauth_sign_in_at_another_host"
    assert {key: refused.details[key] for key in SHOWN} == SHOWN
    _nothing_went_out(outside, secrets, connectors)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "address",
    [
        "authorization_endpoint",
        "token_endpoint",
        "registration_endpoint",
        "revocation_endpoint",
    ],
)
async def test_one_address_changed_between_the_two_presses_is_refused(
    tmp_path, monkeypatch, address
):
    outside = _Outside(**ELSEWHERE)
    service, connectors, secrets = _service(tmp_path, monkeypatch, outside)
    shown = (await _refused(service)).details
    outside.document[address] = "https://evil.example.test/there"
    outside.sent.clear()

    refused = await _refused(
        service, agreed_sign_in={key: shown[key] for key in SHOWN}
    )

    assert refused.reason == "oauth_sign_in_at_another_host"
    assert "https://evil.example.test" in refused.details["sign_in_origins"]
    _nothing_went_out(outside, secrets, connectors)


@pytest.mark.asyncio
async def test_a_list_entry_whose_service_moved_home_is_refused(tmp_path, monkeypatch):
    outside = _Outside()
    service, connectors, secrets = _service(tmp_path, monkeypatch, outside)

    refused = await _refused(service, agreed_sign_in=SHOWN)

    assert refused.reason == "oauth_sign_in_at_another_host"
    _nothing_went_out(outside, secrets, connectors)


@pytest.mark.asyncio
@pytest.mark.parametrize("ours", [OURS, "https://a.hub.example.test", f"{OURS}:8443"])
@pytest.mark.parametrize(
    "address",
    ["authorization_endpoint", "token_endpoint", "registration_endpoint"],
)
async def test_nobody_can_agree_to_an_address_of_ours(
    tmp_path, monkeypatch, address, ours
):
    outside = _Outside(**{**ELSEWHERE, address: f"{ours}/there"})
    service, connectors, secrets = _service(tmp_path, monkeypatch, outside)
    origins = sorted({origin_of(outside.document[one]) for one in ELSEWHERE if one not in {"named"}})

    for agreed in (None, {"gets_access": SERVER, "sign_in_origins": origins}):
        outside.sent.clear()
        refused = await _refused(service, agreed_sign_in=agreed)
        assert refused.reason == "oauth_sign_in_at_our_own_address"
        assert "sign_in_origins" not in refused.details
        _nothing_went_out(outside, secrets, connectors)


@pytest.mark.asyncio
async def test_without_our_own_names_nobody_can_agree(tmp_path, monkeypatch):
    outside = _Outside(**ELSEWHERE)
    service, connectors, secrets = _service(
        tmp_path, monkeypatch, outside, own_hosts=()
    )

    refused = await _refused(service, agreed_sign_in=SHOWN)

    assert refused.reason == "oauth_sign_in_at_another_host"
    assert "sign_in_origins" not in refused.details
    _nothing_went_out(outside, secrets, connectors)


@pytest.mark.asyncio
async def test_a_changed_sign_in_under_way_never_sends_its_code(tmp_path, monkeypatch):
    outside = _Outside(**ELSEWHERE)
    service, connectors, _ = _service(tmp_path, monkeypatch, outside)
    started = await _start(service, agreed_sign_in=SHOWN)
    consume = service._state_store.consume

    async def changed(**kwargs):
        return {**await consume(**kwargs), "token_endpoint": "https://evil.example.test/token"}

    monkeypatch.setattr(service._state_store, "consume", changed)
    with pytest.raises(RemoteMCPOAuthFlowError) as refused:
        await service.complete(
            state=_state(started), code="the-code", callback_url=CALLBACK, issuer=OTHER
        )

    assert refused.value.reason == "oauth_sign_in_at_another_host"
    assert "the-code" not in repr(outside.sent)
    assert connectors.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("before, asked", [((THIRD, OTHER), False), ((OTHER,), True), ((), True)])
async def test_a_new_sign_in_asks_only_when_the_kept_agreement_no_longer_fits(
    tmp_path, monkeypatch, before, asked
):
    outside = _Outside(**ELSEWHERE)
    service, connectors, _ = _service(tmp_path, monkeypatch, outside)
    kept = RemoteMCPOAuthCredential(
        access_token="old", client_id="client", token_endpoint=f"{THIRD}/token",
        resource=f"{SERVER}/mcp", agreed_sign_in_origins=before,
    )

    async def get(**_kwargs):
        return SimpleNamespace(revision=3, label="Tools", endpoint=f"{SERVER}/mcp")

    async def resolve(**_kwargs):
        return RemoteMCPCredential(mode="oauth", value=kept.to_json())

    monkeypatch.setattr(connectors, "get", get, raising=False)
    monkeypatch.setattr(connectors, "resolve_credential", resolve, raising=False)
    more = {"connector_id": "mcp_0123456789abcdef01234567", "expected_revision": 3}

    if asked:
        assert (await _refused(service, **more)).reason == "oauth_sign_in_at_another_host"
    else:
        assert (await _start(service, **more))["authorize_url"].startswith(OTHER)


@pytest.mark.asyncio
@pytest.mark.parametrize("spelled", [OTHER, f"{OTHER}/"])
async def test_the_name_that_comes_back_is_the_one_the_sign_in_server_gives_itself(
    tmp_path, monkeypatch, spelled
):
    # The MCP server writes it with a slash, the sign-in server without, or the other way.
    named = OTHER if spelled.endswith("/") else f"{OTHER}/"
    outside = _Outside(
        **{**ELSEWHERE, "named": named, "issuer": spelled},
        authorization_response_iss_parameter_supported=True,
    )
    service, connectors, _ = _service(tmp_path, monkeypatch, outside)
    for back, passes in ((spelled, True), (THIRD, False), ("", False)):
        started = await _start(service, agreed_sign_in=SHOWN)
        finish = service.complete(
            state=_state(started), code="the-code", callback_url=CALLBACK, issuer=back
        )
        if passes:
            assert (await finish)["connector"]
            continue
        with pytest.raises(RemoteMCPOAuthFlowError) as refused:
            await finish
        assert refused.value.reason.startswith("oauth_callback_issuer_")
    assert len(connectors.calls) == 1


@pytest.mark.parametrize(
    "one, other, same",
    [
        (OTHER, f"{OTHER}/", True),
        (f"{OTHER}/", OTHER, True),
        (OTHER, OTHER, False),  # nothing to forgive: they are equal
        (f"{OTHER}/a", f"{OTHER}/a/", False),
        (OTHER, f"{OTHER}//", False),
        (OTHER, f"{THIRD}/", False),
        (f"{OTHER}?a", f"{OTHER}?a/", False),
        ("https://", "https:///", False),
        ("", "/", False),
    ],
)
def test_only_a_final_slash_after_a_bare_host_is_forgiven(one, other, same):
    assert is_one_bare_host(one, other) is same


@pytest.mark.asyncio
async def test_where_no_registration_is_named_none_is_tried(tmp_path, monkeypatch):
    outside = _Outside(**{**ELSEWHERE, "registration_endpoint": None})
    service, connectors, secrets = _service(tmp_path, monkeypatch, outside)

    refused = await _refused(service)

    assert refused.reason == "oauth_dynamic_client_registration_unavailable"
    _nothing_went_out(outside, secrets, connectors)
    # With a client of its own it is asked about the addresses, then about the secret.
    client = {"client_id": "own", "client_secret": "s", "token_endpoint_auth_method": "client_secret_post"}
    assert (await _refused(service, oauth_client=client)).reason == "oauth_sign_in_at_another_host"
    agreed = {"gets_access": SERVER, "sign_in_origins": [THIRD, OTHER]}
    assert (await _refused(service, oauth_client=client, agreed_sign_in=agreed)).reason == (
        "oauth_client_secret_host_unconfirmed"
    )
    client["confirmed_secret_hosts"] = ["api.example.test"]
    assert (await _start(service, oauth_client=client, agreed_sign_in=agreed))["authorize_url"]


@pytest.mark.parametrize(
    "address, agreed, own, service, goes_on",
    [
        (f"{SERVER}/token", (), (), SERVER, True),
        (f"{THIRD}/token", (OTHER, THIRD), ("hub.example.test",), SERVER, True),
        ("https://evil.example.test/token", (OTHER, THIRD), ("hub.example.test",), SERVER, False),
        (f"{THIRD}:8443/token", (OTHER, THIRD), ("hub.example.test",), SERVER, False),
        (f"{THIRD}/token", (OTHER, THIRD), (), SERVER, False),
        (f"{OURS}/token", (OURS,), ("hub.example.test",), SERVER, False),
        (f"{OURS}/token", (), ("hub.example.test",), SERVER, False),
        (f"{OURS}/token", (), ("hub.example.test",), "", False),
        (f"{OURS}/token", (), ("hub.example.test",), "https://a.hub.example.test/mcp", True),
        (f"{THIRD}/token", (), ("hub.example.test",), SERVER, True),
        ("no address", (), (), SERVER, False),
    ],
)
def test_where_a_kept_sign_in_may_still_be_sent(address, agreed, own, service, goes_on):
    assert may_go_on_using(address, service=service, agreed=agreed, own_hosts=own) is goes_on


def test_older_connections_can_be_stopped_in_one_place(monkeypatch):
    monkeypatch.setattr(sign_in_addresses, "CONNECTIONS_FROM_BEFORE_ARE_RENEWED", False)
    assert not may_go_on_using(f"{THIRD}/token", service=SERVER, agreed=(), own_hosts=())
    assert may_go_on_using(f"{SERVER}/token", service=SERVER, agreed=(), own_hosts=())


@pytest.mark.asyncio
@pytest.mark.parametrize("use", ["renew", "end"])
async def test_a_kept_sign_in_is_never_sent_to_an_address_nobody_agreed_to(monkeypatch, use):
    sent = []

    def outside(request):
        sent.append(str(request.url))
        return httpx2.Response(200, json={"access_token": "new", "token_type": "Bearer"})

    def transport():
        one = host.KDCubeRemoteMCPTransport(
            endpoint_policy=RemoteMCPEndpointPolicy(resolver=_public_resolver),
            secret_store=SimpleNamespace(get=lambda **_k: _nothing()),
            own_hosts=frozenset({"hub.example.test"}),
        )
        monkeypatch.setattr(one, "_http_transport", lambda: httpx2.MockTransport(outside))
        return one

    async def _nothing():
        return None

    async def go(address):
        kept = RemoteMCPOAuthCredential(
            access_token="a", refresh_token="r", client_id="c", expires_at=int(time.time()) - 9,
            token_endpoint=address, revocation_endpoint=address,
            resource=f"{SERVER}/mcp", agreed_sign_in_origins=(OTHER, THIRD),
        )
        if use == "renew":
            return await transport()._refresh_oauth(kept)
        return await transport().revoke_credential(
            connector_id="c", endpoint=f"{SERVER}/mcp", transport="streamable-http",
            credential=RemoteMCPCredential(mode="oauth", value=kept.to_json()),
            owner_subject="user-1", credential_ref="ref",
        )

    assert await go(f"{THIRD}/there")
    assert set(sent) == {f"{THIRD}/there"}
    sent.clear()
    for address in ("https://evil.example.test/there", f"{OURS}/there"):
        if use == "renew":
            with pytest.raises(RemoteMCPConnectorConflict):
                await go(address)
        else:
            assert await go(address) is False
    assert sent == []


def test_a_host_with_foreign_letters_is_shown_as_it_is_connected_to():
    shown = SignInAddresses.of(
        service="https://m\u0430il.example/mcp", sign_in_page=f"{OTHER}/a", others=()
    )
    assert shown.gets_access.startswith("https://xn--")
    assert "xn--" in shown.sentence()


def test_the_agreement_is_kept_word_for_word_or_not_at_all():
    kept = RemoteMCPOAuthCredential(access_token="a", client_id="c", token_endpoint="t")
    assert "agreed_sign_in_origins" not in json.loads(kept.to_json())
    with pytest.raises(ValueError):
        RemoteMCPOAuthCredential.from_mapping({**kept.to_dict(), "agreed_sign_in_origins": "https://a"})


@pytest.mark.asyncio
async def test_a_lent_client_keeps_its_number_and_one_typed_in_has_none(
    tmp_path, monkeypatch
):
    for loan in ("loan-1", ""):
        outside = _Outside(**ELSEWHERE)
        service, connectors, _ = _service(tmp_path / (loan or "own"), monkeypatch, outside)
        client = {
            "client_id": "typed-in",
            "client_secret": "the-secret",
            "confirmed_secret_hosts": ["api.example.test", "login.example.test"],
            "client_loan": loan,
        }
        started = await _start(service, oauth_client=client, agreed_sign_in=SHOWN)
        await service.complete(
            state=_state(started), code="the-code", callback_url=CALLBACK, issuer=OTHER
        )
        value = connectors.calls[-1]["credential_value"]
        assert RemoteMCPOAuthCredential.from_json(value).client_loan == loan
        assert ("client_loan" in value) is bool(loan)
