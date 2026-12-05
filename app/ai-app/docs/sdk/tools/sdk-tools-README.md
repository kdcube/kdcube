---
id: repo:kdcube-ai-app/app/ai-app/docs/sdk/tools/sdk-tools-README.md
title: "SDK Tools"
summary: "Overview of built-in SDK tool families, including rendering tools, web research, multimodal flows, and accounting-aware runtime integration."
tags: ["sdk", "tools", "runtime", "rendering", "web", "multimodal", "accounting", "citations", "sources"]
keywords: ["sdk tools", "rendering_tools", "web_tools", "sources_pool", "citations", "trusted tools", "multimodal", "accounting", "tool families"]
see_also:
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/tools/custom-tools-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/tools/tool-subsystem-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/solutions/multi-action/tool-strategy-traits-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/tools/named-services-tools-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/events/event-subsystem-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/agents/react/event-source/event-source-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/agents/react/event-source/block-production-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/citations-system.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/agents/react/source-pool-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/agents/react/react-tools-README.md
---
# SDK Tools

This document is the high-level map of built-in SDK tool families.

Scope:
- This page explains what the built-in tools are for and how they fit the runtime model.
- For bundle-local authoring and registration, see [Custom Tools](./custom-tools-README.md).
- For descriptor wiring, alias resolution, and isolated supervisor execution, see [Tool Subsystem](./tool-subsystem-README.md).

## What SDK tools are

SDK tools are the built-in callable capabilities exposed through the tool subsystem.

They are part of the trusted runtime surface:
- ReAct and other workflows can call them directly.
- Generated code can reach them only through the supervisor/tool bridge.
- Tool calls remain observable and can participate in provenance, artifacts, and citations.

In practice, the built-in tools are how the runtime exposes common capabilities without forcing each app to reimplement them.

## Connecting SDK tools to agents

Built-in SDK tools are connected per agent through bundle props:

```yaml
surfaces:
  as_consumer:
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
          - id: exec
            kind: python
            module: kdcube_ai_app.apps.chat.sdk.tools.exec_tools
            alias: exec_tools
            allowed: [execute_code_python]
            tool_traits:
              execute_code_python:
                strategy: [exploration, exploitation]
```

The same bundle can have more than one agent surface:

```yaml
surfaces:
  as_consumer:
    agents:
      main:
        tools:
          - id: automations
            kind: python
            module: kdcube_ai_app.apps.chat.sdk.solutions.automations.tools
            alias: automations
            allowed: [list_automations, search_automations, create_automation]
      automation_job:
        tools:
          - id: automation_job
            kind: python
            module: kdcube_ai_app.apps.chat.sdk.solutions.automations.job_tools
            alias: automation_job
            allowed: [get_current_automation, update_execution_journal]
```

This makes tool exposure explicit and keeps job/regular assistant tool surfaces
separate. Runtime code should adapt this config into specs with
`agent_tool_config_from_bundle_props(...)`; descriptors should not be where the
bundle's agent tool policy is hidden.

The built-in SDK tool modules still define the callable implementations and
Semantic Kernel metadata. They are not, by themselves, a declaration that every
agent may call those tools. Visibility comes from the active agent's
`surfaces.as_consumer` tool list.

SDK tools that participate in ReAct multi-action mode should carry a
consumer-side `tool_traits.strategy` value in the bundle config. The runtime
also supports decorator-provided traits, but the active agent config is the
deployment policy for which strategy applies to this agent.

## File Artifacts From Tools

Rendering and exec tools already produce file artifacts through their native
contracts. Custom tools can intentionally trigger the same React artifact-hosting
path by returning the standard envelope with a file marker inside `ret`:

```json
{
  "ok": true,
  "error": null,
  "ret": {
    "artifact_type": "files",
    "files": [
      {
        "type": "file",
        "path": "turn_123/files/result.xlsx",
        "filename": "result.xlsx",
        "mime_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "visibility": "external"
      }
    ]
  }
}
```

React v2 and v3 unwrap `{ok, error, ret}` first. The explicit
`ret.artifact_type == "files"` marker tells React to host each declared
file in the conversation store.

The marker and container are strict: `ret.artifact_type: "files"` plus
`ret.files[]`.

