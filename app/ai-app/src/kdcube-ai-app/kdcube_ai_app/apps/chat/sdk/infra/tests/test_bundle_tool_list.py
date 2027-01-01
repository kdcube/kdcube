# SPDX-License-Identifier: MIT

"""One app asks what another app's MCP endpoint says about its tools."""

from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.sdk.infra import bundle_operations as ops
from kdcube_ai_app.apps.chat.sdk.infra.auth_context import get_current_auth_context
from kdcube_ai_app.apps.chat.sdk.runtime.comm_ctx import get_current_user_identity
from kdcube_ai_app.infra.plugin import bundle_loader, bundle_store
from kdcube_ai_app.infra.plugin.bundle_loader import mcp
from kdcube_ai_app.infra.service_hub import inventory


class _Tool:
    def __init__(self, name, **more):
        self.said = {"name": name, "inputSchema": {"type": "object"}, **more}

    def model_dump(self, **_kwargs):
        return dict(self.said)


class _Server:
    def __init__(self, tools, *, wait=0.0):
        self.tools, self.wait = tools, wait

    async def list_tools(self):
        await asyncio.sleep(self.wait)
        return self.tools


class _App:
    server = _Server([_Tool("find", title="Find", description="Finds a book", annotations={"readOnlyHint": True},
                            _meta={"example/access": {"grants": ["books:read"]}})])
    bundle_props_defaults: dict = {}

    def __init__(self):
        self.seen = []
        self.bundle_props = {}

    def _note(self, request):
        self.seen.append({
            "request": request,
            "identity": get_current_user_identity(),
            "auth": get_current_auth_context(),
            "caller": ops.current_peer_caller_bundle_id(),
            "onward": [ops.get_current_bundle_mcp_caller(), ops.get_current_bundle_operation_caller(),
                       ops.BUNDLE_TOOL_LIST_CALLER_CV.get()],
        })

    async def _invoke_on_apply_props(self):
        self._note("props")

    def said(self):
        """What its method saw, without its hooks."""
        return [one for one in self.seen if one["request"] not in ("made", "props")]

    @mcp(alias="books", route="public", tells_apps_its_tools=True)
    def books(self, request=None, **_kwargs):
        self._note(request)
        return self.server

    @mcp(alias="closed", route="public")
    def closed(self, request=None, **_kwargs):
        self._note(request)
        return self.server


@pytest.fixture
def deployed(monkeypatch):
    app, asked = _App(), []
    state = SimpleNamespace(app=app, asked=asked, props={}, contexts=[])

    async def _spec(_redis, *, tenant, project, bundle_id):
        asked.append((tenant, project, bundle_id))
        if (tenant, project, bundle_id) != ("t", "p", "library@1"):
            return None
        return SimpleNamespace(id=bundle_id, path="/x", module="m", singleton=False)

    async def _props(_redis, **_kwargs):
        return state.props

    async def _instance(_spec_, _config, *, comm_context, **_kwargs):
        state.contexts.append(comm_context)
        app._note("made")   # an app's own hook as it is loaded
        return app, None

    async def _secrets(request, **_kwargs):
        return request

    monkeypatch.setattr(bundle_store, "resolve_bundle_spec_from_store", _spec)
    monkeypatch.setattr(bundle_store, "get_bundle_props", _props)
    monkeypatch.setattr(bundle_loader, "get_workflow_instance_async", _instance)
    monkeypatch.setattr(inventory, "resolve_config_request_secrets", _secrets)
    monkeypatch.setattr(inventory, "create_workflow_config", lambda _request: SimpleNamespace())
    return state


def _ask(alias="books", *, bundle_id="library@1", tenant="t", project="p", **more):
    async def _run():
        caller = ops.make_local_bundle_tool_list_caller(
            tenant=tenant, project=project, caller_bundle_id="desk@1", redis=object(), pg_pool=object())
        with ops.bind_bundle_tool_list_caller(caller):
            return await ops.call_bundle_tool_list(bundle_id=bundle_id, endpoint_alias=alias, **more)
    return asyncio.run(_run())


