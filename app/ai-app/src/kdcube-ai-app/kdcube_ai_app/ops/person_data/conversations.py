# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""One person's conversations, recent and archived, by the archive's own deletion.

An archive file holds many people's messages. Only the archive can write it anew without this person's, and it records
each file before it goes, so a break is finished by the next run.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .look import PersonIdentities

ACTOR = "person-deletion"


@dataclass(frozen=True)
class Conversations:
    retention: Any   # ``ConversationRetention``, with the conversation store
    pool: Any
    schema: str
    name: str = "conversations"
    why: str = "their own conversations, the archived ones too"

    async def _all(self, person: PersonIdentities) -> list[tuple[str, str]]:
        rows = await self.pool.fetch(
            f"""SELECT user_id, conversation_id FROM {self.schema}.conv_messages WHERE user_id = ANY($1::text[])
                UNION
                SELECT user_id, conversation_id FROM {self.schema}.conv_archive_conversations
                 WHERE user_id = ANY($1::text[])
                UNION
                SELECT scope->>'user_id', scope->>'conversation_id' FROM {self.schema}.conv_archive_deletions
                 WHERE state IN ('started', 'failed') AND scope->>'user_id' = ANY($1::text[])
                ORDER BY 1, 2""", [person.subject, *person.agents])
        return [(row["user_id"], row["conversation_id"]) for row in rows if row["conversation_id"]]

    async def count(self, person: PersonIdentities) -> int:
        return len(await self._all(person))

    async def remove(self, person: PersonIdentities) -> int:
        everything = await self._all(person)
        for user, conversation in everything:
            await self.retention.delete_messages(actor=ACTOR, user_id=user, conversation_id=conversation,
                                                 reason="the person's data is deleted")
        return len(everything)


__all__ = ["ACTOR", "Conversations"]
