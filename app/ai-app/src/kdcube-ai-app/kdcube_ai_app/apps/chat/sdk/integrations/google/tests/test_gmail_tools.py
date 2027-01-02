from __future__ import annotations

import asyncio
import base64

import httpx

from kdcube_ai_app.apps.chat.sdk.integrations.google import gmail_tools
from kdcube_ai_app.apps.chat.sdk.integrations.connected_accounts import ConnectedAccountCredential
from kdcube_ai_app.apps.chat.sdk.runtime.harness.workspace import artifact_outdir_for, resolve_artifact_path
from kdcube_ai_app.apps.chat.sdk.runtime.harness.workspace.references import (
    ARTIFACT_NAMESPACE_FILES,
    build_physical_artifact_path,
    physical_path_to_logical_path,
)


def _gmail_b64(value: str) -> str:
    return base64.urlsafe_b64encode(value.encode("utf-8")).decode("ascii").rstrip("=")


def test_extract_message_content_reads_body_and_attachment_metadata():
    message = {
        "id": "m1",
        "threadId": "t1",
        "snippet": "receipt",
        "payload": {
            "headers": [
                {"name": "Subject", "value": "Receipt"},
                {"name": "From", "value": "billing@example.com"},
                {"name": "To", "value": "user@example.com"},
                {"name": "Date", "value": "Mon, 6 Jul 2026 10:00:00 +0000"},
            ],
            "parts": [
                {
                    "mimeType": "multipart/alternative",
                    "parts": [
                        {"mimeType": "text/plain", "body": {"data": _gmail_b64("plain body")}},
                        {"mimeType": "text/html", "body": {"data": _gmail_b64("<p>html body</p>")}},
                    ],
                },
                {
                    "partId": "2",
                    "mimeType": "application/pdf",
                    "filename": "invoice.pdf",
                    "body": {"attachmentId": "att1", "size": 123},
                    "headers": [{"name": "Content-Disposition", "value": "attachment; filename=invoice.pdf"}],
                },
            ],
        },
    }

    out = gmail_tools._extract_message_content(message)

    assert out["body_text"] == "plain body"
    assert out["body_html"] == "<p>html body</p>"
    assert out["headers"]["subject"] == "Receipt"
    assert out["attachments"] == [
        {
            "attachment_id": "att1",
            "part_id": "2",
            "filename": "invoice.pdf",
            "mime_type": "application/pdf",
            "size_bytes": 123,
            "inline": False,
            "content_id": "",
        }
    ]


def test_load_local_attachments_resolves_kdcube_logical_paths(monkeypatch, tmp_path):
    artifact_root = artifact_outdir_for(tmp_path / "runtime")
    physical = build_physical_artifact_path(
        turn_id="turn_test",
        namespace=ARTIFACT_NAMESPACE_FILES,
        relpath="reports/report.txt",
    )
    target = resolve_artifact_path(artifact_root, physical, prefer_existing=False)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("hello", encoding="utf-8")
    logical = physical_path_to_logical_path(physical)

    monkeypatch.setattr(gmail_tools, "_current_artifact_context", lambda: (artifact_root, "turn_test"))

    attachments, errors = gmail_tools._load_local_attachments(logical)

    assert errors == []
    assert attachments == [
        {
            "filename": "report.txt",
            "mime_type": "text/plain",
            "data": b"hello",
            "source_path": logical,
        }
    ]


def test_load_local_attachments_rejects_absolute_paths_outside_artifacts(monkeypatch, tmp_path):
    artifact_root = artifact_outdir_for(tmp_path / "runtime")
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    monkeypatch.setattr(gmail_tools, "_current_artifact_context", lambda: (artifact_root, "turn_test"))

    attachments, errors = gmail_tools._load_local_attachments(str(outside))

    assert attachments == []
    assert errors and errors[0]["code"] == "attachment_not_found"


