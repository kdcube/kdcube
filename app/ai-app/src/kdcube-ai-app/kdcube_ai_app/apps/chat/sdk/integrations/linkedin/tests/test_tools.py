# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""LinkedInTools: claim gating, author resolution, and request shapes."""

from __future__ import annotations

import io
import struct
import zlib
from typing import Any

import pytest
from PIL import Image

from kdcube_ai_app.apps.chat.sdk.integrations.connected_accounts import (
    ConnectedAccountCredential,
)
from kdcube_ai_app.apps.chat.sdk.integrations.linkedin import rest_api
from kdcube_ai_app.apps.chat.sdk.integrations.linkedin import tools as linkedin_tools
from connection_hub.delegated_to_kdcube.models import (
    ConnectedAccount,
)

ACCOUNT = ConnectedAccount(
    account_id="acc_1",
    provider_id="linkedin",
    external_subject="dE5aOhH-ap",
    display_name="Jane Smith",
    claims=("linkedin:post",),
    credential_id="cred_1",
)


def _encoded(fmt: str, size=(4, 3), **save) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, (200, 30, 30)).save(buffer, format=fmt, **save)
    return buffer.getvalue()


PNG = _encoded("PNG")


def _png_header(width: int, height: int, *, idat_bytes: int = 0) -> bytes:
    """A PNG whose header declares these dimensions. Opening it reads only the
    header, so huge dimensions or a huge data chunk cost nothing to build."""

    def chunk(kind: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(kind + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", b"\x00" * idat_bytes)
        + chunk(b"IEND", b"")
    )


def _gif(frames: int) -> bytes:
    # Consecutive frames differ, or Pillow merges them into one.
    images = [Image.new("L", (2, 2), (index * 37) % 256) for index in range(frames)]
    buffer = io.BytesIO()
    images[0].save(buffer, format="GIF", save_all=True, append_images=images[1:], optimize=False)
    data = buffer.getvalue()
    assert Image.open(io.BytesIO(data)).n_frames == frames
    return data


class _Response:
    def __init__(self, status: int = 201, body: Any = None, headers: dict | None = None) -> None:
        self.status_code = status
        self._body = {} if body is None else body
        self.headers = headers or {}

    def json(self):
        return self._body


class _Client:
    """httpx.AsyncClient stand-in recording every call."""

    def __init__(self, sent: list) -> None:
        self._sent = sent

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, **kwargs):
        self._sent.append(("POST", url, kwargs))
        if "/rest/images" in url:
            return _Response(200, {"value": {"uploadUrl": "https://up", "image": "urn:li:image:IMG"}})
        if "/socialActions/" in url:
            return _Response(201, {"commentUrn": "urn:li:comment:(urn:li:share:7,99)"}, {"x-restli-id": "99"})
        return _Response(201, {}, {"x-restli-id": "urn:li:share:7123456789"})

    async def put(self, url, **kwargs):
        self._sent.append(("PUT", url, kwargs))
        return _Response(201, {})

    async def get(self, url, **kwargs):
        self._sent.append(("GET", url, kwargs))
        return _Response(200, {"sub": "dE5aOhH-ap", "name": "Jane Smith", "email": "jane@example.com"})


@pytest.fixture()
def sent():
    return []


@pytest.fixture()
def granted(monkeypatch, sent):
    """A connected account holding every claim."""
    credential = ConnectedAccountCredential(
        ok=True,
        access_token="TOKEN",
        raw_credential={"access_token": "TOKEN"},
        account_id="acc_1",
        provider_id="linkedin",
        tenant="t",
        project="p",
    )

    async def _resolve(*_args, **_kwargs):
        return credential

    async def _accounts(**_kwargs):
        return [ACCOUNT]

    from kdcube_ai_app.apps.chat.sdk.runtime import comm_ctx
    monkeypatch.setattr(comm_ctx, "get_current_user_identity", lambda: {"user_id": "u1", "tenant_id": "t", "project_id": "p"})

    monkeypatch.setattr(linkedin_tools, "resolve_connected_account_claim", _resolve)
    monkeypatch.setattr(linkedin_tools, "connected_linkedin_accounts", _accounts)
    monkeypatch.setattr(linkedin_tools.httpx, "AsyncClient", lambda **kw: _Client(sent))
    return credential


