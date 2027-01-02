# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The platform's own hold: the account and its agents' are switched off, and every session ends.

Nothing is switched on again. When the deletion is through there is no account left; when it isn't, they stay out.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from kdcube_ai_app.auth.bundle.session_schema import TABLE_USERS, bundle_session_schema

from .look import PersonIdentities


@dataclass(frozen=True)
class AccountHold:
    pool: Any
    sessions: Any   # the session store in use, which clears its copies in Redis as well
    tenant: str
    project: str

    async def hold(self, person: PersonIdentities) -> None:
        ids = [person.subject, *person.agents]
        users = f"{bundle_session_schema(tenant=self.tenant, project=self.project)}.{TABLE_USERS}"
        # First off, then the sessions: in the other order a new one could begin in between.
        await self.pool.execute(
            f"""UPDATE {users} SET disabled = TRUE, record = jsonb_set(record, '{{disabled}}', 'true'::jsonb, true),
                       revision = revision + 1, updated_at = now()
                 WHERE tenant = $1 AND project = $2 AND subject = ANY($3::text[]) AND state = 'active'
                   AND NOT disabled""", self.tenant, self.project, ids)
        for one in ids:
            await self.sessions.invalidate_user(one)

    async def lift(self, person: PersonIdentities) -> None:
        return None


__all__ = ["AccountHold"]
