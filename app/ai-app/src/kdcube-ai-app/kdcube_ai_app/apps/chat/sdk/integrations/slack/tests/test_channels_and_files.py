# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Reading at Slack stays in channels, and a file's address gets the token only when it is Slack's own."""

from __future__ import annotations

import base64
import json
from urllib.parse import parse_qs

import httpx
import pytest

from kdcube_ai_app.apps.chat.sdk.integrations.connected_accounts import ConnectedAccountCredential
from kdcube_ai_app.apps.chat.sdk.integrations.slack import tools

FILE = "https://files.slack.com/files-pri/T1-F1/download/plan.pdf"
CHANNELS = {
    "C1": {"id": "C1", "name": "shelves", "is_im": False, "is_mpim": False, "is_private": False},
    "G1": {"id": "G1", "name": "roof", "is_im": False, "is_mpim": False, "is_private": True},
    "G2": {"id": "G2", "name": "mpdm-ana--ben-1", "is_im": False, "is_mpim": True, "is_private": True},
    "D1": {"id": "D1", "user": "U1", "is_im": True},
}


class _Slack:
    def __init__(self):
        self.file = {"id": "F1", "name": "plan.pdf", "mimetype": "application/pdf", "size": 4, "channels": ["C1"],
                     "url_private_download": FILE}
        self.gives = httpx.Response(200, content=b"%PDF", headers={"content-type": "application/pdf"})
        self.asked: list[str] = []

    def __call__(self, request):
        assert request.headers["Authorization"] == "Bearer the-token"
        self.asked.append(request.url.path.rsplit("/", 1)[-1] if request.url.host == "slack.com" else str(request.url))
        said = {key: value[0] for key, value in parse_qs(request.url.query.decode()).items()}
        if request.url.host != "slack.com":
            return self.gives
        if request.url.path.endswith("conversations.list"):
            self.types = said["types"]
            return httpx.Response(200, json={"ok": True, "channels": list(CHANNELS.values()), "response_metadata": {"next_cursor": "more"}})
        if request.url.path.endswith("conversations.info"):
            about = CHANNELS.get(said["channel"])
            return httpx.Response(200, json={"ok": True, "channel": about} if about else {"ok": False, "error": "channel_not_found"})
        if request.url.path.endswith("conversations.history"):
            return httpx.Response(200, json={"ok": True, "messages": [{"type": "message", "user": "U1", "text": "Two coats.", "ts": "1.2",
                                                                      "files": [{**self.file, "groups": ["G2"], "ims": ["D1"]}]}]})
        if request.url.path.endswith("search.messages"):
            self.count = said["count"]
            matches = [{"channel": one, "text": "Two coats.", "ts": "1.2"} for one in self.found]
            return httpx.Response(200, json={"ok": True, "messages": {"matches": matches}, "response_metadata": {"next_cursor": "more"}})
        if said["file"] != "F1":
            return httpx.Response(200, json={"ok": False, "error": "file_not_found"})
        return httpx.Response(200, json={"ok": True, "file": self.file})


@pytest.fixture
def slack(monkeypatch):
    server, real = _Slack(), httpx.AsyncClient
    monkeypatch.setattr(tools.httpx, "AsyncClient", lambda **asked: real(transport=httpx.MockTransport(server), **asked))
    claims = []

    async def credential(self, *, claim, account_id, tool_name):
        claims.append(claim)
        return ConnectedAccountCredential(ok=True, provider_id="slack", access_token="the-token", account_id=account_id or "acc")

    monkeypatch.setattr(tools.SlackTools, "_credential", credential)
    server.claims, server.tools = claims, tools.SlackTools()
    return server


@pytest.mark.asyncio
async def test_the_list_holds_channels_and_no_conversation_between_people(slack):
    ret = (await slack.tools.list_channels(private=True))["ret"]
    assert [(one["id"], one["is_private"]) for one in ret["channels"]] == [("C1", False), ("G1", True)]
    assert (ret["count"], ret["next_cursor"], slack.types) == (2, "more", "public_channel,private_channel")
    ret = (await slack.tools.list_channels())["ret"]
    assert ([one["id"] for one in ret["channels"]], ret["count"], slack.types) == (["C1"], 1, "public_channel")


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["C1", "G1"])
async def test_a_channel_is_read(slack, channel):
    answer = await slack.tools.read_channel(channel=channel, private=channel == "G1")
    assert answer["ok"], answer
    ret = answer["ret"]
    assert (ret["name"], ret["messages"][0]["text"]) == (CHANNELS[channel]["name"], "Two coats.")
    assert ret["messages"][0]["files"] == [{"id": "F1", "name": "plan.pdf", "mimetype": "application/pdf", "size": 4}]
    assert slack.claims == ["slack:channels", "slack:history"]


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["G2", "D1", "C9", "", "#shelves", "C1&channel=D1"])
async def test_nothing_else_is_read(slack, channel):
    assert not (await slack.tools.read_channel(channel=channel, private=True))["ok"]
    assert "conversations.history" not in slack.asked


