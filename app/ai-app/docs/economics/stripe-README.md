---
id: repo:kdcube-ai-app/app/ai-app/docs/economics/stripe-README.md
title: "Stripe Integration"
summary: "Stripe integration guide: checkout, webhooks, reconcile job, local dev setup, and payment flow diagrams."
tags: ["economics", "stripe", "payments", "webhooks", "subscriptions", "reconcile"]
keywords: ["stripe webhooks", "checkout session", "wallet topup", "subscription sync", "refunds", "reconcile job", "stripe cli", "stripe listen"]
see_also:
  - repo:kdcube-ai-app/app/ai-app/docs/economics/eco-admin-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/economics/operational-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/configuration/secrets-descriptor-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/configuration/service-runtime-configuration-mapping-README.md
---
# Stripe Integration Guide

This document covers the full Stripe integration in the economics subsystem:
routes, payment flows, webhook handling, the reconcile job, local development setup,
and configuration prerequisites.


## Identity sent to Stripe

New Customer, Checkout Session, PaymentIntent, Subscription and Refund metadata
carry the tenant, project and an opaque `kdcube_customer_ref`. Checkout also
carries the operation kind and plan where applicable. The platform stores the
Customer-to-user mapping in `user_plans.stripe_customer_id` before creating a
Checkout Session. Webhook handlers resolve the user within that tenant and
project through this mapping.

Older Stripe objects may carry `user_id`. Handlers continue to accept that
metadata. When both the mapping and legacy metadata identify a user, they must
agree. A disagreement fails processing before a payment effect is applied.
Refund requests verify the PaymentIntent Customer against the requested user's
mapping. A missing mapping on a new object leaves it unprocessed, while a
database lookup error fails processing so Stripe can retry.


## What Stripe Is Used For

1. **Wallet top-ups** — one-time lifetime credit purchases via Checkout.
2. **Subscriptions** — monthly recurring charges via Checkout.
3. **Wallet refunds** — refund a lifetime credit purchase back to the user's card.
4. **Subscription cancellation** — cancel at period end via Stripe.

Project budget is **never** topped up directly from Stripe events.
It is increased only by admin actions or by the subscription rollover job.

---

## API Routes

All Stripe and economics routes live in `src/kdcube-ai-app/kdcube_ai_app/apps/chat/ingress/economics/` and are mounted
under `/api/economics` prefix.

| Method | Path | Module | Purpose |
|--------|------|--------|---------|
| `POST` | `/api/economics/stripe/checkout/topup` | `checkout.py` | Create Checkout Session for wallet top-up (user) |
| `POST` | `/api/economics/stripe/checkout/subscription` | `checkout.py` | Create Checkout Session for subscription (user) |
| `POST` | `/api/economics/webhooks/stripe` | `webhooks.py` | Stripe webhook receiver |
| `POST` | `/api/economics/admin/subscriptions/create` | `admin.py` | Admin: create subscription (stripe or internal) |
| `POST` | `/api/economics/admin/wallet/refund` | `admin.py` | Admin: refund wallet credits via Stripe |
| `POST` | `/api/economics/admin/subscriptions/cancel` | `admin.py` | Admin: cancel subscription at period end |
| `POST` | `/api/economics/admin/stripe/reconcile` | `admin.py` | Admin: trigger reconcile manually |
| `GET`  | `/api/economics/admin/stripe/pending` | `admin.py` | Admin: list pending Stripe events |
| `GET`  | `/api/economics/me/budget-breakdown` | `me.py` | User: budget breakdown |
| `GET`  | `/api/economics/me/subscription` | `me.py` | User: current subscription |
| `GET`  | `/api/economics/me/subscription-plans` | `me.py` | User: available subscription plans |
| `POST` | `/api/economics/me/subscription/cancel` | `me.py` | User: self-service cancel |
| `POST` | `/api/economics/me/stripe/customer-portal` | `me.py` | User: Stripe Customer Portal session |

Background scheduler tasks (started at app lifespan via `stripe_router.py`):
- `stripe_reconcile_scheduler_loop()` — periodic Stripe event reconciliation
- `subscription_rollover_scheduler_loop()` — periodic subscription period rollover

