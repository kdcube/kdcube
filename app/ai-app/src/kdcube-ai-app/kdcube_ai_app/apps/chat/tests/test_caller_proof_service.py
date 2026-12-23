"""An operation that proves its caller by the calling application's own signature (``caller_proof="service"``).

A call between two apps to such an operation is made as the calling app: the Card of the surrounding request is not
checked again (that Card may be the one a change has reserved), and the handler sees nobody's identity. Everything
else is unchanged: direct requests, other operations, and the calls the handler makes in turn.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.datastructures import Headers, QueryParams
from starlette.responses import JSONResponse

from kdcube_ai_app.apps.chat.proc.rest.integrations import integrations
from kdcube_ai_app.apps.chat.sdk.infra import bundle_operations as operations
from kdcube_ai_app.apps.chat.sdk.infra.auth_context import AuthContext, bind_auth_context, get_current_auth_context
from kdcube_ai_app.apps.chat.sdk.infra.bundle_operations import (
    BundleOperationCall,
    call_bundle_operation,
    current_peer_caller_bundle_id,
)
from kdcube_ai_app.apps.chat.sdk.protocol import (
    ExternalEventActor,
    ExternalEventPayload,
    ExternalEventRequest,
    ExternalEventRouting,
    ExternalEventUser,
)
from kdcube_ai_app.apps.chat.sdk.runtime.comm_ctx import get_current_request_context
from kdcube_ai_app.auth.sessions import RequestContext, UserSession
from kdcube_ai_app.infra.plugin import bundle_loader
from kdcube_ai_app.infra.plugin.bundle_loader import API_METHOD_ATTR, api, discover_bundle_interface_manifest

HUB = "connection-hub@1-0"
BOARD = "problem-board@1-0"
PERSON = {"authority_id": "delegated_client", "grantor_user_id": "person-1"}
SECRETS = ("person-1", "person", "person@example.org", "fp-1", "session-1", "role:member", "chat.use",
           "delegated_client", "agent-token", "socket-1")
PROPS: dict = {}
SEEN: dict = {}
CHECKED: list[str] = []


class _App:
    def __init__(self, comm_context=None):
        self.instance_context = comm_context

    def _record(self, name, request, kwargs):
        SEEN[name] = SimpleNamespace(
            request=request, kwargs=kwargs, instance=self.instance_context, bound=get_current_request_context(),
            auth=get_current_auth_context(), caller=current_peer_caller_bundle_id(),
        )

    @api(alias="signed", route="public", caller_proof="service")
    async def signed(self, request=None, **kwargs):
        self._record("signed", request, kwargs)
        if kwargs.get("data") == "bad-signature":
            return {"ok": False, "status": 403}
        return {"ok": True}

    @api(alias="signed_get", method="GET", route="public", caller_proof="service")
    async def signed_get(self, request=None, **kwargs):
        self._record("signed_get", request, kwargs)
        return {"ok": True}

    @api(alias="signed_hub_only", route="public", caller_proof="service", peer_callers=(HUB,))
    async def signed_hub_only(self, request=None, **kwargs):
        self._record("signed_hub_only", request, kwargs)
        return {"ok": True}

    @api(alias="ordinary", route="public")
    async def ordinary(self, request=None, **kwargs):
        self._record("ordinary", request, kwargs)
        return {"ok": True}

    @api(alias="signed_then", route="public", caller_proof="service")
    async def signed_then(self, target="", spawn=False, request=None, **kwargs):
        self._record("signed_then", request, kwargs)
        call = call_bundle_operation(bundle_id=HUB, operation=target, route="public")
        return {"answer": await (asyncio.create_task(call) if spawn else call)}

    @api(alias="change", route="operations")
    async def change(self, target="", spawn=False, request=None, **kwargs):
        """The board's change: inside the agent's request it calls the other app, directly or from a task."""
        self._record("change", request, kwargs)
        call = call_bundle_operation(bundle_id=HUB, operation=target, route="public")
        return {"answer": await (asyncio.create_task(call) if spawn else call)}


def _session():
    return UserSession(
        session_id="session-1", user_type="registered", user_id="person-1", username="person",
        email="person@example.org", fingerprint="fp-1", roles=["kdcube:role:member"], permissions=["chat.use"],
        identity_authority=dict(PERSON), request_context=RequestContext(client_ip="", user_agent=""),
    )


def _request():
    return SimpleNamespace(
        method="POST", headers=Headers({"Authorization": "Bearer agent-token", "KDC-Stream-ID": "socket-1"}),
        cookies={}, query_params=QueryParams("user_id=person-1"), state=SimpleNamespace(), scope={},
        app=SimpleNamespace(state=SimpleNamespace(redis_async=object(), pg_pool=object())),
    )


@pytest.fixture
def rest(monkeypatch):
    """The REST path, with the surrounding Card refused at every check but the change's own (it is reserved)."""
    async def spec(*_args, **kwargs):
        return SimpleNamespace(id=kwargs["bundle_id"], path="/tmp/demo", module="entrypoint", singleton=False)

    async def instance(_spec, _config, comm_context=None, redis=None, pg_pool=None):
        return _App(comm_context), None

    async def card(*, request, operation, method=""):
        CHECKED.append(operation)
        return None if "change" in operation else JSONResponse({"error": "card_reserved"}, status_code=503)

    monkeypatch.setattr(integrations, "get_settings", lambda: SimpleNamespace(
        OPENAI_API_KEY=None, ANTHROPIC_API_KEY=None, TENANT="tenant-a", PROJECT="project-a"))
    monkeypatch.setattr(integrations, "_resolve_bundle_spec_from_runtime", spec)
    monkeypatch.setattr(integrations, "create_workflow_config", lambda _cfg: SimpleNamespace(ai_bundle_spec=None))
    monkeypatch.setattr(integrations, "get_workflow_instance_async", instance)
    monkeypatch.setattr(integrations, "store_get_bundle_props_from_authority", lambda **_kwargs: PROPS)
    monkeypatch.setattr(integrations, "authorize_delegated_application_operation_request", card)
    PROPS.clear(), SEEN.clear(), CHECKED.clear()

    async def call(operation, *, route="public", data=None, peer=None, method=None):
        return await integrations._call_bundle_op_inner(
            tenant="tenant-a", project="project-a", bundle_id=HUB,
            payload=integrations.BundleSuggestionsRequest(bundle_id=HUB, data=dict(data or {})),
            request=_request(), operation=operation, route=route, session=_session(), method_override=method,
            _internal_peer_call=peer is not None, _peer_caller_bundle_id=peer or "",
        )
    return call


