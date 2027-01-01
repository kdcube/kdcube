# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Slack tools backed by Connection Hub connected accounts."""

from __future__ import annotations

import base64
import logging
import mimetypes
import pathlib
import re
from dataclasses import dataclass, replace
from typing import Annotated, Any
from urllib.parse import urlsplit

import httpx
import semantic_kernel as sk

try:
    from semantic_kernel.functions import kernel_function
except Exception:
    from semantic_kernel.utils.function_decorator import kernel_function

from kdcube_ai_app.apps.chat.sdk.integrations.connected_accounts import (
    ConnectedAccountCredential,
    connected_account_auth_failure,
    resolve_connected_account_claim,
    run_with_connected_account_retry,
)
from kdcube_ai_app.apps.chat.sdk.integrations.provider_errors import (
    ProviderFailure,
    log_provider_failure,
    provider_failure_from_exception,
    provider_failure_from_payload,
    provider_failure_from_response,
)
from kdcube_ai_app.apps.chat.sdk.runtime.harness.workspace import artifact_outdir_for, resolve_artifact_path
from kdcube_ai_app.apps.chat.sdk.runtime.harness.workspace.references import (
    ARTIFACT_NAMESPACE_FILES,
    build_physical_artifact_path,
    physical_path_to_logical_path,
    split_logical_artifact_ref,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.connector_app_resolution import resolve_connector_app_id


SLACK_PROVIDER_ID = "slack"
SLACK_SEARCH_CLAIM = "slack:search"
SLACK_POST_CLAIM = "slack:post"
SLACK_CHANNELS_CLAIM = "slack:channels"
SLACK_HISTORY_CLAIM = "slack:history"
SLACK_FILES_READ_CLAIM = "slack:files:read"
SLACK_FILES_WRITE_CLAIM = "slack:files:write"
SLACK_ASSISTANT_SEARCH_CLAIM = "slack:assistant:search"
SLACK_ASSISTANT_SEARCH_PUBLIC_CLAIM = "slack:assistant:search:public"   # public channels alone
SLACK_API = "https://slack.com/api"
MAX_SLACK_FILE_BYTES = 25 * 1024 * 1024
MAX_SLACK_TEXT_PREVIEW_CHARS = 12000

_SERVICE = None
_INTEGRATIONS: dict[str, Any] = {}
LOGGER = logging.getLogger(__name__)


def bind_service(svc: Any) -> None:
    global _SERVICE
    _SERVICE = svc


def bind_integrations(integrations: dict[str, Any] | None) -> None:
    global _INTEGRATIONS
    _INTEGRATIONS = dict(integrations or {})


def _ok_ret_result(ret: Any) -> dict[str, Any]:
    return {"ok": True, "error": None, "ret": ret}


def _error_result(*, code: str, message: str, where: str, ret: Any = None) -> dict[str, Any]:
    return {
        "ok": False,
        "error": {
            "code": code,
            "message": message,
            "where": where,
            "managed": True,
        },
        "ret": ret,
    }


def _slack_failure(
    response: httpx.Response,
    *,
    operation: str,
    fallback: str,
    where: str,
    stage: str = "",
    mutating: bool = False,
) -> ProviderFailure:
    failure = provider_failure_from_response(
        response,
        provider=SLACK_PROVIDER_ID,
        service="slack",
        operation=operation,
        fallback=fallback,
        stage=stage,
        mutating=mutating,
    )
    log_provider_failure(LOGGER, failure, where=where)
    return failure


def _slack_payload_failure(
    data: dict[str, Any],
    *,
    status_code: int,
    operation: str,
    fallback: str,
    where: str,
    stage: str = "",
    mutating: bool = False,
) -> ProviderFailure:
    failure = provider_failure_from_payload(
        data,
        provider_status=status_code,
        provider=SLACK_PROVIDER_ID,
        service="slack",
        operation=operation,
        fallback=fallback,
        stage=stage,
        mutating=mutating,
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
    try:
        return await run_with_connected_account_retry(
            globals(),
            where=where,
            run=run,
        )
    except httpx.HTTPError as exc:
        failure = provider_failure_from_exception(
            exc,
            provider=SLACK_PROVIDER_ID,
            service="slack",
            operation=operation,
            fallback="Slack did not return a response.",
            mutating=mutating,
        )
        log_provider_failure(LOGGER, failure, where=where, exc=exc)
        return failure.error_result(where=where)


# Live provider rejections return connected_account_auth_failure(credential,
# message) markers; run_with_connected_account_retry force-refreshes once,
# re-runs the tool body, and only then emits the reconnect envelope.


def _safe_segment(raw: str, *, fallback: str = "item") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(raw or "").strip()).strip(".-")
    return cleaned[:120] or fallback


def _safe_filename(raw: str, *, fallback: str = "slack-file.bin") -> str:
    cleaned = pathlib.PurePosixPath(str(raw or "").strip()).name
    cleaned = re.sub(r"[\x00-\x1f/\\]+", "-", cleaned).strip(". ")
    return cleaned[:180] or fallback


def _string_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value if str(item).strip()]
    return [str(value).strip()] if str(value).strip() else []


# Slack user ids (U... / enterprise W...) address a PERSON; conversations and
# the file APIs want a conversation id (C/G/D...). conversations.open turns a
# user id into that person's direct-conversation id — messaging yourself is
# opening the conversation with your own user id.
_SLACK_USER_ID_RE = re.compile(r"^[UW][A-Z0-9]{8,}$")


async def _open_direct_conversation(
    client: httpx.AsyncClient,
    access_token: str,
    user_id: str,
) -> tuple[str, dict[str, Any] | None]:
    """Resolve a Slack user id to its direct-conversation channel id (D...).

    Returns ``(channel_id, None)`` on success, ``("", error_data)`` otherwise.
    """
    response = await client.post(
        f"{SLACK_API}/conversations.open",
        headers={"Authorization": f"Bearer {access_token}"},
        data={"users": user_id},
    )
    try:
        data = response.json()
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    channel_id = str((data.get("channel") or {}).get("id") or "").strip()
    if response.status_code >= 400 or not data.get("ok") or not channel_id:
        data.setdefault("status_code", response.status_code)
        return "", data
    return channel_id, None


_SLACK_ID_OF_A_CHANNEL = re.compile(r"[CG][A-Z0-9]{1,40}")


def _json_of(response: httpx.Response) -> dict[str, Any]:
    try:
        said = response.json()
    except ValueError:
        return {}
    return said if isinstance(said, dict) else {}


def _without_an_answer(answer: dict[str, Any]) -> dict[str, Any]:
    """What went to Slack and got no answer at all may stand there: the words say so, and nobody is told to try again."""
    about = answer.get("ret") if isinstance(answer, dict) else None
    if isinstance(about, dict) and about.get("outcome_unknown"):
        return {**answer, "error": {**answer["error"], "message": _NOT_KNOWN_SAID}, "ret": {**about, "retryable": False}}
    return answer


def _says(answer: dict[str, Any], *codes: str) -> bool:
    """Whether Slack refused with one of these words of its own."""
    return any(code in str(answer.get("error") or "") for code in codes)


def _found_in_a_channel(about: Any, private: bool) -> bool:
    """Of a search result. Without Slack's own word that it isn't between people, or isn't private, it is left out."""
    return (isinstance(about, dict) and bool(_SLACK_ID_OF_A_CHANNEL.fullmatch(str(about.get("id") or "")))
            and about.get("is_mpim") is False and not about.get("is_im") and (private or about.get("is_private") is False))


def _at_slack(address: str) -> bool:
    try:
        parts = urlsplit(address)
        return parts.scheme == "https" and (parts.hostname or "").endswith(".slack.com") and parts.port in (None, 443)
    except ValueError:
        return False


# An id of a conversation that can be a channel, and a channel's name. A name has no capital letter: an id behind "#" does.
# "mpdm-" is how Slack names a conversation between several people.
_SLACK_CHANNEL_ID_RE = re.compile(r"[CG][A-Z0-9]{8,}")
_SLACK_CHANNEL_NAME_RE = re.compile(r"#(?!mpdm-)[^\s#@<>&,:/\\]{1,80}")
_CHANNEL_PAGES, _CHANNELS_A_PAGE = 20, 999
# Slack says of these that some of it may have happened.
_NOT_KNOWN = frozenset({"fatal_error", "internal_error", "request_timeout", "service_unavailable"})


@dataclass(frozen=True)
class SlackPostRules:
    """What an app allows a post to do. The defaults change nothing.

    An app sets them in code (``SlackTools.post_message``). They are no parameters of the tool a model calls, so a model can
    neither see nor lift them.

    channels_only  post only into a channel of the workspace, named as #name; never into a conversation between people, nor
                   into a channel shared with another company. Its id is found, and the post goes to that id. Without a clear
                   answer from Slack nothing is posted.
    plain_text     the text is shown as written: it notifies nobody by a mention, hides no address behind other words, and a
                   sign such as * or _ stays a sign.
    link_previews  False: Slack adds no preview of a link.
    sender_note    a last line below the text, such as who or what wrote it.
    """

    channels_only: bool = False
    plain_text: bool = False
    link_previews: bool = True
    sender_note: str = ""


