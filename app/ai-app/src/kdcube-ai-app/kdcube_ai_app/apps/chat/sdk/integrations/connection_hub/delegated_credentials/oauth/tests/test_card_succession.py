# SPDX-License-Identifier: MIT

"""A running agent takes over from another agent of the same person: the Card it gets, and that it gets it once."""

from __future__ import annotations

import asyncio
import hashlib
import json
from types import SimpleNamespace

import pytest

from connection_hub.delegated_credentials.card_succession import HeldCard, SucceedingCard
from connection_hub.delegated_credentials.cards.model import CardAuthority, ControlCardBinding, NamedServiceSelection
from connection_hub.delegated_credentials.oauth.clients import PublicClient
from connection_hub.delegated_credentials.oauth.device import DeviceUserCodeResult
from fastapi.responses import JSONResponse
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.http import routes
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.tests.test_device_authorization import (  # noqa: F401
    ACCESS_ID, CARD_PROOF, RESOURCE, device_client,
)

FORM = {"client_id": "claude", "scope": "records:read", "resource": RESOURCE}
SUCCESSION = {"proof_access_id": ACCESS_ID, "succeeds_access_id": "card-old", "proof_client_id": "claude",
              "proof_refresh_token": CARD_PROOF}


def test_the_request_names_both_cards_and_proves_the_one_the_agent_runs_with(device_client):
    client, device_store = device_client
    live = {ACCESS_ID}

    async def credentials_live(access_id):
        return access_id in live
    client.app.state.oauth_grant_store.card_credentials_live = credentials_live

    def ask(**changes):
        return client.post("/oauth/device_authorization", data={**FORM, **SUCCESSION, **changes})

    for changes in ({"proof_refresh_token": "guessed"}, {"proof_client_id": "another"}, {"proof_access_id": "card-other"}):
        refused = ask(**changes)
        assert (refused.status_code, refused.json()["error"]) == (400, "card_succession_proof_required")
    for changes in ({"succeeds_access_id": ""}, {"proof_refresh_token": ""},
                    {"access_id": ACCESS_ID, "continuity_refresh_token": CARD_PROOF}):
        assert ask(**changes).json()["error"] == "invalid_request"
    live.clear()
    assert ask().json()["error"] == "card_succession_proof_required", "a token of an ended login proves nothing"
    assert device_store.request is None

    live.add(ACCESS_ID)
    assert ask().status_code == 200
    kept = device_store.request
    assert kept["context"]["succession"] == {"proof_access_id": ACCESS_ID, "predecessor_access_id": "card-old"}
    assert not kept["requested_access_id"], "it asks for a new Card, not for one of these"
    assert CARD_PROOF not in json.dumps(kept)


class Claims:
    """The rows of the database (its own test is in the package): one predecessor, one decision."""

    def __init__(self):
        self.rows, self.given_to, self.lapsed, self.succeeding = {}, [], set(), {}

    async def held_by(self, *, predecessor_access_id):
        return self.rows.get(predecessor_access_id, ("", ""))[1]

    async def claim(self, *, predecessor_access_id, proof_access_id, receipt, instead_of="", succeeding=None):
        held = self.rows.get(predecessor_access_id)
        free = held is None or held == (proof_access_id, receipt) or (
            held[1] == instead_of and instead_of in self.lapsed)
        if free:
            self.rows[predecessor_access_id] = (proof_access_id, receipt)
            self.succeeding[receipt] = succeeding
        return free

    async def given(self, *, predecessor_access_id, receipt):
        self.given_to.append(receipt)