@pytest.fixture()
def denied(monkeypatch):
    """No usable account: the resolver answers with the consent envelope."""
    credential = ConnectedAccountCredential(
        ok=False,
        provider_id="linkedin",
        claim="linkedin:post",
        tool_name="linkedin.post_linkedin_update",
        error_payload={
            "error": {"code": "needs_connected_account_consent", "message": "Connect LinkedIn."},
            "consent": {"provider_id": "linkedin"},
        },
    )

    async def _resolve(*_args, **_kwargs):
        return credential

    monkeypatch.setattr(linkedin_tools, "resolve_connected_account_claim", _resolve)
    return credential


def _bodies(sent, needle: str) -> list[dict]:
    return [kwargs.get("json") for method, url, kwargs in sent if needle in url]


@pytest.mark.asyncio
async def test_text_post_sends_the_versioned_posts_request(granted, sent):
    result = await linkedin_tools.LinkedInTools().post_linkedin_update(text="hello")
    assert result["ok"] is True
    assert result["ret"]["post_urn"] == "urn:li:share:7123456789"
    assert result["ret"]["permalink"].endswith("urn:li:share:7123456789")

    method, url, kwargs = next(item for item in sent if "/rest/posts" in item[1])
    assert method == "POST"
    assert kwargs["headers"]["LinkedIn-Version"] == rest_api.DEFAULT_LINKEDIN_API_VERSION
    assert kwargs["headers"]["X-Restli-Protocol-Version"] == "2.0.0"
    assert kwargs["json"]["author"] == "urn:li:person:dE5aOhH-ap"
    assert "content" not in kwargs["json"]


@pytest.mark.asyncio
async def test_markdown_is_stripped_before_publishing(granted, sent):
    await linkedin_tools.LinkedInTools().post_linkedin_update(text="## Title\n\n**bold**")
    body = _bodies(sent, "/rest/posts")[0]
    assert "#" not in body["commentary"] and "*" not in body["commentary"]
    assert body["commentary"] == "Title\n\nbold"


@pytest.mark.asyncio
async def test_author_comes_from_the_account_not_the_credential(granted, sent):
    await linkedin_tools.LinkedInTools().post_linkedin_update(text="hi")
    assert _bodies(sent, "/rest/posts")[0]["author"] == "urn:li:person:dE5aOhH-ap"


@pytest.mark.asyncio
async def test_an_account_without_a_subject_never_takes_the_author_from_the_id_token(
    granted, sent, monkeypatch
):
    # Regression: the author fell back to the `sub` of an unverified,
    # base64-decoded ID token carried on the credential.
    import base64
    import json

    payload = base64.urlsafe_b64encode(json.dumps({"sub": "attacker"}).encode()).decode().rstrip("=")
    granted.raw_credential["id_token"] = f"header.{payload}.signature"

    async def _accounts(**_kwargs):
        return [
            ConnectedAccount(
                account_id="acc_1",
                provider_id="linkedin",
                external_subject="",
                claims=("linkedin:post",),
                credential_id="cred_1",
            )
        ]

    monkeypatch.setattr(linkedin_tools, "connected_linkedin_accounts", _accounts)
    with pytest.raises(rest_api.LinkedInPayloadError):
        await linkedin_tools.LinkedInTools()._author_urn(granted)
    assert not _bodies(sent, "/rest/posts")


@pytest.mark.asyncio
async def test_image_post_uploads_then_references_the_image_urn(granted, sent, monkeypatch):
    monkeypatch.setattr(
        linkedin_tools,
        "load_image_artifact",
        lambda path: ({"filename": "c.png", "mime_type": "image/png", "data": PNG}, None),
    )
    result = await linkedin_tools.LinkedInTools().post_linkedin_image_update(
        text="chart", image_path="conv:fi:x", alt_text="quarterly"
    )
    assert result["ok"] is True and result["ret"]["image_count"] == 1

    urls = [url for _method, url, _kwargs in sent]
    assert any("/rest/images" in url for url in urls)
    assert any(url == "https://up" for url in urls)
    body = _bodies(sent, "/rest/posts")[0]
    assert body["content"] == {"media": {"id": "urn:li:image:IMG", "altText": "quarterly"}}