def _as_letters(text: str) -> str:
    """Slack reads ``<!channel>``, ``<@person>`` and ``<address|other words>`` as commands: here they are letters."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _post_body(text: str, rules: SlackPostRules) -> dict[str, Any]:
    note = " ".join(rules.sender_note.split())
    said = _as_letters(text) if rules.plain_text else text
    body: dict[str, Any] = {"text": f"{said}\n\n{_as_letters(note)}" if note else said}
    if rules.plain_text:
        body.update(parse="none", link_names=False, mrkdwn=False)
    if not rules.link_previews:
        body.update(unfurl_links=False, unfurl_media=False)
    return body


_NOT_KNOWN_SAID = "It isn't known whether the message arrived. Don't post it again; look in Slack first."


def _not_known(failure: ProviderFailure) -> ProviderFailure:
    return replace(failure, message=_NOT_KNOWN_SAID, retryable=False, outcome_unknown=True)


def _channel_name(value: Any) -> str:
    """The name in ``#name``; "" for an id, a person, or a name with signs nobody sees."""
    value = str(value or "").strip()
    return value[1:] if _SLACK_CHANNEL_NAME_RE.fullmatch(value) and value == value.lower() and value.isprintable() else ""


class _NoChannel(Exception):
    """No channel to post into. ``answer`` is what the caller gets."""

    def __init__(self, answer: dict[str, Any]) -> None:
        super().__init__("no channel")
        self.answer = answer


def _no_channel(code: str, message: str, *, where: str) -> _NoChannel:
    return _NoChannel(_error_result(code=code, message=f"{message} Nothing was posted.", where=where))


async def _ask_slack(client: httpx.AsyncClient, credential: ConnectedAccountCredential, method: str, sent: dict[str, Any], *,
                     where: str) -> dict[str, Any]:
    """Slack's answer to a question before a post. Without a clear one nothing is posted, and the answer says so."""
    try:
        response = await client.post(f"{SLACK_API}/{method}", data=sent,
                                     headers={"Authorization": f"Bearer {credential.access_token}"})
    except httpx.HTTPError as exc:
        LOGGER.warning("[slack] no answer before a post method=%s error=%s", method, type(exc).__name__)
        raise _no_channel("channel_not_read", "Slack didn't answer what this channel is.", where=where) from exc
    try:
        data = response.json()
    except Exception:
        data = {}
    data = data if isinstance(data, dict) else {}
    if response.status_code < 400 and data.get("ok") is True:
        return data
    if data.get("error") == "missing_scope":   # a refreshed token wouldn't change that
        raise _no_channel("channel_lookup_not_allowed", "This Slack account can't look up channels: it was linked without that right.",
                          where=where)
    failure = _slack_payload_failure(data, status_code=response.status_code, operation=method, where=where, stage="resolve_channel",
                                     fallback="Slack didn't say what this channel is. Nothing was posted.")
    if failure.credential_failure:
        raise _NoChannel(connected_account_auth_failure(credential, _auth_failure_message(failure)))
    raise _NoChannel(failure.error_result(where=where))


def _own_channel(about: Any, *, where: str) -> dict[str, Any]:
    """The channel, when Slack says clearly that it is one of this workspace alone and in use."""
    about = about if isinstance(about, dict) else {}
    if (not _SLACK_CHANNEL_ID_RE.fullmatch(str(about.get("id") or "")) or not isinstance(about.get("is_ext_shared"), bool)
            or any(about.get(mark) is not False for mark in ("is_im", "is_mpim", "is_archived"))):
        raise _no_channel("channel_invalid", "That is no channel in use.", where=where)
    if about["is_ext_shared"] or about.get("is_pending_ext_shared"):
        raise _no_channel("channel_shared_outside", "This channel is shared with another company.", where=where)
    return about


async def _find_channel(client: httpx.AsyncClient, credential: ConnectedAccountCredential, name: str, *, where: str) -> dict[str, Any]:
    cursor = ""
    for _ in range(_CHANNEL_PAGES):
        data = await _ask_slack(client, credential, "conversations.list", {
            "types": "public_channel,private_channel", "exclude_archived": "true", "limit": _CHANNELS_A_PAGE,
            **({"cursor": cursor} if cursor else {})}, where=where)
        listed = data.get("channels") if isinstance(data.get("channels"), list) else []
        found = [one for one in listed if isinstance(one, dict) and one.get("name") == name]
        if len(found) > 1:
            raise _no_channel("channel_not_clear", f"Several channels are named #{name}.", where=where)
        if found:
            return _own_channel(found[0], where=where)
        about = data.get("response_metadata")
        cursor = str(about.get("next_cursor") or "") if isinstance(about, dict) else ""
        if not cursor:
            raise _no_channel("channel_not_found", f"This account sees no channel #{name}.", where=where)
    raise _no_channel("channel_not_found", f"#{name} isn't among the first {_CHANNEL_PAGES * _CHANNELS_A_PAGE} channels.", where=where)


async def _still_channel(client: httpx.AsyncClient, credential: ConnectedAccountCredential, name: str, channel_id: str, *,
                         where: str) -> dict[str, Any]:
    """The channel somebody said yes to, when it still carries the name they saw."""
    data = await _ask_slack(client, credential, "conversations.info", {"channel": channel_id}, where=where)
    about = _own_channel(data.get("channel"), where=where)
    if about["id"] != channel_id or about.get("name") != name:
        raise _no_channel("channel_changed", f"#{name} is another channel now.", where=where)
    return about


