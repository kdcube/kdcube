---
id: repo:kdcube-ai-app/app/ai-app/docs/service/synch-mechanisms/critical-section-README.md
title: "Synchronization Mechanisms"
summary: "Explains KDCube synchronization patterns: Postgres advisory locks for database bootstrap, Redis locks for cluster coordination, observed file locks for shared filesystem mutation, and once-per-signature build helpers."
tags: ["service", "synchronization", "critical-section", "locks", "postgres", "redis", "fs", "efs", "docker-compose", "runtime", "git-bundles"]
keywords: ["synchronization mechanisms", "critical section", "postgres advisory lock", "observed file lock", "redis lock", "fcntl", "EFS lock", "docker compose lock", "bundle bootstrap", "bundle schema migration", "bundle git lock", "lock metadata", "managed bundles", "knowledge build"]
see_also:
  - repo:kdcube-ai-app/app/ai-app/docs/configuration/assembly-descriptor-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/configuration/bundles-descriptor-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/bundle-lifecycle-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/service/cicd/ngrok-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/service/synch-mechanisms/file-lock-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/solutions/index/hybrid-index-README.md
---
# Synchronization Mechanisms

KDCube uses synchronization mechanisms when several workers or replicas may try
to perform the same mutation, but only one owner should do it at a time.

A critical section is one pattern within this broader synchronization family.

Use the lock substrate that matches the resource being protected:

| Resource | Recommended guard | Why |
| --- | --- | --- |
| Postgres schema bootstrap or migrations | Postgres advisory transaction lock | The database is the resource and all replicas share it. |
| Cluster-wide scheduled/runtime work | Redis `SET NX EX` or observed Redis lock | Fast distributed coordination with TTL-based recovery. |
| Shared filesystem mutation | Observed file lock | Coordinates processes/containers that share the mounted path. |
| UI/main/widget build outputs | `bundle_once.py` once-per-signature helper | Adds lock, source signature, readiness check, and atomic publish. |

Do not use a filesystem lock to protect a database migration unless every
database writer is guaranteed to share that filesystem and the same helper.
For Postgres-owned state, take the lock inside Postgres.

## Database Bootstrap Critical Section

Bundle `on_bundle_load(...)` may need to ensure its Postgres tables exist.
In a cluster, several proc replicas can load the same bundle at the same time,
so schema bootstrap must be guarded.

Recommended pattern:

```text
bundle on_bundle_load
  |
  | open Postgres connection
  | begin transaction
  v
pg_advisory_xact_lock(hash(tenant, project, bundle_id, "schema"))
  |
  | check schema version table
  | run CREATE TABLE IF NOT EXISTS / migrations
  | update schema version
  v
commit transaction
  |
  v
all other replicas observe initialized schema
```

Rules:

- use a stable lock key derived from tenant, project, bundle id, and migration
  namespace;
- hold the advisory lock only around schema/version checks and DDL;
- keep the section short and bounded;
- make migrations idempotent;
- record a schema version so later loads can skip work quickly;
- do not run long backfills inside the schema critical section; enqueue a job or
  use a separate resumable worker.

Example sketch:

```python
async def ensure_bundle_schema(pg_pool, *, tenant: str, project: str, bundle_id: str) -> None:
    lock_name = f"{tenant}:{project}:{bundle_id}:schema:v1"
    async with pg_pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                lock_name,
            )
            await conn.execute("CREATE SCHEMA IF NOT EXISTS kdcube_stats")
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS kdcube_stats.schema_version (
                    namespace text primary key,
                    version integer not null,
                    updated_at timestamptz not null default now()
                )
                """
            )
            # Check version and apply idempotent migrations here.
```

Prefer transaction-scoped advisory locks for schema bootstrap. They release
automatically on commit, rollback, or connection failure.

## Observed File Locks

KDCube uses observed file locks when several workers may need to prepare the
same filesystem resource, but only one worker should perform the mutation.

The current implementation lives in:

```text
kdcube_ai_app/storage/observed_file_locks.py
```

Current runtime users of this guarded-build family are:

```text
kdcube_ai_app/infra/plugin/git_bundle.py
  raw observed file lock for git checkout/fetch materialization

kdcube_ai_app/infra/plugin/bundle_store.py
  raw observed file lock for shared example-bundle materialization

applications/src/knowledge@1-0/entrypoint.py
  raw observed file lock for materializing packaged maintained knowledge into
  bundle storage and building the runtime SQLite index

kdcube_ai_app/apps/chat/sdk/solutions/canvas/search/pin_search.py
  raw observed file lock serializing per-user pin-index updates: a canvas write/
  patch/delete embeds the changed cards and rebuilds the vector index under the
  lock, so concurrent canvas updates can't corrupt the index

kdcube_ai_app/infra/plugin/bundle_once.py
kdcube_ai_app/apps/chat/sdk/solutions/chatbot/entrypoint.py
  higher-level once-per-signature helper for main UI and widget builds
```

UI component builds use the same operational rule, but not the raw helper
directly: one builder owns the output, waiters observe progress, and the
signature is written only after the expected files are ready.

## Problem

KDCube is a concurrent runtime:

- the processor can run multiple uvicorn worker processes even when there is
  only one logical deployment instance, including local `kdcube start`;
- in ECS, there can also be several processor replicas sharing the same
  EFS-backed managed bundle storage;
- multiple requests may hit the same bundle-owned shared resource that must be
  prepared first, such as a git checkout, generated index, knowledge registry,
  or built UI asset;
- non-singleton bundles can construct fresh entrypoint instances per request.

For resources stored on shared filesystem paths, we need one writer and many
waiters. The waiters must also be able to tell what they are waiting for.

## Lock Shape

The observed file lock has two layers:

```text
same Python worker process
        |
        | threading lock keyed by lock_path
        v
same host / docker-compose shared volume / EFS-shared workers
        |
        | fcntl.flock(lock_file, LOCK_EX)
        v
shared resource mutation
```

The process lock prevents concurrent coroutines/threads in the same worker from
entering the critical section together. The `fcntl` lock coordinates sibling
processes and containers sharing the same mounted filesystem, whether the
runtime is local docker-compose storage or cloud EFS-backed storage. Both are
advisory: they work only when all participants use the same helper.

The lock file itself contains JSON metadata while the lock is held. There is no
separate sidecar file.

Example lock-file content while held:

```json
{
  "created_at": "2026-05-13T11:26:15.411392+00:00",
  "created_ts": 1778667975.411392,
  "hostname": "ip-10-0-1-23",
  "instance_id": "proc-19b81ee1",
  "operation": "git.bundle.materialize",
  "owner_token": "7b3b5c...",
  "pid": 52302,
  "resource_id": "git-bundle:knowledge@1-0.content:2026.5.13.117"
}
```

On release, the same file is truncated back to empty and unlocked.

## Acquire Flow

```text
caller
  |
  v
observed_file_lock(
    lock_path,
    resource_id,
    operation,
    wait_seconds=...,
    wait_notification_interval_seconds=30,
)
  |
  |-- acquire in-process lock for this lock_path
  |
  |-- open lock file with a+
  |
  |-- try fcntl LOCK_EX | LOCK_NB
  |     |
  |     | success
  |     v
  |   write JSON metadata into the lock file
  |     |
  |     v
  |   yield critical section
  |
  | failure: somebody else holds it
  |     |
  |     v
  |   read same lock file metadata
  |     |
  |     v
  |   log/wait callback (immediate, then rate-limited):
  |     age, owner instance, host, pid, operation
  |     |
  |     v
  |   poll until the lock is available or wait_seconds expires
```

Release:

```text
critical section exits
  |
  v
clear lock file content
  |
  v
fcntl LOCK_UN
  |
  v
release in-process lock
```

Callers can pass a wait budget. If the owner process dies, the OS releases the
`fcntl` lock and the next caller proceeds. If the owner process is still alive
but stuck, the waiter fails after the configured budget instead of blocking an
MCP request or route handler forever.

Lock acquisition continues polling at `poll_interval_seconds`, independently
of diagnostics. The first wait callback is immediate; repeated callbacks are
limited by `wait_notification_interval_seconds` (30 seconds by default). This
keeps owner and lock-age evidence visible without emitting one warning per
250-millisecond acquisition poll. Callers may set the notification interval to
zero when every poll is intentionally observable.