@pytest.mark.asyncio
@pytest.mark.parametrize("where", [{"channels": ["C1"]}, {"channels": [], "groups": ["G2", "G1"]}])
async def test_a_file_of_a_channel_comes_with_its_bytes_only_when_asked_for(slack, where):
    slack.file.update(where)
    told = (await slack.tools.read_file(file_id="F1", max_bytes=10, with_bytes=False, private=True))["ret"]
    assert told == {"file_id": "F1", "filename": "plan.pdf", "size_bytes": 4, "mime_type": "application/pdf", "account_id": "acc"}
    assert FILE not in slack.asked
    ret = (await slack.tools.read_file(file_id="F1", max_bytes=10, private=True))["ret"]
    assert base64.b64decode(ret["content_base64"]) == b"%PDF"


@pytest.mark.asyncio
@pytest.mark.parametrize("where", [{"channels": []}, {"channels": [], "ims": ["D1"]}, {"channels": [], "groups": ["G2"]},
                                   {"channels": [], "groups": ["G9"]}])
async def test_a_file_that_stands_only_between_people_is_refused(slack, where):
    slack.file.update(where)
    for with_bytes in (True, False):
        answer = await slack.tools.read_file(file_id="F1", max_bytes=10, with_bytes=with_bytes, private=True)
        assert answer["error"]["code"] == "file_not_in_a_channel" and "plan.pdf" not in str(answer)
    assert FILE not in slack.asked


@pytest.mark.asyncio
@pytest.mark.parametrize("address", ["http://files.slack.com/x", "https://files.slack.com.other.test/x", "https://slack.com@other.test/x",
                                     "https://files.slack.com:8443/x", "https://other.test/x", ""])
async def test_the_token_goes_to_slack_alone(slack, address):
    slack.file["url_private_download"] = address
    assert (await slack.tools.read_file(file_id="F1", max_bytes=10))["error"]["code"] == "slack_file_not_downloadable"
    assert set(slack.asked) == {"files.info", "conversations.info"}


@pytest.mark.asyncio
@pytest.mark.parametrize("gives, code", [
    (httpx.Response(200, content=b"<html>", headers={"content-type": "text/html; charset=utf-8"}), "slack_file_not_downloadable"),
    (httpx.Response(302, headers={"location": "https://other.test/"}), "slack_file_not_downloadable"),
    (httpx.Response(200, content=b"x" * 11, headers={"content-type": "application/pdf"}), "slack_file_too_large"),
])
async def test_only_the_file_itself_and_only_up_to_the_limit(slack, gives, code):
    slack.gives = gives
    assert (await slack.tools.read_file(file_id="F1", max_bytes=10))["error"]["code"] == code


@pytest.mark.asyncio
async def test_a_file_said_to_be_too_large_is_not_fetched(slack):
    slack.file["size"] = 11
    assert (await slack.tools.read_file(file_id="F1", max_bytes=10))["error"]["code"] == "slack_file_too_large"
    assert FILE not in slack.asked


@pytest.mark.asyncio
async def test_the_search_leaves_out_what_people_write_to_each_other(slack):
    slack.found = [CHANNELS["C1"], CHANNELS["G1"], CHANNELS["G2"], CHANNELS["D1"], {"id": "C7", "name": "unsaid"}, "C1", None]
    ret = (await slack.tools.search_channels(query="coats", private=True))["ret"]
    assert ([one["channel_id"] for one in ret["messages"]], ret["count"], slack.count) == (["C1", "G1"], 2, "100")
    whole = (await slack.tools.search_slack(query="coats"))["ret"]
    assert (whole["count"], whole["next_cursor"], slack.count) == (7, "more", "10")
    ret = (await slack.tools.search_channels(query="coats"))["ret"]
    assert [one["channel_id"] for one in ret["messages"]] == ["C1"]
    slack.found = [CHANNELS["D1"], CHANNELS["C1"], CHANNELS["C1"]]
    assert (await slack.tools.search_channels(query="coats", count=1))["ret"]["count"] == 1


