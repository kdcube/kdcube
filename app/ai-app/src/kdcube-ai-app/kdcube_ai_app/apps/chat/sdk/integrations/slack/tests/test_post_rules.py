# SPDX-License-Identifier: MIT

"""What an app may forbid a post to Slack, and that nothing changes where it forbids nothing."""

from __future__ import annotations

import inspect
import json
from urllib.parse import parse_qs

import httpx
import pytest

from kdcube_ai_app.apps.chat.sdk.integrations.connected_accounts import ConnectedAccountCredential
from kdcube_ai_app.apps.chat.sdk.integrations.slack import tools

CHANNEL = "C0123456789"
STRICT = tools.SlackPostRules(channels_only=True, plain_text=True, link_previews=False, sender_note="Sent by a <helper>")
PLAIN = {"id": CHANNEL, "name": "reading-room", "is_im": False, "is_mpim": False, "is_archived": False, "is_ext_shared": False}
NAME = "#reading-room"


@pytest.fixture
def slack(monkeypatch):
    """A made-up Slack: it keeps what it was sent. ``about`` is what it says a conversation is."""

    class Slack:
        about: dict = {"ok": True, "channel": PLAIN}
        status = 200
        pages: list = [[PLAIN]]
        reply: object = None   # what a post is answered with, instead of a plain yes
        asked: list = []
        place: dict = {"ok": True, "upload_url": "https://files.slack.com/upload/v1/abc", "file_id": "F1"}
        bytes = b""

        def answer(self, request: httpx.Request) -> httpx.Response:
            method = request.url.path.rsplit("/", 1)[-1]
            sent = request.content.decode()
            self.asked.append((method, json.loads(sent) if method in ("chat.postMessage", "files.completeUploadExternal") else parse_qs(sent)))
            if method == "conversations.info":
                return httpx.Response(self.status, json=self.about)
            if method == "conversations.list":
                page = int(parse_qs(sent).get("cursor", ["0"])[0])
                more = str(page + 1) if page + 1 < len(self.pages) else ""
                return httpx.Response(200, json={"ok": True, "channels": self.pages[page], "response_metadata": {"next_cursor": more}})
            if method == "auth.test":
                return httpx.Response(200, json={"ok": True, "team": "Library", "user": "ana"})
            if method == "files.getUploadURLExternal":
                return httpx.Response(200, json=self.place)
            if "upload/v1" in request.url.path:
                self.bytes = request.content
                return httpx.Response(200, text="OK")
            if method == "conversations.open":
                return httpx.Response(200, json={"ok": True, "channel": {"id": "D0123456789"}})
            if isinstance(self.reply, Exception):
                raise self.reply
            return self.reply or httpx.Response(200, json={"ok": True, "channel": CHANNEL, "ts": "1.2", "message": {}})

        @property
        def posted(self) -> list:
            return [body for method, body in self.asked if method == "chat.postMessage"]

        @property
        def methods(self) -> list:
            return [method for method, _ in self.asked]

    made_up, real = Slack(), httpx.AsyncClient
    made_up.asked = []
    monkeypatch.setattr(tools.httpx, "AsyncClient",
                        lambda **kwargs: real(transport=httpx.MockTransport(lambda request: made_up.answer(request)), **kwargs))

    async def credential(self, **_kwargs):
        return ConnectedAccountCredential(ok=True, access_token="made-up", account_id="acct-1", provider_id="slack",
                                          connector_app_id="app", claim="slack:post",
                                          tool_name="slack.post_slack_message", tenant="t", project="p")

    monkeypatch.setattr(tools.SlackTools, "_credential", credential)
    return made_up


@pytest.mark.asyncio
async def test_without_rules_a_post_is_what_it_was(slack):
    text = "Hello <!channel> <https://a.example|here> & more"
    for post in (tools.SlackTools().post_slack_message, tools.SlackTools().post_message):
        assert (await post(channel="any name", text=text, thread_ts="9.9"))["ok"] is True
        assert (await post(channel="U0123456789", text=text))["ok"] is True
    assert slack.posted == [{"text": text, "thread_ts": "9.9", "channel": "any name"},
                            {"text": text, "channel": "D0123456789"}] * 2
    assert not {"conversations.info", "conversations.list"} & set(slack.methods)


def test_a_model_is_not_shown_the_rules():
    assert list(inspect.signature(tools.SlackTools.post_slack_message).parameters) == [
        "self", "channel", "text", "thread_ts", "account_id"]
    assert not hasattr(tools.SlackTools.post_message, "__kernel_function__")
    assert hasattr(tools.SlackTools.post_slack_message, "__kernel_function__")


async def post(channel=NAME, text="Hello", rules=STRICT, **more):
    return await tools.SlackTools().post_message(channel=channel, text=text, rules=rules, **more)


