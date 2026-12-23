---
id: repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/bundle-interfaces-README.md
title: "Bundle Interfaces"
summary: "Bundle-facing interface surface: communicator streams, Data Bus handlers, background jobs, operations, widgets, panels, artifacts, and other bundle-visible interfaces exposed by the platform runtime."
tags: ["sdk", "bundle", "interfaces", "streaming", "sse", "widgets", "operations", "communicator", "knowledge", "background-jobs", "data-bus"]
keywords: ["communicator interface", "data bus handler interface", "background job interface", "on_job interface", "operations interface", "widget and panel interface", "artifact surface", "bundle visible runtime interfaces", "streaming and interaction surfaces", "knowledge and attachment surfaces"]
updated_at: 2026-06-23
see_also:
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/surfaces/as-provider-surfaces-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/surfaces/as-consumer-surfaces-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/solutions/ecosystem-component/components-ecosystem-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/solutions/ecosystem-component/ecosystem-component-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/namespace-services/providers-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/namespace-services/clients-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/service/comm/bus-routing-and-partitioning-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/bundle-developer-guide-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/bundle-runtime-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/bundle-properties-and-secrets-lifecycle-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/bundle-delivery-and-update-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/bundle-venv-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/bundle-index-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/bundle-transports-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/auth-bundle-federated-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/service/comm/client-transport-protocols-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/solutions/chat/chat-stream-events-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/service/streams/background-jobs-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/service/comm/data-bus-README.md
---
# Bundle Interfaces (Streaming + Widgets + Operations)

This doc describes how a bundle connects to clients:
- **Streaming** via SSE/Socket.IO through the async communicator
- **Data Bus** handlers for durable, bundle-owned non-conversation messages
- **Widgets + React panels** returned by bundles
- **Operations API** to invoke bundle methods over REST
- **Named Service Provider / Client surfaces** for namespace-owned objects,
  ReAct materialization, scene object actions, and pinboard integration
- **Background jobs** claimed by proc from Redis Streams and handled by `@on_job`
- **Artifacts & attachments** surfaced in the timeline and chat stream events
- **Execution boundaries** when selected helper functions run through `@venv(...)`

For the higher-level transport map, including how `@mcp(...)` and Data Bus fit
beside REST/widget/browser routes, use
[bundle-transports-README.md](bundle-transports-README.md).

For the full ecosystem map that connects bundle interfaces to scene, ReAct,
Pinboard, chat, Event Bus, Data Bus, and named-service providers, use
[Components Ecosystem Architecture](../solutions/ecosystem-component/components-ecosystem-README.md).

```mermaid
graph LR
  UI[Client UI] -->|SSE/Socket.IO| ING[Ingress]
  ING -->|enqueue task| PROC[Processor]
  PROC -->|load bundle| BUNDLE[Bundle Entrypoint]
  BUNDLE -->|stream events| COMM[Communicator]
  COMM -->|SSE/Socket.IO| UI

  UI -->|"iframe widget"| WIDGET["Bundle Widget (TSX/HTML)"]
  WIDGET -->|"POST /api/integrations/bundles/.../{bundle_id}/operations/{op}"| OPS["Integrations API"]
  OPS -->|invoke workflow op| BUNDLE
  WIDGET -->|"Socket.IO data_bus.publish"| DBUS["Data Bus Redis Stream"]
  DBUS -->|"managed worker"| BUNDLE

  CRON["@cron due scan"] -->|enqueue ready job| JOBS["Redis background job stream"]
  JOBS -->|claim fairly| PROC
  PROC -->|"operation=__kdcube_on_job__"| BUNDLE

  UI -->|React panel def| PANEL[Bundle App: ai_bundles / svc_gateway]
  PANEL -->|fetch data| OPS
```

---

## 0) Streaming interface (SSE / Socket.IO)

Bundles stream output through the platform communicator. Clients receive events over:
- SSE (`/sse/*`)
- Socket.IO (`/socket.io`)

Docs:
- client request contract:
  [client-transport-protocols-README.md](../../service/comm/client-transport-protocols-README.md)
- Chat stream events: [chat-stream-events-README.md](../solutions/chat/chat-stream-events-README.md)
- Comm system: `docs/service/comm/README-comm.md`

