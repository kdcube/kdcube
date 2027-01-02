# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Elena Viter

# chat/ingress/conversations/conversations.py
from __future__ import annotations

import uuid
from typing import Any, Dict, List, Optional
import logging
import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Body
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from kdcube_ai_app.apps.utils.request_trace import failed_answer, request_id_or_new
from kdcube_ai_app.apps.chat.ingress.resolvers import (
    require_auth,
    get_conversation_system,
    get_pg_pool,
)
from kdcube_ai_app.auth.AuthManager import RequireUser
from kdcube_ai_app.auth.http_refusals import refusal_for_caller
from kdcube_ai_app.auth.sessions import UserSession
from kdcube_ai_app.apps.chat.sdk.tools.citations import strip_base64_from_citables_artifact
from kdcube_ai_app.apps.chat.sdk.context.vector.conv_retention import (
    ConversationDeleteIncomplete,
    ConversationDeleteUnavailable,
)
from kdcube_ai_app.infra.plugin.bundle_registry import (
    load_persisted_registry_from_runtime_ctx,
    resolve_default_bundle_id_from_runtime_ctx,
)

"""
Conversations API

File: api/conversations/conversations.py
"""


logger = logging.getLogger("Conversations.API")


router = APIRouter()

# -------------------- Models --------------------

class ConversationListItem(BaseModel):
    conversation_id: str
    last_activity_at: Optional[str] = None
    started_at: Optional[str] = None
    title: Optional[str] = None
    forked_from: Optional[dict] = Field(
        default=None,
        description=(
            "Present on fork-seeded conversations (subagent children): "
            "{conversation_id, turn_id} of the parent turn that spawned it. "
            "Clients render such rows under their parent conversation."
        ),
    )

class ConversationListResponse(BaseModel):
    user_id: str
    items: List[ConversationListItem]

class ConversationFetchRequest(BaseModel):
    turn_ids: Optional[List[str]] = Field(default=None, description="If present, fetch only these turns")
    materialize: bool = Field(default=False, description="Fetch payloads from store for UI-visible items")
    days: int = Field(default=365, ge=1, le=3650)

class TurnFeedbackRequest(BaseModel):
    """
    User feedback on a specific turn.

    This single endpoint handles all feedback operations:
    - Add feedback: Set reaction to "ok", "not_ok", or "neutral"
    - Clear feedback: Set reaction to null

    Examples:
        {"reaction": "ok", "text": "Great!"}          # Add positive feedback
        {"reaction": "not_ok", "text": "Incorrect"}   # Add negative feedback
        {"reaction": "neutral", "text": "Note"}       # Add neutral comment
        {"reaction": null}                            # Clear feedback
    """
    reaction: Optional[str] = Field(
        None,
        description="Reaction: 'ok', 'not_ok', 'neutral', or null to clear. Required unless clearing."
    )
    text: Optional[str] = Field(
        default=None,
        max_length=1000,
        description="Optional feedback text (ignored when clearing)"
    )
    ts: Optional[str] = Field(
        default=None,
        description="Optional ISO8601 timestamp (defaults to now)"
    )

class TurnFeedbackResponse(BaseModel):
    """Response after applying or clearing feedback"""
    success: bool
    turn_id: str
    reaction: Optional[str] = None  # null when cleared
    message: str
    cleared: bool = Field(default=False, description="True if feedback was cleared")


class ConversationFeedbackTurnsRequest(BaseModel):
    turn_ids: Optional[List[str]] = Field(
        default=None,
        description="If provided, restrict to these exact turn IDs. If omitted, server discovers turns with feedbacks."
    )
    days: int = Field(default=365, ge=1, le=3650)


class FeedbackPeriodWindow(BaseModel):
    start: str
    end: str

class FeedbackCounts(BaseModel):
    total: int
    user: int
    machine: int
    ok: int
    not_ok: int
    neutral: int

class FeedbackTurnSummary(BaseModel):
    turn_id: str
    ts: Optional[str] = None
    feedbacks: Optional[List[dict]] = None   # structured from turn_log.feedbacks[]

class FeedbackConversationItem(BaseModel):
    conversation_id: str
    last_activity_at: Optional[str] = None
    started_at: Optional[str] = None
    feedback_counts: FeedbackCounts
    turns: Optional[List[FeedbackTurnSummary]] = None

