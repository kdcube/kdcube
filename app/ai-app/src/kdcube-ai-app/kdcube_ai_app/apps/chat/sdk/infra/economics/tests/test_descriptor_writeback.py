# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The economics descriptor write-back keeps what a plan carries.

An admin change rewrites `economics.yaml` from the database. A plan's
`metadata` (where an app keeps its own per-plan settings) and any key the
database does not hold must survive that rewrite, so a later seed from the
written file restores the same plan.

All exercised with in-memory fakes, no real Postgres or Redis.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
import yaml

from kdcube_ai_app.apps.chat.sdk.infra.economics import descriptor as descriptor_mod
from kdcube_ai_app.apps.chat.sdk.infra.economics.subscription import SubscriptionPlan

CAPS = {"pb": {"agent_seats": 3, "terminal_rooms": 1, "messages_per_day": 300, "stored_bytes": 67108864}}


def _plan(plan_id: str, *, metadata=None, stripe_price_id=None, provider="internal", price=0) -> SubscriptionPlan:
    now = datetime.now(timezone.utc)
    return SubscriptionPlan(
        tenant="t", project="p", plan_id=plan_id, provider=provider,
        stripe_price_id=stripe_price_id, monthly_price_cents=price, active=True,
        metadata=metadata, created_at=now, updated_at=now, created_by=None, notes=None,
    )


class _SubscriptionManager:
    def __init__(self, plans):
        self._plans = plans

    async def list_plans(self, **_kwargs):
        return list(self._plans)


class _ControlPlane:
    """What build_economics_descriptor reads: no quota or budget rows, the given plans."""

    _redis = None
    _pg_pool = None

    def __init__(self, plans):
        self.subscription_mgr = _SubscriptionManager(plans)

    async def list_plan_quota_policies(self, **_kwargs):
        return []

    async def list_tenant_project_budget_policies(self, **_kwargs):
        return []


def _build(plans, existing=None):
    return asyncio.run(descriptor_mod.build_economics_descriptor(
        _ControlPlane(plans), tenant="t", project="p", existing=existing))


def test_a_plans_metadata_is_written_back():
    written = _build([_plan("pb-trial", metadata=CAPS)])

    assert written["plans"]["pb-trial"]["metadata"] == CAPS


def test_metadata_read_as_text_is_written_as_a_mapping():
    # A pool without a JSON codec returns JSONB as text; a value encoded twice
    # reads back as a JSON string holding JSON.
    once = _build([_plan("pb-trial", metadata=json.dumps(CAPS))])
    twice = _build([_plan("pb-trial", metadata=json.dumps(json.dumps(CAPS)))])

    assert once["plans"]["pb-trial"]["metadata"] == CAPS
    assert twice["plans"]["pb-trial"]["metadata"] == CAPS


def test_keys_the_database_does_not_hold_are_kept_and_database_fields_win():
    existing = {"plans": {"pb-pilot": {
        "provider": "stripe", "monthly_price_cents": 999, "active": False,
        "stripe_price_id": "price_old", "note": "kept", "metadata": {"old": True},
    }}}

    written = _build([_plan("pb-pilot", metadata=CAPS)], existing=existing)

    assert written["plans"]["pb-pilot"] == {
        "provider": "internal", "monthly_price_cents": 0, "active": True,
        "note": "kept", "metadata": CAPS,
    }


def test_metadata_only_the_file_declares_is_kept():
    # With enforce: false a seed never updates an existing row, so a row can lack
    # metadata the file declares; the write-back must not erase it from the file.
    existing = {"plans": {"pb-trial": {"provider": "internal", "metadata": CAPS}}}

    written = _build([_plan("pb-trial", metadata=None)], existing=existing)

    assert written["plans"]["pb-trial"]["metadata"] == CAPS


def test_a_plan_without_metadata_gets_no_metadata_key():
    written = _build([_plan("free")])

    assert "metadata" not in written["plans"]["free"]


class _SeedRecorder:
    def __init__(self):
        self.rows = []

    def execute_sql(self, sql, data=None):
        self.rows.append((sql, data))


def test_a_seed_from_the_written_file_restores_the_metadata(tmp_path, monkeypatch):
    path = tmp_path / "economics.yaml"
    path.write_text(yaml.safe_dump({"version": 1, "enforce": True, "plans": {
        "pb-trial": {"provider": "internal", "monthly_price_cents": 0, "active": True, "metadata": CAPS},
    }}))
    monkeypatch.setenv("ECONOMICS_YAML_DESCRIPTOR_PATH", str(path))

    synced = asyncio.run(descriptor_mod.sync_economics_descriptor(
        _ControlPlane([_plan("pb-trial", metadata=CAPS)]), tenant="t", project="p"))
    assert synced is True
    assert yaml.safe_load(path.read_text())["plans"]["pb-trial"]["metadata"] == CAPS

    seed_module = pytest.importorskip("kdcube_ai_app.ops.deployment.economics.economics_seed")
    recorder = _SeedRecorder()
    seed_module.seed_economics("t", "p", mgr=recorder, path=str(path))

    plan_rows = [data for sql, data in recorder.rows if ".plans (" in sql]
    seeded = {}
    for sql, data in recorder.rows:
        if ".plans (" not in sql:
            continue
        columns = [c.strip() for c in sql.split("(", 1)[1].split(")", 1)[0].split(",")]
        row = dict(zip(columns, data))
        seeded[row["plan_id"]] = row
    assert plan_rows, "the seed wrote no plan rows"
    metadata = seeded["pb-trial"]["metadata"]
    assert getattr(metadata, "adapted", metadata) == CAPS
