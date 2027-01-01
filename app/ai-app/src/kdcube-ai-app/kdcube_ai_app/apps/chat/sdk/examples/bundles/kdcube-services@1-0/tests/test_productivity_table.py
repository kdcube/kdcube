# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The tools of the productivity surface that come straight from the tables of the named services."""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from connection_hub.mcp_tool_access import read_tool_access
from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import load_dynamic_module_for_path
from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers.types import NamedServiceResponse

SURFACE = Path(__file__).resolve().parents[1] / "surfaces" / "mcp" / "productivity.py"

ACCOUNT = "acct-1"
FILE = {"staged_ref": "staged-1", "filename": "opening-hours.pdf", "size": 3, "sha256": "0" * 64}


def _parts():
    _name, module = load_dynamic_module_for_path(SURFACE)
    return module, sys.modules[module.table_tools.__module__]


def _invented(monkeypatch, table, module, service, action, row, by_hand=None):
    """One more action in a table, and the surface as if it had always stood there."""
    schema, accounts = table.TABLES[service]
    monkeypatch.setitem(table.TABLES, service, ({**schema, "actions": {**schema["actions"], action: row}}, accounts))
    hand = [name for name, config in module.PRODUCTIVITY_TOOLS.items() if "from_table" not in config]
    labels = {one[0]: one for one in (
        module.SLACK_SERVICE, module.MAIL_SERVICE, module.SHEETS_SERVICE, module.DOCS_SERVICE, module.LINKEDIN_SERVICE)}
    tools = table.table_tools(hand if by_hand is None else [*hand, *by_hand], labels)
    monkeypatch.setattr(module, "TABLE_TOOLS", tools)
    for name, config in tools.items():
        monkeypatch.setitem(module.PRODUCTIVITY_TOOLS, name, config)
    monkeypatch.setattr(module, "READ_ONLY_TOOLS", module.READ_ONLY_TOOLS | table.table_reads(tools))
    return tools


def _app(module, monkeypatch, *, denial=None, files=None, service=None):
    asked, done = [], []

    async def enforce(_request, **given):
        asked.append((given["tool_name"], given["account_id"]))
        return denial

    async def call(*given):
        done.append(given)
        return NamedServiceResponse.ok_response(extra={"done": True})

    async def no_mailbox():
        return []

    monkeypatch.setattr(module, "enforce_tool_requirements", enforce)
    monkeypatch.setattr(module, "deployment_mail_providers", no_mailbox)
    app = module.build_productivity_mcp_app(
        name="t", config_factory=dict, tenant_factory=lambda: "t", project_factory=lambda: "p", call_service=service or call, mail_files=files)
    return app, asked, done


async def _run(app, name, given):
    answer = await app.call_tool(name, given)
    content = answer[0] if isinstance(answer, tuple) else getattr(answer, "content", answer)
    return json.loads(content[0].text)


PIN = {"kind": "changes", "description": "Pins a message in a channel.", "object_ref": "slack:<account_id>:message:<channel_id>:<timestamp>",
       "payload": ["note"]}


def test_every_action_of_the_tables_has_its_tool_or_a_reason():
    module, table = _parts()
    for service, (schema, _accounts) in table.TABLES.items():
        for action, row in schema["actions"].items():
            told = table.tool_name(service, action) in module.PRODUCTIVITY_TOOLS
            assert told != ((service, action) in table.LEFT_OUT), (
                service, action, table.SENDS_BY_HAND.get(service) if row.get("kind") == "sends" else "neither a tool nor a reason")
            assert row.get("kind") in table.KINDS, (service, action)
    known = {(service, action) for service, (schema, _accounts) in table.TABLES.items() for action in schema["actions"]}
    assert {*table.LEFT_OUT, *table.WRITTEN_BY_HAND} <= known
    assert all(reason.strip() for reason in table.LEFT_OUT.values())


