---
id: repo:kdcube-ai-app/app/ai-app/docs/hosting/files-storage-system-README.md
title: "File Storage and Hosting"
summary: "How agent‑produced files are stored and served via resource routes."
tags: ["hosting", "storage", "artifacts", "resources", "react"]
keywords: ["files", "artifacts", "resources", "KDCUBE_STORAGE_PATH", "RN", "conversation store"]
see_also:
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/storage/sdk-store-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/runtime/harness/timeline/conversation-artifacts-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/runtime/harness/workspace/artifact-storage-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/runtime/harness/workspace/workspace-lifecycle-and-distribution-README.md
---
# File Storage and Hosting

This document explains **how files are stored and served** when the agent
produces artifacts during a turn.

## Storage root
All artifacts are stored under `KDCUBE_STORAGE_PATH` (local FS or S3).

Layout reference:
https://github.com/kdcube/kdcube/blob/main/app/ai-app/docs/sdk/storage/sdk-store-README.md

## Lifecycle (high‑level)
1. **Agent produces a file** during a turn (e.g., image, PDF, dataset).
2. The file is **written into conversation storage** under the current turn.
3. The storage key preserves the full artifact-root-relative path, not only the basename.
4. The file is **registered in the turn log / timeline** with hosted blob handles (`hosted_uri`, `key`, `rn`).
5. External files are emitted to the UI; internal files remain available for later agent/runtime use.
6. The **resources API** resolves the RN and serves visible/downloadable files.

## Declared File Tool Results

Custom tools can return already-created files to React by using the standard
tool envelope. This is a strict protocol:

- `ret.artifact_type` must equal exactly `files`.
- `ret.files` must be the file row list.
- File rows describe paths or hosted file references.

```json
{
  "ok": true,
  "error": null,
  "ret": {
    "artifact_type": "files",
    "files": [
      {
        "type": "file",
        "source_type": "file",
        "visibility": "external",
        "filename": "invoice.pdf",
        "mime_type": "application/pdf",
        "physical_path": "turn_123/files/email-attachments/invoice.pdf",
        "logical_path": "conv:fi:turn_123.files/email-attachments/invoice.pdf"
      }
    ]
  }
}
```

`artifact_type` is currently not a broad result taxonomy. The only recognized
family is the declared-file result, and the marker is:

```json
{
  "artifact_type": "files"
}
```

Each row may identify the file with `physical_path`, `path`, `local_path`,
`artifact_path`, `logical_path`, `hosted_uri`, `rn`, or `key`. For locally
created files, prefer `physical_path` plus `filename` and `mime_type`.

The explicit marker makes file hosting an intentional tool result contract.

Tools can also host files directly with
`bundle_tool_context.host_files(...)`. That helper uses the same conversation
hosting service and returns `artifact_type: "files"` rows already populated with
`hosted_uri`, `key`, and `rn`.

Tool-side hosting is available from trusted bundle/catalog tools in the normal
workflow process and in isolated execution on the trusted supervisor/runtime
side. The isolated bootstrap reconstructs the communicator, conversation store,
and hosting-capable tool subsystem from portable runtime state. Generated
executor code reaches hosting by calling such a catalog tool through
`agent_io_tools.tool_call(...)`; the catalog tool then writes or materializes the
files and calls `host_files(...)`.

Tool-side hosting requires prepared runtime context. At minimum the tool runtime
must have tenant, project, user id, conversation id, turn id, user type,
conversation storage, and an active output directory. In normal React workflows
this is prepared by `BaseWorkflow.build_react(...)` and refreshed by
`BaseWorkflow.rebind_request_context(...)`. In isolated execution it is prepared
by `bootstrap_bind_all(...)` in `kdcube_ai_app.apps.chat.sdk.runtime.bootstrap`.

If a trusted tool calls `host_files(...)` before that preparation, the helper
raises a runtime error instead of silently creating an unscoped artifact. Common
messages are `tools are not bound to the current tool subsystem`,
`tool hosting service is unavailable`, `tool communicator is unavailable`, or
`bundle storage root is unavailable`.

The two file-hosting paths use the same strict result protocol:
- declarative path: the tool returns `ret.artifact_type: "files"` and local file
  rows; React hosts them after the tool returns.
- tool-side path: the tool calls `host_files(...)` and returns the hosted rows;
  React records them and avoids hosting the same files again.

Visibility controls transport/UI emission:

```text
external  host and emit as a conversation artifact
internal  host for later agent/runtime use without UI emission
```

If `visibility` is omitted for declared files, React defaults to `external`.

Hosted file keys preserve topology:

```text
cb/tenants/<tenant>/projects/<project>/attachments/
  <user_id>/<conversation_id>/<turn_id>/<artifact-root-relative-path>
```