class ConversationsInPeriodRequest(BaseModel):
    start: str = Field(..., description="ISO8601 timestamp, inclusive")
    end: str = Field(..., description="ISO8601 timestamp, inclusive")
    include_turns: bool = Field(default=False, description="When true, returns turn details with feedbacks")
    limit: int = Field(default=100, ge=1, le=500, description="Max conversations to return")
    cursor: Optional[str] = Field(default=None, description="Opaque pagination cursor")

class ConversationsInPeriodResponse(BaseModel):
    tenant: str
    project: str
    window: FeedbackPeriodWindow
    items: List[FeedbackConversationItem]
    next_cursor: Optional[str] = None

class ConversationStatus(BaseModel):
    conversation_id: str
    state: str            # idle | in_progress | error
    updated_at: Optional[str] = None
    meta: Optional[dict] = None

class ConversationDeleteResponse(BaseModel):
    conversation_id: str
    deletion_id: str = Field("", description="The deletion's record in the conversation deletion ledger")
    deleted_messages: int = Field(..., description="Rows deleted from conv_messages")
    deleted_storage_messages: int = Field(
        ..., description="Message blobs removed from storage (best-effort)"
    )
    deleted_storage_attachments: int = Field(
        ..., description="Attachment files removed from storage (best-effort)"
    )
    deleted_storage_executions: int = Field(
        ..., description="Execution snapshot files removed from storage (best-effort)"
    )

# -------------------- Endpoints --------------------


async def _resolve_bundle_id_or_default(
    tenant: str,
    project: str,
    bundle_id: Optional[str],
) -> str:
    if bundle_id:
        return bundle_id
    resolved = await resolve_default_bundle_id_from_runtime_ctx(router.state, tenant, project)
    if resolved:
        return resolved
    raise HTTPException(
        status_code=500,
        detail="Default bundle_id unavailable for this tenant/project",
    )


async def _resolve_allowed_bundle_ids_or_404(
    tenant: str,
    project: str,
    bundle_id: Optional[str] = None,
) -> List[str]:
    reg = await load_persisted_registry_from_runtime_ctx(router.state, tenant, project)
    bundles = list((getattr(reg, "bundles", None) or {}).keys())
    if not bundles:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if bundle_id:
        if bundle_id not in bundles:
            raise HTTPException(status_code=404, detail="Conversation not found")
        return [bundle_id]
    return bundles


async def _ensure_conversation_in_scope_or_404(
    tenant: str,
    project: str,
    *,
    user_id: str,
    conversation_id: str,
    bundle_id: Optional[str] = None,
) -> List[str]:
    allowed_bundle_ids = await _resolve_allowed_bundle_ids_or_404(tenant, project, bundle_id)
    details = await router.state.conversation_browser.get_conversation_details(
        user_id=user_id,
        conversation_id=conversation_id,
        bundle_id=bundle_id,
        bundle_ids=allowed_bundle_ids,
    )
    if not (details or {}).get("turns"):
        raise HTTPException(status_code=404, detail="Conversation not found")
    if await _conversation_being_deleted(user_id=user_id, conversation_id=conversation_id):
        # A conversation being deleted is gone for every reader and writer.
        raise HTTPException(status_code=404, detail="Conversation not found")
    return allowed_bundle_ids


async def _open_conversation_deletion(*, user_id: str, conversation_id: str) -> Optional[Dict[str, Any]]:
    index = getattr(router.state.conversation_browser, "idx", None)
    checker = getattr(index, "open_conversation_deletion", None)
    if checker is None:
        return None
    return await checker(user_id=user_id, conversation_id=conversation_id)


async def _conversation_being_deleted(*, user_id: str, conversation_id: str) -> bool:
    return bool(await _open_conversation_deletion(user_id=user_id, conversation_id=conversation_id))

