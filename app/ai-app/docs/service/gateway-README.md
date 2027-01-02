---
id: repo:kdcube-ai-app/app/ai-app/docs/service/gateway-README.md
title: "Gateway"
summary: "Gateway behavior and configuration: rate limits, backpressure, and admission control."
tags: ["service", "gateway", "admission-control", "rate-limits", "backpressure"]
keywords: ["rate limits", "backpressure", "tenant/project config", "gateway config JSON"]
see_also:
  - repo:kdcube-ai-app/app/ai-app/docs/configuration/service-runtime-configuration-mapping-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/service/README-monitoring-observability.md
  - repo:kdcube-ai-app/app/ai-app/docs/service/service-and-infrastructure-index-README.md
---
# Gateway & Admission Control (Current)

This document describes **how the gateway actually runs today** in this codebase and how to configure it.

---

## 1) What the gateway does

The gateway provides:
- **Session resolution** (auth → user/session/user_type)
- **Rate limiting** (per resolved budget subject, per user type, burst + hourly)
- **Backpressure** (tenant/project queue + processor health admission control)
- **Circuit breakers** (fail‑fast on system failures)
- **Atomic enqueue gating** (admit/deny at enqueue time)

```mermaid
graph TD
  REQ[Incoming Request] --> AUTH[Auth + Session]
  AUTH --> RL[Rate Limiter]
  RL --> BP[Backpressure Check]
  BP --> ENQ[Atomic Enqueue]
  ENQ --> PROC[Processing]

  RL -.-> THR[Throttling Monitor]
  BP -.-> THR
  ENQ -.-> THR
```

### Rate limit vs backpressure scope (important)
- **Rate limits are per resolved budget subject**, tenant/project-scoped in
  Redis. The ordinary subject is `session_id`. An authentication surface may
  provide a stable subject when several transport sessions represent one
  governed caller. A live delegated Card uses `card:<access_id>` so proxy
  address and user agent do not collapse separate callers into one anonymous
  budget.
- For that Card session, `identity_authority.economics_user_id` keeps role
  resolution and baseline subscription attached to the linked grantor. The
  Card owns the request counter; the grantor owns the economics tier.
- **Calls that prove their caller only at the called address** are counted
  there, once, and not before by the gateway: an app's MCP address called with
  a bearer (`.../public/mcp/<alias>`, `.../mcp/<alias>`), and the token address
  of the delegated credentials (`.../public/oauth/token`). Counted before the
  proof, everybody behind one network address with the same program would share
  one visitor's budget.

  | The call | Counts on |
  |---|---|
  | its bearer belongs to a live Card that allows it | the Card (`card:<access_id>`), with the limits of its person's role |
  | the same, and the Card's person has no registered role (`external`) | `card:<access_id>:external`, with the limits of `external`: its other channels count it as registered |
  | the live Card doesn't allow what was asked | a second budget of the Card (`card:<access_id>:role-unknown`), with the limits of `registered` |
  | a renewal whose Card is live | that second budget, so a busy Card still gets its renewal |
  | the first exchange of a code | the visitor |
  | a made-up, ended or missing credential | the visitor |

  What counts is each HTTP request, not each tool call. An MCP client that asks
  first which protocol version a server speaks sends two for one call. An app
  that calls an MCP address of its own deployment knows the answer: with
  `KDCubeRemoteMCPTransport(..., server_of_this_release=True)` one call is one
  request and counts once.
  A made-up credential never touches a Card's budget. Its check runs before
  the visitor's budget refuses it: whether it is made up is known only then.
  The code is `apps/middleware/count_after_proof.py`. An address that forgets
  to count leaves the call with the visitor.
- **Backpressure is per tenant/project** (global queue + healthy processor capacity).

```mermaid
graph TD
  subgraph Per-Budget-Subject
    S1[subject=A] --> RL1[Rate limiter]
    S2[subject=B] --> RL2[Rate limiter]
  end
  subgraph Per-Tenant/Project
    Q[Shared queues + proc heartbeats] --> BP[Backpressure gate]
  end
  RL1 --> BP
  RL2 --> BP
```

### Client address (anonymous budgets)
An anonymous session is keyed by `sha256(client address : user agent)`, so the
address decides which anonymous callers share a budget. Behind the platform's
nginx the socket peer is the proxy for everyone, so the address is read from
the right of `X-Forwarded-For` instead (`kdcube_ai_app/auth/client_address.py`):
nginx appends the peer it saw, which no client can forge, and every entry left
of it may be invented.