For example, a produced file with physical path:

```text
turn_123/files/analysis/zip_contents.json
```

is hosted under the turn using that same relative path suffix. This allows
`react.pull` to re-materialize the exact file and also allows directory-shaped
pulls to fetch matching files without flattening duplicate basenames.

`react.pull` uses hosted blob handles from timeline metadata. Text preview
blocks are model-visible summaries/previews and are not used as file bytes.

## Where it is implemented
**Storage / workspace**
- `kdcube_ai_app/apps/chat/sdk/solutions/react/solution_workspace.py`
- `kdcube_ai_app/apps/chat/sdk/solutions/react/artifacts.py`
- `kdcube_ai_app/apps/chat/sdk/solutions/react/tools/external.py`
- `kdcube_ai_app/apps/chat/sdk/solutions/react/tools/write.py`

**Resource retrieval (ingress)**
- `kdcube_ai_app/apps/chat/ingress/resources/resources.py`

## Notes
- Artifacts are **hosted as soon as they are produced** (during the turn).
- The **conversation store** combines Postgres (metadata/indexing) and
  object storage (artifacts/attachments).
- Full turn workspace snapshots are **optional** and enabled via
  `REACT_PERSIST_WORKSPACE=1` (for debugging only).
- Workspace snapshots are not the source of truth for file pull/reuse; hosted
  file blobs and timeline metadata are.

## Related docs
- [Harness conversation artifacts](https://github.com/kdcube/kdcube/blob/main/app/ai-app/docs/runtime/harness/timeline/conversation-artifacts-README.md)
- [Harness artifact storage](https://github.com/kdcube/kdcube/blob/main/app/ai-app/docs/runtime/harness/workspace/artifact-storage-README.md)
- [Harness workspace lifecycle](https://github.com/kdcube/kdcube/blob/main/app/ai-app/docs/runtime/harness/workspace/workspace-lifecycle-and-distribution-README.md)

## Files by a link

An application can give a person a short link to one stored attachment of a conversation. The link is a bearer address: whoever holds it can fetch the file until it ends, and nothing else is asked.

**Making a link.** The application calls `share_attachment` (`sdk/solutions/conversation/attachment_links.py`) with its name of 43 characters (`A-Z`, `a-z`, `0-9`, `-`, `_`), the stored path that `put_attachment` returned, the file name, its type and size, and the owner. The function writes one entry into the shared Redis, under the tenant, the project and the SHA-256 of the name, and sets the end: 15 minutes by default. It returns the path and the end time in Unix seconds. The same name for the same attachment gives the same answer and no more time; the same name for another attachment is refused. The stored path must lie in the owner's own attachments folder; the function and the route both check it.

**Fetching a link.** `GET` and `HEAD` on `/api/cb/resources/file/get/{name}` on chat ingress. The route reads the entry, and while it is live serves the attachment from the conversation store. `HEAD` gives the headers only and is not counted. A `GET` is counted: up to 20 fetches of a link are served. Pictures and PDF open in the page (`inline`); every other type downloads. Every refusal, whether an unknown or malformed name, an ended or exhausted link, a missing attachment or a missing store, is the same `404` with `Cache-Control: no-store`. The `404` says nothing of which it was.

**Limits.** 25 MB per file. The link is valid for at most one hour (the default is 15 minutes). The bytes served count for the owner, as the person's traffic.

**What this does not stop.** Whoever holds the link can fetch the file until the link ends, from anywhere. The name is also in the web proxy's access log, which only the server's operators read; the route itself never writes the name to its own log. Whoever can read or write the shared Redis can use a link, and so can code running in the same process as the application. No secret signs a link: the random name is the only proof, so it must be given only to the person it is for.

**The server's cost**, in the four measures the platform requires:

- per agent per minute: none; nothing polls, and nothing runs on a timer;
- per user: none at rest; an entry exists only while its link lives and Redis ends it by itself;
- per change: one entry written for each link shared;
- per piece of work: one entry read and one counter increment for each fetch, and one read of the stored file.

## Signed file URLs

The SDK issues signed URLs for fetching or uploading one file. For downloads, the
`storage.download_links.max_ttl_seconds` setting in `assembly.yaml` caps the
lifetime of each newly issued URL at one hour by default. A caller that requests
more time gets a link that expires at the cap. The SDK still requests 15 minutes
when the caller supplies no lifetime.

Upload-only URLs use the lifetime requested by their issuing route, up to 24
hours. A route may allow time for a person to approve an upload.

Set the cap to a whole number from 60 to 86,400 seconds. An omitted or null
setting uses the default. Other values outside the allowed range or type
prevent issuance. URLs already issued keep their original expiration.