@router.get("/{tenant}/{project}", response_model=ConversationListResponse)
async def list_conversations(
        tenant: str,
        project: str,
        last_n: Optional[int] = Query(default=None, ge=1, le=500),
        started_after: Optional[str] = Query(default=None, description="ISO8601 timestamp"),
        days: int = Query(default=365, ge=1, le=3650),
        include_titles: bool = Query(default=True),
        bundle_id: Optional[str] = Query(
            default=None,
            description="If omitted, the default bundle_id from the active bundle registry is used.",
        ),
        agent_id: Optional[str] = Query(
            default=None,
            description="If omitted, not filtered by owning agent.",
        ),
        session: UserSession = Depends(require_auth(RequireUser())),
):
    if not session.user_id:
        raise refusal_for_caller(session, 401, "No user in session")

    # parse started_after if provided
    sa: Optional[datetime.datetime] = None
    if started_after:
        try:
            sa = datetime.datetime.fromisoformat(started_after.replace("Z", "+00:00"))
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid started_after timestamp")

    bundle_id = await _resolve_bundle_id_or_default(tenant, project, bundle_id)

    data = await router.state.conversation_browser.list_conversations(
        user_id=session.user_id,
        last_n=last_n,
        started_after=sa,
        days=days,
        include_titles=include_titles,
        bundle_id=bundle_id,
        agent_id=agent_id,
    )
    return data

@router.get("/{tenant}/{project}/{conversation_id}/status", response_model=ConversationStatus)
async def conversation_status(tenant: str, project: str, conversation_id: str, session: UserSession = Depends(require_auth(RequireUser()))):
    if not session.user_id:
        raise refusal_for_caller(session, 401, "No user in session")
    allowed_bundle_ids = await _ensure_conversation_in_scope_or_404(
        tenant,
        project,
        user_id=session.user_id,
        conversation_id=conversation_id,
    )
    st = await router.state.conversation_browser.get_conversation_state(
        user_id=session.user_id,
        conversation_id=conversation_id,
        bundle_ids=allowed_bundle_ids,
        missing_as_idle=True,
    )
    return ConversationStatus(conversation_id=conversation_id, **st)

@router.get("/{tenant}/{project}/{conversation_id}/details")
async def conversation_details(
        tenant: str,
        project: str,
        conversation_id: str,
        bundle_id: Optional[str] = Query(
            default=None,
            description="If omitted, conversation details are not filtered by bundle_id and bundle ids are inferred from stored rows.",
        ),
        agent_id: Optional[str] = Query(
            default=None,
            description="If omitted, not filtered by owning agent.",
        ),
        session: UserSession = Depends(require_auth(RequireUser())),
):
    if not session.user_id:
        raise refusal_for_caller(session, 401, "No user in session")
    allowed_bundle_ids = await _ensure_conversation_in_scope_or_404(
        tenant,
        project,
        user_id=session.user_id,
        conversation_id=conversation_id,
        bundle_id=bundle_id,
    )

    out = await router.state.conversation_browser.get_conversation_details(
        user_id=session.user_id,
        conversation_id=conversation_id,
        bundle_id=bundle_id,
        bundle_ids=allowed_bundle_ids,
        agent_id=agent_id
    )
    if not (out or {}).get("turns"):
        raise HTTPException(status_code=404, detail="Conversation not found")
    #  Shape is:
    # {
    #   'conversation_id': ...,
    #   'conversation_title': ...,
    #   'last_activity_at': ...,
    #   'started_at': ...,
    #   'bundle_id': '...',      # present only when all returned rows share one bundle
    #   'bundle_ids': ['...'],   # inferred distinct bundle ids from fetched rows
    #   'turns': [ { 'artifacts': [...], 'ts_first': ..., 'ts_last': ..., 'turn_id': ..., 'bundle_id': '...' } ],
    #   'user_id': ...
    # }
    return out


