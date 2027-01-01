---
id: repo:kdcube-ai-app/app/ai-app/docs/sdk/solutions/hosting/hosting-README.md
title: "File Hosting For Turn-Less Transports"
summary: "How KDCube moves file bytes between external agents and integrations when there is no chat turn: signed download URLs outbound, signed upload slots plus a host-local staging area inbound (single-use, discardable, TTL-swept), and an ephemeral turn workspace that lets the unchanged integration tools run."
status: active
tags: ["sdk", "solutions", "hosting", "staging", "upload", "download", "signed-url", "mcp", "integrations", "mail", "slack"]
updated_at: 2026-07-07
see_also:
  - repo:kdcube-ai-app/app/ai-app/docs/recipes/resource_sharing/hosting-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/recipes/apps/named-services-mcp-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/recipes/connections/integrations/mail-named-service-README.md
  - repo:kdcube-ai-app/app/ai-app/src/kdcube-ai-app/kdcube_ai_app/apps/chat/sdk/integrations/file_staging.py
  - repo:kdcube-ai-app/app/ai-app/src/kdcube-ai-app/kdcube_ai_app/apps/chat/sdk/integrations/file_delivery.py
  - repo:kdcube-ai-app/app/ai-app/src/kdcube-ai-app/kdcube_ai_app/apps/chat/sdk/integrations/inline_files.py
  - repo:kdcube-ai-app/app/ai-app/src/kdcube-ai-app/kdcube_ai_app/apps/chat/sdk/solutions/conversation/download_links.py
---
# File Hosting For Turn-Less Transports

Inside a chat turn, files live in the ReAct turn workspace: integration tools
read outbound attachments from it and materialize downloaded provider files
into it as conversation artifacts. An external MCP client has no turn — yet it
must attach a file to an email, upload one to Slack, and pull a mail
attachment or Slack file out. This solution is the hosting room that makes
both directions work over plain JSON transports, with bytes always traveling
out-of-band over HTTP.

```text
THE HOSTING ROOM — file bytes for agents without a chat turn

EXTERNAL AGENT (MCP)            KDCUBE GATEWAY APP                    PROVIDER (GMAIL/SLACK)

INBOUND: agent file -> provider
request_upload  ------------->  mint signed upload slot
POST bytes to slot URL ------>  staging area (local folder, or the shared store)
                                <STORAGE_PATH>/kdcube-integration-staging/<id>/
action with staged_ref ------>  ephemeral turn workspace runs
                                the same tool chat runs  ----------->  mail sent / file posted
                                on success: staged file consumed + deleted

OUTBOUND: provider file -> agent
object.get / download  ------>  returns {encoding: "url", url, expires_at}
GET url  -------------------->  token verified; credential re-resolved
                                under the requester's identity  ---->  bytes fetched turn-free
        <---------------------  bytes stream back over HTTP

Staged files never used: discard_upload removes them at once; the TTL sweep
removes them within ~1h. Bytes never ride inside tool calls.
```

## Where the pieces live

| Piece | Module | Role |
| --- | --- | --- |
| Staging area | `sdk/integrations/file_staging.py` | Holds inbound files between upload and use: `staged:<id>:<filename>` refs, save/load/delete, single-use consumption, 25MB per file, and a one-hour default lifetime. A local `STORAGE_PATH` uses a folder. An object-storage URI uses `SharedStagingArea` so every replica shares the same files. |
| Provider byte fetch | `sdk/integrations/file_delivery.py` | Turn-free outbound bytes: resolves the provider credential through the Connection Hub facade (`ensure_claim`) under the token-bound identity and fetches the Gmail attachment or Slack file directly. Owns no credentials, re-implements no broker logic. |
| Ephemeral workspace | `sdk/integrations/inline_files.py` | Lets the unchanged tools run without a turn: binds a disposable outdir plus a synthetic turn id around a single tool call (task-local contextvars), materializes payload files into it, deletes it afterwards. Normalizes payload entries (`staged_ref` or tiny inline `content_base64`) to bytes. |
| Signed tokens | `sdk/solutions/conversation/download_links.py` | Stateless HMAC stamp binding one object ref + requester (tenant/project/user) + expiry. The same mint/verify pair signs conversation file links, integration downloads, and upload slots. |
| Public routes + slot minting | `kdcube-services@1-0` entrypoint | `integration_file_download` (GET: verify token → fetch provider bytes → stream), `integration_file_upload` (POST: verify token → body lands in staging), and the `_integration_file_url` / `_integration_upload_slot` factories injected into the mail/slack named-service providers. |

One descriptor secret signs everything the gateway app serves:
`conversations.file_download_secret` in that bundle's `bundles.secrets.yaml`.
Scoping lives in each token's payload, never in the key. Absent secret means
no links are minted and providers fall back to inline delivery or a clear
`upload_not_configured` error — the system fails closed.

## Outbound: provider file → agent