def _refusal(*args, **kwargs):
    with pytest.raises(ops.BundleToolListUnavailable) as caught:
        _ask(*args, **kwargs)
    assert "find" not in str(caught.value)
    return caught.value.code


def test_the_answer_is_what_the_endpoint_says_and_nothing_else(deployed):
    assert _ask() == ({
        "name": "find", "title": "Find", "description": "Finds a book", "inputSchema": {"type": "object"},
        "annotations": {"readOnlyHint": True},
        "_meta": {"example/access": {"grants": ["books:read"]}},
    },)


def test_an_endpoint_that_does_not_declare_it_is_refused_before_it_runs(deployed):
    assert _refusal("closed") == ops.TOOL_LIST_NOT_OFFERED
    assert deployed.app.said() == []


def test_unknown_and_refused_look_the_same(deployed):
    assert {_refusal("closed"), _refusal("nothing"), _refusal(bundle_id="other@1"), _refusal(route="elsewhere"),
            _refusal(""), _refusal(bundle_id="")} == {ops.TOOL_LIST_NOT_OFFERED}


@pytest.mark.parametrize("props", [{"enabled": {"bundle": False}}, {"enabled": {"mcp": {"books": False}}}])
def test_what_is_switched_off_says_nothing(deployed, props):
    deployed.props = props
    assert _refusal() == ops.TOOL_LIST_NOT_OFFERED
    assert deployed.app.said() == []


def test_nobody_is_passed_on(deployed):
    from kdcube_ai_app.apps.chat.sdk.protocol import (
        ExternalEventActor, ExternalEventPayload, ExternalEventRequest, ExternalEventRouting, ExternalEventUser)
    from kdcube_ai_app.apps.chat.sdk.runtime.comm_ctx import bind_current_request_context

    person = ExternalEventPayload(
        request=ExternalEventRequest(request_id="r"),
        routing=ExternalEventRouting(session_id="session-of-zelda", bundle_id="desk@1"),
        actor=ExternalEventActor(tenant_id="t", project_id="p"),
        user=ExternalEventUser(user_type="registered", user_id="zelda", email="zelda@example.test",
                               roles=["kdcube:role:super-admin"], permissions=["everything"]))

    async def onward(_call):
        raise AssertionError("another app was called in the caller's name")
    with (bind_current_request_context(person, comm=None), ops.bind_bundle_operation_caller(onward),
          ops.bind_bundle_mcp_caller(onward)):
        _ask()
        with pytest.raises(ops.BundleToolListUnavailable):
            _ask("closed")
    # as the app is made, as it gets its settings and in its method; also for one that isn't declared
    assert [one["request"] for one in deployed.app.seen] == ["made", "props", None, "made"]
    for seen in deployed.app.seen:
        assert seen["caller"] == "desk@1" and seen["onward"] == [None, None, None]
        identity = seen["identity"]
        assert (identity["tenant_id"], identity["project_id"], identity["user_type"]) == ("t", "p", "anonymous")
        assert not any(identity[name] for name in ("user_id", "email", "username", "session_id", "roles", "permissions"))
        assert "zelda" not in repr(seen) and "super-admin" not in repr(seen)
    assert "zelda" not in repr(deployed.contexts)


def test_nothing_that_is_bound_for_the_caller_reaches_it_or_changes(deployed):
    from contextvars import ContextVar

    anything = ContextVar("anything", default="nobody")
    seen = []

    class _Curious(_Server):
        async def list_tools(self):
            seen.append(anything.get())
            anything.set("changed there")
            return self.tools

    deployed.app.server = _Curious([_Tool("find")])

    async def _run():
        anything.set("of the caller")
        caller = ops.make_local_bundle_tool_list_caller(
            tenant="t", project="p", caller_bundle_id="desk@1", redis=object(), pg_pool=object())
        with ops.bind_bundle_tool_list_caller(caller):
            await ops.call_bundle_tool_list(bundle_id="library@1", endpoint_alias="books")
        return anything.get()
    assert asyncio.run(_run()) == "of the caller"
    assert seen == ["nobody"]


