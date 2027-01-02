---
id: repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/bundle-lifecycle-README.md
title: "Bundle Lifecycle"
summary: "Application lifecycle model covering supervised preparation, process-local and shared hooks, readiness admission, invocation, background jobs, targeted retirement, guarded deprovisioning, singleton state, and phase-appropriate storage and configuration."
tags: ["sdk", "bundle", "lifecycle", "readiness", "storage", "configuration", "entrypoint", "background-jobs", "deprovision"]
keywords: ["bundle discovery and load", "supervised application preparation", "service.readiness", "initialization hooks", "on_bundle_load", "on_app_deploy", "on_app_deprovision", "application admission", "invocation phases", "on_job lifecycle", "background job lifecycle", "managed bundle deletion", "targeted bundle retirement", "application data purge", "purge-data", "force-retire", "singleton bundle state", "ui build lifecycle", "storage availability by phase", "configuration availability by phase", "bundle lifecycle model"]
updated_at: 2026-12-17
see_also:
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/bundle-developer-guide-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/bundle-runtime-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/ui-components-lifecycle-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/app-deployment-and-static-widget-delivery-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/configuration/bundle-runtime-configuration-and-secrets-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/bundle-storage-and-cache-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/bundle-interfaces-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/bundle-venv-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/auth-bundle-federated-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/service/comm/client-transport-protocols-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/service/streams/background-jobs-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/build/design/@longrun-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/arch/proc/application-startup-health-and-readiness-README.md
---
# Bundle Lifecycle

This doc explains the **runtime lifecycle** of a bundle and the **storage/config surfaces** available to it.

Read it together with:

- [Bundle Runtime](bundle-runtime-README.md) for request/tool runtime surfaces
- [Bundle Interfaces](bundle-interfaces-README.md) for streaming/widgets/operations
- [Client Communication](../../service/comm/client-transport-protocols-README.md) when the bundle also ships client code
- [Bundle Longrun Design](build/design/@longrun-README.md) for the proposed
  future lifecycle for supervised bundle-owned long-running tasks

## Mental model

Write bundle code as **stateless per invocation**.

Even if a deployment enables singleton reuse, durable bundle state should live in:
- bundle props
- secrets
- Redis KV cache
- bundle storage backend
- shared local bundle storage
- cached per-bundle venvs for decorated external Python callables

Do **not** rely on Python instance fields as durable cross-request state.

Critical discovery rule:

- the first lifecycle phase is module import
- bundle-local Python imports must be package-relative before decorators,
  hooks, or runtime methods can be discovered