---

## Prerequisites

### 1) Secrets (sidecar)

Stripe secrets are **not** set in `.env` files. They are injected via the secrets
sidecar using dot‑path keys. Set them in `secrets.yaml`:

```yaml
platform:
  services:
    stripe:
      secret_key: sk_live_...        # or sk_test_... for dev
      webhook_secret: whsec_...      # from Stripe Dashboard → Webhooks
```

In code these are read as:
```python
get_secret("platform.services.stripe.secret_key")
get_secret("platform.services.stripe.webhook_secret")
```

See: [secrets-descriptor-README.md](../configuration/secrets-descriptor-README.md)

### 2) Config variables (`.env`)

Scheduler jobs are configured via standard env vars (read through `get_settings()`):

```env
# Stripe reconcile job
STRIPE_RECONCILE_ENABLED=true
STRIPE_RECONCILE_CRON="45 * * * *"
STRIPE_RECONCILE_LOCK_TTL_SECONDS=900

# Subscription rollover job
SUBSCRIPTION_ROLLOVER_ENABLED=true
SUBSCRIPTION_ROLLOVER_CRON="15 * * * *"
SUBSCRIPTION_ROLLOVER_LOCK_TTL_SECONDS=900
SUBSCRIPTION_ROLLOVER_SWEEP_LIMIT=500
```

### 3) Gateway config — bypass throttling for webhook

The Stripe webhook endpoint **must** be excluded from rate limiting and backpressure.
Add this to `GATEWAY_CONFIG_JSON`:

```json
{
  "bypass_throttling_patterns": {
    "ingress": [
      "^.*/webhooks/stripe$"
    ]
  }
}
```

Without this, high-volume webhook bursts (e.g. during reconcile catch-up) may be
throttled and Stripe will retry — causing duplicate processing attempts.

### 4) Stripe Dashboard setup