## Runtime Lifecycle Usage

### Git Bundle Materialization

Git-backed bundles are materialized under the managed bundles root. The runtime
requests this during supervised application preparation and explicit
reload/repair flows. Normal application doors first require readiness and do
not become Git materialization owners.

```text
descriptor contains git bundle
  |
  v
processor / proc route needs bundle path
  |
  v
ensure_git_bundle() or ensure_git_bundle_async()
  |
  v
optional Redis lock:
  kdcube:bundles:git-lock:<tenant>:<project>:shared:<bundle>:<ref>
  |
  v
observed file lock:
  <managed-bundles>/.bundle-locks/<bundle-ref>.lock
  |
  v
clone / fetch / checkout / validate bundle subdir
  |
  v
release lock
  |
  v
bundle entrypoint can load from stable local path
```

Current direct callers:

- `ensure_git_bundle()` uses `_redis_bundle_lock()` then `_bundle_lock()`.
- `ensure_git_bundle_async()` uses `_async_redis_bundle_lock()` then
  `_async_bundle_lock()`.

`_bundle_lock()` and `_async_bundle_lock()` are thin wrappers around
`observed_file_lock()` and `observed_file_lock_async()`.

### Startup Preload

When bundle preload is enabled, workers attempt to warm bundles early.

```text
proc startup
  |
  v
bundle registry load
  |
  v
preload git-backed bundles
  |
  v
all workers may discover the same git ref
  |
  v
Redis shared lock serializes processor replicas
that share the managed bundle root
  |
  v
observed file lock serializes mounted filesystem mutation
  |
  v
one worker materializes; others wait or find fresh output
```

The file lock is still needed even when Redis is enabled because it protects the
actual filesystem path used for clone/fetch/checkout.

### Prepared Bundle Data

Knowledge and document-serving bundles are concrete examples of this mechanism.
They may expose an indexed prepared-data store through APIs, tools, or MCP
surfaces. To keep those surfaces fast and safe in local docker-compose and cloud
runtimes, the bundle protects the shared prepared state with exclusive build
guards.

That example has two guarded phases:

- git materialization of the source repo/ref;
- registry/index build under the bundle storage root.

The intended hot path is:

```text
MCP request: search/read docs
  |
  v
bundle instance checks shared knowledge signature
  |
  | cache fresh
  |---------------------> serve existing index/docs
  |
  | cache missing/stale
  v
materialize configured docs repo/ref
  |
  v
ensure_git_bundle[_async]()
  |
  v
Redis lock + observed file lock
  |
  v
source repo/ref is locally materialized
  |
  v
observed knowledge build lock:
  <bundle-storage>/.knowledge.lock
  |
  v
build or refresh knowledge output:
  docs/, index.json, index.md, copied source roots
  |
  v
verify output readiness
  |
  v
write shared signature
  |
  v
serve docs
```

The lock should not be on the normal read path when the shared signature and
outputs are already fresh. It is only for the rare materialization/build path.

Knowledge build completion is defined by both conditions:

```text
.knowledge.signature == expected signature
and
_knowledge_outputs_ready(...) == true
```

The signature is written only after `prepare_knowledge_space(...)` returns and
the output readiness check succeeds.

The knowledge lock has a bounded wait budget controlled by
`KDCUBE_COPILOT_KNOWLEDGE_LOCK_WAIT_SECONDS` (default: `300`). A stuck owner
therefore becomes a visible build failure instead of an indefinitely hanging
MCP read/search call.

The standalone `knowledge@1-0` bundle uses the same shape for a service-style
knowledge MCP: source knowledge files come from the packaged bundle tree by
default, the runtime copy and SQLite index are written under
`self.bundle_storage_root()`, and the materialize/index path is guarded by an
observed file lock. This avoids host absolute paths in descriptors and keeps
local multi-worker and EFS-backed deployments safe under concurrent
`on_bundle_load()` execution.

### Helper Use In Bundle Code

Bundle code can use the same helper for a bundle-owned shared object such as an
index, local mirror, generated registry, or prepared model asset. The pattern is
always:

1. compute the expected signature;
2. return immediately if signature and output readiness are already current;
3. acquire the observed lock;
4. re-check under the lock;
5. build into a temporary or otherwise safe location;
6. verify readiness;
7. write the signature last.

Example:

```python
import pathlib

from kdcube_ai_app.storage.observed_file_locks import observed_file_lock


def _signature_path(storage_root: pathlib.Path) -> pathlib.Path:
    return storage_root / ".my-index.signature"


def _index_ready(storage_root: pathlib.Path) -> bool:
    return (storage_root / "my-index" / "index.json").exists()


def _read_signature(storage_root: pathlib.Path) -> str | None:
    try:
        return _signature_path(storage_root).read_text(encoding="utf-8").strip()
    except Exception:
        return None


def _write_signature(storage_root: pathlib.Path, signature: str) -> None:
    _signature_path(storage_root).write_text(f"{signature}\n", encoding="utf-8")


def ensure_my_index(self) -> pathlib.Path:
    storage_root = self.bundle_storage_root()
    bundle_id = str(getattr(getattr(self.config, "ai_bundle_spec", None), "id", "") or self.BUNDLE_ID)
    signature = self.bundle_prop("knowledge.ref", default="local")

    if _read_signature(storage_root) == signature and _index_ready(storage_root):
        return storage_root / "my-index"

    with observed_file_lock(
        lock_path=storage_root / ".my-index.lock",
        resource_id=f"{bundle_id}:my-index",
        operation="my.bundle.index.build",
        wait_seconds=300,
    ):
        if _read_signature(storage_root) == signature and _index_ready(storage_root):
            return storage_root / "my-index"

        build_my_index(storage_root / "my-index")
        if not _index_ready(storage_root):
            raise RuntimeError("index build completed but output is not ready")
        _write_signature(storage_root, signature)

    return storage_root / "my-index"
```

For async code that must not block the event loop while waiting for a lock, use
`observed_file_lock_async(...)`.

### UI Component Builds

Bundle UI builds use a related once-per-signature helper:

```text
kdcube_ai_app/infra/plugin/bundle_once.py
```

Current UI build users:

```text
kdcube_ai_app/apps/chat/sdk/solutions/chatbot/entrypoint.py
  _ensure_static_ui_app_build(...)
```

UI builds are keyed per output:

```text
main UI:
  <bundle-storage>/.ui.pages/main/<fingerprint>
  <bundle-storage>/.ui.pages/main/.<fingerprint>.signature
  operation: ui-main-view

widget UI:
  <bundle-storage>/.ui.pages/widget.<alias>/<fingerprint>
  <bundle-storage>/.ui.pages/widget.<alias>/.<fingerprint>.signature
  operation: ui-widget-<alias>
```

The UI build lifecycle is:

```text
bundle on_load / props change
  |
  v
compute source tree signature
  |
  v
if signature + index.html are current:
  skip
  |
  v
otherwise acquire once-build lock
  |
  v
copy source to temp build dir
  |
  v
npm install/build into temp output
  |
  v
verify temp output has index.html
  |
  v
atomically swap temp output into final destination
  |
  v
write signature
  |
  v
waiters observe signature + index.html and proceed
```

Callers now wait for the current build to finish. They no longer return stale
existing UI output while a newer signature is being built, and they do not treat
timeout-with-existing-output as success. If the build does not finish within the
configured wait budget, the caller sees a build failure instead of silently
serving an old artifact as if it were current.

While waiting, the helper logs the operation, storage root, lock age, and owner
metadata from `<bundle-storage>/.kdcube.once/<operation>.lock/owner.json`. A
successful waiter exits through the `became_current` path only after both the
signature and `index.html` are present.

### How a once-lock is released or broken

Every `run_once_for_shared_bundle_storage` caller (UI and widget builds, app
deployment, the public-content registry, the Connection Hub catalog publish)
shares these rules.

**One guard serialises every change of ownership.** Acquiring, releasing and
breaking a lock each check its token and change the lock directory while
holding an exclusive POSIX record lock (`fcntl.lockf`) on
`<operation>.lock.guard`, beside the lock directory. The guard file is created
once and never removed, and it is held only for the check and the change. The
long-held lock stays the directory, with its token and heartbeat.

