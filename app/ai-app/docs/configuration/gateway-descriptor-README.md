---
id: repo:kdcube-ai-app/app/ai-app/docs/configuration/gateway-descriptor-README.md
title: "Gateway Policy Descriptor"
summary: "Gateway runtime policy configuration in gateway.yaml: guarded and bypassed routes, rate limits, Data Bus publish limits, backpressure, capacity, pools, and circuit-breaker behavior for ingress and proc."
tags: ["service", "configuration", "gateway", "policy", "deployment", "descriptor"]
keywords: ["gateway admission control", "guarded routes", "bypass routes", "rate limiting policy", "backpressure thresholds", "service capacity", "connection pool sizing", "circuit breaker settings", "monitoring flags", "ingress and processor policy"]
see_also:
  - repo:kdcube-ai-app/app/ai-app/docs/service/cicd/descriptors-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/configuration/service-runtime-configuration-mapping-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/service/gateway-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/configuration/assembly-descriptor-README.md
---
# Gateway Policy Descriptor

`gateway.yaml` is the gateway runtime policy descriptor.

It controls:

- which ingress REST endpoints are treated as work-creating gateway traffic
- which endpoints bypass throttling
- per-role rate limits
- per-role Socket.IO Data Bus publish package limits
- capacity and backpressure thresholds
- gateway-owned Redis and Postgres pool sizing
- SSE and integrations concurrency caps
- tenant/project namespacing for gateway cache and coordination keys

It does not provide application settings through `get_settings()`,
`read_plain(...)`, or `get_secret(...)`.

The gateway subsystem loads this file into `GatewayConfiguration` in
[config.py](../../src/kdcube-ai-app/kdcube_ai_app/infra/gateway/config.py).

## Direct runtime contract

### Supported access path

| Need | Supported mechanism | Notes |
|---|---|---|
| full effective gateway config override | `GATEWAY_CONFIG_JSON` | highest precedence |
| explicit YAML file path | `GATEWAY_YAML_PATH` | runtime reads this file directly |
| descriptor directory fallback | `PLATFORM_DESCRIPTORS_DIR/gateway.yaml` | used when `GATEWAY_YAML_PATH` is unset |
| component selection for component-scoped sections | `GATEWAY_COMPONENT` | selects `ingress` or `proc` payload |
| force env/descriptor config on startup over cached Redis config | `GATEWAY_CONFIG_FORCE_ENV_ON_STARTUP`; assembly path `platform.services.<component>.service.gateway_config_force_env_on_startup` | gateway bootstrap/admin flow |

There is no supported `get_plain(...)`, `get_settings()`, or `get_secret(...)`
surface for individual `gateway.yaml` fields.

### Loader precedence

Gateway config is loaded in this order:

1. `GATEWAY_CONFIG_JSON`
2. `GATEWAY_YAML_PATH`
3. `PLATFORM_DESCRIPTORS_DIR/gateway.yaml`
4. code/env defaults from `GatewayConfigFactory.create_from_env()`

The YAML file may be either:

- a bare mapping
- or a file with a top-level `gateway:` key

Both are accepted by `_load_gateway_yaml()`.

Operational note: a running environment may already have an effective gateway
config cached in Redis. Editing `gateway.yaml` alone does not replace that
cached value. For local/debug descriptor-driven runs, set
`platform.services.<component>.service.gateway_config_force_env_on_startup:
true` in `assembly.yaml` and restart the component so startup reloads
`gateway.yaml` instead of the Redis cache. This is the expected path for local
gateway policy changes such as raising the proc anonymous burst limit for public
MCP documentation clients.

## YAML shape

The supported descriptor shape is:

```yaml
gateway:
  tenant: "demo-tenant"
  project: "demo-project"
  profile: "development"

  guarded_rest_patterns:
    ingress: [...]
    proc: [...]

  bypass_throttling_patterns:
    ingress: [...]
    proc: [...]

  service_capacity:
    ingress: {...}
    proc: {...}

  backpressure:
    capacity_source_component: "proc"
    ingress: {...}
    proc: {...}

  rate_limits:
    ingress: {...}
    proc: {...}

  data_bus:
    ingress:
      publish_limits: {...}

  pools:
    ingress: {...}
    proc: {...}
    pg_max_connections: 100

  limits:
    ingress: {...}
    proc: {...}

  redis:
    sse_stats_ttl_seconds: 60
    sse_stats_max_age_seconds: 120
```

