---
id: repo:kdcube-ai-app/app/ai-app/docs/runtime/harness/timeline/conversation-retention-README.md
title: "Conversation Retention: Hot Index and Cold Tier"
summary: "Conversation index rows older than the hot window move to a verified cold tier in bundle storage, embeddings included; date-filtered reads reach them by time, and explicit deletions remove a scope from both tiers with an audit row."
tags: ["runtime", "conversation", "retention", "storage", "postgres"]
updated_at: 2027-01-02
keywords: ["conv_messages", "cold tier", "hot_days", "conv_archive_batches", "conv_archive_deletions", "conv_archive_deletion_objects", "attachments", "ConversationRetention", "ConversationColdArchive", "conversation-archive", "conversation delete", "conversation-deletion-resume", "conversation_turn_running", "deletion epoch"]
see_also:
  - repo:kdcube-ai-app/app/ai-app/docs/runtime/harness/timeline/conversation-artifacts-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/hosting/files-storage-system-README.md
---

# Conversation Retention: Hot Index and Cold Tier

## Why it exists

Every message an app records becomes a row in `conv_messages`: its text, its
embedding and its tags. Without retention the table grows for as long as the
project lives, and its vector and text indexes grow with it. Retention keeps
the recent window in PostgreSQL, where search ranks it, and moves older rows
to bundle storage, where they cost little and are still readable by date. The
embeddings move with them: they cost money to compute and stay on record.

## What lives where

- **Hot index:** `conv_messages` rows newer than the hot window. Every read
  works as before.
- **Message bodies:** unchanged. `ConversationStore` already keeps each body
  in bundle storage; a row's `hosted_uri` still resolves after the row moves.
- **Cold tier:** whole index rows, embedding and artifact edges included, as
  gzip JSONL parts in bundle storage, organized like the conversation store
  itself: one folder per user, one per conversation inside it, then the UTC
  day:

      cb/tenants/{tenant}/projects/{project}/conversation/{user}/{conversation}/...                      (bodies)
      cb/tenants/{tenant}/projects/{project}/conversation-cold/{user}/{conversation}/{yyyy}/{mm}/{dd}/{batch_id}.jsonl.gz
      cb/tenants/{tenant}/projects/{project}/conversation-cold/{user}/{conversation}/{yyyy}/{mm}/{dd}/{batch_id}.manifest.json

  Users, the projects they join and the agents they talk to have no bound,
  so a part never mixes users or conversations: one user's archive is one
  folder, and one conversation's archive is one folder inside it. A slash in
  an id is escaped, so an id never adds a folder. Parts written before this
  layout sit directly under `conversation-cold/{yyyy}/{mm}/{dd}/` and stay
  readable: the batch ledger records every part's own location. Each archive
  run moves them to the new layout: a legacy part is read and verified,
  rewritten as one verified part per user and conversation, retired in the
  transaction that records the new parts, and then removed.

  A manifest carries the row count, the row ids, the time range and the
  sha256 of its part.

## How rows move

`ConversationRetention.archive_before(cutoff)` (SDK,
`context/vector/conv_retention.py`) takes the oldest rows before the cutoff in
batches, writes each day's part and manifest, reads the part back and checks
it against the manifest, and only then deletes those rows in the same
transaction that marks the batch `pruned` in `conv_archive_batches`. A failed
check deletes nothing and records the error on the batch. A run that stops
anywhere resumes from the ledger on the next run.

The built-in admin bundle runs it daily as the system cron
`conversation-archive` (02:20 UTC, one instance per tenant and project). It is
on by default: rows past the hot window move to the cold tier on the next
nightly run. The assembly property `routines.conversation_store.archive_enabled:
false` turns it off. The window is `routines.conversation_store.hot_days`
(default 14).

## How reads reach the cold tier

A read with an explicit date range whose start is older than the archive
watermark (the newest archived message time) also reads the cold days in that
range. `ConvIndex.fetch_turn_catalog`, which serves temporal conversation
search, appends cold turns by time, without ranking and without ordinals,
marked `"storage": "cold"`.

Topic search (the hybrid path, a query plus a date filter) reads them too.
`ConvIndex.search_cold_turns` takes the lower bound of the search's
`timestamp_filters` (`>` or `>=`; without one it reads nothing), reads the cold
records in that range under the hot index's scope rules (user, conversation
when scoped, bundle, agent, roles, any of the target's tags, TTL, recovery
sessions excluded) and ranks them by the share of the query's content terms
each text contains, one row per turn. `search_context` fuses that list as a
fourth rank arm, weighted like the lexical arms; an archived turn has no hot
arm. Every hit carries `storage` (`"hot"` or `"cold"`) as the backend read it,
through `run_conversation_search` to the ingress `ConversationSearchHit` and
the TypeScript `ConversationSearchHit`. The cold arm has no semantic or
trigram ranking, so a cold hit ranks by its term share and the recency lift.

