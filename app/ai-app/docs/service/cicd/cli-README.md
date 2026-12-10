---
id: repo:kdcube/app/ai-app/docs/service/cicd/cli-README.md
title: "Current KDCube CLI"
summary: "Current implemented CLI surface for local environment bootstrapping, workdir preparation, Docker Compose startup, descriptor validation, serving-catalog checks, exact delegated secret management, host-vault activation, deployment source attestation, maintainer package-source builds, and deployment selection."
tags: ["service", "cicd", "cli", "env", "deployment", "bundle"]
keywords: ["kdcube cli", "local environment bootstrap", "workdir setup", "docker compose control", "descriptor validation", "app-owned delegated catalog", "catalog drift check", "current cli contract", "local deployment tooling", "deployment source attestation", "running image id", "widget server source comparison", "multiple local runtime snapshots", "single active local deployment", "tenant project workdir namespace", "bundle config patch", "bundle secret patch", "bundle delete", "managed bundle deletion", "purge-data", "force-retire", "targeted bundle retirement", "host vault stage", "host vault activate", "host vault recover", "kdcube bundle command", "bundle reload internals", "reload-authority", "maintainer local Python package", "unpublished package candidate"]
updated_at: 2026-09-24
see_also:
  - repo:kdcube/app/ai-app/docs/service/cicd/release-README.md
  - repo:kdcube/app/ai-app/docs/service/cicd/descriptors-README.md
  - repo:kdcube/app/ai-app/docs/service/cicd/config-export-README.md
  - repo:kdcube/app/ai-app/docs/service/cicd/design/cli--as-control-plane-README.md
  - repo:kdcube/app/ai-app/docs/service/cicd/deployment-target-control-api-README.md
  - repo:kdcube/app/ai-app/docs/configuration/assembly-descriptor-README.md
  - repo:kdcube/app/ai-app/docs/configuration/secrets-descriptor-README.md
  - repo:kdcube/app/ai-app/docs/configuration/bundles-descriptor-README.md
  - repo:kdcube/app/ai-app/docs/configuration/service-runtime-configuration-mapping-README.md
  - repo:kdcube/app/ai-app/docs/configuration/gateway-descriptor-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/service/secrets/secrets-service-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/service/secrets/secret-management-cli-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/service/secrets/host-vault-README.md
  - repo:kdcube/app/ai-app/docs/service/environment/setup-dev-env-README.md
  - repo:kdcube/app/ai-app/docs/service/environment/setup-for-dockercompose-README.md
---
# KDCube CLI (Design)

This document defines the **initial CLI surface** and behavior. The CLI is for:

- **Platform developers** running services on host (PyCharm/IntelliJ or shell).
- **Compose users** running the all‑in‑one stack.
- **Release tooling** (validate and render assembly descriptors).

CLI root (code): `src/kdcube-ai-app/kdcube_cli`

Task-shaped recipes (install clean, install from descriptors, daily
operations): `docs/recipes/operations/`. In a terminal, a plain `kdcube init`
collects tenant/project, defaults to the latest platform release, offers Google
login by default, stages Connection Hub, KDCube Services, User Memories, and
workspace, and ends with a first-run checklist of unfilled placeholder slots.

Product CLIs and Python automation use the typed
[deployment-target control API](deployment-target-control-api-README.md).
That API owns local target selection, status, prepare-only initialization,
lifecycle, and application-surface coordinates. The executable keeps parsing,
interactive choices, terminal rendering, and process exit behavior at its
outer boundary.

---

## Current vs Planned

This page documents the current implemented CLI contract.

Use it for:

- commands that exist now
- current runtime/workdir behavior
- current descriptor-driven local install flow

Do not read it as the future deployment-first CLI contract.

That future model is tracked separately here:

- [cli--as-control-plane-README.md](design/cli--as-control-plane-README.md)

Short version of the difference:

- current CLI: centered on bootstrapping and reusing a concrete local runtime workdir
- planned CLI: centered on deployment identity first (`tenant/project`, defaults, profiles, start/stop/reload/export as first-class operations)

In both models, the deployment boundary is the same:

- one running deployment = one effective `tenant/project` scope
- use separate deployments, and dedicated backing infrastructure where
  required, for account-level or lifecycle isolation such as `dev`, `staging`,
  and `prod`
- keep multiple bundles inside one `tenant/project` when they belong to the
  same environment

So `tenant/project` is the deployment scope, not the bundle boundary. The name
alone is not an infrastructure sandbox: backing services may be shared through
tenant/project namespaces.

Important local-runtime rule:

- one machine may contain many local runtime snapshots under different
  `tenant/project` namespaces
- the current compose-backed local runtime should still be treated as a
  one-active-deployment-at-a-time model by default
- do not assume that two different runtime workdirs imply two safely concurrent
  local KDCube stacks

## 1) Immediate use cases

1) **Generate local env files (platform dev)**
   - Create `.env` files in service locations
   - Create required local directories
   - Merge with existing `.env` values

2) **Generate compose env files (all‑in‑one)**
   - Produce `.env.*` files in `deployment/docker/all_in_one_kdcube`
   - Create data folders

2b) **Compose with custom UI (advanced)**
   - Use an `assembly.yaml` that includes `frontend.build` or `frontend.image`
   - If `frontend.image` is set, the UI build is skipped
   - If `frontend.build` is set, the UI repo is cloned and built
   - Switches compose mode to `custom‑ui‑managed‑infra`
   - `frontend.config` alone does **not** trigger this mode

3) **Validate assembly descriptor**
   - Validate schema + refs

4) **Apply bundle descriptors**
   - Use `bundles.yaml` (+ `bundles.secrets.yaml`) to seed runtime bundles + secrets

---

## 2) Commands (initial)

Note for Debian/Ubuntu operators: recent system Python builds may block direct
`pip install` into the system environment with `externally-managed-environment`
(PEP 668). In that case, install the CLI into a dedicated virtual environment,
for example:

```bash
sudo apt-get update
sudo apt-get install -y python3-pip python3-venv
python3 -m venv ~/.venvs/kdcube-cli
~/.venvs/kdcube-cli/bin/pip install -e /path/to/kdcube_cli
~/.venvs/kdcube-cli/bin/kdcube --help
```

### 2.1 `kdcube env init` (platform dev, host)

**Goal:** Create envs for running ingress/proc on host + infra via `local-infra-stack`.

```
kdcube env init \
  --mode dev-host \
  --repo /path/to/kdcube-ai-app
```

**Sources:**
- `deployment/docker/local-infra-stack/sample_env/*`

**Targets (default paths):**
- `deployment/docker/local-infra-stack/.env`
- `deployment/docker/local-infra-stack/.env.postgres.setup`
- `deployment/docker/local-infra-stack/.env.proxylogin`
- `src/kdcube-ai-app/kdcube_ai_app/apps/chat/ingress/.env.ingress`
- `src/kdcube-ai-app/kdcube_ai_app/apps/chat/proc/.env.proc`
- `src/kdcube-ai-app/kdcube_ai_app/apps/metrics/.env.metrics`
- `ui/chat-web-app/public/private/config.hardcoded.json` (generated UI config)

**Folders created (default set):**
- `deployment/docker/local-infra-stack/data/postgres`
- `deployment/docker/local-infra-stack/data/redis`
- `deployment/docker/local-infra-stack/data/clamav-db`
- `deployment/docker/local-infra-stack/data/bundles`
- `deployment/docker/local-infra-stack/data/bundle-local-storage`
- `deployment/docker/local-infra-stack/data/exec-workspace`
- `deployment/docker/local-infra-stack/data/react-debug`
- `deployment/docker/local-infra-stack/logs`

### 2.2 `kdcube env init` (compose)

```
kdcube env init \
  --mode compose \
  --repo /path/to/kdcube-ai-app
```

**Sources:**
- `deployment/docker/all_in_one_kdcube/sample_env/*`

**Targets:**
- `<workdir>/config/.env`
- `<workdir>/config/.env.ingress`
- `<workdir>/config/.env.proc`
- `<workdir>/config/.env.metrics`
- `<workdir>/config/.env.postgres.setup`
- `<workdir>/config/.env.proxylogin` (optional)
- `<workdir>/config/frontend.config.<mode>.json`

**Folders created:**
- `<workdir>/data/*` (same subfolders as above)
- `<workdir>/logs/*`

### 2.3 Custom UI via assembly descriptor (compose)

When `assembly.yaml` contains `frontend.build` or `frontend.image`, the CLI uses
**custom‑ui‑managed‑infra** compose mode:

- `frontend.image` → use a prebuilt UI image (skip build)
- `frontend.build` → clone repo and build UI

`frontend.config` (auth type, routes prefix, debug flags) is runtime metadata consumed in
both modes and does **not** trigger `custom‑ui‑managed‑infra` on its own.

The CLI also generates runtime `config.json` from `frontend_config`.
If `frontend_config` is omitted, it falls back to a built-in template based on auth mode:
- `simple` -> `config.hardcoded.json`
- `cognito` -> `config.cognito.json`
- `delegated` -> `config.delegated.json`
- `bundle` -> generated config with browser `authType: "bundle"`

If `nginx_ui_config` is omitted, the CLI falls back to the built-in `nginx_ui.conf`.

When `proxy.ssl: true` and `assembly.domain` is set, the CLI also patches the
runtime nginx SSL config so `YOUR_DOMAIN_NAME` is replaced in `server_name` and
default Let’s Encrypt cert paths under `/etc/letsencrypt/live/<domain>/...`.
See: [docs/configuration/assembly-descriptor-README.md](../../configuration/assembly-descriptor-README.md)

If `platform.ref` is present in the descriptor, the install source selector
adds **assembly-descriptor**, which pulls that tag from DockerHub.

The wizard asks whether to apply the descriptor to **frontend**
and/or **platform** (these can be enabled independently).

If no path is provided, the wizard uses `config/assembly.yaml` in the workdir
and seeds it from `deployment/assembly.yaml`.

When an assembly descriptor is provided, the wizard writes non‑secret values
back into `assembly.yaml` (tenant/project, auth, infra, paths) and then renders
`.env*` from it. The assembly file becomes the source of truth for local config.

The CLI also mounts descriptor files into runtime services so code can read
plain non-secret descriptor values directly:

- `/config/assembly.yaml`
- `/config/bundles.yaml`

This is the runtime contract behind `read_plain(...)` / `get_plain(...)`.
See:
[docs/configuration/service-runtime-configuration-mapping-README.md](../../configuration/service-runtime-configuration-mapping-README.md)

The same descriptor also controls workspace/session bootstrap settings for agent runtimes:

- `storage.workspace.type` -> `REACT_WORKSPACE_IMPLEMENTATION`
- `storage.workspace.repo` -> `REACT_WORKSPACE_GIT_REPO`
- `storage.claude_code_session.type` -> `CLAUDE_CODE_SESSION_STORE_IMPLEMENTATION`
- `storage.claude_code_session.repo` -> `CLAUDE_CODE_SESSION_GIT_REPO`

Repo field contract:

- `platform.repo` and `frontend.build.repo` should use a cloneable repo spec:
  - `git@github.com:org/repo.git`
  - `https://github.com/org/repo.git`
  - `org/repo`
- older single-name values such as `kdcube-ai-app` are still accepted for
  backward compatibility, but new descriptors should use one of the cloneable
  forms above

### 2.3a Plain init (no descriptor source required)

