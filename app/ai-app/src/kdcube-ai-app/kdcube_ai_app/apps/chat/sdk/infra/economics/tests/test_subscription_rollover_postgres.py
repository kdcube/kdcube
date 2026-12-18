# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The rollover sweep and failing Stripe payments, on a real PostgreSQL.

Runs the real SubscriptionManager sweep and the real Stripe webhook handlers
(invoice.paid, customer.subscription.deleted) on the real project schema:

  - a suspended Stripe row's period is rolled over by the sweep, once;
  - a later invoice.paid (recovery) or cancel moves nothing a second time;
  - rows already rolled over do not starve newly due rows in the LIMIT window.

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

from kdcube_ai_app.apps.chat.sdk.infra.economics.subscription import (
    SubscriptionManager,
    build_subscription_period_descriptor,
)
from kdcube_ai_app.apps.chat.sdk.infra.economics.subscription_budget import SubscriptionBudgetLimiter
from kdcube_ai_app.apps.chat.sdk.infra.economics.project_budget import ProjectBudgetLimiter
from kdcube_ai_app.apps.chat.sdk.infra.economics.stripe import StripeEconomicsWebhookHandler
from kdcube_ai_app.ops.deployment.sql.db_deployment import project_schema

DSN = os.environ.get("KDCUBE_TEST_POSTGRES_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="KDCUBE_TEST_POSTGRES_DSN is not set")

T, P = f"rollover{uuid.uuid4().hex[:8]}", "p"
SCH = project_schema(T, P)
NOW = datetime.now(timezone.utc).replace(microsecond=0)
_SCHEMA_SQL = (Path(__import__("kdcube_ai_app").__file__).parent
               / "ops" / "deployment" / "sql" / "chatbot" / "deploy-kdcube-proj-schema.sql")


@pytest.fixture(scope="module", autouse=True)
def _project_schema():
    async def create():
        c = await asyncpg.connect(DSN)
        try:
            await c.execute(_SCHEMA_SQL.read_text().replace("<SCHEMA>", SCH))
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


async def _pool():
    return await asyncpg.create_pool(DSN, min_size=1, max_size=4)


async def _reset(pool):
    async with pool.acquire() as c:
        await c.execute(f"""TRUNCATE {SCH}.user_plans, {SCH}.user_plan_period_budget,
            {SCH}.user_plan_period_ledger, {SCH}.user_plan_period_reservations,
            {SCH}.external_economics_events, {SCH}.tenant_project_budget,
            {SCH}.tenant_project_budget_ledger CASCADE""")
        await c.execute(f"""INSERT INTO {SCH}.plans (tenant, project, plan_id, provider, stripe_price_id, monthly_price_cents, active)
            VALUES ($1,$2,'pro','stripe','price_x',1000,TRUE) ON CONFLICT DO NOTHING""", T, P)


def _sub_budget(pool):
    def f(t, p, u, key, start, end):
        return SubscriptionBudgetLimiter(pg_pool=pool, tenant=t, project=p, user_id=u,
                                         period_key=key, period_start=start, period_end=end)
    return f


def _proj_budget(pool):
    return lambda t, p: ProjectBudgetLimiter(redis=None, pg_pool=pool, tenant=t, project=p)


def _handler(pool):
    h = StripeEconomicsWebhookHandler.__new__(StripeEconomicsWebhookHandler)
    from kdcube_ai_app.apps.chat.sdk.infra.economics.external_events import ExternalEconomicsLedger
    h.ledger = ExternalEconomicsLedger(pg_pool=pool)
    h.pg_pool = pool
    h.user_credits_mgr = None
    h.subscription_budget_factory = _sub_budget(pool)
    h.project_budget_factory = _proj_budget(pool)
    h.subscription_mgr = SubscriptionManager(pg_pool=pool)
    h.default_tenant, h.default_project = T, P
    h.webhook_secret = None
    h.stripe_api_key = None  # no Stripe API calls: periods come from the event

    async def _noop():
        return None
    h._ensure_stripe_api_key = _noop
    return h


async def _row(pool, *, user, sub, status, next_charge_at, price=1000):
    async with pool.acquire() as c:
        await c.execute(f"""INSERT INTO {SCH}.user_plans
            (tenant, project, user_id, plan_id, status, monthly_price_cents, next_charge_at,
             last_charged_at, provider, stripe_customer_id, stripe_subscription_id)
            VALUES ($1,$2,$3,'pro',$4,$5,$6,$7,'stripe',$8,$9)""",
            T, P, user, status, price, next_charge_at, next_charge_at - timedelta(days=30),
            f"cus_{user}", sub)


async def _fund(pool, *, user, sub, period_end, usd=10.0):
    d = build_subscription_period_descriptor(
        tenant=T, project=P, user_id=user, provider="stripe", stripe_subscription_id=sub,
        period_end=period_end, period_start=period_end - timedelta(days=30))
    b = _sub_budget(pool)(T, P, user, d["period_key"], d["period_start"], d["period_end"])
    await b.topup_subscription_budget(usd_amount=usd, request_id=f"test:fund:{d['period_key']}")
    return d["period_key"]


async def _rolled(pool, user):
    async with pool.acquire() as c:
        return int(await c.fetchval(
            f"SELECT COALESCE(SUM(rolled_over_cents),0) FROM {SCH}.user_plan_period_budget WHERE user_id=$1", user))


async def _rollover_events(pool, period_key):
    async with pool.acquire() as c:
        return await c.fetch(
            f"SELECT status FROM {SCH}.external_economics_events WHERE kind='subscription_rollover' AND external_id=$1",
            period_key)


async def _status(pool, user):
    async with pool.acquire() as c:
        return await c.fetchrow(f"SELECT status, next_charge_at FROM {SCH}.user_plans WHERE user_id=$1", user)


def _sweep(pool, limit=500):
    return SubscriptionManager(pg_pool=pool).sweep_due_subscription_rollovers(
        tenant=T, project=P, now=NOW, limit=limit, project_budget_factory=_proj_budget(pool), actor="test_sweep")


def _invoice_paid(*, user, sub, period_start, period_end, n=1):
    return {"id": f"evt_inv_{sub}_{n}", "type": "invoice.paid", "data": {"object": {
        "id": f"in_{sub}_{n}", "currency": "usd", "amount_paid": 1000, "customer": f"cus_{user}",
        "metadata": {"user_id": user, "tenant": T, "project": P, "kdcube_invoice_kind": "subscription"},
        "parent": {"subscription_details": {"subscription": sub}},
        "lines": {"data": [{"period": {"start": int(period_start.timestamp()), "end": int(period_end.timestamp())},
                            "price": {"id": "price_x"}}]},
    }}}


def _sub_event(*, user, sub, etype, stripe_status, period_end, n=1):
    return {"id": f"evt_sub_{sub}_{n}", "type": etype, "data": {"object": {
        "id": sub, "status": stripe_status,
        "metadata": {"user_id": user, "tenant": T, "project": P},
        "items": {"data": [{"current_period_end": int(period_end.timestamp())}]},
    }}}


def run(coro_fn):
    async def main():
        pool = await _pool()
        try:
            await _reset(pool)
            await coro_fn(pool)
        finally:
            await pool.close()
    asyncio.run(main())


def test_a_suspended_stripe_period_is_rolled_over_once():
    async def body(pool):
        end = NOW - timedelta(days=2)
        key = await _fund(pool, user="uA", sub="sub_A", period_end=end)
        await _row(pool, user="uA", sub="sub_A", status="suspended", next_charge_at=end)
        first = await _sweep(pool)
        second = await _sweep(pool)
        assert await _rolled(pool, "uA") == 1000, "the suspended period's $10 is moved by the sweep"
        assert [r["status"] for r in await _rollover_events(pool, key)] == ["applied"]
        assert first["moved_usd"] == 10.0 and second["moved_usd"] == 0.0
    run(body)


def test_b_recovery_invoice_paid_after_the_sweep_moves_nothing_twice():
    async def body(pool):
        end = NOW - timedelta(days=2)
        key = await _fund(pool, user="uB", sub="sub_B", period_end=end)
        await _row(pool, user="uB", sub="sub_B", status="suspended", next_charge_at=end)
        await _sweep(pool)
        res = await _handler(pool).process_event(
            _invoice_paid(user="uB", sub="sub_B", period_start=end, period_end=end + timedelta(days=30)))
        assert res.status == "ok", res
        assert await _rolled(pool, "uB") == 1000, "the old period is not moved a second time"
        assert [r["status"] for r in await _rollover_events(pool, key)] == ["applied"]
        row = await _status(pool, "uB")
        assert row["status"] == "active" and row["next_charge_at"] == end + timedelta(days=30)
    run(body)


def test_b2_recovery_before_any_sweep_rolls_the_old_period_itself():
    async def body(pool):
        end = NOW - timedelta(days=2)
        key = await _fund(pool, user="uB2", sub="sub_B2", period_end=end)
        await _row(pool, user="uB2", sub="sub_B2", status="suspended", next_charge_at=end)
        await _handler(pool).process_event(
            _invoice_paid(user="uB2", sub="sub_B2", period_start=end, period_end=end + timedelta(days=30)))
        after = await _sweep(pool)
        assert await _rolled(pool, "uB2") == 1000
        assert [r["status"] for r in await _rollover_events(pool, key)] == ["applied"]
        assert after["count"] == 0, "the recovered row is not due again"
    run(body)


def test_c_cancel_after_the_sweep_moves_nothing_twice():
    async def body(pool):
        end = NOW - timedelta(days=2)
        key = await _fund(pool, user="uC", sub="sub_C", period_end=end)
        await _row(pool, user="uC", sub="sub_C", status="suspended", next_charge_at=end)
        await _sweep(pool)
        res = await _handler(pool).process_event(_sub_event(
            user="uC", sub="sub_C", etype="customer.subscription.deleted", stripe_status="canceled", period_end=end))
        assert res.status == "ok", res
        assert await _rolled(pool, "uC") == 1000
        assert [r["status"] for r in await _rollover_events(pool, key)] == ["applied"]
        assert (await _status(pool, "uC"))["status"] == "canceled"
    run(body)


def test_d_stuck_suspended_rows_do_not_starve_a_newly_due_active_row():
    async def body(pool):
        for i in range(5):
            end = NOW - timedelta(days=20 - i)
            await _fund(pool, user=f"uS{i}", sub=f"sub_S{i}", period_end=end)
            await _row(pool, user=f"uS{i}", sub=f"sub_S{i}", status="suspended", next_charge_at=end)
        await _sweep(pool)  # rolls all five; they stay suspended, next_charge_at unchanged
        due = NOW - timedelta(hours=1)
        await _fund(pool, user="uN", sub="sub_N", period_end=due)
        await _row(pool, user="uN", sub="sub_N", status="active", next_charge_at=due)
        await _sweep(pool, limit=3)
        assert await _rolled(pool, "uN") == 1000, "the newly due active row is rolled over with limit=3"
    run(body)


def _fail_rollover_for(monkeypatch, failing: set):
    real = SubscriptionManager.rollover_unused_balance_once

    async def rollover(self, **kw):
        if kw["user_id"] in failing:
            raise RuntimeError("rollover failed (test)")
        return await real(self, **kw)
    monkeypatch.setattr(SubscriptionManager, "rollover_unused_balance_once", rollover)


def test_e_one_failing_row_does_not_stop_the_others(monkeypatch):
    _fail_rollover_for(monkeypatch, {"uF"})

    async def body(pool):
        for user, days in (("uF", 5), ("uG", 4)):
            end = NOW - timedelta(days=days)
            await _fund(pool, user=user, sub=f"sub_{user}", period_end=end)
            await _row(pool, user=user, sub=f"sub_{user}", status="suspended", next_charge_at=end)
        res = await _sweep(pool)
        assert res["failed_user_ids"] == ["uF"] and res["count"] == 1 and res["selected"] == 2
        assert await _rolled(pool, "uG") == 1000, "the row after the failing one is rolled over"
        assert await _rolled(pool, "uF") == 0
        again = await _sweep(pool)
        assert again["failed_user_ids"] == ["uF"], "the failed period stays open and is retried"
    run(body)


def test_f_the_routine_pages_past_rows_that_keep_failing(monkeypatch):
    from kdcube_ai_app.apps.chat.ingress import resolvers
    from kdcube_ai_app.apps.chat.ingress.economics import routines

    failing = {"uF0", "uF1"}
    _fail_rollover_for(monkeypatch, failing)

    async def body(pool):
        users = [("uF0", 9), ("uF1", 8), ("uH0", 7), ("uH1", 6), ("uH2", 5)]
        for user, days in users:
            end = NOW - timedelta(days=days)
            await _fund(pool, user=user, sub=f"sub_{user}", period_end=end)
            await _row(pool, user=user, sub=f"sub_{user}", status="suspended", next_charge_at=end)

        async def _pool():
            return pool

        async def _no_redis():
            return None

        class _Settings:
            TENANT, PROJECT = T, P

        monkeypatch.setattr(routines, "subscription_rollover_enabled", lambda: True)
        monkeypatch.setattr(routines, "get_settings", lambda: _Settings)
        monkeypatch.setattr(routines, "_subscription_rollover_sweep_limit", lambda: 2)
        monkeypatch.setattr(routines, "_get_redis", _no_redis)
        monkeypatch.setattr(resolvers, "get_pg_pool", _pool)

        res = await asyncio.wait_for(routines.run_subscription_rollover_sweep_once(actor="test"), timeout=30)
        assert res["count"] == 3 and res["failed"] == 2, res
        for user in ("uH0", "uH1", "uH2"):
            assert await _rolled(pool, user) == 1000, f"{user} is rolled over past the failing rows"
    run(body)