Opening and listing conversations reach the cold tier too, within their own
rolling window (`days`, 365 for the conversation browser; a conversation older
than the window is neither listed nor opened, hot or cold):

- `list_user_conversations` still lists a conversation whose messages were all
  archived, after every conversation with hot messages, and takes a
  conversation's start from its archived messages when they are older.
- `get_conversation_turn_ids_from_tags`, which opens a conversation, returns
  its archived turns before its hot ones, so every turn and its stored body
  appear.
- `fetch_recent` with a `conversation_id` continues newest-first into the
  conversation's archived messages when the hot rows do not fill the limit.
  Archived rows are older than the hot window, so this matters only for a
  caller whose `days` exceeds it (the browser passes 365; the default is 30).
- `fetch_message_page` with a `conversation_id` does the same on its keyset:
  once the hot rows run out, the conversation's archived messages continue
  newest-first strictly before the cursor's `(ts, id)`, each marked
  `"storage": "cold"`, so a cold search match can be opened.

These reads use `conv_archive_conversations`, written in the same transaction
as each batch's ledger row: one row per conversation scope in a batch, with its
time range and every conversation start with its own expiry (a scope can mix
TTLs, so a start that has expired is never listed). Listing reads only that
table; opening reads only the parts that hold the conversation. A batch
archived before the table, or before its per-start expiry, existed is indexed
by the next archive run.

Cross-conversation reads without a date range serve the hot index only.

## Expiring one application's old messages

The deployment assembly can opt in to an age limit for one exact bundle ID.
The same nightly job runs it after the 02:20 UTC archive pass. If archiving
is disabled, the expiry policy can still cover messages in both tiers.

```yaml
routines:
  conversation_store:
    message_expiry:
      bundle_id: "example@1-0"
      keep_days: 365
      max_days: 2
      mode: count
```

In this example, the job measures messages strictly older than 365 days.
The oldest eligible UTC day opens the window. At most two UTC days' worth
of messages are selected per night, bounded by the age cutoff. The age
limit uses the timestamp in the message record. Both modes leave conversations
with an open deletion to the retry worker, so those conversations cannot hold
back the next eligible day. Count mode reports the hot and cold records,
planned body objects and the number of skipped conversations. It writes no
ledgers and removes no data. An omitted `mode` also counts. Use `mode: delete`
after checking the count and the release of all workers that run the two jobs.

The live pass shares the archive lock and takes the ordinary conversation
lock for each conversation. It yields to foreground work. Each deletion
records the app and both UTC boundaries. Its retry uses those boundaries
regardless of the current time. Age deletion removes matching rows and
their stored bodies, except bodies shared by surviving records of the
conversation. The body check may read other archive parts of the affected
conversation. The deletion rewrites a mixed archive part and commits the
old files to the deletion ledger in the same transaction that retires it.
The old files are removed from storage before the deletion completes. If no
message of the conversation remains in either tier, its attachments are
listed and removed through the same ledger. A message from any app keeps
the attachments in place. The job checks both tiers again after listing.
When a file was written within ten minutes and the conversation is still
empty, the job defers attachment cleanup and leaves the conversation open
for the upload's message to arrive. The same deletion retries even after
its last message is gone. Once the attachments are planned, this
conversation stays closed to new turns until the files are accounted for.

Omit `message_expiry` to stop starting new passes. Already recorded
deletions still resume. A pending deletion that has been open for 24 hours
appears in an aggregate warning when expiry skips it. The retry worker also
warns about overdue age deletions while the policy is off. Before rolling
back to a version without age deletion, disable the policy and let the
existing age deletions finish.

## Deleting a scope

`ConversationRetention.delete_messages(actor, user_id, conversation_id,
bundle_id, tags_all, reason)` removes the matching hot rows, their cold
records and the stored bodies of both. It reads only the cold parts the
conversation index lists for that conversation, never the whole cold tier;
when part of a part stays (a project filter, or a legacy day part shared with
other conversations), what stays is rewritten as new verified parts, one per
user and conversation. Apps pass their `ConversationStore` through
`ConvIndex.retention(store=...)` so the bodies go too. Every deletion is a row
in `conv_archive_deletions`, written before anything is deleted with the
actor, the time and the scope, and finished `completed` with its counts or
`failed` with the error. Bodies are deleted before the records that point at
them, so running a failed deletion again finds every body it left behind.

### Every stored object, with proof