@pytest.mark.asyncio
async def test_a_tool_written_by_hand_does_what_the_table_says(monkeypatch):
    module, table = _parts()
    app, _asked, _done = _app(module, monkeypatch)
    hints = {tool.name: tool.annotations for tool in await app.list_tools()}
    assert set(hints) == set(module.PRODUCTIVITY_TOOLS)
    for service, (schema, _accounts) in table.TABLES.items():
        for action, row in schema["actions"].items():
            name = table.tool_name(service, action)
            if name not in hints:
                continue
            says = module.PRODUCTIVITY_TOOLS[name].get("says", {})
            assert (row["kind"] == "reads") is (hints[name].read_only_hint is True), name
            assert (row["kind"] == "deletes") is (hints[name].destructive_hint is True), name
            assert row["kind"] != "sends" or says.get("sends") or says.get("publishes"), name


@pytest.mark.asyncio
async def test_a_new_action_in_a_table_appears_by_itself_and_runs_at_its_service(monkeypatch):
    module, table = _parts()
    _invented(monkeypatch, table, module, "slack", "pin_message", PIN)
    app, asked, done = _app(module, monkeypatch)
    tool = next(one for one in await app.list_tools() if one.name == "productivity_slack_pin_message")
    schema = tool.input_schema if hasattr(tool, "input_schema") else tool.inputSchema
    assert tool.description == PIN["description"]
    assert set(schema["properties"]) == {"object_ref", "note", "account_id"} and schema["required"] == ["object_ref"]
    ref = f"slack:{ACCOUNT}:message:C1:17.5"
    answer = await _run(app, tool.name, {"object_ref": ref, "note": "Open on Sunday"})
    assert answer == {"ok": True, "error": None, "ret": answer["ret"]} and answer["ret"]["extra"] == {"done": True}
    assert asked == [(tool.name, ACCOUNT)]
    assert done == [("slack", "pin_message", ref, {"note": "Open on Sunday", "account_id": ACCOUNT})]


def test_a_tool_written_by_hand_stands_in_place_of_the_one_from_the_table(monkeypatch):
    module, table = _parts()
    name = "productivity_slack_pin_message"
    assert name in _invented(monkeypatch, table, module, "slack", "pin_message", PIN)
    assert name not in _invented(monkeypatch, table, module, "slack", "pin_message", PIN, by_hand=[name])


@pytest.mark.asyncio
@pytest.mark.parametrize("kind, reads, deletes, asks", [
    ("reads", True, False, False), ("changes", False, False, False), ("sends", False, False, True), ("deletes", False, True, False),
    (None, False, True, False), ("harmless", False, True, False), (["reads"], False, True, False)])
async def test_what_an_action_does_decides_who_is_asked_and_an_unsaid_kind_counts_as_deleting(monkeypatch, kind, reads, deletes, asks):
    module, table = _parts()
    row = {name: value for name, value in {**PIN, "object_ref": "none", "kind": kind}.items() if value is not None}
    _invented(monkeypatch, table, module, "linkedin", "pin_message", row)
    app, _asked, _done = _app(module, monkeypatch)
    tool = next(one for one in await app.list_tools() if one.name == "productivity_linkedin_pin_message")
    assert (tool.annotations.read_only_hint is True, tool.annotations.destructive_hint is True) == (reads, deletes)
    said = await module.productivity_tool_meta()
    access = read_tool_access({"_meta": said[tool.name]})
    assert (access.publishes, access.asked_only, access.others_text) == (asks, asks, True)
    assert module.productivity_door_policies()[tool.name]["read_only"] is reads


@pytest.mark.asyncio
@pytest.mark.parametrize("given, code", [
    ({"object_ref": "slack:acct-2:message:C1:17.5", "account_id": ACCOUNT}, "another_account"),
    ({"object_ref": "C1"}, "object_ref_expected"),
    ({"object_ref": "mail:gmail:acct-1:message:9"}, "object_ref_expected"),
    ({"object_ref": "slack:acct-1:message:C1:17.5 slack:acct-2"}, "object_ref_expected")])
async def test_an_address_of_another_account_does_nothing(monkeypatch, given, code):
    module, table = _parts()
    _invented(monkeypatch, table, module, "slack", "pin_message", PIN)
    app, asked, done = _app(module, monkeypatch)
    answer = await _run(app, "productivity_slack_pin_message", given)
    assert (answer["ok"], answer["error"]["code"], asked, done) == (False, code, [], [])


