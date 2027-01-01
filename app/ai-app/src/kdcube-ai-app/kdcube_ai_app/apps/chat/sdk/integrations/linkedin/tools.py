# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""LinkedIn tools backed by Connection Hub connected accounts.

Acts on the connected member's own account through the versioned `/rest` API
in :mod:`.rest_api`. Does not use the bundle-owned OAuth layer in
:mod:`.accounts`.
"""

from __future__ import annotations

import asyncio
import io
import logging
import mimetypes
import pathlib
import re
import warnings
from typing import Annotated, Any, Mapping, Sequence

import httpx

try:
    from semantic_kernel.functions import kernel_function
except Exception:
    from semantic_kernel.utils.function_decorator import kernel_function

from kdcube_ai_app.apps.chat.sdk.integrations.connected_accounts import (
    ConnectedAccountCredential,
    accounts_of_caller,
    connected_account_auth_failure,
    resolve_connected_account_claim,
    run_with_connected_account_retry,
)
from kdcube_ai_app.apps.chat.sdk.integrations.linkedin import rest_api
from kdcube_ai_app.apps.chat.sdk.integrations.linkedin.delivery import format_post_text
from kdcube_ai_app.apps.chat.sdk.integrations.provider_errors import (
    ProviderFailure,
    log_provider_failure,
    provider_failure_from_exception,
    provider_failure_from_payload,
)
from kdcube_ai_app.apps.chat.sdk.runtime.harness.workspace import artifact_outdir_for, resolve_artifact_path
from kdcube_ai_app.apps.chat.sdk.runtime.harness.workspace.references import (
    build_physical_artifact_path,
    split_logical_artifact_ref,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.connector_app_resolution import resolve_connector_app_id


LINKEDIN_PROVIDER_ID = "linkedin"
LINKEDIN_PROFILE_CLAIM = "linkedin:profile"
# Covers posts and comments: LinkedIn gates both on w_member_social.
LINKEDIN_POST_CLAIM = "linkedin:post"
# Organization lane (Community Management API connector): post as the page,
# and — the only reads LinkedIn allows this integration anywhere — read the
# page's own posts, comments, and reaction counts.
LINKEDIN_ORG_POST_CLAIM = "linkedin:org:post"
LINKEDIN_ORG_READ_CLAIM = "linkedin:org:read"

LINKEDIN_USERINFO_URL = "https://api.linkedin.com/v2/userinfo"
API_VERSION_PROP = "integrations.linkedin.api_version"

_SERVICE = None
_INTEGRATIONS: dict[str, Any] = {}
LOGGER = logging.getLogger(__name__)


def bind_service(svc: Any) -> None:
    global _SERVICE
    _SERVICE = svc


def bind_integrations(integrations: dict[str, Any] | None) -> None:
    global _INTEGRATIONS
    _INTEGRATIONS = dict(integrations or {})


def linkedin_api_version() -> str:
    """Effective LinkedIn API version: bundle prop, else the shipped default."""
    reader = getattr(_SERVICE, "bundle_prop", None)
    if callable(reader):
        try:
            value = str(reader(API_VERSION_PROP, rest_api.DEFAULT_LINKEDIN_API_VERSION) or "").strip()
        except Exception:
            value = ""
        if value:
            return value
    return rest_api.DEFAULT_LINKEDIN_API_VERSION



async def _accounts_client(*, tenant: str = "", project: str = "", hub_bundle_id: str = ""):
    """Connection Hub client for the current user, None outside a bound scope.

    Account records live in the KDCube store; reading them needs no provider
    claim.
    """
    from kdcube_ai_app.apps.chat.sdk.runtime.comm_ctx import get_current_user_identity
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.connection_edges import (
        DEFAULT_CONNECTION_HUB_BUNDLE_ID,
    )
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_to_kdcube import (
        DelegatedToKdcubeClient,
    )

    identity = get_current_user_identity() or {}
    user_id = str(identity.get("user_id") or "").strip()
    if not user_id or _SERVICE is None:
        return None
    return await DelegatedToKdcubeClient.from_connection_hub(
        _SERVICE,
        user_id=user_id,
        tenant=str(tenant or identity.get("tenant_id") or ""),
        project=str(project or identity.get("project_id") or ""),
        connection_hub_bundle_id=str(hub_bundle_id or DEFAULT_CONNECTION_HUB_BUNDLE_ID),
    )


async def connected_linkedin_accounts(
    *, tenant: str = "", project: str = "", hub_bundle_id: str = ""
) -> list[Any]:
    """Connected LinkedIn accounts of the current user; for an agent, those its access names."""
    client = await _accounts_client(tenant=tenant, project=project, hub_bundle_id=hub_bundle_id)
    if client is None:
        return []
    return accounts_of_caller(
        LINKEDIN_PROVIDER_ID, await client.list_accounts(provider_id=LINKEDIN_PROVIDER_ID)
    )


def _ok_ret_result(ret: Any) -> dict[str, Any]:
    return {"ok": True, "error": None, "ret": ret}


def _error_result(*, code: str, message: str, where: str, ret: Any = None) -> dict[str, Any]:
    return {
        "ok": False,
        "error": {"code": code, "message": message, "where": where, "managed": True},
        "ret": ret,
    }


def _linkedin_failure(
    response: httpx.Response,
    *,
    operation: str,
    fallback: str,
    where: str,
    stage: str = "",
    mutating: bool = False,
) -> ProviderFailure:
    """Map a LinkedIn REST error onto the shared provider contract.

    LinkedIn returns a flat ``{"message", "status", "serviceErrorCode"}`` body;
    the shared reader expects code/message under ``error``.
    """
    try:
        body = response.json()
    except Exception:
        body = {}
    body = dict(body) if isinstance(body, dict) else {}
    payload = {
        "error": {
            "code": str(body.get("code") or body.get("serviceErrorCode") or ""),
            "message": str(body.get("message") or ""),
            "status": str(body.get("status") or ""),
        }
    }
    failure = provider_failure_from_payload(
        payload,
        provider_status=int(getattr(response, "status_code", 0) or 0),
        provider=LINKEDIN_PROVIDER_ID,
        service="linkedin",
        operation=operation,
        fallback=fallback,
        stage=stage,
        mutating=mutating,
        retry_after=str((getattr(response, "headers", {}) or {}).get("Retry-After") or ""),
    )
    log_provider_failure(LOGGER, failure, where=where)
    return failure


def _auth_failure_message(failure: ProviderFailure) -> str:
    reason = failure.provider_reason or failure.provider_code
    if reason and reason.lower() not in failure.message.lower():
        return f"{failure.message} [{reason}]"
    return failure.message


async def _run_provider_call(
    *,
    where: str,
    operation: str,
    run: Any,
    mutating: bool = False,
) -> dict[str, Any]:
    def said(answer: dict[str, Any]) -> dict[str, Any]:
        about = answer.get("ret")
        if not mutating or answer.get("ok") or not isinstance(about, dict) or not about.get("outcome_unknown"):
            return answer
        # It may stand there, whether no answer came or one with 5xx: nobody is told to try again.
        return {**answer, "error": {**(answer.get("error") or {}), "message": "LinkedIn didn't say whether this was done. Look on "
                                    "LinkedIn before you try again."}, "ret": {**about, "retryable": False}}

    try:
        return said(await run_with_connected_account_retry(globals(), where=where, run=run))
    except rest_api.LinkedInPayloadError as exc:
        return _error_result(code="invalid_payload", message=str(exc), where=where)
    except httpx.HTTPError as exc:
        failure = provider_failure_from_exception(
            exc,
            provider=LINKEDIN_PROVIDER_ID,
            service="linkedin",
            operation=operation,
            fallback="LinkedIn did not return a response.",
            mutating=mutating,
        )
        log_provider_failure(LOGGER, failure, where=where, exc=exc)
        return said(failure.error_result(where=where))


def _safe_filename(raw: str, *, fallback: str = "linkedin-image.bin") -> str:
    cleaned = pathlib.PurePosixPath(str(raw or "").strip()).name
    cleaned = re.sub(r"[\x00-\x1f/\\]+", "-", cleaned).strip(". ")
    return cleaned[:180] or fallback


def _current_artifact_context() -> tuple[pathlib.Path | None, str]:
    from kdcube_ai_app.apps.chat.sdk.runtime import run_ctx
    from kdcube_ai_app.apps.chat.sdk.runtime.comm_ctx import get_current_user_identity

    outdir_raw = str(run_ctx.OUTDIR_CV.get("") or "").strip()
    turn_id = str((get_current_user_identity() or {}).get("turn_id") or "").strip()
    if not outdir_raw or not turn_id:
        return None, turn_id
    return artifact_outdir_for(pathlib.Path(outdir_raw), create=True), turn_id


def _resolve_input_artifact(path_value: str, artifact_root: pathlib.Path) -> pathlib.Path | None:
    raw = str(path_value or "").strip()
    if not raw:
        return None
    if raw.startswith("conv:fi:"):
        _conversation_id, turn_id, namespace, rel = split_logical_artifact_ref(raw)
        if turn_id and namespace and rel:
            physical = build_physical_artifact_path(turn_id=turn_id, namespace=namespace, relpath=rel)
            return resolve_artifact_path(artifact_root, physical)
        return None
    candidate = pathlib.Path(raw)
    if candidate.is_absolute():
        try:
            resolved = candidate.resolve()
            resolved.relative_to(artifact_root.resolve())
        except Exception:
            return None
        return resolved if resolved.exists() and resolved.is_file() else None
    return resolve_artifact_path(artifact_root, raw)


_IMAGE_FORMAT_MIME = {"JPEG": "image/jpeg", "PNG": "image/png", "GIF": "image/gif"}


def validate_image(file_obj: dict[str, Any]) -> dict[str, Any] | None:
    """Check one image against LinkedIn's image limits. Returns an error dict
    or None.

    The format and dimensions are read from the image header, not from the
    declared MIME type or the filename; pixel data is never decoded. A GIF's
    frames are counted by skipping their data blocks. The detected format
    becomes the upload MIME type.
    """
    data = file_obj.get("data") or b""
    filename = _safe_filename(str(file_obj.get("filename") or ""))
    declared = str(file_obj.get("mime_type") or file_obj.get("mime") or "").strip()
    declared = declared or mimetypes.guess_type(filename)[0] or "application/octet-stream"
    try:
        from PIL import Image
    except ImportError:  # pragma: no cover - depends on the host's environment
        return {
            "code": "image_inspection_unavailable",
            "message": "Image validation needs Pillow, which this runtime does not have.",
            "filename": filename,
        }
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data), formats=list(_IMAGE_FORMAT_MIME)) as image:
                detected = str(image.format or "")
                width, height = image.size
                frames = int(getattr(image, "n_frames", 1) or 1) if detected == "GIF" else 1
    except Image.DecompressionBombError:
        return {
            "code": "image_too_many_pixels",
            "message": (
                f"LinkedIn images must have fewer than {rest_api.MAX_IMAGE_PIXELS} pixels; "
                "this image is far larger."
            ),
            "filename": filename,
            "max_pixels": rest_api.MAX_IMAGE_PIXELS,
        }
    except Exception:
        return {
            "code": "unsupported_image_type",
            "message": (
                f"LinkedIn accepts {', '.join(rest_api.SUPPORTED_IMAGE_MIME)}; "
                "the file is not a readable JPEG, PNG or GIF image."
            ),
            "filename": filename,
            "mime_type": declared,
        }
    pixels = int(width) * int(height)
    if pixels >= rest_api.MAX_IMAGE_PIXELS:
        return {
            "code": "image_too_many_pixels",
            "message": (
                f"LinkedIn images must have fewer than {rest_api.MAX_IMAGE_PIXELS} pixels; "
                f"this one is {width}x{height} = {pixels}."
            ),
            "filename": filename,
            "width": width,
            "height": height,
            "pixels": pixels,
            "max_pixels": rest_api.MAX_IMAGE_PIXELS,
        }
    if frames > rest_api.MAX_GIF_FRAMES:
        return {
            "code": "gif_too_many_frames",
            "message": (
                f"LinkedIn GIFs may have at most {rest_api.MAX_GIF_FRAMES} frames; "
                f"this one has {frames}."
            ),
            "filename": filename,
            "frames": frames,
            "max_frames": rest_api.MAX_GIF_FRAMES,
        }
    file_obj["filename"] = filename
    file_obj["mime_type"] = _IMAGE_FORMAT_MIME[detected]
    return None


def staging_root_for_service():
    """Staging directory derived from the bound entrypoint's STORAGE_PATH.

    The upload route and action resolution must agree on this directory.
    """
    from kdcube_ai_app.apps.chat.sdk.integrations.file_staging import staging_root

    storage = str(getattr(getattr(_SERVICE, "settings", None), "STORAGE_PATH", "") or "")
    try:
        return staging_root(storage)
    except OSError:
        return None


def load_staged_image(staged_ref: str, *, owner) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Read one staged image by ref. Returns ``(file, error)``."""
    from kdcube_ai_app.apps.chat.sdk.integrations.file_staging import load_staged

    root = staging_root_for_service()
    if root is None:
        return None, {
            "code": "upload_not_configured",
            "message": "This deployment has no upload staging configured.",
        }
    try:
        filename, data = load_staged(root, staged_ref, owner=owner)
    except (FileNotFoundError, ValueError) as exc:
        return None, {"code": "staged_file_missing", "message": str(exc), "staged_ref": staged_ref}
    file_obj = {"filename": filename, "data": data, "staged_ref": staged_ref}
    error = validate_image(file_obj)
    if error is not None:
        return None, error
    return file_obj, None


