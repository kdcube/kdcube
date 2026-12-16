"""URLs minted from a request take its host from ``Host``, never from a forwarded header.

Some proxy locations pass a client-sent ``X-Forwarded-Host`` or ``Forwarded`` through
unchanged, so each caller below must build the same URL whether or not the request also
names another host in them.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from starlette.requests import Request

from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.authentication_surface import (
    ConnectionHubAuthenticationSurface,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connections import oauth as connections_oauth
from kdcube_ai_app.apps.chat.sdk.integrations.email import accounts as email_accounts
from kdcube_ai_app.apps.chat.sdk.integrations.linkedin import accounts as linkedin_accounts
from kdcube_ai_app.apps.utils.public_origin import request_proto, trusted_public_origin, trusted_request_host
from kdcube_ai_app.auth.bundle import login_lane

HOST = b"hub.example"
SPOOFS = (
    [(b"x-forwarded-host", b"attacker.example")],
    [(b"forwarded", b"host=attacker.example;proto=https")],
    [(b"x-forwarded-host", b"attacker.example"), (b"forwarded", b"host=attacker.example")],
)


def _request(extra=(), *, host: bytes | None = HOST, proto: bytes | None = b"https") -> Request:
    headers = []
    if host is not None:
        headers.append((b"host", host))
    if proto is not None:
        headers.append((b"x-forwarded-proto", proto))
    headers.extend(extra)
    return Request(
        {
            "type": "http",
            "method": "GET",
            "scheme": "http",
            "path": "/api/integrations/bundles/t/p/b/public/x",
            "query_string": b"",
            "server": ("chat-proc", 8020),
            "headers": headers,
        }
    )


def _same_url_with_every_spoof(build) -> str:
    """The URL ``build`` makes for a plain request; asserts each spoofed variant matches it."""
    plain = build(_request())
    assert "hub.example" in plain
    for spoof in SPOOFS:
        spoofed = build(_request(spoof))
        assert spoofed == plain, spoof
        assert "attacker.example" not in spoofed
    return plain


# ── the shared helper ─────────────────────────────────────────────────────────


def test_the_origin_is_the_forwarded_proto_and_the_host_header():
    assert trusted_public_origin(_request()) == "https://hub.example"
    assert _same_url_with_every_spoof(trusted_public_origin) == "https://hub.example"


CRAFTED_PROTOS = (
    b"https://attacker.example/#",
    b"https://attacker.example/x?",
    b"javascript:alert(1)//",
    b"ftp",
    b"HTTPS ; host=attacker.example",
)


@pytest.mark.parametrize("proto", CRAFTED_PROTOS)
def test_a_crafted_forwarded_proto_cannot_put_a_host_in_the_url(proto):
    # The scheme sits before "://" in every URL built here, so only http or https is taken
    # from the header; anything else falls back to the scheme the request arrived on.
    assert request_proto(_request(proto=proto)) == "http"
    assert trusted_public_origin(_request(proto=proto)) == "http://hub.example"
    url = connections_oauth.callback_url(_entrypoint(), request=_request(proto=proto))
    assert url.startswith("http://hub.example/") and "attacker.example" not in url


def test_a_forwarded_proto_is_read_case_insensitively_and_from_its_first_value():
    assert request_proto(_request(proto=b"HTTPS")) == "https"
    assert request_proto(_request(proto=b"https, http")) == "https"


def test_a_configured_origin_wins_over_the_request():
    assert trusted_public_origin(_request(SPOOFS[0]), configured="https://app.example/") == "https://app.example"


def test_without_a_forwarded_proto_the_request_scheme_is_used():
    assert trusted_public_origin(_request(proto=None)) == "http://hub.example"


def test_without_a_host_header_the_url_host_is_used_and_a_forwarded_host_still_is_not():
    request = _request([(b"x-forwarded-host", b"attacker.example")], host=None)
    assert trusted_request_host(request) == "chat-proc:8020"


def test_a_plain_mapping_of_headers_is_read_case_insensitively():
    request = SimpleNamespace(headers={"Host": "hub.example", "X-Forwarded-Host": "attacker.example"}, url=None)
    assert trusted_public_origin(request) == "http://hub.example"


def test_no_request_and_no_configuration_give_nothing():
    assert trusted_public_origin(None) == ""


# ── each caller ───────────────────────────────────────────────────────────────


def _entrypoint():
    return SimpleNamespace(
        bundle_id="mail@1-0",
        bundle_prop=lambda _key, default=None: default,
        comm_context=SimpleNamespace(actor=SimpleNamespace(tenant_id="t", project_id="p")),
    )


def test_connection_oauth_callback_url_uses_the_host_header():
    url = _same_url_with_every_spoof(lambda request: connections_oauth.callback_url(_entrypoint(), request=request))
    assert url == "https://hub.example/api/integrations/bundles/t/p/mail@1-0/public/connection_oauth_callback"


@pytest.mark.parametrize(
    ("module", "alias"),
    [(email_accounts, "email_oauth_callback"), (linkedin_accounts, "linkedin_oauth_callback")],
)
def test_provider_oauth_callback_url_uses_the_host_header(monkeypatch, module, alias):
    monkeypatch.setattr(module, "integration_definition_value", lambda *_a, default=None, **_k: default)
    url = _same_url_with_every_spoof(lambda request: module.callback_url(_entrypoint(), request=request))
    assert url == f"https://hub.example/api/integrations/bundles/t/p/mail@1-0/public/{alias}"


def test_platform_login_origin_uses_the_host_header():
    assert _same_url_with_every_spoof(login_lane.public_origin) == "https://hub.example"


def test_delegated_oauth_default_issuer_uses_the_host_header():
    surface = ConnectionHubAuthenticationSurface(redis=None, pg_pool=None, tenant="t", project="p")
    surface._delegated_connections_config = lambda: {}
    issuer = _same_url_with_every_spoof(lambda request: surface._delegated_oauth_raw_config(request)["issuer"])
    assert issuer.startswith("https://hub.example/api/integrations/bundles/t/p/")


def test_a_configured_delegated_issuer_is_kept():
    surface = ConnectionHubAuthenticationSurface(redis=None, pg_pool=None, tenant="t", project="p")
    surface._delegated_connections_config = lambda: {
        "delegated_credentials": {"oauth": {"issuer": "https://app.example/issuer"}}
    }
    assert surface._delegated_oauth_raw_config(_request(SPOOFS[0]))["issuer"] == "https://app.example/issuer"
