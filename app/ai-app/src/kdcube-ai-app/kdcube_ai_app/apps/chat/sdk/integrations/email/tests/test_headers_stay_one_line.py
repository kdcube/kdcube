# SPDX-License-Identifier: MIT
"""No header of an outgoing mail holds a line break, also not one inside an encoded word; no provider hears of such a mail."""

import asyncio
import base64
import smtplib
from email import message_from_bytes, policy

import httpx
import pytest

from kdcube_ai_app.apps.chat.sdk.integrations import delivery
from kdcube_ai_app.apps.chat.sdk.integrations.connected_accounts import ConnectedAccountCredential
from kdcube_ai_app.apps.chat.sdk.integrations.email import imap_smtp_tools
from kdcube_ai_app.apps.chat.sdk.integrations.email.delivery import build_email_message
from kdcube_ai_app.apps.chat.sdk.integrations.google import gmail_tools
from kdcube_ai_app.infra.channel import email as admin_mail

HIDDEN = [
    "=?utf-8?q?Lamp=0D=0ABcc:_other@example.test?=",
    "=?utf-8?q?Lamp=0ABcc:_other@example.test?=",
    "=?us-ascii?q?Lamp=0DBcc:_other@example.test?=",
    "=?utf-8?b?TGFtcA0KQmNjOiBvdGhlckBleGFtcGxlLnRlc3Q=?=",
    "=?utf-8?q?Lamp=E2=80=A8Bcc:_other@example.test?=",
    "=?utf-16-be?b?AEwACgBC?=",
    "=?no-such-charset?q?Lamp=0ABcc:_other@example.test?=",
    "Re: a lamp =?utf-8?q?and=0AX-Other:_yes?= more",
    # with these Python 3.11.6 sent a real Bcc line
    "=?utf-8?q?Hi=0ABcc=3A_evil=40bad=2Eexample?=",
    "=?utf-8?q?Hi=0D=0ABcc:_evil@bad.example?=",
    "=?utf-8?q?Hi=0DBcc:_evil@bad.example?=",
    "=?utf-8?b?SGkKQmNjOiBldmlsQGJhZC5leGFtcGxl?=",
    "a" * 70 + " =?utf-8?q?Hi=0ABcc=3A_evil=40bad=2Eexample?= and more",
]
PLAIN = ["Lamp\r\nBcc: other@example.test", "Lamp\nBcc: other@example.test", "Lamp\u2028two"]


def _mail(**given):
    return build_email_message(**{"sender_email": "me@example.test", "recipients": ["you@example.test"], "subject": "Lamp",
                                  "body_text": "Hello\n\nBcc: this is only text", **given})


@pytest.mark.parametrize("text", HIDDEN + PLAIN)
def test_a_subject_with_a_line_break_makes_no_mail(text):
    with pytest.raises(ValueError):
        _mail(subject=text)


@pytest.mark.parametrize("text", HIDDEN)
@pytest.mark.parametrize("form", ["{} <you@example.test>", "you@example.test ({})", "{}: you@example.test;"])
@pytest.mark.parametrize("field", ["recipients", "cc", "bcc"])
def test_an_address_with_a_line_break_makes_no_mail(field, form, text):
    with pytest.raises(ValueError):
        _mail(**{field: [form.format(text)]})


@pytest.mark.parametrize("text", HIDDEN + PLAIN)
def test_a_senders_name_with_a_line_break_makes_no_mail(text):
    with pytest.raises(ValueError):
        _mail(sender_name=text)


def test_an_attachments_name_and_kind_with_a_hidden_line_break_make_no_mail():
    for given in ({"filename": HIDDEN[1], "mime_type": "text/plain"}, {"filename": "a.txt", "mime_type": "text/plain\r\nX-Other: yes"}):
        with pytest.raises(ValueError):
            _mail(attachments=[{"data": b"x", **given}])


@pytest.mark.parametrize("subject", [
    "Lampe für Zoë", "=?utf-8?q?Lampe_f=C3=BCr_Zo=C3=AB?=", "Лампа " * 40, "a" * 300, "100 % = 5 ? yes", "=?broken?=",
    "=?utf-8?q?a?= =?utf-8?q?b?=", "Lamp\t2", "=?no-such-charset?q?=D1=85=C3=85?="])