@router.post("/{tenant}/{project}/{conversation_id}/fetch")
async def fetch_conversation(
        tenant: str,
        project: str,
        conversation_id: str,
        req: ConversationFetchRequest = Body(...),
        bundle_id: Optional[str] = Query(
            default=None,
            description="If omitted, conversation fetch is not filtered by bundle_id and bundle ids are inferred from stored rows.",
        ),
        agent_id: Optional[str] = Query(
            default=None,
            description="If omitted, not filtered by owning agent.",
        ),
        session: UserSession = Depends(require_auth(RequireUser())),
):
    """
    Fetch UI-visible artifacts for a conversation. Optional:
      - restrict to a set of turn_ids
      - materialize payloads from store
    """
    if not session.user_id:
        raise refusal_for_caller(session, 401, "No user in session")
    allowed_bundle_ids = await _ensure_conversation_in_scope_or_404(
        tenant,
        project,
        user_id=session.user_id,
        conversation_id=conversation_id,
        bundle_id=bundle_id,
    )

    data = await router.state.conversation_browser.fetch_conversation_artifacts(
        user_id=session.user_id,
        conversation_id=conversation_id,
        turn_ids=(req.turn_ids or None),
        materialize=bool(req.materialize),
        days=int(req.days),
        bundle_id=bundle_id,
        bundle_ids=allowed_bundle_ids,
        agent_id=agent_id
    )
    if not (data or {}).get("turns"):
        raise HTTPException(status_code=404, detail="Conversation not found")
    for turn in (data or {}).get("turns", []):
        for artifact in turn.get("artifacts", []):
            strip_base64_from_citables_artifact(artifact)

    # Shape is:
    # {
    #   "user_id": ...,
    #   "conversation_id": ...,
    #   "bundle_id": "...",      # present only when all returned artifacts share one bundle
    #   "bundle_ids": ["..."],   # inferred distinct bundle ids from fetched rows
    #   "forked_from": {"conversation_id": "...", "turn_id": "..."},
    #                            # present when this conversation is a fork-seeded
    #                            # (subagent child) conversation
    #   "turns": [
    #       {"turn_id": "t1",
    #        "forks": [{"child_conversation_id": "...", "charter_goal": "...", "agent_title": "...", "forked_at": "..."}],
    #                            # present when the turn delegated subagents;
    #                            # each child conversation is fetchable through
    #                            # this same endpoint by the same user
    #        "artifacts": [
    #           {"message_id": "...", "type": "...", "ts": "...", "hosted_uri": "...", "bundle_id": "...", ["data": {...}]}
    #       ]},
    #       ...
    #   ]
    # }
    return data