Trusted bundle/catalog tools can also host files before returning by using
`bundle_tool_context.host_files(...)`. That helper is available in normal
workflow execution, in-memory tool execution, and isolated execution on the
trusted supervisor/runtime side. Generated code reaches it by calling a catalog
tool through `agent_io_tools.tool_call(...)`; the catalog tool owns file
materialization and hosting.

`host_files(...)` depends on prepared tool runtime context. The prepared context
must include an active `ToolSubsystem` with a hosting service, communicator scope
for tenant/project/user/conversation/turn, conversation storage, and a readable
output directory. Normal React workflows prepare this through
`BaseWorkflow.build_react(...)`; isolated execution prepares it through
`bootstrap_bind_all(...)`. Without that preparation the helper raises a runtime
error such as `tool hosting service is unavailable` or
`tool communicator is unavailable`.

The full declared-file contract — row fields, the user-delivery guarantee, and
the `delivery_failed.file_hosting` failure notice — lives in
[Custom Tools §4.2](./custom-tools-README.md#42-declaring-files-for-react-hosting).

## ReAct Event-Source Policy Pipeline

Built-in SDK tools declare ReAct event-source metadata so their result handling
can be addressed by phase-specific policies when
`event_source_pipeline.enabled=true`.

| Tool family | Event-source behavior |
|---|---|
| `web_tools.web_search` / `web_tools.web_fetch` | Use exploration policies: source rows merge into `sources_pool`, and the ordinary result item remains available. |
| `rendering_tools.write_*` | Use write-tool policies: input paths/assets are prepared before execution, and `params.path` becomes the produced artifact row. |
| `browser_tools.*` | Use structured-result policies: JSON/text diagnostics render as ordinary tool results, with declared-file rows when screenshots or hosted files are returned. |
| `exec_tools.execute_code_python` | Uses exec-specific validation and production: generated code/contract are checked before execution, report text is emitted, and `raw.items` become artifact rows. |
| SDK memory tools | Use structured-result policies: memory results render as ordinary JSON tool results and do not fabricate file artifacts. |

The enabled pipeline is designed to preserve the visible timeline shape of the
legacy external-tool handler while moving source-specific behavior into
declarations and policies. Tools without declarations use the same structured
fallback as ordinary custom tools.

## Main built-in tool families

Common built-in families include:
- `io_tools`
  - file and path operations inside the runtime workdir
- `ctx_tools`
  - context and memory access helpers
- `exec_tools`
  - isolated code execution entrypoints
- `web_tools`
  - web search and web fetch
- `rendering_tools`
  - rendering and artifact generation

Apps can use these directly, combine them with MCP tools, or add their own app-local tools.

Important runtime boundary for custom bundle tools:
- built-in SDK tools are shipped with the platform runtime and therefore assume
  their dependencies are already present in the executing image/interpreter
- custom bundle-local tools currently follow the same rule unless they delegate
  heavy dependency work into a bundle-local `@venv(...)` helper

## Multimodal runtime integration

The SDK tool model sits inside a runtime that already understands attachments and hosted files.

That matters because tools do not operate only on plain text:
- user attachments can be ingested into the conversation runtime
- hosted files and produced artifacts can be reused later in the same turn or a later turn
- multimodal-capable flows can work with images and PDFs as first-class inputs
- tool instructions can fetch original attachments and pass them forward instead of forcing the model to inline binary payloads

In practice, this means the tool layer can participate in:
- image-aware and document-aware assistant turns
- artifact generation from previously uploaded or generated files
- conversation-scoped provenance where hosted files, attachments, and cited web sources all remain part of the same runtime record

See:
- [Attachments System](../../hosting/attachments-system.md)
- [Source Pool](../agents/react/source-pool-README.md)

## Rendering tools

`rendering_tools` is the built-in artifact rendering family.

Important outputs:
- PDF via `rendering_tools.write_pdf`
- PNG via `rendering_tools.write_png`
- PPTX via `rendering_tools.write_pptx`
- DOCX via `rendering_tools.write_docx`
- HTML via `rendering_tools.write_html`

These tools are important because they turn app output into final deliverables, not just plain text.

### Rendering skills that pair with the tools

The SDK also ships public authoring skills that are designed to work with these renderers:
- `public.pdf-press`
- `public.docx-press`
- `public.pptx-press`
- `public.png-press`
- `public.mermaid`

The split is:
- skills teach the model how to author good input for the renderer
- `rendering_tools.write_*` produces the final artifact

Renderer input rule:
- `content` may be inline literal source text when the target renderer accepts
  that format.
- `content="ref:..."` renderer source refs must resolve to text in the
  renderer's requested input format, for example markdown for DOCX or HTML for
  normal PDF rendering.
- Visible `conv:fi:` source files are the normal case for generated reports, for
  example `content="ref:conv:fi:turn_<id>.files/report/source.html"`.
- Do not pass physical paths as renderer `content=ref:...`.
- If a source object is external, import it with `react.pull` first and render
  from the returned logical path.

This is especially useful in ReAct flows, where the model can:
1. plan the artifact,
2. draft the content with the right structure,
3. call the rendering tool,
4. return a downloadable artifact tied to the turn timeline.

### What a rendered page may load

The renderers load the content into a headless browser from a local page. That
page, its frames included, makes **no network request**. It may load only:

- files inside the render's own output directory (a `base_dir` outside it is
  ignored);
