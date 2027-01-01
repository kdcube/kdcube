# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""An application shows a person the requests for its own resource; Connection Hub decides what is granted."""

from __future__ import annotations

import urllib.parse as up

import pytest

from connection_hub.delegated_credentials.cards.identity import CARD_KIND_AUTOMATION
from connection_hub.delegated_credentials.oauth.clients import PublicClient
from connection_hub.delegated_to_kdcube import public_base
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.catalog.assembly import HUB_ONLY_KEYS
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth import approval_pages as pages
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.config import oauth_delegated_config
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.http import routes
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.tests.helpers import (
    publish_delegated_config,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.tests.test_authorize import (  # noqa: F401
    ISSUER,
    _params,
    client,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.tests.test_device_authorization import (  # noqa: F401
    RESOURCE,
    _start,
    device_client,
)

DESK, TILL = "orders:desk", "orders:till"
PAGE = "/apps/orders/public/allow"
HOST = "https://shop.example.test"
HUB_PAGE = f"{HOST}/widgets/connections_settings"
ADMIN = {"Authorization": "Bearer admin-tok"}
ENTRY = {"resource": DESK, "page": PAGE}


@pytest.mark.parametrize("path, fine", [
    (PAGE, True), ("/a", True), ("", False), ("/", False), (None, False), (7, False), ("apps/x", False), ("//evil.test/x", False),
    ("/a//b", False), ("/%2f%2fevil.test", False), ("/a\\b", False), ("/a?x=1", False), ("/a#b", False), ("/a/../b", False),
    ("/..", False), ("/a/./b", False), ("/a\nb", False), ("/a b", False), ("/ä", False), ("https://evil.test/", False),
    ("/" + "a" * 600, False)])
def test_a_page_is_a_plain_path_and_nothing_else(path, fine):
    assert pages.is_page_path(path) is fine
    assert pages.approval_page({"approval_pages": [{"resource": DESK, "page": path}]}, resource=DESK) == (path if fine else "")
    assert pages.page_address(HOST + "/hub", path) == (HOST + path if fine else "")


@pytest.mark.parametrize("settings", [
    None, {}, {"approval_pages": ENTRY}, {"approval_pages": [ENTRY, ENTRY]}, {"approval_pages": [ENTRY, "x"]},
    {"approval_pages": [{**ENTRY, "trusted": True}]}, {"approval_pages": [{**ENTRY, "resource": TILL}]}])
def test_an_entry_that_is_not_clear_is_no_entry(settings):
    assert pages.approval_page(settings, resource=DESK) == ""


def test_without_a_public_address_there_is_no_page():
    assert pages.page_address("", PAGE) == pages.page_address("shop.example.test", PAGE) == ""


def test_an_application_cannot_name_a_page_itself():
    assert "approval_pages" in HUB_ONLY_KEYS


@pytest.mark.parametrize("selection, is_beyond, one", [
    ({"resource_grants": {DESK: ["r"]}, "resource_operations": {DESK: ["list"]}}, False, DESK),
    ({"resource_grants": {DESK: ["r"], TILL: []}}, False, DESK),
    ({"resource_grants": {DESK: ["r"], TILL: ["r"]}}, True, ""),
    ({"resource_grants": {DESK: ["r"]}, "resource_operations": {TILL: ["open"]}}, True, ""),
    ({"resource_grants": {DESK: ["r"]}, "named_service_operations": {"mail": ["send"]}}, True, ""),
    ({"resource_grants": {DESK: ["r"]}, "account_scope": {"mail": ["a"]}}, True, ""),
    ({"resource_grants": {"*": ["r"]}}, True, ""), ({"resource_grants": [DESK]}, True, ""), ({}, False, "")])
def test_what_lies_outside_the_one_resource(selection, is_beyond, one):
    assert pages.beyond(DESK, **selection) is is_beyond
    assert pages.only_resource(**selection) == one


class Hub:
    """The host around the calls: its settings, and the person's Card if there is one."""

    def __init__(self, client, monkeypatch):
        self.client, self.card, self.saved = client, None, []
        self.settings = {
            "enabled": True, "issuer": ISSUER, "approval_pages": [dict(ENTRY)], "consent_ui": {"mode": "connection_hub"},
            "capabilities": [{"grant": "records:read", "label": "Read", "delegable_roles": ["kdcube:role:super-admin"]}],
            "resources": [{"resource": name, "label": name, "grants": ["records:read"],
                           "tools": {"records_export": {"label": "Export", "grants": ["records:read"]}}} for name in (DESK, TILL)],
        }
        publish_delegated_config(client.app, self.settings)
        client.app.state.automation_access_factory = lambda: self

        @client.app.middleware("http")
        async def as_the_host_does(request, call_next):
            request.state.oauth_delegated_config = self.settings
            return await call_next(request)

        monkeypatch.setattr(routes, "_connection_hub_widget_base", lambda _request: HUB_PAGE)
        monkeypatch.setattr(public_base, "_public_base_url", HOST)
        agent = PublicClient(client_id="claude", redirect_uris=("http://127.0.0.1/callback",), client_name="Scanner",
                             client_metadata={"kdcube_credential_use": "multi_resource"})
        monkeypatch.setattr(routes, "get_client", lambda client_id, _request=None: agent if client_id == "claude" else None)

    async def oauth_consent_config(self, *, grantor_subject):
        return oauth_delegated_config(self.client.app)

    async def oauth_consent_card_seed(self, **_selection):
        seed = {"ok": True, "access_id": "card-1", "card_kind": CARD_KIND_AUTOMATION, "card_revision": 4 if self.card else 0,
                "catalog_scope": {"mode": "full", "resources": []}, "catalog_row_by_resource": {}}
        return {**seed, "access": self.card} if self.card else seed

    async def resolve_oauth_consent_authority(self, _user, **selection):
        self.saved.append(selection)
        return {"ok": True, "access_id": "card-1", "card_kind": CARD_KIND_AUTOMATION,
                "catalog_version": selection["expected_catalog_version"], "card_revision": selection["expected_card_revision"],
                "resource_grants": dict(selection["resource_grants"]), "resource_operations": dict(selection["resource_operations"]),
                "operations": ["records_export"], "named_service_operations": {}, "named_services": {}, "account_scope": {},
                "identity_scope": "grantor", "properties": {}}

    def open(self, resource=DESK):
        response = self.client.get("/oauth/authorize", params=_params(resource=resource), headers=ADMIN, follow_redirects=False)
        assert response.status_code == 302, response.text
        assert response.headers["cache-control"] == "no-store" and response.headers["referrer-policy"] == "no-referrer"
        address = up.urlsplit(response.headers["location"])
        query = dict(up.parse_qsl(address.query))
        return f"{address.scheme}://{address.netloc}{address.path}", query

    def show(self, draft_id):
        return self.client.get("/oauth/authorize/consent/draft", params={"draft_id": draft_id}, headers=ADMIN)

    def answer(self, draft_id, decision="approve", **changes):
        yes = {"resource_grants": {DESK: ["records:read"]}, "resource_operations": {DESK: ["records_export"]},
               "invocation_policies": {DESK: {"records_export": "always"}}, "named_service_operations": {}, "account_scope": {},
               "expected_card_revision": 4 if self.card else 0}
        said = {"draft_id": draft_id, "decision": decision, **(yes if decision == "approve" else {}), **changes}
        return self.client.post("/oauth/authorize/consent/decision", json=said, headers=ADMIN)

    def yes(self, draft_id, **changes):
        shown = self.show(draft_id)
        assert shown.status_code == 200, shown.text
        return self.answer(draft_id, expected_catalog_version=shown.json()["catalog_version"], **changes)


@pytest.fixture
def hub(client, monkeypatch):  # noqa: F811
    return Hub(client, monkeypatch)


def held(*resources, **more):
    return {"label": "Scanner", "resource_grants": {name: ["records:read"] for name in resources},
            "resource_operations": {name: ["records_export"] for name in resources}, **more}


def test_the_applications_page_shows_the_request_and_the_person_says_yes(hub):
    place, query = hub.open()
    assert place == HOST + PAGE and set(query) == {"oauth_consent"}
    done = hub.yes(query["oauth_consent"])
    assert done.status_code == 200, done.text
    assert "code=" in done.json()["redirect_url"] and len(hub.saved) == 1
    again = hub.answer(query["oauth_consent"], expected_catalog_version="x")
    assert again.status_code >= 400 and len(hub.saved) == 1, "one press, one answer"
    assert hub.show(query["oauth_consent"]).status_code >= 400, "an answered request shows nothing any more"


def test_no_is_an_answer_there_too(hub):
    _, query = hub.open()
    denied = hub.answer(query["oauth_consent"], "deny")
    assert denied.status_code == 200 and "error=access_denied" in denied.json()["redirect_url"] and not hub.saved


@pytest.mark.parametrize("change", [
    {"approval_pages": []}, {"approval_pages": [{**ENTRY, "page": "//evil.test/x"}]}, {"approval_pages": [ENTRY, ENTRY]}])
def test_without_a_clear_entry_it_is_connection_hubs_page(hub, change):
    hub.settings = {**hub.settings, **change}
    place, query = hub.open()
    assert place == HUB_PAGE and query["tab"] == "delegatedAccess"


def test_another_resource_has_no_page_of_this_application(hub):
    assert hub.open(TILL)[0] == HUB_PAGE


def test_without_a_public_address_it_is_connection_hubs_page(hub, monkeypatch):
    monkeypatch.setattr(public_base, "_public_base_url", "")
    assert hub.open()[0] == HUB_PAGE


@pytest.mark.parametrize("card, place", [
    (held(DESK), HOST + PAGE), (held(DESK, TILL), HUB_PAGE), (held(TILL), HUB_PAGE),
    (held(DESK, account_scope={"mail": ["one"]}), HUB_PAGE)])
def test_a_card_with_more_than_this_resource_goes_to_the_full_page(hub, card, place):
    hub.card = card
    assert hub.open()[0] == place


def test_a_card_that_grew_meanwhile_is_not_shown_as_less(hub):
    hub.card = held(DESK)
    _, query = hub.open()
    hub.card = held(DESK, TILL)
    shown = hub.show(query["oauth_consent"])
    assert shown.status_code == 409 and shown.json()["error"] == "oauth_consent_needs_the_full_page"


@pytest.mark.parametrize("more", [
    {"resource_grants": {DESK: ["records:read"], TILL: ["records:read"]}},
    {"resource_operations": {DESK: ["records_export"], TILL: ["records_export"]}},
    {"invocation_policies": {TILL: {"records_export": "always"}}},
    {"named_service_operations": {"mail": ["send"]}}, {"account_scope": {"mail": ["one"]}}, {"properties": {"x": 1}},
    {"properties": {}}])
def test_a_yes_for_more_is_refused_and_the_request_stays_open(hub, more):
    _, query = hub.open()
    refused = hub.yes(query["oauth_consent"], **more)
    assert refused.status_code == 409 and refused.json()["error"] == "oauth_consent_needs_the_full_page", refused.text
    assert not hub.saved
    assert hub.yes(query["oauth_consent"]).status_code == 200


def test_choose_more_opens_the_same_request_on_connection_hubs_page(hub):
    _, query = hub.open()
    moved = hub.answer(query["oauth_consent"], "choose_more")
    assert moved.status_code == 200, moved.text
    address = up.urlsplit(moved.json()["redirect_url"])
    after = dict(up.parse_qsl(address.query))
    assert moved.json()["redirect_url"].startswith(HUB_PAGE + "?") and after["tab"] == "delegatedAccess"
    assert after["oauth_consent"] != query["oauth_consent"]
    assert hub.show(query["oauth_consent"]).status_code >= 400, "the page of the application can't answer it any more"
    both = {"resource_grants": {DESK: ["records:read"], TILL: ["records:read"]},
            "resource_operations": {DESK: ["records_export"], TILL: ["records_export"]},
            "invocation_policies": {name: {"records_export": "always"} for name in (DESK, TILL)}}
    done = hub.yes(after["oauth_consent"], **both)
    assert done.status_code == 200 and len(hub.saved) == 1, done.text


def test_only_this_person_can_move_it_and_only_from_such_a_page(hub):
    _, query = hub.open()
    other = hub.client.post("/oauth/authorize/consent/decision", headers={"Authorization": "Bearer user-tok"},
                            json={"draft_id": query["oauth_consent"], "decision": "choose_more"})
    assert other.status_code == 403 and hub.show(query["oauth_consent"]).status_code == 200
    _, own = hub.open(TILL)
    assert hub.answer(own["oauth_consent"], "choose_more").status_code == 400


def test_a_waiting_device_opens_there_too_and_a_dialog_stays_one(device_client, monkeypatch):  # noqa: F811
    device, _store = device_client
    app = device.app
    settings = {**app.state.oauth_delegated_config, "approval_pages": [{"resource": RESOURCE, "page": PAGE}],
                "consent_ui": {"mode": "connection_hub"},
                "resources": [{"resource": RESOURCE, "label": "Records", "grants": ["records:read"],
                               "tools": {"records_export": {"label": "Export", "grants": ["records:read"]}}}]}
    publish_delegated_config(app, settings)

    @app.middleware("http")
    async def as_the_host_does(request, call_next):
        request.state.oauth_delegated_config = settings
        return await call_next(request)

    monkeypatch.setattr(public_base, "_public_base_url", HOST)
    link = _start(device).json()["verification_uri_complete"]
    for address, expected in ((link + "&surface=card", {"oauth_consent", "surface"}), (link, {"oauth_consent"})):
        opened = device.get(address, headers=ADMIN, follow_redirects=False)
        assert opened.status_code == 302, opened.text
        place = up.urlsplit(opened.headers["location"])
        assert f"{place.scheme}://{place.netloc}{place.path}" == HOST + PAGE
        assert set(dict(up.parse_qsl(place.query))) == expected
        assert opened.headers["cache-control"] == "no-store" and opened.headers["referrer-policy"] == "no-referrer"
