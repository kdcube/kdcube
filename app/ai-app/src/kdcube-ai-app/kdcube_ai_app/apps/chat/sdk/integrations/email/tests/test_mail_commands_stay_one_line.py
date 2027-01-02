# SPDX-License-Identifier: MIT
"""What a caller writes stays a value: a made-up IMAP server on this machine writes down every line it receives."""

from __future__ import annotations

import asyncio
import base64
import imaplib
import logging
import re
import socket
import threading

import httpx
import pytest

from kdcube_ai_app.apps.chat.sdk.integrations.email import icloud, imap_smtp_tools
from kdcube_ai_app.apps.utils.logging_config import HttpxQueryFilter

MESSAGE = b"From: a@example.test\r\nTo: b@example.test\r\nSubject: Lamp\r\n\r\nHello\r\n"
BREAKS = ["\r\n", "\n", "\r", "\0", "\x7f"]


class Server:
    """Answers each command with OK, keeps the lines, and takes a counted literal as a server does."""

    def __init__(self, search="OK", silent_at=None):
        self.lines, self.search, self.silent_at = [], search, silent_at
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                connection, _ = self.listener.accept()
            except OSError:
                return
            try:
                self._talk(connection)
            except OSError:   # the caller has given up on a silent server
                pass

    def _talk(self, connection):
        with connection, connection.makefile("rwb") as stream:
            self._say(stream, b"* OK ready")
            for line in stream:
                line = line.rstrip(b"\r\n")
                self.lines.append(line)
                if self.silent_at and self.silent_at in line:
                    continue
                literal = re.search(rb"\{(\d+)\}$", line)
                if literal:
                    self._say(stream, b"+ go on")
                    self.lines.append(stream.read(int(literal.group(1))))
                    stream.readline()
                tag, _, rest = line.partition(b" ")
                if rest.startswith(b"CAPABILITY"):
                    self._say(stream, b"* CAPABILITY IMAP4rev1")
                if rest.startswith((b"EXAMINE", b"SELECT")):
                    self._say(stream, b"* 1 EXISTS")
                if rest.startswith(b"UID SEARCH"):
                    if self.search != "OK":
                        self._say(stream, tag + b" " + self.search.encode() + b" [BADCHARSET] secret words of the server")
                        continue
                    self._say(stream, b"* SEARCH 7")
                if rest.startswith(b"UID FETCH"):
                    self._say(stream, b"* 1 FETCH (UID 7 RFC822 {%d}" % len(MESSAGE))
                    stream.write(MESSAGE + b")\r\n")
                self._say(stream, tag + b" OK done")
                if rest.startswith(b"LOGOUT"):
                    break

    @staticmethod
    def _say(stream, line):
        stream.write(line + b"\r\n")
        stream.flush()

    @property
    def commands(self):
        return [line.split(b" ", 1)[1] for line in self.lines if re.match(rb"[A-Z]{4}\d+ ", line)]


class _PlainConnection(icloud._OneLineCommands, imaplib.IMAP4):
    pass


class _Credential:
    ok, account_id, email = True, "mailbox-1", "reading-room@example.test"
    raw_credential = {"app_password": "made-up"}


@pytest.fixture
def world(monkeypatch):
    def make(**options):
        server = Server(**options)

        def connect(creds):
            connection = _PlainConnection("127.0.0.1", server.port, timeout=0.5 if server.silent_at else 5)
            connection.login("made-up", "made-up")
            return connection

        monkeypatch.setattr(icloud, "_connect_imap", connect)
        monkeypatch.setattr(imap_smtp_tools, "_connect_imap", connect)

        async def credential(self, **_):
            return _Credential()

        monkeypatch.setattr(imap_smtp_tools.ImapSmtpMailTools, "_credential", credential)
        return server, imap_smtp_tools.ImapSmtpMailTools(provider_id="mailbox", label="Mailbox")

    return make


def _id(mailbox, uid="7"):
    return f"imap:{base64.urlsafe_b64encode(mailbox.encode()).decode().rstrip('=')}:{uid}"


FIELDS = ["mailbox", "query", "from_email", "to_email", "subject", "since", "before", "text"]


@pytest.mark.parametrize("line_end", BREAKS)
@pytest.mark.parametrize("field", FIELDS)
def test_a_line_break_in_any_part_of_a_search_is_refused_before_a_mailbox_is_opened(world, field, line_end):
    server, mail = world()
    store, account = mail._adapter_inputs(_Credential())
    answer = asyncio.run(icloud.fetch_icloud_messages(store=store, account=account, **{field: f"2026{line_end}X9 NOOP"}))
    assert answer["ok"] is False and answer["error"]["code"] == "mail_request_invalid"
    assert server.lines == []


