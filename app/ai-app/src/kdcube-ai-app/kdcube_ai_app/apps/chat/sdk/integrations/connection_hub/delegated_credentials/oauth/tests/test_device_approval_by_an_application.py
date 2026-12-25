# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""An application approves a waiting device for a person: a shop puts its scanners into use."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
from types import SimpleNamespace

import pytest
from fastapi.responses import JSONResponse

from connection_hub.delegated_credentials.oauth.clients import PublicClient
from connection_hub.delegated_credentials.oauth.config import oauth_delegated_config_from_connections
from connection_hub.delegated_credentials.oauth.device import DeviceUserCodeResult
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth import device_approvals
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.http import routes

SHOP, DESK = "orders@1-0", "orders:desk"
CODE, OTHER_CODE = "BCDF-GHJK", "LMNP-QRST"
HOLDER = hashlib.sha256(b"ana@example.test").hexdigest()
ENTRY = {
    "application": SHOP, "resource": DESK, "profile": "scanner",
    "match": {
        "station": {"field": "station_id"},
        "serial": {"field": "device.serial"},
        "holder": {"field": "account.email", "compare": "sha256"},
        "kind": {"field": "device.kind", "equals": "scanner"},
    },
}
FACTS = {"station": "north-3", "serial": "8841", "holder": HOLDER}
WITHIN = {"resource_operations": {DESK: ["orders.list", "orders.scan"]}, "resource_grants": {DESK: ["orders:read"]},
          "named_service_operations": {}}
APPROVED = {"actor_principal": "service:orders", "grant_version": "yes-1"}


def _device(**changes):
    said = {"kdcube_app_id": SHOP, "station_id": "north-3", "device": {"serial": "8841", "kind": "scanner"},
            "account": {"email": " Ana@Example.test "}}
    said.update(changes)
    return said


def _catalog():
    return oauth_delegated_config_from_connections({"delegated_credentials": {"oauth": {
        "enabled": True,
        "capabilities": [{"grant": "orders:read", "label": "Read"}, {"grant": "orders:write", "label": "Write"}],
        "resources": [
            {"resource": DESK, "label": "Desk", "grants": ["orders:read", "orders:write"],
             "tools": {"orders.list": {"grants": ["orders:read"]}, "orders.scan": {"grants": ["orders:read"]},
                       "orders.cancel": {"grants": ["orders:write"]}},
             "authorization_profiles": {
                 "scanner": {"scope": "orders:profile:scanner", "label": "Scanner", "operations": ["orders.list", "orders.scan"]},
                 "manager": {"scope": "orders:profile:manager", "label": "Manager", "operations": ["*"]}}},
            {"resource": "orders:till", "label": "Till", "grants": ["orders:read"],
             "tools": {"till.open": {"grants": ["orders:read"]}},
             "authorization_profiles": {"scanner": {"scope": "orders:profile:till", "label": "T", "operations": ["till.open"]}}},
        ],
    }}})