- `platform.services.<ingress|proc>.service.trusted_proxy_hops` in
  `assembly.yaml` (default 0, whole numbers 0 to 10; anything else reads as 0)
  says how many proxies in front of nginx append their peer too, such as a
  cloud load balancer or a tunnel. The address is taken that many entries
  further left.
- Set it to the real chain, the same count as the sign-in throttle's
  `issuer.sign_in.trusted_proxy_hops`
  ([server-side login](auth/server-side-login-and-platform-session-README.md)).
  Too low gives every visitor the proxy's address, and all anonymous callers
  with one user agent then share one budget. Too high trusts an entry the
  client wrote.
- **Every path to ingress and proc must pass through nginx** (or through the
  counted proxies). A caller that reaches a service port directly writes the
  whole `X-Forwarded-For`, so the rightmost entry is its own choice. The
  compose files publish 8010 and 8020 on `127.0.0.1` only; keep it that way.
- **ECS:** `nginx_proxy_ecs.conf` sets `real_ip_header X-Forwarded-For`, so
  nginx's `$remote_addr` is already the client and the entry it appends is the
  client. The count there is 0, not 1, even with the load balancer in front.
- The same reader serves the HTTP gateway and auth middlewares, the SSE and
  Socket.IO connect contexts, the Data Bus federated-token context and the
  accounting context.
- It is a descriptor property, read once when the service starts: a change
  takes effect when ingress and proc restart.

---

## 2) Where it is enforced today

### HTTP middleware (session by default)
The HTTP middleware in `src/kdcube-ai-app/kdcube_ai_app/apps/chat/ingress/web_app.py` resolves the session and applies
**policy‑based throttling/backpressure**.

- **Default**: REST is **session‑only** (bypass throttling/backpressure).
- **Guarded REST**: exact heavy endpoints are classified as `CHAT_INGRESS` and **are gated**.
- **Session ownership check**: if a request includes `User-Session-ID` (header) or
  `user_session_id` (query param), the gateway **verifies that this session belongs
  to the authenticated user**. Mismatches are rejected (401/403). Socket.IO connect
  and `/sse/stream` apply the same rule to the session they attach to
  (`ingress_core.owned_stream_session`).

Key files:
- [web_app.py](../../src/kdcube-ai-app/kdcube_ai_app/apps/chat/ingress/web_app.py)
- [gateway_policy.py](../../src/kdcube-ai-app/kdcube_ai_app/apps/middleware/gateway_policy.py)
- [gateway.py](../../src/kdcube-ai-app/kdcube_ai_app/apps/middleware/gateway.py)

### Auth requirements (non‑anonymous access)
Endpoints using `require_auth(RequireUser())` **must be authenticated**:
- `RequireUser` now enforces **non‑anonymous** sessions **and at least one role**.
- This applies uniformly across REST, SSE, and Socket.IO.
- `/profile` remains session‑only (anonymous allowed).

### Chat ingress (full gateway checks)
Chat ingestion **does** run full gateway protection:
- **SSE** `/sse/chat` via `run_gateway_checks(...)`
- **Socket.IO** `chat_message` via `run_gateway_checks(...)`
- **Integrations operations** `/api/integrations/.../operations/...` via middleware policy

After admission, the task is enqueued via **atomic enqueue** with backpressure:
- `AtomicChatQueueManager.enqueue_chat_task_atomic(...)`

Key files:
- [chat_core.py](../../src/kdcube-ai-app/kdcube_ai_app/apps/chat/ingress/chat_core.py)
- [sse/chat.py](../../src/kdcube-ai-app/kdcube_ai_app/apps/chat/ingress/sse/chat.py)
- [socketio/chat.py](../../src/kdcube-ai-app/kdcube_ai_app/apps/chat/ingress/socketio/chat.py)
- [backpressure.py](../../src/kdcube-ai-app/kdcube_ai_app/infra/gateway/backpressure.py)

---

## 3) Admission flow (today)

```mermaid
sequenceDiagram
  participant UI as Client (SSE / Socket.IO)
  participant API as Chat API
  participant GW as Gateway (rate+backpressure)
  participant Q as Redis Queue

  UI->>API: send message
  API->>GW: run_gateway_checks()
  GW-->>API: ok / rate_limit / backpressure
  API->>Q: enqueue_chat_task_atomic()
  Q-->>API: admitted / rejected (by fact)
```