@pytest.mark.parametrize("line_end", BREAKS)
@pytest.mark.parametrize("query", ['in:"INBOX{}X9 NOOP" lamp', 'before:"1{}X9 NOOP"', 'after:"1{}X9 NOOP"', "lamp in:a{}X9",
                                   'from:"a{}X9 NOOP"', 'subject:"a{}X9 NOOP"', 'to:"a{}X9 NOOP"'])
def test_what_an_agent_searches_never_becomes_a_command(world, query, line_end):
    server, mail = world()
    asyncio.run(mail.search(query=query.format(line_end)))
    assert not any(command.startswith((b"NOOP", b"X9")) for command in server.commands)
    assert not any(line.startswith((b"X9", b" NOOP")) for line in server.lines)


@pytest.mark.parametrize("text", ["lamp\r\nX9 NOOP", "lamp\nX9 NOOP"])
def test_a_line_break_between_plain_words_is_only_a_space(world, text):
    server, mail = world()
    assert asyncio.run(mail.search(query=text))["ok"] is True
    assert not any(command.startswith(b"NOOP") for command in server.commands)
    assert not any(line.startswith(b"X9") for line in server.lines)


@pytest.mark.parametrize("message_id", [
    "7\r\nX9 NOOP", "7 (FLAGS)", "1:*", "*", "", " ", _id("INBOX", "7\r\nX9 NOOP"), _id("INBOX", "1:*"),
    _id("INBOX\r\nX9 NOOP"), "imap:x", "imap:%%%:7", "imap:gICA:7"])
def test_a_message_id_is_one_number_in_one_mailbox(world, message_id):
    server, mail = world()
    for call in (mail.read_message(message_id=message_id), mail.read_attachment(message_id=message_id, part_id="1"),
                 mail.send_draft(draft_id=message_id)):
        assert asyncio.run(call)["ok"] is False
    assert not any(command.startswith((b"UID", b"NOOP")) for command in server.commands)
    assert not any(line.startswith(b"X9") for line in server.lines)


def test_two_parts_with_other_letters_are_refused_plainly(world):
    server, mail = world()
    answer = asyncio.run(mail.search(query="subject:ключ лампа"))
    assert answer["error"]["message"] == "Letters outside English can stand in one part of a mail search only."
    assert not any(command.startswith(b"UID") for command in server.commands)


def test_nothing_can_stand_behind_a_quoted_mailbox_name():
    assert icloud.imap_mailbox_arg('"Sent Messages"') == '"Sent Messages"'
    assert icloud.imap_mailbox_arg('"a" (CONDSTORE) "b"') == r'"a\" (CONDSTORE) \"b"'
    assert icloud.imap_mailbox_arg('"') == r'"\""'


@pytest.mark.parametrize("name, sent", [("Entwürfe", "Entw&APw-rfe"), ("Чернетки", '&BCcENQRABD0ENQRCBDoEOA-'),
                                        ("Bücher & mehr", '"B&APw-cher &- mehr"'), ("R&D", "R&D")])
def test_a_mailbox_name_with_other_letters_is_written_as_imap_does(name, sent):
    assert icloud.imap_mailbox_arg(name) == sent


@pytest.mark.parametrize("argument", ["INBOX\r\nX9 NOOP", b"INBOX\nX9 NOOP"])
def test_the_connection_itself_sends_no_second_line(world, argument):
    server, _ = world()
    connection = icloud._connect_imap({})
    with pytest.raises(icloud.MailRequestInvalid):
        connection.select(argument)
    connection.logout()
    assert not any(line.startswith(b"X9") for line in server.lines)


def test_the_real_connection_has_that_look_and_a_time_limit(monkeypatch):
    seen = {}

    def opened(self, *args, **options):
        seen.update(options)

    monkeypatch.setattr(imaplib.IMAP4_SSL, "__init__", opened)
    monkeypatch.setattr(imaplib.IMAP4_SSL, "login", lambda *_: None)
    assert isinstance(icloud._connect_imap({}), icloud._OneLineCommands)
    assert seen["timeout"] == icloud.IMAP_TIMEOUT_SECONDS


def test_an_ordinary_search_and_reading_go_on_as_before(world):
    server, mail = world()
    found = asyncio.run(mail.search(query='in:"Sent Messages" from:a@example.test after:2026/12/01 "second key"'))
    assert found["ok"] is True and found["ret"]["count"] == 1
    assert b'EXAMINE "Sent Messages"' in server.commands
    assert b'UID SEARCH ALL FROM "a@example.test" SINCE 01-Dec-2026 TEXT "\\"second key\\""' in server.commands
    read = asyncio.run(mail.read_message(message_id=found["ret"]["messages"][0]["id"]))
    assert read["ok"] is True and read["ret"]["message"]["headers"]["subject"] == "Lamp"


