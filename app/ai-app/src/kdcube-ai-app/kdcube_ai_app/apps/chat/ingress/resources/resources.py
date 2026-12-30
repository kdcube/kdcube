# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Elena Viter

# chat/ingress/resources/resources.py
from typing import List, Dict, Any, Optional
import logging
import json, io, mimetypes
from pathlib import PurePosixPath
from urllib.parse import unquote

from pydantic import BaseModel
from fastapi import Depends, HTTPException, APIRouter, Request
from fastapi.responses import StreamingResponse, Response

from kdcube_ai_app.apps.chat.ingress.resolvers import require_auth, get_project, get_tenant_dep
from kdcube_ai_app.apps.chat.sdk.storage.conversation_store import ConversationStore
from kdcube_ai_app.apps.chat.sdk.storage.rn import rn_unescape
from kdcube_ai_app.apps.chat.sdk.config import get_settings
from kdcube_ai_app.apps.utils.request_trace import failed_answer
from kdcube_ai_app.auth.AuthManager import PRIVILEGED_ROLES, RequireUser
from kdcube_ai_app.auth.sessions import UserSession
from kdcube_ai_app.tools.content_type import get_mime_type_enhanced
from kdcube_ai_app.tools.stored_file_answer import CLOSED, stored_file_headers

"""
Resources API

File: api/resources/resources.py
"""


logger = logging.getLogger("Resources.API")

# Create router
router = APIRouter()

class RNContentRequest(BaseModel):
    rn: str

class RNContentResponse(BaseModel):
    rn: str
    content_type: str
    content: Any
    metadata: Dict[str, Any]

def _is_text_mime(mt: str) -> bool:
    return (mt or "").startswith("text/") or mt in ("application/json","application/xml")

def _safe_resource_relpath(value: str, *, label: str = "path", url_encoded: bool = True) -> str:
    rel = str(value or "")
    if url_encoded:
        rel = unquote(rel)
    rel = rel.replace("\\", "/")
    if not rel or "\x00" in rel or rel.startswith("/") or rel.endswith("/"):
        raise HTTPException(status_code=400, detail=f"Invalid {label}", headers=CLOSED)
    parts = rel.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise HTTPException(status_code=400, detail=f"Invalid {label}", headers=CLOSED)
    return str(PurePosixPath(rel))

def _parse_chatbot_rn(rn: str) -> Dict[str, Any]:
    # ef:<tenant>:<project>:chatbot:<stage>:<user_id>:<conversation_id>:<turn_id>:<role>:<tail...>
    parts = rn.split(":")
    if len(parts) < 9 or parts[0] != "ef" or parts[3] != "chatbot":
        raise HTTPException(status_code=400, detail="Invalid RN format")
    return {
        "tenant": parts[1],
        "project": parts[2],
        "stage": parts[4],
        "user_id": rn_unescape(parts[5]),
        "conversation_id": parts[6],
        "turn_id": parts[7],
        "role": parts[8],
        "tail": parts[9:] if len(parts) > 9 else []
    }

def _is_owner_or_privileged(owner_id: str, session: UserSession) -> bool:
    if session.user_id and owner_id == session.user_id:
        return True
    if (session.user_type.value or "").lower() == "anonymous" and owner_id and session.fingerprint and owner_id == session.fingerprint:
        return True
    if PRIVILEGED_ROLES & set(session.roles or []):
        return True
    return False

def _pick_existing_rel(store: ConversationStore, rels: List[str]) -> Optional[str]:
    for rel in rels:
        if store.backend.exists(rel):
            return rel
    return None

