---
id: repo:kdcube-ai-app/app/ai-app/docs/hosting/attachments-system.md
title: "Attachments System"
summary: "Attachments pipeline: upload, storage, access, and scanning."
tags: ["hosting", "attachments", "storage", "api", "security"]
keywords: ["upload", "download", "clamav", "attachments API", "storage backend"]
see_also:
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/bundle-developer-guide-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/hosting/artifacts-limits-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/arch/architecture-long.md
---
# Attachments System

## 1) Architecture overview

Attachments enter the system via the chat API (SSE or Socket.IO), are stored
in the ConversationStore, and then used in two downstream paths: multimodal
LLM inference (base64 blocks) and code-generated execution (rehosted files).

Key components:
- Ingress: `kdcube_ai_app/apps/chat/ingress/sse/chat.py`, `kdcube_ai_app/apps/chat/ingress/socketio/chat.py`
- Storage: `kdcube_ai_app/apps/chat/sdk/storage/conversation_store.py`
- Preflight/AV: `kdcube_ai_app/infra/gateway/safe_preflight.py`
- Attachment ingestion and conversion: `kdcube_ai_app/apps/chat/sdk/runtime/user_inputs.py`
- Multimodal message composition: `kdcube_ai_app/apps/chat/sdk/runtime/files_and_attachments.py`
- Rehosting to execution workspace: `kdcube_ai_app/apps/chat/sdk/solutions/react/solution_workspace.py`
- Codegen runtime usage: `kdcube_ai_app/apps/chat/sdk/solutions/react/v2/runtime.py`, `kdcube_ai_app/apps/chat/sdk/solutions/react/v3/runtime.py`

```mermaid
flowchart LR
    U[User Client] -->|SSE/Socket.IO| A[chat ingress]
    A -->|size limit + preflight| P[Preflight + AV]
    P -->|allow| S[ConversationStore put_attachment]
    S --> M[message payload: attachments]
    M --> I[ingest_user_attachments]
    I --> B[base64/text artifacts]
    I --> R[rehost to workdir]
    B --> L[LLM multimodal blocks]
    R --> C[codegen tools in isolated container]
```

## 2) Attachment handling in our system

### 2.1 Ingress and hosting

When a user submits attachments:
- SSE: `kdcube_ai_app/apps/chat/ingress/sse/chat.py`
- Socket.IO: `kdcube_ai_app/apps/chat/ingress/socketio/chat.py`

Both flows:
1) Collect raw bytes + metadata (filename, mime).
2) Enforce total message cap and per-file caps (see 2.4).
3) Run `safe_preflight.preflight_async(...)` when `APP_AV_SCAN=1`.
4) If allowed, store via `ConversationStore.put_attachment(...)`.
   Without `name=`, an upload's stored name is a microsecond stamp plus the
   file name, written create-only; on a collision a fresh name is drawn.
   With `name=`, the caller chose the stored name before the write (for
   example the content's sha256, or an id it minted), so it knows the key in
   advance. That name is one path segment, written create-only, and a
   collision raises `FileExistsError` and writes nothing; no fresh name is
   drawn.
5) Emit attachment metadata into the message payload.

If any file of the message is refused or fails to store, the message is
rejected and only the files this request already stored are deleted
(`ConversationStore.delete_attachments(keys)`), never the turn's folder. A
follow-up sent while a turn runs hosts its files under that running turn, so
deleting the turn's folder would remove the running turn's messages, files and
executions.

### 2.1.1 What the preflight accepts

`preflight_async` dispatches on the resolved mime and denies anything it does
not recognise, with the reason in `reasons`:

| Family | Handling |
|---|---|
| PDF | page, object, object-stream and update limits from `PreflightConfig` |
| ZIP and OOXML | file count, uncompressed total, compression ratio, nested archives. A generic archive needs `allow_zip` |
| Raster images | `image/jpeg`, `image/png`, `image/gif`, `image/webp`, accepted as-is |
| SVG | parsed and accepted only when it is a drawing (below) |
| Text | `text/*` and the text-like mimes, size-limited |
| anything else | denied, `Unsupported or unknown type: <mime>` |

**SVG is treated as a document, not as an image**, because it executes while it
is being drawn. A surface that renders an arbitrary one has become an execution
surface. `preflight_svg` parses it with the stdlib XML parser rather than
matching patterns, and denies:

- `<script>`, `<foreignObject>`, `<iframe>`, `<embed>`, `<object>`, `<audio>`,
  `<video>`, and the animation elements;
