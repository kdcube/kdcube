---
id: repo:kdcube-ai-app/app/ai-app/docs/sdk/solutions/canvas/pin-operations-README.md
title: "Canvas Pin Operations"
summary: "Defines the object-level operation contract for canvas pins: one canonical object ref, resolver-owned preview/open/download/rehost behavior, and board-owned drag/drop/layout."
status: active
tags: ["sdk", "solutions", "canvas", "pins", "resolvers", "object-refs", "ui-actions"]
keywords:
  [
    "canvas pin operations",
    "object_ref",
    "logical_path",
    "resolver",
    "preview",
    "open",
    "download",
    "rehost",
    "canonical ref",
    "fi refs",
    "provider refs",
    "mem refs",
  ]
see_also:
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/solutions/ecosystem-component/components-ecosystem-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/solutions/canvas/canvas-module-guide-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/solutions/canvas/pin-integration-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/solutions/canvas/external-subsystem-event-source-products-pins-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/events/namespaces-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/solutions/index/hybrid-index-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/solutions/index/hybrid-scoring-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/service/synch-mechanisms/critical-section-README.md
---
# Canvas Pin Operations

The canvas is a board of pins. A pin is a proxy to one external or
canvas-owned object. The canvas owns the card, its placement, display cache,
comments, and board revision. The source subsystem owns the object behind the
pin.

The core rule is:

```text
one pin -> one canonical object ref
```

No secondary download handle, browser handle, signed URL, `ef:` transport
handle, or resolver-private path should be persisted on the card. If a file is
identified as `conv:fi:...`, the canvas stores `conv:fi:...` and only `conv:fi:...`. Download,
preview, materialization, and rehost all go through the resolver registered for
`conv:fi:`.

## Board Targeting

A pin operation lands on a board chosen in this order:

1. an explicit `canvas_id` on the operation,
2. otherwise the user's **last-active board** (set whenever the user switches
   boards in the Pin Board UI),
3. otherwise the default board.

This lets an agent pin to "the board the user is looking at" by simply omitting
`canvas_id`. Board lifecycle — create, archive (hidden from the default list,
recoverable), and delete (entry removed, artifacts purged) — is owned by the
canvas storage layer and surfaced through the Pin Board toolbar; archived and
deleted boards drop out of active resolution.

Board operations report their outcome in the response body, not the HTTP
status. `canvas_delete` and `canvas_archive` answer `{"ok": false, "error":
"canvas not found"}` when the board is not there, so a client treats `ok:
false` as a failure: the Pin Board shows the error instead of dropping the
board from its list. A pin save keeps the rest of the board list as it is: the
last-active board and each board's archived state survive any save. A delete
removes the board's documents and objects, so a later pin to the same name
starts a new, empty board; if the removal fails, the delete reports it, and the
next pin to that name still starts a new board.

One board name is one board. Whatever `canvas_id` a caller passes (the id a
board document carries, an empty one, or none, so the store derives
`cnv:<user>:<name>`), a read, save, patch, archive or delete acts on the board
already listed under that name, and a saved document records the id it is
stored under. An id that belongs to a board of another name never renames that
board: the named board is a board of its own. An earlier version could list one
name twice, under two ids; such a name shows once in the board list (the entry
with the highest revision), a delete removes every entry of the name
(`removed_entries` counts them), and the next save folds the other entries into
the listed board without changing what the user sees: their pins are carried
onto the board (for a pin on both, the later edit wins), the entries leave the
list (recorded under `merged` with the id they were folded into), and their
files stay where they are, since the carried pins' objects live there, until a
delete of the board removes them with it.

A board the Pin Board widget has made but the server has not listed yet carries
the placeholder id `canvas:<name>`, which the widget never sends: its first
patch carries only the name, so the store derives `cnv:<user>:<name>`.
`cnv:<name>` is the board's ref, never its id.

