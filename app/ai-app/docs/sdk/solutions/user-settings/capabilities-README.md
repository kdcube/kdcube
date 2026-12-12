---
id: repo:kdcube-ai-app/app/ai-app/docs/sdk/solutions/user-settings/capabilities-README.md
title: "Agent Capability Control And Selection"
summary: "How descriptor authority defines the capability ceiling, Agent Card selections define user defaults, and conversations choose within that live range."
status: current
tags: ["sdk", "solutions", "capabilities", "agent-selection", "control-card", "connection-hub", "picker", "widget"]
updated_at: 2026-11-26
keywords:
  [
    "agent_capabilities",
    "agent_selection_update",
    "agent capability Control Card",
    "Agent Card defaults",
    "conversation capability selection",
    "capability projection",
    "allowed_selected",
    "allowed_unselected",
    "not_allowed",
    "capability picker",
    "descriptor capability authority",
    "application resource",
    "conversation targets",
  ]
see_also:
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/solutions/connections/delegated-cards/delegated-cards-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/solutions/user-settings/user-settings-solution-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/agents/react/how/how-to-construct-react-agent-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/configuration/bundles-descriptor-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/solutions/conversation/search-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/solutions/connections/delegated-accounts/delegated-accounts-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/namespace-services/providers-README.md
  - https://github.com/elenaviter/app-ecosystem/blob/main/docs/connection-hub/package/delegated-cards.md
  - https://github.com/elenaviter/app-ecosystem/blob/main/docs/connection-hub/testing/end-to-end-acceptance.md#resident-agent-control-card-agent-card-and-conversation-projection
---
# Agent Capability Control And Selection

An application descriptor says what one hosted agent may use. KDCube turns
that declaration into a live Connection Hub boundary, lets each user save
Agent Card defaults inside it, and lets each conversation choose independently
inside the same boundary. The same effective projection governs the picker and
the next agent turn.

