# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Elena Viter

"""The caller's address behind the platform's proxies.

Behind nginx the socket peer is the proxy for every caller, so the anonymous
session key ``anonymous:sha256(client_ip:user_agent)`` and its rate-limit
subject were one per user agent. These tests pin the address to the caller,
from the right of X-Forwarded-For, never from an entry a client can forge.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.sdk.config import MAX_TRUSTED_PROXY_HOPS, _trusted_proxy_hops
from kdcube_ai_app.auth import client_address as ca
from kdcube_ai_app.auth.sessions import RequestContext


def _request(forwarded: str | None = None, peer: str | None = "172.18.0.5") -> SimpleNamespace:
    headers = {} if forwarded is None else {"x-forwarded-for": forwarded}
    return SimpleNamespace(headers=headers, client=SimpleNamespace(host=peer) if peer else None)


def test_rightmost_entry_is_nginx_peer_and_cannot_be_forged():
    # nginx appended the real peer; the client wrote "evil" itself.
    assert ca.forwarded_client_address("evil, 203.0.113.7", "172.18.0.5", 0) == "203.0.113.7"


def test_trusted_hops_step_left_over_each_trusted_proxy():
    # ALB appended the browser, nginx appended the ALB.
    assert ca.forwarded_client_address("evil, 203.0.113.7, 10.0.0.2", "172.18.0.5", 1) == "203.0.113.7"


def test_short_header_never_reaches_past_the_trusted_chain():
    assert ca.forwarded_client_address("203.0.113.7", "172.18.0.5", 3) == "203.0.113.7"


def test_no_header_is_the_socket_peer():
    assert ca.forwarded_client_address(None, "192.0.2.1", 1) == "192.0.2.1"
    assert ca.forwarded_client_address("", "192.0.2.1", 0) == "192.0.2.1"


def test_bad_hop_value_trusts_no_proxy():
    assert ca.forwarded_client_address("a, b, c", "p", "x") == "c"  # type: ignore[arg-type]
    assert ca.forwarded_client_address("a, b, c", "p", -2) == "c"


def test_request_and_environ_forms_agree():
    req = _request("evil, 203.0.113.7, 10.0.0.2")
    environ = {"HTTP_X_FORWARDED_FOR": "evil, 203.0.113.7, 10.0.0.2", "REMOTE_ADDR": "172.18.0.5"}
    assert ca.request_client_address(req, 1) == ca.environ_client_address(environ, 1) == "203.0.113.7"
    assert ca.request_client_address(_request(None, None), 0) == "unknown"
    assert ca.environ_client_address({}, 0) == "unknown"


def test_configured_hops_come_from_settings(monkeypatch):
    settings = SimpleNamespace(PLATFORM=SimpleNamespace(SERVICE=SimpleNamespace(TRUSTED_PROXY_HOPS=1)))
    import kdcube_ai_app.apps.chat.sdk.config as config

    monkeypatch.setattr(config, "get_settings", lambda: settings)
    assert ca.request_client_address(_request("evil, 203.0.113.7, 10.0.0.2")) == "203.0.113.7"


def test_unreadable_settings_trust_no_proxy(monkeypatch):
    import kdcube_ai_app.apps.chat.sdk.config as config

    def boom():
        raise RuntimeError("no settings")

    monkeypatch.setattr(config, "get_settings", boom)
    assert ca.configured_trusted_proxy_hops() == 0


@pytest.mark.parametrize("value,expected", [
    (None, 0), (0, 0), (1, 1), (MAX_TRUSTED_PROXY_HOPS, MAX_TRUSTED_PROXY_HOPS),
    (MAX_TRUSTED_PROXY_HOPS + 1, 0), (-1, 0), (True, 0), ("1", 0), (1.0, 0),
])
def test_descriptor_value_is_a_bounded_whole_number(value, expected):
    assert _trusted_proxy_hops(value) == expected


def test_two_callers_with_one_user_agent_get_two_anonymous_fingerprints():
    """The forwarded-address regression: behind the proxy both callers used to share one fingerprint."""
    ua = "pb/2026.12.16.1433"
    a = RequestContext(client_ip=ca.forwarded_client_address("198.51.100.1", "172.18.0.5", 0), user_agent=ua)
    b = RequestContext(client_ip=ca.forwarded_client_address("198.51.100.2", "172.18.0.5", 0), user_agent=ua)
    assert a.get_fingerprint() != b.get_fingerprint()
    # What happened before the fix: the proxy's peer for both.
    old_a = RequestContext(client_ip="172.18.0.5", user_agent=ua)
    old_b = RequestContext(client_ip="172.18.0.5", user_agent=ua)
    assert old_a.get_fingerprint() == old_b.get_fingerprint()


def test_socket_connect_context_ignores_the_forgeable_leftmost_entry(monkeypatch):
    """The Socket.IO connect path used to take the leftmost X-Forwarded-For entry."""
    from kdcube_ai_app.apps.chat.ingress import ingress_core

    monkeypatch.setattr(ca, "configured_trusted_proxy_hops", lambda: 0)
    environ = {
        "HTTP_X_FORWARDED_FOR": "1.2.3.4, 203.0.113.7",
        "REMOTE_ADDR": "172.18.0.5",
        "HTTP_USER_AGENT": "pb/test",
    }
    context = ingress_core.build_ws_connect_request_context(environ, None)
    assert context.client_ip == "203.0.113.7"