@pytest.mark.asyncio
async def test_comment_targets_the_encoded_post_urn(granted, sent):
    result = await linkedin_tools.LinkedInTools().comment_on_linkedin_post(
        post_urn="urn:li:share:7123456789", text="nice"
    )
    assert result["ok"] is True
    assert result["ret"]["comment_id"] == "99"

    _method, url, kwargs = next(item for item in sent if "/socialActions/" in item[1])
    # Comments live on the unversioned endpoint; /rest/socialActions is
    # partner-gated and refuses w_member_social.
    assert url == (
        "https://api.linkedin.com/v2/socialActions/"
        "urn%3Ali%3Ashare%3A7123456789/comments"
    )
    assert "LinkedIn-Version" not in kwargs["headers"]
    assert kwargs["json"]["actor"] == "urn:li:person:dE5aOhH-ap"
    assert kwargs["json"]["object"] == "urn:li:share:7123456789"


@pytest.mark.asyncio
async def test_publish_without_a_claim_returns_the_consent_envelope(denied, sent):
    result = await linkedin_tools.LinkedInTools().post_linkedin_update(text="hello")
    assert result["ok"] is False
    assert result["error"]["code"] == "needs_connected_account_consent"
    assert sent == []


@pytest.mark.asyncio
async def test_comment_without_a_claim_returns_the_consent_envelope(denied, sent):
    result = await linkedin_tools.LinkedInTools().comment_on_linkedin_post(
        post_urn="urn:li:share:7", text="nice"
    )
    assert result["ok"] is False
    assert result["error"]["code"] == "needs_connected_account_consent"
    assert sent == []


@pytest.mark.asyncio
async def test_empty_text_is_refused_before_any_provider_call(granted, sent):
    result = await linkedin_tools.LinkedInTools().post_linkedin_update(text="   ")
    assert result["ok"] is False
    assert result["error"]["code"] == "text_required"
    assert sent == []


@pytest.mark.asyncio
async def test_unsupported_image_type_is_refused(granted, sent):
    result = await linkedin_tools.LinkedInTools().publish(
        text="hi",
        files=[{"filename": "doc.pdf", "mime_type": "application/pdf", "data": b"%PDF"}],
    )
    assert result["ok"] is False
    assert result["error"]["code"] == "unsupported_image_type"
    assert sent == []


# --- Image limits: pixels, frames and the real format, never encoded bytes ---


def _image(data: bytes, filename: str = "img.png", mime: str = "image/png") -> dict:
    return {"filename": filename, "mime_type": mime, "data": data}


def test_a_heavy_file_below_the_pixel_ceiling_is_accepted():
    # Regression: 36,152,320 was compared with len(data) as a byte limit.
    data = _png_header(1200, 1500, idat_bytes=rest_api.MAX_IMAGE_PIXELS + 1)
    assert len(data) > rest_api.MAX_IMAGE_PIXELS
    assert linkedin_tools.validate_image(_image(data)) is None


def test_a_small_file_at_the_pixel_ceiling_is_refused():
    data = _png_header(rest_api.MAX_IMAGE_PIXELS, 1)
    assert len(data) < 100
    error = linkedin_tools.validate_image(_image(data))
    assert error["code"] == "image_too_many_pixels"
    assert (error["width"], error["height"]) == (rest_api.MAX_IMAGE_PIXELS, 1)
    assert error["pixels"] == error["max_pixels"] == rest_api.MAX_IMAGE_PIXELS


def test_one_pixel_below_the_ceiling_is_accepted():
    data = _png_header(rest_api.MAX_IMAGE_PIXELS - 1, 1)
    assert linkedin_tools.validate_image(_image(data)) is None


def test_dimensions_far_beyond_the_ceiling_are_refused_without_decoding():
    error = linkedin_tools.validate_image(_image(_png_header(20000, 20000)))
    assert error["code"] == "image_too_many_pixels"


def test_a_gif_of_the_allowed_frame_count_is_accepted():
    file_obj = _image(_gif(rest_api.MAX_GIF_FRAMES), "a.gif", "image/gif")
    assert linkedin_tools.validate_image(file_obj) is None
    assert file_obj["mime_type"] == "image/gif"


