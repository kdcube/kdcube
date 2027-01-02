"""A deletion's stored objects, each with a ledger row, on a real PostgreSQL and a file store.

Every body and attachment a deletion removes is planned in
`conv_archive_deletion_objects` before the first is deleted, and ends
`deleted` or `absent`. Runs only with KDCUBE_TEST_POSTGRES_DSN (a disposable
database with pgvector).
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from kdcube_ai_app.apps.chat.sdk.context.vector.conv_cold import ConversationColdArchive
from kdcube_ai_app.apps.chat.sdk.context.vector.conv_index import ConvIndex
from kdcube_ai_app.apps.chat.sdk.context.vector.conv_retention import (
    ConversationDeleteIncomplete,
    ConversationRetention,
    MessageAgeWindow,
)
from kdcube_ai_app.apps.chat.sdk.storage.conversation_store import ConversationStore


@pytest.fixture
async def env(tmp_path):
    dsn = os.environ.get("KDCUBE_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("KDCUBE_TEST_POSTGRES_DSN is not set")
    import asyncpg

    schema = f"conv_objects_{uuid.uuid4().hex[:8]}"
    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=4)
    sql = (Path(__file__).parents[1] / "conv_index.sql").read_text().replace("<SCHEMA>", schema)
    async with pool.acquire() as con:
        await con.execute("CREATE EXTENSION IF NOT EXISTS vector")
        await con.execute(f"CREATE SCHEMA {schema}")
        await con.execute(sql)
    store = ConversationStore(storage_uri=tmp_path.as_uri())

    def retention_for(project: str) -> ConversationRetention:
        archive = ConversationColdArchive(store.backend, tenant="t", project=project)
        return ConversationRetention(pool=pool, schema=schema, archive=archive, store=store)

    try:
        yield pool, schema, store, retention_for, tmp_path
    finally:
        async with pool.acquire() as con:
            await con.execute(f"DROP SCHEMA {schema} CASCADE")
        await pool.close()


async def _conversation(pool, schema, store, *, project="p", user="u1", conversation="c1", turns=2,
                        files=2, bundle="app@1-0", tags=()):
    """Messages with stored bodies, and attachments in the conversation's folder; returns the attachment keys."""
    keys = []
    for t in range(turns):
        turn = f"turn_{t}"
        uri, _mid, _rn = await store.put_message(
            tenant="t", project=project, user=user, fingerprint=None, conversation_id=conversation,
            turn_id=turn, role="user", text=f"message {t}", bundle_id=bundle,
        )
        async with pool.acquire() as con:
            await con.execute(
                f"INSERT INTO {schema}.conv_messages (user_id, bundle_id, conversation_id, role, text, hosted_uri,"
                f" turn_id, tags) VALUES ($1, $2, $3, 'user', $4, $5, $6, $7::text[])",
                user, bundle, conversation, f"message {t}", uri, turn, list(tags),
            )
        for f in range(files):
            _uri, key, _rn = await store.put_attachment(
                tenant="t", project=project, user=user, fingerprint=None, conversation_id=conversation,
                turn_id=turn, filename=f"file{f}.bin", data=b"x" * (10 + f), origin="user",
                name=f"{conversation}-{t}-{f}.bin",
            )
            keys.append(key)
    return sorted(keys)


async def _objects(pool, schema, deletion_id=None):
    async with pool.acquire() as con:
        rows = await con.fetch(
            f"SELECT deletion_id, kind, key, size, state FROM {schema}.conv_archive_deletion_objects"
            + (" WHERE deletion_id = $1" if deletion_id else "") + " ORDER BY deletion_id, key",
            *([deletion_id] if deletion_id else []),
        )
    return [dict(r) for r in rows]


async def _deletions(pool, schema):
    async with pool.acquire() as con:
        return [dict(r) for r in await con.fetch(
            f"SELECT deletion_id, state, error, body_objects FROM {schema}.conv_archive_deletions ORDER BY created_at")]


def _older_attachments(root, keys, day):
    for key in keys:
        os.utime(root / key, (day.timestamp(), day.timestamp()))


