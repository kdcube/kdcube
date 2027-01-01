# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Files of a mail by upload and by link: only the file the call names goes out, and an address serves one use."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.sdk.integrations import file_staging as staging
from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import load_dynamic_module_for_path
from kdcube_ai_app.apps.chat.sdk.solutions.conversation.download_links import (
    mint_file_download_token,
    verify_file_download_token,
)

BUNDLE = Path(__file__).resolve().parents[1]
ANA = {"user_id": "ana", "tenant_id": "t", "project_id": "p"}
PDF = b"%PDF-1.7 a letter" * 100


def _load(name):
    return load_dynamic_module_for_path(BUNDLE / name)[1]


@pytest.fixture
def desk(tmp_path, monkeypatch):
    module = _load("services/productivity/mail_files.py")
    who = dict(ANA)
    monkeypatch.setattr(module, "get_current_user_identity", lambda: who)
    said = {"state": module.AV_CLEAN, "on": True}
    monkeypatch.setattr(module, "get_settings", lambda: SimpleNamespace(PLATFORM=SimpleNamespace(
        HOSTED_SERVICES=SimpleNamespace(AV=SimpleNamespace(APP_AV_SCAN=said["on"])))))

    async def scan(data, seconds):
        said["scanned"] = data
        return SimpleNamespace(state=said["state"])

    monkeypatch.setattr(module, "av_check_bytes_async", scan)
    root = staging.staging_root(str(tmp_path))

    async def place(owner, info):
        ref = staging.new_staged_ref(info["filename"])
        staging.create_slot(root, ref, owner, ttl_seconds=info["ttl_seconds"])
        return {"staged_ref": ref, "upload_url": "https://here/up", "expires_at": 1, "max_bytes": 1}

    async def link(owner, info):
        return {"url": "https://here/down", "expires_at": 1}

    files = module.MailFiles(root=lambda: root, place=place, link=link)

    def lay(name="letter.pdf", data=PDF):
        ret = asyncio.run(files.place(name, where="w"))["ret"]
        staging.save_staged(root, ret["staged_ref"], data, owner=None)
        return {"staged_ref": ret["staged_ref"], "filename": ret["filename"], "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}

    return SimpleNamespace(module=module, files=files, root=root, who=who, said=said, lay=lay)


def _read(desk, *files):
    return asyncio.run(desk.files.read(list(files), where="w"))


def test_the_named_bytes_go_out_and_are_gone_after(desk):
    one = desk.lay()
    attachments, why = _read(desk, one)
    assert why is None
    assert [(a["filename"], base64.b64decode(a["content_base64"])) for a in json.loads(attachments)] == [("letter.pdf", PDF)]
    asyncio.run(desk.files.drop([one]))
    assert _read(desk, one)[1]["error"]["code"] == "file_gone"


def test_a_file_exchanged_after_it_was_named_stays_here(desk):
    one = desk.lay()
    staging.save_staged(desk.root, one["staged_ref"], b"x" * len(PDF), owner=None)
    assert _read(desk, one)[1]["error"]["code"] == "file_changed"


@pytest.mark.parametrize("wrong", [{"filename": "other.pdf"}, {"size": len(PDF) + 1}, {"sha256": "0" * 64}])
def test_each_word_about_the_file_has_to_be_right(desk, wrong):
    assert _read(desk, {**desk.lay(), **wrong})[1]["error"]["code"] == "file_changed"


@pytest.mark.parametrize("field", ["user_id", "tenant_id", "project_id"])
def test_nobody_else_names_the_file(desk, field):
    one = desk.lay()
    desk.who[field] = "bo"
    assert _read(desk, one)[1]["error"]["code"] == "file_gone"


@pytest.mark.parametrize("bad", ["staged:x", {}, {"staged_ref": "a", "filename": "b", "size": True, "sha256": "c"}])
def test_an_entry_that_is_not_whole_is_refused(desk, bad):
    assert _read(desk, bad)[1]["error"]["code"] == "file_entry_invalid"


def test_too_many_or_too_large_is_refused_before_anything_is_read(desk):
    one = desk.lay()
    assert _read(desk, *[one] * 11)[1]["error"]["code"] == "too_many_files"
    half = {**one, "size": staging.MAX_STAGED_FILE_BYTES // 2 + 1}
    assert _read(desk, half, half)[1]["error"]["code"] == "files_too_large"


def test_the_place_carries_the_name_the_mail_will_have(desk):
    name = asyncio.run(desk.files.place("../../M\u00e4rz\n.pdf", where="w"))["ret"]["filename"]
    assert name == desk.module._safe_filename(name) and "/" not in name and "\n" not in name


@pytest.mark.parametrize("given, kept", [
    ("Звіт за грудень.pdf", "Звіт за грудень.pdf"), ("发票.pdf", "发票.pdf"), ("Ma\u0308rz.pdf", "M\u00e4rz.pdf"),
    ("a\u202efdp.exe", "a_fdp.exe"), ("../../etc/passwd", "passwd"), ("...", "attachment.bin"),
])
def test_a_name_stays_readable_in_every_script_and_harmless(desk, given, kept):
    assert desk.module._safe_filename(given) == kept


@pytest.mark.parametrize("given", ["я" * 400 + ".pdf", "a" * 400, "a" * 150 + ".pdf", "a." + "b" * 400, "字" * 119 + "." + "字" * 9, ". ._", "\ud800.pdf"])
def test_a_long_name_fits_and_cleaning_it_again_changes_nothing(desk, given):
    name = desk.module._safe_filename(given)
    assert 0 < len(name) <= 120 and len(name.encode()) <= 200 and desk.module._safe_filename(name) == name
    ref = staging.new_staged_ref(name)
    staging.save_staged(desk.root, ref, b"x", owner=ANA)
    assert staging.load_staged(desk.root, ref, owner=ANA) == (name, b"x")


@pytest.mark.parametrize("filename", ["Звіт.pdf", "Звіт [review] (draft).pdf"])
def test_a_letter_carries_the_name_as_it_was_shown(desk, filename):
    from email import message_from_bytes, policy
    from kdcube_ai_app.apps.chat.sdk.integrations.google import gmail_tools

    one = desk.lay(filename)
    items, errors = gmail_tools._load_inline_attachments(_read(desk, one)[0])
    assert not errors and items[0]["filename"] == one["filename"] == filename
    from email.message import EmailMessage
    letter = EmailMessage()
    letter.set_content("x")
    letter.add_attachment(items[0]["data"], maintype="application", subtype="pdf", filename=items[0]["filename"])
    parts = list(message_from_bytes(letter.as_bytes(), policy=policy.default).iter_attachments())
    assert parts[0].get_filename() == filename


def test_a_file_waits_a_day_and_not_longer(desk, monkeypatch):
    one, now = desk.lay(), staging.time.time()
    monkeypatch.setattr(staging.time, "time", lambda: now + 23 * 3600)
    assert _read(desk, one)[1] is None
    monkeypatch.setattr(staging.time, "time", lambda: now + 24 * 3600 + 5)
    assert _read(desk, one)[1]["error"]["code"] == "file_gone"


def _received(data=PDF):
    return {"ok": True, "error": None, "ret": {
        "filename": "../in.pdf", "mime_type": "application/pdf", "size_bytes": len(data), "content_base64": base64.b64encode(data).decode()}}


def test_a_received_file_is_given_as_a_link_and_can_be_sent_on(desk):
    ret = asyncio.run(desk.files.give(_received(), where="w"))["ret"]
    assert "content_base64" not in ret and ret["url"] == "https://here/down"
    assert (ret["filename"], ret["size"], ret["sha256"]) == ("in.pdf", len(PDF), hashlib.sha256(PDF).hexdigest())
    assert desk.said["scanned"] == PDF
    assert _read(desk, {name: ret[name] for name in ("staged_ref", "filename", "size", "sha256")})[1] is None


def test_a_received_file_waits_an_hour(desk, monkeypatch):
    ret, now = asyncio.run(desk.files.give(_received(), where="w"))["ret"], staging.time.time()
    monkeypatch.setattr(staging.time, "time", lambda: now + staging.STAGED_TTL_SECONDS + 5)
    with pytest.raises(FileNotFoundError):
        staging.load_staged(desk.root, ret["staged_ref"], owner=None)


@pytest.mark.parametrize("state, code", [("AV_INFECTED", "attachment_has_a_virus"), ("AV_NOT_CHECKED", "attachment_not_checked")])
def test_without_a_clean_answer_nothing_is_kept(desk, state, code):
    desk.said["state"] = getattr(desk.module, state, "not_checked")
    assert asyncio.run(desk.files.give(_received(), where="w"))["error"]["code"] == code
    assert not list(desk.root.iterdir())


def test_a_deployment_that_scans_nothing_still_gives_files(desk):
    desk.said.update(on=False, state="not_checked")
    assert asyncio.run(desk.files.give(_received(), where="w"))["ok"]


def test_an_address_for_reading_never_writes_and_the_other_way_round():
    reads, _ = mint_file_download_token("s", fi_ref="staged:a", user_id="", include_identity=False)
    writes, _ = mint_file_download_token("s", fi_ref="staged:a", user_id="", include_identity=False, writes=True)
    assert verify_file_download_token("s", writes, fi_ref="staged:a", require_user_scope=False, writes=True)["use"] == "write"
    for token, writing in ((reads, True), (writes, False)):
        with pytest.raises(ValueError):
            verify_file_download_token("s", token, fi_ref="staged:a", require_user_scope=False, writes=writing)


def test_the_sweep_leaves_a_file_that_asked_for_longer(desk):
    import os

    one, short = desk.lay(), staging.new_staged_ref("short.txt")
    staging.save_staged(desk.root, short, b"x", owner=ANA)
    old = staging.time.time() - 2 * 3600
    for entry in desk.root.iterdir():
        os.utime(entry, (old, old))
    staging.sweep_expired(desk.root)
    assert [entry.name for entry in desk.root.iterdir()] == [staging.parse_staged_ref(one["staged_ref"])[0]]


class _Mailbox:
    """The mail transport, as far as these tools use it: it keeps what it was given."""

    def __init__(self, ok=True):
        self.ok, self.sent = ok, []

    async def send_gmail_inline(self, **mail):
        self.sent.append(mail)
        return {"ok": self.ok, "error": None, "ret": {}}

    create_gmail_draft = send_gmail_inline

    async def read_gmail_attachment(self, **asked):
        self.sent.append(asked)
        return _received()


@pytest.fixture
def surface(desk, monkeypatch):
    module = _load("surfaces/mcp/productivity.py")
    box = _Mailbox()
    account = SimpleNamespace(account_id="acc", provider=SimpleNamespace(transport="gmail", provider_id="google"))

    async def one_account(**_):
        return [account]

    async def specs():
        return [account.provider]

    async def allowed(*_, **__):
        return SimpleNamespace(denial=None, account_for=lambda _: account)

    async def nothing(*_, **__):
        return None

    for name, value in {
        "GmailTools": lambda: box, "discover_mail_providers": specs, "list_mail_accounts": one_account,
        "mail_tool_requirement": lambda *_: {}, "resolve_tool_requirements": allowed, "enforce_tool_requirements": nothing,
        "delegated_credential_view": lambda _: SimpleNamespace(account_scope={}, client_id="", resources=()),
    }.items():
        monkeypatch.setattr(module, name, value)
    app = module.build_productivity_mcp_app(
        name="t", config_factory=dict, tenant_factory=lambda: "t", project_factory=lambda: "p", mail_files=desk.files)

    def call(tool, **arguments):
        answer = asyncio.run(app.call_tool(tool, arguments))
        blocks = getattr(answer, "content", None) or (answer[0] if isinstance(answer, tuple) else answer)
        return json.loads(blocks[0].text)

    return SimpleNamespace(call=call, box=box)


@pytest.mark.parametrize("tool", ["productivity_mail_send", "productivity_mail_draft"])
def test_a_mail_takes_the_file_and_removes_it_only_after_it_went(desk, surface, tool):
    one = desk.lay()
    surface.box.ok = False
    assert not surface.call(tool, to="a@b.test", files=[one])["ok"]
    surface.box.ok = True
    assert surface.call(tool, to="a@b.test", files=[one])["ok"]
    assert base64.b64decode(json.loads(surface.box.sent[-1]["attachments_base64"])[0]["content_base64"]) == PDF
    assert surface.call(tool, to="a@b.test", files=[one])["error"]["code"] == "file_gone" and len(surface.box.sent) == 2


def test_nothing_goes_when_the_file_was_exchanged_or_given_twice(desk, surface):
    one = desk.lay()
    twice = surface.call("productivity_mail_send", to="a@b.test", files=[one], attachments_base64="[]")
    assert twice["error"]["code"] == "files_given_twice"
    staging.save_staged(desk.root, one["staged_ref"], b"other", owner=None)
    assert surface.call("productivity_mail_send", to="a@b.test", files=[one])["error"]["code"] == "file_changed"
    assert not surface.box.sent


def test_a_mail_without_a_file_and_an_attachment_as_text_stay_as_they_were(surface):
    assert surface.call("productivity_mail_send", to="a@b.test")["ok"] and surface.box.sent[0]["attachments_base64"] == ""
    assert "content_base64" in surface.call("productivity_mail_attachment", message_id="m", part_id="1")["ret"]
    assert "max_bytes" not in surface.box.sent[1]


def test_an_attachment_as_a_file_and_a_place_come_through_the_surface(surface):
    ret = surface.call("productivity_mail_attachment", message_id="m", part_id="1", as_file=True)["ret"]
    assert ret["url"] and "content_base64" not in ret and surface.box.sent[0]["max_bytes"] == staging.MAX_STAGED_FILE_BYTES
    assert surface.call("productivity_request_upload", filename="a b.pdf")["ret"]["filename"] == "a b.pdf"


def test_a_file_from_slack_goes_the_way_of_an_attachment(desk, surface, monkeypatch):
    asked = []

    async def read_file(self, **said):
        asked.append(said)
        ret = {"file_id": "F1", "filename": "letter.pdf", "mime_type": "application/pdf", "size_bytes": len(PDF), "account_id": "acc"}
        return {"ok": True, "error": None, "ret": {**ret, **({"content_base64": base64.b64encode(PDF).decode()} if said["with_bytes"] else {})}}

    monkeypatch.setattr("kdcube_ai_app.apps.chat.sdk.integrations.slack.tools.SlackTools.read_file", read_file)
    told = surface.call("productivity_slack_file", file_id="F1")["ret"]
    assert "content_base64" not in told and "url" not in told
    given = surface.call("productivity_slack_file", file_id="F1", as_file=True)["ret"]
    assert given["url"] and given["size"] == len(PDF) and "content_base64" not in given
    assert [one["max_bytes"] for one in asked] == [staging.MAX_STAGED_FILE_BYTES] * 2


@pytest.fixture
def linkedin(surface, monkeypatch):
    """What each way of publishing was given."""
    went = []

    def publishing(kind):
        async def publish(self, **said):
            went.append((kind, said))
            return {"ok": True, "error": None, "ret": {"post_urn": "urn:li:share:1"}}
        return publish

    for kind in ("publish", "publish_document", "publish_video", "publish_poll", "publish_staged", "update_linkedin_post_text",
                 "delete_linkedin_post", "delete_linkedin_comment"):
        monkeypatch.setattr(f"kdcube_ai_app.apps.chat.sdk.integrations.linkedin.tools.LinkedInTools.{kind}", publishing(kind))
    return went


@pytest.mark.parametrize("tool, kind, more", [
    ("image", "publish", {}), ("article", "publish", {"link": "https://library.test", "title": "The library"}),
    ("document", "publish_document", {"title": "Opening hours"}), ("video", "publish_video", {})])
def test_what_is_published_at_linkedin_is_the_very_file_the_call_names(desk, surface, linkedin, tool, kind, more):
    place = surface.call("productivity_linkedin_request_upload", filename="letter.pdf")
    assert place["ok"] and place["ret"]["upload_url"]
    one, changed = desk.lay(), {**desk.lay(), "sha256": "0" * 64}
    tool = f"productivity_linkedin_post_{tool}"
    assert not surface.call(tool, text="Open on Sunday", files=[changed], **more)["ok"] and linkedin == []
    assert surface.call(tool, text="Open on Sunday", files=[one], **more)["ok"]
    [(way, said)] = linkedin
    [sent] = said["files"] if way == "publish" else [said["file"]]
    assert way == kind and sent == {"filename": "letter.pdf", "data": PDF} and said["text"] == "Open on Sunday"
    if "link" in more:
        assert said["article"] == {"source": "https://library.test", "title": "The library", "description": "", "thumbnail_alt": ""}
    assert surface.call(tool, text="Open on Sunday", files=[one], **more)["error"]["code"] == "file_gone", "gone after it went out"


@pytest.mark.parametrize("tool, more, count", [
    ("document", {"title": "Opening hours"}, 0), ("document", {"title": "Opening hours"}, 2), ("video", {}, 0), ("video", {}, 2),
    ("article", {"link": "https://library.test", "title": "The library"}, 2), ("image", {}, 0), ("image", {}, 11)])
def test_the_wrong_number_of_files_publishes_nothing(desk, surface, linkedin, tool, more, count):
    said = surface.call(f"productivity_linkedin_post_{tool}", text="Open", files=[desk.lay() for _ in range(count)], **more)
    assert said["error"]["code"] == "files_not_as_asked" and linkedin == []


def test_a_link_goes_without_a_picture(surface, linkedin):
    assert surface.call("productivity_linkedin_post_article", text="Read this", link="https://library.test", title="The library")["ok"]
    assert linkedin[0][1]["files"] == [] and linkedin[0][1]["alt_texts"] == []


_ADDRESS = "https://www.linkedin.com/feed/update/urn:li:share:7123456789"


@pytest.mark.parametrize("tool, more, given", [
    ("edit_post", {"text": "Open on Sunday"}, {"text": "Open on Sunday"}), ("delete_post", {}, {}),
    ("delete_comment", {"comment_id": "42"}, {"comment_id": "42"})])
def test_who_is_asked_about_a_post_gets_its_address(surface, linkedin, tool, more, given):
    """The bare number tells a person nothing; what they open is what is changed."""
    tool = f"productivity_linkedin_{tool}"
    for other in ("urn:li:share:7123456789", "https://www.linkedin.com.example/feed/update/urn:li:share:1", f"{_ADDRESS}?next=2",
                  "https://www.linkedin.com/feed/update/urn:li:person:1", f"see {_ADDRESS}"):
        assert surface.call(tool, post=other, **more)["error"]["code"] == "post_address_expected" and linkedin == []
    assert surface.call(tool, post=_ADDRESS, **more)["ok"]
    assert linkedin[0][1] == {"post_urn": "urn:li:share:7123456789", "account_id": "", **given}


def test_a_comment_is_named_by_its_number(surface, linkedin):
    said = surface.call("productivity_linkedin_delete_comment", post=_ADDRESS, comment_id="42),urn:li")
    assert said["error"]["code"] == "comment_id_expected" and linkedin == []


@pytest.mark.parametrize("tool, more", [
    ("post_image", {}), ("post_article", {"link": "https://library.test", "title": "The library"}), ("post_video", {}),
    ("post_document", {"title": "Hours"}), ("post_poll", {"question": "When?", "options": ["Sunday", "Monday"]}),
    ("edit_post", {"post": _ADDRESS})])
@pytest.mark.parametrize("text", ["a" * 3001, "(" * 1501, "\U0001f4da" * 1501])
def test_what_was_approved_is_never_cut(desk, surface, linkedin, tool, more, text):
    """As LinkedIn counts it: a bracket goes out with a sign before it, a picture sign counts twice."""
    files = {"files": [desk.lay()]} if tool in {"post_image", "post_video", "post_document"} else {}
    assert surface.call(f"productivity_linkedin_{tool}", text=text, **files, **more)["error"]["code"] == "text_too_long" and linkedin == []


@pytest.fixture
def letter(surface):
    """A letter in the mailbox: ``parts`` are its files, ``more`` changes what the mailbox says of it."""
    said = SimpleNamespace(parts={"1": ("plan.pdf", PDF)}, more={})

    async def read_gmail_message(**asked):
        return {"ok": True, "error": None, "ret": {
            "headers": {"subject": "Opening hours", "from": "Ben <ben@library.test>", "to": "ana@library.test", "date": "Sun, 27 Dec 2026"},
            "body_text": "Open on Sunday.", "attachments": [{"part_id": part, "filename": name} for part, (name, _data) in said.parts.items()],
            "inline_attachment_count": 1, **said.more}}

    async def read_gmail_attachment(**asked):
        name, data = said.parts[asked["part_id"]]
        return {"ok": True, "error": None, "ret": {"filename": name, "size_bytes": len(data), "content_base64": base64.b64encode(data).decode()}}

    surface.box.read_gmail_message, surface.box.read_gmail_attachment = read_gmail_message, read_gmail_attachment
    return said


@pytest.mark.parametrize("filename, data", [("plan.pdf", PDF), ("Öffnungszeiten (neu).txt", b"New opening hours.\r\n")])
def test_a_mail_is_made_ready_to_forward_and_the_sending_tool_takes_it_as_it_is(desk, surface, letter, filename, data):
    letter.parts["1"] = (filename, data)
    ret = surface.call("productivity_mail_prepare_forward", message_id="m", note="For Sunday")["ret"]
    assert surface.box.sent == [], "nothing goes out by this"
    assert ret["subject"] == "Fwd: Opening hours" and ret["body_markdown"] == (
        "For Sunday\n\n> ---------- Forwarded message ----------\n> From: Ben <ben@library.test>\n> Date: Sun, 27 Dec 2026\n"
        "> Subject: Opening hours\n> To: ana@library.test\n>\n> Open on Sunday.")
    assert ret["text_was_cut"] is False and ret["pictures_in_the_text_left_out"] == 1 and desk.said["scanned"] == data
    [attachment] = ret["files"]
    assert attachment["filename"] == filename
    assert staging.load_staged(desk.root, attachment["staged_ref"], owner=ANA) == (filename, data)
    assert surface.call("productivity_mail_send", to="olga@library.test", subject=ret["subject"], body_markdown=ret["body_markdown"],
                        files=ret["files"], account_id=ret["account_id"])["ok"]
    [sent] = surface.box.sent
    assert [(one["filename"], base64.b64decode(one["content_base64"])) for one in json.loads(sent["attachments_base64"])] == [(filename, data)]


def test_a_forwarded_file_waits_as_long_as_one_that_was_uploaded(desk, surface, letter, monkeypatch):
    [one] = surface.call("productivity_mail_prepare_forward", message_id="m")["ret"]["files"]
    now = staging.time.time()
    monkeypatch.setattr(staging.time, "time", lambda: now + 6 * 3600)
    assert _read(desk, one)[1] is None


@pytest.mark.parametrize("state, code", [("infected", "attachment_has_a_virus"), ("silent", "attachment_not_checked")])
def test_one_file_that_may_not_go_on_keeps_them_all_here(desk, surface, letter, monkeypatch, state, code):
    letter.parts["2"] = ("two.pdf", b"two")
    laid, real = [], desk.module.MailFiles.drop

    async def drop(self, files):
        laid.extend(files)
        await real(self, files)

    async def scan(data, seconds):
        return SimpleNamespace(state=desk.module.AV_CLEAN if data == PDF else desk.module.AV_INFECTED if state == "infected" else "no answer")
    monkeypatch.setattr(desk.module, "av_check_bytes_async", scan)
    monkeypatch.setattr(desk.module.MailFiles, "drop", drop)
    said = surface.call("productivity_mail_prepare_forward", message_id="m")
    assert said["error"]["code"] == code and [one["filename"] for one in laid] == ["plan.pdf"]
    assert _read(desk, laid[0])[1]["error"]["code"] == "file_gone"


def test_what_does_not_fit_is_said(surface, letter):
    letter.more = {"body_text_truncated": True}
    ret = surface.call("productivity_mail_prepare_forward", message_id="m", with_files=False)["ret"]
    assert ret["text_was_cut"] is True and ret["body_markdown"].endswith("> [The rest of the message was cut here.]") and ret["files"] == []
    letter.more = {"body_text": "", "snippet": "Open on"}
    ret = surface.call("productivity_mail_prepare_forward", message_id="m", with_files=False)["ret"]
    assert ret["text_was_cut"] is True and "> Open on\n" in ret["body_markdown"], "a snippet is only how it begins"
    letter.more = {"body_text": "a" * 20001}
    assert surface.call("productivity_mail_prepare_forward", message_id="m", with_files=False)["ret"]["text_was_cut"] is True
    letter.parts = {str(n): (f"{n}.pdf", b"x") for n in range(11)}
    assert surface.call("productivity_mail_prepare_forward", message_id="m")["error"]["code"] == "too_many_files"


def test_the_receiver_sees_the_letter_line_by_line(surface, letter):
    """In the finished mail, not only in what the agent is given."""
    from kdcube_ai_app.apps.chat.sdk.integrations.email.delivery import build_email_message

    letter.more = {"body_text": "Shelf Lane 4\nBooktown\n\n# 12 is the door\n1. Ring twice"}
    ret = surface.call("productivity_mail_prepare_forward", message_id="m", note="For Sunday", with_files=False)["ret"]
    mail = build_email_message(sender_email="ana@library.test", recipients=["olga@library.test"], subject=ret["subject"], body_text=ret["body_markdown"])
    page = mail.get_body(("html",)).get_content()
    assert "<p>For Sunday</p>" in page and "Shelf Lane 4<br>Booktown<br><br># 12 is the door<br>1. Ring twice</blockquote>" in page
    assert "Date: Sun, 27 Dec 2026<br>Subject: Opening hours<br>To: ana@library.test<br>" in page and "<h1>" not in page and "<ol>" not in page
