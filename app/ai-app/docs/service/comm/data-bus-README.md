---
id: repo:kdcube-ai-app/app/ai-app/docs/service/comm/data-bus-README.md
title: "Data Bus"
summary: "Runtime contract for bundle-scoped Data Bus messages, delegated-Card admission, handlers, correlated results, live-session fanout, exact socket delivery, two-member rooms and links that introduce two members."
status: active
tags: ["service", "comm", "data-bus", "socketio", "sse", "redis-streams", "bundle-runtime"]
updated_at: 2026-12-19
keywords:
  [
    "data bus",
    "bundle data messages",
    "redis streams",
    "socket.io",
    "object ordering",
    "live data bus session",
    "delegated card bearer",
    "canonical operation",
    "correlated handler result",
    "document patch",
    "domain state",
    "data bus room",
    "data bus link",
  ]
see_also:
  - repo:kdcube-ai-app/app/ai-app/docs/service/comm/README-comm.md
  - repo:kdcube-ai-app/app/ai-app/docs/service/comm/comm-system.md
  - repo:kdcube-ai-app/app/ai-app/docs/service/comm/bus-routing-and-partitioning-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/service/comm/conversation-event-bus-and-data-bus-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/service/comm/client-transport-protocols-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/auth-bundle-federated-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/bundle-platform-integration-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/bundle-interfaces-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/bundle-runtime-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/bundle-transports-README.md
---
# Data Bus

The **Data Bus** is the service path for durable, bundle-scoped
messages that are not chat turns.

It is intended for bundle-domain state changes and state signals such as:

- collaborative document patches;
- issue updates;
- wizard or snapshot persistence notifications;
- domain object comments and annotations;
- cross-widget coordination events;
- background service messages that a bundle owns.

It reuses the authenticated transport layer where practical, especially
Socket.IO, but it must not be confused with the conversation bus.

## Message Paths And Ownership

KDCube currently has several message paths. They have different semantics:

| Path | Scope | Durable processing | Typical use |
| --- | --- | --- | --- |
| Conversation ingress | conversation + turn | yes, via the chat task queue | user prompt, followup, steer, chat attachments, `external_events[]` that should enter the timeline |
| Comm relay | user session or tenant/project | no, transient Pub/Sub fanout | chat output, direct operation replies, compact UI refreshes |
| Data Bus | tenant/project/bundle and optional object | yes, via Redis Streams | bundle-owned state mutations and domain messages |
| Telemetry/event sinks | environment-defined | sink-defined | diagnostics, metrics, audit, analytics |

The Data Bus is for messages that the bundle should handle even when no chat
turn is running and no active browser listener exists.

Use the conversation path when a message should enter a chat turn or timeline.
Use the comm relay when code already running inside a request, job, or handler
wants to send a transient update to a connected peer/session. Use the Data Bus
when a bundle owns durable state and wants platform-managed admission, retry,
partition locking, and handler execution.

For how the conversation event bus and the Data Bus fit together, including
when to bridge between them, see
[Conversation Event Bus And Data Bus](conversation-event-bus-and-data-bus-README.md).
For the compact routing and partitioning contract, see
[Bus Routing And Partitioning](bus-routing-and-partitioning-README.md).

## Ownership Boundary

The Data Bus path has one strict ownership boundary:

```text
browser/widget/service client
  -> platform session, direct delegated Card, or federated session token
  -> Socket.IO data_bus.publish or HTTP POST /sse/data_bus.publish
  -> ingress authenticates, normalizes, and enqueues
  -> proc Data Bus worker loads bundle manifest
  -> proc enforces bundle/handler visibility and invokes @data_bus_handler
```

Ingress owns transport concerns: socket authentication, tenant/project/session
normalization, payload bounds, delegated Card or federated token verification,
and stream admission. For a delegated Card it carries the Card's binding and its
grants on the resource in the actor context, and no operation selection; it does
not load application code to map a subject to an operation.

Proc owns bundle execution concerns: loading bundle code, discovering
`@data_bus_handler(...)`, applying effective bundle props, enforcing an
explicit Card-selected application operation plus bundle/handler visibility,
acquiring partition locks, and calling handler code.

Ingress does not import bundle modules. That is intentional because ingress
should not require bundle execution dependencies and should not decide handler
visibility from code that proc owns.

## Transport Shapes

For browser clients, Data Bus can be published through either:

- Socket.IO `data_bus.publish` over the already-authenticated Socket.IO
  connection;
- HTTP `POST /sse/data_bus.publish?stream_id=<open-stream-id>` while the client
  listens on `/sse/stream`.

Both transports produce the same normalized `DataBusMessage` and write to the
same bundle Redis Stream. The package is separate from `chat_message` and
`/sse/chat`. Ingress routes it to Data Bus Redis Streams, not to the chat
conversation queue.

Socket.IO clients must use the root namespace `/`:

```ts
const socket = manager.socket("/", { auth });
```

Use the normal Socket.IO path `/socket.io`. Passing an empty namespace string
can leave the Engine.IO websocket connected while the Socket.IO client never
receives the application-level `connect` event.

Example client package:

```json
{
  "schema": "kdcube.data_bus.ingress.v1",
  "bundle_id": "example-collab@1-0",
  "messages": [
    {
      "message_id": "dbmsg_2026-06-07-10-20-30-123456789",
      "subject": "example.document.patch",
      "object_ref": "document-123",
      "idempotency_key": "client-op-7e4f",
      "payload": {
        "base_revision": 17,
        "operations": [
          {
            "op": "update_item",
            "item_id": "item-17",
            "set": {
              "description": "User-entered note."
            }
          }
        ]
      }
    }
  ]
}
```

`messages[]` is plural from the start. A client can send a batch of related
messages when it needs the server to observe their order as submitted.

SSE mode is not client-to-server over the event stream itself. SSE remains
server-to-client. The inbound publish is the companion HTTP POST:

```ts
await fetch(`${baseUrl}/sse/data_bus.publish?stream_id=${encodeURIComponent(streamId)}`, {
  method: "POST",
  credentials: "include",
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify(package),
})
```

Handler replies still arrive as `chat_service` events on the existing SSE
stream, targeted by the same `stream_id` when present. The answer is in `data`;
a reply has no `event.markdown`, which would carry the same data a second time.

Choose the transport before publishing. If a client publishes a mutation over
Socket.IO, receives an ack, and then loses the socket while waiting for the
result, retrying the same mutation through SSE can duplicate work unless the
message carries a stable `message_id` and `idempotency_key` and the handler is
idempotent.

### Platform-Authenticated Clients

A client running inside the platform uses the normal authenticated browser
session. It connects Socket.IO with the session and token material supplied by
runtime config:

```json
{
  "tenant": "tenant-a",
  "project": "project-a",
  "user_session_id": "<session-id>",
  "bearer_token": "<optional-access-token>",
  "id_token": "<optional-id-token>"
}
```

Cookies are still accepted as fallback by the gateway, but explicit auth in the
Socket.IO auth payload is the preferred browser contract when the widget has
runtime config.

### Delegated Card Clients

A caller that already has a Connection Hub delegated Card presents that Card's
bearer directly. The Card is the delegation edge; Data Bus does not exchange it
for a second token.

The client also names the one concrete protected resource it is using because a
Card may cover several resources:

```json
{
  "tenant": "tenant-a",
  "project": "project-a",
  "bundle_id": "example@1-0",
  "delegated_bearer_token": "<card-bearer>",
  "delegated_resource": "https://runtime.example/api/integrations/bundles/tenant-a/project-a/example@1-0/public/mcp/example_service"
}
```

Ingress verifies that the resource belongs to the stated tenant, project, and
bundle, resolves the current Card for that exact resource, and builds the
server-authored actor. The bearer is used only for admission. It is not written
to Socket.IO session metadata, Data Bus messages, Redis routing records, app
actors, or logs. Those places retain only the non-secret Card address and
resource binding needed for live checks.

Every incoming publish re-resolves the Card before stream admission. Addressed
outbound delivery also re-resolves it before using a registered live route.
Revoking the Card or removing the resource therefore stops both directions;
an authority-store outage fails closed for the current delivery without
discarding the route needed for a later retry.

With a pass signing key configured (below), a Card socket's commands are
decided on its **pass** instead of a fresh read, and the Card is still read
for everything the pass doesn't cover.

#### The Card pass: a command decided without reading the Card

