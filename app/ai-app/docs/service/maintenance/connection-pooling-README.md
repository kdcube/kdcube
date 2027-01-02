---
id: repo:kdcube-ai-app/app/ai-app/docs/service/maintenance/connection-pooling-README.md
title: "Connection Pooling"
summary: "Connection pooling guidance for Redis and Postgres in chat services."
tags: ["service", "maintenance", "pools", "redis", "postgres"]
keywords: ["pool size", "max connections", "health", "pool limits"]
see_also:
  - repo:kdcube-ai-app/app/ai-app/docs/service/maintenance/requests-monitoring-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/service/maintenance/instance-config-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/arch/architecture-long.md
---
**Connection Pooling (Chat Services)**

This doc describes how **Redis** and **Postgres** pools are created, shared, and closed **per worker (process)** in the chat services.
Ingress starts two general shared async Redis pools and a small shared health
pool for the heartbeat manager and Redis monitor. Proc starts one steady-state
general shared async pool and a health pool, plus dedicated clients for owners
such as Data Bus blocking readers.

---

**Where Pools Are Created (Ingress + Processor)**

Pools are created once per process and stored in `app.state` during FastAPI lifespan.
Each service sets `GATEWAY_COMPONENT` so it selects the **component slice** of the gateway config:
- `ingress` (SSE/REST ingress)
- `proc` (processor + integrations)

- Postgres:
  - `get_pg_pool()` → `app.state.pg_pool`
  - Closed on shutdown via `pg_pool.close()`
- Redis:
  - Ingress / metrics:
    - `get_redis_clients()` →
      - `app.state.redis_async`
      - `app.state.redis_async_decode`
      - `app.state.redis_sync = None`
  - Proc:
    - `get_shared_async_redis_client()` →
      - `app.state.redis_async`
      - `app.state.redis_async_decode = None`
      - `app.state.redis_sync = None`
  - Closed on shutdown via `close_redis_clients()`

---

**Redis Pools (Per Process)**

**Ingress / metrics**

Each ingress or metrics worker currently creates **two shared async Redis pools**:

1. `redis_async`
   - async client
   - `decode_responses=False`
2. `redis_async_decode`
   - async client
   - `decode_responses=True`
These are shared across gateway, SSE, monitoring, bundles, and related service paths in that process.

**Proc**

Each proc worker now creates **one steady-state shared Redis pool**:

1. `redis_async`
   - async client
   - `decode_responses=False`
   - shared by queue pop, processor execution, gateway helpers and gateway-config pub/sub

Proc intentionally does **not** keep steady-state `redis_async_decode` or `redis_sync` clients in `app.state`.
During startup, proc may touch Redis while loading gateway config from cache; those bootstrap clients are closed before the steady-state pool is created so the running worker uses the final gateway-config slice.

**Important**
- Pub/sub and blocking Redis calls consume connections **from the pool**; they are not an extra cap on top of `max_connections`.
- Separate code-executor containers or Fargate tasks are **not** part of the proc worker pool and may open their own Redis connection(s).
- Data Bus workers create dedicated `data_bus` clients for blocking stream reads.
  Other dedicated clients, such as FAISS update watchers, also need a separate
  connection budget. Each dedicated client's configured cap applies to that client.

**Size control**
- `pools.<component>.redis_max_connections` in the effective gateway config caps the pool size selected for that component.

A factory request with an explicit cap uses redis-py's asynchronous
`BlockingConnectionPool`. When every slot is borrowed, acquisition waits for a
returned connection for the configured deadline (five seconds by default). This condition wait yields the event
loop and applies at the actual pool boundary, including pipelines and transport
lifecycle commands. Cancellation removes a waiter without borrowing a slot. The
wait deadline raises `ConnectionError` (`No connection available.`), with the
numeric pool diagnostic described below. The cap stays fixed; queueing happens
before a command is sent, so it does not replay a possibly completed command.
Requests without an explicit factory cap retain ordinary pool construction.

Configure the policy in `assembly.yaml`, under
`platform.services.<component>.service`:

| Property | Default | Meaning |
| --- | --- | --- |
| `redis_pool_wait_timeout_sec` | `5.0` | General capped-pool acquisition deadline, in seconds. |
| `redis_health_pool_wait_timeout_sec` | `0.25` | Acquisition deadline for reserved heartbeat/monitor capacity. |
| `redis_health_pool_max_connections` | `2` | Separate process-owned heartbeat/monitor capacity. |