Supported component aliases:

- `ingress`, `rest`, `chat-rest`, `chat_rest` -> ingress
- `proc`, `processor`, `worker`, `chat-proc`, `chat_proc` -> proc

If a section is already flat and has no component keys, the same payload is used
as-is.

## Required top-level fields

| Path | Required | Effect |
|---|---|---|
| `gateway.tenant` or `gateway.tenant_id` | yes | gateway cache/coordination namespace |
| `gateway.project` or `gateway.project_id` | yes | gateway cache/coordination namespace |
| `gateway.profile` | no | tuning profile label; unknown values fall back to `development` |

If `tenant` or `project` is missing, gateway config loading fails.

## What each section does

### `guarded_rest_patterns`

`guarded_rest_patterns` is a list of regexes that classify ingress REST
endpoints as `CHAT_INGRESS`.

That matters because `CHAT_INGRESS` requests go through the full gateway
admission path:

- throttling
- gate checks
- backpressure

Unmatched REST endpoints are treated as `READ`.

Runtime consumer:
- [gateway_policy.py](../../src/kdcube-ai-app/kdcube_ai_app/apps/middleware/gateway_policy.py)

Important current behavior:

- for `ingress`, this list actively controls REST endpoint classification
- for `proc`, the current resolver already treats `/api/integrations/...` as
  `CHAT_INGRESS` regardless of the configured list
- if the section is missing or empty, the loader falls back to built-in default
  guarded patterns from [config.py](../../src/kdcube-ai-app/kdcube_ai_app/infra/gateway/config.py)

Public bundle operations can be served with a trailing sub-path —
`…/integrations/bundles/{tenant}/{project}/{bundle}/public/{alias}/{rest}` — for
example an app that returns a shareable standalone page. For those, the public
pattern must allow the tail: use `…/public/[^/]+(?:/.*)?$` (not
`…/public/[^/]+$`) so the sub-path request is still classified `CHAT_INGRESS`
and reaches the operation (which receives `{rest}` as its `path_tail`). The
built-in defaults in `gateway_policy.py` already use the tail-allowing form, so
update this descriptor list only if you override it.

### `bypass_throttling_patterns`

`bypass_throttling_patterns` is a list of regexes for endpoints that should
skip throttling counters.

What it does:

- bypasses throttling only
- does not bypass session resolution
- does not bypass gate checks
- does not bypass backpressure for guarded ingress traffic

Current resolver behavior:

- the bypass is checked against the full path and each of its suffixes (the
  URL path only, never the query string)
- for a REST `CHAT_INGRESS` endpoint (in `proc`, every `/api/integrations/`
  path) a match skips the throttling counters only: session resolution, the
  gate and backpressure still apply
- for a `READ` endpoint a match likewise skips the throttling counters only
- `CONNECT` traffic (and Socket.IO/SSE chat ingress) always skips them, so a
  pattern changes nothing there
- use it only for exact, known endpoints. A broad suffix rule (for example a
  file-extension pattern over `/api/integrations/sites/`) is not a static-file
  rule: a site path that misses a file still runs the site catalog, sign-in
  and page logic, and public sites serve anonymous visitors, so such a rule
  removes the rate limit from application code and from unsigned-in traffic

Runtime consumer:
- [gateway_policy.py](../../src/kdcube-ai-app/kdcube_ai_app/apps/middleware/gateway_policy.py)

If the section is missing or invalid, the effective list is empty.

### `asset_routes`

`asset_routes` gives a deployment's registered application build files
(`.../assets/<file>`, the hashed output of a widget or site build) their own
finite request budget, so loading a page's files never spends the budget its
operations need, and the operations never starve its files. It is a `proc`
section and is off when absent.

```yaml
asset_routes:
  proc:
    targets:
      - { kind: site, site: project-board }
      - { kind: widget, bundle: problem-board@1-0, widget: problem_board }
      - { kind: widget, bundle: problem-board@1-0, widget: project_core }
      - { kind: site_root, host: app.example.com, site: project-board }
    limits:
      anonymous:  { burst: 60,   hourly: 600 }
      external:   { burst: 60,   hourly: 600 }
      registered: { burst: 120,  hourly: 2400 }
      paid:       { burst: 120,  hourly: 2400 }
      privileged: { burst: 240,  hourly: 4800 }
      aggregate:  { burst: 3000, hourly: 60000 }
    max_in_flight_per_process: 32
```