```mermaid
graph LR
  A[Gateway check] -->|rate limit| R429[429]
  A -->|backpressure| R503[503]
  A -->|ok| B[Atomic enqueue]
  B -->|admitted| OK[Accepted]
  B -->|rejected| R503
```

### What `Retry-After` means on a rate-limit 429

A 429 from the rate limiter carries `Retry-After`: the whole seconds, rounded
up and at least 1, until this subject's next request would be admitted.

- **Burst limit.** The burst window is sliding: a request stops counting
  `burst_window` seconds after it was admitted. `Retry-After` is the time until
  enough counted requests have left the window for one more to fit, normally
  until the oldest one leaves. It is not the whole window.
- **Hourly limit.** The hourly count is a fixed bucket per clock hour, so
  `Retry-After` is the time until the current hour ends.
- **Both refuse.** The later of the two moments.

The throttling event records the same value.
The limiter reads it in the same Redis call that counts the request, so an
admitted request costs no extra call. A refused request is never recorded, so
retrying at `Retry-After` is admitted unless other requests took the slot
first.

**Note:** Non‑ingress REST endpoints still pass through **rate limiting**, but **bypass backpressure**.
You can explicitly **skip rate limiting** for public endpoints (e.g., Stripe webhooks) via
`bypass_throttling_patterns` in the effective gateway config.

---

## 4) How to enable gateway protection for REST APIs

Currently, REST APIs are **session‑only** by default. To apply gateway limits:

Option A (recommended): **update the policy**
- Edit [gateway_policy.py](../../src/kdcube-ai-app/kdcube_ai_app/apps/middleware/gateway_policy.py)
- Classify the REST endpoints you want as `CHAT_INGRESS` or add a new class
- Set `bypass_throttling=False` and `bypass_gate=False`

Option B: **apply checks per‑endpoint**
- Use `gateway_adapter.require(...)` or `run_gateway_checks(...)` explicitly

When adding REST throttling, use **higher/burstier limits** so client APIs can call
internal endpoints without being dropped.

### Activation note (current code)
- The policy includes an **explicit guarded REST pattern list** in
  [gateway_policy.py](../../src/kdcube-ai-app/kdcube_ai_app/apps/middleware/gateway_policy.py).
- To activate or tune it, set `guarded_rest_patterns` in the effective gateway
  config (or update via `/admin/gateway/update-config`).
- To allow **public endpoints** that should skip rate limiting, set
  `bypass_throttling_patterns` in the effective gateway config.
- Both lists are **component‑aware** (`ingress` / `proc`) and are read from gateway config.

Current guarded endpoints (exact patterns):
- `/resources/link-preview`
- `/resources/by-rn`
- `/conversations/{tenant}/{project}/{conversation_id}/fetch`
- `/conversations/{tenant}/{project}/turns-with-feedbacks`
- `/conversations/{tenant}/{project}/feedback/conversations-in-period`
- `/integrations/bundles/{tenant}/{project}/{bundle_id}/operations/{operation}`

Example public webhook bypass:
- `bypass_throttling_patterns = ["^/webhooks/stripe$"]`

### Pattern styles (regex)
Endpoint lists are **regex patterns**. Patterns are matched against the request
path and (with suffix‑matching enabled) against **path suffixes** created by
stripping leading segments. This allows short patterns to work across different
API base prefixes.

You can choose strict or tolerant patterns explicitly:
- **Exact full path:** `^/api/admin/control-plane/webhooks/stripe$`
- **Prefix‑tolerant:** `^.*/webhooks/stripe$`
- **Optional admin prefix:** `^(/api/admin/control-plane)?/webhooks/stripe$`
- **Segment prefix (match `/webhooks/stripe` and anything below it):**
  `^.*/webhooks/stripe(/.*)?$`

Note: with suffix‑matching enabled, an “exact” pattern can still match when the
full path appears as a suffix (e.g., `/v2/api/admin/...`). Use a stricter regex
if you need to pin a specific base path.

---

## 5) Configuration

Gateway configuration is centralized in:
- [config.py](../../src/kdcube-ai-app/kdcube_ai_app/infra/gateway/config.py)
- [resolvers.py](../../src/kdcube-ai-app/kdcube_ai_app/apps/chat/ingress/resolvers.py)

