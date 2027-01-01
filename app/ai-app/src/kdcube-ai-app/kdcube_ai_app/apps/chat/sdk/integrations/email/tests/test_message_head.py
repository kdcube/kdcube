# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Which message an id means: the sender by address, the subject and the date, and nothing else of it."""

from __future__ import annotations

import asyncio
from email import policy
from email.parser import BytesParser

import pytest

from kdcube_ai_app.apps.chat.sdk.integrations.email import icloud
from kdcube_ai_app.apps.chat.sdk.integrations.email.head import head_of_fields, message_head


def _head(sender: str) -> dict[str, str]:
    raw = f"From: {sender}\r\nSubject: Damp books\r\nDate: Sun, 27 Dec 2026 10:00:00 +0000\r\n\r\n".encode()
    return message_head(BytesParser(policy=policy.default).parsebytes(raw, headersonly=True))


@pytest.mark.parametrize("sender, address, name", [
    ("Rosa <rosa@books.example>", "rosa@books.example", "Rosa"),
    ("rosa@books.example", "rosa@books.example", ""),
    ("Rosa Q. Field <rosa@books.example>", "rosa@books.example", "Rosa Q. Field"),
    ("=?utf-8?b?0JDQvdC90LA=?= <anna@books.example>", "anna@books.example", "Анна"),
    ('"Anna <anna@firm.example>" <evil@else.example>', "evil@else.example", "Anna <anna@firm.example>"),
    # the same name, packed so that it only shows after decoding
    ("=?utf-8?q?Anna_=3Canna=40firm=2Eexample=3E?= <evil@else.example>", "evil@else.example", "Anna <anna@firm.example>"),
    # nobody can say who wrote these
    ("Anna <anna@firm.example> <evil@else.example>", "", ""),
    ("rosa@books.example, ben@books.example", "", ""),
    ("Rosa", "", ""),
    ("Readers: rosa@books.example, ben@books.example;", "", ""),
])
def test_the_address_counts_and_a_name_never_stands_for_it(sender, address, name):
    for found in (_head(sender), head_of_fields([("From", sender), ("Subject", "Damp books"), ("Date", "Sun, 27 Dec 2026 10:00:00 +0000")])):
        assert (found["from_address"], found["from_name"]) == (address, name)
        assert found["subject"] == "Damp books" and "27 Dec 2026" in found["date"]


@pytest.mark.parametrize("twice", [("From", "Evil <evil@else.example>"), ("from", "boss@firm.example"), ("SUBJECT", "Another"), ("Date", "x"), ("From", "")])
@pytest.mark.parametrize("first", [True, False])
def test_a_field_that_stands_there_twice_says_nothing(twice, first):
    fields = [("From", "Boss <boss@firm.example>"), ("Subject", "Damp books"), ("Date", "Sun, 27 Dec 2026 10:00:00 +0000")]
    fields = [twice, *fields] if first else [*fields, twice]
    raw = "".join(f"{name}: {value}\r\n" for name, value in fields).encode() + b"\r\n"
    for found in (message_head(BytesParser(policy=policy.default).parsebytes(raw, headersonly=True)), head_of_fields(fields)):
        assert found == {"from_address": "", "from_name": "", "subject": "", "date": ""}


def test_a_message_without_a_header_names_nobody():
    assert head_of_fields([]) == {"from_address": "", "from_name": "", "subject": "", "date": ""}


class _Box:
    def __init__(self, raw: bytes = b"From: Rosa <rosa@books.example>\r\nSubject: Damp books\r\n\r\n") -> None:
        self.raw, self.asked = raw, []

    def select(self, mailbox, readonly=False):
        self.asked.append((mailbox, readonly))
        return "OK", [b"1"]

    def uid(self, *command):
        self.asked.append(command)
        return "OK", [(b"1 (BODY[HEADER.FIELDS] {60}", self.raw), b")"]

    def close(self): ...
    def logout(self): ...


def test_only_the_header_is_fetched_and_nothing_is_marked_as_read(monkeypatch):
    box = _Box()
    monkeypatch.setattr(icloud, "_connect_imap", lambda _creds: box)

    async def creds(**_):
        return {"ok": True}
    monkeypatch.setattr(icloud, "ensure_icloud_credentials", creds)
    wanted = icloud._message_id(mailbox="INBOX", uid="8")
    found = asyncio.run(icloud.fetch_icloud_head(store=None, account={}, message_id=wanted))
    assert found["head"]["from_address"] == "rosa@books.example"
    assert box.asked[0][1] is True and box.asked[1:] == [("FETCH", "8", "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")]
    box.raw = b"\r\n"   # no such message
    assert asyncio.run(icloud.fetch_icloud_head(store=None, account={}, message_id=wanted))["ok"] is False