def test_a_gif_with_too_many_frames_is_refused():
    error = linkedin_tools.validate_image(
        _image(_gif(rest_api.MAX_GIF_FRAMES + 1), "a.gif", "image/gif")
    )
    assert error["code"] == "gif_too_many_frames"
    assert error["frames"] == rest_api.MAX_GIF_FRAMES + 1


def test_the_upload_mime_follows_the_content_not_the_name():
    file_obj = _image(_encoded("JPEG"), "photo.png", "image/png")
    assert linkedin_tools.validate_image(file_obj) is None
    assert file_obj["mime_type"] == "image/jpeg"


def test_a_format_linkedin_does_not_take_is_refused_whatever_its_name():
    error = linkedin_tools.validate_image(_image(_encoded("BMP"), "chart.png", "image/png"))
    assert error["code"] == "unsupported_image_type"


def test_a_truncated_image_is_refused():
    error = linkedin_tools.validate_image(_image(PNG[:12]))
    assert error["code"] == "unsupported_image_type"


@pytest.mark.asyncio
async def test_a_multi_image_post_is_refused_before_any_upload_when_one_image_is_over(granted, sent):
    result = await linkedin_tools.LinkedInTools().publish(
        text="hi",
        files=[_image(PNG, "a.png"), _image(_png_header(rest_api.MAX_IMAGE_PIXELS, 1), "b.png")],
    )
    assert result["ok"] is False
    assert result["error"]["code"] == "image_too_many_pixels"
    assert sent == []


def test_api_version_is_read_from_the_descriptor(monkeypatch):
    class _Entrypoint:
        def bundle_prop(self, path, default=None):
            return "202612" if path == linkedin_tools.API_VERSION_PROP else default

    linkedin_tools.bind_service(_Entrypoint())
    try:
        assert linkedin_tools.linkedin_api_version() == "202612"
    finally:
        linkedin_tools.bind_service(None)
    assert linkedin_tools.linkedin_api_version() == rest_api.DEFAULT_LINKEDIN_API_VERSION


@pytest.mark.asyncio
async def test_publish_staged_reads_bytes_and_releases_the_slot(granted, sent, monkeypatch, tmp_path):
    from kdcube_ai_app.apps.chat.sdk.integrations import file_staging

    root = tmp_path / "staging"
    root.mkdir()
    ref = file_staging.new_staged_ref("chart.png")
    file_staging.save_staged(root, ref, PNG, owner={"user_id": "u1", "tenant": "t", "project": "p"})
    monkeypatch.setattr(linkedin_tools, "staging_root_for_service", lambda: root)

    result = await linkedin_tools.LinkedInTools().publish_staged(
        text="from a staged image", staged_refs=[ref], alt_texts=["chart"]
    )
    assert result["ok"] is True and result["ret"]["image_count"] == 1

    body = _bodies(sent, "/rest/posts")[0]
    assert body["content"] == {"media": {"id": "urn:li:image:IMG", "altText": "chart"}}
    # Staged bytes are single-use.
    with pytest.raises((FileNotFoundError, ValueError)):
        file_staging.load_staged(root, ref, owner={"user_id": "u1", "tenant": "t", "project": "p"})


@pytest.mark.asyncio
async def test_publish_staged_reports_a_missing_ref(granted, sent, monkeypatch, tmp_path):
    root = tmp_path / "staging"
    root.mkdir()
    monkeypatch.setattr(linkedin_tools, "staging_root_for_service", lambda: root)

    result = await linkedin_tools.LinkedInTools().publish_staged(
        text="x", staged_refs=["staged:deadbeef:gone.png"]
    )
    assert result["ok"] is False
    assert result["error"]["code"] == "staged_file_missing"
    assert sent == []


@pytest.mark.asyncio
async def test_publish_staged_refuses_a_non_image(granted, sent, monkeypatch, tmp_path):
    from kdcube_ai_app.apps.chat.sdk.integrations import file_staging

    root = tmp_path / "staging"
    root.mkdir()
    ref = file_staging.new_staged_ref("notes.pdf")
    file_staging.save_staged(root, ref, b"%PDF-1.4", owner={"user_id": "u1", "tenant": "t", "project": "p"})
    monkeypatch.setattr(linkedin_tools, "staging_root_for_service", lambda: root)

    result = await linkedin_tools.LinkedInTools().publish_staged(text="x", staged_refs=[ref])
    assert result["ok"] is False
    assert result["error"]["code"] == "unsupported_image_type"
    assert sent == []