def test_ordinary_subjects_arrive_as_they_were_written(subject):
    raw = _mail(subject=subject, sender_name="Zoë, the \"second\"", cc=["Jörg <j@example.test>"],
                attachments=[{"data": b"x", "filename": "Übersicht für Mai.txt", "mime_type": "text/plain"}]).as_bytes()
    read = message_from_bytes(raw, policy=policy.default)
    assert sorted(read.keys()) == ["Cc", "Content-Type", "From", "MIME-Version", "Subject", "To"]
    if "=?" not in subject:
        assert "".join(str(read["Subject"]).split()) == "".join(subject.split())


@pytest.mark.parametrize("call", ["send_gmail", "create_gmail_draft", "forward_gmail_message"])
def test_a_gmail_tool_says_what_is_wrong_and_sends_nothing(monkeypatch, call):
    posted = []

    def answer(request):
        if request.method == "POST":
            posted.append(request.url.path)
        if request.url.path.endswith("/profile"):
            return httpx.Response(200, json={"emailAddress": "me@example.test"})
        return httpx.Response(200, json={"id": "m1", "payload": {"mimeType": "text/plain", "headers": [
            {"name": "Subject", "value": HIDDEN[1]}], "body": {"data": base64.urlsafe_b64encode(b"Hello").decode()}}})

    client = httpx.AsyncClient
    monkeypatch.setattr(gmail_tools.httpx, "AsyncClient", lambda *a, **k: client(*a, **{**k, "transport": httpx.MockTransport(answer)}))
    tools = gmail_tools.GmailTools.__new__(gmail_tools.GmailTools)

    async def credential(*, claim, tool_name, account_id=""):
        return ConnectedAccountCredential(ok=True, account_id="a", provider_id="google", connector_app_id="gmail", claim=claim,
                                          tool_name=tool_name, tenant="t", project="p", access_token="made-up")

    tools._credential = credential
    given = {"message_id": "m1"} if call == "forward_gmail_message" else {"subject": HIDDEN[1]}
    told = asyncio.run(getattr(tools, call)(to="you@example.test", **given))
    assert told["ok"] is False and told["error"]["code"] == "mail_request_invalid" and told["error"]["where"] == f"gmail.{call}"
    assert posted == []


@pytest.mark.parametrize("call", ["send", "create_draft"])
def test_the_imap_tools_say_what_is_wrong_and_send_nothing(monkeypatch, call):
    class Credential:
        ok, account_id = True, "mailbox_1"
        raw_credential = {"email": "me@example.test", "app_password": "made-up"}

    async def credential(self, **_):
        return Credential()

    monkeypatch.setattr(imap_smtp_tools.ImapSmtpMailTools, "_credential", credential)
    for name in ("send_icloud_message", "_append_draft_sync"):
        monkeypatch.setattr(imap_smtp_tools, name, lambda *a, **k: pytest.fail("a mail went on"))
    tools = imap_smtp_tools.ImapSmtpMailTools(
        provider_id="mailbox", label="Mailbox", settings={"imap_host": "imap.example.test", "smtp_host": "smtp.example.test"})
    told = asyncio.run(getattr(tools, call)(to="you@example.test", subject=HIDDEN[1]))
    assert told["ok"] is False and told["error"]["code"] == "mail_request_invalid"


def test_a_report_by_mail_says_what_is_wrong_and_sends_nothing(monkeypatch, tmp_path):
    async def accounts(self):
        return [{"account_id": "a", "email": "me@example.test", "provider": "icloud"}]

    monkeypatch.setattr(delivery.EmailAccountStore, "list_accounts_async", accounts)
    monkeypatch.setattr(delivery, "send_icloud_message", lambda **_: pytest.fail("a mail went on"))
    told = asyncio.run(delivery.send_report_to_email(entrypoint=None, storage_root=tmp_path, user_id="u", bundle_id="b", account="a",
                                                     recipient_email="you@example.test", subject=HIDDEN[1], body_markdown="x"))
    assert told["ok"] is False and told["error"]["code"] == "mail_request_invalid"


def test_the_servers_own_mail_has_the_same_rule(monkeypatch):
    monkeypatch.setattr(smtplib, "SMTP", lambda *a, **k: pytest.fail("a mail went on"))
    settings = {"enabled": True, "host": "mail.example.test", "port": 25, "from_addr": "me@example.test", "use_tls": False,
                "user": "", "password": ""}
    with pytest.raises(ValueError):
        admin_mail._send_email_sync(cfg=settings, to_addrs=["you@example.test"], subject=HIDDEN[1], body="x")