@pytest.mark.asyncio
async def test_a_refusal_ends_the_call_before_the_service(monkeypatch):
    module, table = _parts()
    _invented(monkeypatch, table, module, "slack", "pin_message", PIN)
    app, asked, done = _app(module, monkeypatch, denial={"ok": False, "error": {"code": "connect_required"}, "ret": None})
    answer = await _run(app, "productivity_slack_pin_message", {"object_ref": "slack:acct-1:message:C1:17.5"})
    assert answer["error"]["code"] == "connect_required" and asked and not done


@pytest.mark.asyncio
async def test_a_file_goes_by_upload_whatever_the_table_calls_its_field(monkeypatch):
    module, table = _parts()
    _invented(monkeypatch, table, module, "linkedin", "publish_album", {
        "kind": "sends", "description": "Publishes an album.", "object_ref": "none",
        "payload": {"text": {"type": "string", "required": True, "description": "What stands above it."},
                    "files": {"type": "array", "required": True}, "content_base64": {"type": "string"}}})
    read, dropped = [], []

    async def load(files, *, where):
        read.append((files, where))
        return json.dumps([{"filename": "opening-hours.pdf", "content_base64": "QUJD"}]), None

    async def drop(files):
        dropped.append(files)

    app, _asked, done = _app(module, monkeypatch, files=SimpleNamespace(read=load, drop=drop))
    tool = next(one for one in await app.list_tools() if one.name == "productivity_linkedin_publish_album")
    schema = tool.input_schema if hasattr(tool, "input_schema") else tool.inputSchema
    assert set(schema["properties"]) == {"text", "files", "account_id"} and schema["required"] == ["text"]
    says = module.PRODUCTIVITY_TOOLS[tool.name]["says"]
    assert (says["not_given"], says["shown_files"], says["publishes"]) == (["files"], ["files"], True)
    await _run(app, tool.name, {"text": "Our summer", "files": [FILE], "account_id": ACCOUNT})
    assert done == [("linkedin", "publish_album", "", {
        "text": "Our summer", "files": [{"filename": "opening-hours.pdf", "content_base64": "QUJD"}], "account_id": ACCOUNT})]
    assert read == [([FILE], tool.name)] and dropped == [[FILE]]


def test_a_mail_that_goes_out_names_its_addresses_or_keeps_the_stricter_way(monkeypatch):
    module, table = _parts()
    row = {"kind": "sends", "description": "Sends it on.", "object_ref": "mail:<provider>:<account_id>:message:<message_id>"}
    named = _invented(monkeypatch, table, module, "mail", "pass_on", {**row, "payload": ["to", "cc", "body_html", "attachments"]})
    assert named["productivity_mail_pass_on"]["says"] == {
        "recipients": ["cc", "to"], "sends": True, "asked_only": True, "not_given": ["body_html", "files", "object_ref"],
        "shown_files": ["files"]}
    unnamed = _invented(monkeypatch, table, module, "mail", "pass_on", {**row, "payload": ["note"]})
    assert unnamed["productivity_mail_pass_on"]["stricter_way"] is True


def test_a_mail_action_that_needs_two_rights_is_only_for_the_owner_of_the_mailbox(monkeypatch):
    module, table = _parts()
    schema, accounts = table.TABLES["mail"]
    row = {"kind": "sends", "description": "Sends it on.", "object_ref": "none", "payload": ["to"]}
    for rights, stricter in ((["mail:send"], False), (["mail:read", "mail:send"], True), ([], True)):
        hints = {**schema["grant_hints"], "object.action.pass_on": rights}
        monkeypatch.setitem(table.TABLES, "mail", ({**schema, "grant_hints": hints}, accounts))
        tools = _invented(monkeypatch, table, module, "mail", "pass_on", row)
        assert tools["productivity_mail_pass_on"]["stricter_way"] is stricter, rights


def _rights(module, name):
    """What a tool needs of an account, as (provider, right)."""
    return {(need["provider_id"], claim) for need in module.tool_requirements(name) for claim in need["claims"]}


