---
id: repo:kdcube-ai-app/app/ai-app/docs/runtime/cross-runtime-context-README.md
title: "Cross-Runtime Context"
summary: "Reference for the portable context room that carries request identity, bundle call context, and platform descriptors across KDCube runtime boundaries."
tags: ["runtime", "context", "comm_ctx", "portable-spec", "subprocess", "iso-runtime", "namespace-services"]
keywords:
  [
    "cross runtime context",
    "portable context room",
    "comm_ctx",
    "REQUEST_CONTEXT",
    "BUNDLE_CALL_CONTEXT",
    "NAMED_SERVICE_DISCOVERY",
    "PORTABLE_SPEC_JSON",
    "ContextVar restore",
  ]
updated_at: 2026-08-26
see_also:
  - repo:kdcube-ai-app/app/ai-app/docs/runtime/README.md
  - repo:kdcube-ai-app/app/ai-app/docs/runtime/tenant-project-user-and-execution-boundaries-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/runtime/cross-app-surface-interoperability-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/runtime/cross-kdcube-app-surface-interoperability-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/runtime/fenced-runtime-bootstrap-and-reduce-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/bundle-runtime-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/exec/runtime-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/exec/README-iso-runtime.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/namespace-services/clients-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/service/comm/comm-recording-event-sinks-README.md
---
# Cross-Runtime Context

The cross-runtime context is the platform-owned portable room that lets KDCube
preserve request identity and small runtime descriptors when execution crosses
async tasks, tools, subprocesses, Docker/Fargate supervisors, and peer bundle
calls.

It is not a generic object serializer. It is a compact set of JSON-safe fields
that the target runtime can use to rebuild trusted SDK surfaces.

## What Crosses

The current portable context is carried through `contextvars.comm_ctx` inside
`PORTABLE_SPEC_JSON`:

```text
comm_ctx
  REQUEST_CONTEXT
    ExternalEventPayload
      actor.tenant_id
      actor.project_id
      routing.bundle_id
      routing.session_id
      routing.conversation_id
      routing.turn_id
      user.user_id / roles / permissions / identity_authority
      request metadata
      bundle_call_context

  BUNDLE_ID
    current bundle id for bundle-scoped helpers

  BUNDLE_CALL_CONTEXT
    JSON-safe bundle-owned invocation metadata

  NAMED_SERVICE_DISCOVERY
    schema = kdcube.named_service.discovery.v1
    backend = redis
    tenant
    project

accounting
  context
    tenant_id / project_id / user_id / session_id
    conversation_id / turn_id / app_bundle_id / component
    agent_id
  enrichment
    metadata / seed_system_resources
```

The host builds the portable spec in:

```text
kdcube_ai_app/apps/chat/sdk/runtime/snapshot.py
```

Child runtimes restore it in:

```text
kdcube_ai_app/apps/chat/sdk/runtime/bootstrap.py
```

In-memory tool execution restores it in the host process itself, through
`ToolSubsystem.prebind_for_in_memory`. The restore runs in this order:

1. Each owning module restores its own variables: `run_ctx`, `accounting`,
   and `comm_ctx` (request context, bundle id, bundle call context, named-service
   discovery).
2. The generic snapshot (`cv_snapshot`) restores the remaining module-level
   ContextVars, such as the request trace and Connection Hub's account scope.
   It never overwrites a variable that step 1 owns.

The generic snapshot stores each value as plain JSON, and the restore sets it
back unchanged. It finds variables through `gc.get_objects()`, so it covers
those whose name or default is a tracked object, in practice dict- and
list-valued ones. A variable that must cross a runtime boundary with any other
value needs a dedicated restore like those in step 1.

The context accessors live in:

```text
kdcube_ai_app/apps/chat/sdk/runtime/comm_ctx.py
```

## Model Arguments Do Not Select Runtime Identity

