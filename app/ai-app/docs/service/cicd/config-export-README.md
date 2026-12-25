---
id: repo:kdcube/app/ai-app/docs/service/cicd/config-export-README.md
title: "Configuration export and import"
summary: "What kdcube config export writes, what each flag adds, where each part is read from for every secrets provider, what is never exported and why, the output layout, and how kdcube config import and the cloud secrets intake consume it."
tags: ["service", "cicd", "cli", "secrets", "export", "import", "bootstrap"]
keywords: ["kdcube config export", "kdcube config import", "configuration bootstrap", "include-platform-descriptors", "include-user-data", "secrets folder export", "bundles.secrets.yaml", "secrets.yaml users root", "user_bundle_props", "user props export", "browser-approved secret export", "bootstrap selection", "acquired tokens excluded", "connection hub records excluded", "runtime records excluded", "SECRETS_YAML", "BUNDLES_SECRETS_YAML", "aws secrets manager bootstrap", "secrets-file", "secrets-service", "host-vault", "aws-sm", "aws-sm-prefix", "write-rule", "write-new", "no-runtime-writers"]
updated_at: 2026-10-17
see_also:
  - repo:kdcube/app/ai-app/docs/service/cicd/cli-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/service/secrets/secret-management-cli-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/service/secrets/secrets-service-README.md
  - repo:kdcube/app/ai-app/docs/service/cicd/delegated-management-service-README.md
  - repo:kdcube/app/ai-app/docs/configuration/secrets-descriptor-README.md
  - repo:kdcube/app/ai-app/docs/sdk/solutions/connections/connection-hub-token-storage-README.md
---
# Configuration export and import

`kdcube config export` writes everything needed to bootstrap the
configuration of another deployment: the descriptors, the secrets wherever
they are stored, and, with a flag, the users' own secrets and props. The same
writer produces the same output for every secrets provider, so an export from a
`secrets-file` runtime and one from a `secrets-service`, `host-vault` or
`aws-sm` runtime are interchangeable.

```bash
kdcube config export \
  --tenant <tenant> --project <project> \
  --out-dir <out-dir> \
  --include-platform-descriptors \
  --include-user-data
```

The export never carries what the runtime acquires on its own: the tokens
Connection Hub obtains for connected accounts, Connection Hub's records about
them, and runtime records such as login attempts. The deployment re-acquires
those on use.

## 1) What each flag adds

| Flag | Adds | Read from |
| --- | --- | --- |
| *(none)* | `bundles.yaml` and `bundles.secrets.yaml` (`secrets-file` only; a provider-backed export needs `--include-platform-descriptors`) | the runtime's descriptor folder (`<workdir>/config`) |
| `--include-platform-descriptors` | `assembly.yaml`, `gateway.yaml`, `economics.yaml`, `bundles.yaml`; `secrets.yaml` with the `platform` secrets; `bundles.secrets.yaml` with every app's secrets; the `secrets/` folder with the app secrets | descriptors from `<workdir>/config`; secret values from the selected secrets provider (section 2) |
| `--include-user-data` (needs `--include-platform-descriptors`) | per-user secrets in `secrets/<bundle>/users/<user>/` and in the `users` root of `secrets.yaml`; the user props in `user-data/user_bundle_props.json` | per-user secrets from the provider; user props from PostgreSQL (`user_bundle_props`), read by the running processor |

Without `--include-user-data`, no user secret and no user prop is read or
written; a legacy `users` section of `secrets.yaml` is left out too.

## 2) Where the values come from, per provider

The provider is the deployment's `secrets.provider` in `assembly.yaml`. The CLI
picks the source from it; the output layout is the same either way.

### `secrets-file`: the CLI reads the runtime secrets folder

No server round trip and no browser approval. The CLI runs on the host that
holds the runtime, and reads the runtime secrets folder
(`<workdir>/config/secrets`, or the host folder of a declared
`secrets.runtime.root`) directly, byte for byte.