def load_image_artifact(file_path: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Read one workspace image for upload. Returns ``(file, error)``."""
    artifact_root, _turn_id = _current_artifact_context()
    if artifact_root is None:
        return None, {
            "code": "artifact_workspace_unavailable",
            "message": "Current artifact workspace is unavailable; cannot read local images.",
        }
    resolved = _resolve_input_artifact(file_path, artifact_root)
    if resolved is None or not resolved.exists() or not resolved.is_file():
        return None, {
            "code": "file_not_found",
            "message": "Image path was not found in the current artifact workspace.",
            "path": file_path,
        }
    file_obj = {
        "filename": resolved.name,
        "data": resolved.read_bytes(),
        "source_path": file_path,
    }
    error = validate_image(file_obj)
    if error is not None:
        error.setdefault("path", file_path)
        return None, error
    return file_obj, None


def validate_document(file_obj: dict[str, Any]) -> dict[str, Any] | None:
    """Check one document against LinkedIn's limits (PPT/DOC/PDF, <=100 MB)."""
    data = file_obj.get("data") or b""
    filename = _safe_filename(str(file_obj.get("filename") or ""), fallback="document.bin")
    mime = str(file_obj.get("mime_type") or file_obj.get("mime") or "").strip()
    mime = mime or mimetypes.guess_type(filename)[0] or "application/octet-stream"
    if len(data) > rest_api.MAX_DOCUMENT_BYTES:
        return {
            "code": "file_too_large",
            "message": f"LinkedIn documents must be at most {rest_api.MAX_DOCUMENT_BYTES} bytes.",
            "filename": filename,
            "size_bytes": len(data),
        }
    if mime not in rest_api.SUPPORTED_DOCUMENT_MIME:
        return {
            "code": "unsupported_document_type",
            "message": "LinkedIn accepts PDF, DOC/DOCX and PPT/PPTX documents; got " + mime + ".",
            "filename": filename,
            "mime_type": mime,
        }
    file_obj["filename"] = filename
    file_obj["mime_type"] = mime
    return None


def validate_video(file_obj: dict[str, Any]) -> dict[str, Any] | None:
    """Check one video against LinkedIn's limits (MP4, 75 KB .. 500 MB)."""
    data = file_obj.get("data") or b""
    filename = _safe_filename(str(file_obj.get("filename") or ""), fallback="video.mp4")
    mime = str(file_obj.get("mime_type") or file_obj.get("mime") or "").strip()
    mime = mime or mimetypes.guess_type(filename)[0] or "application/octet-stream"
    if len(data) < rest_api.MIN_VIDEO_BYTES or len(data) > rest_api.MAX_VIDEO_BYTES:
        return {
            "code": "file_size_out_of_range",
            "message": (
                f"LinkedIn videos must be between {rest_api.MIN_VIDEO_BYTES} and "
                f"{rest_api.MAX_VIDEO_BYTES} bytes."
            ),
            "filename": filename,
            "size_bytes": len(data),
        }
    if mime not in rest_api.SUPPORTED_VIDEO_MIME:
        return {
            "code": "unsupported_video_type",
            "message": f"LinkedIn accepts {', '.join(rest_api.SUPPORTED_VIDEO_MIME)}; got {mime}.",
            "filename": filename,
            "mime_type": mime,
        }
    file_obj["filename"] = filename
    file_obj["mime_type"] = mime
    return None


def load_file_artifact(file_path: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Read one workspace file WITHOUT type validation. Returns ``(file, error)``.

    The caller validates per post shape (document/video); images keep their
    own loader so image errors stay specific.
    """
    artifact_root, _turn_id = _current_artifact_context()
    if artifact_root is None:
        return None, {
            "code": "artifact_workspace_unavailable",
            "message": "Current artifact workspace is unavailable; cannot read local files.",
        }
    resolved = _resolve_input_artifact(file_path, artifact_root)
    if resolved is None or not resolved.exists() or not resolved.is_file():
        return None, {
            "code": "file_not_found",
            "message": "File path was not found in the current artifact workspace.",
            "path": file_path,
        }
    filename = resolved.name
    return {
        "filename": filename,
        "data": resolved.read_bytes(),
        "mime_type": mimetypes.guess_type(filename)[0] or "application/octet-stream",
        "source_path": file_path,
    }, None


class LinkedInTools:
    async def _credential(
        self,
        *,
        claim: str,
        tool_name: str,
        account_id: str = "",
    ) -> ConnectedAccountCredential:
        return await resolve_connected_account_claim(
            globals(),
            provider_id=LINKEDIN_PROVIDER_ID,
            connector_app_id=resolve_connector_app_id(LINKEDIN_PROVIDER_ID),
            claim=claim,
            account_id=account_id,
            tool_name=tool_name,
        )

    async def _author_urn(self, credential: ConnectedAccountCredential) -> str:
        """Author URN from the connected account's ``external_subject``.

        The subject was established when the account was connected, from
        userinfo or a verified ID token. The credential's own ``id_token`` is
        not read here: it would be an unverified claim.
        """
        subject = ""
        accounts = await connected_linkedin_accounts(
            tenant=credential.tenant,
            project=credential.project,
            hub_bundle_id=credential.connection_hub_bundle_id,
        )
        for account in accounts:
            if account.account_id == credential.account_id:
                subject = str(account.external_subject or "").strip()
                break
        return rest_api.person_urn(subject)

    async def _org_author_urn(self, credential: ConnectedAccountCredential) -> str:
        """Organization author URN from the connected account's workspace.

        An org-lane account (Community Management API connector) stores the
        organization URN as its ``workspace`` at connect time — one connected
        account per organization. Returns "" when the resolved account carries
        no organization, which the caller reports as an actionable error.
        """
        accounts = await connected_linkedin_accounts(
            tenant=credential.tenant,
            project=credential.project,
            hub_bundle_id=credential.connection_hub_bundle_id,
        )
        for account in accounts:
            if account.account_id == credential.account_id:
                workspace = str(account.workspace or "").strip()
                if workspace:
                    return rest_api.organization_urn(workspace)
                break
        return ""

    async def _upload_images(
        self,
        client: httpx.AsyncClient,
        *,
        credential: ConnectedAccountCredential,
        author_urn: str,
        files: Sequence[dict[str, Any]],
        alt_texts: Sequence[str],
        where: str,
    ) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None]:
        api_version = linkedin_api_version()
        uploaded: list[dict[str, Any]] = []
        for index, file_obj in enumerate(files):
            init_response = await rest_api.initialize_image_upload(
                client,
                access_token=credential.access_token,
                api_version=api_version,
                owner_urn=author_urn,
            )
            if init_response.status_code >= 400:
                failure = _linkedin_failure(
                    init_response,
                    operation="images.initializeUpload",
                    fallback="LinkedIn image upload could not be initialized.",
                    where=where,
                    stage="initialize_upload",
                )
                if failure.credential_failure:
                    return None, connected_account_auth_failure(credential, _auth_failure_message(failure))
                return None, failure.error_result(where=where)
            try:
                init = rest_api.parse_image_upload_init(init_response.json())
            except Exception:
                init = {}
            if not init.get("upload_url") or not init.get("image_urn"):
                return None, _error_result(
                    code="image_upload_init_incomplete",
                    message="LinkedIn did not return an upload URL and image URN.",
                    where=where,
                )
            upload_response = await rest_api.upload_image_bytes(
                client,
                upload_url=init["upload_url"],
                access_token=credential.access_token,
                data=file_obj["data"],
                content_type=file_obj["mime_type"],
            )
            if upload_response.status_code >= 400:
                failure = _linkedin_failure(
                    upload_response,
                    operation="images.upload",
                    fallback="LinkedIn image upload failed.",
                    where=where,
                    stage="upload_bytes",
                )
                if failure.credential_failure:
                    return None, connected_account_auth_failure(
                        credential, _auth_failure_message(failure)
                    )
                return None, failure.error_result(where=where)
            alt = str(alt_texts[index]) if index < len(alt_texts) else ""
            uploaded.append({"image_urn": init["image_urn"], "alt_text": alt})
        return uploaded, None

    async def _publish_from_workspace(
        self,
        *,
        text: str,
        image_paths: Sequence[str],
        alt_texts: Sequence[str],
        account_id: str,
        visibility: str,
        where: str,
        as_organization: bool = False,
    ) -> dict[str, Any]:
        files: list[dict[str, Any]] = []
        for path in image_paths:
            file_obj, error = load_image_artifact(path)
            if error is not None:
                return _error_result(
                    code=str(error.get("code") or "image_unavailable"),
                    message=str(error.get("message") or "Image could not be read."),
                    where=where,
                    ret=error,
                )
            files.append(file_obj)
        return await self._publish(
            text=text,
            files=files,
            alt_texts=alt_texts,
            account_id=account_id,
            visibility=visibility,
            as_organization=as_organization,
            where=where,
        )

    async def publish(
        self,
        *,
        text: str,
        files: Sequence[dict[str, Any]] = (),
        alt_texts: Sequence[str] = (),
        account_id: str = "",
        visibility: str = "PUBLIC",
        as_organization: bool = False,
        article: Mapping[str, Any] | None = None,
        where: str = "linkedin.publish",
    ) -> dict[str, Any]:
        """Publish loaded image bytes through credential recovery.

        This is the safe programmatic entrypoint used by named services and
        staged-upload MCP tools. Provider-auth markers are an internal retry
        protocol and must never be serialized to either caller.
        ``as_organization`` publishes as the account's organization page
        (org-lane account required) instead of the member. ``article`` is the
        link-preview card ({source, title, description?, thumbnail_alt?});
        with an article, ``files`` may carry at most ONE image — the card's
        thumbnail — because a post holds an article card or images, not both.
        """
        return await _run_provider_call(
            where=where,
            operation="posts.create",
            mutating=True,
            run=lambda: self._publish(
                text=text,
                files=files,
                alt_texts=alt_texts,
                account_id=account_id,
                visibility=visibility,
                as_organization=as_organization,
                article=article,
                where=where,
            ),
        )

    async def _publish(
        self,
        *,
        text: str,
        files: Sequence[dict[str, Any]] = (),
        alt_texts: Sequence[str] = (),
        account_id: str = "",
        visibility: str = "PUBLIC",
        as_organization: bool = False,
        article: Mapping[str, Any] | None = None,
        where: str = "linkedin.publish",
    ) -> dict[str, Any]:
        """Publish a post from already-loaded image bytes.

        ``files`` entries are ``{filename, data, mime_type}``.
        """
        article = dict(article) if article else None
        if article and len(list(files or ())) > 1:
            return _error_result(
                code="article_takes_one_thumbnail",
                message=(
                    "An article post carries at most one image — the card's "
                    "thumbnail. Publish gallery images without a link card."
                ),
                where=where,
            )
        commentary = format_post_text(text or "")
        if not commentary.strip():
            return _error_result(code="text_required", message="LinkedIn post text is required.", where=where)

        files = [dict(item) for item in files or ()]
        for file_obj in files:
            error = validate_image(file_obj)
            if error is not None:
                return _error_result(
                    code=str(error.get("code") or "image_unavailable"),
                    message=str(error.get("message") or "Image could not be used."),
                    where=where,
                    ret=error,
                )

        claim = LINKEDIN_ORG_POST_CLAIM if as_organization else LINKEDIN_POST_CLAIM
        credential = await self._credential(claim=claim, account_id=account_id, tool_name=where)
        if not credential.ok:
            return credential.error_envelope(where=where)
        if not credential.access_token:
            return _error_result(
                code="credential_missing_access_token",
                message="Connected LinkedIn credential has no access token.",
                where=where,
            )
        if as_organization:
            author_urn = await self._org_author_urn(credential)
            if not author_urn:
                return _error_result(
                    code="org_account_missing_organization",
                    message=(
                        "The resolved LinkedIn account carries no organization. "
                        "Connect the organization-lane LinkedIn app in Connection Hub "
                        "and use that account for organization publishing."
                    ),
                    where=where,
                )
        else:
            author_urn = await self._author_urn(credential)

        async with httpx.AsyncClient(timeout=120.0) as client:
            images: list[dict[str, Any]] = []
            if files:
                images, error = await self._upload_images(
                    client,
                    credential=credential,
                    author_urn=author_urn,
                    files=files,
                    alt_texts=alt_texts,
                    where=where,
                )
                if error is not None:
                    return error
            if article is not None:
                # The single uploaded image (if any) is the card's thumbnail;
                # content.article and content.media never share a post.
                if images:
                    article.setdefault("thumbnail_urn", images[0]["image_urn"])
                try:
                    article_content = rest_api.build_article_content(
                        source=str(article.get("source") or ""),
                        title=str(article.get("title") or ""),
                        description=str(article.get("description") or ""),
                        thumbnail_urn=str(article.get("thumbnail_urn") or ""),
                        thumbnail_alt=str(article.get("thumbnail_alt") or ""),
                    )
                except rest_api.LinkedInPayloadError as exc:
                    return _error_result(code="article_invalid", message=str(exc), where=where)
                response = await rest_api.create_post(
                    client,
                    access_token=credential.access_token,
                    api_version=linkedin_api_version(),
                    author_urn=author_urn,
                    commentary=commentary,
                    article=article_content,
                    visibility=visibility,
                )
            else:
                response = await rest_api.create_post(
                    client,
                    access_token=credential.access_token,
                    api_version=linkedin_api_version(),
                    author_urn=author_urn,
                    commentary=commentary,
                    images=images,
                    visibility=visibility,
                )
        if response.status_code >= 400:
            failure = _linkedin_failure(
                response,
                operation="posts.create",
                fallback="LinkedIn post failed.",
                where=where,
                mutating=True,
            )
            if failure.credential_failure:
                return connected_account_auth_failure(credential, _auth_failure_message(failure))
            return failure.error_result(where=where)

        post_urn = rest_api.created_urn_from_response(response)
        if not post_urn:
            return _error_result(
                code="linkedin_response_incomplete",
                message=(
                    "LinkedIn accepted the post request but did not return its "
                    "identifier. The outcome is unknown; search LinkedIn before retrying."
                ),
                where=where,
                ret={
                    "provider": LINKEDIN_PROVIDER_ID,
                    "operation": "posts.create",
                    "provider_status": int(response.status_code or 0),
                    "outcome_unknown": True,
                },
            )
        return _ok_ret_result(
            {
                "post_urn": post_urn,
                "permalink": rest_api.post_permalink(post_urn),
                "account_id": credential.account_id,
                "author": author_urn,
                "image_count": len(images),
                # The LinkedIn image URNs, in files[] order — callers record
                # them (the publication index writes them back per image).
                "image_urns": [str(item.get("image_urn") or "") for item in images],
                "commentary_chars": len(commentary),
            }
        )

    @kernel_function(
        name="list_linkedin_accounts",
        description=(
            "List the current user's connected LinkedIn accounts. Reads KDCube's own connection "
            "records, so it needs no LinkedIn claim. Use it to obtain an account_id before "
            "publishing when several accounts are connected. Returns {ok, error, ret}; "
            "ret={accounts:[{account_id,display_name,email,status,claims,author_urn}],count}."
        ),
    )
    async def list_linkedin_accounts(self) -> Annotated[dict, "Envelope: {ok, error, ret}."]:
        where = "linkedin.list_linkedin_accounts"
        client = await _accounts_client()
        if client is None:
            return _error_result(
                code="user_scope_unavailable",
                message="No bound platform user; connected accounts cannot be listed here.",
                where=where,
            )
        rows = [
            {
                "account_id": account.account_id,
                "display_name": account.display_name,
                "email": account.email,
                "status": account.status,
                "claims": list(account.claims or []),
                "author_urn": (
                    rest_api.person_urn(account.external_subject) if account.external_subject else ""
                ),
            }
            for account in accounts_of_caller(
                LINKEDIN_PROVIDER_ID, await client.list_accounts(provider_id=LINKEDIN_PROVIDER_ID)
            )
        ]
        return _ok_ret_result({"accounts": rows, "count": len(rows)})

    @kernel_function(
        name="get_linkedin_profile",
        description=(
            "Read the connected LinkedIn member's own profile. Requires the user to connect "
            "LinkedIn with the linkedin:profile claim in Connection Hub. "
            "Returns {ok, error, ret}; ret={subject,name,email,account_id,author_urn}. "
            "LinkedIn does not expose other members' profiles or a people search to this integration."
        ),
    )
    async def get_linkedin_profile(
        self,
        account_id: Annotated[str, "Optional connected account id when several LinkedIn accounts are connected."] = "",
    ) -> Annotated[dict, "Envelope: {ok, error, ret}."]:
        return await _run_provider_call(
            where="linkedin.get_linkedin_profile",
            operation="userinfo",
            run=lambda: self._get_linkedin_profile(account_id=account_id),
        )

    async def _get_linkedin_profile(self, *, account_id: str) -> dict[str, Any]:
        where = "linkedin.get_linkedin_profile"
        credential = await self._credential(claim=LINKEDIN_PROFILE_CLAIM, account_id=account_id, tool_name=where)
        if not credential.ok:
            return credential.error_envelope(where=where)
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.get(
                LINKEDIN_USERINFO_URL,
                headers={"Authorization": f"Bearer {credential.access_token}"},
            )
        if response.status_code >= 400:
            failure = _linkedin_failure(
                response,
                operation="userinfo",
                fallback="LinkedIn profile read failed.",
                where=where,
            )
            if failure.credential_failure:
                return connected_account_auth_failure(credential, _auth_failure_message(failure))
            return failure.error_result(where=where)
        try:
            data = response.json()
        except Exception:
            data = {}
        data = dict(data) if isinstance(data, dict) else {}
        subject = str(data.get("sub") or "").strip()
        return _ok_ret_result(
            {
                "subject": subject,
                "name": str(data.get("name") or "").strip(),
                "email": str(data.get("email") or "").strip(),
                "account_id": credential.account_id,
                "author_urn": rest_api.person_urn(subject) if subject else "",
            }
        )

    @kernel_function(
        name="post_linkedin_update",
        description=(
            "Publish a text post to the connected LinkedIn member's feed. Requires the user to "
            "connect LinkedIn with the linkedin:post claim in Connection Hub. Markdown is stripped "
            "and the text is truncated to LinkedIn's 3000-character limit. "
            "Returns {ok, error, ret}; ret={post_urn,permalink,account_id,author,image_count}. "
            "Pass post_urn to comment_on_linkedin_post to comment on it."
        ),
    )
    async def post_linkedin_update(
        self,
        text: Annotated[str, "Post body. Markdown is stripped; LinkedIn renders plain text only."] = "",
        visibility: Annotated[str, "PUBLIC or CONNECTIONS. Defaults to PUBLIC."] = "PUBLIC",
        account_id: Annotated[str, "Optional connected account id when several LinkedIn accounts are connected."] = "",
    ) -> Annotated[dict, "Envelope: {ok, error, ret}."]:
        return await _run_provider_call(
            where="linkedin.post_linkedin_update",
            operation="posts.create",
            mutating=True,
            run=lambda: self._publish_from_workspace(
                text=text,
                image_paths=(),
                alt_texts=(),
                account_id=account_id,
                visibility=str(visibility or "PUBLIC").strip().upper() or "PUBLIC",
                where="linkedin.post_linkedin_update",
            ),
        )

    @kernel_function(
        name="post_linkedin_image_update",
        description=(
            "Publish a LinkedIn post with one attached image from the current workspace. Requires "
            "the user to connect LinkedIn with the linkedin:post claim in Connection Hub. The image "
            "path is a conv:fi: reference or a workspace-relative path; accepted types are JPEG, PNG "
            "and GIF. Returns {ok, error, ret}; ret={post_urn,permalink,account_id,author,image_count}."
        ),
    )
    async def post_linkedin_image_update(
        self,
        text: Annotated[str, "Post body. Markdown is stripped; LinkedIn renders plain text only."] = "",
        image_path: Annotated[str, "conv:fi: reference or workspace-relative path of the image to attach."] = "",
        alt_text: Annotated[str, "Alt text for screen readers. Recommended under 120 characters."] = "",
        visibility: Annotated[str, "PUBLIC or CONNECTIONS. Defaults to PUBLIC."] = "PUBLIC",
        account_id: Annotated[str, "Optional connected account id when several LinkedIn accounts are connected."] = "",
    ) -> Annotated[dict, "Envelope: {ok, error, ret}."]:
        where = "linkedin.post_linkedin_image_update"
        if not str(image_path or "").strip():
            return _error_result(code="image_path_required", message="Image path is required.", where=where)
        return await _run_provider_call(
            where=where,
            operation="posts.create",
            mutating=True,
            run=lambda: self._publish_from_workspace(
                text=text,
                image_paths=[str(image_path).strip()],
                alt_texts=[str(alt_text or "")],
                account_id=account_id,
                visibility=str(visibility or "PUBLIC").strip().upper() or "PUBLIC",
                where=where,
            ),
        )

    async def publish_staged(
        self,
        *,
        text: str,
        staged_refs: Sequence[str] = (),
        alt_texts: Sequence[str] = (),
        account_id: str = "",
        visibility: str = "PUBLIC",
        as_organization: bool = False,
        where: str = "linkedin.publish_staged",
    ) -> dict[str, Any]:
        """Publish a post from images already uploaded to a signed slot."""
        from kdcube_ai_app.apps.chat.sdk.runtime.comm_ctx import get_current_user_identity

        owner = get_current_user_identity() or {}
        files: list[dict[str, Any]] = []
        consumed: list[str] = []
        for staged_ref in staged_refs or ():
            file_obj, error = await asyncio.to_thread(load_staged_image, str(staged_ref or "").strip(), owner=owner)
            if error is not None:
                return _error_result(
                    code=str(error.get("code") or "staged_file_unavailable"),
                    message=str(error.get("message") or "Staged image could not be read."),
                    where=where,
                    ret=error,
                )
            files.append(file_obj)
            consumed.append(str(staged_ref).strip())

        result = await self.publish(
            text=text,
            files=files,
            alt_texts=alt_texts,
            account_id=account_id,
            visibility=visibility,
            as_organization=as_organization,
            where=where,
        )
        if isinstance(result, dict) and result.get("ok"):
            from kdcube_ai_app.apps.chat.sdk.integrations.file_staging import delete_staged, delete_staged_a

            root = staging_root_for_service()
            if root is not None:
                for staged_ref in consumed:
                    await delete_staged_a(root, staged_ref, owner=owner)
        return result

    @kernel_function(
        name="comment_on_linkedin_post",
        description=(
            "Add a comment to a LinkedIn post as the connected member. Requires the user to connect "
            "LinkedIn with the linkedin:post claim in Connection Hub. post_urn is the value returned "
            "by post_linkedin_update, for example urn:li:share:7123456789. "
            "Returns {ok, error, ret}; ret={comment_id,comment_urn,post_urn,account_id}."
        ),
    )
    async def comment_on_linkedin_post(
        self,
        post_urn: Annotated[str, "Target post URN, e.g. urn:li:share:7123456789 or urn:li:ugcPost:7123456789."] = "",
        text: Annotated[str, "Comment text."] = "",
        account_id: Annotated[str, "Optional connected account id when several LinkedIn accounts are connected."] = "",
    ) -> Annotated[dict, "Envelope: {ok, error, ret}."]:
        return await _run_provider_call(
            where="linkedin.comment_on_linkedin_post",
            operation="socialActions.comments.create",
            mutating=True,
            run=lambda: self._comment(post_urn=post_urn, text=text, account_id=account_id),
        )

    async def _comment(self, *, post_urn: str, text: str, account_id: str) -> dict[str, Any]:
        where = "linkedin.comment_on_linkedin_post"
        target = str(post_urn or "").strip()
        if not target:
            return _error_result(code="post_urn_required", message="LinkedIn post URN is required.", where=where)
        if not str(text or "").strip():
            return _error_result(code="text_required", message="Comment text is required.", where=where)
        credential = await self._credential(claim=LINKEDIN_POST_CLAIM, account_id=account_id, tool_name=where)
        if not credential.ok:
            return credential.error_envelope(where=where)
        actor_urn = await self._author_urn(credential)
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await rest_api.create_comment(
                client,
                access_token=credential.access_token,
                actor_urn=actor_urn,
                object_urn=target,
                text=str(text),
            )
        if response.status_code >= 400:
            failure = _linkedin_failure(
                response,
                operation="socialActions.comments.create",
                fallback="LinkedIn comment failed.",
                where=where,
                mutating=True,
            )
            if failure.credential_failure:
                return connected_account_auth_failure(credential, _auth_failure_message(failure))
            return failure.error_result(where=where)
        try:
            body = response.json()
        except Exception:
            body = {}
        comment_id = rest_api.created_urn_from_response(response)
        # Comments carry two independent identifier sources: the x-restli-id
        # header and the URN in the body. /rest/posts has only the header, so
        # its guard reads one field; this endpoint is unversioned /v2, where the
        # body carries the created object. The outcome is unknown only when
        # neither source produced anything.
        comment_urn = rest_api.comment_urn_from_body(body, comment_id=comment_id)
        if not comment_id and not comment_urn:
            return _error_result(
                code="linkedin_response_incomplete",
                message=(
                    "LinkedIn accepted the comment request but did not return its "
                    "identifier. The outcome is unknown; inspect the post before retrying."
                ),
                where=where,
                ret={
                    "provider": LINKEDIN_PROVIDER_ID,
                    "operation": "socialActions.comments.create",
                    "provider_status": int(response.status_code or 0),
                    "outcome_unknown": True,
                },
            )
        return _ok_ret_result(
            {
                "comment_id": comment_id,
                "comment_urn": comment_urn,
                "post_urn": target,
                "account_id": credential.account_id,
            }
        )

    # --- Mutations on published content ------------------------------------
    # LinkedIn's w_member_social scope covers create, modify, and delete of
    # posts, comments, and reactions; the org lane mirrors it for page posts.

    @kernel_function(
        name="update_linkedin_post_text",
        description=(
            "Edit the TEXT of a LinkedIn post published by the connected member (with "
            "as_organization, by the organization page). LinkedIn permits editing a post's "
            "commentary only; the attached card or media can never change. Markdown is "
            "stripped and the text is truncated to LinkedIn's 3000-character limit. Requires "
            "the linkedin:post claim (linkedin:org:post with as_organization). "
            "Returns {ok, error, ret}; ret={post_urn,updated,account_id}."
        ),
    )
    async def update_linkedin_post_text(
        self,
        post_urn: Annotated[str, "Post URN to edit, e.g. urn:li:share:7123456789 or urn:li:ugcPost:7123456789."] = "",
        text: Annotated[str, "New post body. Markdown is stripped; LinkedIn renders plain text only."] = "",
        account_id: Annotated[str, "Optional connected account id when several LinkedIn accounts are connected."] = "",
        as_organization: Annotated[bool, "Edit a post authored by the org-lane account's organization page."] = False,
    ) -> Annotated[dict, "Envelope: {ok, error, ret}."]:
        return await _run_provider_call(
            where="linkedin.update_linkedin_post_text",
            operation="posts.partialUpdate",
            mutating=True,
            run=lambda: self._update_post_text(
                post_urn=post_urn,
                text=text,
                account_id=account_id,
                as_organization=bool(as_organization),
            ),
        )

    async def _update_post_text(
        self, *, post_urn: str, text: str, account_id: str, as_organization: bool
    ) -> dict[str, Any]:
        where = "linkedin.update_linkedin_post_text"
        target = str(post_urn or "").strip()
        if not target:
            return _error_result(code="post_urn_required", message="LinkedIn post URN is required.", where=where)
        commentary = format_post_text(text or "")
        if not commentary.strip():
            return _error_result(code="text_required", message="LinkedIn post text is required.", where=where)
        claim = LINKEDIN_ORG_POST_CLAIM if as_organization else LINKEDIN_POST_CLAIM
        credential = await self._credential(claim=claim, account_id=account_id, tool_name=where)
        if not credential.ok:
            return credential.error_envelope(where=where)
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await rest_api.update_post_commentary(
                client,
                access_token=credential.access_token,
                api_version=linkedin_api_version(),
                post_urn=target,
                commentary=commentary,
            )
        if response.status_code >= 400:
            failure = _linkedin_failure(
                response,
                operation="posts.partialUpdate",
                fallback="LinkedIn post text could not be updated.",
                where=where,
                mutating=True,
            )
            if failure.credential_failure:
                return connected_account_auth_failure(credential, _auth_failure_message(failure))
            return failure.error_result(where=where)
        return _ok_ret_result(
            {
                "post_urn": target,
                "updated": True,
                "account_id": credential.account_id,
                "commentary_chars": len(commentary),
            }
        )

    @kernel_function(
        name="delete_linkedin_post",
        description=(
            "Delete a LinkedIn post published by the connected member (with as_organization, "
            "by the organization page). Deletion is PERMANENT: the post disappears with its "
            "comments and reactions. Idempotent — deleting an already-deleted post still "
            "succeeds. Requires the linkedin:post claim (linkedin:org:post with "
            "as_organization). Returns {ok, error, ret}; ret={post_urn,deleted,account_id}."
        ),
    )
    async def delete_linkedin_post(
        self,
        post_urn: Annotated[str, "Post URN to delete, e.g. urn:li:share:7123456789 or urn:li:ugcPost:7123456789."] = "",
        account_id: Annotated[str, "Optional connected account id when several LinkedIn accounts are connected."] = "",
        as_organization: Annotated[bool, "Delete a post authored by the org-lane account's organization page."] = False,
    ) -> Annotated[dict, "Envelope: {ok, error, ret}."]:
        return await _run_provider_call(
            where="linkedin.delete_linkedin_post",
            operation="posts.delete",
            mutating=True,
            run=lambda: self._delete_post(
                post_urn=post_urn,
                account_id=account_id,
                as_organization=bool(as_organization),
            ),
        )

    async def _delete_post(
        self, *, post_urn: str, account_id: str, as_organization: bool
    ) -> dict[str, Any]:
        where = "linkedin.delete_linkedin_post"
        target = str(post_urn or "").strip()
        if not target:
            return _error_result(code="post_urn_required", message="LinkedIn post URN is required.", where=where)
        claim = LINKEDIN_ORG_POST_CLAIM if as_organization else LINKEDIN_POST_CLAIM
        credential = await self._credential(claim=claim, account_id=account_id, tool_name=where)
        if not credential.ok:
            return credential.error_envelope(where=where)
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await rest_api.delete_post(
                client,
                access_token=credential.access_token,
                api_version=linkedin_api_version(),
                post_urn=target,
            )
        if response.status_code >= 400:
            failure = _linkedin_failure(
                response,
                operation="posts.delete",
                fallback="LinkedIn post could not be deleted.",
                where=where,
                mutating=True,
            )
            if failure.credential_failure:
                return connected_account_auth_failure(credential, _auth_failure_message(failure))
            return failure.error_result(where=where)
        return _ok_ret_result(
            {"post_urn": target, "deleted": True, "account_id": credential.account_id}
        )

    @kernel_function(
        name="delete_linkedin_comment",
        description=(
            "Delete a comment the connected member authored on a LinkedIn post. Deletion is "
            "permanent. comment_id is the value comment_on_linkedin_post returned. Requires "
            "the linkedin:post claim. "
            "Returns {ok, error, ret}; ret={post_urn,comment_id,deleted,account_id}."
        ),
    )
    async def delete_linkedin_comment(
        self,
        post_urn: Annotated[str, "The comment's post URN, e.g. urn:li:share:7123456789."] = "",
        comment_id: Annotated[str, "Comment id returned by comment_on_linkedin_post (not the full comment URN)."] = "",
        account_id: Annotated[str, "Optional connected account id when several LinkedIn accounts are connected."] = "",
    ) -> Annotated[dict, "Envelope: {ok, error, ret}."]:
        return await _run_provider_call(
            where="linkedin.delete_linkedin_comment",
            operation="socialActions.comments.delete",
            mutating=True,
            run=lambda: self._delete_comment(
                post_urn=post_urn, comment_id=comment_id, account_id=account_id
            ),
        )

    async def _delete_comment(
        self, *, post_urn: str, comment_id: str, account_id: str
    ) -> dict[str, Any]:
        where = "linkedin.delete_linkedin_comment"
        target = str(post_urn or "").strip()
        if not target:
            return _error_result(code="post_urn_required", message="LinkedIn post URN is required.", where=where)
        comment = str(comment_id or "").strip()
        if not comment:
            return _error_result(code="comment_id_required", message="LinkedIn comment id is required.", where=where)
        credential = await self._credential(claim=LINKEDIN_POST_CLAIM, account_id=account_id, tool_name=where)
        if not credential.ok:
            return credential.error_envelope(where=where)
        actor_urn = await self._author_urn(credential)
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await rest_api.delete_comment(
                client,
                access_token=credential.access_token,
                actor_urn=actor_urn,
                object_urn=target,
                comment_id=comment,
            )
        if response.status_code >= 400:
            failure = _linkedin_failure(
                response,
                operation="socialActions.comments.delete",
                fallback="LinkedIn comment could not be deleted.",
                where=where,
                mutating=True,
            )
            if failure.credential_failure:
                return connected_account_auth_failure(credential, _auth_failure_message(failure))
            return failure.error_result(where=where)
        return _ok_ret_result(
            {
                "post_urn": target,
                "comment_id": comment,
                "deleted": True,
                "account_id": credential.account_id,
            }
        )


    # --- Organization lane (Community Management API connector) -----------
    # The ONLY reads this integration has anywhere: the page's own posts,
    # comments, and reaction counts. Member content stays write-only.

    @kernel_function(
        name="post_linkedin_org_update",
        description=(
            "Publish a text post AS THE ORGANIZATION PAGE the connected org-lane LinkedIn account "
            "administers. Requires the user to connect the organization LinkedIn app with the "
            "linkedin:org:post claim in Connection Hub. Markdown is stripped; 3000-character limit. "
            "Returns {ok, error, ret}; ret={post_urn,permalink,account_id,author,image_count}."
        ),
    )
    async def post_linkedin_org_update(
        self,
        text: Annotated[str, "Post body. Markdown is stripped; LinkedIn renders plain text only."] = "",
        visibility: Annotated[str, "PUBLIC or CONNECTIONS. Defaults to PUBLIC."] = "PUBLIC",
        account_id: Annotated[str, "Optional connected account id when several LinkedIn accounts are connected."] = "",
    ) -> Annotated[dict, "Envelope: {ok, error, ret}."]:
        where = "linkedin.post_linkedin_org_update"
        return await _run_provider_call(
            where=where,
            operation="posts.create",
            mutating=True,
            run=lambda: self._publish_from_workspace(
                text=text,
                image_paths=(),
                alt_texts=(),
                account_id=account_id,
                visibility=str(visibility or "PUBLIC").strip().upper() or "PUBLIC",
                as_organization=True,
                where=where,
            ),
        )

    @kernel_function(
        name="list_linkedin_org_posts",
        description=(
            "List posts authored by the organization page of the connected org-lane LinkedIn "
            "account — the only post listing LinkedIn exposes to this integration. Requires the "
            "linkedin:org:read claim. Returns {ok, error, ret}; "
            "ret={posts:[{post_urn,permalink,commentary,published_at,...}],count,author}."
        ),
    )
    async def list_linkedin_org_posts(
        self,
        count: Annotated[int, "How many posts, newest first (1-100)."] = 10,
        start: Annotated[int, "Pagination offset."] = 0,
        account_id: Annotated[str, "Optional connected account id when several LinkedIn accounts are connected."] = "",
    ) -> Annotated[dict, "Envelope: {ok, error, ret}."]:
        return await _run_provider_call(
            where="linkedin.list_linkedin_org_posts",
            operation="posts.list",
            run=lambda: self._list_org_posts(count=count, start=start, account_id=account_id),
        )

    async def _list_org_posts(self, *, count: int, start: int, account_id: str) -> dict[str, Any]:
        where = "linkedin.list_linkedin_org_posts"
        credential = await self._credential(claim=LINKEDIN_ORG_READ_CLAIM, account_id=account_id, tool_name=where)
        if not credential.ok:
            return credential.error_envelope(where=where)
        author_urn = await self._org_author_urn(credential)
        if not author_urn:
            return _error_result(
                code="org_account_missing_organization",
                message=(
                    "The resolved LinkedIn account carries no organization. "
                    "Connect the organization-lane LinkedIn app in Connection Hub."
                ),
                where=where,
            )
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await rest_api.list_posts_by_author(
                client,
                access_token=credential.access_token,
                api_version=linkedin_api_version(),
                author_urn=author_urn,
                count=count,
                start=start,
            )
        if response.status_code >= 400:
            failure = _linkedin_failure(
                response,
                operation="posts.list",
                fallback="LinkedIn organization posts could not be listed.",
                where=where,
            )
            if failure.credential_failure:
                return connected_account_auth_failure(credential, _auth_failure_message(failure))
            return failure.error_result(where=where)
        try:
            body = response.json()
        except Exception:
            body = {}
        posts = rest_api.parse_posts_page(body)
        return _ok_ret_result(
            {
                "posts": posts,
                "count": len(posts),
                "author": author_urn,
                "account_id": credential.account_id,
            }
        )

    @kernel_function(
        name="read_linkedin_post_engagement",
        description=(
            "Read comment/reaction counts — and optionally the comments — of one post authored by "
            "the connected org-lane account's organization page. Requires the linkedin:org:read "
            "claim. post_urn is a urn:li:share:* or urn:li:ugcPost:* value. Returns {ok, error, ret}; "
            "ret={post_urn,like_count,comment_count,comments:[{comment_urn,actor,text,created_at}]}."
        ),
    )
    async def read_linkedin_post_engagement(
        self,
        post_urn: Annotated[str, "Target post URN, e.g. urn:li:share:7123456789."] = "",
        include_comments: Annotated[bool, "Also return the comment rows (default true)."] = True,
        comments_count: Annotated[int, "How many comments when included (1-100)."] = 25,
        account_id: Annotated[str, "Optional connected account id when several LinkedIn accounts are connected."] = "",
    ) -> Annotated[dict, "Envelope: {ok, error, ret}."]:
        return await _run_provider_call(
            where="linkedin.read_linkedin_post_engagement",
            operation="socialActions.read",
            run=lambda: self._read_post_engagement(
                post_urn=post_urn,
                include_comments=include_comments,
                comments_count=comments_count,
                account_id=account_id,
            ),
        )

    async def _read_post_engagement(
        self,
        *,
        post_urn: str,
        include_comments: bool,
        comments_count: int,
        account_id: str,
    ) -> dict[str, Any]:
        where = "linkedin.read_linkedin_post_engagement"
        target = str(post_urn or "").strip()
        if not target:
            return _error_result(code="post_urn_required", message="LinkedIn post URN is required.", where=where)
        credential = await self._credential(claim=LINKEDIN_ORG_READ_CLAIM, account_id=account_id, tool_name=where)
        if not credential.ok:
            return credential.error_envelope(where=where)
        async with httpx.AsyncClient(timeout=30.0) as client:
            summary_response = await rest_api.fetch_social_summary(
                client,
                access_token=credential.access_token,
                api_version=linkedin_api_version(),
                object_urn=target,
            )
            if summary_response.status_code >= 400:
                failure = _linkedin_failure(
                    summary_response,
                    operation="socialActions.read",
                    fallback="LinkedIn post engagement could not be read.",
                    where=where,
                )
                if failure.credential_failure:
                    return connected_account_auth_failure(credential, _auth_failure_message(failure))
                return failure.error_result(where=where)
            try:
                summary_body = summary_response.json()
            except Exception:
                summary_body = {}
            summary = rest_api.parse_social_summary(summary_body)
            comments: list[dict[str, Any]] = []
            if include_comments:
                comments_response = await rest_api.list_comments(
                    client,
                    access_token=credential.access_token,
                    api_version=linkedin_api_version(),
                    object_urn=target,
                    count=comments_count,
                )
                if comments_response.status_code >= 400:
                    failure = _linkedin_failure(
                        comments_response,
                        operation="socialActions.comments.list",
                        fallback="LinkedIn post comments could not be read.",
                        where=where,
                    )
                    if failure.credential_failure:
                        return connected_account_auth_failure(credential, _auth_failure_message(failure))
                    return failure.error_result(where=where)
                try:
                    comments_body = comments_response.json()
                except Exception:
                    comments_body = {}
                comments = rest_api.parse_comments_page(comments_body)
        return _ok_ret_result(
            {
                "post_urn": target,
                "like_count": summary.get("like_count", 0),
                "comment_count": summary.get("comment_count", 0),
                "comments": comments,
                "account_id": credential.account_id,
            }
        )


    # --- Poll / document / video posts -------------------------------------
    # The remaining creatable LinkedIn content shapes. Each resolves the
    # account like every other publish lane and shares the receipt handling.

    async def _resolve_author(
        self, *, claim: str, account_id: str, as_organization: bool, where: str
    ):
        """(credential, author_urn, error_result) for one publish call."""
        credential = await self._credential(claim=claim, account_id=account_id, tool_name=where)
        if not credential.ok:
            return None, "", credential.error_envelope(where=where)
        if not credential.access_token:
            return None, "", _error_result(
                code="credential_missing_access_token",
                message="Connected LinkedIn credential has no access token.",
                where=where,
            )
        if as_organization:
            author_urn = await self._org_author_urn(credential)
            if not author_urn:
                return None, "", _error_result(
                    code="org_account_missing_organization",
                    message=(
                        "The resolved LinkedIn account carries no organization. "
                        "Connect the organization-lane LinkedIn app in Connection Hub."
                    ),
                    where=where,
                )
            return credential, author_urn, None
        return credential, await self._author_urn(credential), None

    def _post_receipt(
        self,
        response: Any,
        *,
        credential: Any,
        author_urn: str,
        where: str,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Shared create-post receipt: failure mapping, outcome_unknown, ok ret."""
        if response.status_code >= 400:
            failure = _linkedin_failure(
                response,
                operation="posts.create",
                fallback="LinkedIn post failed.",
                where=where,
                mutating=True,
            )
            if failure.credential_failure:
                return connected_account_auth_failure(credential, _auth_failure_message(failure))
            return failure.error_result(where=where)
        post_urn = rest_api.created_urn_from_response(response)
        if not post_urn:
            return _error_result(
                code="linkedin_response_incomplete",
                message=(
                    "LinkedIn accepted the post request but did not return its "
                    "identifier. The outcome is unknown; search LinkedIn before retrying."
                ),
                where=where,
                ret={
                    "provider": LINKEDIN_PROVIDER_ID,
                    "operation": "posts.create",
                    "provider_status": int(response.status_code or 0),
                    "outcome_unknown": True,
                },
            )
        return _ok_ret_result(
            {
                "post_urn": post_urn,
                "permalink": rest_api.post_permalink(post_urn),
                "account_id": credential.account_id,
                "author": author_urn,
                **(extra or {}),
            }
        )

    @kernel_function(
        name="post_linkedin_poll",
        description=(
            "Publish a LinkedIn poll post: a question (max 140 chars) with 2-4 options (max 30 "
            "chars each), open for a fixed duration. Requires the linkedin:post claim. "
            "Returns {ok, error, ret}; ret={post_urn,permalink,account_id,question,option_count}."
        ),
    )
    async def post_linkedin_poll(
        self,
        text: Annotated[str, "Post body accompanying the poll."] = "",
        question: Annotated[str, "Poll question, max 140 characters."] = "",
        options: Annotated[list, "2-4 option strings, max 30 characters each."] = [],
        duration: Annotated[str, "ONE_DAY | THREE_DAYS | SEVEN_DAYS | FOURTEEN_DAYS."] = "SEVEN_DAYS",
        account_id: Annotated[str, "Optional connected account id when several are connected."] = "",
    ) -> Annotated[dict, "Envelope: {ok, error, ret}."]:
        return await self.publish_poll(
            text=text, question=question, options=list(options or []), duration=duration,
            account_id=account_id, where="linkedin.post_linkedin_poll",
        )

    @kernel_function(
        name="post_linkedin_document_update",
        description=(
            "Publish a LinkedIn post carrying one document (PDF, DOC/DOCX, PPT/PPTX; up to "
            "100 MB) from the current workspace, rendered as a swipeable document. A title is "
            "required. Requires the linkedin:post claim. Returns {ok, error, ret}; "
            "ret={post_urn,permalink,account_id,document_urn,title}."
        ),
    )
    async def post_linkedin_document_update(
        self,
        text: Annotated[str, "Post body. Markdown is stripped."] = "",
        file_path: Annotated[str, "conv:fi: reference or workspace-relative path of the document."] = "",
        title: Annotated[str, "Document title shown on the post (required)."] = "",
        account_id: Annotated[str, "Optional connected account id when several are connected."] = "",
    ) -> Annotated[dict, "Envelope: {ok, error, ret}."]:
        where = "linkedin.post_linkedin_document_update"
        file_obj, error = load_file_artifact(str(file_path or "").strip())
        if error is not None:
            return _error_result(
                code=str(error.get("code") or "file_unavailable"),
                message=str(error.get("message") or "Document could not be read."),
                where=where, ret=error,
            )
        return await self.publish_document(
            text=text, file=file_obj, title=title, account_id=account_id, where=where,
        )

    @kernel_function(
        name="post_linkedin_video_update",
        description=(
            "Publish a LinkedIn post carrying one MP4 video (75 KB - 500 MB, 3 s - 30 min) from "
            "the current workspace. LinkedIn processes the video asynchronously; the post "
            "publishes when processing completes. Requires the linkedin:post claim. "
            "Returns {ok, error, ret}; ret={post_urn,permalink,account_id,video_urn,processing}."
        ),
    )
    async def post_linkedin_video_update(
        self,
        text: Annotated[str, "Post body. Markdown is stripped."] = "",
        file_path: Annotated[str, "conv:fi: reference or workspace-relative path of the MP4."] = "",
        title: Annotated[str, "Optional video title."] = "",
        account_id: Annotated[str, "Optional connected account id when several are connected."] = "",
    ) -> Annotated[dict, "Envelope: {ok, error, ret}."]:
        where = "linkedin.post_linkedin_video_update"
        file_obj, error = load_file_artifact(str(file_path or "").strip())
        if error is not None:
            return _error_result(
                code=str(error.get("code") or "file_unavailable"),
                message=str(error.get("message") or "Video could not be read."),
                where=where, ret=error,
            )
        return await self.publish_video(
            text=text, file=file_obj, title=title, account_id=account_id, where=where,
        )

    async def publish_poll(
        self,
        *,
        text: str,
        question: str,
        options: Sequence[str],
        duration: str = "SEVEN_DAYS",
        account_id: str = "",
        visibility: str = "PUBLIC",
        as_organization: bool = False,
        where: str = "linkedin.publish_poll",
    ) -> dict[str, Any]:
        return await _run_provider_call(
            where=where,
            operation="posts.create",
            mutating=True,
            run=lambda: self._publish_poll(
                text=text, question=question, options=options, duration=duration,
                account_id=account_id, visibility=visibility,
                as_organization=as_organization, where=where,
            ),
        )

    async def _publish_poll(
        self, *, text, question, options, duration, account_id, visibility, as_organization, where
    ) -> dict[str, Any]:
        commentary = format_post_text(text or "")
        if not commentary.strip():
            return _error_result(code="text_required", message="LinkedIn post text is required.", where=where)
        try:
            poll = rest_api.build_poll_content(question=question, options=options, duration=duration)
        except rest_api.LinkedInPayloadError as exc:
            return _error_result(code="poll_invalid", message=str(exc), where=where)
        claim = LINKEDIN_ORG_POST_CLAIM if as_organization else LINKEDIN_POST_CLAIM
        credential, author_urn, error = await self._resolve_author(
            claim=claim, account_id=account_id, as_organization=as_organization, where=where
        )
        if error is not None:
            return error
        async with httpx.AsyncClient(timeout=60.0) as client:
            response = await rest_api.create_post(
                client,
                access_token=credential.access_token,
                api_version=linkedin_api_version(),
                author_urn=author_urn,
                commentary=commentary,
                poll=poll,
                visibility=str(visibility or "PUBLIC").upper() or "PUBLIC",
            )
        return self._post_receipt(
            response, credential=credential, author_urn=author_urn, where=where,
            extra={"question": poll["question"], "option_count": len(poll["options"])},
        )

    async def publish_document(
        self,
        *,
        text: str,
        file: dict[str, Any],
        title: str,
        account_id: str = "",
        visibility: str = "PUBLIC",
        as_organization: bool = False,
        where: str = "linkedin.publish_document",
    ) -> dict[str, Any]:
        return await _run_provider_call(
            where=where,
            operation="posts.create",
            mutating=True,
            run=lambda: self._publish_document(
                text=text, file=file, title=title, account_id=account_id,
                visibility=visibility, as_organization=as_organization, where=where,
            ),
        )

    async def _publish_document(
        self, *, text, file, title, account_id, visibility, as_organization, where
    ) -> dict[str, Any]:
        commentary = format_post_text(text or "")
        if not commentary.strip():
            return _error_result(code="text_required", message="LinkedIn post text is required.", where=where)
        if not str(title or "").strip():
            return _error_result(
                code="title_required",
                message="LinkedIn document posts require a title.",
                where=where,
            )
        file_obj = dict(file or {})
        error = validate_document(file_obj)
        if error is not None:
            return _error_result(
                code=str(error.get("code") or "document_unavailable"),
                message=str(error.get("message") or "Document could not be used."),
                where=where,
                ret=error,
            )
        claim = LINKEDIN_ORG_POST_CLAIM if as_organization else LINKEDIN_POST_CLAIM
        credential, author_urn, resolve_error = await self._resolve_author(
            claim=claim, account_id=account_id, as_organization=as_organization, where=where
        )
        if resolve_error is not None:
            return resolve_error
        async with httpx.AsyncClient(timeout=300.0) as client:
            init_response = await rest_api.initialize_document_upload(
                client,
                access_token=credential.access_token,
                api_version=linkedin_api_version(),
                owner_urn=author_urn,
            )
            if init_response.status_code >= 400:
                failure = _linkedin_failure(
                    init_response,
                    operation="documents.initializeUpload",
                    fallback="LinkedIn document upload could not be initialized.",
                    where=where,
                    stage="initialize_upload",
                )
                if failure.credential_failure:
                    return connected_account_auth_failure(credential, _auth_failure_message(failure))
                return failure.error_result(where=where)
            try:
                init = rest_api.parse_document_upload_init(init_response.json())
            except Exception:
                init = {}
            if not init.get("upload_url") or not init.get("document_urn"):
                return _error_result(
                    code="document_upload_init_incomplete",
                    message="LinkedIn did not return an upload URL and document URN.",
                    where=where,
                )
            upload_response = await rest_api.upload_image_bytes(
                client,
                upload_url=init["upload_url"],
                access_token=credential.access_token,
                data=file_obj["data"],
                content_type=file_obj["mime_type"],
            )
            if upload_response.status_code >= 400:
                failure = _linkedin_failure(
                    upload_response,
                    operation="documents.upload",
                    fallback="LinkedIn document upload failed.",
                    where=where,
                    stage="upload_bytes",
                )
                if failure.credential_failure:
                    return connected_account_auth_failure(credential, _auth_failure_message(failure))
                return failure.error_result(where=where)
            response = await rest_api.create_post(
                client,
                access_token=credential.access_token,
                api_version=linkedin_api_version(),
                author_urn=author_urn,
                commentary=commentary,
                media=rest_api.build_document_media(document_urn=init["document_urn"], title=title),
                visibility=str(visibility or "PUBLIC").upper() or "PUBLIC",
            )
        return self._post_receipt(
            response, credential=credential, author_urn=author_urn, where=where,
            extra={"document_urn": init["document_urn"], "title": str(title).strip()},
        )

    async def publish_video(
        self,
        *,
        text: str,
        file: dict[str, Any],
        title: str = "",
        account_id: str = "",
        visibility: str = "PUBLIC",
        as_organization: bool = False,
        where: str = "linkedin.publish_video",
    ) -> dict[str, Any]:
        return await _run_provider_call(
            where=where,
            operation="posts.create",
            mutating=True,
            run=lambda: self._publish_video(
                text=text, file=file, title=title, account_id=account_id,
                visibility=visibility, as_organization=as_organization, where=where,
            ),
        )

    async def _publish_video(
        self, *, text, file, title, account_id, visibility, as_organization, where
    ) -> dict[str, Any]:
        commentary = format_post_text(text or "")
        if not commentary.strip():
            return _error_result(code="text_required", message="LinkedIn post text is required.", where=where)
        file_obj = dict(file or {})
        error = validate_video(file_obj)
        if error is not None:
            return _error_result(
                code=str(error.get("code") or "video_unavailable"),
                message=str(error.get("message") or "Video could not be used."),
                where=where,
                ret=error,
            )
        claim = LINKEDIN_ORG_POST_CLAIM if as_organization else LINKEDIN_POST_CLAIM
        credential, author_urn, resolve_error = await self._resolve_author(
            claim=claim, account_id=account_id, as_organization=as_organization, where=where
        )
        if resolve_error is not None:
            return resolve_error
        data: bytes = file_obj["data"]
        async with httpx.AsyncClient(timeout=600.0) as client:
            init_response = await rest_api.initialize_video_upload(
                client,
                access_token=credential.access_token,
                api_version=linkedin_api_version(),
                owner_urn=author_urn,
                file_size_bytes=len(data),
            )
            if init_response.status_code >= 400:
                failure = _linkedin_failure(
                    init_response,
                    operation="videos.initializeUpload",
                    fallback="LinkedIn video upload could not be initialized.",
                    where=where,
                    stage="initialize_upload",
                )
                if failure.credential_failure:
                    return connected_account_auth_failure(credential, _auth_failure_message(failure))
                return failure.error_result(where=where)
            try:
                init = rest_api.parse_video_upload_init(init_response.json())
            except Exception:
                init = {}
            if not init.get("video_urn") or not init.get("upload_instructions"):
                return _error_result(
                    code="video_upload_init_incomplete",
                    message="LinkedIn did not return a video URN and upload instructions.",
                    where=where,
                )
            # Multipart by the byte ranges LinkedIn dictated; every part's ETag
            # feeds finalizeUpload, in instruction order.
            part_ids: list[str] = []
            for part in init["upload_instructions"]:
                chunk = data[part["first_byte"]: part["last_byte"] + 1]
                part_response = await rest_api.upload_video_part(
                    client, upload_url=part["upload_url"], data=chunk
                )
                if part_response.status_code >= 400:
                    failure = _linkedin_failure(
                        part_response,
                        operation="videos.uploadPart",
                        fallback="LinkedIn video part upload failed.",
                        where=where,
                        stage="upload_bytes",
                    )
                    return failure.error_result(where=where)
                etag = rest_api.etag_from_response(part_response)
                if not etag:
                    return _error_result(
                        code="video_part_missing_etag",
                        message="LinkedIn returned no ETag for an uploaded video part.",
                        where=where,
                    )
                part_ids.append(etag)
            finalize_response = await rest_api.finalize_video_upload(
                client,
                access_token=credential.access_token,
                api_version=linkedin_api_version(),
                video_urn=init["video_urn"],
                upload_token=init.get("upload_token") or "",
                uploaded_part_ids=part_ids,
            )
            if finalize_response.status_code >= 400:
                failure = _linkedin_failure(
                    finalize_response,
                    operation="videos.finalizeUpload",
                    fallback="LinkedIn video upload could not be finalized.",
                    where=where,
                    stage="finalize_upload",
                )
                return failure.error_result(where=where)
            response = await rest_api.create_post(
                client,
                access_token=credential.access_token,
                api_version=linkedin_api_version(),
                author_urn=author_urn,
                commentary=commentary,
                media=rest_api.build_video_media(video_urn=init["video_urn"], title=title),
                visibility=str(visibility or "PUBLIC").upper() or "PUBLIC",
            )
        return self._post_receipt(
            response, credential=credential, author_urn=author_urn, where=where,
            extra={
                "video_urn": init["video_urn"],
                "processing": (
                    "LinkedIn processes the video asynchronously; the post publishes "
                    "once processing completes."
                ),
            },
        )


def create_linkedin_plugin() -> LinkedInTools:
    return LinkedInTools()


__all__ = [
    "API_VERSION_PROP",
    "LINKEDIN_ORG_POST_CLAIM",
    "LINKEDIN_ORG_READ_CLAIM",
    "LINKEDIN_POST_CLAIM",
    "LINKEDIN_PROFILE_CLAIM",
    "LINKEDIN_PROVIDER_ID",
    "LinkedInTools",
    "bind_integrations",
    "bind_service",
    "connected_linkedin_accounts",
    "create_linkedin_plugin",
    "linkedin_api_version",
    "load_file_artifact",
    "load_image_artifact",
    "validate_document",
    "validate_video",
]
