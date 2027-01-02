---
id: repo:kdcube-ai-app/app/ai-app/docs/service/auth/server-side-login-and-platform-session-README.md
title: "Server-Side Login And The Platform Session"
summary: "How an app-defined login turns an authenticator proof into a KDCube-owned session, with durable login authority, independently selectable browser-record storage, protected browser entry, and sliding lifetime."
tags: ["service", "auth", "application", "bundle", "session", "sso"]
keywords: ["server-side login", "app-defined authenticator", "platform session", "platform principal", "connection edge", "bundle", "kst1", "login lane", "login", "logout", "register", "invalidate", "sliding session", "OIDC", "Cognito hosted UI"]
updated_at: 2026-10-18
see_also:
  - repo:kdcube-ai-app/app/ai-app/docs/service/auth/auth-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/service/auth/app-simple-idp-bridge-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/auth-bundle-federated-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/bundle-firewall-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/bundle-widget-integration-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/sdk/bundle/bundle-platform-integration-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/configuration/platform-settings-live-update-README.md
  - https://github.com/elenaviter/app-ecosystem/blob/main/docs/connection-hub/package/server-side-login.md
---
# Server-Side Login And The Platform Session

Server-side login turns an authenticator proof into one KDCube platform
session. An app can host the user-facing login operation, or KDCube can host
the OIDC redirect and callback through a definition supplied by that app.

In both forms, KDCube owns the session token, PostgreSQL authority, revocation,
role lookup, and request authentication. Redis keeps a generation-scoped,
TTL-bound read projection. The browser receives one HttpOnly cookie and checks
`/profile`; it does not manage the identity provider's tokens.

Use this when an app needs to accept identities from Telegram, Google,
another OAuth/OIDC provider, a front shell, or an embedded app and then make the
browser authenticated for normal platform routes such as `/profile`,
`/api/integrations/*`, `/sse`, and `/socket.io`.