Key runtime inputs:
- `GATEWAY_COMPONENT` (`ingress` | `proc`). Each service sets this at startup; it selects the component slice.
- `GATEWAY_CONFIG_JSON` (highest-precedence full config override when present)
- `GATEWAY_YAML_PATH` (explicit gateway descriptor path)
- `PLATFORM_DESCRIPTORS_DIR` (runtime descriptor directory fallback; `gateway.yaml` is read from there)
- `GATEWAY_CONFIG_FORCE_ENV_ON_STARTUP`
- `REDIS_URL`
- `INSTANCE_ID` (must be **unique per replica**; do **not** treat shared gateway config as the source of replica identity)
- `AVG_PROCESSING_TIME_SECONDS` (fallback only when service capacity is not supplied by the effective gateway config)

Gateway runtime config precedence is:

1. Redis cached gateway config for the selected tenant/project
2. `GATEWAY_CONFIG_JSON`
3. `GATEWAY_YAML_PATH`
4. `PLATFORM_DESCRIPTORS_DIR/gateway.yaml`
5. code/env defaults

Current platform realizations:

- CLI descriptor mode: services read `/config/gateway.yaml` via `PLATFORM_DESCRIPTORS_DIR=/config`
- Kubernetes local chart: currently provides both `GATEWAY_CONFIG_JSON` and `/config/gateway.yaml`; JSON wins because runtime precedence prefers it
- AWS/CI/CD deployments that render gateway policy into `GATEWAY_CONFIG_JSON` also use the JSON path for the same reason

Capacity is configured via `service_capacity` in the effective gateway config:
- `concurrent_requests_per_process` (per process)
- `processes_per_instance` (per service instance)

Ingress worker count:
- `service_capacity.ingress.processes_per_instance` drives the **Uvicorn worker count** for the ingress service.
- `service_capacity.proc.processes_per_instance` drives the **processor worker count** (one processor per worker).
- Changing worker count requires a service restart.

Backpressure capacity source:
- `backpressure.capacity_source_component` selects which **process heartbeats** drive capacity.
- Default is `"proc"` → uses `chat:proc` heartbeats.
- You can set `"ingress"`/`"rest"` or `"chat:rest"` to use ingress capacity instead.
- A process counts while its heartbeat is fresh and it takes work. How full it is (`health_status`: `degraded` from 80 %
  load, `unhealthy` when full) doesn't matter here: the queue limits answer for the load.
- A process that is ending doesn't count beside one that takes work. While only ending ones are left they count, so the
  queue stays open for their successor instead of refusing everybody.

Component-aware config:
- `service_capacity`, `backpressure`, `rate_limits`, `pools`, `limits`
  , `guarded_rest_patterns`, `bypass_throttling_patterns`
  can be **flat** (single dict) or **component-aware**:
  - `{"ingress": {...}, "proc": {...}}`
- When component keys exist, the running service selects its slice based on
  `GATEWAY_COMPONENT`.

Tenant/project keys:
- Preferred: `"tenant"` and `"project"`.
- Accepted for compatibility: `"tenant_id"` and `"project_id"`.
- **Required** in the effective gateway config payload (parser errors if missing).

Note:

Admin endpoints for config validation/update:
- `POST /admin/gateway/validate-config`
- `POST /admin/gateway/update-config`
- `POST /admin/gateway/reset-config`

See: [README-monitoring-observability.md](README-monitoring-observability.md)

**Config persistence + propagation**
- Gateway config is stored in Redis (per tenant/project) using the KV cache abstraction.
- Update events are published to a **tenant/project‑scoped channel**, and replicas
  subscribe and apply changes at runtime.
- The config is **tenant/project‑scoped** via Redis key prefixing and channel names.

---

## 6) Monitoring & Autoscaling Signals (Summary)

The gateway emits signals consumed by `/monitoring/system` and the Metrics server:

- **Ingress**:
  - SSE connections (current + rolling windows)
  - REST latency percentiles (p50/p95/p99)
  - Pool utilization + max in‑use windows
- **Processor**:
  - Queue depth + pressure windows
  - Queue wait + exec latency percentiles
  - Pool utilization + max in‑use windows

These signals are **tenant/project‑global** and safe for autoscaling.
See: [docs/service/scale/metrics-README.md](scale/metrics-README.md).
- Each service instance **applies only its own tenant/project config** (from env),
  but it can **publish updates for any tenant/project** via the admin API.