- `data:` and `blob:` URLs;
- the libraries the SDK bundles for rendering, Mermaid 11.3.0 and MathJax
  3.2.2 with its fonts, which the renderer serves from the SDK package itself
  (`kdcube_ai_app/infra/rendering/vendor/`, with their licenses).

Every other request is blocked: other local files, any host, any CDN, and
private or loopback addresses. Service workers are blocked and WebSocket
connections closed.

So content that references something on the web does not get it in the
artifact: a remote image, a stylesheet, a web font, or a script from a CDN
(Tailwind, Chart.js, React and the like). Pull a remote file into the turn's
files first (`react.pull`) and reference the local copy; inline a script or
style the page needs. Mermaid diagrams render with `securityLevel: "strict"`,
which a caller's `mermaid_config` cannot change.

The policy is in `kdcube_ai_app/infra/rendering/request_policy.py`; use
`new_render_context` for any new rendering browser context, and see
`vendor/README.md` for how a bundled library is updated.

### Which user the browser runs as

Chromium's own sandbox cannot run in KDCube's containers: Docker's default
seccomp profile blocks the namespaces it needs, and Fargate allows neither a
custom seccomp profile nor the capability it would need instead. So the browser
runs with `--no-sandbox`, and is started as `nobody` (uid 65534) to keep a
compromised renderer away from the service that started it:

- chat-proc runs as `appuser` (Compose starts it as uid 1000; on ECS the image's
  entrypoint drops to it), which cannot switch users. The chat-proc image installs
  `/usr/local/libexec/kdcube-browser-launcher`, a small setuid-root program, mode
  4750 root:appuser (source: `kdcube_ai_app/infra/rendering/launcher/`). It can only
  lower privileges: it starts nothing but the image's Playwright browser, and hands
  nothing but the caller's own new Playwright profile directory in `/tmp` to `nobody`.
- A process that runs as root uses `setpriv` instead.
- Either way, every browser process runs as `nobody` with no supplementary groups,
  no capabilities (effective or bounding), `no_new_privs` set, and an environment
  that holds only `HOME`, `PATH` and the locale and font variables: no secret and no
  cloud credential address. The browser reads no local file itself; the request
  policy serves the files a page may load.
- Where neither is available (containers run as a uid outside appuser's group, or
  an image without the launcher), the browser starts as the service user, which is
  logged once as a warning.
- If the unprivileged start fails (for example a runtime that drops `SETUID`,
  `SETGID` or `SETPCAP` from the container), the browser starts as the service user
  and an error is logged (`rendering browser could not start as an unprivileged
  user`), so rendering keeps working and a deployment check sees the error.
- The profile directory belongs to `nobody` once handed over, so the service cannot
  remove it when the browser closes; one small directory per browser start stays in
  the container's `/tmp`.

