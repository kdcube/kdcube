---
id: repo:kdcube-ai-app/app/ai-app/docs/service/observability/request-tracing-README.md
title: "Request Tracing"
summary: "How one request id, with the user, session, tenant, project, conversation, turn and task, follows a request through KDCube: from the client through ingress, the task queue, re-queues, the worker, the code sandbox, MCP calls and calls between services, onto every log line. For operators finding one request, app writers keeping their code traceable, and tests collecting evidence."
tags: ["service", "observability", "logging", "tracing", "ingress", "proc", "sdk", "testing"]
keywords: ["request id", "X-Request-ID", "trace", "log line", "log_format", "BundleContextFilter", "request_trace", "bind_trace", "trace_headers", "KDCUBE_TRACE_", "slow request", "slow_request_sec", "event loop lag", "loop_lag_warn_sec", "re-queue", "sandbox", "MCP", "scenario test evidence"]
see_also:
  - repo:kdcube-ai-app/app/ai-app/docs/service/README-monitoring-observability.md
  - repo:kdcube-ai-app/app/ai-app/docs/exec/exec-logging-error-propagation-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/build/how-to-write-bundle-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/build/how-to-test-bundle-README.md
---
# Request Tracing

Every request that enters KDCube gets one **request id**. The id travels with
the work the request causes, through the task queue, a re-queue after a lost
worker, the worker that runs the turn, the code sandbox, MCP calls and calls
between KDCube services. Every log line written along the way carries it,
together with who and what the request belongs to. Given one id you can
collect the whole story of a request from every service's logs.

## 1. What a request carries

| Field | Meaning | Where it comes from |
| --- | --- | --- |
| `request_id` | the request | the caller's `X-Request-ID`, or minted at the entry point |
| `tenant`, `project` | the deployment scope | ingress, the task payload |
| `user_id` | the signed-in user: the platform's user id (the session's `user_id`, not its email field) | the session |
| `session_id` | the browser or client session | the session |
| `conversation_id`, `turn_id` | the conversation and the turn | the message, the task payload |
| `task_id` | the queued unit of work | minted by ingress when it queues the task |
| `bundle_id` | the app that runs the work | the task payload, the app route |

A field that is not known yet (for example `turn_id` on an authentication
log line) is printed as nothing in the default line and as `-` when you name
the field in a custom format.

## 2. Where the id comes from

| Entry point | The id |
| --- | --- |
| Any HTTP request to ingress, proc or the knowledge-base API (REST, SSE, app operations, MCP) | the request's `X-Request-ID` header when it is well formed, otherwise a new one. **It is returned in the `X-Request-ID` response header**, which CORS exposes, so a cross-origin browser client can read it too. A response a shared cache may store (`Cache-Control` with `public` or `s-maxage`, without `private` or `no-store`, such as a public site's build file) omits the header, because a cache would replay one request's id to everyone; the id is still in that request's log lines. An error response marked `Cache-Control: no-store`, such as each of the gateway's refusals (`401`, `403`, `429`, `503`), omits it too: an edge may replay such an error anyway (CloudFront keeps a `503` for its error-caching TTL whatever its `Cache-Control`). A caller that needs to find a refused request sends its own `X-Request-ID`. Other errors, such as an unhandled `500`, keep the header. |
| A Socket.IO event (`chat_message`, `conv_status.get`) | a well-formed `request_id` field in the event payload, otherwise a new one |
| An app operation, Data Bus message or scheduled job | the id of the request that published or started it (a supplied id only when well formed); otherwise a new one, minted when the worker binds its work |

**Well formed** means 1 to 128 characters of letters, digits and `. _ : -`,
starting with a letter or digit. Anything else (spaces, quotes, line breaks,
longer values) is replaced by a new id and never written to a log line or a
header, so a caller cannot inject text into logs. The same check runs again wherever an id is
read back from a task payload or a Data Bus message, and the other trace
fields lose control characters and are cut to 256 characters, so no carried
value can forge or split a log line. A UUID, or a test run id
such as `run-20261202.step-3`, is fine.