@pytest.fixture
def hub(monkeypatch):
    """The decision over two Cards; ``decisions`` is what each new Card was given."""
    names = {"proof_access_id": "card-new", "predecessor_access_id": "card-old"}
    client = PublicClient(client_id="board-client", redirect_uris=("http://127.0.0.1/callback",), client_metadata={
        "kdcube_app_id": "app@1-0", "kdcube_machine_id": "studio", "kdcube_agent_provider": "codex",
        "kdcube_agent_session_id": "native-one", "kdcube_authorization_profile": "worker",
        "kdcube_agent_account": {"email": "worker@example.test"}})

    def card(access_id, project, operations=("records.list", "records.write")):
        authority = CardAuthority(
            access_id=access_id, client_id=access_id, grantor_subject="owner", delegate_subject="agent", source="oauth",
            card_kind="automation", resource_grants={RESOURCE: ("records:read",)}, resource_operations={RESOURCE: operations},
            named_service_operations=NamedServiceSelection.none(),
            client_metadata={"kdcube_machine_id": "studio", "kdcube_agent_session_id": "native-one"},
            control_card=ControlCardBinding(control_id=f"control-{project}", issuer_ref=project, issuer_kind="application"))
        return HeldCard(card=authority, effective=authority)

    state = SimpleNamespace(
        names=names, client=client, receipts={}, decisions=[], claims=Claims(), context={"authorize_params": {}, "succession": dict(names)},
        cards={"card-new": card("card-new", "project-one"), "card-old": card("card-old", "project-two")}, card=card,
        lose_reply=False, identity={"ok": True, "access_id": "card-given", "existing": False})

    async def held_card(*, grantor_subject, access_id):
        assert grantor_subject == "owner"
        return state.cards.get(access_id)

    async def identity(*, grantor_subject, client_id, entry_resource, client_metadata):
        assert (grantor_subject, client_id, entry_resource) == ("owner", "board-client", RESOURCE)
        assert client_metadata == client.snapshot()
        return state.identity

    async def catalog(_request):
        return "catalog-7"

    async def parse(_request, **_):
        return SimpleNamespace(client=client, scopes=["work:profile:worker"], resource=RESOURCE), object(), None

    async def looked_up(_code, *, attempt_key):
        return DeviceUserCodeResult(status="found", device_digest="d" * 64, user_digest="u" * 64,
                                    request={"client_id": "board-client", "context": state.context})

    async def receipt(key):
        return state.receipts.get(key)

    async def draft(_subject, *, context):
        return "draft"

    async def decide(_request, _owner, payload, *, device_receipt):
        state.decisions.append(payload)
        state.receipts[device_receipt[0]] = device_receipt[1]
        if state.lose_reply:
            raise RuntimeError("the connection broke after the Card was given")
        return JSONResponse({"ok": True})

    monkeypatch.setattr(routes, "get_device_grant_store", lambda _: SimpleNamespace(
        approval_receipt=receipt, read_user_code=looked_up))
    monkeypatch.setattr(routes, "get_grant_store", lambda _: SimpleNamespace(create_consent_draft=draft))
    monkeypatch.setattr(routes, "get_automation_access", lambda _: SimpleNamespace(
        held_card=held_card, resolve_oauth_card_identity=identity))
    monkeypatch.setattr(routes, "_active_catalog_version_for_consent", catalog)
    monkeypatch.setattr(routes, "_request_from_consent_draft", parse)
    monkeypatch.setattr(routes, "resolve_declared_resource", lambda _, resource: (resource, True))
    monkeypatch.setattr(routes, "requested_card_selection", lambda *_, **__: {
        "resource_grants": {RESOURCE: ["records:read"]},
        "resource_operations": {RESOURCE: ["records.list", "records.write"]}, "named_service_operations": {}})
    monkeypatch.setattr(routes, "_apply_consent_decision", decide)
    launch = {
        "owner": {"user_id": "owner"}, "board_bundle": "app@1-0", "resource": RESOURCE, "project_ref": "project-two",
        "run_request_id": "run", "machine": "studio", "runtime": "codex", "runtime_session_id": "native-one",
        "user_code": "BCDF-GHJK", "catalog_version": "catalog-7", "actor_principal": "card:asking", "grant_version": "g1",
        "account_fingerprint": hashlib.sha256(b"worker@example.test").hexdigest()}

    def approve(**changes):
        answer = asyncio.run(routes.approve_succeeding_device(
            object(), **{**launch, **names, "claims": state.claims, **changes}))
        return answer.status_code, json.loads(answer.body)
    state.approve, state.launch = approve, launch
    return state


def test_the_record_names_the_new_card_and_what_was_permitted(hub):
    assert hub.approve()[0] == 200
    [given] = hub.claims.succeeding.values()
    assert given == SucceedingCard(
        access_id="card-given", project_ref="project-two", owner_subject="owner", machine="studio", runtime="codex",
        account_fingerprint=hub.launch["account_fingerprint"])


@pytest.mark.parametrize("identity", [
    {"ok": True, "access_id": "card-given", "existing": True}, {"ok": False, "error": "card_identity_collision"}])
def test_only_a_new_card_is_given(hub, identity):
    hub.identity = identity
    assert hub.approve() == (403, {"error": "card_succession_new_card_required"})
    assert hub.claims.rows == {} and hub.decisions == []


def test_the_new_card_holds_what_the_old_one_holds_now(hub):
    hub.cards["card-old"] = hub.card("card-old", "project-two", operations=("records.list", "admin.all"))
    status, answer = hub.approve()
    assert (status, answer["replayed"]) == (200, False)
    [given] = hub.decisions
    assert given["resource_operations"] == {RESOURCE: ["records.list"]} and given["account_scope"] == {}
    assert given["invocation_policies"] == {RESOURCE: {"records.list": "always"}}
    assert given["expected_card_revision"] == 0


