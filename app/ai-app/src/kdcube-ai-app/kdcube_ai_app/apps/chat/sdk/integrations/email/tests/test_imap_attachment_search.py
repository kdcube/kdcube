from email.message import EmailMessage
from email.parser import BytesParser

import pytest

from kdcube_ai_app.apps.chat.sdk.integrations.email import icloud, imap_smtp_tools


PLAIN = b'("TEXT" "PLAIN" ("CHARSET" "UTF-8") NIL NIL "7BIT" 12 1 NIL NIL NIL NIL)'
INLINE_IMAGE = b'("IMAGE" "PNG" NIL "<pic>" NIL "BASE64" 4 NIL ("INLINE" NIL) NIL NIL)'
NAMED = b'("APPLICATION" "PDF" ("NAME" "paper.pdf") NIL NIL "BASE64" 4 NIL ("ATTACHMENT" NIL) NIL NIL)'
UNNAMED = b'("APPLICATION" "OCTET-STREAM" NIL NIL NIL "BASE64" 4 NIL ("ATTACHMENT" NIL) NIL NIL)'


def multipart(*parts):
    return b'(' + b''.join(parts) + b' "MIXED" ("BOUNDARY" "boundary") NIL NIL NIL)'


def fetched(uid, structure=None):
    header = f"Subject: message {uid}\r\nFrom: mail@example.test\r\n\r\n".encode()
    prefix = b'1 (UID ' + str(uid).encode() + b' RFC822.SIZE 42 INTERNALDATE "28-Dec-2026 01:00:00 +0000" '
    head_literal = b'BODY[HEADER.FIELDS (MESSAGE-ID FROM TO CC SUBJECT DATE)] {' + str(len(header)).encode() + b'}'
    if structure is None:
        return [(prefix + head_literal, header), b')']
    if isinstance(structure, tuple):
        start, literal, end = structure
        return [(prefix + b'BODYSTRUCTURE ' + start, literal), (end + b' ' + head_literal, header), b')']
    return [(prefix + head_literal, header), b' BODYSTRUCTURE ' + structure + b')']


class Mailbox:
    def __init__(self, structures):
        self.structures = structures
        self.search_args = None
        self.fetches = []

    def select(self, mailbox, readonly):
        assert mailbox == "INBOX"
        assert readonly is True
        return "OK", []

    def uid(self, operation, *args):
        if operation == "SEARCH":
            self.search_args = args
            return "OK", [" ".join(str(uid) for uid in sorted(self.structures)).encode()]
        assert operation == "FETCH"
        uid, query = args
        self.fetches.append((uid, query))
        return "OK", fetched(int(uid), self.structures[int(uid)])

    def close(self):
        pass

    def logout(self):
        pass


def search(monkeypatch, structures, *, query="", limit=10):
    mailbox = Mailbox(structures)
    monkeypatch.setattr(icloud, "_connect_imap", lambda _credentials: mailbox)
    result = icloud._search_sync(creds={}, account={}, mailbox="INBOX", unread_only=False, limit=limit,
                                 query=query, from_email="", to_email="", subject="", since="", before="", text="")
    return result, mailbox


def test_search_agrees_with_mime_read_for_two_attachments_and_inline_image(monkeypatch):
    attached = EmailMessage()
    attached.set_content("Report.")
    attached.add_attachment(b"PDF", maintype="application", subtype="pdf", filename="paper.pdf")
    attached.add_attachment(b"bytes", maintype="application", subtype="octet-stream")
    inline = EmailMessage()
    inline.set_content("See image.")
    inline.add_related(b"image", maintype="image", subtype="png", cid="<pic>")
    assert len(icloud._attachment_metadata(attached)) == 2
    assert not icloud._attachment_metadata(inline)

    result, mailbox = search(monkeypatch, {1: multipart(PLAIN, INLINE_IMAGE), 2: multipart(PLAIN, NAMED, UNNAMED)})
    assert [(row["subject"], row["has_attachments"]) for row in result["messages"]] == [
        ("message 2", True), ("message 1", False),
    ]
    assert [uid for uid, _ in mailbox.fetches] == ["2", "1"]
    assert all("BODYSTRUCTURE" in query and "BODY.PEEK[HEADER.FIELDS" in query for _, query in mailbox.fetches)