@router.post("/by-rn", response_model=RNContentResponse)
async def chatbot_content_by_rn(req: RNContentRequest,
                                request: Request,
                                session: UserSession = Depends(require_auth(RequireUser()))):
    p = _parse_chatbot_rn(req.rn)
    tenant, project, stage = p["tenant"], p["project"], p["stage"]
    owner_id, conv_id, turn_id, role = p["user_id"], p["conversation_id"], p["turn_id"], p["role"]
    tail: List[str] = p["tail"]

    if not _is_owner_or_privileged(owner_id, session):
        raise HTTPException(status_code=403, detail="Forbidden")

    store = ConversationStore(get_settings().STORAGE_PATH)

    def conv_rel(uid: str, message_id: str) -> str:
        return f"cb/tenants/{tenant}/projects/{project}/conversation/{uid}/{conv_id}/{turn_id}/{message_id}.json"

    def conv_rel_legacy(who: str, uid: str, message_id: str) -> str:
        return f"cb/tenants/{tenant}/projects/{project}/conversation/{who}/{uid}/{conv_id}/{turn_id}/{message_id}.json"

    def att_rel(uid: str, filename: str) -> str:
        return f"cb/tenants/{tenant}/projects/{project}/attachments/{uid}/{conv_id}/{turn_id}/{filename}"

    def att_rel_legacy(who: str, uid: str, filename: str) -> str:
        return f"cb/tenants/{tenant}/projects/{project}/attachments/{who}/{uid}/{conv_id}/{turn_id}/{filename}"

    def exec_rel(uid: str, kind: str, path: str) -> str:
        return f"cb/tenants/{tenant}/projects/{project}/executions/{uid}/{conv_id}/{turn_id}/{kind}/{path}"

    def exec_rel_legacy(who: str, uid: str, kind: str, path: str) -> str:
        return f"cb/tenants/{tenant}/projects/{project}/executions/{who}/{uid}/{conv_id}/{turn_id}/{kind}/{path}"

    try:
        # ----- message -----
        if stage == "message":
            if len(tail) < 1:
                raise HTTPException(status_code=400, detail="Missing message_id")
            message_id = rn_unescape(tail[0])
            legacy = [conv_rel_legacy(w, owner_id, message_id) for w in ("registered", "anonymous", "privileged", "paid")]
            rel = _pick_existing_rel(store, [conv_rel(owner_id, message_id)] + legacy)
            if not rel:
                raise HTTPException(status_code=404, detail="Not found")
            raw = store.backend.read_text(rel)
            obj = json.loads(raw)
            return RNContentResponse(rn=req.rn, content_type="message", content=obj,
                                     metadata={"uri": store._uri_for_path(rel)})

        router_or_app = request.scope.get("router") or request.scope.get("app")
        # ----- attachment/file -----
        if stage in ("file", "attachment"):
            if len(tail) < 1:
                raise HTTPException(status_code=400, detail="Missing filename")
            filename = _safe_resource_relpath(rn_unescape(tail[0]), label="filename", url_encoded=False)
            legacy = [att_rel_legacy(w, owner_id, filename) for w in ("registered", "anonymous", "privileged", "paid")]
            rel = _pick_existing_rel(store, [att_rel(owner_id, filename)] + legacy)
            if not rel:
                raise HTTPException(status_code=404, detail="Not found")
            mime = mimetypes.guess_type(filename)[0] or "application/octet-stream"
            uri = store._uri_for_path(rel)

            meta = {
                "mime": mime, "uri": uri,
                "preview_url": str(router_or_app.url_path_for(
                    "preview_cb_attachment",
                    tenant=tenant, project=project,
                    owner_id=owner_id, conversation_id=conv_id,
                    turn_id=turn_id, filename=filename
                )),
                "download_url": str(router_or_app.url_path_for(
                    "download_cb_attachment",
                    tenant=tenant, project=project,
                    owner_id=owner_id, conversation_id=conv_id,
                    turn_id=turn_id, filename=filename
                ))
            }
            if _is_text_mime(mime):
                content = store.backend.read_text(rel)
            else:
                content = f"[Binary content: {mime}] Use preview_url or download_url."
                meta["is_binary"] = True
            return RNContentResponse(rn=req.rn, content_type="file", content=content, metadata=meta)

        # ----- execution -----
        if stage == "execution":
            if len(tail) < 2:
                raise HTTPException(status_code=400, detail="Execution RN must be :execution:<kind>:<rel_path>")
            kind = rn_unescape(tail[0])
            rel_path = _safe_resource_relpath(
                rn_unescape(":".join(tail[1:])),
                label="execution path",
                url_encoded=False,
            )
            legacy = [exec_rel_legacy(w, owner_id, kind, rel_path) for w in ("registered", "anonymous", "privileged", "paid")]
            rel = _pick_existing_rel(store, [exec_rel(owner_id, kind, rel_path)] + legacy)
            if not rel:
                raise HTTPException(status_code=404, detail="Not found")
            mime = mimetypes.guess_type(rel_path)[0] or "application/octet-stream"
            uri = store._uri_for_path(rel)
            meta = {
                "mime": mime, "uri": uri,
                "preview_url": router_or_app.url_path_for(
                    "preview_cb_exec_file",
                    tenant=tenant, project=project,
                    owner_id=owner_id, conversation_id=conv_id,
                    turn_id=turn_id, kind=kind, path=rel_path
                ),
                "download_url": router_or_app.url_path_for(
                    "download_cb_exec_file",
                    tenant=tenant, project=project,
                    owner_id=owner_id, conversation_id=conv_id,
                    turn_id=turn_id, kind=kind, path=rel_path
                )
            }
            if _is_text_mime(mime):
                content = store.backend.read_text(rel)
            else:
                content = f"[Binary content: {mime}] Use preview_url or download_url."
                meta["is_binary"] = True
            return RNContentResponse(rn=req.rn, content_type="execution", content=content, metadata=meta)

        # ----- citable -----
        if stage == "citable":
            if len(tail) < 1:
                raise HTTPException(status_code=400, detail="Missing message_id")
            message_id = rn_unescape(tail[0])
            pick = _pick_namespace_exists(store, tenant, project, owner_id, conv_id, turn_id,
                                          lambda who, uid: conv_rel(who, uid, message_id))
            if not pick:
                raise HTTPException(status_code=404, detail="Not found")
            who, uid = pick
            rel = conv_rel(who, uid, message_id)
            obj = json.loads(store.backend.read_text(rel))
            return RNContentResponse(rn=req.rn, content_type="citable", content=obj,
                                     metadata={"uri": store._uri_for_path(rel)})

        raise HTTPException(status_code=400, detail=f"Unsupported stage: {stage}")
    except HTTPException:
        raise
    except Exception:
        logger.exception("RN resolve error")
        raise HTTPException(status_code=500, detail=failed_answer("Reading this"))


