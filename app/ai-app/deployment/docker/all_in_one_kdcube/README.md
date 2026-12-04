---
id: ks:deployment/docker/all_in_one_kdcube/README.md
title: "All-In-One KDCube For Local Development"
summary: "Run the local Compose stack and select its generated frontend configuration."
tags: [deployment, docker, local, frontend]
keywords: [Docker Compose, authentication modes, frontend configuration, bind mount]
see_also:
  - ks:docs/service/cicd/cli-README.md
  - ks:deployment/devenv/README.md
---
# All-in-one KDCube (local dev)

This compose stack runs a full local KDCube environment with **managed local infra + UI + proxy** so you can develop and evaluate bundles quickly.

**Runs**
- Postgres + pgvector (`postgres-db`)
- Postgres schema bootstrap (`postgres-setup`)
- Redis (`redis`)
- ClamAV (`clamav`)
- Chat ingress (`chat-ingress`)
- Chat processor (`chat-proc`)
- Metrics service (`metrics`)
- Web UI (`web-ui`)
- OpenResty reverse proxy (`web-proxy`)
- Optional `proxylogin` (the `proxylogin` profile, inactive by default)

## Quick start

1. Copy sample envs and edit as needed (recommended layout: `config/`):

```bash
mkdir -p ./config
cp sample_env/.env ./config/.env
cp sample_env/.env.postgres.setup ./config/.env.postgres.setup
cp sample_env/.env.ingress ./config/.env.ingress
cp sample_env/.env.proc ./config/.env.proc
cp sample_env/.env.metrics ./config/.env.metrics
# Nginx configs (mounted into containers at runtime)
cp nginx/conf/nginx_ui.conf ./config/nginx_ui.conf
cp nginx/conf/nginx_proxy.conf ./config/nginx_proxy.conf
# Required only for delegated auth:
# cp sample_env/.env.proxylogin ./config/.env.proxylogin
```

2. Ensure bundle/exec paths are set (used by `chat-proc`):

- `HOST_BUNDLES_PATH` = host folder for local path bundles
- `BUNDLES_ROOT` = local path bundle root inside container (usually `/bundles`)
- `HOST_MANAGED_BUNDLES_PATH` = host folder for managed bundles (git-resolved + examples)
- `MANAGED_BUNDLES_ROOT` = managed bundle root inside container (usually `/managed-bundles`)
- `HOST_BUNDLE_STORAGE_PATH` = host folder for shared bundle local storage
- `BUNDLE_STORAGE_ROOT` = shared bundle local storage root inside container (e.g. `/bundle-storage`)
- `HOST_EXEC_WORKSPACE_PATH` = host exec workspace
- `HOST_REACT_DEBUG_PATH` = host folder mounted to `/react-debug` for ReAct timeline render dumps

3. Pick the OpenResty config you want (set in `.env`):

- `nginx/conf/nginx_proxy.conf` (no TLS, no proxylogin)
- `nginx/conf/nginx_proxy_ssl.conf` (TLS, no proxylogin)
- `nginx/conf/nginx_proxy_ssl_delegated_auth.conf` (TLS + proxylogin)

You can swap the proxy config by copying the desired file into
`./config/nginx_proxy.conf` (no rebuild required).

4. Frontend config examples live in:

- `frontend/config.hardcoded.json` (simple and bundle)
- `frontend/config.cognito.json`
- `frontend/config.delegated.json`