When a Card socket connects, ingress reads the Card once and signs what the
processor needs of it as a pass (ES256, Connection Hub's `access_pass`), bound
to that socket, that Card and that resource. The pass lives in that socket's
own session, the only thing a process remembers about its own connections.
Ingress attaches it to each command the socket sends, and the processor checks
it by calculation. Neither side reads the Card for that command.

The processor uses the pass only when all of these hold; otherwise it reads the
Card as before:

| Condition | Why |
| --- | --- |
| the pass is signed by a configured key and holds now | it ends after one hour, or with the Card |
| it names the command's own socket, Card and resource | a pass is never valid for another socket |
| ingress sent the command less than 10 s ago, by ingress's clock | a command that waited may have missed a change |

The pass is removed from the actor before any handler sees it.

**Changes reach the passes through Connection Hub's stream of authority
changes.** Each ingress process reads the stream (`AuthorityChangeReader`, a
blocking read every 5 s) while it holds a Card socket of the tenant and
project:

- **A Card whose access ended** closes its sockets.
- **A changed Card, or a changed Control** (which may concern any Card under
  it), takes the pass of the sockets it concerns away at once. Their commands
  are read on the Card until each gets a new pass, spread over 3 s. A Card
  that is still being changed gives no pass yet. It is asked again after 1, 2,
  4 and 8 s, then every 15 s for the 120 s a crashed change can last, then once
  a minute while the socket is open. A failed read is asked again the same way.
  The answers that mean "being changed" are Connection Hub's
  `AUTHORITY_UPDATE_REASONS`, `card_version_effects_pending`,
  `control_card_dependency_changed` and `control_card_lookup_unavailable`.
- **A change that may have been missed** (Redis restarted, or more time passed
  than the stream keeps) closes every Card socket of the scope; they connect
  again.
- **While the reader is not current** (no read for 10 s, or a Redis error), a
  command with a pass is refused with `delegated_card_unavailable` (503),
  `retryable: true`, and is never stored or dropped silently.

**The socket is told about its own pass**, so that a client can answer a read
from its own copy only when the server would answer it too. Ingress sends a
`chat_service` frame to that socket alone, once per change of its pass, never
per command:

- **`kdcube.card_pass`**, when the socket gets a pass, with what a read is
  decided on:
  - `n`, the pass's number on this socket;
  - `aid` and `rev`, the Card;
  - `exp`, when the pass ends;
  - `res`, the resource;
  - `grants` and `ops`, the Effective Card's grants and operations for that
    resource (the Control's rule applied);
  - `selected`, the application operations the Card selects, or null without
    an application policy;
  - `project`, only when the Card is bound to an application's Control and the
    binding checks out (the Card names that Control, and both carry the same
    issuer reference and the application kind): that Control's issuer
    reference. Otherwise the key is left out, and a client decides as without
    it.
- **`kdcube.card_pass_withdrawn`**, with its number, before the pass is
  dropped, whichever way it ends. A change of the Card or its Control, a
  binding's included, withdraws the pass and sends a new frame.

Neither frame carries the pass, its signature or a key.

**Strict.** A Card whose effective properties hold `kdcube.card_checks:
strict` (a project's Control can set it) gets no pass, so each of its commands
is checked on the real Card.

**Configuration: none.** The signing key is a P-256 private key in PEM. The
platform makes it itself: the deployment bootstrap that creates Connection
Hub's signing secrets at install and refresh
(`kdcube_ai_app.infra.secrets.deployment_bootstrap`) also creates
`bundles.connection-hub@1-0.secrets.card_pass.signing_key` in the selected
secrets provider when it is missing. It never replaces a present key, never
takes one from a seed, and prints only the key's name. Ingress and the
processor read the same secret; no person or agent writes or sees it.

To rotate it, put the current key at
`bundles.connection-hub@1-0.secrets.card_pass.previous_signing_key` for one
hour (`PASS_LIFETIME_SECONDS`) beside a new one. **Without a signing key
nothing changes** (a deployment whose start doesn't run the bootstrap): no pass
is issued, and every command is checked on the Card.

**Size.** A pass carries the Card's operations deflated, so an admin Card's
160 operation names take about 1.4 KB of it instead of 5 KB. The processor
inflates them only after the pass's signature and binding hold, and never past
64 KB; a pass that would inflate further is refused (`pass_operations_too_large`)
and the command is checked on the Card. A pass still longer than 4,096
characters (a Card with more than about 230 operations) is not issued, and that
socket's commands are checked on the Card. A pass signed before the operations
were deflated is still read until it ends.

Stream admission and operation authorization are distinct. Ingress records the
live Card selection and acknowledges accepted transport work. The processor
then resolves the message subject against its loaded handler manifest and
checks the resulting canonical application operation before invoking the
handler. This keeps application source and execution dependencies out of
ingress while preserving a pre-application-code authorization boundary.

Data Bus treats an app payload as opaque, so the app owns operation-level
authorization. Define each service operation once, then declare that same
identifier on every transport adapter that performs the effect:

```text
canonical app operation: worker.heartbeat
             /                         \
@data_bus_handler(                @api(
  operation_id="worker.heartbeat"  operation_id="worker.heartbeat"
)                                  )
             \                         /
              -> live Card decision -> domain effect
```

The operation ID belongs to the application contract, not to REST or Data Bus.
KDCube scopes it by application id before storing or checking it. The processor
resolves the live Card and checks the exact app-scoped operation before domain
code runs. Copied operation or grant lists in the Data Bus actor are diagnostic
context, not authority.

Host clients use `app_foundation.data_bus.DelegatedCardCredential` to produce
this handshake shape. Credential custody remains with Connection Hub; callers
resolve the bearer only when opening the socket.

#### Ending a connection right

An application can withdraw an opaque right from the live lines of a delegated
Card. This helps a client discard access it keeps locally. The application's
authority still governs grants and operations.

Enable `platform.services.ingress.service.socketio.connection_rights.enabled`
in the ingress descriptor. It defaults to `false`. Ingress advertises
`data_bus.connection_rights.v1` in `session_info.capabilities` once a Card's
line is registered and the ingress process is reading the authority stream.
Clients keep application access only on a line with this capability. On connect,
including after a disconnect, acquire current access from the application.
The greeting also carries `connection_rights.client_silence_seconds` and
`connection_rights.max_client_silence_seconds`. Check the first before every
cached call using a clock that continues through sleep. The second bounds how
long the application waits after the line ended. The defaults are 40 and 45.

Use `ConnectionRightsPublisher` from
`kdcube_ai_app.apps.chat.sdk.runtime.data_bus.connection_rights` with the
destination bundle documented by the application or its admitted resource.

1. `await publisher.has_live_line(card=card)` checks the Card's feature-capable
   registrations for that bundle. An unavailable store raises. The application
   checks its current authority when issuing the access and includes its one
   monotone number with the grant.
2. Make a `ConnectionRightChange.new(rights, number)` and store its `record()`
   and target Card in the same transaction that changes the authority. After
   commit, the outbox relay calls `await publisher.announce(card=card, change=change)`
   with the same ID on retries. Redis snapshots the capable live lines and
   appends the notice in one operation. The snapshot also includes recently
   closed or expired lines within their client silence window. Use one
   announcement per Card. Authorization refusal excludes a line from grant
   routing. Its open transport remains a notice target.
3. Ingress sends `kdcube.connection_rights_ended` to those exact registrations.
   The payload has `id`, `rights` (1–100 opaque names or `"all"`), `number`, and
   `confirm_within` in seconds (default 5). A client keeps the highest number
   seen for each right and for `all`. A grant survives only when its number
   exceeds both applicable numbers. After recording the change and discarding
   affected access, send `kdcube.connection_rights_confirmed` on the same socket
   with `{"id": "<notice ID>", "done": true}`. Record and confirm the notice
   even when the client currently holds no matching access. Ingress closes the
   socket when a valid confirmation fails to arrive within the deadline.
4. `await publisher.outcomes(card=card, change_id=change.id)` returns the
   snapshot keyed by registration. Each terminal result contains `status`
   (`confirmed` or `closed`) and `at` (UTC timestamp from Redis). A pending
   registration has a null result. An unknown snapshot returns `None`. A known
   snapshot with no targets returns an empty mapping. Receipts expire after
   24 hours. A missing target without a close or expiry timestamp stays
   pending through the continuity wait and then uses the first time Redis
   verified it was missing. After a closure, wait the configured maximum
   client silence (`max_client_silence_seconds`, default and ceiling 45)
   before treating the notice as applied on the client.
5. After a Redis restart or loss of the continuity mark or Card’s index,
   `outcomes` returns `None` until the same outbox record can be replayed and
   snapshotted again. This applies to first announcements as well.
   While continuity is pending, `announce` raises
   `kdcube_ai_app.apps.chat.sdk.runtime.data_bus.connection_rights.ConnectionRightsContinuityPending`.
   Keep the outbox record pending and retry with its existing ID. Replay
   reaches the capable lines open then, including clients that reconnected
   during the wait.

Each ingress replica starts one stream reader per scope while it hosts capable
lines. It closes the old transports after a Redis run or continuity mark
changes, or after a 30-second read outage, with a spread of up to 3 seconds.
The owning ingress also stops a capable transport by its logical lease
deadline, even if Redis does not answer. The lease lasts up to three times
the larger of the configured Engine.IO ping interval and timeout, with a
75-second ceiling. An earlier credential expiry shortens the lease.
After loss, the continuity wait uses the 75-second transport ceiling, the
30-second outage and 3-second spread, and the 45-second client silence
ceiling together (153 seconds). The ceilings apply across replicas because
the lost data cannot tell the publisher which settings their old lines used.

An older reader sees the notice as an ordinary change to the named Card.
The server greeting advertises support without a client declaration. An
older client on a targeted Card will close when it cannot confirm the notice.
Announce changes only to Cards to which the application issued affected
access. Enable the feature after the ingress replicas and clients holding
application access support the protocol. Drain the application grants before
switching off ingress support.

| Work scales with | Added cost |
|---|---|
| An agent per minute | The existing transport renewal keeps its cadence and Redis round trip. An idle scope reader blocks on the stream and checks Redis's run and continuity mark about once a second per replica and scope. |
| A user | Zero background queries. An application explicitly checking readiness makes one scoped Redis operation. |
| An authority change | One Redis operation snapshots the named Card's routes and appends one stream entry. Each active replica reads that entry. |
| A targeted delivery | One local send and confirmation deadline, and a shared receipt batched with the replica's other receipts. A disconnect uses the existing transport lease path. |

Recently ended records retain their evidence in the existing index during
the client silence window. Ordinary routing uses the same range reads and
pruning commands with the feature off. Delivery and renewal check the
logical end of the transport lease.

#### Renewing the credential on the live socket

Ingress honours a delegated-Card socket only until the bearer it was admitted
with expires, although the Card itself stays active. A client renews before
then. It does not have to reconnect: the socket keeps its SID, its rooms, its
room binding (`card_epoch`) and the members' sequence, so an open terminal loses
no input.

- **Capability.** `session_info.capabilities` lists
  `data_bus.credential_renew.v1` on a delegated-Card socket. A client that does
  not see it renews by opening the replacement socket before it closes the old
  one.
- **Request.** `data_bus.credential.renew` with
  `{"delegated_bearer_token": "<new card-bearer>", "delegated_resource": "<the same resource>"}`.
  The acknowledgment is `{"ok": true, "expires_at": <epoch seconds>}`, or
  `{"ok": false, "code": "<code>"}`. It carries no credential material.
- **What must match.** The binding comes from what ingress recorded at connect,
  never from the request:
  - the tenant, project and app;
  - the resource;
  - the Card principal and access id, the client, the grantor and the delegate;
  - the user session and the transport registration.

  The new bearer is admitted exactly as at connect, and its credential session
  must be active.
- **What changes.** Only then do the registration's credential expiry and
  credential session move, in one Redis script. Each room the socket holds as
  the Card is then re-bound to the renewed route, at the same `card_epoch`. That
  holds for a room opened either way. With `open_for_principal`, the Card's join
  wrote a binding above the room's declaration. With `open(card=route)`, the
  declaration itself names this route at epoch 1, so the renewal writes the first
  binding at that epoch. A binding at the declaration's own epoch is accepted only
  when it names the declared registration, renewed. While that runs, the socket's
  own room sends and deliveries wait (at most 2 s), so none of them sees the two
  disagree.
- **Refusals change nothing.** The old, still-valid credential stays in force
  until its own expiry. The codes:
  - `renew_request_invalid`
  - `renew_not_supported`: not a delegated-Card socket.
  - `renew_scope_mismatch`: another tenant, project, app, resource, Card
    principal, access id or delegate.
  - `renew_session_changed`: the new bearer resolves to another user session;
    renew by a new socket instead.
  - `renew_registration_mismatch`: the socket's registration is no longer the
    one it connected with.
  - `renew_credential_refused`
  - `renew_credential_expired`
  - `renew_credential_earlier`: the new credential lapses before the one in
    force. A renewal never shortens it, so the renewed route stays the same
    registration for rooms and held exact routes. Ingress checks this before
    anything is written, and again in the same Redis script that applies the
    renewal, against the live record.
  - `renew_authority_unavailable`: a store did not answer; try again before
    the expiry.
  - `renew_in_progress`
- **Exact routes stay valid.** An application that holds this socket's exact
  route keeps it: the registration is the same, and a renewed credential counts
  as the same registration. A genuine reconnect is a new socket and
  registration, which is still fenced: messages addressed to the old join
  (`card_epoch`) never reach the new one, and the page is told
  `room_peer_absent` meanwhile.

### Federated Session Tokens

Clients that do not have a platform browser session can connect to Data Bus
through a standardized federated token.

The preferred shared-identity path is Connection Hub's
`federated_data_bus_claim` operation. Connection Hub validates promoted
upstream auth context, resolves identity links when present, creates or
refreshes the actor `UserSession`, stores projected authority on that session,
and returns a short-lived Data Bus token. The claim also registers the session
in the hub's per-user live-session registry, so delegated-access registry
mutations push to the open widget in real time — see
[Delegated Connections → Live Delivery](../../sdk/solutions/connections/delegated-connections/delegated-connections-README.md#live-delivery-to-open-hubs).

A bundle-owned public claim endpoint may also issue the same token shape when
the bundle owns a custom authority. It must validate upstream proof and build
the correct `UserSession` authority before issuing the token. Ingress does not
run bundle-local provider verification.

The client then connects to Socket.IO namespace `/` with:

```json
{
  "tenant": "tenant-a",
  "project": "project-a",
  "bundle_id": "<token-bundle-scope>",
  "federated_token": "<short-lived-token>"
}
```

Socket.IO verifies token integrity, bundle scope, Redis registration, and the
backing session before accepting the connection. The token body stays minimal:
identity provenance, roles, and permissions live on the backing `UserSession`,
not inside the token. After admission, `data_bus.publish` uses the same
normalized actor/reply metadata as ordinary platform-authenticated sockets.
Chat events on such a connection are refused with `transport_not_allowed`.

Use the full bundle recipe in
[Federated Data Bus Session Tokens](../../sdk/bundle/auth-bundle-federated-README.md).

### Addressed Push To Live Sessions

A delegated-Card or federated-token client may keep its admitted Socket.IO
connection open for both directions. KDCube registers that session as live only
after the socket joined its session room and the ingress process acquired the
matching Redis relay subscription. Disconnect, token expiry, or loss of current
Card authority removes it from the usable live view.

The routing registration has a short transport lease, capped at the admitted
credential's expiry. Ingress renews it while its own Engine.IO socket is healthy,
including an idle connection whose ping/pong exchange continues. The lease spans
three times the larger configured ping interval or timeout (75 seconds with
the default 25/20-second heartbeat; the heartbeat is a descriptor setting, see
"Presence" below). A crashed ingress stops renewing; both the
socket TTL and the principal-index score expire. Missing socket records are
pruned from their exact index, and readers reject older registrations that lack
a bounded lease. After an upgrade or a lost registration, successful reconnect
re-admits the client and installs fresh routing metadata.

Each registration has a generation. Renewal and cleanup are conditional on that
generation or the exact record read, so an old connection cannot extend or
remove its successor. Each ingress renews only its own sockets; readers use the
shared Redis index across ingress processes. A transport lease grants no
operation: every outbound delivery still resolves the current Card, its parent
Controls and resource grants. Unknown authority fails closed for that delivery.

Ingress reports a refused renewal as `reason=registration_refused`; the registry
returns a boolean, so that label does not distinguish expiry, removal, or a
generation mismatch. Transport stops name `namespace_disconnected`,
`socket_missing`, `socket_closed`, `pong_stale`, `ping_timeout`, or
`liveness_unavailable`. `pong_stale` means a ping is still unanswered more than
the ping interval plus one second after it was sent (Engine.IO sets the
socket's `last_ping` when it sends a ping and clears it when the pong arrives),
so a half-open socket stops renewing before Engine.IO's own timeout closes it.
The diagnostic `lag_ms` measures wake-up delay beyond the scheduled check and
is capped at one day; `lease_seconds` is the configured maximum window, not a
measurement of the remaining Redis TTL. Delays of at least one check interval
and renewal exceptions each log at most once per minute per transport task.
Logs contain these bounded fields and exception class names, without session
identifiers, authority, credentials, exception messages, or payloads.

The routing key is scoped by tenant, project, bundle, and authenticated
principal. A delegated card uses its Card-scoped rate-limit subject when one is
present; other federated clients use the session user ID. Bundle code can then
send a compact wake event to every current session for that principal:

```python
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus import (
    DataBusLiveSessionPublisher,
)

publisher = DataBusLiveSessionPublisher(
    redis=self.redis,
    tenant=tenant,
    project=project,
    bundle_id="example@1-0",
)

await publisher.publish(
    principal="card:<opaque-card-id>",
    event_type="example.object.available.v1",
    data={"kind": "object.changed", "refs": {"object_ref": object_ref}},
)
```

Commit the authoritative domain state before sending this event. Live fanout
is a prompt to reconcile, not the state record: keep its body to an event kind
and references, and retain a periodic or reconnect reconciliation path for a
missed wake. `connected(principal)` reports an authorized live route; it does not
prove that a human or model consumed the referenced state.

A display that needs the connectivity of several principals at once, such as a
team view, can read them in one call: `connected_many(principals)` returns
`{principal: bool}`, and the registry's `sessions_many(...)` returns the same
session tuples `sessions()` would for each principal. The batch read keeps the
single-principal contract and only takes fewer sequential round trips:

- One `now` is observed per call and used for every principal and socket. No
  atomic snapshot across principals or Cards is implied.
- The prune and range reads of up to `chunk` principals (default 64) share one
  non-transactional pipeline; socket records are read `chunk` at a time with
  pipelined `GET`s, so a wrong-type key raises as it does in `sessions()`. Each
  chunk is processed and released before the next is read.
- Every record goes through the same scope, schema, lease and credential checks
  and the same exact-value cleanup helpers. Each surviving socket resolves its
  own current Card authority for its own resource; nothing is shared across
  sockets or calls. At most `concurrency` (default 16) authority checks run at
  once, in a task group that the call owns and drains.
- Duplicate principals are de-duplicated; every requested principal has an
  entry; an empty input sends no command. A client without pipelines takes the
  serial path at the same `now`.
- Routing reads, record reads and the record-validation cleanup that runs
  before the authority pool propagate their errors as they arise; no order is
  promised across these phases. Within the authority worker phase, the earliest
  failure by (principal, socket) order, including a worker's own cancellation,
  is raised as it is: never an exception group and never a partial result.
  Cancelling the call cancels and drains its workers.
- Nothing is kept after the call. Publishing and action admission still call
  `sessions()` and read authority fresh.

### Presence: Last Seen, Heard Batches And Receiver Counts

Three signals let a display show who is online without Postgres. None of them
grants anything; delivery still resolves current authority.

**Last seen.** Every live-session registration and every successful renewal
writes, in the same Redis round trip (the lease script itself),
`kdcube:data-bus-live:{tenant}:{project}:{bundle}:seen:{sha256(principal)}`
with the current unix seconds and a TTL of `seen_ttl_seconds` (default 3600).
A refused renewal leaves it untouched. `DataBusLiveSessionPublisher.last_seen_many(principals)`
returns `{principal: int | None}` (None: nothing kept), one `MGET` per 64
principals and no call for an empty list. It says when a principal was last
heard, not that it is connected now; `connected_many` says that.

**Heartbeat.** The ingress Socket.IO server takes its Engine.IO ping interval
and timeout from the descriptor (defaults 25 s and 20 s, Engine.IO's own). The
routing lease follows them (three cycles), so with 10 s and 10 s a half-open
socket's lease lapses within 30 s, and renewal already stops at `pong_stale`
about 11 s after the last unanswered ping.

**Heard batches.** When the ingress service's transient gate is on and an app
sets the app property `data_bus.presence_heard: true`, each ingress replica
publishes, every `heard_seconds` (default 5), one Pub/Sub message per opted-in
app on `kdcube:data-bus:{tenant}:{project}:{bundle}:live`:

```json
{"schema": "kdcube.data_bus.presence_heard.v1",
 "message_id": "presence_<uuid4 hex>",
 "subject": "data_bus.presence.heard",
 "tenant": "...", "project": "...", "bundle_id": "...",
 "payload": {"principals": ["card:..."], "at": 1765300000}}
```

`principals` lists the delegated principals whose socket on that replica is
healthy now: its lease task runs and the transport check passes (no stale
pong). A replica publishes for every opted-in app of its tenant and project
(the app registry) and of the leases it holds, **with an empty list when none
of its sockets for that app is healthy**: each batch is also the listener's
clock, so the last relay leaving shows as an empty batch. A listener unions
the batches of all replicas over a window of about two periods; a replica that
dies simply falls silent, and there is no goodbye event and no sweep. Nothing
is stored. Without the property, or with the gate off, nothing is published.
The loop is `DataBusSocketLeases.run_heard(redis=...)`, one pass
`publish_heard(redis=...)`; the ingress handler starts it on start and cancels
it on stop. Each batch carries a fresh `message_id`, so the proc transient lane
runs it once across proc replicas; an app receives the batches through a
transient handler for `data_bus.presence.heard` ("The Transient Lane" below).

**Receiver counts.** `ServiceCommunicator.pub` / `_pub_async` and the
`ChatRelayCommunicator` publish methods (`emit`, `emit_envelope`, `emit_step`
and the rest) return Redis `PUBLISH`'s receiver count as an int: 0 when no
ingress replica is subscribed to that session's channel (nobody has the page
open), otherwise the number of subscribed replicas. A failed publish without an
exact-delivery binding is logged and returns 0; with a binding, failure and
zero receivers still raise.

The descriptor settings (all descriptor-only; no environment variable reads
them, and a malformed value is refused at startup):

```yaml
platform:
  services:
    ingress:
      service:
        socketio:
          ping_interval_seconds: 25   # Engine.IO default
          ping_timeout_seconds: 20    # Engine.IO default
        data_bus_presence:
          seen_ttl_seconds: 3600      # life of the last-seen key
          heard_seconds: 5            # period of the heard batches
        data_bus_transient:
          enabled: false              # transient lane gate, per service
          max_bytes: 65536
```

All values are positive integers (`enabled` a boolean). The typed SDK values
are `PLATFORM.SERVICE.SOCKETIO`, `DATA_BUS_PRESENCE` and `DATA_BUS_TRANSIENT`.
The transient gate is read per service (`ingress` and `proc` each have their
own block); the heard batches and the transient lane ("The Transient Lane"
below) use it.

The client-side `app_foundation.data_bus.FederatedDataBusClient` uses the same
socket for worker requests, correlated handler results, and unmatched
application events. An ingress acknowledgement proves only that a package
entered the bundle stream. The later `kdcube.data_bus.result`, `.conflict`, or
`.error` event proves the handler outcome. If that terminal event is not seen,
the outcome is unknown and a retry must preserve both `message_id` and
`idempotency_key`.

### Exact Delivery To One Socket Registration

Use `publish()` for a compact reconciliation wake intended for every live
session of a principal. Use `publish_exact()` when an admitted application
request selects one delegated-Card Socket.IO registration, for example a private
live response to one enrolled resident. The application still authorizes the
request, enrollment and payload separately.

Exact sending and final delivery are off by default. After every ingress and
processor replica carries this implementation, enable the service descriptor
keys `platform.services.ingress.service.data_bus_exact_delivery_enabled` and
`platform.services.proc.service.data_bus_exact_delivery_enabled` on those replicas.
The SDK reads `Settings.PLATFORM.SERVICE.DATA_BUS_EXACT_DELIVERY_ENABLED`, using
the normal descriptor > environment > default resolver. The default is `false`;
the default `deployment/assembly.yaml` sets both service keys explicitly to `false`.
`KDCUBE_DATA_BUS_EXACT_DELIVERY_ENABLED` is the environment fallback when the
descriptor key is absent. Apply changes through the normal settings reload or
service restart; changing the raw environment does not invalidate cached settings.
Keep it off throughout a mixed-version rollout; older relay implementations
cannot enforce the guard. Disabling it refuses new exact sends and pending
final checks. Guarded envelopes never fall back to ordinary transport fanout.

Ingress captures the original credential session from the verified credential
envelope, when the credential has one, and caps the registration at that
credential's expiry. The
server-normalized message's `reply.registration_id`, `reply.socket_id`,
`reply.session_id` and actor identify the connection. In an admitted handler:

```python
route = await publisher.registry.exact_route_for_message(message)
# Keep this non-secret binding with the application's authorized request.
await publisher.publish_exact(
    route=route,
    event_type="example.answer.v1",
    data={"request_id": request_id, "answer": answer},
)
```

For trusted ingress integrations that already hold these coordinates,
`registry.exact_route(tenant=..., project=..., bundle_id=..., principal=...,
session_id=..., socket_id=..., registration_id=...)` returns the same
`DataBusExactRoute`. `to_dict()` and `from_mapping()` serialize its bounded,
non-secret metadata. A route constructed from caller JSON confers no authority;
bind it only to authenticated ingress and the application's authorized state.

An application that must reach a Card's own socket before that Card has sent
anything (for example to open a room for a person's request) reads
`registry.exact_routes(tenant=..., project=..., bundle_id=..., principal=...)`:
the principal's live routes in that scope, newest lease first. It is safe for
the same reason: every coordinate comes from the records ingress wrote at
registration, read through the principal's own lease index (no scan), never
from caller JSON. A registration that fails its binding (replaced, lease ended,
malformed, not a delegated Card) is skipped; a store failure raises
`exact_route_store_unavailable`, never an empty answer. It writes nothing and
does not check the Card's current authority: `validate_exact` (run by a delivery
and by a room's `open`) does that on the route the application picks.

Each delivery checks the scoped shared Redis record, exact registration and index
lease, current Card/Control resource authority, and original credential session
against the scoped authoritative session store. The replica holding the socket
makes this check immediately before it emits, and only there is the Card read.
`publish_exact()` itself checks the registration, lease and credential session,
so a send to a refused Card is queued and then dropped by the holding replica. A revoked or expired original
session fails even when a reissued Card keeps its access id. A registration
replaced during an authority lookup also fails. The original-session metadata
lookup resolves no bearer or signing key. An unavailable authoritative store,
including a migration-only deployment without that store, refuses exact sends.

A Card issued without a credential session has none to check. Connection Hub's
standard Card issuance mints no session, so ingress records none and the route's
`credential_session_id` is empty. Such a route skips only the session lookup.
Its authority is the current Card, which every delivery and every room `open` check
first: an unknown or unavailable Card refuses with
`exact_card_authority_unavailable`, and a revoked Card or one with no grant on
the resource refuses with `exact_card_authority_refused`. The value comes only
from the authenticated bearer's own envelope at registration, never from caller
JSON, so a Card that has a session is always checked against it, and a
registration that gains or loses a session id is a different binding.
This registration cap also applies to ordinary delegated-Card sockets: renewal
does not extend the original bearer's expiry. Clients must reauthenticate and
reconnect when that credential expires (often about an hour, depending on its
issued lifetime); a still-live Card does not extend an old bearer.

The event crosses the existing tenant/project/session Redis Pub/Sub channel
with an internal delivery binding. The replica holding the socket repeats the
registration, lease, credential-session and current-authority checks immediately
before emit. Other subscribed replicas ignore it. The holding replica uses
`target_sid`, `broadcast=False` and a local Socket.IO emit with
`ignore_queue=True`, so Socket.IO's Redis manager does not redistribute the
event. A sibling socket of the same principal or even the same runtime session
receives no copy. The internal binding stays outside the browser envelope.
The SSE relay excludes these guarded Socket.IO events, including when a
caller's SSE stream id happens to match the socket id.
The shared chat relay drops guarded envelopes for every transport listener
unless it explicitly opts in as the Socket.IO exact-delivery guard. Telegram
and ordinary listeners receive none, including malformed guarded envelopes.

Final authority checks run outside the shared Pub/Sub listener in an ordered
queue per socket. Each handler admits at most 256 pending events, at most 16
per socket, with at most 16 concurrent checks and a two-second deadline that
includes queueing. The complete internal envelope is bounded at 128 KiB.
Timeout, overload and shutdown discard payloads and release capacity; slow
authority stores do not block unrelated ordinary relay traffic. A queued event
still repeats shared authority and local-registration checks before emit.
Handler shutdown closes admission before awaiting cleanup. Cleanup errors and
cancellation propagate while clearing the transient shutdown flag, so a later
explicit `start()` can initialize the handler again. Exact admission stays
closed until that explicit start. The previous queue is detached even if its
close fails, so a restarted handler creates a fresh delivery queue.

`publish_exact()` accepts a private JSON payload of at most 64 KiB, copied before
the first await. It uses transient Pub/Sub and keeps no payload in Data Bus
Streams, result storage or DLQ. Engine.IO packet logging is disabled because it
contains packet bodies. Errors and delivery-refusal logs contain fixed reason
codes, including `exact_registration_mismatch`, `exact_transport_lease_expired`,
`exact_credential_session_inactive`, `exact_credential_authority_unavailable`,
`exact_route_scope_mismatch`, `exact_delivery_timeout`,
`exact_delivery_overloaded`, and `exact_delivery_disabled`. Payload and
credential values are omitted.

Successful return means the transient event was queued, rather than an
acknowledgement from the socket. Delivery-time refusal or a lost subscription
can drop it. A Redis publish reporting zero subscribers fails with
`exact_delivery_no_subscribers`; a positive count still proves no socket
delivery. Applications use their own bounded request expiry and retry
identity. Authority decisions are fresh invocation checks across the Card,
session and route stores; they are not one transaction across those stores.
The default-off rollout gate is not proof that all replicas were upgraded;
deployment coordination must establish that before enabling it. Exact delivery currently supports
delegated-Card Socket.IO connections. The existing fanout API keeps its contract.

### Rooms Between A Card Socket And A Page Socket

A room is exact delivery made two-way: one delegated-Card Socket.IO registration
(`card`) and one signed-in person's platform-session socket (`page`) exchange
small messages through ingress, for example a terminal's keystrokes one way and
its screen the other. Nothing else receives them. The application authorizes
once, at open and at each renewal; ingress forwards in between without running
a handler or writing a Data Bus stream.

Rooms are off by default and have no environment fallback. After every ingress
and processor replica carries this implementation, set
`platform.services.ingress.service.data_bus_rooms_enabled` and
`platform.services.proc.service.data_bus_rooms_enabled` to `true` in the
descriptor. Page members also need
`platform.services.ingress.service.data_bus_room_allowed_origins`: the exact
Origins of the application's pages. A value containing `*` is dropped, and an
empty list admits no page member. Turning the key off refuses new grants,
joins and sends at once.

In an admitted handler, after the application's own authorization:

```python
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.rooms import DataBusRoomPage, DataBusRoomRegistry

rooms = DataBusRoomRegistry(redis, session_manager=session_manager)
card = await publisher.registry.exact_route_for_message(message)   # or registry.exact_route(...)
opened = await rooms.open(card=card, page=DataBusRoomPage(session_id=..., user_id=...))
# or, naming the Card by its principal only:
opened = await rooms.open_for_principal(tenant=..., project=..., bundle_id=..., principal="card:<access id>",
                                        page=DataBusRoomPage(session_id=..., user_id=...))
# Return opened.page_token to the page in the application's own same-origin HTTPS response.
grant = await rooms.renew(tenant=..., project=..., room_id=opened.grant.room_id,
                          generation=opened.grant.generation)            # within ROOM_TTL_SECONDS
await rooms.close(tenant=..., project=..., room_id=..., code="room_revoked",
                  relay=relay)   # the ChatRelayCommunicator: both members are told at once
```

Room creation validates the Card's live registration, original credential
session and authority. Renewal checks the Card and the page's sign-in. A room
expires within 45 seconds and never outlives either credential. The stored
grant holds only the SHA-256 of the page token, which is returned once.

`open(card=route, ...)` opens with that exact route already bound, preserving
the route-based API. `open_for_principal()` verifies the named Card through a
live registration and opens without a socket binding. Until the Card joins,
a page send returns `room_peer_absent` and close targets only the page. A Card
join binds the joining socket with an atomic compare-and-set on a separate
expiring key. Renewal updates the grant expiry and extends the binding's TTL.

Clients use three events. `data_bus.room.join` `{room_id, token?}`: a page
presents the token, from an Origin on the allowlist; a Card socket needs no
token and is admitted when its own live registration (the one ingress recorded
for that socket at connect) belongs to the Card the grant names, in the grant's
app. A registration of another Card, or a registration id the socket does not
hold, is `room_member_mismatch`. The join binds the room to that socket; when
the Card joins from a different socket while the current registration is live,
ingress returns `room_card_bound`. After the current registration ends, a new
live registration can bind and advances the Card epoch. Ingress fences the
previous socket on send and checks the epoch again before delivery. The
page's room generation remains stable. Concurrent bind requests are fenced
by the binding compare-and-set. `data_bus.room.send` `{room_id, n?, data}` forwards `data` (at
most 16 KiB of JSON) to the other member, who receives `data_bus.room.message`
`{room_id, generation, from, n, data}`. A member whose room ends receives
`data_bus.room.closed` `{room_id, code}`. A new `open()` is a new room id; a
page that joins again replaces the previous page socket of that room.
One socket may be a member of several rooms at once (at most 32; a join
beyond that is refused with `room_limit`): a page with two live terminals, or
one Card socket serving several, joins each room on the same connection, and
joining, sending to or closing one room never affects another.

Each send, and each final delivery to the Card, reads the grant and Card
binding together in one Redis request. Output to the page (the high-rate
side) reads neither per frame: the page member keeps the newest Card epoch it
has seen, which only moves forward. A frame from a newer binding is shown at
once, so the first screen after the Card reconnects is never dropped, and a
frame from an older binding is dropped once a newer one has been seen. A frame
that was valid when sent may still reach the same authorized page before it
sees the newer epoch. A closed or lapsed room stops at the next send, and at
the receiving replica's next authority check. Each member's authority covers Card revocation, Control narrowing and sign-out.
A page's message acts on the Card's machine, so its authority is read for every
message a page sends: after access ends, the next one is refused. For the Card's
output it is re-read at least every 5 seconds while the room is used, on the
sending side and on the receiving replica before it emits: that is the bound
within which a revocation stops output without an explicit `close()`. The Card's authority is
re-read on either member's check, and a refused one (or a page's sign-out) ends
the room for both: the grant is removed and the other member receives
`data_bus.room.closed` at once. A page's send also checks that the Card's
registration is still live, so after the relay's socket disconnects (its ingress
replica restarted, for example) the page gets `room_peer_absent`, never `ok`
for a message nobody holds. A member whose own registration ended leaves the
room locally, and neither case ends the room, so the Card can join again from
its new socket; an authority or store that does not answer refuses that one
message and ends nothing; a replica that dies without disconnecting is
noticed when the registration's lease runs out. Each member may send 64
messages a second with a burst of 256; each receiving socket queues at most 256
messages in order. Envelopes carry an internal `room_binding`, cross the
member's existing session Pub/Sub channel, are handled only by the Socket.IO
listener marked as the guarded one, and are emitted with `ignore_queue=True` to
that one socket. The SSE relay and ordinary listeners receive none. Refusals
and logs carry fixed codes only, including `room_disabled`, `room_closed`,
`room_origin_missing`, `room_origin_not_allowed`, `room_token_invalid`,
`room_member_mismatch`, `room_member_moved`, `room_card_rebind_conflict`, `room_card_absent`,
`room_page_session_inactive`, `room_card_<exact code>`,
`room_rate_limited`, `room_message_too_large`, `room_limit` and `room_peer_absent`. Payloads
and token values are never logged or stored.

Delivery is at most once. `n` is the sender's own counter, carried untouched
with the room's `generation`; a receiver that sees a gap in `n`, or a
`data_bus.room.closed`, resynchronizes through the application (for example by
asking for a fresh snapshot over its ordinary request path) instead of
expecting a replay. While a member's socket reconnects, messages to it are
dropped and its sender gets `room_peer_absent`; the application shows that
state (for example "reconnecting") and falls back to its ordinary path until
the member joins again. Room messages cross Redis Pub/Sub in transit, as
other live events do: deployments that carry keystrokes or other private input
through rooms run Redis with TLS and ACLs.

### A Socket Hears That Its Access Changed

A client that signed in with a delegated Card can keep what it knows about its
access fresh without asking often. When Connection Hub announces a change,
ingress sends that Card's sockets one event:

```json
{"event": "delegated_card.changed", "data": {"access_id": "<the Card, or empty>"}}
```

- **It is a hint to ask again, never an answer.** It says nothing about what the
  Card allows now. It can be lost or come twice, so the client still asks at its
  own interval.
- **`access_id` is empty** when the change can concern any Card (a Control that
  stands over many), and after ingress could not hear changes for a while. These
  events are spread over three seconds.
- **Changes shortly after each other** are one event for a socket.
- **Nothing is read or stored for it.** Each ingress replica has one Redis
  subscription for a tenant and project and tells the sockets it holds.

Off by default: set
`platform.services.ingress.service.data_bus_access_changed_enabled` to `true`
(descriptor only).

### Links: The Server Introduces Two Members

A link lets two members find each other and then talk directly, without their
content passing the server. The server does three things: it introduces them, it
says who may connect, and it says stop. It is separate from a room: exactly two
members, no browser-window state, and a check that a room does not have.

- The **owner** is the delegated Card of the machine that owns what the link
  reaches: a terminal, a file, an inbox.
- The **peer** is one page of a signed-in person, or another delegated Card.

Links are off by default. After every ingress and processor replica carries
this implementation, set `platform.services.ingress.service.data_bus_links_enabled`
and `platform.services.proc.service.data_bus_links_enabled` to `true` (descriptor
only, no environment fallback). A page also needs its exact Origin in
`data_bus_room_allowed_origins`, as for rooms. Members in two different networks
also need an [address service](address-service-README.md) to find a direct way.

```python
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.links import DataBusLinkRegistry
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.rooms import DataBusRoomPage

links = DataBusLinkRegistry(redis, session_manager=...)
# The application applied its own rule first: may this person type in this terminal?
opened = await links.open(tenant=..., project=..., bundle_id=..., owner="card:<access id>",
                          purpose="terminal", about="<this terminal>",
                          peer_page=DataBusRoomPage(session_id=..., user_id=..., platform_session_id=...))
# or a second Card: peer_card="card:<access id>"
# Give opened.page_token to the page in the application's own HTTPS response; it is empty for a Card.
await links.renew(tenant=..., project=..., link_id=opened.link.link_id)   # within LINK_TTL_SECONDS, rule applied again
await links.close(tenant=..., project=..., link_id=..., code="person_left", relay=relay)
```

`purpose` (at most 64 characters) and `about` (at most 512) are the
application's words for what it allowed. **The owner serves nothing else on this
link:** what the peer asks for by itself is not proof. A link ends 45 seconds
after it was opened or last renewed, also while it is in use, and never outlives
a member's credential.

**A page without a browser session** joins with
[a token for links only](../../sdk/bundle/auth-bundle-federated-README.md#a-token-for-links-only).
`scoped_page=True` in `links.open` keeps the link for such a connection. Its
token names the purposes it may join (`link_purpose_not_allowed` otherwise);
after the token's end nothing more is sent or delivered on it.

| A member sends | With | It gets |
|---|---|---|
| `data_bus.link.join` | `link_id`, a page also `token` | `role`, `purpose`, `about`, `expires_at`, `peer_joined` |
| `data_bus.link.send` | `link_id`, `n?`, `data` (at most 16 KiB of JSON) | `ok` |
| `data_bus.link.check` (owner only) | `link_id`, `q` (a counter of its own) | the same `q`, `purpose`, `about`, `expires_at`, `valid_ms` |

| A member hears | With |
|---|---|
| `data_bus.link.message` | `link_id`, `from` (`owner` or `peer`), `n`, `data` |
| `data_bus.link.peer_joined` | `link_id` |
| `data_bus.link.closed` | `link_id`, `code` |

**What the server decides, and when.** Every join, send, check and renewal reads
both members' authority from its source: each live Card with the credential its
socket uses, and the person's sign-in. No answer is kept on the server. A
refusal closes the link for both members. An authority that does not answer
gives a code ending in `_unavailable`: nothing is allowed and nothing ends. The
same holds for a live Card whose socket credential is being replaced
(`link_<owner or peer>_credential_unavailable`); such a link cannot be renewed
either, so it runs out if that lasts.

**What the owner does with a check.** On a direct connection the server sees no
message, so the owner's machine asks for it: before it acts on what arrives and
before it sends anything out. A yes counts for `valid_ms` (5 seconds) from the
moment it asked, not from the moment the answer came. Without a current yes it
does neither. This is the bound on every stop: an owner that cannot reach the
server stops by itself.

**One question for all links.** An owner with many links doesn't have to ask for
each one every few seconds. The application may answer all of them in one call,
for example inside the owner's regular report:

```python
answers = await links.renew_held(tenant=..., project=..., bundle_id=..., owner="card:<signed-in access id>",
                                 link_ids=[...], allowed=my_rule, seconds=300,   # my_rule(link) -> bool
                                 relay=relay)
```

It applies the application's rule and both members' authority to every link, and
reads each Card once for the whole question. Each answer has `link_id`,
`seconds` and `code`:

- **`seconds` above 0:** the owner may go on that long, counted from the moment
  it asked. It is at most the `seconds` of the call (600 at most), and never
  longer than a member's credential.
- **`code` ending in `_unavailable`:** no new time, and nothing ends. What was
  allowed before runs on to its own end.
- **Any other `code`:** the link has ended, and both members were told. A link
  of another owner is `link_closed`, like one that is gone.

The price is the bound on the stop. The message below still stops an owner that
can be reached at once. One that can't be reached stops when its time is over,
at most `seconds` after it last asked, instead of 5. Choose per purpose. Take
`owner` from the admitted message's actor, never from its content. Name only
links that are in use: each one named here stays, also when its other member is
long gone.

**The stop.** `data_bus.link.closed` is final: a link id is never used again,
and a yes that arrives after it does not count. It is sent when the application
closes the link, when a request finds a refused authority, when the link ran
out (`link_expired`, within about 5 seconds), and when Connection
Hub announces a changed Card or Control: the replica that holds the owner's
socket then reads the authority at once. That makes the stop faster than the
next check. A sign-out is not announced; the next check finds it.

**Joining again.** A member whose socket ended joins the same link from its next
one while the link lives, a page with the same token and session. The other
member hears `peer_joined` again, and the socket before is refused with
`link_member_moved`.

Delivery is at most once and in order for each sender, also when it sends without
waiting for the answers; `n` is carried untouched. A check does not wait for
messages. Each member may send 64 messages and checks a second with a burst of
256, at most 256 messages wait at once, and one socket may be in 256 links. `data` is never read, stored or logged; members
that do not want the server to be able to read it encrypt it themselves.
Refusals and logs carry fixed codes only, among them `link_disabled`,
`link_closed`, `link_not_joined`, `link_member_mismatch`, `link_purpose_not_allowed`, `link_member_moved`,
`link_token_invalid`, `link_origin_not_allowed`, `link_owner_absent`,
`link_peer_absent`, `link_check_owner_only`, `link_rate_limited`,
`link_message_too_large`, `link_limit`, `link_expired`, `link_page_session_inactive` and
`link_<owner or peer>_<exact code>`.

## Core Envelope

Each message is normalized by ingress before it is written to the stream.

Canonical fields:

| Field | Meaning |
| --- | --- |
| `message_id` | Stable message id generated by client or ingress. Ingress defaults to `dbmsg_<UTC timestamp>`. |
| `tenant` / `project` | Runtime scope resolved by ingress. |
| `bundle_id` | Bundle that owns the handler. |
| `subject` | Domain event or command name, such as `example.document.patch`. |
| `object_ref` | Optional opaque object partition key, such as `document-123`. Data Bus does not resolve this value. |
| `idempotency_key` | Required for mutations; used to dedupe retries. |
| `actor` | Authenticated user/session/principal summary. |
| `payload` | Bundle-defined structured data. |
| `created_at` | Ingress timestamp. |
| `reply` | Optional connected peer/session info for status events back to the UI. |
| `trace` | Optional request/stream ids for diagnostics. |

The client controls only the bundle-owned payload and message intent fields.
Ingress attaches `actor`, `reply`, `trace`, tenant/project, and timestamps from
the authenticated socket context.

## Routing And Partitioning

Data Bus routing is subject based:

```text
messages[].subject -> @data_bus_handler(subject="...")
```

Data Bus stream ownership is bundle based:

```text
kdcube:data-bus:{tenant}:{project}:{bundle_id}:messages
```

Object serialization is optional and explicit:

```text
messages[].object_ref
  + @data_bus_handler(partition_by="object_ref", ordering="serial_per_partition")
  -> one active handler for tenant/project/bundle/subject/object_ref
```

Use conversation `target.agent_id` only for the conversation event bus. Data Bus
does not select handlers by `agent_id`; use `subject` for handler routing and
`object_ref` for object partitioning.

## Stream Layout

Stream naming is bundle scoped:

```text
kdcube:data-bus:{tenant}:{project}:{bundle_id}:messages
kdcube:data-bus:{tenant}:{project}:{bundle_id}:results
kdcube:data-bus:{tenant}:{project}:{bundle_id}:dlq
```

If strict per-object FIFO becomes required, add object streams or a runtime
scheduler:

```text
kdcube:data-bus:{tenant}:{project}:{bundle_id}:object:{object_ref}:messages
```

The current implementation uses a bundle stream plus runtime per-object locks.
The guarantee is serial active handler execution per partition, not strict FIFO.

## Ordering And Concurrency

Redis Streams preserve append order in a stream. Redis consumer groups ensure a
message is claimed by one consumer at a time.

They do **not** by themselves guarantee that two messages for the same canvas,
issue, or other object will never be handled concurrently by different workers.

The SDK runtime must own this guarantee when a handler requests it:

```python
@data_bus_handler(
    subject="example.document.patch",
    operation_id="document.patch",
    partition_by="object_ref",
    ordering="serial_per_partition",
    idempotency="required",
)
async def handle_document_patch(ctx, message):
    ...
```

For `serial_per_partition`, the runtime:

1. derive the partition key from `object_ref`;
2. acquire a short-lived Redis lock for that partition before calling the
   handler;
3. extend or release the lock safely while the message is in progress;
4. retry or requeue when the lock is unavailable;
5. still require storage-level idempotency and optimistic concurrency checks.

Important: `serial_per_partition` means no concurrent handler execution for the
same partition. It is not strict FIFO when messages are retried, claimed late,
or moved through a dead-letter path. Strict FIFO is a separate ordering mode,
for example a future `ordering="fifo_per_partition"`.

For collaborative objects such as board state, the durable storage remains the
authority. A patch must include `base_revision`, and the storage layer must
reject stale updates or return a conflict.

### Concurrent messages per application (opt-in)

By default an application's worker runs one message at a time: it claims the
next only after the current one finishes. A handler may ask for more:

```python
@data_bus_handler(
    subject="speech.transcribe",
    operation_id="speech.transcribe",
    max_concurrency=4,        # up to 4 of this handler's messages at once
)
async def transcribe(ctx, message):
    ...
```

The time limit of an application's handlers is an application property,
`data_bus.handler_timeout_seconds` (for example 900); without it
`DATA_BUS_HANDLER_TIMEOUT_SECONDS` (120) applies. A value that is not a number
of seconds above 0 and at most one day is logged and ignored. Changing it
restarts that application's worker.

- The worker's capacity is the largest `max_concurrency` among the
  application's handlers. With capacity 1 (every handler at the default) the
  worker keeps the serial loop, unchanged.
- With capacity N it claims a new message whenever fewer than N are in
  progress, and runs each in its own task. Each handler still runs at most its
  own `max_concurrency` messages at once.
- Partition locks still apply: with `serial_per_partition`, two messages of
  the same partition never run at the same time, even with free capacity. The
  second one finds the lock busy and is requeued, as before.
- On stop, in-flight messages get `DATA_BUS_DRAIN_SECONDS` (30) to finish. On
  cancel (a reload or shutdown) they are cancelled at once, as the serial
  loop's message is. A cancelled message stays pending and runs again as soon
  as the app's next worker finds it ready (below).
- `max_concurrency` is between 1 and 64.

The application's work must tolerate the concurrency it asks for: storage
idempotency and optimistic concurrency checks stay required.

## Handler Registration

Bundles must not start ad-hoc Redis consumers. The SDK exposes a bundle-facing
registration API and the runtime manages lifecycle, retries, and shutdown.

Example decorator:

```python
from kdcube_ai_app.apps.chat.sdk.data_bus import data_bus_handler

@data_bus_handler(
    subject="example.document.patch",
    operation_id="document.patch",
    partition_by="object_ref",
    ordering="serial_per_partition",
    idempotency="required",
)
async def handle_document_patch(ctx, message):
    result = await ctx.bundle.document_store.apply_patch(
        actor=message.actor,
        object_ref=message.object_ref,
        idempotency_key=message.idempotency_key,
        payload=message.payload,
    )
    await ctx.reply.ok(result)
```

Runtime code:

- decorator metadata is collected in the bundle interface manifest;
- Socket.IO ingress writes accepted packages to the bundle stream;
- the processor-owned Data Bus runtime reconciles bundle manifests, enforces
  effective bundle and handler visibility, and starts one managed worker per
  bundle with registered handlers.

The bundle manifest exposes registered subjects as `data_bus_handlers`.

`operation_id` is the application-owned permission identity. An explicit value
opts this handler into delegated application-operation Card enforcement and can
be shared with an `@api` declaration for the same effect. KDCube then checks
the canonical reference
`urn:kdcube:application-operation:<application-id>:<operation-id>`.

When `operation_id` is omitted, the manifest derives
`data_bus.<subject>` as a distinct identity, but the handler retains the
pre-policy Data Bus behavior. This compatibility rule prevents an upgrade from
silently denying existing handlers whose Cards could not previously select a
Data Bus-only operation. New delegated handlers should declare the operation
explicitly. Do not reuse one explicit id for handlers that have different
effects or authorization requirements.

### A handler that admits its own message (opt-in)

The worker admits every message before its handler runs: it reads the sender's
live delegated Card, writes the fresh roles, grants and operations onto the
actor, and refuses what the Card, the application operation policy, the
platform's own authority or the handler's visibility no longer allows.

Ingress and the live-session, room and link checks decide on no operation: they
ask only whether the Card is valid and what it grants on the resource, so Redis
sends them no list of operations. A message therefore reaches the worker without
any operation, on the durable and on the transient lane.

A handler that first waits, for a work slot for example, and must decide on the
Card as it is when it acts would read the Card a second time. It can make the
worker's admission itself instead, once, at that moment:

```python
@data_bus_handler(subject="board.command.v1", idempotency="required", admission="handler")
async def command(self, ctx, message):
    async with self.work_slot():
        actor = ctx.actor
        if ctx.admits_late:
            admission = await ctx.admit()
            if admission.rejection is not None:
                return admission.rejection
            actor = admission.actor
        return await self.run_command(actor, message.payload)
```

```yaml
# bundles.yaml, the app's props
data_bus:
  handler_admitted_subjects: [board.command.v1]
```

- **Both are needed,** the argument in the code and the subject in the property.
  With one of them missing the worker admits the message, as for every other
  handler. For a listed subject it logs why
  (`handler_admitted_subject_not_declared`,
  `handler_admitted_subject_without_handler`,
  `handler_admitted_subjects_invalid`). A handler that declares it and isn't
  listed logs nothing: that is how it is switched off. Taking the subject out of
  the property is the way back; a change restarts that application's worker.
- **`ctx.admits_late`** says whether the handler has to admit this message. It
  is false for a sender without a delegated Card: the worker has admitted it.
- **Before `ctx.admit()` the actor has no rights.** It names who sent the
  message (the user, the session, the Card's id, client, grantor and delegate)
  and has no roles, permissions, grants or operations, in `ctx.actor`,
  `message.actor`, the bound auth context and calls to other applications.
- **`ctx.admit()`** returns `.actor`, the admitted actor, or `.rejection`, the
  finished result to return: the same refusal and code the worker gives. It
  raises nothing for a Card that cannot be read, so the message is not retried.
  It also gives the fresh rights to `ctx.actor`, the bound auth context and
  calls to other applications; `message.actor` stays without rights.
- **`ctx.admit(operations=[...])` asks only for what this act decides on.** The
  Card's list of operations is most of what a check reads, and the named ones
  are all that leaves Redis. Everything else is checked as without names.
  - The actor's `operations` and `resource_operations` then hold those of the
    named ones the Card has, and `*` if it has that. `operations_asked` beside
    them lists the named ones.
  - **What is not in `operations_asked` is unknown, not refused.** Put the
    question into one function that raises an error for such an operation, and
    read the lists nowhere else. Without names there is no `operations_asked`
    and the lists are whole.
  - The operation of the handler itself (`operation_id`) is asked as well,
    without being named.
  - An application that also runs on a platform without this asks first:
    `"operations" in inspect.signature(ctx.admit).parameters`.
- **Await it in the handler's own task.** A task started before it keeps the
  context without rights.
- **Nothing is kept.** A second call reads the Card again, and a refusal takes
  the rights of the first call back. A message queued again after a failure
  starts without rights.
- **An answer without an admission is not sent.** When such a handler returns
  anything but a refusal and its latest `ctx.admit()` did not succeed, the
  caller gets `rejected` with `handler_not_admitted`. This holds back the
  answer, not what the handler already did: act only after the admission. What
  it sends itself before that, with `ctx.reply` or `ctx.comm`, goes out at once.
- A missing idempotency key is still refused before the handler runs.
- Only a durable async handler can declare it. An application that also runs on
  a platform without this option asks first:
  `"handler" in getattr(bundle_loader, "DATA_BUS_ADMISSION_MODES", ())`.

## The Transient Lane

Some subjects are light signals that are worth nothing a moment later: a
cursor move, a "still here" beat, a selection highlight. Storing each one in the
stream, its result record, retries and DLQ costs more than the signal is
worth. The transient lane carries such a subject on the application's Redis
Pub/Sub channel instead: **at most once, stored nowhere**.

**Which subjects go there.** Only the subjects the application declares, in two
places that must agree:

- the application property `data_bus.transient_subjects`, a list of subjects;
- the handler, `@data_bus_handler(subject=..., delivery="transient")`.

`delivery` is `"durable"` by default (the stream, as above). Its accepted values
are `DATA_BUS_DELIVERY_MODES = ("durable", "transient")` in
`kdcube_ai_app.infra.plugin.bundle_loader`, beside `data_bus_handler`; any other
value (`"Transient"`, `""`, `None`) is refused when the app is loaded. An app
that must also load on an older platform reads
`getattr(bundle_loader, "DATA_BUS_DELIVERY_MODES", ())` before passing
`delivery=`. A transient handler cannot use `ordering="serial_per_partition"`
(a transient message is never retried, so it takes no partition lock).

When proc loads the app, only the subjects declared in both places are active
on the transient lane. **A mismatch never stops the app's durable handlers**
(a rollback of the code or of the descriptor can leave the two apart); it
leaves only the mismatched subject inactive, with a warning that names its
code:

| Code | Case | What happens |
| --- | --- | --- |
| `transient_subject_handler_durable` | listed, but its handler is durable | ignored as transient: ingress still PUBLISHes it, no replica runs it |
| `transient_subject_without_handler` | listed, but no handler | ignored |
| `transient_handler_not_listed` | a transient handler the property omits | not subscribed; ingress treats the subject as durable |
| `transient_subjects_invalid` | the property is not a list of subject strings | no subject of the app is transient (ingress and proc alike) |
| `transient_props_unavailable` | the app's props could not be read | every transient handler idle until a read succeeds |

A transient handler runs only from the live channel: a stream entry for its
subject (from an omitted property, or a server-side
`DataBusPublisher.publish`) is acknowledged without running it, with a
`transient_handler_on_stream` warning and error reply, and nothing more is
recorded (no result, no DLQ). An app whose handlers are all transient and all
inactive gets no worker.

A props read that fails is never read as empty props. Proc keeps the last good
read for that app; without one it retries the read twice (after 0.2 s and
0.5 s) and, if that fails too, runs only the durable handlers until a later
reconcile reads the props. A change in the active transient subjects restarts
the app's worker with them.

```yaml
# bundles.yaml, the app's props
data_bus:
  transient_subjects: [board.cursor, data_bus.presence.heard]
```

```python
@data_bus_handler(subject="board.cursor", delivery="transient")
async def on_cursor(self, ctx, message):
    ...
```

**The gate.** `platform.services.<component>.service.data_bus_transient`
(`enabled`, default `false`; `max_bytes`, default 65536), read separately by
`ingress` and `proc` (`PLATFORM.SERVICE.DATA_BUS_TRANSIENT`, descriptor-only;
see the settings under "Presence" above). With stock descriptors nothing
changes: an app that declares no transient subject publishes exactly as before.

**Ingress.** A client `data_bus.publish` runs the same admission as a durable
publish (credential, rate limits, registration, app enabled). Then, for each
message whose subject the app lists, ingress does not XADD: it PUBLISHes the
message envelope (`kdcube.data_bus.message.v1`, the same shape the stream
holds) on `kdcube:data-bus:{tenant}:{project}:{bundle}:live`
(`data_bus_live_channel`). The accepted item is
`{"message_id": ..., "subscribers": n}`, `n` being the proc replicas that
received it. A durable subject in the same package is XADDed as today. The
refusal codes (`rejected[].error_type`):

| Code | Meaning |
| --- | --- |
| `transient_disabled` | the ingress gate is off; the listed subject is refused, never stored instead |
| `transient_no_subscriber` | PUBLISH reached no proc replica: the message was lost |
| `transient_too_large` | the message's JSON `payload` is over `max_bytes` (`limit_value`, `observed`) |
| `transient_publish_failed` | Redis did not take the PUBLISH |
| `subject_reserved` | a client published `data_bus.presence.heard`, which only ingress itself sends |

**Proc.** When the proc gate is on, the Data Bus worker of each app with a
transient handler subscribes to the app's live channel; every proc replica
receives every message. For each one, the replica that first sets
`kdcube:data-bus:{tenant}:{project}:{bundle}:live-run:{message_id}`
(`SET NX EX 60`, the value names the replica) runs it; the others skip it. The
handler gets the same actor admission as on the durable lane (live delegated
Card, application operation, app and handler visibility) and the same
`DataBusContext`, with `stream_id=None`. Nothing goes to a stream, a result
record, a retry or the DLQ. A refusal or a failing handler is logged without the
payload and answered with one `kdcube.data_bus.error` reply when the message
has a reply route; success sends no default reply. A replica holds at most
1024 transient messages at once and drops beyond that; a lost subscription is
re-made, and what was published meanwhile is lost. With the proc gate off the
transient handlers stay idle, so ingress answers `transient_no_subscriber`.

**Presence batches** ("Presence" above) travel on the same channel. The worker
turns a `kdcube.data_bus.presence_heard.v1` envelope into a `DataBusMessage`
with subject `data_bus.presence.heard`, the batch's `message_id` and its
`payload` (`principals`, `at`), no actor and no reply route, and runs it, once
across proc replicas, on the app's
`@data_bus_handler(subject="data_bus.presence.heard", delivery="transient")`
(listed in `data_bus.transient_subjects` like any transient subject). That
subject is taken only from a presence envelope, never from a client message.

**A heartbeat-like subject** (a beat every few seconds per client) follows three
rules:

- **Each message needs its own `message_id`.** The run marker lasts 60 s, so a
  second message with the same id within 60 s is dropped as a duplicate. Omit
  `message_id` (ingress then makes a fresh one) or make it unique per beat.
- **A transient handler may answer with `publish_exact`**
  (`DataBusLiveSessionPublisher.publish_exact`, "Exact Delivery" above). That
  keeps its own gate (`data_bus_exact_delivery_enabled`) and its own 64 KiB
  limit on the data; the transient gate does not open it.
- **`transient_no_subscriber` means the message was lost.** A client must not
  fall back to the durable lane for it: the next beat replaces it, and a
  durable copy would store exactly what the app declared not to store.

The transient lane is the client `data_bus.publish` path. A server-side
`DataBusPublisher.publish` writes to the stream for any subject, and a
transient handler does not run from there (above).

## Producer APIs From Bundle Runtimes

Browser clients are not the only Data Bus producers. Bundle code that is
already running in proc, and trusted tools running in isolated execution, can
publish the same durable messages through the current communicator.

This does not merge the Data Bus with normal chat/service events. The
communicator is a convenience facade with separate methods:

- `comm.service_event(...)`, `comm.project_event(...)`, `comm.delta(...)`, and
  related chat methods publish transient UI/conversation relay events.
- `comm.data_bus.publish(...)` and `comm.data_bus.publish_and_wait(...)` write
  durable Data Bus records to the bundle stream and do not create conversation
  `external_events[]`, timeline blocks, or ReAct turns by themselves.
- A Data Bus handler may reply to the client through normal relay fanout after
  applying the durable mutation. That reply is a notification/result, not the
  durable message itself.

Use this when a tool or bundle operation must route a state mutation through
the same `@data_bus_handler(...)` path as the browser. For example, a ReAct tool
that patches a collaborative document should not bypass the document handler just
because it is running server-side.

Entrypoint or tool code with access to the current communicator can call:

```python
comm = get_current_comm() or self.comm

ack = await comm.data_bus.publish(
    bundle_id="example-docs@1-0",
    subject="example.document.patch",
    object_ref="document-123",
    idempotency_key="tool-op-2026-06-07-10-20-30-123456789",
    message_id="dbmsg_2026-06-07-10-20-30-123456789",
    reply=True,
    payload={
        "base_revision": 17,
        "operations": [
            {"op": "update_item", "item_id": "item-17", "set": {"title": "Review"}}
        ],
    },
)
```

For command-like tool calls that need the applied result before returning to
the model, use `publish_and_wait(...)`:

```python
result = await comm.data_bus.publish_and_wait(
    bundle_id="example-docs@1-0",
    subject="example.document.patch",
    object_ref="document-123",
    idempotency_key="tool-op-2026-06-07-10-20-30-123456789",
    message_id="dbmsg_2026-06-07-10-20-30-123456789",
    reply=True,
    timeout_ms=20_000,
    payload={"base_revision": 17, "operations": []},
)
```

Inside generated code or trusted isolated runtimes, use the request-local
helpers:

```python
from kdcube_ai_app.apps.chat.sdk.runtime.comm_ctx import (
    data_bus_publish,
    data_bus_publish_and_wait,
)

result = await data_bus_publish_and_wait(
    bundle_id="example-docs@1-0",
    subject="example.document.patch",
    object_ref="document-123",
    idempotency_key="tool-op-2026-06-07-10-20-30-123456789",
    message_id="dbmsg_2026-06-07-10-20-30-123456789",
    reply=True,
    payload={"base_revision": 17, "operations": []},
)
```

`reply=True` means the publisher copies reply metadata from the current
request, if any, so the later handler result can be delivered to the connected
peer/session. It is optional. The durable mutation must not depend on a live
peer.

The SDK default `message_id` is timestamp-readable (`dbmsg_<UTC timestamp>`),
but bundle code should still pass explicit timestamp ids for idempotent domain
mutations. Avoid random ids for persisted domain objects; use semantic prefixes
such as `ticket_` or a bundle-owned prefix that makes the object kind obvious
in logs and timelines.

## Replies And Client Updates

Data Bus processing is durable. Client updates are a separate delivery concern.

A handler can reply through comm when a connected peer or session is present:

```python
await ctx.reply.ok({
    "type": "example.document.patch.applied",
    "document": result.document_summary,
})
```

The runtime publishes replies through the existing comm relay, using the
`reply` metadata captured at ingress. If no peer is connected, the data change
still persists and the UI can observe it later through normal fetch/refresh.

## Conversation Bridge

The Data Bus stays outside ReAct timelines by default.

To wake or inform an agent from a handled Data Bus message, the bundle creates
an explicit conversation submission with `external_events[]` through the
conversation ingress path. That submission then has conversation/turn semantics
and may produce `conv:ev:` event paths, timeline blocks, summaries, and compaction
records.

This keeps bundle state traffic separate from conversation history while still
allowing deliberate bridges.

## Usage Pattern

For browser widgets, the practical pattern is:

```text
client creates mutation message
  -> socket.emit("data_bus.publish", package, ack_handler)
     or POST /sse/data_bus.publish?stream_id=...
  -> ack says accepted/partial/rejected by ingress for stream admission
  -> handler later calls ctx.reply.ok/conflict/error
  -> UI receives chat_service status event for the same session/peer
  -> UI fetches durable state if it needs the full object
```

The ack is not the durable object result and does not prove that a handler
exists. It confirms stream admission. Handler absence, handler visibility
failure, partition conflicts, and domain validation failures are proc-side
results.

The handler result should be compact. If the client needs full state after a
successful mutation, it should call the bundle's normal read API.

## Runtime Processing

The runtime consumes the bundle stream with a Redis consumer group:

```text
kdcube:data-bus:{tenant}:{project}:{bundle_id}:handlers
```

A process creates the group on its first use of the stream, not before every read.
When Redis has lost the stream or the group, the read says so; the worker creates
the group again and reads the stream from its start.

The group is created lazily by the processor-owned Data Bus runtime when a
bundle with `@data_bus_handler(...)` methods is active.

Processing flow:

1. `XREADGROUP` reads a message from the bundle stream.
2. The runtime decodes and validates the normalized record.
3. The runtime loads the active bundle manifest and effective bundle props.
4. The runtime verifies the bundle is enabled and visible to the actor.
5. The runtime finds the registered handler by `subject`.
6. For a delegated application-operation Card and a handler with explicit
   `operation_id`, the runtime derives the exact app-scoped reference and
   verifies that it is selected.
7. The runtime verifies handler `user_types` / `roles` visibility.
8. If no handler exists or access is denied, the runtime writes a failure
   result, emits the correlated error when reply metadata exists, and then
   acknowledges the stream item.
9. If the handler uses `serial_per_partition`, the runtime acquires the
   partition token lock before invoking bundle code.
10. The handler mutates bundle-owned durable storage.
11. The runtime writes a result record and emits an optional reply when reply
   metadata exists.
12. The runtime acknowledges the stream item after the durable mutation and
   result handling path completes.
13. Retryable failures remain pending or are requeued according to the runtime
   retry policy.
14. Non-retryable failures or exhausted retries go to the DLQ.

**A message in progress stays with its worker.** A pending entry whose idle
time passes `DATA_BUS_AUTOCLAIM_IDLE_MS` (60 s) is taken by another worker
with `XAUTOCLAIM`. That recovers the messages of a worker that stopped, but
before the fix nothing reset the idle time while a handler ran, so a handler
running past it (the default handler timeout is 120 s) could be claimed and run a
second time; with a partition lock, the second worker requeued a copy that ran
again later. Now, while a message is processed, the worker resets its idle
time every `min(20, DATA_BUS_AUTOCLAIM_IDLE_MS / 3)` seconds. It uses one
atomic script: only while the entry is still pending for this exact consumer,
`XCLAIM` it to the same consumer with `JUSTID`, which does not raise the
delivery count. An entry already acknowledged, or taken by another consumer,
is left as it is, so a late refresh never takes a message back. The partition
lock's own renewal is unchanged.

**A message that arrives while its app is not ready runs as soon as it is.**
While an app reloads, the worker claims its messages, finds the app not ready
(`ApplicationNotReadyError`), and leaves each one pending: it is deferred, not
acknowledged. Before, only the autoclaim sweep took a deferred message again,
after `DATA_BUS_AUTOCLAIM_IDLE_MS` (60 s), which is as long as a client waits
for the outcome, so a call made during a reload of about 12 s answered after
60 to 100 s, or as an unknown outcome. Now each process remembers its deferred
claims per app (stream entry, group, consumer, message id; at most 1000 per
app). Within one claim wait (about 1 s) of the readiness registry reporting the
app ready, the app's worker takes them back and runs them, and the list is
cleared. The list belongs to the process, not to the worker, because a reload
starts the app's worker again under the same consumer name.
- A remembered claim is taken back with one atomic script, only while the
  entry is still pending for the same consumer: a message another worker took
  meanwhile, or one already acknowledged, is not run again. A message already
  running in this worker is not started twice.
- An app that never becomes ready keeps its messages pending, and the
  autoclaim sweep stays the fallback, as it is after a crash, for claims
  beyond the limit, and for an app that is removed.

**A message that was running when its app reloaded runs again as soon as the
next worker is ready.** A reload cancels the app's worker at once, and a
message it was running stays pending, never acknowledged. Before, only the
autoclaim sweep took it again, after `DATA_BUS_AUTOCLAIM_IDLE_MS` (60 s) from
the claim's last keep-owned refresh plus the sweep's own wait, so the caller
waited 86 to 119 s for its answer even when the reload's handler gap was under
2 s. Now a claim cancelled while it runs is remembered in the same per-process
list as a deferred one, and the app's next worker, which runs under the same
consumer name, takes it back and runs it within one claim wait of the app being
ready.
- The handler runs again from the start: a Data Bus message is delivered at
  least once, as it is when the autoclaim sweep takes it, only sooner.
- A message acknowledged before the cancel is not pending any more, so it is
  not taken back.
- When an app is removed (by `remove_bundle`, or because it left the
  registry), its remembered claims are cleared after its worker has stopped,
  so nothing of it is re-run. An app that is only not ready, as during a
  reload, keeps them for its next worker.
- Nothing is read in the steady state, when no claim was deferred.
- The deferral log line names the message's operation (the payload's
  `operation`, for example `control.pull`), never the payload.

**A message the process held when it shut down runs again as soon as the next
process is ready.** The remembered list lives in the process, and the next
process runs under another consumer name, so before this a message running or
deferred at a platform restart waited for the autoclaim sweep: a call made
across a restart waited 60 s or more. Now, on a graceful shutdown, once every
worker has stopped, the worker manager releases each remembered claim to its
group: one atomic script that, only while the entry is still pending for the
consumer that took it, sets its idle time to `DATA_BUS_AUTOCLAIM_IDLE_MS`
(`XCLAIM ... IDLE`, with `JUSTID`, so the delivery count is not raised). The
next autoclaim by any consumer of the group, in the next process or another
replica, takes it at once.
- The release takes at most 3 s of the shutdown; what it does not reach, and
  everything after a crash, waits for the sweep, as before.
- An entry another consumer already took, or one acknowledged, is not
  released.
- The handler runs again from the start, as with any redelivery.

A terminal result is completed in this order: result record (for a publisher
that waits), optional DLQ record, correlated reply, stream acknowledgement. If result persistence or
reply delivery fails, the runtime does not acknowledge the claim. Handler
retry policy applies to handler invocation failures; a reply-delivery failure
is not reclassified as a handler failure and does not trigger an immediate
second invocation of bundle code.

Suggested result record shape:

```json
{
  "schema": "kdcube.data_bus.result.v1",
  "message_id": "dbmsg_2026-06-07-10-20-30-123456789",
  "status": "ok",
  "subject": "example.document.patch",
  "object_ref": "document-123",
  "data": {
    "revision": 18
  },
  "processed_at": "2026-06-05T00:00:02Z"
}
```

Retention is operational policy:

- message stream: a message leaves with its acknowledgement;
- results: one key per publisher that waits, for its wait plus a margin;
- DLQ stream: longer retention and alertable.

The message stream is bounded by age, never by a count cap on insert. A
count cap (`XADD ... MAXLEN`) removed the oldest entries whether or not every
consumer group had read and acknowledged them, so an unread or pending message
could lose its body while still listed as pending.

- **Message stream: only what is in flight.** By default one atomic script
  acknowledges a message and removes it. Recovery needs nothing more: a message
  whose worker died is unacknowledged, stays, and is taken by another worker.
  Unread entries, pending entries, and any entry of a stream whose groups are
  unknown stay. With a second consumer group on the stream an entry stays until
  every group has acknowledged it. Finished work is explained by the logs, the
  DLQ and the application's own receipts.
- **Keeping finished messages for a time is a choice.** The service descriptor
  key `platform.services.<ingress|proc>.service.data_bus_message_retention_seconds`
  (default 0) keeps them that long, for reading old traffic. It costs memory for
  every message: at 250 messages a second of 10 KB, 60 seconds took 152 MB and
  the default 0.2 MB. Removal is then by age, in one Lua script that computes the
  boundary from the server clock and from every group's earliest pending ID and
  last-delivered ID, then runs `XTRIM key MINID ~ <boundary> LIMIT n`. So one
  message that stays pending keeps every later one too. It does not use XTRIM's
  own `ACKED` option: with `~ ... LIMIT`, that removed nothing on Redis 8.4.0.
- **Results: one key per publisher that waits, for as long as it waits.**
  `publish_and_wait` says so in the message (`trace.result_wait_ms`) and polls
  for the result. For every other message the reply goes over the session and
  no result is stored. The result is kept under its own key,
  `kdcube:data-bus:{t}:{p}:{bundle}:result:{message_id}`, for the declared wait
  plus 300 seconds, at least a minute, at most a day; then Redis drops it.
  Nothing else reads a stored result (the chat UI and every other client get
  theirs over the session), so a result whose caller has stopped waiting has no
  reader. A result body above `DATA_BUS_RESULT_INLINE_BYTES` is stored by
  reference, as before. Earlier versions kept results only in a stream
  (`...:results`) capped only by count (`DATA_BUS_RESULT_STREAM_MAXLEN`, 10,000):
  a busy app filled it within hours and the stream then kept its last 10,000
  results, read by nobody. For one release a result is still appended there
  too, with that cap, so that a caller of the earlier version finds it during a
  rolling deploy, and a caller of this version still finds one an earlier worker
  appended. The sweep below removes that stream's entries once no caller can
  wait for them (a day). The next release drops the stream copy and the
  fallback.
- **DLQ stream: bounded entries, seven days, and the count cap.** A
  dead-letter entry keeps its whole envelope (message id, subject, object, idempotency key, actor,
  reason) and at most 16,384 UTF-8 bytes of the failed body and of the
  details. A larger value becomes
  `{"schema": "kdcube.data_bus.dlq_body.v1", "truncated": true, "bytes", "sha256", "head"}`,
  where `head` is the first bytes, cut on a character boundary. An unreadable
  record is bounded per field. After each DLQ write, entries older than seven
  days (by stream ID, on the server clock) are removed with an exact
  `XTRIM MINID`. It is not the approximate `~` form, which removes only whole
  stream nodes (100 entries by default), so a small DLQ would keep old
  entries. A refused trim never fails the write. Both values are fixed
  policy, not configuration: no environment variable changes them, and a
  different window is a new policy decision. `DATA_BUS_DLQ_STREAM_MAXLEN` (10,000) stays as a
  second bound. Measured before this: 178 entries held 18 MB (p90 568 KB, max
  761 KB), so the count cap alone allowed several GB. On deploy, the first
  DLQ write removes the existing entries older than seven days.
- **When trimming runs.** The message trim removes what an acknowledgement could
  not: entries another group still needed, and entries kept for a time. It runs
  after writes and acknowledgements, and also on a timer: every 600 seconds
  one proc of each tenant and project (a `SET NX EX` marker,
  `kdcube:data-bus:{t}:{p}:retention-sweep`) walks that scope's Data Bus streams
  with `SCAN` and applies each stream's own age rule (message retention over
  acknowledged entries, the results stream's one day, the DLQ's seven days), so
  a stream nothing touches is held to it too
  (`apps/chat/sdk/runtime/data_bus/retention_sweep.py`).
- **A stream nothing writes for seven days is deleted** by that sweep, consumer
  groups included, when its app is not deployed on the service, or when no
  consumer group reads it. A deployed app's consumed stream is never deleted,
  only trimmed: its group and its unread work stay. The deployed set is the
  service's last registry reconcile; when it is empty, or lost an app since the
  previous sweep, the sweep deletes nothing and only trims, so a reconcile that
  read an empty or partial registry cannot remove a deployed app's streams. A
  real removal is deleted one sweep later, once the smaller set has held. Both
  values are fixed policy, like the DLQ's window. Found on one local runtime, where the streams
  of three apps no longer used held 80 MB of its 146 MB, some entries 90 days
  old.
  - *Message stream:* after a terminal acknowledgement, at most once per
    stream every five seconds per process. One call removes at most 1,000
    entries (`DATA_BUS_TRIM_LIMIT`), approximately (`~`).
  - *DLQ:* after a DLQ write, at most once per stream every five seconds per
    process. One exact call removes every entry past the seven days. It
    takes no `DATA_BUS_TRIM_LIMIT`; the DLQ count cap bounds it. The count
    cap is not a seven-day minimum: past 10,000 entries the oldest go sooner.

Application storage, receipts, and journals own durable audit history. Redis
memory is backstopped by the server's `maxmemory` with `noeviction`, never by
dropping work. At that limit Redis refuses new writes. This is not yet a byte
budget: byte admission with completion reserves, and references for large
bodies, are separate work.

The local and all-in-one compose files pass `REDIS_MAXMEMORY` (default `0`,
unlimited) and `REDIS_MAXMEMORY_POLICY` (default `noeviction`). Set the
ceiling only after the protected backlog fits under it.

They also pass Redis's snapshot rule as `REDIS_SAVE`, which the CLI renders
from `infra.redis.save`; without it Redis keeps its default
`3600 1 300 100 60 10000`. A dev runtime sets `3600 1 300 100`: under constant
heartbeat traffic the `60 10000` rule rewrote a 422 MB snapshot about 48 times
an hour on a development runtime (about 20 GB of writes an hour, a fork running 19% of the
time). Without that rule a Redis crash can lose up to five minutes of writes.

Built-in defaults: finished messages kept 0 seconds,
`DATA_BUS_TRIM_LIMIT=1000` and `DATA_BUS_TRIM_INTERVAL_SECONDS=5`. The window
is set in the service descriptor (above); the environment variable
`DATA_BUS_MESSAGE_RETENTION_SECONDS` is read only when the descriptor has no
value. The former `DATA_BUS_STREAM_MAXLEN` is ignored and logged. Any exposed
override belongs in deployment descriptors; an environment-only override is
not a public configuration contract.

## Security

Ingress must:

- resolve tenant/project from the authenticated platform context;
- verify token/session integrity for platform-authenticated sockets;
- verify federated token scope and backing session when a federated token is
  used;
- verify that the target bundle exists and is enabled in the active registry;
- reject client-supplied tenant/project/actor overrides;
- attach actor and reply metadata from the authenticated connection;
- cap JSON payload size;
- reject unexpected binary data in the JSON package;
- avoid logging user-authored payload bodies.

Bundle admission reads the current registry and effective properties. For
examples shipped in the platform image, declared entrypoint IDs are discovered
once per resolved immutable entrypoint path and retained in a process-local,
single-flight 256-entry LRU, including an unloadable entrypoint's negative
result. After warm-up, registry reads reuse that discovery metadata. Cold or
evicted paths still perform discovery. A new image uses a new process; a
content-addressed shared copy uses a new path. The cache stores only IDs:
existence, example inclusion, allowlist admission, disabled state, and live
Card/parent authority continue to be checked at their operation boundaries.

Proc must:

- load bundle manifests and handler metadata;
- apply effective bundle props;
- enforce an explicitly declared Card-selected application operation before
  handler code;
- enforce bundle `allowed_roles` and handler `user_types` / `roles`;
- reject unknown subjects;
- enforce handler idempotency and partition policy before invoking bundle code;
- write result/DLQ records for handler admission or execution failures.

For a handler that admits its own message (`admission="handler"`, see above),
the operation and visibility checks run inside its `ctx.admit()`; until then its
actor has no rights.

Handlers must still perform domain authorization. For example, a board handler
must verify that the actor can read or mutate the selected board.

## Observability

Data Bus ingress logs one line per accepted message, at DEBUG, as metadata:

```text
[data_bus.publish] accepted tenant=... project=... bundle=... subject=... object_ref=... message_id=... stream_id=... sid=... index=... of=... bytes=...
```

The Socket.IO relay logs each `kdcube.data_bus.*` reply it emits at DEBUG as
well (`[socketio.relay] emitting live service event ...`); `connection_hub.*`
events stay at INFO. A rejected package or message is answered in the publish
ack. A valid message the stream fails to take logs one WARNING,
`[data_bus.publish] stream write failed ... message_id=... index=... error=<exception class>`,
without the payload or the exception text; other WARNING and ERROR lines are
unchanged. Why DEBUG: idle agent
clients publish a few commands a second per deployment, and four INFO lines per
command came to about 12,000 log lines every ten minutes with nothing
happening. To trace individual messages, set the `kdcube.data_bus.socketio`
and `kdcube_ai_app.apps.chat.ingress.socketio.chat` loggers to DEBUG.

Bundle handlers and storage layers should separately log durable facts such as
revision or object creation:

```text
[domain.revision] created object_ref=document-123 revision=18 ref=...
```

Do not log user-authored payload bodies in ingress or storage metadata logs.

### Room timing (default off, sampled)

`platform.services.ingress.service.data_bus_room_timing_enabled: true` turns on
two sampled INFO lines on the `kdcube.data_bus.rooms` logger. They split a room
message's latency into its ingress parts. Like every room key, it is
descriptor-only: there is no environment fallback, and it is false when absent.
Each line is logged at most once per room every 10 seconds, separately for each
side. While the key is off, no line is logged, no envelope is stamped and no
probe runs.

The sending ingress logs, for one `data_bus.room.send`:

```text
Data Bus room send timing room_id=... from=page result=ok send_ms=... renewal_wait_ms=... recheck_ms=... redis_ms=... publish_ms=... loop_lag_ms=...
```

- `send_ms`: the send's own time, without the renewal wait: the room read,
  Card liveness, the authority re-check when due, and the publish;
- `renewal_wait_ms`: the wait for an in-place Card credential renewal of the sending socket;
- `recheck_ms`: the part of `send_ms` spent in the member's authority re-check,
  on every page send, and for a Card's send every `ROOM_AUTHORITY_RECHECK_SECONDS` (0 when not due);
- `redis_ms`: the grant, owner-room, Card liveness and page-socket reads;
- `publish_ms`: the guarded publish (for an owner room, its delivery step);
- `result`: `ok`, or the refusal code.

With the key on, the sender also stamps the envelope with its publish time,
outside the message `data`. The receiving ingress, which holds the target
socket, then logs:

```text
Data Bus room deliver timing room_id=... to=card result=ok pubsub_ms=... queue_ms=... deliver_ms=... loop_lag_ms=...
```

- `pubsub_ms`: from the sender's publish stamp to this replica's relay listener
  handing the envelope over. The two ends read wall clocks, so the value is
  exact only when both ingress processes share a host clock, as on a
  single-host runtime;
- `queue_ms`: the wait in the socket's ordered delivery queue;
- `deliver_ms`: the delivery's own time, up to the emit (its authority read or re-check included);
- `result`: `ok` when emitted, `dropped` when the delivery checks discard it
  (a stale binding, epoch or snapshot), or the refusal code.

Both lines carry `loop_lag_ms`: the event loop's lag as a once-a-second probe
last measured it. It stands in for the time between the socket receiving a frame
and the handler starting, which python-socketio does not expose per message.
The probe's overshoot past its sleep is the honest measure of that queueing.

The lines carry no message data, `n`, token or session id. A send from a socket
that is not a member of the room logs nothing. The sampler keeps one timestamp
per room and side, and forgets it once no socket on that replica holds the room.

### Bounded UUID timing (default off)

The processor supports descriptor-owned, process-memory diagnostics:

```yaml
platform:
  services:
    proc:
      service:
        data_bus_timing:
          enabled: false
          expires_at: ""
```

Enablement requires a separately authorized diagnostic window and an absolute
UTC ISO expiry no more than 15 minutes away. There is no environment-only
switch. The typed SDK value is `PLATFORM.SERVICE.DATA_BUS_TIMING`. Reconnects,
new bundle workers and drain calls do not reset process-lifetime budgets.
At most 100 claims are sampled per process, each record is at most 512 bytes
(including a 128-byte logging prefix reserve), and cumulative admitted bytes
never exceed 256 KiB. Contended/full admission drops immediately and counts
records/bytes; it never waits for collection. Expiry is checked against both
UTC and a local monotonic deadline. The Data Bus worker loop writes buffered
rows to the existing `kdcube.data_bus.timing` logger at its first between-claim
boundary after expiry, and flushes remaining rows when the worker stops.
An in-flight handler can delay that boundary; this is not an exact-expiry
timer. Abrupt process termination can lose buffered rows.

Request handling does **no diagnostic file, logger, network or store IO** and
creates no writer, thread, task, timer or executor. Enabling the diagnostic
window also enables its bounded worker-boundary log collection outside all
request/bundle contexts. Disabled and empty captures do no diagnostic IO.
The shared buffer is consumed once; a stopped worker can flush rows captured
by other workers in the same process. Further rows still share the original
cumulative budget. Logger delivery is best effort, with no retry or fallback
writer. Logging is synchronous and may block the worker event loop outside
claim handling; no additional collector task or storage is created.

A separately authorized caller in the same process, outside all request/bundle
contexts, can also call
`runtime.data_bus.timing.CAPTURE.drain(max_records=100)` to collect immutable
JSON lines, or `drain_to_logger(max_records=100)` to send them to existing
logging. These explicit collection APIs retain their context guards. There is
no remote diagnostic endpoint. Capture is not permission to inspect bodies.

The allowlist is fixed schema/phase/outcome enums, the existing validated UUID,
numeric retry attempt, UTC boundary, local monotonic elapsed seconds and drop
counters. No tenant/project/bundle/Card/session/actor/object identifiers,
subjects, URLs, bodies, headers, idempotency keys or raw exceptions are copied.
Server records join the client's known-operation labels by UUID; the processor
does not inspect the opaque business payload to discover operations.

Boundaries cover claim entry, readiness, live delegated-authority resolution,
serial lock acquisition (including its existing retry), handler preparation,
actual handler entry/return and actual reply send/return. Reply records cover
direct, default and terminal replies, missing routes, failures and cancellation.
Direct replies can finish before the handler returns: reconstruct this partial
order, not a mandatory linear pipeline. Early failure can leave a start without
its matching end; claim finish records distinguish failure/cancellation from a
normal return. Timing is diagnostic evidence, not an audit or authority verdict.

## Collaborative Object Example

In a bundle with a collaborative object:

- creating or updating an item is a Data Bus message;
- uploading or hosting bytes may involve a bundle-specific storage API, then a
  Data Bus message that records the durable state change;
- moving or annotating an item is a Data Bus message if the bundle chooses to
  persist that change immediately;
- selecting an item as agent context is a conversation submission, not a Data
  Bus message, because the user is asking the assistant to use that context.

## Tests And Regression Expectations

Core tests should cover:

- envelope validation;
- handler decorator registration and subject lookup;
- idempotency policy validation;
- lock acquire/release token safety;
- retry and DLQ transitions;
- Socket.IO `data_bus.publish` writing accepted messages to the bundle stream;
- Socket.IO clients using namespace `/`;
- ingress not importing bundle modules or handler manifests;
- worker consumption and handler invocation;
- proc-side unknown-subject and handler-visibility rejection;
- handler replies reaching the connected peer/session through comm;
- disconnected clients still relying on durable state reads;
- two messages for the same `object_ref` not running concurrently when the
  handler requests `serial_per_partition`;
- default `max_concurrency` 1 running one message at a time, N running up to N
  at once, each handler keeping to its own limit, and drain or cancel on stop;
- the application's `data_bus.handler_timeout_seconds` being read, checked and
  honoured;
- a handler with `admission="handler"` having no rights before `ctx.admit()`,
  deciding on the Card as it is then, and every other handler still admitted by
  the worker;
- a message running past the autoclaim idle time not being taken by a second
  worker, and a late refresh never taking back a message another worker took;
- a claim deferred while its app was not ready running within about a second
  of the app turning ready, across a worker restart and for two apps, staying
  pending while the app is not ready, and running once when the autoclaim
  sweep and the re-run race;
- a message cancelled in flight by a reload running again within about a
  second on the app's next worker, serial and concurrent, and a finished one
  not being remembered;
- stale `base_revision` returning conflict;
- federated token/session rejection at ingress;
- the last-seen key written in the registration's and renewal's own round
  trip, untouched by a refused renewal, expiring after `seen_ttl_seconds`, and
  read by `last_seen_many` in one `MGET` per 64 principals;
- the descriptor ping settings reaching Socket.IO, and renewal refused with
  `pong_stale`;
- a delegated Card's in-place credential renewal keeping the socket, its room,
  `card_epoch` and every key typed during it, within 400 ms; a credential for any
  other binding refused with the old one still in force; and a genuine rejoin
  fenced from the old join (`test_data_bus_credential_renewal_redis.py`);
- heard batches once per period per opted-in app, an empty list included,
  nothing without the property or the gate, nothing stored;
- publishing to a session returning the receiver count;
- a transient subject PUBLISHed on the live channel and never XADDed, refused
  with `transient_disabled`, `transient_no_subscriber` and
  `transient_too_large`, and a durable subject in the same package unchanged;
- a mismatch between `data_bus.transient_subjects` and the handlers'
  `delivery` leaving only that subject inactive while the app's durable
  handlers run, a props read failure at load keeping the durable lane, and an
  unknown `delivery` refused at declaration;
- each transient message run once across proc replicas with nothing stored
  but the 60 s run marker, and each presence batch reaching the app's transient
  handler once.

Regression tests should prove:

- Socket.IO `chat_message` still routes only to conversation ingress;
- `/sse/chat` still expects conversation `external_events[]`;
- `comm.service_event(...)`, `comm.project_event(...)`, SSE, and Socket.IO
  fanout remain unchanged;
- ReAct timeline behavior changes only when a bundle explicitly bridges a Data
  Bus result into conversation events.

### One room with multiple clients of the same owner

Applications that own a canonical terminal can open its room with
`open_for_principal(..., owner_clients=True)`. The first page in the grant
identifies the owner. Each independently authenticated browser uses
`add_owner_client(grant=..., page=..., member_id=..., token=...)` before
joining. The application supplies an opaque browser membership ID and a
random credential of at least 32 characters through its authorized HTTPS
path. Retrying an add with the same ID, page and credential is idempotent.
The result includes the ID, member generation and expiry. The board may
keep the same member ID and supply fresh credentials when the same
owner's browser reloads or changes leader. This advances its generation,
clears the old socket and readiness, and optionally sends a close notice
through the supplied relay. A distinct browser uses a distinct member ID.
Other callers can continue to use the original single-page API.

A browser includes `member_id` and `token` in its room join. Its windows
and tabs share that connection locally. The join returns
`member_generation`, which changes when that browser reconnects.

An ingress that supports peer readiness returns `peer_readiness: true`
on the browser join. If the current Card binding has already sent an
authorized room message, the reply includes its `card_ready_epoch`.
Otherwise the binding's first authorized send after its join marks that
epoch ready. The ingress then sends `data_bus.room.peer_ready` to each
current connected member awaiting its snapshot. The event names the
`room_id`, room `generation`, `member_id`, `member_generation`, and
`card_epoch`. The receiver verifies the current member and Card binding
before delivering it. A browser can request the snapshot once for that
member generation and Card epoch, using either the join reply or the event.
An in-place credential renewal keeps the ready epoch and the browser's
applied snapshot. A new Card registration waits for that binding's first
authorized send.

Browser control messages use `data_bus.room.send` with `owner_client_control`:

| Control | Effect |
| --- | --- |
| `snapshot_request` | Ask the Card for a snapshot for the requesting member and generation. |
| `ready` | Acknowledge the applied snapshot sequence in `n` and enable input for that member. |
| `renew` | Renew that membership after checking the page session. |
| `leave` | Remove that membership. The last explicit leave closes the room. |

With peer readiness, `snapshot_request` and `ready` also carry the
`card_epoch` and `member_generation` in the send envelope. An outdated
member generation returns `room_member_moved`. A stale epoch, a Card
binding that has yet to send, or a Card that is no longer registered
returns `room_peer_absent`. Controls without these fields use the original
owner-client protocol.

For a page that supports a new baseline when the Card binding changes,
send `peer_epoch: true` in the browser join. An ingress that supports the
extension echoes `peer_epoch: true`. The current browser member receives
a readiness event when a newer Card binding sends for the first time.
Apply and acknowledge a snapshot for the new epoch before sending input
again. Page input carries `card_epoch` and `member_generation` in the
send envelope. Input before the new baseline is applied returns
`room_snapshot_required`. Card messages carry their `card_epoch` so
the browser can associate messages and acknowledgments with its current
baseline. A page using the original join shape keeps its previous
input and output protocol.

The Card answers a snapshot request with a room send that includes
`snapshot_member`, `snapshot_generation` and the snapshot boundary in
`n`. Ingress adds `card_epoch` for the Card binding that sent the
snapshot and delivers it to the named member generation. The client
applies that snapshot before acknowledging the boundary in the same epoch,
and buffers any subsequent ordered messages it received in the meantime.
The relay supplies the sequence from its single ordered terminal stream.
The Card publishes each ordinary screen piece once with its sequence in
`n`; the platform delivers it to each eligible connected browser. The
application can call `close_owner_room_if_empty` when reconciling expired
memberships. An ordinary disconnect clears only the departing socket,
leaving that membership eligible to reconnect until expiry.

Member records and the room grant share a Redis hash slot. Membership
mutations compare the observed state atomically; grant renewal extends
the membership key's lifetime without overwriting its contents. A send
reads the grant, binding and memberships together and publishes once per
recipient. Final Card delivery reads the authoritative Card binding and
the input's originating browser generation. Screen delivery compares the
local browser generation and rechecks its authoritative membership on
snapshot, expiry or the existing authority recheck bound. Within that
bound there is no Redis read per screen piece at final delivery. An
already-queued piece may reach a removed member before this bound; new
pieces exclude it as soon as the audience read observes removal. Window and tab count do not
affect server membership or delivery. Terminal payloads are transient.
A room admits up to 16 browser memberships at a time. The room renewal
checks the Card; each browser renews and rechecks its own sign-in
independently, so sign-out in one browser does not end another browser's
membership.

Applications can remove an exact generation with
`remove_owner_client(grant=..., member_id=..., generation=..., relay=...)`.
If it returns true, the last membership has moved the room to closing and
the application should call `close`. Remove and reconnect send a best-effort
`room_member_removed` notice for the prior generation. That notice uses
the same recipient queue as screen pieces. The authority recheck still
bounds delivery if the notice is missed or overtaken.

An add beyond the membership cap is refused with `room_client_limit`.
Expired slots are reclaimable. After four unsuccessful state comparisons,
a competing membership mutation returns `room_members_changed`. Owner-client
rooms require tenant and project keys without Redis hash-tag braces so all
keys in a room mutation share one slot.
