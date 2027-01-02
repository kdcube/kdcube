# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A letter that has only HTML is read as text too, without what is never shown."""

import base64
from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.sdk.integrations.google import gmail_tools


@pytest.mark.asyncio
async def test_a_letter_of_html_alone_has_its_text(monkeypatch):
    page = "<html><head><title>x</title><style>p{color:red}</style></head><body><!-- hidden --><p>Open on Sunday</p><script>run()</script><p>from 10</p></body></html>"

    async def credential(**_):
        return SimpleNamespace(ok=True, access_token="made-up", account_id="acc")

    async def message(_client, _token, _id):
        return {"id": "m", "snippet": "Open", "payload": {"mimeType": "text/html", "headers": [], "body": {
            "data": base64.urlsafe_b64encode(page.encode()).decode()}}}, "", None

    tools = gmail_tools.GmailTools()
    monkeypatch.setattr(tools, "_credential", credential)
    monkeypatch.setattr(gmail_tools, "_get_gmail_message", message)
    ret = (await tools.read_gmail_message(message_id="m"))["ret"]
    assert ret["body_text"].split() == ["Open", "on", "Sunday", "from", "10"] and ret["body_text_truncated"] is False