The [platform-hosted lane](#platform-hosted-server-side-login) below uses the
host-neutral `connection_hub.server_side_login` package for Cognito or any
OIDC issuer.

## Sign-In Model

The configuration has two levels. `auth.type` locates the definition. The
resolved registry entry says what the authenticator is and where login runs.

| Name | Meaning |
|---|---|
| Authenticator | What proves the user's identity: Cognito, an OIDC issuer, Google, Telegram, the development authenticator, or an app's own login. |
| Authority | The realm that groups authenticators. `authority_id` names it. |
| Login lane | Where login runs. A Cognito definition can run in the browser; a registry entry of type `bundle` runs login on the server. |
| Platform session | The deployment-wide authenticated session KDCube issues and accepts across ingress, proc, APIs, SSE, Socket.IO, and applications. |
| `auth.type: bundle` | Resolve the selected authenticator through the app named by `auth.connection_hub.bundle_id`. |
| Registry `type: bundle` | The app provides the server-side login operation and issues a platform session. |
| `BundleSessionAuthority` / `BundleSessionAuthManager` | SDK/runtime implementation names. |
| `kst1` | KDCube's signed platform-session token format. |
| `kdcube:auth:bundle-session:projection:*` | Generation-scoped Redis read projection; PostgreSQL remains authoritative. |

The same word, `bundle`, means the app at both levels. At assembly level it is
the hop to an app-defined entry. At registry level it is the app's own login
kind. The platform session is shared by the deployment, not scoped to the app.

## Runtime Shape

```
Browser / front shell
  |
  | POST application public login endpoint
  v
Application sign-in handler
  |
  | validate external identity
  | call platform session authority
  v
PostgreSQL session authority + fenced Redis projection
  |
  | returns kst1 signed session token
  v
App response sets auth cookie
  |
  | browser sends cookie to platform routes
  v
Ingress/proc gateway
  |
  | effective auth provider: bundle
  | validate kst1 token + projected session + PostgreSQL fence
  v
Platform UserSession
```

## Implementation Surface

| Surface | Owner | Purpose |
|---|---|---|
| Application public endpoint | Application | Hosts login UI or operations and validates the authenticator proof. Normal browser logout uses the platform logout endpoint. |
| `kdcube_ai_app.auth.bundle` | Platform | Async API used by the application to register/login/logout/delete/invalidate sessions. The package name is the technical alias. |
| Browser cookies | Connection Hub provider config | Carry the `kst1.*` auth token under configured cookie names. |
| Gateway auth manager | Platform | Validates the token and projected session against current PostgreSQL state, user version, and roles on each request. |
| PostgreSQL | Platform | Authoritative bundle users, user versions, bundle sessions, platform sessions, revocation state, and expiry. |
| Redis | Platform | Stores generation-scoped session projections with native TTL, digest-only login-attempt pointers bound to the current Redis run, and the sealed login-attempt payloads, each expiring with its attempt. Cache misses rebuild from PostgreSQL. |
| Deployment secret provider | Deployment | Stores `platform.services.session_token.secret`. It holds no login-attempt state. |

## Recoverable Committed Session Issuance

`BundleSessionAuthority.issue_bound_session(context, *, user_id, roles,
permissions, custody)` is an internal host integration point for a credential
effect whose authenticated actor, immutable intent and committed decision have
already been validated. The host also enforces the current target's eligibility.
`IssuanceContext` carries the tenant, project, transaction, effect slot, actor,
effect and receipt digests, access identity, target incarnation and absolute
expiry. The SDK compares every immutable context and grant field on replay.

The issuance identity is SHA-256 of canonical JSON
`[tenant, project, transaction_id, slot]`. The trusted host supplies a stable
slot for the exact grant effect, distinct across participants in a grouped
transaction and unchanged on retry. Slots are exact nonempty ASCII strings of
at most 256 bytes; test fixture names are not production slot definitions.

SDK session activation and a host's Card/grant binding are separate checks.
Possessing the correctly signed reserved bearer does not authenticate before
the active PostgreSQL session row exists.
After SDK activation, the host still enforces the exact live Card/grant binding
at its delegated authorization boundary. Normal platform sign-in uses its own
login lane and does not acquire a Card binding from this API.

The durable sequence is reservation, then session activation. PostgreSQL
reserves the fixed session id, opaque reference, signed claims and bearer
digest before an active session exists. No issued bearer is stored anywhere
(operator, 2026-10-09: "i need the stronger version now").
Register-if-absent happens in that same transaction; granted roles and
permissions are installed at first activation. An identical retry uses the
stored reservation and re-signs its stored claims. A conflicting request
refuses before changing the user. Revocation, a moved user epoch and expiry
remain refusals, and replay of an activated reservation never restores earlier
user grants.

The reservation captures the user's authority revision under the user lock.
First activation takes the same lock and refuses if that revision changed:
an older pending issuance cannot replace a newer grant for the same subject.
The issuer also passes the revision observed before signing (or an absence
fence for a new subject), so an intervening update or creation refuses before
reservation. Existing pending rows without a captured revision fail closed;
already-active rows can still recover their original receipt without changing
the current user's grants.

The result `SessionIssuanceReceipt(session_id, secret_ref, bearer_sha256, outcome)` exposes
coordinates and a digest; `secret_ref` is an opaque identifier only. The
original bearer is the deterministic signature over the stored claims, so a
retry, a fresh process or a delivery read (`read_bound_session_bearer`) re-signs
exactly those claims with the session key and must match the stored digest,
else it refuses with `issuance_signing_mismatch`. Expiry and signing-key
changes cannot cause a retry to mint a new session identity or bearer. The
session key must therefore not change while an issuance is being delivered
(from reservation until its delivery deadline); a change refuses that retry,
and re-authorization is the recovery. See the signing-key rule in the
[OAuth delegated-credential adapter](../../sdk/solutions/connections/delegated-credentials/oauth-delegated-credential-protocol-adapter-README.md).
Reservations remain identity tombstones after completion or expiry, so any
retention policy must preserve their no-remint identity.

The signing primitive runs before reservation and can run again on the same
reserved claims during recovery. Original hash equality fences that recovery;
the guarantee is one accepted original session identity and bearer, rather
than one invocation of the signing primitive.

The issuance functions still accept a `custody` argument for existing callers
and ignore it; nothing is written to, read from or qualified against any
secrets backend for an issued bearer. `issuance_secret_custody` in
`infra.secrets.issuance` remains available but is not used by session issuance.

The source tests cover PostgreSQL reservation/replay, concurrent issuers, and
SIGKILL followed by a fresh issuer after reservation, custody, and activation.
After reservation and custody interruptions, the original correctly signed
synthetic bearer is rejected by a fresh SDK authenticator until recovery
activates the same reserved session. This is SDK authentication evidence; it
does not test the separate host Card/grant binding boundary.
They also exercise committed-but-lost responses at all three steps, named
custody outages, missing/mismatched readback, signing-key changes, and authority
or deadline movement before activation. Process tests use a durable
PostgreSQL **test-only** custody table holding synthetic bearers in an isolated
schema; they qualify the issuer's interruption protocol, not a production
secret provider. A separate signature test exercises the existing runtime
secret adapter with an in-memory manager and makes no durability claim.

### Prepare an original plan, then activate its applied result

`BundleSessionAuthority.prepare_bound_session(context, *, user_id, roles,
permissions, custody)` reserves and custodies one session while it remains
inactive. A trusted host supplies `PlannedIssuanceContext` from its original
authenticated decision. It binds the transaction, decision-request identity,
intent and original-input digests, effect slot/digest, access id, target
incarnation, Card revision, grantor actor, client, and credential issuer/subject.
Credential identity is distinct from the actor who granted it. The host maps
its candidate revision to `card_revision` and its canonical Card content hash
to `target_incarnation`, retaining `base_revision` as well. The structural
`PlannedIssuanceContext.from_oauth_plan(plan, slot=..., expires_at=...)` adapter
performs this mapping. The host validates the original plan before this call.

The fixed `expires_at` is the original session's absolute lifetime, capped by
the Card's original `cap_expires_at`.
`delivery_deadline` is the host's original bounded delivery window, and
`reserved_until` also caps preparation by the original decision's expiry.
The host captures these once from its durable original plan and issuer
lifetime; retries reuse them. A future commit receipt is absent from this
preparation fingerprint. The SDK stores the plan and bearer digest in
PostgreSQL; bearer bytes stay in create-only custody.

`activate_prepared_bound_session(context, *, custody)` accepts an internal
`AppliedIssuanceContext` containing that same original plan, a validated
`committed` decision and `applied` slot outcome, original receipt digest and
bearer commitment. `AppliedIssuanceContext.from_oauth_result(plan, result)`
compares the original transaction, intent, access identity, revision, Card
expiry, delivery deadline and slot effect before constructing this binding.
The host obtains these from its authenticated result reader,
not caller JSON. The SDK compares the stored plan and original bearer digest,
reads custody without signing or creating a credential, and activates the
fixed reservation. It records the applied-result digest for exact replay.
Pending, aborted, released or superseded outcomes refuse. The legacy
`activate_reserved(identity)` path refuses planned rows without this binding.

PostgreSQL evaluates the delivery deadline after acquiring the user and
issuance locks. Expiry during a lock wait refuses activation even if the
session's own lifetime remains valid. Preparation also checks the fixed
reservation deadline inside its transaction. Existing committed issuances keep
their original behavior; additive nullable columns preserve legacy rows and
planned rows with missing historical deadlines fail closed.

These are SDK internal composition primitives. Host validation of original
Plan/Result, live Card incarnation fencing, consumed authorization-code replay
and physical custody erasure remain host integration responsibilities. A
prepared receipt describes stable custody coordinates and does not assert
that the session is active or usable.

### Terminal retirement of a never-active original

`retire_prepared_bound_session(context, *, custody)` first commits a durable
identity tombstone, then invokes `custody.delete` on only the original reserved
reference. Its internal `TerminalIssuanceContext.from_oauth_result(plan, result)`
accepts an authenticated original ABORT/released result or a committed
superseded slot. An absent never-reserved slot is reported by Hub as pending
even after ABORT; only that empty-commitment ABORT case is adapted to release.
Pending decisions and applied slots never authorize retirement. The host,
not this structural adapter, authenticates the original result.

`TerminalIssuanceContext.expired(plan)` requests retirement after the original
delivery window. PostgreSQL rechecks that deadline after taking the identity
and reservation locks; a caller clock or current Card expiry cannot shorten
it. A session which is already active, has an activation commitment or has
ever acquired a session row refuses all of these cleanup paths. This is not a
logout/revocation API and does not touch user grants, epochs or sibling tokens.
Ordinary Card permission edits do not retire delivered stable token pointers.

The additive `kdcube_bundle_session_issuance_terminals` table also fences an
ABORT that arrives before the first SDK reservation. It stores only identity,
plan/result digests, reason and retirement time; no bearer or copied serving
permissions. Read, reserve and activation refuse a retired identity forever.
The reserve and activation writes each recheck the tombstone under their own
database locks: an earlier successful read cannot authorize either write after
retirement commits. Deterministic PostgreSQL regressions retire between each
pre-lock read and its write, and assert that no session is activated and no
first reservation or user is inserted.
Do not remove tombstones after provider deletion, or reuse a retired reference.

No database connection or lock spans the provider call. Retirement uses one
short transaction with a five-second bound. A lost commit response does not
trigger custody I/O; retrying the same terminal context recovers the same
reference. Unknown/failed deletion stays a finite custody refusal, not mint
permission. Preparation rechecks the durable terminal fence after custody I/O
and deletes an original write which finished late.

The returned retirement coordinates are not a physical-erasure proof: a
provider may distinguish logical retirement from backing-store erasure. An
in-flight first create can also outlive an absent-reference delete; if its
process dies before the post-write check, host recovery must retry retirement
of that same reference. The terminal fence still prevents activation or
delivery. Provider-qualified restart/denial and combined crash tests remain
required before enabling the full HTTP workflow.

### Original authorization-code delivery mapping

`oauth.original_exchange_store.PostgresOriginalExchangeStore` lets a trusted
host recover the original plan after a validated authorization code has been
consumed. It uses the host's bound PostgreSQL pool and the tenant/project
session schema. `CodeExchangeProof.from_request` hashes the code, redirect URI
and PKCE S256 challenge; raw codes and verifiers stay in request memory.
`ValidatedCodeExchange.from_consumed` compares the live consumed server payload
with that proof and captures a digest of the complete payload and the exact
candidate inputs the host will pass to Hub begin. A retry proof alone is not
first-exchange validation or authorization.
For confidential clients, the host also repeats the required client
authentication on replay; the PKCE proof does not replace that authentication.

The host calls `begin(binding)` before Hub begin or any mint, uses the returned
identity as Hub's `original_request_id`, then `pin_plan(binding, original_plan)`
before credential preparation. The Hub decision-request identity must match
the original namespace, grantor, client and host-selected decision scope.
The ledger pins the complete original plan, including its transaction, Card
incarnation, effect digests and deadlines. Identical retries reuse it; changed
proofs, inputs or plans refuse. `read(proof)` performs no mint or activation.
If validation was recorded but no plan was pinned, the host returns pending
or a named refusal, rather than starting a replacement from client input.

An unfinished mapping has a fixed 600-second recovery bound captured by
PostgreSQL at first validation. Once pinned, the Hub's original delivery
deadline is retained exactly, separately from that unfinished-mapping bound.
Both are checked with PostgreSQL `clock_timestamp()` after relevant lock waits.
Expired rows remain no-rebegin tombstones. Each operation uses one bounded
connection acquisition and a short transaction; it holds no connection across
Hub completion, minting or custody calls. Database unavailability returns
`original_exchange_unavailable`, and never licenses a replacement mint.

The ledger stores digests and original plan data, not bearer bytes, raw codes,
verifiers or consumed payloads. The plan is recovery data, not permission
authority: serving resolves the current live Card behind a stable token
pointer. Card permission edits do not rewrite that token. The HTTP token route
does not yet invoke this primitive; the authenticated original decision reader,
custody recovery, live-Card serving checks and terminal callbacks must be
composed and verified together before enabling this workflow.

Deployment integration still requires a qualified durable custody backend,
host target fencing, and the OAuth refresh/refusal-cleanup adapters. Ordinary
`login` and `login_or_register` keep their existing behavior.

On a late Card conflict or caller-write refusal during an OAuth refresh,
the host preserves the supplied replacement refresh token until the refresh
handler rolls its rotation back. The remotely held original remains usable
and the client receives a retryable 503, then retries against the current live
Card without a new consent. Cleanup removes only the new withheld access
binding in this case. An initial code/device issuance owns a never-delivered
new family; its late refusal still cleans both newly issued credentials.

## Descriptor Contract

Select an app-defined authenticator in `assembly.yaml`. `auth.type: bundle`
means its definition lives in the referenced app:

```yaml
auth:
  type: "bundle"
  connection_hub:
    bundle_id: connection-hub@1-0
    authority_id: kdcube.platform
    provider_id: workspace_google_session
    entrypoint: login
```

The resolver follows `auth.connection_hub` once and reads the selected entry's
type and public facts. It does not follow a `bundle` entry's own
`authenticator_ref` when deciding what the browser should do. A selected
Cognito entry reaches the frontend as `authType: "cognito"` with its pool
facts. A selected `bundle` entry reaches it as `authType: "bundle"` with a
server login URL. Inline deployments use `auth.type: cognito`, `oidc`, or
`simple` directly and do not declare `auth.connection_hub`.

The browser-facing auth contract is still provider-neutral. A host or scene
should use the URLs returned by `/api/cp-frontend-config`:

| Field | Meaning |
|---|---|
| `auth.loginUrl` | Optional browser login entrypoint resolved from Connection Hub provider metadata. |
| `auth.profileUrl` | Server auth-state endpoint. Default: `/profile`. This is the source of truth for "is the browser logged in?". |
| `auth.logoutUrl` | Server logout endpoint. Default: `/api/platform/logout`. |

The client should not inspect platform-session cookies directly. Those cookies
are HTTP-only in normal deployments. The client asks `profileUrl`; the platform
gateway resolves the configured authority and returns the current session.

The signing secret is stored in `secrets.yaml`:

```yaml
services:
  session_token:
    secret: "<generated shared signing secret>"
```

The canonical secret lookup key is `platform.services.session_token.secret`. CLI-managed
local runtimes generate this value when absent during init/refresh. Managed
deployments must materialize the same key through their configured secrets
provider. Every ingress/proc worker must read the same value. Secret rotation
is an operational restart boundary: rotate the secret, invalidate active platform
sessions if needed, and restart workers so all processes verify with one value.

Cookie names come from the selected Connection Hub sign-in entry, normally
under `provider.issuer.cookie` for
`bundle` providers:

| Descriptor field | Browser credential |
|---|---|
| `issuer.cookie.auth_token_cookie_name` | Auth/access cookie consumed by the gateway. |
| `issuer.cookie.id_token_cookie_name` | Optional compatibility field for clients that display the configured cookie names. Server-side platform sessions do not require this cookie. |

In app code, read these names from settings:

```python
from kdcube_ai_app.apps.chat.sdk.config import get_settings


auth_cookie = get_settings().AUTH.AUTH_TOKEN_COOKIE_NAME
```

## Platform-Hosted Server-Side Login

The lane above hosts the login in an application (the Google reference). The
platform can also host it: the browser is sent to the identity provider by the
platform's own route, comes back to the platform's own callback, and leaves
with the session cookie. No JavaScript identity client, no token in a cookie a
script can read, no per-tab renewal. The session slides on activity: a request
extends it by the idle limit, never past the maximum since sign-in.

The session itself is the host-neutral `connection_hub.server_side_login`
(one-time browser-bound login attempt with PKCE and nonce, the same-origin
`next` guard, sliding renewal, and an OIDC code-flow authenticator with a Cognito
preset). The platform supplies the backend over `BundleSessionAuthority`, an
attempt store in Redis (a digest-only pointer and a sealed payload), and the routes
(`kdcube_ai_app/auth/bundle/login_lane.py`,
`kdcube_ai_app/apps/chat/ingress/platform_session.py`).

An attempt is two Redis keys, both with a native TTL equal to the attempt's
expiry (`attempt_ttl_seconds`, 600 s by default):

- **The pointer** holds only a SHA-256 state digest, an opaque payload
  reference, expiry, purpose, and the Redis `run_id` that created it.
- **The payload** holds the raw state, browser binding, nonce, PKCE verifier,
  return path, and metadata, sealed with AES-GCM
  (`kdcube_ai_app/infra/redis/one_time_state.py`). The key is derived from the
  session signing secret and the namespace, and the value is bound to its
  reference, so a Redis read alone does not reveal it.

Callback consumption transactionally reads the current run, claims the pointer
once, and deletes it before reading and deleting the payload. A Redis restart or
restored snapshot therefore invalidates the old attempt; the browser starts a
new login instead of reviving earlier state.

An abandoned attempt (a visitor who opens the sign-in page and never returns)
expires with its TTL and leaves nothing behind. No cleanup, listing permission
or per-record cost is involved. Login-attempt payloads are deliberately **not**
kept in the deployment's secret provider: a secret manager has no expiry and
bills each record for a month, so abandoned attempts would accumulate there.

When the attempt store itself fails (Redis unreachable or erroring, or the
session signing secret missing), the login and callback routes answer `503`
with the stable reason code `login_attempt_store_unavailable`, a short sentence
asking the person to start the sign-in again, and a retry link. The underlying
error is logged by type only and never shown.

**Moving a deployment from an older release.** Older releases wrote one
payload record per attempt to the `login-attempts` runtime namespace of the
secret provider. After the move nothing writes that namespace, and nothing
purges it either: the purge used to run through the attempt store, and the
Redis store has nothing to purge.

- **Attempts in flight during the move:** an attempt started before the move
  and completed after it is refused with `attempt_missing` and the usual retry
  link. The person signs in again. No action is needed.
- **The leftover records:** the deployment's operator owns them and removes
  them once, after the release is live there.
  - **On AWS,** list the secrets named
    `<deployment-prefix>/runtime/login-attempts/` with
    `aws secretsmanager list-secrets --include-planned-deletion --filters
    Key=name,Values=<deployment-prefix>/runtime/login-attempts/`, and select
    those created before the release went live. Review the count, then run
    `aws secretsmanager delete-secret --secret-id <arn>
    --recovery-window-in-days 7` for each, and recount by prefix. The task
    role needs no listing permission; the operator's own credentials do the
    listing. Within the window, `restore-secret` undoes a deletion.
  - **On a local host vault,** the records are local files that cost nothing.
    They may stay.

For Cognito and OIDC, identity is the verified issuer plus the upstream `sub`.
Connection Hub resolves that identity through a connection edge. The first
verified sign-in creates an edge to a readable platform user ID of
`<provider>:<sub>`. A later authenticator reaches that same user only through
an explicit edge; matching email addresses never link users.

An existing raw-`sub` platform user is preserved during this transition only
when its Redis user record proves the same provider and provider subject. The
resolver then writes the explicit edge to that existing user. This keeps the
user's connected accounts, conversations, memory, budgets, and other
user-scoped records together without treating email as identity.

The durable edge is stored by Connection Hub. Its Redis projection contains
only the issuer/subject lookup and platform user ID. Hosted browser login reads
that projection once while issuing the session; ordinary `kst1` requests do
not resolve the edge again. A compatible direct Cognito token is mapped through
the same shared Redis projection, with a durable read-through only after a
cache miss. Edge link and unlink operations update the projection for every
worker. The projection key is the tenant, project, verified issuer, and subject;
token rotation continues to use the same identity mapping. Worker process
memory carries no authoritative principal mapping.

Connection-edge mutations require shared Redis coordination. The current JSON
edge store is protected by one tenant/project mutation lock across workers.
Authentication cache misses wait on that lock before reading the durable edge,
and unlink invalidates the projection before changing the edge. Ordinary cache
hits remain lock-free.

### Descriptor

Select a `bundle` login entry whose `input.authenticator_ref` names a Cognito
or OIDC authenticator. Its issuer, client id and hosted UI come from that
referenced entry; secret-bearing details do not reach browser configuration.

```yaml
auth:
  type: "bundle"                 # the selected definition lives in an app
  connection_hub:
    bundle_id: connection-hub@1-0
    authority_id: kdcube.platform
    provider_id: server_login    # registry type bundle: server-side login
```

```yaml
authority_registry:
  authorities:
    kdcube.platform:
      providers:
        cognito_demo:                  # an existing Cognito authenticator
          type: multi_cognito
          authenticator:
            type: cognito_id_token
            region: <region>
            user_pool_id: <pool>
            app_client_id: <client id>
            hosted_ui_domain: https://auth.example.com
        server_login:
          type: bundle
          enabled: true
          label: Platform server-side login
          input:
            authenticator_ref:
              authority_id: kdcube.platform
              provider_id: cognito_demo
            scopes: [openid, email, profile]
            groups_claim: cognito:groups      # optional: authenticator groups become roles
            select_account: true             # optional: interactive account chooser; default false
            # accept_authenticator_tokens: false   # default true: the host may also accept tokens from these pools
            # client_secret_ref: ...           # only for a confidential app client
            # redirect_uri: https://...        # only when it differs from <origin>/api/platform/session/callback
          issuer:
            type: kdcube_session_token
            return_origins:                    # website origins a sign-in or sign-out may return to
            - https://www.example.com          # exact origin, or https://*.example.com for subdomains
            ttl_seconds: 43200                 # idle limit (12h)
            max_ttl_seconds: 604800            # maximum since sign-in (7d)
            touch_interval_seconds: 60         # a slide is written at most this often
            attempt_ttl_seconds: 600           # a login must complete within this
            cookie:
              secure: true
              same_site: lax
              auth_token_cookie_name: __Secure-LATC
          grants:
            default:
              roles: [kdcube:role:registered]
              permissions: []
            assignable:
              roles: [kdcube:role:registered, kdcube:role:super-admin]
              permissions: ["kdcube:*:*:*"]
```

`input.select_account` is a boolean, defaulting to `false`. When enabled,
the interactive login sends `prompt=select_account` to the configured OIDC
authorization endpoint. The normal Cognito hosted sign-in page remains the
entry point: no identity provider or email is forced. Cognito managed login
forwards the prompt when the user selects an external provider such as Google;
classic hosted UI does not support this prompt. A sign-in that goes straight to a
listed provider (`?idp=Google`) sends the prompt too. See the
[Cognito authorization endpoint](https://docs.aws.amazon.com/cognito/latest/developerguide/authorization-endpoint.html)
and [Google OIDC parameters](https://developers.google.com/identity/openid-connect/openid-connect#authenticationuriparameters).
This policy requests account selection, not renewed consent. It does not add a
`login_hint`, change verified identity/grants, or affect sliding session renewal
or token exchange. State, nonce, redirect/client binding and S256 PKCE remain
owned by the login attempt. Invalid non-boolean values fail configuration.

Activation requires deploying compatible platform and Connection Hub package
source, then enabling this field on the selected `server_login` descriptor.
Verify the normal hosted Google button with one cached account in the target
browser; an authorization URL alone does not prove the visible chooser.

Register exactly two URLs per public origin on the app client:

```text
callback:  https://<public origin>/api/platform/session/callback
sign-out:  https://<public origin>/api/platform/session/signed-out
```

The sign-out URL is fixed because the destination does not travel through
the identity provider: the logout stores it in a short-lived return cookie
and the signed-out route continues there. No page URL of any frontend ever
needs registering with the identity provider. The app client may stay public: the exchange
uses PKCE. What a deployment that can switch between this lane and the
Cognito lane, or hosts a site with its own OIDC client, registers per origin:
[What the identity provider must know](browser-sign-in-situations-README.md#what-the-identity-provider-must-know),
and as a procedure, [Register KDCube On Your Identity Provider](../../recipes/connections/platform-authority/identity-provider-urls-README.md).

### Who may sign in for the first time

An identity provider proves who somebody is, not that this deployment wants them. The selected provider's entry may say:

```yaml
first_sign_in:
  known_only: true
  addresses: ["ana@example.com"]
```

- **A person this deployment has a record of** (an identity edge in Connection Hub's storage, or a row in the user registry) needs no address on the list and no place. They still don't come in once they are taken off the list, or while the list can't be read, unless their verified address is one of `never_kept_out`.
- **A new person** comes in with a listed address that the identity provider calls verified. The whole address counts. A to Z count in either case; every other letter counts as it is written (`auth/addresses.py`), so a letter that only looks like a plain one never makes two addresses the same.
- **The list is in the deployment's PostgreSQL** (`first_sign_in_addresses`, `_people`, `_settings`; `auth/bundle/first_sign_in_store.py`). `addresses` and `places` of the entry are its first values: they are read once, when the list is made, and a later change in the file does nothing. From then on the administrator changes the list, at once and without a restart (`auth/bundle/first_sign_in_admin.py`). While the list can't be read, nobody signs in, known people included, but for `never_kept_out`.
- **Somebody taken off the list** is refused with `taken_off`, whatever account or linked address they sign in with. **`never_kept_out`** in the entry names verified addresses that always come in, also when the list can't be read; the sign-in page reads it at each sign-in.
- **Everybody else** is refused with `FirstSignInRefused` (reason `not_invited`, or `email_not_confirmed` without a verified address), an `AuthenticationError`, before an edge, a user, a role or a session is made. Their account at the identity provider is not touched.
- **Both doors of the selected provider ask the rule:** the sign-in page, and a token of an accepted pool shown directly. A directly shown token doesn't say whether the address is verified, so a new person signs in on the page first.
- **Each entry has a rule of its own.** The Google and Telegram sign-ins an app hosts read it from their own provider entry, not from the selected one: whoever has such entries sets it there too. There the entry's own `addresses` count at each sign-in, and the list in PostgreSQL is not asked. Telegram has no address, so only known people come in; its own row about the person is written before the refusal.
- **Left out,** everybody who proves who they are may sign in. An entry that can't be read is an error, never an open door.
- **`places: <number>`** (only with `known_only: true`): a new verified person who is not listed takes one of that many places, counted and taken under a lock of the settings row, so no more get in than there are places. Listed and known people take none, and two accounts with the same verified address take one. When all are taken, the refusal is `no_place_left`. Server cost: per agent per minute nothing; per user one or two short reads of the list at each sign-in; per new person one transaction more; per change by the administrator one.
- **Requests to come in.** Whoever is refused with `not_invited` or `no_place_left` and has a verified address is kept as a request, one row for each address in `first_sign_in_requests`: the address, the first and the last try, how many tries (counted at most once a minute), and open or refused. The page then gets the reason `asked` instead. A request lets nobody in: it is written after the decision, in its own transaction, within two seconds, and a failure there leaves the refusal as it was. The administrator allows one with `first_sign_in_add_address` or refuses it with `first_sign_in_refuse` (`auth/bundle/first_sign_in_admin.py`); `first_sign_in_state` returns the newest 200 as `requests`, the number of open ones as `requests_total`, and `requests_full` at 1000 open ones, when no new one is kept. A row goes 30 days after the last try, or after the refusal: with the next request, or the next look at the state. With `known_only: true` and no `places`, nobody new comes in without the administrator. Server cost: per agent per minute nothing; per user nothing; per refused sign-in one small transaction; per decision one.
- **Taken off, and let in again** (`first_sign_in_take_off`, `first_sign_in_add_address`). Taking a person off refuses their sign-in, switches their account off, ends their sessions and holds them in Connection Hub: calls of their agents answer 503 with the reason `grantor_held`, and open connections close within seconds. Their Cards and logins stay, so after they are let in the same agents work again without a new sign-in, unless a login ran out meanwhile. Letting in switches on only accounts that this list switched off (`disabled_by` in the user's record; whoever else sets the switch takes the note away), and lifts only this list's hold. Whoever is on the list as taken off when a version with that note first starts gets it then, so the press lets them in as before; this holds too for an account that somebody else had switched off as well, because nothing recorded it. An account that stays off is counted in the answer as `still_off`. A take-off waits for nothing that is still owed for somebody else. An id without its provider's name (`123` beside `google:123`, as older Cards have it) is held too, unless an account of another provider has the same id: then it can be somebody else's. An account with a protected address of its own (`never_kept_out`) stays when another account with the same address is taken off.
- **What must follow a change is noted with it,** in the same transaction (`pending` in `first_sign_in_people`). If it fails, the answer has `failed_step: "connections"` (or `"sessions"`) and the person shows `unfinished: true`; the process tries again after 1, 2, 4, 8 and 15 seconds, then every 30, and each process does it when it starts, before it answers anybody (`auth/bundle/first_sign_in_follow.py`). Connection Hub asks the list who is taken off whenever it writes its set of held people anew, so a take-off not followed yet is held after a loss of Redis too; while the list can't be read, no Card is served. With a Connection Hub from before it could hold a person, the server starts all the same: a take-off ends the person's own sessions, its answer names `connections` as still owed, the log says at each start that their agents keep their access, and the first start with a newer one does it. Server cost: per agent per minute nothing; per user nothing; per change one pass over the owed rows, one or two files and Redis scripts for each form of the person's id, and one read of each open agent connection's Card; per start one query; per rebuild of the set after a loss of Redis one query.
- **All accounts.** `first_sign_in_accounts` (`query`, `page`) answers everybody who has an account here, also from before the list began, and every address on the list nobody has signed in with yet: ten on a page, in the order of the addresses, found by a part of the address. One row for each address, with the accounts it is proven for: their record says the identity provider called it verified, or the list kept it as verified. An account without an address, with an unverified one, or of which nothing is said (`address_confirmed: false`) has a row of its own. Each row says `signed_in`: `true` when a session ever began, `false` when there is no account or only one that the reservation of a session made, and `null` when it isn't known, as for an account from before sessions were kept in PostgreSQL. Then `first_sign_in_at`, when the list first let them in (null from before the list), `account_since`, `administrator` (of the platform, as the last sign-in recorded it), `server_account`, `listed` and `kept_out`. It writes nothing and logs no address. Without `known_only: true` at the start of the service there is no list, and the answer is `unavailable`.
- **`server_accounts`,** beside `first_sign_in` in the same entry, names the accounts a program signs in with, by whole address or account id: `server_accounts: ["nightly@example.com"]`. It is only the mark in that answer, lets nobody in and protects nobody (`never_kept_out` does). Left out, no account is called one.
- **An app that checks the person itself** uses the list through `first_sign_in_for_app(request, action, allowed=..., given={...})`, for example when the administrators of one of its projects may change it. The functions above ask for the administrator of the platform; here the app answers for that, and only `allowed=True` passes. The rest holds as before: the request is the person's own, with their cookie and no bearer, the actor is who that session says, and nobody takes off themselves or an address of `never_kept_out`. Actions and the fields of `given`: `accounts` (`query`, `page`), `state`, `add_address` (`address` or `person`), `refuse` (`address`), `set_places` (`places`), `take_off` (`address` or `person`); any other field is refused. An app that passes `allowed=True` without a check of its own opens the list to everybody who is signed in.
- **A call from another server,** which no browser made, has a door of its own: `first_sign_in_for_signed_call(action, proven=..., administrator=..., noted_as=..., given={...})`, with the same actions and fields but `set_places`: the number of places is changed only in a person's own browser. The app proves the call first: its signature against a public key from the app's settings, that it is meant for this server, fresh, and here for the first time. Only `proven=True` passes, and no request is taken, so a bearer can't stand in for the proof. `administrator` is an address from the app's settings, never from the call; it must be one of `never_kept_out` with a verified, open account that administers the platform now, read at each call, else `not_administrator` with `why`. The log names `noted_as`, which can't be an address.
- Server cost of all three: per agent per minute nothing; per user nothing; per change as before; per look at a page one read of the accounts table, which grows with the accounts (about 2 ms at 50, up to 75 ms at 10,000), so a page asks when it is opened, searched or turned, never by a timer.
- The check of directly shown tokens is built when the service starts, so switching `known_only` on or off needs a restart.

### Routes

| Route | What it does |
|---|---|
| `GET /api/platform/session/login?next=<same-origin path>` | Starts a one-time attempt, sets the attempt cookie (`__Host-kdcube-login`), redirects to the identity provider. `next` must be a same-origin absolute path, else `/`. |
| `GET /api/platform/require-session` | Internal proxy check for control-plane page entry. A verified platform user receives `204`. A signed-out request receives `401` plus `X-KDCube-Login-Location`, containing the login route and the safely encoded original path and query. When the server-held lane is not configured, it returns `204` so the deployment's existing frontend authentication can run. |
| `GET /api/platform/session/callback?code=&state=` | Takes the attempt (once), requires the attempt cookie of the browser that started it, exchanges the code, verifies the ID token (signature, issuer, audience, nonce), writes the platform user record and the session, sets the session cookie, redirects to `next`. A refused sign-in is a small page with a reason code and a retry link. |
| `GET /api/platform/session/signed-out` | The identity provider's post-logout target, one fixed URL per origin. Reads and clears the return cookie set by the logout and redirects to that same-origin path, else `/`. |
| `GET /api/platform/session/status` | Whether the lane is configured, its routes and lifetimes. |
| `POST /api/platform/logout?next=` | Ends the session and clears the cookies as before, stores the validated `next` in the return cookie, and answers `upstreamLogoutUrl`: the stable response field carrying the identity provider's sign-out URL. A client navigates there to end that provider session too. |

### The platform's own sign-in page

With `issuer.login_page: own` (a Cognito authenticator only), the login route
sends the browser to the platform's own sign-in page instead of the
authenticator's. Everything else stays as above: the same attempt cookie, the
same session cookie, the same platform user for the same person. The default is
`hosted`, which changes nothing.

| Route | What it does |
|---|---|
| `GET /api/platform/session/login?idp=<name>&next=` | With a name listed in `input.identity_providers` (the pool's exact provider name, for example `Google`), the authorize redirect carries `identity_provider=<name>`: the browser goes straight to that provider and back to the callback, and the authenticator's page never shows. An unlisted name is refused. |
| `GET /api/platform/session/sign-in?next=` | The page: email and password, the steps Cognito may ask for, the forgotten-password reset, one button per listed provider. Starts a fresh attempt and sets its cookie. Served with a nonce-only Content-Security-Policy, `X-Frame-Options: DENY` and `no-store`. Its name, logo and colours come from the descriptor (below); nothing else can style it or add script. |
| `POST /api/platform/session/password` | `{state, email, password}`: Cognito `InitiateAuth` (`USER_PASSWORD_AUTH`) from the server. Answers `{"status": "signed_in", "redirect"}` with the session cookie set, `{"status": "challenge", "state", "challenge", "public"}`, or `{"status": "error", "reason", "state"}`. |
| `POST /api/platform/session/challenge` | `{state, answers}`: a new password (an invited person's first sign-in), an authenticator, text or email code, choosing a way, or enrolling an authenticator (the page shows the key and an `otpauth://` link, then the first code verifies it). |
| `POST /api/platform/session/reset` | `{email}`: sends a reset code. Always `{"status": "sent"}`, whether or not the account exists. |
| `POST /api/platform/session/reset/confirm` | `{email, code, new_password}`: sets the new password. |

- **Nothing of Cognito reaches the browser.** The challenge `Session` stays in
  the attempt record on the server; each step re-keys the attempt under a fresh
  `state` with the same browser binding, so a replayed step finds nothing and
  another browser's cookie is refused before the password is sent. Only the ID
  token is used, verified like the callback's.
- **Same origin only.** Every POST must carry this origin's `Origin` header.
- **Throttled at ingress**, because `/api/platform/session/` skips the gateway's
  throttling: per client address (30 in 10 minutes), per account (10 in 15
  minutes, counted by a hash of the email) and per account for the reset (5 an
  hour), in Redis when configured, else in memory. Past a limit the step answers
  `try_later` without asking Cognito and keeps its `state`. A password or
  challenge step that Cognito accepts gives its own count back to the address,
  so an office or a class can sign in behind one address; its account keeps the
  count, and refused steps stay counted. The client address
  is read from the right of `X-Forwarded-For`: the platform's nginx appends the
  peer it saw, which no client can forge, and every entry left of it may be
  invented. `issuer.sign_in.trusted_proxy_hops` (default 0) says how many
  proxies in front of nginx append their peer too, such as a cloud load balancer
  or a tunnel, and the address is taken that many entries further left. Set it
  to the real chain. Too low counts the proxy's address for every visitor, so
  the address limit then binds everyone together. Too high trusts an entry the
  client wrote. A worked chain: a tunnel, then a host reverse proxy, then the
  platform's nginx gives `[..., client (added by the tunnel edge), 127.0.0.1
  (added by the host proxy), <docker gateway> (added by nginx)]`, which is
  `trusted_proxy_hops: 2`; a cloud load balancer straight to nginx is 1. A burst
  of requests with forged `X-Forwarded-For` that is refused at the 31st does
  not prove the value, because a value too low gives the same answer. The proof
  is that a request from a different real address is counted separately: fill
  the limit from outside, then send one request from inside (to the host proxy
  directly); it must not be refused.
- **Reasons, never account facts.** A wrong password and an unknown email both
  answer `credentials_rejected`; only Cognito's password-policy text is passed on.
  The reset answers `sent` for an unknown email, a sent code, and a refusal only
  a real account gets (Cognito's rate limit, a failed delivery).
- **The pool's client** must allow `ALLOW_USER_PASSWORD_AUTH`. A client with a
  secret (`input.client_secret_ref`) sends `SECRET_HASH` on every call. MFA is
  whatever the pool asks for: with MFA off no code step appears. With TOTP
  optional, Cognito challenges only a user who already has an authenticator and
  never sends `MFA_SETUP`, so the page asks those users for a code but enrols
  nobody; such a user enrols elsewhere. Only with MFA required does the page
  enrol an authenticator, on the user's first sign-in.
- **Social providers** need the provider on the pool and on the app client
  (`supported_identity_providers`), with the provider's redirect set to the
  pool domain's `/oauth2/idpresponse`. On a pool where only an administrator
  creates users, a federated sign-in still creates a user unless a pre-sign-up
  trigger refuses or links it: decide that before listing a provider.

#### A sign-in page hosted by an app

An app can host the sign-in screens itself and keep the platform's server
steps (the attempt, the password, challenge and reset steps, the throttle and
the session). The platform then carries no look for it.

- **Where the login route sends the browser:** `issuer.sign_in.page_url`, a
  path on this origin, for example an app's public sign-in operation or its
  [short path](../../sdk/solutions/sites/application-sites-README.md#short-paths-for-the-apps-public-pages). With
  `issuer.login_page: own` the login route redirects there instead of to
  `/api/platform/session/sign-in`, keeping `next` (added with `&` when the path
  already has a query). This covers the links the server sends to a signed-out
  browser too (protected widget pages, approval links, secret export, connector
  consent), which all go through the login route. `?idp=<name>` still goes
  straight to that provider. Without the key nothing changes. A value that isn't
  a same-origin path (a scheme, a host, `//`, a backslash, a control character)
  is refused when the lane's descriptor is read.
- **When a sign-in is refused**, the callback returns to the configured page
  with the original `next` and a `refused` code. Show the matching notice for
  `no_place_left`, `taken_off`, `not_invited`, `asked`, `has_account`,
  `email_not_confirmed`, `now_linked`, `unavailable`, or `failed` and offer a fresh
  attempt. For `now_linked`, ask the person to sign in again. For
  `unavailable`, the person can retry with the same provider session. `failed`
  covers a provider rejection or cancellation without a single recognized code
  and returns directly to the configured page.
- **Starting the attempt from the app's page:** `GET
  /api/platform/session/sign-in?next=` with `Accept: application/json` (and not
  `text/html`) starts the same attempt as the platform's page and sets the same
  HttpOnly attempt cookie, then answers it as JSON instead of the page:

  ```json
  {"status": "attempt", "state": "...", "next": "/sites/demo/",
   "identityProviders": ["Google"],
   "routes": {"login": "/api/platform/session/login",
              "password": "/api/platform/session/password",
              "challenge": "/api/platform/session/challenge",
              "reset": "/api/platform/session/reset",
              "resetConfirm": "/api/platform/session/reset/confirm"}}
  ```

  The page sends `state` to the password step from the same browser (the cookie
  binds the attempt to it) and follows the steps' answers as above. Without
  password sign-in on the lane, the answer is
  `{"status": "redirect", "location": "/api/platform/session/login?next=..."}`;
  when the attempt store is unavailable, `{"status": "error", "reason"}` with
  status 503.
- **The status route** names both: `signInUrl` is where the login route sends
  the browser, and `signInAttemptUrl` is `/api/platform/session/sign-in`.

```yaml
issuer:
  login_page: own
  sign_in:
    page_url: /api/integrations/bundles/<tenant>/<project>/<app id>/public/sign_in
```

`kdcube_ai_app/apps/chat/ingress/tests/test_platform_sign_in_for_app_pages.py`
covers both against the same scripted Cognito.

#### How the pages look

The sign-in page, the signed-out page ("You are signed out." with one Sign in
button) and the "Sign-in did not complete" page share one compact look. Each
deployment sets it in the lane's descriptor, next to `issuer.login_page`:

```yaml
issuer:
  login_page: own
  sign_in:
    title: Sign in                 # the sign-in page's heading (default "Sign in")
    name: Example App            # the application's name, beside its logo, on every page
    logo: /sites/example/logo.svg    # a path on this origin, or a data:image/...;base64 URL
    colors:                        # each optional; #rgb or #rrggbb
      background: "#f4f6f8"
      surface: "#ffffff"           # the card
      text: "#17212b"
      muted: "#738195"
      accent: "#3f6fc4"            # buttons, links, focus
      accent_text: "#ffffff"
      border: "#d8e0e8"
      error: "#b42318"
```

- **Without these keys** the pages have a neutral look that names no product.
- **A value that isn't valid is left out**, its default stays, and the platform
  logs `code=sign_in_look_logo_refused`, `sign_in_look_color_refused` or
  `sign_in_look_color_unknown`. A wrong colour never fails a sign-in.
- **The logo** must be a path on this origin or an inline image (at most
  64 KiB), the only images the pages' Content-Security-Policy loads.
- **Where it applies:** the signed-out page is served to a signed-out browser
  by a protected application site or widget (`browser_navigation_auth.py`), so
  a deployment's look follows the person from sign-out to sign-in.

`kdcube_ai_app/apps/chat/ingress/tests/test_platform_sign_in_page.py` covers the
page and the steps against a scripted Cognito, and
`kdcube_ai_app/auth/tests/test_sign_in_look.py` the look.

The proxy route matrix carries `/api/platform/` to the chat ingress and asks
`/api/platform/require-session` before serving a control-plane page
(`deployment/nginx/generate_application_site_routes.py`). A signed-out browser
therefore enters login before downloading the app shell, including when an
older shell is cached. Hashed assets, icons, and the public runtime config stay
outside this page-entry check. Application sites use their own descriptor-owned
`site.auth.mode`; the proxy does not keep an application list.

### Testing the lane

`kdcube_ai_app/apps/chat/ingress/tests/test_platform_session_end_to_end.py`
walks the whole sign-in against a mock OIDC issuer it serves itself: the
router, discovery, PKCE, the confidential client's secret, ID-token
verification through the issuer's JWKS, the session record, the gateway
validation, replay and foreign-browser refusals, logout. No Cognito, no
Redis, no proxy. Against a real deployment: select the provider, register
the callback URL on the app client, open `/api/platform/session/status`,
then sign in and ask `/profile`.

### What the browser sees

`/api/cp-frontend-config` on this lane answers `auth.authType: "bundle"`,
`auth.loginUrl: "<origin>/api/platform/session/login"`,
`auth.logoutUrl: "/api/platform/logout"`, `auth.profileUrl: "/profile"` and
`auth.sessionLane: "platform"`, and carries no `oidcConfig`. A surface signs
in by navigating to `loginUrl` with its own `next`, and asks `profileUrl`
whether it is signed in. Sign-out in one tab signs out all: there is one
cookie.

Every situation a page can be in (KDCube-owned or host-owned login; same
origin, same site, cross-site; cookie or headers), with before and after
diagrams for the website and the control plane web app:
[Browser Sign-In Situations](browser-sign-in-situations-README.md). On this
lane the gateway dispatches by credential shape: a `kst1.` token goes to the
session authority, any other token to the Cognito manager built from the
referenced authenticator's pools, so a host that keeps its own login keeps working
(`input.accept_authenticator_tokens: false` turns that off).

`@kdcube/components-core/session` is that contract as code for site shells,
widgets and application pages, with React bindings in
`@kdcube/components-react/session`:
[Session](../../sdk/npm/components-core/session-README.md). Signed-out browser
navigations to protected widget and management routes bounce to
`/api/platform/session/login` on this lane, and to the application site's
`/signin/` page otherwise (`sign_in_bounce_path`).

### A website on another origin of the same site

A website beside the platform (`www.example.com` beside `app.example.com`)
signs in through the platform's routes and comes back to its own pages:
`next` may be an absolute URL whose origin is listed in
`issuer.return_origins`, and the logout's `next` likewise. Anything else
collapses to `/` on the platform origin. The session cookie stays host-only
on the platform origin: the website's own requests to the platform, and the
widgets it embeds from the platform, carry it because the two origins are
the same site (SameSite=Lax permits same-site requests). Nothing about the
website's origin needs registering on the identity provider; only the
platform origin's callback and signed-out URLs do. The website's
server-session mode in `auth.js` sends its full URL as `next` for this
reason.

### Switching the login lane

For an app-defined authenticator, the switch changes
`auth.connection_hub.provider_id` and keeps `auth.type: bundle`. A runtime
refresh applies the new lane. No browser client is rebuilt: the control-plane
web app, widgets, and website read `/api/cp-frontend-config` at page load and
follow the resolved authenticator definition. Existing browser credentials
behave as follows:

Set `auth.proxy_login.enabled: false` for this server-side lane. Proxylogin belongs
to the legacy `auth.type: delegated` lane; the platform session endpoints run
in KDCube itself. The process-selection contract is documented in
[Assembly Descriptor](../../configuration/assembly-descriptor-README.md#platform-auth-selection).

| Switch | Control plane web app, widgets, website on `loginMode: auto` | Website on `own-oidc` | Website on `platform` |
| --- | --- | --- | --- |
| browser-side to server-side (`cognito_demo` to `server_login`) | The next page load probes `/profile` with the old Cognito token cookies, which the gateway still accepts, so nobody is signed out. When the access token expires, the user signs in once through the platform route. | unaffected, its tokens stay accepted | unaffected, it already used the server route |
| server-side to browser-side (`server_login` to `cognito_demo`) | The next page load runs the browser OIDC client; the `kst1` session cookie is not a Cognito token, so the user signs in once, often silently while the hosted UI session lives. | unaffected | requires `auto` or `own-oidc`, because a browser-side Cognito definition has no platform `loginUrl` |

Never affected: external MCP clients (Claude Desktop, Claude Code and the
others authenticate to Connection Hub's OAuth server and their cards, not
to the browser login), automation tokens, service-to-service calls, and
the identity provider once both URL sets are registered per origin
(section "What the identity provider must know" of
[Browser Sign-In Situations](browser-sign-in-situations-README.md)).

**From Connection Hub.** A platform administrator can make the same
switch, and edit the sign-in providers, on the Authenticators tab of
Connection Hub. The tab reads the platform's selection and every provider
of the authority registry (`authorities_describe`), and its editor writes
the staged descriptor files through `kdcube_ai_app.infra.descriptors.edit`:
the selected `provider_id` for the switch, restoring `auth.type: bundle` if a
descriptor drifted (`platform_sign_in_set`),
one provider block at a time for the providers (`authority_provider_set`,
after `authority_provider_validate` checked the buffer). Comments and every
other key are kept, the previous file stays beside the new one as
`.bak-<stamp>`, secret-bearing keys are merged from the file where the
buffer says `<unchanged>`. Editing is allowed only when
`management.platform_settings.editing.enabled` and its `auth` section are
true in `assembly.yaml`. Provider edits notify ingress immediately and are
reported as live only when a listener received the event. The lane switch
applies on the next refresh, as above. The generic mechanism and deployed
service ownership are defined in
[Live Platform Settings Updates](../../configuration/platform-settings-live-update-README.md).

### Sliding renewal

The token's `exp` is the hard bound (the maximum since sign-in). The PostgreSQL
session row carries the idle bound (`exp`), the hard bound (`max_exp`) and
`last_seen`; Redis projects those fields with native TTL. The gateway's
`BundleSessionAuthManager` slides a validated
session whose last extension is older than the touch interval to the idle
limit from now, capped at the hard bound (`BundleSessionAuthority.touch`).
A deployment without this lane keeps fixed-expiry sessions: the manager
receives no policy and never touches.

## Google Login: Setup And Trust Boundaries

The default installation uses Google Identity Services as the authenticator
for server-side login hosted by the Workspace app. It uses a public Google Web
client id and a Google-signed ID token. It does not exchange an authorization
code and therefore does not use a Google OAuth client secret.

This is separate from connected-account OAuth for Gmail, Sheets, Docs, or
Drive. Connected-account OAuth does exchange authorization codes and keeps its
Google client secret server-side under Connection Hub app secrets.

### Operator Setup

```text
Google Cloud Console                         kdcube init
+----------------------------+               +----------------------------+
| OAuth Web client           |               | Ask for:                   |
|                            |               | - Google client_id         |
| Public client_id ----------+-------------->| - bootstrap admin email    |
| Authorized JS origins      |               |                            |
| Google private signing key |               | Generate locally:          |
| stays at Google            |               | - KDCube session secret    |
+----------------------------+               +-------------+--------------+
                                                            |
                                                            v
                                              Runtime descriptors + secrets
                                              +----------------------------+
                                              | bundles.yaml               |
                                              |   google_oidc.client_id    |
                                              |   bootstrap admin rule     |
                                              |                            |
                                              | secrets.yaml              |
                                              |   session_token.secret     |
                                              +----------------------------+
```

### Login Flow

```text
 User browser               KDCube Workspace app          Google Identity
      |                              |                         Services
      |  1. Open KDCube             |                            |
      |---------------------------->|                            |
      |                              |                            |
      |  2. Redirect to             |                            |
      |     platform_login          |                            |
      |<----------------------------|                            |
      |                              |                            |
      |  Login page contains:       |                            |
      |  - public client_id         |                            |
      |  - Google GIS script        |                            |
      |                              |                            |
      |  3. Choose Google account   |                            |
      |---------------------------------------------------------->|
      |                              |                            |
      |                     Google authenticates user             |
      |                              |                            |
      |  4. Signed Google ID token  |                            |
      |<----------------------------------------------------------|
      |                              |                            |
      |  ID token contains:         |                            |
      |  - iss: Google              |                            |
      |  - aud: KDCube client_id    |                            |
      |  - sub: stable Google user  |                            |
      |  - email / email_verified   |                            |
      |  - iat / exp                |                            |
      |                              |                            |
      |  5. POST credential         |                            |
      |     to auth_google_session  |                            |
      |---------------------------->|                            |
      |                              |                            |
      |                              |  6. Fetch Google public    |
      |                              |     signing keys (JWKS)     |
      |                              |--------------------------->|
      |                              |<---------------------------|
      |                              |                            |
      |                              |  7. Verify:                |
      |                              |  - RS256 signature         |
      |                              |  - issuer is Google        |
      |                              |  - audience == client_id   |
      |                              |  - token not expired       |
      |                              |  - stable subject exists   |
      |                              |                            |
      |                              |  8. Resolve platform grant |
      |                              |                            |
      |                              |  Exact verified admin email|
      |                              |      -> super-admin         |
      |                              |  Other admitted Google user|
      |                              |      -> registered user     |
      |                              |                            |
      |                              |  9. Issue KDCube session   |
      |                              |     signed with the private |
      |                              |     session_token.secret    |
      |                              |                            |
      | 10. Set-Cookie:             |                            |
      |     Secure                  |                            |
      |     HttpOnly                |                            |
      |     SameSite=Lax            |                            |
      |<----------------------------|                            |
      |                              |                            |
      | 11. Continue to KDCube UI   |                            |
      |---------------------------->|                            |
```

### Secret Boundaries

```text
Browser
  public Google client_id
  short-lived Google ID token during login
  KDCube session only as an HttpOnly cookie

KDCube trusted runtime
  platform.services.session_token.secret
  user and grant records
  no Google platform-login client secret

Google
  private key that signs Google ID tokens
```

The Google client id identifies the application. Google's signature proves the
ID token. KDCube's private session secret protects the resulting platform
session. The server uses the Google token only to establish the session; Google
is not contacted for every later KDCube request.

## Security Properties And Production Hardening

The current flow already enforces these boundaries:

| Boundary | Current behavior |
|---|---|
| Google identity proof | Server verifies the Google RS256 signature through Google's JWKS, exact configured audience, Google issuer, stable subject, and token expiry. |
| Bootstrap administrator | An email-based bootstrap rule matches only a Google-verified email. The canonical KDCube subject remains `google:<sub>`, not the email address. |
| KDCube session integrity | `kst1` is HMAC-SHA256 signed with the server-side `platform.services.session_token.secret`. |
| KDCube session liveness | Every request must match active PostgreSQL session state, current user version, and an enabled user. A Redis hit is accepted only after a compact PostgreSQL fence matches its state, revisions, and expiry. |
| Browser cookie | The default issuer sets `Secure`, `HttpOnly`, `SameSite=Lax`, and `Path=/`. |
| Secret placement | The Google Web client id is public configuration. The KDCube session secret remains in runtime secrets and never enters browser configuration. |

The reference Google login currently has three explicit production-hardening
items. They are not properties already supplied by a Google client secret:

1. **Bind the browser login attempt.** The current public
   `auth_google_session` operation accepts the Google credential body but does
   not validate a server-created, one-time login attempt, CSRF token, or Google
   nonce. CORS and JSON preflight handling reduce cross-origin request shapes,
   but they are not a one-time proof that the browser completing the callback
   initiated this login. A hardened flow should create a short-lived login
   attempt, bind it to the browser, send a nonce to Google, and consume the
   attempt once when issuing the KDCube session. See Google's
   [server-side ID-token guidance](https://developers.google.com/identity/gsi/web/guides/verify-google-id-token).
2. **Constrain the post-login destination.** The current Workspace login page
   reads `next` from the query string and passes it to
   `window.location.assign(...)`. Validate it as a same-origin relative path,
   or against an explicit deployment allowlist, before rendering it into the
   page. Reject absolute, protocol-relative, and malformed destinations.
3. **Declare account-admission policy.** The reference default grants the
   baseline registered-user role to any valid Google account and grants the
   configured, verified bootstrap email its administrative role. A deployment
   restricted to one Google Workspace organization should configure an
   admission rule and verify Google's `hd` claim. An email suffix alone is not
   proof of organization membership.

Before an internet-exposed production deployment, close the login-attempt and
post-login-destination gaps. Apply organization admission when the deployment
is intended for an organization rather than all Google accounts. Independently,
serve login only over HTTPS, generate a high-entropy KDCube session secret,
store it through the descriptor secret provider, and rotate it as a coordinated
session-invalidating operation across all replicas.

## Storage Surfaces

With `auth.sessions.authority.backend: postgresql`, login users, revocation
versions, signed `kst1` backing sessions and credential issuance use
PostgreSQL authority with fenced Redis read projections. The separate
`SessionManager` browser/request record follows that backend by default.

To keep only that disposable record in Redis, set
`auth.sessions.platform.backend: redis` while retaining the PostgreSQL
authority and its activated `generation_id`. `authority` is the default value;
omitting the option keeps current behavior. See the
[session storage descriptor contract](../../configuration/assembly-descriptor-README.md#session-authority-storage).
This is a restart-time deployment choice, not a live toggle or a migration.

| Storage | Shape | Lifetime | Used by |
|---|---|---|---|
| Bundle user, user version, and session rows | PostgreSQL session-authority schema | Durable until explicit delete; sessions retain idle and hard expiry | Login, role freshness, logout, invalidate, delete, and token hash match. |
| Bundle-session projection | `{tenant}:{project}:kdcube:auth:bundle-session:projection:<generation-hash>:session:<sid>` | Native Redis TTL to the earlier idle/hard expiry | Fast validation payload; a miss or stale fence rebuilds from PostgreSQL. |
| Bundle user-session projection index | `{tenant}:{project}:kdcube:auth:bundle-session:projection:<generation-hash>:user-sessions:<subject-hash>` | Native Redis TTL to hard expiry | Best-effort projection invalidation; PostgreSQL revocation is authoritative. |
| Platform-session rows (`platform.backend: authority`, PostgreSQL selected) | PostgreSQL session-authority schema | Durable session expiry | Platform-session create, renewal, lookup, and revoke. |
| Platform-session projection (`platform.backend: authority`, PostgreSQL selected) | `{tenant}:{project}:kdcube:auth:platform-session:projection:<generation-hash>:*` | Native Redis session TTL | Read-through projection; every positive hit is fenced by PostgreSQL. |
| Disposable platform-session record and index (`platform.backend: redis`) | `{tenant}:{project}:kdcube:session:<principal>` and `{tenant}:{project}:kdcube:session:index:<sid>` | Native Redis TTL, 24 hours by default | Existing atomic session merge/create and lookup; no PostgreSQL platform-session writes. |
| Principal edge projection | `{tenant}:{project}:kdcube:connection-edge:principal:<identity-hash>` | Rebuildable | Resolve a verified issuer/subject to its platform user without reading bundle storage. |
| Login-attempt pointer | `{tenant}:{project}:kdcube:auth:browser-login:<state-sha256>` | Attempt TTL and current Redis run | Single-use lookup containing no raw state, PKCE verifier, or browser binding. |
| Login-attempt payload | `{tenant}:{project}:kdcube:auth:browser-login:payload:login-attempts:<ref>` | Native Redis TTL to the attempt expiry | Sealed raw one-time browser-login payload; deleted when the pointer is claimed. |
| Signing secret | `platform.services.session_token.secret` | Deployment secret lifecycle | HMAC signature verification. |
| Browser auth cookie | descriptor-configured name | Cookie lifecycle | Transport from browser to gateway. |

Validation reads the current user record. A role update made through
`register_user(...)` is reflected on the next request without waiting for the
browser cookie to expire.

The mixed Redis/PostgreSQL choice requires an activated receipt for the three
bundle families, with or without `platform_sessions`. Bound Card issuance
continues through the PostgreSQL ledger; a Redis cache loss does not reset
those users, credentials or revocations. The disposable record contains
generic request identity and roles, not application state. Redis loss causes
reconstruction after authentication or a fresh sign-in. Existing PostgreSQL
platform-session rows are left untouched, and switching back does not import
Redis records into them.

## Application SDK API

Import the authority from the technically named `kdcube_ai_app.auth.bundle`
package:

```python
from kdcube_ai_app.auth.bundle import get_bundle_session_authority


authority = get_bundle_session_authority()
```

The API is fully async.

## Public Application Endpoint Pattern

Expose the login endpoint on a public application route. In configuration and
SDK decorators, this remains an app operation exposed through the technical
bundle route. The endpoint is public
because the user is not authenticated by the platform before the external
identity has been validated.

```python
from fastapi.responses import JSONResponse

from kdcube_ai_app.apps.chat.sdk.config import get_settings
from kdcube_ai_app.auth.bundle import get_bundle_session_authority
from kdcube_ai_app.infra.plugin.bundle_loader import api


@api(method="POST", alias="auth_external", route="public")
async def auth_external(self, request=None, **payload):
    external_user = await validate_external_identity(payload)

    authority = get_bundle_session_authority()
    grant = await authority.login_or_register(
        sub=f"{external_user.provider}:{external_user.subject}",
        username=external_user.username,
        email=external_user.email,
        name=external_user.name,
        roles=["kdcube:role:registered"],
        permissions=["kdcube:*:chat:*;read;write"],
        provider=external_user.provider,
        provider_subject=external_user.subject,
    )

    auth_cfg = get_settings().AUTH
    response = JSONResponse(
        {
            "ok": True,
            "session_id": grant.session_id,
            "expires_at": grant.expires_at,
        }
    )
    response.set_cookie(
        auth_cfg.AUTH_TOKEN_COOKIE_NAME,
        grant.token,
        path="/",
        secure=True,
        httponly=True,
        samesite="lax",
    )
    return response
```

### Register Or Update User

```python
user = await authority.register_user(
    sub="google:123",
    username="Alice",
    email="alice@example.test",
    roles=["kdcube:role:registered"],
    permissions=["kdcube:*:chat:*;read;write"],
    provider="google",
    provider_subject="123",
)
```

`sub` is the canonical platform subject. Keep it stable. Accounting,
conversation ownership, and rate-limit identity are derived from this value.

For providers with stable external subjects, use a deterministic subject shape:

| Provider | Example `sub` |
|---|---|
| Telegram | `telegram:123456789` |
| Google | `google:10987654321` |
| OIDC provider | `oidc:<subject>`; its issuer remains on the connection edge |
| Front shell local account | `front-shell:<account-id>` |

### Login

```python
grant = await authority.login(
    sub="google:123",
    provider="google",
    provider_subject="123",
    ttl_seconds=12 * 3600,
)
```

`grant.token` is the browser auth token. Set it in the descriptor-configured
auth cookie:

```python
response.set_cookie(
    "__Secure-LATC",
    grant.token,
    path="/",
    secure=True,
    httponly=True,
    samesite="lax",
)
```

Use the descriptor-configured cookie name in production code instead of a hard
coded value. Do not mirror the `kst1` platform-session token into the Cognito
ID-token cookie unless a deployment explicitly adds a compatibility bridge.

### Login Or Register

```python
grant = await authority.login_or_register(
    sub="telegram:42",
    username="Alice",
    roles=["kdcube:role:registered"],
    provider="telegram",
    provider_subject="42",
)
```

Use this when the external provider already proved the identity and the
application wants a single call for first login and subsequent login.

## Handshakes

### First Login

```
1. Browser submits external credential
     POST application public auth endpoint

2. Application validates the credential
     Telegram initData / OAuth code / provider JWT / front-shell session

3. Application calls:
     await authority.login_or_register(...)

4. Platform writes:
     PostgreSQL user record and version
     PostgreSQL session record
     generation-scoped Redis projection

5. Application response sets:
     auth auth-token cookie = kst1.*

6. Browser calls:
     GET /profile
     GET /api/integrations/bundles

7. Gateway resolves:
     effective platform authenticator bundle
     token -> Redis projection -> PostgreSQL fence -> UserSession
```

### Subsequent Request

```
Browser request with auth cookie
  |
  v
token extractor
  |
  v
BundleSessionAuthManager
  |
  +-- verify signature
  +-- read the Redis projection
  +-- validate its PostgreSQL fence
  +-- rebuild from PostgreSQL on miss or mismatch
  +-- derive roles/user type
  v
route handler / app API / SSE / Socket.IO
```

### Logout

```
Browser calls auth.logoutUrl from frontend config
  |
  v
POST /api/platform/logout
  |
  v
Platform reads configured auth cookie
  |
  +-- if provider type is bundle:
  |     await logout_bundle_session(token=token)
  |
  +-- revoke the PostgreSQL session
  +-- remove its Redis projection
  |
  v
Response clears platform cookies
```

The standard browser logout endpoint is:

```text
POST /api/platform/logout
```

It clears `AUTH_TOKEN_COOKIE_NAME`, `ID_TOKEN_COOKIE_NAME`, and
`MASQUERADED_TOKEN_COOKIE_NAME`. For the resolved `bundle` login kind it also invalidates the
active platform-session authority row and projection. This endpoint is intentionally
platform generic: the browser uses the same route for a Cognito authenticator,
a `bundle` login lane, or another sign-in choice.

The normal browser shell uses this generic logout endpoint. An application may
also expose a branded "signed out" page or an identity-provider sign-out flow
for UI and identity-provider cleanup. The KDCube platform session ends through
the generic platform logout endpoint or the same SDK authority logout primitive.

If an application needs a custom logout operation for a non-browser surface,
use the same underlying authority primitive:

```python
@api(method="POST", alias="auth_logout", route="public")
async def auth_logout(self, request=None, **payload):
    auth_cfg = get_settings().AUTH
    token = request.cookies.get(auth_cfg.AUTH_TOKEN_COOKIE_NAME) if request else None
    await get_bundle_session_authority().logout(token=token)

    response = JSONResponse({"ok": True})
    response.delete_cookie(auth_cfg.AUTH_TOKEN_COOKIE_NAME, path="/")
    response.delete_cookie(auth_cfg.ID_TOKEN_COOKIE_NAME, path="/")
    return response
```

### Role Change Or Admin Promotion

```
Admin action / app account operation
  |
  v
await authority.register_user(
    sub=existing_sub,
    roles=[...new roles...],
    permissions=[...new permissions...],
)
  |
  v
Next request reads current user record and uses new roles
```

Use `await authority.invalidate_user(sub)` when existing browser sessions should
be forced to log in again after the role change.

### Delete User

```
Account deletion
  |
  v
await authority.delete_user(sub)
  |
  +-- end every session
  +-- erase what the rows hold about the person; keep the subject and the time
  |
  v
Existing browser cookies no longer authenticate, and this subject never registers again
```

`delete_user` ends only the platform's own record. To delete an account, use the
operation below.

### Remove A Sign-In For Good

```python
from kdcube_ai_app.auth.bundle.sign_in_removal import remove_sign_in

result = await remove_sign_in(platform_user_id)
```

One operation for every app and every kind of sign-in. **It cannot be undone.**

| Step | What happens |
|---|---|
| 1. Block, in the service that runs the apps | The person and every identity they signed in with get a lasting mark, every session ends, the identity links go, and the user, session, issuance and platform-session rows keep only the subject and times (a session row also its own id and the fingerprint of the dead token). |
| 2. Cognito user, in `chat-ingress` | In this deployment's pool: disabled, signed out everywhere, then deleted. A user in another trusted pool is left and counted in `upstream_elsewhere`; it can't sign in here any more. |

- **Why two services:** apps run in `chat-proc`, so it has no AWS right to delete a user. It
  leaves an open mark in the users table, and a message without personal data on the
  platform-settings channel says that there is one. `chat-ingress` checks the setting again,
  and deletes only the exact subjects on the mark.
- **What the call returns:** it waits up to 10 seconds. `finished=False` means that the person
  is blocked and the deletion follows by itself. Call it again to see how it stands.
- **When it stops** it raises `SignInRemovalIncomplete`. Call it again: what is already gone
  counts as done. `chat-ingress` also finishes open marks by itself: at its start, after a
  lost Redis connection, and after a failure in 1, 5, 15 and then every 60 minutes.
- **The limit:** `max_per_hour_per_process`. A process may delete one user at its start, then
  one more every 12 minutes (with 5 per hour), up to five in a row. Multiply it by the number
  of `chat-ingress` processes. When it is reached, the log has a line with `ALARM`, and the
  rest stays blocked and waits.
- **What stays possible:** all apps share one process and one database, so `chat-ingress`
  can't know for certain which app wrote a mark. Hostile code in an installed app could block
  people and choose whom to delete, up to the limit. It can't search or change the user pool.
  **Before an app of somebody else is installed on a runtime where a caller is named, look at
  this again.**
- **An old sign-in never brings the person back**, neither one that was half finished nor a
  Cognito token that has not run out.
- **A linked identity that had an account of its own before:** that account is erased too,
  unless another identity still signs in to it. The ended identity doesn't get it back.
- **A new sign-up is a new person** with a new platform user id, so nothing kept under the
  old id reaches them. Cognito gives a new subject itself. A provider whose subject never
  changes (Google, Telegram) gives the old one again, so the platform adds the time of the
  removal: `google:123~1798100000`. The sign-in must have begun after the removal.
- **Who may ask:** only an app the settings name, from its own code on the server. Nobody
  by default. A request an agent makes for a person is refused, and there is no HTTP route.
  Whether this person may be removed is for the app to settle.

```yaml
auth:
  sign_in_removal:
    apps: []                        # app ids; empty: nobody may remove a sign-in
    max_per_hour_per_process: 5     # Cognito users one chat-ingress process deletes per hour
```

- **It needs** the server-side login lane and the PostgreSQL session authority; otherwise it
  refuses with `sign_in_removal_not_supported` and changes nothing.
- **AWS rights** of `chat-ingress`, on the pool only: `ListUsers`, `AdminGetUser`,
  `AdminDisableUser`, `AdminUserGlobalSignOut`, `AdminDeleteUser`.
- **A change of these settings** counts from the next start of the services.
- **Not touched:** what other parts hold under the user id (conversations, files, spending,
  Connection Hub's Cards).
- **Server cost:** only per removed person, plus one indexed read at the first sign-in of an
  identity and at every sign-in through an app's own Google or Telegram login. Nothing per
  agent, per user or per minute.

## Lifecycle API Summary

### Logout API

```python
await authority.logout(token=token_from_cookie)
```

Logout revokes the backing PostgreSQL session and removes its Redis projection.
The signed cookie is no longer enough to authenticate.

### Invalidate User API

```python
await authority.invalidate_user("google:123")
```

This increments the user's token version and removes active sessions. Existing
cookies stop working.

### Delete User API

```python
await authority.delete_user("google:123")
```

Delete ends the sessions and empties the platform user record. The subject can never
register again. See [Remove A Sign-In For Good](#remove-a-sign-in-for-good).

## Request-Time Session Validation

When the selected authenticator resolves to `bundle`, the gateway uses
the technically named `BundleSessionAuthManager`.

```text
Browser                                              KDCube ingress / proc
   |                                                          |
   | HTTPS request                                            |
   | Cookie: __Secure-LATC=kst1.<body>.<signature>            |
   |--------------------------------------------------------->|
   |                                                          |
   |                              1. Extract configured cookie|
   |                                 and normalize token      |
   |                                                          |
   |                              2. Select descriptor-backed |
   |                                 BundleSessionAuthManager |
   |                                                          |
   |                              3. Parse kst1 claims:        |
   |                                 schema, sid, sub,         |
   |                                 provider, ver, iat, exp   |
   |                                                          |
   |                              4. Resolve private          |
   |                                 session_token.secret     |
   |                                                          |
   |                              5. Recompute HMAC-SHA256    |
   |                                 over encoded token body  |
   |                                                          |
   |                              6. Constant-time signature  |
   |                                 comparison               |
   |                                 mismatch -> 401          |
   |                                                          |
   |                              7. Validate schema, expiry, |
   |                                 and required sid/sub     |
   |                                                          |
   |                              8. Read the generation-     |
   |                                 scoped Redis projection  |
   |                                 and PostgreSQL fence:    |
   |                                 - session state/expiry   |
   |                                 - session/user revisions|
   |                                 - user version/status    |
   |                                                          |
   |                              9. Require:                 |
   |                                 - active session         |
   |                                 - matching subject       |
   |                                 - exact token SHA-256    |
   |                                 - unexpired record       |
   |                                 - current user version   |
   |                                 - existing enabled user  |
   |                                                          |
   |                             10. Load current roles and   |
   |                                 permissions from the     |
   |                                 fenced state             |
   |                                                          |
   |                             11. Apply the requested      |
   |                                 surface guard            |
   |                                                          |
   |<---------------------------------------------------------|
   | Authorized response, or 401/403                          |
```

The two checks prove different things:

```text
HMAC signature
  proves that the token body was issued by a runtime holding the shared
  KDCube session secret and that the body was not modified

PostgreSQL session + user authority
  proves that this exact session is still active now and supplies the current
  server-side roles, permissions, and user status; Redis only projects it
```

All ingress and proc replicas that accept the session must resolve the same
`platform.services.session_token.secret`, PostgreSQL authority generation, and
tenant/project Redis projection namespace. The token is signed, PostgreSQL is
the mutable source of truth, and Redis is rebuildable. This gives these properties:

| Operation | Behavior |
|---|---|
| Concurrent login | Safe. Each login writes a separate session key. |
| Concurrent registration | Safe. User upsert is per canonical subject. |
| Logout | Deletes one active session. |
| Invalidate | Revokes all known sessions for the subject and bumps version. |
| Delete | Revokes sessions and removes the user record. |
| Role change | Validation reads the current user record, so roles are not only taken from the cookie. |

## Concurrency Model

All public operations are async. PostgreSQL transactions serialize authority
updates; Redis projection writes are best effort and recover by read-through.

| Operation | Concurrency behavior |
|---|---|
| `login(...)` | Creates a new independent session id and session record. Parallel logins for the same `sub` are allowed. |
| `register_user(...)` | Upserts the current user record for one canonical `sub`. Parallel updates converge on the last written profile for that subject. |
| `logout(...)` | Deletes one session record by token/session id. Repeated logout calls are safe. |
| `invalidate_user(...)` | Bumps the user version and removes known active session records for the subject. |
| `delete_user(...)` | Ends the sessions and empties the user record in one transaction; the row stays as a mark. A `register_user(...)` that arrives later is refused. |

Validation checks the token signature, active session record, token hash,
current user version, and current user record. A stale cookie cannot authenticate
after logout, invalidate, delete, or signing-secret rotation.

## Data Bus Relationship

Server-side login creates browser/platform authentication. It
makes the browser a known platform user for platform routes.

Data Bus federated tokens are short-lived transport capability tokens for
Socket.IO Data Bus publishing. A public mini app can use both flows:

```
Public mini app
  |
  | login/claim endpoint validates external identity
  v
Application
  |
  +-- issue KDCube platform-session cookie for platform routes
  |
  +-- issue federated Data Bus token for Socket.IO publish
```

Use [Bundle Federated Auth](../../sdk/bundle/auth-bundle-federated-README.md)
for the Data Bus token claim flow.

## Token Shape

Server-side platform sessions use the stable `kst1` token format implemented
by `BundleSessionAuthority`:

```
kst1.<b64url-json-claims>.<b64url-hmac-sha256>
```

Claims include:

| Claim | Purpose |
|---|---|
| `schema` | `kdcube.session_token.v1` |
| `sid` | PostgreSQL session id, also used by the Redis projection key |
| `sub` | Canonical platform subject |
| `provider` / `provider_subject` | External identity source that produced the session |
| `ver` | User token version for revocation |
| `iat` / `exp` | Issue and expiry time |

Applications should call the platform API instead of minting this token
themselves.

## Relationship To Other Auth Flows

| Flow | Purpose |
|---|---|
| Cognito | Platform owns login, registration, MFA, and JWT validation. |
| SimpleIDP bridge | App registers an opaque token in `idp_users.json`; useful for local/embedded simple auth. |
| Server-side login | An app-defined login operation validates an authenticator proof; KDCube owns session tokens and PostgreSQL-backed revocation with a fenced Redis projection. Registry type: `bundle`. |
| Federated Data Bus token | Short-lived capability token for Socket.IO Data Bus after an identity is already accepted. |

## Verification

After login, these checks should succeed from the browser or from a container on
the same network:

```bash
curl -i \
  -b '__Secure-LATC=<kst1-token>; __Secure-LITC=<kst1-token>' \
  http://chat-ingress:8010/profile
```

Expected profile shape:

```json
{
  "user_type": "REGISTERED",
  "username": "Alice",
  "email": "alice@example.test"
}
```

Admin users should resolve as `PRIVILEGED`.

If `/profile` is anonymous, check these items in order:

| Check | Expected |
|---|---|
| Descriptor | `auth.type: bundle` plus `auth.connection_hub` naming a registry entry of type `bundle`. |
| Secret | `platform.services.session_token.secret` exists and is identical for ingress/proc. |
| Cookie name | Browser sends the selected sign-in entry's auth cookie to the platform origin. |
| Token prefix | Cookie value starts with `kst1.`. |
| PostgreSQL session | The backing authority row is active and unexpired. |
| Redis projection | A missing key is repaired automatically; a present key must match the PostgreSQL fence. |
| User record | The PostgreSQL user record exists and is not disabled. |
