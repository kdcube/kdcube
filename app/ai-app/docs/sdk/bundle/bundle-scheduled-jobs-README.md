---
id: repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/bundle-scheduled-jobs-README.md
title: "Bundle Scheduled Jobs"
summary: "Guide to bundle cron jobs: decorator contract, expression resolution, enable or disable gates, span semantics, timezone handling, locks, background job handoff, and local debugging."
tags: ["sdk", "bundle", "cron", "scheduled-jobs", "scheduler", "proc", "background-jobs"]
keywords: ["bundle cron jobs", "cron expression resolution", "enabled config gate", "span semantics", "timezone handling", "scheduler locks", "local cron debugging", "scheduled background work", "on_job background job handoff"]
see_also:
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/bundle-platform-integration-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/configuration/bundle-runtime-configuration-and-secrets-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/bundle-index-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/bundle-event-recording-and-sinks-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/service/streams/background-jobs-README.md
---
# Bundle Scheduled Jobs

Bundle methods decorated with `@cron` are automatically discovered by proc and
scheduled as recurring background jobs. No manual wiring or ad hoc loops needed.

Important split:

- `@cron(...)` decides when scheduled work is due
- `@on_job` handles ready work that has been enqueued to the background job stream
- long-running or per-user work should usually be enqueued and handled by
  `@on_job`, not executed inside the scheduler tick

---

## Quick start

```python
from kdcube_ai_app.infra.plugin.bundle_loader import cron

class MyBundle(BaseEntrypoint):

    @cron(
        alias="rebuild-indexes",
        cron_expression="0 * * * *",
        span="system",
    )
    async def rebuild_indexes(self) -> None:
        ...
```

Proc picks this up on the next registry reconcile and runs `rebuild_indexes`
once per hour across the whole system.

---

## Decorator reference

```python
@cron(
    alias: str | None = None,
    cron_expression: str | None = None,
    expr_config: str | None = None,
    timezone: str | None = None,
    tz_config: str | None = None,
    span: str = "system",
)
```

| Argument | Type | Description |
|---|---|---|
| `alias` | `str \| None` | Stable job identifier. Used in Redis lock keys and logs. Defaults to method name. Must not contain `.`. |
| `cron_expression` | `str \| None` | Inline cron expression, e.g. `"*/15 * * * *"`. |
| `expr_config` | `str \| None` | Dot-path into bundle props/config, e.g. `"routines.reindex.cron"`. Wins over `cron_expression`. |
| `timezone` | `str \| None` | IANA timezone for cron interpretation, e.g. `"Europe/Berlin"`. Defaults to UTC. |
| `tz_config` | `str \| None` | Dot-path into bundle props/config for the timezone override. Wins over `timezone`. |
| `span` | `str` | Exclusivity: `"process"`, `"instance"`, `"system"`. Default: `"system"`. |

Feature gating uses the canonical bundle-props path `enabled.cron.<alias>`
(see "Feature gating" below).

---

## Feature gating

Each cron job has a canonical switch in bundle props:

```yaml
enabled:
  cron:
    <alias>: true|false
```

Resolution rules:

- absent key → enabled
- falsy value (`False`, `0`, or `"false" | "disable" | "disabled" | "off" | "0"`) → job not scheduled
- bundle-level `enabled.bundle = false` overrides every per-job switch

The bundle-level kill-switch is enforced in `bundle_scheduler.py`
(`reconcile`) before the per-job loop. Use it to disable the entire bundle —
including all its cron jobs — without touching each job individually.

An application's jobs also wait for its preparation: until the application
reports ready, `reconcile` logs "Application is not ready; scheduled jobs
remain inactive" and starts none of them. The built-in admin bundle
(`kdcube.admin`) is never prepared, so this wait does not apply to it.

---

## Cron source rules

1. If `expr_config` is set — resolve the dot-path against bundle props/config.
   - Missing / blank / `"disable"`, `"disabled"`, `"off"`, `"false"` or `"0"` (any case) → job **not** scheduled, and no error in the log.
   - Do **not** fall back to `cron_expression`.
2. Else if `cron_expression` is set — use it.
3. Else — inert; nothing is scheduled.

When both are set, `expr_config` wins at runtime. `cron_expression` still
appears in the bundle descriptor as the declared default/fallback.

