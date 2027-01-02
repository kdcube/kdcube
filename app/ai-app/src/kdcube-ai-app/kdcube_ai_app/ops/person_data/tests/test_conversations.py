# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Every conversation of one person goes through the archive's own deletion, also one that an earlier run left open."""

from __future__ import annotations

import os
import uuid

import pytest

from kdcube_ai_app.ops.person_data import PersonIdentities
from kdcube_ai_app.ops.person_data.conversations import Conversations

DSN = os.environ.get("KDCUBE_TEST_POSTGRES_DSN", "")
pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(not DSN, reason="needs KDCUBE_TEST_POSTGRES_DSN")]
ANN = PersonIdentities("ann", ("agent:1",))


class _Archive:
    def __init__(self, pool, schema):
        self.pool, self.schema, self.fails, self.asked = pool, schema, False, []

    async def delete_messages(self, *, actor, user_id, conversation_id, reason):
        self.asked.append((user_id, conversation_id))
        if self.fails:
            raise RuntimeError("the store")
        for table in ("conv_messages", "conv_archive_conversations"):
            await self.pool.execute(f"DELETE FROM {self.schema}.{table} WHERE user_id = $1 AND conversation_id = $2",
                                    user_id, conversation_id)
        await self.pool.execute(f"UPDATE {self.schema}.conv_archive_deletions SET state = 'completed'")


@pytest.fixture
async def it():
    asyncpg = pytest.importorskip("asyncpg")
    pool, schema = await asyncpg.create_pool(DSN, min_size=1, max_size=2), "conv_" + uuid.uuid4().hex[:8]
    await pool.execute(f"""CREATE SCHEMA {schema};
        CREATE TABLE {schema}.conv_messages (user_id text, conversation_id text);
        CREATE TABLE {schema}.conv_archive_conversations (user_id text, conversation_id text);
        CREATE TABLE {schema}.conv_archive_deletions (scope jsonb, state text);
        INSERT INTO {schema}.conv_messages VALUES ('ann','c1'),('ann','c1'),('agent:1','c2'),('bob','c1'),('annabel','c9');
        INSERT INTO {schema}.conv_archive_conversations VALUES ('ann','c1'),('ann','old'),('bob','old');
        INSERT INTO {schema}.conv_archive_deletions VALUES
          ('{{"user_id":"ann","conversation_id":"open"}}','failed'),
          ('{{"user_id":"ann","conversation_id":"closed"}}','completed')""")
    archive = _Archive(pool, schema)
    try:
        yield Conversations(archive, pool, schema), archive, pool, schema
    finally:
        await pool.execute(f"DROP SCHEMA {schema} CASCADE")
        await pool.close()


async def test_recent_archived_and_half_deleted_ones_go_and_nobody_elses(it):
    store, archive, pool, schema = it
    assert await store.count(ANN) == 4
    assert await store.remove(ANN) == 4
    assert archive.asked == [("agent:1", "c2"), ("ann", "c1"), ("ann", "old"), ("ann", "open")]
    assert (await store.count(ANN), await store.remove(ANN)) == (0, 0)
    assert await pool.fetchval(f"SELECT count(*) FROM {schema}.conv_messages") == 2


async def test_a_deletion_that_fails_stops_it_and_stays_to_be_done(it):
    store, archive, *_ = it
    archive.fails = True
    with pytest.raises(RuntimeError):
        await store.remove(ANN)
    assert await store.count(ANN) == 4