Targets are explicit. Each names exactly one URL prefix, under the
deployment's own tenant and project; nothing is derived from the URL shape:

| `kind` | Prefix |
|---|---|
| `site` | `/api/integrations/sites/<site>/assets/` (the proxy's `/sites/<site>/assets/`) |
| `widget` | `/api/integrations/bundles/<tenant>/<project>/<bundle>/widgets/<widget>/assets/` |
| `site_root` | `/api/integrations/site-root/assets/` (the proxy's `/assets/`), only for a request whose `Host` is `host`, bound to `site` |

A request matches when its raw path starts with a registered prefix
literally and the rest is exactly one file name
(`[A-Za-z0-9][A-Za-z0-9._-]{0,127}`). Then:

- it is decided once, in proc's gateway middleware, and the gateway and the
  file handler both use that decision, so they cannot disagree;
- it is served by the file handler, never by the router: a missing file, a
  directory or a symbolic link answers `404 {"detail": "Not found"}`, never the
  site's `index.html` and never the widget's own code;
- it keeps session resolution, the gate and backpressure, and
  `bypass_throttling_patterns` never exempt it;
- the target's own authorization runs before the file is read: the site's
  `platform_session` sign-in, or the widget's sign-in and bundle and widget
  visibility;
- a private target's file is sent `Cache-Control: private, no-cache` with an
  `ETag`, so every reuse is revalidated through that authorization.

Refused at once (`400`, or `405` for a method other than GET or HEAD), before
the gateway, when a registered prefix matches but the request is ambiguous:

- a percent-encoded byte, a further `/`, a backslash or a dot segment after the prefix;
- a query string;
- a decoded path that differs from the raw one;
- for `site_root`, an `X-Forwarded-Host` that differs from `Host`.

Anything else, an encoded variant of a registered prefix included, keeps the
ordinary route and the main budget.

Budget:

- each request is counted on the subject's asset bucket
  (`rate:<subject>:asset`, the subject as for `rate_limits`) and on the
  deployment-wide `aggregate` bucket, in one atomic step. A refusal by either
  records nothing in either;
- refused with `429` and `Retry-After`, like the main budget;
- each proc process serves at most `max_in_flight_per_process` files at once,
  and answers `503` with `Retry-After: 1` above that.

Validation and failure, which never yield an unlimited route:

- with targets listed, every role in the table and `aggregate` need a positive
  `burst` and `hourly` (never `-1` or `0`), and `max_in_flight_per_process` is
  required. An invalid block refuses the configuration: proc does not start,
  and a live update is not applied;
- a user type with no asset limit, or an unreachable rate-limit store, is
  answered `503`, never admitted;
- only the `proc` block is read for proc. Another component never borrows it.

Runtime consumers:
- [asset_routes.py](../../src/kdcube-ai-app/kdcube_ai_app/infra/gateway/asset_routes.py) (parsing)
- [asset_route.py](../../src/kdcube-ai-app/kdcube_ai_app/apps/middleware/asset_route.py) (the decision)
- [asset_serving.py](../../src/kdcube-ai-app/kdcube_ai_app/apps/chat/proc/rest/integrations/asset_serving.py) (authorization and serving)
- [rate_limiter.py](../../src/kdcube-ai-app/kdcube_ai_app/infra/gateway/rate_limiter.py) (`check_and_record_asset`)

### `pressed_routes`

A page repeats its reads in the background, and those reads share one request
budget with what the person presses. `pressed_routes` names the exact addresses
a person presses and gives them a small reserve, so that background reads can't
refuse the press. It is a `proc` section and is off when absent.

```yaml
pressed_routes:
  proc:
    routes:
      - { bundle: some-app@1-0, public: consent/decision, method: POST }
      - { bundle: some-app@1-0, operation: confirm_order }
    limits:
      registered: { burst: 20, hourly: 200 }
      paid:       { burst: 20, hourly: 200 }
      privileged: { burst: 20, hourly: 200 }
```

| Route | Calls it names, below `/api/integrations/bundles/<tenant>/<project>/` |
|---|---|
| `public` with `method` (`GET` or `POST`) | that method on `<bundle>/public/<public>` |
| `operation` | `POST <bundle>/operations/<operation>` and the `GET .../csrf` a browser sends before it |

How a named call is counted:

- first on the subject's ordinary budget (`rate_limits`), like every call. A
  call admitted there never touches the reserve;
- only when the ordinary budget refuses it, on the subject's reserve
  (`<subject>:pressed`). Both are checked in one atomic step, and a refused call
  is written to neither;
- so naming a route never refuses a call that was answered before, and the most
  one subject gets is its ordinary budget plus the reserve;
- session, sign-in, rights, the gate and backpressure apply unchanged, and
  `bypass_throttling_patterns` still exempt a call from counting;
- a call that is counted after the called address has proved its caller (an MCP
  address with a bearer, the token address) doesn't use the reserve.

When both refuse, the answer is `429`. `Retry-After` is the earlier of the two
waits, and the detail says it too: `Burst limit exceeded (161/160). Try again in
23 seconds.` Each use of the reserve is one `INFO` line, `rate limit reserve
used`, with the counts.

Rules:

- addresses are exact, never patterns, and are compared whole with the decoded
  path. Another method, a further segment or a slash at the end has no reserve;
- name only what a person presses. A read that a page repeats would use the
  reserve up;
- a press that needs several calls needs each of them named;
- every limit is a positive number (never `-1` or `0`). An invalid block refuses
  the configuration: proc does not start, and a live update is not applied;
- a user type without a limit has no reserve;
- only the `proc` block is read for proc.

Runtime consumers:
- [pressed_routes.py](../../src/kdcube-ai-app/kdcube_ai_app/infra/gateway/pressed_routes.py) (parsing and matching)
- [rate_limiter.py](../../src/kdcube-ai-app/kdcube_ai_app/infra/gateway/rate_limiter.py) (`check_and_record`)

### `rate_limits`

`rate_limits` defines per-role throttling policy.

A budget belongs to one session, or to one live delegated Card. `anonymous` is
therefore the limit of all visitors behind one network address with the same
program together. Agents and other programs that call with a Card don't use it
up: each Card has its own budget ([how calls are counted](../service/gateway-README.md#rate-limit-vs-backpressure-scope-important)).

Supported per-role fields:

| Path | Type | Meaning |
|---|---|---|
| `hourly` | integer | hourly quota; `-1` means unlimited |
| `burst` | integer | short-window burst allowance |
| `burst_window` | integer | burst window length in seconds |

Supported roles:

- `anonymous`
- `registered`
- `paid`
- `privileged`

Default values when the section is omitted:

| Role | `hourly` | `burst` | `burst_window` |
|---|---:|---:|---:|
| `anonymous` | 120 | 10 | 60 |
| `registered` | 600 | 30 | 60 |
| `paid` | 2000 | 60 | 60 |
| `privileged` | -1 | 200 | 60 |

Validation rules:

- `hourly` must be positive or `-1`
- `burst` must be positive
- the four standard roles should exist in the final effective config

### `data_bus.publish_limits`

`data_bus.ingress.publish_limits` defines the Socket.IO `data_bus.publish`
package admission policy.

This is a streaming policy. One connected Socket.IO client can send many
`data_bus.publish` packages and each package can carry many durable
`messages[]`. The Data Bus policy therefore counts packages, messages, and
bytes before writing to the bundle-scoped Redis Stream.

It is separate from:

- generic `rate_limits`, which count gateway requests
- OpenResty request-size and connection controls, which still apply at the
  proxy layer
- `chat_message`, which remains conversation ingress and uses
  `external_events[]`

Supported per-role fields:

| Path | Type | Meaning |
|---|---|---|
| `enabled` | boolean | enables this role's app-layer Data Bus publish package policy; default `true`; set `false` for prototyping to bypass package/message/byte counters for that role |
| `packages_per_minute` | integer | maximum `data_bus.publish` packages per session window; `-1` means unlimited |
| `messages_per_minute` | integer | maximum total messages accepted from packages in the window; `-1` means unlimited |
| `bytes_per_minute` | integer | maximum total JSON package bytes in the window; `-1` means unlimited |
| `max_messages_per_package` | integer | maximum `messages[]` length in one package; `-1` means unlimited |
| `max_package_bytes` | integer | maximum JSON package size before durable write; `-1` means unlimited |
| `window_seconds` | integer | counter window length; default `60` |

Default values:

| Role | packages/min | messages/min | bytes/min | max messages/package | max package bytes | window |
|---|---:|---:|---:|---:|---:|---:|
| `anonymous` | 60 | 600 | 2097152 | 50 | 262144 | 60 |
| `registered` | 600 | 6000 | 16777216 | 200 | 1048576 | 60 |
| `paid` | 1200 | 12000 | 33554432 | 500 | 2097152 | 60 |
| `privileged` | -1 | -1 | -1 | 1000 | 4194304 | 60 |

Example:

```yaml
gateway:
  data_bus:
    ingress:
      publish_limits:
        registered:
          packages_per_minute: 600
          messages_per_minute: 6000
          bytes_per_minute: 16777216
          max_messages_per_package: 200
          max_package_bytes: 1048576
          window_seconds: 60
```

Runtime consumers:

- policy shape:
  [policy.py](../../src/kdcube-ai-app/kdcube_ai_app/apps/chat/sdk/runtime/data_bus/policy.py)
- limiter:
  [data_bus_limiter.py](../../src/kdcube-ai-app/kdcube_ai_app/infra/gateway/data_bus_limiter.py)
- Socket.IO publish handler:
  [publish.py](../../src/kdcube-ai-app/kdcube_ai_app/apps/chat/ingress/socketio/data_bus/publish.py)

Validation rules:

- per-role `enabled` defaults to `true`
- numeric limits must be `>= 0` or `-1`
- `window_seconds` must be positive

Prototype/off switch:

```yaml
gateway:
  data_bus:
    ingress:
      publish_limits:
        registered:
          enabled: false
```

This disables only the Data Bus app-layer package/message/byte policy for
registered sessions. The Socket.IO protocol shape checks, auth/session checks,
bundle visibility checks, and OpenResty/proxy limits still apply.

### `service_capacity`

`service_capacity` defines the gateway capacity model for each component.

Supported fields:

| Path | Type | Meaning |
|---|---|---|
| `concurrent_requests_per_process` | integer | how many work requests one worker process can handle concurrently |
| `avg_processing_time_seconds` | number | average work duration used for throughput estimates |
| `processes_per_instance` | integer | number of worker processes per service instance |
| `concurrent_requests_per_instance` | integer | accepted by loader, but normally derived |
| `requests_per_hour` | integer | accepted by loader, used only as an optional override |

Core formulas:

- processing capacity per instance =
  `concurrent_requests_per_process * processes_per_instance`
- effective concurrent capacity =
  `processing_capacity * (1 - capacity_buffer)`
- queue capacity per instance =
  `processing_capacity * queue_depth_multiplier`

This section drives:

- gateway capacity analysis and validation
- backpressure thresholds
- throughput estimates shown by monitoring/admin tools
- pool defaults when explicit pool caps are omitted

Validation rules:

- `concurrent_requests_per_process > 0`
- `processes_per_instance > 0`
- `avg_processing_time_seconds > 0`
- `concurrent_requests_per_instance` must match
  `concurrent_requests_per_process * processes_per_instance`

### `backpressure`

`backpressure` defines how queue pressure is converted into admission
rejections.

Supported fields:

| Path | Type | Meaning |
|---|---|---|
| `capacity_buffer` | number | reserved capacity fraction removed from effective concurrent capacity |
| `queue_depth_multiplier` | number | queue size multiplier relative to processing capacity |
| `anonymous_pressure_threshold` | number | queue pressure ratio at which anonymous traffic is blocked |
| `registered_pressure_threshold` | number | queue pressure ratio at which registered traffic is blocked |
| `paid_pressure_threshold` | number | queue pressure ratio at which paid traffic is blocked |
| `hard_limit_threshold` | number | queue pressure ratio at which everyone is blocked |
| `capacity_source_component` | string | which component heartbeat supplies the live capacity model |

`capacity_source_component` accepted values:

- `proc`, `processor`, `chat-proc`, `chat_proc` -> `chat/proc`
- `ingress`, `rest`, `chat-rest`, `chat_rest` -> `chat/rest`
- `service_type:service_name` -> explicit selector

Runtime effect:

- the backpressure layer counts healthy heartbeat publishers for the selected
  source component
- it derives actual system capacity from their reported `max_capacity`
- it compares current queue depth with thresholds computed from that capacity

Validation rules:

- every threshold must be in `(0, 1]`
- `capacity_buffer` must be in `(0, 1)`
- `queue_depth_multiplier > 0`
- ordering must be:
  - `anonymous < registered <= paid < hard_limit`

### `pools`

`pools` controls gateway-owned Postgres and Redis client caps.

Supported fields:

| Path | Type | Meaning |
|---|---|---|
| `pg_pool_min_size` | integer | per-process Postgres pool minimum |
| `pg_pool_max_size` | integer | per-process Postgres pool maximum |
| `redis_max_connections` | integer | per-process Redis client pool maximum |
| `pg_max_connections` | integer | database capacity reference used for monitoring/warnings |

Runtime consumers:

- ingress Postgres pools in
  [resolvers.py](../../src/kdcube-ai-app/kdcube_ai_app/apps/chat/ingress/resolvers.py)
- retrieval/KB Postgres pools in
  [kb_client.py](../../src/kdcube-ai-app/kdcube_ai_app/apps/chat/sdk/retrieval/kb_client.py)
- shared Redis clients in
  [client.py](../../src/kdcube-ai-app/kdcube_ai_app/infra/redis/client.py)

Effective defaults:

- `pg_pool_min_size` defaults to `0`
- `pg_pool_max_size` defaults to `service_capacity.concurrent_requests_per_process`
- `redis_max_connections` has no cap when unset

Operational note:

- one process typically uses three Redis pools
  (`async`, `async_decode`, `sync`)
- approximate Redis connections per process are therefore
  `3 * redis_max_connections`

Validation rules:

- `pg_pool_min_size >= 0`
- `pg_pool_max_size >= 0`
- `pg_pool_max_size >= pg_pool_min_size`
- `redis_max_connections > 0` when set
- `pg_max_connections > 0` when set

### `limits`

`limits` holds component-specific hard or soft service caps.

Supported fields:

| Path | Type | Meaning | Runtime consumer |
|---|---|---|---|
| `max_sse_connections_per_instance` | integer | ingress SSE connection cap per instance | [chat.py](../../src/kdcube-ai-app/kdcube_ai_app/apps/chat/ingress/sse/chat.py) |
| `person_traffic` | `true` | ingress: count the bytes sent to each person and keep to the open pages an application allows them; off otherwise, read at start | [person_traffic.py](../../src/kdcube-ai-app/kdcube_ai_app/apps/chat/ingress/person_traffic.py) |
| `max_integrations_ops_concurrency` | integer | proc integrations concurrency cap | [integrations.py](../../src/kdcube-ai-app/kdcube_ai_app/apps/chat/proc/rest/integrations/integrations.py) |
| `max_queue_size` | integer | absolute queue-size ceiling checked by backpressure Lua admission | [backpressure.py](../../src/kdcube-ai-app/kdcube_ai_app/infra/gateway/backpressure.py) |

Backward compatibility:

- the loader still accepts `max_integrations_concurrency`
- it is normalized into `max_integrations_ops_concurrency`

Validation rules:

- these values must be `>= 0` when set
- `max_queue_size = 0` or unset means no explicit hard queue cap

**`person_traffic: true`** (ingress) lets applications know and limit what the platform holds for them:

- **Bytes sent to each person,** by their event streams and sockets, are added to the Redis hash
  `kdcube:sent-bytes:{tenant}:{project}:{hour}` (user id to bytes; the hour as Unix seconds; kept 48 hours), once a minute for
  each ingress process. Keepalives alone write nothing: they wait until something real is sent, 64 KB are reached or a
  connection of the person ends; a process that dies loses at most that much for each person, and its last minute. A delegated Card's socket counts for the person who granted the Card. The bytes are counted before the
  web server packs them.
- **Page and machine bytes** have their own hourly hashes, with the same user fields and 48-hour retention:
  `kdcube:sent-page-bytes:{tenant}:{project}:{hour}` and `kdcube:sent-machine-bytes:{tenant}:{project}:{hour}`.
  A verified delegated Card sign-in counts as machine traffic, for its grantor. Other sign-ins count as page traffic,
  including page sockets and derived sessions. The connection's transport and requested role do not select the sum.
  The existing `sent-bytes` hash keeps the combined total so applications can migrate independently. All three are
  observations from the versions that wrote them: a missing split field is unknown, including older hours, and an hour
  shared with an older process may have a partial split. Consumers must retain that uncertainty when migrating.
  The three hashes are
  written in the same transaction, once a minute per ingress process. Quiet keepalives wait independently for each kind;
  connection end releases only its own kind's pending bytes. A stopped process flushes both. A lost transaction answer
  can cause a retry to count bytes twice, as with the combined counter before the split; these are operational counters.
- **The pages a person may keep open** are what an application writes into the hash `kdcube:person-pages:{tenant}:{project}`,
  user id to JSON: `{"pages": 20, "code": "...", "message": "..."}`. A further event stream is then answered with 429 and that
  code and message; a page that comes back under its `stream_id` keeps its place. Sockets are never refused. A browser's
  `EventSource` hides the answer, so the page asks the same address once with `fetch` to read it.
- **Nobody is refused** without an entry, with one that can't be read, or while Redis is away.

### `redis`

`redis` controls gateway Redis TTLs and SSE stats retention.

Supported fields:

| Path | Type | Meaning |
|---|---|---|
| `rate_limit_key_ttl` | integer | rate-limit counter TTL |
| `session_ttl` | integer | session cache TTL; a session without a signed-in person lasts one hour after its last use, or `session_ttl` when that is shorter |
| `analytics_ttl` | integer | analytics TTL |
| `circuit_breaker_stats_ttl` | integer | circuit-breaker stats TTL |
| `heartbeat_ttl` | integer | process heartbeat TTL |
| `sse_stats_ttl_seconds` | integer | TTL for ingress SSE stats entries in Redis |
| `sse_stats_max_age_seconds` | integer | freshness window for SSE stats consumers |

Current concrete consumers:

- ingress SSE stats publisher uses `sse_stats_ttl_seconds`
- system monitoring uses `sse_stats_max_age_seconds`

### `monitoring`

`monitoring` is supported by the loader even though it is usually not present in
the default deployment template.

Supported fields:

- `throttling_events_retention_hours`
- `session_analytics_enabled`
- `circuit_breaker_stats_retention_hours`
- `queue_analytics_enabled`
- `heartbeat_timeout_seconds`
- `instance_cache_ttl_seconds`

### `circuit_breakers`

`circuit_breakers` is also supported directly by the loader.

Authentication keys:

- `auth_failure_threshold`
- `auth_recovery_timeout`
- `auth_success_threshold`
- `auth_window_size`
- `auth_half_open_max_calls`

Rate-limiter keys:

- `rate_limit_failure_threshold`
- `rate_limit_recovery_timeout`
- `rate_limit_success_threshold`
- `rate_limit_window_size`
- `rate_limit_half_open_max_calls`

Backpressure keys:

- `backpressure_failure_threshold`
- `backpressure_recovery_timeout`
- `backpressure_success_threshold`
- `backpressure_window_size`
- `backpressure_half_open_max_calls`

### `redis_url`

`redis_url` is an optional gateway-specific Redis override.

If it is absent, runtime falls back to `get_settings().REDIS_URL`.

### `instance_id`

The loader accepts `instance_id`, but it should not be treated as the
descriptor authority for replicas.

Runtime behavior:

- `GatewayConfigFactory.create_from_env()` replaces it with `INSTANCE_ID` when
  building the live config from YAML or JSON
- per-replica identity should therefore come from `INSTANCE_ID`, not from the
  shared descriptor file

## CLI compose descriptor mode

In descriptor-seeded CLI compose installs, the current supported path is:

1. the installer stages `gateway.yaml` into the runtime workspace
2. main compose `.env` points `HOST_GATEWAY_YAML_DESCRIPTOR_PATH` to that staged
   file
3. service env files point runtime to `/config` via `PLATFORM_DESCRIPTORS_DIR`

So the descriptor-source-of-truth path is the staged workspace file
`/config/gateway.yaml`, not an expanded field-by-field env surface.

## Direct local service run

For direct local `ingress` or `proc` runs:

- set `GATEWAY_YAML_PATH=/abs/path/to/gateway.yaml`
- or set `PLATFORM_DESCRIPTORS_DIR=/abs/path/to/descriptors`

The loader will then read `gateway.yaml` directly.

## Inspecting the effective component config

Use the built-in dump tool to verify what a process actually sees:

```bash
python -m kdcube_ai_app.infra.tools.gateway_config_dump --json
```

That output already applies:

- loader precedence
- component selection from `GATEWAY_COMPONENT`
- effective pool defaults
- effective limits used by the current process