---

## Span semantics

`span` defines the exclusivity scope of execution, not the cron source.

### `process`

- Runs independently in every proc worker process.
- No Redis lock.
- If 4 proc processes are running, the job may execute 4 times per tick.
- Overlap within one process is prevented by an in-process flag.

### `instance`

- Coordinates one active lease holder per host (`INSTANCE_ID`) while the
  Redis lease remains valid.
- Multiple proc processes on the same instance compete; only the one that
  claims the tick runs it.

Redis keys:
```
bundle:cron:tick:{tenant}:{project}:{bundle_id}:{job_alias}:{instance_id}:{fire_at}
bundle:cron:lock:{tenant}:{project}:{bundle_id}:{job_alias}:{instance_id}
```

### `system`

- Coordinates one active lease holder across the deployed system for that
  tenant/project/bundle/job while the Redis lease remains valid.
- All instances and all processes compete; only one runs each tick.

Redis keys:
```
bundle:cron:tick:{tenant}:{project}:{bundle_id}:{job_alias}:{fire_at}
bundle:cron:lock:{tenant}:{project}:{bundle_id}:{job_alias}
```

### One run per tick

Every process that schedules a job wakes for the same fire time. Two keys
decide which of them runs it, in this order:

1. **The tick claim** (`bundle:cron:tick:…:{fire_at}`, the fire time in UTC):
   `SET NX` with a 1-hour TTL, never deleted. The first process to claim the
   tick goes on; a later one skips it, even when the run has already finished.
2. **The job lock** (`bundle:cron:lock:…`): `SET NX`, renewed while the job
   runs and released when it ends. It keeps a run that outlasts its tick from
   overlapping the next tick's run (see Overlap guard).

Without the claim, a job that finished faster than the gap between two
processes' wake-ups ran once per process: the job lock was already released
when the second process reached the tick.

The claim makes a tick run **at most once**, not exactly once:
- a process that claims a tick and dies before or during the run leaves that
  tick unrun;
- a failed run is not retried in the same tick;
- if Redis loses the claim (a restart without persistence, eviction or a
  failover), a late peer can run the tick again;
- the claim lives one hour: a peer whose tick for the same fire time arrives
  later than that (a process stalled for over an hour) runs it again.

### Redis unavailability

For `instance` and `system`:

- If Redis is unavailable, the tick is **skipped**.
- A warning is logged.
- The scheduler task stays alive and will try again on the next tick.
- Jobs are **not** silently degraded to `process` behavior.

### Span default

Omitting `span` or passing an empty string defaults to `"system"`.
An unrecognised value raises `ValueError` at decoration time (not at runtime).

---

## Method shape

Instance methods on the bundle entrypoint class. No required arguments
besides `self`.

Async preferred:

```python
@cron(cron_expression="*/5 * * * *", span="process")
async def check_queue(self) -> None:
    ...
```

Sync also supported — run via `asyncio.to_thread`:

```python
@cron(cron_expression="0 0 * * *", span="system")
def nightly_report(self) -> None:
    ...
```

---

## Runtime access

Scheduled jobs run headlessly — no user session or SSE stream. The bundle
instance is constructed through the standard loader path, so these are all
available inside a cron method:

