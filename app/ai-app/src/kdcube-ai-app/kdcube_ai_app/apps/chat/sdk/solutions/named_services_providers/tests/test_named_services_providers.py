# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from kdcube_ai_app.apps.chat.sdk.events import EventSourceSubsystem
from kdcube_ai_app.apps.chat.sdk.infra.auth_context import PRINCIPAL_JOB, AuthContext, bind_auth_context
from kdcube_ai_app.apps.chat.sdk.infra.bundle_operations import (
    BundleNamedServiceResult,
    BundleOperationStreamResult,
    bind_bundle_named_service_caller,
    bind_bundle_operation_caller,
    bind_bundle_operation_stream_caller,
)
from kdcube_ai_app.apps.chat.sdk.runtime.http_ops import BundleStreamResponse
from kdcube_ai_app.apps.chat.sdk.protocol import (
    ExternalEventActor,
    ExternalEventMeta,
    ExternalEventPayload,
    ExternalEventRouting,
    ExternalEventUser,
)
from kdcube_ai_app.apps.chat.sdk.runtime.comm_ctx import bind_current_request_context
from kdcube_ai_app.apps.chat.sdk.runtime import comm_ctx as comm_ctx_mod
from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers import (
    NamedServiceAdmission,
    NamedServiceEndpoint,
    NamedServiceCanvasObjectResolver,
    NamedServiceClient,
    NamedServiceContext,
    NamedServiceDiscoveryEntry,
    NamedServiceProvider,
    NamedServiceProviderSpec,
    NamedServiceRegistry,
    NamedServiceRequest,
    NamedServiceResponse,
    NamedServiceSearchScope,
    RedisNamedServiceDiscovery,
    bind_named_service_discovery,
    call_named_service_endpoint,
    call_named_service_endpoint_stream,
    compose_named_service_react_instructions,
    connected_named_service_namespaces,
    dispatch_named_service_api_request,
    build_default_operations,
    extend_tool_specs_for_named_services,
    fetch_namespace_intros,
    named_service_agent_event_source_namespaces,
    named_service_agent_pull_namespaces,
    named_service_canvas_resolver_namespaces,
    named_service_provider,
    named_service_namespaces,
    render_named_service_namespace_roster,
    normalize_search_scopes,
    register_configured_named_service_artifact_rehosters,
    register_configured_named_service_canvas_resolvers,
    register_configured_named_service_event_sources,
)
import kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers.discovery as discovery_mod
import kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers.tools as named_service_client_tools
from kdcube_ai_app.apps.chat.sdk.solutions.canvas.events.resolver import CanvasObjectResolverRegistry


def _application_admission() -> NamedServiceAdmission:
    return NamedServiceAdmission.application(source="test.named_services")


@pytest.fixture(autouse=True)
def _isolate_native_admission(monkeypatch):
    async def _admission(*_args, **_kwargs):
        return _application_admission(), None

    monkeypatch.setattr(
        named_service_client_tools,
        "_agent_grant_admission",
        _admission,
    )


def _installed(monkeypatch, *bundle_ids):
    """Make the app registry the discovery consults name exactly these apps."""

    async def fake_load_registry(_redis, _tenant=None, _project=None):
        return SimpleNamespace(bundles={bundle_id: object() for bundle_id in bundle_ids})

    import kdcube_ai_app.infra.plugin.bundle_store as bundle_store

    monkeypatch.setattr(bundle_store, "load_registry", fake_load_registry)


class FakeDiscoveryRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.sets: dict[str, set[str]] = {}
        self.set_ex: dict[str, Any] = {}
        self.expire_calls: list[tuple[str, Any]] = []
        self.persist_calls: list[str] = []

    async def set(self, key, value, ex=None):
        self.values[str(key)] = value
        self.set_ex[str(key)] = ex
        return True

    async def get(self, key):
        return self.values.get(str(key))

    async def sadd(self, key, *values):
        bucket = self.sets.setdefault(str(key), set())
        before = len(bucket)
        for value in values:
            bucket.add(str(value))
        return len(bucket) - before

    async def smembers(self, key):
        return set(self.sets.get(str(key), set()))

    async def srem(self, key, *values):
        bucket = self.sets.setdefault(str(key), set())
        before = len(bucket)
        for value in values:
            bucket.discard(str(value))
        return before - len(bucket)

    async def delete(self, *keys):
        removed = 0
        for key in keys:
            key = str(key)
            removed += int(key in self.values)
            self.values.pop(key, None)
            self.set_ex.pop(key, None)
            self.sets.pop(key, None)
        return removed

    async def expire(self, key, seconds):
        self.expire_calls.append((str(key), seconds))
        return True

    async def persist(self, key):
        self.persist_calls.append(str(key))
        return True


class FakeComm:
    def __init__(self) -> None:
        self.deltas: list[dict[str, Any]] = []

    async def delta(self, **kwargs):
        self.deltas.append(dict(kwargs))


def _canonical_issue_object(ref: str = "task:issue:BUG-123", title: str = "Issue") -> dict[str, Any]:
    issue_id = ref.rsplit(":", 1)[-1]
    return {
        "schema": "kdcube.named_service.object.v1",
        "identity": {
            "object_ref": ref,
            "object_id": issue_id,
            "object_kind": "task.issue",
            "namespace": "task",
        },
        "meta": {
            "mime": "application/vnd.kdcube.task.issue+json;version=1",
            "revision": "",
        },
        "body": {
            "title": title,
            "description": "",
            "state": "open",
            "assignee": "",
            "tags": [],
            "attrs": {},
            "attachments": [],
        },
    }


def test_named_service_request_coerce_accepts_equivalent_request_object():
    class ForeignNamedServiceRequest:
        def to_dict(self):
            return {
                "schema": "kdcube.named_service.request.v1",
                "operation": "object.get",
                "namespace": "task",
                "object_ref": "task:issue:BUG-123",
                "payload": {
                    "object_kind": "task.issue",
                    "schema_view": "operation",
                    "schema_operation": "object.get",
                },
            }

    request = NamedServiceRequest.coerce(ForeignNamedServiceRequest())

    assert request.operation == "object.get"
    assert request.namespace == "task"
    assert request.object_ref == "task:issue:BUG-123"
    assert request.object_kind == "task.issue"
    assert request.schema_view == "operation"
    assert request.schema_operation == "object.get"


def test_named_service_response_coerce_accepts_equivalent_response_object():
    class ForeignNamedServiceResponse:
        def to_dict(self):
            return {
                "ok": True,
                "ret": {
                    "attrs": {
                        "namespace": "task",
                        "object_ref": "task:issue:BUG-123",
                    },
                    "object": _canonical_issue_object(),
                },
            }

    response = NamedServiceResponse.coerce(ForeignNamedServiceResponse())

    assert response.ok is True
    assert response.namespace == "task"
    assert response.object_ref == "task:issue:BUG-123"
    assert response.object["identity"]["object_ref"] == "task:issue:BUG-123"
    assert response.object["body"]["title"] == "Issue"


@named_service_provider(
    provider_id="task.issue",
    bundle_id="task-tracker@1-0",
    namespace="task",
    refs=("task:issue:*",),
    object_kinds=("task.issue",),
    operations=build_default_operations(("local", "api", "mcp", "data_bus")),
)
class TaskIssueProvider(NamedServiceProvider):
    async def provider_about(self, ctx, request):
        return {
            "ok": True,
            "ret": {
                "extra": {
                    "label": "Task issues",
                    "tenant": ctx.tenant,
                    "user_id": ctx.user_id,
                },
            },
        }

    async def object_search(self, ctx, request):
        return {
            "ok": True,
            "ret": {
                "items": [_canonical_issue_object(title=request.query)],
                "attrs": {"next_cursor": None, "namespace_seen": request.namespace},
            },
        }

    async def object_action(self, ctx, request):
        return {
            "ok": True,
            "ret": {
                "attrs": {"object_ref": request.object_ref},
                "ui_event": {
                    "type": "kdcube.ui.object.open.requested",
                    "target_surface": "task_tracker.issue_editor",
                    "object_ref": request.object_ref,
                    "params": {"issue_id": request.object_ref.rsplit("/", 1)[-1]},
                },
                "extra": {"actor": ctx.user_id, "action": request.action},
            },
        }

    async def block_produce(self, ctx, request):
        return {
            "ok": True,
            "ret": {
                "attrs": {"object_ref": request.object_ref},
                "extra": {
                    "blocks": [
                        {
                            "type": "named_service.object",
                            "event_source_id": "named_services.task",
                            "object_ref": request.object_ref,
                            "markdown": f"Task block for {request.object_ref}",
                        }
                    ]
                },
            },
        }


@pytest.mark.asyncio
async def test_client_routes_by_object_ref_and_preserves_context():
    registry = NamedServiceRegistry()
    registry.register(TaskIssueProvider())
    client = NamedServiceClient(
        registry,
        context=NamedServiceContext(tenant="t", project="p", user_id="u1", roles=("kdcube:role:operator",)),
    )

    response = await client.action(object_ref="task:issue:BUG-123", action="open")

    assert response.ok is True
    assert response.provider["provider_id"] == "task.issue"
    assert response.namespace == "task"
    assert response.ui_event["target_surface"] == "task_tracker.issue_editor"
    assert response.extra["actor"] == "u1"


@pytest.mark.asyncio
async def test_client_can_hydrate_context_from_current_request():
    registry = NamedServiceRegistry()
    registry.register(TaskIssueProvider())
    payload = ExternalEventPayload(
        meta=ExternalEventMeta(task_id="req-1", created_at=1.0),
        routing=ExternalEventRouting(bundle_id="task-tracker@1-0", session_id="session-1"),
        actor=ExternalEventActor(tenant_id="tenant-a", project_id="project-a"),
        user=ExternalEventUser(user_type="registered", user_id="user-1"),
    )

    with bind_current_request_context(payload):
        client = NamedServiceClient.from_current_request(registry)
        response = await client.about(namespace="task")

    assert response.ok is True
    assert response.extra["tenant"] == "tenant-a"
    assert response.extra["user_id"] == "user-1"


@pytest.mark.asyncio
async def test_api_transport_dispatches_through_local_loop_with_bound_context():
    registry = NamedServiceRegistry()
    registry.register(TaskIssueProvider())
    payload = ExternalEventPayload(
        meta=ExternalEventMeta(task_id="req-1", created_at=1.0),
        routing=ExternalEventRouting(bundle_id="task-tracker@1-0", session_id="session-1"),
        actor=ExternalEventActor(tenant_id="tenant-a", project_id="project-a"),
        user=ExternalEventUser(user_type="registered", user_id="api-user"),
    )

    with bind_current_request_context(payload):
        response = await dispatch_named_service_api_request(
            registry,
            {
                "operation": "provider.about",
                "namespace": "task",
            },
        )

    assert response["ok"] is True
    assert response["ret"]["extra"]["tenant"] == "tenant-a"
    assert response["ret"]["extra"]["user_id"] == "api-user"


@pytest.mark.asyncio
async def test_api_transport_accepts_wrapped_request_payload():
    registry = NamedServiceRegistry()
    registry.register(TaskIssueProvider())

    response = await dispatch_named_service_api_request(
        registry,
        {
            "data": {
                "operation": "object.action",
                "object_ref": "task:issue:BUG-123",
                "action": "open",
            }
        },
        auth_context=AuthContext.from_mapping(
            {
                "tenant": "tenant-a",
                "project": "project-a",
                "user_id": "api-user",
            }
        ),
    )

    assert response["ok"] is True
    assert response["ret"]["ui_event"]["target_surface"] == "task_tracker.issue_editor"
    assert response["ret"]["extra"]["actor"] == "api-user"


@pytest.mark.asyncio
async def test_api_endpoint_client_calls_bound_bundle_operation_and_unwraps_response():
    async def _caller(call):
        assert call.bundle_id == "task-tracker@1-0"
        assert call.operation == "named_service"
        assert call.route == "operations"
        assert call.data["operation"] == "provider.about"
        assert call.data["provider"] == "task.issue"
        assert call.data["namespace"] == "task"
        return {
            "named_service": {
                "ok": True,
                "ret": {
                    "attrs": {
                        "provider": {"provider_id": "task.issue"},
                        "namespace": "task",
                    },
                    "extra": {"label": "Task issues"},
                },
            }
        }

    endpoint = NamedServiceEndpoint(
        transport="bundle_operation",
        bundle_id="task-tracker@1-0",
        provider="task.issue",
        namespace="task",
    )

    with bind_bundle_operation_caller(_caller):
        response = await call_named_service_endpoint(
            endpoint,
            NamedServiceRequest(operation="provider.about"),
            admission=_application_admission(),
        )

    assert response.ok is True
    assert response.provider == {"provider_id": "task.issue"}
    assert response.namespace == "task"
    assert response.extra == {"label": "Task issues"}


@pytest.mark.asyncio
async def test_endpoint_defaults_to_direct_bundle_registry_when_bound():
    operation_calls: list[Any] = []

    async def _named_service_caller(call):
        assert call.bundle_id == "task-tracker@1-0"
        assert call.registry_method == "named_services"
        assert call.request.operation == "provider.about"
        return BundleNamedServiceResult(
            NamedServiceResponse.ok_response(
                provider={"provider_id": "task.issue"},
                namespace="task",
                extra={"transport": "bundle_registry"},
            )
        )

    async def _operation_caller(call):
        operation_calls.append(call)
        return {}

    endpoint = NamedServiceEndpoint(
        bundle_id="task-tracker@1-0",
        provider="task.issue",
        namespace="task",
    )

    with bind_bundle_named_service_caller(_named_service_caller), bind_bundle_operation_caller(_operation_caller):
        response = await call_named_service_endpoint(
            endpoint,
            NamedServiceRequest(operation="provider.about"),
            admission=_application_admission(),
        )

    assert response.ok is True
    assert response.extra == {"transport": "bundle_registry"}
    assert operation_calls == []


@pytest.mark.asyncio
async def test_bundle_registry_endpoint_accepts_equivalent_response_object():
    class ForeignNamedServiceResponse:
        def to_dict(self):
            return {
                "ok": True,
                "ret": {
                    "attrs": {
                        "provider": {"provider_id": "task.issue"},
                        "namespace": "task",
                        "object_ref": "task:issue:BUG-123",
                    },
                    "object": _canonical_issue_object(),
                },
            }

    async def _named_service_caller(call):
        assert call.bundle_id == "task-tracker@1-0"
        assert call.request.operation == "object.get"
        return BundleNamedServiceResult(ForeignNamedServiceResponse())

    endpoint = NamedServiceEndpoint(
        bundle_id="task-tracker@1-0",
        provider="task.issue",
        namespace="task",
    )

    with bind_bundle_named_service_caller(_named_service_caller):
        response = await call_named_service_endpoint(
            endpoint,
            NamedServiceRequest(operation="object.get", namespace="task", object_ref="task:issue:BUG-123"),
            admission=_application_admission(),
        )

    assert response.ok is True
    assert response.provider == {"provider_id": "task.issue"}
    assert response.namespace == "task"
    assert response.object_ref == "task:issue:BUG-123"
    assert response.object["identity"]["object_ref"] == "task:issue:BUG-123"
    assert response.object["body"]["title"] == "Issue"