- any `on*` event attribute;
- a `javascript:`, `vbscript:` or `data:text/html` URI in any attribute;
- an external reference. This one is about disclosure rather than execution:
  drawing the image would become a request from the reader's browser to whoever
  hosts that URL, revealing who opened the document and when. Anything other
  than a `#fragment` or inline `data:` counts as external, whether it is
  absolute, relative or `file:`, and in any of the forms a browser fetches:
  an `href` or `src`; a CSS `url()` in a `<style>` sheet, a `style` attribute
  or a presentation attribute such as `fill` or `filter`; `@import`; and
  `image-set()`. CSS comments and escapes are undone first, so a disguised
  `u\72l(` is read as `url(`;
- a processing instruction other than the XML declaration, such as a
  document-level `<?xml-stylesheet href=...?>`. The default XML tree drops
  them, so they are refused while parsing;
- `xml:base`, which would re-root a `#fragment` at another address;
- a declared `DOCTYPE` or entity, which is the shape of an XXE read;
- anything that does not parse as well-formed XML, rather than guessing.

`allow_svg` (default on) and `svg_max_bytes` (default 2 MB) sit alongside
`allow_zip` and the PDF limits in `PreflightConfig`.

A surface that accepts SVG should still render it as an image, for instance in
an `<img>` element, and not inline it into its own document.

### 2.2 Multimodal LLM usage (base64 artifacts)

In the workflow (example: `kdcube_ai_app/apps/chat/sdk/examples/bundles/eco@2026-02-18-15-06/entrypoint.py`):
- Attachments are retrieved from storage and converted by
  `ingest_user_attachments(...)` in `kdcube_ai_app/apps/chat/sdk/runtime/user_inputs.py`.
- The function resolves mime, optionally extracts text, and adds base64 only for
  supported mimes:
  - Images: `image/jpeg`, `image/png`, `image/gif`, `image/webp`
  - Docs: `application/pdf`
- Base64 payloads are size-limited (`MODALITY_MAX_IMAGE_BYTES`, `_SUMMARY_MAX_DOC_BYTES`).

### 2.4 Attachment size caps (ingress)

Ingress enforces both per-file and total-message caps, sourced from
`kdcube_ai_app/infra/service_hub/multimodality.py`.

- Per-image cap: `MODALITY_MAX_IMAGE_BYTES` (5 MB)
- Per-PDF cap: `MODALITY_MAX_DOC_BYTES` (10 MB)
- Total message cap (text + attachments): `MESSAGE_MAX_BYTES` (25 MB)

When composing messages, `build_attachment_message_blocks(...)` in
`kdcube_ai_app/apps/chat/sdk/runtime/files_and_attachments.py` produces
multimodal content blocks for LLMs. These appear in the React toolchain.

### 2.3 Rehosting for code-generated execution

For code-generated programs, attachments are rehosted into the execution
workspace so generated code can read them as files:
- `kdcube_ai_app/apps/chat/sdk/solutions/react/v2/runtime.py`
- `kdcube_ai_app/apps/chat/sdk/solutions/react/v3/runtime.py`
- `kdcube_ai_app/apps/chat/sdk/solutions/react/solution_workspace.py`

Rehosted structure:
```
workdir/
  <turn_id>/attachments/<filename>
```

In the reference split-Docker profile, execution runs in a separate networkless
container with narrow workspace mounts, so attachments are accessible as local
files for program logic without mounting the source storage. Other execution
profiles have weaker boundaries; local subprocess mode uses the host
environment and network.

### 2.5 Tool-materialized attachments

Some bundle tools can materialize attachments that did not arrive through chat
ingress. Example: an email tool fetches an invoice PDF from a connected mailbox.

Those tools should return the standard tool envelope and explicitly mark the
payload as a declared file result:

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

The marker tells React that the files are intentional file artifacts. React
hosts produced files into conversation storage with their full
artifact-root-relative path preserved. `external` files are emitted for
transport delivery; `internal` files are hosted for later agent/runtime use but
are not emitted to the user.

The same bundle tool can host immediately with
`bundle_tool_context.host_files(...)` and return the hosted rows. This works in
normal tool execution and in isolated execution on the trusted supervisor/runtime
side. Generated executor code should reach this capability by calling a visible
catalog tool through `agent_io_tools.tool_call(...)`; that catalog tool performs
the mailbox fetch, writes the attachment bytes, and hosts the resulting files.

Immediate hosting requires the tool runtime to be prepared with tenant, project,
user id, conversation id, turn id, conversation storage, and a hosting-capable
`ToolSubsystem`. Normal React workflows prepare this through
`BaseWorkflow.build_react(...)`; isolated execution prepares it through
`bootstrap_bind_all(...)`. If that context is missing, `host_files(...)` raises a
runtime error and the attachment is not hosted.

The only currently recognized `artifact_type` family is declared files.
See `docs/hosting/files-storage-system-README.md` for the row fields.

