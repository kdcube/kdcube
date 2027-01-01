# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A property read that a write depends on tells a failed read from an absent value."""

import pytest

from kdcube_ai_app.apps.chat.sdk import config as sdk_config
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_to_kdcube.store import (
    _KdcubeUserConfigurationStore,
)


class _Props:
    def __init__(self, answer):
        self.answer = answer

    async def get_user_prop(self, *, user_id, bundle_id, key):
        assert (user_id, bundle_id, key) == ("person", "app@1", "list")
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


async def _read(monkeypatch, answer, strict):
    monkeypatch.setattr(sdk_config, "get_props_manager", lambda: _Props(answer))
    store = _KdcubeUserConfigurationStore()
    read = store.get_user_prop_strict if strict else store.get_user_prop
    return await read("list", user_id="person", bundle_id="app@1", default=["none"])


@pytest.mark.asyncio
async def test_only_the_strict_read_raises_when_storage_fails(monkeypatch):
    assert await _read(monkeypatch, ConnectionError("down"), strict=False) == ["none"]
    with pytest.raises(ConnectionError):
        await _read(monkeypatch, ConnectionError("down"), strict=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("strict", [False, True])
async def test_a_stored_and_an_absent_value_read_the_same_either_way(monkeypatch, strict):
    assert await _read(monkeypatch, ["a"], strict) == ["a"]
    assert await _read(monkeypatch, None, strict) == ["none"]
