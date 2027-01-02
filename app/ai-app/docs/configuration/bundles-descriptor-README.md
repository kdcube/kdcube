---
id: repo:kdcube-ai-app/app/ai-app/docs/configuration/bundles-descriptor-README.md
title: "Bundles Descriptor"
summary: "Application registry and non-secret deployment configuration in bundles.yaml: default app, Git or local sources, module paths, readiness policy, and app-scoped config."
tags: ["service", "configuration", "bundle", "bundle-registry", "deployment", "descriptor", "api-security"]
keywords: ["bundle registry", "default bundle selection", "git bundle source", "local path bundle source", "bundle module mapping", "bundle configuration", "bundle inventory", "service.readiness", "application readiness policy", "file-backed bundle authority", "bundle reload workflow", "app-owned delegated catalog", "delegated_catalog", "agent capability Control Card", "operation grant mapping", "operation csrf override"]
updated_at: 2026-09-20
see_also:
  - repo:kdcube-ai-app/app/ai-app/docs/service/cicd/descriptors-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/recipes/apps/app-with-agents-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/bundle-agent-integration-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/configuration/assembly-descriptor-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/configuration/bundles-secrets-descriptor-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/configuration/service-runtime-configuration-mapping-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/configuration/bundle-runtime-configuration-and-secrets-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/bundle-properties-and-secrets-lifecycle-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/bundle-operation-csrf-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/build/how-to-configure-and-run-bundle-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/arch/proc/application-startup-health-and-readiness-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/solutions/user-settings/capabilities-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/recipes/operations/move-authority-to-postgresql-README.md
---
# Bundles Descriptor