Timeouts are positive finite numbers; health capacity is a positive integer.
The health acquisition wait must be below the monitor's two-second probe
deadline; descriptor validation rejects values at or above two seconds. A monitor
constructed with a custom deadline also rejects a pool wait at or above it.
These properties are read from the descriptor; same-named environment variables
do not configure them. Existing pools retain the policy with which they started.

Ingress and processor heartbeat writers and the Redis health monitor share a
reserved `health` client. Session managers, durable session projections and the
Connection Hub authentication surface use the queued general pool. Request and
socket lifecycle traffic therefore cannot consume the health reserve. The
factory closes this pool with its other shared clients. The heartbeat manager
uses a separate middleware instance for heartbeat writes and status aggregation;
discovery, request routing and health-check API reads keep the general client.

Acquisition deadlines raise the typed `RedisPoolAcquisitionTimeout`, a Redis
`ConnectionError` subclass. The pool logs numeric capacity at acquisition for
commands, pipelines and PubSub connects. The monitor keeps its prior health state
when this typed local capacity timeout occurs; this prevents load-triggered
down/up notifications and relay resynchronization. Every other timeout or
connection error, including a connect that hangs until the probe deadline,
changes server health. Reserve capacity establishes availability of client slots; server
and durable-authority availability need their own checks.

Budget persistent Pub/Sub and blocking readers before ordinary commands. Queueing
absorbs temporary bursts; if permanent holders occupy every slot, acquisition
still times out. A route-specific semaphore cannot reserve room against unrelated
owners sharing the pool.

Approx steady-state Redis connections per process:

- Ingress / metrics:

```
shared_redis_capacity_per_process = 2 * redis_max_connections + redis_health_pool_max_connections
```

- Proc:

```
shared_redis_capacity_per_process = redis_max_connections + redis_health_pool_max_connections
```

These are shared-pool capacity bounds, not current socket counts. Add dedicated
clients to the service budget. If `redis_max_connections` is **unset**, redis-py's
default is effectively unbounded for service sizing and can grow with load.

**Client names (for `CLIENT LIST`)**

The Redis factory generates names that identify the host/container and process:

```
kdcube:<sanitized socket.gethostname()>:<PID>:<pool_kind>
```

Pool kinds:
- `async`
- `async_decode`
- `data_bus` (dedicated blocking readers)
- `health` (reserved heartbeat-manager and Redis-monitor commands)
- other explicit `client_name_kind` values supplied by dedicated-client owners

In proc, the normal steady-state client name you should expect is `...:async`.

The hostname is sanitized and bounded to 64 characters; the whole name is bounded
to 128. Callers may supply an explicit `client_name` to the factory. Older workers
use `kdcube:local:<PID>:<pool_kind>`: PIDs may collide across containers, so those
names alone cannot identify the service holding a socket.

**Pub/Sub ownership and teardown**

An owned Pub/Sub transport keeps a connection borrowed until it closes. Use
`infra.redis.pubsub.close_pubsub()` from the owner's `finally` block when the
whole transport is retired. It calls `aclose()` (or legacy `close()`), completing
cleanup before propagating caller cancellation, including repeated cancellation.
Asynchronous close has a 10-second deadline with cooperative cancellation;
a timeout is logged as a close failure and does not establish connection release.
Closing the transport removes its server subscriptions. A preceding network
`UNSUBSCRIBE` can fail during an outage and skip close when both operations share
one `try` block; repeated reconnects then exhaust the finite command pool.
Partial channel release still uses the subscription owner's unsubscribe path.
Closing a Pub/Sub transport leaves a shared Redis client and its pool available
to other owners. A dedicated client must additionally be closed by its owner,
even if Pub/Sub teardown raises. Close failures log exception type and numeric
pool counts; a failure is not proof that the connection was returned.

The shared helper is used by gateway config, processor config, application site
catalog, platform-settings updates, the chat relay, and FAISS update watchers.

**Socket transport lifecycle bursts**