class _RejectingClient:
    """httpx.AsyncClient stand-in whose posts always fail with one status."""

    def __init__(self, sent: list, *, status: int, body: Any, headers: dict | None = None) -> None:
        self._sent = sent
        self._status = status
        self._body = body
        self._headers = headers or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, **kwargs):
        self._sent.append(("POST", url, kwargs))
        return _Response(self._status, self._body, self._headers)

    async def delete(self, url, **kwargs):
        self._sent.append(("DELETE", url, kwargs))
        return _Response(self._status, self._body, self._headers)

    async def get(self, url, **kwargs):
        self._sent.append(("GET", url, kwargs))
        return _Response(200, {"sub": "dE5aOhH-ap", "name": "Jane Smith"})


class _UploadRejectingClient(_RejectingClient):
    """Initialize succeeds, but the binary upload rejects the credential."""

    async def post(self, url, **kwargs):
        self._sent.append(("POST", url, kwargs))
        if "/rest/images" in url:
            return _Response(
                200,
                {"value": {"uploadUrl": "https://up", "image": "urn:li:image:IMG"}},
            )
        return _Response(201, {}, {"x-restli-id": "urn:li:share:7"})

    async def put(self, url, **kwargs):
        self._sent.append(("PUT", url, kwargs))
        return _Response(
            self._status,
            self._body,
            self._headers,
        )


class _MissingIdClient(_Client):
    """Mutation succeeds at HTTP level but returns no created identifier."""

    async def post(self, url, **kwargs):
        self._sent.append(("POST", url, kwargs))
        return _Response(201, {})


class _BodyUrnOnlyClient(_Client):
    """Unversioned /v2 shape: the created URN is in the body, no restli header."""

    async def post(self, url, **kwargs):
        self._sent.append(("POST", url, kwargs))
        return _Response(201, {"commentUrn": "urn:li:comment:(urn:li:activity:7,99)"})


def _envelope_text(result: Any) -> str:
    import json

    return json.dumps(result, default=str)


@pytest.mark.asyncio
async def test_a_provider_429_is_reported_as_rate_limited_with_retry_after(granted, sent, monkeypatch):
    """A throttled post carries the wait hint and stays retryable."""
    monkeypatch.setattr(
        linkedin_tools.httpx,
        "AsyncClient",
        lambda **kw: _RejectingClient(
            sent,
            status=429,
            body={"message": "Too many requests", "status": 429, "serviceErrorCode": 100},
            headers={"Retry-After": "30"},
        ),
    )

    result = await linkedin_tools.LinkedInTools().post_linkedin_update(text="Hello")

    assert result["ok"] is False
    assert result["error"]["code"] == "linkedin_rate_limited"
    ret = result["ret"]
    assert ret["provider_status"] == 429
    assert ret["category"] == "rate_limited"
    assert ret["retryable"] is True
    assert ret["retry_after"] == "30"
    # Sanitized: the bearer never reaches the caller.
    assert "TOKEN" not in _envelope_text(result)


@pytest.mark.asyncio
async def test_a_provider_401_refreshes_once_then_asks_for_a_reconnect(granted, sent, monkeypatch):
    """A rejected token is refreshed once; a still-rejecting account reconnects."""
    from kdcube_ai_app.apps.chat.sdk.integrations import connected_accounts

    refreshed = ConnectedAccountCredential(
        ok=False,
        provider_id="linkedin",
        claim="linkedin:post",
        tool_name="linkedin.post_linkedin_update",
        error_payload={
            "error": {"code": "needs_connected_account_consent", "message": "Reconnect LinkedIn."},
            "consent": {"provider_id": "linkedin", "reason": "reconnect_required"},
        },
    )
    refresh_calls: list = []

    async def _refresh(_source, *, credential):
        refresh_calls.append(credential)
        return refreshed

    monkeypatch.setattr(connected_accounts, "refresh_connected_account_claim", _refresh)
    monkeypatch.setattr(
        linkedin_tools.httpx,
        "AsyncClient",
        lambda **kw: _RejectingClient(
            sent,
            status=401,
            body={"message": "Invalid access token", "status": 401},
        ),
    )

    result = await linkedin_tools.LinkedInTools().post_linkedin_update(text="Hello")

    assert result["ok"] is False
    # The 401 is a credential failure, so recovery runs before anything is
    # reported; a still-unusable account becomes an actionable reconnect demand
    # rather than a raw provider category.
    assert len(refresh_calls) == 1
    assert result["error"]["code"] == "needs_connected_account_consent"
    assert result["error"]["consent"]["reason"] == "reconnect_required"
    assert "TOKEN" not in _envelope_text(result)