### Browser Origin on chat and Data Bus sockets

The socket transport checks the browser's `Origin` during polling and WebSocket
handshakes. The socket connect handler applies the same policy before authentication.
An explicit `cors.allow_origins` list admits its exact origins. When the list is
unset, empty, or includes `*`, the socket accepts only the gateway origin (scheme,
host and port). Proxies must preserve the public `Host` and set `X-Forwarded-Proto`
to the public scheme. A handshake without `Origin` proceeds to socket authentication.

## 3. How it travels

```text
client ── X-Request-ID ──▶ ingress ──▶ task payload (Redis queue) ──▶ proc worker
   ▲                          │              │  request.request_id         │
   └── X-Request-ID ◀─────────┘              │  re-queue keeps the payload │
                                             ▼                             ├──▶ code sandbox (KDCUBE_TRACE_* env)
                                      the same id after a lost worker      ├──▶ MCP over HTTP (X-Request-ID)
                                                                           ├──▶ Node sidecar (X-Request-ID)
                                                                           └──▶ Connection Hub admission (X-Request-ID)
```

- **Ingress** binds the id for everything the request runs, authentication and
  rejections included, and adds the user and session once the session is
  known. The gateway's and accounting's request context and an app operation
  started over HTTP use the same validated id, never the raw header. A chat message also binds its conversation, turn and task.
- **The queue.** The id is `request.request_id` of the task payload. A task
  re-queued after a stale claim is the same payload, so it keeps the same id,
  turn and task.
- **The worker** binds the payload's fields while it runs the task
  (`bind_current_request_context`), so every log line of the turn, including
  the app's own code, carries them.
- **The code sandbox** receives the fields as `KDCUBE_TRACE_*` environment
  variables (local, Docker and split-container modes) and binds them when it
  configures logging, so the supervisor's and the executor's log lines carry
  the same id.
  The program's own output (`user.log`, which goes back to the agent) keeps
  its plain format by default: every record carries the trace fields, so a
  `log_format` that names them shows them there too, but by default the ids
  stay in the runtime logs, not in the program's output.
- **MCP over HTTP (SSE, Streamable HTTP)** and the **Node sidecar** receive
  `X-Request-ID`. A KDCube app's own MCP endpoint is served by proc, so its
  log lines join the trace. The MCP call's per-call invocation id is separate
  and unchanged.
- **Not carried yet:** stdio MCP servers (their environment is not changed),
  the distributed (remote) code execution path, and outgoing HTTP calls an
  app makes itself unless it adds the header (see section 6).

## 4. The log line

The default format prints the app and the trace after the level:

```text
2026-12-02 19:40:11,208 - agent.runtime - INFO - [bundle=demo.app] - [req=run-20261202.step-3 user=8f2c… session=4b1e… conv=c-77 turn=t-12 task=9a0d…] - tool call finished
```

Outside a request both segments are empty, so service logs keep their plain
shape.

**The format is a descriptor property**, per service, in `assembly.yaml`:

```yaml
platform:
  services:
    proc:
      log:
        log_level: INFO
        # Optional. Python logging format; omit it for the default above.
        log_format: "%(asctime)s %(levelname)s %(name)s req=%(request_id)s user=%(user_id)s turn=%(turn_id)s %(message)s"
        # Optional diagnostics, in seconds; 0 turns each off (see "Where a
        # slow request spent its time" below).
        slow_request_sec: 1.0
        loop_lag_warn_sec: 0.5
```

Every record carries `request_id`, `user_id`, `session_id`, `tenant`,
`project`, `conversation_id`, `turn_id`, `task_id` and `bundle_id`, plus the
preformatted `bundle_segment` and `trace_segment`, so a custom format can use
any of them, for example a JSON line for a log collector:

```yaml
log_format: '{"ts":"%(asctime)s","level":"%(levelname)s","logger":"%(name)s","request_id":"%(request_id)s","user_id":"%(user_id)s","conversation_id":"%(conversation_id)s","turn_id":"%(turn_id)s","task_id":"%(task_id)s","msg":"%(message)s"}'
```

(The message itself is not JSON-escaped by Python's formatter; a collector
that needs strict JSON should parse the fixed fields and treat `msg` as the
rest of the line.)

## 5. Finding one request

```bash
# Local runtime: every service at once
RID=run-20261202.step-3
docker compose -p <project> logs --no-color | grep -F "req=$RID"
# or the service log files
grep -rF "req=$RID" <workdir>/logs
```

In CloudWatch Logs Insights, across the ingress and proc log groups:

```text
fields @timestamp, @logStream, @message
| filter @message like /req=run-20261202.step-3/
| sort @timestamp asc
```

Start from the id the client got back in `X-Request-ID`. If the request was
queued, the worker's lines also show its `task=` and `turn=`; searching by
those finds related lines that ran under a later request, such as a resumed
turn.

### Where a slow request spent its time

A client can wait for a response for two reasons: the request's own work was
slow, or the worker's event loop was busy with something else and could not
start the request yet. Two log lines tell them apart.

- **`Slow request`** (logger `kdcube.request.timing`, every service that runs
  the request trace middleware). One line for a request whose response
  started `log.slow_request_sec` seconds or more after the request reached
  the service (default 1), or that ended without a response after that long.
  It carries the request's `req=` like every other line, and gives the method,
  the path without its query string, the status, `to_response_start` and
  `total`. A streaming response that starts quickly is not slow, however long
  it runs. Set it to 0 to turn the line off.
- **`Event loop lag`** (logger `kdcube.loop_lag`, chat-proc). A sampler wakes
  every 0.25 s and logs a warning when it wakes `log.loop_lag_warn_sec`
  seconds or more late (default 0.5). That is time during which no request on
  that worker could start or continue. Set it to 0 to turn the sampler off.

**A client that went away is not a server error.** When a client gives up
while its request still waits (for example an MCP call queued behind the
integrations limit) and the handler then reads the body, Starlette raises
`ClientDisconnect`. The request trace middleware records it as a client
disconnect: one info line on `kdcube.request` ("Client disconnected before the
response") and status `499` ("client closed request", as proxies record it) in
the `Slow request` line. It does this before any handler of the service's own,
so a catch-all `Exception` handler doesn't turn it into a `500`. A run of `499`s
with a long `to_response_start` means clients timed out waiting; look at what
held the requests, not at the handler.

Compare them with the request time the proxy in front of the service records
(nginx `$request_time`):

| The proxy | `Slow request` | `Event loop lag` | Where the time went |
| --- | --- | --- | --- |
| slow | the same time | none | the request's own work |
| slow | short or absent | warnings at that moment | waiting for a busy loop |
| slow | short or absent | none | before the service: the network, the proxy, or the server's accept queue |

**`Slow request phases`** (logger `kdcube.request.timing`, chat-proc) splits a slow app operation or CSRF-token
request further. It is logged under the same threshold, with the same `req=`, and only for a direct request (a
nested call between apps keeps its own `[call_bundle_op.peer]` line):

```text
Slow request phases: kind=operation bundle=<app> operation=<alias> before_ms=… secrets_ms=… spec_ms=…
  instance_ms=… prep_ms=… handler_ms=… total_ms=… outcome=ok
Slow request phases: kind=csrf bundle=<app> operation=<alias> before_ms=… secrets_ms=… spec_ms=…
  instance_ms=… props_ms=… mint_ms=… total_ms=… outcome=ok
```

- `before_ms` is the time from the request's arrival (the trace middleware's mark) to the handler's start:
  authentication, reading the body, and any wait for the event loop.