The host binds `REQUEST_CONTEXT` before model-facing tools run. Tenant,
project, actor, user, authority provenance, routing, and accounting context
come from authenticated ingress and trusted runtime resolution. A model/tool
argument can name an object, conversation, turn, provider operation, or file
ref; it cannot replace the bound user context.

This distinction governs materialization across a runtime boundary:

```text
model/agent argument
  untrusted object locator
       |
       v
trusted resolver
  RuntimeCtx tenant/project/user + carried authority
       |
       +-- in scope ------> materialize into current workspace
       +-- outside scope -> missing/denied; materialize nothing
```

For ReAct conversation history, the runtime passes its bound `user_id` into
the context index lookup even when the ref names another conversation and
turn. For git-backed workspace history, lineage refs include
`tenant/project/user_id/conversation_id`. For external owner refs, the
registered owner resolver authorizes under the restored request identity.

This remains true when model behavior is compromised. The model can alter the
locator or tool arguments it proposes; the restored context continues to
select the user and authority under which trusted storage and tools evaluate
that request.

## Portable Context And Trusted Runtime Configuration

The request-context portion serializes identity, routing, authority,
accounting, and other JSON-safe descriptors. These runtime objects stay in
their owning process and are reconstructed where required:

- Redis client objects
- Postgres pools
- bundle entrypoint instances
- Python callbacks
- arbitrary provider/client objects
- non-JSON selector functions
- large documents or binary payloads

The complete `PORTABLE_SPEC_JSON` also contains `model_config`. In the current
implementation, `ModelConfigSpec` can carry model-provider keys so a local child
or trusted supervisor can rebuild `ModelService`. Docker/Fargate supervisor
bootstrap can additionally receive descriptor payloads and resolve settings and
secrets for trusted tool implementations.

Split execution applies a second boundary. The restricted executor payload
strips `PORTABLE_SPEC_JSON`, descriptor payloads, app/platform storage paths,
tool implementation specs, and other privileged runtime globals. Generated
code receives the narrow executor environment and calls trusted tools through
the supervisor socket. Provider-account credentials and user secrets resolve
through those trusted supervisor-side implementations.

Under the `secrets-file` provider, the folder-stored secret records a Docker or
Fargate supervisor receives belong to the run's own user only, taken from the
execution context's `user_id`, plus the app records the payload scope allows.
Another user's records never reach a run, and a run with no known user receives
no user record at all.

## ReAct Agent Identity

`agent_id` is part of the ReAct runtime context and the accounting context. The
host resolves it from the submitted event lane, stores it on `RuntimeCtx`, and
binds it into accounting before the ReAct run settles usage. When a runtime
boundary is crossed, `snapshot_ctxvars()` includes the accounting context and
`restore_ctxvars()` recreates it in the child runtime.

Consequences:

- stored accounting events can expose `agent_id` as a root context field;
- comm envelopes can expose the same id under `metadata.agent_id`;
- accounting role/model dimensions remain independent from `agent_id`.

For subagents, the host binds the subagent `agent_id` before it calls
`build_portable_spec(...)` and before it exports `COMM_SPEC`. The resulting
snapshot carries the subagent identity through comm metadata and accounting
context. A snapshot built before the subagent scope is bound represents the
host/coordinator identity.

## Actor Identity And Authority

Some executions start from a surface identity that is not the platform account
which owns roles or funding. For example, a Telegram-triggered scheduled
automation can execute as `telegram_100200300` for app storage and audit, while
the Telegram identity has a Connection Hub edge to a platform user that owns
the effective roles and economics authority.

Resolution happens at guarded boundaries. The boundary declares the authority
it requires. If the current actor identity is already in that authority, the
resolver checks its grants directly. If the boundary requires another authority,
Connection Hub resolves the required edge and records the resulting projection
in the request context. After that, downstream role and economics checks read
the already-carried projection; they should not ask every surface how to
reinterpret the actor.

The portable shape is:

```text
REQUEST_CONTEXT.user
  user_id       = telegram_100200300        # actor/storage identity
  roles         = ["kdcube:role:super-admin"]
  permissions   = [...]

BUNDLE_CALL_CONTEXT.identity_authority
  actor_user_id      = telegram_100200300
  storage_user_id    = telegram_100200300
  platform_user_id   = a1b2c3d4-...
  economics_user_id  = a1b2c3d4-...
  platform_roles     = ["kdcube:role:super-admin"]
  platform_permissions = [...]
  economics_budget_bypass = true
  identity_provider  = telegram
  identity_provider_subject = 100200300

BUNDLE_CALL_CONTEXT.connection_edges
  - edge_id           = edge_...
    from_authority_id = telegram.kdcube_ref
    from_identity     = telegram.kdcube_ref:100200300
    to_authority_id   = platform
    to_identity       = platform:a1b2c3d4-...
    grants            = ["identity:family"]
    used_for          = ["authority_projection", "economics"]

UserSession.identity_authority
  same authority envelope when the execution starts at the gateway selector
```

`REQUEST_CONTEXT.user` is what generic role validators see after context is
bound. `UserSession.identity_authority` preserves the same provenance at the
gateway/session boundary. `BUNDLE_CALL_CONTEXT.identity_authority` carries it
across subprocesses, isolated runtimes, and peer app calls.
`BUNDLE_CALL_CONTEXT.connection_edges` is the JSON-safe audit/provenance stack
of resolved edges used so far. It is not a directory of all possible identities;
it grows only when execution crosses a boundary that requires a new authority.

Rules:

- actor identity remains the surface/app identity unless the product explicitly
  migrates storage scope;
- platform roles must come from the platform principal/authority resolver, not
  from a surface-local role such as a Telegram admin flag;
- economics may bill/check `economics_user_id` while app storage continues to
  use `actor_user_id`;
- accounting events should preserve both the actor identity that caused the
  spend and the economics identity that owns the quota/funding decision;
- the authority object must be JSON-safe because it travels in
  `bundle_call_context` through `PORTABLE_SPEC_JSON`;
- detached work must bind this context before invoking ReAct, tools, peer app
  calls, or isolated runtimes.

## Flow

```text
Host proc task
        |
        | bind_current_request_context(...)
        | bind_named_service_discovery(...)
        | update_current_bundle_call_context(...)
        v
+------------------------------------------+
| ContextVars in current task              |
| - REQUEST_CONTEXT_CV                     |
| - BUNDLE_ID_CV                           |
| - BUNDLE_CALL_CONTEXT_CV                 |
| - NAMED_SERVICE_DISCOVERY_CV             |
+------------------+-----------------------+
                   |
                   | build_portable_spec(...)
                   v
+------------------------------------------+
| PORTABLE_SPEC_JSON                       |
| contextvars.comm_ctx                     |
|   REQUEST_CONTEXT                        |
|   BUNDLE_ID                              |
|   BUNDLE_CALL_CONTEXT                    |
|   NAMED_SERVICE_DISCOVERY                |
| named_services_context                   |
|   client_id                              |
|   bundle_props (surfaces.as_consumer)    |
+------------------+-----------------------+
                   |
                   | runtime bootstrap
                   v
+------------------------------------------+
| Target runtime                           |
| - restores comm_ctx ContextVars          |
| - rebuilds communicator from comm spec   |
| - rebuilds Redis clients from settings   |
| - rebuilds ModelService / ToolSubsystem  |
+------------------+-----------------------+
                   |
                   v
trusted bundle/tool code uses normal SDK accessors
```

## Accessors

| Context | Write/bind | Read |
| --- | --- | --- |
| request context | `bind_current_request_context(...)` | `get_current_request_context()` |
| bundle id | `bind_current_bundle_id(...)` or request bind | `get_current_bundle_id()` |
| bundle call context | `update_current_bundle_call_context(...)`, `bind_current_bundle_call_context_patch(...)` | `get_current_bundle_call_context()` |
| named-service discovery | `bind_named_service_discovery(...)` | `get_current_named_service_discovery()` |