```mermaid
sequenceDiagram
    participant U as User
    participant API as Chat Ingress
    participant PF as Preflight
    participant Store as ConversationStore
    participant WF as Orchestrator/Workflow
    participant WS as Solution Workspace
    participant Exec as Codegen Container

    U->>API: attachment bytes + metadata
    API->>PF: preflight_async(data, name, mime)
    PF-->>API: allow/deny
    API->>Store: put_attachment(...)
    Store-->>API: hosted_uri/key/rn
    API->>WF: payload.attachments[]
    WF->>Store: get_blob_bytes()
    WF->>WS: rehost_previous_attachments()
    WS->>Exec: workdir/<turn_id>/attachments/*
```

### 2.6 Deletion

A conversation deletion plans each attachment it removes as a ledger row
before deleting it, and marks each one deleted or absent. Which attachments
it takes, and the ledger itself:
[Conversation retention, "Every stored object, with proof"](../runtime/harness/timeline/conversation-retention-README.md#every-stored-object-with-proof).

## 3) Security implications and defense level

### 3.1 Current defenses (ingress)

The browser's SSE and Socket.IO submission paths use `platform.services.ingress.av`.
Telegram runs the same shared upload checks with `platform.services.proc.av`.

The optional `chat_attachment_scan.on_unchecked` choice applies to files that
have no scanner verdict. `refuse` rejects the message before its files are
stored and refuses every chat file if `app_av_scan` is false.
`accept_and_mark` admits otherwise valid unchecked files with the server's
`meta.av = "not_checked"` in the attachment event. The server discards any
sender-supplied verdict. Either choice refuses infected files and can be
overridden for a specific active bundle via `chat_attachment_scan.by_bundle`.
Omitting the policy keeps the legacy scan and admission behavior.

An explicit policy shares one `app_av_timeout_s` deadline across its message's
file checks, including the scanner wait. One process admits up to eight
messages to that scan phase. Extra submissions receive the existing
temporary pressure response. The aggregate size check runs before admission
so a message over 25 MiB never enters the scanner wait.

When `APP_AV_SCAN=1` (default, and always enabled in prod):
- **AV scan (ClamAV)** is run before storage.
  - The preflight names the outcome in `meta["av"]`: `clean`, `infected` (denied) or `not_checked`, when no scanner
    judged the file: it didn't answer, was too slow or refused the bytes. The legacy chat path accepts otherwise valid
    files with no verdict and the preflight logs a warning. A persisted policy verdict comes from the explicit chat setting.
  - A scan holds no thread. `app_av_timeout_s` bounds the wait for a turn and then the whole scan, its connection
    included; a process has at most four scans under way. A file over the scanner's own limits is `not_checked`.
  - The scanner is looked for at `CLAMAV_HOST` and `CLAMAV_PORT` from the service that runs the check: `chat-ingress`
    for chat attachments, `chat-proc` for an app that calls `preflight_async` itself.
- **Preflight validation** enforces:
  - **Type allowlist** via mime sniffing and filename fallback. Unknown types are denied.
  - **PDF heuristics** (max updates, object counts, pages, stream length hints).
  - **ZIP/OOXML checks** (max files, max expansion, compression ratio, no nested archives).
  - **Macro blocking** for OOXML (`.docm`, `.pptm`, VBA projects disallowed).
  - **Macro-free policy:** any macro-enabled OOXML is rejected at ingress.
  - **Generic ZIP archives** are disallowed by policy (`allow_zip=False`).
  - **Text size** limits for `text/*`.
  - **Allowed attachment types (stored if they pass checks):**
    - `application/pdf`
    - `application/vnd.openxmlformats-officedocument.wordprocessingml.document` (docx)
    - `application/vnd.openxmlformats-officedocument.presentationml.presentation` (pptx)
    - `application/vnd.openxmlformats-officedocument.spreadsheetml.sheet` (xlsx)
    - `image/jpeg`, `image/png`, `image/gif`, `image/webp`
    - `text/*` (subject to size limit)

Additional safeguards:
- Message and per-file size caps (see 2.4).
- Base64 only for whitelisted mime types and size caps.

### 3.2 Gaps and implications (even with preflight ON)

With `APP_AV_SCAN=1`, the following risks remain:
- **Zero-day or obfuscated malware** can bypass AV and heuristic checks.
- **Parser/renderer vulnerabilities** in supported formats (e.g., PDFs/images)
  remain possible if any downstream consumer is vulnerable.
- **MIME spoofing** is mitigated but not eliminated; we rely on magic sniffing
  and filename as a fallback.
- **Rehosting does not re-scan**; attachments are trusted once stored in the bucket.

### 3.3 Net effect (defense level)

- With `APP_AV_SCAN=1`: moderate defense (AV + structural checks + type allowlist).
- With `APP_AV_SCAN=0`: minimal defense (size limit only).