```text
 host                                             running runtime (docker compose)
 ─────────────────────────────────────────        ──────────────────────────────────
 kdcube config export
   │
   ├─ <workdir>/config/*.yaml ───────────────▶  assembly / gateway / economics /
   │    (secrets.yaml filtered while copied)    bundles / secrets / bundles.secrets
   │
   ├─ <workdir>/config/secrets/ ─────────────▶  secrets/   (+ users root, secrets: blocks)
   │    skip: runtime-record folders,
   │          acquired-token keys,
   │          per-user records without the flag
   │
   └─ (--include-user-data)
        docker compose exec chat-proc ────────▶  chat-proc ── its own pool ──▶ PostgreSQL
          rows on stdout, never printed                                     user_bundle_props
          prefixes passed in; the SELECT     ◀── rows ───────────────────────
          leaves Connection Hub props out
                                                user-data/user_bundle_props.json
```

The runtime must be started for the props (they are read with the
processor's own database connection, so no database credential reaches the
host).

### `secrets-service`, `host-vault`, `aws-sm`: one browser-approved transaction

The values live in the provider, which only the runtime can read. The CLI asks
the runtime for one `bootstrap` export transaction, a person approves it in
the browser, and the CLI exchanges the approval for the values over the
loopback callback. The deployment needs `management.secret_export.enabled:
true`.

```text
 kdcube config export                runtime (chat-proc)                       provider
 ────────────────────                ─────────────────────────────────         ────────────────
 1. start  ───────────────────────▶  /management/v1/secrets/export/start
    selection=bootstrap,             inventory: list every key (no values) ──▶ list keys
    user_data=<flag>, PKCE           drop before parsing: user keys without     (secrets-service,
                                       the flag, acquired-token keys             host-vault vault,
                                     freeze the manifest (targets, user_props)    AWS Secrets Manager)
 2. browser opens the approval page ◀ shows: secret count, "User props: included / not included"
    person approves (session confirmation)
 3. loopback callback ◀─────────────  one-time code
 4. exchange (code + verifier) ────▶  read exactly the frozen targets ─────────▶ read values
                                     (--include-user-data) read user_bundle_props,
                                       skip Connection Hub props
                        ◀───────────  values + user props, once
 5. the same writer as secrets-file: secrets/, secrets.yaml, bundles.secrets.yaml, user-data/
```

Descriptors other than the secret pair are copied from `<workdir>/config` as
for `secrets-file`; the pair itself is written from the approved values, so a
stale local `secrets.yaml` never reaches the export. A user secret that belongs
to no app has no folder home; it goes only to `users.<user>.secrets` in
`secrets.yaml`.

## 3) What is never exported, and why

| Left out | Where it lives | Why |
| --- | --- | --- |
| Acquired tokens: per-user keys under `connections.accounts.`, `delegated_to_kdcube.`, `remote_mcp.`, `linkedin.accounts.` | the provider's user scope | Connection Hub obtains them from the person's own consent; a copy elsewhere would be a credential nobody granted there. They are re-acquired on use. See [connection-hub-token-storage-README.md](../../sdk/solutions/connections/connection-hub-token-storage-README.md). |
| Connection Hub's props about those tokens: user props under `delegated_to_kdcube.` (connected accounts, account index, consent demands) | PostgreSQL `user_bundle_props` | They describe the tokens above; without the tokens they would point at accounts that are not connected. |
| Runtime-record folders: `login-attempts`, `card-credentials`, `oauth-refresh-tokens` | the runtime secrets folder | Runtime state of this deployment, not configuration. |
| Per-user secrets and user props without `--include-user-data` | provider; PostgreSQL | Users' data leaves only when asked for. |

Where each filter runs:

- **Secret keys** (both paths): in a provider-backed export the runtime drops
  the left-out keys from the inventory before the manifest is frozen, so
  nothing left out is ever read; in a `secrets-file` export the CLI checks each
  record's name before reading it. The CLI's writer applies the same rules
  again.
- **User props** (both paths): the `SELECT` on `user_bundle_props` itself leaves
  Connection Hub's props out (`WHERE NOT starts_with(key, <prefix>)`, the
  prefixes passed as a parameter), so those rows never leave the database and
  never count towards the 20000-row limit. The runtime and the CLI drop them
  again in Python whatever the database returns.

The CLI prints counts only, never a secret name or value.

## 4) Output layout