- On startup, the service **loads Redis config first** (if present) and otherwise falls back to the runtime gateway source described above.
- For CI/CD, set `GATEWAY_CONFIG_FORCE_ENV_ON_STARTUP=1` to **overwrite Redis**
  with the env/descriptor-sourced gateway config on every start (and broadcast to replicas).

Redis keys/channels (per tenant/project):
- `"<tenant>:<project>:kdcube:config:gateway:current"`
- `"<tenant>:<project>:kdcube:config:gateway:update"`

Subscriber wiring:
- Chat API subscribes on startup in [web_app.py](../../src/kdcube-ai-app/kdcube_ai_app/apps/chat/ingress/web_app.py).

Restart note:
- Updating `pools.<component>.redis_max_connections` or `pools.<component>.pg_pool_*` in gateway config does **not** resize already-created pools in running workers.
- New pool sizes take effect after the relevant service restarts.

### Update-config payloads
`POST /admin/gateway/update-config`

**Option A: full config**

Use the same shape as:

- `gateway.yaml` under the top-level `gateway:` key
- or the raw `GATEWAY_CONFIG_JSON` payload when that delivery path is used

```json
{
  "tenant": "tenant-a",
  "project": "project-a",
  "profile": "development",
  "service_capacity": {
    "ingress": { "processes_per_instance": 2 },
    "proc": { "concurrent_requests_per_process": 8, "processes_per_instance": 2 }
  },
  "backpressure": { "capacity_source_component": "proc", "ingress": {}, "proc": {} },
  "rate_limits": { "ingress": {}, "proc": {} },
  "pools": { "ingress": {}, "proc": {} },
  "limits": { "ingress": {}, "proc": {} }
}
```

**Option B: component patch**

```json
{
  "tenant": "tenant-a",
  "project": "project-a",
  "service_capacity": {
    "ingress": {
      "processes_per_instance": 2
    },
    "proc": {
      "concurrent_requests_per_process": 8,
      "processes_per_instance": 4,
      "avg_processing_time_seconds": 25
    }
  },
  "backpressure": {
    "capacity_buffer": 0.1,
    "queue_depth_multiplier": 3.0,
    "anonymous_pressure_threshold": 0.6,
    "registered_pressure_threshold": 0.9,
    "paid_pressure_threshold": 0.9,
    "hard_limit_threshold": 0.98,
    "capacity_source_component": "proc"
  },
  "rate_limits": {
    "ingress": {
      "anonymous": { "hourly": 120, "burst": 10, "burst_window": 60 },
      "registered": { "hourly": 2000, "burst": 100, "burst_window": 60 },
      "paid": { "hourly": 4000, "burst": 150, "burst_window": 60 },
      "privileged": { "hourly": -1, "burst": 300, "burst_window": 60 }
    },
    "proc": {
      "anonymous": { "hourly": 120, "burst": 10, "burst_window": 60 },
      "registered": { "hourly": 2000, "burst": 100, "burst_window": 60 },
      "paid": { "hourly": 4000, "burst": 150, "burst_window": 60 },
      "privileged": { "hourly": -1, "burst": 300, "burst_window": 60 }
    }
  },
  "pools": {
    "ingress": { "pg_pool_min_size": 0, "pg_pool_max_size": 4, "redis_max_connections": 20 },
    "proc": { "pg_pool_min_size": 0, "pg_pool_max_size": 8, "redis_max_connections": 40 },
    "pg_max_connections": 100
  },
  "redis": {
    "sse_stats_ttl_seconds": 60,
    "sse_stats_max_age_seconds": 120
  },
  "limits": {
    "ingress": { "max_sse_connections_per_instance": 200 },
    "proc": { "max_integrations_ops_concurrency": 20, "max_queue_size": 100 }
  }
}
```

### Quick key check (Redis)
- **Rate limits (per resolved budget subject):**
  `{tenant}:{project}:kdcube:system:ratelimit:{subject}*`
  The ordinary subject is `session_id`; a live delegated Card uses
  `card:<access_id>`.
- **Queues + backpressure (per tenant/project):**  
  `{tenant}:{project}:kdcube:chat:prompt:queue:{role}`  
  `{tenant}:{project}:kdcube:heartbeat:process:*` (capacity source)  
  `{tenant}:{project}:kdcube:system:capacity:counter`