A save never continues a board that is not in the board list. If it finds
documents left from such a board (one deleted by an earlier version, or a live
board an earlier version dropped from the list), it first moves them aside to
`<canvas prefix>/users/<user>/orphaned/<board>-<UTC time>-<random>/`, checking
that the copy holds every file and writing a `COMPLETE` marker last, and then
starts the board new. Nothing is discarded: to restore a board, take an
orphaned folder that has the `COMPLETE` marker, move its contents back under
`canvases/`, and re-add its entry to the board list. A copy that fails is
removed, so a folder without the marker is never a board to restore. If the
leftover cannot be removed after a complete copy, the save is refused, so a new
board never sits beside the old board's revisions. If the move fails, the save is refused and the
leftover stays where it was. Until then, reading such a board returns it as
absent, so its leftover pins never show as the board. Changes to the board list are serialised per user,
and a delete waits for a save of the same board that is in progress. The locks
live under the app's storage root, so they serialise every process that shares
that filesystem (one host, or containers sharing an EFS app storage mount) and
no further. A runtime that provides no app storage falls back to the current
directory, where the locks are local to one container.

## Canvas-Owned vs Provider-Owned Refs

A pin's `object_ref` is always passed to an owner resolver.

- **Canvas-owned** (`cnv:`) — canvas owns the board and canvas-hosted object
  grammar.
- **Provider-owned** (for example `conv:`, `conv:fi:`, `mem:`, `task:`, or
  `acme:`) — canvas treats the ref as opaque and asks the owner resolver or
  named-service provider for metadata/actions.

The resolver router may privately choose a resolver from the full
`object_ref`, but canvas cards and canvas UI do not parse provider URI grammar.
`conv:` is owned by chat/conversation, `conv:fi:` by the ReAct artifact layer,
`mem:` by memory, and so on.

See [Namespace Services](../../namespace-services/README.md) for the
provider/consumer contract behind foreign refs.

## Pin Shape

Some legacy provider fields still use `logical_path`/`storage_ref` in places.
The SDK-level contract should converge on `object_ref`; the old field names are
compatibility aliases for the same canonical resolver URI.

```json
{
  "id": "conv:fi:conv_123.turn_2026-06-07-12-59-27-283.files/problem_statement.md",
  "kind": "file",
  "object_ref": "conv:fi:conv_123.turn_2026-06-07-12-59-27-283.files/problem_statement.md",
  "logical_path": "conv:fi:conv_123.turn_2026-06-07-12-59-27-283.files/problem_statement.md",
  "title": "problem_statement.md",
  "mime": "text/markdown",
  "display_cache": {
    "title": "problem_statement.md",
    "mime": "text/markdown",
    "summary": "Short display preview, if known."
  },
  "rect": {"x": 360, "y": 120, "w": 260, "h": 120},
  "placement": "placed"
}
```

For resolver-backed objects, the card id should be the canonical object ref.
This makes duplicate prevention deterministic:

- dragging the same `acme:ticket:<id>` again updates/restores the existing pin;
- dragging the same `conv:fi:` again updates/restores the existing pin;
- dragging the same `mem:record:<id>` again updates/restores the existing pin;
- dragging the same `repo:` or `conv:so:` ref again updates/restores the existing pin.

Canvas-owned objects are the exception because the user creates a new object
first. Their ids are minted by the canvas-owned object host:

```text
cnv:.../ut_2026-06-07-13-20-10_a1b2  user text
cnv:.../ua_2026-06-07-13-20-10_a1b2  user attachment
cnv:.../at_2026-06-07-13-20-10_a1b2  assistant text
```

Canvas-owned storage uses `cnv:` refs, so the canvas subsystem owns the board
and canvas-object namespace.

Object-reference cards are not files unless the object itself is a file. Their
flyout should show the object URI, root namespace, object kind/subnamespace, and
cached preview/summary. The UI should expose a copy affordance for the
canonical object URI so users can inspect or report exactly which external
object is pinned.

## Board Operations

These operations belong to the canvas board, not to resolvers:

```text
move card
resize card
select card
multi-select cards
share selected/multi-selected cards as canvas focus
drag card to chat as the proxied object context
drag card to bin
restore card from bin
clean bin
drop an external object onto the board
edit canvas-owned text
edit card description
add card comment
```

The three text operations (canvas-owned text, description, comment) edit in
place through a shared markdown editor; see the board UI affordances in
[Canvas Module Guide](./canvas-module-guide-README.md).

All cards are draggable and droppable as board objects. Resolver registration
must not decide whether a card can be moved, resized, selected, dropped into
chat, or dropped into the bin.

The resolver only decides what can be done with the underlying object.

When a card is dragged out of the board to another scene surface, the board is
the source surface for a normal context drag. It must publish the canonical
context-pin payload to the host scene:

```json
{
  "type": "kdcube-context-drag-start",
  "source_surface_ref": "app.pinboard",
  "contexts": [
    {
      "ref": "mem:record:mem_2026_06_16_...",
      "kind": "object.ref",
      "label": "For KDCube responsibility..."
    }
  ]
}
```

The card's proxied object ref stays intact. Dropping that card on chat attaches
the context, dropping it on another board pins it, and dropping it on an owning
surface asks the namespace provider for the default open effect. Canvas does
not parse task/memory/provider semantics for those drops.

## Resolver Operations

Resolver actions are derived from functions available on the registered
resolver. There should not be a separately maintained static `actions` list.

Conceptually:

```python
class CanvasObjectResolver:
    namespace = "fi"

    async def describe(self, ctx, ref): ...
    async def preview(self, ctx, ref): ...
    async def open(self, ctx, ref, request): ...
    async def download(self, ctx, ref, request): ...
    async def rehost(self, ctx, ref, target): ...
```

If a resolver implements `download`, the UI can show download. If it does not,
download is hidden. Same for `open`, `preview`, and `rehost`.

The host exposes the operation as:

```text
object_action({object_ref, action, card_id?, canvas_id?, canvas_name?, mime?})
current compatible alias: canvas_object_action
```

The operation passes the full `object_ref` into the resolver registry. The
registry selects the owner resolver from registered ownership and the owner
resolver interprets the URI. The UI may ask for `capabilities`, but it should
not hardcode object behavior. Capabilities are live resolver facts, not canvas
card metadata.

Recommended operation meanings:

| Operation | Meaning | Typical result |
|---|---|---|
| `describe(ref)` | Return stable metadata for display cache | title, mime, size, summary, icon hint |
| `preview(ref)` | Return bounded renderable preview | text excerpt, image preview URL, object summary |
| `open(ref, request)` | Ask owning subsystem to focus/open the object | UI event, status, or unavailable result |
| `download(ref, request)` | Materialize downloadable bytes | cookie-authenticated URL that streams bytes, or legacy inline fallback |
| `rehost(ref, target)` | Copy bytes/object into another subsystem | new target-owned ref |

`download` is not a property stored on the pin. For a ReAct artifact, the flow
is:

```text
canvas card has object_ref=conv:fi:...
user clicks Download
canvas server calls fi resolver download(ref)
fi resolver returns download_url
browser GETs download_url with its existing session cookie
server streams bytes
```

For a provider attachment target, the flow is:

```text
canvas/chat source has object_ref=conv:fi:...
user drops it on provider attachments
provider subsystem calls fi resolver rehost(ref, target=acme:ticket:<id>)
provider subsystem writes provider-owned bytes and returns acme:... attachment ref
```

The resulting provider attachment is not a canvas link. It is a new provider-owned
object.

## Ownership Rules

The card owns:

- `rect`;
- `placement`;
- selected/focused state;
- board comments;
- board description;
- display cache;
- timestamps for canvas revisioning;
- suggestion/bin state.

The source subsystem owns:

- object bytes;
- object schema;
- object permissions;
- object lifecycle;
- exact object preview/download/open behavior;
- rehost rules.