def test_a_limit_and_the_old_card_both_hold(hub, monkeypatch):
    """An approval given within a limit stays inside it when the new Card is also held to the predecessor's."""
    tools = tuple(SimpleNamespace(name=name, grants=("records:read",))
                  for name in ("records.list", "records.write", "records.read"))
    config = SimpleNamespace(resource_config=lambda _: SimpleNamespace(tools=tools, grants=("records:read",)))
    client = hub.client

    async def parse(_request, **_):
        return SimpleNamespace(client=client, scopes=["work:profile:worker"], resource=RESOURCE), config, None

    monkeypatch.setattr(routes, "_request_from_consent_draft", parse)
    monkeypatch.setattr(routes, "requested_card_selection", lambda *_, **__: {
        "resource_grants": {RESOURCE: ["records:read"]},
        "resource_operations": {RESOURCE: ["records.list", "records.write", "records.read"]},
        "named_service_operations": {}})
    hub.cards["card-old"] = hub.card("card-old", "project-two", operations=("records.list", "records.write"))

    def within(*operations):
        return {"resource_operations": {RESOURCE: list(operations)}, "resource_grants": {RESOURCE: ["records:read"]},
                "named_service_operations": {}}

    # Outside the limit altogether: refused before the predecessor is taken, so it stays free for the next decision.
    assert hub.approve(within=within("records.other")) == (409, {"error": "board_launch_nothing_within_approval"})
    # Inside the limit, but nothing the predecessor holds.
    assert hub.approve(within=within("records.read")) == (403, {"error": "card_succession_nothing_to_give"})
    assert hub.claims.rows == {} and hub.decisions == []

    # The old Card alone would give list and write, the limit alone list and read.
    assert hub.approve(within=within("records.list", "records.read"))[0] == 200
    [given] = hub.decisions
    assert given["resource_operations"] == {RESOURCE: ["records.list"]}
    assert given["invocation_policies"] == {RESOURCE: {"records.list": "always"}}


@pytest.mark.parametrize("gone", ["card-new", "card-old"])
def test_an_ended_card_gives_nothing(hub, gone):
    del hub.cards[gone]
    assert hub.approve()[0] == 403 and hub.decisions == [] and hub.claims.rows == {}


def test_a_card_of_another_project_is_no_ground_and_an_unreadable_one_neither(hub):
    assert hub.approve(project_ref="project-three") == (403, {"error": "card_succession_predecessor_refused"})
    hub.cards = None
    assert hub.approve() == (503, {"error": "card_succession_unavailable"})
    assert hub.decisions == []


def test_neither_card_can_be_swapped_on_the_way(hub):
    hub.cards["card-wider"] = hub.card("card-wider", "project-two")
    assert hub.approve(predecessor_access_id="card-wider") == (409, {"error": "card_succession_mismatch"})
    assert hub.approve(proof_access_id="card-wider") == (409, {"error": "card_succession_mismatch"})
    # An ordinary start doesn't take such a request, and an ordinary request isn't a succession.
    ordinary = asyncio.run(routes.approve_board_launch_device(object(), **hub.launch))
    assert (ordinary.status_code, json.loads(ordinary.body)) == (409, {"error": "card_succession_mismatch"})
    del hub.context["succession"]
    assert hub.approve() == (409, {"error": "card_succession_mismatch"})
    assert hub.decisions == []


def test_one_old_card_gives_one_new_card(hub):
    assert hub.approve()[1]["replayed"] is False
    assert hub.approve()[1]["replayed"] is True, "the same request again gets the same answer"
    assert hub.approve(user_code="KLMN-PQRS") == (409, {"error": "card_succession_already_used"})
    assert len(hub.decisions) == 1 and len(set(hub.claims.given_to)) == 1


def test_a_card_whose_reply_was_lost_still_counts(hub):
    hub.lose_reply = True
    with pytest.raises(RuntimeError):
        hub.approve()
    hub.lose_reply, hub.claims.lapsed = False, {receipt for _, receipt in hub.claims.rows.values()}
    [(_, first)] = hub.claims.rows.values()
    assert hub.approve(user_code="KLMN-PQRS") == (409, {"error": "card_succession_already_used"})
    assert hub.claims.given_to == [first], "written down when it is found: the approval's own record ends after a while"
    assert hub.approve()[1]["replayed"] is True and len(hub.decisions) == 1


def test_a_request_that_ran_out_without_a_card_leaves_room_for_the_next(hub):
    async def fails(*_, **__):
        return JSONResponse(status_code=410, content={"error": "oauth_device_decision_unavailable"})
    decide, routes._apply_consent_decision = routes._apply_consent_decision, fails
    try:
        assert hub.approve()[0] == 410
    finally:
        routes._apply_consent_decision = decide
    assert hub.approve(user_code="KLMN-PQRS")[0] == 409, "the first request may still be decided"
    hub.claims.lapsed = {receipt for _, receipt in hub.claims.rows.values()}
    assert hub.approve(user_code="KLMN-PQRS")[1]["replayed"] is False