# --------------------- ATTACHMENTS ---------------------

@router.get("/{tenant}/{project}/conv/{owner_id}/{conversation_id}/turn/{turn_id}/attachment/{filename:path}/preview")
async def preview_cb_attachment(
    tenant: str = Depends(get_tenant_dep),
    project: str = Depends(get_project),
    owner_id: str = "",
    conversation_id: str = "",
    turn_id: str = "",
    filename: str = "",
    attached: Optional[bool] = False,
    session: UserSession = Depends(require_auth(RequireUser())),
):
    try:
        if not _is_owner_or_privileged(owner_id, session):
            raise HTTPException(status_code=403, detail="Forbidden", headers=CLOSED)

        store = ConversationStore(get_settings().STORAGE_PATH)
        filename = _safe_resource_relpath(filename, label="filename")

        # try both namespaces with provided owner_id
        rels = [
            f"cb/tenants/{tenant}/projects/{project}/attachments/{owner_id}/{conversation_id}/{turn_id}/{filename}"
        ] + [
            f"cb/tenants/{tenant}/projects/{project}/attachments/{who}/{owner_id}/{conversation_id}/{turn_id}/{filename}"
            for who in ("registered", "anonymous", "privileged", "paid")
        ]
        rel = _pick_existing_rel(store, rels)
        if not rel:
            raise HTTPException(status_code=404, detail="Attachment not found", headers=CLOSED)

        raw = store.backend.read_bytes(rel)
        mime = get_mime_type_enhanced(filename, raw) or (mimetypes.guess_type(filename)[0] or "application/octet-stream")
        headers = stored_file_headers(filename, raw, mime, download=bool(attached))

        return StreamingResponse(io.BytesIO(raw), headers=headers)
    except HTTPException:
        raise
    except Exception:
        logger.exception("preview_cb_attachment error")
        raise HTTPException(status_code=500, detail=failed_answer("Reading the file"), headers=CLOSED)

@router.get("/{tenant}/{project}/conv/{owner_id}/{conversation_id}/turn/{turn_id}/attachment/{filename:path}/download")
async def download_cb_attachment(
    tenant: str = Depends(get_tenant_dep),
    project: str = Depends(get_project),
    owner_id: str = "",
    conversation_id: str = "",
    turn_id: str = "",
    filename: str = "",
    session: UserSession = Depends(require_auth(RequireUser())),
):
    return await preview_cb_attachment(tenant, project, owner_id, conversation_id, turn_id, filename, True, session)

# --------------------- EXECUTION FILES ---------------------

@router.get("/{tenant}/{project}/conv/{owner_id}/{conversation_id}/turn/{turn_id}/exec/{kind}/{path:path}/preview")
async def preview_cb_exec_file(
    tenant: str = Depends(get_tenant_dep),
    project: str = Depends(get_project),
    owner_id: str = "",
    conversation_id: str = "",
    turn_id: str = "",
    kind: str = "",
    path: str = "",
    attached: Optional[bool] = False,
    session: UserSession = Depends(require_auth(RequireUser())),
):
    try:
        if not _is_owner_or_privileged(owner_id, session):
            raise HTTPException(status_code=403, detail="Forbidden", headers=CLOSED)

        store = ConversationStore(get_settings().STORAGE_PATH)
        rel_path = _safe_resource_relpath(path, label="execution path")

        rels = [
            f"cb/tenants/{tenant}/projects/{project}/executions/{owner_id}/{conversation_id}/{turn_id}/{kind}/{rel_path}"
        ] + [
            f"cb/tenants/{tenant}/projects/{project}/executions/{who}/{owner_id}/{conversation_id}/{turn_id}/{kind}/{rel_path}"
            for who in ("registered", "anonymous", "privileged", "paid")
        ]
        rel = _pick_existing_rel(store, rels)
        if not rel:
            raise HTTPException(status_code=404, detail="Execution file not found", headers=CLOSED)

        raw = store.backend.read_bytes(rel)
        filename = rel_path.split("/")[-1] or kind
        mime = get_mime_type_enhanced(filename, raw) or (mimetypes.guess_type(filename)[0] or "application/octet-stream")
        headers = stored_file_headers(filename, raw, mime, download=bool(attached))
        return StreamingResponse(io.BytesIO(raw), headers=headers)
    except HTTPException:
        raise
    except Exception:
        logger.exception("preview_cb_exec_file error")
        raise HTTPException(status_code=500, detail=failed_answer("Reading the file"), headers=CLOSED)