- Each phase is the time since the previous one ended:
  - `secrets` is the configuration's secrets;
  - `spec` is the app's spec;
  - `instance` is the app's entrypoint for this request;
  - `prep` and `handler` are the operation's preparation and its handler;
  - `props` and `mint` are the app's props and the token.
- A phase the request did not reach is `-1`. `outcome` is `ok`, `http_<status>` or `error`.

Read together: a large `before_ms` with no `Event loop lag` points at authentication; a large `instance_ms` points
at building the app for the request; a large `handler_ms` points at the app's own code.

## 6. For app writers: keeping your code traceable

Code that runs inside a request (an app's turn, an operation, a widget API, a
Data Bus handler, a scheduled job) is already traced: you do nothing for the
ids to appear. Keep it that way:

1. **Log through `logging`**, with a module logger
   (`logger = logging.getLogger(__name__)`). `print()` output carries no trace.
2. **asyncio tasks keep the trace** (they copy the current context).
   **Threads and executors do not.** Carry it explicitly:

   ```python
   import contextvars
   ctx = contextvars.copy_context()
   await loop.run_in_executor(None, ctx.run, blocking_fn, arg)
   ```

   or bind it in the thread:

   ```python
   from kdcube_ai_app.apps.utils.request_trace import bind_trace, current_trace

   fields = current_trace()            # in the request
   def work():
       with bind_trace(**fields):      # in the thread
           ...
   ```

3. **Outgoing HTTP calls** to services you own should carry the id:

   ```python
   from kdcube_ai_app.apps.utils.request_trace import trace_headers

   await client.post(url, json=body, headers=trace_headers({"Authorization": token}))
   ```

4. **A child process** you start yourself gets the trace through its
   environment: `env.update(trace_env())` in the parent; the child binds it
   when it calls `configure_logging()`, or with `bind_trace_from_env()`.
5. **Work that starts outside a request** (your own background loop) should
   bind a fresh id per unit of work, so its lines can be grouped:

   ```python
   from kdcube_ai_app.apps.utils.request_trace import bind_trace, new_request_id

   with bind_trace(request_id=new_request_id()):
       await handle(item)
   ```

6. **Never put secrets or personal data into trace fields.** Do not bind
   emails, names or tokens.

The helpers live in `kdcube_ai_app.apps.utils.request_trace`:
`current_trace`, `current_request_id`, `bind_trace`, `update_trace`,
`trace_headers`, `trace_env`, `bind_trace_from_env`, `new_request_id`,
`normalize_request_id`, `REQUEST_ID_HEADER`.

## 7. For tests: a trace per step as evidence

A scenario or AI test can make every step traceable end to end:

1. **Send your own id** per step: `X-Request-ID: <run id>.<step>` on HTTP, or
   `request_id` in a Socket.IO event payload.
2. **Read it back** from the response's `X-Request-ID` (HTTP), and keep it
   with the step's result.
3. **Collect the evidence**: the log lines of that id from every service
   (section 5), attached to the step. A failed step then shows exactly what
   ingress, the worker, the sandbox and the app did for it.

## 8. Code

| Piece | Path |
| --- | --- |
| The trace context and helpers | `kdcube_ai_app/apps/utils/request_trace.py` |
| The ingress and proc HTTP middleware, and the slow-request line | `kdcube_ai_app/apps/middleware/request_trace.py` |
| The event-loop lag sampler (started by chat-proc) | `kdcube_ai_app/apps/utils/loop_lag.py` |
| The log filter and default format | `kdcube_ai_app/apps/utils/logging_config.py` |
| Binding a task payload | `kdcube_ai_app/apps/chat/sdk/runtime/comm_ctx.py` (`bind_current_request_context`) |
| Tests | `kdcube_ai_app/apps/chat/tests/test_request_trace.py`, `kdcube_ai_app/apps/chat/tests/test_request_timing.py` |