Notes:
- `tenant`/`project` are optional; if omitted, the update applies to the local service tenant/project.
- Role limits are **per role** and can include any role key the system recognizes.
- `limits.ingress.max_sse_connections_per_instance` is enforced **per worker process** (SSE hub is per process).
  Total per instance = `max_sse_connections_per_instance × processes_per_instance`.
- `limits.proc.max_queue_size` is a **hard cap** on total queued external event payloads (0 = unlimited).
- All `pools` values are **per process**, except `pg_max_connections` which is
  a global DB capacity reference used only for monitoring warnings.
- `pools.proc.redis_max_connections` currently caps the **single steady-state shared async Redis pool** used by each proc worker.
- `pools.ingress.redis_max_connections` still applies to the legacy three-pool ingress layout (`async`, `async_decode`, `sync`).

### Effective gateway config payload (example, component-aware)
```json
{
  "tenant_id": "tenant-a",
  "project_id": "project-a",
  "guarded_rest_patterns": [
    "^/resources/link-preview$",
    "^/resources/by-rn$",
    "^/conversations/[^/]+/[^/]+/[^/]+/fetch$",
    "^/conversations/[^/]+/[^/]+/turns-with-feedbacks$",
    "^/conversations/[^/]+/[^/]+/feedback/conversations-in-period$",
    "^/integrations/bundles/[^/]+/[^/]+/operations/[^/]+$",
    "^/integrations/bundles/[^/]+/[^/]+/[^/]+/operations/[^/]+$",
    "^/integrations/bundles/[^/]+/[^/]+/[^/]+/public/[^/]+$",
    "^/integrations/bundles/[^/]+/[^/]+/[^/]+/widgets/[^/]+$",
    "^/api/cb/conversations/[^/]+/[^/]+$",
    "^/api/opex/total$"
  ],
  "service_capacity": {
    "ingress": {
      "concurrent_requests_per_process": 5,
      "processes_per_instance": 2,
      "avg_processing_time_seconds": 25
    },
    "proc": {
      "concurrent_requests_per_process": 8,
      "processes_per_instance": 4,
      "avg_processing_time_seconds": 25
    }
  },
  "backpressure": {
    "ingress": {
      "capacity_buffer": 0.2,
      "queue_depth_multiplier": 2.0,
      "anonymous_pressure_threshold": 0.6,
      "registered_pressure_threshold": 0.8,
      "paid_pressure_threshold": 0.8,
      "hard_limit_threshold": 0.95
    },
    "proc": {
      "capacity_buffer": 0.1,
      "queue_depth_multiplier": 3.0,
      "anonymous_pressure_threshold": 0.6,
      "registered_pressure_threshold": 0.9,
      "paid_pressure_threshold": 0.9,
      "hard_limit_threshold": 0.98
    }
  },
  "rate_limits": {
    "ingress": {
      "anonymous": { "hourly": 120, "burst": 10, "burst_window": 60 },
      "registered": { "hourly": 2000, "burst": 100, "burst_window": 60 },
      "paid": { "hourly": 4000, "burst": 150, "burst_window": 60 },
      "privileged": { "hourly": -1, "burst": 300, "burst_window": 60 }
    },
    "proc": {
      "anonymous": { "hourly": 120, "burst": 10, "burst_window": 60 },
      "registered": { "hourly": 2000, "burst": 100, "burst_window": 60 },
      "paid": { "hourly": 4000, "burst": 150, "burst_window": 60 },
      "privileged": { "hourly": -1, "burst": 300, "burst_window": 60 }
    }
  },
  "pools": {
    "ingress": { "pg_pool_min_size": 0, "pg_pool_max_size": 4, "redis_max_connections": 20 },
    "proc": { "pg_pool_min_size": 0, "pg_pool_max_size": 8, "redis_max_connections": 40 },
    "pg_max_connections": 100
  },
  "redis": {
    "sse_stats_ttl_seconds": 60,
    "sse_stats_max_age_seconds": 120
  },
  "limits": {
    "ingress": { "max_sse_connections_per_instance": 200 },
    "proc": { "max_integrations_ops_concurrency": 20 }
  }
}
```