def _nobody(seen):
    """Nothing the handler can read names the person, the agent, their session or their bearer."""
    assert seen.request is None
    assert seen.kwargs.get("user_id") is None and seen.kwargs.get("fingerprint") is None
    for context in (seen.instance, seen.bound):
        assert context.user.user_type == "anonymous" and not context.user.user_id
        assert not context.routing.session_id and not context.routing.socket_id
    assert seen.auth.principal_kind == "anonymous" and not seen.auth.user_id
    everything = repr((seen.kwargs, seen.instance, seen.bound, seen.auth))
    assert [secret for secret in SECRETS if secret in everything] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("spawn", [False, True], ids=["awaited", "spawned-task"])
async def test_a_change_calls_a_signed_operation_while_its_own_card_is_reserved(rest, spawn):
    answer = await rest("change", route="operations", data={"target": "signed", "spawn": spawn})
    assert answer["change"]["answer"]["signed"] == {"ok": True}
    assert len(CHECKED) == 1  # the request itself; not the call it made
    _nobody(SEEN["signed"])
    assert SEEN["change"].bound.user.user_id == "person-1"  # the change itself still runs as the person


@pytest.mark.asyncio
async def test_an_operation_without_the_declaration_is_still_checked(rest):
    answer = await rest("change", route="operations", data={"target": "ordinary"})
    assert answer["change"]["answer"].status_code == 503
    assert "ordinary" not in SEEN and len(CHECKED) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("spawn", [False, True], ids=["awaited", "spawned-task"])
async def test_a_call_from_a_signed_operation_is_checked_as_the_surrounding_request(rest, monkeypatch, spawn):
    answer = await rest("signed_then", data={"target": "ordinary", "spawn": spawn}, peer=BOARD)
    assert answer["signed_then"]["answer"].status_code == 503 and "ordinary" not in SEEN
    _nobody(SEEN["signed_then"])

    async def admitted(**_kwargs):
        return None
    monkeypatch.setattr(integrations, "authorize_delegated_application_operation_request", admitted)
    await rest("signed_then", data={"target": "ordinary", "spawn": spawn}, peer=BOARD)
    assert SEEN["ordinary"].bound.user.user_id == "person-1"  # the surrounding identity, as before


@pytest.mark.asyncio
async def test_a_direct_request_is_unchanged(rest, monkeypatch):
    assert (await rest("signed")).status_code == 503 and "signed" not in SEEN  # its bearer's Card is checked

    async def admitted(**_kwargs):
        return None
    monkeypatch.setattr(integrations, "authorize_delegated_application_operation_request", admitted)
    await rest("signed")
    assert SEEN["signed"].request is not None and SEEN["signed"].bound.user.user_id == "person-1"