Data Bus socket leases have one local renewal task per transport, sleeping
between ordinary `EVAL` calls. They hold no Redis connection during that sleep.
Registration uses one `EVAL`; unregister reads a record with `GET` and then makes
a value-checked release `EVAL`, sequentially. The disconnect handler joins lease
cleanup before its defensive unregister, so this path borrows at most one
ordinary connection at a time per socket. Session relay channels multiplex over
a process-owned Pub/Sub transport. Socket.IO's Redis manager owns its own client.
Simultaneous registration, renewal, disconnect and unrelated commands can still
exceed the slots left by existing holders; pool-level waiting bounds that shared
contention rather than treating each socket as an independent connection budget.

Lease-task completion consumes unexpected failures. Disconnect cleanup failures
log exception type and numeric pool counts, keeping session identifiers and
exception payloads out of those failure diagnostics. Source owners are
`apps/chat/ingress/socketio/live_lease.py` and `socketio/chat.py`.

**Where implemented**
- `kdcube_ai_app/infra/redis/client.py`
- `kdcube_ai_app/infra/redis/factory.py`
- `kdcube_ai_app/infra/redis/pool.py`
- `kdcube_ai_app/infra/redis/pubsub.py`
- `src/kdcube-ai-app/kdcube_ai_app/apps/chat/ingress/resolvers.py`
- `src/kdcube-ai-app/kdcube_ai_app/apps/chat/ingress/web_app.py`
- `src/kdcube-ai-app/kdcube_ai_app/apps/chat/proc/web_app.py`
- `src/kdcube-ai-app/kdcube_ai_app/apps/chat/processor.py`

---

**Postgres Pool (Per Process)**

Each worker creates **one asyncpg pool**:

```
app.state.pg_pool
```

**Size control**
- `pools.<component>.pg_pool_max_size` in the effective gateway config → hard cap for pool size
- `pools.<component>.pg_pool_min_size` in the effective gateway config → minimum connections
- If pools are **not set**, it defaults to:

```
gateway_config.service_capacity.<component>.concurrent_requests_per_process
```

**Approx Postgres connections per instance**

```
pg_conns_per_instance ≈ workers * pg_pool_max_size
```

Where:
- `workers` = `service_capacity.<component>.processes_per_instance`
- `pg_pool_max_size` = gateway config pool size or fallback

**Where implemented**
- `src/kdcube-ai-app/kdcube_ai_app/apps/chat/ingress/resolvers.py` → `get_pg_pool()`
- `src/kdcube-ai-app/kdcube_ai_app/apps/chat/ingress/web_app.py` → lifespan startup/shutdown

---

**Configuration**

Configure deployment connections through descriptors and secret references; see
[the descriptor guide](../../configuration/bundles-descriptor-README.md).
Pool sizing is controlled via `pools.<component>.*` in the effective gateway config.

---

**Operational Notes**

- Redis and Postgres pools are **per process**. Total connections scale with worker count.
- When you raise `service_capacity.<component>.processes_per_instance`, you also raise total Postgres and Redis connections.
- Proc connection budgeting includes **one general async pool plus the health reserve per worker**, plus dedicated clients.
- Ingress shared-pool budgeting includes **two general async pools plus the health reserve per worker**; metrics retains its two general pools and adds a health client if its helpers use it.
- If `pools.<component>.redis_max_connections` changes at runtime, existing workers keep the pool size they started with until restart.
- For Redis max clients, ensure:

**Quick validation tool**
Run this to print the effective per-process limits from gateway config:

```bash
python -m kdcube_ai_app.infra.tools.gateway_config_dump
```

For proc:

```
shared_redis_capacity_proc = processes * (redis_max_connections + redis_health_pool_max_connections)
```

For ingress / metrics:

```
shared_redis_capacity_ingress = processes * (2 * redis_max_connections + redis_health_pool_max_connections)
```

Add all dedicated clients and other services, then compare the total with
ElastiCache `maxclients`.

- For Postgres, ensure:

```
total_pg_connections ≈ processes * pg_pool_max_size
```

**SSE capacity (per process)**

`limits.ingress.max_sse_connections_per_instance` is enforced **per worker process** because each
Uvicorn worker owns its own in‑process `SSEHub`.

Total per instance:

```
total_sse_connections_per_instance ≈ max_sse_connections_per_instance * processes_per_instance
```

SSE sessions share the relay's Pub/Sub transport; this session limit is not a
database-connection count.