@pytest.mark.asyncio
async def test_discovery_routes_one_namespace_to_multiple_provider_bundles_by_operation_and_ref(monkeypatch):
    _installed(monkeypatch, "task-crud@1-0", "task-files@1-0")
    redis = FakeDiscoveryRedis()
    discovery = RedisNamedServiceDiscovery(redis, tenant="tenant-a", project="project-a")
    await discovery.register_provider(
        NamedServiceProviderSpec(
            provider_id="task.issue.crud",
            bundle_id="task-crud@1-0",
            namespace="task",
            refs=("task:issue:*",),
            object_kinds=("task.issue",),
            operations={"object.get": {"transports": ["local"]}},
        ),
        bundle_id="task-crud@1-0",
    )
    await discovery.register_provider(
        NamedServiceProviderSpec(
            provider_id="task.attachment.bytes",
            bundle_id="task-files@1-0",
            namespace="task",
            refs=("task:issue:attachment:*/attachments/*",),
            object_kinds=("task.attachment",),
            operations={"object.get": {"transports": ["local"]}},
        ),
        bundle_id="task-files@1-0",
    )
    calls: list[tuple[str, str, str]] = []

    async def _named_service_caller(call):
        calls.append((call.bundle_id, call.request.operation, call.request.object_ref or ""))
        return BundleNamedServiceResult(
            NamedServiceResponse.ok_response(
                provider={"provider_id": call.request.provider},
                namespace=call.request.namespace,
                object_ref=call.request.object_ref,
                extra={"bundle": call.bundle_id},
            )
        )

    endpoint = NamedServiceEndpoint(namespace="task")
    with bind_named_service_discovery(discovery), bind_bundle_named_service_caller(_named_service_caller):
        issue = await call_named_service_endpoint(
            endpoint,
            NamedServiceRequest(operation="object.get", namespace="task", object_ref="task:issue:BUG-123"),
            admission=_application_admission(),
        )
        attachment = await call_named_service_endpoint(
            endpoint,
            NamedServiceRequest(
                operation="object.get",
                namespace="task",
                object_ref="task:issue:attachment:BUG-123/attachments/a1/v000001/evidence.md",
                payload={"object_kind": "task.attachment"},
            ),
            admission=_application_admission(),
        )

    assert issue.ok is True
    assert issue.extra["bundle"] == "task-crud@1-0"
    assert attachment.ok is True
    assert attachment.extra["bundle"] == "task-files@1-0"
    assert calls == [
        ("task-crud@1-0", "object.get", "task:issue:BUG-123"),
        ("task-files@1-0", "object.get", "task:issue:attachment:BUG-123/attachments/a1/v000001/evidence.md"),
    ]


@pytest.mark.asyncio
async def test_discovery_ignores_provider_payload_kind_when_routing_object_upsert(monkeypatch):
    _installed(monkeypatch, "workspace@1-0")
    redis = FakeDiscoveryRedis()
    discovery = RedisNamedServiceDiscovery(redis, tenant="tenant-a", project="project-a")
    await discovery.register_provider(
        NamedServiceProviderSpec(
            provider_id="sdk.memory",
            bundle_id="workspace@1-0",
            namespace="mem",
            refs=("mem:record:*",),
            object_kinds=("memory.record",),
            operations={"object.upsert": {"transports": ["local"]}},
        ),
        bundle_id="workspace@1-0",
    )

    entry = await discovery.resolve(
        NamedServiceRequest(
            operation="object.upsert",
            namespace="mem",
            object_ref="mem:record:mem_1",
            object={
                "memory": "Use matplotlib PNGs for Apple Numbers-safe charts.",
                "kind": "rule",
            },
        )
    )

    assert entry is not None
    assert entry.spec.provider_id == "sdk.memory"


@pytest.mark.asyncio
async def test_discovery_registration_is_persistent_by_default():
    redis = FakeDiscoveryRedis()
    discovery = RedisNamedServiceDiscovery(redis, tenant="tenant-a", project="project-a")

    await discovery.register_provider(
        NamedServiceProviderSpec(
            provider_id="task.issue",
            bundle_id="task-tracker@1-0",
            namespace="task",
            refs=("task:issue:*",),
            operations={"provider.about": {"transports": ["local"]}},
        ),
        bundle_id="task-tracker@1-0",
    )

    provider_key = "kdcube:named_services:tenant-a:project-a:provider:task-tracker@1-0::task.issue"
    assert redis.set_ex[provider_key] is None
    assert redis.expire_calls == []
    assert "kdcube:named_services:tenant-a:project-a:providers" in redis.persist_calls
    assert "kdcube:named_services:tenant-a:project-a:namespace:task" in redis.persist_calls


@pytest.mark.asyncio
async def test_discovery_registry_withdraws_only_removed_providers_for_that_bundle():
    redis = FakeDiscoveryRedis()
    discovery = RedisNamedServiceDiscovery(redis, tenant="tenant-a", project="project-a")

    task_registry = NamedServiceRegistry()
    task_registry.register(
        NamedServiceProvider(
            NamedServiceProviderSpec(
                provider_id="task.issue",
                namespace="task",
                operations={"object.search": {"transports": ["local"]}},
            )
        )
    )
    task_registry.register(
        NamedServiceProvider(
            NamedServiceProviderSpec(
                provider_id="sdk.memory",
                namespace="mem",
                operations={"object.search": {"transports": ["local"]}},
            )
        )
    )
    memory_registry = NamedServiceRegistry()
    memory_registry.register(
        NamedServiceProvider(
            NamedServiceProviderSpec(
                provider_id="sdk.memory",
                namespace="mem",
                operations={"object.search": {"transports": ["local"]}},
            )
        )
    )

    await discovery.register_registry(task_registry, bundle_id="task-tracker@1-0")
    await discovery.register_registry(memory_registry, bundle_id="user-memories@2026-06-26")

    task_only_registry = NamedServiceRegistry()
    task_only_registry.register(
        NamedServiceProvider(
            NamedServiceProviderSpec(
                provider_id="task.issue",
                namespace="task",
                operations={"object.search": {"transports": ["local"]}},
            )
        )
    )
    await discovery.register_registry(task_only_registry, bundle_id="task-tracker@1-0")

    base = "kdcube:named_services:tenant-a:project-a"
    task_key = f"{base}:provider:task-tracker@1-0::task.issue"
    withdrawn_memory_key = f"{base}:provider:task-tracker@1-0::sdk.memory"
    canonical_memory_key = f"{base}:provider:user-memories@2026-06-26::sdk.memory"

    assert withdrawn_memory_key not in redis.values
    assert withdrawn_memory_key not in redis.sets[f"{base}:providers"]
    assert withdrawn_memory_key not in redis.sets[f"{base}:namespace:mem"]
    assert task_key in redis.sets[f"{base}:providers"]
    assert canonical_memory_key in redis.sets[f"{base}:providers"]
    assert canonical_memory_key in redis.sets[f"{base}:namespace:mem"]


@pytest.mark.asyncio
async def test_discovery_registry_removes_old_namespace_membership_on_provider_update():
    redis = FakeDiscoveryRedis()
    discovery = RedisNamedServiceDiscovery(redis, tenant="tenant-a", project="project-a")

    await discovery.register_provider(
        NamedServiceProviderSpec(
            provider_id="documents",
            namespace="legacy",
            operations={"object.search": {"transports": ["local"]}},
        ),
        bundle_id="documents@1-0",
    )
    await discovery.register_provider(
        NamedServiceProviderSpec(
            provider_id="documents",
            namespace="docs",
            operations={"object.search": {"transports": ["local"]}},
        ),
        bundle_id="documents@1-0",
    )

    base = "kdcube:named_services:tenant-a:project-a"
    provider_key = f"{base}:provider:documents@1-0::documents"
    assert provider_key not in redis.sets[f"{base}:namespace:legacy"]
    assert provider_key in redis.sets[f"{base}:namespace:docs"]


def _canvas_spec(bundle_id: str) -> NamedServiceProviderSpec:
    return NamedServiceProviderSpec(
        provider_id="sdk.canvas.pins",
        bundle_id=bundle_id,
        namespace="cnv",
        operations={"object.search": {"transports": ["local"]}},
    )


@pytest.mark.asyncio
async def test_a_renamed_apps_record_never_shadows_the_live_provider(monkeypatch):
    """The surfaced case: the record of an app renamed to "workspace" tied with the live record and won by key order."""
    redis = FakeDiscoveryRedis()
    discovery = RedisNamedServiceDiscovery(redis, tenant="tenant-a", project="project-a")
    await discovery.register_provider(_canvas_spec("versatile@2026-03-31-13-36"), bundle_id="versatile@2026-03-31-13-36")
    await discovery.register_provider(_canvas_spec("workspace@2026-03-31-13-36"), bundle_id="workspace@2026-03-31-13-36")
    _installed(monkeypatch, "workspace@2026-03-31-13-36", "deployed-app@1-0")

    entry = await discovery.resolve(NamedServiceRequest(operation="object.search", namespace="cnv"), namespace="cnv")

    assert entry is not None and entry.endpoint["bundle_id"] == "workspace@2026-03-31-13-36"
    # resolve only skips it; the next registration pass removes it
    stale_key = "kdcube:named_services:tenant-a:project-a:provider:versatile@2026-03-31-13-36::sdk.canvas.pins"
    assert stale_key in redis.values
    assert await discovery.prune_withdrawn_apps() == ["versatile@2026-03-31-13-36::sdk.canvas.pins"]
    assert stale_key not in redis.values
    assert stale_key not in redis.sets["kdcube:named_services:tenant-a:project-a:namespace:cnv"]
    assert stale_key not in redis.sets["kdcube:named_services:tenant-a:project-a:providers"]


@pytest.mark.asyncio
async def test_registration_prunes_records_of_apps_no_longer_installed(monkeypatch):
    redis = FakeDiscoveryRedis()
    discovery = RedisNamedServiceDiscovery(redis, tenant="tenant-a", project="project-a")
    await discovery.register_provider(_canvas_spec("versatile@2026-03-31-13-36"), bundle_id="versatile@2026-03-31-13-36")
    _installed(monkeypatch, "workspace@2026-03-31-13-36", "deployed-app@1-0")

    registry = NamedServiceRegistry()
    registry.register(NamedServiceProvider(_canvas_spec("workspace@2026-03-31-13-36")))
    await discovery.register_registry(registry, bundle_id="workspace@2026-03-31-13-36")

    keys = sorted(redis.sets["kdcube:named_services:tenant-a:project-a:providers"])
    assert keys == ["kdcube:named_services:tenant-a:project-a:provider:workspace@2026-03-31-13-36::sdk.canvas.pins"]


@pytest.mark.asyncio
async def test_a_registering_app_never_prunes_its_own_records(monkeypatch):
    """An app loaded by a path the registry does not list still keeps what it registers."""
    redis = FakeDiscoveryRedis()
    discovery = RedisNamedServiceDiscovery(redis, tenant="tenant-a", project="project-a")
    _installed(monkeypatch, "workspace@2026-03-31-13-36", "deployed-app@1-0")

    registry = NamedServiceRegistry()
    registry.register(NamedServiceProvider(_canvas_spec("unlisted@1-0")))
    await discovery.register_registry(registry, bundle_id="unlisted@1-0")

    entries = await discovery.providers(namespace="cnv")
    assert [entry.endpoint["bundle_id"] for entry in entries] == ["unlisted@1-0"]


@pytest.mark.asyncio
async def test_an_unreadable_or_empty_registry_removes_nothing(monkeypatch):
    redis = FakeDiscoveryRedis()
    discovery = RedisNamedServiceDiscovery(redis, tenant="tenant-a", project="project-a")
    await discovery.register_provider(_canvas_spec("workspace@2026-03-31-13-36"), bundle_id="workspace@2026-03-31-13-36")

    import kdcube_ai_app.infra.plugin.bundle_store as bundle_store

    async def broken(*_args, **_kwargs):
        raise RuntimeError("registry unavailable")

    monkeypatch.setattr(bundle_store, "load_registry", broken)
    assert await discovery.prune_withdrawn_apps() == []
    _installed(monkeypatch)  # an empty registry
    assert await discovery.prune_withdrawn_apps() == []
    entry = await discovery.resolve(NamedServiceRequest(operation="object.search", namespace="cnv"), namespace="cnv")
    assert entry is not None and entry.endpoint["bundle_id"] == "workspace@2026-03-31-13-36"


@pytest.mark.asyncio
async def test_a_registry_without_deployed_apps_prunes_and_skips_nothing(monkeypatch):
    """load_registry always merges the example apps and kdcube.admin; built with the real
    merge on an empty registry, that is still "unknown", so nothing is skipped or pruned."""
    import kdcube_ai_app.infra.plugin.bundle_store as bundle_store

    reg, _ = bundle_store._merge_example_bundles(bundle_store.BundlesRegistry())
    reg = bundle_store._ensure_admin_bundle(reg)
    assert reg.bundles, "the merge always adds at least kdcube.admin"

    async def merged_only(_redis, _tenant=None, _project=None):
        return reg

    monkeypatch.setattr(bundle_store, "load_registry", merged_only)
    redis = FakeDiscoveryRedis()
    discovery = RedisNamedServiceDiscovery(redis, tenant="tenant-a", project="project-a")
    await discovery.register_provider(_canvas_spec("problem-board@1-0"), bundle_id="problem-board@1-0")

    assert await discovery._installed_bundle_ids() is None
    registry = NamedServiceRegistry()
    registry.register(NamedServiceProvider(_canvas_spec("workspace@2026-03-31-13-36")))
    await discovery.register_registry(registry, bundle_id="workspace@2026-03-31-13-36")
    bundles = sorted(entry.endpoint["bundle_id"] for entry in await discovery.providers(namespace="cnv"))
    assert "problem-board@1-0" in bundles
    entry = await discovery.resolve(NamedServiceRequest(operation="object.search", namespace="cnv"), namespace="cnv")
    assert entry is not None


