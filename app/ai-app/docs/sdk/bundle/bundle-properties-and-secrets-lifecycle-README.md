---
id: repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/bundle-properties-and-secrets-lifecycle-README.md
title: "Bundle Properties And Secrets Lifecycle"
summary: "Concise bundle-author lifecycle for code defaults, descriptor/admin bundle props, effective runtime props, bundle secrets, user-scoped state, and what is merged versus only stored as authority."
tags: ["sdk", "bundle", "configuration", "props", "secrets", "lifecycle", "descriptor"]
keywords: ["bundle props lifecycle", "bundle secrets lifecycle", "configuration_defaults", "bundle_props_defaults", "effective bundle props", "bundles.yaml config", "bundles.secrets.yaml", "descriptor authority", "redis bundle props cache", "set_bundle_prop", "set_bundle_secret", "bundle props merge", "bundle props materialization"]
updated_at: 2026-11-07
see_also:
  - repo:kdcube-ai-app/app/ai-app/docs/configuration/bundle-runtime-configuration-and-secrets-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/configuration/runtime-configuration-and-secrets-store-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/configuration/bundles-descriptor-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/configuration/bundles-secrets-descriptor-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/bundle-reserved-platform-properties-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/bundle-platform-integration-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/bundle-entrypoint-classes-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/build/how-to-configure-and-run-bundle-README.md
---
# Bundle Properties And Secrets Lifecycle

This page is the concise bundle-author view of bundle props and secrets.

Use it when you need to know:

- where `configuration_defaults()` fits
- whether descriptor values are merged with code defaults
- what `self.bundle_prop(...)` reads
- what is written to `bundles.yaml` or `bundles.secrets.yaml`
- why Bundle Admin can show `defaults` and `props` separately
- why secrets, user props, and request context are not part of the same merge

For the full cross-platform configuration model, use
[Bundle Runtime Settings, Configuration, and Secrets](../../configuration/bundle-runtime-configuration-and-secrets-README.md).
For the store-level authority model, use
[Runtime Configuration and Secrets Store](../../configuration/runtime-configuration-and-secrets-store-README.md).

## Bundle Code Access Contract

Use helpers, not backing fields:

| Need | Read API |
| --- | --- |
| Effective non-secret bundle config | `self.bundle_prop("path.to.value", default)` |
| Whole effective props snapshot | `dict(self.bundle_props or {})` only when a snapshot is required |
| Current bundle deployment secret | `await get_secret("b:path.to.secret")` |

Do not read deployment secrets from `self.bundle_secrets`, `config.secrets`, or
raw descriptor helpers. Secrets have no code defaults and are not merged with
props.

Properties are the app's ONLY configuration channel. Every runtime knob an
operator may need to change — a model's output-token budget, a timeout, a
feature toggle — is a descriptor property read via `bundle_prop(...)`; process
env vars are not a configuration surface (a knob that exists only as
`os.getenv(...)` is invisible to the deployment: nothing declares it, nothing
sets it, no admin surface can change it). When a bundle vendors a standalone
solution whose own config reads env vars, that stays the solution's STANDALONE
idiom: the wrap overlays the descriptor property onto the vendored config, and
the env/default value applies only when the property is absent.

## Terms

| Term | Meaning |
| --- | --- |
| Code defaults | Non-secret bundle defaults declared by bundle code, usually through `configuration_defaults()` and the `configuration` property on a `BaseEntrypoint` family class. |
| Descriptor/admin props | Non-secret deployment-scoped bundle overrides stored in the configured bundle descriptor authority, usually `bundles.yaml -> bundles.items[].config` in file-backed mode. |
| Effective bundle props | Runtime view used by bundle code and platform route checks: code defaults deep-merged with descriptor/admin props. |
| Bundle secrets | Deployment-scoped bundle secrets stored in the configured secrets provider, represented as `bundles.secrets.yaml` in local secrets-file mode or provider-backed state in cloud mode. |
| User-scoped state | Per-user bundle props/secrets. This is separate operational state and is not merged into deployment-scoped bundle props. |

## Lifecycle Diagram

```text
Bundle source code
  entrypoint.configuration_defaults()
  entrypoint.configuration
          |
          v
  bundle_props_defaults
  (code defaults only)
          |
          | deep merge at runtime
          v
+-----------------------------+
| effective bundle props      |
| self.bundle_prop("a.b")     |
+-----------------------------+
          ^
          |
          | deployment/admin overrides
          |
bundles.yaml / descriptor authority
  bundles.items[].config
          ^
          |
          | set_bundle_prop(...)
          | Bundle Admin props write
          | kdcube bundle --set-config
          |
operator / bundle code writes
```

