"""A handler that admits its own message: one Card read, right before it acts, and no rights before that."""
from __future__ import annotations

import asyncio
import copy
import time
from types import SimpleNamespace

import pytest

from connection_hub.delegated_credentials.live_grant import LiveGrantAnswer

from kdcube_ai_app.apps.chat.sdk.application_operations import (
    APPLICATION_OPERATION_POLICY_PROPERTY, APPLICATION_OPERATION_POLICY_SCHEMA_V2, data_bus_application_operation_ref,
)
from kdcube_ai_app.apps.chat.sdk.identity_authority import PlatformAuthorityResolutionError
from kdcube_ai_app.apps.chat.sdk.infra.auth_context import AUTH_CONTEXT_CV
from kdcube_ai_app.apps.chat.sdk.infra.bundle_operations import get_current_bundle_operation_caller
from kdcube_ai_app.apps.chat.sdk.runtime.comm_ctx import get_current_request_context
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus import handler_admission, worker as worker_module
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.actor_compaction import compact_card_actor
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.stream import DataBusClaim
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.types import DataBusHandlerSpec, DataBusMessage, DataBusResult
from kdcube_ai_app.infra.plugin import bundle_loader

RESOURCE = "https://board.example/mcp"
SUBJECT = "board.command.v1"
GRANT = "work:relay"


def _card(**changes):
    return SimpleNamespace(**{**dict(
        access_id="card-a", client_id="client-a", grantor_subject="user-a", delegate_subject="worker-a",
        card_revision=7, expires_at=int(time.time()) + 3600, resource_grants={RESOURCE: (GRANT,)},
        resource_operations={RESOURCE: ("board.get", "board.write")}, properties={},
    ), **changes})


def _answer(card, operations):
    """What Connection Hub answers for this Card to a check that names its operations."""
    asked = frozenset({*operations, "*"})
    facts = {name: getattr(card, name) for name in (
        "access_id", "client_id", "grantor_subject", "delegate_subject", "card_revision", "expires_at",
        "resource_grants")}
    return LiveGrantAnswer(
        **facts, asked=asked, card_kind="agent", identity_scope="grantor", entry_resource="", properties={},
        _operations={key: tuple(name for name in names if name in asked)
                     for key, names in card.resource_operations.items()},
        _application_policy=card.properties.get(APPLICATION_OPERATION_POLICY_PROPERTY))


def _actor():
    return {
        "session_id": "s1", "user_type": "registered", "user_id": "card:card-a", "username": "worker",
        "fingerprint": "fp", "roles": ["kdcube:role:registered"], "permissions": [GRANT], "timezone": "UTC",
        "rate_limit_subject": "card:card-a", "some_new_right": True,
        "identity_authority": {
            "delegated_resource": RESOURCE, "another_right": ["x"], "required_authority_cast": {"status": "resolved"},
            "grants": [GRANT], "operations": ["board.get", "board.write"],
            "delegated_card_binding": {"access_id": "card-a", "client_id": "client-a", "grantor_user_id": "user-a",
                                       "delegate_identity": "worker-a", "card_revision": 1},
        },
    }


def _message(**changes):
    return DataBusMessage(**{**dict(message_id="m1", tenant="t", project="p", bundle_id="b@1", subject=SUBJECT,
                                    actor=compact_card_actor(_actor()), idempotency_key="k"), **changes})


class _Stream:
    group_name = "g"

    def __init__(self):
        self.results, self.acked, self.requeued, self.dlq = [], [], [], []

    async def write_result(self, result, **kwargs):
        self.results.append(result)

    async def ack(self, claim):
        self.acked.append(claim)

    async def requeue(self, claim, **kwargs):
        self.requeued.append(claim)

    async def write_dlq(self, *args, **kwargs):
        self.dlq.append((args, kwargs))