This page owns the KDCube capability-projection and picker contract. Connection
Hub owns Card persistence, revisioning, composition, drift, enforcement, and
the administrator Card workflow; an administrator's Control edit lives only in
the Card Connection Hub stores. The canonical Card
contract is
[Delegated Access Cards](https://github.com/elenaviter/app-ecosystem/blob/main/docs/connection-hub/package/delegated-cards.md),
and the complete administrator/user/conversation/Slack verification is
[Connection Hub End-To-End Acceptance](https://github.com/elenaviter/app-ecosystem/blob/main/docs/connection-hub/testing/end-to-end-acceptance.md#resident-agent-control-card-agent-card-and-conversation-projection).

## One authority ceiling, two selections

```text
APP + AGENT DESCRIPTOR
  capability_authority                  executable ceiling
  capability_metadata                   labels, descriptions, presentation
  delegated_catalog operation grants    service-operation -> grant vocabulary
              |
              v  agent_capability.publish (the app's deployment)
STABLE CREDENTIALLESS CONTROL CARD, ONE PER AGENT
  exact resource urn:kdcube:app:<tenant>:<project>:<app>:<agent>
  held by the application, shared by every user of the agent
  current descriptor authority; composition = AND
              |
              | linked when the user's stable Agent Card is created
              | (agent_capability.sync reads it, never writes it)
              v
STABLE AGENT CARD
  positive defaults explicitly selected for this user and agent
  editable in the Agent Card picker or Connection Hub
              |
              v  copied as the initial value for a new conversation
CONVERSATION SELECTION
  positive selection stored for this conversation
  picker may choose any current Control-allowed capability
              |
              v  intersect with current Control on every read and turn
EFFECTIVE PROJECTION
  current Control ∩ conversation selection
              |
              +-- runtime tool/skill/service/target exposure
              +-- picker state for the same catalog rows
```

`agent_capability.sync` reads the current shared Control Card and resolves the
user's Agent Card; it never writes the Control. When the Hub answers that the
agent's descriptor revision is not published yet, the runtime may publish the
descriptor Control itself, seeded with the descriptor's defaults, but only
when its descriptor is the props authority's. The descriptor's tools and MCP
entries come from the capability catalog, which a turn builds from the props
of the instance that runs it; an instance that started before a reload still
holds the older props and code. So the runtime publishes only when the app
generation its entrypoint was loaded at is still the app's current one (the
deployment's shared resource signature; a reload is a new generation even when
only code changed), and when the catalog rebuilt from this runtime's props and
from the authority's gives the same descriptor revision: an older instance
never overwrites a newer Control. On
the first materialized read for a conversation, KDCube stores the Agent Card
selection as both provenance and the conversation's initial selection. The
Agent Card is a default, not a second ceiling: that conversation can later
select any capability permitted by the current Control Card, including one
that was not selected on the Agent Card when the conversation started.

The internal synchronization operation carries two separate values.
`descriptor_payload.capability_defaults` is the descriptor-owned Control Card
preset; `selected_capabilities` is the user's current Agent Card selection.
The defaults are part of the descriptor revision, so changing only the default
model or instruction still revises and rematerializes the Control Card. An
existing Agent Card keeps an explicit user choice and ordinary deselections;
synchronization fills a singleton model or instruction from the current
default only while that selection holds no value, and never overwrites a
chosen value. An explicit selection replacement does not fill during that
replacement; a later synchronization fills a singleton left empty.

On every read and turn, KDCube intersects the current Control authority with
the stored conversation selection. A Control removal closes access
immediately. A genuinely new Control capability becomes selectable but stays
off until the user selects it; neither an Agent Card nor an existing
conversation grows implicitly. A temporarily removed capability is different:
its saved user selection remains durable while it is unavailable and becomes
effective again if the administrator restores it. The runtime translates the
effective projection into its existing internal disabled-map adapter and
narrows the tool config, skill config, named-service dispatcher, conversation
targets, resource operations, resource families, and subagent installation.
The adapter is not another authority source.

For example, a conversation created while user-configured MCPs were permitted
may retain that older selection as history. If today's descriptor removes the
custom-MCP resource family, the current Control intersection removes those
tools from the turn and the operation boundary denies a direct attempt. The
older conversation cannot preserve yesterday's authority. Its stored choice
is retained as provenance, however, so restoring the same family makes that
choice effective again. A conversation that had the family deselected remains
deselected.

Platform system tools are outside this user-selectable boundary. Every
descriptor capability is inside it. If the current Control authority or the
required conversation selection cannot be resolved, selectable capabilities
close for the turn; preference-store availability never widens that result.

## Conversation choices are enforced in Connection Hub

KDCube applies a conversation's selection to what the model is shown. The
same selection is also kept in Connection Hub, as that conversation's
**slice** of the Agent Card, so a governed call made in the conversation is
checked against `slice ∩ Agent Card ∩ Control` at the operation boundary, not
only hidden from the model. See
[Delegated Access Cards, conversation slices](https://github.com/elenaviter/app-ecosystem/blob/main/docs/connection-hub/package/delegated-cards.md#conversation-slices).

- **Turn token.** At turn start the runtime asks Connection Hub, with the
  Agent Card bearer, for a token naming the conversation and turn
  (`agent_capability.turn`). Every governed call of the turn presents it
  beside the Card bearer. The token is not a bearer of its own; it lives about
  ten minutes, is renewed only while the processor still runs that turn, and
  never past a two-hour cap.
- **Seeding.** A conversation's slice is created once, from the Agent Card's
  defaults within the current Control, after Connection Hub checks in KDCube's
  conversation registry that the signed-in user owns the conversation in this
  application. A picker change before the first turn seeds it the same way.
  A conversation with no slice yet, including one that existed before slices
  were introduced, starts from the Card defaults; a permission it had turned
  on beyond them is ticked again in its picker.
- **Picker.** A picker change writes KDCube's selection and the slice; it
  applies from the next call. While the agent's permissions are being updated
  the write answers `agent_authority_updating` and is retried.
- **Consent in a conversation** adds the granted permission to that
  conversation's slice and to the Agent Card defaults in one Card transaction:
  it works in this conversation at once and is the default for new ones; other
  existing conversations do not get it.
- **Calls outside a conversation.** A call with no turn token, such as an
  automation run, uses the Agent Card's defaults, never every permission the
  Card was ever granted. Automation runs always start in a new job
  conversation of their own and request no turn token.
- **A deleted conversation's id used again** never inherits the deleted
  conversation's slice: the slice records the conversation's deletion epoch
  (the start of its latest completed deletion, 0 when never deleted), the
  runtime names the current epoch with each token request and picker write,
  and a different epoch seeds the slice again from the Card defaults. A
  conversation being deleted gets no token and no picker write
  ([Conversation Retention](../../../runtime/harness/timeline/conversation-retention-README.md#deleting-a-conversation)).

### Agent Card defaults and granted permissions

The Agent Card holds two things for the user: its **defaults** (the positive
selection new conversations and automation runs start from) and its
**grants** (every permission the user has given the agent, which the
conversations choose within). Saving the Agent Card in its editor or the
full-page picker changes the defaults and keeps what was granted, so a
conversation that chose a permission keeps it after the user unticks it on
the Card. **Save and revoke unticked** in the Connection Hub editor also
withdraws every unticked permission from the grants: every conversation of
that agent loses it at once.

## Authority is data, presentation is metadata

The producer sends structurally separate fields:

- `capability_authority` contains only stable capability identities grouped by
  family;
- `capability_metadata` contains bounded display material such as titles and
  descriptions;
- standard `resource_grants`, `resource_operations`, and
  `named_service_operations` carry Connection Hub enforcement authority.

`tool_traits`, ANNOUNCE text, labels, descriptions, connected-account status,
and other presentation details do not become constraints merely because the
picker displays them. Conversely, a label cannot make a capability callable.
The descriptor revision evidence covers the authority independently of its
presentation.

For named services, the producer reads the operation and its grants directly
from the owning app's
`config.delegated_catalog.named_service_namespaces.*.tools` declaration. That
is the operation-to-grant map used by Connection Hub; there is no second map in
the picker or runtime.

## Picker authority and selection states

Each selectable row has exactly one authority state:

| State | Meaning | Picker behavior | Runtime behavior |
| --- | --- | --- | --- |
| `allowed_selected` | The current Control Card permits it and the current scope selects it. | Checked and mutable. The scope label distinguishes an Agent Card default from a conversation choice. | Exposed in the current scope. |
| `allowed_unselected` | The current Control Card permits it, but the current scope does not select it. | Unchecked and mutable. | Not exposed until selected in the current scope. |
| `not_allowed` | It appears in the live descriptive catalog but is outside the current Control authority, or the projection is unavailable. | Unchecked, disabled, and labeled **Not permitted**; expandable details remain readable. | Not exposed. |

Picker provenance distinguishes an Agent Card default from a choice overridden
for one conversation. That provenance is explanatory state, not authority and
not a lock. Every `allowed_selected` and `allowed_unselected` row remains
mutable in the scope being edited. Only `not_allowed` is immutable.

The picker names that provenance in user terms:

- **Current default** means the Agent Card's persisted selection.
- **New default** means the unsaved Agent Card draft differs from that
  persisted selection.
- **Starting value** means this conversation still uses the selection copied
  from the Agent Card revision recorded when the conversation was created.
- **This conversation** means this conversation's draft or saved selection
  differs from that starting value.

These labels explain where a value came from. They do not make a permitted
row read-only.

**Needs approval** marks a permitted operation the Agent Card does not hold
yet. `allowed_unselected` says only that the selection leaves an operation out,
and the Card may still hold its grant (a defaults Save never removes grants).
So the mark comes from Connection Hub's `card_uncovered`, which names each such
operation with the resource whose Card grant would cover it:

- The capabilities read sets `needs_card_approval: true` and `card_resource` on
  that row, and `agent_card_client_id` on the inventory.
- A not-permitted row never carries the mark: only an administrator can enable
  it.
- A Save that turned one of these rows on opens the Agent Card consent for it
  once the save lands (`cardApprovalsTurnedOn`, `cardApprovalConsentOpen`):
  - a named-service operation or action opens as its `namespace` and
    `operation`;
  - an MCP tool of a delegated server opens as that server resource's
    `outer_operation`, which the approval adds to the operations the Card holds
    on it.

  The consent names one row, named-service operations first; the others keep
  their mark until they are approved.
- The read also marks resource operations (`resource_operations`), but the
  picker shows no row for them, so it promises no consent for them.
- Until it is approved, a call on the operation raises the chat's grant banner,
  as before.

The unscoped served picker edits Agent Card defaults and names that state in
the surface. Saving replaces the positive Agent Card selection within the
Control ceiling. A picker opened from chat carries the current conversation id
and changes only that conversation. Every open fetches its own scope; while
that request is pending, the picker shows loading rather than presenting a
cached Agent Card or another conversation as current.

The served picker (the scene window `sdk.agent.capabilities`) learns its scope
from the `capabilities.open` command:

- It listens for the command from the moment its module loads, before its
  config handshake (`createCapabilitiesOpenInbox`), and announces
  `kdcube.surface.ready` (`announceCapabilitiesReady`). A scene that declares
  message readiness for the window holds the command until then.
- Until it knows the scope it shows loading and loads nothing. A window opened
  without a command (from the dock) shows the Agent Card defaults after a
  short wait.
- A later open (another conversation, or Open Capabilities again) reloads under
  the new scope, with loading shown meanwhile.

The first materialized conversation snapshot stores both its finite positive
starting value and the exact Agent Card revision that supplied it. The picker
displays that revision as provenance. Later Agent Card edits change defaults
for future conversations, not this conversation. Current Control revisions
still govern the live range: removals deny immediately and additions become
available for explicit selection.

When an Agent Card still selects an identity that a later Control revision no
longer declares, the picker retains and displays that saved identity under
**Missing from Control Card**. It is unavailable and excluded from the
effective projection, but it is not silently erased from the durable user
choice.

Selecting one operation selects only that operation. Sharing a claim with a
sibling operation does not select the sibling visually or operationally. A
parent row that is not allowed also makes its nested rows not allowed.

The descriptor can offer these user-selectable families:

| Family | Selection unit | Effect when absent from the projection |
| --- | --- | --- |
| Python tools | group or individual tool | Removed from the turn's tool config. |
| MCP | server or listed tool | Removed from the MCP tool config. |
| Named services | namespace or operation/action | Removed from the roster or rejected before provider dispatch. |
| App resources | resource or operation | Rejected at the governed resource operation boundary. |
| Skills | concrete skill id | Removed from every skill consumer. |
| Conversation targets | exact application resource | Rejected before conversation storage is read. |
| Delegated resource families | family id | Not projected to the resident caller; every resource the family admits (for example the user's own MCP connectors) is disabled for that conversation. The picker shows each family under **Your connected resources**. |
| Subagents | one `enabled` capability | Spawner, tool, and guidance are not installed. |

A named service switched off for the conversation leaves the agent's tool docs,
and every call on it, reads included, is refused before provider dispatch with
`named_service_tool_not_allowed_for_client`. A denied operation or action is
refused the same way. The refusal's `fix` names the user (`actor: user`) and the
Capabilities services row (`surface: {kind: capabilities, section: services,
entries: [<namespace>, <namespace>/<entry key>]}`); the chat raises its Open
Capabilities banner from it.

- **Which row opens.** The second entry names the refused operation or action
  (for example `mem/object.upsert` or `task/object.action.close`). The picker
  opens that service and the group holding it, and highlights the operation's
  row. A bare `<namespace>` still highlights the service card; older pickers
  read only that.
- **Which words.** The summary says "You have turned off …" only when this
  conversation changed the value. When the conversation started without it (its
  **Starting value**, from the Agent Card defaults) and nobody changed it, the
  summary says it "is not enabled … in this conversation: it started without
  it, from your Agent Card defaults". The turn records that inherited part
  beside the deny-set; it changes only the wording, never what is denied.
The deny is per turn, in ContextVars of `named_services_providers.client_tools`.
The tool and event subsystems load their modules from their file paths, so an
SDK tool or event-source module imports its siblings absolutely: a relative import would load a second
copy whose deny is never set (pinned by
`runtime/tests/test_sdk_tool_modules_load_by_path.py`).

### Named-service actions in the ceiling

An agent's named-service entry
(`surfaces.as_consumer.agents.<agent>.tools[kind=named_service].namespaces.<namespace>.allowed`)
sets the action ceiling for that namespace by one rule:

| `allowed` for the namespace | Action ceiling |
| --- | --- |
| `object.action` | Every action the Connection Hub catalog offers for the namespace, including actions the provider adds later. |
| `object.action` and `object.action.<name>` entries | The same: every action in the catalog. The listed names change nothing. |
| `object.action.<name>` entries only | Exactly the listed actions. |
| no action entry | No action. |

Operations that are not actions (`object.get`, `object.list`, ...) are always
read exactly. The capability ceiling, the picker states, a picker save, the
Agent Card base and the dispatch gate all read `allowed` by this rule: with
only listed actions, the gate admits the action call for those actions and
refuses any other with a fix owned by the app admin. An administrator can
narrow the ceiling further on the descriptor Control Card; see
[Delegated Access Cards](https://github.com/elenaviter/app-ecosystem/blob/main/docs/connection-hub/package/delegated-cards.md#named-service-actions-on-a-descriptor-control).

## Creation, edits, and descriptor changes

The Control Card id is deterministic for the application holder
(`application-authority:<digest>` of tenant, project and application),
descriptor issuer kind, and exact app/agent resource: one Control per agent,
for every user. The Agent Card id is deterministic for
the grantor and `kdcube-agent:<app>:<agent>` caller profile. Neither id includes
the selected capability set.

On first bootstrap, KDCube creates or resolves both Cards and links the Control
Card to the Agent Card. When the user has no earlier choice, KDCube converts
the descriptor defaults into the initial positive Agent Card selection. An
existing saved deny map is applied to those defaults before that first Card is
created. Once the Card exists, its positive selection is the durable user
choice; later synchronization does not replace it from PostgreSQL or from a
new descriptor default. PostgreSQL owns each conversation's starting
provenance and mutable conversation selection.

Connection Hub gives these two Cards different owner surfaces. The resident
Agent Card editor and KDCube's full-page Agent Card picker change only the
positive user defaults inside the linked descriptor ceiling and write a
revision-checked Card update. The linked descriptor Control Card uses the same
full Card editor for the administrator-owned ceiling and defaults. It is not
an empty generic resource Card and it is not an ordinary-user surface.

Connection Hub owns the exact Control and Agent Card resource catalogs,
including descriptor-serializable rows and user-resource-family discovery
containers. See
[Delegated Access Cards](https://github.com/elenaviter/app-ecosystem/blob/main/docs/connection-hub/package/delegated-cards.md)
for that Card read-model contract.

The Control has three writers. The application publishes it with
`agent_capability.publish`: when the app deploys (from the props re-read under
the deployment's shared lock), after every load of the app in a proc process
(the background ensure below), and, as a fallback, when a user's sync answers
`agent_descriptor_control_not_published` or
`agent_descriptor_control_not_current` (only when that runtime's descriptor
equals the props authority's, then the sync runs once more). A platform
administrator edits it (below). Connection Hub itself moves it to a new
catalog version when another application's reload moves the catalog under an
unchanged descriptor: a re-pin, or a re-expansion of an `object.action`
namespace, recorded as `hub_catalog_repin` and never widening an
administrator's list; see
[Delegated Access Cards](https://github.com/elenaviter/app-ecosystem/blob/main/docs/connection-hub/package/delegated-cards.md). At deploy, an
unreachable or busy Hub is retried in the background and the app becomes ready
meanwhile; a final refusal (a non-retryable answer) keeps the app not ready,
retrying, as a failed widget declaration does, until its descriptor is fixed.
The app's lifecycle state then reads `descriptor_control_refused:
application=<id> ... agent=<agent> error=<code> reason=<reason>
status=<status>` for each refused agent; only the Hub's codes cross back,
never its message.

A platform-only restart or refresh keeps the deployment's generation, so the
deployment publishes nothing then. Every load of an app that declares agents
therefore schedules one background publication from the SDK's
`on_bundle_load`, in proc processes only. The app is ready without it: it is
scheduled, never awaited, and owned by that load, so a reload or shutdown
cancels it and a cancelled attempt writes nothing. It takes only the app's
publication lock, re-reads the props under it, and Connection Hub answers
`unchanged` to every process after the first. An unreachable or busy Hub is
retried with a capped backoff (1 s up to 60 s), logged once per change of
state. A refusal leaves the app ready: it is recorded once on the app's
readiness record (`notice_code: descriptor_control_refused`, with the text
above) and not retried until the app is loaded again.

A platform
administrator edits it in the Connection Hub Card editor; the Save is one
revision-checked Control Card update, recorded with the administrator as actor,
and reaches every user's next governed call at once. Neither writes
descriptor-owned bundle properties: the stored Control is the only place an
administrator's narrowing lives, and a later publication keeps it within the
refreshed ceiling. The SDK sends the descriptor's own authority and defaults
and ignores any `agent_capability_control_overrides` entry an older
write-through left in bundle properties, so such an entry can neither seed nor
narrow the Control. A user's sync, picker save or consent never
writes the Control; an Agent Card write is checked against the live Control and
re-pins to it. See
[Delegated Access Cards](https://github.com/elenaviter/app-ecosystem/blob/main/docs/connection-hub/package/delegated-cards.md#one-descriptor-control-per-agent).

Both Card editors group child tools and operations beneath their tool group,
MCP server, named service, or resource, and show declared descriptions in the
form. The Agent Card also retains user-owned connected accounts and custom MCP
configuration. Repeated operation labels therefore retain their owning
context without moving user-owned credentials into the Control Card.

Descriptor, Agent Card, and conversation changes remain independent:

| Change | Result |
| --- | --- |
| Descriptor removes a capability | The Control Card revision removes it; the next live intersection denies it without changing the credential. A retained Agent Card choice is shown as **Missing**. |
| Descriptor adds a genuinely new capability | It becomes selectable in Agent Card and conversation pickers but remains off in existing selections until explicitly chosen. |
| Descriptor restores a capability selected before its removal | Its preserved selection becomes effective again; scopes that had deselected it remain off. |
| Administrator edits the Control Card | Connection Hub saves the change as one revision-checked Control Card update; the descriptor is not rewritten. A later descriptor refresh only narrows an administrator-edited Control, until **Return to descriptor** hands it back to the descriptor. |
| User changes Agent Card defaults | A revision-checked Card update replaces the positive defaults and keeps the granted permissions. New conversations and automation runs start from the defaults; existing conversation selections do not change. |
| User saves and revokes unticked | The unticked permissions leave the Card's grants; every conversation of the agent loses them at once. |
| User changes a chat picker | `agent_selection_update` replaces only that conversation's positive selection, in KDCube and in its Connection Hub slice, from the next call. It may select any current Control-allowed capability and never changes the Agent Card or another conversation. |
| Labels or other metadata change | The picker can show the new presentation without treating it as authority. |

The remint rule depends on the authorization representation. A static or
embedded credential grant never grows because a descriptor/catalog grew; it
needs an explicit new grant and, for snapshot credentials, re-consent or
re-minting. This hosted-agent capability relationship is pointer-backed: the
credential continues to identify the Agent Card, while the current Control
Card authority is resolved live. Revising descriptor authority therefore does
not remint that credential. A newly offered capability stays off in each
existing Agent Card and conversation selection until the user chooses it in
that scope.

## Resource selectors and data ownership

An application capability resource has five fixed parts:

```text
urn:kdcube:app:<tenant>:<project>:<application>:<agent>
```

`*` is valid only as a complete application or agent segment. It matches one
segment and never consumes `:`, so
`urn:kdcube:app:<tenant>:<project>:*:*` means every app and every agent in that
one tenant/project deployment. It cannot cross the tenant or project boundary.

Target breadth and data ownership are independent. A project may permit an
agent to target all apps and agents with that selector while each conversation
read still binds to the current authenticated/delegated user's rows. Reading a
different user's data additionally requires the explicit
`conversations:read:any_user` grant. Broad target selection does not imply that
grant.

For an explicit conversation target, registry membership is only existence
evidence. An unknown app returns `404 conversation_bundle_not_found`; a known
app outside the live Card/descriptor/user selection returns `403` with the
refusing-layer code. Registration alone never authorizes a target. The full
boundary is documented in [Conversation Search](../conversation/search-README.md).

## Operations and picker shells

Two app operations carry the surface:

- `agent_capabilities` reads the descriptive catalog, preference choices,
  current Control and Agent Card projection, and the named conversation
  selection. With no conversation id it returns the editable Agent Card
  defaults.
- `agent_selection_update` saves according to the explicit scope. With a
  conversation id it replaces that conversation's positive selection. Without
  one it replaces the Agent Card defaults through Connection Hub. The same
  request may update model, instruction, presentation, and cache preferences
  in PostgreSQL; those fields are not Card authority.

The picker body (`useCapabilityPickerBody` in
`@kdcube/components-react/chat`) is rendered in the composer popover, its
expanded modal, and the served `capabilities` widget. The shells share one
draft and save only on **Save changes**. Closing and reopening retains the
draft for the active chat; changing conversations drops unsaved UI state.
Saved composer changes apply to that conversation from its next message;
saved full-page changes become the defaults for new conversations. Cache
timing choices do not change their scope. Model, instruction, presentation,
and cache preferences retain their own baseline and conversation rules
described below.

## Preferences, consent, and service descriptions

Model, instruction, presentation, and cold-cache-policy choices remain typed
preferences in `user_bundle_props`; see the
[User Settings Solution](user-settings-solution-README.md). A preference-store
failure falls back to configured preference defaults while the current Control
and conversation capability projection remains in force.

Connected-account coverage is also separate. Coverage chips describe whether
the selected operation's provider claims are satisfied. Selecting an operation
does not bypass demand-driven consent, and two operations that require the same
claim remain distinct selections. See
[Delegated Accounts](../connections/delegated-accounts/delegated-accounts-README.md).

Expanded named-service cards render their labels, descriptions, object kinds,
operations, actions, and connected-account requirements from the provider's
self-description. Missing self-description is shown as unavailable descriptive
content; the UI does not invent authority or copy. Provider declaration details
live in [Named-Service Providers](../../namespace-services/providers-README.md).