---

**Redis Connection Monitor (Centralized)**

Chat starts a lightweight Redis health monitor in-process:

- Tracks `PING` health on the reserved health client; local acquisition pressure preserves its prior health state.
- Emits **up/down** events to registered listeners.
- Useful for components that need to **resubscribe** (e.g., pubsub listeners).

Shared Redis clients also set:
- `socket_connect_timeout=5`
- `health_check_interval=30`
- `socket_keepalive=True`
- a silence limit of 20 seconds (`TCP_USER_TIMEOUT` and the keepalive times, on systems that have them)
- `retry_on_timeout=True`

**The silence limit** ends a connection whose other end no longer acknowledges anything: the network was cut, or the
Redis server was replaced without closing. Without it the system itself gives up only after about a quarter of an hour.
Until then the heartbeat of a process waits on that connection, so the gateway counts no healthy process and refuses
every request with 503, while the container still counts as healthy. It is the other *system* that acknowledges, not the
Redis server, so a blocking command or a long script is never cut short. Its price is one empty packet for each idle
connection every 10 seconds.

Access:
- `app.state.redis_monitor` (created during FastAPI lifespan)

You can register a listener:

```python
monitor = request.app.state.redis_monitor
monitor.add_listener(lambda state, err: print("redis:", state, err))
```

**Automatic Redis Reconnect Resync**

When Redis reconnects, the chat service automatically:
- Rebuilds SSE relay subscriptions from the active SSE hub state.
- Reconnects gateway config pubsub listener.
- For proc, queue/config listener failures trigger a shared-pool socket disconnect so the next Redis call reconnects through the same client.

The chat relay's `ServiceCommunicator` keeps logical channel and pattern
subscriptions separate from its physical Redis Pub/Sub connection. Creating a
replacement connection restores the **entire retained set**, including when
`subscribe_add` is called for an already-known channel. A replacement is exposed
only after all subscribe commands succeed; a failed or cancelled candidate is
closed without forgetting connected-session refs. Subscription changes and
recreation are serialized, so a release during recovery is not later restored.
Releases remove logical refs even while Redis is unavailable. Explicit listener
shutdown clears both channel and pattern refs and releases the Pub/Sub connection,
without closing the shared Redis pool.

Listener recovery failures remain retryable with bounded exponential backoff
(0.5 to 10 seconds); they do not terminate the sole listener. Receiving a message
resets that backoff. Recovery diagnostics log exception types and subscription
counts, not message payloads or credentials.

A connected Socket.IO/SSE session or a nonempty logical subscription list does
**not** prove reply delivery. Check physical `PUBSUB NUMSUB` for the expected
direct reply channel and a bounded caller roundtrip matched by both message ID
and source stream ID. Redis Pub/Sub is not a durable replay mechanism: messages
published during an outage may be lost. Transport recovery does not authorize
re-enqueuing a request with an unknown outcome or changing processing locks.

Look for logs:
- `[RedisMonitor] Redis connection recovered`
- `[SSEHub] resync relay reason=redis_reconnect ...`
- `[gateway.config] Subscribed to ...`
- `Queue pop timed out after ...; disconnecting shared pool`
- `Resetting shared async Redis pool for processor: ...`

Proc heartbeat metadata now also exposes:
- `processor.current_load`
- `processor.active_tasks`
- `processor.queue_loop_lag_sec`
- `processor.config_loop_lag_sec`
- `processor.last_queue_error`
- `processor.last_config_error`

---

**Code Executor Context (Docker/Fargate)**

The code executor runs in a **separate process/container** (Docker or Fargate).  
If a tool inside executed code emits chat events, it will create its **own Redis connection** in that isolated runtime.

Key points:
- Executor Redis is **not shared** with the main chat service pools.
- It is **lazy**: the Redis connection is created only when the tool emits via the communicator.
- This uses the standard communicator path (`ChatRelayCommunicator` → `ServiceCommunicator._ensure_async()`).

Relevant code:
- `src/kdcube-ai-app/kdcube_ai_app/apps/chat/sdk/runtime/bootstrap.py` → `make_chat_comm(...)` builds the communicator.
- `src/kdcube-ai-app/kdcube_ai_app/apps/chat/sdk/runtime/comm_ctx.py` → `get_comm()` returns the communicator lazily.
- `src/kdcube-ai-app/kdcube_ai_app/infra/orchestration/app/communicator.py` → `_ensure_async()` creates the Redis client on first publish.

