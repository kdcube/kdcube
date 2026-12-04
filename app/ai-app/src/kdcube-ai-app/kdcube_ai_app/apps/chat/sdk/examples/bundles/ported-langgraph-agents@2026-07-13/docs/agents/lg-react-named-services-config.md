# lg-react: Connecting Named Services — Two Config Shapes

lg-react reaches KDCube named services through the delegated MCP door served by
`kdcube-services@1-0` (`/public/mcp/named_services`). The door exposes generic
operation tools (`named_services_list`, `_capabilities`, `_schema`, `_search`,
`_get`, write/action/host-file); the grants on the agent's Card decide which
namespaces those tools may touch. Connection Hub derives each namespace's
grants from the operations the roster declares, so the connection's `scopes`
hold only the door's own `named_services:use`. `named_services_list` is the
runtime source of truth for what a connection actually serves.

Two configuration shapes exist for the same door. Both are valid; they differ
in governance granularity, consent UX, and what the system prompt teaches.
Template blocks: `config/bundles.template.yaml`, MCP examples 2 and 3.

## Shape A — per-service connections

One scoped `kind: mcp` connection per service, each carrying only that
service's claims:

```yaml
- name: slack
  kind: mcp
  server_id: slack
  alias: slack
  url: https://<HOST>/api/integrations/bundles/<T>/<P>/kdcube-services@1-0/public/mcp/named_services
  resource: "*/api/integrations/bundles/*/*/kdcube-services@1-0/public/mcp/named_services*"
  transport: streamable_http
  delegated: true
  scopes: [named_services:use]   # Slack's real claims consent per account, not in scopes
```

Properties:

- **Independent governance.** Each service is its own delegated grant: its own
  consent demand in chat, granted and revoked on its own, and its own toggle in
  the user capabilities picker (the deny-map keys on the connection alias).
- **One entry per service.** The connection list grows with each service, and
  every service costs the user a separate consent.
- **No namespace inventory in the prompt** unless a `kind: named_service` entry
  additionally declares the consumed namespaces (see the inventory entry below —
  it composes with either shape).

## Shape B — whole surface

One delegated connection to the door, plus a companion `kind: named_service`
entry declaring the consumed namespaces. The MCP connection asks only for the
door grant; namespace-operation grants are selected from the Connection Hub
resource catalog and raised on demand by the named-services bridge:

```yaml
- name: named_services
  kind: mcp
  server_id: named_services
  alias: named_services
  url: https://<HOST>/api/integrations/bundles/<T>/<P>/kdcube-services@1-0/public/mcp/named_services
  resource: "*/api/integrations/bundles/*/*/kdcube-services@1-0/public/mcp/named_services*"
  transport: streamable_http
  delegated: true
  scopes: [named_services:use]   # door grant only; conv uses conversations:read per operation; Slack is per-account

- name: named_services_roster
  kind: named_service
  alias: named_services
  namespaces:
    slack: { allowed: [provider.about, object.schema, object.search, object.action] }
    conv:  { allowed: [provider.about, object.search, object.get] }
```

Properties:

- **One door grant covers entry.** The grant keys on the connection's
  `resource`; the user grants this agent access to the named-services door once.
  Per call, the named-services bridge applies the resource catalog's namespace
  and operation policy. `conv` reads ask for `conversations:read` only when the
  agent actually calls a conversation operation.
- **One picker toggle.** The whole named-services capability opts in/out as a
  unit; per-namespace narrowing lives in the resource catalog and the
  capabilities picker, not in the MCP connection's initial `scopes`.
- **The prompt teaches the realms.** The inventory entry binds NO tools in this
  bundle (`select_bound_tools` reads only `kind: python`; `mcp_connections`
  only `kind: mcp`) — it feeds the SDK instruction mechanism: the bridge
  teaching block appears with the per-namespace inventory and discovery intros,
  and declaring `conv` additionally summons the `[CONVERSATION RECOVERY]`
  block (see
  [lg-react-system-prompt.md](lg-react-system-prompt.md), blocks 6–7).

## Choosing

- Services that must be granted, revoked, or user-toggled independently →
  Shape A for those services.
- A broad "the agent may work the named-service surface" posture, with the
  prompt teaching the realms and admin-side scope control → Shape B.
- The shapes compose: a whole-surface connection can coexist with a dedicated
  per-service connection to a DIFFERENT door, as long as every resource on the
  agent's Card shares one identity scope. user-memories' own MCP surface runs
  under `grantor_identity_family`, so next to the Shape-B door memory goes
  through the door's `mem` namespace (the deployment default).

## Keeping the three declarations honest

Three declarations describe the same intent and must stay consistent:

1. `scopes` on the MCP connection: only `named_services:use`, the door's own
   grant. A scope the door's catalog row does not offer (`conv:read` is no
   grant) is refused when the agent's descriptor is published.
2. `namespaces` on the inventory entry, with their `allowed` operations: what
   the agent asks for (Connection Hub derives each namespace's grants from
   them, and the guard enforces those per call) and what the prompt tells the
   agent it has.
3. What the door actually serves — deployment fact; read it with
   `named_services_list` after connecting.

A namespace in the inventory the grant does not cover surfaces as a missing-grant
error with the Connection Hub link (the door's error contract explains it to
the agent). A namespace granted but not in the inventory still works through
`named_services_list` discovery — the agent just is not pre-taught about it.