```text
<out-dir>/
├── assembly.yaml
├── gateway.yaml
├── economics.yaml
├── bundles.yaml
├── secrets.yaml                         platform secrets, nested
│                                        + users root (only with --include-user-data):
│                                          users.<user>.bundles.<bundle>.secrets
│                                          users.<user>.secrets       (user secrets of no app)
├── bundles.secrets.yaml                 bundles.items[]: { id, secrets: <nested app secrets> }
├── secrets/                             0700 folders, 0600 files, the file store's own layout
│   └── <bundle>/
│       ├── <key>.json                   {"value": "..."}  one app secret
│       └── users/<user>/<key>.json      one per-user secret (only with --include-user-data)
└── user-data/                           only with --include-user-data
    └── user_bundle_props.json           {schema: kdcube.export.user_bundle_props.v1,
                                          rows: [{user_id, bundle_id, key, subsystem, value_json}]}
```

The same values appear in `secrets/` and in the two YAML files. Both YAML files
are nested (`provider.token` is written as `provider: {token: ...}`), the shape
every secrets reader resolves. Two keys where one is below the other
(`token` and `token.child`) cannot both be nested: the export names the two
keys, removes the `secrets/` folder it created, and refuses, rather than drop
one. An existing `secrets/` in the out dir, a symbolic link in the source
folder, or an existing descriptor pair (unless `--replace-descriptor-files`)
also refuses (`--replace-descriptor-files` applies to a provider-backed export only).

`kdcube config export --aws-region ... --aws-sm-prefix ...` needs no
initialized workdir and no running runtime: it reads AWS Secrets Manager
directly with the caller's AWS access (section 5b).

## 5) How the export is consumed

```text
                         <out-dir>  (one export)
                              │
        ┌─────────────────────┼──────────────────────────────┐
        ▼                     ▼                              ▼
 kdcube config import   copy secrets/ by hand          cloud secrets intake
 (another local         (secrets-file target)          (ECS provisioning)
  deployment)                                          
        │                     │                              │
 descriptors applied;   cp -Rp secrets/. into          SECRETS_YAML         = secrets.yaml
 provider-backed:       <workdir>/config/secrets/      BUNDLES_SECRETS_YAML = bundles.secrets.yaml
   secrets.yaml +       before kdcube start,                 │
   bundles.secrets.yaml owned by the runtime user            ▼
   upserted into the                                   AWS Secrets Manager, prefix kdcube/<tenant>/<project>:
   store (--yes);                                        platform keys  → one secret per key
 secrets-file:                                           users subtree  → <prefix>/users/.../secrets
   the pair is staged                                    each bundle    → <prefix>/bundles/<id>/secrets
   as file authority                                                      (the secrets: block as JSON)
                                                       the aws-sm reader resolves a.b inside a document
```

- **`kdcube config import`** applies the descriptors. On a provider-backed
  target, `--yes` writes `platform`, `users` and every `secrets:` block into the
  store as governed upserts; on a `secrets-file` target the pair is staged as
  file authority (run it without `--yes`). Import does not place `secrets/`.
- **User props**: `kdcube config import --include-user-data` reads
  `user-data/user_bundle_props.json` and, after the descriptors, sends the
  props to the **running** runtime (section 5a). It works the same on a
  `secrets-file` and a provider-backed target; the runtime is the only database
  writer.
- **`secrets/` on a `secrets-file` target**: copy it with its modes before
  `kdcube start` (`cp -Rp "$OUT_DIR/secrets/." "$WORKDIR/config/secrets/"`),
  owned by the user the runtime runs as.
- **The cloud secrets intake** reads only the two YAML files. It accepts a
  `secrets.yaml` with only the `platform` and `users` roots, a user entry with
  only `secrets` and `bundles`, and `bundles.secrets.yaml` items with a unique
  `id` and a `secrets` mapping; the export writes exactly that shape.
- **App and per-person secrets of an AWS deployment** go straight into AWS
  Secrets Manager with `kdcube config import --aws-sm-prefix ...` (section 5b),
  without a CI secret and without a running runtime.
- **User props** have no cloud intake and no remote import: `kdcube config
  import --include-user-data` reaches the runtime of the local workdir only
  (section 5a). No CI secret is involved.

### 5a) User props import