@pytest.mark.asyncio
async def test_a_record_served_by_another_transport_is_never_pruned(monkeypatch):
    redis = FakeDiscoveryRedis()
    discovery = RedisNamedServiceDiscovery(redis, tenant="tenant-a", project="project-a")
    await discovery.register_provider(
        _canvas_spec("remote@1-0"), bundle_id="remote@1-0", transport="mcp", endpoint={"url": "https://provider.example/mcp"}
    )
    _installed(monkeypatch, "workspace@2026-03-31-13-36", "deployed-app@1-0")

    assert await discovery.prune_withdrawn_apps() == []


def test_discovery_context_is_portable_through_comm_ctx(monkeypatch):
    redis = FakeDiscoveryRedis()
    discovery = RedisNamedServiceDiscovery(redis, tenant="tenant-a", project="project-a")

    with bind_named_service_discovery(discovery):
        snapshot = comm_ctx_mod.snapshot_ctxvars()

    try:
        comm_ctx_mod.restore_ctxvars(snapshot)
        monkeypatch.setattr(discovery_mod, "_redis_client_from_settings", lambda: redis)

        restored = discovery_mod.get_current_named_service_discovery()

        assert isinstance(restored, RedisNamedServiceDiscovery)
        assert restored.redis is redis
        assert restored.tenant == "tenant-a"
        assert restored.project == "project-a"
    finally:
        discovery_mod._DISCOVERY_CV.set(discovery_mod._DISCOVERY_UNSET)
        comm_ctx_mod.set_current_named_service_discovery_context({})


def test_discovery_reconstructs_from_restored_request_context(monkeypatch):
    redis = FakeDiscoveryRedis()
    prior_context = comm_ctx_mod.snapshot_ctxvars()
    request_context = ExternalEventPayload(
        meta=ExternalEventMeta(task_id="req-1", created_at=1.0),
        routing=ExternalEventRouting(bundle_id="workspace@1-0", session_id="session-1"),
        actor=ExternalEventActor(tenant_id="tenant-a", project_id="project-a"),
        user=ExternalEventUser(user_type="registered", user_id="user-1"),
    )

    try:
        comm_ctx_mod.restore_ctxvars({
            "REQUEST_CONTEXT": request_context.model_dump(),
            "BUNDLE_ID": "workspace@1-0",
            "BUNDLE_CALL_CONTEXT": {},
        })
        monkeypatch.setattr(discovery_mod, "_redis_client_from_settings", lambda: redis)

        restored = discovery_mod.get_current_named_service_discovery()

        assert isinstance(restored, RedisNamedServiceDiscovery)
        assert restored.redis is redis
        assert restored.tenant == "tenant-a"
        assert restored.project == "project-a"
    finally:
        discovery_mod._DISCOVERY_CV.set(discovery_mod._DISCOVERY_UNSET)
        comm_ctx_mod.restore_ctxvars(prior_context)


@pytest.mark.asyncio
async def test_discovery_backed_client_tools_do_not_require_provider_config():
    redis = FakeDiscoveryRedis()
    discovery = RedisNamedServiceDiscovery(redis, tenant="tenant-a", project="project-a")
    await discovery.register_provider(
        NamedServiceProviderSpec(
            provider_id="task.issue",
            bundle_id="task-tracker@1-0",
            namespace="task",
            refs=("task:issue:*",),
            object_kinds=("task.issue",),
            operations={
                "provider.about": {"transports": ["local"]},
                "object.schema": {"transports": ["local"]},
            },
        ),
        bundle_id="task-tracker@1-0",
    )
    props = {
        "named_services": {
            "namespaces": {
                "task": {
                    "clients": {
                        "main": {
                            "tools": {
                                "allowed_operations": ["provider.about", "object.schema"],
                            },
                        },
                    },
                }
            },
        }
    }
    calls = []

    async def _named_service_caller(call):
        calls.append(call)
        assert call.bundle_id == "task-tracker@1-0"
        return BundleNamedServiceResult(
            NamedServiceResponse.ok_response(
                provider={"provider_id": call.request.provider},
                namespace=call.request.namespace,
                extra={"operation": call.request.operation},
            )
        )

    named_service_client_tools.bind_registry({"bundle_props": props, "client_id": "main"})
    with bind_named_service_discovery(discovery), bind_bundle_named_service_caller(_named_service_caller):
        about = await named_service_client_tools.provider_about(namespace="task")
        schema = await named_service_client_tools.object_schema(namespace="task", object_kind="task.issue")

    assert about["ok"] is True
    assert about["ret"]["extra"]["operation"] == "provider.about"
    assert schema["ok"] is True
    assert schema["ret"]["extra"]["operation"] == "object.schema"
    assert [call.request.operation for call in calls] == ["provider.about", "object.schema"]


@pytest.mark.asyncio
async def test_endpoint_streams_direct_bundle_registry_bytes_when_bound():
    async def _chunks():
        yield b"one"
        yield b"two"

    async def _named_service_caller(call):
        assert call.bundle_id == "task-tracker@1-0"
        assert call.request.operation == "object.get"
        assert call.request.response_mode == "stream"
        return BundleNamedServiceResult(
            BundleStreamResponse(
                chunks=_chunks(),
                filename="evidence.md",
                media_type="text/markdown",
                response=NamedServiceResponse.ok_response(
                    namespace="task",
                    object_ref="task:issue:attachment:BUG-123/attachments/ta_1/v000001/evidence.md",
                ).to_dict(),
            )
        )

    endpoint = NamedServiceEndpoint(
        bundle_id="task-tracker@1-0",
        provider="task.issue",
        namespace="task",
    )

    with bind_bundle_named_service_caller(_named_service_caller):
        result = await call_named_service_endpoint_stream(
            endpoint,
            NamedServiceRequest(
                operation="object.get",
                object_ref="task:issue:attachment:BUG-123/attachments/ta_1/v000001/evidence.md",
            ),
            admission=_application_admission(),
        )

    data = b""
    async for chunk in result.chunks:
        data += chunk
    assert data == b"onetwo"
    assert result.filename == "evidence.md"
    assert result.media_type == "text/markdown"
    assert result.response.ok is True
    assert result.response.object_ref == "task:issue:attachment:BUG-123/attachments/ta_1/v000001/evidence.md"


@pytest.mark.asyncio
async def test_canvas_resolver_maps_named_service_object_action():
    async def _caller(call):
        assert call.data["operation"] == "object.action"
        assert call.data["object_ref"] == "task:issue:BUG-123"
        assert call.data["action"] == "open"
        assert call.data["context"]["source"] == "canvas.object_action"
        return {
            "named_service": {
                "ok": True,
                "ret": {
                    "attrs": {
                        "provider": {"provider_id": "task.issue"},
                        "namespace": "task",
                        "object_ref": "task:issue:BUG-123",
                    },
                    "object": _canonical_issue_object(title="Broken auth flow"),
                    "ui_event": {
                        "type": "kdcube.ui.object.open.requested",
                        "target_surface": "task_tracker.issue_editor",
                        "object_ref": "task:issue:BUG-123",
                    },
                    "extra": {"action": "open"},
                },
            }
        }

    resolver = NamedServiceCanvasObjectResolver(
        namespace="task",
        endpoint=NamedServiceEndpoint(
            transport="bundle_operation",
            bundle_id="task-tracker@1-0",
            provider="task.issue",
            namespace="task",
        ),
    )

    with bind_bundle_operation_caller(_caller):
        result = await resolver.object_action(
            {"object_ref": "task:issue:BUG-123"},
            user_id="user-1",
            action="open",
        )

    assert result["ok"] is True
    assert result["resolver"] == "named_service.task.issue"
    assert result["resolver_status"] == "configured"
    assert result["title"] == "Broken auth flow"
    assert result["ui_event"]["target_surface"] == "task_tracker.issue_editor"


@pytest.mark.asyncio
async def test_configured_canvas_resolver_helper_registers_namespace_resolver():
    async def _caller(call):
        assert call.tenant == "tenant-a"
        assert call.project == "project-a"
        assert call.bundle_id == "task-tracker@1-0"
        assert call.data["provider"] == "task.issue"
        return {
            "named_service": {
                "ok": True,
                "ret": {
                    "attrs": {
                        "namespace": "task",
                        "object_ref": call.data["object_ref"],
                    },
                    "object": _canonical_issue_object(ref=call.data["object_ref"], title="Registered from config"),
                    "extra": {"title": "Registered from config"},
                },
            }
        }

    registry = CanvasObjectResolverRegistry()
    count = register_configured_named_service_canvas_resolvers(
        registry,
        tenant="tenant-a",
        project="project-a",
        namespaces={
            "task": {
                "clients": {
                    "canvas": {
                        "resolver": {
                            "enabled": True,
                        },
                    },
                },
                "providers": [
                    {
                        "transport": "bundle_operation",
                        "bundle_id": "task-tracker@1-0",
                        "provider": "task.issue",
                        "operations": ["object.action"],
                    }
                ],
            }
        },
    )

    assert count == 1
    with bind_bundle_operation_caller(_caller):
        result = await registry.object_action(
            {"object_ref": "task:issue:BUG-123", "action": "preview"},
            user_id="user-1",
        )

    assert result["ok"] is True
    assert result["resolver"] == "named_service.task"
    assert result["title"] == "Registered from config"


def test_configured_canvas_resolver_helper_requires_canvas_resolver_enabled():
    registry = CanvasObjectResolverRegistry()

    count = register_configured_named_service_canvas_resolvers(
        registry,
        tenant="tenant-a",
        project="project-a",
        namespaces={
            "task": {
                "clients": {
                    "default_client": {
                        "tools": {
                            "allowed_operations": ["object.action"],
                        },
                    },
                },
            }
        },
    )

    assert count == 0


def test_as_consumer_surface_selects_agent_event_pull_and_canvas_namespaces():
    props = {
        "surfaces": {
            "as_consumer": {
                "agents": {
                    "main": {
                        "tools": [
                            {
                                "kind": "named_service",
                                "alias": "named_services",
                                "namespaces": {
                                    "task": {
                                        "allowed": [
                                            "provider.about",
                                            "object.search",
                                            "object.schema",
                                            "object.upsert",
                                            "object.delete",
                                        ],
                                    },
                                    "sheets": {
                                        "allowed": [
                                            "provider.about",
                                            "object.search",
                                            "object.get",
                                        ],
                                    },
                                },
                            },
                        ],
                        "event_sources": [
                            {
                                "kind": "named_service",
                                "namespace": "task",
                                "enabled": True,
                                "policies": {
                                    "block_production": {"mode": "provider", "operation": "block.produce"},
                                    "pull": {
                                        "mode": "provider",
                                        "operation": "object.get",
                                    },
                                },
                            },
                            {
                                "kind": "named_service",
                                "namespace": "memo",
                                "enabled": True,
                                "policies": {
                                    "block_production": {"mode": "default"},
                                    "pull": {"mode": "default"},
                                },
                            },
                            {
                                "kind": "named_service",
                                "namespace": "sheets",
                                "enabled": True,
                                "policies": {
                                    "block_production": {
                                        "mode": "provider",
                                        "operation": "block.produce",
                                    },
                                    "pull": {"mode": "provider", "operation": "object.get"},
                                },
                            },
                        ],
                    },
                },
                "ui": {
                    "canvas": {
                        "resolvers": [
                            {
                                "kind": "named_service",
                                "namespace": "task",
                                "enabled": True,
                                "allowed": ["object.resolve", "object.action"],
                            },
                        ],
                    },
                },
            },
        },
    }

    assert list(
        named_service_agent_event_source_namespaces(
            props,
            client_id="default.react.agent",
        )
    ) == ["task", "sheets"]
    assert list(
        named_service_agent_pull_namespaces(
            props,
            client_id="default.react.agent",
        )
    ) == ["task", "sheets"]
    canvas_namespaces = named_service_canvas_resolver_namespaces(props)
    assert list(canvas_namespaces) == ["task"]
    assert canvas_namespaces["task"]["clients"]["canvas"]["resolver"]["enabled"] is True
    assert canvas_namespaces["task"]["clients"]["canvas"]["resolver"]["allowed_operations"] == [
        "object.resolve",
        "object.action",
    ]


@pytest.mark.asyncio
async def test_configured_canvas_resolver_delegates_capabilities_to_provider():
    calls = []

    async def _caller(call):
        calls.append(call)
        assert call.data["operation"] == "object.resolve"
        assert call.data["action"] == "capabilities"
        assert call.data["context"]["source"] == "canvas.object_resolve"
        return {
            "named_service": {
                "ok": True,
                "ret": {
                    "attrs": {
                        "namespace": "task",
                        "object_ref": call.data["object_ref"],
                        "capabilities": {"preview": True, "open": True, "download": False},
                    },
                },
            }
        }

    registry = CanvasObjectResolverRegistry()
    count = register_configured_named_service_canvas_resolvers(
        registry,
        tenant="tenant-a",
        project="project-a",
        namespaces={
            "task": {
                "clients": {
                    "canvas": {
                        "resolver": {
                            "enabled": True,
                            "allowed_operations": ["object.resolve", "object.action"],
                        },
                    },
                },
                "providers": [
                    {
                        "transport": "bundle_operation",
                        "bundle_id": "task-tracker@1-0",
                        "provider": "task.issue",
                        "operations": ["object.resolve", "object.action"],
                    }
                ],
            }
        },
    )

    assert count == 1
    with bind_bundle_operation_caller(_caller):
        result = await registry.object_action(
            {"object_ref": "task:issue:BUG-123", "action": "capabilities"},
            user_id="user-1",
        )

    assert calls
    assert result["ok"] is True
    assert result["capabilities"]["open"] is True


@pytest.mark.asyncio
async def test_configured_canvas_resolver_promotes_provider_download_fields():
    async def _caller(call):
        assert call.data["operation"] == "object.action"
        assert call.data["action"] == "download"
        return {
            "named_service": {
                "ok": True,
                "ret": {
                    "attrs": {
                        "namespace": "task",
                        "object_ref": call.data["object_ref"],
                        "capabilities": {"preview": True, "open": True, "download": True},
                    },
                    "object": {
                        "identity": {
                            "object_ref": call.data["object_ref"],
                            "object_kind": "task.attachment",
                            "namespace": "task",
                        },
                        "body": {
                            "filename": "provider-object-body-is-not-a-canvas-contract.md",
                            "mime": "text/markdown",
                        },
                    },
                    "extra": {
                        "download_url": "/api/integrations/bundles/tenant-a/project-a/task-tracker%401-0/operations/issue_attachment_download?object_ref=task%3Aissue%3Aattachment%3ABUG-123%2Fattachments%2Fta_1%2Fv000001%2Fevidence.md",
                        "title": "evidence.md",
                        "filename": "evidence.md",
                        "mime": "text/markdown",
                        "size_bytes": 11,
                    },
                },
            }
        }

    registry = CanvasObjectResolverRegistry()
    register_configured_named_service_canvas_resolvers(
        registry,
        tenant="tenant-a",
        project="project-a",
        namespaces={
            "task": {
                "clients": {
                    "canvas": {
                        "resolver": {
                            "enabled": True,
                        },
                    },
                },
                "providers": [
                    {
                        "transport": "bundle_operation",
                        "bundle_id": "task-tracker@1-0",
                        "provider": "task.issue",
                        "operations": ["object.action"],
                    }
                ],
            }
        },
    )

    with bind_bundle_operation_caller(_caller):
        result = await registry.object_action(
            {
                "object_ref": "task:issue:attachment:BUG-123/attachments/ta_1/v000001/evidence.md",
                "action": "download",
            },
            user_id="user-1",
        )

    assert result["ok"] is True
    assert result["download_url"].startswith("/api/integrations/bundles/tenant-a/project-a/")
    assert result["filename"] == "evidence.md"
    assert result["mime"] == "text/markdown"
    assert result["title"] == "evidence.md"
    assert "object_kind" not in result
    assert result["capabilities"]["download"] is True