def test_attachment_filename_literal_is_not_used_as_message_headers(monkeypatch):
    filename = "Öffnungszeiten (neu).txt".encode()
    structure = (b'("TEXT" "PLAIN" ("NAME" {' + str(len(filename)).encode() + b'}', filename,
                 b') NIL NIL "7BIT" 12 1 NIL NIL NIL NIL)')
    result, _ = search(monkeypatch, {1: structure})
    row = result["messages"][0]
    assert (row["subject"], row["from"], row["has_attachments"]) == ("message 1", "mail@example.test", True)


def test_unknown_structure_is_visible_at_the_provider_boundary(monkeypatch):
    result, _ = search(monkeypatch, {1: None, 2: b'("TEXT"'})
    assert [row["has_attachments"] for row in result["messages"]] == [None, None]
    assert imap_smtp_tools._row_from_summary(result["messages"][0])["has_attachments"] is None
    assert "null" in result["attachment_note"]


def test_attachment_matching_precedes_limit_and_stops_with_enough_results(monkeypatch):
    structures = {uid: PLAIN for uid in range(1, 53)}
    structures[50] = NAMED
    structures[1] = NAMED
    result, mailbox = search(monkeypatch, structures, query="subject:report has:attachment", limit=1)
    assert mailbox.search_args == (None, "ALL", "SUBJECT", '"report"')
    assert [row["subject"] for row in result["messages"]] == ["message 50"]
    scan = result["attachment_scan"]
    assert scan == {"examined": 3, "candidates": 52, "unknown": 0, "complete": True, "result_limit_reached": True}
    assert len(mailbox.fetches) == 3


def test_attachment_search_reports_when_the_examined_set_cannot_answer(monkeypatch):
    structures = {uid: PLAIN for uid in range(1, 53)}
    structures[52] = None
    structures[1] = NAMED
    result, mailbox = search(monkeypatch, structures, query="has:attachment", limit=1)
    assert not result["messages"]
    scan = result["attachment_scan"]
    assert scan["examined"] == 50 and scan["candidates"] == 52
    assert scan["unknown"] == 1 and scan["complete"] is False
    assert "50" in scan["notice"] and "52" in scan["notice"]
    assert len(mailbox.fetches) == 50


@pytest.mark.parametrize(("mime_header", "content_params", "disposition_params"), [
    (b"Content-Disposition: inline; filename*=utf-8''%C3%96.pdf", b'NIL', b"(\"FILENAME*\" \"utf-8''%C3%96.pdf\")"),
    (b"Content-Disposition: inline; filename*0*=utf-8''%C3%96; filename*1*=.pdf", b'NIL',
     b"(\"FILENAME*0*\" \"utf-8''%C3%96\" \"FILENAME*1*\" \".pdf\")"),
    (b"Content-Type: application/pdf; name*=utf-8''%C3%96.pdf", b"(\"NAME*\" \"utf-8''%C3%96.pdf\")", b'NIL'),
])
def test_attachment_search_and_reader_agree_on_encoded_names(monkeypatch, mime_header, content_params, disposition_params):
    raw = b"MIME-Version: 1.0\r\n" + mime_header + b"\r\n\r\nfixture"
    message = BytesParser().parsebytes(raw)
    assert icloud._attachment_metadata(message)[0]["filename"] == "Ö.pdf"
    structure = (b'("APPLICATION" "PDF" ' + content_params + b' NIL NIL "7BIT" 7 NIL ("INLINE" '
                 + disposition_params + b') NIL NIL)')
    result, _ = search(monkeypatch, {1: structure})
    assert result["messages"][0]["has_attachments"] is True


def test_quoted_attachment_words_are_still_a_subject_search(monkeypatch):
    result, mailbox = search(monkeypatch, {1: PLAIN}, query='subject:"mention has:attachment"')
    assert "attachment_scan" not in result
    assert mailbox.search_args == (None, "ALL", "SUBJECT", '"mention has:attachment"')