@router.get("/{tenant}/{project}/conv/{owner_id}/{conversation_id}/turn/{turn_id}/exec/{kind}/{path:path}/download")
async def download_cb_exec_file(
    tenant: str = Depends(get_tenant_dep),
    project: str = Depends(get_project),
    owner_id: str = "",
    conversation_id: str = "",
    turn_id: str = "",
    kind: str = "",
    path: str = "",
    session: UserSession = Depends(require_auth(RequireUser())),
):
    # owner or privileged only
    if not _is_owner_or_privileged(owner_id, session):
        raise HTTPException(status_code=403, detail="Forbidden", headers=CLOSED)
    return await preview_cb_exec_file(tenant, project, owner_id, conversation_id, turn_id, kind, path, True, session)

# --------------------- FILES BY OUR LINK ---------------------
#
# A service fetches a file by a link we made (`/file/get/{name}`). It holds no session, so
# the route takes no sign-in: the 43-character name is the key and the Hub decides every
# fetch (yes or "Always", the Card, the limits). A sign-in or cookie that arrives is ignored
# and never passed on. Every refusal and every error is the same 404 with no reason, and
# nothing of the link is logged: only the kind of the error.

import re as _re_link
from urllib.parse import quote as _quote

_FILE_LINK_NAME = _re_link.compile(r"[A-Za-z0-9_-]{43}")


def _file_link_404() -> HTTPException:
    return HTTPException(status_code=404, detail="not found", headers={"Cache-Control": "no-store"})


def _file_link_headers(name: str, media_type: str, size: int, disposition: str = "attachment") -> Dict[str, str]:
    plain = _re_link.sub(r'[^A-Za-z0-9._ -]', "_", str(name or "file"))[:200] or "file"
    return {
        "Content-Type": media_type or "application/octet-stream",
        "Content-Length": str(size),
        "Content-Disposition": f'{disposition}; filename="{plain}"; filename*=UTF-8\'\'{_quote(str(name or "file"), safe="")}',
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "no-store",
        "Content-Security-Policy": "sandbox",
        "Referrer-Policy": "no-referrer",
    }


async def _file_link_serve(name: str, request: Request, *, head_only: bool):
    """One stored attachment, by a link that a person's application made. The entry in Redis says which one and until when."""
    from kdcube_ai_app.apps.chat.sdk.solutions.conversation import attachment_links
    if not _FILE_LINK_NAME.fullmatch(name or ""):
        raise _file_link_404()
    settings = get_settings()
    tenant = str(getattr(settings, "TENANT", "") or "").strip()
    project = str(getattr(settings, "PROJECT", "") or "").strip()
    try:
        rec = await attachment_links.read_link(
            request.app.state.redis_async, tenant=tenant, project=project, link_name=name, count=not head_only,
        )
    except Exception as exc:
        logger.info("file link refused: %s", type(exc).__name__)
        raise _file_link_404()
    headers = _file_link_headers(
        rec["file_name"], rec["media_type"], rec["size"], attachment_links.disposition(rec["media_type"]),
    )
    if head_only:
        return Response(status_code=200, headers=headers)
    store = getattr(request.app.state, "conversation_store", None)
    if store is None:
        logger.info("file link refused: no conversation store")
        raise _file_link_404()
    try:
        data = await store.backend.read_bytes_a(rec["rel_path"])
    except Exception as exc:
        logger.info("file link attachment not read: %s", type(exc).__name__)
        raise _file_link_404()
    if len(data) != rec["size"]:
        logger.info("file link attachment changed")
        raise _file_link_404()
    try:
        request.app.state.person_traffic.sent(tenant, project, rec["owner"], len(data))
    except Exception:  # counting never refuses a file
        logger.info("file link traffic not counted")
    return Response(content=data, status_code=200, headers=headers)


@router.get("/file/get/{name}")
async def file_link_get(name: str, request: Request):
    return await _file_link_serve(name, request, head_only=False)


@router.head("/file/get/{name}")
async def file_link_head(name: str, request: Request):
    return await _file_link_serve(name, request, head_only=True)