### `GATEWAY_CONFIG_JSON` example
```dotenv
GATEWAY_CONFIG_JSON='{
  "tenant_id": "tenant-a",
  "project_id": "project-a",
  "guarded_rest_patterns": [
    "^/resources/link-preview$",
    "^/resources/by-rn$",
    "^/conversations/[^/]+/[^/]+/[^/]+/fetch$",
    "^/conversations/[^/]+/[^/]+/turns-with-feedbacks$",
    "^/conversations/[^/]+/[^/]+/feedback/conversations-in-period$",
    "^/integrations/bundles/[^/]+/[^/]+/operations/[^/]+$",
    "^/integrations/bundles/[^/]+/[^/]+/[^/]+/operations/[^/]+$",
    "^/integrations/bundles/[^/]+/[^/]+/[^/]+/public/[^/]+$",
    "^/integrations/bundles/[^/]+/[^/]+/[^/]+/widgets/[^/]+$",
    "^/api/cb/conversations/[^/]+/[^/]+$",
    "^/api/opex/total$"
  ],
  "service_capacity": {
    "ingress": {
      "concurrent_requests_per_process": 5,
      "processes_per_instance": 2,
      "avg_processing_time_seconds": 25
    },
    "proc": {
      "concurrent_requests_per_process": 8,
      "processes_per_instance": 4,
      "avg_processing_time_seconds": 25
    }
  },
  "backpressure": {
    "ingress": {
      "capacity_buffer": 0.2,
      "queue_depth_multiplier": 2.0,
      "anonymous_pressure_threshold": 0.6,
      "registered_pressure_threshold": 0.8,
      "paid_pressure_threshold": 0.8,
      "hard_limit_threshold": 0.95
    },
    "proc": {
      "capacity_buffer": 0.1,
      "queue_depth_multiplier": 3.0,
      "anonymous_pressure_threshold": 0.6,
      "registered_pressure_threshold": 0.9,
      "paid_pressure_threshold": 0.9,
      "hard_limit_threshold": 0.98
    }
  },
  "rate_limits": {
    "ingress": {
      "anonymous": { "hourly": 120, "burst": 10, "burst_window": 60 },
      "registered": { "hourly": 2000, "burst": 100, "burst_window": 60 },
      "paid": { "hourly": 4000, "burst": 150, "burst_window": 60 },
      "privileged": { "hourly": -1, "burst": 300, "burst_window": 60 }
    },
    "proc": {
      "anonymous": { "hourly": 120, "burst": 10, "burst_window": 60 },
      "registered": { "hourly": 2000, "burst": 100, "burst_window": 60 },
      "paid": { "hourly": 4000, "burst": 150, "burst_window": 60 },
      "privileged": { "hourly": -1, "burst": 300, "burst_window": 60 }
    }
  },
  "pools": {
    "ingress": { "pg_pool_min_size": 0, "pg_pool_max_size": 4, "redis_max_connections": 20 },
    "proc": { "pg_pool_min_size": 0, "pg_pool_max_size": 8, "redis_max_connections": 40 },
    "pg_max_connections": 100
  },
  "redis": {
    "sse_stats_ttl_seconds": 60,
    "sse_stats_max_age_seconds": 120
  },
  "limits": {
    "ingress": { "max_sse_connections_per_instance": 200 },
    "proc": { "max_integrations_ops_concurrency": 20 }
  }
}'
```

### Common client boot requests (example patterns)
Use these if you want client-side boot calls to count toward the gateway limits.

```json
{
  "guarded_rest_patterns": [
    "^/integrations/bundles/[^/]+/[^/]+/operations/[^/]+$",
    "^/integrations/bundles/[^/]+/[^/]+/[^/]+/operations/[^/]+$",
    "^/integrations/bundles/[^/]+/[^/]+/[^/]+/public/[^/]+$",
    "^/integrations/bundles/[^/]+/[^/]+/[^/]+/widgets/[^/]+$",
    "^/api/cb/conversations/[^/]+/[^/]+$",
    "^/api/opex/total$"
  ]
}
```

### Reset-config payload (current)
`POST /admin/gateway/reset-config`

```json
{
  "tenant": "tenant-a",
  "project": "project-a",
  "dry_run": true
}
```

Notes:
- If `tenant`/`project` are omitted, the local service resets itself.
- If `dry_run=true`, no Redis write or publish occurs.
- Otherwise, this writes env defaults into Redis and publishes an update event.

---

## 6) Notes on backpressure

Two checks are used:
- **Gateway check**: `BackpressureManager.check_capacity(...)`
- **Atomic enqueue**: `AtomicChatQueueManager.enqueue_chat_task_atomic(...)`

This prevents race conditions where system pressure changes between check and enqueue.