@pytest.mark.asyncio
async def test_configured_artifact_rehoster_streams_named_service_bytes(tmp_path):
    async def _chunks():
        yield b"alpha"
        yield b"beta"

    async def _stream_caller(call):
        assert call.bundle_id == "task-tracker@1-0"
        assert call.operation == "named_service"
        assert call.data["operation"] == "object.get"
        assert call.data["response_mode"] == "stream"
        assert call.data["context"]["source"] == "react.pull"
        assert call.data["context"]["materialize"] is True
        assert call.data["object_ref"] == "task:issue:attachment:BUG-123/attachments/ta_1/v000001/evidence.md"
        return BundleOperationStreamResult(
            chunks=_chunks(),
            filename="evidence.md",
            media_type="text/markdown",
            response=NamedServiceResponse.ok_response(
                namespace="task",
                object_ref="task:issue:attachment:BUG-123/attachments/ta_1/v000001/evidence.md",
            ).to_dict(),
        )

    event_sources = EventSourceSubsystem()
    count = register_configured_named_service_artifact_rehosters(
        event_sources,
        tenant="tenant-a",
        project="project-a",
        namespaces={
            "task": {
                "pull": {"operation": "object.get"},
                "providers": [
                    {
                        "transport": "bundle_operation",
                        "bundle_id": "task-tracker@1-0",
                        "provider": "task.issue",
                        "operations": ["object.get"],
                    }
                ],
            }
        },
    )

    assert count == 1
    rehoster = event_sources.namespace_rehoster("task")
    assert rehoster is not None
    assert getattr(rehoster.handler, "operation", None) == "object.get"
    runtime = SimpleNamespace(
        turn_id="turn_rehost",
        conversation_id="conversation_rehost",
    )
    ctx_browser = SimpleNamespace(runtime_ctx=runtime)
    with bind_bundle_operation_stream_caller(_stream_caller):
        result = await event_sources.rehost_namespace_ref(
            "task:issue:attachment:BUG-123/attachments/ta_1/v000001/evidence.md",
            ctx_browser=ctx_browser,
            outdir=tmp_path,
        )

    assert result["errors"] == []
    assert result["missing"] == []
    assert result["materialized"][0]["logical_path"].startswith(
        "conv:fi:conv_conversation_rehost.turn_rehost."
    )
    assert result["materialized"][0]["mime"] == "text/markdown"
    assert result["materialized"][0]["size_bytes"] == len(b"alphabeta")
    assert result["materialized"][0]["response"]["ok"] is True
    assert result["materialized"][0]["response"]["ret"]["attrs"]["object_ref"] == "task:issue:attachment:BUG-123/attachments/ta_1/v000001/evidence.md"
    target = tmp_path / "workdir" / result["materialized"][0]["physical_path"]
    assert target.read_bytes() == b"alphabeta"


@pytest.mark.asyncio
async def test_configured_artifact_rehoster_materializes_named_service_json_object(tmp_path):
    object_ref = "mem:record:mem_123"

    async def _stream_caller(call):
        assert call.bundle_id == "workspace@2026-03-31-13-36"
        assert call.operation == "named_service"
        assert call.data["operation"] == "object.get"
        assert call.data["response_mode"] == "stream"
        assert call.data["context"]["source"] == "react.pull"
        assert call.data["context"]["materialize"] is True
        assert call.data["object_ref"] == object_ref
        return NamedServiceResponse.ok_response(
            namespace="mem",
            object_ref=object_ref,
            object={
                "id": "mem_123",
                "object_ref": object_ref,
                "ref": object_ref,
                "namespace": "mem",
                "object_kind": "memory.record",
                "mime": "application/vnd.kdcube.memory.record+json;version=1",
                "memory": "Remember to test named-service JSON pulls.",
                "body": {"memory": "Remember to test named-service JSON pulls."},
            },
            revision="7",
        )

    event_sources = EventSourceSubsystem()
    count = register_configured_named_service_artifact_rehosters(
        event_sources,
        tenant="tenant-a",
        project="project-a",
        namespaces={
            "mem": {
                "pull": {"operation": "object.get"},
                "providers": [
                    {
                        "transport": "bundle_operation",
                        "bundle_id": "workspace@2026-03-31-13-36",
                        "provider": "sdk.memory",
                        "operations": ["object.get"],
                    }
                ],
            }
        },
    )

    assert count == 1
    runtime = SimpleNamespace(
        turn_id="turn_rehost",
        conversation_id="conversation_rehost",
    )
    ctx_browser = SimpleNamespace(runtime_ctx=runtime)
    with bind_bundle_operation_stream_caller(_stream_caller):
        result = await event_sources.rehost_namespace_ref(
            object_ref,
            ctx_browser=ctx_browser,
            outdir=tmp_path,
        )

    assert result["errors"] == []
    assert result["missing"] == []
    materialized = result["materialized"][0]
    assert materialized["logical_path"].startswith(
        "conv:fi:conv_conversation_rehost.turn_rehost."
    )
    assert materialized["mime"] == "application/json"
    assert materialized["response"]["ok"] is True
    assert materialized["response"]["ret"]["attrs"]["object_ref"] == object_ref
    target = tmp_path / "workdir" / materialized["physical_path"]
    payload = json.loads(target.read_text())
    assert payload["ok"] is True
    assert payload["object"]["object_ref"] == object_ref
    assert payload["object"]["memory"] == "Remember to test named-service JSON pulls."


@pytest.mark.asyncio
async def test_configured_artifact_rehoster_prefers_canonical_json_object_ref(tmp_path):
    requested_ref = "mem:mem_123"
    canonical_ref = "mem:record:mem_123"

    async def _stream_caller(call):
        assert call.data["object_ref"] == requested_ref
        return NamedServiceResponse.ok_response(
            namespace="mem",
            object_ref=canonical_ref,
            object={
                "id": "mem_123",
                "object_ref": canonical_ref,
                "ref": canonical_ref,
                "namespace": "mem",
                "object_kind": "memory.record",
                "memory": "Canonical memory ref.",
            },
            revision="1",
        )

    event_sources = EventSourceSubsystem()
    register_configured_named_service_artifact_rehosters(
        event_sources,
        tenant="tenant-a",
        project="project-a",
        namespaces={
            "mem": {
                "pull": {"operation": "object.get"},
                "providers": [
                    {
                        "transport": "bundle_operation",
                        "bundle_id": "workspace@2026-03-31-13-36",
                        "provider": "sdk.memory",
                        "operations": ["object.get"],
                    }
                ],
            }
        },
    )

    ctx_browser = SimpleNamespace(runtime_ctx=SimpleNamespace(turn_id="turn_rehost"))
    with bind_bundle_operation_stream_caller(_stream_caller):
        result = await event_sources.rehost_namespace_ref(
            requested_ref,
            ctx_browser=ctx_browser,
            outdir=tmp_path,
        )

    materialized = result["materialized"][0]
    assert materialized["object_ref"] == canonical_ref
    assert materialized["requested_object_ref"] == requested_ref
    target = tmp_path / "workdir" / materialized["physical_path"]
    payload = json.loads(target.read_text())
    assert payload["object"]["object_ref"] == canonical_ref


@pytest.mark.asyncio
async def test_configured_artifact_rehoster_surfaces_provider_error(tmp_path):
    async def _stream_caller(call):
        assert call.data["operation"] == "object.get"
        assert call.data["response_mode"] == "stream"
        return BundleOperationStreamResult(
            chunks=_chunks_empty(),
            filename=None,
            media_type=None,
            response=NamedServiceResponse.error_response(
                code="task_issue_attachment_read_denied",
                message="not allowed",
                status=403,
                namespace="task",
                object_ref="task:issue:attachment:BUG-123/attachments/ta_1/v000001/evidence.md",
            ).to_dict(),
        )

    async def _chunks_empty():
        if False:
            yield b""

    event_sources = EventSourceSubsystem()
    register_configured_named_service_artifact_rehosters(
        event_sources,
        tenant="tenant-a",
        project="project-a",
        namespaces={
            "task": {
                "pull": {"operation": "object.get"},
                "providers": [
                    {
                        "transport": "bundle_operation",
                        "bundle_id": "task-tracker@1-0",
                        "provider": "task.issue",
                        "operations": ["object.get"],
                    }
                ],
            }
        },
    )

    runtime = SimpleNamespace(turn_id="turn_rehost")
    ctx_browser = SimpleNamespace(runtime_ctx=runtime)
    with bind_bundle_operation_stream_caller(_stream_caller):
        result = await event_sources.rehost_namespace_ref(
            "task:issue:attachment:BUG-123/attachments/ta_1/v000001/evidence.md",
            ctx_browser=ctx_browser,
            outdir=tmp_path,
        )

    assert result["materialized"] == []
    assert result["errors"][0]["error"]["code"] == "task_issue_attachment_read_denied"
    assert result["errors"][0]["response"]["ok"] is False


@pytest.mark.asyncio
async def test_configured_event_source_resolver_calls_named_service_event_resolve():
    async def _caller(call):
        assert call.bundle_id == "task-tracker@1-0"
        assert call.data["operation"] == "event.resolve"
        assert call.data["object_ref"] == "task:issue:BUG-123"
        return {
            "named_service": {
                "ok": True,
                "ret": {
                    "attrs": {
                        "namespace": "task",
                        "object_ref": "task:issue:BUG-123",
                    },
                    "extra": {
                        "event_source_id": "named_services.task",
                        "object_ref": "task:issue:BUG-123",
                        "object_kind": "task.issue",
                    },
                },
            }
        }

    event_sources = EventSourceSubsystem()
    register_configured_named_service_event_sources(
        event_sources,
        namespaces={
            "task": {
                "providers": [
                    {
                        "transport": "bundle_operation",
                        "bundle_id": "task-tracker@1-0",
                        "provider": "task.issue",
                        "operations": ["event.resolve"],
                    }
                ],
            }
        },
    )

    with bind_bundle_operation_caller(_caller):
        resolved = await event_sources.resolve_event_source_for_ref("task:issue:BUG-123")

    assert resolved["ok"] is True
    assert resolved["event_source_id"] == "named_services.task"
    assert resolved["extra"]["object_kind"] == "task.issue"


@pytest.mark.asyncio
async def test_configured_event_source_delegates_block_production_to_named_service():
    async def _caller(call):
        assert call.bundle_id == "task-tracker@1-0"
        assert call.data["operation"] == "block.produce"
        assert call.data["object_ref"] == "task:issue:BUG-123"
        return {
            "named_service": {
                "ok": True,
                "ret": {
                    "attrs": {
                        "namespace": "task",
                        "object_ref": "task:issue:BUG-123",
                    },
                    "extra": {
                        "blocks": [
                            {
                                "type": "named_service.object",
                                "event_source_id": "named_services.task",
                                "object_ref": "task:issue:BUG-123",
                                "markdown": "Task block",
                            }
                        ]
                    },
                },
            }
        }

    event_sources = EventSourceSubsystem()
    register_configured_named_service_event_sources(
        event_sources,
        namespaces={
            "task": {
                "providers": [
                    {
                        "transport": "bundle_operation",
                        "bundle_id": "task-tracker@1-0",
                        "provider": "task.issue",
                        "operations": ["block.produce"],
                    }
                ],
            }
        },
    )
    target = {
        "event_source_id": "named_services.task",
        "logical_path": "task:issue:BUG-123",
        "blocks": [],
    }

    with bind_bundle_operation_caller(_caller):
        await event_sources.apply_react_phase_policies_async(
            "block_production",
            "named_services.task",
            target,
        )

    assert target["blocks_produced"] is True
    assert target["blocks"][0]["object_ref"] == "task:issue:BUG-123"


@pytest.mark.asyncio
async def test_named_service_block_render_projection_fans_out_and_merges_owned_patches(monkeypatch):
    import kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers.timeline_projection as projection

    calls: list[NamedServiceRequest] = []

    async def _call(_endpoint, request, *, admission):
        assert admission.mode == "application"
        calls.append(request)
        namespace = request.namespace
        if namespace == "mem":
            return NamedServiceResponse.ok_response(
                namespace=namespace,
                object_ref=request.object_ref,
                extra={
                    "patches": [
                        {
                            "op": "patch_block",
                            "index": 2,
                            "fields": {
                                "text": "Rendered memory",
                                "meta": {"render_policy": "mem.render"},
                            },
                        },
                        {
                            "op": "patch_block",
                            "index": 0,
                            "fields": {"text": "Invalid neighbor rewrite"},
                        },
                    ]
                },
            )
        return NamedServiceResponse.ok_response(
            namespace=namespace,
            object_ref=request.object_ref,
            extra={
                "patches": [
                    {
                        "op": "replace_block",
                        "index": 1,
                        "block": {
                            "type": "react.tool.result",
                            "text": "Rendered task",
                            "meta": {"object_ref": "task:issue:BUG-123"},
                        },
                    },
                    {
                        "op": "append_block_after",
                        "index": 1,
                        "block": {
                            "type": "text",
                            "text": "Task companion",
                            "meta": {"object_ref": "task:issue:BUG-123"},
                        },
                    },
                ]
            },
        )

    monkeypatch.setattr(projection, "call_named_service_endpoint", _call)

    event_sources = EventSourceSubsystem()
    register_configured_named_service_event_sources(
        event_sources,
        namespaces={
            "task": {"providers": [{"transport": "bundle_operation", "bundle_id": "task-tracker@1-0", "provider": "task.issue"}]},
            "mem": {"providers": [{"transport": "bundle_operation", "bundle_id": "workspace@2026-03-31-13-36", "provider": "sdk.memory"}]},
        },
    )
    timeline = [
        {"type": "text", "text": "Neighbor context"},
        {
            "type": "react.tool.result",
            "event_source_id": "named_services.task",
            "text": "Raw task",
            "meta": {"object_ref": "task:issue:BUG-123"},
        },
        {
            "type": "react.tool.result",
            "event_source_id": "named_services.mem",
            "text": "Raw memory",
            "meta": {"object_ref": "mem:record:mem_123"},
        },
    ]

    await projection.apply_named_service_block_render_projection(
        event_sources=event_sources,
        timeline_blocks=timeline,
    )

    assert sorted(call.namespace for call in calls) == ["mem", "task"]
    assert timeline[0]["text"] == "Neighbor context"
    assert timeline[1]["text"] == "Rendered task"
    assert timeline[2]["text"] == "Task companion"
    assert timeline[3]["text"] == "Rendered memory"
    assert timeline[3]["meta"]["render_policy"] == "mem.render"


