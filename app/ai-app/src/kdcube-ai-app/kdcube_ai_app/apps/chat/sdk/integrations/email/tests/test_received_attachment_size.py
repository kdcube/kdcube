"""A received attachment may be as large as one that is sent; a larger one is refused in plain words."""
from email.message import EmailMessage

import pytest

from kdcube_ai_app.apps.chat.sdk.integrations.email import icloud
from kdcube_ai_app.apps.chat.sdk.integrations.email.imap_smtp_tools import MAX_ATTACHMENT_BYTES

MB = 1024 * 1024


class _Mailbox:
    def __init__(self, raw):
        self.raw = raw

    def select(self, *_args, **_kwargs):
        return "OK", [b"1"]

    def uid(self, *_args):
        return "OK", [(b"1 (RFC822 {1}", self.raw), b")"]

    def close(self):
        pass

    logout = close


def _read(monkeypatch, size, asked):
    message = EmailMessage()
    message.set_content("See the file.")
    message.add_attachment(b"x" * size, maintype="application", subtype="zip", filename="plans.zip")
    monkeypatch.setattr(icloud, "_connect_imap", lambda creds: _Mailbox(message.as_bytes()))
    return icloud._fetch_attachment_sync(creds={}, mailbox="INBOX", uid="1", attachment_id="part:2", max_bytes=asked)


def test_the_limit_is_the_same_both_ways():
    assert icloud.MAX_ATTACHMENT_BYTES == MAX_ATTACHMENT_BYTES


def test_a_file_above_ten_megabytes_arrives_when_the_caller_asks_for_it(monkeypatch):
    answer = _read(monkeypatch, 11 * MB, 25 * MB)
    assert answer["ok"], answer.get("error")
    assert answer["size_bytes"] == 11 * MB


@pytest.mark.parametrize("size, asked, most", [(11 * MB, 10 * MB, 10 * MB), (25 * MB + 1, 99 * MB, 25 * MB)])
def test_a_larger_one_is_refused_in_plain_words(monkeypatch, size, asked, most):
    error = _read(monkeypatch, size, asked)["error"]
    assert (error["code"], error["size_bytes"], error["max_bytes"]) == ("email_attachment_too_large", size, most)
    assert "MCP" not in error["message"]