def test_connected_account_provider_auth_failure_returns_consent_envelope():
    credential = ConnectedAccountCredential(
        ok=True,
        account_id="acct-1",
        provider_id="google",
        connector_app_id="gmail",
        claim="gmail:read",
        tool_name="gmail.read_gmail_message",
        tenant="demo-tenant",
        project="demo-project",
    )

    envelope = credential.consent_required_envelope(
        where="gmail.read_gmail_message",
        message="Gmail rejected the stored authorization.",
    )

    assert envelope["ok"] is False
    assert envelope["error"]["code"] == "needs_connected_account_consent"
    assert envelope["consent"]["provider_id"] == "google"
    assert envelope["consent"]["connector_app_id"] == "gmail"
    assert envelope["consent"]["claims"] == ["gmail:read"]
    assert envelope["action_label"] == "Open Connection Hub"
    assert envelope["error"]["action_url"] == envelope["consent"]["url"]
    assert envelope["ret"]["action_url"] == envelope["consent"]["url"]
    assert envelope["consent"]["url"].endswith(
        "/connection-hub%401-0/widgets/connections_settings"
        "?tab=delegated_to_kdcube&provider_id=google&connector_app_id=gmail"
        "&claims=gmail%3Aread&tool_name=gmail.read_gmail_message&account_id=acct-1"
    )
    assert envelope["consent"]["account_id"] == "acct-1"


def test_disabled_gmail_api_preserves_provider_reason(caplog):
    response = httpx.Response(
        403,
        json={
            "error": {
                "message": "Gmail API is disabled for this project.",
                "status": "PERMISSION_DENIED",
                "details": [{"reason": "SERVICE_DISABLED"}],
            }
        },
        request=httpx.Request("GET", "https://gmail.googleapis.com/gmail/v1/users/me/messages"),
    )

    failure = gmail_tools._gmail_failure(
        response,
        operation="search",
        fallback="Gmail search failed.",
        where="gmail.search_gmail",
    )
    result = failure.error_result(where="gmail.search_gmail")

    assert failure.credential_failure is False
    assert result["error"]["code"] == "gmail_provider_configuration_error"
    assert result["ret"]["provider_status"] == 403
    assert result["ret"]["provider_reason"] == "SERVICE_DISABLED"
    assert "provider_reason=SERVICE_DISABLED" in caplog.text


def test_load_inline_attachments_accepts_base64_and_bounds_size():
    """The automation lane for drafts: no KDCube workspace exists there, so
    attachment bytes ride the call itself and must be validated in place."""
    payload = [
        {
            "filename": "letter.zip",
            "content_base64": base64.b64encode(b"zip bytes").decode("ascii"),
            "mime_type": "application/zip",
        },
        {"filename": "broken.pdf", "content_base64": "not-base64!!"},
        {"filename": "empty.pdf"},
        "not-an-object",
    ]
    attachments, errors = gmail_tools._load_inline_attachments(payload)
    assert [item["filename"] for item in attachments] == ["letter.zip"]
    assert attachments[0]["data"] == b"zip bytes"
    assert attachments[0]["mime_type"] == "application/zip"
    assert attachments[0]["source_path"] == "inline:0"
    assert sorted(err["code"] for err in errors) == [
        "attachment_content_required",
        "attachment_invalid",
        "attachment_invalid_base64",
    ]

    oversized = [{
        "filename": "big.bin",
        "content_base64": base64.b64encode(
            b"x" * (gmail_tools.MAX_ATTACHMENT_BYTES + 1)
        ).decode("ascii"),
    }]
    attachments, errors = gmail_tools._load_inline_attachments(oversized)
    assert attachments == []
    assert errors[0]["code"] == "attachment_too_large"

    # JSON-string form (how an MCP string parameter arrives) parses the same.
    import json as _json

    attachments, errors = gmail_tools._load_inline_attachments(
        _json.dumps([{"filename": "a.txt", "content_base64": base64.b64encode(b"hi").decode("ascii")}])
    )
    assert not errors and attachments[0]["data"] == b"hi"


def test_create_gmail_draft_is_registered_with_compose_claim():
    """Drafts must exist as their own tool (send authority is exactly what the
    human-in-the-loop flow may not hold), gated by gmail:compose alone."""
    assert gmail_tools.GMAIL_COMPOSE_CLAIM == "gmail:compose"
    tool = getattr(gmail_tools.tools, "create_gmail_draft", None)
    assert tool is not None
    assert callable(tool)
    description = getattr(tool, "__kernel_function_description__", "")
    assert "without sending" in description or "DRAFT" in description