@pytest.mark.parametrize("service", ["slack", "mail", "sheets", "docs", "linkedin"])
@pytest.mark.parametrize("kind", ["sends", "deletes", None])
def test_a_new_action_takes_no_other_tool_away_from_the_projects(monkeypatch, service, kind):
    """A host gives no writing tool a right with which another one publishes, unless it says that it publishes too."""
    module, table = _parts()
    row = {"description": "Something new.", "object_ref": "none", "payload": [], **({"kind": kind} if kind else {})}
    tools = _invented(monkeypatch, table, module, service, "something_new", row)
    assert (table.tool_name(service, "something_new") in tools) is not (kind == "sends" and service in table.SENDS_BY_HAND)
    says = {name: config.get("says", {}) for name, config in module.PRODUCTIVITY_TOOLS.items()}
    public = set().union(*(_rights(module, name) for name in says if says[name].get("publishes")))
    writes = {name for name in says   # a place for a file has a rule of its own: nothing leaves by it
              if not says[name].get("publishes") and not says[name].get("place_for_files") and name not in module.READ_ONLY_TOOLS}
    assert {name for name in writes if _rights(module, name) & public} <= {table.tool_name(service, "something_new")}


def test_what_sends_at_slack_or_google_needs_a_tool_by_hand():
    _module, table = _parts()
    assert set(table.SENDS_BY_HAND) == {"slack", "sheets", "docs"} and all(table.SENDS_BY_HAND.values())


def _entrypoints_own(name, **names):
    """One method out of the entrypoint's source: the whole entrypoint can't be loaded beside another copy of its services."""
    source = SURFACE.parents[2] / "entrypoint.py"
    method = next(one for one in ast.walk(ast.parse(source.read_text(encoding="utf-8")))
                  if isinstance(one, ast.AsyncFunctionDef) and one.name == name)
    exec(compile(ast.Module(body=[method], type_ignores=[]), str(source), "exec"), names)
    return names[name]


@pytest.mark.asyncio
async def test_a_tool_from_the_table_reaches_the_real_service_of_this_bundle(monkeypatch):
    """The entrypoint's own call, and the service as it runs: only what it would ask Slack for is replaced."""
    from kdcube_ai_app.apps.chat.sdk.integrations.slack import make_slack_named_service_provider
    from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers.client import NamedServiceClient
    from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers.registry import NamedServiceRegistry
    from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers.types import OBJECT_ACTION, NamedServiceRequest

    module, table = _parts()
    registry, looked_for = NamedServiceRegistry(), []
    provider = make_slack_named_service_provider(entrypoint=SimpleNamespace(), bundle_id="services")

    async def info(**given):
        looked_for.append(given)
        return {"ok": True, "error": None, "ret": {"is_ai_search_enabled": True}}

    monkeypatch.setattr(provider._slack, "slack_assistant_search_info", info)
    registry.register(provider)
    call = _entrypoints_own("_call_named_service_action", NamedServiceClient=NamedServiceClient,
                            NamedServiceRequest=NamedServiceRequest, OBJECT_ACTION=OBJECT_ACTION)
    bundle = SimpleNamespace(named_services=lambda: registry)

    # The one action of today's tables that could come from there and is left out on purpose.
    monkeypatch.delitem(table.LEFT_OUT, ("slack", "assistant_search_info"))
    _invented(monkeypatch, table, module, "slack", "pin_message", PIN)
    app, _asked, _done = _app(module, monkeypatch, service=lambda *given: call(bundle, *given))
    answer = await _run(app, "productivity_slack_assistant_search_info", {"account_id": ACCOUNT})
    assert answer["ok"] is True and "is_ai_search_enabled" in json.dumps(answer["ret"])
    assert looked_for == [{"account_id": ACCOUNT}]
    unknown = await _run(app, "productivity_slack_pin_message", {"object_ref": f"slack:{ACCOUNT}:message:C1:17.5"})
    assert unknown["ok"] is False and unknown["error"]["where"] == "productivity_slack_pin_message"