Bundle code should normally write only `bundle_call_context`. Platform code
binds request context, bundle id, and named-service discovery.

## Named Service Discovery Context

Named Service Discovery is a provider lookup table scoped to tenant/project.
Provider bundles register records in Redis when they are loaded. Client bundles
configure the namespace and client policy, then resolve provider location at
call time.

The portable context carries only this descriptor:

```json
{
  "schema": "kdcube.named_service.discovery.v1",
  "backend": "redis",
  "tenant": "tenant-a",
  "project": "project-a"
}
```

In the target runtime, `get_current_named_service_discovery()` reconstructs a
`RedisNamedServiceDiscovery` using the runtime Redis configuration. It first
uses the explicit `NAMED_SERVICE_DISCOVERY` descriptor when present. If that
descriptor is absent but `REQUEST_CONTEXT` was restored, it uses
`REQUEST_CONTEXT.actor.tenant_id` and `REQUEST_CONTEXT.actor.project_id` as the
discovery scope. This is why named-service tools can discover providers after a
subprocess or ISO bootstrap without passing a live Redis object into the tool
registry.

Provider calls still run through a runtime bridge:

| Bridge | Use |
| --- | --- |
| `bundle_registry` | Same-KDCube direct registry call when the runtime has a platform-bound local named-service caller. |
| `bundle_operation` | Same-KDCube operation facade, useful when the provider exposes `@api(alias="named_service")` or when direct registry call is unavailable. |
| `module` | Same-runtime importable module provider. |

Provider discovery, caller identity, and named-service admission answer three
different questions. Discovery locates the provider. The restored request and
`AuthContext` identify the actor. Required `NamedServiceAdmission` selects
application or delegated authority for one decoded invocation. A delegated
relay carries only a typed, non-secret selector alongside the provider request;
the target validates it against the restored actor and resolves the current
Connection Hub card/catalog decision immediately before dispatch. Card bodies,
catalog documents, account scopes, and credentials remain in their owning
trusted services.

The isolated-runtime named-service path uses the trusted Data Bus
request/reply relay to reach one of those provider bridges. MCP is a separate
protocol surface: an app may explicitly expose the same domain through MCP,
but named-service discovery does not infer or mount an MCP adapter.

The complete distinction between the current local named-service bridges, the
isolated-runtime Data Bus relay, real MCP/HTTP transports, and cross-KDCube
calls is in
[Cross-App Surface Interoperability](cross-app-surface-interoperability-README.md).

The call must preserve request identity. The provider authorizes through the
current `ExternalEventPayload` / `AuthContext`, not through a model-supplied
user id.

## Named Service Client Policy Context

Discovery answers which providers exist; client policy answers what THIS
client may call on them. The policy lives in the consumer descriptor
(`surfaces.as_consumer.agents.<agent>.tools[named_service].namespaces.<ns>.allowed`)
and is read from the tool registry's `bundle_props` with the acting
`client_id`.

The portable spec carries it as `named_services_context`:

```json
{
  "client_id": "default.react.agent",
  "bundle_props": {"surfaces": {"as_consumer": {"...": "..."}}}
}
```

The host side builds it in `ToolSubsystem.build_portable_spec` (only the
`surfaces.as_consumer` subtree plus the legacy `named_services` root — the
exact subtree the policy reads, keeping the room small). The child side
hydrates it in `bootstrap.make_registry`, so named-service tools running in a
subprocess or ISO supervisor apply the same allowances as a direct in-host
call — a `send`/`upsert` allowed for the agent works identically from
generated code. A spec without this member leaves the child on the built-in
read-only operation defaults.

The conversation's denials (the capability-picker selection) narrow that
ceiling for one turn. `BaseWorkflow.apply_user_agent_selection` writes them at
the start of each turn into the bundle call context, under
`named_service_denials`:

```json
{"named_service_denials": {"namespaces": ["mail"], "entries": {"docs": ["object.schema"]}}}
```

`client_tools.denied_named_service_namespaces()` and
`denied_named_service_entries(namespace)` read them back, so a tools module
loaded as a dynamic copy, a subprocess and an ISO runtime all see the same
denials as the host. They are not carried by the generic ContextVar snapshot:
that snapshot finds ContextVars through the garbage collector, which does not
track a ContextVar whose default is `None`, so it is not a carrier for values a
child runtime needs.

Provider calls from isolated runtimes execute through the Data Bus relay. The
provider request and its platform-owned admission selector travel to the
provider bundle's worker. That worker restores identity, binds a local
peer-bundle caller, resolves delegated authority for this invocation, and
dispatches under the resulting account scope. Full round-trip reference:
`docs/sdk/solutions/kdcube-services/named-services-from-isolated-runtime-README.md`.

## Bundle Call Context

`bundle_call_context` is the bundle-owned part of the portable room. It is for
small request-scoped metadata that must follow nested tools and child runtimes.

Good values:

- ids
- execution modes
- selected agent strength
- correlation ids
- request-scoped policy snapshots
- `role_models` overlays for the current invocation

Bad values:

- secrets
- large documents
- binary payloads
- mutable process-local objects
- durable state that a later request must recover

If a later cron/job/request needs the value, store it in durable bundle state
and re-bind it when that later invocation starts.

What a child receives is the call context live at the moment the portable spec
is built. `ToolSubsystem.bind_portable_runtime_context` rebinds the request
from `registry["comm_context"]`, but lays the live call context over the one
stored on that request object: a value the turn wrote after the request object
was built (the conversation's `named_service_denials`), or while another
request object was bound (a subagent, an inline-file scope), still reaches the
child.

### The generic ContextVar snapshot never overrides a pocket

Besides the dedicated pockets (`run_ctx`, `comm_ctx`, accounting), the spec
carries a best-effort generic snapshot (`cv_snapshot`) of other ContextVars the
garbage collector can find. Its values are stored as they are, JSON-safe. The
child restores the generic snapshot first and the dedicated pockets after it,
so a pocket always has the last word on the ContextVars it owns. Before this
order and the matching decoder (`bootstrap._decode_value`), every dict-valued
ContextVar was set to `None` in the child after its pocket had restored it: the
bundle call context, the named-service discovery context, the Connection Hub
account scope.

## Runtime Guarantees By Boundary

| Boundary | Guaranteed |
| --- | --- |
| Same async task | Current ContextVars are visible during awaits. |
| In-process tool | Tool module sees the same restored request and bundle call context after SDK binding. |
| Local subprocess tool | `PORTABLE_SPEC_JSON` restores the generic ContextVar snapshot, then `run_ctx`, `comm_ctx`, and accounting (the pockets win); Redis/comm/model services are rebuilt from config. |
| Docker/Fargate supervisor | Same portable context restore, plus descriptor-backed settings/secrets for trusted supervisor tools. |
| Docker/Fargate executor | Minimal safe env and supervisor socket only; executor asks supervisor for approved tool calls. |
| Peer bundle local operation | Platform local caller builds a target request context for the target bundle and binds it around the call. |
| Data Bus handler | Handler receives `DataBusContext`; actor/auth metadata restores user context, and the worker binds a local peer-bundle named-service caller for nested platform calls. |
| Cron/job | Headless by default; use stored job auth/request metadata when a job must act on behalf of a user. |

## Design Rules

1. Keep the portable room JSON-safe and small.
2. Do not pass live infrastructure handles through tool registries.
3. Reconstruct runtime services from descriptor-backed settings.
4. Let platform code bind platform context; let bundle code write only
   bundle-owned call metadata.
5. Treat browser state, comm relay state, Data Bus state, and conversation lane
   state as separate surfaces.
6. Preserve user/session context for provider calls; do not let models provide
   identity as ordinary tool arguments.