The CLI renders these templates into `<workdir>/config/frontend.config.<mode>.json`
and sets `PATH_TO_FRONTEND_CONFIG_JSON` in `.env` to the active generated file.
That file is mounted at `/usr/share/nginx/html/config.json`. Other mode files are
retained for existing bind sources and subsequent auth switches. See
[reconfiguring authentication](../../../docs/service/cicd/cli-README.md#config-apply-auth).

## UI config source of truth

The web UI always loads its runtime config from `/config.json` inside the
`web-ui` container. Docker compose mounts the host file defined by
`PATH_TO_FRONTEND_CONFIG_JSON` to:

`/usr/share/nginx/html/config.json`

If the UI is calling the wrong tenant/project, verify:
- `PATH_TO_FRONTEND_CONFIG_JSON` in your `.env`
- `curl http://localhost:<ui_port>/config.json`

5. Start the stack:

```bash
docker compose --env-file ./config/.env up -d --build
```

Direct Compose use for legacy delegated auth activates the optional profile:

```bash
docker compose --env-file ./config/.env --profile proxylogin up -d --build
```

The `kdcube` CLI reads `auth.proxy_login.enabled` and selects the profile for
you.

Open the UI:
- `http://localhost:${KDCUBE_PROXY_HTTP_PORT:-KDCUBE_UI_PORT}/platform/chat`
  (via proxy; if `KDCUBE_PROXY_HTTP_PORT` is unset, it falls back to `KDCUBE_UI_PORT`)

6. Stop the stack:

```bash
kdcube-cli --path /path/to/kdcube-ai-app --workdir /path/to/kdcube-runtime --stop
```

This runs `docker compose down --remove-orphans` against the selected workdir.
Host data under `<workdir>/data` is preserved by default.

To also pass `-v` to `docker compose down`:

```bash
kdcube-cli --path /path/to/kdcube-ai-app --workdir /path/to/kdcube-runtime --stop --remove-volumes
```

## Prepare data + logs directories

```shell
mkdir -p ./data/{postgres,redis,clamav-db,neo4j/{data,logs,plugins,import},bundle-storage} \
  ./logs/{chat-ingress,chat-proc}
```

```shell
chmod -R 0777 data
chmod -R 0777 logs
```

### Linux permissions (multi‑user hosts)

Both `chat-ingress` and `chat-proc` write logs to `/logs` inside the container.
That path is a **bind mount** to `./logs` on the host. On Linux, the container
user (UID 1000) must have write access to that host folder.

**Recommended options:**

1. **Per‑user workdir (best):** keep `./logs` under your own home directory.
2. **Shared group:** set SGID + group write on the logs dir.
3. **Simple:** `chmod -R 0777 ./logs` (good enough for dev).

If you use the CLI installer, it pre‑creates `./logs/chat-ingress` and
`./logs/chat-proc` and makes them writable.

## Ports (defaults)

- Ingress API: `8010`
- Processor API: `8020`
- Metrics: `8090` (bound to localhost)
- Web UI: `${KDCUBE_UI_PORT}` (default `5173` in sample env)
- OpenResty: `80` / `443`

## Bundles

`chat-proc` **mounts bundles from the host**:

- `HOST_BUNDLES_PATH` (host) → `BUNDLES_ROOT` (container) for local path bundles
- `HOST_MANAGED_BUNDLES_PATH` (host) → `MANAGED_BUNDLES_ROOT` (container) for managed bundles

**Prepared bundle storage (for bundle-owned readonly data and indexes):**

- `HOST_BUNDLE_STORAGE_PATH` (host) → `BUNDLE_STORAGE_ROOT` (container)

This is how bundle code becomes available to the processor in this setup.

**Workspace descriptors (recommended):**

- Set `KDCUBE_CONFIG_DIR` in `.env` to the runtime workspace config directory
- Compose mounts that directory into the container at `/config`
- proc reads and updates `bundles.yaml` there as its local bundle descriptor authority

### Rebuild Code Execution Image
```bash
docker build -t py-code-exec:latest -f Dockerfile_Exec ../../..
```

## Notes

- `postgres-setup` runs once after Postgres is healthy and creates schemas.
- `pgadmin` requires `PGADMIN_DEFAULT_EMAIL` and `PGADMIN_DEFAULT_PASSWORD`
  in `.env.postgres.setup` (sample env provides defaults).
- Data persists under `./data/*`.
- Proxylogin is disabled by default. `auth.type: delegated` uses
  `auth.proxy_login.enabled: true`; other auth types use `false`.
- `docker-entrypoint.sh` is used by **chat‑proc only** (it configures Docker socket
  access and ensures the exec workspace is writable). Ingress does **not** use it.


```bash
alias dc-infra='docker compose -f docker-compose.yaml'
```

```shell
docker compose stop postgres-setup && docker compose rm postgres-setup -f && docker compose build postgres-setup --no-cache && docker compose up postgres-setup -d
```

```shell
docker compose --profile proxylogin stop proxylogin && docker compose --profile proxylogin rm proxylogin -f && docker compose --profile proxylogin build proxylogin --no-cache && docker compose --profile proxylogin up proxylogin -d
```

```shell
docker compose stop redis && docker compose rm redis -f && docker compose up redis -d --build
```

```shell
docker compose --profile proxylogin stop proxylogin && docker compose --profile proxylogin rm proxylogin -f && docker compose --profile proxylogin build proxylogin --no-cache && docker compose --profile proxylogin up proxylogin -d
```

```bash
# Rebuild ingress (no deps)
 dc-infra build chat-ingress && dc-infra up -d --no-deps chat-ingress

# Rebuild processor (no deps)
 dc-infra build chat-proc && dc-infra up -d --no-deps chat-proc

# Rebuild UI (no deps)
 dc-infra build web-ui && dc-infra up -d --no-deps web-ui

# Rebuild proxylogin (no deps)
 dc-infra --profile proxylogin build proxylogin --no-cache && dc-infra --profile proxylogin up -d --no-deps proxylogin

# Rebuild proxy (no deps)
 dc-infra build web-proxy && dc-infra up -d --no-deps web-proxy

# Logs
 dc-infra logs -f chat-proc
```