def _receipt_message(size: int = 5) -> dict:
    return {
        "id": "m1",
        "threadId": "t1",
        "payload": {
            "headers": [{"name": "Subject", "value": "Receipt"}],
            "parts": [
                {"mimeType": "text/plain", "body": {"data": _gmail_b64("plain body")}},
                {
                    "partId": "2",
                    "mimeType": "application/pdf",
                    "filename": "Receipt-2226-8271.pdf",
                    "body": {"attachmentId": "att-rotating-1", "size": size},
                    "headers": [{"name": "Content-Disposition", "value": "attachment; filename=Receipt-2226-8271.pdf"}],
                },
            ],
        },
    }


def _inline_read_harness(monkeypatch, *, message: dict, attachment_bytes: bytes):
    """Route the tool's httpx calls to a fake Gmail API and its credential
    lookup to a fixed connected account; return the tool and the call log."""
    calls: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path.endswith("/attachments/att-rotating-1"):
            data = base64.urlsafe_b64encode(attachment_bytes).decode("ascii")
            return httpx.Response(200, json={"data": data, "size": len(attachment_bytes)})
        if request.url.path.endswith("/messages/m1"):
            return httpx.Response(200, json=message)
        return httpx.Response(404, json={"error": {"message": "not found"}})

    real_client = httpx.AsyncClient

    def fake_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handle)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(gmail_tools.httpx, "AsyncClient", fake_client)
    tools = gmail_tools.GmailTools.__new__(gmail_tools.GmailTools)

    async def credential(*, claim, tool_name, account_id=""):
        assert claim == "gmail:read"
        return ConnectedAccountCredential(
            ok=True, account_id="acct-1", provider_id="google", connector_app_id="gmail",
            claim=claim, tool_name=tool_name, tenant="demo-tenant", project="demo-project",
            access_token="tok",
        )

    tools._credential = credential  # type: ignore[method-assign]
    return tools, calls


def test_read_gmail_attachment_returns_inline_base64_by_stable_part_id(monkeypatch):
    import asyncio

    payload = b"%PDF-1.4 receipt bytes"
    tools, calls = _inline_read_harness(monkeypatch, message=_receipt_message(len(payload)), attachment_bytes=payload)

    out = asyncio.run(tools.read_gmail_attachment(message_id="m1", part_id="2", account_id="acct-1"))

    assert out["ok"] is True, out
    ret = out["ret"]
    assert ret["filename"] == "Receipt-2226-8271.pdf"
    assert ret["mime_type"] == "application/pdf"
    assert ret["part_id"] == "2"
    assert ret["size_bytes"] == len(payload)
    assert base64.b64decode(ret["content_base64"]) == payload
    assert ret["account_id"] == "acct-1"
    assert calls[-1].endswith("/attachments/att-rotating-1"), "the rotating attachment id is resolved from the fresh message read"


def test_read_gmail_attachment_fails_closed_on_size_and_unknown_part(monkeypatch):
    import asyncio

    tools, _ = _inline_read_harness(monkeypatch, message=_receipt_message(gmail_tools.INLINE_ATTACHMENT_MAX_BYTES + 1), attachment_bytes=b"x")
    too_large = asyncio.run(tools.read_gmail_attachment(message_id="m1", part_id="2"))
    assert too_large["ok"] is False and too_large["error"]["code"] == "gmail_attachment_too_large"
    assert "content_base64" not in (too_large.get("ret") or {})

    tools, _ = _inline_read_harness(monkeypatch, message=_receipt_message(), attachment_bytes=b"x")
    missing = asyncio.run(tools.read_gmail_attachment(message_id="m1", part_id="9"))
    assert missing["ok"] is False and missing["error"]["code"] == "gmail_attachment_not_found"

    no_selector = asyncio.run(tools.read_gmail_attachment(message_id="m1"))
    assert no_selector["error"]["code"] == "attachment_selector_required"