@pytest.mark.asyncio
async def test_client_supports_headless_bundle_job_context():
    registry = NamedServiceRegistry()
    registry.register(TaskIssueProvider())
    client = NamedServiceClient.for_bundle_job(
        registry,
        tenant="tenant-a",
        project="project-a",
        bundle_id="task-tracker@1-0",
        job_alias="nightly-index",
    )

    response = await client.action(object_ref="task:issue:BUG-123", action="open")

    assert response.ok is True
    assert response.extra["actor"] is None
    assert client.context.auth_context is not None
    assert client.context.auth_context.principal_kind == PRINCIPAL_JOB


@pytest.mark.asyncio
async def test_client_defaults_to_bound_auth_context_without_ingress():
    registry = NamedServiceRegistry()
    registry.register(TaskIssueProvider())
    auth = AuthContext.for_bundle_job(
        tenant="tenant-a",
        project="project-a",
        bundle_id="task-tracker@1-0",
        job_alias="nightly-index",
    )

    with bind_auth_context(auth):
        client = NamedServiceClient(registry)
        response = await client.about(namespace="task")

    assert response.ok is True
    assert response.extra["tenant"] == "tenant-a"
    assert response.extra["user_id"] is None
    assert client.context.auth_context is auth


@pytest.mark.asyncio
async def test_client_can_hydrate_context_from_data_bus_context():
    registry = NamedServiceRegistry()
    registry.register(TaskIssueProvider())
    data_bus_context = SimpleNamespace(
        tenant="tenant-a",
        project="project-a",
        bundle_id="task-tracker@1-0",
        stream_id="stream-1",
        actor={"user_id": "data-bus-user", "user_type": "registered"},
    )

    client = NamedServiceClient.from_data_bus_context(registry, data_bus_context)
    response = await client.about(namespace="task")

    assert response.ok is True
    assert response.extra["tenant"] == "tenant-a"
    assert response.extra["user_id"] == "data-bus-user"


@pytest.mark.asyncio
async def test_client_routes_by_namespace_for_search():
    registry = NamedServiceRegistry()
    registry.register(TaskIssueProvider())
    client = NamedServiceClient(registry)

    response = await client.search(namespace="task", query="blocked auth")

    assert response.ok is True
    assert response.items[0]["identity"]["object_ref"] == "task:issue:BUG-123"
    assert response.items[0]["body"]["title"] == "blocked auth"


@pytest.mark.asyncio
async def test_client_routes_scoped_namespace_through_base_provider_for_search():
    registry = NamedServiceRegistry()
    registry.register(TaskIssueProvider())
    client = NamedServiceClient(registry)

    response = await client.search(namespace="task:attachment", query="evidence")

    assert response.ok is True
    assert response.attrs["namespace_seen"] == "task:attachment"
    assert response.items[0]["body"]["title"] == "evidence"


@pytest.mark.asyncio
async def test_unknown_provider_returns_bounded_error_response():
    client = NamedServiceClient(NamedServiceRegistry())

    response = await client.get(object_ref="task:issue:BUG-404")

    assert response.ok is False
    assert response.status == 404
    assert response.error.code == "named_service_provider_not_found"
    assert response.object_ref == "task:issue:BUG-404"


@pytest.mark.asyncio
async def test_transport_must_be_declared_for_operation():
    spec = NamedServiceProviderSpec(
        provider_id="task.issue",
        namespace="task",
        refs=("task:issue:*",),
        operations=build_default_operations(("local",)),
    )
    registry = NamedServiceRegistry()
    registry.register(TaskIssueProvider(spec=spec))
    client = NamedServiceClient(registry, transport="mcp")

    response = await client.search(namespace="task", query="anything")

    assert response.ok is False
    assert response.status == 400
    assert response.error.code == "named_service_transport_not_supported"


@pytest.mark.asyncio
async def test_provider_methods_must_be_async():
    class BadProvider(NamedServiceProvider):
        def object_get(self, ctx, request):
            return {"ok": True}

    spec = NamedServiceProviderSpec(provider_id="bad.provider", namespace="bad")
    registry = NamedServiceRegistry()
    registry.register(BadProvider(spec=spec))
    client = NamedServiceClient(registry)

    with pytest.raises(TypeError, match="must be async"):
        await client.get(namespace="bad", object_id="x")


def test_named_service_tools_are_added_only_for_configured_client():
    props = {
        "named_services": {
            "namespaces": {
                "task": {
                    "clients": {
                        "main": {
                            "tools": {
                                "allowed_operations": ["object.search", "object.get"],
                            },
                        },
                    },
                }
            },
        }
    }

    specs = extend_tool_specs_for_named_services(
        [{"module": "kdcube_ai_app.apps.chat.sdk.tools.io_tools", "alias": "io_tools"}],
        bundle_props=props,
        client_id="main",
    )
    disabled_specs = extend_tool_specs_for_named_services(
        [{"module": "kdcube_ai_app.apps.chat.sdk.tools.io_tools", "alias": "io_tools"}],
        bundle_props=props,
        client_id="reviewer",
    )

    assert "main" in named_service_namespaces(props)["task"]["clients"]
    assert any(spec["alias"] == "named_services" for spec in specs)
    assert not any(spec["alias"] == "named_services" for spec in disabled_specs)


def test_named_service_tools_read_agent_scoped_tool_config():
    props = {
        "named_services": {
            "namespaces": {
                "task": {},
            },
        },
        "tools": {
            "agents": {
                "main": [
                    {
                        "kind": "named_service",
                        "alias": "named_services",
                        "namespaces": {
                            "task": {
                                "allowed_operations": ["object.get", "object.schema"],
                            },
                        },
                    },
                ],
            },
        },
    }

    specs = extend_tool_specs_for_named_services(
        [{"module": "kdcube_ai_app.apps.chat.sdk.tools.io_tools", "alias": "io_tools"}],
        bundle_props=props,
        client_id="main",
    )
    disabled_specs = extend_tool_specs_for_named_services(
        [{"module": "kdcube_ai_app.apps.chat.sdk.tools.io_tools", "alias": "io_tools"}],
        bundle_props=props,
        client_id="reviewer",
    )

    named_service_client_tools.bind_registry({"bundle_props": props, "client_id": "main"})
    try:
        catalog = named_service_client_tools.list_tools()
    finally:
        named_service_client_tools.bind_registry({})

    assert any(spec["alias"] == "named_services" for spec in specs)
    assert not any(spec["alias"] == "named_services" for spec in disabled_specs)
    assert "get_object" in catalog
    assert "object_schema" in catalog
    assert "object_action" not in catalog
    assert "upsert_object" not in catalog


def test_named_service_tools_support_default_client_policy():
    props = {
        "named_services": {
            "namespaces": {
                "task": {
                    "clients": {
                        "default_client": {
                            "tools": {
                                "allowed_operations": ["provider.about", "object.search"],
                            },
                        },
                    },
                }
            },
        }
    }

    specs = extend_tool_specs_for_named_services(
        [{"module": "kdcube_ai_app.apps.chat.sdk.tools.io_tools", "alias": "io_tools"}],
        bundle_props=props,
        client_id="solver.react.v2.decision.v2.strong",
    )

    assert any(spec["alias"] == "named_services" for spec in specs)


def test_named_service_provider_spec_serializes_search_scopes():
    spec = NamedServiceProviderSpec(
        provider_id="sensor.provider",
        namespace="sensor",
        operations={"object.search": {"transports": ["local"]}},
        search_scopes=[
            {"namespace": "sensor:temperature", "label": "temperature readings", "object_kind": "sensor.temperature"},
            NamedServiceSearchScope(namespace="sensor:humidity:aggr", label="humidity aggregates"),
        ],
    )

    restored = NamedServiceProviderSpec.from_dict(spec.to_dict())

    assert restored.namespaces == ("sensor",)
    assert [scope.namespace for scope in restored.search_scopes] == [
        "sensor:temperature",
        "sensor:humidity:aggr",
    ]
    assert restored.search_scopes[0].label == "temperature readings"
    assert restored.search_scopes[0].object_kind == "sensor.temperature"


def test_search_scope_normalizer_accepts_scope_like_objects():
    scopes = normalize_search_scopes(
        [
            SimpleNamespace(
                namespace="sensor:temperature",
                label="temperature readings",
                object_kind="sensor.temperature",
                description="temperature sensor readings",
                filters_schema={"room": {"type": "string"}},
            )
        ],
        default_namespace="sensor",
    )

    assert [scope.to_dict() for scope in scopes] == [
        {
            "namespace": "sensor:temperature",
            "label": "temperature readings",
            "object_kind": "sensor.temperature",
            "description": "temperature sensor readings",
            "filters_schema": {"room": {"type": "string"}},
        }
    ]


def test_named_service_tool_catalog_hides_operations_not_allowed_for_client():
    props = {
        "named_services": {
            "namespaces": {
                "task": {
                    "clients": {
                        "default_client": {
                            "tools": {
                                "allowed_operations": [
                                    "provider.about",
                                    "object.get",
                                    "object.schema",
                                    "object.upsert",
                                ],
                            },
                        },
                        "canvas": {
                            "resolver": {
                                "enabled": True,
                            },
                        },
                    },
                }
            },
        }
    }

    named_service_client_tools.bind_registry({"bundle_props": props, "client_id": "solver.react.v2.decision.v2.strong"})
    try:
        catalog = named_service_client_tools.list_tools()
    finally:
        named_service_client_tools.bind_registry({})

    assert "provider_about" in catalog
    assert "get_object" in catalog
    assert "object_schema" in catalog
    assert "upsert_object" in catalog
    assert "object_action" not in catalog
    assert "delete_object" not in catalog


def test_named_service_tool_catalog_marks_applicable_namespaces():
    props = {
        "surfaces": {
            "as_consumer": {
                "agents": {
                    "main": {
                        "tools": [
                            {
                                "kind": "named_service",
                                "alias": "named_services",
                                "namespaces": {
                                    "task": {
                                        "allowed": ["provider.about", "object.search", "object.schema", "object.host_file"],
                                        "providers": [
                                            {
                                                "provider_id": "task.provider",
                                                "namespace": "task",
                                                "search_scopes": [
                                                    {
                                                        "namespace": "task:issue",
                                                        "label": "task issues",
                                                        "object_kind": "task.issue",
                                                    },
                                                    {
                                                        "namespace": "task:attachment",
                                                        "label": "task attachments/files",
                                                        "object_kind": "task.attachment",
                                                    },
                                                ],
                                            }
                                        ],
                                    },
                                    "memo": {
                                        "allowed": ["provider.about", "object.list"],
                                    },
                                },
                            },
                        ],
                    },
                },
            },
        },
    }

    named_service_client_tools.bind_registry({"bundle_props": props, "client_id": "main"})
    try:
        catalog = named_service_client_tools.list_tools()
    finally:
        named_service_client_tools.bind_registry({})

    assert "named_service_operation" not in catalog["provider_about"]
    assert catalog["provider_about"]["namespaces_applicable"] == ["task", "memo"]
    assert catalog["search_objects"]["namespaces_applicable"] == ["task"]
    assert catalog["search_objects"]["search_scopes_by_namespace"] == {
        "task": [
            {
                "namespace": "task:issue",
                "label": "task issues",
                "object_kind": "task.issue",
            },
            {
                "namespace": "task:attachment",
                "label": "task attachments/files",
                "object_kind": "task.attachment",
            },
        ],
    }
    assert catalog["object_schema"]["namespaces_applicable"] == ["task"]
    assert catalog["host_file"]["namespaces_applicable"] == ["task"]
    assert catalog["list_objects"]["namespaces_applicable"] == ["memo"]
    assert "get_object" not in catalog


def test_named_service_tool_catalog_adds_namespace_trait_overrides():
    props = {
        "surfaces": {
            "as_consumer": {
                "agents": {
                    "main": {
                        "tools": [
                            {
                                "kind": "named_service",
                                "alias": "named_services",
                                "namespaces": {
                                    "task": {
                                        "allowed": ["object.upsert"],
                                    },
                                    "mem": {
                                        "allowed": ["object.upsert"],
                                        "tool_traits": {
                                            "upsert_object": {"strategy": ["neutral"]},
                                        },
                                    },
                                },
                                "tool_traits": {
                                    "upsert_object": {"strategy": ["exploitation"]},
                                },
                            },
                        ],
                    },
                },
            },
        },
        "named_services": {
            "namespaces": {
                "task": {},
                "mem": {},
            },
        },
    }

    named_service_client_tools.bind_registry({"bundle_props": props, "client_id": "main"})
    try:
        catalog = named_service_client_tools.list_tools()
    finally:
        named_service_client_tools.bind_registry({})

    assert catalog["upsert_object"]["namespaces_applicable"] == ["task", "mem"]
    assert catalog["upsert_object"]["tool_traits_by_namespace"] == {
        "mem": {"strategy": ["neutral"]},
    }


def test_named_service_tool_catalog_adds_search_scopes_from_discovery_snapshot():
    props = {
        "surfaces": {
            "as_consumer": {
                "agents": {
                    "main": {
                        "tools": [
                            {
                                "kind": "named_service",
                                "alias": "named_services",
                                "namespaces": {
                                    "sensor": {
                                        "allowed": ["provider.about", "object.search"],
                                    },
                                },
                            },
                        ],
                    },
                },
            },
        },
    }
    discovery_entry = NamedServiceDiscoveryEntry(
        spec=NamedServiceProviderSpec(
            provider_id="sensor.provider",
            bundle_id="sensor-app@1-0",
            namespace="sensor",
            operations={"object.search": {"transports": ["bundle_registry"]}},
            search_scopes=[
                {"namespace": "sensor:temperature", "label": "temperature readings"},
                {"namespace": "sensor:humidity:aggr", "label": "humidity aggregates"},
            ],
        )
    )

    named_service_client_tools.bind_registry(
        {
            "bundle_props": props,
            "client_id": "main",
            "named_service_discovery_entries": [discovery_entry],
        }
    )
    try:
        catalog = named_service_client_tools.list_tools()
    finally:
        named_service_client_tools.bind_registry({})

    assert catalog["search_objects"]["namespaces_applicable"] == ["sensor"]
    assert catalog["search_objects"]["search_scopes_by_namespace"] == {
        "sensor": [
            {
                "namespace": "sensor:temperature",
                "label": "temperature readings",
            },
            {
                "namespace": "sensor:humidity:aggr",
                "label": "humidity aggregates",
            },
        ],
    }