@router.delete(
    "/{tenant}/{project}/{conversation_id}",
    response_model=ConversationDeleteResponse,
)
async def delete_conversation(
        tenant: str,
        project: str,
        conversation_id: str,
        session: UserSession = Depends(require_auth(RequireUser())),
):
    """
    Hard-delete a conversation (and related artifacts) for the authenticated user.

    This will:
      - remove all index rows for this {user_id, conversation_id} (including state, logs, reactions, etc.)
      - best-effort delete message JSONs, attachments, and execution artifacts in storage.

    NOTE: This operation is irreversible.
    """
    if not session.user_id:
        raise refusal_for_caller(session, 401, "No user in session")
    # Deleting again finishes a deletion that did not complete, even when its
    # messages are already gone.
    finishing = await _conversation_being_deleted(user_id=session.user_id, conversation_id=conversation_id)
    if finishing:
        allowed_bundle_ids = await _resolve_allowed_bundle_ids_or_404(tenant, project, None)
    else:
        allowed_bundle_ids = await _ensure_conversation_in_scope_or_404(
            tenant,
            project,
            user_id=session.user_id,
            conversation_id=conversation_id,
        )

    # Resolve user_type as the string used when writing messages (e.g. "standard")
    raw_user_type = getattr(session, "user_type", "standard")
    user_type_str = getattr(raw_user_type, "value", str(raw_user_type))

    inferred_bundle_id = None
    details = None
    try:
        details = await router.state.conversation_browser.get_conversation_details(
            user_id=session.user_id,
            conversation_id=conversation_id,
            bundle_id=None,
            bundle_ids=allowed_bundle_ids,
        )
        inferred_bundle_id = (details or {}).get("bundle_id")
    except Exception:
        inferred_bundle_id = None
    if not finishing and not (details or {}).get("turns"):
        raise HTTPException(status_code=404, detail="Conversation not found")

    async def _announce_deleted() -> None:
        await router.state.chat_comm.emit_conversation_status(
            request_id=request_id_or_new(),
            tenant=tenant,
            project=project,
            bundle_id=inferred_bundle_id,
            user_id=session.user_id or session.fingerprint,
            session_id=session.session_id,
            conversation_id=conversation_id,
            state="deleted",
            target_sid=None,  # session-broadcast
        )

    from kdcube_ai_app.apps.chat.sdk.runtime.conversation_lock import (
        ConversationDeleteInProgress, ConversationTurnRunning, conversation_lock_key, hold_conversation_lock,
    )

    try:
        # A conversation cannot be deleted while a turn runs: the turn would keep
        # writing to it. Holding the processor's conversation lock refuses at
        # once while a turn runs, and keeps any new turn from starting until
        # the deletion is done.
        async with hold_conversation_lock(
            router.state.redis_async,
            conversation_lock_key(tenant=tenant, project=project, user_id=session.user_id,
                                  conversation_id=conversation_id),
            owner="conversation-delete",
        ):
            result = await router.state.conversation_browser.delete_conversation(
                tenant=tenant,
                project=project,
                user_id=session.user_id,
                conversation_id=conversation_id,
                user_type=user_type_str,
                bundle_id=None,
                bundle_ids=allowed_bundle_ids,
            )
    except ConversationDeleteInProgress as e:
        raise HTTPException(
            status_code=409,
            detail={"code": e.code, "message": "This conversation is already being deleted."},
        )
    except ConversationTurnRunning as e:
        raise HTTPException(
            status_code=409,
            detail={"code": e.code,
                    "message": "The conversation is still running and cannot be deleted. "
                               "Wait until the answer is finished, then delete it."},
        )
    except HTTPException:
        raise
    except ConversationDeleteIncomplete as e:
        # The deletion is recorded and the conversation is already hidden; it
        # finishes automatically.
        logger.warning(f"Conversation delete accepted, not finished: conversation={conversation_id} "
                       f"deletion={e.deletion_id}: {e}")
        await _announce_deleted()
        return JSONResponse(
            status_code=202,
            content={"status": "accepted", "conversation_id": conversation_id, "deletion_id": e.deletion_id,
                     "message": "The conversation is deleted and no longer available; "
                                "removing its data finishes automatically."},
        )
    except ConversationDeleteUnavailable as e:
        # Nothing was deleted; the client may retry.
        logger.warning(f"Conversation delete refused for now: conversation={conversation_id} code={e.code}: {e}")
        raise HTTPException(
            status_code=503,
            detail={"code": e.code, "message": str(e)},
            headers={"Retry-After": str(e.retry_after_s)},
        )
    except Exception as e:
        logger.error(
            f"Failed to delete conversation={conversation_id} for user={session.user_id}: {e}",
            exc_info=True,
        )
        raise HTTPException(
            status_code=500,
            detail=failed_answer("Deleting the conversation"),
        )
    if not finishing and result.get("deleted_messages", 0) == 0:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if finishing:
        # This run covers the bundles allowed now; an earlier deletion recorded
        # with more of them stays open until the resume job finishes it.
        remaining = await _open_conversation_deletion(user_id=session.user_id, conversation_id=conversation_id)
        if remaining:
            await _announce_deleted()
            return JSONResponse(
                status_code=202,
                content={"status": "accepted", "conversation_id": conversation_id,
                         "deletion_id": str(remaining.get("deletion_id") or ""),
                         "message": "The conversation is deleted and no longer available; "
                                    "removing its data finishes automatically."},
            )

    await _announce_deleted()
    return ConversationDeleteResponse(
        conversation_id=conversation_id,
        deletion_id=str(result.get("deletion_id") or ""),
        deleted_messages=result.get("deleted_messages", 0),
        deleted_storage_messages=result.get("deleted_storage_messages", 0),
        deleted_storage_attachments=result.get("deleted_storage_attachments", 0),
        deleted_storage_executions=result.get("deleted_storage_executions", 0),
    )