- see [Bundle Runtime](bundle-runtime-README.md#critical-bundle-local-import-rule)
  for the full import-isolation contract

## Lifecycle at a glance

```mermaid
flowchart TD
    R[Bundle registry entry] --> D["@bundle_entrypoint discovery"]
    D --> G[Publish desired application generation]
    G --> T[Owned preparation task]
    T --> I[Instantiate or rebind entrypoint]
    I --> L[on_bundle_load once per app spec in this proc process]
    L --> AD[on_app_deploy once per shared resource generation]
    AD --> U[Reconcile configured shared resources and UI]
    U --> A[Mark desired generation ready]
    A --> Q[Admit turn, REST, MCP, UI, job, or event]
    A --> S["@cron due scan"]
    S --> JQ[Redis background job stream]
    JQ --> J["@on_job invocation"]
    Q --> B[Build request routing/comm_context + refresh bundle props]
    J --> B
    B --> C[on_props_changed when effective props changed]
    C --> P[pre_run_hook]
    P --> E[execute_core]
    E --> V[@venv boundary optional]
    V --> O[post_run_hook]
    O --> F[on_turn_completed finalizer]
    A -->|explicit delete| X[Close admission and recurring work]
    X --> DP[on_app_deprovision once per logical operation]
    DP --> RT[Retire only this app's runtime state]
```

## Main phases

| Phase | When | What happens |
|---|---|---|
| Desired-state publication | Proc startup and each registry/props update | Proc computes the application's desired generation and schedules or supersedes its owned preparation task |
| Source materialization | During app preparation | Git-backed source is resolved for this app without serializing the complete registry |
| Discovery and instantiation | During app preparation | Loader imports the module, finds `@bundle_entrypoint`, and creates or rebinds the entrypoint |
| Process-local init | Once per loaded app spec in each proc process | `on_bundle_load(...)` prepares local handles, caches, repos, indexes, or other process-owned resources |
| Shared resource deployment | Once per shared app-resource generation | `on_app_deploy(...)` and configured resource reconcilers publish generation-fenced shared state; UI is one participant |
| Readiness publication | After local and shared preparation succeeds | The current proc marks the desired app generation ready and enables its scheduler/Data Bus adapters |
| Admission | Before every app door | Unready apps return a structured retryable diagnosis or leave queued work unacknowledged |
| Instantiation for invocation | Per request by default | A ready app entrypoint is created with `config`, `comm_context`, `pg_pool`, `redis`, or a singleton is rebound |
| Request prep | Every invocation | Request-bound routing/identity is rebuilt, singleton instances are rebound, bundle props are loaded/merged, hooks can run |
| Scheduled due scan | According to `@cron(...)` | The cron method may detect due work and enqueue ready jobs; it should stay small and idempotent |
| Background job invocation | When proc claims a jobs-stream item | Proc rebuilds bundle runtime context and invokes the async `@on_job(job=...)` method |
| Execution | Every invocation | `execute_core(...)` handles the chat turn or bundle operation |
| Decorated external execution | On demand inside an invocation | `@venv(...)` functions run in a cached per-bundle subprocess venv; the venv is rebuilt only when its `requirements.txt` hash changes |
| Success completion | Successful invocation | `post_run_hook(...)` can finalize success-only bookkeeping |
| Turn finalization | Every invocation after completion, error, or cancellation | `on_turn_completed(...)` can release per-turn resources; it must be fast and idempotent |
| App deprovisioning | Explicit deletion through the guarded delete operation | Admission and recurring work close before `on_app_deprovision(...)` cleans app-owned resources; retries reuse one durable operation ID |
| Runtime retirement | Successful deprovisioning, or descriptor reconciliation without deprovisioning | Only the target app's preparation, code, widgets, sidecars, schedules, Data Bus handlers, and property cache are removed; sibling apps remain live |

## Readiness And Admission

Every configured app prepares under its own proc-owned task. App inventory may
declare aggregate policy beside the source/module fields:

```yaml
service:
  readiness: independent  # independent (default) | required
```

`independent` keeps unrelated proc traffic ready while this app prepares.
`required` also makes this app contribute to aggregate proc `GET /health`.
Both modes deny this app's REST, MCP, UI, turn, job, event, and peer-call doors
until its desired generation is ready. When a reload brings another version from
Git, the present version goes on answering until then, and background work from
`on_bundle_load` runs in both versions meanwhile. The conditions are in
[The present version serves until the new one is prepared](../../arch/proc/application-startup-health-and-readiness-README.md#the-present-version-serves-until-the-new-one-is-prepared).

HTTP callers receive a retryable `503` with `type: application_not_ready`,
also when a reload invalidates the `on_bundle_load` they were waiting on, or
evicts the generation a running call imports from.
Queue-backed work remains unacknowledged for later delivery. The admission
check is side-effect-free: callers do not start initialization or deployment
repair.

See
[Application Startup, Health, And Readiness](../../arch/proc/application-startup-health-and-readiness-README.md)
for the canonical state, health, retry, and deployment-adapter contract.

## Instance lifetime

### Default mental model

Treat each incoming chat turn or operation call as a fresh invocation:
- one request
- one execution path
- one result

### Singleton reuse

The registry may enable `singleton=true`.

If that happens:
- the entrypoint instance may be reused
- the singleton cache is by loaded bundle spec in the current proc worker, not by request
- the same singleton instance may therefore serve multiple turns and REST operations over time
- `rebind_request_context(...)` refreshes request-bound objects such as `comm_context`
- `on_bundle_load(...)` still runs only once per process per tenant/project

Important precision:

- singleton reuse is **not** keyed by `tenant/project`
- singleton reuse is **not** keyed by `bundle_id` alone
- every loaded `BundleSpec` carries a required application `id`
- the cache key is the loaded bundle spec (`id + path + module`) in the current worker

Operationally, the bundle registry still exposes one active loaded spec for a
given `bundle_id` at a time, so different refs of the same `bundle_id` do not
normally coexist as active runtime entries in one worker.

Even with singleton reuse, you should still treat runtime memory as ephemeral and non-authoritative.

Important:
- singleton reuse does **not** make `self.comm`, current actor, current user, current conversation, or current turn durable
- those are per-invocation surfaces and must be treated as request-local
- do not cache request-bound values from one call and reuse them in another
- platform does not serialize singleton invocations for you; bundle code may still be used concurrently
- what the platform guarantees is that request execution context is rebound per invocation and must not live as shared singleton state

## Entrypoint methods and timing

| Method | Frequency | Purpose |
|---|---|---|
| `on_bundle_load(**kwargs)` | once per loaded app spec in each proc process | build local indexes, warm caches, clone repos, and prepare process-owned resources before this process admits the app |
| `on_app_deploy(**kwargs)` | fleet-coordinated per source/config/runtime resource generation; interrupted work may be retried | publish idempotent shared catalogs, schemas, indexes, projections, generated assets, or other app resources |
| `on_app_deprovision(**kwargs)` | once per logical explicit-delete operation; interrupted work may be retried | remove app-owned operational resources and, only when explicitly permitted, durable app data |
| `on_props_changed(...)` | when effective props changed for the active instance | reconcile long-lived side effects after props refresh |
| `pre_run_hook(state=...)` | every invocation | last-minute validation or reconciliation |
| `execute_core(state=..., thread_id=..., params=...)` | every invocation | main bundle logic |
| `@on_job` handler | each claimed background job | execute ready work from the jobs stream with explicit job metadata/payload |
| `post_run_hook(state=..., result=...)` | successful invocation | final success-only bookkeeping |
| `on_turn_completed(state=..., result=..., error=..., status=..., reason=...)` | after success, error, or cancellation | best-effort per-turn cleanup; called by the proc bundle runner, with a short timeout |
| `rebind_request_context(...)` | singleton reuse only | refresh request-local handles on cached instance before the current call runs |

Important:
- `on_bundle_load(...)` is intended to be deterministic and idempotent
- `on_app_deploy(...)` must be async and idempotent; its shared-filesystem lock
  provides at-least-once recovery after an interrupted owner, not a transaction
  around external side effects
- both hooks run under the process-local application lifecycle supervisor;
  neither an HTTP request nor the proc lifespan waits for the complete app
  registry to finish
- `on_turn_completed(...)` is for fast cleanup only; do not do expensive reporting or user-facing work there
- do not store request-local state there
- use storage for durable state, not instance fields

`on_props_changed(...)` is different from `on_bundle_load(...)`:

- it runs after effective bundle props changed
- it is for reconciling long-lived side effects, not for request-local logic
- it should also be deterministic and idempotent
- slow generation preparation belongs to supervised `on_bundle_load(...)` or
  `on_app_deploy(...)`, not the props-change notification itself

`on_app_deploy(...)` is also different from `on_bundle_load(...)`. It is the
fleet-coordinated shared-resource barrier for every app generation. Static UI
publication is one optional participant in that barrier. See
[App Deployment And Static Widget Delivery](app-deployment-and-static-widget-delivery-README.md)
for its static-surface modes and storage contract, and
[Application Startup, Health, And Readiness](../../arch/proc/application-startup-health-and-readiness-README.md)
for supervision, readiness, and admission.

## Removal, deprovisioning, and durable data

Implementation status on 2026-09-10: targeted runtime retirement and guarded
`on_app_deprovision(...)` are implemented for the local CLI delete operation.

These are three different operations:

| Operation | Owner | Effect |
|---|---|---|
| Runtime retirement | platform | removes one app's loaded code, widgets, sidecars, readiness task, schedules, Data Bus handlers, and property cache |
| App deprovisioning | app hook under platform supervision | unregisters or removes resources the app created and owns, such as external subscriptions, app-prefixed cache records, generated indexes, or app-specific infrastructure |
| Durable-data purge | app hook after explicit operator permission | may irreversibly remove the app's tenant/project-scoped PostgreSQL records, object/file storage, and other retained business data |

`kdcube bundle delete <bundle-id>` is the explicit deprovision operation. When
the local runtime is running, it closes admission and recurring work for the
target, invokes its optional `on_app_deprovision(...)` hook with
`purge_data=False`, and removes descriptor authority only after the hook
succeeds. No hook is a successful no-op. Durable user and business data must be
retained in this mode.

`kdcube bundle delete <bundle-id> --purge-data` grants the hook permission to
delete its durable app-owned data. The flag grants permission; it does not tell
the platform how an app stores data and does not cause the platform to guess
table names, Redis keys, storage prefixes, or external resources.

The command modifiers have these exact meanings:

| Command | `purge_data` passed to the hook | If app deprovisioning fails |
|---|---:|---|
| `bundle delete <id>` | `False` | the descriptor remains so the operator can fix the failure and retry |
| `bundle delete <id> --purge-data` | `True` | the descriptor remains; no data purge is reported as complete |
| `bundle delete <id> --force-retire` | `False` | descriptor and runtime retirement continue, with `cleanup_incomplete` reported |
| `bundle delete <id> --purge-data --force-retire` | `True` | retirement continues, but failed cleanup and failed purge remain explicitly incomplete |

`--force-retire` changes failure handling only. It does not grant permission to
purge data, synthesize cleanup, or turn a failed purge into a successful one.
`--purge-data` still requires a running `chat-proc`, including when combined
with `--force-retire`.

Managed decommissioning starts while the installed descriptor and source are
still available, because the platform needs both to invoke the app hook with
its last effective configuration. Use `kdcube bundle delete <bundle-id>` for
that lifecycle. Removing an ID from descriptor input and reconciling it is an
inventory operation: it retires the target runtime state, but has no authority
to invoke app cleanup and no durable-data purge permission.

The hook is an async instance or module function:

```python
async def on_app_deprovision(
    *,
    bundle_spec,
    agentic_spec,
    storage_root,
    tenant,
    project,
    props,
    pg_pool,
    redis,
    operation_id,
    purge_data,
    logger,
):
    ...
```

Contract:

- the platform runs the exact installed app generation with its last effective
  descriptor configuration; lifecycle secrets remain server-side
- the lifecycle identity is tenant/project/app-scoped system authority, never a
  request user or an inherited connected-account grant
- the hook may remove only resources owned by this app in that tenant/project
- `purge_data=False` forbids deletion of retained user or business data
- retries reuse `operation_id`; the hook must be idempotent because external
  effects cannot be covered by one cross-system transaction
- the platform records start, success, or failure before removing source and
  configuration authority
- failure leaves the descriptor entry intact and returns a retryable,
  actionable result; it must not be reported as successful deletion
- `--force-retire` may continue descriptor and runtime retirement after a failed
  deprovision request, but reports that app-owned cleanup remains incomplete;
  when purge was requested, it also reports that purge did not complete
- removing an ID through descriptor reconciliation retires its runtime state but
  does not infer permission to execute app cleanup or purge durable data
- sibling applications are never prepared, reloaded, stopped, or deprovisioned
  as a side effect

If `chat-proc` is stopped, the CLI cannot safely execute trusted app lifecycle
code. Managed deletion without `--purge-data` may still remove descriptor
authority and retire the app on next startup, but must report that
deprovisioning was not run. `--purge-data` fails closed until the runtime is
available; `--force-retire` does not override this purge precondition.

The CLI persists the delete operation ID under the runtime workdir until the
operation finishes. A retry after an interrupted command therefore reuses the
same logical operation instead of silently creating a second cleanup request.

A future process-local `on_bundle_unload(...)` may release in-memory clients or
temporary handles in every worker. It is not the durable, operation-coordinated
`on_app_deprovision(...)` contract.

`@venv(...)` is separate from `on_bundle_load(...)`:
- it is not a one-time init hook
- it is evaluated lazily when the decorated callable is invoked
- it uses bundle-managed local storage for its cached venv
- it should be treated as an execution boundary, not as part of the shared proc instance lifecycle
- its cache key is effectively one venv per bundle id
- code reload and venv rebuild are separate:
  - Python source changes still require normal bundle reload in proc
  - `requirements.txt` changes rebuild the cached venv on the next decorated call

## Request-bound communicator and REST operations

Bundle operations use the same request-bound communicator model as normal chat turns.

For each REST call to:
- `/bundles/{tenant}/{project}/{bundle_id}/operations/{operation}`
- `/bundles/{tenant}/{project}/{bundle_id}/public/{operation}`

proc builds a fresh `ExternalEventPayload` from the current request/session:
- tenant and project
- user/session identity
- request id
- bundle id
- stream/socket id when the client propagated it

That `comm_context` is passed into `get_workflow_instance(...)`.

A bundle public `federated_token_claim` operation is also request-bound. The
bundle validates the upstream identity during that call and receives a scoped
Data Bus token from `issue_federated_data_bus_token(...)`. Later
`data_bus.publish` messages are handled by the processor-owned Data Bus worker
path, not by keeping state in the claim request.

What happens next depends on instance lifetime:

- non-singleton bundle:
  - a fresh entrypoint instance is created for the request
  - `self.comm_context` is request-local from the start
  - `self.comm` is built from that request context
- singleton bundle:
  - the cached instance is reused
  - before the operation runs, `rebind_request_context(...)` refreshes request-local state
  - for `BaseEntrypoint`, rebinding updates task-local request context so `self.comm_context` / `self.comm` resolve against the current invocation instead of shared instance state
  - the shared singleton object may still hold bundle-owned shared state, but request execution context must be treated as per-invocation only

So yes: the bundle does receive a request-specific communicator for REST calls, but it is passed indirectly through `comm_context`, not as a separate operation argument.

Practical rule:
- inside bundle code, use `self.comm` / `self.comm_context` as request-bound surfaces
- if the bundle is singleton, never retain an old communicator reference across requests
- `self.comm.data_bus` follows the same rule; publish from the current
  invocation's communicator so actor/reply metadata is fresh
- use `bundle_call_context` for small bundle-owned metadata that must follow
  this invocation into tools, nested agents, and isolated runtimes

For custom singleton bundles that do not use `BaseEntrypoint`, the platform now
also exposes request-local helpers via `kdcube_ai_app.apps.chat.sdk.runtime.comm_ctx`:
- `get_current_request_context()`
- `get_current_comm()`
- `data_bus_publish(...)`
- `data_bus_publish_and_wait(...)`
- `get_current_bundle_call_context()`
- `update_current_bundle_call_context(...)`
- `bind_current_bundle_call_context_patch(...)`

Those helpers are bound by the platform for queued `run(...)` execution and for
REST/widget invocation paths. Use them instead of storing request execution
context on the shared singleton object.

## Background job invocation

Background jobs use a different inbound path from chat and REST, but they still
run inside proc with a rebuilt bundle runtime context.

Flow:

1. A producer such as `@cron(...)`, a widget/API "run now" operation, or an
   internal service detects ready work.
2. The producer creates any bundle-owned domain record first, for example a
   queued execution record.
3. The producer enqueues a job to the Redis background job stream.
4. The processor claims the stream item, applies the normal task lock, and builds
   a `ExternalEventPayload` with operation `__kdcube_on_job__`.
5. Proc loads/rebinds the bundle and calls the discovered async `@on_job` method.
6. The stream item is acknowledged only after the handler returns.

Lifecycle implications:

- `@on_job` is not called by HTTP routing and has no public URL
- `@on_job` must be async
- define at most one `@on_job` handler per bundle
- the job envelope is the handoff contract; bundle-owned fields live in
  `work_kind`, `metadata`, and `payload`
- `bundle_call_context` is the reserved JSON context that proc snapshots and
  restores into nested runtimes; use it for task/execution metadata tools must
  inherit without model-supplied arguments
- background job processing seeds `bundle_call_context` from the job envelope:
  `kind`, `job_id`, `work_kind`, `source`, `metadata`, and `payload`
- if a producer needs a later `@on_job` handler to inherit request-scoped model
  routing, selected agent strength, or other call metadata, put those fields in
  the job metadata/payload and have the handler re-apply them through
  `update_current_bundle_call_context(...)` or
  `bind_current_bundle_call_context_patch(...)`
- the handler should assume retry is possible until the stream message is acked
- cron should decide what is due; `@on_job` should execute the ready job
- long-running per-user work should be queued as jobs instead of executed inside
  the scheduler tick
- reusable SDK mixins should expose `handle_job(...)`; the final bundle
  entrypoint keeps one decorated `@on_job` and calls
  `await super().handle_job(**kwargs)` before local job dispatch

See:

- [background-jobs-README.md](../../service/streams/background-jobs-README.md)

## What changes apply to new requests

Four classes of changes matter during bundle development:

1. **Runtime/admin prop overrides**
   - stored in Redis
   - picked up by `refresh_bundle_props(...)` at invocation start
   - affect new requests immediately
   - fire `on_props_changed(...)` when the effective props actually changed

2. **Descriptor-backed bundle config**
   - comes from the authoritative descriptor store:
     - file-backed `bundles.yaml` in local deployments
     - per-app descriptor records in AWS Secrets Manager in the current cloud
       deployment
   - Bundle Admin **Save** persists that authority, updates the active Redis
     registry, publishes `bundles.update`, and causes proc workers to evict the
     changed app's code and static-entrypoint state
   - an authority edited outside Bundle Admin affects proc workers after
     **Reload app**, `reset-env`, or `kdcube bundle reload`

3. **Bundle code changes**
   - require proc cache eviction before the next request should load the updated module
   - changing a Git `ref` in Bundle Admin and pressing **Save** is already a
     descriptor mutation and cache-invalidation operation; pressing
     **Reload app** immediately afterward is redundant
   - for local development, the intended path is:
     - `kdcube bundle reload <bundle_id> --workdir <runtime-workdir>`
   - reload evicts the target bundle from bundle-loader caches, drops matching
     dynamic bundle modules, invalidates static widget entrypoint load state,
     and broadcasts the changed bundle id to other proc workers
   - prefer immutable release tags or commit refs; an unchanged mutable ref is
     less deterministic than saving a new immutable ref

4. **`@venv` requirements changes**
   - if only `requirements.txt` changed, the next call to the decorated function will rebuild the cached venv automatically
   - if Python source code changed, proc still needs the normal bundle reload so the updated module is imported before the next request
   - if both code and requirements changed, do the normal reload; the venv rebuild will then happen lazily on the next decorated call

Practical rule:

- current in-flight requests continue with the code/config they already loaded
- new requests pick up:
  - Redis prop edits immediately
  - a Bundle Admin **Save** after its registry update and worker invalidation
  - externally edited descriptor/code changes after descriptor replay and proc
    cache eviction
  - `requirements.txt` changes for `@venv` callables when that callable is next invoked

### Save, reload, and UI build are different operations

Changing an app's `repo`, `ref`, `subdir`, `path`, or module in Bundle Admin and
pressing **Save** activates that registry change. Save publishes the new desired
state and returns without synchronously resolving source, running lifecycle
hooks, or invoking npm/Vite. The proc-owned lifecycle task prepares the changed
app independently.

| Action | Registry and runtime effect | UI effect |
|---|---|---|
| Refresh/list/read props | Read-only | No build and no lifecycle transition |
| Save app | Persist authority, update the full active registry, evict only changed app state, publish `bundles.update`, and schedule that app generation | The owned app preparation task builds/publishes UI when configured; Save does not wait |
| Reload app / reload from authority | Re-read authority, evict the selected app (a version that goes on answering is evicted after the switch), and force its preparation task | UI reconciliation belongs to the replacement task; Reload does not wait |
| Set or reset props | Persist effective inputs, invalidate that app generation, and schedule preparation | UI and policy manifests reconcile from the new props generation |
| Open or reload main-view/widget HTML | Check app readiness and serve prepared output | Never builds, imports for repair, or scans source signatures |
| Proc startup | Publish every desired app generation and start bounded owned tasks | Each task prepares configured UI before marking that app ready |

After changing a Git ref and pressing **Save**, do not immediately press
**Reload app**. Save already supersedes the old generation. Use Reload when the
authority changed outside Bundle Admin or when an explicit retry/invalidation
is needed.

```text
Bundle Admin: edit ref -> Save
                |
                v
      authoritative descriptor updated
                |
                v
       active Redis registry updated
                |
                v
       bundles.update broadcast
                |
                v
  proc workers evict only changed app state
                |
                +---------------------- Save returns
                |
       owned app preparation task
                |
                v
      resolve source + on_bundle_load
                |
      on_app_deploy resource barrier
                |
                v
      publish artifact/signature
                |
                v
       mark generation ready
```

If a UI build fails or times out, it publishes neither a completed artifact
signature nor a ready app generation. The shared lock is released and the
supervisor retries that application with bounded backoff. Browser requests
continue to read readiness and never become retry owners. See
[UI Components Lifecycle](ui-components-lifecycle-README.md) for cancellation,
process cleanup, cross-worker locking, and hard-crash recovery.

### Supervised application preparation

Proc prepares every configured app. The legacy `bundles_preload_on_start`
setting is still parsed for descriptor compatibility but no longer selects
whether preparation runs. Per-app lifecycle policy and process-level scheduling
are configured separately:

```yaml
platform:
  services:
    proc:
      bundles:
        application_preparation_concurrency: 4
        application_preparation_retry_initial_seconds: 2
        application_preparation_retry_max_seconds: 60
```

Each proc process runs local `on_bundle_load`. Shared app resources use
generation signatures and storage locks to coalesce publication across
workers. A worker crash stops its lock heartbeat; lock expiry allows another
worker to retry. Shared completion never replaces local process initialization.

Proc `GET /health` reports required-only aggregate readiness and bounded
per-app state. Full generations, attempts, retry timing, and errors are exposed
only through authenticated admin diagnostics. The complete contract belongs to
[Application Startup, Health, And Readiness](../../arch/proc/application-startup-health-and-readiness-README.md).

For the CLI reload sequence, Bundle Admin endpoint, worker broadcast, and
diagnostic signals, see:

- [../../service/cicd/cli-README.md#bundle-reload-flow](../../service/cicd/cli-README.md#bundle-reload-flow)

## `on_props_changed(...)` contract

`BaseEntrypoint` now exposes:

```python
async def on_props_changed(
    *,
    previous_props: Dict[str, Any],
    current_props: Dict[str, Any],
    reason: str = "refresh_bundle_props",
    tenant: Optional[str] = None,
    project: Optional[str] = None,
    updated_by: Optional[str] = None,
    source: Optional[str] = None,
) -> None:
    ...
```

When it runs:

- after `refresh_bundle_props(...)` if effective props changed for the current invocation
- after live `bundles.props.update` for already-loaded singleton bundle instances in the current worker

When it does **not** run:

- if effective props did not change
- for a bundle instance that is not loaded in the current worker yet

Practical use cases:

- clear Python-side caches derived from props
- mark long-lived helpers dirty
- reconcile side effects that must track bundle props
- split startup config vs live config for internal sidecars

Do not use it for:

- request-local validation
- main business execution
- slow first-time initialization that belongs in `on_bundle_load(...)`

For sidecar-backed bundles, the common pattern is:

- `on_props_changed(...)` updates Python-side wrapper state
- the next sidecar call decides whether startup fingerprint changed
- restart or live reconfigure then happens lazily at the bridge boundary

## `@venv(...)` in the lifecycle

`@venv(...)` allows selected bundle callables to run in a cached per-bundle subprocess venv while the rest of the bundle remains in the shared proc interpreter.

Current runtime behavior:
- the decorated callable is the boundary
- proc serializes the call arguments and return value across the subprocess boundary
- the runtime resolves the bundle id and bundle root
- the runtime creates or reuses a cached venv under bundle-managed local storage at `_bundle_venvs/<bundle-id>`
- the venv is created from the selected base Python (`python=` override when set, otherwise the current runtime base interpreter)
- the venv reuses platform/runtime packages by writing a runtime overlay `.pth`
- bundle-specific requirements are then installed on top of that runtime layer from the bundle's `requirements.txt`
- the callable is executed in a subprocess using that venv's Python
- the result is deserialized back into proc

Current cache rule:
- one cached venv per bundle id
- rebuild only when the referenced `requirements.txt` content hash changes

Practical implications:
- use `@venv(...)` for dependency-heavy leaf jobs
- keep communicator use, DB/Redis pooled access, and request-bound runtime objects in proc
- pass serializable data into the decorated callable and return serializable data out
- bundle-local dataclasses and similar bundle-defined types are acceptable only when they live in normal importable bundle modules
- do not treat `@venv(...)` as a generic transport for framework request objects, DB pools, Redis clients, or live SDK runtime handles
- do not assume proc-bound runtime helpers exist in the child; `self.comm`, `self.comm_context`, `get_current_comm()`, `get_current_request_context()`, `TOOL_SUBSYSTEM`, `COMMUNICATOR`, `KV_CACHE`, and `CTX_CLIENT` are proc-side surfaces, not venv-child surfaces

See:
- [Bundle Dev](bundle-developer-guide-README.md)
- [Bundle Interfaces](bundle-interfaces-README.md)
- [Bundle Venv](bundle-venv-README.md)

## Storage and isolation surfaces

| Surface | Access | Isolation | Use it for |
|---|---|---|---|
| `bundle_props` | read | tenant + project + bundle | effective non-secret configuration |
| `await get_secret(...)` | read | secret key namespace | API keys, tokens, credentials |
| `await get_secret("u:...")`, `await set_user_secret(...)`, `await delete_user_secret(...)` | read/write | tenant + project + bundle + user | per-user tokens and credentials |
| Redis KV cache | read/write | whatever keys you choose | lightweight distributed state, flags, small caches |
| `BundleArtifactStorage` | read/write | tenant + project + bundle | persistent bundle artifact data through the runtime-configured backend |
| `self.bundle_storage_root()` | read/write by bundle code | tenant + project + bundle | large local/EFS caches, cloned repos, indexes, read-only assets |
| Current turn `OUT_DIR` / `workdir` | read/write during execution | current invocation | transient turn files, generated artifacts, isolated exec inputs/outputs |

## Storage diagram

```text
Bundle developer surfaces

  Config / identity
    bundle_props
    await get_secret(...)
    await get_secret("u:...")
    comm_context.actor.{tenant_id, project_id, user_id, ...}

  Distributed state
    Redis KV cache
    BundleArtifactStorage

  Local shared state
    self.bundle_storage_root()
      indexes/
      repos/
      caches/
      assets/

  Per-invocation execution state
    OUT_DIR / WORKDIR
```

## User, tenant, and request context

Bundle code can access request identity through the request context:
- tenant
- project
- user / actor metadata
- conversation and turn ids

This context is request-bound. Do not cache it as durable bundle state.

## Custom bundle UI

A bundle can ship a custom frontend (for example, a Vite/React SPA) that is
prepared by the proc-owned application lifecycle and served to the browser as
a standalone panel after that application is ready.

### How it works

1. Configure `ui.main_view` in `bundle_props` (code defaults or `bundles.yaml`):

```python
@property
def configuration(self):
    return {
        "ui": {
            "main_view": {
                "src_folder": "ui/main",          # relative to bundle root
                "build_command": "npm install && OUTDIR=<VI_BUILD_DEST_ABSOLUTE_PATH> npm run build",
            }
        }
    }
```

2. Supervised preparation invokes the base `on_bundle_load(...)` and the shared
   app-resource barrier. Their UI ensure is signature-protected and:
   - resolves `src_folder` relative to the bundle root
   - runs `build_command` (with `<VI_BUILD_DEST_ABSOLUTE_PATH>` substituted)
   - stores the build output under `<bundle_storage_root>/.ui.pages/`, in a folder named after the source's content
   - writes a signature beside it, so the build is skipped on subsequent loads if nothing changed

If an entrypoint subclasses `BaseEntrypoint` or a derived memory/economics
entrypoint and overrides `on_bundle_load(...)`, it must keep the base lifecycle:

```python
async def on_bundle_load(self, **kwargs):
    if kwargs.get("comm_context") is not None:
        self.comm_context = kwargs["comm_context"]
    if kwargs.get("pg_pool") is not None:
        self.pg_pool = kwargs["pg_pool"]
    if kwargs.get("redis") is not None:
        self.redis = kwargs["redis"]

    await super().on_bundle_load(**kwargs)
    await self._prepare_bundle_specific_state()
```

The base hook refreshes bundle props and, with `legacy` static widget delivery,
calls `_ensure_ui_build()`. With `shadow` or `deployed` the shared app-resource
barrier builds the UI and the hook does not, because every request to the app
on a process waits for the hook to finish. Skipping it
breaks the base application lifecycle and prevents the desired generation from
becoming ready when configured UI cannot be prepared.

3. The built SPA is served by the processor's static endpoint:

```
GET /api/integrations/static/{tenant}/{project}/{bundle_id}/{path}
```

The endpoint checks application readiness and serves files from the
folder the main view was built into. Missing client-side routes may fall back to
`index.html`; the request does not inspect source or run build commands.

### Notes

- UI load state is process-local per tenant/project, while build artifacts,
  signatures, and cross-worker locks live in shared bundle storage. Multiple
  workers may reach the lifecycle, but only one publishes a given stale or
  missing build.
- Saving a changed bundle ref invalidates app/static load state but does not
  block the Save request on UI compilation. The replacement app task builds if
  needed and publishes readiness afterward.
- A failed build leaves no valid signature or ready app generation. The
  supervisor retries it; an HTML request remains side-effect-free.
- `node_modules/` and related generated folders are excluded from the build signature so that
  dependency installation during the build does not rotate the build cache unnecessarily.
- The built UI typically communicates back to the backend through the bundle operations
  endpoint (`POST /api/integrations/bundles/{tenant}/{project}/{bundle_id}/operations/{operation}`)
  and receives runtime config (base URL, auth tokens, tenant/project) through the
  runtime UI config bridge.
- Legacy callers may still use
  `POST /api/integrations/bundles/{tenant}/{project}/operations/{operation}`.
  When `bundle_id` is omitted there, proc resolves the current default bundle id.
- That UI is a normal platform client. If it needs bundle-originated progress or
  step events to target one exact connected peer, it must follow the client
  communication contract and propagate the connected peer id on REST requests.
- Reference implementation:
  - `src/kdcube-ai-app/kdcube_ai_app/apps/chat/sdk/examples/bundles/workspace@2026-03-31-13-36/entrypoint.py`
  - `src/kdcube-ai-app/kdcube_ai_app/apps/chat/sdk/examples/bundles/workspace@2026-03-31-13-36/ui/main/src/App.tsx`
  That example shows a lightweight chat main view with bundle-scoped conversation browsing on top of the runtime UI config handshake plus chat REST/SSE endpoints.
- See:
  [ui-components-lifecycle-README.md](ui-components-lifecycle-README.md),
  [client-transport-protocols-README.md](../../service/comm/client-transport-protocols-README.md)
  and [docs/sdk/bundle/bundle-runtime-README.md](bundle-runtime-README.md)

## React integration

If a bundle uses the React agent:
- teach the agent bundle-specific behavior with skills
- expose bundle tools via `surfaces.as_consumer.agents.<agent>.tools`
- expose document/source access through explicit tools, namespace services,
  MCP/search surfaces, or registered rehosters

See:
- [Harness Workspace Lifecycle And Distribution](../../runtime/harness/workspace/workspace-lifecycle-and-distribution-README.md)

## Practical rules

- Use `on_bundle_load(...)` for process-local preparation that must complete
  before this proc process admits the application.
- Use `on_app_deploy(...)` for shared generation-fenced resources.
- Keep both hooks async, idempotent, and retry-safe.
- Persist durable state in storage, not on `self`.
- Use shared local bundle storage for large local reusable assets.
- Use the bundle storage backend or Redis for distributed state that must survive host changes.
- Treat `OUT_DIR` and `workdir` as per-invocation execution state, not bundle state.