def test_named_service_tool_catalog_accepts_scope_like_discovery_objects():
    props = {
        "surfaces": {
            "as_consumer": {
                "agents": {
                    "main": {
                        "tools": [
                            {
                                "kind": "named_service",
                                "alias": "named_services",
                                "namespaces": {
                                    "sensor": {
                                        "allowed": ["object.search"],
                                    },
                                },
                            },
                        ],
                    },
                },
            },
        },
    }
    discovery_entry = SimpleNamespace(
        spec=SimpleNamespace(
            provider_id="sensor.provider",
            bundle_id="sensor-app@1-0",
            namespace="sensor",
            namespaces=("sensor",),
            operations={"object.search": {"transports": ["bundle_registry"]}},
            search_scopes=[
                SimpleNamespace(
                    namespace="sensor:temperature",
                    label="temperature readings",
                    object_kind="sensor.temperature",
                    description="temperature sensor readings",
                    filters_schema={"room": {"type": "string"}},
                ),
            ],
        )
    )

    named_service_client_tools.bind_registry(
        {
            "bundle_props": props,
            "client_id": "main",
            "named_service_discovery_entries": [discovery_entry],
        }
    )
    try:
        catalog = named_service_client_tools.list_tools()
    finally:
        named_service_client_tools.bind_registry({})

    assert catalog["search_objects"]["search_scopes_by_namespace"] == {
        "sensor": [
            {
                "namespace": "sensor:temperature",
                "label": "temperature readings",
                "object_kind": "sensor.temperature",
                "description": "temperature sensor readings",
                "filters_schema": {"room": {"type": "string"}},
            },
        ],
    }


def test_named_service_tool_catalog_defaults_do_not_expose_object_action():
    props = {
        "named_services": {
            "namespaces": {
                "task": {
                    "clients": {
                        "default_client": {
                            "tools": {
                                "enabled": True,
                            },
                        },
                        "canvas": {
                            "resolver": {
                                "enabled": True,
                            },
                        },
                    },
                }
            },
        }
    }

    named_service_client_tools.bind_registry({"bundle_props": props, "client_id": "solver.react.v2.decision.v2.strong"})
    try:
        catalog = named_service_client_tools.list_tools()
    finally:
        named_service_client_tools.bind_registry({})

    assert "provider_about" in catalog
    assert "get_object" in catalog
    assert "object_schema" in catalog
    assert "object_action" not in catalog


def test_named_service_tool_catalog_exposes_object_action_when_explicitly_allowed():
    props = {
        "named_services": {
            "namespaces": {
                "task": {
                    "clients": {
                        "default_client": {
                            "tools": {
                                "allowed_operations": [
                                    "provider.about",
                                    "object.get",
                                    "object.action",
                                ],
                            },
                        },
                    },
                }
            },
        }
    }

    named_service_client_tools.bind_registry({"bundle_props": props, "client_id": "solver.react.v2.decision.v2.strong"})
    try:
        catalog = named_service_client_tools.list_tools()
    finally:
        named_service_client_tools.bind_registry({})

    assert "provider_about" in catalog
    assert "get_object" in catalog
    assert "object_action" in catalog


@pytest.mark.asyncio
async def test_named_service_client_tool_uses_client_policy_and_cursor():
    props = {
        "named_services": {
            "namespaces": {
                "task": {
                    "providers": [
                        {
                            "transport": "bundle_operation",
                            "bundle_id": "task-tracker@1-0",
                            "provider": "task.issue",
                            "operations": ["object.search"],
                        }
                    ],
                    "clients": {
                        "main": {
                            "tools": {
                                "allowed_operations": ["object.search", "object.get", "object.action"],
                            },
                        },
                    },
                }
            },
        }
    }
    calls = []

    async def _caller(call):
        calls.append(call)
        assert call.bundle_id == "task-tracker@1-0"
        assert call.data["operation"] == "object.search"
        assert call.data["provider"] == "task.issue"
        assert call.data["namespace"] == "task"
        assert call.data["query"] == "blocked auth"
        assert call.data["cursor"] == "page-2"
        return {
            "named_service": {
                "ok": True,
                "ret": {
                    "attrs": {
                        "namespace": "task",
                        "next_cursor": "page-3",
                    },
                    "items": [_canonical_issue_object()],
                },
            }
        }

    named_service_client_tools.bind_registry({"bundle_props": props, "client_id": "main"})
    with bind_bundle_operation_caller(_caller):
        result = await named_service_client_tools.search_objects(
            namespace="task",
            query="blocked auth",
            cursor="page-2",
            limit=5,
        )

    assert result["ok"] is True
    assert result["ret"]["attrs"]["next_cursor"] == "page-3"
    assert calls


@pytest.mark.asyncio
async def test_named_service_client_tool_preserves_scoped_namespace_with_base_policy():
    props = {
        "named_services": {
            "namespaces": {
                "task": {
                    "providers": [
                        {
                            "transport": "bundle_operation",
                            "bundle_id": "task-tracker@1-0",
                            "provider": "task.issue",
                            "operations": ["object.search"],
                        }
                    ],
                    "clients": {
                        "main": {
                            "tools": {
                                "allowed_operations": ["object.search"],
                            },
                        },
                    },
                }
            },
        }
    }
    calls = []

    async def _caller(call):
        calls.append(call)
        assert call.data["operation"] == "object.search"
        assert call.data["namespace"] == "task:attachment"
        assert call.data["context"]["base_namespace"] == "task"
        assert call.data["query"] == "Design"
        return {
            "named_service": {
                "ok": True,
                "ret": {
                    "attrs": {
                        "namespace": "task:attachment",
                        "next_cursor": None,
                    },
                    "items": [],
                },
            }
        }

    named_service_client_tools.bind_registry({"bundle_props": props, "client_id": "main"})
    try:
        with bind_bundle_operation_caller(_caller):
            result = await named_service_client_tools.search_objects(
                namespace="task:attachment",
                query="Design",
                limit=5,
            )
    finally:
        named_service_client_tools.bind_registry({})

    assert result["ok"] is True
    assert calls


@pytest.mark.asyncio
async def test_search_objects_emits_context_compatible_search_results_widget():
    props = {
        "named_services": {
            "namespaces": {
                "task": {
                    "providers": [
                        {
                            "transport": "bundle_operation",
                            "bundle_id": "task-tracker@1-0",
                            "provider": "task.issue",
                            "operations": ["object.search"],
                        }
                    ],
                    "clients": {
                        "main": {
                            "tools": {
                                "allowed_operations": ["object.search"],
                            },
                        },
                    },
                }
            },
        }
    }
    comm = FakeComm()

    async def _caller(call):
        assert call.data["namespace"] == "task:attachment"
        assert call.data["context"]["base_namespace"] == "task"
        return {
            "named_service": {
                "ok": True,
                "ret": {
                    "attrs": {
                        "namespace": "task:attachment",
                        "next_cursor": None,
                    },
                    "items": [
                        _canonical_issue_object(
                            ref="task:issue:BUG-123",
                            title="Broken auth flow",
                        )
                    ],
                },
            }
        }

    named_service_client_tools.bind_registry({"bundle_props": props, "client_id": "main"})
    try:
        with bind_bundle_operation_caller(_caller), bind_current_request_context(None, comm=comm):
            result = await named_service_client_tools.search_objects(
                namespace="task:attachment",
                query="auth",
                limit=5,
            )
    finally:
        named_service_client_tools.bind_registry({})

    assert result["ok"] is True
    assert len(comm.deltas) == 1
    event = comm.deltas[0]
    assert event["marker"] == "subsystem"
    assert event["sub_type"] == "named_service.search_results"
    assert event["namespace"] == "task"
    assert event["search_scope"] == "task:attachment"
    payload = json.loads(event["text"])
    assert payload["type"] == "named_service.search_results"
    assert payload["namespace"] == "task"
    assert payload["search_scope"] == "task:attachment"
    assert payload["query"] == "auth"
    assert payload["items"][0]["kind"] == "object.ref"
    assert payload["items"][0]["object_ref"] == "task:issue:BUG-123"
    assert payload["items"][0]["event_source_id"] == "named_services.task"
    assert payload["items"][0]["label"] == "Broken auth flow"


@pytest.mark.asyncio
async def test_named_service_client_tool_denies_unconfigured_mutation():
    props = {
        "named_services": {
            "namespaces": {
                "task": {
                    "clients": {
                        "main": {
                            "tools": {
                                "allowed_operations": ["object.search", "object.get", "object.action"],
                            },
                        },
                    },
                }
            },
        }
    }

    named_service_client_tools.bind_registry({"bundle_props": props, "client_id": "main"})
    result = await named_service_client_tools.upsert_object(
        namespace="task",
        object_json='{"title":"New task"}',
    )

    assert result["ok"] is False
    assert result["error"] == "named_service_tool_not_allowed_for_client"
    assert result["details"]["tool"] == "upsert_object"


@pytest.mark.asyncio
async def test_named_service_client_tool_denies_unconfigured_host_file():
    props = {
        "named_services": {
            "namespaces": {
                "task": {
                    "clients": {
                        "main": {
                            "tools": {
                                "allowed_operations": ["object.search", "object.get"],
                            },
                        },
                    },
                }
            },
        }
    }

    named_service_client_tools.bind_registry({"bundle_props": props, "client_id": "main"})
    result = await named_service_client_tools.host_file(
        namespace="task",
        object_ref="task:issue:BUG-123",
        file_ref="fi:turn_1.files/report.md",
        filename="report.md",
        mime="text/markdown",
    )

    assert result["ok"] is False
    assert result["error"] == "named_service_tool_not_allowed_for_client"
    assert result["details"]["tool"] == "host_file"


@pytest.mark.asyncio
async def test_named_service_client_tool_hosts_nonlocal_file_ref():
    props = {
        "named_services": {
            "namespaces": {
                "task": {
                    "providers": [
                        {
                            "transport": "bundle_operation",
                            "bundle_id": "task-tracker@1-0",
                            "provider": "task.issue",
                            "operations": ["object.host_file"],
                        }
                    ],
                    "clients": {
                        "main": {
                            "tools": {
                                "allowed_operations": ["object.host_file"],
                            },
                        },
                    },
                }
            },
        }
    }
    calls = []

    async def _caller(call):
        calls.append(call)
        assert call.data["operation"] == "object.host_file"
        assert call.data["provider"] == "task.issue"
        assert call.data["namespace"] == "task"
        assert call.data["object_ref"] == "task:issue:BUG-123"
        assert call.data["payload"]["file"] == {
            "ref": "fi:turn_1.files/report.md",
            "filename": "report.md",
            "mime": "text/markdown",
            "description": "Investigation note",
        }
        return {
            "named_service": {
                "ok": True,
                "ret": {
                    "attrs": {
                        "namespace": "task",
                        "object_ref": "task:issue:attachment:BUG-123/attachments/ta_1/v000001/report.md",
                    },
                    "object": {
                        "schema": "kdcube.named_service.object.v1",
                        "identity": {
                            "object_ref": "task:issue:attachment:BUG-123/attachments/ta_1/v000001/report.md",
                            "object_id": "ta_1",
                            "object_kind": "task.attachment",
                            "namespace": "task",
                        },
                        "meta": {"mime": "application/vnd.kdcube.task.attachment+json;version=1"},
                        "body": {"filename": "report.md", "mime": "text/markdown"},
                    },
                },
            }
        }

    named_service_client_tools.bind_registry({"bundle_props": props, "client_id": "main"})
    with bind_bundle_operation_caller(_caller):
        result = await named_service_client_tools.host_file(
            namespace="task",
            object_ref="task:issue:BUG-123",
            file_ref="fi:turn_1.files/report.md",
            filename="report.md",
            mime="text/markdown",
            description="Investigation note",
        )

    assert result["ok"] is True
    assert result["ret"]["attrs"]["object_ref"] == "task:issue:attachment:BUG-123/attachments/ta_1/v000001/report.md"
    assert result["ret"]["object"]["identity"]["object_kind"] == "task.attachment"
    assert calls


@pytest.mark.asyncio
async def test_named_service_client_tool_normalizes_physical_external_attachment_ref():
    props = {
        "named_services": {
            "namespaces": {
                "task": {
                    "providers": [
                        {
                            "transport": "bundle_operation",
                            "bundle_id": "task-tracker@1-0",
                            "provider": "task.issue",
                            "operations": ["object.host_file"],
                        }
                    ],
                    "clients": {
                        "main": {
                            "tools": {
                                "allowed_operations": ["object.host_file"],
                            },
                        },
                    },
                }
            },
        }
    }
    calls = []

    async def _caller(call):
        calls.append(call)
        assert call.data["operation"] == "object.host_file"
        assert call.data["payload"]["file"] == {
            "ref": "conv:fi:turn_1.external.external_event.attachments/evt_1/Design.md",
            "filename": "Design.md",
            "mime": "text/markdown",
            "description": "Design document attached by user",
            "source": "artifact_ref",
        }
        return {
            "named_service": {
                "ok": True,
                "ret": {
                    "attrs": {
                        "namespace": "task",
                        "object_ref": "task:issue:attachment:BUG-123/attachments/ta_1/v000001/Design.md",
                    },
                },
            }
        }

    named_service_client_tools.bind_registry({"bundle_props": props, "client_id": "main"})
    with bind_bundle_operation_caller(_caller):
        result = await named_service_client_tools.host_file(
            namespace="task",
            object_ref="task:issue:BUG-123",
            file_ref="turn_1/external/external_event/attachments/evt_1/Design.md",
            filename="Design.md",
            mime="text/markdown",
            description="Design document attached by user",
        )

    assert result["ok"] is True
    assert result["ret"]["attrs"]["object_ref"].endswith("/Design.md")
    assert calls