class _World:
    """One worker with one handler; ``card`` is what Redis holds now, ``reads`` counts the Card reads."""

    def __init__(self, monkeypatch, handler, *, listed=True, spec=None):
        self.card = _card()
        self.reads = 0
        self.native_reads = 0
        self.stream = _Stream()
        self.comm_contexts = []

        async def read_card(*args, **kwargs):
            self.reads += 1
            if isinstance(self.card, Exception):
                raise self.card
            return self.card

        async def native(actor, **kwargs):
            self.native_reads += 1
            return dict(actor or {})

        async def instance_of(*args, comm_context=None, **kwargs):
            self.comm_contexts.append(comm_context)
            return SimpleNamespace(handle=handler), None

        async def no_props(**kwargs):
            return None

        monkeypatch.setattr(worker_module, "resolve_live_grant_card", read_card)
        monkeypatch.setattr(worker_module, "delegated_card_store", lambda **scope: object())
        monkeypatch.setattr(worker_module, "cast_delegated_platform_actor", native)
        monkeypatch.setattr(worker_module, "get_workflow_instance_async", instance_of)
        monkeypatch.setattr(worker_module, "_refresh_bundle_props", no_props)
        monkeypatch.setattr(worker_module.application_readiness_registry, "require_ready", lambda **kwargs: None)

        async def no_reply(message, result):
            return None

        self.spec = spec or DataBusHandlerSpec(method_name="handle", subject=SUBJECT, idempotency="required",
                                               admission="handler")
        self.worker = object.__new__(worker_module.DataBusBundleWorker)
        self.worker.__dict__.update(
            redis=object(), bundle_id="b@1", bundle_spec=None, bundle_config=None, relay=None, stream=self.stream,
            handler_specs={SUBJECT: self.spec}, bundle_allowed_roles=(), handler_timeout_seconds=5,
            _handler_admitted=frozenset({SUBJECT} if listed else ()), _send_default_reply=no_reply)

    async def run(self, message=None):
        message = message or _message()
        await self.worker._process_claim_without_timing(DataBusClaim(
            stream_key="k", stream_id="1-0", message=message, fields={}, consumer_name="c"))
        return self.stream.results[-1] if self.stream.results else None


def _rights(actor):
    authority = actor["identity_authority"]
    return (actor.get("roles"), actor.get("permissions"), actor.get("user_type"),
            authority.get("grants"), authority.get("operations"))


@pytest.mark.asyncio
async def test_the_card_is_read_once_and_only_when_the_handler_acts(monkeypatch):
    seen = {}

    async def handle(ctx, message):
        seen["reads before"] = world.reads
        admission = await ctx.admit()
        seen["late"] = ctx.admits_late
        seen["actor"] = admission.actor
        return DataBusResult.ok(message, {"done": True})

    world = _World(monkeypatch, handle)
    result = await world.run()

    assert (result.status, result.data) == ("ok", {"done": True})
    assert seen["reads before"] == 0 and seen["late"] is True
    assert (world.reads, world.native_reads) == (1, 1)
    assert seen["actor"]["identity_authority"]["operations"] == ["board.get", "board.write"]
    assert seen["actor"]["identity_authority"]["delegated_card_binding"]["card_revision"] == 7
    assert len(world.stream.acked) == 1


@pytest.mark.asyncio
async def test_the_admitted_actor_is_the_one_the_worker_would_have_given(monkeypatch):
    actors = []

    async def late(ctx, message):
        actors.append((await ctx.admit()).actor)
        return DataBusResult.ok(message)

    async def early(ctx, message):
        actors.append(dict(message.actor))
        return DataBusResult.ok(message)

    await _World(monkeypatch, late).run()
    await _World(monkeypatch, early, listed=False).run()
    for actor in actors:
        actor["identity_authority"]["delegated_card_binding"].pop("expires_at")
    assert actors[0] == actors[1]


@pytest.mark.asyncio
async def test_a_handler_that_names_its_operations_gets_those_and_the_mark(monkeypatch):
    seen, asked = [], []

    async def handle(ctx, message):
        for operations in (["board.write", "board.erase"], (), None):
            seen.append((await ctx.admit(operations=operations)).actor["identity_authority"])
        return DataBusResult.ok(message)

    world = _World(monkeypatch, handle)

    async def read_short(*args, operations, **kwargs):
        asked.append(operations)
        return _answer(world.card, operations)

    monkeypatch.setattr(worker_module, "resolve_live_grant_for", read_short)
    assert (await world.run()).status == "ok"
    named, nothing, whole = seen
    assert asked == [("board.write", "board.erase"), ()] and world.reads == 1
    assert named["operations"] == ["board.write"] and named["resource_operations"] == {RESOURCE: ["board.write"]}
    assert named["operations_asked"] == ["board.erase", "board.write"]
    assert (nothing["operations"], nothing["operations_asked"]) == ([], [])
    assert whole["operations"] == ["board.get", "board.write"] and "operations_asked" not in whole
    for key in ("grants", "resource_grants", "roles", "permissions", "delegated_card_binding"):
        assert named[key] == whole[key]
    # Such an actor, stored again, is stored without the lists and without the mark.
    stored = compact_card_actor({"identity_authority": named})["identity_authority"]
    assert not {"operations", "resource_operations", "operations_asked"} & set(stored)


