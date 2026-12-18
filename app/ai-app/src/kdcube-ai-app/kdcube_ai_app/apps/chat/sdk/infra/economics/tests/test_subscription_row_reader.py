# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A `user_plans` row becomes a Subscription whatever columns the table has.

Subscription reads use `SELECT *` and `RETURNING *`. On a rolling deploy an old
task reads the table after a newer release added a column, so the reader must
ignore columns it does not know, and must still read the ones it does.
"""

from __future__ import annotations

from datetime import datetime, timezone

from kdcube_ai_app.apps.chat.sdk.infra.economics.subscription import (
    Subscription,
    SubscriptionManager,
    subscription_from_row,
)


def _row(**extra):
    n = datetime(2026, 12, 1, tzinfo=timezone.utc)
    row = {
        "tenant": "t", "project": "p", "user_id": "u1", "plan_id": "pro", "status": "suspended",
        "monthly_price_cents": 1000, "started_at": n, "next_charge_at": n, "last_charged_at": n,
        "rl_month_anchor_at": None, "provider": "stripe", "stripe_customer_id": "cus_1",
        "stripe_subscription_id": "sub_1", "created_at": n, "updated_at": n,
    }
    row.update(extra)
    return row


def test_a_row_from_the_current_table_reads_with_the_new_fields_empty():
    sub = subscription_from_row(_row())
    assert sub.status == "suspended"
    assert sub.stripe_status is None and sub.payment_failed_at is None


def test_a_column_the_reader_does_not_know_is_ignored():
    sub = subscription_from_row(_row(some_later_column="x", another_one=3))
    assert isinstance(sub, Subscription)
    assert sub.stripe_subscription_id == "sub_1"


def test_the_failed_payment_columns_are_read_when_present():
    failed = datetime(2026, 12, 2, tzinfo=timezone.utc)
    sub = subscription_from_row(_row(stripe_status="past_due", payment_failed_at=failed))
    assert sub.stripe_status == "past_due" and sub.payment_failed_at == failed


def test_the_manager_reads_rows_through_the_tolerant_reader():
    mgr = SubscriptionManager.__new__(SubscriptionManager)
    sub = mgr._from_row(_row(some_later_column="x"))
    assert sub.user_id == "u1"