class Shop:
    """The host around the two calls. Everything a case changes is a field here."""

    def __init__(self, monkeypatch):
        self.settings = {"device_approvals": [copy.deepcopy(ENTRY)]}
        self.version, self.config = "catalog-7", _catalog()
        self.waiting = {CODE: {"said": _device()}, OTHER_CODE: {"said": _device(station_id="south-1")}}
        self.receipts, self.decisions, self.reads = {}, [], []
        self.inventory = ["orders:read", "orders:write"]

        async def version(_request):
            return self.version

        async def config(_request, *, owner_subject=""):
            return self.config

        async def receipt(key):
            return self.receipts.get(key)

        async def read(code, *, attempt_key):
            self.reads.append(attempt_key)
            await asyncio.sleep(0)
            waits = self.waiting.get(code)
            if not isinstance(waits, dict):
                return DeviceUserCodeResult(status=waits or "missing")
            request = {"client_id": code, "context": {"authorize_params": {}, **waits.get("context", {})}, **waits.get("binding", {})}
            return DeviceUserCodeResult(status="found", device_digest="d" * 64, user_digest="u" * 64, request=request)

        async def parse(_request, *, subject, context):
            waits = self.waiting[context["client_id"]]
            client = PublicClient(client_id=context["client_id"], redirect_uris=("http://127.0.0.1/callback",),
                                  client_metadata=waits["said"])
            return SimpleNamespace(client=client, scopes=waits.get("scopes", ["orders:profile:scanner"]),
                                   resource=waits.get("resource", DESK)), self.config, None

        async def draft(subject, *, context):
            return context["device_authorization"]["user_code"]

        async def decide(_request, owner, payload, *, device_receipt):
            await asyncio.sleep(0)
            if self.waiting.pop(payload["draft_id"], None) is None:
                return JSONResponse(status_code=409, content={"error": "oauth_device_decision_unavailable"})
            self.decisions.append(payload)
            self.receipts[device_receipt[0]] = device_receipt[1]
            return JSONResponse({"ok": True})

        async def inventory(_owner, _grants, *, cfg, resource):
            return SimpleNamespace(grant_names=lambda: self.inventory)

        monkeypatch.setattr(routes, "get_device_grant_store", lambda _: SimpleNamespace(
            approval_receipt=receipt, read_user_code=read))
        monkeypatch.setattr(routes, "get_grant_store", lambda _: SimpleNamespace(create_consent_draft=draft))
        for name, stand_in in (("_active_catalog_version_for_consent", version), ("_consent_config", config),
                               ("_request_from_consent_draft", parse), ("_apply_consent_decision", decide),
                               ("_platform_grant_inventory", inventory)):
            monkeypatch.setattr(routes, name, stand_in)

    @property
    def request(self):
        return SimpleNamespace(state=SimpleNamespace(oauth_delegated_config=self.settings))

    async def prepare(self, **changes):
        return await routes.prepare_device_approval(
            self.request, **{"owner": {"user_id": "ana"}, "application": SHOP, "resource": DESK, **changes})

    async def approve(self, **changes):
        call = {"owner": {"user_id": "ana"}, "application": SHOP, "resource": DESK, "profile": "scanner", "facts": FACTS,
                "limited_to": {}, "receipt_facts": ("shift-2027-03", "row-17"), "user_code": CODE,
                "catalog_version": "catalog-7", "within": WITHIN, **APPROVED, **changes}
        answer = await routes.approve_device_for_person(self.request, **call)
        return answer.status_code, json.loads(bytes(answer.body))

    async def refused(self, **changes):
        status, body = await self.approve(**changes)
        assert self.decisions == []
        return status, body["error"]


@pytest.fixture
def shop(monkeypatch):
    return Shop(monkeypatch)


@pytest.mark.asyncio
async def test_a_person_is_asked_for_the_declared_profile_and_nothing_else(shop):
    assert await shop.prepare() == {
        "ok": True, "catalog_version": "catalog-7", "profile": "scanner", "permissions": ["orders:read"],
        "match": {"station": {"field": "station_id"}, "serial": {"field": "device.serial"},
                  "holder": {"field": "account.email", "compare": "sha256"}},
    }
    shop.inventory = []
    assert (await shop.prepare())["error"] == "delegated_access_grants_not_delegable"
    shop.settings["device_approvals"][0]["profile"] = "gone"
    assert (await shop.prepare())["error"] == "device_approval_profile_unavailable"
    shop.settings = {}
    refused = await shop.prepare()
    assert (refused["ok"], refused["status"], refused["error"]) == (False, 403, "device_approval_not_declared")
    assert refused["setting"] == {
        "app": "connection-hub@1-0", "path": "connections.delegated_credentials.oauth.device_approvals"}
    shop.version = ""
    assert (await shop.prepare())["status"] == 503


@pytest.mark.asyncio
async def test_a_device_gets_the_profile_within_the_persons_limit_and_once(shop):
    first = await shop.approve(within={**WITHIN, "resource_operations": {DESK: ["orders.scan", "orders.cancel"]}})
    assert first == (200, {"ok": True, "state": "approved", "replayed": False, "approval": APPROVED})
    [decision] = shop.decisions
    assert decision["resource_operations"] == {DESK: ["orders.scan"]} and decision["resource_grants"] == {DESK: ["orders:read"]}
    assert decision["invocation_policies"] == {DESK: {"orders.scan": "always"}} and decision["expected_card_revision"] == 0
    assert shop.reads == ["device-approval:orders@1-0:ana"]
    # The entry and the permission's catalogue are gone: the same decision is answered again, and approves nothing.
    shop.settings, shop.version = {}, "catalog-8"
    status, again = await shop.approve(actor_principal="other", grant_version="yes-2")
    assert (status, again["replayed"], again["approval"]) == (200, True, APPROVED)
    assert len(shop.decisions) == 1 and shop.waiting.keys() == {OTHER_CODE}