@pytest.mark.asyncio
@pytest.mark.parametrize("wrong", ["board.get", [""], [None]])
async def test_wrong_names_are_a_fault_of_the_handler_and_leave_no_rights(monkeypatch, wrong):
    seen = []

    async def handle(ctx, message):
        assert (await ctx.admit()).rejection is None
        with pytest.raises((TypeError, ValueError)):
            await ctx.admit(operations=wrong)
        seen.append(_rights(ctx.actor))
        return DataBusResult.ok(message, {"secret": 1})

    assert (await _World(monkeypatch, handle).run()).error["code"] == "handler_not_admitted"
    assert seen == [([], [], "anonymous", None, None)]


@pytest.mark.asyncio
@pytest.mark.parametrize("held, policy, code", [
    (True, {}, None),
    (True, {"operation_roles": {"other": "kdcube:role:paid"}}, None),  # not asked: its role is no fault of this one
    (True, {"operation_roles": {"own": "kdcube:role:paid"}}, None),
    (False, {}, "application_operation_not_granted"),
    (True, {"default_role": "nobody"}, "application_operation_policy_invalid"),
    (True, {"mode": ""}, "application_operation_policy_invalid"),
])
async def test_the_handlers_own_operation_is_asked_and_decided_as_from_the_whole_list(monkeypatch, held, policy, code):
    own = data_bus_application_operation_ref(application_id="b@1", subject=SUBJECT, operation_id="own")
    other = data_bus_application_operation_ref(application_id="b@1", subject="x", operation_id="other")
    roles = {{"own": own, "other": other}[name]: role for name, role in policy.get("operation_roles", {}).items()}
    card = _card(
        resource_grants={RESOURCE: (GRANT,), "*": ("kdcube:role:registered",)},
        resource_operations={RESOURCE: ("board.get",), "*": tuple(sorted((*((own,) if held else ()), other)))},
        properties={APPLICATION_OPERATION_POLICY_PROPERTY: {
            "schema": APPLICATION_OPERATION_POLICY_SCHEMA_V2, "mode": "selected",
            "default_role": "kdcube:role:registered", **policy, "operation_roles": roles}})
    answers = []

    async def handle(ctx, message):
        for operations in (None, ["board.get"]):
            admission = await ctx.admit(operations=operations)
            actor = copy.deepcopy(admission.actor)
            for key in ("operations_asked", "card_resource_operations", APPLICATION_OPERATION_POLICY_PROPERTY):
                actor["identity_authority"].pop(key, None)
            answers.append((actor, admission.rejection and admission.rejection.error["code"]))
        return admission.rejection or DataBusResult.ok(message)

    world = _World(monkeypatch, handle, spec=DataBusHandlerSpec(
        method_name="handle", subject=SUBJECT, admission="handler", operation_id="own", operation_id_explicit=True))
    world.card = card

    async def read_short(*args, operations, **kwargs):
        return _answer(card, operations)

    monkeypatch.setattr(worker_module, "resolve_live_grant_for", read_short)
    await world.run()
    assert answers[0] == answers[1] and answers[0][1] == code