@pytest.mark.asyncio
async def test_the_search_does_not_tell_that_something_was_left_out(slack):
    answers = []
    for slack.found in ([], [CHANNELS["D1"], CHANNELS["G1"], CHANNELS["G2"]]):
        answers.append(await slack.tools.search_channels(query="from:@ana salary"))
    assert answers[0] == answers[1] and answers[0]["ret"]["next_cursor"] == ""


@pytest.mark.asyncio
async def test_a_private_channel_is_read_only_where_that_is_said(slack):
    assert (await slack.tools.read_channel(channel="G1"))["error"]["code"] == "channel_not_read"
    for where in ({"channels": [], "groups": ["G1"]}, {"channels": ["G1"], "groups": []}):
        slack.file.update(where)
        assert (await slack.tools.read_file(file_id="F1", max_bytes=10))["error"]["code"] == "file_not_in_a_channel"
    assert "conversations.history" not in slack.asked and FILE not in slack.asked


@pytest.mark.asyncio
async def test_no_answer_tells_whether_an_id_exists_where_it_is_not_read(slack):
    answers = [await slack.tools.read_channel(channel=one) for one in ("C9", "G1", "G2")]
    assert answers[0] == answers[1] == answers[2] and not answers[0]["ok"]
    slack.file.update({"channels": [], "ims": ["D1"]})
    assert await slack.tools.read_file(file_id="F1", max_bytes=10) == await slack.tools.read_file(file_id="F9", max_bytes=10)


def _by_meaning(monkeypatch, slack, found, info=None):
    """The same Slack with its AI search: a result names its conversation and doesn't say what it is."""
    real, asked = _Slack.__call__, []

    def answer(self, request):
        name = request.url.path.rsplit("/", 1)[-1]
        if name == "assistant.search.context":
            asked.append(json.loads(request.content))
            return found if isinstance(found, httpx.Response) else httpx.Response(200, json={
                "ok": True, "response_metadata": {"next_cursor": "more"}, "results": {"files": [{"title": "Roof prices"}], "messages": [
                    {"channel_id": one, "author_user_id": "U1", "content": f"Two coats in {one}.", "message_ts": "1.2", "permalink": "p",
                     "context_messages": {"before": [{"text": "between us"}]}} for one in found]}})
        if name == "conversations.info" and info is not None:
            return info
        return real(self, request)

    monkeypatch.setattr(_Slack, "__call__", answer)
    return asked


@pytest.mark.asyncio
async def test_the_search_by_meaning_gives_public_channels_alone_and_asks_about_each_once(slack, monkeypatch):
    asked = _by_meaning(monkeypatch, slack, ["C1", "G1", "G2", "D1", "C9", "C1"])
    said = await slack.tools.ai_search_channels(query=" paint ")
    row = {"channel_id": "C1", "channel_name": "shelves", "user": "U1", "text": "Two coats in C1.", "permalink": "p", "timestamp": "1.2"}
    assert said["ret"] == {"messages": [row, row], "count": 2, "account_id": "acc"}, "no cursor, no file, no neighbour, no count of the rest"
    assert asked == [{"query": "paint", "content_types": ["messages"], "channel_types": ["public_channel"], "limit": 20,
                      "include_context_messages": False}]
    assert slack.asked == ["conversations.info"] * 4, "once for each conversation, never for one between two people"
    assert slack.claims == ["slack:assistant:search:public"]


@pytest.mark.asyncio
@pytest.mark.parametrize("found, info, code", [
    (httpx.Response(200, json={"ok": False, "error": "feature_not_enabled"}), None, "slack_ai_search_not_there"),
    (["C1"], httpx.Response(429, json={"ok": False, "error": "ratelimited"}), None),
    (["C1"], httpx.Response(200, json={"ok": True, "channel": {"id": "C1", "name": "unsaid"}}), "")])
async def test_the_search_by_meaning_says_when_it_could_not_look_and_drops_what_nobody_knows(slack, monkeypatch, found, info, code):
    _by_meaning(monkeypatch, slack, found, info)
    said = await slack.tools.ai_search_channels(query="paint")
    if code == "":
        assert said["ok"] and said["ret"]["messages"] == []
    else:
        assert not said["ok"] and "messages" not in (said.get("ret") or {}) and (code is None or said["error"]["code"] == code)
