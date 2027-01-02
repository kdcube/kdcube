"""Deleting a Telegram conversation: its files go first, and its entry only when they are gone."""
from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.sdk.integrations.telegram import webapp, widget_ops
from kdcube_ai_app.apps.chat.sdk.integrations.telegram.user_storage import TelegramUserAdminStorage


class _Files:
    def __init__(self):
        self.failing, self.deleted = True, []

    async def delete_conversation(self, **scope):
        if self.failing:
            raise PermissionError("still there")
        self.deleted.append((scope["user_or_fp"], scope["conversation_id"]))
        return {"messages": 1, "attachments": 0, "executions": 0}


@pytest.fixture(params=[webapp, widget_ops], ids=["webapp", "widget"])
def telegram(request, tmp_path, monkeypatch):
    module, files = request.param, _Files()
    registry = TelegramUserAdminStorage(tmp_path)
    user = registry.resolve_telegram_user(telegram_user_id="42", create_if_missing=True)
    conversation = str(user["conversation_id"])
    admin = SimpleNamespace(storage=lambda entrypoint: registry, _conversation_store=lambda entrypoint: files)
    monkeypatch.setattr(module, "_config", lambda entrypoint=None: {"telegram_user_admin": admin})
    monkeypatch.setattr(module, "_tenant_project", lambda entrypoint: ("t", "p"))

    async def linked(entrypoint, **_):
        return {"telegram_user_id": "42", "role": "registered"}

    async def identity(entrypoint, **_):
        return SimpleNamespace(telegram_user_id="42", user_id="u1", role="registered")

    if module is webapp:
        monkeypatch.setattr(module, "_effective_user_id", lambda entrypoint, user_id: "u1")
        monkeypatch.setattr(module, "_resolve_linked_telegram_user", linked)
    else:
        monkeypatch.setattr(module, "_identity", identity)

    async def delete(conversation_id=conversation, **kw):
        return await module.delete_conversation(object(), conversation_id=conversation_id, **kw)

    def listed():
        return [c["conversation_id"] for c in registry.list_conversations(telegram_user_id="42")["conversations"]]

    def without(what):
        if what == "store":
            admin._conversation_store = lambda entrypoint: None
        else:
            monkeypatch.setattr(module, "_tenant_project", lambda entrypoint: ("", ""))

    return SimpleNamespace(delete=delete, listed=listed, files=files, conversation=conversation, without=without)


@pytest.mark.asyncio
async def test_files_that_stay_keep_the_entry_and_the_person_can_delete_again(telegram):
    refused = await telegram.delete()
    assert (refused["ok"], refused["deleted"], refused["deleted_conversation_id"]) == (False, False, "")
    assert refused["error"]["code"] == "conversation_delete_incomplete" and refused["deleted_blobs"] == {}
    assert telegram.listed() == [telegram.conversation]

    telegram.files.failing = False
    done = await telegram.delete()
    assert (done["ok"], done["deleted"], done["deleted_conversation_id"]) == (True, True, telegram.conversation)
    assert done["deleted_blobs"]["messages"] == 1
    assert telegram.conversation not in telegram.listed()
    assert telegram.files.deleted == [("u1", telegram.conversation)]


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["store", "place"])
async def test_without_a_store_to_ask_the_entry_stays(telegram, missing):
    telegram.files.failing = False
    telegram.without(missing)
    refused = await telegram.delete()
    assert (refused["ok"], refused["deleted"], refused["error"]["code"]) == (False, False, "conversation_delete_incomplete")
    assert telegram.listed() == [telegram.conversation] and telegram.files.deleted == []
    done = await telegram.delete(delete_history=False)
    assert done["ok"] and done["deleted"], "only the entry, when the person asked for no more"


@pytest.mark.asyncio
async def test_a_conversation_outside_the_persons_list_is_never_deleted(telegram):
    telegram.files.failing = False
    answer = await telegram.delete("somebody-elses")
    assert not answer["deleted"] and telegram.files.deleted == []
    assert telegram.listed() == [telegram.conversation]


@pytest.mark.asyncio
async def test_without_the_history_only_the_entry_goes(telegram):
    done = await telegram.delete(delete_history=False)
    assert done["ok"] and done["deleted"] and telegram.files.deleted == []