@pytest.mark.asyncio
async def test_before_its_admission_the_handler_has_no_rights_anywhere(monkeypatch):
    seen = {}

    async def handle(ctx, message):
        request = get_current_request_context()
        seen["before"] = (copy.deepcopy(ctx.actor), copy.deepcopy(message.actor), request.user.model_copy(deep=True),
                          AUTH_CONTEXT_CV.get(), ctx.auth_context)
        await ctx.admit()
        seen["after"] = (ctx.actor, request.user, AUTH_CONTEXT_CV.get(), ctx.auth_context)
        seen["request is the callers' one"] = request is world.comm_contexts[0]
        seen["caller"] = get_current_bundle_operation_caller()
        return DataBusResult.ok(message)

    world = _World(monkeypatch, handle)
    await world.run()

    actor, message_actor, user, auth, ctx_auth = seen["before"]
    assert actor == message_actor == {
        "session_id": "s1", "user_id": "card:card-a", "username": "worker", "fingerprint": "fp", "timezone": "UTC",
        "user_type": "anonymous", "roles": [], "permissions": [],
        "identity_authority": {
            "delegated_resource": RESOURCE,
            "delegated_card_binding": {"access_id": "card-a", "client_id": "client-a", "grantor_user_id": "user-a",
                                       "delegate_identity": "worker-a"}}}
    assert (user.roles, user.permissions, user.user_type) == ([], [], "anonymous")
    assert not auth.roles and not auth.permissions and auth == ctx_auth

    actor, user, auth, ctx_auth = seen["after"]
    assert _rights(actor)[3:] == ([GRANT], ["board.get", "board.write"])
    assert user.identity_authority["grants"] == [GRANT] and user.user_type == actor["user_type"] == "registered"
    assert tuple(auth.roles) == tuple(actor["roles"]) == ("kdcube:role:registered",) and auth == ctx_auth
    assert seen["request is the callers' one"] and seen["caller"] is not None
    assert AUTH_CONTEXT_CV.get() is None and get_current_request_context() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("change, code", [
    (None, "delegated_card_not_active"),
    (RuntimeError("redis is away"), "delegated_card_unavailable"),
    (_card(resource_grants={}), "delegated_resource_not_granted"),
])
async def test_what_changed_while_the_handler_waited_decides(monkeypatch, change, code):
    ran = []

    async def handle(ctx, message):
        world.card = change
        admission = await ctx.admit()
        if admission.rejection is not None:
            ran.append(_rights(ctx.actor))
            return admission.rejection
        raise AssertionError("admitted")

    world = _World(monkeypatch, handle)
    result = await world.run()

    assert (result.status, result.error["code"]) == ("rejected", code)
    assert ran == [([], [], "anonymous", None, None)]
    assert len(world.stream.acked) == 1 and not world.stream.requeued


@pytest.mark.asyncio
async def test_an_operation_taken_away_while_it_waited_is_not_in_the_admitted_actor(monkeypatch):
    seen = []

    async def handle(ctx, message):
        world.card = _card(resource_operations={RESOURCE: ("board.get",)})
        seen.append((await ctx.admit()).actor["identity_authority"]["operations"])
        return DataBusResult.ok(message)

    world = _World(monkeypatch, handle)
    await world.run()
    assert seen == [["board.get"]]


@pytest.mark.asyncio
async def test_the_native_authority_and_the_visibility_refuse_there_too(monkeypatch):
    async def handle(ctx, message):
        return (await ctx.admit()).rejection

    world = _World(monkeypatch, handle)

    async def refused(*args, **kwargs):
        raise PlatformAuthorityResolutionError("grantor_role_changed")

    monkeypatch.setattr(worker_module, "cast_delegated_platform_actor", refused)
    assert (await world.run()).error["code"] == "grantor_role_changed"

    spec = DataBusHandlerSpec(method_name="handle", subject=SUBJECT, admission="handler", roles=("admins-only",))
    assert (await _World(monkeypatch, handle, spec=spec).run()).error["code"] == "handler_not_visible"


@pytest.mark.asyncio
async def test_a_second_call_reads_again_and_a_refusal_takes_the_rights_back(monkeypatch):
    seen = []

    async def handle(ctx, message):
        assert (await ctx.admit()).rejection is None
        world.card = None
        second = await ctx.admit()
        seen.append((_rights(ctx.actor), tuple(AUTH_CONTEXT_CV.get().roles)))
        assert second.rejection is not None
        return DataBusResult.ok(message, {"secret": 1})

    world = _World(monkeypatch, handle)
    result = await world.run()
    assert world.reads == 2
    assert seen == [(([], [], "anonymous", None, None), ())]
    assert (result.status, result.error["code"], result.data) == ("rejected", "handler_not_admitted", {})


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [{"secret": 1}, None, DataBusResult(message_id="m1", status="conflict",
                                                                       data={"secret": 1})])
async def test_an_answer_without_an_admission_never_leaves(monkeypatch, answer):
    async def handle(ctx, message):
        return answer

    world = _World(monkeypatch, handle)
    result = await world.run()
    assert (result.status, result.error["code"], result.data) == ("rejected", "handler_not_admitted", {})


@pytest.mark.asyncio
async def test_the_handlers_own_refusal_before_the_admission_goes_out_as_it_is(monkeypatch):
    async def handle(ctx, message):
        return DataBusResult.error_result(message, code="partition_denied", message_text="no", status="rejected")

    world = _World(monkeypatch, handle)
    assert (await world.run()).error["code"] == "partition_denied"
    assert world.reads == 0