@pytest.mark.asyncio
async def test_the_handler_still_refuses_a_wrong_signature(rest):
    assert (await rest("signed", data={"data": "bad-signature"}, peer=BOARD))["signed"] == {"ok": False, "status": 403}


@pytest.mark.asyncio
async def test_a_get_takes_the_calls_own_arguments_not_the_surrounding_query(rest):
    await rest("signed_get", data={"key": "value"}, peer=BOARD, method="GET")
    assert SEEN["signed_get"].kwargs["key"] == "value"
    _nobody(SEEN["signed_get"])


@pytest.mark.asyncio
async def test_peer_callers_still_decides_which_app_may_call(rest):
    assert (await rest("signed_hub_only", peer=HUB))["signed_hub_only"] == {"ok": True}
    assert SEEN["signed_hub_only"].caller == HUB
    with pytest.raises(HTTPException) as refused:
        await rest("signed_hub_only", peer=BOARD)
    assert refused.value.status_code == 403


@pytest.mark.asyncio
async def test_switches_and_roles_a_deployment_sets_still_apply(rest):
    PROPS.update({"enabled": {"api": {"public.signed.POST": False}}})
    with pytest.raises(HTTPException) as off:
        await rest("signed", peer=BOARD)
    assert off.value.status_code == 404
    PROPS.clear()
    PROPS.update({"surfaces": {"as_provider": {"api": {
        "public": {"signed": {"POST": {"visibility": {"roles": ["kdcube:role:member"]}}}}}}}})
    with pytest.raises(HTTPException) as hidden:  # the person has that role, but the call is not made as the person
        await rest("signed", peer=BOARD)
    assert hidden.value.status_code == 403 and "signed" not in SEEN


@pytest.mark.asyncio
async def test_managed_sign_in_a_deployment_sets_is_enforced_and_its_refusal_logged(rest, monkeypatch, caplog):
    async def managed(**_kwargs):
        return JSONResponse({"error": "card_reserved"}, status_code=503)
    monkeypatch.setattr(integrations, "provider_surface_auth", lambda *_args, **_kwargs: {"mode": "managed"})
    monkeypatch.setattr(integrations, "authorize_delegated_rest_request", managed)
    with caplog.at_level("WARNING"):
        assert (await rest("signed", peer=BOARD)).status_code == 503
    assert "signed" not in SEEN and "managed sign-in" in caplog.text


# ---- an app kept as one shared instance (singleton) ----

@pytest.fixture
def shared(monkeypatch):
    """One instance serves every call, rebound at each load as the platform does it."""
    from kdcube_ai_app.apps.chat.sdk.solutions.chatbot import entrypoint

    monkeypatch.setattr(entrypoint, "get_settings", lambda: SimpleNamespace(TENANT="tenant-a", PROJECT="project-a"))
    monkeypatch.setattr(entrypoint, "create_kv_cache_from_env", lambda: None)
    monkeypatch.setattr(entrypoint.BaseEntrypoint, "_rebuild_models_service", lambda self: None)
    monkeypatch.setattr(entrypoint.BaseEntrypoint, "_apply_configuration_overrides", lambda self: None)

    class _Shared(_App, entrypoint.BaseEntrypoint):
        def __init__(self):
            entrypoint.BaseEntrypoint.__init__(self, SimpleNamespace(log_level="INFO"))

        instance_context = property(lambda self: self.comm_context)

        @api(alias="change", route="operations")
        async def change(self, target="", spawn=False, request=None, **kwargs):
            before = self.comm_context
            await super().change(target=target, spawn=spawn)
            assert self.comm_context is before
            return {"after": self.comm_context.user.user_id}

        @api(alias="signed_then", route="public", caller_proof="service")
        async def signed_then(self, target="", spawn=False, request=None, **kwargs):
            await super().signed_then(target=target, spawn=spawn)
            self._record("signed_then", request, kwargs)  # what it sees once the call it made is over
            return {"ok": True}

    app = _Shared()
    spec = bundle_loader.BundleSpec(id=HUB, path="/tmp/demo", module="entrypoint", singleton=True)
    monkeypatch.setitem(bundle_loader._singleton_cache, bundle_loader._cache_key(spec), (app, None))

    async def instance(_spec, _config, comm_context=None, redis=None, pg_pool=None):
        assert _spec.singleton
        app.rebind_request_context(comm_context=comm_context)
        return app, None

    async def admitted(**_kwargs):
        return None

    monkeypatch.setattr(integrations, "get_workflow_instance_async", instance)
    monkeypatch.setattr(bundle_loader, "get_workflow_instance_async", instance)
    monkeypatch.setattr(integrations, "authorize_delegated_application_operation_request", admitted)
    return app