@router.post("/{tenant}/{project}/{conversation_id}/turns/{turn_id}/feedback", response_model=TurnFeedbackResponse)
async def submit_turn_feedback(
        tenant: str,
        project: str,
        conversation_id: str,
        turn_id: str,
        req: TurnFeedbackRequest = Body(...),
        session: UserSession = Depends(require_auth(RequireUser())),
):
    """
    Submit, update, or clear user feedback for a specific turn.

    This single endpoint handles all feedback operations:

    **Add/Update Feedback:**
    - Set reaction to "ok", "not_ok", or "neutral"
    - Optionally include text
    - Replaces any previous user feedback on this turn

    **Clear Feedback:**
    - Set reaction to null
    - Removes all user feedback from this turn

    Args:
        conversation_id: The conversation ID
        turn_id: The turn ID to provide feedback on
        req: Feedback request with reaction and optional text

    Returns:
        TurnFeedbackResponse with success status and cleared flag

    Examples:
        # Add positive feedback
        POST /conversations/{conv_id}/turns/{turn_id}/feedback
        {
            "reaction": "ok",
            "text": "Great explanation!"
        }

        # Add neutral comment
        POST /conversations/{conv_id}/turns/{turn_id}/feedback
        {
            "reaction": "neutral",
            "text": "Note for later"
        }

        # Clear feedback
        POST /conversations/{conv_id}/turns/{turn_id}/feedback
        {
            "reaction": null
        }
    """
    if not session.user_id:
        raise refusal_for_caller(session, 401, "No user in session")

    try:
        await _ensure_conversation_in_scope_or_404(
            tenant,
            project,
            user_id=session.user_id,
            conversation_id=conversation_id,
        )
        # Get tenant, project info from session or config
        user_type = session.user_type if hasattr(session, 'user_type') else 'standard'

        # CASE 1: Clear feedback (reaction is null)
        if req.reaction is None:
            removed = await router.state.conversation_browser.remove_user_reaction(
                turn_id=turn_id,
                user_id=session.user_id,
                conversation_id=conversation_id
            )
            # Also scrub mirrored entries from turn log
            _ = await router.state.conversation_browser.clear_user_feedback_in_turn_log(
                tenant=tenant,
                project=project,
                user=session.user_id,
                user_type=user_type.value,
                conversation_id=conversation_id,
                turn_id=turn_id,
                bundle_id=None,
            )

            logger.info(
                f"User feedback cleared: user={session.user_id}, "
                f"conversation={conversation_id}, turn={turn_id}, "
                f"removed={removed}"
            )

            return TurnFeedbackResponse(
                success=True,
                turn_id=turn_id,
                reaction=None,
                message="Feedback cleared" if removed else "No feedback to clear",
                cleared=True
            )

        # CASE 2: Add/update feedback (reaction is not null)
        # Validate reaction value
        if req.reaction not in ("ok", "not_ok", "neutral"):
            raise HTTPException(
                status_code=400,
                detail="reaction must be 'ok', 'not_ok', 'neutral', or null"
            )

        # Build reaction payload
        feedback_ts = req.ts or (datetime.datetime.utcnow().isoformat() + "Z")

        reaction = {
            "turn_id": turn_id,
            "text": req.text or "",
            "confidence": 1.0,  # User feedback is always high confidence
            "ts": feedback_ts,
            "reaction": req.reaction,
            "origin": "user",
        }

        # 1) Append reaction to turn log (this handles removing old user reactions)
        await router.state.conversation_browser.append_reaction_to_turn_log(
            turn_id=turn_id,
            reaction=reaction,
            tenant=tenant,
            project=project,
            user=session.user_id,
            fingerprint=None,
            user_type=user_type.value,
            conversation_id=conversation_id,
            bundle_id=None,
            origin="user",
        )

        # 2) Apply feedback to the turn log itself (update the turn log artifact)
        result = await router.state.conversation_browser.apply_feedback_to_turn_log(
            tenant=tenant,
            project=project,
            user=session.user_id,
            user_type=user_type.value,
            conversation_id=conversation_id,
            turn_id=turn_id,
            bundle_id=None,
            feedback={
                "text": req.text or "",
                "confidence": 1.0,
                "ts": feedback_ts,
                "from_turn_id": turn_id,  # Self-referential for user feedback
                "origin": "user",
                "reaction": req.reaction,
            }
        )

        if result is None:
            # Turn log not found
            raise HTTPException(
                status_code=404,
                detail=f"Turn log not found for turn_id={turn_id}"
            )

        logger.info(
            f"User feedback applied: user={session.user_id}, "
            f"conversation={conversation_id}, turn={turn_id}, "
            f"reaction={req.reaction}, has_text={bool(req.text)}"
        )

        return TurnFeedbackResponse(
            success=True,
            turn_id=turn_id,
            reaction=req.reaction,
            message="Feedback applied successfully",
            cleared=False
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to apply user feedback: {e}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail=failed_answer("Saving the feedback")
        )