- **Where the guard holds.** Record locks exclude other processes on a local
  disk and on NFSv4 mounts such as EFS, where the NFS server keeps the lock:
  AWS documents advisory NFSv4 byte-range locking on EFS
  ([Amazon EFS features](https://docs.aws.amazon.com/efs/latest/ug/features.html)).
  They don't exclude threads of one process, so a per-path thread lock
  serialises a process's own callers first.
- **A mount without NFS locking** (for example NFS mounted with `nolock`) gives
  no cross-host exclusion. KDCube's shared bundle storage must not be mounted
  that way.

**The rules:**

- **Acquired with its record.** The holder creates the directory, its
  `owner.json` (with a fresh `token`) and its first heartbeat under the guard,
  so a waiter that checks under the guard never sees a lock without a token.
- **Released by its holder.** The holder releases the lock in `finally`,
  synchronously, so a task cancelled during shutdown still releases it, and an
  `atexit` hook releases any lock the process still holds. Under the guard, it
  moves the directory aside only while the token is its own. A lock that
  waiters broke and another holder took is left untouched.
- **Broken at once when the holder's process is gone on this machine.** The
  owner record carries the host, boot id, pid namespace, pid and the pid's
  kernel start time. A waiter on the same machine and pid namespace judges the
  holder dead as soon as that process no longer exists, or the pid now belongs
  to a process with another start time.
- **Broken after the holder's heartbeat stood still.**
  - A daemon thread, not the event loop, rewrites `heartbeat` every heartbeat
    interval (the TTL / 3, at most 10 s by default), so a busy loop cannot make
    a live holder look dead.
  - Each beat is written under the guard, by temp file and rename, and only
    while the lock carries the holder's token. A former holder's thread
    therefore never touches a successor's heartbeat: on a token mismatch it
    stops and records that its holder lost the lock.
  - The holder declares `dead_after_seconds` in `owner.json`: three intervals,
    at least 15 s, which is 30 s for the widget build's defaults.
  - A waiter judges the holder dead when the heartbeat's content has not
    changed for that long, measured on the waiter's own monotonic clock. A
    holder on another host or ECS task is detected this way, and another
    host's clock never enters the decision.
- **The TTL is only for a holder that declared no heartbeat:** a process from
  before these rules, or a lock without `owner.json`. It counts from the
  heartbeat file's modification time. A holder that declared a heartbeat is
  never removed by the TTL, however late a beat is.

A waiter breaks a lock under the guard. It checks again that the lock still
carries the token it judged dead and re-judges the holder there:

- **Its heartbeat** must still be the exact beat the waiter saw stand still
  for the declared dead-after time. Beats take the same guard, so a holder
  that resumed and beat since is never broken.
- **A same-machine process check** must still find the process gone.
- **On the TTL path,** the holder must still be a legacy one past its TTL.

Only then does it rename the directory to a unique
`<operation>.lock.broken.*` tombstone and removes the tombstone after leaving
the guard. A lock carrying any other token is a newer owner's and is never
moved or removed. So of several waiters that judge the same holder dead, one
breaks the lock, and the action still runs once.

**A holder that lost its lock publishes nothing.** The success signature is
written under the guard, and only while the lock still carries the holder's
token. A holder whose lock was broken and taken while its action ran writes
no signature. It logs the loss at `ERROR` and returns status `lost_lock`
(`lost_lock=True`, `ran=True`), so the caller can tell that the output it
produced was not declared current.

`bundle_once.py` is the higher-level UI helper because UI builds need more than
a raw critical section: they need an operation-specific lock, source signature,
output readiness predicate, and atomic publication. The low-level observed file
lock remains the primitive used where a caller already owns its own
signature/readiness lifecycle, such as git materialization and the knowledge
registry build.

## Why Metadata Is In The Lock File

The lock file is already the coordination object. Keeping metadata in the same
file makes operational inspection simple:

```text
cat <managed-bundles>/.bundle-locks/<bundle-ref>.lock
```

The helper writes metadata only after acquiring the `fcntl` lock. Waiters read
the same file before blocking, so logs can include:

- how old the lock is;
- which instance/host/pid owns it;
- which operation is running;
- which resource is protected.

The lock file is cleared on normal release. If a process dies while holding the
lock, the OS releases the `fcntl` lock when the file descriptor closes, but the
JSON content may remain. In that case the next owner overwrites it after
acquiring the lock. A stale JSON body without an active `fcntl` lock is
diagnostic residue, not ownership.

## Redis Companion Lock

For git bundle materialization, KDCube also has an observed Redis lock:

```text
kdcube_ai_app/storage/observed_redis_locks.py
```

The Redis key uses a constant shared segment:

```text
kdcube:bundles:git-lock:<tenant>:<project>:shared:<bundle_id>:<ref>
```

The owner identity is stored in the Redis value, not in the key. This matters:
if `INSTANCE_ID` were part of the key, two processor replicas would take
different locks and both could mutate the same shared storage path.

Redis protects cross-task coordination before filesystem work starts. The file
lock protects the filesystem mutation itself.

## Current Scope

Observed file locks are currently used for:

- platform-managed git bundle materialization;
- shared example-bundle materialization into the managed-bundles root;
- the built-in copilot bundle prepared-index build lock;
- bundle-owned knowledge/index preparation, such as `knowledge@1-0`
  materializing packaged maintained knowledge into bundle storage.

They are not yet the general replacement for:

- `kdcube_ai_app/storage/distributed_locks.py`, which is an explicit
  storage-backend lock/queue helper;
- `kdcube_ai_app/apps/knowledge_base/index/index_rebuild_tracker.py`, which
  records persistent rebuild operations and heartbeats.

Those modules solve related but different problems. The observed file lock is a
small runtime primitive for mounted-filesystem critical sections with readable
owner metadata. UI builds currently use `bundle_once.py`, which combines an
exclusive once-build lock with signature and readiness checks.

## Operational Notes

Lock locations are subsystem-specific:

- Git bundle materialization uses:
  `<managed-bundles>/.bundle-locks/<bundle-ref>.lock`
- Shared example-bundle materialization uses:
  `<managed-bundles>/.example-bundle-locks/<bundle>.lock`
- The built-in copilot documentation knowledge build uses:
  `<bundle-storage>/.knowledge.lock`
- Bundle-owned service knowledge/index preparation may use a bundle-specific
  observed lock such as:
  `<bundle-storage>/.knowledge.prepare.lock`
- UI main/widget builds use the higher-level `bundle_once.py` helper and keep
  operation locks under:
  `<bundle-storage>/.kdcube.once/<operation>.lock/`

Filesystem shape:

```text
<runtime-storage>/
  managed-bundles/
    .bundle-locks/
      <bundle-ref>.lock                 # git bundle materialization lock
    <git-bundle-materialized-dir>/       # cloned/fetched git bundle source

  bundle-storage/
    <tenant>/
      <project>/
        <specific-bundle-storage-dir>/
          .knowledge.lock               # prepared knowledge build lock
          .knowledge.signature          # prepared knowledge build signature
          docs/
          index.json
          index.md

          .kdcube.once/
            ui-main-view.lock/
              owner.json                # main UI build owner/wait metadata
            ui-widget-<alias>.lock/
              owner.json                # widget build owner/wait metadata

          .ui.pages/
            main/
              .<fingerprint>.signature  # main UI build signature
              <fingerprint>/
                index.html              # main UI built output
            widget.<alias>/
              .<fingerprint>.signature  # widget build signature
              <fingerprint>/
                index.html              # widget built output
```

The exact top-level root depends on deployment mode. In local `kdcube start` /
docker-compose it is the mounted runtime data directory. In cloud deployments it
is the configured shared filesystem location, commonly EFS-backed.

For raw observed file locks:

- the lock file may be empty when no process owns it
- non-empty JSON means either an owner currently holds the lock or a previous
  owner died before clearing diagnostic content
- the lock itself is the OS `fcntl` lock, not the JSON body
- waiters fail after the caller's wait budget when a lock owner is alive but
  stuck

For git bundle materialization specifically:

- Redis lock timeout fails closed: if the shared Redis lock cannot be acquired
  in time, the caller raises instead of proceeding without coordination
- git commands are bounded by `bundle_git_command_timeout_seconds`
