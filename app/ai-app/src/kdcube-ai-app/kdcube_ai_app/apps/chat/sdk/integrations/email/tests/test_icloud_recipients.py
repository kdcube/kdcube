# SPDX-License-Identifier: MIT
"""A message goes to everyone its headers name, also when it has no Cc and no Bcc."""

from __future__ import annotations

from email.message import EmailMessage

import pytest

from kdcube_ai_app.apps.chat.sdk.integrations.email import icloud


class Smtp:
    sent: list = []

    def __init__(self, *_args, **_kwargs): pass
    def __enter__(self): return self
    def __exit__(self, *_): return False
    def starttls(self, **_): pass
    def login(self, *_): pass

    def send_message(self, msg, *, from_addr, to_addrs):
        Smtp.sent.append((list(to_addrs), msg.get("Bcc")))
        return {}


@pytest.fixture(autouse=True)
def smtp(monkeypatch):
    Smtp.sent = []
    monkeypatch.setattr(icloud.smtplib, "SMTP", Smtp)


def message(**headers):
    msg = EmailMessage()
    msg["From"], msg["Subject"] = "ana@example.test", "Shelves"
    for name, value in headers.items():
        msg[name] = value
    msg.set_content("Green")
    return msg


@pytest.mark.parametrize("headers, recipients", [
    ({"To": "ben@example.test"}, ["ben@example.test"]),
    ({"To": "ben@example.test", "Cc": "cleo@example.test"}, ["ben@example.test", "cleo@example.test"]),
    ({"To": "Ben <ben@example.test>, dan@example.test", "Bcc": "eve@example.test"},
     ["ben@example.test", "dan@example.test", "eve@example.test"]),
    ({"Bcc": "eve@example.test"}, ["eve@example.test"]),
])
def test_a_message_goes_to_everyone_its_headers_name(headers, recipients):
    assert icloud._smtp_send_sync(creds={"username": "ana@example.test"}, msg=message(**headers))["ok"] is True
    assert Smtp.sent == [(recipients, None)]


def test_a_message_without_recipients_is_refused():
    with pytest.raises(RuntimeError, match="No SMTP recipients"):
        icloud._smtp_send_sync(creds={"username": "ana@example.test"}, msg=message())
    assert Smtp.sent == []


class Imap:
    """A mailbox with one draft."""

    raw = b""

    def select(self, *_args, **_kwargs): return "OK", []
    def append(self, *_args): return "OK", []
    def expunge(self): return "OK", []
    def logout(self): pass

    def uid(self, command, *_args):
        return ("OK", [(b"1 (RFC822 {1}", Imap.raw), b")"]) if command == "FETCH" else ("OK", [])


@pytest.mark.parametrize("empty", [b"", b"Cc: \r\n", b"Cc: \r\nBcc: \r\n"])
def test_a_draft_with_an_empty_header_goes_to_its_recipients(monkeypatch, empty):
    sent = []
    Imap.raw = b"From: ana@example.test\r\nTo: Ben <ben@example.test>, dan@example.test\r\n" + empty + b"Subject: Shelves\r\n\r\nGreen\r\n"
    monkeypatch.setattr(icloud, "_connect_imap", lambda _creds: Imap())
    monkeypatch.setattr(Smtp, "sendmail", lambda _self, _sender, to, _data: sent.append(list(to)) or {}, raising=False)
    assert icloud._send_draft_sync(creds={"username": "ana@example.test"}, mailbox="Drafts", uid="1")["ok"] is True
    assert sent == [["ben@example.test", "dan@example.test"]]