@pytest.fixture
def shared_rest(rest, shared, monkeypatch):
    async def spec(*_args, **kwargs):
        return SimpleNamespace(id=kwargs["bundle_id"], path="/tmp/demo", module="entrypoint", singleton=True)
    monkeypatch.setattr(integrations, "_resolve_bundle_spec_from_runtime", spec)
    return rest


@pytest.mark.asyncio
@pytest.mark.parametrize("spawn", [False, True], ids=["awaited", "spawned-task"])
@pytest.mark.parametrize("target", ["signed", "ordinary"])
async def test_a_shared_app_keeps_its_person_after_a_call_that_comes_back_to_it(shared_rest, target, spawn):
    answer = await shared_rest("change", route="operations", data={"target": target, "spawn": spawn})
    assert answer["change"] == {"after": "person-1"}
    if target == "signed":
        _nobody(SEEN["signed"])
    else:
        assert SEEN["ordinary"].instance.user.user_id == "person-1"


@pytest.mark.asyncio
async def test_a_shared_app_keeps_its_person_when_the_call_fails(shared_rest, shared, monkeypatch):
    async def failing(**_kwargs):
        raise RuntimeError("broken")
    monkeypatch.setattr(shared, "ordinary", failing)
    before = _context("person-1")
    shared.rebind_request_context(comm_context=before)
    with pytest.raises(HTTPException):
        await shared_rest("ordinary", peer=BOARD)
    assert shared.comm_context is before


@pytest.mark.asyncio
async def test_a_signed_handler_of_a_shared_app_still_sees_nobody_after_a_call_it_made(shared_rest):
    await shared_rest("signed_then", data={"target": "ordinary"}, peer=BOARD)
    assert SEEN["ordinary"].instance.user.user_id == "person-1"
    _nobody(SEEN["signed_then"])


@pytest.mark.asyncio
async def test_a_shared_app_keeps_its_person_after_an_mcp_call(shared, monkeypatch):
    """The MCP call between two apps remembers the instance it is about to rebind."""
    async def inner(*, keep, **_kwargs):
        keep(bundle_loader.BundleSpec(id=HUB, path="/tmp/demo", module="entrypoint", singleton=True))
        shared.rebind_request_context(comm_context=_context("other"))
        return JSONResponse({})
    monkeypatch.setattr(integrations, "_call_bundle_mcp_inner", inner)
    before = _context("person-1")
    shared.rebind_request_context(comm_context=before)
    request = _request()
    request.scope = {"type": "http", "headers": []}
    caller = integrations._build_peer_bundle_mcp_caller(
        request=request, session=_session(), tenant_id="tenant-a", project_id="project-a", bundle_id=HUB,
        route="operations", surface_alias="change")
    await caller(integrations.BundleMCPCall(bundle_id=HUB, endpoint_alias="tools", message={}))
    assert shared.comm_context is before


# ---- the local path: jobs, the Data Bus, and calls made from them ----

def _context(user_id):
    return ExternalEventPayload(
        request=ExternalEventRequest(request_id="r-1"),
        routing=ExternalEventRouting(session_id="session-1", bundle_id=BOARD, socket_id="socket-1"),
        actor=ExternalEventActor(tenant_id="tenant-a", project_id="project-a"),
        user=ExternalEventUser(user_type="registered", user_id=user_id, identity_authority=dict(PERSON)),
    )


@pytest.fixture
def local(monkeypatch):
    from kdcube_ai_app.infra.plugin import bundle_store
    from kdcube_ai_app.infra.service_hub import inventory

    async def spec(_redis, *, tenant, project, bundle_id):
        return SimpleNamespace(id=bundle_id, path="/tmp/demo", module="entrypoint", singleton=False)

    async def props(_redis, **_kwargs):
        return PROPS

    async def secrets(cfg, *, bundle_id):
        return cfg

    async def instance(_spec, _config, *, comm_context, redis, pg_pool):
        return _App(comm_context), None

    async def session(_redis, _context, **_kwargs):
        return _session()

    monkeypatch.setattr(bundle_store, "resolve_bundle_spec_from_store", spec)
    monkeypatch.setattr(bundle_store, "get_bundle_props", props)
    monkeypatch.setattr(inventory, "resolve_config_request_secrets", secrets)
    monkeypatch.setattr(inventory, "create_workflow_config", lambda _cfg: SimpleNamespace(ai_bundle_spec=None))
    monkeypatch.setattr(bundle_loader, "get_workflow_instance_async", instance)
    monkeypatch.setattr(operations, "_session_for_comm_context", session)
    PROPS.clear(), SEEN.clear()
    source = _context("person-1")

    async def call(operation, **data):
        return await operations._invoke_local_bundle_operation_raw(
            BundleOperationCall(bundle_id=HUB, operation=operation, route="public", data=data),
            comm_context=source, redis=None, pg_pool=None)
    call.source = source
    return call