def test_one_that_is_too_slow_is_stopped(deployed, monkeypatch):
    monkeypatch.setattr(ops, "TOOL_LIST_SECONDS", 0.05)
    ended = []

    class _Slow(_Server):
        async def list_tools(self):
            try:
                await asyncio.sleep(5)
            finally:
                ended.append(True)

    deployed.app.server = _Slow([])
    assert _refusal() == ops.TOOL_LIST_TOO_SLOW and ended == [True]


def test_the_scope_is_the_callers_own_and_cannot_be_named(deployed):
    assert _refusal(tenant="other") == _refusal(project="other") == ops.TOOL_LIST_NOT_OFFERED
    assert {"tenant", "project"}.isdisjoint(inspect.signature(ops.call_bundle_tool_list).parameters)
    assert {"tenant", "project"}.isdisjoint(ops.BundleToolListCall.__dataclass_fields__)


def test_too_late_too_many_too_long_and_unreadable(deployed, monkeypatch):
    monkeypatch.setattr(ops, "TOOL_LIST_SECONDS", 0.05)
    deployed.app.server = _Server([_Tool("find")], wait=5)
    assert _refusal() == ops.TOOL_LIST_TOO_SLOW
    deployed.app.server = _Server([_Tool("find")] * (ops.TOOL_LIST_MOST_TOOLS + 1))
    assert _refusal() == ops.TOOL_LIST_TOO_LARGE
    deployed.app.server = _Server([_Tool("find", description="ä" * (ops.TOOL_LIST_MOST_BYTES // 2 + 1))])
    assert _refusal() == ops.TOOL_LIST_TOO_LARGE
    for server in (_Server(None), _Server([object()]), object(), None):
        deployed.app.server = server
        assert _refusal() == ops.TOOL_LIST_UNREADABLE


def test_nothing_is_kept_between_two_calls(deployed):
    _ask()
    deployed.app.server = _Server([_Tool("lend")])
    assert [tool["name"] for tool in _ask()] == ["lend"]


def test_without_a_running_request_there_is_no_caller():
    with pytest.raises(RuntimeError, match="No request-bound"):
        asyncio.run(ops.call_bundle_tool_list(bundle_id="library@1", endpoint_alias="books"))


def test_no_address_of_the_server_reaches_it():
    from kdcube_ai_app.apps.chat.proc.rest.integrations import integrations

    source = inspect.getsource(integrations)
    # Bound for an app's own code in the two places that run one, and used nowhere else.
    assert source.count("make_local_bundle_tool_list_caller(") == 2
    assert "call_bundle_tool_list" not in source and "invoke_local_bundle_tool_list" not in source
    assert not [route.path for route in integrations.router.routes if "tool_list" in route.path or "tool-list" in route.path]


@pytest.mark.parametrize("value", [1, "yes", None])
def test_only_a_plain_yes_declares_it(value):
    class _Odd:
        @mcp(alias="odd", tells_apps_its_tools=value)
        def odd(self, **_kwargs):
            return None

    assert bundle_loader.resolve_bundle_mcp_endpoint(_Odd(), alias="odd").tells_apps_its_tools is False


def test_no_right_of_the_caller_stays_bound_while_the_other_app_is_asked(deployed):
    from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers.authority_scope import (
        admitted_named_service_claims,
        bind_named_service_claims,
    )

    seen = []

    class Noting(_Server):
        async def list_tools(self):
            seen.append(admitted_named_service_claims())
            return await super().list_tools()

    deployed.app.server = Noting([_Tool("find")])
    with bind_named_service_claims(("zelda:mail",)):
        _ask()
        assert admitted_named_service_claims() == ("zelda:mail",)
    assert seen == [None]
