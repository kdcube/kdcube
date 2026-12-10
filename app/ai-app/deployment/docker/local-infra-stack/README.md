---
id: ks:deployment/docker/local-infra-stack/README.md
title: "Local Infra Stack (Docker Compose)"
summary: "Run Postgres, Redis, ClamAV, and the optional proxylogin profile locally for KDCube development."
tags: ["deployment", "docker", "infra", "postgres", "redis", "clamav", "proxylogin"]
keywords: ["local infra", "docker compose", "postgres-setup", "schema bootstrap", "redis password", "clamav", "proxylogin"]
see_also:
  - ks:docs/ops/deployment-options-index-README.md
  - ks:docs/service/environment/service-dev-env-README.md
---
# Local Infra Stack (Docker Compose)

This compose stack runs **infra services only** (Postgres, Redis, and ClamAV).
Proxylogin is available through an explicit profile for legacy delegated auth.
Use it when you run KDCube services locally (IDE/venv) or in a separate stack.

---

## Quick start

1. Copy sample envs:

```shell
cp sample_env/.env ./.env
cp sample_env/.env.postgres.setup ./.env.postgres.setup
# Required only for delegated auth:
# cp sample_env/.env.proxylogin ./.env.proxylogin
```

2. Edit `.env` (required):

- `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DATABASE`
- `REDIS_PASSWORD`

Optional (compose‑only):
- `POSTGRES_MAX_CONNECTIONS` (override Postgres `max_connections`; default `200`)
- `POSTGRES_HOST_PORT` (the host port Postgres is published on; default `5432`)
- `POSTGRES_SHARED_PRELOAD_LIBRARIES` (Postgres `shared_preload_libraries`;
  default `pg_stat_statements`, so statement statistics are available; set it
  to an empty value to load nothing)
- `POSTGRES_STAT_STATEMENTS_TRACK` (`pg_stat_statements.track`; default `top`)

A preload change takes effect only when Postgres restarts. After the first
start with `pg_stat_statements` preloaded, create the extension once in the
platform database to read it:

```shell
docker exec kdcube-local-postgres sh -c \
  'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "CREATE EXTENSION IF NOT EXISTS pg_stat_statements"'
```

3. Edit `.env.postgres.setup` (one‑shot schema bootstrap):

- `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DATABASE`
- `TENANT_ID`, `PROJECT_ID`
- `POSTGRES_PORT`, `POSTGRES_SSL` if you need non‑default connection settings

4. Prepare data folders:

```shell
mkdir -p ./data/{postgres,redis,clamav-db}
chmod -R 0777 ./data
```

5. Start infra:

```shell
docker compose up -d
```

Postgres, Redis, and ClamAV use `restart: unless-stopped`. Services that were
running return after Docker Desktop or the host restarts; an explicit stop
keeps that service stopped.

For delegated auth:

```shell
docker compose --profile proxylogin up -d
```

Or with rebuild
```shell
docker compose up --build --force-recreate -d
```

---

## Postgres setup job (one‑shot)

The `postgres-setup` service bootstraps schemas and tenant/project rows.  
It uses `.env.postgres.setup` for connection + target tenant/project.

Run explicitly when needed:

```shell
docker compose run --rm postgres-setup
```

---

## Common maintenance

```shell
# Rebuild postgres-setup
docker compose stop postgres-setup && docker compose rm -f postgres-setup
docker compose build postgres-setup --no-cache && docker compose up -d postgres-setup

# Rebuild proxylogin
docker compose --profile proxylogin stop proxylogin && docker compose --profile proxylogin rm -f proxylogin
docker compose --profile proxylogin build proxylogin --no-cache && docker compose --profile proxylogin up -d proxylogin

# Restart redis
docker compose stop redis && docker compose rm -f redis
docker compose up -d --build redis
```
