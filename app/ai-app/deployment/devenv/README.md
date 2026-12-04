---
id: ks:deployment/devenv/README.md
title: "DevEnv (Run Services Locally)"
summary: "Run ingress/proc/metrics/frontend on the host while infra runs in a separate stack."
tags: ["deployment", "devenv", "local", "development", "env"]
keywords: ["local dev", "host services", "sample env", "frontend configs", "infra stack", "proxylogin"]
see_also:
  - ks:docs/ops/deployment-options-index-README.md
  - ks:deployment/docker/local-infra-stack/README.md
---
# DevEnv (run services locally)

This setup is for **platform developers** who run services directly on the host (venv / IDE), while infra (Postgres/Redis/ClamAV/proxylogin) runs elsewhere — e.g. via `deployment/docker/local-infra-stack`.

## What this is
- **You run:** ingress, proc, metrics, frontend locally
- **Infra runs:** Postgres, Redis, ClamAV, proxylogin in a separate stack

## Sample envs
Use the files under `sample_env/`:

- `.env.ingress` → ingress service
- `.env.proc` → processor service
- `.env.metrics` → metrics service
- `.env.postgres.setup` → one‑shot schema bootstrap (managed DB)
- `.env.frontend` → UI dev server (Vite)

You can **symlink** them into the app folders or point your IDE run configs directly to these files.

### Bundles descriptor
If you want the proc to load bundles from a descriptor file, point
`BUNDLES_YAML_DESCRIPTOR_PATH` at the descriptor path (recommended name:
`bundles.yaml`).

Use a real path when running services on the host.

## Frontend config examples
Templates live in `deployment/docker/all_in_one_kdcube/frontend/`:

- `config.hardcoded.json` (simple and bundle)
- `config.cognito.json`
- `config.delegated.json`

The CLI generates mode files under `<workdir>/config/frontend.config.<mode>.json`.
`PATH_TO_FRONTEND_CONFIG_JSON` in the runtime `.env` selects the active file;
other generated mode files are retained across authentication switches. See
[reconfiguring authentication](../../docs/service/cicd/cli-README.md#config-apply-auth).

## Typical flow

1. Start infra (example):

```bash
cd deployment/docker/local-infra-stack
cp sample_env/.env ./.env
# adjust creds, then

docker compose up -d
```

2. Configure envs in this folder (replace placeholders).

3. Run services locally:

- Ingress: `apps/chat/ingress/web_app.py`
- Proc: `apps/chat/proc/web_app.py`
- Metrics: `apps/metrics/web_app.py`
- Frontend: run Vite using `.env.frontend`

## Notes

- `REDIS_HOST`/`POSTGRES_HOST` should point to your infra stack (often `localhost`).
- `KDCUBE_STORAGE_PATH` and `EXEC_WORKSPACE_ROOT` should be absolute paths on your host.
- `BUNDLE_STORAGE_ROOT` should be an absolute path when bundles use prepared
  local readonly data or managed bundle storage.