The communicator is **asynchronous**: bundle execution and streaming can happen on
separate workers and still route events back to the active client channel.

Targeting model:

- if communicator has a peer target (`target_sid` / connected stream id), one
  exact SSE or Socket.IO peer receives the event
- otherwise the event is broadcast to all peers connected on that session

Common stream payloads:
- `delta` (token streams)
- `step` (progress events)
- `event` (custom widgets)
- `followups` (suggested actions)
- `citations` (sources)

See:
- [chat-stream-events-README.md](../solutions/chat/chat-stream-events-README.md)

### Concrete bundle-to-client examples

Main answer text:

```python
await self.comm.delta(
    text="Here is the answer.",
    index=0,
    marker="answer",
    agent="answer.generator",
)
```

Structured subsystem payload:

```python
await self.comm.delta(
    text='{"status":"running","progress":42}',
    index=0,
    marker="subsystem",
    agent="tool.exec",
    sub_type="code_exec.status",
    format="json",
    artifact_name="code_exec.status",
)
```

Canvas payload:

```python
await self.comm.delta(
    text='{"type":"chart","data":{"points":[1,2,3]}}',
    index=0,
    marker="canvas",
    agent="viz",
    format="json",
    artifact_name="canvas.chart.v1",
    title="Chart",
)
```

Custom typed semantic event:

```python
await self.comm.event(
    type="bundle.preferences.updated",
    step="preferences.updated",
    status="completed",
    title="Preferences updated",
    data={"keys": ["city", "diet"]},
    agent="preferences",
)
```

Client rule:

- built-in markers and built-in event families are already understood by the
  platform client
- custom markers or custom event types are allowed, but client code must opt in
  to render them specially

Important for `@venv(...)` helpers:
- the subprocess venv does not own the SSE/Socket.IO stream
- communicator use should stay in proc
- if a venv-backed job needs progress, emit step/delta events in proc before or after the call, or split the work into multiple proc-orchestrated calls
- the venv child does **not** receive proc-bound runtime bindings such as communicator instances, request context helpers, tool bindings, KV cache bindings, or DB/Redis clients

Important for bundle REST/public API methods:
- proc binds the request communicator into runtime context for the duration of the call
- proc does not pass a separate `communicator=` kwarg to bundle API methods by default
- use `self.comm` / `self.comm_context` in `BaseEntrypoint`-style bundles
- otherwise use:
  - `kdcube_ai_app.apps.chat.sdk.runtime.comm_ctx.get_current_comm()`
  - `kdcube_ai_app.apps.chat.sdk.runtime.comm_ctx.get_current_request_context()`
  - `kdcube_ai_app.apps.chat.sdk.runtime.comm_ctx.get_current_user_identity()`

---

## Durable Data Bus interface (`@data_bus_handler`)

Data Bus handlers are the bundle-facing interface for durable non-chat domain
messages. Use them when a widget or service needs to mutate bundle-owned state
without creating a conversation turn.

Typical flow:

```mermaid
flowchart LR
    UI["Widget / service"] --> SIO["Socket.IO data_bus.publish"]
    SIO --> V["validate bundle + subject visibility"]
    V --> X["XADD bundle Data Bus stream"]
    X --> W["processor-owned Data Bus worker"]
    W --> H["@data_bus_handler(ctx, message)"]
    H --> STORE["bundle-owned durable storage"]
    H --> REPLY["optional ctx.reply.* via comm"]
```

Minimal handler:

```python
from kdcube_ai_app.apps.chat.sdk.data_bus import data_bus_handler

@data_bus_handler(
    subject="task_tracker.canvas.patch",
    partition_by="object_ref",
    ordering="serial_per_partition",
    idempotency="required",
)
async def handle_canvas_patch(self, ctx, message):
    result = await self.canvas.apply_patch(message.payload)
    await ctx.reply.ok({"revision": result.revision})
    return {"status": "ok", "data": {"revision": result.revision}}
```

Rules:

- `messages[]` are accepted through Socket.IO `data_bus.publish`
- clients without a platform browser session can connect with a scoped
  federated token claimed through a bundle public API