This split matters for collaboration. An assistant may suggest new cards,
suggest content edits for canvas-owned text, or suggest description/comment
updates on proxy cards. It should not mutate the underlying object through the
canvas unless it calls that object's own subsystem tool, such as provider tools for
`acme:` objects.

## Unknown Refs

Unknown refs are still valid pins. They should render as unresolved proxy
cards:

```json
{
  "kind": "object.ref",
  "object_ref": "abc:some/external/object",
  "display_cache": {
    "title": "abc:some/external/object"
  }
}
```

The board can move, resize, focus, comment, and delete the card. Object-level
actions are hidden until a resolver for `abc:` is registered.

## Namespace Resolver Contract

For namespace-owned refs, canvas is only the proxy host. The resolver/provider
owns object semantics:

```text
Canvas.card.object_ref
  -> namespace resolver capabilities for that exact ref
  -> canvas renders buttons from capabilities
  -> user clicks a button
  -> canvas calls object_action({object_ref, action, ...})
  -> resolver/provider executes action against that same object_ref
```

Resolvers must make capabilities specific to the full URI, not only the
namespace. A namespace can contain subnamespaces and object kinds:

```text
task:issue:<issue_id>                         -> issue object actions
task:issue:attachment:<issue_id>/attachments/... -> attachment object actions
```

The provider decides that the first ref can open the issue editor while the
second can download bytes or open the parent issue focused on the attachment.
Canvas does not infer this from `task`; it only forwards the full ref and renders
the returned capabilities.

## Pin Search And Indexing

A board can be searched. Search is hybrid — semantic + lexical + recency, fused
with reciprocal rank fusion — the same family used for tasks and memories, over a
per-user SQLite + vector index (`solutions/canvas/search`, on top of the generic
[hybrid index](../index/hybrid-index-README.md)).

Two rules shape it, both following from "a pin is a proxy":

- **Index on update, not on search.** The index is (re)built when a board changes
  (pin add / edit / remove / board delete), not per query. Searches are frequent and
  must not rebuild; updates are rare and pay the embedder once. (A one-time lazy
  build runs on search if a board was never indexed — self-heal, cheap thereafter.)
- **Index the card-level snapshot, not the source object.** A pin proxies an object
  in another subsystem that may be unversioned, and we don't observe when its source
  data changes. So the searchable material is exactly what the card holds — label /
  title / description / comments / kind / ref — captured at pin/update time. The
  index never re-fetches the source object; it reflects the card and changes only
  when the card changes.

Indexing is serialized per user with the runtime's observed file lock (see
[Synchronization Mechanisms](../../../service/synch-mechanisms/critical-section-README.md)),
so concurrent canvas updates can't corrupt the index.

`canvas_search` is read-only: it does not sync or re-embed pins, it searches the
already-built index and embeds only the *query*. The query embed is economically
gated — when the budget guard denies (or the query is trivial), search degrades to
lexical + recency and costs no embed call. Write-side embedding (on update) is never
gated; the board always stays indexed.

The mechanism is generic — `CanvasPinSearch`, usable by any bundle that mounts the
canvas, not one bundle's service. Filters: one board or all of a user's boards, and
optional `kinds` / `namespaces`. See
[Pin Integration → Pin Search](./pin-integration-README.md#pin-search) for the wiring.

For the full contract — the **exact card fields that get indexed** (`card_text`), the
vector backends and their files (`pins.index.sqlite` / `pins.index.faiss`), the
config knob, and the observability logs — see
[Pin Search Operations](./search-operations-README.md).

## Error Handling

Resolver failures should not remove pins. A failed `preview`, `open`,
`download`, or `rehost` returns a bounded status:

```json
{
  "ok": false,
  "error": "resolver_unavailable",
  "namespace": "fi",
  "object_ref": "conv:fi:...",
  "message": "File resolver is not available in this bundle."
}
```

The UI may show this on the card or in a toast, but the card remains in the
canvas revision. Pins are durable user context, even when the resolver is
temporarily unavailable.