For a dedicated deployment's permitted app IDs, including selected built-ins,
see [the assembly application inventory policy](assembly-descriptor-README.md#dedicated-application-inventory).

`bundles.yaml` defines:

- which bundles exist
- which bundle is the default
- non-secret bundle descriptor fields such as:
  - `repo`
  - `ref`
  - `subdir`
  - `module`
  - `path`
  - `config`

It does not carry bundle secrets.

This page is about the descriptor contract itself.
For the operational local workflow for reusing a runtime, changing bundle roots, and running `kdcube`, use:

- [how-to-configure-and-run-bundle-README.md](../sdk/bundle/build/how-to-configure-and-run-bundle-README.md)

## Direct runtime contract from this descriptor

### Supported access APIs

| Need | API | Notes |
|---|---|---|
| raw value from `bundles.yaml` | `read_plain("b:...")` / `get_plain("b:...")` | Reads the descriptor file directly |
| effective current bundle config | `self.bundle_prop("...")` | Reads the active runtime bundle authority, not the raw file |
| startup reseed from bundle descriptor authority | `BUNDLES_FORCE_ENV_ON_STARTUP=1` | Proc resets the bundle registry from the current local descriptor authority on startup |

### File-resolution and runtime env vars

| Env var | Descriptor path or role | Primary API / behavior | Modes |
|---|---|---|---|
| `BUNDLES_YAML_DESCRIPTOR_PATH` | explicit `bundles.yaml` path | `read_plain("b:...")`, local descriptor authority | direct local service run; explicit override in compose/Kubernetes |
| `HOST_BUNDLES_DESCRIPTOR_PATH` | host file staged into `/config/bundles.yaml` | CLI installer mount | CLI local compose |
| `PLATFORM_DESCRIPTORS_DIR` | fallback directory containing `bundles.yaml` | descriptor file discovery | direct local service run |
| `BUNDLES_FORCE_ENV_ON_STARTUP` | startup flag, not a YAML field | proc reseeds from current local descriptor authority | proc |
| `BUNDLE_SCHEDULER_RECONCILE_INTERVAL_SECONDS` | `assembly.yaml` proc bundle setting | periodic scheduler catch-up from active bundle descriptor authority; `0` disables | proc |
| `BUNDLE_GIT_RESOLUTION_ENABLED` | git bundle items in `bundles.yaml` | enables git bundle resolution | proc |

### Descriptor fields that matter to runtime

| `bundles.yaml` field | Used by | Meaning |
|---|---|---|
| `bundles.default_bundle_id` | `read_plain("b:default_bundle_id")`, runtime routing | default bundle |
| `bundles.items[].id` | runtime registry | bundle identifier |
| `bundles.items[].name` | chat app selector | optional display name |
| `bundles.items[].repo` / `ref` / `subdir` / `module` | proc git resolution | git-backed bundle definition |
| `bundles.items[].path` / `module` | proc local-path loading | local development bundle definition |
| `bundles.items[].service.readiness` | proc application lifecycle | aggregate readiness policy: `independent` by default or `required` |
| `bundles.items[].activation.commit` / `require_commit` | proc bundle activation | local-path entry loads a snapshot of that commit; `require_commit` refuses a reload naming none |
| `bundles.items[].config` | `self.bundle_prop("...")` | non-secret effective bundle config |

The chat app selector displays a nonblank `name` as supplied, including its
whitespace. For a missing, null, empty or whitespace-only name, its option label
uses the complete app ID, including any version suffix. The option value and
selection continue to use the ID.

### Application readiness policy

Processor Data Bus diagnostic timing is a platform service setting, not a
bundle property: `platform.services.proc.service.data_bus_timing` has typed
`enabled` (default `false`) and `expires_at` (UTC ISO, at most 15 minutes away
when enabled). Its no-request-IO memory capture, limits and explicit collection
contract are documented in [Data Bus observability](../service/comm/data-bus-README.md#bounded-uuid-timing-default-off).

Every configured app is prepared and admission-gated by proc. The optional
bundle-item `service.readiness` field controls only whether that app contributes
to aggregate proc readiness:

```yaml
bundles:
  items:
    - id: news@2026-05-20-12-05
      path: /bundles/kdcube/applications/src/demo/news@2026-05-20-12-05
      module: entrypoint
      service:
        readiness: required
```

Accepted values:

- `independent` is the default. The app prepares under its own supervised task
  and its doors return `application_not_ready` until ready, while other apps
  and aggregate proc readiness can remain available.
- `required` adds this app to aggregate `GET /health`; proc readiness is `503`
  until its desired generation is ready.

The field is platform lifecycle metadata beside `path`, `module`, and
`singleton`. It does not belong under `config`, and `singleton` has no implied
readiness meaning. See
[Application Startup, Health, And Readiness](../arch/proc/application-startup-health-and-readiness-README.md)
for preparation, admission, and health behavior.

### Application-hosted websites

An app with a built `ui.main_view` may register an application-hosted site:

```yaml
bundles:
  items:
    - id: website@2026-07-12
      config:
        ui:
          main_view:
            site:
              enabled: true
              alias: workspace
              auth:
                mode: platform_session
              default: true
              hosts:
                - workspace.example.com
              title: KDCube Workspace
              scene_application_id: workspace@2026-03-31-13-36
              discovery:
                mcp_endpoint: <mcp alias>
              paths:
                welcome: <public operation alias>
              path_aliases: [hi]
```

Every enabled site is reachable at `/sites/{alias}`. A site that declares
`discovery.mcp_endpoint` also answers `GET /sites/{alias}/.well-known/application`
with the tenant, project, app id and that public MCP endpoint's same-origin path,
so a client given only the site's address can find the app. `<mcp alias>` must
name a public MCP endpoint the app declares; the route does not check that it
exists, and a client checks the endpoint's own sign-in challenge before using it
([application sites](../sdk/solutions/sites/application-sites-README.md#discovery-sitesaliaswell-knownapplication)). `paths` gives public `GET` operations of the app a
short address on the site, here `/welcome` and `/sites/{alias}/welcome`;
`path_aliases` adds further names for these short paths only, here `/sites/hi/welcome`
([short paths](../sdk/solutions/sites/application-sites-README.md#short-paths-for-the-apps-public-pages)).
`enabled: paths` serves these short paths only, and no page of the site
([paths only](../sdk/solutions/sites/application-sites-README.md#a-site-that-answers-its-short-paths-only)).
Many apps may register
sites, but aliases must be unique, those in `path_aliases` included. Root `/` resolves the single matching
`hosts` declaration first and otherwise the single site with `default: true`.
Multiple defaults or ambiguous host matches are configuration errors.
`auth.mode` names the browser authentication owner. `public` is the default
and serves the shell to anonymous visitors. `platform_session` redirects a
signed-out browser document through the configured platform sign-in lane while
preserving its complete path and query. Protected app surfaces keep their own
authorization checks in both modes.

OpenResty forwards stable root and alias routes. Proc projects authoritative
app config into a versioned Redis site catalog and keeps an immutable copy in
each worker. Request-time routing reads only that hot copy, so changing site
config does not require generated proxy config and does not add Redis or YAML
reads to website requests. The CLI does not interpret this section. `/api/*`
and the configured platform frontend prefix remain platform routes.

If any site is enabled, `assembly.yaml` must set a non-root
`proxy.route_prefix`, such as `/platform` or `/control/ui`. The catalog rejects
`proxy.route_prefix: /` with enabled sites because root clean paths cannot be
owned by both the platform frontend and application-hosted sites. A root route
prefix is valid only when no sites are enabled.

Do not put website selection, title, or scene composition in `assembly.yaml`.
The browser reads platform/auth configuration from `/api/cp-frontend-config`
and reads site composition from the owning app's API.

### Reserved runtime config under `config`

Most values under `bundles.items[].config` belong only to the bundle. A small
set is platform-reserved and interpreted by the runtime.

`config.enabled` is the platform-owned feature gate override section for bundle
surfaces. Bundle code, decorators, and bundle `configuration_defaults()` define
the default state. Descriptor config only overrides those defaults. If a key is
absent here, the runtime uses the code default; if a key is present, that value
overrides the default. Most descriptors should contain only intentional
overrides, usually `false` for a rare disable.

Canonical keys:

| Surface | Key |
|---|---|
| bundle | `enabled.bundle` |
| API | `enabled.api["<route>.<alias>.<METHOD>"]` |
| MCP | `enabled.mcp.<alias>` |
| widget | `enabled.widget.<alias>` |
| cron | `enabled.cron.<alias>` |

Do not mirror every enabled API/widget/cron as `true` in deployment descriptors.
That makes descriptors noisy and can leave stale explicit overrides after code
defaults change.

`config.surfaces.as_provider` is the platform-owned policy section for surfaces
this bundle exposes. It is separate from `enabled`: `enabled` decides whether a
surface exists; `surfaces.as_provider` decides who can see/call it and which
authority/grants are required.

`config.metrics` declares the load counters an application publishes itself, for
example how many of its own places are taken:

```yaml
bundles:
  items:
    - id: orders@1-0
      config:
        metrics:
          counters:              # 1 to 16
            places_taken: sum    # how the processes are added up: sum or max
            places: sum
            oldest_wait_ms: max
          export_prefix: orders.load
```

`export_prefix` is optional. Without it the names begin with `app.` and the
application id, here `app.orders_1_0`. A prefix has two to four parts and can't
begin with one the platform exports itself (`app`, `data_bus`, `ingress`, `proc`,
`throttling`). A declaration that can't be used is ignored with a warning, and
the application runs on. How an application publishes and what is exported:
[metrics](../service/scale/metrics-README.md#31-an-applications-own-counters).

`connection-hub@1-0.config.authority_registry` is also platform-owned. It is
the canonical registry for authority realms and their entries, including
Cognito authenticators and server-side login lanes. `assembly.yaml` selects an
entry via `auth.connection_hub`; the entry's concrete details live here.

Example platform Cognito authenticator:

```yaml
bundles:
  items:
    - id: connection-hub@1-0
      config:
        authority_registry:
          authorities:
            kdcube.platform:
              label: KDCube platform authority
              platform: true
              providers:
                cognito_demo:
                  type: multi_cognito
                  enabled: true
                  authenticator:
                    type: cognito_id_token
                    id_token_header_name: X-ID-Token
                    region: eu-west-1
                    user_pool_id: eu-west-1_PRIMARY
                    app_client_id: primary-client
                    hosted_ui_domain: https://auth.example.com
                    service_client_id: primary-client
                    cookie:
                      auth_token_cookie_name: __Secure-LATC
                      id_token_cookie_name: __Secure-LITC
                      masqueraded_token_cookie_name: __Secure-LMTC
                    trusted_providers:
                      - alias: primary
                        kind: cognito
                        region: eu-west-1
                        user_pool_id: eu-west-1_PRIMARY
                        app_client_id: primary-client
                        hosted_ui_domain: https://auth.example.com
                      - alias: peer
                        kind: cognito
                        region: eu-west-1
                        user_pool_id: eu-west-1_PEER
                        app_client_id: peer-client
                        hosted_ui_domain: https://peer-auth.example.com
```

`hosted_ui_domain` is public provider metadata. For the selected Cognito
provider, ingress publishes it as `auth.oidcConfig.end_session_endpoint` in
`/api/cp-frontend-config`, alongside that provider's authority and client ID.

Provider surface policy keys:

| Surface | Policy path |
|---|---|
| bundle | `surfaces.as_provider.bundle.visibility` |
| API | `surfaces.as_provider.api.<route>.<alias>.<METHOD>.visibility` / `.auth` / `.csrf` |
| API alias fallback | `surfaces.as_provider.api.<route>.<alias>.visibility` / `.auth` / `.csrf` |
| MCP | `surfaces.as_provider.mcp.<alias>.auth` |
| widget | `surfaces.as_provider.widget.<alias>.visibility` / `.auth` |

Example:

```yaml
bundles:
  items:
    - id: "my.bundle@1-0"
      config:
        surfaces:
          as_provider:
            bundle:
              visibility:
                allowed_roles: []
            api:
              operations:
                admin_data:
                  POST:
                    csrf: true
                    visibility:
                      roles: [kdcube:role:super-admin]
                    auth:
                      authority_id: platform
                      grants: [admin:write]
            widget:
              dashboard:
                visibility:
                  user_types: []
                  roles: []
            mcp:
              feedback:
                auth:
                  mode: managed
                  authority_id: delegated_client
                  tools:
                    conversations_export:
                      grants: [conversations:read]
                  selected_tool_grants: true
              knowledge:
                auth:
                  mode: bundle
                  header_name: X-Knowledge-MCP-Token
```

`mode: managed` means the proc MCP bridge verifies the delegated bearer
credential and each called MCP tool's required grants before the request enters
the bundle MCP app. If `mode` is absent or set to `bundle`, the auth block is
treated as bundle-owned metadata; bundle code reads it and enforces its own
header/JWT/API-key scheme.

`csrf` is an explicit Boolean override for the API decorator default. It is
supported for `POST` operations surfaces only and defaults to `false` when
neither code nor descriptor opts in. See
[Bundle Operation CSRF](../sdk/bundle/bundle-operation-csrf-README.md).

```yaml
surfaces:
  as_provider:
    mcp:
      knowledge:
        auth:
          mode: bundle
          header_name: X-Knowledge-MCP-Token
```

Connection Hub delegated credential protocol adapters are configured on the
Connection Hub bundle itself:

```yaml
bundles:
  items:
    - id: "connection-hub@1-0"
      config:
        connections:
          delegated_credentials:
            authority:
              backend: postgresql
              generation_id: authority-2026-09-23
            oauth:
              enabled: true
              brand: "KDCube"
              public_clients:
                - client_id: "claude"
                  redirect_uris:
                    - "https://claude.ai/api/mcp/auth_callback"
                    - "http://localhost/callback"
                    - "http://127.0.0.1/callback"
              dynamic_client_registration:
                allowed_redirect_uris:
                  - "https://claude.ai/api/mcp/auth_callback"
                  - "http://localhost/callback"
                  - "http://127.0.0.1/callback"
```

The adapter is served by the `connection-hub@1-0` public `oauth` operation. It
issues delegated credentials that can be consumed by managed bundle surfaces,
for example a bundle MCP endpoint with `surfaces.as_provider.mcp.<alias>.auth`.

`connections.delegated_credentials.authority` selects the Connection Hub
credential, Card-handle, and replay authority generation. PostgreSQL mode
requires an activation receipt for the exact `generation_id`. During an
existing-runtime cutover, select `redis-migration-source` and omit
`generation_id` until the reviewed reset is applied. The operator sequence and
the state that is preserved or rebuilt are defined in
[Move Runtime Authority To PostgreSQL](../recipes/operations/move-authority-to-postgresql-README.md).

### App-owned delegated catalog declarations

An app declares the capabilities and operations it contributes under its own
`config.delegated_catalog`. The declaration travels with that app's descriptor;
operators do not copy it into `connection-hub@1-0`.

```yaml
bundles:
  items:
    - id: "reports@1-0"
      config:
        delegated_catalog:
          version: "1"
          capabilities:
            - grant: "reports:write"
              label: "Create reports"
              description: "Create a report in the signed-in user's workspace."
              delegable_roles: ["kdcube:role:registered"]
          resources:
            - resource: "*/api/integrations/bundles/*/*/reports@1-0/public/mcp/reports*"
              label: "Reports"
              tools:
                report.create:
                  label: "Create report"
                  description: "Create one report from approved inputs."
                  grants: ["reports:write"]
          named_service_namespaces:
            - resource: "*/api/integrations/bundles/*/*/kdcube-services@1-0/public/mcp/named_services*"
              namespaces:
                reports:
                  label: "Reports"
                  description: "Find and create reports."
                  authority_id: "delegated_client"
                  tools:
                    action:
                      operation: "object.action"
                      label: "Report action"
                      operations:
                        object.action.report.create:
                          label: "Create report"
                          grants: ["named_services:use", "reports:write"]
```

The three declaration groups have different ownership:

| Field | What the app owns | Uniqueness rule |
|---|---|---|
| `capabilities` | Grant definitions shown and enforced by Connection Hub | One owner per `grant` in the deployment |
| `resources` | A complete direct protected resource and its canonical operations | One owner per `resource` in the deployment |
| `named_service_namespaces` | One namespace added to an existing shared named-services resource | The resource must already exist; one owner per namespace on that resource |

Operation IDs belong to the service contract, not to MCP, REST, or Data Bus.
Every adapter carrying the same operation uses the same ID and reaches the same
authorization policy.

The resident-agent capability producer reads this exact
`delegated_catalog.named_service_namespaces.*.tools` tree to translate each
descriptor-selected namespace operation into its Connection Hub grants. The
picker and runtime do not maintain a second operation-to-grant map. Capability
labels, `tool_traits`, and other presentation metadata remain separate from
that authority; see
[Agent Capability Control And Selection](../sdk/solutions/user-settings/capabilities-README.md).

During application reconciliation, the runtime starts with Connection Hub's
effective base `connections` configuration and assembles declarations from all
current app descriptors in bundle-ID order. It publishes one immutable catalog
under the shared catalog lock. Request guards continue reading the previously
active catalog until the complete replacement is published.

A duplicate capability, direct resource, or named-service namespace is an
explicit configuration error naming both owners. Catalog participants do not
become ready while their declarations are invalid; unrelated apps continue to
run. Removing an app removes its declaration on reconciliation. Adding an
operation makes it available for future consent, but does not add it to an
existing delegated Card. Every Card remains exactly what its grantor approved.

#### Move an existing declaration to its app

An existing deployment may already keep an app's catalog rows in
`connection-hub@1-0.config.connections`. Transfer their ownership in one
reviewed `bundles.yaml` revision:

1. Add the complete `config.delegated_catalog` declaration to the owning app.
2. Remove that app's capability rows and complete direct resource from
   Connection Hub's base catalog.
3. For a shared named-services resource, retain the resource and every other
   namespace; remove only the namespace the app now owns.
4. Apply the complete descriptor revision, then reload the owning app so
   lifecycle reconciliation publishes the assembled catalog.
5. Run `kdcube bundle catalog check --workdir <runtime-workdir>` and require an
   in-sync result before issuing new Cards.

Capability, resource, namespace, and operation IDs stay unchanged during this
ownership move, so existing Cards retain exactly their previously granted
operations. The migration grants nothing new. The assembler rejects an
intermediate descriptor that names both Connection Hub and the app as owner;
moving only recently added nested operations leaves the older duplicate owner
in place.

For a managed MCP surface backed by this catalog, the descriptor auth node may
contain only `mode: managed`, its `authority_id`, and
`selected_tool_grants: true`. The active catalog supplies per-operation grant
requirements. App code may still declare the same operation IDs at its
dispatcher/decorator boundary so implementation and catalog parity can be
tested.

After loading or reloading an app, use the CLI's read-only
[serving-catalog check](../service/cicd/cli-README.md#catalog-check) to compare
all descriptor-owned declarations with the immutable catalog actually serving
authorization requests.

`config.execution.runtime` controls per-bundle execution runtime routing and
per-run ISO runtime limits. `config.exec_runtime` is the legacy alias.

Example:

```yaml
bundles:
  items:
    - id: "my.bundle@1-0"
      config:
        execution:
          runtime:
            mode: "docker"              # none | local | docker | fargate | external
            container_strategy: "split" # optional: combined | split; docker mode only
            max_file_bytes: "50m"       # overrides assembly default for this bundle exec call
            max_exec_workspace_delta_bytes: "100m" # overrides assembly default for this bundle exec call
            max_workspace_bytes: "150m" # optional cap for the active workspace before finalization/offload
            workspace_monitor_interval_s: 0.5
            descriptor_payload_scope: active_bundle # optional: filter bundle descriptors sent to supervisor
```

Platform defaults for these limits live in `assembly.yaml` under
`platform.services.proc.exec`. Bundle overrides are applied only to the
execution run that uses that bundle profile.

By default, Docker/Fargate supervisors receive full descriptor payloads because
the supervisor is platform trusted. Set
`execution.runtime.descriptor_payload_scope: active_bundle` when you want
`bundles.yaml` and `bundles.secrets.yaml` narrowed to the caller bundle before
transport. Platform descriptors (`assembly.yaml`, `gateway.yaml`, global
`secrets.yaml`) remain full.

`config.memory` is the reserved User Memory subsystem config for bundles that
derive from the memory entrypoint mixin. It is deployment-scoped config, not the
user memory records themselves.

Example:

```yaml
bundles:
  items:
    - id: "my.bundle@1-0"
      config:
        memory:
          enabled: true
          announce:
            enabled: true
            limit: 6
            scope_filter: current_bundle # current_bundle | all_user_memories
          tools:
            enabled: true
            allow_write: false # keep read-only until durable writes are policy-approved
            default_scope_filter: current_bundle
            embedding_enabled: true
          widget:
            enabled: true
            allow_write: true
            default_scope_filter: current_bundle
            allow_all_user_memories: true
            ensure_schema: true
          reconciliation:
            enabled: true
          snapshots:
            enabled: true
        ui:
          widgets:
            memories:
              enabled: true
            telegram_miniapp:
              shared_sources:
                memory_widget:
                  src_folder: sdk://context/memory/ui/widget/memories
                  target: _shared/memory-widget
```

`memory.enabled` gates the subsystem. `memory.announce` projects a read-only
hotset into ReAct announce context. `memory.tools` controls search/read/write
tools. `memory.widget` enables user-owned CRUD in the Memory widget.
`memory.reconciliation` and `memory.snapshots` control maintenance jobs and
restore points. `ui.widgets.memories.enabled` exposes the built widget
route; the memory mixin supplies the default source folder/build command.
`ui.widgets.<alias>.shared_sources` is optional and materializes reusable
SDK UI source into that widget build workspace; this is useful for external-git
bundles that want to mount platform widgets as direct React components.

`config.surfaces.as_consumer` is the reserved consumer wiring section. It
controls which platform or bundle-provided surfaces this bundle consumes:
model-callable tools, named-service event-source policies, pull/materialization
policy, and UI resolvers.

`surfaces.as_consumer.agents` is a map, and the key of each entry is that
agent's id. A bundle may declare as many agents as the product needs; each one
is configured on its own, and nothing is shared between them implicitly. The
declaration is the deployment's visible statement of which agents exist, not
something derived from bundle code.

Example:

```yaml
bundles:
  items:
    - id: "my.bundle@1-0"
      config:
        surfaces:
          as_consumer:
            default_agent: main
            agents:
              main:
                tools:
                  - id: web
                    kind: python
                    module: kdcube_ai_app.apps.chat.sdk.tools.web_tools
                    alias: web_tools
                    allowed: [web_search, web_fetch]
                    tool_traits:
                      web_search:
                        strategy: [exploration]
                      web_fetch:
                        strategy: [exploration]
                  - id: knowledge
                    kind: mcp
                    server_id: knowledge
                    alias: knowledge
                    allowed: ["*"]
                    tool_traits:
                      "*":
                        strategy: [exploration]
                  - id: task_service
                    kind: named_service
                    alias: named_services
                    namespaces:
                      task:
                        allowed:
                          - provider.about
                          - object.list
                          - object.search
                          - object.schema
                          - object.host_file
                          - object.upsert
                          - object.delete
                    tool_traits:
                      provider_about:
                        strategy: [exploration]
                      list_objects:
                        strategy: [exploration]
                      search_objects:
                        strategy: [exploration]
                      object_schema:
                        strategy: [exploration]
                      host_file:
                        strategy: [exploitation]
                      upsert_object:
                        strategy: [exploitation]
                      delete_object:
                        strategy: [exploitation]
                event_sources:
                  - kind: named_service
                    namespace: task
                    enabled: true
                    discovery:
                      mode: service_discovery
                    policies:
                      block_production:
                        mode: provider
                        operation: block.produce
                      pull:
                        mode: provider
                        operation: object.get
            ui:
              canvas:
                resolvers:
                  - kind: named_service
                    namespace: task
                    enabled: true
                    discovery:
                      mode: service_discovery
                    allowed: [object.resolve, object.action]
```

What one agent entry may carry:

| Key under `agents.<agent_id>` | Effect |
|---|---|
| `tools` | the connected tool sources this agent may call (`kind: python`, `mcp`, `named_service`) |
| `skills` | the skill roots and consumer visibility rules for this agent |
| `event_sources` | named-service event-source policies used by this agent |

Per-agent runtime behavior that is not a tool — allowed models for the user's
model pick, instruction profiles, subagent delegation, role models, cache
policy — is declared in the react block for the same id, under
`config.react.<agent_id>` (or `config.react.agents.<agent_id>`); a value
declared under the literal key `default_agent`, or at the react root, serves
every agent that declares none. The vocabulary is owned by
[Bundle Agent Integration](../sdk/bundle/bundle-agent-integration-README.md).

Everything declared for an agent is the inventory an administrator grants it.
A signed-in user may narrow that inventory for their own turns; nothing outside
it can ever be enabled.

Rules:

- `surfaces.as_consumer.agents` is a map keyed by agent id. A bundle may
  declare any number of agents, and each one is configured separately.
- `surfaces.as_consumer.default_agent` names the declared agent id that serves
  a caller that names no agent.
- The agent id is that agent's identity outside the descriptor. It is the
  delegated-client identity the platform derives for the agent
  (`kdcube-agent:<bundle_id>:<agent_id>`), so per-agent consent grants, the
  per-turn bearer, and the entity a user sees and revokes in Connection Hub are
  all keyed by it. Choose it deliberately and keep it stable: renaming an agent
  orphans every grant users already gave it, and they must grant the new id
  again. Identity model:
  [Agents Acting On Behalf Of The User](../sdk/solutions/connections/agent-acting-for-user/agent-acting-for-user-README.md).
- An agent id absent from this map falls back, in order, to the same id with
  `.` and `-` replaced by `_`, then to the literal keys `default_agent`,
  `main`, and `default`. Declare the id you mean rather than relying on the
  fallback.
- `surfaces.as_consumer.agents.<agent_id>.tools` is a list; each entry is one
  connected tool source for that agent.
- This is the consumer-side surface: it says what that bundle/agent may call or
  resolve. Provider registration remains separate and is currently discovered
  from provider code.
- `kind: python` loads a platform module or bundle-local `ref`; `allowed`
  names are Python callable names.
- `kind: mcp` connects a server declared under `surfaces.as_consumer.mcp.services`; `allowed`
  names are MCP tool names, or `["*"]`.
- `tool_traits` is keyed by the callable names for that connection. The
  `strategy` trait is used by ReAct multi-action policy and may be
  `exploration`, `exploitation`, `neutral`, or omitted/`unknown`.
- `kind: named_service` exposes namespace operations through the generic
  `named_services.*` tool family. ReAct catalog entries render only
  `namespaces applicable`, so an agent can see which configured namespaces may
  use each generic tool without seeing provider protocol ids.
- UI object actions belong under
  `surfaces.as_consumer.ui.<surface>.resolvers`; the remote provider enforces
  what each resolver action may do.
- For existing external refs, prefer pull/read over a normal model-callable
  `object.get`. The event-source `pull` policy calls provider `object.get` and
  stores an `conv:fi:` artifact with provider-selected MIME, so large JSON or bytes
  can be read in ranges.
- For agent-owned runtime files that must become provider-owned refs, allow
  `object.host_file` and use `named_services.host_file`; the returned provider
  ref can then be cited in a provider-declared `object.upsert` payload.

`config.tools.agents` is still recognized as a legacy fallback for older
bundles. New descriptors should use `config.surfaces.as_consumer`.

`config.events` overrides the platform event recording defaults for this bundle.
Platform defaults come from `assembly.yaml -> events.record.*`. Bundle-level
fields are merged on top of assembly defaults field-by-field: a bundle can
override only `enabled`, only `selector`, or both. The `selector` list is
replaced as a whole when present — lists are not concatenated.

```yaml
bundles:
  items:
    - id: "my.bundle@1-0"
      config:
        events:
          record:
            persist:
              enabled: true
              selector:
                - "accounting.usage"
                - "chat.turn.summary"
                - "chat.conversation.accepted"
            telemetry:
              enabled: true
              selector:
                - "accounting.usage"
```

| Key | Effect |
|---|---|
| `events.record.persist.enabled` | enables/disables `conv.artifacts.events` artifact for this bundle |
| `events.record.persist.selector` | event types saved into the artifact; replaces the assembly default list |
| `events.record.telemetry.enabled` | enables/disables telemetry sink flush for this bundle |
| `events.record.telemetry.selector` | event types shipped to the telemetry sink; replaces the assembly default list |

## Two supported bundle styles

### 1. Git bundles

Use:

- `repo`
- `ref`
- `subdir`
- `module`

This is the normal shape for:

- AWS deployment
- any non-local deployment
- local compose when you want the runtime to resolve bundles from git

Bundle-root example:

```yaml
bundles:
  version: "1"
  default_bundle_id: "acme.marketing@2-0"
  items:
    - id: "acme.marketing@2-0"
      repo: "git@github.com:example-org/acme-platform.git"
      ref: "main"
      subdir: "src/marketing_bundle"
      module: "entrypoint"
      config:
        features:
          news: true
```

### Git checkout scope

An entry with `subdir` materializes that directory with sparse checkout. Named
branch and tag refs use a depth-one fetch, including tags on older commits.
The registry loader, processor prefetch and isolated executor use the same
source policy. Each app keeps its existing lock identity; sparse checkouts use a distinct
cache directory that includes a digest of the selected subdirectory.

An app that imports sibling paths can select a parent `subdir`, as below, or
set `sparse: false` on its entry to keep the complete repository checkout and
ordinary history fetching:

```yaml
      subdir: "src/marketing_bundle"
      sparse: false
```

`sparse` is a boolean source property. Its default follows `subdir`; an entry
without a subdirectory keeps its full-checkout behavior. Clone shape is selected
from the descriptor and is carried into isolated execution. Process environment
variables do not select it.

A bare commit is fetched directly when the Git server permits it. A server or
Git version that cannot perform partial/sparse fetching uses a complete clone;
commit checkout and bundle-directory validation still apply. Use an immutable
release tag for the normal shallow release path.

Existing full caches remain available while the sparse variant materializes
under the existing Redis and filesystem locks. The modes and selected sparse
paths have separate directories, so a rollout does not remove files from a
previously loaded checkout. The opt-out reuses the full-cache lane. Historical
objects already held by an old full cache are retained until normal cache cleanup. The app directory's
content hash and Git commit attestation retain the same meaning for either shape.

A marker with a different or missing `requested_sparse` policy is stale. The
first use after rollout revalidates and fetches in the selected cache, reusing
an existing `.git` directory. Retention counts and TTL cleanup apply within
each repository/ref/checkout shape; full-cache cleanup leaves sparse variants
available under their own cleanup policy. Active paths remain protected.

Parent-subdir example:

```yaml
bundles:
  version: "1"
  default_bundle_id: "marketing-bundle@2-0"
  items:
    - id: "marketing-bundle@2-0"
      repo: "git@github.com:example-org/acme-platform.git"
      ref: "main"
      subdir: "src"
      module: "marketing-bundle@2-0.entrypoint"
      config:
        features:
          news: true
```

`module` is a Python import path, so dots are package separators. If the bundle
directory name contains literal dots, use the bundle-root shape unless the
filesystem layout intentionally mirrors the dotted package path.

### 2. Local path bundles

Use:

- `path`
- `module`

This is for local development only.

The correct `path` value depends on which descriptor copy is being consumed.

#### Local path bundles: exact rule

Seed/source descriptors under the repository descriptor set are often consumed
by both:

- CLI init/staging
- host-side processor runs, such as IntelliJ launches

For those seed/source descriptors, use the host-visible concrete bundle root:

```yaml
bundles:
  version: "1"
  default_bundle_id: "my.bundle@1-0"
  items:
    - id: "my.bundle@1-0"
      path: "/Users/you/src/my-repo/src/my_bundle"
      module: "entrypoint"
```

When the CLI stages descriptors into a Docker-backed runtime, the staged copy
under `workdir/config/` may be rewritten to the runtime-visible mount path:

```yaml
bundles:
  items:
    - id: "my.bundle@1-0"
      path: "/bundles/my-repo/src/my_bundle"
      module: "entrypoint"
```

Do not edit the seed/source descriptor to `/bundles/...` only because the
Docker runtime copy uses that shape. The seed descriptor may still need to run
from the host.

#### `path` and `module`: only two valid forms

There are exactly two supported shapes for local path bundles.

##### Preferred form: `path` is the bundle root

If `path` already points to the actual bundle directory, use:

```yaml
path: /Users/you/src/my-repo/src/my_bundle
module: entrypoint
```

This is the preferred form because it is explicit and does not depend on loader fallback behavior.

##### Secondary form: `path` is the parent directory

If `path` points to the parent directory that contains the bundle directory, use:

```yaml
path: /Users/you/src/my-repo/src
module: my_bundle.entrypoint
```

This works because bundle root resolution supports:

- `<path>/<module_base>`
- `<path>/<module_base as package path>`

Do not mix the two forms without a reason.

Avoid this hybrid form:

```yaml
path: /Users/you/src/my-repo/src/my_bundle
module: my_bundle.entrypoint
```

It may still load because of fallback behavior, but it is not the clear contract to rely on.

#### Local path bundle must stay a pure path bundle

If you switch a bundle to local `path:` mode, do not leave git fields on the same entry.

Do not mix:

- `path`
- `repo`
- `ref`
- `subdir`

on one bundle entry.

For a local path bundle, keep only:

- `id`
- `name` if needed
- `path`
- `module`
- `config`
- `activation` if the entry is pinned to a commit (below)

#### Activation at a commit

A local path bundle is a bind mount of a work tree, and a reload imports
whatever that tree holds at the instant of import. Two things follow. The
reload receipt cannot say which version of the bundle is running, and a tree
that is clean at one commit can move to another clean commit between a
worker's check and the import, which no dirty-tree check can see.

An activation can name a commit instead. The bundle's subtree at that commit
is exported from the repository's object store into the managed bundles root
(`<managed root>/<bundle id>/snapshots/<sha>/`), verified file by file
against the commit's trees, and the process imports that directory. The
mounted tree is not read for the import and is not written.

A minute after an app's new version answers, its old exported folders are
removed. The two newest stay, and so does every folder a process has run in
the last hour (`bundle_ref_ttl_seconds`).

Two ways to name it:

```bash
# For this activation only: the proc's registry holds the commit until it restarts.
kdcube bundle reload <bundle_id> --commit <ref> --workdir <runtime-workdir> --path <repo-root>
```

```yaml
# For every activation of the entry, including a proc restart.
bundles:
  items:
    - id: "my.bundle@1-0"
      path: "/bundles/my-repo/src/my_bundle"
      module: "entrypoint"
      activation:
        commit: "3f2a9c1e..."      # any ref; pinned to a sha at activation
        require_commit: true       # refuse a reload that names no commit
```

`--commit` takes a commit, tag or branch. The CLI pins it to a sha in the
host checkout behind `path` first and sends both. The proc resolves the ref
again in the mounted repository and refuses with `409
bundle_activation_commit_mismatch` when the two differ, before anything is
evicted. That is the fence: a branch that moved after the worker read it is
refused, not loaded. `--expect <sha>` replaces the host pin when the sha
comes from elsewhere, such as a coordination record. A request commit wins
over the descriptor's for that activation.

`--commit` writes nothing to the descriptor. A reload stays a reload, and a
proc restart loads from the descriptor entry again. Making a commit durable
is a hand edit of `activation.commit`, which is the normal way to change
the descriptor.

`require_commit: true` turns the receipt into a gate for that entry: a
reload without `--commit` is refused with `400
bundle_activation_commit_required` naming the entry and the flag. Nothing
sets it but the descriptor.

Every reload receipt, with or without a commit, carries an `activation`
block naming what loaded: for a snapshot its `commit`, `tree`, `path`,
`origin` (`request` or `descriptor`) and `durable`, and for the mounted tree
its `head`, `dirty` and the changed paths under the bundle at the moment of
the read. `kdcube bundle reload` prints the block as `Loaded:` lines and
exits nonzero when the receipt's commit is not the pinned one. A git-backed
entry (`repo`/`ref`) refuses `--commit`: its version is its `ref`.

### How a change to `bundles.yaml` reaches every process

Each proc process keeps the registry parsed from `bundles.yaml`, keyed by the
sha256 of the file's bytes. Every read re-reads and hashes the file (0.3 ms for
a 355 KB descriptor on dev-main), so an edit is parsed on the next read in every
process and every task, whoever made it: the platform, the CLI, or a hand edit
on shared storage. Nothing waits for a message. A platform write, a bundle
reload or removal, and the `bundles.update` / `bundles.props.update` broadcasts
also drop it at once. A descriptor without a local file path is parsed on every
read.

### Every consumer of a pinned app runs the snapshot

In each proc process, the request path (REST and MCP operations, peer calls,
widgets) and the Data Bus consumers run the snapshot that this process's app
lifecycle prepared and imported, never the mounted folder. The lifecycle
records what it imported on the app's readiness record in that process; each
consumer reads it there. No shared store and no git run on a request.

- **A descriptor pin** (`activation.commit`, any ref) runs in every process,
  because each process prepares it from the descriptor at startup and
  reconcile.
- **A `--commit` reload pin** runs in the process that prepared it, on every
  consumer of that process. It is not durable: the descriptor does not hold
  it, so a restarted or another process runs the descriptor's pin, or the
  mounted folder for an unpinned app, as described above.
- **A pinned app this process has not prepared as a snapshot** refuses with
  `bundle_snapshot_not_prepared`. That covers a new or restarting process, a
  preparation in progress, and `require_commit: true` with no commit. A REST
  call answers `503`; the Data Bus leaves that app's handlers inactive, with a
  log line. Neither ever falls back to the mounted folder.

`kdcube bundle status` shows, for the proc process that answered, the path
both consumers load and the prepared snapshot's commit (`consumers`, scoped
to that process; another proc process answers for itself).

## `bundles.yaml` by run mode

### CLI local compose

Authority:

- staged into `workdir/config/bundles.yaml`

Typical use:

- local path bundles while editing source code on the host
- or git bundles resolved into local cache

Important local settings:

- `assembly.paths.host_bundles_path`
- `assembly.paths.host_managed_bundles_path`

Important runtime rule:

- an initialized runtime reuses its existing `workdir/config/*.yaml`
- running `kdcube refresh --tenant <t> --project <p> --upstream --build` does
  not reseed default descriptors
- if you want different bundle roots or bundle entries in that runtime, edit `workdir/config/assembly.yaml` and `workdir/config/bundles.yaml` directly

For the step-by-step workflow, use:

- [how-to-configure-and-run-bundle-README.md](../sdk/bundle/build/how-to-configure-and-run-bundle-README.md)

Reload workflow:

- edit local bundle code
- keep `bundles.yaml` stable
- run:

```bash
kdcube bundle reload <bundle_id> --workdir <runtime-workdir> --path <repo-root>
```

That reapplies the mounted descriptor and clears proc bundle caches. The
receipt names what loaded (head and dirty state of the mounted tree). To load
a named commit instead of the tree, add `--commit <ref>` (see
[Activation at a commit](#activation-at-a-commit)).

### Direct local service run

Authority:

- the file pointed to by `BUNDLES_YAML_DESCRIPTOR_PATH`

Important distinction:

- `BUNDLES_YAML_DESCRIPTOR_PATH` controls plain descriptor reads and file-backed
  bundle descriptor authority
- proc can load/reset from that bundle descriptor authority directly

For direct proc debug, set at least:

```bash
BUNDLES_YAML_DESCRIPTOR_PATH=/abs/path/to/bundles.yaml
```

If you want startup env reset to rebuild the registry from the file, set:

```bash
BUNDLES_YAML_DESCRIPTOR_PATH=/abs/path/to/bundles.yaml
BUNDLES_FORCE_ENV_ON_STARTUP=1
```

### AWS deployment

Authority:

- in `aws-sm`, live deployment-scoped bundle descriptor authority is grouped
  AWS SM docs
- `bundles.yaml` is the deployment import/export format and runtime-readable
  snapshot

Supported operational model:

- bundles from git only
- do not use local `path:` bundles
- do not use local host bundle roots

## Local development rule

For local development with code edits on the host:

- define the bundle in `bundles.yaml` with `path: /bundles/...`
- set `assembly.paths.host_bundles_path` to the matching host root
- run KDCube via the CLI compose path
- use `kdcube bundle reload <bundle_id>` after code changes

That is the correct local dev contract.

For AWS deployment:

- define the bundle from git
- do not use `path`
- do not use `assembly.paths.host_bundles_path`