`kdcube init` is **first-time setup only**. It refuses if the target workdir
already has `install-meta.json`. To rebuild platform images / restart on an
existing workdir, use [`kdcube refresh`](#refresh) (see §2.4).

Primary form — pass a tenant and a project; the CLI creates the runtime under
the platform default base `~/.kdcube/kdcube-runtime/<tenant>__<project>/`:

```bash
kdcube init --tenant acme --project prod
```

Interactive prompting is the default when stdin and stdout are attached to a
terminal. Bare init first collects tenant/project:

```bash
kdcube init
```

`-i` forces prompts when terminal detection is unavailable. `--non-interactive`
disables prompts for scripts and requires target/auth inputs to be supplied by
flags or descriptors.

To stage common local service secrets without editing YAML:

```bash
kdcube init --tenant acme --project prod --prompt-secrets
```

To add a public HTTPS origin, for example an ngrok origin, to
`assembly.yaml -> cors.allow_origins` during init:

```bash
kdcube init --tenant acme --project prod \
  --cors-origin https://<stable-ngrok-domain>
```

`--cors-origin` is repeatable and accepts either a full origin or a hostname.
If the scheme is omitted, the CLI assumes `https://`.

To provide known secret values from an automation secret store, use dotted
descriptor keys:

```bash
kdcube init --tenant acme --project prod --non-interactive \
  --set-secret platform.services.openai.api_key "$OPENAI_API_KEY" \
  --set-secret platform.services.anthropic.api_key "$ANTHROPIC_API_KEY" \
  --set-secret platform.services.git.http_token "$GIT_HTTP_TOKEN"
```

These values are written to the staged runtime `config/secrets.yaml`; they are
not written to `.env` files.

The CLI also generates missing platform signing secrets during init/refresh and
persists them to `config/secrets.yaml`, including:

- `platform.services.federated_token.secret`
- `platform.services.session_token.secret`

Without `--descriptors-location`, omitting a source selector means `--latest`.
On the normal CLI-managed repository path, the CLI checks out the selected
source before staging its default `deployment/*.yaml` files. The runtime's
`repo/` and `config/` snapshots therefore come from the same revision. An
operator-supplied descriptor folder remains an independent configuration
source, and init does not detach a caller-owned explicit `--path` checkout in
this early staging step.

The explicit source forms are:

```bash
kdcube init --tenant acme --project prod --latest
kdcube init --tenant acme --project prod --upstream
kdcube init --tenant acme --project prod --release <release-ref>
kdcube init --tenant acme --project prod --upstream --build
```

`--latest`, `--upstream`, and `--release` are mutually exclusive — combining
any two raises an error.

#### Advanced placement: `--workdir` / `--workdir-base`

For runtimes that must live outside the default base
(`~/.kdcube/kdcube-runtime`), `init` and `refresh` accept two additional
forms:

```bash
# Explicit fully-qualified namespaced runtime path:
kdcube init --workdir /opt/kdcube/acme__prod

# Non-default base + tenant + project:
kdcube init --workdir-base /opt/kdcube --tenant acme --project prod
```

With `--workdir-base`, both `--tenant` and `--project` are required. With
`--workdir`, the trailing path segment must contain `__`; if
`--tenant`/`--project` are also passed they must match the trailing segment.
`--workdir` and `--workdir-base` are mutually exclusive.

### 2.3b Descriptor folder fast path

The CLI also supports a descriptor-folder driven install path. Primary form
uses the default base — just specify the tenant and project:

```bash
kdcube init --tenant <t> --project <p> \
  --descriptors-location /path/to/descriptors
```

In descriptor mode the CLI reads `assembly.yaml -> context.tenant/project`. If
those values are set, they must agree with the `--tenant`/`--project` you pass
(or with the trailing segment of `--workdir` when using the advanced form);
otherwise `init` refuses.

`--path` controls the local platform source tree only when you explicitly pass
it to `init`. Without `--upstream`, `--latest`, or `--release`, explicit
`--path` means: copy this dirty local checkout into the concrete runtime and
use that staged copy. The copy includes tracked files plus untracked files that
are not ignored by git, and excludes `.git` plus gitignored runtime/data files.

```bash
kdcube init --tenant <t> --project <p> \
  --descriptors-location /path/to/descriptors \
  --path /path/to/kdcube-ai-app \
  --cors-origin https://<stable-ngrok-domain> \
  --build
```

If `--upstream`, `--latest`, or `--release` is provided, that version selector
wins and `--path` is only the local repo/cache path for the selected source.

Expected folder contents:

- `assembly.yaml`
- `secrets.yaml`
- `gateway.yaml`
- optional `bundles.yaml`
- optional `bundles.secrets.yaml`

If the descriptor set is complete enough, the CLI skips interactive questions
and proceeds directly to a **release install**.

Use `--latest` to resolve the platform release from the platform repo instead
of using `assembly.yaml -> platform.ref`:

```bash
kdcube init --tenant <t> --project <p> \
  --descriptors-location /path/to/descriptors \
  --latest
```

Use `--upstream` to initialize from the latest upstream repo state
(`origin/main`) instead of a released ref:

```bash
kdcube init --tenant <t> --project <p> \
  --descriptors-location /path/to/descriptors \
  --upstream
```

Use `init --build` when you also want the runtime prepared with freshly built
local images before the stack is started:

```bash
kdcube init --tenant <t> --project <p> \
  --descriptors-location /path/to/descriptors \
  --upstream \
  --build
```

Use `--release` to pin a specific released platform ref explicitly:

```bash
kdcube init --tenant <t> --project <p> \
  --descriptors-location /path/to/descriptors \
  --release 2026.4.11.012
```

### 2.3e Authentication<a id="auth-flags"></a>

`kdcube init` selects a platform authentication method. For the shipped default
descriptor, the terminal wizard offers Google login, SimpleIDP development
login, and Amazon Cognito, with Google preselected. Its literal CLI value is
`bundle` because the application hosts login and Connection Hub issues the
platform session. A supplied descriptor remains authoritative unless
`--auth-type` overrides it. `delegated` is an explicit advanced value and is
also preserved when already configured by a descriptor.

Non-interactive installs pass the method and its fields as flags:

```bash
# Application-hosted (Google) login — the default identity
kdcube init --tenant <t> --project <p> \
  --non-interactive \
  --auth-type bundle \
  --client-id "<google-web-oauth-client-id>" \
  --bootstrap-admin-email admin@example.com

# Cognito (or delegated)
kdcube init --tenant <t> --project <p> \
  --non-interactive \
  --auth-type cognito \
  --cognito-region eu-west-1 \
  --cognito-user-pool-id <pool-id> \
  --cognito-app-client-id <app-client-id> \
  --cognito-service-client-id <service-client-id>
```

Per-mode fields:

- `bundle`: `--provider google` (only supported provider), `--client-id`,
  `--bootstrap-admin-email` (verified Google email granted `super-admin` on first login).
- `cognito` / `delegated`: `--cognito-region`, `--cognito-user-pool-id`,
  `--cognito-app-client-id`, `--cognito-service-client-id` (or the matching `COGNITO_*`
  env vars / descriptor values).

The same flags apply to `kdcube config apply` (see [§2.3f, Reconfigure authentication](#config-apply-auth)).

**Telegram companion (optional).** `--enable-telegram --external-https-url <url>` configures
the Telegram companion during init. The bot token is a secret with no flag; it is read from
the `KDCUBE_TELEGRAM_BOT_TOKEN` env var (required for non-interactive setup, prompted
interactively). The external URL's origin is added to `cors.allow_origins` so the Mini App's
cross-origin WebSocket is accepted.

```bash
KDCUBE_TELEGRAM_BOT_TOKEN="<bot-token>" \
kdcube init --tenant <t> --project <p> \
  --auth-type bundle --client-id "<id>" \
  --enable-telegram --external-https-url https://<stable-ngrok-domain>
```

### 2.4 Refresh (re-init) — `kdcube refresh`<a id="refresh"></a>

`kdcube refresh` is the command to use when you want to **rebuild platform
images / restart the stack on an already-initialized workdir** without
touching any staged descriptors. Primary form:

```bash
kdcube refresh --tenant <t> --project <p> --build
```

`kdcube refresh` reads `auth.proxy_login.enabled` from the staged
`assembly.yaml`. With its default value `false`, refresh neither builds nor
starts proxylogin and removes an older running proxylogin container. A legacy
delegated-auth descriptor sets it to `true`; refresh then activates the
`proxylogin` Compose profile and includes that image in the build.

Choose at most one source selector when the existing runtime should move to a
different platform source:

```bash
kdcube refresh --tenant <t> --project <p> --latest --build
kdcube refresh --tenant <t> --project <p> --upstream --build
kdcube refresh --tenant <t> --project <p> --release <ref> --build
```

Explicit `--path /path/to/kdcube-ai-app` without a selector means "restage this
local dirty source tree into `<workdir>/repo` before rebuilding". With a
selector, refresh checks out that selected ref and then uses the staged
`<workdir>/repo` copy so every compose build context points at the same source.

If a deployment is currently recorded as running (`~/.kdcube/cli-lock.json`),
`kdcube refresh --build` with no flags targets it automatically.

Before stopping the stack, refresh resolves its effective Compose files and
requires the first/base file to be inside the selected platform checkout.
Additional files may be inside that checkout or the exact runtime's `config/`
directory, including its subdirectories. The runtime config root is derived
from the resolved workdir, and must remain physically inside that workdir.
Every selected file must be a regular existing file at its resolved destination.
An override symlink into the checkout is treated as a checkout file.
Command `-f`/`--file` selection takes precedence over `COMPOSE_FILE`; process values
take precedence over the selected `--env-file`. Multiple files use
`COMPOSE_PATH_SEPARATOR` (the host path separator by default). Relative file
paths are relative to the Compose command's working directory, and symlinks
are checked at their resolved destinations. Default discovery checks the
base file and its automatically selected override.
Env-file statements end at LF, including CRLF file endings; bare CR and
Unicode separators inside a value cannot introduce a later selector.

An outside-checkout selection exits with `error[compose_source_mismatch]`,
naming the offending resolved file, before shutdown, unless it is an additional
runtime-config overlay meeting the rules below. Correct the selector to
use the selected checkout and runtime config, then retry. Missing files,
remote/stdin selections and selector syntax that cannot be resolved safely also fail closed. This
preflight checks file selection and source-neutral runtime-config overlays.

A runtime-config overlay can configure host-local service properties such as
`services.<service>.ports`. It is parsed with a duplicate-key-rejecting
`yaml.SafeLoader` and must be a mapping whose `services`, when present, maps
service names to mappings. It
must contain no top-level `include` and no service `build` (any form), `image`
or `extends` keys. Duplicate explicit mapping keys (including nested keys),
invalid YAML and unknown tags are refused before shutdown, with diagnostics
that contain no YAML values. Compose's exact `!reset` and `!override` tags are
inspected as their ordinary YAML values; nested mappings still reject duplicate
keys. Tagged source-selection keys are still forbidden, including
`build: !reset null` and `image: !override ...`.
A config-only or config-first selection is refused: the base always comes
from the selected checkout. Other runtimes' config files and symlink escapes
are refused. Checkout files retain their existing content semantics; their
build contexts/includes and actual installation of maintainer-selected
packages still require separate verification.
Foreign bind mounts and a top-level `name` are outside this four-key contract.

Refresh builds the images first, while the running stack keeps serving, then
stops the stack and starts it on the new images. So a runtime that serves
others is down only for the swap, not for the whole build, and a failed build
leaves the running containers untouched: fix the build and run the refresh
again. The build runs next to the running stack, so it needs the memory and
the free Docker disk for both. After a successful build refresh records a
deployment source receipt for the built images, reading the Compose config with
the `proxylogin` profile when that image was built. If only that receipt fails,
refresh still stops the stack and starts it on the images it just built, then
exits non-zero, naming the receipt failure; with `--no-restart` it stops the
stack and says it was not started.

#### Building a distribution from a local checkout

The platform imports packages that are released separately, such as
`app-foundation` and `connection-hub`. A maintainer who is editing one of those
packages needs the image built from that working tree, not from the package
index, and the image's requirements usually pin a version that only exists
locally. `--maintainer-local-python-package` selects the source for one
distribution, and is repeated per distribution:

```bash
export APP_ECOSYSTEM_REPO=/path/to/app-ecosystem

kdcube refresh --tenant <t> --project <p> --build \
  --path /path/to/kdcube-ai-app \
  --maintainer-local-python-package \
    "app-foundation=$APP_ECOSYSTEM_REPO/packages/app-foundation" \
  --maintainer-local-python-package \
    "connection-hub=$APP_ECOSYSTEM_REPO/products/connection-hub/packages/connection-hub"
```

It requires `--build`, since it only affects how the image is built. The
selected sources are installed after the ordinary requirements, with the extras
those requirements asked for, so the ordinary layer stays cached while a
maintainer edits a selected source.

Without it, pip resolves the pinned distribution against the public index,
finds an unrelated or placeholder version, and the build fails during
`pip install` with a message naming the version it could not satisfy. That error
points at the package index rather than at the missing flag, so recognise the
shape: a version floor that no published release meets is the normal state for a
maintainer, and this flag is how it is met.

Add a `service-foundation` override only when code running inside a platform
image imports it. A host-side process takes that package in its own virtual
environment instead.

Behaviour:

- refuses if the workdir is not initialized (no `install-meta.json`);
- accepts `--latest`, `--upstream`, or `--release <ref>` as platform-source
  selectors;
- rebuilds platform Docker images when `--build` is given, while the running
  stack keeps serving; a failed build leaves it untouched;
- then stops the stack if it is running (the swap starts here);
- removes superseded dangling images and bounds disposable BuildKit cache
  before and after a source build, and after the swap prunes the dangling
  KDCube images the old containers held until they stopped;
- restarts the stack (unless `--no-restart` is passed);
- once the images are built from `--path <source> --build` (even if the start
  then fails), records that source as `repo_root` in
  `config/install-meta.json` (its other keys kept), so `kdcube info` attests
  the running images against the tree they were built from; a failed build, or
  a refresh without `--path` or `--build`, leaves it as it was. Later commands
  that read `repo_root` (a refresh without `--path`, `kdcube info`) use that
  source, so keep it in place, for example a pinned deploy worktree;
- never modifies `assembly.yaml`, `secrets.yaml`, `bundles.yaml`,
  `bundles.secrets.yaml`, `gateway.yaml`, or `economics.yaml`.

#### Maintainer local Python package sources

Platform contributors can exercise coordinated, unpublished Python package
source inside freshly built runtime images. Repeat
`--maintainer-local-python-package DIST=SOURCE_DIR` for every extracted
distribution imported by those images:

```bash
export APP_ECOSYSTEM_REPO=/path/to/app-ecosystem
export APP_FOUNDATION_SOURCE="$APP_ECOSYSTEM_REPO/packages/app-foundation"
export CONNECTION_HUB_SOURCE="$APP_ECOSYSTEM_REPO/products/connection-hub/packages/connection-hub"

kdcube refresh \
  --workdir "$WORKDIR" \
  --path "$KDCUBE_REPO" \
  --build \
  --maintainer-local-python-package "app-foundation=$APP_FOUNDATION_SOURCE" \
  --maintainer-local-python-package "connection-hub=$CONNECTION_HUB_SOURCE"
```

The shell variables above carry source paths for this command; runtime
configuration remains descriptor-owned. The CLI copies each selected source
into a transient Docker build-context directory next to a manifest naming the
selected distributions. Every Python image then, in this layer order:

1. copies the manifest alone and plans two install passes with
   `deployment/docker/scripts/kdcube_local_python_packages_plan.py`: the
   ordinary requirements with the selected distributions' lines removed, and
   the selected sources with the extras those lines asked for;
2. installs the ordinary requirements. This layer is keyed by the requirement
   files and by which distributions are selected, never by their content, so it
   stays cached while a maintainer edits a selected source;
3. copies the selected sources and installs them with their declared
   dependencies, resolved against the installed set, then force-reinstalls the
   exact sources without dependencies.

A selected source therefore satisfies a version floor that no published
release meets yet (its line never reaches the ordinary pass), a local
replacement for a published package wins (the last pass is the exact source),
and an edit in a selected source re-runs one small pip layer. In the processor
image Chromium is installed before the venv is copied in, and in the executor
image right after the ordinary requirements, so neither a dependency bump nor
a selected-source edit repeats the browser download. Every pip layer shares a
BuildKit cache mount, so a layer that does re-run reinstalls from cached
wheels instead of the network.

Every image that runs Playwright installs `libatomic1` in its first OS package
layer. Since Playwright 1.65 the driver bundles Node.js 26, whose Linux binary
needs `libatomic.so.1`. The driver must start before `playwright install
--with-deps` can install anything, and `--with-deps` covers only the browser's
libraries, so a `python:3.12-slim` image without it fails with exit 127.
`deployment/docker/tests/test_playwright_driver_prerequisites.py` finds every
Dockerfile that runs Playwright and checks this.

##### Pinned App Ecosystem source family

A runtime that stages App Ecosystem source, such as one that serves Project
Board, uses two dedicated, clean source trees checked out at approved full
commits: KDCube supplies `kdcube-cli`, and App Ecosystem supplies the four
distributions the images use. Record both commits with the resulting image
identifiers, then stage the whole family in one build:

```bash
KDCUBE_COMMIT=$(git -C "$KDCUBE_REPO" rev-parse HEAD^{commit})
APP_ECOSYSTEM_COMMIT=$(git -C "$APP_ECOSYSTEM_REPO" rev-parse HEAD^{commit})
test -z "$(git -C "$KDCUBE_REPO" status --porcelain)"
test -z "$(git -C "$APP_ECOSYSTEM_REPO" status --porcelain)"

kdcube refresh \
  --tenant <tenant> \
  --project <project> \
  --path "$KDCUBE_REPO" \
  --build \
  --maintainer-local-python-package \
    "kdcube-cli=$KDCUBE_REPO/app/ai-app/src/kdcube-ai-app/kdcube_cli" \
  --maintainer-local-python-package \
    "app-foundation=$APP_ECOSYSTEM_REPO/packages/app-foundation" \
  --maintainer-local-python-package \
    "service-foundation=$APP_ECOSYSTEM_REPO/packages/service-foundation" \
  --maintainer-local-python-package \
    "connection-hub=$APP_ECOSYSTEM_REPO/products/connection-hub/packages/connection-hub" \
  --maintainer-local-python-package \
    "connection-hub-cli=$APP_ECOSYSTEM_REPO/products/connection-hub/packages/connection-hub-cli"
```

The service requirement files retain the `connection-hub` and
`app-foundation` compatibility floors. During this source build, the planner
replaces those lines with the selected directories, while `kdcube-cli`,
`service-foundation` and `connection-hub-cli` are also present in the same
local install set. The deployed source path therefore
uses the two recorded repository commits as its first-party package source.
An index release remains an independent distribution path for installations
that choose released packages.

`service-foundation` is a runtime dependency of `connection-hub`, so a build
that selects `connection-hub` from source selects `service-foundation` from the
same commit.

The images do not install `project-board`. The Project Board app carries its
own copy of the contracts it serves, no platform code imports the package, and
its client (`pb`) is installed on each host, not in the images. A build stages
no `project-board` selector.

The build-storage policy is host-independent. It applies to the Docker host's
disposable objects through commands supported by Docker Engine and Docker
Desktop. Modern builders retain at most 12 GB of disposable cache while
preserving at least 8 GB of free Docker filesystem space when cache can be
reclaimed. Older builders use their supported storage limit or expire cache
older than 24 hours. Every maintained local Compose stack also rotates each
container's Docker-managed stdout/stderr log at 20 MB with three files.

This maintenance never prunes volumes, named images, running containers, or
the KDCube runtime workdir. `kdcube clean` is still available for an explicit
full removal of unused KDCube image tags and build cache, but repeated source
refreshes should not require it as routine upkeep.

This replaces the older pattern of re-running `kdcube init` on an existing
workdir, which used to silently reseed descriptors under some flag
combinations.

Choose at most one source selector (`--latest`, `--upstream`, `--release` are
mutually exclusive — combining any two raises an error):

- `--upstream` for the latest upstream repo state
- `--latest` for the latest released platform ref (also the default when no
  `--descriptors-location` is provided and no selector is specified)
- `--release <ref>` for a specific released ref
- explicit `--path <repo>` without the selectors above for dirty local source
  staging
- otherwise `assembly.yaml -> platform.ref`

Build rule:

- `init --build` builds images after staging the runtime, but does not start containers
- `start --build` is a convenience rebuild before starting an already initialized runtime

Fast-path requirements:

- `assembly.yaml` exists
- `secrets.yaml` exists
- `gateway.yaml` exists
- `assembly.secrets.provider == "secrets-file"`
- `assembly.context.tenant` and `assembly.context.project` are set
- `assembly.paths.host_bundles_path` is set
- `assembly.platform.ref` is set unless `--latest`, `--upstream`, or `--release` is used
- if `proxy.ssl: true`, `assembly.domain` is set
- if `storage.workspace.type == git`, `storage.workspace.repo` is set
- if `storage.claude_code_session.type == git`, `storage.claude_code_session.repo` is set
- if `auth.type` is `cognito` or `delegated`, the required Cognito fields are set
- token transport names from `auth.*` are rendered into ingress/proc env and,
  for delegated auth, into the web-proxy env; defaults are used when descriptor
  fields are omitted
- if `frontend` is present and no `frontend.image` is set, the required
  `frontend.build.*` fields and `frontend.frontend_config` are set

If any of those are missing, the CLI falls back to the guided setup and prints
the missing reasons.

### 2.3b Apply bundle descriptors to an existing runtime

When a user intentionally edits seed `bundles.yaml` / `bundles.secrets.yaml`
and wants to reapply those bundle descriptors to an existing runtime, use the
bundle descriptor apply flow:

```bash
kdcube bundle config apply \
  --tenant <tenant> \
  --project <project> \
  --descriptors-location /path/to/descriptors \
  --dry-run

kdcube bundle config apply \
  --tenant <tenant> \
  --project <project> \
  --descriptors-location /path/to/descriptors \
  --reload
```

This is a user/operator descriptor-sync workflow, not a platform refresh and
not routine agent bootstrap. It stages only `bundles.yaml` and optional
`bundles.secrets.yaml` into the active runtime config directory. It does not
touch `assembly.yaml`, `gateway.yaml`, platform `secrets.yaml`, or
`economics.yaml`, and it does not rebuild images or restart Docker.

Host local bundle paths in seed descriptors are translated to runtime-visible
`/bundles/...` paths before staging. With `--reload`, changed declared bundle
IDs are reloaded and removed IDs are retired after staging. This is inventory
reconciliation: a removed ID does not run `on_app_deprovision(...)` and does
not receive purge permission. Each runtime operation targets only its changed
ID; unchanged bundles keep running.

### Check the serving delegated catalog<a id="catalog-check"></a>

Each app owns its contributed capabilities and operations under
`config.delegated_catalog` in `bundles.yaml`. Application reconciliation
assembles all current app declarations with Connection Hub's base catalog and
publishes one immutable catalog. Check descriptor authority against the catalog
that is actually serving authorization requests:

```bash
kdcube bundle catalog check --workdir <runtime-workdir>
```

The command requires the selected local runtime's `chat-proc` to be running.
It is read-only: it changes no descriptor, catalog, application, or delegated
Card. Exit status is `0` when descriptor authority and the active catalog match.
Exit status is `1` for any of these states:

- a missing, extra, type-mismatched, or value-mismatched catalog path;
- an active catalog that cannot be resolved;
- an invalid app declaration, including two apps claiming the same capability,
  direct resource, or namespace on a shared named-services resource.

Human output names each path and, for ownership errors, both app IDs. `--json`
returns the same complete `differences`, contributor IDs, content hashes, and
active catalog version. Fix the owning app descriptor and reload that app; do
not edit Connection Hub's catalog or use a second merge workflow. Loading,
reloading, or retiring catalog-contributing apps is what republishes the
assembled catalog. Existing Cards are never expanded automatically.

For the one-time move from app rows already embedded in Connection Hub's base
catalog, follow
[Move an existing declaration to its app](../../configuration/bundles-descriptor-README.md#move-an-existing-declaration-to-its-app).
That reviewed descriptor revision removes each complete former base owner while
adding the same IDs under the app; normal operation thereafter remains
app-owned and merge-free.

### 2.3c Export and import local runtime descriptors

For local descriptor-backed runtimes, use `kdcube config export` to snapshot
the reviewed descriptor source and `kdcube config import` to reapply it:

```bash
kdcube config export \
  --tenant <tenant> \
  --project <project> \
  --out-dir /tmp/kdcube-export \
  --include-platform-descriptors

kdcube config import \
  --tenant <tenant> \
  --project <project> \
  --descriptors-location /tmp/kdcube-export \
  --include-platform-descriptors \
  --dry-run

# Provider-backed target after reviewing the dry run.
kdcube config import \
  --tenant <tenant> \
  --project <project> \
  --descriptors-location /tmp/kdcube-export \
  --include-platform-descriptors \
  --yes
```

For a `secrets-file` target, run the final import without `--yes`; the private
pair is staged as file authority. `--yes` is reserved for provider-backed
governed upserts.

When a human already synchronized the private pair with `connection-hub
secrets host import`, add `--skip-secret-values` to the dry run and final
`kdcube config import`. KDCube then applies ordinary descriptors while
preserving the target's current provider values and backend identity.

With `--include-platform-descriptors`, export writes `assembly.yaml`,
`secrets.yaml`, `gateway.yaml`, `economics.yaml`, `bundles.yaml`, and
`bundles.secrets.yaml`, plus the `secrets/` folder; `--include-user-data` adds
the users' own secrets and props. For what `economics.yaml` owns, see
[economics-descriptor-README.md](../../economics/economics-descriptor-README.md).

**[config-export-README.md](config-export-README.md)** is the full reference:
what each flag adds, where each part is read from for every secrets provider
(the folder for `secrets-file`; one browser-approved `bootstrap` transaction for
`secrets-service`, `host-vault` and `aws-sm`), what is never exported and why
(acquired tokens, Connection Hub's records about them, runtime records), the
output layout, and how `kdcube config import` and the cloud secrets intake
consume it, with diagrams.

`kdcube config import` does not place `secrets/` or the props. On a
`secrets-file` target, copy `secrets/` into the target's secrets folder with its
modes before `kdcube start` (`cp -Rp "$OUT_DIR/secrets/." "$WORKDIR/config/secrets/"`),
owned by the user the runtime runs as.

### 2.3f Reconfigure authentication — `kdcube config apply`<a id="config-apply-auth"></a>

`kdcube config apply` changes the platform authentication of an already-initialized
runtime. It takes the same `--auth-type` and per-mode flags as `init` ([§2.3e](#auth-flags)) and
reconciles the descriptors to the target method: the previous method's platform login
provider, its referenced authenticator authority, admin bootstrap rule, and consent UI are removed, and
unrelated configuration (bundles, connectors, the Telegram companion) is preserved.

```bash
# Preview the descriptor changes without writing
kdcube config apply --tenant <t> --project <p> \
  --auth-type cognito \
  --cognito-region eu-west-1 --cognito-user-pool-id <pool-id> \
  --cognito-app-client-id <app-client-id> \
  --dry-run

# Apply and restart the stack
kdcube config apply --tenant <t> --project <p> \
  --auth-type cognito \
  --cognito-region eu-west-1 --cognito-user-pool-id <pool-id> \
  --cognito-app-client-id <app-client-id> \
  --restart
```

`--dry-run` prints a per-descriptor semantic diff and writes nothing. `-i` prompts for
fields not passed as flags. Without `--restart`, descriptors are updated and
`kdcube refresh` (or a later `--restart`) applies them to the running stack.

Each apply regenerates the selected `config/frontend.config.<mode>.json` in
place and retains the other generated mode files, removing `auth.token` from
inactive files in place. All other inactive JSON properties remain intact;
files already without a token are left unchanged. `simple` and `bundle` share
`frontend.config.hardcoded.json`; Cognito and delegated auth have their own files.
`PATH_TO_FRONTEND_CONFIG_JSON` selects the active bind source. Retaining the other
files preserves paths that an existing container or restored configuration may
still name. Returning to a method regenerates its file from the current
descriptors, including the current `frontend.config.auth.token` for simple auth;
no config-directory restore is needed:

```bash
kdcube config apply --tenant <t> --project <p> \
  --auth-type bundle --client-id <google-client-id> --restart
```

The dev UI's own copies under
`app/ai-app/ui/chat-web-app/public/private/` (`config.hardcoded.json`,
`config.cognito.demo.json`, `config.delegated.json`, gitignored) follow the same
rule: the selected one is regenerated, and the others lose only `auth.token`, in place.

Before it writes any frontend configuration file, the apply checks every retained
inactive file of both sets. If one is not a JSON object, the apply stops with that
file's path before any frontend configuration file changes: the selected files and
the inactive files are as they were, `PATH_TO_FRONTEND_CONFIG_JSON` still names the
previous file, and nothing restarts. The apply is not atomic beyond that.
`kdcube config apply` has already saved `assembly.yaml` with the new method, and the
earlier render steps may already have saved descriptors, other env values and the UI
build files. Fix or remove the named file, then run the same apply again to complete it.

Use the apply/restart path to update a running frontend's bind configuration;
retaining a file alone does not switch the running container. Compose applies
changed service configuration by [recreating the container](https://docs.docker.com/reference/cli/docker/compose/up/).
Sign in afresh after changing identity methods, clearing old site cookies if the
browser still carries the previous method's session.

This is distinct from `kdcube bundle config apply` (§2.3b, above), which syncs bundle
descriptors only and does not change authentication.

Exported descriptors are shaped for review and re-seeding, not as a byte-for-byte
copy of the container runtime files:

| Descriptor area | Exported shape |
| --- | --- |
| `bundles.yaml` | Git bundles keep `repo` / `ref` / `subdir`; local path bundles are normalized back to host paths when possible. |
| `bundles.secrets.yaml` | Exported as the live descriptor secret overlay. |
| `secrets/` (secrets-file) | The runtime secrets folder, byte for byte: app secrets; per-user secrets only with `--include-user-data`; never runtime records or Connection Hub acquired tokens. |
| `secrets` backend in `assembly.yaml` | A Host Vault source is exported as portable `secrets-file`/ephemeral bootstrap; machine-specific vault address, certificate name, identity path, and a declared `local_service` block are cleared. |
| `infra.postgres.host`, `infra.redis.host` | Exported as descriptor-facing `localhost` for local runtimes, even when containers use `host.docker.internal`. |
| `paths.host_bundles_path` | Preserved. This is the host source root for unmanaged local bundles. |
| Other `paths.host_*` runtime mounts | Exported as `null` so the next `init` derives them from that runtime's workdir. |
| `storage.kdcube`, `storage.bundles` local container URIs | Exported as `null` when they point at CLI-generated `/kdcube-storage` or `/bundle-storage` mounts. During `init` or `config import`, `null` means "derive the local runtime default for this environment." |
| Platform-managed built-in bundle paths under `/managed-bundles` | Exported without materialized paths; the runtime resolves built-in bundles from their ids. |
| Service `log_dir: /logs` | Omitted. `/logs` is a generated container mount, so the next `init` derives it again from the workdir logs folder. |

Import treats the reviewed descriptor directory as authoritative for ordinary
configuration. A file-backed target stages the private pair directly. A
provider-backed target preserves its current provider/backend and machine
identity, upserts every present value through Card-governed management, and
does not stage plaintext secret files. Omitted secret keys remain unchanged;
deletion is explicit. Runtime env/config files are regenerated from imported
platform descriptors. Restart the stack after importing platform descriptors
so running services pick up service-level config changes.

### 2.3d Export live effective bundle descriptors

For ECS / `aws-sm` deployments, the current effective live deployment-scoped
bundle state can be exported directly from AWS Secrets Manager:

```bash
OUT_DIR=/tmp/kdcube-export

kdcube config export \
  --tenant <tenant> \
  --project <project> \
  --aws-region <region> \
  --out-dir "$OUT_DIR"

ls -lh "$OUT_DIR"
```

Optional:

- `--aws-profile <profile>`
- `--aws-sm-prefix <prefix>`

This reconstructs:

- `bundles.yaml` (skipped, with a notice, when `<prefix>/bundles-meta` is absent)
- `bundles.secrets.yaml` (app secrets)
- `secrets.yaml` (per-person secrets under `users`; platform keys only with
  `--include-platform-descriptors`), owner-only

from the authoritative grouped AWS SM documents:

- `<prefix>/bundles-meta`
- `<prefix>/bundles/<bundle_id>/descriptor`
- `<prefix>/inventory`, the list of every secret key
- `<prefix>/bundles/<bundle_id>/secrets`, `<prefix>/users/<user>/secrets`,
  `<prefix>/users/<user>/bundles/<bundle_id>/secrets`

The same flags on `kdcube config import --descriptors-location <dir>` write
such a folder back (`--dry-run` first, then `--yes --no-runtime-writers`;
`--write-rule overwrite|write-new`). See section 5b of
[config-export-README.md](config-export-README.md).

This is the correct export path for current live ECS state. It does not read:

- Redis
- mounted `/config/bundles.yaml`
- GitHub secrets blobs

For local descriptor-backed runtimes, prefer `kdcube config export`. It reads
the active runtime descriptor files and normalizes runtime paths back to
reusable descriptor shape:

- local non-git bundle paths such as `/bundles/...` are translated back to host
  paths using `assembly.yaml` / `.env` bundle mount mappings
- git-backed bundle descriptors keep `repo` / `ref` / `subdir`; an incidental
  materialized `path` is removed from the export

Use the printed output path or a saved `OUT_DIR` variable when inspecting the
export. Do not recompute a timestamped `$(date ...)` expression in a later
command; it will point at a different directory.

Operational rule for `aws-sm` deployments:

1. export the current live bundle state before the next provision
2. reconcile that export into the private descriptor source-of-truth files
3. copy the approved file contents into the GitHub Environment secrets
4. run provision

If you skip that step, a later provision can replay stale `BUNDLES_YAML` or
`BUNDLES_SECRETS_YAML` and overwrite runtime bundle changes.

### 2.3d Manage staged bundle entries

`kdcube bundle` creates, updates, or deletes entries in the staged descriptor
files in the active runtime workdir without a full reinstall or manual YAML edit.
All non-delete flag groups can be combined in one invocation — the command does a
single atomic read-modify-write of `bundles.yaml` / `bundles.secrets.yaml`.

When `--local-path` or `--git-repo` is provided and `<bundle_id>` does not yet
exist in `bundles.yaml`, the command **creates** a new entry (upsert).
For all other operations (identity, config, secrets) the bundle must already exist.

#### Source mode

Switch where proc loads the bundle from.

**Local path** — proc reads from a host-mounted directory.
Pass a host path under `assembly.yaml -> paths.host_bundles_path`; the CLI
validates it and writes the matching container-visible path under `/bundles/`
into `bundles.yaml`:

```bash
kdcube bundle <bundle_id> \
  --local-path /Users/you/src/my.bundle \
  --workdir ~/.kdcube/kdcube-runtime/<tenant_id>__<project_id>
```

If you already know the runtime-visible path, passing `/bundles/my.bundle` is
also accepted and preserved as-is.

Setting `--local-path` clears any `repo`/`ref`/`subdir` fields.

**Git repo** — proc clones the repo into `/managed-bundles/` on first `kdcube bundle reload`:

```bash
kdcube bundle <bundle_id> \
  --git-repo git@github.com:org/my-bundle.git \
  --git-ref 2026.4.30 \
  --workdir ~/.kdcube/kdcube-runtime/<tenant_id>__<project_id>
```

`--git-ref` is required with `--git-repo`.

If the bundle root is a subdirectory of the repo:

```bash
kdcube bundle <bundle_id> \
  --git-repo git@github.com:org/monorepo.git \
  --git-ref main \
  --git-subdir src/my.bundle \
  --workdir ~/.kdcube/kdcube-runtime/<tenant_id>__<project_id>
```

`--git-subdir` requires `--git-repo`.

After proc resolves a git bundle it writes the concrete resolved path back into
the descriptor (e.g. `/managed-bundles/org__my-bundle__2026.4.30`).
This is expected — the source-of-truth for the next reload is the
`repo`/`ref`/`subdir` fields.

Setting `--git-repo` clears any `path` field.

#### Identity fields

```bash
kdcube bundle <bundle_id> \
  --name "My Bundle" \
  --module entrypoint \
  --singleton \
  --workdir ~/.kdcube/kdcube-runtime/<tenant_id>__<project_id>
```

| Flag | Default | Description |
|---|---|---|
| `--name NAME` | bundle_id | Human-readable display name |
| `--module MODULE` | `entrypoint` | Python module used as the bundle entry point |
| `--singleton` | `false` | Only one instance may run at a time |
| `--no-singleton` | — | Explicitly set `singleton: false` |

#### Config and secrets patch

**Set a config value by dotted key path:**

```bash
kdcube bundle <bundle_id> \
  --set-config key.path value \
  --workdir ~/.kdcube/kdcube-runtime/<tenant_id>__<project_id>
```

**Delete a config key:**

```bash
kdcube bundle <bundle_id> \
  --del-config key.path \
  --workdir ~/.kdcube/kdcube-runtime/<tenant_id>__<project_id>
```

**Set a secret:**

```bash
kdcube bundle <bundle_id> \
  --set-secret key.path value \
  --workdir ~/.kdcube/kdcube-runtime/<tenant_id>__<project_id>
```

**Delete a secret key:**

```bash
kdcube bundle <bundle_id> \
  --del-secret key.path \
  --workdir ~/.kdcube/kdcube-runtime/<tenant_id>__<project_id>
```

Multiple patch operations can be chained:

```bash
kdcube bundle <bundle_id> \
  --set-config model.name claude-opus-4-7 \
  --set-config features.debug false \
  --del-config features.legacy_mode \
  --workdir ~/.kdcube/kdcube-runtime/<tenant_id>__<project_id>
```

Value coercion rules:

| CLI value | Stored as |
|---|---|
| `true` / `false` | bool |
| `42`, `3.14` | int / float |
| `hello world` | string (no quotes needed) |
| `'{"a": 1}'` (shell-quoted JSON) | string (the JSON literal) |

`--del-config` and `--del-secret` raise an error if the key does not exist.

#### Managed bundle deletion

Decommission one bundle by ID through the managed lifecycle:

```bash
kdcube bundle delete <bundle_id> \
  --workdir ~/.kdcube/kdcube-runtime/<tenant_id>__<project_id>
```

This one command closes admission for the target in the local proc, stops its
scheduled and Data Bus intake, waits for its tracked chat tasks to finish, and
invokes its optional `on_app_deprovision(...)` hook. It removes the entry from
`bundles.yaml` and `bundles.secrets.yaml` only after that hook succeeds, then
retires that bundle's loaded code, widgets, sidecars, scheduled jobs, and Data
Bus handlers. Every other bundle keeps its current runtime state.

Keep the target declared until this command starts. Removing its YAML row and
then running descriptor reconciliation expresses a desired-inventory change;
it can retire runtime state, but it cannot invoke the installed app's cleanup
hook. After managed deletion succeeds, remove the same row from any reusable
seed descriptor so a later import does not install the app again.

Normal deletion passes `purge_data=False`, so the hook must retain app-owned
PostgreSQL records, Redis data, local/object storage, and other user or business
data. To authorize deletion of that durable data:

```bash
kdcube bundle delete <bundle_id> --purge-data \
  --workdir ~/.kdcube/kdcube-runtime/<tenant_id>__<project_id>
```

If cleanup fails, the descriptor remains and the command fails. An operator
can explicitly retire a broken app while acknowledging incomplete cleanup:

```bash
kdcube bundle delete <bundle_id> --force-retire \
  --workdir ~/.kdcube/kdcube-runtime/<tenant_id>__<project_id>
```

| Modifier | Operational meaning |
|---|---|
| no modifier | run the hook with `purge_data=False`; retain durable user and business data |
| `--purge-data` | run the hook with `purge_data=True`; a running `chat-proc` is required |
| `--force-retire` | after deprovision failure, continue retirement and report cleanup incomplete; this does not authorize a purge |
| both modifiers | request purge, but continue retirement after failure; failed cleanup and purge are still reported incomplete |

`--force-retire` is an explicit recovery decision, not a successful-cleanup
result. It never means that resources were removed or that data was purged.

See the [guarded deprovision contract](../../sdk/bundle/bundle-lifecycle-README.md#removal-deprovisioning-and-durable-data)
for hook arguments, ownership, and idempotency rules.

When `chat-proc` is stopped, managed deletion without `--purge-data` completes
descriptor retirement and reports that app deprovisioning did not run; the
bundle remains absent on the next start. `--purge-data` requires a running
proc and fails closed otherwise, even with `--force-retire`. For
lifecycle-complete decommissioning, start `chat-proc` and rerun while the
bundle is still declared.
Repeating an interrupted command reuses its recorded operation ID and safely
completes the remaining retirement step.

`kdcube bundle <bundle_id> --delete` remains a compatibility alias with the
same complete behavior. A default bundle must be replaced as
`default_bundle_id` before it can be deleted.

#### Status

Inspect one explicit staged bundle entry:

```bash
kdcube bundle status <bundle_id> \
  --workdir ~/.kdcube/kdcube-runtime/<tenant_id>__<project_id>
```

By default the command reports descriptor/source/path diagnostics and whether
`chat-proc` is running. The report is scoped to the requested bundle.

For local operator diagnostics, add `--live` to ask localhost `chat-proc` for
the source identity of that successfully prepared bundle and its published
static-widget manifest:

```bash
kdcube bundle status <bundle_id> \
  --live \
  --json \
  --workdir ~/.kdcube/kdcube-runtime/<tenant_id>__<project_id>
```

The live operation reads committed state and leaves application code and
process state unchanged. It compares the staged descriptor with the source
that this proc committed after successful preparation, then compares that
proc source with the source embedded in the widget publication. Each
comparison names both fields and values, for example `descriptor.commit`,
`chat-proc.source.commit`, and `widget.source.commit`.

The aggregate result is `MATCH`, `MISMATCH`, or `UNKNOWN`. A mismatch is
printed before the command exits nonzero; missing evidence is `UNKNOWN` and
means the comparison is incomplete. This path is an operator diagnostic over
the explicit bundle ID and local runtime evidence.

To attest several apps at once, give them as `--apps` (with `--live --json`):

```bash
kdcube bundle status --apps <id>,<id> --live --json --workdir <workdir>
```

It answers `{"apps": {<id>: <the same status>}}` from **one** request to
chat-proc's status endpoint, which takes explicit ids only and never lists
the others. The in-container probe is an anonymous caller of the gateway, so
one request per app can run into the anonymous burst limit (10 per 60 s by
default). When that happens, or the probe fails for another reason, `live`
reads `available: false` with the reason. `kdcube info --instance` uses this
form.

A chat-proc built from a platform before this form rejects the batch (422,
`bundle_id` required). The CLI then asks each app on its own, as before:

- **Paced:** at most 8 requests per burst window, after which it waits for the
  window to clear, so no request is refused.
- **Bounded:** the extra wait is at most 2 minutes, enough for about 23 apps.
  **On an older platform a receipt can therefore take up to 2 minutes longer.**
- **Never unchecked:** an app still not asked at the bound reads
  `not_probed`, with the reason.

Every answer names the form it came from as `live.probe` (`batched` or
`per_app`), and a per-app answer also gives `live.probe_windows`.

#### Apply changes

After patching, apply the change with:

```bash
kdcube bundle reload <bundle_id> --workdir ~/.kdcube/kdcube-runtime/<tenant_id>__<project_id>
```

`kdcube bundle` only patches the staged files under `workdir/config/`.
It does not push the change live on its own — `kdcube bundle reload` is still required.
The CLI prints the exact reload command after bundle source, config, or secret
mutations.

### 2.4 Bundles descriptor (optional)

You can provide a **bundles descriptor** (`bundles.yaml`) and an optional
**bundles secrets** file (`bundles.secrets.yaml`). This is the preferred way
to configure bundles and bundle secrets.

When provided, the CLI:
- mounts the runtime workspace `config/` directory at `/config`
- stages `bundles.secrets.yaml` alongside `bundles.yaml` for the proc runtime

Current proc behavior:

- `config/bundles.yaml` is the normal bundle descriptor authority
- proc can seed/reset from that descriptor directly

The descriptor may also register app-owned websites:

```yaml
- id: website@2026-07-12
  config:
    ui:
      main_view:
        site:
          enabled: true
          alias: workspace
          default: true
          hosts: []
          scene_application_id: workspace@2026-03-31-13-36
```

The CLI stages `bundles.yaml` as it does for every app setting, but does not
interpret site registration or generate proxy routes. OpenResty forwards stable
routes and proc resolves the active app registry:

```text
/sites/workspace -> the registered site
/                 -> matching host, then one default site
```

Many apps may register sites with unique aliases. No website setting is read
from `assembly.yaml`. The app's browser code obtains platform/auth metadata
from `/api/cp-frontend-config`.

Local bundle root contract:

- service env files stay bootstrap-minimal: `.env.ingress`, `.env.proc`, and `.env.metrics` contain only `GATEWAY_COMPONENT` and `PLATFORM_DESCRIPTORS_DIR`; runtime settings under `assembly.platform.services.*` are read from the mounted descriptor, not copied into service env files
- `assembly.paths.host_kdcube_storage_path` becomes `HOST_KDCUBE_STORAGE_PATH`; if it is `null` or omitted, init uses `<workdir>/data/kdcube-storage`
- `assembly.paths.host_bundle_storage_path` becomes `HOST_BUNDLE_STORAGE_PATH`; if it is `null` or omitted, init uses `<workdir>/data/bundle-storage`
- `assembly.paths.host_exec_workspace_path` becomes `HOST_EXEC_WORKSPACE_PATH`; if it is `null` or omitted, init uses `<workdir>/data/exec-workspace`
- `assembly.paths.host_react_debug_path` becomes `HOST_REACT_DEBUG_PATH`; if it is `null` or omitted, init uses `<workdir>/data/react-debug`; proc mounts it as `/react-debug` and keeps only the latest `REACT_DEBUG_KEEP_FILES` timeline render dumps
- `assembly.ai.react.debug_timeline: false` mutes rendered ReAct Agent prompt snapshots for normal runs; set it to `true` only while diagnosing prompt rendering
- `assembly.platform.services.proc.tools.web_search.web_favicon_enrich_enabled: false` disables favicon enrichment for web search/fetch results; favicon cache keys are domain-scoped, `web_favicon_enrich_timeout_s` caps lookup time, and `web_favicon_failure_cache_ttl_s` controls the short negative-cache TTL for failed domains
- if `assembly.storage.kdcube` is `null` or omitted, init uses the CLI-managed tenant/project local storage root and rewrites the staged runtime descriptor to `file:///kdcube-storage`
- if `assembly.storage.bundles` is `null` or omitted, init uses the CLI-managed tenant/project local bundle storage root and rewrites the staged runtime descriptor to `file:///bundle-storage`
- if `assembly.storage.kdcube` is a local host `file://...` URI, init uses that host path as `HOST_KDCUBE_STORAGE_PATH` and rewrites the staged runtime descriptor to `file:///kdcube-storage`
- if `assembly.storage.bundles` is a local host `file://...` URI, init uses that host path as `HOST_BUNDLE_STORAGE_PATH` and rewrites the staged runtime descriptor to `file:///bundle-storage`
- on `config apply`, an explicit local host `file://...` storage URI also selects the corresponding host mount, taking precedence over its `paths.host_*` value; the preview reports that mount change before the URI is rewritten to its container form
- canonical container storage URIs (`file:///kdcube-storage` and `file:///bundle-storage`) reuse the initialized runtime's configured host mounts
- if `assembly.storage.kdcube` or `assembly.storage.bundles` is an explicit `s3://...` URI, init preserves that URI in the staged runtime descriptor instead of rewriting it to a local mount
- compose mounts `HOST_KDCUBE_STORAGE_PATH` into proc/ingress/metrics as `/kdcube-storage`
- `assembly.paths.host_bundles_path` is installer-facing config for non-managed local path bundles and is written to `HOST_BUNDLES_PATH`
- compose mounts `HOST_BUNDLES_PATH` into proc as `BUNDLES_ROOT` (normally `/bundles`)
- non-managed local bundle entries in `bundles.yaml` use the container-visible path; `kdcube bundle --local-path <host-path>` performs this translation for host paths under `HOST_BUNDLES_PATH`, for example:
  - host folder: `/Users/you/dev/bundles/my.bundle`
  - descriptor path: `/bundles/my.bundle`

- `assembly.paths.host_managed_bundles_path` becomes `HOST_MANAGED_BUNDLES_PATH`
- compose mounts `HOST_MANAGED_BUNDLES_PATH` into proc as `MANAGED_BUNDLES_ROOT` (normally `/managed-bundles`)
- runtime code now reads these promoted values via `get_settings()` when it needs host/container path translation

Applying configuration to an initialized runtime preserves its configured
`paths.host_*` mounts, with an explicit local host storage URI selecting its
replacement as described above. `config apply --dry-run` renders in disposable files using
the original runtime's topology. Its output names a mount-root change explicitly,
including the current and proposed `HOST_*` value; JSON output carries
`mount_root_changes` and `path_warnings` alongside descriptor diffs.

Local app paths follow these rules during staging and apply:

- Container-visible paths under the declared unmanaged or managed mount
  (`/bundles/...` and `/managed-bundles/...` by default) stay unchanged.
- Paths under an unconfigured default mount stay unchanged with a named
  diagnostic when custom mount roots are selected.
- `/app/...` identifies code inside the platform image and stays unchanged;
  use a bundle mount for a supported local app source.
- An absolute host path or relative local path inside the configured
  `paths.host_bundles_path` is translated to its matching container mount path.
- A path outside that host root, including a relative or symlink escape, stays
  unchanged with a diagnostic naming the app and path. It never widens the host
  mount or rewrites another app. Move the app under the intended root or set the
  intended host root explicitly.
- Initial staging without a configured root may infer a shared directory from
  existing host app directories. It never infers the filesystem root. Applying
  an initialized runtime uses the configured root or its runtime-local default.

The seed descriptor stays separate from the staged runtime copy, as described in
[the bundles descriptor guide](../../configuration/bundles-descriptor-README.md).

Managed bundle materialization uses the dedicated managed root:

- non-managed local path bundles continue to use `HOST_BUNDLES_PATH` and `/bundles/...`
- git bundles are cloned under `HOST_MANAGED_BUNDLES_PATH` and resolved inside proc as `/managed-bundles/...`
- built-in example bundles are also materialized under the managed root

Symlink note:

- if you symlink a bundle into `HOST_BUNDLES_PATH`, proc sees the symlink through the `/bundles` mount
- this works only if Docker can also access the symlink target on the host
- safest local pattern: keep the real bundle folder inside `HOST_BUNDLES_PATH`, or symlink only to another host path that is already accessible through the same Docker file-sharing scope

The active bundle descriptor authority controls proc bundle-registry seeding.
It is separate from the broader descriptor mounts used by `read_plain(...)`.

In `aws-sm` deployments, `bundles.yaml` is the descriptor/export shape, but the
live authoritative deployment-scoped bundle state is stored in grouped AWS SM
documents and can be exported back with `kdcube config export`. In that mode,
mounted `/config/bundles.yaml` is only a deploy snapshot, not the live
authoritative store.

Templates:
- [`deployment/bundles.yaml`](../../../deployment/bundles.yaml)
- [`deployment/bundles.secrets.yaml`](../../../deployment/bundles.secrets.yaml)

### 2.5 Secrets descriptor (optional)
If you provide a `secrets.yaml`, the CLI stages it into the workdir and can use
it in two ways:

- to prefill runtime secrets and sensitive infra passwords during guided setup
- as the runtime secrets source when `assembly.yaml -> secrets.provider` is
  `secrets-file`

In `secrets-file` mode, the CLI mounts:

- `/config/secrets.yaml`
- `/config/bundles.secrets.yaml`

Runtime resolves those files from the staged workspace descriptor directory via
`PLATFORM_DESCRIPTORS_DIR=/config`.

See: [docs/configuration/secrets-descriptor-README.md](../../configuration/secrets-descriptor-README.md)

### 2.5a Exact secret management

`kdcube secrets metadata|get|set|delete` addresses one logical platform,
bundle, user, or user-bundle key through the running deployment. KDCube performs live Card admission
and routes the admitted operation through its configured `ISecretsManager`, so
the command is identical for file, Host Vault, and AWS Secrets Manager
deployments. Local workdirs and remote HTTPS KDCube endpoints are supported.

`get` writes a private output file and prints a receipt. `set` reads the value
from a hidden prompt or stdin. Delegated bearers are accepted through a
hidden prompt or the first stdin line. Arguments and KDCube environment
variables remain non-secret configuration surfaces. An exact Card target may
use `Once` or `Always`; namespace and whole-scope selectors require `Always`.
`kdcube secrets export` is the separate administrator-only, browser-approved
one-use path for reconstructing selected entries or the complete provider
inventory.

Existing private descriptor files must use the canonical `platform` and
`users` roots. Preview and apply migration without rendering values:

```bash
kdcube secrets namespace migrate \
  --tenant <tenant> --project <project> --dry-run
kdcube secrets namespace migrate \
  --tenant <tenant> --project <project> --yes
```

Inspect local storage configuration with:

```bash
kdcube secrets backend status \
  --tenant <tenant> --project <project> --json
```

The report labels its source as staged-descriptor evidence. Use `metadata` for
a live exact-key provider result. The full authority, input-framing, local and
remote targeting, consent-recovery, output, and export contract is in
[Manage KDCube Secrets](../secrets/secret-management-cli-README.md).

### 2.5b Host-vault lifecycle<a id="host-vault-lifecycle"></a>

The current CLI can copy an existing local file-backed inventory into an
enrolled host vault and switch the running consumers only after parity is
verified. The commands never print secret names or values.

The lifecycle applies to a local Compose runtime. It preserves the same
provider-neutral secret API used by trusted apps, admin settings, and delegated
management callers. ECS deployments continue to use `aws-sm` and task IAM.

#### Prerequisites

Before staging:

1. Provision and start the host-vault service.
2. Enroll this tenant/project deployment and place its three identity files in
   an absolute host directory outside the KDCube runtime workdir:
   `host-vault-client.crt`, `host-vault-client.key`, and
   `host-vault-ca.crt`.
3. Make `host-vault-client.key`, `config/secrets.yaml`, and
   `config/bundles.secrets.yaml` owner-only (`0600`) on POSIX systems.
4. Configure `secrets.provider: secrets-file`,
   `secrets.service.backend: host-vault`, the vault address, TLS server name,
   identity directory, and `py_code_exec_network_mode: auto` in
   `config/assembly.yaml`.
5. Keep the file-backed runtime running and use `host-vault prepare` to project
   only the broker settings and recreate `kdcube-secrets`.

The exact descriptor shape and the source-operated provisioning commands are
in [Host Vault for Provider Secrets](../secrets/host-vault-README.md).

#### The vault stays a startup dependency

Once `secrets.service.backend` is `host-vault`, every command that starts the
runtime (`kdcube start`, `kdcube refresh`, `kdcube init`) checks that the vault
answers before it runs Compose. Without that check an unreachable vault leaves
`kdcube-secrets` unhealthy and `chat-ingress`, `chat-proc`, `web-ui` and
`web-proxy` in `Created`, with no error. A host reboot produces exactly this
when the vault is a source-operated process.

The check runs only when the descriptor selects `host-vault`. With the default
`ephemeral` backend the start commands read nothing, probe nothing, and start
nothing.

Declare `secrets.service.host_vault.local_service` (`home`, `python`, `bind`)
when the vault runs on this host as the same user. The start command then
starts it when nothing listens on the vault port and reports the pid. Without
the declaration the CLI never starts a process: for a vault address on this
host the command fails before Compose and names the address it probed, and for
a vault on another machine it warns and continues. `kdcube stop` leaves the
vault running.

| Host | Starting the vault through `local_service` |
| --- | --- |
| macOS | Supported, `bind` defaults to `127.0.0.1`. Verified with Docker Desktop. |
| Linux | Supported, `bind` is required. Under Docker Engine use the bridge gateway address (commonly `172.17.0.1`) or `0.0.0.0` with the port restricted at the firewall. Under Docker Desktop use `127.0.0.1`. Covered by unit tests, not yet run on a Linux host. |
| Windows | Refused with a configuration error. The vault service does not run natively on Windows. The reachability check still applies to a vault that runs in WSL or on another machine. |

The decision table and the reasons are in
[The vault is a startup dependency](../secrets/host-vault-README.md#the-vault-is-a-startup-dependency-and-the-cli-ensures-it).

#### Prepare the shadow broker

```bash
kdcube secrets backend host-vault prepare \
  --tenant <tenant> --project <project> --dry-run

kdcube secrets backend host-vault prepare \
  --tenant <tenant> --project <project>
```

`prepare` validates the descriptor and enrolled identity, projects only the
Host Vault settings into the generated Compose environment, recreates only
`kdcube-secrets`, and waits for broker health. `chat-ingress` and `chat-proc`
remain file-backed and are not restarted. A failed preparation restores the
exact previous generated environment and broker. Use `--json` for a
secret-free machine result and `--wait-seconds` to bound readiness from 5
through 600 seconds.

#### Stage without changing the provider

```bash
kdcube secrets backend host-vault stage \
  --tenant <tenant> --project <project> --dry-run

kdcube secrets backend host-vault stage \
  --tenant <tenant> --project <project>
```

`stage` reads the owner-only descriptor inventory, skips recognized
placeholders, creates only absent vault records, and reads each destination
back through the broker to verify it. Existing values must match; a conflict
fails the operation instead of overwriting either side. `secrets-file` remains
the active provider and no source value is deleted.

Use `--json` for a secret-free machine result. `--workdir` selects an explicit
runtime and `--path` selects the matching platform source when defaults cannot
resolve them.

#### Activate transactionally

```bash
kdcube secrets backend host-vault activate \
  --tenant <tenant> --project <project> --dry-run

kdcube secrets backend host-vault activate \
  --tenant <tenant> --project <project> --yes
```

The dry run verifies source/destination parity and runtime readiness. The
confirmed operation quiesces affected consumers, changes the active provider
to `secrets-service`, recreates the broker and consumers, and verifies real
reads from `chat-ingress` and `chat-proc`. It records a recovery marker before
the switch and clears it only after successful verification. Ordinary
activation failures roll back to the retained file provider automatically.

Activation intentionally retains `secrets.yaml` and
`bundles.secrets.yaml` as rollback material. New writes after activation go to
the host vault through the selected `ISecretsManager`; they are not mirrored
back into those files. Owner-controlled descriptor reconstruction is a
separate explicit export operation.

#### Recover an interrupted activation

If the CLI or host is interrupted after the recovery marker is written,
`kdcube start` refuses to guess which source is authoritative. Recover first:

```bash
kdcube secrets backend host-vault recover \
  --tenant <tenant> --project <project> --yes
```

Recovery restores `secrets.provider: secrets-file`, resets the service backend
to `ephemeral`, recreates and verifies the file-backed consumers, then removes
the marker. Reconfigure shadow mode, restage, and activate again when the vault
path is ready. `--wait-seconds` on `activate` and `recover` controls each
readiness wait from 5 through 600 seconds.

The valid backend name is `host-vault`; `secret-vault` is not accepted. Do not
replace the activation sequence with a manual provider edit because that
omits parity checks, service ordering, live-read verification, and rollback.

#### Renew the host-vault certificates

The vault's server certificate and the deployment's client certificate expire
after 90 days. `kdcube start` and `kdcube refresh` warn 30 days ahead and name
the command once one has expired. Check, then renew both and restart the local
vault service:

```bash
kdcube secrets backend host-vault renew \
  --tenant <tenant> --project <project> --dry-run
kdcube secrets backend host-vault renew \
  --tenant <tenant> --project <project> --yes
```

Then restart the runtime (`kdcube stop`, `kdcube start`) so `kdcube-secrets`
mounts the new client certificate. The old client certificate keeps its own
expiry until the new one is installed, then stays accepted for 24 hours (the
command prints the time), so restart within that window. A failed renewal never
shortens it. What the command does and the manual
equivalent are in the
[host-vault README](../secrets/host-vault-README.md#renew-the-certificates).

### 2.6 Gateway config descriptor (optional)
If you provide a `gateway.yaml`, the CLI stages it into `workdir/config` and
uses it as the runtime descriptor authority for gateway policy.

In current descriptor mode:

- compose mounts the runtime workspace `config/` directory at `/config`
- `.env.ingress`, `.env.proc`, and `.env.metrics` point runtime to `/config`
  via `PLATFORM_DESCRIPTORS_DIR=/config`

If a platform later injects `GATEWAY_CONFIG_JSON`, that JSON still wins at
runtime because gateway loader precedence prefers it over `gateway.yaml`.

Template: [`deployment/gateway.yaml`](../../../deployment/gateway.yaml)

You can skip the prompt by setting:
```
KDCUBE_GATEWAY_DESCRIPTOR_PATH=/path/to/gateway.yaml
```

See: [docs/configuration/gateway-descriptor-README.md](../../configuration/gateway-descriptor-README.md)

### 2.7 `kdcube release validate`

```
kdcube release validate --file assembly.yaml
```

Validates assembly descriptor schema and prints errors with line numbers.

### 2.8 `kdcube release render-bundles`

```
kdcube release render-bundles --file bundles.yaml --out bundles.json
```

Stages `bundles.yaml` as the runtime bundle descriptor authority for proc.

---

## 3) CLI env overrides

You can also pre‑seed paths and flags via environment variables:

| Variable | Description |
| --- | --- |
| `KDCUBE_ASSEMBLY_DESCRIPTOR_PATH` | Path to `assembly.yaml` (copied into workdir config). |
| `KDCUBE_ASSEMBLY_USE_FRONTEND` | `1/0` to apply assembly frontend config. |
| `KDCUBE_ASSEMBLY_USE_PLATFORM` | `1/0` to apply assembly platform config. |
| `KDCUBE_BUNDLES_DESCRIPTOR_PATH` | Path to `bundles.yaml` (copied into workdir config). |
| `KDCUBE_BUNDLES_SECRETS_PATH` | Path to `bundles.secrets.yaml` (used to inject secrets). |
| `KDCUBE_USE_BUNDLES_DESCRIPTOR` | `1/0` to apply bundles descriptor. |
| `KDCUBE_USE_BUNDLES_SECRETS` | `1/0` to apply bundles secrets. |
| `KDCUBE_GATEWAY_DESCRIPTOR_PATH` | Path to `gateway.yaml` (copied into workdir config). |
| `KDCUBE_CLI_NONINTERACTIVE` | Internal installer flag. Prompt helpers use defaults instead of asking. The CLI sets this automatically for the descriptor fast path. |
| `KDCUBE_TELEGRAM_BOT_TOKEN` | Telegram companion bot token (secret; has no flag). Required for non-interactive `--enable-telegram`; prompted interactively. |
| `KDCUBE_TELEGRAM_EXTERNAL_HTTPS_URL` | Externally reachable HTTPS URL for the Telegram companion. Equivalent to `--external-https-url`. |
| `KDCUBE_ENABLE_TELEGRAM` | `1/0` to configure the Telegram companion non-interactively. Equivalent to `--enable-telegram`. |

---

## 4) Env merge semantics

The CLI **never overwrites existing values** by default.

Rules (default):
1) If a key exists in target `.env` and is non‑empty → **keep**.
2) If a key exists but is empty → fill from template if available.
3) If a key is missing → add from template.

**Secrets are never printed**, but the CLI reports missing values as:
```
MISSING (secret)
```

### 4.1 Update mode (explicit)

To overwrite existing values, use:

```
kdcube env init --mode dev-host --repo ... --update
```

`--update` will:
- overwrite non‑secret values
- **never** overwrite secrets unless `--update-secrets` is explicitly provided

---

## 5) Secret handling (default)

Keys treated as secrets by default (pattern‑based):
- `*_SECRET`, `*_TOKEN`, `*_KEY`, `*_PASSWORD`
- `AWS_*`, `OPENAI_*`, `ANTHROPIC_*`, `STRIPE_*`

Secrets are written to env files if provided by templates or overrides, but **never printed**.

---

## 6) Overrides

You can override any value:

```
kdcube env init --mode dev-host --repo ... \
  --set EXEC_WORKSPACE_ROOT=/path/to/exec \
  --set BUNDLES_ROOT=/bundles
```

Overrides apply **after** merge rules.

---

## 7) Sample bundles (local only)

If `bundles.yaml` is empty, the CLI can seed sample bundles:

```
kdcube bundles seed --preset samples
```

This is intended for **local development** only.

---

## 8) Future commands (next phase)

- `kdcube doctor` (validate env + filesystem + runtime dependencies)
- `kdcube release tag` (tag + VERSION validation)

## 9) Operational commands

Inspect global CLI state (defaults, running deployment, and runtime info from defaults):

```bash
kdcube info
```

`kdcube info` inspects every running Compose container and reports its actual
Docker image ID, configured image reference, and deployed source version.
Local builds and release pulls persist an image-ID-keyed receipt under
`<workdir>/.kdcube/deployment-images.v1.json`; historical image entries let
each existing container resolve to the source that built it. For clean git
source the version is the full commit. Dirty
source adds a digest of the tracked diff and untracked content. Release-mode
installs use the declared image namespace and platform release tag. External
service images are identified by image reference and image ID.

Per service, the report compares:

- the configured image reference's current image ID with the running
  container image ID;
- the latest recorded build image ID with the running image ID, when KDCube
  built or pulled that service;
- the selected platform source version with the source version recorded for
  the running image.

These are version and symbol comparisons, not timestamp comparisons.
A platform service whose running image predates the receipt feature is
`UNKNOWN` until it is rebuilt or pulled by the current CLI; matching a mutable
image tag alone is not presented as source proof.

With the host-vault secrets backend, `kdcube info` also shows both host-vault
certificates (section "Host Vault Certificates"; `host_vault_certificates` in
`--json`, `null` for other backends) with expiry, days left, state and the
renew command when one is due; see
[Renew the certificates](../secrets/host-vault-README.md#renew-the-certificates).

Show only the stored CLI defaults:

```bash
kdcube info --show-defaults
```

Show only the currently running deployment:

```bash
kdcube info --show-current-running-runtime
```

Inspect a specific initialized workdir:

```bash
kdcube info --workdir ~/.kdcube/kdcube-runtime/<tenant_id>__<project_id>
```

Disambiguate when multiple runtimes exist under the base workdir:

```bash
kdcube info --workdir ~/.kdcube/kdcube-runtime --tenant <tenant_id> --project <project_id>
```

Show runtime info for a tenant/project using the default runtime base (no `--workdir` needed):

```bash
kdcube info --tenant <tenant_id> --project <project_id>
```

Initialize a workdir without starting Docker (clones platform repo automatically):

```bash
kdcube init --tenant acme --project prod
kdcube init --tenant acme --project prod --latest
kdcube init --tenant acme --project prod --prompt-secrets
kdcube init --tenant acme --project prod --cors-origin https://<stable-ngrok-domain>
```

Initialize from a prepared descriptor folder:

```bash
kdcube init --tenant acme --project prod \
  --descriptors-location /path/to/descriptors \
  --cors-origin https://<stable-ngrok-domain> \
  --latest
```

Initialize and build images without starting Docker:

```bash
kdcube init --tenant acme --project prod \
  --descriptors-location /path/to/descriptors \
  --upstream \
  --build
```

Initialize and build from dirty local platform sources:

```bash
kdcube init --tenant acme --project prod \
  --descriptors-location /path/to/descriptors \
  --path /path/to/kdcube-ai-app \
  --cors-origin https://<stable-ngrok-domain> \
  --build
```

Use this for uncommitted platform changes. The CLI copies the local checkout
into the concrete runtime workdir and builds from that staged copy.

Refresh after editing platform source (rebuilds images, restarts):

```bash
kdcube refresh --tenant acme --project prod --build
```

Refresh to a selected platform ref while preserving staged descriptors:

```bash
kdcube refresh --tenant acme --project prod --release 2026.5.22.001 --build
```

If a deployment is currently recorded as running, `kdcube refresh --build`
with no flags targets it automatically.

Start the stack for an already-initialized workdir:

```bash
kdcube start --tenant acme --project prod
```

With `--build` (and in `kdcube build` and `kdcube refresh --build`), the CLI runs
Docker storage maintenance before and after the build:

- `docker image prune -f --filter label=com.docker.compose.project=<project>`
  for KDCube's two compose projects (`all_in_one_kdcube`,
  `custom-ui-managed-infra`). This removes only the dangling images KDCube's own
  builds left; Compose labels every image it builds with its project. A dangling
  image that another project left on the host is never touched.
- `docker image prune -f --filter label=tech.kdcube.built-by=kdcube-cli` for
  the code-execution image `py-code-exec`, which is built with plain
  `docker build` outside Compose and carries that label instead.
- Right after `py-code-exec` is rebuilt, the build removes the image that tag
  named before, by the ID it recorded before the build. It removes nothing
  else: an image that still has a tag, or that a container (running or stopped)
  uses, is kept. A `py-code-exec` copy left dangling by an older CLI carries no
  label; remove it once by ID (`docker images --filter dangling=true`).
- `docker builder prune -f` bounded to 8GB of cache (`--max-used-space`;
  `--keep-storage`/`until` on older Docker), with 8GB kept free
  (`--min-free-space`) where the engine honours it. The cap is what bounds
  the cache: Docker Desktop 28.4.0 ignores `--min-free-space`, and the cap
  counts the cache's own part (`docker system df`'s Build Cache), not the
  layers it shares with images. BuildKit's cache carries no labels, so this
  prune cannot be scoped. On a host shared with other Docker users it can
  remove their build cache too.

`kdcube start --build --no-docker-maintenance` skips both. `kdcube provision`
(section 12) always passes it.

On Linux, when the user running `kdcube` is neither root nor uid 1000,
`kdcube start` (and `refresh`) writes `KDCUBE_RUN_UID`, `KDCUBE_RUN_GID` and
`KDCUBE_RUN_HOME` into `config/.env`, so the containers run as that user and
can read the files the CLI created. See
[secrets-service-README.md](../secrets/secrets-service-README.md#linux-hosts-whose-user-is-not-uid-1000).

Patch staged bundle config or secrets without editing YAML by hand:

```bash
kdcube bundle <bundle_id> \
  --tenant acme --project prod \
  --set-config key.path value

kdcube bundle <bundle_id> \
  --tenant acme --project prod \
  --set-secret key.path value

kdcube bundle <bundle_id> \
  --tenant acme --project prod \
  --del-config key.path
```

Multiple `--set-config`, `--set-secret`, `--del-config`, `--del-secret` flags can be combined in one call.
After patching, reload the bundle to apply the change.

Reload a bundle after descriptor changes:

```bash
kdcube bundle reload <bundle_id> --tenant acme --project prod
```

Normal reload output is concise and hides the inner Docker Compose call. Use
`--verbose` when debugging reload internals, or `--json` for scriptable output:

```bash
kdcube bundle reload <bundle_id> --tenant acme --project prod --verbose
kdcube bundle reload <bundle_id> --tenant acme --project prod --json
```

The compatibility alias `kdcube reload <bundle_id>` calls the same operation.

### Bundle Reload Flow

Use bundle reload for filesystem-connected bundle code changes and
bundle-descriptor changes. Use `kdcube refresh --build` for platform source or
runtime topology changes.

```text
edit mounted bundle source or active bundle descriptors
        |
        v
kdcube bundle reload <bundle_id>
        |
        v
CLI resolves the active workdir and running chat-proc service
        |
        v
CLI execs into chat-proc and posts:
  POST http://127.0.0.1:8020/internal/bundles/reload-authority
  {"bundle_id": "<bundle_id>"}
        |
        v
proc reloads the bundle authority/registry from runtime descriptors
        |
        v
proc evicts that bundle from loader caches and matching sys.modules entries
        |
        v
proc invalidates static widget entrypoint loads for that bundle
        |
        v
proc publishes bundles.update with changed_bundle_ids=["<bundle_id>"]
        |
        v
other proc workers receive the config event and evict the same bundle
        |
        v
each proc marks that application generation pending and starts supervised
preparation
        |
        v
preparation fingerprints the mounted source and rebuilds widget output when
the UI source signature changed
        |
        v
the complete widget manifest is published and the application becomes ready
```

`kdcube bundle reload <bundle_id>` is the complete app-source and app-widget
reload command. `kdcube refresh --build` rebuilds KDCube platform images; it is
the command for platform-source changes. While the replacement widget is
building, requests receive a retryable `503 application_not_ready`. Requests
serve only the manifest published for the current application generation;
older manifests are reported as stale.

Bundle Admin uses the same reload authority path through the admin API:

```http
POST /admin/integrations/bundles/reload-authority
```

Target one bundle:

```json
{
  "tenant": "acme",
  "project": "prod",
  "bundle_id": "my.bundle@1-0"
}
```

Omit `bundle_id` only when the operator intentionally wants to reload all
bundles from authority.

Implementation entry points:

- CLI command: `src/kdcube-ai-app/kdcube_cli/src/kdcube_cli/cli.py`
- Bundle Admin UI: `src/kdcube-ai-app/kdcube_ai_app/apps/chat/proc/rest/integrations/AIBundleDashboard.tsx`
- proc reload endpoints: `src/kdcube-ai-app/kdcube_ai_app/apps/chat/proc/rest/integrations/integrations.py`
- worker config listener: `src/kdcube-ai-app/kdcube_ai_app/apps/chat/processor.py`
- loader cache eviction: `src/kdcube-ai-app/kdcube_ai_app/infra/plugin/bundle_loader.py`

Expected diagnostic signal:

- targeted reload responses include `changed_bundle_ids`
- proc logs should show the target bundle id in the reload/update path
- a listener message saying `no changed bundle ids; preserving local loader
  caches` means the targeted reload event was not applied to that process

Use `--quiet` to suppress the banner and routine success chatter. The banner is
also suppressed automatically when stdout is not a TTY and when a command uses
`--json`.

`kdcube info --json` emits defaults, the running deployment lock, runtime
mount details, and the same per-service deployment attestation when a workdir
is selected.

Apply seed bundle descriptors to an existing runtime:

```bash
kdcube bundle config apply \
  --tenant acme \
  --project prod \
  --descriptors-location /path/to/descriptors \
  --dry-run

kdcube bundle config apply \
  --tenant acme \
  --project prod \
  --descriptors-location /path/to/descriptors \
  --reload
```

This is for the user/operator case where the seed `bundles.yaml` /
`bundles.secrets.yaml` are the chosen descriptor source. It does not refresh the
platform runtime.

Export and import the reviewed local runtime descriptor set:

```bash
kdcube config export \
  --tenant acme \
  --project prod \
  --out-dir /tmp/kdcube-export \
  --include-platform-descriptors

kdcube config import \
  --tenant acme \
  --project prod \
  --descriptors-location /tmp/kdcube-export \
  --include-platform-descriptors \
  --dry-run

# Provider-backed target after reviewing the dry run.
kdcube config import \
  --tenant acme \
  --project prod \
  --descriptors-location /tmp/kdcube-export \
  --include-platform-descriptors \
  --yes
```

For a `secrets-file` target, omit `--yes` on the final import.

The split human path uses `connection-hub secrets host import` for the private
pair, then runs these `config import` commands with `--skip-secret-values`.
This keeps the Connection Hub OAuth bearer in native custody while applying
the rest of the normal descriptor directory.

With `--include-platform-descriptors`, `config export` includes
`assembly.yaml`, `secrets.yaml`, and `gateway.yaml` next to the bundle
descriptors. A provider-backed export uses one browser-confirmed whole
transaction; `secrets.yaml` includes all platform and user values and
`bundles.secrets.yaml` includes all deployment-bundle values. The exported
descriptor set is shaped for review and re-seeding:
local Postgres/Redis hosts are written as descriptor-facing `localhost`,
`paths.host_bundles_path` is preserved, generated runtime mount paths are
written as `null`, and generated service `log_dir: /logs` entries are omitted.
`config import` treats ordinary descriptors as authoritative. On a provider-
backed target it preserves the target's secret backend and applies private
descriptor values as governed upserts; omitted values remain unchanged.
Bundle paths are normalized and runtime env/config files are regenerated.
Restart the stack after importing platform descriptors so running services pick
up service-level config changes.

Export live bundle descriptors:

```bash
OUT_DIR=/tmp/export
kdcube config export --tenant acme --project prod --out-dir "$OUT_DIR"
ls -lh "$OUT_DIR"
```

For local descriptor-backed runtimes, exported local bundle paths are normalized
back to host paths. Git-backed entries keep repo/ref/subdir and do not keep the
materialized runtime path.

Stop the local workdir stack (no flags ⇒ stop whatever is currently recorded
as running):

```bash
kdcube stop
```

Or be explicit:

```bash
kdcube stop --tenant acme --project prod
kdcube stop --tenant acme --project prod --remove-volumes
```

Save operator defaults:

```bash
kdcube defaults \
  --default-workdir ~/.kdcube/kdcube-runtime \
  --default-tenant acme \
  --default-project prod
```

---

## 10) Operator defaults (`kdcube defaults`)

`kdcube defaults` persists values to `~/.kdcube/cli-defaults.json`:

| Field | Flag | Purpose |
|---|---|---|
| `default_workdir` | `--default-workdir` | Fallback workdir when `--workdir` is omitted from a subcommand |
| `default_tenant` | `--default-tenant` | Used by `kdcube info` for workdir resolution and display; used by descriptor export/import commands as fallback tenant |
| `default_project` | `--default-project` | Used by `kdcube info` for workdir resolution and display; used by descriptor export/import commands as fallback project |

`kdcube start`, `kdcube stop`, `kdcube bundle reload`,
`kdcube bundle config apply`, `kdcube config export`, and
`kdcube config import` resolve the target workdir with the following
precedence.

1. `--workdir` passed explicitly → use it.
2. `--workdir` omitted, `default_workdir` present in `cli-defaults.json` → use
   that.
3. Neither provided → error:
   ```
   No target workdir specified.
   Pass --workdir explicitly or configure a default:
     kdcube defaults --default-workdir <path>
   ```

`kdcube info` (no arguments) shows three things in sequence:

1. Stored CLI defaults (`default_workdir`, `default_tenant`, `default_project`).
2. Currently running deployment from the lock file.
3. Runtime info for the workdir resolved from defaults — if any of `default_workdir`,
   `default_tenant`, or `default_project` are set, the CLI resolves the namespaced
   workdir (using `~/.kdcube/kdcube-runtime` as base when `default_workdir` is not
   set) and prints full descriptor/mount info for that runtime, if it is initialized.

`--tenant` and `--project` flags on `kdcube info` also serve as workdir disambiguation:
when `--workdir` points to a base directory containing multiple runtimes, they identify
which one to show. When `--workdir` is omitted, they construct the target path from
the default runtime base.

---

## 11) Single-deployment guard (`cli-lock.json`)

The file `~/.kdcube/cli-lock.json` is a per-machine deployment lock, shared by
every runtime that is not an instance. An instance (section 12) takes its own
lock, `~/.kdcube/instances/<name>/cli-lock.json`, so instances never wait for
each other or for these runtimes.

It is written when a deployment starts and cleared when it stops.

Format:

```json
{
  "tenant": "...",
  "project": "...",
  "workdir": "...",
  "docker_dir": "...",
  "env_file": "...",
  "compose_project": "..."
}
```

### Compose project names

Every `docker compose` command the CLI runs passes `-p <project>`. The project
is read from the runtime's `config/.env`:

1. `KDCUBE_COMPOSE_PROJECT` in that env file. An instance records
   `kdcube-<name>` in its `config/.env` at provision, before its first start.
2. `compose_project` in `config/install-meta.json`.
3. `COMPOSE_PROJECT_NAME` in that env file, which Compose used before the CLI
   passed `-p`.
4. Otherwise the name Compose has always given the runtime, from its compose
   directory: `custom-ui-managed-infra` when `KDCUBE_COMPOSE_MODE` selects that
   mode, else `all_in_one_kdcube`.

The first `kdcube start` of an existing runtime records that name in
`install-meta.json` and changes nothing else; `config/.env` stays
byte-identical. Its containers keep their names, and no container is recreated
beyond what every start recreates. A later change of `KDCUBE_COMPOSE_MODE` no
longer renames the project silently.

**A line added to `config/.env` recreates every service that loads the whole
env file** (`postgres-db`, `redis` and `kdcube-secrets` in the all-in-one stack
load it as their environment). So the CLI never adds its own records to an
existing runtime's `config/.env`.

An instance also records `KDCUBE_INSTANCE` and `KDCUBE_IMAGE_TAG`. The images
the platform builds are named `<image>:${KDCUBE_IMAGE_TAG:-latest}`, so a runtime
that is not an instance keeps its `:latest` images.

### Guard at start (`kdcube start`)

Before starting, the CLI reads the lock and runs `docker compose ps` against it:

- No lock → proceed normally.
- Lock matches the target `tenant/project` → proceed (same deployment restart).
- Lock points to a **different** deployment and services are **live** → abort with
  a message showing which deployment is running and how to stop it first.
- Lock points to a different deployment but services are **not live** (stale) →
  lock is cleared automatically, start proceeds.

### Guard at stop (`kdcube stop`)

Before stopping, the CLI checks:

1. `docker compose ps` for the target workdir — if nothing is running →
   `"Deployment is not running"`.
2. If something is running and the lock matches the target `tenant/project` →
   stop and clear the lock.
3. If something is running but the lock points to a **different** deployment →
   abort with a message identifying the running deployment.

### `kdcube info` and stale locks

`kdcube info` verifies the recorded lock via
`docker compose ps`. If the recorded deployment is no longer running, the lock
is considered stale, reported as such, and cleared automatically.

### Runtime-window lock for a host watch<a id="window-lock"></a>

A host can run a watch that checks the local runtime and may restart it, for
example App Ecosystem's dev-main watch (`products/kdcube/tools/devmain_watch`).
While `~/.kdcube/devmain-watch/WINDOW` exists, that watch only observes.

`kdcube start`, `refresh`, `reload` and `bundle reload` hold that lock for as
long as they run:

- **Only where a watch is installed:** the CLI writes the lock only when
  `~/.kdcube/devmain-watch/` already exists, and never creates that folder.
- **The agreed one-line format:** `<project> <item or correlation id> <start ISO> <expected-end ISO>`,
  here `kdcube-cli <command>:<workdir name>:pid<pid> <start> <expected end>`. The
  expected end is 30 minutes for `start` and `refresh`, 20 for a reload, and
  120 for `refresh --build`.
- **Removed when the command ends,** whether it succeeded or failed, and only
  while the file still holds the line this process wrote. A process killed
  outright leaves its lock behind; the watch reports a lock 30 minutes past its
  expected end as stale.
- **Never someone else's lock:** when a lock already exists, the CLI leaves it
  alone. An installer whose window spans several commands, or a pause between
  them (a backup, a Docker restart), still writes the lock by hand at the
  window's announcement and removes it at its ALL CLEAR. The CLI's own lock
  covers single commands run outside such a window.

## 12) Instances (`kdcube provision`, `deprovision`, `instances list`, `info --instance`)

An **instance** is a copy of a prepared **seed environment**: a runtime workdir a
person set up with `kdcube init` / `kdcube config`. Provision copies the seed's
configuration and changes only what makes the instance separate and pinned: its
name, its host ports (from one base), the platform ref and app refs, and its
lease. Where seed environments live, and what a fold adds to them, is agreed by
the team that runs the experiments; the CLI takes a path.

Several instances run on one host, beside the runtimes that are not instances.
Each instance keeps these to itself:

- its compose project, `kdcube-<name>`, which holds its containers, networks
  and volumes, including its own Postgres, Redis and ClamAV;
- its lock (section 11);
- its host ports, from its port base;
- its data, under its own folder.

Its images are tagged by its platform source and shared with every instance on
the same source. A runtime that is not an instance keeps its compose project,
the host-wide lock, its `:latest` images and its ports (section 11).

### Provision

```bash
kdcube provision --instance kc-7f3a --from ~/seeds/minimal/t1__p1 \
  --refs kdcube=2026.08.19.120 --port-base 18000 \
  [--lease-until 2026-12-03T23:00:00Z] [--wait --timeout 900] [--json]
```

- `--from` is a seed workdir with the `secrets-file` provider in all-in-one mode
  (its own Postgres, Redis and ClamAV). A seed in `custom-ui-managed-infra` mode
  is refused. `--from-export <dir>` takes a directory that
  `kdcube config export --include-platform-descriptors` wrote instead, for a seed
  on another provider.
- `--refs` names the platform (`kdcube=<ref>`) and optionally git apps
  (`<app id>=<ref>`). An app given by a local `path` has no ref to pin and is
  refused when named. Without `--platform-path <clean tree>`, init uses
  `--release <ref>`.
- Host ports derive from `--port-base`: `ui` +0, `ui_ssl` +1, `ingress` +10,
  `proc` +20, `postgres` +32, `clamav` +33, `pgadmin` +50, `redis` +79,
  `metrics` +90. Two instances need bases at least 100 apart. Every derived
  port is checked before anything is created, so an instance never lands on a
  port another runtime holds.
- Only the host side of each mapping moves:
  - `ui` and `ui_ssl` go into the instance's `assembly.yaml` `ports`. They are
    host-only, because the proxy listens on 80 inside.
  - `ingress`, `proc` and `metrics` stay at 8010, 8020 and 8090 in
    `assembly.yaml`. Those are the services' listen ports inside their
    containers, where compose maps and the web proxy connects.
  - Their host ports go into `assembly.yaml` as `ports.ingress_host`,
    `ports.proc_host` and `ports.metrics_host`. The installer writes them into
    `config/.env` (`CHAT_APP_PORT`, `CHAT_PROCESSOR_PORT`, `METRICS_PORT`),
    which only Compose reads, so `config apply` and `refresh` keep them (see
    [assembly-descriptor-README](../../configuration/assembly-descriptor-README.md)).
  - `postgres`, `redis`, `clamav` and `pgadmin` go into `assembly.yaml`
    `ports`. They move only the host side. The containers keep 5432, 6379, 3310
    and 80, and the bind addresses stay as they are (`127.0.0.1` for Postgres,
    Redis and ClamAV).
- The images are tagged by the platform source: `git-<12 hex>` for a clean
  commit given with `--platform-path`, else the kind and a digest of the
  source identity (for example `release-<16 hex>` for `--release`). The
  instance's `assembly.yaml` names its code-execution image
  `py-code-exec:<tag>` (`platform.services.proc.exec.py_code_exec_image`).

What is copied is what the configuration export copies without
`--include-user-data`: the descriptors, the platform secrets and the app secrets.
**Never copied:** the seed's `data/` (an instance starts with empty data), its
per-user secrets, tokens Connection Hub acquired, and runtime-record folders such
as `card-credentials` (see
[config-export-README.md](config-export-README.md)).

The steps: export the seed, write the instance values into the export,
`kdcube init --workdir-base ~/.kdcube/instances/<name> --descriptors-location
<export>`, place the exported `secrets/` into `config/secrets/`, record the
instance's name, compose project and image tag in its `config/.env`, then
`kdcube start`. The start builds (`--build --no-docker-maintenance`, plus
`py-code-exec:<tag>`) only when the images for its tag are not on the host yet.
A second instance on the same source starts from the first one's images. Then,
with `--wait`, provision polls chat-proc `/health` and ingress `/health` until
both answer 200. The instance lives in `~/.kdcube/instances/<name>/`
(`--instances-base` to change it), with its record in `instance.json`.

Provision is idempotent: the same seed, refs and port base again change nothing
(the stack is started if it is not running). Different inputs for an existing
name are refused; deprovision first.

A provision that stopped part-way (init or start failed, or it was
interrupted) leaves the record in state `provisioning`. The same command
finishes it:

- it runs each step an earlier run did not complete: init, the host ports,
  placing the secrets, recording the instance in `config/.env`;
- then it runs `start`, with `--build --no-docker-maintenance` while any image
  of its tag is missing;
- the record says `running` only after that start succeeds.

The seed must be in all-in-one mode (`KDCUBE_COMPOSE_MODE` unset or
`all-in-one`). Any other value is refused. A `--from-export` directory carries
no compose mode, so it is not checked.

### Deprovision and list

```bash
kdcube deprovision kc-7f3a          # lists what it would remove; removes nothing
kdcube deprovision kc-7f3a --yes    # removes it
kdcube instances list [--json]
```

With `--yes`, deprovision runs these steps:

1. **Stop.** It runs `kdcube stop --workdir <workdir> --remove-volumes`, but
   only while the workdir's `config/.env` exists. This removes the stack's
   containers, its network and the Docker volumes its containers mount (in
   the all-in-one stack, pgadmin's anonymous volume). The plan names those
   volumes, and the report lists any that are still present afterwards; they
   are never removed by other means.
2. **Move aside.** It moves the folder to `.<name>.removing`, with the plan in
   `.<name>.removing.json`.
3. **Remove the folder.** Files the containers' users own (`data/postgres`,
   `data/redis`) cannot be removed by the host user. They are removed by one
   throwaway container: `docker run --rm --pull never --network none --user 0:0`,
   from one of the instance's own images (or an all-in-one base image already
   on the host), mounted on that folder only. When the instance's images are
   kept for another instance, that base image can be `pgvector/pgvector`, which
   declares a `VOLUME`. The container then creates an anonymous volume, and
   `--rm` removes it with the container; it is never one of the instance's or
   another runtime's volumes.
4. **Remove the images.** It removes the images under the instance's tag
   (`kdcube-*:<tag>`, `py-code-exec:<tag>`, `proxylogin:<tag>`), but only when
   no other instance names the same tag. While one does, the plan says so and
   the images stay. It skips any image a container still uses. The `:latest`
   images of runtimes that are not instances, and images under any other tag,
   are never touched. An instance recorded before images had tags keeps the
   earlier rule: the images its image receipt
   (`.kdcube/deployment-images.v1.json`) records and the images its build made.

It runs no host-wide cleanup: no `prune`, no `kdcube clean`. An absent instance
is success with nothing to do. A removal that stopped part-way leaves
`.<name>.removing`, and the same `deprovision <name> --yes` finishes it.
Provisioning that name again is refused until it does.

When a step of provision fails, the error names the failing command, its exit
code and the last 25 lines of its output, with every secret value of the staged
export replaced by `<redacted>`. The full output of `init` and `start`, redacted
the same way, is kept in `~/.kdcube/instances/<name>/logs/provision.log`
(mode 0600).

### The receipt (`kdcube.instance-receipt.v1`)

`kdcube info --instance <name> --json` prints the receipt; `provision --json`
includes it. One shape serves a local instance and a deployment read remotely
(`kdcube info --remote`, below): what only a local instance has sits in `local`.

| Field | Meaning |
| --- | --- |
| `schema` | `kdcube.instance-receipt.v1` |
| `kind` | `local`, or `remote` for `kdcube info --remote` |
| `name` | instance or deployment name |
| `endpoints` | `ui`, `ingress` URLs |
| `running.platform_source` | the platform source the running images were built from, as attestation names it (`git:<commit>`, `release:<namespace>@<ref>`, or a dirty-tree digest) |
| `running.attestation` | `MATCH`, `MISMATCH` or `UNKNOWN` over all services |
| `running.components[]` | per service: `service`, `image_id`, `source_version`, `attestation` |
| `running.apps[]` | per app: `id`, `attestation` (`MATCH`, `MISMATCH`, `UNKNOWN`, `NOT_LOADED` or `PROBE_UNAVAILABLE`) and its comparisons, from one `kdcube bundle status --apps <ids> --live --json` call (one chat-proc request for all apps, so a receipt stays within the gateway's anonymous burst limit). `NOT_LOADED` carries a `reason`: chat-proc answers for the process that served the call, and apps load lazily, per process, so an app that process has not loaded has no live source to compare yet. `PROBE_UNAVAILABLE` means the live probe itself failed (for example the gateway refused it). A failed batched probe is retried once after 10 s, for the apps it left unanswered only; a per-app round is not retried. It carries the failure as its `reason`. `NOT_PROBED` means an older chat-proc's paced per-app round reached its 2-minute bound before asking this app. Each app also names its `probe` (`batched`, or `per_app` on a chat-proc from a platform before batched status), and per-app answers give `probe_windows` |
| `requested.refs` | the refs provision was asked for, kept apart from what runs |
| `config_digest` | see below |
| `health` | `ready` and the status of each readiness check |
| `logs` | the log folder |
| `created_at`, `observed_at` | UTC timestamps |
| `local` | `workdir`, `port_base`, `ports`, `compose_project`, `lease_until`, `state` |

**`config_digest`** (`kdcube.config-digest.v1`) is `sha256:` over the effective
configuration, identical for one configuration on any host: canonical YAML
(sorted keys) of `assembly.yaml` without `ports`, `paths`, `domain` and `cors`,
then `bundles.yaml`, `gateway.yaml` and `economics.yaml`; every `ref` removed;
every URL host reduced to `<host>` and every absolute path to `<path>`; secrets
by key name only (the key paths of `secrets.yaml` and `bundles.secrets.yaml`, the
relative names in `secrets/`). It changes when the configuration changes, never
with a secret value, the host, the ports or the folder.

### A remote deployment's receipt (`kdcube info --remote`)

```bash
kdcube info --remote <name> --region <region> --cluster <ecs-cluster> \
  --descriptors <the deployment's descriptor folder> \
  --endpoint https://<host>/health [--aws-profile <read-only profile>] --json
```

It reads a deployment that is already running on AWS ECS, changes nothing, and
prints the same receipt with `kind: remote` and no `local` section:

- `running.components[]`: per ECS service, each running task's platform image as
  ECS reports it (`DescribeTasks`): `service`, `container`, `task`, `image`
  (repository and tag), `image_digest`, `source_version` (the tag) and
  `attestation`. That's `MATCH` when the tag equals the descriptor's
  `platform.ref`, and `MISMATCH` otherwise. `running.attestation` is `MATCH` only when
  every component matches and every service runs one deployment at its desired
  count; otherwise `running.unsettled_services` names the others.
- `running.apps[]`: per git app in the descriptor's `bundles.yaml`, the newest
  evidence line of each running chat-proc task, read from its awslogs stream:
  `[git.bundle] cache marker written` when the app was materialized,
  `cache marker reused` (newer platforms) or the `Git bundle skip current` /
  `[Bundles] Git prefetch skip current` lines (every platform since
  `2026.08.19.120`) when a current cache was served. A skip-current line gives
  only `id` and `ref` (its `path` is a host path and is not read), so its
  `commit` is `null`. Each task's row names how it was proven in `via`
  (`written`, `reused` or `skip_current`). Only `bundle`, `ref` and `commit` are taken from the
  line, each checked against its expected shape (`commit=unknown` is kept as a
  `null` commit). An app is `MATCH` only when **every** running chat-proc task
  has a marker on the descriptor's ref, and `MISMATCH` when any task names
  another ref. A task without a marker is no evidence, so the app is `UNKNOWN`
  with its `reason` (each unproven task with its start time), never "not loaded":
  - `partial_evidence`: some tasks have markers, others have none;
  - `no_marker_in_scanned_window`: the task started before the scanned window;
  - `no_marker_since_task_start`: the app may have been reused from the shared
    app cache by a platform that logs no reuse line.

  A scan cut by the event cap attests no app (`log_scan_truncated`): CloudWatch
  returns the oldest events first, so the newest marker may be the one left out.
- `requested.platform_ref` and `requested.refs` come from the descriptors;
  `config_digest` is computed over the descriptor folder exactly as above.
- `health`: each ECS service's running/desired count and each `--endpoint`'s
  HTTP status. `ready` requires every service settled and every endpoint `200`.
- `logs.chat_proc_log_group` and `logs.scan` (`from`, `task_started`,
  `events_read`, `max_events`, `truncated`), `observed_at`, `teardown: none`,
  `ownership` (`environment`, `descriptor_digest`), `policy`
  (`allow_unattested_apps`) and `remote` (`aws-ecs`, region, cluster).
- **Exit code:** 0 when ready and every component and app is `MATCH`. An
  `UNKNOWN` app fails unless `--allow-unattested-apps` is given; a `MISMATCH`
  always fails.

**The log scan is bounded:** it reads from the chat-proc task's start, at most
`--log-window-minutes` back (default 180) and at most `--log-max-events` events
(default 1000), filtered to the marker lines by CloudWatch itself.

**Long-lived tasks need a wider window.** An app's evidence is written when a
task starts or resolves the app, not continuously. So on a task that has run
longer than the window, every app reads `UNKNOWN`
(`no_marker_in_scanned_window`). On a demo deployment whose chat-proc task had
run about 23 hours, the default window gave `UNKNOWN` for all six apps (exit 1),
while `--log-window-minutes 1440` read from the task's start (28 events, not
truncated) and gave `MATCH` for all six, through `skip_current` lines with no
commit (exit 0). Set the window to reach back to the oldest chat-proc task
(`logs.scan.task_started` in the receipt says how far), and keep
`--log-max-events` so that a busy log reports `log_scan_truncated` instead of
reading without bound.

**Access:** the caller's AWS profile needs only `ecs:ListServices`,
`ecs:DescribeServices`, `ecs:ListTasks`, `ecs:DescribeTasks`,
`ecs:DescribeTaskDefinition`, and `logs:FilterLogEvents` on the chat-proc log
group. No exec into a container, and no secret is read. A refused AWS read exits
2 with `aws_read_failed` and the error's first line only.

**What an app's `MATCH` proves, and its limits:**
- A `written`, `reused` or `skip_current` line proves the task materialized the
  app, or served it from the shared cache, **for the ref it resolved**. It does
  not prove the module loaded in memory runs that ref: source resolution without
  a load (authority discovery, the delegated catalog) logs the same lines, so a
  failed load of a new ref can still read `MATCH`.
- The evidence is log text. An app that writes into the same chat-proc stream
  could print a matching line, so the receipt is an operator's check of a
  deployment you run, not proof against the apps it hosts.
- Not yet checked on a deployment: an app reloaded in place. A reload that
  fails to load the new ref is the case the first limit above describes.

### Exit codes

| Code | Meaning |
| --- | --- |
| 0 | done; for `info --instance` and `provision`, the instance is ready and every attestation that can be checked is `MATCH` (an app `NOT_LOADED` is reported, not a failure) |
| 1 | the receipt fails. For `info --instance` and `provision`: not ready, any `MISMATCH`, `UNKNOWN` for the platform, a component or a loaded app, `PROBE_UNAVAILABLE` after its retry, or `NOT_PROBED` (an unchecked app is not attested). For `info --remote`: not ready, any `MISMATCH`, or any `UNKNOWN` app unless `--allow-unattested-apps` is given |
| 2 | refused or not done (invalid name, taken port, another runtime, changed inputs, an unfinished deprovision, `deprovision` without `--yes`, a failed step); the message says why. A refusal creates and removes nothing. A failed step names its command and output, and what it already changed stays recorded so that the same command can be run again |