@pytest.mark.asyncio
async def test_named_service_client_tool_reads_object_schema():
    props = {
        "named_services": {
            "namespaces": {
                "task": {
                    "providers": [
                        {
                            "transport": "bundle_operation",
                            "bundle_id": "task-tracker@1-0",
                            "provider": "task.issue",
                            "operations": ["object.schema"],
                        }
                    ],
                    "clients": {
                        "main": {
                            "tools": {
                                "allowed_operations": ["provider.about", "object.schema"],
                            },
                        },
                    },
                }
            },
        }
    }
    calls = []

    async def _caller(call):
        calls.append(call)
        assert call.data["operation"] == "object.schema"
        assert call.data["payload"]["object_kind"] == "task.issue"
        assert call.data["payload"]["schema_view"] == "operation"
        assert call.data["payload"]["schema_operation"] == "object.search"
        assert call.data["object_kind"] == "task.issue"
        assert call.data["schema_view"] == "operation"
        assert call.data["schema_operation"] == "object.search"
        return {
            "named_service": {
                "ok": True,
                "ret": {
                    "attrs": {"namespace": "task"},
                    "extra": {
                        "schema": {
                            "object_kind": "task.issue",
                            "fields": {"title": {"type": "string"}},
                        }
                    },
                },
            }
        }

    named_service_client_tools.bind_registry({"bundle_props": props, "client_id": "main"})
    with bind_bundle_operation_caller(_caller):
        result = await named_service_client_tools.object_schema(
            namespace="task",
            object_kind="task.issue",
            schema_view="operation",
            schema_operation="object.search",
        )

    assert result["ok"] is True
    assert result["ret"]["extra"]["schema"]["object_kind"] == "task.issue"
    assert calls


@pytest.mark.asyncio
async def test_named_service_client_tool_searches_capability_schema():
    props = {
        "named_services": {
            "namespaces": {
                "docs": {
                    "providers": [
                        {
                            "transport": "bundle_operation",
                            "bundle_id": "kdcube-services@1-0",
                            "provider": "sdk.integrations.docs",
                            "operations": ["object.schema"],
                        }
                    ],
                    "clients": {
                        "main": {
                            "tools": {
                                "allowed_operations": ["object.schema"],
                            },
                        },
                    },
                }
            },
        }
    }
    calls = []

    async def _caller(call):
        calls.append(call)
        assert call.data["operation"] == "object.schema"
        assert call.data["query"] == "reply to a comment"
        assert call.data["search_mode"] == "hybrid"
        assert call.data["limit"] == 7
        assert call.data["payload"]["query"] == "reply to a comment"
        return {
            "named_service": {
                "ok": True,
                "ret": {
                    "attrs": {"namespace": "docs"},
                    "extra": {"schema": {"catalog_search": {"matches": []}}},
                },
            }
        }

    named_service_client_tools.bind_registry(
        {"bundle_props": props, "client_id": "main"}
    )
    with bind_bundle_operation_caller(_caller):
        result = await named_service_client_tools.object_schema(
            namespace="docs",
            query="reply to a comment",
            search_mode="hybrid",
            limit=7,
        )

    assert result["ok"] is True
    assert calls


def _named_service_consumer_props(*namespaces: str) -> dict:
    """Bundle props that connect the given namespaces via the as_consumer surface."""
    return {
        "surfaces": {
            "as_consumer": {
                "agents": {
                    "main": {
                        "tools": [
                            {
                                "kind": "named_service",
                                "alias": "named_services",
                                "namespaces": {
                                    ns: {"allowed": ["provider.about", "object.search"]}
                                    for ns in namespaces
                                },
                            }
                        ]
                    }
                }
            }
        }
    }


@pytest.mark.asyncio
async def test_fetch_namespace_intros_reads_redis_discovery_keyed_by_base_namespace():
    # Publishing path: providers register into Redis discovery WITH an intro,
    # exactly like the running mem/cnv/task providers do for the turn scope.
    redis = FakeDiscoveryRedis()
    discovery = RedisNamedServiceDiscovery(redis, tenant="demo-tenant", project="demo-project")
    await discovery.register_provider(
        NamedServiceProviderSpec(
            provider_id="sdk.memory",
            bundle_id="workspace@1-0",
            namespaces=("me", "mem"),
            label="User memories",
            intro="Durable user memory — facts, preferences …",
            operations={"object.search": {"transports": ["bundle_registry"]}},
        ),
        bundle_id="workspace@1-0",
    )
    await discovery.register_provider(
        NamedServiceProviderSpec(
            provider_id="sdk.canvas.pins",
            bundle_id="workspace@1-0",
            namespace="cnv",
            label="Canvas",
            intro="Canvas (also called the pin board) — a board of pinned cards …",
            operations={"object.search": {"transports": ["bundle_registry"]}},
        ),
        bundle_id="workspace@1-0",
    )
    await discovery.register_provider(
        NamedServiceProviderSpec(
            provider_id="task.issue",
            bundle_id="task-tracker@1-0",
            namespace="task",
            label="Tasks",
            intro="KDCube issue tracker — report issues / suggest features …",
            operations={"object.search": {"transports": ["bundle_registry"]}},
        ),
        bundle_id="task-tracker@1-0",
    )
    # Provider with no intro: label fallback still surfaces.
    await discovery.register_provider(
        NamedServiceProviderSpec(
            provider_id="connections",
            bundle_id="connection-hub@1-0",
            namespace="conn",
            label="Connections",
            operations={"object.search": {"transports": ["bundle_registry"]}},
        ),
        bundle_id="connection-hub@1-0",
    )

    intros = await fetch_namespace_intros(discovery, ["mem", "cnv", "task", "conn"])

    # Memory owns both me and mem; the intro maps to EACH base namespace.
    assert intros["mem"]["intro"].startswith("Durable user memory")
    assert intros["me"]["intro"].startswith("Durable user memory")
    assert intros["cnv"]["intro"].startswith("Canvas (also called the pin board)")
    assert intros["task"]["intro"].startswith("KDCube issue tracker")
    # No-intro provider: label retained for fallback.
    assert intros["conn"] == {"label": "Connections"}


@pytest.mark.asyncio
async def test_generic_roster_renders_redis_discovery_intros_for_connected_namespaces():
    redis = FakeDiscoveryRedis()
    discovery = RedisNamedServiceDiscovery(redis, tenant="demo-tenant", project="demo-project")
    await discovery.register_provider(
        NamedServiceProviderSpec(
            provider_id="sdk.memory",
            bundle_id="workspace@1-0",
            namespaces=("me", "mem"),
            label="User memories",
            intro="Durable user memory — facts, preferences …",
            operations={"object.search": {"transports": ["bundle_registry"]}},
        ),
        bundle_id="workspace@1-0",
    )
    await discovery.register_provider(
        NamedServiceProviderSpec(
            provider_id="sdk.canvas.pins",
            bundle_id="workspace@1-0",
            namespace="cnv",
            label="Canvas",
            intro="Canvas (also called the pin board) — a board of pinned cards …",
            operations={"object.search": {"transports": ["bundle_registry"]}},
        ),
        bundle_id="workspace@1-0",
    )
    await discovery.register_provider(
        NamedServiceProviderSpec(
            provider_id="task.issue",
            bundle_id="task-tracker@1-0",
            namespace="task",
            label="Tasks",
            intro="KDCube issue tracker — report issues …",
            operations={"object.search": {"transports": ["bundle_registry"]}},
        ),
        bundle_id="task-tracker@1-0",
    )

    props = _named_service_consumer_props("cnv", "mem", "task")
    # The roster lookup keys are the base namespaces the agent passes.
    namespaces = connected_named_service_namespaces(props, client_id="main")
    assert namespaces == ["cnv", "mem", "task"]

    intros = await fetch_namespace_intros(discovery, namespaces)
    block = compose_named_service_react_instructions(props, client_id="main", intros=intros)

    assert "[NAMED SERVICES — NAMESPACE OBJECT OPERATIONS]" in block
    assert "Named-service namespaces available to this agent (pass one as the `namespace` argument):" in block
    assert "- `cnv` — Canvas (also called the pin board) — a board of pinned cards …" in block
    assert "- `mem` — Durable user memory — facts, preferences …" in block
    assert "- `task` — KDCube issue tracker — report issues …" in block


def test_roster_falls_back_to_label_then_bare_name():
    namespaces = ["cnv", "mem", "x"]
    intros = {
        "cnv": {"intro": "Canvas intro"},
        "mem": {"label": "User memories"},  # no intro -> label fallback
        # "x" absent -> bare name
    }
    roster = render_named_service_namespace_roster(namespaces, intros)
    assert "- `cnv` — Canvas intro" in roster
    assert "- `mem` — User memories" in roster
    assert "- `x`" in roster
    assert "- `x` —" not in roster


@pytest.mark.asyncio
async def test_redis_discovery_namespace_intros_is_the_canonical_read():
    # The discovery module is the single place that knows how to read the registry.
    redis = FakeDiscoveryRedis()
    discovery = RedisNamedServiceDiscovery(redis, tenant="demo-tenant", project="demo-project")
    await discovery.register_provider(
        NamedServiceProviderSpec(
            provider_id="sdk.memory",
            bundle_id="workspace@1-0",
            namespaces=("me", "mem"),
            label="User memories",
            intro="Durable user memory — facts …",
            operations={"object.search": {"transports": ["bundle_registry"]}},
        ),
        bundle_id="workspace@1-0",
    )

    # Canonical read methods live on the discovery object.
    all_entries = await discovery.list_entries()
    assert {e.spec.provider_id for e in all_entries} == {"sdk.memory"}
    ns_entries = await discovery.entries_for_namespace("mem")
    assert ns_entries and ns_entries[0].spec.provider_id == "sdk.memory"

    intros = await discovery.namespace_intros(["mem"])
    # Intro mapped to EVERY namespace the provider owns.
    assert intros["mem"]["intro"].startswith("Durable user memory")
    assert intros["me"]["intro"].startswith("Durable user memory")

    # fetch_namespace_intros delegates to the same canonical method (no second read impl).
    via_helper = await fetch_namespace_intros(discovery, ["mem"])
    assert via_helper == intros


def test_intros_from_entries_maps_intro_to_every_owned_namespace():
    entry = NamedServiceDiscoveryEntry(
        spec=NamedServiceProviderSpec(
            provider_id="sdk.memory",
            bundle_id="workspace@1-0",
            namespaces=("me", "mem"),
            label="User memories",
            intro="Durable user memory — facts …",
        )
    )
    out = discovery_mod.intros_from_entries([entry])
    assert out["me"]["intro"].startswith("Durable user memory")
    assert out["mem"]["intro"].startswith("Durable user memory")
    assert out["mem"]["label"] == "User memories"


class _BatchGetProvider(NamedServiceProvider):
    """Minimal provider implementing only single object.get."""

    async def object_get(self, ctx, request):
        cid = request.object_ref or request.object_id or ""
        if cid == "ns:missing":
            return NamedServiceResponse.error_response(
                code="not_found", message="nope", status=404,
                provider=self.provider_identity(), namespace=request.namespace,
            )
        return NamedServiceResponse.ok_response(
            provider=self.provider_identity(), namespace=request.namespace,
            object={"ref": cid, "body": {"id": cid}},
        )


@pytest.mark.asyncio
async def test_object_get_batch_fans_out_to_single_get():
    # A single object.get carrying filters.refs fans out to the provider's single
    # object.get and returns objects as items — uniform, no per-provider code.
    prov = _BatchGetProvider()
    req = NamedServiceRequest.from_dict({
        "operation": "object.get",
        "namespace": "ns",
        "filters": {"refs": ["ns:a", "ns:b", "ns:missing", "ns:a"]},  # dupe + a miss
    })
    resp = await prov.dispatch(NamedServiceContext(), req)
    assert resp.ok
    assert [item["ref"] for item in resp.items] == ["ns:a", "ns:b"]  # deduped, miss dropped
    assert resp.extra["count"] == 2
    assert resp.extra["requested"] == 3
    assert resp.extra["missing"] == ["ns:missing"]


@pytest.mark.asyncio
async def test_object_get_single_is_unaffected_by_batch_path():
    # No filters.refs -> ordinary single get returning ret.object (not items).
    prov = _BatchGetProvider()
    req = NamedServiceRequest.from_dict({"operation": "object.get", "namespace": "ns", "object_ref": "ns:a"})
    resp = await prov.dispatch(NamedServiceContext(), req)
    assert resp.ok
    assert resp.object["ref"] == "ns:a"
    assert not resp.items


@pytest.mark.asyncio
async def test_per_user_entry_denies_make_operations_and_actions_uncallable():
    """Runtime narrowing at (namespace, operation/action) granularity: a
    denied operation is literally uncallable this turn (the negative
    assertion), an allowed sibling still dispatches, and denying ONE named
    action (`object.action.send`) blocks exactly that action name while a
    sibling action passes."""
    from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers.client_tools import (
        set_denied_named_service_entries,
    )

    redis = FakeDiscoveryRedis()
    discovery = RedisNamedServiceDiscovery(redis, tenant="tenant-a", project="project-a")
    await discovery.register_provider(
        NamedServiceProviderSpec(
            provider_id="kdcube.mail",
            bundle_id="kdcube-services@1-0",
            namespace="mail",
            refs=("mail:*",),
            object_kinds=("mail.message",),
            operations={
                "object.list": {"transports": ["local"]},
                "object.search": {"transports": ["local"]},
                "object.action": {"transports": ["local"]},
            },
        ),
        bundle_id="kdcube-services@1-0",
    )
    props = {
        "named_services": {
            "namespaces": {
                "mail": {
                    "clients": {
                        "main": {
                            "tools": {
                                "allowed_operations": ["object.list", "object.search", "object.action"],
                            },
                        },
                    },
                }
            },
        }
    }
    calls = []

    async def _named_service_caller(call):
        calls.append(call)
        return BundleNamedServiceResult(
            NamedServiceResponse.ok_response(
                provider={"provider_id": call.request.provider},
                namespace=call.request.namespace,
                extra={"operation": call.request.operation, "action": call.request.action},
            )
        )

    named_service_client_tools.bind_registry({"bundle_props": props, "client_id": "main"})
    set_denied_named_service_entries({"mail": ["object.search", "object.action.send"]})
    try:
        with bind_named_service_discovery(discovery), bind_bundle_named_service_caller(_named_service_caller):
            # Denied operation: uncallable.
            denied_op = await named_service_client_tools.search_objects(namespace="mail", query="q")
            # Allowed sibling operation: dispatches.
            allowed_op = await named_service_client_tools.list_objects(namespace="mail")
            # Denied named action: blocked by its exact name.
            denied_action = await named_service_client_tools.object_action(
                namespace="mail", object_ref="mail:gmail:acct-1", action="send",
            )
            # Sibling action rides object.action untouched.
            allowed_action = await named_service_client_tools.object_action(
                namespace="mail", object_ref="mail:gmail:acct-1:message:m-1", action="download_attachments",
            )
    finally:
        set_denied_named_service_entries(None)

    assert denied_op["ok"] is False
    assert denied_op["error"] == "named_service_tool_not_allowed_for_client"
    assert allowed_op["ok"] is True
    assert denied_action["ok"] is False
    assert denied_action["error"] == "named_service_action_not_allowed_for_client"
    assert allowed_action["ok"] is True
    # The denied calls never reached dispatch.
    assert [(c.request.operation, c.request.action) for c in calls] == [
        ("object.list", None),
        ("object.action", "download_attachments"),
    ]