@pytest.mark.asyncio
async def test_a_failed_run_is_queued_again_as_it_came_and_starts_without_rights(monkeypatch):
    runs = []

    async def handle(ctx, message):
        runs.append(_rights(ctx.actor))
        await ctx.admit()
        if len(runs) == 1:
            raise RuntimeError("first run fails")
        return DataBusResult.ok(message)

    world = _World(monkeypatch, handle)
    message = _message()
    await world.run(message)
    assert world.stream.requeued[0].message == message

    assert (await world.run(world.stream.requeued[0].message)).status == "ok"
    assert runs == [([], [], "anonymous", None, None)] * 2 and world.reads == 2


@pytest.mark.asyncio
async def test_a_missing_idempotency_key_is_refused_before_the_handler_runs(monkeypatch):
    async def handle(ctx, message):
        raise AssertionError("ran")

    world = _World(monkeypatch, handle)
    seen = []

    async def terminal(claim, result, **kwargs):
        seen.append((result.error["code"], kwargs["dlq_reason"]))

    world.worker._complete_terminal_result = terminal
    await world.run(_message(idempotency_key=None))
    assert seen == [("idempotency_key_required", "idempotency_key_required")] and world.reads == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("listed, actor", [
    (False, None),                                                       # taken out of the property
    (True, {"user_id": "u", "roles": ["r"], "user_type": "registered"}),  # a sender without a Card
])
async def test_every_other_message_is_admitted_by_the_worker(monkeypatch, listed, actor):
    seen = []

    async def handle(ctx, message):
        seen.append((ctx.admits_late, bool(ctx.actor["roles"])))
        with pytest.raises(RuntimeError):
            await ctx.admit()
        return DataBusResult.ok(message)

    world = _World(monkeypatch, handle, listed=listed)
    assert (await world.run(_message(actor=actor) if actor else None)).status == "ok"
    assert seen == [(False, True)] and world.native_reads == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("listed", [True, False], ids=["handler-admits", "worker-admits"])
async def test_the_handler_gets_what_the_card_allows_never_the_card_itself(monkeypatch, listed):
    seen = []

    async def handle(ctx, message):
        if ctx.admits_late:
            seen.append((await ctx.admit()).actor)
        user = get_current_request_context().user
        seen.extend([ctx.actor, message.actor, user.model_dump(mode="python"), vars(AUTH_CONTEXT_CV.get())])
        return DataBusResult.ok(message)

    world = _World(monkeypatch, handle, listed=listed)

    def holds_the_card(value):
        if value is world.card:
            return True
        if isinstance(value, dict):
            return any(map(holds_the_card, value.values()))
        if isinstance(value, (list, tuple, set, frozenset)):
            return any(map(holds_the_card, value))
        return not isinstance(value, (str, int, float, bool, type(None)))  # any other object could carry it

    assert (await world.run()).status == "ok"
    assert len(seen) == (5 if listed else 4) and world.reads == 1
    assert not any(map(holds_the_card, seen))


@pytest.mark.asyncio
async def test_a_broken_card_binding_is_refused_by_the_worker(monkeypatch):
    async def handle(ctx, message):
        raise AssertionError("ran")

    world = _World(monkeypatch, handle)
    actor = compact_card_actor(_actor())
    actor["identity_authority"].pop("delegated_resource")
    seen = []

    async def terminal(claim, result, **kwargs):
        seen.append(result.error["code"])

    world.worker._complete_terminal_result = terminal
    await world.run(_message(actor=actor))
    assert seen == ["delegated_card_scope_invalid"]


@pytest.mark.asyncio
async def test_a_task_started_before_the_admission_keeps_the_context_without_rights(monkeypatch):
    seen = []

    async def handle(ctx, message):
        go = asyncio.Event()

        async def side():
            await go.wait()
            seen.append(tuple(AUTH_CONTEXT_CV.get().roles))

        task = asyncio.create_task(side())
        await asyncio.sleep(0)
        await ctx.admit()
        go.set()
        await task
        return DataBusResult.ok(message)

    await _World(monkeypatch, handle).run()
    assert seen == [()]


def _spec(subject=SUBJECT, admission="handler"):
    return DataBusHandlerSpec(method_name="handle", subject=subject, admission=admission)


