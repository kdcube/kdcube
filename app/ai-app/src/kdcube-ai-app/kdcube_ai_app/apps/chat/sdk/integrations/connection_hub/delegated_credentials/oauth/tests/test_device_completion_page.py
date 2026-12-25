"""The device approval page names the agent that was authorized.

On 2026-09-24 the first full device authorization of a worker on a headless
host ended on "Device connected. Return to the terminal to continue", which
told the person neither which agent they had authorized nor that the terminal
needed nothing from them. The page now names the worker by its alias.
"""

from __future__ import annotations

import urllib.parse as up
from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.http import (
    routes as oauth_routes,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.http.device import (
    declared_device_kind,
    device_completion_kind,
    device_completion_name,
    device_completion_page,
)
from connection_hub.delegated_credentials.oauth.device import DEVICE_GRANT_TYPE
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.tests.test_device_authorization import (  # noqa: F401
    ACCESS_ID,
    RESOURCE,
    _open_draft,
    device_client,
)


def _html(response) -> str:
    return response.body.decode("utf-8")


def test_a_worker_is_named_by_its_alias():
    assert device_completion_name(
        {"client_name": "Connection Hub CLI", "client_metadata": {"kdcube_worker_alias": "claude-ops"}}
    ) == "claude-ops"


def test_any_other_client_is_named_by_its_registration():
    assert device_completion_name({"client_name": "Headless worker"}) == "Headless worker"
    assert device_completion_name({}) == ""
    assert len(device_completion_name({"client_name": "x" * 500})) == 80


def test_the_approved_page_says_which_agent_was_authorized():
    html = _html(device_completion_page(approved=True, agent="claude-ops"))

    assert "<h1>Agent authorized: claude-ops</h1>" in html
    assert "<title>Agent authorized: claude-ops</title>" in html
    assert "The terminal continues on its own. You can close this window." in html


def test_the_name_is_text_never_markup():
    html = _html(device_completion_page(approved=True, agent="<script>alert(1)</script>"))

    assert "<script>" not in html
    assert "&lt;script&gt;" in html


def test_an_unnamed_or_denied_device_keeps_its_page():
    assert "<h1>Device connected</h1>" in _html(device_completion_page(approved=True))
    denied = _html(device_completion_page(approved=False, agent="claude-ops"))
    assert "<h1>Device authorization denied</h1>" in denied
    assert "claude-ops" not in denied


def test_the_completion_route_renders_the_name_it_is_given(device_client):
    client, _store = device_client

    page = client.get("/oauth/device/complete?" + up.urlencode({"result": "approved", "agent": "claude-ops"}))

    assert page.status_code == 200
    assert "<h1>Agent authorized: claude-ops</h1>" in page.text


def _approve_a_worker(client) -> str:
    registered = client.post(
        "/oauth/register",
        json={
            "client_name": "Connection Hub CLI",
            "redirect_uris": ["http://127.0.0.1/callback"],
            "application_type": "native",
            "token_endpoint_auth_method": "none",
            "grant_types": [DEVICE_GRANT_TYPE, "refresh_token"],
            "response_types": ["code"],
            "kdcube_worker_alias": "claude-ops",
        },
    ).json()
    client.app.state.card_continuity.hold("worker-card-proof", registered["client_id"], ACCESS_ID)
    prompt = client.post(
        "/oauth/device_authorization",
        data={
            "client_id": registered["client_id"],
            "scope": "records:read",
            "resource": RESOURCE,
            "access_id": ACCESS_ID,
            "expected_card_revision": "3",
            "continuity_refresh_token": "worker-card-proof",
        },
    ).json()
    draft_id = _open_draft(client, prompt)
    draft = client.get(
        "/oauth/authorize/consent/draft",
        params={"draft_id": draft_id},
        headers={"Authorization": "Bearer admin-tok"},
    ).json()

    approved = client.post(
        "/oauth/authorize/consent/decision",
        json={
            "draft_id": draft_id,
            "decision": "approve",
            "label": "claude-ops",
            **draft["selection"],
            "expected_card_revision": draft["card_revision"],
            "expected_catalog_version": draft["catalog_version"],
        },
        headers={"Authorization": "Bearer admin-tok"},
    )

    assert approved.status_code == 200, approved.text
    return approved.json()["redirect_url"]


def test_approving_a_worker_s_device_names_it_on_the_page(device_client):
    client, _store = device_client
    redirect = _approve_a_worker(client)
    assert up.parse_qs(up.urlsplit(redirect).query) == {"result": ["approved"], "agent": ["claude-ops"]}
    assert "<h1>Agent authorized: claude-ops</h1>" in client.get(redirect).text


def test_the_page_follows_what_the_requested_profile_declares(device_client, monkeypatch):
    client, _store = device_client
    asked = []
    monkeypatch.setattr(oauth_routes, "declared_device_kind",
                        lambda resource, scopes: asked.append((resource.resource, list(scopes))) or "device")
    redirect = _approve_a_worker(client)
    assert asked == [("*", ["records:read"])]  # the declared entry that covers the requested resource
    assert up.parse_qs(up.urlsplit(redirect).query)["kind"] == ["device"]
    assert "<h1>Device connected: claude-ops</h1>" in client.get(redirect).text


def test_a_machine_is_named_by_its_machine_name_and_never_called_an_agent():
    # Project Board's walk (6 Dec 2026): "a machine is not an agent", and it shows by its name, not an id
    machine = {"client_name": "Connection Hub CLI", "client_metadata": {
        "kdcube_authorization_profile": "machine", "kdcube_machine_label": "Lab Mac", "kdcube_machine_id": "lab-mac"}}
    assert device_completion_kind(machine) == "machine"
    assert device_completion_name(machine) == "Lab Mac"
    assert device_completion_kind({"client_metadata": {"kdcube_worker_alias": "claude-ops"}}) == "agent"
    html = _html(device_completion_page(approved=True, agent="Lab Mac", kind="machine"))
    assert "<h1>Lab Mac is connected as your machine.</h1>" in html
    assert "Agent" not in html and "lab-mac" not in html


def test_the_result_page_has_the_same_plain_style_as_the_code_page():
    html = _html(device_completion_page(approved=True, agent="claude-ops"))
    assert "<style>" in html and "font-family: ui-sans-serif" in html


def test_nothing_is_approved_when_the_catalogue_cannot_be_read(device_client, monkeypatch):
    client, store = device_client
    asked = []
    approve = store.approve

    async def saved(**kwargs):
        asked.append(kwargs)
        return await approve(**kwargs)

    def unreadable(*_args):
        raise RuntimeError("catalogue unavailable")

    monkeypatch.setattr(store, "approve", saved)
    monkeypatch.setattr(oauth_routes, "declared_device_kind", unreadable)
    with pytest.raises(RuntimeError, match="catalogue unavailable"):
        _approve_a_worker(client)
    assert asked == []


def _resource(**kinds):
    return SimpleNamespace(authorization_profiles=tuple(
        SimpleNamespace(name=name, scope=f"p:{name}", **({"kind": kind} if kind is not None else {}))
        for name, kind in kinds.items()))


@pytest.mark.parametrize(("resource", "scopes", "kind"), [
    # no profile of the resource declares a kind: nothing is said, and the page keeps its words
    (_resource(machine=None, worker=None), ["p:machine"], ""),
    (None, ["p:machine"], ""),
    (_resource(scanner="machine", helper="agent"), ["p:scanner"], "machine"),
    (_resource(scanner="machine", helper="agent"), ["p:helper", "records:read"], "agent"),
    # missing, unknown, not asked for, or two that differ: a device, never a guess
    (_resource(scanner="machine", other=None), ["p:other"], "device"),
    (_resource(scanner="machine", other="robot"), ["p:other"], "device"),
    (_resource(scanner="machine"), ["records:read"], "device"),
    (_resource(scanner="machine", helper="agent"), ["p:scanner", "p:helper"], "device"),
])
def test_the_requested_profile_says_what_it_is_for(resource, scopes, kind):
    assert declared_device_kind(resource, scopes) == kind


def test_a_declared_kind_counts_before_the_client_s_own_word():
    says_machine = {"client_name": "CLI", "client_metadata": {
        "kdcube_authorization_profile": "machine", "kdcube_machine_label": "Lab Mac", "kdcube_worker_alias": "claude-ops"}}
    assert device_completion_kind(says_machine) == "machine"
    assert device_completion_kind(says_machine, "agent") == "agent"
    assert device_completion_name(says_machine, "agent") == "claude-ops"
    assert device_completion_kind({}, "device") == "device"
    assert "<h1>Device connected</h1>" in _html(device_completion_page(approved=True, kind="device"))