The wrapper is in `kdcube_ai_app/infra/rendering/unprivileged_browser.py`, and
`SharedBrowserService.unprivileged` says how the running browser was started. Its
tests run in the chat-proc image: through the image's entrypoint (as `appuser`) and
as root.

### Citations and rendering

Rendering tools participate in provenance:
- they extract citation SIDs from the content they render
- they persist `sources_used` for the produced artifact
- clients can later rehydrate citations against the current per-conversation `sources_pool`

See:
- [Citations System](../../citations-system.md)
- [Source Pool](../agents/react/source-pool-README.md)

## Web search and web fetch tools

`web_tools` is the built-in research family.

Main entrypoints:
- `web_tools.web_search`
- `web_tools.web_fetch`

These tools are not just raw HTTP helpers.

### Search / fetch behavior

The built-in web path includes:
- search backend normalization
- URL dedupe and ranking
- adaptive extraction/fetch behavior
- optional objective-aware external refinement

For fetch:
- `web_fetch` can run objective-aware refinement modes such as `balanced`, `recall`, and `precision`
- fetched pages are not simply dumped back unchanged when refinement is enabled

For search:
- `web_search` can fetch pages and run content-based refinement over the fetched set
- the external refinement path can keep the best pages and segment only the relevant spans

### Model-assisted filtering and segmentation

The web research path includes a model-assisted filter/segmenter flow.

That flow is designed to:
- drop clearly irrelevant pages
- reduce boilerplate and chrome
- keep the useful spans for the current objective
- preserve enough context for recall-oriented modes

Implementation-wise, this is the path built around:
- `content_filters_fast.py`
- `filter_segmenter_fast.py`
- adaptive extraction in `web_extractors.py`

The result is that the assistant can work with cleaner evidence instead of raw page dumps.

### Sources pool integration

Research results are captured in the per-conversation `sources_pool`.

That is a core runtime property, not an optional afterthought:
- `web_search` returns canonical source rows that enter the pool
- `web_fetch` returns canonical fetched rows that enter the pool
- the pool is deduped and SID-stable within the conversation
- citations and later reads refer back to those SIDs

This is why web research in KDCube is more than “search plus scrape”:
- the fetched evidence becomes part of the conversation-scoped provenance model
- later outputs, citations, and artifacts can refer back to the same source IDs

See:
- [Citations System](../../citations-system.md)
- [Source Pool](../agents/react/source-pool-README.md)

## Accounting-aware tool execution

Built-in tools participate in the same accounting and economics model as the rest of the platform.

That is important because usage is not reconstructed later from best-effort logs:
- LLM calls are tracked
- embedding calls are tracked
- web search usage is tracked
- turn-level accounting scopes can be attached around higher-level runtime steps

For tool-backed research and generation flows, that means:
- metered service usage stays attached to real turns, users, and conversations
- economics limits can act on current usage instead of delayed reporting
- operators can inspect usage with the same accounting data model used by the runtime

This is one reason KDCube tools fit the broader product runtime story:
- trusted capabilities are exposed through the tool layer
- multimodal inputs and hosted artifacts stay in the same runtime record
- accounting and economics stay attached to the same turn and conversation lifecycle

See:
- [Accounting](../../accounting/accounting-README.md)
- [Economics](../../economics/economic-README.md)

## Trusted tools and isolated generated code

The built-in tools belong to the trusted tool layer.

That matters for execution:
- generated code runs in isolated execution paths
- generated code does not get arbitrary network or secret access
- when generated code needs a trusted capability, it reaches it through the tool bridge

This is the same runtime boundary used for:
- web research
- artifact rendering
- app-local modular tools
- MCP tools

## When to read the other docs

Read [Custom Tools](./custom-tools-README.md) when you want to:
- add app-local tool modules
- configure tools in `surfaces.as_consumer.agents.<agent>.tools`
- set per-tool runtime overrides

Read [Tool Subsystem](./tool-subsystem-README.md) when you want to:
- understand resolved Python specs, MCP specs, and tool runtime overrides
- understand how tools stay available in isolated runtimes
- understand supervisor routing and tool IDs

Read [ReAct Tools](../agents/react/react-tools-README.md) when you want to:
- understand how tools are surfaced to the ReAct runtime
- understand planner/generator usage patterns