@pytest.mark.asyncio
async def test_the_same_call_twice_at_once_gives_one_access(shop):
    answers = await asyncio.gather(shop.approve(), shop.approve())
    assert [status for status, _ in answers] == [200, 200] and len(shop.decisions) == 1
    assert sorted(body["replayed"] for _, body in answers) == [False, True]


@pytest.mark.asyncio
async def test_an_application_gets_only_what_its_own_entry_names(shop):
    declared = (403, "device_approval_not_declared")
    assert await shop.refused(application="stock@1-0") == declared            # another application's entry
    assert await shop.refused(resource="orders:till") == declared              # its own resource, no entry
    assert await shop.refused(resource="orders:unknown") == declared
    assert await shop.refused(profile="manager") == (409, "device_approval_profile_changed")
    # the permission names the wider profile and so do the settings, but the device asked for the declared one of before
    shop.settings["device_approvals"][0]["profile"] = "manager"
    assert await shop.refused() == (409, "device_approval_profile_changed")
    assert await shop.refused(profile="manager") == (403, "device_approval_device_mismatch")
    shop.settings["device_approvals"][0]["profile"] = "gone"
    assert await shop.refused(profile="gone") == (409, "device_approval_profile_unavailable")
    shop.settings["device_approvals"] = [copy.deepcopy(ENTRY), copy.deepcopy(ENTRY)]
    assert await shop.refused() == declared


@pytest.mark.parametrize("broken", [
    {"match": {}}, {"match": {"kind": {"field": "device.kind", "equals": "scanner"}}}, {"match": {"station": "station_id"}},
    {"match": {"station": {"field": ""}}}, {"match": {"station": {"field": "station_id", "compare": "md5"}}},
    {"match": {"station": {"field": "station_id", "equals": ""}}}, {"match": {"station": {"field": "station_id", "any": True}}},
    {"profile": ""}, {"profile": None}, {"note": "unknown key"},
])
@pytest.mark.asyncio
async def test_an_entry_that_cannot_be_read_refuses(shop, broken):
    shop.settings["device_approvals"][0].update(broken)
    assert await shop.refused() == (403, "device_approval_not_declared")


@pytest.mark.asyncio
async def test_the_catalogue_the_code_and_a_new_access(shop):
    assert await shop.refused(catalog_version="catalog-6") == (409, "consent_catalog_changed")
    assert await shop.refused(user_code="WXYZ-WXYZ") == (409, "oauth_device_decision_unavailable")
    shop.waiting["SLOW"] = "rate_limited"
    assert await shop.refused(user_code="SLOW") == (429, "oauth_device_approval_rate_limited")
    for key in ("requested_access_id", "expected_card_revision"):
        shop.waiting[CODE]["binding"] = {key: "7"}
        assert await shop.refused() == (409, "device_approval_new_access_required")
    shop.waiting[CODE] = {"said": _device(), "context": {"continuity_proven_access_id": "card-1"}}
    assert await shop.refused() == (409, "device_approval_new_access_required")
    shop.waiting[CODE]["context"] = {"succession": {"follows": "card-1"}}
    assert await shop.refused() == (409, "card_succession_mismatch")


@pytest.mark.parametrize("facts", [
    {}, None, {key: FACTS[key] for key in ("station", "serial")}, {**FACTS, "colour": "red"}, {**FACTS, "serial": ""},
    {**FACTS, "kind": "scanner"}, {**FACTS, "serial": 8841},
])
@pytest.mark.asyncio
async def test_the_facts_are_exactly_those_the_entry_asks_for(shop, facts):
    assert await shop.refused(facts=facts) == (400, "device_approval_facts_invalid")


@pytest.mark.parametrize("waits", [
    {"said": _device(station_id="south-1")}, {"said": _device(station_id=None)}, {"said": _device(device="8841")},
    {"said": _device(device={"serial": "8841", "kind": "till"})}, {"said": _device(account={"email": "bo@example.test"})},
    {"said": _device(kdcube_app_id="stock@1-0")}, {"said": _device(), "scopes": ["orders:profile:scanner", "orders:read"]},
    {"said": _device(), "scopes": ["orders:profile:manager"]}, {"said": _device(), "resource": "orders:till"},
])
@pytest.mark.asyncio
async def test_a_device_that_says_something_else_is_refused_without_a_word_on_what(shop, waits):
    shop.waiting[CODE] = waits
    assert await shop.approve() == (403, {"error": "device_approval_device_mismatch"})
    assert shop.decisions == []