@pytest.mark.asyncio
@pytest.mark.parametrize("known", ["", CHANNEL])
async def test_with_all_rules_only_letters_go_to_the_id_behind_the_name(slack, known):
    got = await post(f" {NAME} ", "<!channel> <@U0123456789> @here *b* <https://a.example|here> &lt;", channel_id=known)
    assert got["ok"] is True
    assert slack.posted == [{
        "text": "&lt;!channel&gt; &lt;@U0123456789&gt; @here *b* &lt;https://a.example|here&gt; &amp;lt;"
                "\n\nSent by a &lt;helper&gt;",
        "parse": "none", "link_names": False, "mrkdwn": False, "unfurl_links": False, "unfurl_media": False, "channel": CHANNEL}]
    assert slack.methods == ["conversations.info" if known else "conversations.list", "chat.postMessage"]


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["U0123456789", "W0123456789", "D0123456789", CHANNEL, "@ana", "ana", "general", "#", "#Ana",
                                     "#D0123456789", f"#{CHANNEL}", "#mpdm-ana--ben-1", "#a b", "#a,#b", "#a\nb", "#a\u202eb",
                                     "#a\u200bb", f"{CHANNEL},U0123456789", CHANNEL.lower()])
async def test_what_is_no_name_of_a_channel_reaches_nobody(slack, channel):
    for got in (await post(channel), await post(channel, channel_id=CHANNEL), await tools.SlackTools().find_channel(name=channel)):
        assert got["error"]["code"] == "channel_invalid"
    assert (await post(channel_id="U0123456789"))["error"]["code"] == "channel_invalid"
    for more in ({"channel": channel}, {"channel": channel, "channel_id": CHANNEL}, {"channel": NAME, "channel_id": "U0123456789"}):
        got = await tools.SlackTools().share_file(**{"filename": "plan.txt", "data": b"x", "rules": STRICT, **more})
        assert got["error"]["code"] == "channel_invalid"
    assert slack.asked == []


@pytest.mark.asyncio
async def test_a_person_is_shown_the_channel_and_its_workspace(slack):
    slack.pages = [[{**PLAIN, "name": "other", "id": "C9999999999"}], [{**PLAIN, "is_private": False}], [PLAIN]]
    got = await tools.SlackTools().find_channel(name=NAME, account_id="acct-1")
    assert got["ret"] == {"id": CHANNEL, "name": "reading-room", "workspace": "Library", "private": False, "account_id": "acct-1"}
    assert slack.methods == ["conversations.list", "conversations.list", "auth.test"], "read on to the page that has it"
    slack.pages = [[PLAIN]]
    assert (await tools.SlackTools().find_channel(name=NAME))["ret"]["private"] is True, "not said counts as private"


@pytest.mark.asyncio
async def test_a_name_nobody_has_is_looked_for_to_the_end(slack):
    slack.pages = [[{**PLAIN, "name": "reading-room-2"}], [None, "odd"], []]
    assert (await post())["error"]["code"] == "channel_not_found"
    assert slack.methods == ["conversations.list"] * 3
    slack.pages = [[PLAIN, {**PLAIN, "id": "C9999999999"}]]
    assert (await post())["error"]["code"] == "channel_not_clear"
    assert slack.posted == []


@pytest.mark.asyncio
@pytest.mark.parametrize("change, code", [
    ({"name": "other"}, "channel_changed"), ({"id": "C9999999999"}, "channel_changed"),
    ({"is_ext_shared": True}, "channel_shared_outside"), ({"is_pending_ext_shared": True}, "channel_shared_outside"),
    ({"is_ext_shared": None}, "channel_invalid"), ({"is_archived": True}, "channel_invalid"),
    ({"is_mpim": True}, "channel_invalid"), ({"is_im": True}, "channel_invalid"), ({"is_im": None}, "channel_invalid"),
    ({"id": "D0123456789"}, "channel_invalid")])
async def test_a_channel_that_isnt_the_one_or_isnt_ours_gets_no_post(slack, change, code):
    slack.about = {"ok": True, "channel": {**PLAIN, **change}}
    assert (await post(channel_id=CHANNEL))["error"]["code"] == code
    if code != "channel_changed":   # found by its name, the same is refused, and before anybody is asked
        slack.pages = [[{**PLAIN, **change}]]
        assert (await post())["error"]["code"] == (await tools.SlackTools().find_channel(name=NAME))["error"]["code"] == code
    assert slack.posted == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "about"), [
    (200, {"ok": False, "error": "channel_not_found"}), (200, {"ok": False, "error": "missing_scope"}), (200, {}),
    (200, ["odd"]), (200, {"ok": True, "channel": None}), (500, {"ok": True, "channel": PLAIN}),
    (429, {"ok": False, "error": "ratelimited"})])