@pytest.mark.parametrize("query, command, words", [
    ("Schlüssel", b"UID SEARCH CHARSET UTF-8 ALL TEXT {10}", "Schlüssel"),
    ('subject:"ключ два" from:a@example.test', b'UID SEARCH CHARSET UTF-8 ALL FROM "a@example.test"', None)])
def test_other_letters_are_searched_as_utf_8(world, query, command, words):
    server, mail = world()
    assert asyncio.run(mail.search(query=query))["ok"] is True
    assert any(line.startswith(command) for line in server.commands)
    if words:
        assert words.encode() in server.lines


@pytest.mark.parametrize("answer", ["NO", "BAD"])
def test_a_server_without_other_letters_is_said_plainly(world, caplog, answer):
    _, mail = world(search=answer)
    result = asyncio.run(mail.search(query="Schlüssel"))
    assert result["error"]["message"] == "This mail server can be searched with English letters only."
    assert "Schlüssel" not in caplog.text


def test_a_failed_search_logs_no_address_no_words_and_nothing_of_the_server(world, caplog):
    _, mail = world(search="BAD")
    assert asyncio.run(mail.search(query="lamp"))["ok"] is False
    assert "search failed" in caplog.text
    assert not any(word in caplog.text for word in ("example.test", "lamp", "secret words"))


@pytest.mark.parametrize("field", ["to", "cc", "bcc", "subject"])
@pytest.mark.parametrize("line_end", ["\r\n", "\r"])
def test_a_header_takes_no_line_of_the_callers_own(world, monkeypatch, field, line_end):
    server, mail = world()
    values = {"to": "a@example.test", "subject": "Lamp", "body_markdown": "Hello"}
    values[field] = f"a@example.test{line_end}Reply-To: x@example.test"
    sent = {}

    def smtp(*, creds, msg):
        sent["message"] = msg
        return {"ok": True}

    monkeypatch.setattr(icloud, "_smtp_send_sync", smtp)
    for call in (mail.send, mail.create_draft):
        sent.clear()
        answer = asyncio.run(call(**values))
        if answer["ok"]:
            assert "message" not in sent or sent["message"]["Reply-To"] is None
        else:
            assert answer["error"]["code"] == "mail_request_invalid"
    assert not any(line.lower().startswith(b"reply-to") for line in server.lines)


def test_the_kind_of_an_attachment_is_one_line(world):
    _, mail = world()
    answer = asyncio.run(mail.create_draft(to="a@example.test", body_markdown="Hello", attachments_base64=[
        {"filename": "a.txt", "content_base64": "YQ==", "mime_type": "text/plain\r\nBcc: x@example.test"}]))
    assert answer["ok"] is False


def test_the_request_log_keeps_no_query():
    rule = HttpxQueryFilter()
    for path in ("/messages?q=invoice%204711", "/plain"):
        url = httpx.URL(f"https://mail.example.test{path}")
        record = logging.LogRecord(
            name="httpx",
            level=logging.INFO,
            pathname=__file__,
            lineno=0,
            msg='HTTP Request: %s %s "%s %d %s"',
            args=("GET", url, "HTTP/1.1", 200, "OK"),
            exc_info=None,
        )
        assert rule.filter(record)
        assert record.getMessage() == f'HTTP Request: GET {url.copy_with(query=None)} "HTTP/1.1 200 OK"'


@pytest.mark.parametrize("silent_at", [None, b"APPEND", b" SELECT", b"UID STORE", b"EXPUNGE"])
def test_a_draft_that_went_out_is_never_called_a_failed_send(world, monkeypatch, silent_at):
    server, mail = world(silent_at=silent_at)
    sent = []

    class Smtp:
        def __init__(self, *_, **__): ...
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def starttls(self, **_): ...
        def login(self, *_): ...

        def sendmail(self, sender, recipients, raw):
            sent.append(recipients)
            return {}

    monkeypatch.setattr(icloud.smtplib, "SMTP", Smtp)
    store, account = mail._adapter_inputs(_Credential())
    answer = asyncio.run(icloud.send_icloud_draft(store=store, account=account, draft_id=_id("Drafts"), sent_mailbox="Sent"))
    assert sent == [["b@example.test"]]
    assert answer["ok"] is True and answer["draft_removed"] is (silent_at is None)
    assert answer["sent_copy_mailbox"] == ("" if silent_at == b"APPEND" else "Sent")
