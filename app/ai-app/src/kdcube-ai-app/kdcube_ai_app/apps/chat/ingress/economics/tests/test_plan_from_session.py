# SPDX-License-Identifier: MIT

"""The plan the billing screens show is the plan the user's turns run on."""

from __future__ import annotations

import json
import types

import pytest

from kdcube_ai_app.apps.chat.ingress.control_plane import control_plane
from kdcube_ai_app.apps.chat.ingress.economics import me
from kdcube_ai_app.apps.chat.sdk.infra.economics import profile_user_economics, session_role
from kdcube_ai_app.apps.chat.sdk.infra.economics.enforcement import (
    _subject_budget_bypass,
    _subject_plan_role,
    economics_subject_from_authority_context,
)
from kdcube_ai_app.apps.chat.sdk.infra.economics.plan_resolution import resolve_plan_id
from kdcube_ai_app.auth.session_record import user_session_storage_record
from kdcube_ai_app.auth.sessions import UserSession, UserType

ADMIN = "kdcube:role:super-admin"
MEMBER = "kdcube:role:registered"


def _authority(roles, **extra):
    # What a platform token sign-in (Cognito included) puts on the session.
    return {
        "authority_id": "kdcube.platform",
        "actor_user_id": "user-1",
        "platform_user_id": "user-1",
        "platform_roles": list(roles),
        **extra,
    }


def _session(roles, *, user_type=UserType.REGISTERED, authority=None):
    return UserSession(
        session_id="s-1", user_type=user_type, user_id="user-1", roles=list(roles),
        identity_authority=authority,
    )


LINKED_ACTOR = {
    "actor_user_id": "telegram_7", "platform_user_id": "user-1",
    "economics_user_id": "telegram_7", "economics_projection": "actor",
}

CASES = [
    pytest.param(_session([ADMIN], user_type=UserType.PRIVILEGED, authority=_authority([ADMIN])), "admin", id="admin"),
    pytest.param(_session([ADMIN], user_type=UserType.PAID, authority=_authority([ADMIN])), "admin", id="admin-labelled-paid"),
    pytest.param(_session([MEMBER], authority=_authority([MEMBER])), "free", id="member"),
    pytest.param(
        _session([MEMBER], user_type=UserType.PRIVILEGED, authority=_authority([MEMBER])), "free",
        id="privileged-label-without-the-role",
    ),
    pytest.param(
        _session([ADMIN], authority=_authority([ADMIN], economics_budget_bypass=False)), "free",
        id="bypass-explicitly-off",
    ),
    pytest.param(_session([], authority=LINKED_ACTOR), "anonymous", id="linked-actor-without-economics"),
]


@pytest.mark.parametrize("session,plan", CASES)
def test_the_screen_and_the_turn_resolve_the_same_plan(session, plan):
    subject = economics_subject_from_authority_context(
        tenant="t", project="p", identity_authority=session.identity_authority,
        actor_user_id="user-1", fallback_user_id="user-1",
    )
    turn_role = _subject_plan_role(subject, budget_bypass=_subject_budget_bypass(subject))
    screen_role = session_role.plan_role_from_session(session)

    def resolved(role):
        return resolve_plan_id(role=role, has_active_subscription=False, subscription=None)[0]

    assert resolved(screen_role) == resolved(turn_role) == plan


@pytest.mark.parametrize("roles,role", [([ADMIN], "privileged"), ([MEMBER], "registered")])
def test_a_session_without_an_authority_is_decided_from_its_roles(roles, role):
    assert session_role.plan_role_from_session(_session(roles)) == role


class _Mgr:
    """No subscription; records the plan whose policy was asked for."""

    def __init__(self):
        self.plans = []
        self.user_credits_mgr = None
        self.subscription_mgr = types.SimpleNamespace(get_subscription=self._none)

    async def _none(self, **kw):
        return None

    async def get_plan_quota_policy(self, *, plan_id, **kw):
        self.plans.append(plan_id)
        return object()


class _EmptyRedis:
    """Durable sessions are not under the plain Redis session keys."""

    async def get(self, key):
        return None


class _Store:
    def __init__(self, session):
        self.record = json.loads(json.dumps(user_session_storage_record(session)))

    async def get_session_by_user_id(self, user_id):
        return self.record if user_id == "user-1" else None


@pytest.mark.asyncio
async def test_billing_widget_shows_a_super_admin_the_admin_plan(monkeypatch):
    mgr = _Mgr()
    seen = {}

    class _Breakdown:
        def __init__(self, **kw):
            pass

        async def get_user_budget_breakdown(self, **kw):
            seen.update(kw)
            return {}

    state = types.SimpleNamespace(
        pg_pool=object(), middleware=types.SimpleNamespace(redis=_EmptyRedis()),
    )
    monkeypatch.setattr(me, "router", types.SimpleNamespace(state=state))
    monkeypatch.setattr(me, "_get_control_plane_manager", lambda router: mgr)
    monkeypatch.setattr(me, "get_settings", lambda: types.SimpleNamespace(TENANT="t", PROJECT="p"))
    monkeypatch.setattr(
        "kdcube_ai_app.apps.chat.sdk.infra.economics.user_budget.UserBudgetBreakdownService", _Breakdown,
    )

    await me.get_my_budget_breakdown(
        bundle_id=None,
        session=_session([ADMIN], user_type=UserType.PRIVILEGED, authority=_authority([ADMIN])),
    )

    assert mgr.plans == ["admin"]
    assert (seen["plan_id"], seen["plan_source"]) == ("admin", "role")


@pytest.mark.asyncio
@pytest.mark.parametrize("user_id,plan", [("user-1", "admin"), ("nobody", "free")])
async def test_admin_view_reads_the_durable_session(monkeypatch, user_id, plan):
    store = _Store(_session([ADMIN], user_type=UserType.PRIVILEGED, authority=_authority([ADMIN])))
    monkeypatch.setattr("kdcube_ai_app.auth.sessions.platform_session_store_for", lambda **kw: store)

    resolved = await control_plane._resolve_plan_id_for_user(
        mgr=_Mgr(), redis=_EmptyRedis(), tenant="t", project="p",
        user_id=user_id, role=None, explicit_plan_id=None,
    )

    assert resolved == (plan, "role")


@pytest.mark.asyncio
async def test_profile_tool_reads_the_store_it_is_given():
    store = _Store(_session([ADMIN], authority=_authority([ADMIN])))

    resolved = await profile_user_economics._resolve_plan_id_for_user(
        mgr=_Mgr(), redis=_EmptyRedis(), tenant="t", project="p",
        user_id="user-1", role=None, explicit_plan_id=None, session_store=store,
    )

    assert (resolved["plan_id"], resolved["role_source"]) == ("admin", "session")
