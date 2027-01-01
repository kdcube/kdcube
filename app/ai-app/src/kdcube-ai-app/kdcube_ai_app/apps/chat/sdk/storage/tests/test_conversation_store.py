# SPDX-License-Identifier: MIT

from __future__ import annotations

import pytest

from kdcube_ai_app.apps.chat.sdk.storage.conversation_store import ConversationStore
from kdcube_ai_app.apps.chat.sdk.storage.rn import parse_file_path


def test_explicit_storage_uri_does_not_read_ambient_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "kdcube_ai_app.apps.chat.sdk.storage.conversation_store.get_settings",
        lambda: (_ for _ in ()).throw(AssertionError("ambient settings were read")),
    )

    store = ConversationStore(storage_uri=tmp_path.as_uri())

    assert store.storage_uri == tmp_path.as_uri()


@pytest.mark.asyncio
async def test_file_attachment_uri_is_absolute_file_uri(tmp_path):
    store = ConversationStore(storage_uri=tmp_path.as_uri())

    uri, key, _rn = await store.put_attachment(
        tenant="tenant",
        project="project",
        user="user",
        fingerprint=None,
        conversation_id="conversation",
        turn_id="turn_1",
        filename="report.xlsx",
        data=b"xlsx-bytes",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )

    assert uri.startswith("file:///")
    assert "file://tmp" not in uri
    assert key == "cb/tenants/tenant/projects/project/attachments/user/conversation/turn_1/report.xlsx"
    assert await store.get_blob_bytes(uri) == b"xlsx-bytes"


@pytest.mark.asyncio
async def test_artifact_file_preserves_workspace_relative_path(tmp_path):
    store = ConversationStore(storage_uri=tmp_path.as_uri())
    conversation_id = "9274b8b0-2edd-4398-aa91-ecec94991db7"

    uri, key, _rn = await store.put_artifact_file(
        tenant="tenant",
        project="project",
        user="user",
        fingerprint=None,
        conversation_id=conversation_id,
        turn_id="turn_1",
        relpath="turn_1/outputs/analysis/report.json",
        data=b'{"ok": true}\n',
        mime="application/json",
    )

    assert uri.startswith("file:///")
    assert key == (
        f"cb/tenants/tenant/projects/project/attachments/user/{conversation_id}/"
        "turn_1/turn_1/outputs/analysis/report.json"
    )
    assert _rn.endswith(":artifact:turn_1%2Foutputs%2Fanalysis%2Freport.json")
    assert "/" not in _rn.rsplit(":", 1)[-1]
    assert parse_file_path(key)["filename"] == "turn_1/outputs/analysis/report.json"
    assert await store.get_blob_bytes(key) == b'{"ok": true}\n'
    assert await store.get_blob_bytes(uri) == b'{"ok": true}\n'


async def _upload(store, filename, data):
    return await store.put_attachment(
        tenant="tenant", project="project", user="user", fingerprint=None,
        conversation_id="conversation", turn_id="turn_1", filename=filename, data=data,
        mime="image/png", origin="user",
    )


@pytest.mark.asyncio
async def test_three_uploads_with_one_name_are_three_stored_objects(tmp_path):
    """Three files named image.png in one click keep three distinct objects and sizes."""
    store = ConversationStore(storage_uri=tmp_path.as_uri())
    payloads = [b"a" * 91, b"b" * 264, b"c" * 183]

    uploaded = [await _upload(store, "image.png", data) for data in payloads]

    keys = [key for _uri, key, _rn in uploaded]
    assert len(set(keys)) == 3
    assert [await store.get_blob_bytes(uri) for uri, _key, _rn in uploaded] == payloads


@pytest.mark.asyncio
async def test_an_upload_never_replaces_an_existing_attachment(tmp_path, monkeypatch):
    """Even when two uploads draw the same stored name, the first keeps its bytes."""
    import kdcube_ai_app.apps.chat.sdk.storage.conversation_store as module

    store = ConversationStore(storage_uri=tmp_path.as_uri())
    first_uri, first_key, _ = await _upload(store, "image.png", b"first")
    taken = first_key.rsplit("/", 1)[1]
    names = iter([taken, taken])  # the next upload collides twice, then draws a fresh name
    original = module.attachment_rn_and_rel_name

    async def colliding(*args, **kwargs):
        rn, rel_name = await original(*args, **kwargs)
        forced = next(names, None)
        return (rn.replace(rel_name, forced), forced) if forced else (rn, rel_name)

    monkeypatch.setattr(module, "attachment_rn_and_rel_name", colliding)
    second_uri, second_key, _ = await _upload(store, "image.png", b"second")

    assert second_key != first_key
    assert await store.get_blob_bytes(first_uri) == b"first"
    assert await store.get_blob_bytes(second_uri) == b"second"