- accepted messages are written to a bundle-scoped Redis Stream
- proc owns worker lifecycle, retry, result stream, DLQ, and clean shutdown
- bundles register handlers by subject; they do not start Redis consumers
- use `idempotency="required"` for mutations
- use `partition_by="object_ref"` and `ordering="serial_per_partition"` for
  shared objects that must not be processed concurrently
- handler replies are optional client delivery through comm; durable truth is
  the bundle's storage mutation

Data Bus messages stay outside `chat_message`, `/sse/chat`,
`external_events[]`, and ReAct timelines unless bundle code explicitly bridges
a handled message into conversation ingress.

Routing model:

| Surface | Route key | Partition key | Handler |
| --- | --- | --- | --- |
| Conversation event bus | `target.agent_id` / `external_events[].agent_id` | conversation event lane | one `@on_reactive_event` method |
| Data Bus | `messages[].subject` | optional `messages[].object_ref` | one `@data_bus_handler(...)` per subject |

Use `agent_id` to choose an internal conversation agent. Use Data Bus `subject`
to choose a durable domain-message handler. Use `object_ref` only when the
handler needs serialized work for one durable object.

See:

- [Data Bus](../../service/comm/data-bus-README.md)
- [Bus Routing And Partitioning](../../service/comm/bus-routing-and-partitioning-README.md)
- [Bundle Federated Auth For Data Bus](auth-bundle-federated-README.md)
- [Client Transport Protocols: Data Bus Contract](../../service/comm/client-transport-protocols-README.md#7-data-bus-contract)
- [bundle-platform-integration-README.md#110-data_bus_handler](bundle-platform-integration-README.md#110-data_bus_handler)

---

## 1) Background job interface (`@on_job`)

`@on_job` is the bundle entrypoint for ready background jobs. It is not a
browser route, public webhook, widget operation, or chat ingress endpoint.

Typical flow:

```mermaid
flowchart LR
    S["@cron / API / subsystem"] --> R["create domain record"]
    R --> Q["enqueue Redis Stream job"]
    Q --> P["processor claims fairly"]
    P --> C["build comm_context"]
    C --> J["@on_job(job=...)"]
    J --> U["update bundle-owned result/status"]
```

Rules:

- declare at most one `@on_job` method per bundle
- define it as `async def`
- receive a job envelope with platform routing fields plus bundle-owned
  `work_kind`, `source`, `metadata`, and `payload`
- if the bundle derives from SDK mixins that can handle their own background
  work, call `await super().handle_job(**kwargs)` first and return when it says
  `handled=true`
- use the reserved `bundle_call_context` for metadata that nested tools or
  external runtimes must inherit, such as task id, execution id, or a compact
  task definition
- validate `work_kind` inside the bundle
- load durable bundle-owned records by id from `payload`
- update execution/status/result records in bundle storage
- assume retry is possible until the stream message is acknowledged

Example:

```python
from kdcube_ai_app.infra.plugin.bundle_loader import on_job

class MyBundle(BaseEntrypoint):
    @on_job
    async def on_job(self, job: dict, **kwargs) -> dict:
        handled = await super().handle_job(job=job, **kwargs)
        if handled.get("handled"):
            return handled

        work_kind = job.get("work_kind")
        payload = job.get("payload") or {}
        if work_kind == "task.execution.due":
            return await self.tasks.run_execution(payload["task_id"], payload["execution_id"])
        return {"ok": False, "error": {"code": "unsupported_job"}}
```

Use `@cron(...)` only to discover due work. Use `@on_job` to run the ready work
after it has been enqueued and claimed by the processor.

Mixin rule:

- mixins must expose normal dispatch helpers such as `handle_job(...)`
- mixins must not add their own decorated `@on_job` method
- the bundle owns the single decorated `@on_job` method and dispatches by
  `work_kind`

See:

- [background-jobs-README.md](../../service/streams/background-jobs-README.md)

---

## 2) Exposing a widget from a bundle

Bundles can expose a widget by implementing an entrypoint method that returns a list of HTML strings. The SDK embeds the widget in an iframe on the client.

Preferred pattern now:
- decorate the widget method with `@ui_widget(alias=..., icon=..., user_types=..., roles=...)`
- if the same method is also called through the integrations operations route,
  add `@api(alias=..., route="operations", ...)` on that method too
- prefer a provider-aware icon map such as `icon={"tailwind": "...", "lucide": "SlidersHorizontal"}`
- let the platform discover it through:
  - `GET /api/integrations/bundles/{tenant}/{project}/{bundle_id}/widgets`
  - `GET /api/integrations/bundles/{tenant}/{project}/{bundle_id}/widgets/{alias}`

Widget fetching and widget operation calls are separate interface surfaces:
- `@ui_widget(...)` makes the widget discoverable/fetchable through `/widgets`
- `@api(..., route="operations")` makes the method callable through `/operations`
- undecorated same-name methods are not part of the HTTP contract

Example pattern (see `kdcube_ai_app/apps/chat/proc/rest/integrations/AIBundleDashboard.tsx` for a widget):
- Resolve bundle root from `ai_bundle_spec`.
- Load a TSX/HTML asset from bundle resources.
- Use `ClientSideTSXTranspiler` to compile TSX into HTML.

```python
from kdcube_ai_app.infra.plugin.bundle_loader import ui_widget
from kdcube_ai_app.apps.chat.sdk.viz.tsx_transpiler import ClientSideTSXTranspiler

class MyEntrypoint(BaseEntrypoint):
    @ui_widget(alias="price_model", user_types=("registered",))
    def price_model(self, user_id: Optional[str] = None, **kwargs):
        bundle_root = self._bundle_root()
        if not bundle_root:
            return ["<p>No price model.</p>"]

        dashboard_path = self.configuration.get("subsystems").get("price-model").get("dashboard")
        with open(os.path.join(bundle_root, dashboard_path), "r", encoding="utf-8") as f:
            content = f.read()
        html = ClientSideTSXTranspiler().tsx_to_html(content, title="Price Model")
        return [html]
```

## 3) Widget config in bundle configuration

Widgets are typically declared in the bundle configuration to map a subsystem key to a TSX asset:

```python
@property
def configuration(self):
    return {
        "subsystems": {
            "ai-bundles": {"dashboard": "service/integrations/AIBundleDashboard.tsx"},
            "price-model": {"dashboard": "service/price/PriceModel.tsx"},
        }
    }
```

This allows the entrypoint to locate widget resources relative to the bundle root.

## 4) Auth + backend calls from widgets

Widgets use a configuration handshake (see `ConversationBrowser.tsx` and `AIBundleDashboard.tsx`) to receive:
- `baseUrl`
- `accessToken` / `idToken`
- `idTokenHeader`
- default tenant/project

From the widget, build API URLs as:

```
${baseUrl}/api/...
```

and attach auth headers. This ensures cookies or tokens are applied correctly in the iframe.

The important integration rule is:
- the widget must follow the real platform request contract exactly
- do not invent an ad hoc widget-to-bundle transport
- if the widget calls bundle or platform REST, it must use the real integrations
  request shape and the real auth/config handshake

Reference examples:
- `src/kdcube-ai-app/kdcube_ai_app/apps/chat/proc/rest/integrations/AIBundleDashboard.tsx`
- `repo:applications/kdcube-docs/journal/26/03/widgets/App.tsx`
- `src/kdcube-ai-app/kdcube_ai_app/apps/chat/sdk/examples/bundles/workspace@2026-03-31-13-36/ui/PreferencesBrowser.tsx`

This is not bundle-specific magic. Widget/frontend code is regular platform
client code and should follow:

- [client-transport-protocols-README.md](../../service/comm/client-transport-protocols-README.md)
- [chat-stream-events-README.md](../solutions/chat/chat-stream-events-README.md)

## 5) Bundle operations endpoint (loop-back)

Widgets can call bundle-defined operations via the integrations endpoint:

```
GET  /api/integrations/bundles/{tenant}/{project}/{bundle_id}/operations/{op}
POST /api/integrations/bundles/{tenant}/{project}/{bundle_id}/operations/{op}
GET  /api/integrations/bundles/{tenant}/{project}/{bundle_id}/public/{op}
POST /api/integrations/bundles/{tenant}/{project}/{bundle_id}/public/{op}
```

The `{op}` is the declared operation alias.

Current rule:
- `/operations/{op}` resolves only methods decorated with
  `@api(..., route="operations")`
- `/public/{op}` resolves only methods decorated with
  `@api(..., route="public")`
- `route` defaults to `"operations"` when omitted
- `route="public"` is public at the proc routing layer by default
- public route handlers that require provider proofs, header secrets, Telegram
  `initData`, OAuth state, or webhook signatures must validate that material in
  the bundle handler or delegate to the relevant SDK helper
- descriptor policy under `surfaces.as_provider.<surface>.auth` is the platform
  security boundary for required authority/grants
- undecorated same-name methods are not invokable through HTTP

Use the Connection Hub SDK/operations for federated token claims when a
bundle-validated client needs a short-lived token for Socket.IO Data Bus.

Bundle operations may call helpers marked with `@venv(...)`, but the HTTP contract still belongs to proc:
- request parsing, auth, and route dispatch stay in proc
- the decorated helper receives serialized arguments and returns serialized output
- the cached venv is per bundle id and is rebuilt only when that helper's referenced `requirements.txt` content changes
- live request-bound objects such as communicator instances, DB pools, Redis clients, or framework request objects must not cross the `@venv(...)` boundary
- proc-only bundle/runtime bindings such as `get_current_comm()`, `get_current_request_context()`, `TOOL_SUBSYSTEM`, `COMMUNICATOR`, `KV_CACHE`, and `CTX_CLIENT` are not provided inside the venv child
- normal bundle code reload is still a separate step; changing Python source does not by itself rebuild the cached venv

For the proc-side reload sequence and the Bundle Admin equivalent, see
[KDCube CLI / Bundle Reload Flow](../../service/cicd/cli-README.md#bundle-reload-flow).

Preferred rule:
- bundle-specific clients and widgets should use the explicit `/{bundle_id}/operations/{op}` route
- generic platform callers may still use the legacy route without `bundle_id`

Legacy route:

```
POST /api/integrations/bundles/{tenant}/{project}/operations/{op}
```

When that legacy route is used:
- body `bundle_id` is honored if provided
- otherwise proc resolves the current default bundle id

Current POST body shape:

```json
{
  "conversation_id": null,
  "config_request": null,
  "data": {
    "some_param": "value"
  }
}
```

`data` is forwarded into the bundle method as kwargs.

Example:
- widget sends:

```json
{
  "data": {
    "recency": 10,
    "kwords": "timezone email"
  }
}
```

- bundle operation receives:

```python
async def preferences_exec_report(self, recency: int = 10, kwords: str = "", **kwargs):
    ...
```

### Operations only other apps may call (`peer_callers`, `peer_callers_config`)

An operation can be closed to direct HTTP and MCP requests and opened only to
named applications calling it through a platform peer call (the local
operation bridge, or the REST and MCP peer callers):

```python
# Fixed in code: only Connection Hub may call it.
@api(alias="project_authorize_decide", peer_callers=("connection-hub@1-0",))
async def project_authorize_decide(self, **kwargs): ...

# Named by the deployment: the apps listed at this props path may call it.
@api(alias="transcription_done", peer_callers_config="hooks.transcription_done.peer_callers")
async def transcription_done(self, **kwargs): ...
```

```yaml
# the application's props (bundles.yaml or bundle props)
hooks:
  transcription_done:
    peer_callers: ["problem-board@1-0"]
```

- Any other caller, and every direct request, is refused before the method
  runs with HTTP 403 `{"code": "bundle_operation_caller_not_allowed", "caller":
  "<caller app id>"}`, or `BundleOperationCallerNotAllowed` on the local
  bridge.
- An operation that declares `peer_callers_config` is peer-only even when the
  props value is missing, empty or not a list of application ids: nobody may
  call it then (fail closed). An invalid value is logged.
- With both, the allowed callers are the literal list plus the configured
  list. Props add callers only to an operation whose code declared
  `peer_callers_config`; they cannot widen a literal-only `peer_callers`.
- The props are read on every call, so a change applies on the next call
  after the props reload.
- The target reads its immediate caller with `current_peer_caller_bundle_id()`.
  See [Peer Caller Identity And `peer_callers`](../../runtime/cross-app-surface-interoperability-README.md#peer-caller-identity-and-peer_callers)
  for the threat model.

### Operations another app proves with its own signature (`caller_proof="service"`)

An operation that authenticates its caller itself, from a signature in its own
body, can say so:

```python
@api(method="POST", alias="authority_read", route="public", caller_proof="service")
async def authority_read(self, data=None, **kwargs): ...
```

A platform peer call to it is then made as the calling app, not as the person
or agent whose request happens to surround it. The surrounding Card is not
checked, and the target sees no user, roles, permissions, session or request
from that call.

- The operation **must verify the signature itself, and use each one once**.
  The platform doesn't check it. The route is public, so anyone can already
  reach the operation directly; the declaration adds no new way in.
- It is allowed only on `route="public"`, and never with `user_types`, `roles`
  or their `_config` forms. An app that declares it elsewhere fails to load,
  naming the operation.
- Direct HTTP requests to the operation behave as before.
- In an app kept as one shared instance (`singleton: true`), the instance gets
  its own request context back when the call ends, as after any call between
  two apps. The app must be built on `BaseEntrypoint` for that. Such an
  operation must not return a stream there: its chunks are read after the call
  has ended, under the surrounding person's context.
- A platform version that doesn't know the argument can't load an app that
  uses it. Deploy the platform first, then the app; go back in the opposite
  order.

Use it when the call must work while the surrounding Card can't be read, for
example inside a change to that very Card. Leave every other operation as it
is. See [Calls An App Makes As Itself](../../runtime/cross-app-surface-interoperability-README.md#calls-an-app-makes-as-itself).

### File uploads (multipart) into an operation

A POST operation also accepts `multipart/form-data`. The ingress parses the
form itself; the bundle never touches raw multipart:

- a form field named `payload` carries the full JSON envelope, such as
  `{"conversation_id":"conv-1","data":{"title":"Report"}}`. When it is
  omitted, `data` carries only the operation's JSON data object; optional
  `conversation_id`, `bundle_id` and JSON `config_request` use separate fields;
- every file part becomes a `BundleUploadedFile` (`filename`, `content_type`,
  `content: bytes`, `field_name`) and the list is delivered to the operation
  as `uploaded_files`.

```bash
curl -X POST .../operations/reading_admin_upload_issue \
  -H "Authorization: Bearer $TOKEN" \
  -F 'data={"channel":"industry","title":"..."};type=application/json' \
  -F 'social_preview=@social-preview.png;type=image/png'
```

```python
@api(method="POST", alias="reading_admin_upload_issue", route="operations")
async def reading_admin_upload_issue(self, data=None, **kwargs):
    payload = _operation_payload(data, kwargs)
    uploaded = list(payload.get("uploaded_files") or kwargs.get("uploaded_files") or [])
    for part in uploaded:            # BundleUploadedFile
        part.filename, part.content_type, part.content  # bytes are in memory
```

Notes:

- the JSON and multipart forms are interchangeable per request — a client
  sends multipart only when it has files to attach;
- parts are buffered in memory; this lane is for documents and images, not
  large media (use hosted-file upload slots for those — see
  [Files, attachments, and citations](#8-files-attachments-and-citations));
- the operation owns validation: filter by `content_type`/`filename` and
  ignore parts it did not ask for.

The operation envelope must be a JSON object. A zero-length or whitespace-only
JSON request body represents an empty envelope. Invalid JSON, non-object
envelopes, invalid envelope fields and malformed multipart metadata return
HTTP `400` with `detail.code` equal to `invalid_bundle_request`. The error
response has a fixed message and does not include submitted values or the
Pydantic validation report. This applies to public operations (including
trailing paths), authenticated operations and default-app operations.
Multipart metadata is validated before file contents are copied into
`BundleUploadedFile` objects; normal multipart buffering still applies.

For an operation that reads a raw file from its `Request`, send the outer
HTTP request as `Content-Type: application/octet-stream`, including when the
file itself contains JSON. The generic parser interprets `application/json`
and `application/*+json` as an operation envelope. A JSON file may also be
sent as a multipart file part with `application/json`: the outer request then
uses `multipart/form-data`, so file bytes remain separate from envelope
metadata. The operation owns raw-body parsing and its file metadata contract.

Example declaration:

```python
from kdcube_ai_app.infra.plugin.bundle_loader import api, ui_widget

class MyEntrypoint(BaseEntrypoint):
    @ui_widget(alias="preferences_exec_report", user_types=("registered",))
    @api(alias="preferences_exec_report", route="operations", user_types=("registered",))
    async def preferences_exec_report(self, recency: int = 10, kwords: str = "", **kwargs):
        ...
```

Use the visibility selectors like this:

- `user_types=(...)`
  - inferred internal user types such as `registered`, `paid`, `privileged`, `anonymous`
- `roles=(...)`
  - raw external auth roles such as `kdcube:role:super-admin`
- if both are provided, both conditions must match

This allows UI → backend → bundle round-trips without exposing a separate service.

Recommended pattern for dependency-heavy operations:

```python
from kdcube_ai_app.infra.plugin.bundle_loader import api, venv

@venv(requirements="requirements.txt")
def _build_sheet_snapshot(payload: dict) -> dict:
    ...

class MyEntrypoint(BaseEntrypoint):
    @api(alias="sync_sheet", route="operations")
    async def sync_sheet(self, **kwargs):
        result = _build_sheet_snapshot(kwargs)
        await self.comm.event(
            type="bundle.sync.completed",
            step="sync_sheet",
            status="completed",
            title="Sync finished",
            data={"rows": result.get("row_count", 0)},
        )
        return result
```

This keeps:
- routing and client communication in proc
- dependency-heavy Python execution in the cached bundle venv

Important:
- the explicit `/{bundle_id}/operations/{op}` route supports both `GET` and `POST`
- widgets should call it with the real tenant/project scope and the intended `bundle_id` in the path
- the integration wiring should match the reference widgets above without ad-hoc deviations

Legacy note:
- if a caller still uses the legacy route without `/{bundle_id}/`, body `bundle_id`
  is still accepted there for backward compatibility
- if the bundle operation may emit communicator events that should go back only
  to the initiating peer, the request must also carry the configured stream-id
  header (default `KDC-Stream-ID`) with the already-connected peer id

### Widget ↔ bundle exchange

```mermaid
sequenceDiagram
    participant Host as Display app
    participant Widget as Bundle widget UI
    participant API as Integrations API
    participant Bundle as Bundle entrypoint

    Widget->>Host: CONFIG_REQUEST(identity, requestedFields)
    Host-->>Widget: CONFIG_RESPONSE(baseUrl, tokens, tenant, project, bundle_id)

    Widget->>API: GET/POST /api/integrations/bundles/{tenant}/{project}/{bundle_id}/operations/{op}
    Note over Widget,API: credentials: include<br/>Authorization / ID token headers when present
    API->>Bundle: resolve declared @api alias for the requested route
    Bundle-->>API: JSON result
    API-->>Widget: {status, tenant, project, bundle_id, op: result}
    Widget->>Widget: render / refresh UI state
```

Declarative discovery endpoints for widgets:

```text
GET /api/integrations/bundles/{tenant}/{project}/{bundle_id}
GET /api/integrations/bundles/{tenant}/{project}/{bundle_id}/widgets
GET /api/integrations/bundles/{tenant}/{project}/{bundle_id}/widgets/{alias}
```

These endpoints expose the bundle's declared widget/API surface to the client.
`GET /bundles/{tenant}/{project}/{bundle_id}` includes `api_endpoints` metadata,
and each declared endpoint includes its `route` (`operations` or `public`).

Concrete example:
- runtime config handshake:
  `repo:applications/kdcube-docs/journal/26/03/widgets/App.tsx`
- platform widget with the same auth/config pattern:
  `src/kdcube-ai-app/kdcube_ai_app/apps/chat/proc/rest/integrations/AIBundleDashboard.tsx`
- bundle-operation backend:
  `src/kdcube-ai-app/kdcube_ai_app/apps/chat/proc/rest/integrations/integrations.py`

## 6) Reading effective bundle props

Bundles can store UI config or parameters in bundle props. Define defaults in
`entrypoint.configuration` / `configuration_defaults()` and read effective
values with `self.bundle_prop(...)`.

Effective bundle props are code defaults deep-merged with descriptor/admin
props. Descriptor/admin writes persist through the configured bundle descriptor
authority and update Redis as the runtime cache. For the full lifecycle, see
[Bundle Properties And Secrets Lifecycle](bundle-properties-and-secrets-lifecycle-README.md).

Use `dict(self.bundle_props or {})` only when a method needs the whole effective
props snapshot. Deployment-scoped bundle secrets are separate: read them with
`await get_secret("b:...")`.

See: `kdcube_ai_app/apps/chat/sdk/solutions/chatbot/entrypoint.py`.

---

## 7) Bundle apps (React panels)

Bundles can return React app definitions (panels) via the base entrypoint.
Examples include the admin bundle apps: `ai_bundles`, `svc_gateway`.

Entry point:
- `src/kdcube-ai-app/kdcube_ai_app/apps/chat/sdk/solutions/chatbot/entrypoint.py`

---

## 8) Files, attachments, and citations

Bundles can emit files (artifacts) and citations. The platform stores them and
emits references through SSE so clients can render downloads and previews.

Bundle/catalog tools can expose generated or materialized files by returning the
strict tool result payload `ret.artifact_type: "files"` with `ret.files[]`, or
by calling `bundle_tool_context.host_files(...)` and returning the hosted rows.
Both paths produce normal hosted file metadata and `chat.files` stream events.
The helper is available in normal trusted tool execution and in isolated
supervisor/runtime tool execution; generated executor code should call a catalog
tool through `agent_io_tools.tool_call(...)` to use it. The helper requires
prepared tool context: a hosting-capable `ToolSubsystem`, tenant, project, user
id, conversation id, turn id, conversation storage, and output directory.

Bundles that own durable documents, source snapshots, catalog files, or other
domain files should expose them through an explicit surface:
- hosted files for download/preview
- named-service object reads or byte-stream rehosters for namespace-owned refs
- bundle-specific tools, MCP/search APIs, or REST/Data Bus operations when the
  domain needs query semantics

Do not model bundle-owned files as a generic ReAct-readable bundle knowledge
namespace. The owning bundle should decide the API, permissions, and transport.

Docs:
- Attachments system: [docs/hosting/attachments-system.md](../../hosting/attachments-system.md)
- Chat stream events: [chat-stream-events-README.md](../solutions/chat/chat-stream-events-README.md)

---

## 9) Public discoverable content (`@public_content`)

An app can declare a public content alias — articles, docs, catalog entries —
and the platform serves the full discoverability layer for it: crawlable item
pages (real title/meta/body, no JS), JSON-LD + canonical/OG/Twitter metadata,
a per-alias `sitemap.xml`, and `410 Gone` after retraction, all under the
reserved `…/public/__content__/{alias}/…` route. The app publishes/retracts
items through the SDK registry; the widget URL stays a widget shell — the
crawlable page is a separate platform-rendered artifact.

Items can carry **item assets** — small per-item binaries served next to the
page, above all the social-preview raster behind `og:image`/`twitter:image`.
The app stores bytes with `registry.put_item_asset(slug, name, data)` and sets
`item.images` to `<canonical URL>/<name>`; the route serves
`…/{alias}/{slug}/{name}` for image extensions (png/jpg/webp/svg) with cache
headers.

Content-provider apps should be **singletons** (`singleton: true`): every
crawler request resolves the app instance for the declaration/config gate.

- App-surface contract (declaration, config block, lifecycle API):
  [Public Content Provider](public-content-provider-README.md)
- The solution itself (registry tiers, serving, CDN split-origin deployment):
  [Public Content Solution (cdn-pub)](../solutions/cdn-pub/public-content-solution-README.md)
- Hands-on walkthrough:
  [Publish Discoverable Content](../../recipes/resource_sharing/publish-discoverable-content-README.md)

---

## References (code)

- Integrations ops API: `src/kdcube-ai-app/kdcube_ai_app/apps/chat/proc/rest/integrations/integrations.py`
- Example widget: `src/kdcube-ai-app/kdcube_ai_app/apps/chat/proc/rest/integrations/AIBundleDashboard.tsx`
- Base entrypoint: `src/kdcube-ai-app/kdcube_ai_app/apps/chat/sdk/solutions/chatbot/entrypoint.py`