def test_send_gmail_draft_posts_drafts_send_with_the_send_claim(monkeypatch):
    import asyncio

    calls: list = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path, request.content))
        if request.url.path.endswith("/drafts/send"):
            return httpx.Response(200, json={"id": "msg-9", "threadId": "t-9", "labelIds": ["SENT"]})
        return httpx.Response(404, json={"error": {"message": "not found"}})

    real_client = httpx.AsyncClient

    def fake_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handle)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(gmail_tools.httpx, "AsyncClient", fake_client)
    tools = gmail_tools.GmailTools.__new__(gmail_tools.GmailTools)
    seen: dict = {}

    async def credential(*, claim, tool_name, account_id=""):
        seen["claim"] = claim
        return ConnectedAccountCredential(ok=True, account_id="acct-1", provider_id="google", connector_app_id="gmail",
                                          claim=claim, tool_name=tool_name, tenant="t", project="p", access_token="tok")

    tools._credential = credential  # type: ignore[method-assign]
    out = asyncio.run(tools.send_gmail_draft(draft_id="r123", account_id="acct-1"))
    assert out["ok"] is True and out["ret"]["id"] == "msg-9" and out["ret"]["draft_removed"] is True
    assert seen["claim"] == "gmail:send"
    method, path, body = calls[0]
    assert method == "POST" and path.endswith("/drafts/send") and b'"id": "r123"' in body or b'"id":"r123"' in body
    assert asyncio.run(tools.send_gmail_draft(draft_id=""))["error"]["code"] == "draft_id_required"


def test_the_head_of_a_message_never_fetches_its_text(monkeypatch):
    import asyncio

    asked, real_client = [], httpx.AsyncClient

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request.url)
        if request.url.path.endswith("/gone"):
            return httpx.Response(404, json={"error": {"code": 404, "message": "Not found"}})
        if request.url.path.endswith("/twice"):
            return httpx.Response(200, json={"id": "twice", "payload": {"headers": [
                {"name": "From", "value": "Boss <boss@firm.example>"}, {"name": "From", "value": "Evil <evil@else.example>"}]}})
        return httpx.Response(200, json={"id": "m1", "snippet": "a secret", "payload": {"headers": [
            {"name": "From", "value": "Rosa <rosa@books.example>"}, {"name": "Subject", "value": "Damp books"}]}})
    monkeypatch.setattr(gmail_tools.httpx, "AsyncClient", lambda **more: real_client(transport=httpx.MockTransport(answer), **more))
    tools = gmail_tools.GmailTools()

    async def credential(**_):
        return ConnectedAccountCredential(ok=True, provider_id="google", access_token="t", account_id="acct-1")
    tools._credential = credential  # type: ignore[method-assign]
    found = asyncio.run(tools.read_gmail_head(message_id="m1", account_id="acct-1"))
    assert found["ret"] == {"from_address": "rosa@books.example", "from_name": "Rosa", "subject": "Damp books", "date": "", "account_id": "acct-1"}
    assert asked[0].params["format"] == "metadata" and set(asked[0].params.get_list("metadataHeaders")) == {"From", "Subject", "Date"}
    assert asyncio.run(tools.read_gmail_head(message_id="gone"))["ok"] is False
    assert asyncio.run(tools.read_gmail_head(message_id="../labels"))["ok"] is False and len(asked) == 2, "no other address is asked"
    assert asyncio.run(tools.read_gmail_head(message_id="twice"))["ret"]["from_address"] == ""


def test_gmail_passes_attachment_filter_to_google_before_result_limit(monkeypatch):
    seen = []

    def reply(request):
        seen.append(request)
        if request.url.path.endswith("/messages"):
            assert request.url.params["q"] == "has:attachment subject:receipt"
            assert request.url.params["maxResults"] == "1"
            return httpx.Response(200, json={"messages": [{"id": "m1"}]})
        assert request.url.path.endswith("/messages/m1")
        return httpx.Response(200, json={"payload": {"headers": [{"name": "Subject", "value": "Receipt"}]}})

    factory = httpx.AsyncClient
    monkeypatch.setattr(gmail_tools.httpx, "AsyncClient", lambda **kw: factory(transport=httpx.MockTransport(reply), **kw))
    tools = gmail_tools.GmailTools()

    async def credential(**_):
        return ConnectedAccountCredential(
            ok=True, provider_id="google", connector_app_id="gmail", access_token="synthetic", account_id="acct-fixture",
            claim="gmail:read", tool_name="gmail.search_gmail", tenant="test", project="test",
        )

    monkeypatch.setattr(tools, "_credential", credential)
    answer = asyncio.run(tools.search_gmail(query="has:attachment subject:receipt", max_results=1))
    assert answer["ok"] and answer["ret"]["messages"][0]["subject"] == "Receipt"
    assert len(seen) == 2