- Create products and prices in Stripe Dashboard.
- Store `stripe_price_id` in `plans` table for each plan.
- Configure webhook endpoint: `POST https://<your-domain>/api/economics/webhooks/stripe`
- Select events to listen for (see "Webhook Events Handled" below).
- Copy signing secret → `platform.services.stripe.webhook_secret` in `secrets.yaml`.
- To charge tax, enable Stripe Tax on the account and set
  `stripe.checkout.automatic_tax` in `economics.yaml`; see
  [Economics Descriptor: `stripe`](../configuration/economics-descriptor-README.md#stripe-runtime-read).

---

## Stripe Objects — Required Metadata

All Stripe objects created by KDCube carry metadata for routing webhook events:

| Key | Example | Purpose |
|-----|---------|---------|
| `tenant` | `my-tenant` | Tenant scope |
| `project` | `my-project` | Project scope |
| `kdcube_customer_ref` | `cu_opaque` | Opaque reference; the local Customer mapping identifies the user |
| `plan_id` | `pro-monthly` | Internal plan identifier |
| `kdcube_invoice_kind` | `subscription` / `wallet_topup` | Distinguishes event type |

If metadata is missing, the webhook handler attempts fallback lookups via the DB.

**Customers** carry
`tenant`, `project` and an opaque `kdcube_customer_ref`, and its description reads
`Customer <ref> from <tenant>/<project>`. It carries no platform user id. The
mapping of record is `user_plans.stripe_customer_id`, written when the customer is
created; `invoice.paid` resolves a user that no invoice, line, subscription or
customer metadata names through that row. The reference is an HMAC of the user id
under a sub-key derived from `platform.services.session_token.secret`, so an
operator holding the secret can compute a user's reference (random when the
secret is not configured). Older objects may retain `user_id` metadata. The
scoped Customer mapping and this legacy value must agree when both exist;
either can resolve the user when the other is absent. See
[Identity sent to Stripe](#identity-sent-to-stripe) for the shared routing rules.

---

## Webhook Events Handled

| Event                               | Action                                                        |
|-------------------------------------|---------------------------------------------------------------|
| `payment_intent.succeeded`          | Top up wallet (lifetime credits) for `wallet_topup` kind      |
| `invoice.paid`                      | Top up subscription period budget; update subscription record |
| `refund.created` / `refund.updated` | Finalize wallet refund pending event                          |
| `checkout.session.completed`        | Write `stripe_subscription_id` to DB immediately after checkout; prevents a gap where `invoice.paid` arrives before the subscription ID is stored |
| `customer.subscription.updated`     | Sync subscription status, `next_charge_at`                    |
| `customer.subscription.deleted`     | Mark subscription as canceled                                 |

All events are idempotent via `external_economics_events` table (keyed by Stripe event ID).

Every rail claims and marks its row through one module,
[`external_events.py`](../../src/kdcube-ai-app/kdcube_ai_app/apps/chat/sdk/infra/economics/external_events.py)
(`ExternalEconomicsLedger`). A row is identified by `(source, kind, external_id)`;
`source` is `stripe` for provider events and `internal` for admin/subscription
operations. `ExternalEconomicsLedger.apply_once` claims the row, runs the
caller's effect and marks it applied on the caller's connection, so the credit
and the ledger mark commit or roll back together. A new payment rail uses a new
`source` value with the same ledger.

**Event ordering matters in the reconcile job.** Events are replayed in ascending
`created` timestamp order to guarantee causal consistency:
- `invoice.paid` must be applied before `customer.subscription.updated` for the same period.
- `payment_intent.succeeded` must be applied before any `refund.*` for the same PI.

The reconcile job fetches Stripe events sorted ascending by `created` and processes
them in that order.

---

## Payment Flows

### Wallet Top-up — Happy Path

```mermaid
sequenceDiagram
    participant U as User (Browser)
    participant API as Ingress API
    participant Stripe as Stripe
    participant WH as Webhook Handler
    participant DB as PostgreSQL

    U->>API: POST /stripe/checkout/topup {amount_usd}
    API->>Stripe: Create Checkout Session (mode=payment)
    Stripe-->>API: {session_id, checkout_url}
    API-->>U: {checkout_url}

    U->>Stripe: Complete payment on Stripe Checkout page
    Stripe-->>U: Redirect to success_url

    Stripe->>WH: POST /webhooks/stripe (payment_intent.succeeded)
    WH->>WH: Verify signature (HMAC)
    WH->>DB: Check external_economics_events (idempotency)
    WH->>DB: INSERT lifetime credits (user_lifetime_credits)
    WH->>DB: INSERT external_economics_events (applied)
    WH-->>Stripe: HTTP 200
```

### Wallet Top-up — No Webhook (Service Down or 429)

If the service was not running when Stripe fired the webhook, or Stripe received
a non-2xx response and exhausted retries, the payment is complete on Stripe's side
but credits are not yet applied.

The **Stripe reconcile job** detects this and recovers:

```mermaid
sequenceDiagram
    participant Stripe as Stripe
    participant Job as Reconcile Job (scheduler)
    participant Redis as Redis
    participant DB as PostgreSQL

    Note over Job: Runs on cron (default: 45 * * * *)

    Job->>Redis: SET stripe:reconcile:{tenant}:{project} (NX, TTL=900s)
    Note over Job: Distributed lock — only one instance runs

    Job->>Redis: GET stripe:reconcile:last_ts:{tenant}:{project}
    Note over Job: Watermark: last processed event timestamp<br/>(defaults to now-24h on first run)

    Job->>Stripe: GET /v1/events?type=payment_intent.succeeded&created[gte]=last_ts&limit=100
    Stripe-->>Job: [{event1}, {event2}, ...] ordered by created ASC

    loop For each event (oldest → newest)
        Job->>DB: Check external_economics_events (already applied?)
        alt Not yet applied
            Job->>DB: Apply same logic as webhook handler
            Job->>DB: INSERT external_economics_events
        else Already applied
            Job-->>Job: Skip (idempotent)
        end
    end

    Job->>Redis: SET stripe:reconcile:last_ts = max(event.created)
    Job->>Redis: DEL stripe:reconcile:{tenant}:{project} (release lock)
```

### Wallet Top-up — Insufficient Funds (Stripe Decline)

```mermaid
sequenceDiagram
    participant U as User (Browser)
    participant API as Ingress API
    participant Stripe as Stripe

    U->>API: POST /stripe/checkout/topup {amount_usd}
    API->>Stripe: Create Checkout Session
    Stripe-->>API: {checkout_url}
    API-->>U: {checkout_url}

    U->>Stripe: Attempt payment — card declined
    Stripe-->>U: Show error on Checkout page (retry or cancel)

    alt User cancels
        Stripe-->>U: Redirect to cancel_url
        Note over U,Stripe: No webhook fired. No credits added.<br/>Checkout Session expires (24h).
    else User retries with another card and succeeds
        Stripe-->>U: Redirect to success_url
        Stripe->>API: POST /webhooks/stripe (payment_intent.succeeded)
        Note over API: Normal happy path from here
    end
```

---

## Subscription Flow (Stripe)

```mermaid
sequenceDiagram
    participant U as User
    participant API as API
    participant Stripe as Stripe
    participant WH as Webhook Handler
    participant DB as PostgreSQL

    U->>API: POST /stripe/checkout/subscription {plan_id}
    API->>DB: Lookup plan → stripe_price_id
    API->>Stripe: Find or create Customer
    API->>Stripe: Create Checkout Session (mode=subscription)
    Stripe-->>U: checkout_url

    U->>Stripe: Complete subscription on Checkout page
    Stripe-->>U: Redirect to success_url

    Stripe->>WH: invoice.paid (first invoice)
    WH->>DB: UPDATE user_plans (status, period dates)
    WH->>DB: Top up user_plan_period_budget
    WH->>DB: INSERT external_economics_events (idempotent by stripe_event_id)

    loop Every billing period
        Stripe->>WH: invoice.paid
        WH->>DB: New period budget top-up (idempotent per period_key)
    end
```

---

## Subscription Plan Change Flow

When a user already has an **active** subscription and switches to a different plan,
the system must:

1. Roll over unused balance from the old subscription period to the project budget.
2. Cancel the old Stripe subscription.
3. Create a new Stripe subscription for the new plan.

Two paths trigger this: **Checkout** (user self-service) and **Admin API**.

> **Change guard (both paths).** `assert_plan_change_allowed` runs **before** any
> Stripe call. It always rejects a quota‑only target (`wallet`/`anonymous`) with
> `409 target_not_subscribable`. Self‑serve checkout additionally blocks
> `admin`→any (`admin_plan_locked`) and `free`/unsubscribed→zero‑cost
> (`free_requires_paid_plan`); paid→paid is allowed. Operator create applies only
> the quota‑only check.
>
> **Internal‑row constraint.** `chk_cp_us_stripe_ids_internal_null` permits a
> `stripe_customer_id` on an `internal` row (attached at checkout, before payment)
> but requires `stripe_subscription_id` to stay NULL until `provider` flips to
> `stripe`. The flip happens on `checkout.session.completed`/`invoice.paid` once a
> real Stripe subscription exists.

### Plan Change via Checkout (user-initiated)

```mermaid
sequenceDiagram
    participant U as User
    participant API as API
    participant Stripe as Stripe
    participant WH as Webhook Handler
    participant DB as PostgreSQL

    U->>API: POST /stripe/checkout/subscription {plan_id=new_plan}
    Note over API: User already has active subscription on old_plan

    API->>Stripe: Find or create Customer
    API->>Stripe: Create new Checkout Session (mode=subscription, new price_id)
    Stripe-->>U: checkout_url

    U->>Stripe: Complete checkout on Stripe page
    Stripe-->>U: Redirect to success_url

    Note over Stripe,WH: New subscription is created in Stripe (new_sub_id)

    Stripe->>WH: invoice.paid (new_sub_id, first invoice)
    WH->>DB: Read current user_plans (prev_sub = old_sub_id)

    WH->>DB: INSERT external_economics_events (idempotency lock)

    WH->>DB: Rollover unused balance from old period<br/>(prev_sub.next_charge_at, prev_sub.last_charged_at)<br/>→ project budget (idempotent by old period_key)

    WH->>DB: Top up new subscription period budget
    WH->>DB: Upsert user_plans (stripe_subscription_id = new_sub_id)
    WH->>DB: Mark external_economics_events = applied

    Note over WH,Stripe: Old Stripe subscription is still active at this point

    WH->>Stripe: Subscription.cancel(old_sub_id)
    Note over WH: Fire-and-forget failure is logged but does not roll back the DB transaction

    Stripe->>WH: customer.subscription.deleted (old_sub_id)
    Note over WH: old_sub_id no longer in DB → event is ignored (safe)
```

> **Important:** The rollover and DB upsert happen inside a single transaction.
> The old Stripe subscription is cancelled **after** the transaction commits.
> If the cancel call fails, an operator can cancel it manually — double billing
> does not occur because `invoice.paid` is idempotent by `period_key`.

### Plan Change via Admin API

```mermaid
sequenceDiagram
    participant Op as Operator
    participant API as API
    participant Stripe as Stripe
    participant DB as PostgreSQL

    Op->>API: POST /admin/subscriptions/create {user_id, plan_id=new_plan}
    Note over API: Detects existing active subscription (old_sub_id)

    API->>DB: Read existing subscription (provider=stripe, status=active)
    Note over API: existing_sub.next_charge_at is available → rollover needed

    API->>DB: Rollover unused balance from old period → project budget
    Note over API: Explicit synchronous rollover before Stripe cancel.<br/>Prevents race condition where customer.subscription.deleted<br/>webhook arrives after new sub_id overwrites DB record.

    API->>Stripe: Subscription.cancel(old_sub_id)

    API->>Stripe: Create new Stripe Subscription (new price_id, immediate)
    Stripe-->>API: {new_sub_id, status, latest_invoice}

    API->>DB: Upsert user_plans (stripe_subscription_id = new_sub_id)

    Note over Stripe,API: Stripe fires invoice.paid for the new subscription<br/>Webhook handler applies it idempotently (rollover already done)
```

> **Race condition prevented:** Without the explicit rollover before cancel,
> `customer.subscription.deleted` for `old_sub_id` could arrive after
> `user_plans` already holds `new_sub_id`. At that point
> `get_subscription_by_stripe_id(old_sub_id)` returns `None` and the rollover
> would be silently skipped.


---

## Subscription Renewal Failure Flow

When Stripe attempts to charge for a subscription renewal but the card is declined:

1. Stripe fires `customer.subscription.updated` with `status=past_due`.
2. The webhook handler maps every Stripe status other than `active`, `trialing` and
   `canceled` to `suspended` (`map_stripe_subscription_status_to_cp`), and writes
   `status='suspended'` to `user_plans`; `next_charge_at` stays unchanged.
   `user_plans.status` holds only `active`, `canceled` and `suspended`.
3. Stripe retries the charge according to its retry schedule (typically 3–4 attempts
   over several days). What happens after the last failure is a Stripe setting:
   cancel the subscription (`customer.subscription.deleted`), or leave it
   `past_due` or mark it `unpaid` (the row then stays `suspended`).
4. On `customer.subscription.deleted` — the webhook handler **rolls over** the unused
   balance to project budget and marks the subscription as `canceled`.

**Rollover while the payment is failing:**
While the subscription is `suspended`, `next_charge_at` is already in the past and
nothing can spend from that period (`subscription_provides_plan_budget` is false).
The subscription rollover job picks up Stripe rows in `suspended` alongside `active`
ones, so the unused balance is moved to project budget at the period end, even while
Stripe's retries are still in progress, and even if Stripe never cancels.

The job skips a row whose current period is already closed (a
`user_plan_period_budget` row with that `period_end` and `status='closed'`). A
`suspended` row keeps its old `next_charge_at`, so without that check, rows already
rolled over would be selected again on every pass, ahead of newly due rows in the
oldest-first window. A rollover that failed leaves the period open, so it is retried.
One row whose rollover fails does not stop the others: the job logs it, goes on, and
leaves it out of the rest of that run, so rows that keep failing never crowd out newly
due ones.

```mermaid
sequenceDiagram
    participant Stripe as Stripe
    participant WH as Webhook Handler
    participant Job as Rollover Job (scheduler)
    participant DB as PostgreSQL

    Note over Stripe: Renewal date arrives — charge attempt fails (insufficient funds)

    Stripe->>WH: customer.subscription.updated (status=past_due)
    WH->>DB: UPDATE user_plans SET status='suspended'
    Note over WH: next_charge_at unchanged (already in the past)

    Note over Job: Runs on cron — sweeps active, and suspended Stripe rows,<br/>where next_charge_at <= now and that period is not closed

    Job->>DB: Find subscription (status=suspended, next_charge_at <= now)
    Job->>DB: Rollover unused balance → project budget (idempotent by period_key)

    alt Stripe retries succeed
        Stripe->>WH: invoice.paid (new period)
        WH->>DB: Rollover the old period (no-op: already done by the job)
        WH->>DB: Top up new subscription period budget
        WH->>DB: UPDATE user_plans (status=active, new next_charge_at)
    else All retries exhausted, Stripe cancels
        Stripe->>WH: customer.subscription.deleted
        WH->>DB: Rollover unused balance (no-op: already done by the job)
        WH->>DB: UPDATE user_plans SET status='canceled', next_charge_at=NULL
    end
```

> **Note:** The rollover is applied once per `period_key` (an internal
> `subscription_rollover` event). Whichever of the job, `invoice.paid` and the cancel
> handler runs first moves the balance; the others move nothing.


---

## Subscription Cancel Flow

Admin calls `POST /admin/subscriptions/cancel` or user calls `POST /me/subscription/cancel`.

1. Request `cancel_at_period_end` in Stripe.
2. Record pending internal event in `external_economics_events` (`source='internal'`, `kind='subscription_cancel'`).
3. Current period balance remains usable until period end.
4. Stripe sends `customer.subscription.updated` → webhook marks as `cancel_at_period_end`.
5. On period end, Stripe sends `customer.subscription.deleted` → webhook marks as `canceled`.

If webhooks are missed, the reconcile job resolves pending subscription cancels by
querying Stripe's subscription status directly.

---

## Wallet Refund Flow

Admin calls `POST /admin/wallet/refund` with a `payment_intent_id`.

1. Immediate local debit of lifetime credits from `user_lifetime_credits`.
2. Record pending event (`source='internal'`, `kind='wallet_refund'`).
3. Issue Stripe refund via API.
4. Stripe fires `refund.updated` → webhook marks the event as `applied`.
5. If refund fails, credits are restored and the event is marked `failed`.

Admin email notifications are sent at each step.

---

## Reconcile Job — Details

**Purpose:** recover from missed webhooks. Events that Stripe fired but the service
could not process (downtime, restarts, 429 from rate limiting) are replayed.

**Location:** `src/kdcube-ai-app/kdcube_ai_app/apps/chat/ingress/economics/routines.py` → `run_stripe_reconcile_sweep_once()`

**Trigger:** cron scheduler (`stripe_reconcile_scheduler_loop`) or manually via
`POST /admin/stripe/reconcile`.

**Redis keys used:**

| Key | Type | Purpose |
|-----|------|---------|
| `stripe:reconcile:{tenant}:{project}` | String (NX+TTL) | Distributed lock — prevents concurrent runs across instances |
| `stripe:reconcile:last_ts:{tenant}:{project}` | String (int) | Watermark: Unix timestamp of the last processed Stripe event |

**Watermark behaviour:**
- On first run: defaults to `now - 24h`.
- After each successful sweep: updated to `max(event.created)` from the batch.
- Next sweep fetches only events newer than the watermark.

**Event ordering:** events are fetched from Stripe sorted ascending by `created`
(oldest first) and processed in that order. This is critical for correct causal
replay — e.g. `invoice.paid` before `customer.subscription.updated` for the same period.

**Idempotency:** all event processing checks `external_economics_events` by Stripe
event ID before applying. Safe to run multiple times.


---

## Subscription Rollover Job — Details

**Purpose:** close subscription periods that have ended; move unused balance to
project budget.

**Location:** `src/kdcube-ai-app/kdcube_ai_app/apps/chat/ingress/economics/routines.py` → `run_subscription_rollover_sweep_once()`

**Redis keys used:**

| Key | Type | Purpose |
|-----|------|---------|
| `subscription:rollover:{tenant}:{project}` | String (NX+TTL) | Distributed lock |

**Behaviour:**
- Queries `user_plans` for periods with `next_charge_at < now`.
- Sweeps up to `SUBSCRIPTION_ROLLOVER_SWEEP_LIMIT` records per invocation.
- Loops until the batch is smaller than the limit (drains the backlog).
- Moves remaining `user_plan_period_budget` balance → `tenant_project_budget`.
- Records idempotent event in `external_economics_events` per period key.

---

## Local Development — Stripe CLI

For local development you need the Stripe CLI to forward webhook events to your
local service. Without it, no payment events reach the webhook handler.

### Install

https://docs.stripe.com/stripe-cli/install

### Login

```bash
stripe login
```

### Forward webhooks to local ingress

When running the service locally (e.g. on port 8010):

```bash
stripe listen --forward-to http://localhost:8010/api/economics/webhooks/stripe
```

The CLI prints a **webhook signing secret** (`whsec_...`). Use this as
`platform.services.stripe.webhook_secret` in your local `secrets.yaml` (or as
`STRIPE_WEBHOOK_SECRET` env var for quick dev runs).


### Docker Compose

If running via docker-compose, forward to the ingress container's internal port:

```bash
stripe listen --forward-to http://localhost:8010/api/economics/webhooks/stripe
```

Or if the ingress is exposed on a different port, adjust accordingly.

> **Note:** The `bypass_throttling_patterns` for `/webhooks/stripe` in `GATEWAY_CONFIG_JSON`
> is required even locally — otherwise the gateway may throttle the Stripe CLI's
> burst of test events.

---

## Email Notifications

Admin alerts are sent for:

- Wallet refund requested / completed / failed
- Subscription cancel requested / completed / failed
- Reconcile results summary

Configuration via `get_settings()` (non-secret fields) and `get_secret()` (password):

| Variable | Source | Default | Purpose |
|----------|--------|---------|---------|
| `EMAIL_ENABLED` | `get_settings()` / env | `true` | Enable/disable email sending |
| `EMAIL_HOST` | `get_settings()` / env | _(unset)_ | SMTP host |
| `EMAIL_PORT` | `get_settings()` / env | `587` | SMTP port |
| `EMAIL_USER` | `get_settings()` / env | _(unset)_ | SMTP username |
| `EMAIL_FROM` | `get_settings()` / env | _(EMAIL_USER)_ | From address |
| `EMAIL_TO` | `get_settings()` / env | `ops@example.com` | Default recipient |
| `EMAIL_USE_TLS` | `get_settings()` / env | `true` | Enable STARTTLS |
| `platform.services.email.password` | `get_secret()` / `secrets.yaml` | _(unset)_ | SMTP password |

Set `EMAIL_*` variables via `assembly.yaml` (`notifications.email` section) or directly in `.env.ingress`.
Set the password in `secrets.yaml` under `platform.services.email.password`.

---

## Operational Checklist

- [ ] Create Stripe products/prices; store `stripe_price_id` in `plans`
- [ ] Set `platform.services.stripe.secret_key` and `platform.services.stripe.webhook_secret` in `secrets.yaml`
- [ ] Configure webhook URL in Stripe Dashboard: `POST /api/economics/webhooks/stripe`
- [ ] Add `bypass_throttling_patterns` for `^.*/webhooks/stripe$` to `GATEWAY_CONFIG_JSON`
- [ ] Enable and configure `STRIPE_RECONCILE_ENABLED` / `STRIPE_RECONCILE_CRON`
- [ ] Set `platform.services.email.password` in `secrets.yaml` and configure `notifications.email` in `assembly.yaml`
- [ ] For local dev: install Stripe CLI and run `stripe listen --forward-to ...`

---

## Notes for Integrators

- Subscriptions are mapped to per-period budgets; unused balance **does not** carry over automatically — the rollover job moves it to project budget.
- Project budget is never topped up by Stripe events directly.
- Idempotency is enforced via `external_economics_events` keyed by Stripe event ID.
- The reconcile job uses an ascending-timestamp watermark — it will not reprocess already-seen events unless the watermark Redis key is deleted.
- If `platform.services.stripe.webhook_secret` is not set, webhooks are accepted without signature verification (not recommended for production).