@router.post("/{tenant}/{project}/{conversation_id}/turns-with-feedbacks")
async def fetch_turns_with_feedbacks(
        tenant: str,
        project: str,
        conversation_id: str,
        req: ConversationFeedbackTurnsRequest = Body(...),
        session: UserSession = Depends(require_auth(RequireUser())),
):
    """
    Return all turns in a conversation that have feedbacks (or reactions), each with:
      - turn_id
      - full turn_log object (materialized)
      - assistant message (materialized)
      - user message (materialized)
      - feedbacks array (from the turn log payload)

    Optional:
      - limit to specific turn_ids.
    """
    if not session.user_id:
        raise refusal_for_caller(session, 401, "No user in session")

    try:
        await _ensure_conversation_in_scope_or_404(
            tenant,
            project,
            user_id=session.user_id,
            conversation_id=conversation_id,
        )
        data = await router.state.conversation_browser.fetch_turns_with_feedbacks(
            user_id=session.user_id,
            conversation_id=conversation_id,
            turn_ids=(req.turn_ids or None),
            days=int(req.days),
        )
        # Shape:
        # {
        #   "user_id": ...,
        #   "conversation_id": ...,
        #   "bundle_id": "...",      # present only when all returned turns share one bundle
        #   "bundle_ids": ["..."],   # inferred distinct bundle ids from fetched rows
        #   "turns": [
        #       {
        #           "turn_id": "...",
        #           "bundle_id": "...",   # inferred from fetched turn rows
        #           "turn_log": { ... },   # full object
        #           "assistant": { ... }, # item with payload
        #           "user": { ... },      # item with payload
        #           "feedbacks": [ ... ], # from the turn log
        #           "reactions": [ ... ]  # optional raw reaction artifacts
        #       },
        #       ...
        #   ]
        # }
        return data

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to fetch turns-with-feedbacks for conversation={conversation_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=failed_answer("Reading the feedback"))

@router.post("/{tenant}/{project}/feedback/conversations-in-period", response_model=ConversationsInPeriodResponse)
async def conversations_with_feedbacks_in_period(
        tenant: str,
        project: str,
        req: ConversationsInPeriodRequest = Body(...),
        session: UserSession = Depends(require_auth(RequireUser())),
):
    """
    Aggregate conversations (and optionally turns) that have feedback reactions within a time window.

    Input:
      - start/end (ISO8601, inclusive)
      - include_turns: when true, also materializes involved turns and returns `feedbacks` + `reactions`
      - limit/cursor: pagination over conversations

    Output:
      - items[] per conversation with feedback_counts {total,user,machine,ok,not_ok,neutral}
      - optionally turns[] with per-turn summaries (id, ts, feedbacks[], reactions[])
      - next_cursor for pagination

    Notes:
      - Scopes to the authenticated user and the given {tenant}/{project}
      - Counts are derived from artifacts tagged 'kind:turn.log.reaction'
      - Turn details (when include_turns=true) are materialized similarly to /turns-with-feedbacks
    """
    if not session.user_id:
        raise refusal_for_caller(session, 401, "No user in session")

    # Validate & parse timestamps
    try:
        start_dt = datetime.datetime.fromisoformat(req.start.replace("Z", "+00:00"))
        end_dt = datetime.datetime.fromisoformat(req.end.replace("Z", "+00:00"))
        if end_dt < start_dt:
            raise ValueError("end must be >= start")
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid start/end timestamp format (use ISO8601)")

    try:
        # Keep the implementation detail in the conversation_browser to match your existing architecture
        # and to allow swapping storage/index strategies without touching the API surface.
        bundle_id = await resolve_default_bundle_id_from_runtime_ctx(router.state, tenant, project)

        result = await router.state.conversation_browser.fetch_feedback_conversations_in_period(
            user_id=session.user_id,
            tenant=tenant,
            project=project,
            start_iso=req.start,
            end_iso=req.end,
            include_turns=bool(req.include_turns),
            limit=int(req.limit),
            cursor=(req.cursor or None),
            bundle_id=bundle_id,
        )

        # Expected shape of `result`:
        # {
        #   "tenant": "...",
        #   "project": "...",
        #   "window": { "start": "...", "end": "..." },
        #   "items": [
        #       {
        #         "conversation_id": "...",
        #         "last_activity_at": "...",
        #         "started_at": "...",
        #         "feedback_counts": { "total": 7, "user": 3, "machine": 4, "ok": 4, "not_ok": 2, "neutral": 1 },
        #         "turns": [
        #           {
        #             "turn_id": "...",
        #             "ts": "...",
        #             "feedbacks": [ ... ],   # from turn_log.payload.turn_log.feedbacks[]
        #           }
        #         ]
        #       }
        #   ],
        #   "next_cursor": "opaque-string-or-null"
        # }

        # Validate minimal keys; raise if backend returns unexpected shape
        if not isinstance(result, dict) or "items" not in result or "window" not in result:
            raise RuntimeError("Backend returned unexpected shape")

        return ConversationsInPeriodResponse(**result)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to summarize conversations with feedbacks in period: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=failed_answer("Reading the feedback"))
