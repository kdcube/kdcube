# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""JSONB written and read the same way whatever the pool's JSON codec.

The ingress and proc pools register a JSONB codec that JSON-encodes what it
is given, so text already encoded by the caller was stored as a JSON string
instead of an object. Writes now pass JSON text with an explicit
`::text::jsonb` cast, which no codec touches, and plan reads decode metadata
that comes back as text or encoded twice.

All exercised with in-memory fakes, no real Postgres.
"""

from __future__ import annotations

from kdcube_ai_app.apps.chat.sdk.infra.economics.external_events import ExternalEconomicsLedger, LedgerKey

import asyncio
import json
from datetime import datetime, timezone

from kdcube_ai_app.apps.chat.sdk.infra.economics.stripe import StripeEconomicsAdminService
from kdcube_ai_app.apps.chat.sdk.infra.economics.subscription import (
    SubscriptionManager,
    jsonb_mapping,
)

META = {"pb": {"agent_seats": 3, "messages_per_day": 300}}


def _plan_row(metadata):
    now = datetime.now(timezone.utc)
    return {
        "tenant": "t", "project": "p", "plan_id": "pb-trial", "provider": "internal",
        "stripe_price_id": None, "monthly_price_cents": 0, "active": True, "metadata": metadata,
        "created_at": now, "updated_at": now, "created_by": None, "notes": None,
    }


class _Recorder:
    """An asyncpg connection stand-in that records each statement and its arguments."""

    def __init__(self, row=None):
        self.calls = []
        self._row = row

    async def fetchrow(self, sql, *args):
        self.calls.append((sql, args))
        return self._row

    async def fetchval(self, sql, *args):
        self.calls.append((sql, args))
        return True

    async def execute(self, sql, *args):
        self.calls.append((sql, args))
        return "UPDATE 1"


def test_upsert_plan_passes_metadata_as_json_text_cast_to_jsonb():
    conn = _Recorder(row=_plan_row(META))
    mgr = SubscriptionManager(pg_pool=None)

    asyncio.run(mgr.upsert_plan(tenant="t", project="p", plan_id="pb-trial", provider="internal",
                                metadata=META, conn=conn))

    sql, args = conn.calls[0]
    assert "($8::text)::jsonb" in sql
    assert isinstance(args[7], str) and json.loads(args[7]) == META


def test_upsert_plan_without_metadata_passes_null():
    conn = _Recorder(row=_plan_row(None))
    asyncio.run(SubscriptionManager(pg_pool=None).upsert_plan(
        tenant="t", project="p", plan_id="free", provider="internal", conn=conn))

    assert conn.calls[0][1][7] is None


def test_plan_metadata_reads_back_as_a_mapping_whatever_the_pool_returned():
    mgr = SubscriptionManager(pg_pool=None)

    as_object = mgr._plan_from_row(_plan_row(META))
    as_text = mgr._plan_from_row(_plan_row(json.dumps(META)))
    twice = mgr._plan_from_row(_plan_row(json.dumps(json.dumps(META))))
    absent = mgr._plan_from_row(_plan_row(None))

    assert as_object.metadata == META
    assert as_text.metadata == META
    assert twice.metadata == META
    assert absent.metadata is None


def test_jsonb_mapping_refuses_what_is_not_a_mapping():
    assert jsonb_mapping("not json") is None
    assert jsonb_mapping(json.dumps([1, 2])) is None
    assert jsonb_mapping({}) is None


def test_internal_event_metadata_is_json_text_cast_to_jsonb():
    conn = _Recorder(row={"status": "pending"})
    mgr = SubscriptionManager(pg_pool=None)
    asyncio.run(mgr.ledger.claim(
        conn=conn, key=LedgerKey("internal", "subscription_rollover", "k"), tenant="t", project="p",
        user_id="u", amount_cents=0, metadata={"by": "operator"}))

    sql, args = conn.calls[0]
    assert "($11::text)::jsonb" in sql
    assert json.loads(args[10]) == {"by": "operator"}


def test_internal_event_metadata_update_is_json_text_cast_to_jsonb():
    conn = _Recorder()
    service = ExternalEconomicsLedger()
    asyncio.run(service.merge_metadata(
        conn=conn, tenant="t", project="p", key=LedgerKey("internal", "wallet_refund", "k"),
        metadata={"refund_id": "re_1"}))

    sql, args = conn.calls[0]
    assert "($4::text)::jsonb" in sql
    assert json.loads(args[3]) == {"refund_id": "re_1"}