@pytest.mark.asyncio
async def test_staged_image_upload_consumes_auth_marker_before_returning(
    granted, sent, monkeypatch, tmp_path
):
    """The signed-upload MCP path must never serialize the credential marker."""
    from kdcube_ai_app.apps.chat.sdk.integrations import connected_accounts, file_staging

    reconnect = ConnectedAccountCredential(
        ok=False,
        provider_id="linkedin",
        claim="linkedin:post",
        error_payload={
            "error": {"code": "needs_connected_account_consent"},
            "consent": {"reason": "reconnect_required"},
        },
    )

    async def _refresh(_source, *, credential):
        assert credential.access_token == "TOKEN"
        return reconnect

    root = tmp_path / "staging"
    root.mkdir()
    ref = file_staging.new_staged_ref("chart.png")
    file_staging.save_staged(root, ref, PNG, owner={"user_id": "u1", "tenant": "t", "project": "p"})
    monkeypatch.setattr(linkedin_tools, "staging_root_for_service", lambda: root)
    monkeypatch.setattr(connected_accounts, "refresh_connected_account_claim", _refresh)
    monkeypatch.setattr(
        linkedin_tools.httpx,
        "AsyncClient",
        lambda **kw: _UploadRejectingClient(
            sent,
            status=401,
            body={"message": "Invalid access token", "status": 401},
        ),
    )

    result = await linkedin_tools.LinkedInTools().publish_staged(
        text="chart", staged_refs=[ref]
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "needs_connected_account_consent"
    assert result["error"]["consent"]["reason"] == "reconnect_required"
    assert "__connected_account_auth_failure__" not in _envelope_text(result)
    assert "TOKEN" not in _envelope_text(result)


@pytest.mark.asyncio
async def test_linkedin_permission_phrase_uses_credential_recovery(granted, sent, monkeypatch):
    from kdcube_ai_app.apps.chat.sdk.integrations import connected_accounts

    reconnect = ConnectedAccountCredential(
        ok=False,
        provider_id="linkedin",
        claim="linkedin:post",
        error_payload={
            "error": {"code": "needs_connected_account_consent"},
            "consent": {"reason": "reconnect_required"},
        },
    )
    refresh_calls: list[ConnectedAccountCredential] = []

    async def _refresh(_source, *, credential):
        refresh_calls.append(credential)
        return reconnect

    monkeypatch.setattr(connected_accounts, "refresh_connected_account_claim", _refresh)
    monkeypatch.setattr(
        linkedin_tools.httpx,
        "AsyncClient",
        lambda **kw: _RejectingClient(
            sent,
            status=403,
            body={"message": "Not enough permissions to access this resource", "status": 403},
        ),
    )

    result = await linkedin_tools.LinkedInTools().post_linkedin_update(text="Hello")

    assert len(refresh_calls) == 1
    assert result["error"]["consent"]["reason"] == "reconnect_required"
    # One recovery decision, and neither the retry protocol nor the bearer
    # crosses the boundary - the properties the live 403 run would have checked.
    assert "__connected_account_auth_failure__" not in _envelope_text(result)
    assert "TOKEN" not in _envelope_text(result)


@pytest.mark.asyncio
async def test_successful_post_without_created_id_reports_unknown_outcome(
    granted, sent, monkeypatch
):
    monkeypatch.setattr(
        linkedin_tools.httpx, "AsyncClient", lambda **kw: _MissingIdClient(sent)
    )

    result = await linkedin_tools.LinkedInTools().post_linkedin_update(text="Hello")

    assert result["ok"] is False
    assert result["error"]["code"] == "linkedin_response_incomplete"
    assert result["ret"]["outcome_unknown"] is True


@pytest.mark.asyncio
async def test_successful_comment_without_created_id_reports_unknown_outcome(
    granted, sent, monkeypatch
):
    monkeypatch.setattr(
        linkedin_tools.httpx, "AsyncClient", lambda **kw: _MissingIdClient(sent)
    )

    result = await linkedin_tools.LinkedInTools().comment_on_linkedin_post(
        post_urn="urn:li:share:7", text="Hello"
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "linkedin_response_incomplete"
    assert result["ret"]["outcome_unknown"] is True


@pytest.mark.asyncio
async def test_comment_urn_in_the_body_alone_is_a_complete_outcome(
    granted, sent, monkeypatch
):
    """The URN identifies the comment; comment_id is the weaker of the two."""
    monkeypatch.setattr(
        linkedin_tools.httpx, "AsyncClient", lambda **kw: _BodyUrnOnlyClient(sent)
    )

    result = await linkedin_tools.LinkedInTools().comment_on_linkedin_post(
        post_urn="urn:li:share:7", text="Hello"
    )

    assert result["ok"] is True
    assert result["ret"]["comment_urn"] == "urn:li:comment:(urn:li:activity:7,99)"
    assert result["ret"]["comment_id"] == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scope", "expected"),
    [
        ({"linkedin": {"acc_1": ["linkedin:post"]}}, ["acc_1"]),
        ({"linkedin": {"*": ["*"]}}, ["acc_1", "acc_2"]),
        ({"slack": {"acc_1": ["*"]}}, []),
        ({}, []),
    ],
)
async def test_an_agent_is_shown_the_accounts_its_access_names(monkeypatch, scope, expected):
    from connection_hub.agent_account_scope import bind_agent_account_scope

    class _Client:
        async def list_accounts(self, *, provider_id: str) -> list[ConnectedAccount]:
            return [ACCOUNT, ConnectedAccount(account_id="acc_2", provider_id="linkedin")]

    async def _client(**_kwargs: Any) -> _Client:
        return _Client()

    monkeypatch.setattr(linkedin_tools, "_accounts_client", _client)

    own = await linkedin_tools.LinkedInTools().list_linkedin_accounts()
    with bind_agent_account_scope(scope, client_id="agent-1"):
        listed = await linkedin_tools.LinkedInTools().list_linkedin_accounts()
        connected = await linkedin_tools.connected_linkedin_accounts()

    assert [row["account_id"] for row in own["ret"]["accounts"]] == ["acc_1", "acc_2"]
    assert [row["account_id"] for row in listed["ret"]["accounts"]] == expected
    assert [account.account_id for account in connected] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("mutating", [True, False])
async def test_a_change_without_an_answer_may_have_happened_and_nobody_is_told_to_try_again(mutating):
    async def run():
        raise linkedin_tools.httpx.ReadTimeout("late")

    said = await linkedin_tools._run_provider_call(where="w", operation="posts.create", run=run, mutating=mutating)
    assert said["ok"] is False and bool(said["ret"].get("outcome_unknown")) is mutating
    assert said["ret"]["retryable"] is not mutating and ("Look on LinkedIn" in said["error"]["message"]) is mutating


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    lambda tools: tools.post_linkedin_update(text="hello"), lambda tools: tools.comment_on_linkedin_post(post_urn="urn:li:share:1", text="hi"),
    lambda tools: tools.publish_poll(text="When?", question="When?", options=["Sunday", "Monday"]),
    lambda tools: tools.update_linkedin_post_text(post_urn="urn:li:share:1", text="new"),
    lambda tools: tools.delete_linkedin_post(post_urn="urn:li:share:1"),
    lambda tools: tools.delete_linkedin_comment(post_urn="urn:li:share:1", comment_id="42")])
async def test_a_broken_answer_to_a_change_tells_nobody_to_try_again(granted, sent, monkeypatch, change):
    """LinkedIn may have done it before its answer broke."""
    monkeypatch.setattr(linkedin_tools.httpx, "AsyncClient", lambda **_: _RejectingClient(sent, status=502, body={"message": "Bad gateway"}))
    said = await change(linkedin_tools.LinkedInTools())
    assert said["ok"] is False and said["ret"]["outcome_unknown"] is True and said["ret"]["retryable"] is False
    assert "Look on LinkedIn before you try again" in said["error"]["message"]