@pytest.mark.asyncio
async def test_the_local_path_shows_nobody_either(local):
    with bind_auth_context(AuthContext.from_external_event_payload(local.source)):
        await local("signed")
        await local("signed_then", target="ordinary")
        assert get_current_auth_context().user_id == "person-1"
    _nobody(SEEN["signed"])
    _nobody(SEEN["signed_then"])
    assert SEEN["signed"].caller == BOARD
    assert SEEN["ordinary"].bound.user.user_id == "person-1"  # what it calls in turn keeps the surrounding identity


@pytest.mark.asyncio
async def test_the_local_path_keeps_a_shared_apps_person_too(local, shared, monkeypatch):
    from kdcube_ai_app.apps.chat.sdk.infra.bundle_operations import BundleNamedServiceCall
    from kdcube_ai_app.infra.plugin import bundle_store

    async def spec(_redis, *, tenant, project, bundle_id):
        return SimpleNamespace(id=bundle_id, path="/tmp/demo", module="entrypoint", singleton=True)
    monkeypatch.setattr(bundle_store, "resolve_bundle_spec_from_store", spec)
    before = _context("person-1")
    shared.rebind_request_context(comm_context=before)
    await local("signed_then", target="ordinary")
    _nobody(SEEN["signed_then"])
    assert SEEN["ordinary"].instance.user.user_id == "person-1"
    assert shared.comm_context is before
    loaded = []
    monkeypatch.setattr(shared, "named_services", lambda: loaded.append(shared.comm_context), raising=False)
    with pytest.raises(RuntimeError, match="named-service registry"):  # not a registry; the app was loaded by then
        await operations.invoke_local_bundle_named_service(
            BundleNamedServiceCall(bundle_id=HUB, request={}), comm_context=_context("person-1"),
            redis=None, pg_pool=None)
    assert loaded and loaded[0] is not before
    assert shared.comm_context is before


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["local", "rest"])
async def test_a_stream_of_a_shared_app_is_read_as_its_caller_not_as_who_loaded_the_app_first(
        local, shared_rest, shared, monkeypatch, path):
    from kdcube_ai_app.infra.plugin import bundle_store
    from kdcube_ai_app.apps.chat.sdk.runtime.http_ops import BundleStreamResponse

    async def spec(_redis, *, tenant, project, bundle_id):
        return SimpleNamespace(id=bundle_id, path="/tmp/demo", module="entrypoint", singleton=True)
    monkeypatch.setattr(bundle_store, "resolve_bundle_spec_from_store", spec)
    shared.comm_context = _context("first-loader")  # what the instance was created with; no request is bound

    async def chunks():
        yield shared.comm_context.user.user_id.encode()

    async def streaming(**_kwargs):
        return BundleStreamResponse(chunks=chunks(), filename="f", media_type="text/plain")
    monkeypatch.setattr(shared, "ordinary", streaming)
    if path == "local":
        body = (await local("ordinary")).chunks
    else:
        body = (await shared_rest("ordinary", peer=BOARD)).body_iterator
    assert [chunk async for chunk in body] == [b"person-1"]


# ---- the declaration ----

@pytest.mark.parametrize("options", [
    {"route": "operations"}, {}, {"route": "public", "roles": ["kdcube:role:member"]},
    {"route": "public", "user_types": ["registered"]}, {"route": "public", "roles_config": "a.b"},
    {"route": "public", "user_types_config": "a.b"},
], ids=["operations", "default-route", "roles", "user-types", "roles-config", "user-types-config"])
def test_only_a_public_operation_without_user_types_or_roles_may_declare_it(options):
    with pytest.raises(ValueError):
        api(alias="x", caller_proof="service", **options)(lambda self: None)


def test_an_unknown_proof_is_refused_and_the_declaration_reaches_the_loaded_app():
    with pytest.raises(ValueError):
        api(alias="x", route="public", caller_proof="user")(lambda self: None)
    assert getattr(_App.signed, API_METHOD_ATTR).service_proved
    declared = {spec.alias for spec in discover_bundle_interface_manifest(_App()).api_endpoints if spec.service_proved}
    assert declared == {"signed", "signed_get", "signed_hub_only", "signed_then"}
