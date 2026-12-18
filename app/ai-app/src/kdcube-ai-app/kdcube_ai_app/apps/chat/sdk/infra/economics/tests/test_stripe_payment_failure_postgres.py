# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Stripe's failed-payment state on user_plans, on a real PostgreSQL.

Runs the real Stripe webhook handlers on the real project schema:

  - customer.subscription.updated keeps Stripe's own status beside `status`;
  - invoice.payment_failed records when the failure episode began, once;
  - invoice.paid for the current period ends the episode;
  - Stripe delivers webhooks out of order: a late failure or a late `past_due`
    never marks a subscription that has since been paid;
  - the migration adds the columns to a table deployed before them.

Needs KDCUBE_TEST_POSTGRES_DSN (a disposable database, with pgvector, such as the
shared suite's run_suite_postgres.sh); skipped without it. Each run creates its own
project schema and drops it afterwards.
"""
from __future__ import annotations

import asyncio
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import asyncpg
import pytest

from kdcube_ai_app.apps.chat.sdk.infra.economics.subscription import SubscriptionManager
from kdcube_ai_app.apps.chat.sdk.infra.economics.subscription_budget import SubscriptionBudgetLimiter
from kdcube_ai_app.apps.chat.sdk.infra.economics.project_budget import ProjectBudgetLimiter
from kdcube_ai_app.apps.chat.sdk.infra.economics.stripe import StripeEconomicsWebhookHandler
from kdcube_ai_app.ops.deployment.sql.db_deployment import project_schema

DSN = os.environ.get("KDCUBE_TEST_POSTGRES_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="KDCUBE_TEST_POSTGRES_DSN is not set")

T, P = f"payfail{uuid.uuid4().hex[:8]}", "p"
SCH = project_schema(T, P)
NOW = datetime.now(timezone.utc).replace(microsecond=0)
_SQL_DIR = Path(__import__("kdcube_ai_app").__file__).parent / "ops" / "deployment" / "sql" / "chatbot"

# The renewal that fails: the row is on the period ending N_END; the failing
# invoice bills [N_END, N_END + 30 days].
N_END = NOW - timedelta(days=1)
NEXT_END = N_END + timedelta(days=30)


def _ts(dt: datetime) -> int:
    return int(dt.timestamp())


@pytest.fixture(scope="module", autouse=True)
def _project_schema():
    async def create():
        c = await asyncpg.connect(DSN)
        try:
            await c.execute((_SQL_DIR / "deploy-kdcube-proj-schema.sql").read_text().replace("<SCHEMA>", SCH))
        finally:
            await c.close()

    async def drop():
        c = await asyncpg.connect(DSN)
        try:
            await c.execute(f"DROP SCHEMA IF EXISTS {SCH} CASCADE")
        finally:
            await c.close()

    asyncio.run(create())
    yield
    asyncio.run(drop())


async def _reset(pool):
    async with pool.acquire() as c:
        await c.execute(f"""TRUNCATE {SCH}.user_plans, {SCH}.user_plan_period_budget,
            {SCH}.user_plan_period_ledger, {SCH}.user_plan_period_reservations,
            {SCH}.external_economics_events, {SCH}.tenant_project_budget,
            {SCH}.tenant_project_budget_ledger CASCADE""")
        await c.execute(f"""INSERT INTO {SCH}.plans (tenant, project, plan_id, provider, stripe_price_id, monthly_price_cents, active)
            VALUES ($1,$2,'pro','stripe','price_x',1000,TRUE) ON CONFLICT DO NOTHING""", T, P)
        await c.execute(f"""INSERT INTO {SCH}.user_plans
            (tenant, project, user_id, plan_id, status, monthly_price_cents, next_charge_at,
             last_charged_at, provider, stripe_customer_id, stripe_subscription_id)
            VALUES ($1,$2,'u1','pro','active',1000,$3,$4,'stripe','cus_1','sub_1')""",
            T, P, N_END, N_END - timedelta(days=30))


def _handler(pool):
    h = StripeEconomicsWebhookHandler.__new__(StripeEconomicsWebhookHandler)
    h.pg_pool = pool
    h.user_credits_mgr = None
    h.subscription_budget_factory = lambda t, p, u, key, start, end: SubscriptionBudgetLimiter(
        pg_pool=pool, tenant=t, project=p, user_id=u, period_key=key, period_start=start, period_end=end)
    h.project_budget_factory = lambda t, p: ProjectBudgetLimiter(redis=None, pg_pool=pool, tenant=t, project=p)
    h.subscription_mgr = SubscriptionManager(pg_pool=pool)
    h.default_tenant, h.default_project = T, P
    h.webhook_secret = None
    h.stripe_api_key = None  # no Stripe API calls: everything comes from the event

    async def _noop():
        return None
    h._ensure_stripe_api_key = _noop
    return h


def _meta():
    return {"user_id": "u1", "tenant": T, "project": P}


def _sub_updated(stripe_status: str, created: datetime, n: str):
    return {"id": f"evt_sub_{n}", "type": "customer.subscription.updated", "created": _ts(created),
            "data": {"object": {"id": "sub_1", "status": stripe_status, "metadata": _meta(),
                                "items": {"data": [{"current_period_end": _ts(NEXT_END)}]}}}}


def _invoice(kind: str, created: datetime, n: str, *, start=N_END, end=NEXT_END, attempt=1):
    return {"id": f"evt_{kind}_{n}", "type": f"invoice.{kind}", "created": _ts(created),
            "data": {"object": {
                "id": "in_renewal", "currency": "usd", "amount_paid": 1000 if kind == "paid" else 0,
                "amount_due": 1000, "attempt_count": attempt, "customer": "cus_1",
                "metadata": {**_meta(), "kdcube_invoice_kind": "subscription"},
                "parent": {"subscription_details": {"subscription": "sub_1"}},
                "lines": {"data": [{"period": {"start": _ts(start), "end": _ts(end)},
                                    "price": {"id": "price_x"}}]},
            }}}


async def _sub(pool):
    return await SubscriptionManager(pg_pool=pool).get_subscription(tenant=T, project=P, user_id="u1")


def run(body):
    async def main():
        pool = await asyncpg.create_pool(DSN, min_size=1, max_size=4)
        try:
            await _reset(pool)
            await body(pool, _handler(pool))
        finally:
            await pool.close()
    asyncio.run(main())


def test_a_failure_keeps_stripes_status_and_when_the_episode_began():
    async def body(pool, h):
        t1 = NOW - timedelta(hours=20)
        assert (await h.process_event(_sub_updated("past_due", t1, "1"))).status == "ok"
        res = await h.process_event(_invoice("payment_failed", t1, "1"))
        assert res.action == "applied", res
        sub = await _sub(pool)
        assert sub.status == "suspended" and sub.stripe_status == "past_due"
        assert sub.payment_failed_at == t1
    run(body)


def test_b_a_retrys_failure_keeps_the_first_time():
    async def body(pool, h):
        t1, t2 = NOW - timedelta(hours=20), NOW - timedelta(hours=8)
        await h.process_event(_invoice("payment_failed", t1, "1"))
        res = await h.process_event(_invoice("payment_failed", t2, "2", attempt=2))
        assert res.action == "ignored", res
        assert (await _sub(pool)).payment_failed_at == t1
    run(body)


def test_c_the_same_failure_event_twice_is_applied_once():
    async def body(pool, h):
        t1 = NOW - timedelta(hours=20)
        await h.process_event(_invoice("payment_failed", t1, "1"))
        res = await h.process_event(_invoice("payment_failed", t1, "1"))
        assert res.action == "duplicate", res
    run(body)


def test_d_the_paid_renewal_ends_the_episode():
    async def body(pool, h):
        t1, t3 = NOW - timedelta(hours=20), NOW - timedelta(hours=2)
        await h.process_event(_sub_updated("past_due", t1, "1"))
        await h.process_event(_invoice("payment_failed", t1, "1"))
        res = await h.process_event(_invoice("paid", t3, "3"))
        assert res.status == "ok", res
        sub = await _sub(pool)
        assert sub.status == "active" and sub.stripe_status == "active"
        assert sub.payment_failed_at is None
        assert sub.next_charge_at == NEXT_END
    run(body)


def test_e_a_late_failure_after_the_renewal_was_paid_changes_nothing():
    async def body(pool, h):
        t1, t3 = NOW - timedelta(hours=20), NOW - timedelta(hours=2)
        await h.process_event(_invoice("paid", t3, "3"))
        res = await h.process_event(_invoice("payment_failed", t1, "1"))
        assert res.action == "ignored", res
        sub = await _sub(pool)
        assert sub.payment_failed_at is None and sub.status == "active"
    run(body)


def test_f_a_late_past_due_after_the_renewal_was_paid_changes_nothing():
    async def body(pool, h):
        t1, t3 = NOW - timedelta(hours=20), NOW - timedelta(hours=2)
        await h.process_event(_invoice("paid", t3, "3"))
        await h.process_event(_sub_updated("active", t3, "3"))
        await h.process_event(_sub_updated("past_due", t1, "1"))
        sub = await _sub(pool)
        assert sub.status == "active" and sub.stripe_status == "active"
    run(body)


def test_g_unpaid_after_the_retries_stays_suspended_with_its_first_failure():
    async def body(pool, h):
        t1, t4 = NOW - timedelta(hours=20), NOW - timedelta(hours=1)
        await h.process_event(_sub_updated("past_due", t1, "1"))
        await h.process_event(_invoice("payment_failed", t1, "1"))
        await h.process_event(_sub_updated("unpaid", t4, "4"))
        sub = await _sub(pool)
        assert sub.status == "suspended" and sub.stripe_status == "unpaid"
        assert sub.payment_failed_at == t1
    run(body)


def test_h_a_cancel_is_recorded_whatever_arrived_before_it():
    async def body(pool, h):
        t1, t4 = NOW - timedelta(hours=20), NOW - timedelta(hours=1)
        await h.process_event(_sub_updated("unpaid", t4, "4"))
        deleted = {"id": "evt_del", "type": "customer.subscription.deleted", "created": _ts(t1),
                   "data": {"object": {"id": "sub_1", "status": "canceled", "metadata": _meta(),
                                       "items": {"data": [{"current_period_end": _ts(NEXT_END)}]}}}}
        await h.process_event(deleted)
        sub = await _sub(pool)
        assert sub.status == "canceled" and sub.stripe_status == "canceled"
    run(body)


def test_i_the_migration_adds_the_columns_to_a_table_deployed_before_them():
    async def body(pool, h):
        async with pool.acquire() as c:
            await c.execute(f"""ALTER TABLE {SCH}.user_plans
                DROP COLUMN stripe_status, DROP COLUMN stripe_status_at, DROP COLUMN payment_failed_at""")
            sub = await SubscriptionManager(pg_pool=pool).get_subscription(tenant=T, project=P, user_id="u1", conn=c)
            assert sub.stripe_status is None, "the reader works on the table before the migration"
            await c.execute((_SQL_DIR / "economics-plans-corrections.sql").read_text().replace("<SCHEMA>", SCH))
            await c.execute((_SQL_DIR / "economics-plans-corrections.sql").read_text().replace("<SCHEMA>", SCH))
            cols = {r["column_name"] for r in await c.fetch(
                "SELECT column_name FROM information_schema.columns WHERE table_schema=$1 AND table_name='user_plans'", SCH)}
        assert {"stripe_status", "stripe_status_at", "payment_failed_at"} <= cols
    run(body)