```text
 kdcube config import --include-user-data            running runtime (chat-proc)           PostgreSQL
 ──────────────────────────────────────              ──────────────────────────            ────────────────
 user-data/user_bundle_props.json
   drop Connection Hub props (delegated_to_kdcube.*)
   --dry-run: counts only, nothing sent
   --yes: batches of ≤ 500 rows / 3 MiB,
          a fresh Idempotency-Key per batch and run
        │
        └─ POST /management/v1/user-props/import ─▶ refuse before admission: a Connection Hub
           Connection Hub bearer (the same one          prop, a duplicate, invalid JSON, > 500 rows
           as the secret import)                     Connection Hub admission: Card resource
                                                       urn:kdcube:management:user-props:<t>:<p>,
                                                       operation kdcube.management.user_props.import,
                                                       invocation policy (Once / Always)
                                                     effect ledger (the same key never runs twice)
                                                     one statement ───────────────────────────▶ INSERT … ON CONFLICT
                                                                                                 (user_id, bundle_id, key)
                                                                                                 DO NOTHING
                                                     counts ◀──────────────────────────────────  compare with the row
        ◀─ inserted / equal / different ──────────                                               stored before
```

- **Never overwrites.** A prop already stored is left as it is: `equal` when
  its value and subsystem match the export, `different` otherwise. Run the
  import again and nothing changes.
- **Counts only.** The CLI prints inserted, equal and different counts and
  the number of Connection Hub props left out; no prop name or value is shown,
  and the runtime's receipt and effect ledger hold counts only. The request
  digest that approval and replay bind is keyed, so the rows leave no reusable
  hash.
- **Authority.** The caller's Card needs the operation on the user-props
  resource, granted in Connection Hub's catalog like the secret writes
  (super-admin delegable). The operation is request-bound: with `Once`, each
  batch asks for its own browser approval (an import of N batches asks N
  times); `Always` approves every later batch and run.
- **Run it again at any time.** Each run sends fresh Idempotency-Keys, so a
  batch that failed (for example a database error) executes on the next run,
  and a later re-import is a real import, never a replay of an old receipt.
  Nothing is written twice: rows already stored count as equal or different.
- **The runtime must be up**, with delegated management enabled. The
  descriptors are applied first; a refused props import is simply run again.

### 5b) AWS Secrets Manager, directly

For a deployment whose secrets provider is `aws-sm`, the CLI reads and writes
the provider's own documents with the `aws` CLI and the caller's AWS access
(`--aws-region`, `--aws-profile`). Any of `--aws-sm-prefix`, `--aws-region` or
`--aws-profile` selects this mode; the prefix is `--aws-sm-prefix`, or
`kdcube/<tenant>/<project>` from `--tenant`/`--project` or the CLI defaults.
No workdir, runtime, Card or bearer is involved.

```text
 <prefix>/inventory                            every key (schema kdcube.aws_secret_inventory.v1)
 <prefix>/bundles/<app>/secrets                bundles.<app>.secrets.<tail>
 <prefix>/users/<user>/secrets                 users.<user>.secrets.<tail>
 <prefix>/users/<user>/bundles/<app>/secrets   users.<user>.bundles.<app>.secrets.<tail>
 <prefix>/platform/secrets                     platform.<tail>  (only with --include-platform-descriptors)
 <prefix>/bundles/secrets                      {<app>: that app's whole document}; ECS injects it as KDCUBE_BUNDLES_SECRETS_JSON
 each document is one JSON object, nested by <tail> (a.b.c → {"a": {"b": {"c": ...}}})
```

```bash
# Export: bundles.yaml (from <prefix>/bundles-meta), secrets.yaml (users root) and bundles.secrets.yaml.
kdcube config export --aws-sm-prefix kdcube/<tenant>/<project> --aws-region <region> --out-dir ./aws-export

# Import: compare first, then write.
kdcube config import --aws-sm-prefix kdcube/<tenant>/<project> --aws-region <region> \
  --descriptors-location ./aws-export --dry-run [--write-rule write-new]
kdcube config import --aws-sm-prefix kdcube/<tenant>/<project> --aws-region <region> \
  --descriptors-location ./aws-export --yes --no-runtime-writers [--write-rule write-new]
```

- **Export** reads `<prefix>/inventory` as the key list, then each document.
  A listed key whose document or value is missing stops the export and is
  named. The pair is written owner-only (folder `0700`, files `0600`) in the
  layout the import and the cloud intake read; an existing pair is replaced
  only with `--replace-descriptor-files`, checked before any value is read.
  `bundles.yaml` comes from `<prefix>/bundles-meta`; when that is absent the
  export says so and writes the secret pair only.