@pytest.mark.asyncio
async def test_one_devices_facts_do_not_approve_another_ones_code(shop):
    assert await shop.refused(user_code=OTHER_CODE) == (403, "device_approval_device_mismatch")


@pytest.mark.asyncio
async def test_a_yes_for_one_station_stays_for_that_station_when_the_settings_name_it_no_more(shop):
    del shop.settings["device_approvals"][0]["match"]["station"]
    facts = {key: FACTS[key] for key in ("serial", "holder")}
    north = {"station": {"field": "station_id", "value": "north-3"}}
    mismatch = (403, "device_approval_device_mismatch")
    assert await shop.refused(facts=facts, user_code=OTHER_CODE, limited_to=north) == mismatch
    for unreadable in (None, [], {"station": "north-3"}, {"station": {"field": "station_id"}},
                       {"station": {"field": "station_id", "compare": "md5", "value": "north-3"}}):
        assert await shop.refused(facts=facts, limited_to=unreadable) == mismatch
    assert (await shop.approve(facts=facts, limited_to=north))[0] == 200


@pytest.mark.parametrize("within", [
    None, {}, "all", {**WITHIN, "resource_operations": {DESK: []}}, {**WITHIN, "resource_grants": {DESK: ["orders:write"]}},
    {**WITHIN, "resource_operations": {DESK: ["orders.cancel"]}},
])
@pytest.mark.asyncio
async def test_a_limit_that_cannot_be_read_or_leaves_nothing_refuses(shop, within):
    assert await shop.refused(within=within) == (409, "device_approval_nothing_within_limit")


@pytest.mark.parametrize("changes", [
    {"owner": {}}, {"catalog_version": ""}, {"user_code": ""}, {"actor_principal": ""},
])
@pytest.mark.asyncio
async def test_a_call_without_a_permission_behind_it_refuses(shop, changes):
    assert (await shop.refused(**changes)) == (403, "device_approval_required")


@pytest.mark.asyncio
async def test_a_reference_is_needed(shop):
    for reference in ((), None, "row-17", ("",), (17,)):
        assert await shop.refused(receipt_facts=reference) == (400, "device_approval_facts_invalid")


@pytest.mark.asyncio
async def test_a_succession_can_give_less_and_never_more(shop):
    given = []

    class Follows:
        names = {"follows": "card-1"}
        answer: object = None

        async def select(self, selection, **about):
            assert about["client"].client_id == CODE and len(about["receipt"]) == 64
            assert selection["resource_operations"] == {DESK: ["orders.list", "orders.scan"]}
            return self.answer

        async def given(self, receipt):
            given.append(receipt)

    follows = Follows()
    assert await shop.refused(succession=follows) == (409, "card_succession_mismatch")
    shop.waiting[CODE]["context"] = {"succession": {"follows": "card-1"}}
    follows.answer = JSONResponse(status_code=409, content={"error": "already_followed"})
    assert await shop.refused(succession=follows) == (409, "already_followed")
    follows.answer = {**WITHIN, "resource_operations": {DESK: ["orders.cancel"]}}
    assert await shop.refused(succession=follows) == (409, "device_approval_nothing_within_limit")
    follows.answer = {"resource_operations": {DESK: ["orders.scan", "orders.cancel"]},
                      "resource_grants": {DESK: ["orders:read", "orders:write"]}, "named_service_operations": {}}
    assert (await shop.approve(succession=follows))[0] == 200
    assert shop.decisions[0]["resource_operations"] == {DESK: ["orders.scan"]} and len(given) == 1


def test_two_decisions_never_share_a_receipt():
    call = {"application": SHOP, "person": "ana", "resource": DESK, "profile": "scanner", "receipt_facts": ["a", "b"],
            "facts": FACTS, "user_code": CODE, "succession": None}
    others = [{}, {"application": "x"}, {"person": "x"}, {"resource": "x"}, {"profile": "manager"}, {"receipt_facts": ["ab"]},
              {"receipt_facts": ["a", "b", ""]}, {"facts": {**FACTS, "serial": "8842"}}, {"user_code": OTHER_CODE},
              {"succession": {"follows": "card-1"}}]
    assert len({device_approvals.approval_receipt_key(**{**call, **one}) for one in others}) == len(others)
    assert device_approvals.approval_receipt_key(**{**call, "facts": dict(reversed(FACTS.items()))}) == \
        device_approvals.approval_receipt_key(**call)