`object.get` on a mail attachment ref or Slack file ref — and the
`download_attachments` / `download_file` actions when the tool reports no turn
workspace — return `download: {encoding: "url", url, expires_at}`. The agent
GETs the URL over HTTP; the route re-resolves the provider credential under
the verified token's identity and streams the bytes. Mail attachment refs
carry the Gmail **part id** (`mail:…:attachment:<message_id>:<part_id>`)
because Gmail rotates attachment ids on every fetch; the part id is the stable
key, and the fetch re-resolves the current attachment id at download time.
`Content-Disposition` is RFC 5987 (ASCII fallback plus UTF-8 `filename*`), so
filenames outside latin-1 — macOS screenshot names embed U+202F — survive.

## Inbound: agent file → provider

```text
1. object.action request_upload {filename}         (mail or slack namespace)
     -> {upload_url, staged_ref, expires_at, max_bytes}
2. POST raw bytes to upload_url                    (body = file; no form encoding)
     -> {ok, staged_ref, size_bytes}
3. send / forward  attachments=[{staged_ref}]      (mail)
   upload_file     {staged_ref, channel, ...}      (slack)
   — or —
   discard_upload  {staged_ref}                    (changed your mind)
```

The action loads the staged bytes, materializes them into the ephemeral
workspace, and runs the same tool chat runs. Staged refs are single-use:
consumed and deleted after a successful send/upload; unconsumed files expire
with the TTL sweep. Tiny files (≤10MB, 25MB per action) may instead ride
inline as `{filename, content_base64}` for clients that hold bytes but cannot
issue HTTP requests.

Project mail approvals keep the staged attachments available while the
approval is open, up to 24 hours from the request. The mail service runs in
the processor. Configure its scanner under `platform.services.proc.av` in
`assembly.yaml`, with an address the processor can reach. With scanning
enabled, received attachments are made available after a clean verdict.
An unavailable scanner returns a refusal for the attachment.

## Storage and lifecycle

Staged bytes live where `STORAGE_PATH` (from the entrypoint settings) points,
one slot per staged id, with its owner record beside the file:

```text
<STORAGE_PATH>/kdcube-integration-staging/<staged-id>/.owner.json
<STORAGE_PATH>/kdcube-integration-staging/<staged-id>/<filename>
```

- **A local path or a `file://` URI:** a folder on the host, shared by every
  proc worker there.
- **An object-store URI (`s3://…`), as on a deployment with several
  replicas:** the store itself (`SharedStagingArea`). The upload, the
  consuming action and its cleanup may each run on a different replica and
  still see the same slot. The owner record is written create-only, so a slot
  is never taken over. Each read checks its owner and its age (allowing 60 s
  of clock difference between replicas).
- **Unset:** the system temp folder, for a single local process.

The upload route and the consuming action derive the root from the same
settings, so they always agree. Staging is deliberately NOT durable storage:
it is a hand-off buffer between two HTTP calls.

**From async code, await the `_a` variants** (`create_slot_a`, `save_staged_a`,
`load_staged_a`, `delete_staged_a`, and `resolve_payload_file_entries_a` in
`inline_files.py`), or run a synchronous helper through `asyncio.to_thread`.
On an object store each call is a network round trip (a staged file's PUT can
be 25MB), and a direct call from an `async def` would stop the worker's event
loop, and every turn on it, for its whole length. A test fails on any direct
call from an `async def` in the integrations and the example apps. An
unavailable store raises `StorageUnavailableError` (retryable), never the
"not found" answer.

**Server cost.**
- **Per agent per minute:** nothing.
- **Per user:** nothing.
- **Per change:** nothing.
- **Per staged file:** one owner-record write, one file write, one read of
  each when consumed, and the deletion after use.

Bounds: 25MB per staged file (`MAX_STAGED_FILE_BYTES`), one file per slot.

A staged file leaves the staging area in exactly one of three ways:

| How | When | Mechanism |
| --- | --- | --- |
| **Consumed** | the send/forward/upload action succeeds | the action deletes every staged ref it used — refs are single-use |
| **Discarded** | the agent changes its mind | `object.action discard_upload {staged_ref}` (mail and slack namespaces) — idempotent, removes the file at once |
| **Expired** | nothing ever used it | every replica refuses to load a slot after its lifetime, one hour by default (`STAGED_TTL_SECONDS`). A local sweep removes expired bytes on save. Object storage uses the lifecycle rule for the `kdcube-integration-staging/` prefix. S3 lifecycle expiry starts at one day. |

A ref that was consumed, discarded, or expired answers subsequent loads with
"staged file not found (expired, already used, or never uploaded)".

## Adding hosting to a bundle

The named-service providers accept two factory callables; the gateway app
shows the reference wiring:

```python
make_mail_named_service_provider(
    entrypoint=self,
    bundle_id=self._named_services_bundle_id(),
    file_url_factory=self._integration_file_url,      # outbound signed links
    upload_slot_factory=self._integration_upload_slot, # inbound signed slots
)
```

Both factories receive `(ns_ctx, info)` and return the URL payload or `None`
when the public origin or the signing secret is unavailable. A bundle that
hosts the providers without the factories still serves everything except
out-of-band file transfer.

## Related

- Task-oriented walkthrough with the exact agent calls:
  [Hosting recipe](../../../recipes/resource_sharing/hosting-README.md).
- The agent-facing schema language (`files`, `account_selection`,
  `consent_errors` blocks) lives in the namespace schemas; see
  [Make A Named Service Agent-Friendly](../../../recipes/apps/named-services-mcp-README.md).