async def test_without_a_clear_answer_nothing_is_posted(slack, status, about):
    slack.status, slack.about = status, about
    got = await post(channel_id=CHANNEL)
    assert got["ok"] is False and not (got.get("ret") or {}).get("outcome_unknown")
    assert slack.posted == []
    if about == {"ok": False, "error": "missing_scope"}:
        assert got["error"]["code"] == "channel_lookup_not_allowed", "not a request for a new sign-in"


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [
    httpx.ReadTimeout("late"), httpx.Response(502, text="gateway"), httpx.Response(200, text="cut off"), httpx.Response(200, json={}),
    httpx.Response(200, json={"ok": False, "error": "fatal_error"})])
async def test_a_post_without_an_answer_is_not_known_and_goes_out_once(slack, reply):
    slack.reply = reply
    got = await post(channel_id=CHANNEL)
    assert got["ok"] is False and got["ret"]["outcome_unknown"] is True and got["ret"]["retryable"] is False
    assert "isn't known" in got["error"]["message"] and len(slack.posted) == 1


@pytest.mark.asyncio
async def test_a_plain_no_to_a_post_is_known(slack):
    slack.reply = httpx.Response(403, text="no")
    assert (await post(channel_id=CHANNEL))["ret"]["outcome_unknown"] is False
    slack.reply = httpx.Response(200, json={"ok": False, "error": "not_in_channel"})
    got = await post(channel_id=CHANNEL)
    assert got["ok"] is False and got["ret"]["outcome_unknown"] is False and got["ret"]["provider_code"] == "not_in_channel"


@pytest.mark.asyncio
async def test_no_answer_before_a_post_says_that_nothing_was_posted(slack, monkeypatch):
    answer = slack.answer

    def silent(request):
        if request.url.path.endswith("conversations.info"):
            raise httpx.ReadTimeout("late")
        return answer(request)

    monkeypatch.setattr(slack, "answer", silent)
    got = await post(channel_id=CHANNEL)
    assert got["error"]["code"] == "channel_not_read" and "Nothing was posted" in got["error"]["message"] and slack.posted == []


@pytest.mark.asyncio
async def test_each_rule_stands_alone(slack):
    rules = tools.SlackPostRules
    await post("ana", "<b>", rules(plain_text=True))
    await post("ana", "<b>", rules(link_previews=False))
    await post("ana", "<b>", rules(sender_note=" Sent by\n <!here> "))
    await post(NAME, "<b>", rules(channels_only=True))
    assert slack.posted == [
        {"text": "&lt;b&gt;", "parse": "none", "link_names": False, "mrkdwn": False, "channel": "ana"},
        {"text": "<b>", "unfurl_links": False, "unfurl_media": False, "channel": "ana"},
        {"text": "<b>\n\nSent by &lt;!here&gt;", "channel": "ana"},
        {"text": "<b>", "channel": CHANNEL}]


@pytest.mark.asyncio
@pytest.mark.parametrize("known", ["", CHANNEL])
async def test_a_file_goes_to_the_channel_behind_the_name_with_its_words_as_letters(slack, known):
    said = await tools.SlackTools().share_file(channel=NAME, filename="plan.txt", data=b"Two coats", comment="<!channel> look",
                                               channel_id=known, rules=STRICT)
    assert said["ok"] and slack.bytes == b"Two coats", said
    [body] = [body for method, body in slack.asked if method == "files.completeUploadExternal"]
    assert body == {"files": [{"id": "F1", "title": "plan.txt"}], "channel_id": CHANNEL,
                    "initial_comment": "&lt;!channel&gt; look\n\nSent by a &lt;helper&gt;"}


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [{"channel": CHANNEL}, {"channel": "@ana"}, {"channel": "#other-room"}, {"data": b""},
                                    {"rules": tools.SlackPostRules()}, {"place": {"ok": False, "error": "missing_scope"}},
                                    {"place": {"ok": True, "upload_url": "https://other.test/upload/v1/abc", "file_id": "F1"}}])
async def test_a_file_that_may_not_go_is_not_shared(slack, change):
    slack.place = change.pop("place", slack.place)
    said = await tools.SlackTools().share_file(**{"channel": NAME, "filename": "plan.txt", "data": b"x", "rules": STRICT, **change})
    assert not said["ok"] and not (said.get("ret") or {}).get("outcome_unknown")
    assert "files.completeUploadExternal" not in slack.methods and slack.bytes == b""


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [httpx.ReadTimeout("late"), httpx.Response(200, text="<html>"), httpx.Response(502)])
async def test_a_file_without_an_answer_is_not_known_and_goes_once(slack, reply):
    slack.reply = reply
    said = await tools.SlackTools().share_file(channel=NAME, filename="plan.txt", data=b"x", rules=STRICT)
    assert not said["ok"] and said["ret"]["outcome_unknown"] is True and said["ret"]["retryable"] is False
    assert "isn't known" in said["error"]["message"] and slack.methods.count("files.completeUploadExternal") == 1
