# SPDX-License-Identifier: MIT

"""Stripe webhook money effects against a real PostgreSQL.

Drives `StripeEconomicsWebhookHandler` with Stripe event payloads and asserts
what lands in the economics tables: the ledger row, the user's plan row, and
which budget was funded with how much. Stripe API calls are not made (no API
key is configured); the subscription period budget is a recording fake so the
assertion is on what the handler asked it to fund.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

import kdcube_ai_app.apps.chat.sdk.infra.economics.stripe as stripe_mod
from kdcube_ai_app.apps.chat.sdk.infra.economics.subscription import SubscriptionManager

USER = "user-1"


class _RecordingSubscriptionBudget:
    def __init__(self):
        self.topups = []

    async def topup_subscription_budget(self, **kw):
        self.topups.append(kw)


class _NoopProjectBudget:
    pass


def _handler(db, monkeypatch, *, user_credits_mgr=None):
    monkeypatch.setattr(stripe_mod, "_configured_stripe_secret", lambda key: "")
    budget = _RecordingSubscriptionBudget()
    handler = stripe_mod.StripeEconomicsWebhookHandler(
        pg_pool=db.pool,
        user_credits_mgr=user_credits_mgr,
        subscription_budget_factory=lambda *a: budget,
        project_budget_factory=lambda *a: _NoopProjectBudget(),
        subscription_mgr=SubscriptionManager(db.pool),
        default_tenant=db.tenant,
        default_project=db.project,
        stripe_webhook_secret="whsec_test",
    )

    async def _no_key():
        return None

    handler._ensure_stripe_api_key = _no_key
    return handler, budget


# ---------------------------------------------------------------------------
# invoice.paid: entitlement-only plans
# ---------------------------------------------------------------------------

def _invoice(db, *, plan_id: str, amount_paid: int, invoice_id: str = "in_1"):
    period_start = datetime.now(timezone.utc).replace(microsecond=0)
    period_end = period_start + timedelta(days=30)
    return {
        "id": invoice_id,
        "object": "invoice",
        "currency": "usd",
        "amount_paid": amount_paid,
        "customer": "cus_1",
        "billing_reason": "subscription_cycle",
        "metadata": {
            "tenant": db.tenant, "project": db.project, "user_id": USER,
            "plan_id": plan_id, "kdcube_invoice_kind": "subscription",
        },
        "parent": {"subscription_details": {"subscription": "sub_1"}},
        "lines": {"data": [{
            "metadata": {},
            "period": {"start": int(period_start.timestamp()), "end": int(period_end.timestamp())},
        }]},
    }


async def _seed_plan(db, plan_id: str, *, price_cents: int, metadata=None):
    await SubscriptionManager(db.pool).upsert_plan(
        tenant=db.tenant, project=db.project, plan_id=plan_id, provider="stripe",
        stripe_price_id=f"price_{plan_id}", monthly_price_cents=price_cents, metadata=metadata,
    )


async def _invoice_paid(handler, invoice):
    event = {"id": "evt_inv", "type": "invoice.paid", "data": {"object": invoice}}
    return await handler.process_event(event)


async def test_invoice_paid_funds_the_plan_budget_for_an_ordinary_plan(econ_pg, monkeypatch):
    db = econ_pg
    await _seed_plan(db, "pro", price_cents=2000)
    handler, budget = _handler(db, monkeypatch)
    res = await _invoice_paid(handler, _invoice(db, plan_id="pro", amount_paid=2000))
    assert res.action == "applied"
    assert [t["usd_amount"] for t in budget.topups] == [20.0]


async def test_invoice_paid_records_but_funds_nothing_for_an_entitlement_only_plan(econ_pg, monkeypatch):
    db = econ_pg
    await _seed_plan(db, "access", price_cents=199, metadata={"entitlement_only": True})
    handler, budget = _handler(db, monkeypatch)
    invoice = _invoice(db, plan_id="access", amount_paid=238)  # 199 + tax
    res = await _invoice_paid(handler, invoice)

    assert res.action == "applied"
    assert "entitlement-only" in res.message
    assert budget.topups == []
    rows = await db.pool.fetch(f"SELECT * FROM {db.events_table} WHERE kind='subscription_topup'")
    assert len(rows) == 1
    assert rows[0]["status"] == "applied" and rows[0]["amount_cents"] == 238
    sub = await SubscriptionManager(db.pool).get_subscription(
        tenant=db.tenant, project=db.project, user_id=USER)
    assert (sub.plan_id, sub.provider, sub.status) == ("access", "stripe", "active")

    # a redelivery stays idempotent
    again = await _invoice_paid(handler, invoice)
    assert again.action == "duplicate" and budget.topups == []


async def test_board_access_tier_invoice_records_payment_without_model_budget(econ_pg, monkeypatch):
    db = econ_pg
    plan_id = "problem-board@1-0-pro"
    await _seed_plan(db, plan_id, price_cents=1999,
                     metadata={"entitlement_only": True, "bundle_id": "problem-board@1-0"})
    handler, budget = _handler(db, monkeypatch)
    invoice = _invoice(db, plan_id=plan_id, amount_paid=1999, invoice_id="in_board_tier")
    result = await _invoice_paid(handler, invoice)
    assert result.action == "applied"
    assert budget.topups == []
    subscription = await SubscriptionManager(db.pool).get_subscription(
        tenant=db.tenant, project=db.project, user_id=USER)
    assert subscription.plan_id == plan_id and subscription.status == "active"
    duplicate = await _invoice_paid(handler, invoice)
    assert duplicate.action == "duplicate" and budget.topups == []


# ---------------------------------------------------------------------------
# payment_intent.succeeded: wallet top-ups credit the pre-tax price
# ---------------------------------------------------------------------------

NET_CENTS = 500     # a 5 USD pack
GROSS_CENTS = 595   # collected with 19% tax on top


def _credits_manager(db):
    from kdcube_ai_app.apps.chat.sdk.infra.economics.user_budget import UserCreditsManager

    return UserCreditsManager(pg_pool=db.pool)


def _payment_intent(db, *, received=GROSS_CENTS, net=str(NET_CENTS), pi_id="pi_topup_1"):
    meta = {"tenant": db.tenant, "project": db.project, "user_id": USER,
            "kdcube_invoice_kind": "wallet_topup"}
    if net is not None:
        meta[stripe_mod.TOPUP_NET_AMOUNT_METADATA_KEY] = net
    return {"id": pi_id, "object": "payment_intent", "currency": "usd",
            "amount": received, "amount_received": received, "metadata": meta}


async def _pi_succeeded(handler, pi):
    event = {"id": "evt_pi", "type": "payment_intent.succeeded", "data": {"object": pi}}
    return await handler.process_event(event)


async def _purchased_cents(db):
    return await db.pool.fetchval(
        f"SELECT purchased_cents FROM {db.schema}.user_lifetime_credits WHERE user_id=$1", USER)


async def test_taxed_topup_credits_the_pre_tax_price_and_books_the_tax_beside_it(econ_pg, monkeypatch):
    db = econ_pg
    handler, _ = _handler(db, monkeypatch, user_credits_mgr=_credits_manager(db))
    res = await _pi_succeeded(handler, _payment_intent(db))
    assert res.action == "applied"
    assert await _purchased_cents(db) == NET_CENTS
    row = await db.event_row("stripe", "user_credits", "pi_topup_1")
    assert row["amount_cents"] == NET_CENTS
    assert row["metadata"]["kdcube_gross_amount_cents"] == str(GROSS_CENTS)
    assert row["metadata"]["kdcube_tax_cents"] == str(GROSS_CENTS - NET_CENTS)


async def test_untaxed_topup_is_credited_as_received(econ_pg, monkeypatch):
    db = econ_pg
    handler, _ = _handler(db, monkeypatch, user_credits_mgr=_credits_manager(db))
    await _pi_succeeded(handler, _payment_intent(db, received=NET_CENTS))
    assert await _purchased_cents(db) == NET_CENTS
    row = await db.event_row("stripe", "user_credits", "pi_topup_1")
    assert "kdcube_tax_cents" not in row["metadata"]


async def test_topup_without_a_net_figure_credits_the_amount_received(econ_pg, monkeypatch):
    """A PaymentIntent created before checkout stamped the net figure."""
    db = econ_pg
    handler, _ = _handler(db, monkeypatch, user_credits_mgr=_credits_manager(db))
    await _pi_succeeded(handler, _payment_intent(db, net=None))
    assert await _purchased_cents(db) == GROSS_CENTS


async def test_net_larger_than_the_amount_received_credits_the_amount_received(econ_pg, monkeypatch):
    db = econ_pg
    handler, _ = _handler(db, monkeypatch, user_credits_mgr=_credits_manager(db))
    await _pi_succeeded(handler, _payment_intent(db, received=400, net="500"))
    assert await _purchased_cents(db) == 400


@pytest.mark.parametrize("raw", ["", "  ", "abc", "0", "-5", None])
def test_net_topup_cents_falls_back_to_the_amount_received(raw):
    meta = {} if raw is None else {stripe_mod.TOPUP_NET_AMOUNT_METADATA_KEY: raw}
    assert stripe_mod.net_topup_cents(meta, GROSS_CENTS) == GROSS_CENTS


def test_net_topup_cents_honours_a_usable_net():
    key = stripe_mod.TOPUP_NET_AMOUNT_METADATA_KEY
    assert stripe_mod.net_topup_cents({key: "500"}, 595) == 500
    assert stripe_mod.net_topup_cents({key: " 500 "}, 595) == 500
    assert stripe_mod.net_topup_cents({key: "595"}, 595) == 595


# ---------------------------------------------------------------------------
# Stripe Customers carry an opaque reference, not the platform user id
# ---------------------------------------------------------------------------

SECRET = "test-platform-secret"


def _with_secret(monkeypatch, value):
    async def _get_secret(key, default=None):
        assert key == "platform.services.session_token.secret"
        return value

    monkeypatch.setattr(stripe_mod, "get_secret", _get_secret)


async def test_customer_fields_carry_no_user_id(monkeypatch):
    _with_secret(monkeypatch, SECRET)
    user_id = "internal:idp:alice@example.com"
    fields = await stripe_mod.stripe_customer_fields("t", "p", user_id)
    ref = fields["metadata"][stripe_mod.CUSTOMER_REF_METADATA_KEY]
    assert fields["metadata"] == {"tenant": "t", "project": "p", stripe_mod.CUSTOMER_REF_METADATA_KEY: ref}
    assert user_id not in fields["description"] and "alice" not in repr(fields)
    assert ref == stripe_mod.stripe_customer_ref(SECRET, user_id)
    assert ref == (await stripe_mod.stripe_customer_fields("t", "p", user_id))["metadata"][
        stripe_mod.CUSTOMER_REF_METADATA_KEY]
    assert ref != stripe_mod.stripe_customer_ref(SECRET, "someone-else")
    assert ref != stripe_mod.stripe_customer_ref("another-secret", user_id)


async def test_customer_ref_without_the_secret_is_random(monkeypatch):
    _with_secret(monkeypatch, None)
    a = await stripe_mod.stripe_customer_fields("t", "p", USER)
    b = await stripe_mod.stripe_customer_fields("t", "p", USER)
    ref_a = a["metadata"][stripe_mod.CUSTOMER_REF_METADATA_KEY]
    assert ref_a.startswith("cr_") and ref_a != b["metadata"][stripe_mod.CUSTOMER_REF_METADATA_KEY]
    assert USER not in repr(a)


async def test_checkout_customer_is_created_opaque_and_mapped_in_user_plans(econ_pg, monkeypatch):
    import types

    from kdcube_ai_app.apps.chat.ingress.economics import stripe_router

    db = econ_pg
    _with_secret(monkeypatch, SECRET)
    created = []

    class _Customer:
        @staticmethod
        def create(**kw):
            created.append(kw)
            return types.SimpleNamespace(id="cus_new")

    monkeypatch.setattr(stripe_router.router, "state", types.SimpleNamespace(pg_pool=db.pool), raising=False)
    mgr = types.SimpleNamespace(subscription_mgr=SubscriptionManager(db.pool))
    customer_id = await stripe_router._resolve_stripe_customer(
        mgr, types.SimpleNamespace(Customer=_Customer), db.tenant, db.project, USER)

    assert customer_id == "cus_new"
    assert "user_id" not in created[0]["metadata"] and USER not in created[0]["description"]
    mapped = await db.pool.fetchval(
        f"SELECT user_id FROM {db.schema}.user_plans WHERE stripe_customer_id='cus_new'")
    assert mapped == USER


def _invoice_without_user(db, *, plan_id="pro", invoice_id="in_opaque"):
    invoice = _invoice(db, plan_id=plan_id, amount_paid=2000, invoice_id=invoice_id)
    invoice["customer"] = "cus_opaque"
    del invoice["metadata"]["user_id"]
    return invoice


async def test_invoice_paid_resolves_an_opaque_customer_through_user_plans(econ_pg, monkeypatch):
    db = econ_pg
    await _seed_plan(db, "pro", price_cents=2000)
    await db.pool.execute(
        f"INSERT INTO {db.schema}.user_plans (tenant, project, user_id, status, provider, stripe_customer_id)"
        " VALUES ($1,$2,$3,'active','internal','cus_opaque')",
        db.tenant, db.project, USER)
    handler, budget = _handler(db, monkeypatch)
    res = await _invoice_paid(handler, _invoice_without_user(db))
    assert res.action == "applied" and res.user_id == USER
    assert [t["usd_amount"] for t in budget.topups] == [20.0]


async def test_invoice_paid_prefers_a_legacy_customers_metadata(econ_pg, monkeypatch):
    """A customer created before opaque references still names its user in its
    own metadata; that wins, and user_plans is not consulted."""
    db = econ_pg
    await _seed_plan(db, "pro", price_cents=2000)
    handler, budget = _handler(db, monkeypatch)
    handler._fetch_customer_meta = lambda customer_id: {"user_id": "legacy-user"}

    async def _no_lookup(*a, **kw):
        raise AssertionError("user_plans must not be consulted when metadata names the user")

    handler._user_for_stripe_customer = _no_lookup
    res = await _invoice_paid(handler, _invoice_without_user(db))
    assert res.action == "applied" and res.user_id == "legacy-user"


async def test_invoice_paid_for_an_unknown_customer_is_ignored(econ_pg, monkeypatch):
    db = econ_pg
    handler, budget = _handler(db, monkeypatch)
    res = await _invoice_paid(handler, _invoice_without_user(db))
    assert res.action == "ignored" and budget.topups == []


# ---------------------------------------------------------------------------
# wallet refunds of a taxed top-up debit the wallet in proportion
# ---------------------------------------------------------------------------

class _FakeStripe:
    def __init__(self, pi):
        self.refunds = []
        outer = self

        class PaymentIntent:
            @staticmethod
            def retrieve(pi_id, **kw):
                return pi

        class Refund:
            @staticmethod
            def create(**kw):
                outer.refunds.append(kw)
                return {"id": "re_1", "status": "pending"}

        self.PaymentIntent = PaymentIntent
        self.Refund = Refund


def _admin_service(db, monkeypatch, fake_stripe):
    async def _no_email(**kw):
        return None

    monkeypatch.setattr(stripe_mod, "send_admin_email", _no_email)
    svc = stripe_mod.StripeEconomicsAdminService(
        pg_pool=db.pool, user_credits_mgr=_credits_manager(db),
        subscription_mgr=SubscriptionManager(db.pool), stripe_api_key="sk_test",
    )
    svc._stripe = lambda: fake_stripe
    return svc


@pytest.mark.parametrize("received, refund_usd, expected_wallet_debit, expected_left", [
    (GROSS_CENTS, None, NET_CENTS, 0),        # full refund of a taxed top-up
    (GROSS_CENTS, 2.975, 250, 250),           # half the money back, half the credit gone
    (NET_CENTS, None, NET_CENTS, 0),          # untaxed: unchanged behaviour
])
async def test_wallet_refund_debits_what_the_top_up_credited(
        econ_pg, monkeypatch, received, refund_usd, expected_wallet_debit, expected_left):
    db = econ_pg
    pi = _payment_intent(db, received=received)
    handler, _ = _handler(db, monkeypatch, user_credits_mgr=_credits_manager(db))
    await _pi_succeeded(handler, pi)
    assert await _purchased_cents(db) == NET_CENTS

    fake = _FakeStripe({**pi, "charges": {"data": []}})
    svc = _admin_service(db, monkeypatch, fake)
    res = await svc.request_wallet_refund(
        tenant=db.tenant, project=db.project, user_id=USER,
        payment_intent_id=pi["id"], usd_amount=refund_usd)

    money_cents = received if refund_usd is None else int(round(refund_usd * 100))
    assert fake.refunds[0]["amount"] == money_cents
    assert await _purchased_cents(db) == expected_left
    assert round(res["credit_usd"] * 100) == expected_wallet_debit
    row = await db.pool.fetchrow(
        f"SELECT amount_cents, metadata FROM {db.events_table} WHERE source='internal' AND kind='wallet_refund'")
    assert row["amount_cents"] == expected_wallet_debit
    assert row["metadata"]["refund_cents"] == money_cents

@pytest.mark.parametrize("kind", ["checkout", "payment", "invoice", "subscription", "refund"])
@pytest.mark.parametrize("legacy", [False, True])
async def test_payment_handlers_resolve_customer_mapping(econ_pg, monkeypatch, kind, legacy):
    db = econ_pg
    await _seed_plan(db, "pro", price_cents=2000)
    await db.pool.execute(
        f"INSERT INTO {db.schema}.user_plans (tenant, project, user_id, status, provider, stripe_customer_id)"
        " VALUES ($1,$2,$3,'active','internal','cus_mapped')", db.tenant, db.project, USER)
    handler, _ = _handler(db, monkeypatch, user_credits_mgr=_credits_manager(db))
    meta = {"tenant": db.tenant, "project": db.project, "plan_id": "pro",
            "kdcube_customer_ref": "cu_opaque", "kdcube_invoice_kind": "subscription"}
    if legacy:
        meta["user_id"] = USER
    event = {"id": "evt_mapping"}
    if kind == "checkout":
        obj = {"id": "cs_mapping", "customer": "cus_mapped", "subscription": "sub_mapping", "metadata": meta}
        result = await handler._handle_checkout_session_completed(event, obj)
    elif kind == "payment":
        obj = _payment_intent(db, received=NET_CENTS)
        obj.update(customer="cus_mapped", metadata={**meta, "kdcube_invoice_kind": "wallet_topup"})
        result = await handler._handle_payment_intent_succeeded(event, obj)
    elif kind == "invoice":
        obj = _invoice(db, plan_id="pro", amount_paid=2000)
        obj.update(customer="cus_mapped", metadata=meta)
        obj["lines"] = {"data": []}
        result = await handler._handle_invoice_paid(event, obj)
    elif kind == "subscription":
        obj = {"id": "sub_mapping", "customer": "cus_mapped", "metadata": meta,
               "status": "active", "items": {"data": []}}
        result = await handler._handle_subscription_event(event, obj)
    else:
        obj = {"id": "re_mapping", "payment_intent": "pi_mapping", "metadata": meta,
               "status": "succeeded", "amount": 100, "currency": "usd"}
        handler._stripe = lambda: _FakeStripe({"customer": "cus_mapped"})
        result = await handler._handle_refund_updated(event, obj)
    assert result.status == "ok", result
    assert result.user_id == USER


async def test_customer_mapping_rejects_disagreeing_legacy_user(econ_pg):
    db = econ_pg
    await db.pool.execute(
        f"INSERT INTO {db.schema}.user_plans (tenant, project, user_id, status, provider, stripe_customer_id)"
        " VALUES ($1,$2,$3,'active','internal','cus_mapped')", db.tenant, db.project, USER)
    with pytest.raises(ValueError, match="disagrees"):
        await stripe_mod.user_for_stripe_customer(db.pool, db.tenant, db.project, "cus_mapped", "someone-else")
    assert await stripe_mod.user_for_stripe_customer(db.pool, db.tenant, db.project, "cus_unknown") is None


@pytest.mark.parametrize("event_type", ["refund.created", "refund.updated"])
@pytest.mark.parametrize("via_payment_intent", [False, True])
async def test_unmapped_refund_is_ignored_without_financial_effects(
        econ_pg, monkeypatch, event_type, via_payment_intent):
    db = econ_pg
    handler, budget = _handler(db, monkeypatch, user_credits_mgr=_credits_manager(db))
    refund = {"id": "re_unknown", "status": "succeeded", "amount": 100,
              "currency": "usd", "metadata": {"tenant": db.tenant, "project": db.project}}
    if via_payment_intent:
        refund["payment_intent"] = "pi_unknown"
        handler._stripe = lambda: _FakeStripe({"customer": "cus_unknown"})
    else:
        refund["customer"] = "cus_unknown"
    result = await handler.process_event({
        "id": "evt_unknown", "type": event_type, "data": {"object": refund},
    })
    assert (result.status, result.action) == ("ok", "ignored")
    assert result.user_id is None
    assert await db.event_count() == 0
    assert budget.topups == []


async def test_refund_customer_lookup_database_failure_remains_retryable(econ_pg, monkeypatch):
    handler, _ = _handler(econ_pg, monkeypatch)

    async def unavailable(*args, **kwargs):
        raise ConnectionError("customer mapping database unavailable")

    monkeypatch.setattr(stripe_mod, "user_for_stripe_customer", unavailable)
    result = await handler.process_event({
        "id": "evt_db_failure", "type": "refund.updated", "data": {"object": {
            "id": "re_db_failure", "customer": "cus_unknown", "status": "succeeded",
            "amount": 100, "currency": "usd", "metadata": {},
        }},
    })
    assert (result.status, result.action) == ("error", "failed")
    assert "database unavailable" in result.message
    assert await econ_pg.event_count() == 0


@pytest.mark.parametrize("legacy", [False, True])
async def test_refund_uses_customer_mapping_and_sends_opaque_metadata(econ_pg, monkeypatch, legacy):
    db = econ_pg
    await db.pool.execute(
        f"INSERT INTO {db.schema}.user_plans (tenant, project, user_id, status, provider, stripe_customer_id)"
        " VALUES ($1,$2,$3,'active','internal','cus_mapped')", db.tenant, db.project, USER)
    pi = _payment_intent(db, received=NET_CENTS)
    pi["customer"] = "cus_mapped"
    if not legacy:
        pi["metadata"].pop("user_id", None)
    handler, _ = _handler(db, monkeypatch, user_credits_mgr=_credits_manager(db))
    await _pi_succeeded(handler, pi)
    fake = _FakeStripe({**pi, "charges": {"data": []}})
    svc = _admin_service(db, monkeypatch, fake)
    await svc.request_wallet_refund(tenant=db.tenant, project=db.project, user_id=USER,
                                    payment_intent_id=pi["id"])
    metadata = fake.refunds[0]["metadata"]
    assert "user_id" not in metadata and metadata["kdcube_customer_ref"]
    assert USER not in metadata.values()


async def test_admin_subscription_metadata_is_opaque_and_mapping_is_saved(econ_pg, monkeypatch):
    from types import SimpleNamespace
    db = econ_pg
    await _seed_plan(db, "pro", price_cents=2000)
    sent = []
    fake = SimpleNamespace(
        Customer=SimpleNamespace(create=lambda **kw: {"id": "cus_admin"}),
        Subscription=SimpleNamespace(create=lambda **kw: (
            sent.append(kw) or {"id": "sub_admin", "status": "incomplete", "latest_invoice": {}})))
    service = stripe_mod.StripeSubscriptionService(
        pg_pool=db.pool, subscription_mgr=SubscriptionManager(db.pool),
        default_tenant=db.tenant, default_project=db.project, stripe_api_key="sk_test")
    monkeypatch.setattr(service, "_stripe", lambda: fake)
    await service.create_subscription(
        tenant=db.tenant, project=db.project, user_id=USER, plan_id="pro",
        stripe_price_id="price_pro", metadata={"user_id": USER})
    assert "user_id" not in sent[0]["metadata"]
    assert sent[0]["metadata"]["kdcube_customer_ref"]
    assert await stripe_mod.user_for_stripe_customer(db.pool, db.tenant, db.project, "cus_admin") == USER


async def test_refund_rejects_another_customers_payment_before_debit(econ_pg, monkeypatch):
    db = econ_pg
    await db.pool.execute(
        f"INSERT INTO {db.schema}.user_plans (tenant, project, user_id, status, provider, stripe_customer_id)"
        " VALUES ($1,$2,$3,'active','internal','cus_mapped')", db.tenant, db.project, USER)
    pi = _payment_intent(db, received=NET_CENTS)
    pi["customer"] = "cus_mapped"
    pi["metadata"].pop("user_id", None)
    fake = _FakeStripe({**pi, "charges": {"data": []}})
    svc = _admin_service(db, monkeypatch, fake)
    with pytest.raises(ValueError, match="Customer does not match"):
        await svc.request_wallet_refund(tenant=db.tenant, project=db.project,
                                        user_id="someone-else", payment_intent_id=pi["id"])
    assert fake.refunds == []
    assert await db.pool.fetchval(f"SELECT count(*) FROM {db.events_table}") == 0