async def _named(store, name, data, *, origin="user"):
    return await store.put_attachment(
        tenant="tenant", project="project", user="user", fingerprint=None,
        conversation_id="conversation", turn_id="turn_1", filename="image.png", data=data,
        mime="image/png", origin=origin, name=name,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["user", "chat"])
async def test_a_caller_chosen_name_is_the_stored_key_known_before_the_write(tmp_path, origin):
    store = ConversationStore(storage_uri=tmp_path.as_uri())
    name = "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"

    uri, key, rn = await _named(store, name, b"content", origin=origin)

    assert key == f"cb/tenants/tenant/projects/project/attachments/user/conversation/turn_1/{name}"
    assert rn.endswith(name)
    assert await store.get_blob_bytes(uri) == b"content"


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["user", "chat"])
async def test_a_caller_chosen_name_that_is_taken_raises_and_keeps_the_first(tmp_path, origin):
    """Create-only: a collision is an error, never a fresh name and never a replacement."""
    store = ConversationStore(storage_uri=tmp_path.as_uri())
    uri, key, _ = await _named(store, "board-id-1", b"first", origin=origin)

    with pytest.raises(FileExistsError):
        await _named(store, "board-id-1", b"second", origin=origin)

    assert await store.get_blob_bytes(uri) == b"first"
    folder = tmp_path / key.rsplit("/", 1)[0]
    assert sorted(p.name for p in folder.iterdir()) == ["board-id-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["", " x", "a/b", "../x", "..", ".", "a\\b", "x" * 256])
async def test_a_caller_chosen_name_is_one_path_segment(tmp_path, name):
    store = ConversationStore(storage_uri=tmp_path.as_uri())
    with pytest.raises(ValueError):
        await _named(store, name, b"x")
    assert not (tmp_path / "cb").exists()


@pytest.mark.asyncio
async def test_without_a_name_an_upload_still_draws_a_stamped_name(tmp_path):
    store = ConversationStore(storage_uri=tmp_path.as_uri())
    _uri, key, _rn = await _upload(store, "image.png", b"x")
    stored = key.rsplit("/", 1)[1]
    assert stored.endswith("-image.png") and stored[: -len("-image.png")].isdigit()

@pytest.mark.asyncio
async def test_delete_attachments_deletes_exactly_the_keys_and_nothing_else(tmp_path):
    """Undoing one request's files never touches the turn's other files."""
    store = ConversationStore(storage_uri=tmp_path.as_uri())
    _u1, mine, _r1 = await store.put_attachment(
        tenant="t", project="p", user="u1", fingerprint=None, conversation_id="c1", turn_id="turn_1",
        filename="mine.txt", data=b"mine", origin="user",
    )
    _u2, theirs, _r2 = await store.put_attachment(
        tenant="t", project="p", user="u1", fingerprint=None, conversation_id="c1", turn_id="turn_1",
        filename="theirs.txt", data=b"theirs", origin="user",
    )

    assert await store.delete_attachments([mine, "cb/tenants/t/projects/p/conversation/u1/c1/x.json", "../x"]) == 1
    assert not (tmp_path / mine).exists()
    assert (tmp_path / theirs).exists()


@pytest.mark.parametrize("turn", [None, "t1"], ids=["conversation", "turn"])
@pytest.mark.asyncio
async def test_a_deletion_tries_every_folder_and_then_says_that_one_failed(tmp_path, turn):
    store = ConversationStore(storage_uri=tmp_path.as_uri())
    base = "cb/tenants/t/projects/p"
    files = {name: f"{base}/{name}/u1/c1/t1/x.bin" for name in ("attachments", "executions")}
    for key in files.values():
        store.backend.write_bytes(key, b"x")
    real, refused = store.backend.delete_tree_a, ["attachments"]

    async def delete_tree_a(path):
        if refused and f"/{refused[0]}/" in f"/{path}/":
            raise PermissionError(path)
        return await real(path)

    store.backend.delete_tree_a = delete_tree_a
    scope = dict(tenant="t", project="p", user_type="registered", user_or_fp="u1", conversation_id="c1")
    delete = store.delete_conversation if turn is None else store.delete_turn
    if turn:
        scope["turn_id"] = turn
    with pytest.raises(PermissionError):
        await delete(**scope)
    assert store.backend.exists(files["attachments"]) and not store.backend.exists(files["executions"])

    refused.clear()
    counts = await delete(**scope)
    assert (counts["attachments"], counts["executions"]) == (1, 0)
    assert not store.backend.exists(files["attachments"])