def _bool_param(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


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


def _load_upload_file(file_path: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    artifact_root, _turn_id = _current_artifact_context()
    if artifact_root is None:
        return None, {
            "code": "artifact_workspace_unavailable",
            "message": "Current ReAct artifact workspace is unavailable; cannot upload local files.",
        }
    resolved = _resolve_input_artifact(file_path, artifact_root)
    if resolved is None or not resolved.exists() or not resolved.is_file():
        return None, {
            "code": "file_not_found",
            "message": "Slack upload file path was not found in the current artifact workspace.",
            "path": file_path,
        }
    data = resolved.read_bytes()
    if len(data) > MAX_SLACK_FILE_BYTES:
        return None, {
            "code": "file_too_large",
            "message": f"Slack upload file is larger than the configured limit of {MAX_SLACK_FILE_BYTES} bytes.",
            "path": file_path,
            "size_bytes": len(data),
        }
    filename = _safe_filename(resolved.name)
    return {
        "filename": filename,
        "mime_type": mimetypes.guess_type(filename)[0] or "application/octet-stream",
        "data": data,
        "source_path": file_path,
        "size_bytes": len(data),
    }, None


def _compact_file(file_obj: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(file_obj.get("id") or ""),
        "name": str(file_obj.get("name") or ""),
        "title": str(file_obj.get("title") or ""),
        "mimetype": str(file_obj.get("mimetype") or ""),
        "filetype": str(file_obj.get("filetype") or ""),
        "pretty_type": str(file_obj.get("pretty_type") or ""),
        "size": int(file_obj.get("size") or 0),
        "user": str(file_obj.get("user") or ""),
        "created": file_obj.get("created"),
        "timestamp": file_obj.get("timestamp"),
        "url_private": str(file_obj.get("url_private") or ""),
        "url_private_download": str(file_obj.get("url_private_download") or ""),
        "permalink": str(file_obj.get("permalink") or ""),
        "is_external": bool(file_obj.get("is_external")),
        "channels": list(file_obj.get("channels") or []),
        "groups": list(file_obj.get("groups") or []),
        "ims": list(file_obj.get("ims") or []),
    }


def _compact_message(item: dict[str, Any]) -> dict[str, Any]:
    files = [_compact_file(file_obj) for file_obj in (item.get("files") or []) if isinstance(file_obj, dict)]
    return {
        "type": str(item.get("type") or ""),
        "subtype": str(item.get("subtype") or ""),
        "user": str(item.get("user") or ""),
        "username": str(item.get("username") or ""),
        "bot_id": str(item.get("bot_id") or ""),
        "text": str(item.get("text") or ""),
        "timestamp": str(item.get("ts") or ""),
        "thread_ts": str(item.get("thread_ts") or ""),
        "reply_count": item.get("reply_count"),
        "files": files,
        "file_count": len(files),
    }


async def _download_file_to_artifact(
    *,
    client: httpx.AsyncClient,
    token: str,
    file_obj: dict[str, Any],
    credential: ConnectedAccountCredential,
    max_bytes: int,
) -> dict[str, Any]:
    artifact_root, turn_id = _current_artifact_context()
    if artifact_root is None or not turn_id:
        return _error_result(
            code="artifact_workspace_unavailable",
            message="Current ReAct turn id or artifact workspace is unavailable.",
            where="slack.download_slack_file",
        )
    download_url = str(file_obj.get("url_private_download") or file_obj.get("url_private") or "").strip()
    if not download_url:
        return _error_result(
            code="slack_file_not_downloadable",
            message="Slack file does not expose a private download URL for this token.",
            where="slack.download_slack_file",
            ret={"file": _compact_file(file_obj)},
        )
    response = await client.get(download_url, headers={"Authorization": f"Bearer {token}"})
    if response.status_code >= 400:
        failure = _slack_failure(
            response,
            operation="download_file",
            fallback=f"Slack file download failed with HTTP {response.status_code}.",
            where="slack.download_slack_file",
        )
        if failure.credential_failure:
            return connected_account_auth_failure(
                credential,
                _auth_failure_message(failure),
            )
        return failure.error_result(where="slack.download_slack_file")
    data = response.content or b""
    if len(data) > max_bytes:
        return _error_result(
            code="slack_file_too_large",
            message=f"Slack file is larger than the configured limit of {max_bytes} bytes.",
            where="slack.download_slack_file",
            ret={"file": _compact_file(file_obj), "size_bytes": len(data)},
        )
    filename = _safe_filename(str(file_obj.get("name") or file_obj.get("title") or file_obj.get("id") or "slack-file.bin"))
    account_key = _safe_segment(str(credential.account_id or "slack"), fallback="slack")
    file_key = _safe_segment(str(file_obj.get("id") or "file"), fallback="file")
    rel = pathlib.PurePosixPath("slack-files") / account_key / file_key / filename
    physical = build_physical_artifact_path(turn_id=turn_id, namespace=ARTIFACT_NAMESPACE_FILES, relpath=rel.as_posix())
    target = resolve_artifact_path(artifact_root, physical, prefer_existing=False)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    logical = physical_path_to_logical_path(physical)
    mime_type = str(file_obj.get("mimetype") or mimetypes.guess_type(filename)[0] or "application/octet-stream")
    text_preview = ""
    if mime_type.startswith("text/") or filename.endswith((".txt", ".md", ".csv", ".json", ".log")):
        text_preview = data[:MAX_SLACK_TEXT_PREVIEW_CHARS].decode("utf-8", errors="replace")
    return _ok_ret_result(
        {
            "file": _compact_file(file_obj),
            "artifact_path": logical,
            "logical_path": logical,
            "path": physical,
            "physical_path": physical,
            "filename": filename,
            "mime": mime_type,
            "mime_type": mime_type,
            "size": len(data),
            "size_bytes": len(data),
            "text_preview": text_preview,
            "account_id": credential.account_id,
        }
    )


class SlackTools:
    async def _credential(
        self,
        *,
        claim: str,
        tool_name: str,
        account_id: str = "",
    ) -> ConnectedAccountCredential:
        return await resolve_connected_account_claim(
            globals(),
            provider_id=SLACK_PROVIDER_ID,
            connector_app_id=resolve_connector_app_id(SLACK_PROVIDER_ID),
            claim=claim,
            account_id=account_id,
            tool_name=tool_name,
        )

    async def _call_json(
        self,
        *,
        credential: ConnectedAccountCredential,
        method: str,
        http_method: str = "GET",
        params: dict[str, Any] | None = None,
        json_payload: dict[str, Any] | None = None,
        where: str,
        mutating: bool = False,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        async with httpx.AsyncClient(timeout=30.0) as client:
            if http_method.upper() == "POST":
                response = await client.post(
                    f"{SLACK_API}/{method}",
                    headers={"Authorization": f"Bearer {credential.access_token}"},
                    json=json_payload,
                    params=params,
                )
            else:
                response = await client.get(
                    f"{SLACK_API}/{method}",
                    headers={"Authorization": f"Bearer {credential.access_token}"},
                    params=params,
                )
        try:
            data = response.json()
        except Exception:
            data = {}
        if response.status_code >= 400 or not (isinstance(data, dict) and data.get("ok")):
            failure = _slack_failure(
                response,
                operation=method,
                fallback=f"Slack {method} failed.",
                where=where,
                mutating=mutating,
            )
            if failure.credential_failure:
                return None, connected_account_auth_failure(
                    credential,
                    _auth_failure_message(failure),
                )
            return None, failure.error_result(where=where)
        return data if isinstance(data, dict) else {}, None

    @kernel_function(
        name="search_slack",
        description=(
            "Search Slack messages visible to the current user's connected Slack account. "
            "Requires the user to connect Slack with the slack:search claim in Connection Hub. "
            "Returns {ok, error, ret}; ret contains matching messages."
        ),
    )
    async def search_slack(
        self,
        query: Annotated[str, "Slack search query."] = "",
        count: Annotated[int, "Maximum results to return, 1-20.", {"min": 1, "max": 20}] = 10,
        cursor: Annotated[str, "Optional Slack pagination cursor returned by the previous search."] = "",
        account_id: Annotated[str, "Optional connected account id when the user has several Slack workspaces/accounts."] = "",
    ) -> Annotated[dict, "Envelope: {ok, error, ret}."]:
        return await _run_provider_call(
            where="slack.search_slack",
            operation="search.messages",
            run=lambda: self._search_slack(
                query=query,
                count=count,
                cursor=cursor,
                account_id=account_id,
            ),
        )

    async def search_channels(self, *, query: str, count: int = 10, account_id: str = "", private: bool = False) -> dict[str, Any]:
        """``search_slack`` without what stands in direct and group messages, and without ``private`` in private channels.
        Nothing says that something was left out: whoever writes the words of a search could guess from it what stands there."""
        return await _run_provider_call(
            where="slack.search_channels", operation="search.messages",
            run=lambda: self._search_slack(query=query, count=count, cursor="", account_id=account_id, channels_only=True,
                                           private=private))

    async def _search_slack(
        self,
        *,
        query: str,
        count: int,
        cursor: str,
        account_id: str,
        channels_only: bool = False,
        private: bool = False,
    ) -> dict[str, Any]:
        if not str(query or "").strip():
            return _error_result(
                code="query_required",
                message="Slack search query is required.",
                where="slack.search_slack",
            )
        credential = await self._credential(claim=SLACK_SEARCH_CLAIM, account_id=account_id, tool_name="slack.search_slack")
        if not credential.ok:
            return credential.error_envelope(where="slack.search_slack")
        if not credential.access_token:
            return _error_result(
                code="credential_missing_access_token",
                message="Connected Slack credential has no access token.",
                where="slack.search_slack",
            )
        limit = max(1, min(int(count or 10), 20))
        params: dict[str, Any] = {"query": query, "count": 100 if channels_only else limit}   # 100: the most Slack gives at once
        if str(cursor or "").strip():
            params["cursor"] = str(cursor).strip()
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.get(
                f"{SLACK_API}/search.messages",
                headers={"Authorization": f"Bearer {credential.access_token}"},
                params=params,
            )
        try:
            data = response.json()
        except Exception:
            data = {}
        if response.status_code >= 400 or not (isinstance(data, dict) and data.get("ok")):
            failure = _slack_failure(
                response,
                operation="search.messages",
                fallback="Slack search failed.",
                where="slack.search_slack",
            )
            if failure.credential_failure:
                return connected_account_auth_failure(
                    credential,
                    _auth_failure_message(failure),
                )
            return failure.error_result(where="slack.search_slack")
        messages = data.get("messages") if isinstance(data, dict) else {}
        matches = messages.get("matches") if isinstance(messages, dict) else []
        if channels_only:
            matches = [item for item in matches or [] if isinstance(item, dict) and _found_in_a_channel(item.get("channel"), private)][:limit]
        rows: list[dict[str, Any]] = []
        for item in matches or []:
            if not isinstance(item, dict):
                continue
            rows.append(
                {
                    "channel_id": str(item.get("channel", {}).get("id") if isinstance(item.get("channel"), dict) else item.get("channel") or ""),
                    "channel_name": str(item.get("channel", {}).get("name") if isinstance(item.get("channel"), dict) else ""),
                    "user": str(item.get("user") or item.get("username") or ""),
                    "text": str(item.get("text") or ""),
                    "permalink": str(item.get("permalink") or ""),
                    "timestamp": str(item.get("ts") or ""),
                }
            )
        pagination = messages.get("pagination") if isinstance(messages, dict) else {}
        response_metadata = data.get("response_metadata") if isinstance(data, dict) else {}
        return _ok_ret_result({
            "messages": rows,
            "count": len(rows),
            "next_cursor": "" if channels_only else str(
                ((response_metadata or {}).get("next_cursor") if isinstance(response_metadata, dict) else "")
                or ((pagination or {}).get("next_cursor") if isinstance(pagination, dict) else "")
                or ""
            ),
            "account_id": credential.account_id,
        })

    @kernel_function(
        name="list_slack_channels",
        description=(
            "List Slack channels/conversations visible to the current user's connected Slack account. "
            "Requires slack:channels in Connection Hub."
        ),
    )
    async def list_slack_channels(
        self,
        types: Annotated[str, "Comma-separated Slack conversation types: public_channel,private_channel,mpim,im."] = "public_channel,private_channel",
        limit: Annotated[int, "Maximum channels to return, 1-200.", {"min": 1, "max": 200}] = 100,
        cursor: Annotated[str, "Optional Slack pagination cursor."] = "",
        exclude_archived: Annotated[bool, "Whether to exclude archived conversations."] = True,
        account_id: Annotated[str, "Optional connected account id when the user has several Slack workspaces/accounts."] = "",
    ) -> Annotated[dict, "Envelope: {ok, error, ret}."]:
        return await _run_provider_call(
            where="slack.list_slack_channels",
            operation="conversations.list",
            run=lambda: self._list_slack_channels(
                types=types,
                limit=limit,
                cursor=cursor,
                exclude_archived=exclude_archived,
                account_id=account_id,
            ),
        )

    async def _list_slack_channels(
        self,
        *,
        types: str,
        limit: int,
        cursor: str,
        exclude_archived: bool,
        account_id: str,
    ) -> dict[str, Any]:
        credential = await self._credential(claim=SLACK_CHANNELS_CLAIM, account_id=account_id, tool_name="slack.list_slack_channels")
        if not credential.ok:
            return credential.error_envelope(where="slack.list_slack_channels")
        if not credential.access_token:
            return _error_result(
                code="credential_missing_access_token",
                message="Connected Slack credential has no access token.",
                where="slack.list_slack_channels",
            )
        params: dict[str, Any] = {
            "types": ",".join(_string_list(types)) or "public_channel,private_channel",
            "limit": max(1, min(int(limit or 100), 200)),
            "exclude_archived": "true" if _bool_param(exclude_archived) else "false",
        }
        if str(cursor or "").strip():
            params["cursor"] = str(cursor).strip()
        data, error = await self._call_json(
            credential=credential,
            method="conversations.list",
            params=params,
            where="slack.list_slack_channels",
        )
        if error:
            return error
        channels = []
        for item in (data or {}).get("channels") or []:
            if not isinstance(item, dict):
                continue
            channels.append(
                {
                    "id": str(item.get("id") or ""),
                    "name": str(item.get("name") or item.get("user") or ""),
                    "is_channel": bool(item.get("is_channel")),
                    "is_group": bool(item.get("is_group")),
                    "is_im": bool(item.get("is_im")),
                    "is_mpim": bool(item.get("is_mpim")),
                    "is_private": bool(item.get("is_private")),
                    "is_archived": bool(item.get("is_archived")),
                    "is_member": bool(item.get("is_member")),
                    "num_members": item.get("num_members"),
                    "topic": (item.get("topic") or {}).get("value") if isinstance(item.get("topic"), dict) else "",
                    "purpose": (item.get("purpose") or {}).get("value") if isinstance(item.get("purpose"), dict) else "",
                }
            )
        response_metadata = (data or {}).get("response_metadata") if isinstance((data or {}).get("response_metadata"), dict) else {}
        return _ok_ret_result(
            {
                "channels": channels,
                "count": len(channels),
                "next_cursor": str((response_metadata or {}).get("next_cursor") or ""),
                "account_id": credential.account_id,
            }
        )

    @kernel_function(
        name="read_slack_channel_history",
        description=(
            "Read Slack conversation history for a channel/conversation id visible to the current user's connected Slack account. "
            "Requires slack:history in Connection Hub."
        ),
    )
    async def read_slack_channel_history(
        self,
        channel: Annotated[str, "Slack channel/conversation id."] = "",
        limit: Annotated[int, "Maximum messages to return, 1-100.", {"min": 1, "max": 100}] = 20,
        cursor: Annotated[str, "Optional Slack pagination cursor."] = "",
        oldest: Annotated[str, "Optional oldest Slack timestamp."] = "",
        latest: Annotated[str, "Optional latest Slack timestamp."] = "",
        inclusive: Annotated[bool, "Whether oldest/latest bounds are inclusive."] = False,
        account_id: Annotated[str, "Optional connected account id when the user has several Slack workspaces/accounts."] = "",
    ) -> Annotated[dict, "Envelope: {ok, error, ret}."]:
        return await _run_provider_call(
            where="slack.read_slack_channel_history",
            operation="conversations.history",
            run=lambda: self._read_slack_channel_history(
                channel=channel,
                limit=limit,
                cursor=cursor,
                oldest=oldest,
                latest=latest,
                inclusive=inclusive,
                account_id=account_id,
            ),
        )

    async def _read_slack_channel_history(
        self,
        *,
        channel: str,
        limit: int,
        cursor: str,
        oldest: str,
        latest: str,
        inclusive: bool,
        account_id: str,
    ) -> dict[str, Any]:
        if not str(channel or "").strip():
            return _error_result(code="channel_required", message="Slack channel id is required.", where="slack.read_slack_channel_history")
        credential = await self._credential(claim=SLACK_HISTORY_CLAIM, account_id=account_id, tool_name="slack.read_slack_channel_history")
        if not credential.ok:
            return credential.error_envelope(where="slack.read_slack_channel_history")
        if not credential.access_token:
            return _error_result(
                code="credential_missing_access_token",
                message="Connected Slack credential has no access token.",
                where="slack.read_slack_channel_history",
            )
        params: dict[str, Any] = {
            "channel": str(channel).strip(),
            "limit": max(1, min(int(limit or 20), 100)),
            "inclusive": "true" if _bool_param(inclusive) else "false",
        }
        for key, value in {"cursor": cursor, "oldest": oldest, "latest": latest}.items():
            if str(value or "").strip():
                params[key] = str(value).strip()
        data, error = await self._call_json(
            credential=credential,
            method="conversations.history",
            params=params,
            where="slack.read_slack_channel_history",
        )
        if error:
            return error
        messages = [_compact_message(item) for item in (data or {}).get("messages") or [] if isinstance(item, dict)]
        response_metadata = (data or {}).get("response_metadata") if isinstance((data or {}).get("response_metadata"), dict) else {}
        return _ok_ret_result(
            {
                "channel": str(channel).strip(),
                "messages": messages,
                "count": len(messages),
                "has_more": bool((data or {}).get("has_more")),
                "next_cursor": str((response_metadata or {}).get("next_cursor") or ""),
                "account_id": credential.account_id,
            }
        )

    async def list_channels(self, *, limit: int = 100, cursor: str = "", account_id: str = "", private: bool = False) -> dict[str, Any]:
        """The channels this account sees, with ``private`` also private ones it is in; never a direct or group conversation."""
        answer = await self.list_slack_channels(
            types="public_channel,private_channel" if private else "public_channel", limit=limit, cursor=cursor, account_id=account_id)
        if not answer.get("ok"):
            return answer
        kept = [{key: one[key] for key in ("id", "name", "is_private", "is_member", "num_members", "topic", "purpose")}
                for one in answer["ret"]["channels"]
                if not one["is_im"] and not one["is_mpim"] and (private or not one["is_private"])]
        return {**answer, "ret": {**answer["ret"], "channels": kept, "count": len(kept)}}

    async def read_channel(self, *, channel: str, limit: int = 20, cursor: str = "", oldest: str = "", latest: str = "",
                           account_id: str = "", private: bool = False) -> dict[str, Any]:
        """A channel's messages, newest first. Slack is asked first what the id is: a conversation between people is refused, and
        without ``private`` a private channel too."""
        where = "slack.read_channel"
        return await _run_provider_call(
            where=where, operation="conversations.history",
            run=lambda: self._read_channel(where, channel=channel, limit=limit, cursor=cursor, oldest=oldest, latest=latest,
                                           account_id=account_id, private=private))

    async def _read_channel(self, where: str, *, channel: str, account_id: str, private: bool, **asked: Any) -> dict[str, Any]:
        wanted = str(channel or "").strip()
        if not _SLACK_ID_OF_A_CHANNEL.fullmatch(wanted):
            return _error_result(code="channel_invalid", message="Name the channel by the id the list of channels gives.", where=where)
        credential = await self._credential(claim=SLACK_CHANNELS_CLAIM, account_id=account_id, tool_name=where)
        if not credential.ok:
            return credential.error_envelope(where=where)
        if not credential.access_token:
            return _error_result(code="credential_missing_access_token", message="Connected Slack credential has no access token.",
                                 where=where)
        data, error = await self._call_json(credential=credential, method="conversations.info", params={"channel": wanted}, where=where)
        # One answer for all of these: whether an id exists between people, or in a private channel, is said to nobody.
        unread = _error_result(code="channel_not_read", message="Slack has no channel with this id that is read for you here. "
                               "Direct messages, group messages and some private channels aren't.", where=where)
        if error:
            return unread if _says(error, "channel_not_found") else error
        about = (data or {}).get("channel")
        if not isinstance(about, dict) or about.get("id") != wanted or any(about.get(mark) is not False for mark in ("is_im", "is_mpim")):
            return unread
        if not private and about.get("is_private") is not False:
            return unread
        answer = await self._read_slack_channel_history(channel=wanted, inclusive=False, account_id=credential.account_id, **asked)
        if not answer.get("ok"):
            return answer
        # Slack says of a file also in which conversations between people it stands.
        messages = [{**one, "files": [{key: file[key] for key in ("id", "name", "mimetype", "size")} for file in one["files"]]}
                    if one.get("files") else one for one in answer["ret"]["messages"]]
        return {**answer, "ret": {**answer["ret"], "messages": messages, "name": str(about.get("name") or "")}}

    async def read_file(self, *, file_id: str, max_bytes: int, with_bytes: bool = True, account_id: str = "",
                        private: bool = False) -> dict[str, Any]:
        """One file that somebody shared in a channel. ``ret``: ``{file_id, filename, mime_type, size_bytes, account_id}`` and,
        ``with_bytes``, ``content_base64``. A file that stands only in messages between people is refused, and without
        ``private`` one that stands only in private channels too."""
        where = "slack.read_file"
        return await _run_provider_call(
            where=where, operation="files.info",
            run=lambda: self._read_file(where, str(file_id or "").strip(), max_bytes, with_bytes, account_id, private))

    async def _read_file(self, where: str, file_id: str, max_bytes: int, with_bytes: bool, account_id: str,
                         private: bool) -> dict[str, Any]:
        if not file_id:
            return _error_result(code="file_required", message="Slack file id is required.", where=where)
        credential = await self._credential(claim=SLACK_FILES_READ_CLAIM, account_id=account_id, tool_name=where)
        if not credential.ok:
            return credential.error_envelope(where=where)
        if not credential.access_token:
            return _error_result(code="credential_missing_access_token", message="Connected Slack credential has no access token.",
                                 where=where)
        data, error = await self._call_json(credential=credential, method="files.info", params={"file": file_id}, where=where)
        unread = _error_result(code="file_not_in_a_channel", message="Slack has no file with this id in a channel that is read for you here.",
                               where=where)   # the same whether there is none or it stands between people
        if error:
            return unread if _says(error, "file_not_found", "file_deleted") else error
        about = (data or {}).get("file")
        about = about if isinstance(about, dict) else {}
        if not await self._stands_in_a_channel(credential, about, private, where=where):
            return unread
        name = _safe_filename(str(about.get("name") or about.get("title") or file_id))
        ret = {"file_id": file_id, "filename": name, "size_bytes": int(about.get("size") or 0), "account_id": credential.account_id,
               "mime_type": str(about.get("mimetype") or mimetypes.guess_type(name)[0] or "application/octet-stream")}
        if not with_bytes:
            return _ok_ret_result(ret)
        address = str(about.get("url_private_download") or about.get("url_private") or "")
        if about.get("is_external") or not _at_slack(address):   # the token goes to Slack alone
            return _error_result(code="slack_file_not_downloadable", message="This file isn't kept at Slack, so it can't be fetched.", where=where)
        too_large = _error_result(code="slack_file_too_large", message=f"The file is larger than {max_bytes // 2**20} MB.", where=where)
        if ret["size_bytes"] > max_bytes:
            return too_large
        content = bytearray()
        async with httpx.AsyncClient(timeout=60.0) as client, client.stream(
                "GET", address, headers={"Authorization": f"Bearer {credential.access_token}"}) as response:
            # Slack answers a token without the right with its sign-in page, not with an error.
            page = response.headers.get("content-type", "").startswith("text/html") and ret["mime_type"] != "text/html"
            if response.status_code != 200 or page:
                return _error_result(code="slack_file_not_downloadable", message="Slack didn't give this file.", where=where)
            async for part in response.aiter_bytes():
                content += part
                if len(content) > max_bytes:
                    return too_large
        return _ok_ret_result({**ret, "size_bytes": len(content), "content_base64": base64.b64encode(bytes(content)).decode("ascii")})

    async def _stands_in_a_channel(self, credential: ConnectedAccountCredential, about: dict[str, Any], private: bool, *, where: str) -> bool:
        """Neither list of a file says what its conversations are, so Slack is asked about each."""
        for one in [*(about.get("channels") or []), *((about.get("groups") or []) if private else [])][:5]:
            data, error = await self._call_json(credential=credential, method="conversations.info", params={"channel": str(one)}, where=where)
            told = (data or {}).get("channel")
            if error is None and isinstance(told, dict) and told.get("is_mpim") is False and told.get("is_im") is False \
                    and (private or told.get("is_private") is False):
                return True
        return False

    @kernel_function(
        name="download_slack_file",
        description=(
            "Read Slack file metadata and optionally materialize the private file bytes as a KDCube artifact. "
            "Requires slack:files:read in Connection Hub."
        ),
    )
    async def download_slack_file(
        self,
        file_id: Annotated[str, "Slack file id, for example F123ABC."] = "",
        save: Annotated[bool, "Whether to download the file to the current KDCube artifact workspace."] = True,
        max_bytes: Annotated[int, "Maximum file bytes to download."] = MAX_SLACK_FILE_BYTES,
        account_id: Annotated[str, "Optional connected account id when the user has several Slack workspaces/accounts."] = "",
    ) -> Annotated[dict, "Envelope: {ok, error, ret}."]:
        return await _run_provider_call(
            where="slack.download_slack_file",
            operation="files.info",
            run=lambda: self._download_slack_file(
                file_id=file_id,
                save=save,
                max_bytes=max_bytes,
                account_id=account_id,
            ),
        )

    async def _download_slack_file(
        self,
        *,
        file_id: str,
        save: bool,
        max_bytes: int,
        account_id: str,
    ) -> dict[str, Any]:
        if not str(file_id or "").strip():
            return _error_result(code="file_required", message="Slack file id is required.", where="slack.download_slack_file")
        credential = await self._credential(claim=SLACK_FILES_READ_CLAIM, account_id=account_id, tool_name="slack.download_slack_file")
        if not credential.ok:
            return credential.error_envelope(where="slack.download_slack_file")
        if not credential.access_token:
            return _error_result(
                code="credential_missing_access_token",
                message="Connected Slack credential has no access token.",
                where="slack.download_slack_file",
            )
        async with httpx.AsyncClient(timeout=60.0) as client:
            response = await client.get(
                f"{SLACK_API}/files.info",
                headers={"Authorization": f"Bearer {credential.access_token}"},
                params={"file": str(file_id).strip()},
            )
            try:
                data = response.json()
            except Exception:
                data = {}
            if response.status_code >= 400 or not (isinstance(data, dict) and data.get("ok")):
                failure = _slack_failure(
                    response,
                    operation="files.info",
                    fallback="Slack file lookup failed.",
                    where="slack.download_slack_file",
                )
                if failure.credential_failure:
                    return connected_account_auth_failure(
                        credential,
                        _auth_failure_message(failure),
                    )
                return failure.error_result(where="slack.download_slack_file")
            file_obj = data.get("file") if isinstance(data.get("file"), dict) else {}
            if not _bool_param(save):
                return _ok_ret_result({"file": _compact_file(file_obj), "account_id": credential.account_id})
            return await _download_file_to_artifact(
                client=client,
                token=credential.access_token,
                file_obj=file_obj,
                credential=credential,
                max_bytes=max(1, min(int(max_bytes or MAX_SLACK_FILE_BYTES), MAX_SLACK_FILE_BYTES)),
            )

    @kernel_function(
        name="upload_slack_file",
        description=(
            "Upload a KDCube artifact file to Slack using Slack's external upload flow. "
            "Requires slack:files:write in Connection Hub."
        ),
    )
    async def upload_slack_file(
        self,
        channel: Annotated[str, "Slack channel id where the file should be shared. Leave blank to keep private."] = "",
        file_path: Annotated[str, "KDCube artifact logical path to upload, such as conv:fi:<turn>.files/report.pdf."] = "",
        title: Annotated[str, "Optional Slack file title."] = "",
        initial_comment: Annotated[str, "Optional message introducing the file."] = "",
        thread_ts: Annotated[str, "Optional Slack thread timestamp."] = "",
        filename: Annotated[str, "Optional filename override."] = "",
        account_id: Annotated[str, "Optional connected account id when the user has several Slack workspaces/accounts."] = "",
    ) -> Annotated[dict, "Envelope: {ok, error, ret}."]:
        return await _run_provider_call(
            where="slack.upload_slack_file",
            operation="files.upload",
            mutating=True,
            run=lambda: self._upload_slack_file(
                channel=channel,
                file_path=file_path,
                title=title,
                initial_comment=initial_comment,
                thread_ts=thread_ts,
                filename=filename,
                account_id=account_id,
            ),
        )

    async def _upload_slack_file(
        self,
        *,
        channel: str,
        file_path: str,
        title: str,
        initial_comment: str,
        thread_ts: str,
        filename: str,
        account_id: str,
    ) -> dict[str, Any]:
        if not str(file_path or "").strip():
            return _error_result(
                code="file_path_required",
                message=(
                    "Slack upload_file needs one file source. In a chat turn, pass the "
                    "current KDCube attachment ref such as conv:fi:<turn>.user.attachments/<file> "
                    "as payload.file_path. For turnless clients, pass staged_ref from request_upload "
                    "or content_base64 with filename."
                ),
                where="slack.upload_slack_file",
            )
        upload_file, load_error = _load_upload_file(file_path)
        if load_error:
            return _error_result(
                code=str(load_error.get("code") or "file_load_failed"),
                message=str(load_error.get("message") or "File could not be loaded."),
                where="slack.upload_slack_file",
                ret=load_error,
            )
        assert upload_file is not None
        upload_filename = _safe_filename(filename or upload_file["filename"])
        credential = await self._credential(claim=SLACK_FILES_WRITE_CLAIM, account_id=account_id, tool_name="slack.upload_slack_file")
        if not credential.ok:
            return credential.error_envelope(where="slack.upload_slack_file")
        if not credential.access_token:
            return _error_result(
                code="credential_missing_access_token",
                message="Connected Slack credential has no access token.",
                where="slack.upload_slack_file",
            )
        share_channel = str(channel or "").strip()
        async with httpx.AsyncClient(timeout=120.0) as client:
            if _SLACK_USER_ID_RE.match(share_channel):
                share_channel, open_error = await _open_direct_conversation(
                    client, credential.access_token, share_channel
                )
                if open_error is not None:
                    failure = _slack_payload_failure(
                        open_error,
                        status_code=int(open_error.get("status_code") or 200),
                        operation="conversations.open",
                        fallback="Slack direct conversation open failed.",
                        where="slack.upload_slack_file",
                        stage="resolve_channel",
                    )
                    if failure.credential_failure:
                        return connected_account_auth_failure(
                            credential,
                            _auth_failure_message(failure),
                        )
                    return failure.error_result(where="slack.upload_slack_file")
            # files.getUploadURLExternal only reads form/query arguments; a JSON
            # body returns invalid_arguments ("missing required field: length").
            start_response = await client.post(
                f"{SLACK_API}/files.getUploadURLExternal",
                headers={"Authorization": f"Bearer {credential.access_token}"},
                data={"filename": upload_filename, "length": str(upload_file["size_bytes"])},
            )
            try:
                start_data = start_response.json()
            except Exception:
                start_data = {}
            if start_response.status_code >= 400 or not (isinstance(start_data, dict) and start_data.get("ok")):
                failure = _slack_failure(
                    start_response,
                    operation="files.getUploadURLExternal",
                    fallback="Slack upload start failed.",
                    where="slack.upload_slack_file",
                    stage="create_upload",
                    mutating=True,
                )
                if failure.credential_failure:
                    return connected_account_auth_failure(
                        credential,
                        _auth_failure_message(failure),
                    )
                return failure.error_result(where="slack.upload_slack_file")
            upload_url = str(start_data.get("upload_url") or "").strip()
            file_id = str(start_data.get("file_id") or "").strip()
            if not upload_url or not file_id:
                return _error_result(
                    code="slack_upload_url_missing",
                    message="Slack did not return an upload URL and file id.",
                    where="slack.upload_slack_file",
                    ret=start_data,
                )
            upload_response = await client.post(
                upload_url,
                content=upload_file["data"],
                headers={"Content-Type": upload_file["mime_type"]},
            )
            if upload_response.status_code >= 400:
                failure = _slack_failure(
                    upload_response,
                    operation="files.uploadExternal",
                    fallback=f"Slack file upload failed with HTTP {upload_response.status_code}.",
                    where="slack.upload_slack_file",
                    stage="upload_bytes",
                    mutating=True,
                )
                result = failure.error_result(where="slack.upload_slack_file")
                result["ret"]["partial_result"] = {"file_id": file_id}
                return result
            complete_payload: dict[str, Any] = {"files": [{"id": file_id, "title": str(title or upload_filename).strip() or upload_filename}]}
            if share_channel:
                complete_payload["channel_id"] = share_channel
            if str(initial_comment or "").strip():
                complete_payload["initial_comment"] = str(initial_comment).strip()
            if str(thread_ts or "").strip():
                complete_payload["thread_ts"] = str(thread_ts).strip()
            complete_response = await client.post(
                f"{SLACK_API}/files.completeUploadExternal",
                headers={"Authorization": f"Bearer {credential.access_token}"},
                json=complete_payload,
            )
            try:
                complete_data = complete_response.json()
            except Exception:
                complete_data = {}
            if complete_response.status_code >= 400 or not (isinstance(complete_data, dict) and complete_data.get("ok")):
                failure = _slack_failure(
                    complete_response,
                    operation="files.completeUploadExternal",
                    fallback="Slack upload finalize failed.",
                    where="slack.upload_slack_file",
                    stage="complete_upload",
                    mutating=True,
                )
                if failure.credential_failure:
                    return connected_account_auth_failure(
                        credential,
                        _auth_failure_message(failure),
                    )
                result = failure.error_result(where="slack.upload_slack_file")
                result["ret"]["partial_result"] = {"file_id": file_id}
                return result
        return _ok_ret_result(
            {
                "file_id": file_id,
                "files": complete_data.get("files") if isinstance(complete_data.get("files"), list) else [],
                "channel": str(channel or ""),
                "thread_ts": str(thread_ts or ""),
                "filename": upload_filename,
                "size_bytes": upload_file["size_bytes"],
                "source_path": upload_file["source_path"],
                "account_id": credential.account_id,
            }
        )

    @kernel_function(
        name="slack_assistant_search_info",
        description=(
            "Check whether Slack AI semantic assistant search is enabled for the connected workspace. "
            "Requires slack:assistant:search in Connection Hub."
        ),
    )
    async def slack_assistant_search_info(
        self,
        account_id: Annotated[str, "Optional connected account id when the user has several Slack workspaces/accounts."] = "",
    ) -> Annotated[dict, "Envelope: {ok, error, ret}."]:
        return await _run_provider_call(
            where="slack.slack_assistant_search_info",
            operation="assistant.search.info",
            run=lambda: self._slack_assistant_search_info(account_id=account_id),
        )

    async def _slack_assistant_search_info(self, *, account_id: str) -> dict[str, Any]:
        credential = await self._credential(claim=SLACK_ASSISTANT_SEARCH_CLAIM, account_id=account_id, tool_name="slack.slack_assistant_search_info")
        if not credential.ok:
            return credential.error_envelope(where="slack.slack_assistant_search_info")
        if not credential.access_token:
            return _error_result(
                code="credential_missing_access_token",
                message="Connected Slack credential has no access token.",
                where="slack.slack_assistant_search_info",
            )
        data, error = await self._call_json(
            credential=credential,
            method="assistant.search.info",
            http_method="POST",
            json_payload={},
            where="slack.slack_assistant_search_info",
        )
        if error:
            return error
        return _ok_ret_result({"is_ai_search_enabled": bool((data or {}).get("is_ai_search_enabled")), "account_id": credential.account_id})

    @kernel_function(
        name="slack_assistant_search",
        description=(
            "Use Slack assistant semantic search across messages, files, channels, or users. "
            "Requires slack:assistant:search in Connection Hub."
        ),
    )
    async def slack_assistant_search(
        self,
        query: Annotated[str, "Natural language Slack search query."] = "",
        content_types: Annotated[str, "Comma-separated content types: messages,files,channels,users."] = "messages,files",
        channel_types: Annotated[str, "Comma-separated channel types: public_channel,private_channel,mpim,im."] = "public_channel,private_channel",
        limit: Annotated[int, "Maximum results to return, 1-20.", {"min": 1, "max": 20}] = 10,
        cursor: Annotated[str, "Optional Slack pagination cursor."] = "",
        context_channel_id: Annotated[str, "Optional channel id to scope search context."] = "",
        include_context_messages: Annotated[bool, "Include surrounding context messages when Slack supports it."] = False,
        sort: Annotated[str, "Slack sort field: score or timestamp."] = "score",
        sort_dir: Annotated[str, "Slack sort direction: asc or desc."] = "desc",
        account_id: Annotated[str, "Optional connected account id when the user has several Slack workspaces/accounts."] = "",
    ) -> Annotated[dict, "Envelope: {ok, error, ret}."]:
        return await _run_provider_call(
            where="slack.slack_assistant_search",
            operation="assistant.search.context",
            run=lambda: self._slack_assistant_search(
                query=query,
                content_types=content_types,
                channel_types=channel_types,
                limit=limit,
                cursor=cursor,
                context_channel_id=context_channel_id,
                include_context_messages=include_context_messages,
                sort=sort,
                sort_dir=sort_dir,
                account_id=account_id,
            ),
        )

    async def _slack_assistant_search(
        self,
        *,
        query: str,
        content_types: str,
        channel_types: str,
        limit: int,
        cursor: str,
        context_channel_id: str,
        include_context_messages: bool,
        sort: str,
        sort_dir: str,
        account_id: str,
    ) -> dict[str, Any]:
        if not str(query or "").strip():
            return _error_result(code="query_required", message="Slack assistant search query is required.", where="slack.slack_assistant_search")
        credential = await self._credential(claim=SLACK_ASSISTANT_SEARCH_CLAIM, account_id=account_id, tool_name="slack.slack_assistant_search")
        if not credential.ok:
            return credential.error_envelope(where="slack.slack_assistant_search")
        if not credential.access_token:
            return _error_result(
                code="credential_missing_access_token",
                message="Connected Slack credential has no access token.",
                where="slack.slack_assistant_search",
            )
        payload: dict[str, Any] = {
            "query": str(query).strip(),
            "content_types": _string_list(content_types) or ["messages"],
            "channel_types": _string_list(channel_types) or ["public_channel"],
            "limit": max(1, min(int(limit or 10), 20)),
            "include_context_messages": _bool_param(include_context_messages),
            "sort": str(sort or "score").strip() if str(sort or "").strip() in {"score", "timestamp"} else "score",
            "sort_dir": str(sort_dir or "desc").strip() if str(sort_dir or "").strip() in {"asc", "desc"} else "desc",
        }
        if str(cursor or "").strip():
            payload["cursor"] = str(cursor).strip()
        if str(context_channel_id or "").strip():
            payload["context_channel_id"] = str(context_channel_id).strip()
        data, error = await self._call_json(
            credential=credential,
            method="assistant.search.context",
            http_method="POST",
            json_payload=payload,
            where="slack.slack_assistant_search",
        )
        if error:
            return error
        return _ok_ret_result(
            {
                "results": data.get("results") or data.get("items") or [],
                "raw": data,
                "next_cursor": str(((data.get("response_metadata") or {}) if isinstance(data.get("response_metadata"), dict) else {}).get("next_cursor") or data.get("next_cursor") or ""),
                "account_id": credential.account_id,
            }
        )

    async def ai_search_channels(self, *, query: str, count: int = 10, account_id: str = "") -> dict[str, Any]:
        """Slack's own AI search, over the messages of public channels alone. As in ``search_channels`` nothing says that something
        was left out; and Slack's whole answer, its cursor and the messages around a result stay here."""
        return await _run_provider_call(
            where="slack.ai_search_channels", operation="assistant.search.context",
            run=lambda: self._ai_search_channels(query=str(query or "").strip(), limit=max(1, min(int(count or 10), 20)), account_id=account_id))

    async def _ai_search_channels(self, *, query: str, limit: int, account_id: str) -> dict[str, Any]:
        where = "slack.ai_search_channels"
        if not query:
            return _error_result(code="query_required", message="Say what to search for.", where=where)
        credential = await self._credential(claim=SLACK_ASSISTANT_SEARCH_PUBLIC_CLAIM, account_id=account_id, tool_name=where)
        if not credential.ok:
            return credential.error_envelope(where=where)
        if not credential.access_token:
            return _error_result(code="credential_missing_access_token", message="Connected Slack credential has no access token.", where=where)
        data, error = await self._call_json(
            credential=credential, method="assistant.search.context", http_method="POST", where=where,
            json_payload={"query": query, "content_types": ["messages"], "channel_types": ["public_channel"], "limit": 20,
                          "include_context_messages": False})
        if error is not None:
            if _says(error, "feature_not_enabled", "assistant_search_context_disabled"):
                return _error_result(code="slack_ai_search_not_there", where=where,
                                     message="This Slack workspace gives no AI search now. The ordinary search works without it.")
            return error
        results = (data or {}).get("results")
        found = [one for one in ((results.get("messages") if isinstance(results, dict) else None) or []) if isinstance(one, dict)]
        # A result doesn't say what its conversation is, so Slack is asked once about each.
        public: dict[str, str] = {}
        for channel in dict.fromkeys(str(one.get("channel_id") or "") for one in found):
            if not _SLACK_ID_OF_A_CHANNEL.fullmatch(channel):
                continue
            told, error = await self._call_json(credential=credential, method="conversations.info", params={"channel": channel}, where=where)
            if error is not None:
                if _says(error, "channel_not_found"):
                    continue
                return error   # too many calls, or no answer: a shorter list would look like a whole one
            about = (told or {}).get("channel")
            if _found_in_a_channel(about, False) and about["id"] == channel:
                public[channel] = str(about.get("name") or "")
        rows = [{"channel_id": one["channel_id"], "channel_name": public[one["channel_id"]], "user": str(one.get("author_user_id") or ""),
                 "text": str(one.get("content") or ""), "permalink": str(one.get("permalink") or ""),
                 "timestamp": str(one.get("message_ts") or "")} for one in found if one.get("channel_id") in public][:limit]
        return _ok_ret_result({"messages": rows, "count": len(rows), "account_id": credential.account_id})

    @kernel_function(
        name="post_slack_message",
        description=(
            "Post a message to a Slack channel using the current user's connected Slack account. "
            "Requires the user to connect Slack with the slack:post claim in Connection Hub. "
            "The channel can be a Slack channel id or an allowed channel name accepted by Slack."
        ),
    )
    async def post_slack_message(
        self,
        channel: Annotated[str, "Slack channel id or name accepted by Slack."] = "",
        text: Annotated[str, "Message text to post."] = "",
        thread_ts: Annotated[str, "Optional Slack thread timestamp to reply in a thread."] = "",
        account_id: Annotated[str, "Optional connected account id when the user has several Slack workspaces/accounts."] = "",
    ) -> Annotated[dict, "Envelope: {ok, error, ret}."]:
        return await self.post_message(channel=channel, text=text, thread_ts=thread_ts, account_id=account_id)

    async def post_message(
        self,
        *,
        channel: str,
        text: str,
        thread_ts: str = "",
        account_id: str = "",
        channel_id: str = "",
        rules: SlackPostRules = SlackPostRules(),
    ) -> dict[str, Any]:
        """``post_slack_message`` for an app's own code, which may set ``rules``. Not a tool for a model.

        ``channel_id``, with ``channels_only``: the channel somebody said yes to, from ``find_channel``. Carries it another
        name than ``channel`` by now, nothing is posted. When it isn't known whether a post arrived, ``ret.outcome_unknown``
        is true, and nobody should send it again unasked."""
        answer = await _run_provider_call(
            where="slack.post_slack_message",
            operation="chat.postMessage",
            mutating=True,
            run=lambda: self._post_slack_message(
                channel=channel,
                text=text,
                thread_ts=thread_ts,
                account_id=account_id,
                channel_id=str(channel_id or "").strip(),
                rules=rules,
            ),
        )
        return _without_an_answer(answer) if rules != SlackPostRules() else answer

    async def find_channel(self, *, name: str, account_id: str = "") -> dict[str, Any]:
        """The channel behind ``#name``, for an app that asks a person before it posts. Not a tool for a model.
        ``ret``: ``{id, name, workspace, private, account_id}``. What ``channels_only`` refuses is refused here too."""
        return await _run_provider_call(
            where="slack.find_channel",
            operation="conversations.list",
            run=lambda: self._find_channel(name=name, account_id=account_id),
        )

    async def _find_channel(self, *, name: str, account_id: str) -> dict[str, Any]:
        where, wanted = "slack.find_channel", _channel_name(name)
        if not wanted:
            return _error_result(code="channel_invalid", message="Name the channel as #name. An id or a person isn't taken here.",
                                 where=where)
        credential = await self._credential(claim=SLACK_CHANNELS_CLAIM, account_id=account_id, tool_name=where)
        if not credential.ok:
            return credential.error_envelope(where=where)
        if not credential.access_token:
            return _error_result(code="credential_missing_access_token", message="Connected Slack credential has no access token.",
                                 where=where)
        async with httpx.AsyncClient(timeout=30.0) as client:
            try:
                about = await _find_channel(client, credential, wanted, where=where)
                workspace = str((await _ask_slack(client, credential, "auth.test", {}, where=where)).get("team") or "")
            except _NoChannel as no:
                return no.answer
        return _ok_ret_result({"id": about["id"], "name": wanted, "workspace": workspace,
                               "private": about.get("is_private") is not False, "account_id": credential.account_id})

    async def share_file(self, *, channel: str, filename: str, data: bytes, comment: str = "", channel_id: str = "",
                         account_id: str = "", rules: SlackPostRules) -> dict[str, Any]:
        """One file into a channel, for an app that asks a person first. Not a tool for a model. The channel is found as for a post
        (``rules.channels_only`` must be set). Until the last call nobody in Slack sees the file, so every earlier failure is a plain
        no; after it a lost answer is ``outcome_unknown``, and nothing is tried again."""
        where = "slack.share_file"
        return _without_an_answer(await _run_provider_call(
            where=where, operation="files.completeUploadExternal", mutating=True,
            run=lambda: self._share_file(where, channel, _safe_filename(filename), data, comment, channel_id, account_id, rules)))

    async def _share_file(self, where: str, channel: str, filename: str, data: bytes, comment: str, channel_id: str, account_id: str,
                          rules: SlackPostRules) -> dict[str, Any]:
        name = _channel_name(channel)
        if not rules.channels_only or not name or (channel_id and not _SLACK_CHANNEL_ID_RE.fullmatch(channel_id)):
            return _error_result(code="channel_invalid", message="Name the channel as #name. An id or a person isn't taken here. "
                                 "Nothing was posted.", where=where)
        if not data:
            return _error_result(code="file_required", message="The file is empty. Nothing was posted.", where=where)
        credential = await self._credential(claim=SLACK_FILES_WRITE_CLAIM, account_id=account_id, tool_name=where)
        if not credential.ok:
            return credential.error_envelope(where=where)
        if not credential.access_token:
            return _error_result(code="credential_missing_access_token", message="Connected Slack credential has no access token.",
                                 where=where)
        bearer = {"Authorization": f"Bearer {credential.access_token}"}

        def refused(response: httpx.Response, operation: str) -> ProviderFailure:
            return _slack_failure(response, operation=operation, fallback="Slack didn't take the file.", where=where, mutating=True)

        async with httpx.AsyncClient(timeout=120.0) as client:
            try:
                about = (await _still_channel(client, credential, name, channel_id, where=where) if channel_id
                         else await _find_channel(client, credential, name, where=where))
                place = await client.post(f"{SLACK_API}/files.getUploadURLExternal", headers=bearer,
                                          data={"filename": filename, "length": str(len(data))})
                said = _json_of(place)
                if place.status_code >= 400 or said.get("ok") is not True:
                    failure = refused(place, "files.getUploadURLExternal")
                    if failure.credential_failure:
                        return connected_account_auth_failure(credential, _auth_failure_message(failure))
                    return replace(failure, outcome_unknown=False).error_result(where=where)
                address, file_id = str(said.get("upload_url") or ""), str(said.get("file_id") or "")
                if not file_id or not _at_slack(address):
                    raise _no_channel("slack_upload_place_invalid", "Slack gave no place for the file.", where=where)
                if (await client.post(address, content=data, headers={"Content-Type": "application/octet-stream"})).status_code != 200:
                    raise _no_channel("slack_upload_failed", "Slack didn't take the file.", where=where)
            except _NoChannel as no:
                return no.answer
            except httpx.HTTPError:
                return _error_result(code="slack_upload_failed", message="Slack gave no answer. Nothing was posted.", where=where)
            note = _post_body(comment, rules)["text"].strip()
            response = await client.post(
                f"{SLACK_API}/files.completeUploadExternal", headers=bearer,
                json={"files": [{"id": file_id, "title": filename}], "channel_id": about["id"], **({"initial_comment": note} if note else {})})
        said = _json_of(response)
        if response.status_code >= 400 or said.get("ok") is not True:
            failure = refused(response, "files.completeUploadExternal")
            unclear = response.status_code < 400 and said.get("ok") is not False
            if failure.outcome_unknown or unclear or failure.provider_code in _NOT_KNOWN:
                return _not_known(failure).error_result(where=where)
            if failure.credential_failure:
                return connected_account_auth_failure(credential, _auth_failure_message(failure))
            return failure.error_result(where=where)
        return _ok_ret_result({"channel": about["id"], "file_id": file_id, "filename": filename, "size_bytes": len(data),
                               "account_id": credential.account_id})

    async def _post_slack_message(
        self,
        *,
        channel: str,
        text: str,
        thread_ts: str,
        account_id: str,
        channel_id: str,
        rules: SlackPostRules,
    ) -> dict[str, Any]:
        if not str(channel or "").strip():
            return _error_result(
                code="channel_required",
                message="Slack channel is required.",
                where="slack.post_slack_message",
            )
        if not str(text or "").strip():
            return _error_result(
                code="text_required",
                message="Slack message text is required.",
                where="slack.post_slack_message",
            )
        where = "slack.post_slack_message"
        name = _channel_name(channel)
        if rules.channels_only and (not name or (channel_id and not _SLACK_CHANNEL_ID_RE.fullmatch(channel_id))):
            return _error_result(
                code="channel_invalid",
                message="Name the channel as #name. An id or a person isn't taken here. Nothing was posted.",
                where=where,
            )
        credential = await self._credential(claim=SLACK_POST_CLAIM, account_id=account_id, tool_name="slack.post_slack_message")
        if not credential.ok:
            return credential.error_envelope(where="slack.post_slack_message")
        if not credential.access_token:
            return _error_result(
                code="credential_missing_access_token",
                message="Connected Slack credential has no access token.",
                where="slack.post_slack_message",
            )
        target_channel = str(channel).strip()
        payload = _post_body(text, rules)
        if str(thread_ts or "").strip():
            payload["thread_ts"] = str(thread_ts).strip()
        async with httpx.AsyncClient(timeout=30.0) as client:
            if _SLACK_USER_ID_RE.match(target_channel):
                target_channel, open_error = await _open_direct_conversation(
                    client, credential.access_token, target_channel
                )
                if open_error is not None:
                    failure = _slack_payload_failure(
                        open_error,
                        status_code=int(open_error.get("status_code") or 200),
                        operation="conversations.open",
                        fallback="Slack direct conversation open failed.",
                        where="slack.post_slack_message",
                        stage="resolve_channel",
                    )
                    if failure.credential_failure:
                        return connected_account_auth_failure(
                            credential,
                            _auth_failure_message(failure),
                        )
                    return failure.error_result(where="slack.post_slack_message")
            if rules.channels_only:
                try:
                    about = (await _still_channel(client, credential, name, channel_id, where=where) if channel_id
                             else await _find_channel(client, credential, name, where=where))
                except _NoChannel as no:
                    return no.answer
                target_channel = about["id"]
            payload["channel"] = target_channel
            response = await client.post(
                f"{SLACK_API}/chat.postMessage",
                headers={"Authorization": f"Bearer {credential.access_token}"},
                json=payload,
            )
        try:
            data = response.json()
        except Exception:
            data = {}
        if response.status_code >= 400 or not (isinstance(data, dict) and data.get("ok")):
            failure = _slack_failure(
                response,
                operation="chat.postMessage",
                fallback="Slack post failed.",
                where="slack.post_slack_message",
                mutating=True,
            )
            # A plain no is known. Anything else on a 200, and what Slack itself isn't sure of, is not.
            unclear = response.status_code < 400 and not (isinstance(data, dict) and data.get("ok") is False)
            if rules != SlackPostRules() and (failure.outcome_unknown or unclear or failure.provider_code in _NOT_KNOWN):
                return _not_known(failure).error_result(where="slack.post_slack_message")
            if failure.credential_failure:
                return connected_account_auth_failure(
                    credential,
                    _auth_failure_message(failure),
                )
            return failure.error_result(where="slack.post_slack_message")
        return _ok_ret_result(
            {
                "channel": str(data.get("channel") or channel),
                "timestamp": str(data.get("ts") or ""),
                "message": data.get("message") if isinstance(data.get("message"), dict) else {},
                "account_id": credential.account_id,
            }
        )


kernel = sk.Kernel()
tools = SlackTools()
kernel.add_plugin(tools, "slack")


__all__ = [
    "SLACK_API",
    "SLACK_ASSISTANT_SEARCH_CLAIM",
    "SLACK_CHANNELS_CLAIM",
    "SLACK_FILES_READ_CLAIM",
    "SLACK_FILES_WRITE_CLAIM",
    "SLACK_HISTORY_CLAIM",
    "SLACK_POST_CLAIM",
    "SLACK_PROVIDER_ID",
    "SLACK_SEARCH_CLAIM",
    "SlackPostRules",
    "SlackTools",
    "kernel",
    "tools",
]