@pytest.mark.asyncio
async def test_nightly_expiry_counts_only_the_oldest_days_and_replays_a_failed_age_scope(env, monkeypatch):
    pool, schema, store, retention_for, root = env
    retention = retention_for("p")
    # Start with the check constraint installed by the previous table definition.
    async with pool.acquire() as con:
        await con.execute(f"""
            ALTER TABLE {schema}.conv_archive_deletion_objects
                DROP CONSTRAINT conv_deletion_object_kind,
                ADD CONSTRAINT conv_archive_deletion_objects_kind_check CHECK (kind IN ('attachment', 'body'))
        """)
        migration = (Path(__file__).parents[1] / "conv_index.sql").read_text().replace("<SCHEMA>", schema)
        await con.execute(migration)
        await con.execute(migration)
    app = "app@1-0"
    day = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=35)
    bodies = {}

    async def put(name, at, bundle=app):
        uri, _, _ = await store.put_message(
            tenant="t", project="p", user="u1", fingerprint=None, conversation_id="c1",
            turn_id=name, role="user", text=name, bundle_id=bundle,
        )
        bodies[name] = uri
        async with pool.acquire() as con:
            await con.execute(
                f"""
                INSERT INTO {schema}.conv_messages (user_id, bundle_id, conversation_id, role, text, hosted_uri, ts)
                VALUES ('u1', $1, 'c1', 'user', $2, $3, $4)
                """,
                bundle, name, uri, at,
            )

    await put("old cold", day)
    await put("other app", day, "b2")
    await put("next UTC day", day + timedelta(days=1))
    await retention.archive_before(day + timedelta(days=2))
    await put("old hot", day + timedelta(hours=12))
    await put("at cutoff", day + timedelta(days=2))
    attachments = await _conversation(pool, schema, store, turns=1, files=1, bundle="b2")

    cutoff = day + timedelta(days=2)
    window, candidates, deferred = await retention.plan_app_message_expiry(bundle_id=app, cutoff=cutoff, max_days=1)
    assert window == MessageAgeWindow(day, day + timedelta(days=1))
    assert candidates == [("u1", "c1")]
    no_deferred = {"skipped_open_deletions": 0, "overdue_open_deletions": 0}
    assert deferred == no_deferred
    before = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
    assert await retention.count_app_message_expiry(bundle_id=app, cutoff=cutoff, max_days=1) == {
        "hot_rows": 1, "cold_rows": 1, "body_objects": 2, **no_deferred,
    }
    assert await _deletions(pool, schema) == []
    assert {path: path.read_bytes() for path in root.rglob("*") if path.is_file()} == before

    async def interrupt(*args, **kwargs):
        raise RuntimeError("interrupted after hot deletion")

    with monkeypatch.context() as interrupted:
        interrupted.setattr(retention, "_apply_cold_deletion", interrupt)
        with pytest.raises(ConversationDeleteIncomplete, match="interrupted after hot deletion"):
            await retention.delete_messages(
                actor="system", user_id="u1", conversation_id="c1", bundle_id=app, age_window=window,
            )

    (pending,) = await retention.unfinished_conversation_deletions()
    assert (pending["user_id"], pending["conversation_id"], pending["bundle_id"], pending["age_window"]) == (
        "u1", "c1", app, window,
    )
    await retention.delete_messages(
        actor="system", user_id=pending["user_id"], conversation_id=pending["conversation_id"],
        bundle_id=pending["bundle_id"], age_window=pending["age_window"],
    )
    async with pool.acquire() as con:
        hot = await con.fetch(f"SELECT text FROM {schema}.conv_messages")
    assert {row["text"] for row in hot} == {"at cutoff", "message 0"}
    cold = await retention.fetch_cold(from_ts=day)
    assert {row["text"] for row in cold} == {"other app", "next UTC day"}
    for name in ("old cold", "old hot"):
        assert not await store.backend.exists_a(store._rel_from_uri_or_path(bodies[name]))
    for name in ("other app", "next UTC day", "at cutoff"):
        assert await store.backend.exists_a(store._rel_from_uri_or_path(bodies[name]))
    for key in attachments:
        assert await store.backend.exists_a(key)
    assert await retention.unfinished_conversation_deletions() == []
    assert await retention.plan_app_message_expiry(bundle_id=app, cutoff=cutoff, max_days=1) == (
        MessageAgeWindow(day + timedelta(days=1), cutoff), [("u1", "c1")], no_deferred,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("survivor", [None, "hot", "cold"])
async def test_age_expiry_takes_attachments_only_after_the_last_message_in_either_tier(env, survivor):
    pool, schema, store, retention_for, root = env
    retention = retention_for("p")
    day = datetime(2026, 9, 1, tzinfo=timezone.utc)
    next_day = day + timedelta(days=1)
    attachments = await _conversation(pool, schema, store, turns=1)
    _older_attachments(root, attachments, day)
    other_project = await _conversation(pool, schema, store, project="other", user="neighbor", turns=1)
    async with pool.acquire() as con:
        await con.execute(f"UPDATE {schema}.conv_messages SET ts = $1 WHERE user_id = 'u1'", day)

    if survivor == "cold":
        await _conversation(pool, schema, store, turns=1, files=0, bundle="other@1-0")
        async with pool.acquire() as con:
            await con.execute(f"UPDATE {schema}.conv_messages SET ts = $1 WHERE bundle_id = 'other@1-0'", day)
    await retention.archive_before(next_day)
    if survivor == "hot":
        await _conversation(pool, schema, store, turns=1, files=0, bundle="other@1-0")

    result = await retention.delete_messages(actor="system", user_id="u1", conversation_id="c1",
                                             bundle_id="app@1-0", age_window=MessageAgeWindow(day, next_day))
    assert result["cold_rows"] == 1
    expected_attachments = attachments if survivor is None else []
    assert result["attachment_objects"] == len(expected_attachments)
    ledger = await _objects(pool, schema, result["deletion_id"])
    assert [row["key"] for row in ledger if row["kind"] == "attachment" and row["state"] == "deleted"] == expected_attachments
    for key in attachments:
        assert await store.backend.exists_a(key) == (survivor is not None)
    for key in other_project:
        assert await store.backend.exists_a(key)


@pytest.mark.asyncio
async def test_age_expiry_preserves_an_upload_indexed_while_listing_the_final_attachments(env, monkeypatch):
    pool, schema, store, retention_for, root = env
    retention = retention_for("p")
    index = ConvIndex(pool=pool, schema=schema)
    day = datetime(2026, 9, 1, tzinfo=timezone.utc)
    (old_key,) = await _conversation(pool, schema, store, turns=1, files=1)
    _older_attachments(root, [old_key], day)
    async with pool.acquire() as con:
        await con.execute(f"UPDATE {schema}.conv_messages SET ts = $1", day)

    list_files = store.backend.list_files_a
    incoming_key = None

    async def list_during_upload(folder):
        nonlocal incoming_key
        if incoming_key is None:
            state_uri, _, _ = await store.put_message(
                tenant="t", project="p", user="u1", fingerprint=None, conversation_id="c1",
                turn_id="conv", role="artifact", text="", bundle_id="other@1-0",
            )
            new_state = await index.try_set_conversation_state_cas(
                user_id="u1", conversation_id="c1", new_state="in_progress", hosted_uri=state_uri,
                now_ts=datetime.now(timezone.utc).isoformat(), bundle_id="other@1-0", last_turn_id="incoming",
            )
            assert new_state["ok"]
            _, incoming_key, _ = await store.put_attachment(
                tenant="t", project="p", user="u1", fingerprint=None, conversation_id="c1",
                turn_id="incoming", filename="fresh.txt", data=b"fresh upload", origin="user",
            )
        return await list_files(folder)

    monkeypatch.setattr(store.backend, "list_files_a", list_during_upload)
    result = await retention.delete_messages(actor="system", user_id="u1", conversation_id="c1",
                                             bundle_id="app@1-0", age_window=MessageAgeWindow(day, day + timedelta(days=1)))
    assert result["hot_rows"] == 1
    assert result["attachment_objects"] == 0
    assert incoming_key is not None and await store.backend.exists_a(incoming_key)
    assert await store.backend.exists_a(old_key)
    assert await index.open_conversation_deletion(user_id="u1", conversation_id="c1") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("eventually_indexed", [True, False])
async def test_age_expiry_defers_a_file_written_before_its_first_row(env, eventually_indexed):
    pool, schema, store, retention_for, root = env
    retention = retention_for("p")
    index = ConvIndex(pool=pool, schema=schema)
    day = datetime(2026, 9, 1, tzinfo=timezone.utc)
    (old_key,) = await _conversation(pool, schema, store, turns=1, files=1)
    _older_attachments(root, [old_key], day)
    async with pool.acquire() as con:
        await con.execute(f"UPDATE {schema}.conv_messages SET ts = $1", day)
    _, incoming_key, _ = await store.put_attachment(
        tenant="t", project="p", user="u1", fingerprint=None, conversation_id="c1",
        turn_id="incoming", filename="fresh.txt", data=b"fresh upload", origin="user",
    )
    scope = dict(actor="system", user_id="u1", conversation_id="c1", bundle_id="app@1-0",
                 age_window=MessageAgeWindow(day, day + timedelta(days=1)))

    with pytest.raises(ConversationDeleteIncomplete, match="recent attachments are still waiting for a turn"):
        await retention.delete_messages(**scope)
    assert await index.open_conversation_deletion(user_id="u1", conversation_id="c1") is None
    assert len(await retention.unfinished_conversation_deletions()) == 1
    assert await store.backend.exists_a(old_key)
    assert await store.backend.exists_a(incoming_key)
    assert not any(row["kind"] == "attachment" for row in await _objects(pool, schema))

    if eventually_indexed:
        await _conversation(pool, schema, store, turns=1, files=0, bundle="other@1-0")
    else:
        _older_attachments(root, [incoming_key], datetime.now(timezone.utc) - timedelta(minutes=11))
    result = await retention.delete_messages(**scope)
    assert result["attachment_objects"] == (0 if eventually_indexed else 2)
    assert await retention.unfinished_conversation_deletions() == []
    assert await store.backend.exists_a(old_key) == eventually_indexed
    assert await store.backend.exists_a(incoming_key) == eventually_indexed


@pytest.mark.asyncio
@pytest.mark.parametrize("storage_operation", ["list_files_a", "delete_a"])
async def test_age_expiry_retries_folder_cleanup_after_the_last_row_is_gone(env, monkeypatch, storage_operation):
    pool, schema, store, retention_for, root = env
    retention = retention_for("p")
    index = ConvIndex(pool=pool, schema=schema)
    day = datetime(2026, 9, 1, tzinfo=timezone.utc)
    attachments = await _conversation(pool, schema, store, turns=1)
    _older_attachments(root, attachments, day)
    async with pool.acquire() as con:
        await con.execute(f"UPDATE {schema}.conv_messages SET ts = $1", day)
    scope = dict(actor="system", user_id="u1", conversation_id="c1", bundle_id="app@1-0",
                 age_window=MessageAgeWindow(day, day + timedelta(days=1)))

    original = getattr(store.backend, storage_operation)

    async def unavailable(path):
        if "/attachments/" in path:
            raise OSError("temporary attachment storage failure")
        return await original(path)

    with monkeypatch.context() as interrupted:
        interrupted.setattr(store.backend, storage_operation, unavailable)
        with pytest.raises(ConversationDeleteIncomplete, match="temporary attachment storage failure"):
            await retention.delete_messages(**scope)
    async with pool.acquire() as con:
        assert await con.fetchval(f"SELECT count(*) FROM {schema}.conv_messages") == 0
    for key in attachments:
        assert await store.backend.exists_a(key)
    active = await index.open_conversation_deletion(user_id="u1", conversation_id="c1")
    assert bool(active) == (storage_operation == "delete_a")
    assert await index.open_conversation_deletion(user_id="neighbor", conversation_id="c1") is None

    result = await retention.delete_messages(**scope)
    assert result["hot_rows"] == result["cold_rows"] == 0
    ledger = await _objects(pool, schema)
    assert sorted(row["key"] for row in ledger if row["kind"] == "attachment" and row["state"] == "deleted") == attachments
    assert await retention.unfinished_conversation_deletions() == []
    assert await index.open_conversation_deletion(user_id="u1", conversation_id="c1") is None
    for key in attachments:
        assert not await store.backend.exists_a(key)


@pytest.mark.asyncio
@pytest.mark.parametrize("oldest_in_archive", [False, True])
async def test_an_open_deletion_is_counted_but_does_not_pin_the_oldest_day(env, oldest_in_archive):
    pool, schema, store, retention_for, _ = env
    retention = retention_for("p")
    day = datetime(2026, 9, 1, tzinfo=timezone.utc)
    next_eligible = day + timedelta(days=3)
    cutoff = next_eligible + timedelta(days=1)
    await _conversation(pool, schema, store, conversation="blocked", turns=1, files=0)
    await _conversation(pool, schema, store, conversation="eligible", turns=1, files=0)
    async with pool.acquire() as con:
        await con.execute(f"UPDATE {schema}.conv_messages SET ts = $1 WHERE conversation_id = 'blocked'", day)
        await con.execute(f"UPDATE {schema}.conv_messages SET ts = $1 WHERE conversation_id = 'eligible'", next_eligible)
        for attempt in ("first", "second"):
            await con.execute(
                f"INSERT INTO {schema}.conv_archive_deletions (deletion_id, actor, scope, state, created_at)"
                " VALUES ($1, 'system', $2::jsonb, 'failed', now() - interval '25 hours')",
                attempt, json.dumps({"user_id": "u1", "conversation_id": "blocked", "tags_all": []}),
            )
    if oldest_in_archive:
        await retention.archive_before(next_eligible)

    window, candidates, deferred = await retention.plan_app_message_expiry(
        bundle_id="app@1-0", cutoff=cutoff, max_days=1,
    )
    assert (window, candidates) == (MessageAgeWindow(next_eligible, cutoff), [("u1", "eligible")])
    assert deferred == {"skipped_open_deletions": 1, "overdue_open_deletions": 1}
    assert await retention.count_app_message_expiry(bundle_id="app@1-0", cutoff=cutoff, max_days=1) == {
        "hot_rows": 1, "cold_rows": 0, "body_objects": 1, **deferred,
    }
    blocked = await retention.delete_messages(actor="system", user_id="u1", conversation_id="blocked",
                                              bundle_id="app@1-0", age_window=MessageAgeWindow(day, cutoff),
                                              skip_open_deletion=True)
    assert blocked == {"skipped_open_deletion": True}
    await retention.delete_messages(actor="system", user_id="u1", conversation_id="eligible",
                                    bundle_id="app@1-0", age_window=window, skip_open_deletion=True)
    assert await retention.plan_app_message_expiry(bundle_id="app@1-0", cutoff=cutoff, max_days=1) == (None, [], deferred)
    assert await retention.count_app_message_expiry(bundle_id="app@1-0", cutoff=cutoff, max_days=1) == {
        "hot_rows": 0, "cold_rows": 0, "body_objects": 0, **deferred,
    }
    assert len(await _deletions(pool, schema)) == 3


@pytest.mark.asyncio
async def test_a_whole_conversation_deletion_removes_its_attachments_each_with_a_ledger_row(env):
    pool, schema, store, retention_for, root = env
    keys = await _conversation(pool, schema, store)
    other = await _conversation(pool, schema, store, conversation="c2")

    done = await retention_for("p").delete_messages(actor="operator", user_id="u1", conversation_id="c1")

    assert done["hot_rows"] == 2 and done["body_objects"] == 2 and done["attachment_objects"] == 4
    rows = await _objects(pool, schema, done["deletion_id"])
    attachments = [r for r in rows if r["kind"] == "attachment"]
    assert [r["key"] for r in attachments] == keys
    assert all(r["state"] == "deleted" for r in rows) and len(rows) == 6
    assert [r["size"] for r in attachments] == [10, 11, 10, 11]
    assert not any((root / k).exists() for k in keys)
    assert all((root / k).exists() for k in other)  # another conversation is untouched
    assert (await _deletions(pool, schema))[0]["state"] == "completed"


@pytest.mark.asyncio
async def test_a_rerun_after_a_failure_finishes_exactly_the_remaining_objects(env, monkeypatch):
    pool, schema, store, retention_for, root = env
    keys = await _conversation(pool, schema, store, turns=2, files=3)
    retention = retention_for("p")
    backend = store.backend
    original = backend.delete_a
    calls = []

    async def fail_on_the_third(path):
        calls.append(path)
        if len(calls) == 3:
            raise OSError("storage unavailable")
        return await original(path)

    monkeypatch.setattr(backend, "delete_a", fail_on_the_third)
    with pytest.raises(ConversationDeleteIncomplete) as first:
        await retention.delete_messages(actor="operator", user_id="u1", conversation_id="c1")
    first_id = first.value.deletion_id
    planned_after_failure = [r["key"] for r in await _objects(pool, schema, first_id) if r["state"] == "planned"]
    deleted_by_first = [r["key"] for r in await _objects(pool, schema, first_id) if r["state"] == "deleted"]
    # Every object was planned before the first deletion; two attachments went, the rest stayed planned.
    assert len(await _objects(pool, schema, first_id)) == 2 + len(keys)
    assert sorted(deleted_by_first) == keys[:2]
    assert sorted(planned_after_failure) == sorted(keys[2:] + [r["key"] for r in await _objects(pool, schema, first_id)
                                                               if r["kind"] == "body"])
    assert (await _deletions(pool, schema))[0]["state"] == "failed"

    monkeypatch.setattr(backend, "delete_a", original)
    calls.clear()
    spy = []

    async def recording(path):
        spy.append(path)
        return await original(path)

    monkeypatch.setattr(backend, "delete_a", recording)
    second = await retention.delete_messages(actor="operator", user_id="u1", conversation_id="c1")

    # The rerun deleted exactly the attachments the first run left, under the first run's id.
    assert sorted(p for p in spy if "/attachments/" in p) == keys[2:]
    first_rows = await _objects(pool, schema, first_id)
    assert all(r["state"] in ("deleted", "absent") for r in first_rows)
    assert sorted(r["key"] for r in first_rows if r["kind"] == "attachment" and r["state"] == "deleted") == keys
    # Its own plan found nothing of them left to list.
    assert [r for r in await _objects(pool, schema, second["deletion_id"]) if r["kind"] == "attachment"] == []
    assert not any((root / k).exists() for k in keys)
    states = {d["deletion_id"]: d for d in await _deletions(pool, schema)}
    assert states[second["deletion_id"]]["state"] == "completed"
    assert states[first_id]["state"] == "completed"
    assert states[first_id]["error"] == f"finished by {second['deletion_id']}"


@pytest.mark.asyncio
async def test_a_deletion_never_reaches_another_projects_attachments(env):
    pool, schema, store, retention_for, root = env
    mine = await _conversation(pool, schema, store, project="p")
    theirs = await _conversation(pool, schema, store, project="q")  # same user and conversation id

    done = await retention_for("p").delete_messages(actor="operator", user_id="u1", conversation_id="c1")

    keys = [r["key"] for r in await _objects(pool, schema, done["deletion_id"]) if r["kind"] == "attachment"]
    assert sorted(keys) == mine
    assert all(k.startswith("cb/tenants/t/projects/p/attachments/u1/c1/") for k in keys)
    assert not any((root / k).exists() for k in mine)
    assert all((root / k).exists() for k in theirs)


@pytest.mark.asyncio
async def test_a_planned_object_that_is_already_gone_ends_absent(env):
    pool, schema, store, retention_for, root = env
    keys = await _conversation(pool, schema, store, turns=1, files=2)
    retention = retention_for("p")
    real_list = store.backend.list_files_a

    async def list_then_lose_one(path):
        listed = await real_list(path)
        (root / keys[0]).unlink(missing_ok=True)  # gone between the listing and its deletion
        return listed

    store.backend.list_files_a = list_then_lose_one  # type: ignore[method-assign]
    done = await retention.delete_messages(actor="operator", user_id="u1", conversation_id="c1")

    states = {r["key"]: r["state"] for r in await _objects(pool, schema, done["deletion_id"])}
    assert states[keys[0]] == "absent" and states[keys[1]] == "deleted"
    assert done["attachment_objects"] == 1


async def _turn_log(pool, schema, store, *, bundle, turn, names, project="p", user="u1", conversation="c1"):
    """A turn-log row whose body names stored files the way the turn log does (block meta, tool result text)."""
    blocks = []
    for i, (uri, key) in enumerate(names):
        if i % 2 == 0:
            blocks.append({"type": "user.attachment.meta", "meta": {"key": key, "hosted_uri": uri}})
        else:
            blocks.append({"type": "react.tool.result", "text": json.dumps({"hosted_uri": uri, "rn": "ef:x"})})
    uri, _mid, _rn = await store.put_message(
        tenant="t", project=project, user=user, fingerprint=None, conversation_id=conversation, turn_id=turn,
        role="artifact", text="[turn.log]", bundle_id=bundle, payload={"blocks": blocks},
    )
    async with pool.acquire() as con:
        await con.execute(
            f"INSERT INTO {schema}.conv_messages (user_id, bundle_id, conversation_id, role, text, hosted_uri,"
            f" turn_id, tags) VALUES ($1, $2, $3, 'artifact', '[turn.log]', $4, $5,"
            f" ARRAY['kind:turn.log', 'artifact:turn.log'])",
            user, bundle, conversation, uri, turn,
        )
    return uri


async def _file(store, name, *, conversation="c1", turn="turn_9", project="p"):
    return await store.put_attachment(
        tenant="t", project=project, user="u1", fingerprint=None, conversation_id=conversation, turn_id=turn,
        filename=name, data=b"data", origin="user", name=name,
    )


@pytest.mark.asyncio
async def test_a_filtered_deletion_removes_only_the_attachments_its_messages_name(env):
    pool, schema, store, retention_for, root = env
    named_a = await _file(store, "a.png")
    named_b = await _file(store, "b.pdf")
    other_app = await _file(store, "other-app.png")
    unnamed = await _file(store, "nobody-names-me.bin")
    elsewhere = await _file(store, "c2-file.png", conversation="c2")
    # The deleted app's turn log names a and b, and a file of another conversation (never deleted from here).
    await _turn_log(pool, schema, store, bundle="app@1-0", turn="turn_9",
                    names=[named_a[:2], named_b[:2], elsewhere[:2]])
    await _turn_log(pool, schema, store, bundle="other@1-0", turn="turn_10", names=[other_app[:2]])

    done = await retention_for("p").delete_messages(actor="u1", user_id="u1", conversation_id="c1",
                                                    bundle_ids=["app@1-0"])

    attachments = [r for r in await _objects(pool, schema, done["deletion_id"]) if r["kind"] == "attachment"]
    assert sorted(r["key"] for r in attachments) == sorted([named_a[1], named_b[1]])
    assert all(r["state"] == "deleted" for r in attachments)
    assert not (root / named_a[1]).exists() and not (root / named_b[1]).exists()
    for kept in (other_app, unnamed, elsewhere):
        assert (root / kept[1]).exists()


@pytest.mark.asyncio
async def test_an_unfiltered_deletion_also_takes_what_no_message_names(env):
    pool, schema, store, retention_for, root = env
    named = await _file(store, "a.png")
    unnamed = await _file(store, "nobody-names-me.bin")
    await _turn_log(pool, schema, store, bundle="app@1-0", turn="turn_9", names=[named[:2]])

    done = await retention_for("p").delete_messages(actor="operator", user_id="u1", conversation_id="c1")

    keys = sorted(r["key"] for r in await _objects(pool, schema, done["deletion_id"]) if r["kind"] == "attachment")
    assert keys == sorted([named[1], unnamed[1]])
    assert not (root / named[1]).exists() and not (root / unnamed[1]).exists()


async def _legacy_file(store, name, *, who="registered", owner="u1", conversation="c1"):
    """A file in the folder layout earlier store versions wrote: attachments/<user type>/<owner>/<conversation>."""
    key = f"cb/tenants/t/projects/p/attachments/{who}/{owner}/{conversation}/turn_0/{name}"
    await store.backend.write_bytes_a(key, b"legacy")
    return key


def _client(retention, store):
    from types import SimpleNamespace

    return SimpleNamespace(idx=SimpleNamespace(retention=lambda *, store: retention), store=store)


@pytest.mark.asyncio
async def test_deleting_one_app_through_the_platform_keeps_the_other_apps_storage(env):
    """The HOLD on #666: ContextRAGClient.delete_conversation swept the whole conversation after a filtered deletion."""
    from kdcube_ai_app.apps.chat.sdk.solutions.conversation.ctx_rag import ContextRAGClient

    pool, schema, store, retention_for, root = env
    mine = await _file(store, "mine.png")
    theirs = await _file(store, "theirs.png")
    unnamed = await _file(store, "nobody-names-me.bin")
    mine_log = await _turn_log(pool, schema, store, bundle="app@1-0", turn="turn_9", names=[mine[:2]])
    theirs_log = await _turn_log(pool, schema, store, bundle="other@1-0", turn="turn_10", names=[theirs[:2]])

    result = await ContextRAGClient.delete_conversation(
        _client(retention_for("p"), store), tenant="t", project="p", user_id="u1", conversation_id="c1",
        user_type="registered", bundle_id="app@1-0",
    )

    assert result["deleted_storage_attachments"] == 0  # no sweep of the whole conversation
    assert not (root / mine[1]).exists()
    for kept in (theirs[1], unnamed[1]):
        assert (root / kept).exists()
    assert await store.get_blob_bytes(theirs_log)  # the other app's body is still stored
    with pytest.raises(FileNotFoundError):
        await store.get_blob_bytes(mine_log)
    attachments = [r["key"] for r in await _objects(pool, schema, result["deletion_id"]) if r["kind"] == "attachment"]
    assert attachments == [mine[1]]


@pytest.mark.asyncio
async def test_an_app_filter_that_covers_every_app_deletes_the_whole_conversation_with_a_row_each(env):
    """The ingress route passes every app of the project: that is the whole conversation, listed and recorded."""
    from kdcube_ai_app.apps.chat.sdk.solutions.conversation.ctx_rag import ContextRAGClient

    pool, schema, store, retention_for, root = env
    named = await _file(store, "a.png")
    unnamed = await _file(store, "nobody-names-me.bin")
    legacy = await _legacy_file(store, "old.bin")
    await _turn_log(pool, schema, store, bundle="app@1-0", turn="turn_9", names=[named[:2]])
    await _turn_log(pool, schema, store, bundle="other@1-0", turn="turn_10", names=[])

    result = await ContextRAGClient.delete_conversation(
        _client(retention_for("p"), store), tenant="t", project="p", user_id="u1", conversation_id="c1",
        user_type="registered", bundle_ids=["app@1-0", "other@1-0", "not-used@1-0"],
    )

    rows = await _objects(pool, schema, result["deletion_id"])
    attachments = sorted(r["key"] for r in rows if r["kind"] == "attachment")
    assert attachments == sorted([named[1], unnamed[1], legacy])
    assert all(r["state"] == "deleted" for r in rows)
    assert result["deleted_storage_attachments"] == 0  # the sweep found nothing the ledger had not taken
    for key in attachments:
        assert not (root / key).exists()


@pytest.mark.asyncio
async def test_an_unfiltered_deletion_takes_the_legacy_user_type_folders_too(env):
    pool, schema, store, retention_for, root = env
    legacy = [await _legacy_file(store, "old.bin", who=who) for who in ("registered", "anonymous", "privileged", "paid")]
    other_user = await _legacy_file(store, "keep.bin", owner="u2")

    done = await retention_for("p").delete_messages(actor="operator", user_id="u1", conversation_id="c1")

    keys = sorted(r["key"] for r in await _objects(pool, schema, done["deletion_id"]) if r["kind"] == "attachment")
    assert keys == sorted(legacy)
    assert (root / other_user).exists()