@pytest.mark.parametrize("props, specs, active, problems", [
    ({"data_bus": {"handler_admitted_subjects": [SUBJECT]}}, [_spec()], {SUBJECT}, ()),
    ({}, [_spec()], set(), ()),
    (None, [_spec()], set(), ()),
    ({"data_bus": {"handler_admitted_subjects": [SUBJECT]}}, [_spec(admission="worker")], set(),
     (("handler_admitted_subject_not_declared", SUBJECT),)),
    ({"data_bus": {"handler_admitted_subjects": ["other"]}}, [_spec()], set(),
     (("handler_admitted_subject_without_handler", "other"),)),
    ({"data_bus": {"handler_admitted_subjects": SUBJECT}}, [_spec()], set(),
     (("handler_admitted_subjects_invalid", handler_admission.HANDLER_ADMITTED_SUBJECTS_PROPERTY),)),
    ({"data_bus": {"handler_admitted_subjects": [SUBJECT, 5]}}, [_spec()], set(),
     (("handler_admitted_subjects_invalid", handler_admission.HANDLER_ADMITTED_SUBJECTS_PROPERTY),)),
])
def test_both_the_code_and_the_property_are_needed(props, specs, active, problems):
    assert handler_admission.resolve_handler_admission(specs, props) == (frozenset(active), problems)


def test_the_declaration_reaches_the_manifest_and_refuses_what_cannot_admit_itself():
    class App:
        @bundle_loader.data_bus_handler(subject=SUBJECT, admission="handler")
        async def handle(self, ctx, message):
            return None

        @bundle_loader.data_bus_handler(subject="plain")
        async def plain(self, ctx, message):
            return None

    specs = {spec.subject: spec.admission
             for spec in bundle_loader.discover_bundle_interface_manifest(App, bundle_id="b@1").data_bus_handlers}
    assert specs == {SUBJECT: "handler", "plain": "worker"}
    assert "handler" in bundle_loader.DATA_BUS_ADMISSION_MODES

    def sync_handler(self, ctx, message):
        return None

    async def async_handler(self, ctx, message):
        return None

    for options, target in (({"admission": "handler"}, sync_handler), ({"admission": "late"}, async_handler),
                            ({"admission": "handler", "delivery": "transient"}, async_handler)):
        with pytest.raises(ValueError):
            bundle_loader.data_bus_handler(subject=SUBJECT, **options)(target)


@pytest.mark.asyncio
async def test_the_property_reaches_the_worker_and_a_change_restarts_it(monkeypatch):
    from kdcube_ai_app.apps.chat.sdk.runtime import bundle_scheduler
    from kdcube_ai_app.infra.plugin import app_readiness, bundle_store

    started = []

    class _Worker:
        def __init__(self, **kwargs):
            started.append(kwargs["handler_admitted"])

        async def run(self):
            await asyncio.Event().wait()

        def stop(self):
            return None

    manifest = SimpleNamespace(data_bus_handlers=(_spec(),), allowed_roles=())
    props = {"data_bus": {"handler_admitted_subjects": [SUBJECT]}}
    monkeypatch.setattr(app_readiness.application_readiness_registry, "require_ready", lambda **kwargs: None)
    monkeypatch.setattr(worker_module, "pinned_snapshot_path", lambda *args, **kwargs: None)
    monkeypatch.setattr(worker_module, "load_bundle_manifest", lambda spec, bundle_id=None: manifest)
    monkeypatch.setattr(worker_module, "apply_bundle_overrides", lambda value, overrides: value)
    monkeypatch.setattr(worker_module, "DataBusBundleWorker", _Worker)
    monkeypatch.setattr(bundle_scheduler, "_make_headless_config", lambda **kwargs: object())

    async def get_bundle_props(redis, **scope):
        return props

    monkeypatch.setattr(bundle_store, "get_bundle_props", get_bundle_props)
    registry = SimpleNamespace(bundles={"b@1": SimpleNamespace(path="/b", module="entrypoint", singleton=False)})
    manager = worker_module.DataBusRuntimeManager(redis=object(), redis_url=None, tenant="t", project="p",
                                                  instance_id="i")
    try:
        await manager.reconcile(registry)
        await manager.reconcile(registry)
        assert started == [frozenset({SUBJECT})]
        props = {}
        await manager.reconcile(registry)
        assert started == [frozenset({SUBJECT}), frozenset()]
    finally:
        await manager.shutdown()