Each stored object a deletion removes, a message body or an attachment, is a
row of `conv_archive_deletion_objects`: the deletion id, the key (a storage
path, or a body's hosted URI), its kind, its size when the listing gave it,
its sha256 when known, its state and when it was last marked.

- **Planned first.** All of a deletion's objects are written `planned` before
  the first is deleted.
- **Marked one by one.** Each ends `deleted`, or `absent` when it was already
  gone.
- **`absent` is the store's own answer.** When the store does not answer, the
  object stays planned.
- **Completed only when nothing is planned.** A deletion with a planned object
  left stays `failed`, and the conversation stays hidden and frozen.
- **A rerun finishes the rest.** It first deletes the objects an earlier
  unfinished deletion of the conversation planned, under that deletion's id.
  Only then does it plan its own, so the earlier row closes as `finished by
  <deletion_id>` with every object accounted for.

**Which attachments a deletion takes.** Attachments live in the
conversation's folder,
`cb/tenants/{tenant}/projects/{project}/attachments/{user_or_fp}/{conversation_id}/{turn_id}/`,
or, for files written by earlier store versions, in
`attachments/{registered,anonymous,privileged,paid}/{user_or_fp}/{conversation_id}/`.
`delete_messages(..., storage_owner=...)` names the folder's owner (the
fingerprint for an anonymous user; the user id when not given), and the
tenant and project come from the retention's own storage root. Nothing outside
those folders is ever planned.

- **A filtered deletion** (tags, one app or a list of apps) takes the
  attachments its matching messages name. No index row holds an attachment's
  key: the turn log's body, and the timeline's, name each hosted file in
  their blocks (`meta.key`, `meta.hosted_uri`, or a tool result's JSON text).
  So each matching body is read once, before anything is deleted, and every
  key it names inside the folder is planned. A turn log carries no project
  tags, so a tag-filtered deletion matches no turn log and takes no
  attachment.
- **A whole-conversation deletion** also lists the folders (five listings),
  which takes the files no message names. For example, the upload ingress
  stored before ReAct copied it, or the files of a turn that failed before its
  turn log. A deletion is whole when it has no filter, or when its app filter
  leaves no message of the conversation outside it: no hot row and no archived
  record with another app id or none, read from the two indexes. The user's
  delete route passes every app of the project, so it is whole for a
  conversation of those apps. The result says which (`whole_conversation`).
- **`ConversationStore.delete_conversation`** sweeps the conversation's
  `conversation/`, `attachments/` and `executions/` folders without a ledger.
  `ContextRAGClient.delete_conversation` hands it to `delete_messages` as
  `sweep`, which runs it last, only for a whole deletion, so it finds no
  attachment the ledger did not take (executions are not ledger objects). It
  is part of the deletion: when a file could not be deleted, the deletion ends
  `failed`, stays open and is finished like any other. After a deletion that leaves other apps' messages, it does
  not run: those apps' bodies and attachments stay.

**Staged uploads are not in the ledger.** A file staged between upload and use
(`sdk/integrations/file_staging.py`) is not a conversation object: it lives
under `kdcube-integration-staging/`, outside every conversation folder, and
expires by its TTL
([hosting](../../../sdk/solutions/hosting/hosting-README.md), "Storage and
lifecycle").

**Server cost.**
- Nothing per agent per minute.
- Nothing per user in steady state.
- Nothing per change.
- Per piece of work: one ledger row per stored object, one listing of the
  conversation's folder per unfiltered deletion, and one read per matching
  message body.

## Deleting a conversation

A person deletes a conversation with
`DELETE /api/cb/conversations/{tenant}/{project}/{conversation_id}`. The
deletion ledger is what the rest of the platform reads to know a conversation
is going away: an **open** deletion is a whole-conversation row (no `tags_all`)
in state `started` or `failed`.

| Situation | Answer |
| --- | --- |
| A turn of the conversation is running | `409 conversation_turn_running`: the delete holds the processor's conversation lock, so it waits for no turn and interrupts none. Delete after the answer. |
| The conversation is already being deleted (another request, or the resume job) | `409 conversation_delete_in_progress`. |
| Deleted | `200` with the counts; the conversation's status event says `deleted`. |
| Recorded but not finished (for example the cold tier failed midway) | `202 {"status": "accepted", "deletion_id": ...}`: the conversation is already gone for the person, and its data is removed automatically. |

While a deletion is open the conversation is **hidden and frozen**: it is left
out of the conversation list, search and feedback listings, every read by its
id answers `404`, and no agent turn or capability change can start in it
(Connection Hub's registry check reports no such conversation). Deleting it
again finishes the open deletion, even when no messages are left.

A message already queued for the conversation is **dropped** with a
`conversation_deleted` error when it was sent before the deletion finished,
including one sent from another tab while the deletion ran; it is never run as
a new conversation. A message sent after the deletion finished starts a new
conversation under that id, which shares nothing with the deleted one: its
agent permissions start from the Agent Card defaults, because the deletion
epoch (the start of its latest completed deletion) changed.

The admin app's system cron `conversation-deletion-resume` runs every ten
minutes, independent of the archive switch. It runs each open deletion again
with the scope recorded on its latest row, oldest first, holding the
conversation's lock; it skips a conversation whose lock is held, takes the
retention lock only when it is free (a deletion a person waits for goes
first), stops when the cold tier is unavailable, and logs a warning after five
failed attempts. A completed whole-conversation deletion closes the earlier
open rows of that conversation it covered (`finished by <deletion_id>`).

Reads and deletions follow the ledger: only batches it records as `pruned`
are cold data. A part left in storage by an interrupted archive or
retirement is never read.