Runtime cache and notification path:

```text
descriptor authority
      |
      | load or write
      v
Redis bundle-props cache
(descriptor/admin props, not code defaults)
      |
      | publish bundles.props.update
      v
cached bundle instance
      |
      | refresh_bundle_props()
      v
deep_merge(bundle_props_defaults, descriptor/admin props)
      |
      v
on_props_changed(previous_props, current_props, ...)
```

Request-time REST/widget/MCP path:

```text
incoming operation/widget/MCP request
      |
      v
load or reuse entrypoint instance
      |
      v
read descriptor/admin props from authority
      |
      v
_apply_rest_bundle_props_to_workflow(...)
      |
      v
deep_merge(code defaults, descriptor/admin props)
      |
      v
platform checks + bundle handler
enabled.*, visibility, ui.widgets.*, role_models, embedding, execution.runtime
```

Secrets use a separate path:

```text
bundles.secrets.yaml or configured secrets provider
      |
      v
await get_secret("b:group.key")

bundle service override:
      |
      v
await get_secret("openai.api_key")
      |
      +-- first: current bundle secret services.openai.api_key
      +-- then: platform/global secret platform.services.openai.api_key
```

Descriptor apply/export path:

```text
seed descriptor directory
bundles.yaml + bundles.secrets.yaml
          |
          | kdcube bundle config apply --descriptors-location <dir>
          v
active runtime bundle authority
workdir/config/bundles.yaml + bundles.secrets.yaml
          |
          | Bundle Admin / set_bundle_prop / set_bundle_secret
          v
new live deployment-scoped bundle state
          |
          | kdcube config export --out-dir <dir>
          v
reviewable descriptor output
bundles.yaml + bundles.secrets.yaml
```

`bundle config apply` is a user/operator action for reapplying seed bundle
descriptors to an existing runtime. It does not touch `assembly.yaml`,
`gateway.yaml`, `economics.yaml`, or `secrets.yaml`. Export is the reverse safety valve: use it
before replacing runtime bundle descriptors when Bundle Admin or runtime writes
may have made the live state newer than the seed files.

## What Is Merged

Effective runtime bundle props are merged.

For `BaseEntrypoint` family bundles:

1. Constructor initializes `self.bundle_props` from `bundle_props_defaults`.
2. `bundle_props_defaults` is computed from code defaults with external props temporarily absent.
3. `on_bundle_load()` calls `refresh_bundle_props(...)` when tenant/project are known.
4. `refresh_bundle_props(...)` reads descriptor/admin props from the configured authority or Redis cache and deep-merges them over code defaults.
5. REST, MCP, public API, and widget routes also apply descriptor/admin props to the workflow before evaluating route checks or calling decorated methods.

This means bundle code should normally read:

```python
self.bundle_prop("my_feature.enabled", default=True)
```

Those are effective runtime props, not raw descriptor reads.

Merge semantics:

- dictionaries merge recursively
- descriptor/admin values override code defaults at the same path
- scalar values and lists replace the default value at that path
- reserved platform paths such as `enabled.*`, `role_models`, `embedding`,
  `services.llm.custom`,
  `ui.widgets.*`, `execution.runtime`, and `surfaces.as_consumer.mcp.services` are still stored in
  the same bundle props layer; they are special only because platform code
  interprets them

## How Props Reach The Model Service

Merged props are data; some of them must ALSO change runtime objects. That
application happens at one moment inside every `refresh_bundle_props(...)`,
in two layers:

1. **Platform-interpreted paths** — applied by the platform itself
   (`_apply_bundle_props_overrides`, internal; do not override it):
   `role_models` into `config.set_role_models(...)`, `embedding` into
   `config.set_embedding(...)`, and `services.llm.custom` (the shared locally
   served-model gateway endpoint, shared context fallback, and exact-model
   `model_overrides`) into the Config's custom-model state — rebuilding the
   models service when config changed, so the model router hands out clients
   built from the fresh state. Model identity comes from `role_models` or the
   per-user composer pick and is sent to the gateway per request; there is no
   second `model_name` setting in `services.llm.custom`. The per-user pick
   overlays `role_models` per turn through the request's bundle call context;
   it never touches the durable props. A model option may also declare
   `num_ctx`. The router resolves context size as picker option, then the
   exact-model service default, then the shared service fallback. The stored
   user preference remains only `{provider, model}`.