- **Import** reads `bundles.secrets.yaml`, and `secrets.yaml` when it exists
  (its `users` root carries the per-person secrets; its `platform` keys are
  written only with `--include-platform-descriptors`).
  `--write-rule overwrite` (the default) writes new and changed keys;
  `--write-rule write-new` writes only keys that have no value yet. Keys not in
  the folder are left as they are; deletion is always explicit.
- **Matched pairs.** Project Board and Connection Hub hold three values in
  common: peer proof (`problem-board@1-0` `connection_hub.peer_proof_secret` /
  `connection-hub@1-0` `project_membership.peer_proof_secret`), peer receipt
  (`connection_hub.peer_receipt_secret` /
  `card_transactions.problem_board_receipt_secret`) and identity lookup
  (`connection_hub.identity_lookup_secret` /
  `connections.delegated_credentials.admission.services.problem-board.signing_secret`).
  For each pair the folder touches, the dry run and the import compare both
  sides as they will be after the import (the folder value under the write
  rule, else the stored one): `match`, `one-side`, or `differs`. A pair that
  differs refuses the import before any write and is named, never its value;
  the dry run reports it and exits with an error.
- **Declared pairs.** An application that shares a secret with another one
  declares it under `config.matched_secrets` of its own entry in
  `bundles.yaml`: a name and two keys, never a value. The import reads the
  `bundles.yaml` in the folder. A declared pair is compared the same way, and
  it also refuses the import when only one side would hold a value. A
  declaration that cannot be read refuses the import too, and so does
  `matched_secrets` in any other place of the file. Without a
  declaration the command cannot know that a pair is missing, so the check of
  an environment that needs a pair has to demand it.

  ```yaml
  bundles:
    items:
    - id: orders@1-0
      config:
        matched_secrets:
        - name: request signature
          keys:
          - bundles.orders@1-0.secrets.billing.signing_secret
          - bundles.billing@1-0.secrets.callers.orders.signing_secret
  ```
- **`--dry-run`** reads and compares in memory and writes nothing. Each key is
  printed with its document and `new`, `equal`, and `would-overwrite`
  (overwrite) or `skipped` (write-new); never a value, length or hash.
- **A write** needs `--yes` and `--no-runtime-writers`: the runtime's own
  writes lock through Redis, which the CLI cannot take, so no runtime may write
  secrets under the prefix during the import. The inventory is written first,
  then each document is read again just before it is written, and only
  documents that change are written. Last, the aggregate `<prefix>/bundles/secrets`
  gets each imported app's whole document (other apps' entries stay); it is
  updated only where it exists, since the deployment creates it, and the dry
  run reports it as `equal`, `would-update` or `absent`. The first failed write
  stops the import and names the documents already written; rerunning is safe,
  under `write-new` the earlier writes compare equal, and a rerun with nothing
  left to write still brings the aggregate up to date.
- Values go to the `aws` CLI only on stdin (`--secret-string file:///dev/stdin`)
  and come back only on stdout; an AWS error is reported by document name and
  exit code, never with its text. `--include-user-data`, `--reload`,
  `--skip-secret-values` and `--credential-stdin` are refused in this mode.

## 6) Code

| Part | Code |
| --- | --- |
| CLI command, source selection | `kdcube_cli/cli.py` (`config export`, `_export_runtime_secrets`, `_write_bootstrap_export`) |
| The one writer (folder, nesting, users root, filters) | `kdcube_cli/runtime_secrets_export.py` |
| Bootstrap transaction, inventory filter, props read | `kdcube_ai_app/apps/chat/proc/rest/management/secret_export_routes.py`, `secret_runtime.py` |
| Import of the pair | `kdcube_cli/management/secret_descriptors.py` |
| User props import: CLI (batches, request, receipt) | `kdcube_cli/cli.py` (`_load_exported_user_props`), `kdcube_cli/secrets_commands.py` (`apply_user_props_import`), `kdcube_cli/management/models.py` |
| User props import: route, contract, statement | `kdcube_ai_app/apps/chat/proc/rest/management/routes.py`, `user_props_contracts.py`, `user_props_runtime.py` |
| AWS Secrets Manager export and import (section 5b) | `kdcube_cli/aws_sm_secrets.py`, `kdcube_cli/cli.py` (`_aws_sm_config_export`, `_aws_sm_config_import`); parity with `kdcube_ai_app/infra/secrets/manager.py` (`AwsSecretsManagerSecretsManager`) in `kdcube_cli/tests/test_aws_sm_config.py` |