Operational impact:
- Expect **+1 Redis connection per executor container** that actually emits events.
- If emitters are rare, this is negligible; if you scale executors, budget Redis `maxclients` accordingly.

---

**How To Check Limits (CLI)**

**Postgres**

Check max connections from SQL:

```bash
psql "host=<host> port=5432 dbname=<db> user=<user> sslmode=require" -c "SHOW max_connections;"
```

If you need a password prompt:

```bash
PGPASSWORD="<password>" psql "host=<host> port=5432 dbname=<db> user=<user>" -c "SHOW max_connections;"
```

Other useful counters:

```sql
SHOW max_connections;
SELECT count(*) FROM pg_stat_activity;
SELECT name, setting FROM pg_settings WHERE name IN ('max_connections','shared_buffers','work_mem');
```

**Redis**

Using redis-cli (works for ElastiCache if you can connect to the endpoint):

```bash
redis-cli -h <host> -p 6379 -a "<password>" INFO clients
```

Look for:
- `maxclients`
- `connected_clients`

ElastiCache usually disables `CONFIG` commands, so this may fail:

```bash
redis-cli -h <host> -p 6379 -a "<password>" CONFIG GET maxclients
```

If `CONFIG` is disabled, rely on `INFO clients`.

Additional useful counters:

```bash
redis-cli -h <host> -p 6379 -a "<password>" INFO stats
```

Check:
- `rejected_connections` (non‑zero means you *did* hit maxclients)
- `total_connections_received` (how many connections were opened since start)

**Who is holding connections (snapshot)**

Compare both sides of the limit. Server `connected_clients` and `maxclients`
describe all sockets; a healthy server can coexist with an exhausted client pool.
An idle socket in `CLIENT LIST` may be available in its client's cache, so server
socket count and age alone do not prove a leak. Inspect client-pool `max_connections`,
`in_use`, `available`, and `total` from `infra.metrics.pool_stats.redis_pool_stats()`.
The observed command client logs these numeric fields with PID, decode mode, and
exception type on a connection failure. It omits command arguments, keys, URLs,
and exception text. The command pool and Pub/Sub transport can share the same cap.
Use the owning container's logs or process heartbeat pool metadata to correlate
the counts. A snapshot after a recovery restart cannot establish the previous
pool's in-use count or the original cause of exhaustion.

```bash
redis-cli -h <host> -p 6379 -a "<password>" CLIENT LIST
```

To aggregate by client address:

```bash
redis-cli -h <host> -p 6379 -a "<password>" CLIENT LIST | \
  awk -F' ' '{addr=""; name=""; for(i=1;i<=NF;i++){if($i ~ /^addr=/) addr=substr($i,6); if($i ~ /^name=/) name=substr($i,6)}; print addr, name}' | \
  sort | uniq -c | sort -nr | head
```

---

**How To Change Limits**

**RDS Postgres**

`max_connections` is controlled by **DB parameter group** and also bounded by instance memory.

High-level steps:
1. Identify the DB parameter group:

```bash
aws rds describe-db-instances --db-instance-identifier <id> \
  --query 'DBInstances[0].DBParameterGroups[0].DBParameterGroupName' --output text
```

2. Update the parameter group (example):

```bash
aws rds modify-db-parameter-group \
  --db-parameter-group-name <param-group> \
  --parameters "ParameterName=max_connections,ParameterValue=200,ApplyMethod=pending-reboot"
```

3. Reboot the instance for it to take effect:

```bash
aws rds reboot-db-instance --db-instance-identifier <id>
```

Note: If you hit memory limits, you may need a larger instance class.

**ElastiCache Redis**

`maxclients` is **not** typically editable in ElastiCache; it is determined by the node type.

To increase it, **scale up the node type** (via console or AWS CLI):

```bash
aws elasticache modify-replication-group \
  --replication-group-id <id> \
  --cache-node-type <new-node-type> \
  --apply-immediately
```

If you use a standalone cluster:

```bash
aws elasticache modify-cache-cluster \
  --cache-cluster-id <id> \
  --cache-node-type <new-node-type> \
  --apply-immediately
```