| Surface | Notes |
|---|---|
| `self.bundle_props` | Full props loaded from Redis, refreshed before the method runs |
| `self.bundle_prop("some.path")` | Typed prop accessor |
| `self.redis` | Dedicated Redis client (separate pool, does not contend with the processor's shared pool) |
| `self.pg_pool` | Postgres pool — same singleton used by the rest of the process |
| Secrets | Same resolution path as normal bundle execution |
| `self.config` | Real `Config` object; `self.config.ai_bundle_spec.id` is set correctly |
| `self.comm_context` | Invocation-scoped identity-free request projection, tenant/project and source bundle; empty session ID |
| `call_bundle_operation(...)` | Standard local peer operation bridge, scoped to this job's tenant/project |

What is **not** available:

- `self.comm` / communicator — there is no user session or SSE stream target

### Peer operations from a job

A job can perform service-to-service recovery through the same local operation
bridge used by request handlers. The scheduler binds `AuthContext.for_bundle_job`
and a typed identity-free request context for the invocation. The job retains
its `job` principal, `service` AuthContext and bundle scope. The peer transport
receives the job's tenant/project and the existing `anonymous` user projection
with an empty session ID. This projection is the bridge's headless transport
shape, not a browser identity or an authority grant. Peer operation admission
and secret resolution follow the standard bridge path; public recovery endpoints
authenticate their recorded transaction proof themselves.

```python
from kdcube_ai_app.apps.chat.sdk.infra.bundle_operations import call_bundle_operation

@cron(cron_expression="*/5 * * * *", span="system")
async def recover(self) -> None:
    recorded_intent = await self.load_recovery_intent()
    await call_bundle_operation(
        bundle_id="peer@1-0", operation="finish", data=recorded_intent,
    )
```

The request carries no interactive user, session, roles, permissions or identity
authority. Pass the original recorded transaction intent in `data`; this binding
does not create grants or renew approval. Missing job scope and tenant/project
overrides are refused before peer dispatch.

Bindings restore the enclosing context on return, exception and cancellation.
Nested and concurrent jobs have separate callers. A copied caller requires its
matching active job request, and expires when that invocation exits, including
copies inherited by child tasks. Await job work within the invocation.

For comm event recording, configure and send from the `@on_job` handler that
executes the due work, or write cron-owned operational facts directly to durable
bundle storage. See
[Bundle Event Recording And Sinks](bundle-event-recording-and-sinks-README.md).

---

## `expr_config` resolution chain

When `expr_config` is set, the effective cron expression is resolved in this
order:

1. **Redis bundle props** — live values written by the bundle config update API.
2. **bundles.yaml** — via `read_plain("b:<path>")` using
   `BUNDLES_YAML_DESCRIPTOR_PATH` (local debug / static config).
3. **assembly.yaml** — via `read_plain("<path>")` using
   `ASSEMBLY_YAML_DESCRIPTOR_PATH` (local debug / static config).

Redis always wins when a value is present. The YAML fallbacks are primarily
for local development when Redis holds no props.

---

## Live updates (props change handling)

When bundle props change (via `bundles.update` or any config update), proc
reconciles all scheduled jobs for affected bundles automatically — no restart
required:

- Cron expression changes → old task cancelled, new one started.
- Value becomes `"disable"` → task cancelled.
- Previously disabled job gets a valid value → task started.

The same reconcile path runs on startup and after every bundle registry update.

---

## Overlap guard

If a job is still running when the next tick arrives, the new tick is skipped.

- `span="process"` — in-process `_running` flag per job.
- `span="instance"` / `"system"` — the held Redis lock prevents overlap
  naturally. Lock TTL is 1 hour; renewed every 60 seconds while the job runs.

The Redis lock is a renewable lease, not an exactly-once guarantee. If an
owner stalls past expiry, a replacement can acquire the lease while the old
code is still capable of acting. Jobs that mutate durable state or call an
external provider must therefore be idempotent or use a transaction,
conditional write, provider idempotency key, or another resource-enforced
guard appropriate to the side effect.

The skip is logged at `INFO` level.

Each run that executes logs one line when it ends: `[scheduler] Job completed` at `INFO` with `bundle`,
`alias`, `method` and `elapsed_ms`, or `[scheduler] Job raised` at `ERROR`, with the same fields and the
traceback, when the method raises.
Read tick durations from those lines at the default log level.

---

## Error handling

Exceptions raised by a scheduled job are caught, logged with full traceback,
and the scheduler loop continues with future ticks.
A single failing job does not affect other jobs or proc.

If a scheduled job runs a React turn or calls bundle catalog tools, file
artifacts follow the same tool contract as chat turns: return
`ret.artifact_type: "files"` with `ret.files[]`, or use
`bundle_tool_context.host_files(...)` from trusted tool code. Delivery still
depends on the job having a conversation/transport target in its runtime
context. `host_files(...)` also depends on the runtime-prepared tool context:
tenant, project, user id, conversation id, turn id, conversation storage, and a
hosting-capable `ToolSubsystem`.

---

## Multiple cron methods on one bundle

Each method gets its own asyncio task and its own Redis lock key (by `alias`).

```python
@cron(alias="heartbeat", cron_expression="* * * * *", span="system")
async def heartbeat(self) -> None:
    ...

@cron(alias="nightly-cleanup", cron_expression="0 2 * * *", span="system")
async def nightly_cleanup(self) -> None:
    ...
```

---

## Bundle descriptor

Every bundle descriptor returned by the integrations endpoint includes the
declared scheduled jobs. Both `cron_expression` and `expr_config` are shown as
declared on the decorator — not the runtime-resolved effective value.
If `expr_config` is set and resolves to a different expression at runtime, the
descriptor still shows the original `cron_expression` default.

```json
{
  "scheduled_jobs": [
    {
      "method_name": "rebuild_indexes",
      "alias": "rebuild-indexes",
      "cron_expression": "0 * * * *",
      "expr_config": "routines.reindex.cron",
      "span": "system"
    }
  ]
}
```

---

## Implementation files

| File | Purpose |
|---|---|
| `infra/plugin/bundle_loader.py` | `@cron` decorator, `CronJobSpec`, `BundleInterfaceManifest.scheduled_jobs`, manifest discovery |
| `apps/chat/sdk/runtime/bundle_scheduler.py` | `BundleSchedulerManager`, `resolve_effective_cron`, per-job loops, Redis locking |
| `apps/chat/processor.py` | Creates the manager; calls `reconcile` on startup and after every registry/props change |
| `apps/chat/proc/rest/integrations/integrations.py` | Exposes `scheduled_jobs` in the bundle descriptor |
| `apps/chat/sdk/runtime/tests/bundle_scheduler/` | Unit tests: loader discovery, cron resolution, scheduler lifecycle, descriptor |

---

## Reference example

`apps/chat/sdk/examples/bundles/echo.ui@2026-03-30/entrypoint.py`:

```python
@cron(
    alias="echo-heartbeat",
    cron_expression="* * * * *",
    expr_config="routines.heartbeat.cron",
    span="system",
)
async def scheduled_heartbeat(self) -> None:
    """
    Fires every minute by default.
    Override or disable via bundle props:
      routines.heartbeat.cron: "*/5 * * * *"   # change interval
      routines.heartbeat.cron: "disable"        # disable the job
    """
    ...
```

Because `expr_config` is set, the inline `cron_expression` is only used when
no Redis props or YAML config override is present.

---

## Cron to `@on_job` handoff

Use this pattern when one scheduler tick can discover many due user tasks, or
when the work should be claimed fairly across processors.

```python
from kdcube_ai_app.infra.jobs.stream import RedisBackgroundJobStream
from kdcube_ai_app.infra.plugin.bundle_loader import cron, on_job

class MyBundle(BaseEntrypoint):
    @cron(alias="due-scan", cron_expression="*/5 * * * *", span="system")
    async def due_scan(self):
        stream = RedisBackgroundJobStream(self.redis, tenant=self.settings.TENANT, project=self.settings.PROJECT)
        for item in await self.tasks.find_due_items():
            execution = await self.tasks.create_queued_execution(item)
            await stream.enqueue(
                work_kind="task.execution.due",
                bundle_id=self.config.ai_bundle_spec.id,
                user_id=item["user_id"],
                user_type="registered",
                queue="registered",
                job_id=f"job_{execution['id']}",
                dedupe_key=f"{item['user_id']}:{item['task_id']}:{item['due_slot']}",
                metadata={"conversation_id": execution["conversation_id"]},
                payload={"task_id": item["task_id"], "execution_id": execution["id"]},
            )

    @on_job
    async def on_job(self, job: dict, **kwargs):
        handled = await super().handle_job(job=job, **kwargs)
        if handled.get("handled"):
            return handled

        if job.get("work_kind") == "task.execution.due":
            return await self.tasks.run_execution(job["payload"]["execution_id"])
        return {"ok": False, "handled": False, "error": {"code": "unsupported_job"}}
```

The queued execution or equivalent bundle-owned record should be created before
enqueue. The stream is the transport; the bundle-owned record is the durable
source of truth.

If the bundle derives from reusable SDK mixins, keep exactly one decorated
`@on_job` method on the final bundle entrypoint. Call
`await super().handle_job(**kwargs)` first so mixins can consume their own
`work_kind` values, then dispatch bundle-specific jobs only when the superclass
returns `handled=false`.