@pytest.mark.asyncio
async def test_a_switched_off_service_is_refused_with_the_users_own_fix():
    """Capabilities > Services > a service switched off for the
    conversation. Every operation on it, reads included, is refused before
    dispatch, and the refusal carries the user fix the chat's Open Capabilities
    banner keys on (actor user, the services section, the service's row)."""
    from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers.client_tools import (
        set_denied_named_service_namespaces,
    )

    redis = FakeDiscoveryRedis()
    discovery = RedisNamedServiceDiscovery(redis, tenant="tenant-a", project="project-a")
    await discovery.register_provider(
        NamedServiceProviderSpec(
            provider_id="sdk.canvas.pins",
            bundle_id="workspace@1-0",
            namespace="cnv",
            refs=("cnv:*",),
            object_kinds=("canvas.pin",),
            operations={
                "object.search": {"transports": ["local"]},
                "object.action": {"transports": ["local"]},
            },
        ),
        bundle_id="workspace@1-0",
    )
    props = {
        "named_services": {
            "namespaces": {
                "cnv": {"clients": {"main": {"tools": {"allowed_operations": ["object.search", "object.action"]}}}},
            },
        }
    }
    calls = []

    async def _named_service_caller(call):
        calls.append(call)
        return BundleNamedServiceResult(
            NamedServiceResponse.ok_response(
                provider={"provider_id": call.request.provider},
                namespace=call.request.namespace,
            )
        )

    named_service_client_tools.bind_registry({"bundle_props": props, "client_id": "main"})
    try:
        with bind_named_service_discovery(discovery), bind_bundle_named_service_caller(_named_service_caller):
            switched_on = await named_service_client_tools.search_objects(namespace="cnv", query="q")
            set_denied_named_service_namespaces({"cnv"})
            searched = await named_service_client_tools.search_objects(namespace="cnv", query="q")
            acted = await named_service_client_tools.object_action(
                namespace="cnv", object_ref="cnv:pin-1", action="describe",
            )
            tool_doc = named_service_client_tools.list_tools()
    finally:
        set_denied_named_service_namespaces(None)

    assert switched_on["ok"] is True
    for refused in (searched, acted):
        assert refused["ok"] is False
        assert refused["error"] == "named_service_tool_not_allowed_for_client"
        assert refused["fix"] == {
            "actor": "user",
            "summary": "You have turned off the 'cnv' service in Capabilities. Re-enable it there and retry.",
            "surface": {"kind": "capabilities", "section": "services", "entries": ["cnv"]},
        }
        assert "switched off" in refused["message"]
    # Only the call made before the switch-off reached dispatch, and the
    # agent's tool docs no longer offer the service.
    assert [c.request.operation for c in calls] == ["object.search"]
    assert all("cnv" not in (meta.get("namespaces_applicable") or []) for meta in tool_doc.values())


@pytest.mark.asyncio
async def test_the_tools_loaded_by_file_path_see_the_turns_deny():
    """The surfaced case: the tool subsystem loads this module from its
    file path (``load_dynamic_module_for_path``). With relative imports that
    copy loaded its own ``client_tools`` whose deny ContextVars nothing sets, so
    a switched-off service still dispatched. The copy must read the deny that
    BaseWorkflow sets on the canonical module."""
    import sys

    from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import load_dynamic_module_for_path
    from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers import client_tools as canonical

    before = set(sys.modules)
    name, loaded = load_dynamic_module_for_path(named_service_client_tools.__file__)
    try:
        canonical.set_denied_named_service_namespaces({"cnv"})
        canonical.set_denied_named_service_entries({"mail": ["object.search"]})
        assert loaded._operation_allowed("cnv", "object.search") is False
        assert loaded._action_allowed("cnv", "describe") is False
        assert loaded._operation_allowed("mail", "object.search") is False
        assert loaded.named_service_namespaces is canonical.named_service_namespaces
    finally:
        canonical.set_denied_named_service_namespaces(None)
        canonical.set_denied_named_service_entries(None)
        for added in set(sys.modules) - before:
            sys.modules.pop(added, None)


@pytest.mark.asyncio
async def test_denial_fix_affordance_admin_when_config_ceiling_blocks():
    """Regression for the surfaced case: `object.get` absent from the
    namespace's allowed list. The denial explains its own fix — the ADMIN
    config change — and offers NO user affordance (consent or picker cannot
    fix a ceiling)."""
    props = {
        "named_services": {
            "namespaces": {
                "task": {
                    "clients": {
                        "main": {
                            "tools": {
                                "allowed_operations": [
                                    "object.list", "object.search", "object.upsert",
                                ],
                            },
                        },
                    },
                }
            },
        }
    }
    named_service_client_tools.bind_registry({"bundle_props": props, "client_id": "main"})
    result = await named_service_client_tools.get_object(
        namespace="task",
        object_ref="task:issue:ticket-1",
    )
    assert result["ok"] is False
    assert result["error"] == "named_service_tool_not_allowed_for_client"
    fix = result["fix"]
    assert fix["actor"] == "admin"
    assert "namespaces.task.allowed" in fix["summary"]
    assert "surface" not in fix


@pytest.mark.asyncio
async def test_get_object_forwards_provider_specific_read_filters(monkeypatch):
    captured: dict[str, Any] = {}

    async def _fake_call(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr(named_service_client_tools, "_call", _fake_call)

    result = await named_service_client_tools.get_object(
        namespace="sheets",
        object_ref="sheets:google:account-1:spreadsheet:sheet-1",
        filters='{"ranges":["Plan!A1:D20"]}',
    )

    assert result == {"ok": True}
    assert captured["operation"] == "object.get"
    assert captured["filters"] == {"ranges": ["Plan!A1:D20"]}


@pytest.mark.asyncio
async def test_denial_fix_affordance_user_when_own_toggle_blocks():
    """A config-allowed operation the USER turned off is user-fixable: the
    fix points at the capability picker with the service row spotlighted."""
    from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers.client_tools import (
        set_denied_named_service_entries,
    )

    props = {
        "named_services": {
            "namespaces": {
                "task": {
                    "clients": {
                        "main": {
                            "tools": {
                                "allowed_operations": ["object.get", "object.search"],
                            },
                        },
                    },
                }
            },
        }
    }
    named_service_client_tools.bind_registry({"bundle_props": props, "client_id": "main"})
    set_denied_named_service_entries({"task": ["object.get", "object.action.close"]})
    try:
        denied_op = await named_service_client_tools.get_object(
            namespace="task",
            object_ref="task:issue:ticket-1",
        )
    finally:
        set_denied_named_service_entries(None)
    fix = denied_op["fix"]
    assert fix["actor"] == "user"
    # The service row for older pickers, and the refused operation's own row.
    assert fix["surface"] == {
        "kind": "capabilities", "section": "services", "entries": ["task", "task/object.get"],
    }
    assert fix["summary"] == (
        "You have turned off 'get_object' for the 'task' service in Capabilities. "
        "Re-enable it there and retry."
    )


@pytest.mark.asyncio
async def test_a_denial_the_conversation_inherited_says_it_is_not_enabled_here():
    """The conversation started with the operation off (its starting value,
    from the Agent Card defaults) and nobody changed it. The refusal must not
    say the user turned it off; the fix still opens the operation's row."""
    from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers.client_tools import (
        set_denied_named_service_entries,
        set_inherited_named_service_denials,
    )

    props = {
        "named_services": {
            "namespaces": {
                "task": {"clients": {"main": {"tools": {"allowed_operations": ["object.get", "object.action"]}}}},
            },
        }
    }
    named_service_client_tools.bind_registry({"bundle_props": props, "client_id": "main"})
    set_denied_named_service_entries({"task": ["object.get", "object.action.close"]})
    set_inherited_named_service_denials(None, {"task": ["object.get", "object.action.close"]})
    try:
        denied_op = await named_service_client_tools.get_object(namespace="task", object_ref="task:issue:ticket-1")
        denied_action = await named_service_client_tools.object_action(
            namespace="task", object_ref="task:issue:ticket-1", action="close",
        )
    finally:
        set_denied_named_service_entries(None)
        set_inherited_named_service_denials(None, None)
    op_fix = denied_op["fix"]
    assert op_fix["actor"] == "user"
    assert op_fix["summary"] == (
        "'get_object' is not enabled for the 'task' service in this conversation: it started "
        "without it, from your Agent Card defaults. Turn it on in Capabilities and retry."
    )
    assert "turned off" not in op_fix["summary"]
    assert op_fix["surface"]["entries"] == ["task", "task/object.get"]
    action_fix = denied_action["fix"]
    assert action_fix["summary"].startswith(
        "The 'close' action is not enabled for the 'task' service in this conversation")
    assert action_fix["surface"]["entries"] == ["task", "task/object.action.close"]


@pytest.mark.asyncio
async def test_a_service_the_conversation_started_without_is_not_called_turned_off():
    from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers.client_tools import (
        set_denied_named_service_namespaces,
        set_inherited_named_service_denials,
    )

    props = {
        "named_services": {
            "namespaces": {"cnv": {"clients": {"main": {"tools": {"allowed_operations": ["object.search"]}}}}},
        }
    }
    named_service_client_tools.bind_registry({"bundle_props": props, "client_id": "main"})
    set_denied_named_service_namespaces({"cnv"})
    set_inherited_named_service_denials({"cnv"}, None)
    try:
        refused = await named_service_client_tools.search_objects(namespace="cnv", query="q")
    finally:
        set_denied_named_service_namespaces(None)
        set_inherited_named_service_denials(None, None)
    assert refused["fix"]["summary"] == (
        "The 'cnv' service is not enabled in this conversation: it started without it, from your "
        "Agent Card defaults. Turn it on in Capabilities and retry."
    )
    assert refused["fix"]["surface"]["entries"] == ["cnv"]


def _consumer_props_with_declared_exclusion() -> dict:
    """Workspace-shaped consumer config: task allows discovery+mutations and
    DECLARES object.get's exclusion with its alternative; object.delete is
    excluded with no note (the admin case)."""
    return {
        "surfaces": {
            "as_consumer": {
                "default_agent": "main",
                "agents": {
                    "main": {
                        "tools": [
                            {
                                "name": "task_service",
                                "kind": "named_service",
                                "alias": "named_services",
                                "namespaces": {
                                    "task": {
                                        "allowed": [
                                            "provider.about", "object.list",
                                            "object.search", "object.upsert",
                                        ],
                                        "excluded": {
                                            "object.get": {
                                                "reason": "Reading rides the context tools — the agent pulls task refs directly.",
                                                "agent_hint": (
                                                    "Read a task object by pulling its ref with react.pull "
                                                    "(paths: [\"task:...\"]); read the materialized conv:fi: "
                                                    "artifact with react.read."
                                                ),
                                            },
                                        },
                                    },
                                },
                            },
                        ],
                    },
                },
            },
        },
    }


def test_consumer_config_parses_declared_exclusions():
    """`namespaces.<ns>.excluded` parses next to the allowed list: op →
    {reason, agent_hint}; empty notes drop; plain strings read as a reason."""
    from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers.client_tools import (
        named_service_namespace_client_tools_config,
        normalize_named_service_excluded_notes,
    )

    policy = named_service_namespace_client_tools_config(
        _consumer_props_with_declared_exclusion(), namespace="task", client_id="main",
    )
    assert policy["allowed_operations"] == [
        "provider.about", "object.list", "object.search", "object.upsert",
    ]
    note = policy["excluded_operations"]["object.get"]
    assert note["reason"].startswith("Reading rides the context tools")
    assert "react.pull" in note["agent_hint"]

    assert normalize_named_service_excluded_notes(
        {"object.get": "reason only", "object.delete": {}, "": {"reason": "x"}}
    ) == {"object.get": {"reason": "reason only"}}


@pytest.mark.asyncio
async def test_denial_fix_actor_agent_when_exclusion_declares_alternative():
    """A DECLARED exclusion is design, and the fix belongs to the AGENT: the
    structured error tells the model the alternative path (the agent_hint)
    so it reroutes in the same turn. No surface — nothing for the user to
    fix, so chat raises no banner. An exclusion WITHOUT a note keeps the
    admin-actor fix."""
    props = _consumer_props_with_declared_exclusion()
    named_service_client_tools.bind_registry({"bundle_props": props, "client_id": "main"})

    declared = await named_service_client_tools.get_object(
        namespace="task",
        object_ref="task:issue:ticket-1",
    )
    assert declared["ok"] is False
    assert declared["error"] == "named_service_tool_not_allowed_for_client"
    fix = declared["fix"]
    assert fix["actor"] == "agent"
    assert "react.pull" in fix["summary"]
    assert fix["reason"].startswith("Reading rides the context tools")
    assert "surface" not in fix
    assert "fix.summary" in declared["message"]

    undeclared = await named_service_client_tools.delete_object(
        namespace="task",
        object_ref="task:issue:ticket-1",
    )
    assert undeclared["fix"]["actor"] == "admin"
    assert "namespaces.task.allowed" in undeclared["fix"]["summary"]


def test_named_service_error_fix_rides_the_response_contract():
    """Realm authors declare the affordance on their error; it serializes and
    round-trips through the response envelope untouched."""
    fix = {
        "actor": "provider",
        "summary": "Review the issue on the Tasks board or ask its owner to share it.",
        "surface": {"kind": "url", "url": "/api/integrations/bundles/t/p/task-tracker@1-0/widgets/task_tracker_tasks", "label": "Open Tasks"},
    }
    response = NamedServiceResponse.error_response(
        code="task_issue_attachment_read_denied",
        message="Attachment outside your access.",
        status=403,
        namespace="task",
        fix=fix,
    )
    payload = response.to_dict()
    assert payload["error"]["fix"] == fix
    rehydrated = NamedServiceResponse.from_dict(payload)
    assert rehydrated.error is not None
    assert rehydrated.error.fix == fix
    # Absent fix stays absent (no empty-key noise in the wire contract).
    bare = NamedServiceResponse.error_response(code="x", message="y").to_dict()
    assert "fix" not in bare["error"]