2. **Bundle-specific application** — the public template hook:

   ```python
   async def on_apply_props(self, props: Dict[str, Any]) -> bool | None:
       my_cfg = props.get("my_feature") or {}
       ...apply onto self.config / runtime objects...
       return True   # when the models service must be rebuilt
   ```

   Called after layer 1 on every props application, on every surface: the
   turn door's refresh and the REST/widget/MCP/local-operation apply paths
   alike. Async (secrets are awaitable), no
   `super()` call to forget (the base is a no-op), and the base owns the
   models-service rebuild when the hook returns `True`. Do not override
   `_apply_bundle_props_overrides` instead: it is synchronous,
   platform-internal, and a missing `super()` there silently disables
   `role_models`/`embedding` application.

Reading config-affecting props anywhere earlier — the constructor in
particular — sees code defaults only; anywhere later, the models service may
already have been built from stale config.

## What Is Not Merged Or Materialized

The effective merge does not mean every store is rewritten with every default.

| Thing | Behavior |
| --- | --- |
| `bundles.yaml` | Stores descriptor/admin props, normally deployment overrides under `items[].config`. Code defaults are not automatically materialized into the file just because a bundle loads. |
| Bundle Admin props read | Returns persisted `props` and code `defaults` separately. The UI may present an effective view, but the API keeps both pieces visible. |
| Bundle Admin merge write | Merges the submitted patch into the persisted descriptor/admin props, not into a hidden copy of every code default. |
| `reset-code` admin action | Intentionally materializes current code defaults into persisted bundle props. Use it only when that is the desired operator action. |
| `read_plain("b:...")` / `get_plain("b:...")` | Reads raw descriptor data. It is not the same as `self.bundle_prop(...)`. |
| YAML anchors and aliases | Parsed before runtime sees the document. A later admin write serializes materialized values, not the original anchor links. |
| Bundle secrets | Not merged into bundle props. They are read through the secrets provider. |
| User-scoped props/secrets | Not merged into deployment-scoped bundle props or exported to descriptors. |
| `bundle_call_context` | Request-scoped overlay for the current invocation only. It is not durable config. |

## Where Each Surface Reads From

| Surface | Reads | Notes |
| --- | --- | --- |
| Bundle Python code | `self.bundle_prop(...)` | Effective props after code defaults and descriptor/admin props are merged. Use `self.bundle_props` only when a full snapshot is required. |
| API/MCP/widget route visibility | Effective workflow props | The route layer applies descriptor/admin props to the workflow before checking `enabled.*`, roles, visibility overrides, and other platform-interpreted paths. |
| Source-folder widget serving | Effective workflow props | `ui.widgets.<alias>.src_folder` and `build_command` may live in code defaults, with descriptors carrying only deployment overrides. |
| Bundle Admin props GET | `props` plus `defaults` | Exposes persisted props and code defaults separately so an admin can see both authority and default shape. |
| Bundle Admin props write | Descriptor/admin props authority | Updates persisted non-secret bundle props, refreshes Redis cache, and publishes a props update. |
| Raw descriptor helpers | Descriptor file/value only | Use only when you intentionally need raw deployment descriptor state. |
| Secrets helpers | Configured secrets provider | `b:` keys resolve within the current bundle. Service helpers resolve bundle-specific provider keys before platform/global fallback. |

## Source-Folder Widgets

For buildable widgets, the source/build config belongs in bundle defaults when
it is intrinsic to the bundle:

```python
def configuration_defaults(self):
    base = dict(super().configuration_defaults())
    ui = dict(base.get("ui") or {})
    widgets = dict(ui.get("widgets") or {})
    widgets["news"] = {
        "enabled": True,
        "src_folder": "ui/widgets/news",
        "build_command": "npm install --no-package-lock && OUTDIR=<VI_BUILD_DEST_ABSOLUTE_PATH> npm run build",
    }
    ui["widgets"] = widgets
    base["ui"] = ui
    return base
```

Descriptors should carry intentional deployment overrides:

```yaml
bundles:
  items:
    - id: news@2026-05-20-12-05
      config:
        enabled:
          widget:
            news: false
```

It is also acceptable for a seed descriptor to repeat `src_folder` and
`build_command` when the descriptor is meant to be self-documenting or when an
older runtime must be supported. In the current runtime contract, route-time
static widget serving evaluates effective props after merging code defaults and
descriptor/admin props.

If a source-folder widget is discovered but no static artifacts are built,
debug in this order:

1. entrypoint inherits a concrete `BaseEntrypoint` family class or implements
   the same `_ensure_ui_build(...)` contract
