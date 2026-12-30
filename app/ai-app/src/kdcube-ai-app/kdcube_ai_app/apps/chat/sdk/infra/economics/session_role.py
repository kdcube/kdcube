# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The plan role of a user, read from their platform session.

A turn decides admin/bypass from the authority its session carries, never from
the session's `user_type` label (enforcement.py, entrypoint_with_economic.py).
Screens and tools that show a user's plan read it here, so they show the plan
the user's turns run on.
"""

from __future__ import annotations

from typing import Any, Optional

from connection_hub.authority_projection import (
    authority_has_platform_privilege,
    project_execution_authority,
)

from kdcube_ai_app.auth.sessions import SessionManager, UserType


def plan_role_from_session(session: Any) -> str:
    """`privileged`, `anonymous` or `registered`, for `resolve_plan_id`.

    A session without an authority envelope (stored by a path that carries
    none) is decided from the roles its login recorded.
    """
    if getattr(session, "user_type", None) == UserType.ANONYMOUS:
        return "anonymous"
    authority = getattr(session, "identity_authority", None)
    if isinstance(authority, dict) and authority:
        user_id = str(getattr(session, "user_id", None) or "")
        projected = project_execution_authority(
            authority, actor_user_id=user_id, fallback_user_id=user_id,
        )
        if projected.budget_bypass:
            return "privileged"
        return "anonymous" if projected.is_anonymous else "registered"
    if authority_has_platform_privilege(getattr(session, "roles", None) or ()):
        return "privileged"
    return "registered"


async def stored_session_plan_role(
    *,
    redis: Any,
    tenant: str,
    project: str,
    user_id: str,
    authority_store: Any = None,
) -> Optional[str]:
    """The plan role of another user's active session, None when there is none.

    Read through SessionManager, which knows where the deployment keeps its
    platform sessions (the durable authority, or Redis).
    """
    if redis is None or not user_id:
        return None
    manager = SessionManager(
        "", tenant=tenant, project=project, authority_store=authority_store,
    )
    manager.redis = redis
    session = await manager.get_session_by_user_id(user_id)
    return plan_role_from_session(session) if session is not None else None