2. `@ui_widget(alias=...)` alias matches `ui.widgets.<alias>`
3. effective props contain `ui.widgets.<alias>.src_folder` and `build_command`
4. build command writes to `OUTDIR=<VI_BUILD_DEST_ABSOLUTE_PATH>`
5. runtime logs do not show a bundle import/load failure

## Secrets Lifecycle

Bundle secrets are deployment-scoped and separate from non-secret bundle props.

Read a bundle secret:

```python
from kdcube_ai_app.apps.chat.sdk.config import get_secret

token = await get_secret("b:integrations.telegram.bot_token")
```

Write a deployment-scoped bundle secret:

```python
from kdcube_ai_app.apps.chat.sdk.config import set_bundle_secret

await set_bundle_secret("integrations.telegram.bot_token", token)
```

Use service-secret helpers for provider keys that support bundle-specific
override plus platform fallback:

```python
from kdcube_ai_app.apps.chat.sdk.config import get_secret

api_key = await get_secret("openai.api_key")
```

Resolution order for service secrets:

1. current bundle secret `services.<provider>.<key>`
2. platform/global secret `platform.services.<provider>.<key>`

Secrets are never read from `bundles.yaml`, and bundle props are never used to
store secret values.

When an override takes effect: provider keys are resolved at construction
moments — the turn door resolves them into the `ConfigRequest` before the
turn's `Config` and models service are built, so on the chat path a rotated
bundle secret applies on the NEXT turn with no further action. Nothing
watches secrets afterwards: a long-lived or cached instance keeps the keys
its `Config` was built with until it is reconstructed. There is no
props-style refresh/notify cycle for secrets.

## Write Path

Trusted deployment bootstrap may use
`ISecretsManager.create_bundle_secret(provider_key, value)` to create a durable
bundle key only if absent. It returns whether creation won, preserves existing
values, and has no read-then-overwrite fallback on unsupported providers. The
local installer uses this before application startup for Connection Hub's
three deployment signers. See the
[CLI secret management section](../../../src/kdcube-ai-app/kdcube_cli/README.md#secret-management)
for selected-provider behavior and deployment limits. This capability is
separate from runtime-acquired ephemeral custody and is not exposed as a model
or delegated management bootstrap operation.

Use supported helpers or platform APIs rather than editing runtime files from
bundle code.

| Operation | Effect |
| --- | --- |
| `await set_bundle_prop(path, value)` | Persists deployment-scoped non-secret bundle prop through the configured bundle descriptor authority, updates Redis cache, and publishes `bundles.props.update`. |
| Bundle Admin props merge | Same authority/cache/update path, with admin actor metadata. |
| `kdcube bundle --set-config ...` | Patches the staged runtime descriptor for the active workdir and should be followed by reload when runtime behavior must change. |
| A descriptor file edited in place (a sync tool, an editor) | Changes what the authority reads, but publishes nothing: running code sees the new values on its next read, while a deployed widget's first fresh load publishes `bundles.props.update` itself, so the app is prepared again ([Static Widget Serving](ui-components-lifecycle-README.md#when-the-apps-properties-changed-after-it-was-prepared)). Prefer `kdcube bundle config apply` or a reload. |
| `kdcube bundle config apply --descriptors-location ...` | Reapplies seed `bundles.yaml` and optional `bundles.secrets.yaml` into an existing runtime. This is a user/operator descriptor-authority action, not a platform refresh. |
| `kdcube config export --out-dir ...` | Exports deployment-scoped live bundle descriptors back to `bundles.yaml` and `bundles.secrets.yaml` for review or seed descriptor updates. |
| `await set_bundle_secret(path, value)` | Persists deployment-scoped bundle secret through the configured secrets provider. |
| Bundle Admin secrets write | Writes bundle secrets through the configured secrets provider and tracks key metadata for admin/export flows. |

## Practical Rules

- Put stable, non-secret bundle-owned defaults in `configuration_defaults()`.
- Put deployment-specific non-secret overrides in `bundles.yaml` or through
  Bundle Admin/CLI config writes.
- Put deployment-scoped bundle secrets in `bundles.secrets.yaml` or the
  configured secrets provider.
- Put per-user state in user props/secrets, not in deployment bundle props.
- Use `self.bundle_prop(...)` for effective runtime config.
- Use `get_plain("b:...")` only for raw descriptor inspection.
- Do not expect code defaults to appear in `bundles.yaml` unless an operator
  explicitly materializes them through reset/export/write flows.
