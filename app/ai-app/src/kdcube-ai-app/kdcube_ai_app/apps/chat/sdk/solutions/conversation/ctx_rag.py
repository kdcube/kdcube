# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Elena Viter

# chat/sdk/solutions/conversation/ctx_rag.py

from __future__ import annotations

import datetime, hashlib, traceback, logging
import pathlib, json, asyncio
from typing import Optional, Sequence, List, Dict, Any, Union, Callable

from kdcube_ai_app.apps.chat.sdk.util import _turn_id_from_tags_safe, ts_key, isoz
from kdcube_ai_app.infra.service_hub.inventory import ModelServiceBase
from kdcube_ai_app.apps.chat.sdk.runtime.harness.timeline.payload import (
    TIMELINE_KIND,
    SOURCES_POOL_KIND,
    parse_timeline_payload,
)
from kdcube_ai_app.apps.chat.sdk.runtime.harness.timeline.turn_view import (
    build_turn_view,
)
import kdcube_ai_app.apps.chat.sdk.tools.citations as citation_utils

from kdcube_ai_app.apps.chat.sdk.storage.conversation_store import ConversationStore, MAX_CONCURRENT_ARTIFACT_FETCHES
from kdcube_ai_app.apps.chat.sdk.context.vector.conv_index import ConvIndex
from kdcube_ai_app.apps.chat.sdk.context.vector.conv_retention import (
    DELETE_LOCK_WAIT_S,
    ConversationDeleteUnavailable,
)
from kdcube_ai_app.apps.chat.sdk.runtime.user_inputs import iter_turn_user_input_entries

logger = logging.getLogger(__name__)
TURN_LOG_TAGS_BASE = ["kind:turn.log", "artifact:turn.log"]

# --- Rank-weight knob for rrf_hybrid fusion (see search_context) ---
# Keys callers may tune. `semantic` scales the semantic (embedding) arm's RRF
# contribution, `lexical` scales BOTH the lexical (BM25F) and trigram arms,
# `recency` scales the recency lift. All default to 1.0, which reproduces the
# unweighted fusion math exactly.
RANK_WEIGHT_KEYS = ("semantic", "lexical", "recency")
RANK_WEIGHT_MIN = 0.0
RANK_WEIGHT_MAX = 2.0


def normalize_rank_weights(raw: Any) -> Optional[Dict[str, float]]:
    """Normalize a loose rank-weights mapping into {semantic|lexical|recency: float}.

    - None / empty / non-mapping input -> None (callers then omit the knob so
      the default scoring path stays byte-identical).
    - Unknown keys and non-numeric values are dropped.
    - Values are clamped to [RANK_WEIGHT_MIN, RANK_WEIGHT_MAX] ([0, 2]).
    - Returns None when nothing usable remains.
    """
    if not isinstance(raw, dict) or not raw:
        return None
    out: Dict[str, float] = {}
    for key in RANK_WEIGHT_KEYS:
        if key not in raw:
            continue
        try:
            value = float(raw[key])
        except (TypeError, ValueError):
            continue
        if value != value:  # NaN
            continue
        out[key] = min(RANK_WEIGHT_MAX, max(RANK_WEIGHT_MIN, value))
    return out or None

UI_ARTIFACT_TAGS = {
    "artifact:conv.artifacts.stream",
    "artifact:user.attachment",
    "artifact:turn.log.reaction",
    "artifact:conv.user_shortcuts",
    "artifact:conv.artifacts.events",
    "chat:user",
    "chat:assistant"
}

SOURCES_POOL_ARTIFACT_TAG = f"artifact:{SOURCES_POOL_KIND}"

FINGERPRINT_KIND = "artifact:turn.fingerprint.v1"
CONV_START_FPS_TAG = "conv.start"
TURNS_SUMMARY_TAG = "conv.range.summary"
CONVERSATION_TRANSCRIPT_INDEX_LABEL = "conversation"
MINIMAL_TURN_TRANSCRIPT_TAG = "projection:minimal.turn.log"

# Block types a subagent completion folds into the continuation turn's timeline
# (converged / failed). Such a turn's triggering input was authored by the
# helper, so on fetch it surfaces as the turn's user-input record carrying the
# helper persona rather than a "You" bubble.
_SUBAGENT_COMPLETION_BLOCK_TYPES = {"subagent.converged", "subagent.failed"}


def _subagent_completion_persona_from_block_meta(meta: Dict[str, Any]) -> Dict[str, Any]:
    """The authored_by/agent_title/handoff persona a folded subagent-completion
    block carries, or ``{}``.

    The completion's facts ride the folded block meta both at the lane payload's
    top level (``meta.payload``) and inside the accepted event body
    (``meta.event.payload.event``); scanning both keeps the read robust to how
    the block was materialized. ``handoff`` is present only when the helper
    reported one."""
    if not isinstance(meta, dict):
        return {}
    candidates: List[Dict[str, Any]] = []
    payload = meta.get("payload")
    if isinstance(payload, dict):
        candidates.append(payload)
        body = payload.get("event")
        if isinstance(body, dict):
            candidates.append(body)
    event = meta.get("event")
    if isinstance(event, dict):
        event_payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        event_body = event_payload.get("event") if isinstance(event_payload.get("event"), dict) else {}
        if event_body:
            candidates.append(event_body)
    for candidate in candidates:
        if str(candidate.get("authored_by") or "").strip().lower() != "agent":
            continue
        persona: Dict[str, Any] = {
            "authored_by": "agent",
            "agent_title": str(candidate.get("agent_title") or ""),
        }
        handoff = str(candidate.get("handoff") or "").strip()
        if handoff:
            persona["handoff"] = handoff
        return persona
    return {}

def unwrap_payload(p: dict) -> dict:
    """
    Accepts either a raw payload dict or a message record dict (with a 'payload' field)
    and returns the payload content. If the payload itself is another message record
    (legacy double-wrap), unwrap one extra level.
    """
    if not isinstance(p, dict):
        return {}

    def _looks_like_record(d: dict) -> bool:
        if not isinstance(d, dict):
            return False
        # Message records have a payload plus at least one of these fields.
        return "payload" in d and any(k in d for k in ("role", "meta", "text", "timestamp", "message_id"))

    cur = p
    if _looks_like_record(cur):
        cur = cur.get("payload") or {}
    # Handle legacy double-wrapped payloads
    if _looks_like_record(cur):
        cur = cur.get("payload") or {}
    return cur or {}


def _timeline_forked_from(timeline_metadata: Any) -> Optional[Dict[str, Any]]:
    """The conversation's fork backref from its timeline index metadata.

    A fork-seeded conversation (subagent child) stores
    ``forked_from: {conversation_id, turn_id}`` on its timeline artifact;
    conversation fetch/list/details surface it so clients can anchor the
    conversation under its parent."""
    forked_from = (timeline_metadata or {}).get("forked_from") if isinstance(timeline_metadata, dict) else None
    if isinstance(forked_from, dict) and forked_from.get("conversation_id"):
        return forked_from
    return None

class ContextRAGClient:
    def __init__(self, *,
                 conv_idx: ConvIndex,
                 store: ConversationStore,
                 model_service: ModelServiceBase):
        self.idx = conv_idx
        self.store = store
        self.model_service = model_service

    def _load_ctx(self, ctx: Optional[dict]) -> dict:
        if ctx is not None:
            return ctx
        from kdcube_ai_app.infra.accounting import _get_context
        context = _get_context()
        context_snapshot = context.to_dict()
        return context_snapshot

    def _scope_from_ctx(self, ctx: dict, *,
                        user_id=None, conversation_id=None, turn_id=None, bundle_id=None) -> tuple[str, Optional[str], Optional[str]]:
        user = user_id or ctx.get("user_id")
        conv = conversation_id or ctx.get("conversation_id")
        bundle = bundle_id or ctx.get("bundle_id") or ctx.get("app_bundle_id")
        return user, conv, bundle

    async def fetch_conversation_sources_pool(
        self,
        *,
        user_id: str,
        conversation_id: str,
        days: int = 365,
        bundle_id: Optional[str] = None,
        bundle_ids: Optional[Sequence[str]] = None,
        ctx: Optional[dict] = None,
    ) -> Dict[str, Any]:
        """
        Load the latest persisted conversation timeline metadata and return its
        conversation-level sources_pool.

        This intentionally mirrors the timeline lookup in fetch_conversation_artifacts
        without materializing turn artifacts.
        """
        query_ctx = dict(self._load_ctx(ctx) or {})
        if bundle_id is None:
            query_ctx.pop("bundle_id", None)
            query_ctx.pop("app_bundle_id", None)

        conversation_title = None
        conversation_started_at = None
        sources_pool: List[Dict[str, Any]] = []
        timeline_bundle_id = None
        try:
            res_ws = await self.recent(
                kinds=(f"artifact:{TIMELINE_KIND}",),
                roles=("artifact",),
                limit=1,
                days=days,
                user_id=user_id,
                conversation_id=conversation_id,
                with_payload=False,
                bundle_id=bundle_id,
                bundle_ids=bundle_ids,
                ctx=query_ctx,
            )
            ws_items = list(res_ws.get("items") or [])
            if ws_items:
                timeline_metadata = ws_items[0]
                timeline_bundle_id = timeline_metadata.get("bundle_id")
                timeline_payload = json.loads(timeline_metadata.get("text") or "{}") or {}
                title = (timeline_payload.get("conversation_title") or "").strip()
                if title:
                    conversation_title = title
                conversation_started_at = (timeline_payload.get("conversation_started_at") or "").strip() or None
                if isinstance(timeline_payload.get("sources_pool"), list):
                    sources_pool = [r for r in (timeline_payload.get("sources_pool") or []) if isinstance(r, dict)]
        except Exception:
            logger.exception(
                "fetch_conversation_sources_pool failed conversation_id=%s",
                conversation_id,
            )
            sources_pool = []
            conversation_title = None
            conversation_started_at = None
            timeline_bundle_id = None

        return {
            "user_id": user_id,
            "conversation_id": conversation_id,
            "conversation_title": conversation_title,
            "conversation_started_at": conversation_started_at,
            "timeline_bundle_id": timeline_bundle_id,
            "sources_pool": sources_pool,
        }

    async def _materialize_payloads_for_items(
            self,
            items: List[Dict[str, Any]],
            *,
            s3_field: str = "hosted_uri",
            out_field: str = "payload",
            max_concurrent: int = MAX_CONCURRENT_ARTIFACT_FETCHES,
    ) -> None:
        """
        Concurrently load message JSONs for items, storing the result under `out_field`.

        - Does NOT drop items on failure: if get_message() fails, item is left as-is.
        - Strips 'embedding' from the loaded record to save memory.
        - Uses a per-process semaphore to avoid unbounded fan-out.
        """
        if not items:
            return

        sem = asyncio.Semaphore(max_concurrent)

        async def _one(item: Dict[str, Any]) -> None:
            hosted_uri = item.get(s3_field)
            if not hosted_uri:
                return

            async with sem:
                try:
                    data = await self.store.get_message(hosted_uri)
                except Exception:
                    # Keep item, just skip payload
                    return

            if isinstance(data, dict) and "embedding" in data:
                # Avoid mutating shared dicts accidentally
                data = dict(data)
                data.pop("embedding", None)

            if isinstance(data, dict):
                # Merge full record (meta, payload, timestamps) onto the item.
                for key, value in data.items():
                    item[key] = value

            if isinstance(data, dict) and isinstance(data.get("payload"), dict):
                item[out_field] = data.get("payload")
            else:
                item[out_field] = data

        await asyncio.gather(*(_one(it) for it in items if it.get(s3_field)))

    async def _materialize_artifact(
            self,
            item: Dict[str, Any],
            sem: asyncio.Semaphore,
    ) -> bool:
        """
        Enrich an artifact item with its message data.

        Returns:
          True  -> keep this artifact
          False -> drop this artifact (payload/meta missing)

        On read error we keep the artifact but set data=None
        (matches previous behavior where we did `item["data"] = None` in except).
        """
        hosted_uri = item.get("hosted_uri")
        if not hosted_uri:
            return True

        async with sem:
            try:
                data = await self.store.get_message(hosted_uri) or {}
            except Exception:
                # Best-effort: keep artifact but signal missing body
                item["data"] = None
                return True

        # Strip embedding if present
        if "embedding" in data:
            data.pop("embedding", None)

        payload = data.get("payload") or {}
        meta = data.get("meta") or {}

        # In the old code, this caused a `continue` => artifact was not appended
        if not payload or not meta:
            return False

        kind = meta.get("kind")

        item["data"] = data
        return True


    # ---------- public API ----------

    async def search(
            self,
            *,
            query: Optional[str] = None,
            embedding: Optional[Sequence[float]] = None,
            kinds: Optional[Sequence[str]] = None,
            scope: str = "conversation",
            days: int = 90,
            top_k: int = 12,
            include_deps: bool = True,
            half_life_days: float = 7.0,
            ctx: Optional[dict] = None,
            user_id: Optional[str] = None,
            conversation_id: Optional[str] = None,
            turn_id: Optional[str] = None,
            roles: tuple[str,...] = ("artifact","assistant","user"),
            with_payload: bool = False,
            sort: str = "hybrid",
            any_tags: Optional[Sequence[str]] = None,
            all_tags: Optional[Sequence[str]] = None,
            not_tags: Optional[Sequence[str]] = None,
            timestamp_filters: Optional[List[Dict[str, Any]]] = None,
            bundle_id: Optional[str] = None,
    ) -> dict:
        """
        Semantic/Hybrid search (needs embedding unless provided).
        """
        ctx_loaded = self._load_ctx(ctx)
        user, conv, bundle = self._scope_from_ctx(
            ctx_loaded, user_id=user_id, conversation_id=conversation_id,
            turn_id=turn_id, bundle_id=bundle_id
        )

        qvec = list(embedding) if embedding is not None else None
        if qvec is None and query and self.model_service:
            [qvec] = await self.model_service.embed_texts([query])
        # if qvec is None:
        #     # If caller truly wants recency-only, use .recent() instead of .search().
        #     raise ValueError("search() needs either 'embedding' or 'query' to create one. For recency, call recent().")

        rows = await self.idx.search_context(
            user_id=user,
            conversation_id=(conv or None),
            turn_id=turn_id,
            query_embedding=qvec,
            top_k=top_k,
            days=days,
            scope=scope,
            roles=roles,
            kinds=kinds,
            half_life_days=half_life_days,
            include_deps=include_deps,
            sort=sort,
            timestamp_filters=timestamp_filters,
            any_tags=any_tags,
            all_tags=all_tags,
            not_tags=not_tags,
            bundle_id=bundle,
        )

        items = []
        for r in rows:
            item = {
                "id": r["id"],
                "message_id": r["message_id"],
                "role": r["role"],
                "text": r.get("text") or "",
                "ts": r["ts"].isoformat() if hasattr(r["ts"], "isoformat") else r["ts"],
                "tags": list(r.get("tags") or []),
                "score": float(r.get("score") or 0.0),
                "sim": float(r.get("sim") or 0.0),
                "rec": float(r.get("rec") or 0.0),
                "turn_id": r.get("turn_id"),
                "bundle_id": r.get("bundle_id"),
                "hosted_uri": r.get("hosted_uri"),
            }
            if include_deps and "deps" in r:
                item["deps"] = r["deps"]
            items.append(item)

        if with_payload:
            await self._materialize_payloads_for_items(
                items,
                s3_field="hosted_uri",
                out_field="payload",
            )

        return {"items": items}

    async def runtime_ctx(self,
                          ctx: Optional[dict] = None,
                          user_id: str = None,
                          conversation_id: str = None,
                          bundle_id: str = None):
        ctx_loaded = self._load_ctx(ctx)
        user, conv, bundle = self._scope_from_ctx(
            ctx_loaded, user_id=user_id, conversation_id=conversation_id, bundle_id=bundle_id
        )
        return { "user_id": user, "conversation_id": conv, "bundle_id": bundle }

    async def recent(
            self,
            *,
            kinds: Optional[Sequence[str]] = None,
            scope: str = "conversation",
            days: int = 90,
            limit: int = 12,
            ctx: Optional[dict] = None,
            user_id: Optional[str] = None,
            conversation_id: Optional[str] = None,
            roles: tuple[str, ...] = ("artifact","assistant","user"),
            any_tags: Optional[Sequence[str]] = None,
            all_tags: Optional[Sequence[str]] = None,
            not_tags: Optional[Sequence[str]] = None,
            with_payload: bool = False,
            bundle_id: Optional[str] = None,
            bundle_ids: Optional[Sequence[str]] = None,
            agent_id: Optional[str] = None,
    ) -> dict:
        """
        Pure-recency fetch (no embeddings). Fast path for "last N in track".
        """
        ctx_loaded = self._load_ctx(ctx)
        user, conv, bundle = self._scope_from_ctx(
            ctx_loaded, user_id=user_id, conversation_id=conversation_id, bundle_id=bundle_id
        )
        any_tags = list(any_tags or [])

        if kinds:
            all_tags = list(all_tags or [])
            all_tags += list(kinds)

        rows = await self.idx.fetch_recent(
            user_id=user,
            conversation_id=(conv or None),
            roles=roles,
            any_tags=any_tags or None,
            all_tags=list(all_tags or []) or None,
            not_tags=list(not_tags or []) or None,
            limit=limit,
            days=days,
            bundle_id=bundle,
            bundle_ids=bundle_ids,
            agent_id=agent_id,
        )
        items = []
        for r in rows:
            item = {
                "id": r["id"],
                "message_id": r["message_id"],
                "role": r["role"],
                "text": r.get("text") or "",
                "ts": r["ts"].isoformat() if hasattr(r["ts"], "isoformat") else r["ts"],
                "tags": list(r.get("tags") or []),
                "turn_id": r.get("turn_id"),
                "bundle_id": r.get("bundle_id"),
                "hosted_uri": r.get("hosted_uri"),
            }
            items.append(item)

        if with_payload:
            await self._materialize_payloads_for_items(
                items,
                s3_field="hosted_uri",
                out_field="payload",
            )

        return {"items": items}

    async def fetch_latest_feedback_reactions(
            self,
            *,
            user_id: str,
            conversation_id: str,
            turn_ids: Optional[List[str]] = None,
            days: int = 365,
            bundle_id: Optional[str] = None,
            since_ts: Optional[str] = None,
            limit: int = 1000,
    ) -> Dict[str, Any]:
        rows = await self.idx.fetch_latest_reactions(
            user_id=user_id,
            conversation_id=conversation_id,
            turn_ids=turn_ids,
            days=days,
            bundle_id=bundle_id,
            since_ts=since_ts,
            limit=limit,
        )
        items = []
        for r in rows:
            items.append({
                "id": r["id"],
                "message_id": r["message_id"],
                "role": r["role"],
                "text": r.get("text") or "",
                "ts": r["ts"].isoformat() if hasattr(r["ts"], "isoformat") else r["ts"],
                "tags": list(r.get("tags") or []),
                "turn_id": r.get("turn_id"),
                "bundle_id": r.get("bundle_id"),
                "hosted_uri": r.get("hosted_uri"),
            })
        return {"items": items}

    async def recent_after_ts(
            self,
            *,
            user_id: Optional[str] = None,
            conversation_id: Optional[str] = None,
            roles: tuple[str, ...] = ("user", "assistant", "artifact"),
            any_tags: Optional[Sequence[str]] = None,
            all_tags: Optional[Sequence[str]] = None,
            not_tags: Optional[Sequence[str]] = None,
            limit: int = 5000,
            days: int = 365,
            with_payload: bool = True,
            ctx: Optional[dict] = None,
            bundle_id: Optional[str] = None,
            after_ts: Optional[str] = None,
    ) -> dict:
        ctx_loaded = self._load_ctx(ctx)
        user, conv, bundle = self._scope_from_ctx(ctx_loaded,
                                                  user_id=user_id,
                                                  conversation_id=conversation_id,
                                                  bundle_id=bundle_id)
        if not user or not conv:
            return {"items": []}
        rows = await self.idx.fetch_recent_after_ts(
            user_id=user,
            conversation_id=conv,
            roles=roles,
            any_tags=any_tags,
            all_tags=all_tags,
            not_tags=not_tags,
            limit=limit,
            days=days,
            bundle_id=bundle,
            after_ts=after_ts,
        )
        items = []
        for r in rows:
            ts = r.get("ts")
            item = {
                "id": r["id"],
                "message_id": r.get("message_id"),
                "role": r.get("role"),
                "text": r.get("text") or "",
                "ts": ts.isoformat() if hasattr(ts, "isoformat") else ts,
                "tags": list(r.get("tags") or []),
                "turn_id": r.get("turn_id"),
                "bundle_id": r.get("bundle_id"),
                "hosted_uri": r.get("hosted_uri"),
            }
            items.append(item)
        if with_payload:
            await self._materialize_payloads_for_items(
                items,
                s3_field="hosted_uri",
                out_field="payload",
            )
        return {"items": items}

    async def recent_summaries(
            self,
            *,
            user_id: Optional[str] = None,
            conversation_id: Optional[str] = None,
            limit: int = 8,
            days: int = 365,
            with_payload: bool = True,
            ctx: Optional[dict] = None,
            bundle_id: Optional[str] = None,
    ) -> dict:
        """
        Fetch recent compacted conversation summaries (conv.range.summary).
        """
        return await self.recent(
            kinds=(TURNS_SUMMARY_TAG,),
            roles=("artifact",),
            limit=limit,
            days=days,
            ctx=ctx,
            user_id=user_id,
            conversation_id=conversation_id,
            with_payload=with_payload,
            bundle_id=bundle_id,
        )

    async def pull_text_artifact(self, *, artifact_uri: str) -> dict:
        doc = await self.store.get_message(artifact_uri)
        return doc.get("payload") or {}

    async def save_minimal_turn_transcript_rows(
            self,
            *,
            user: str,
            conversation_id: str,
            turn_id: str,
            bundle_id: str,
            agent_id: Optional[str],
            payload: Dict[str, Any],
    ) -> int:
        """Index the user-visible transcript carried by a minimal TurnLog.

        The TurnLog remains the reload source and keeps its compact accounting
        index row unembedded. These separate role rows make the same prompts
        and completion available to semantic, lexical, and trigram discovery,
        matching the content-row contract used by the rich ReAct producer.
        """
        blocks = payload.get("blocks") if isinstance(payload, dict) else None
        if not isinstance(blocks, list):
            return 0

        rows: List[Dict[str, Any]] = []
        for entry in iter_turn_user_input_entries(blocks, turn_id=turn_id):
            text = str(entry.get("index_text") or entry.get("text") or "").strip()
            if not text:
                continue
            tags = ["chat:user", f"turn:{turn_id}", MINIMAL_TURN_TRANSCRIPT_TAG]
            event_type = str(entry.get("user_event_type") or "").strip()
            batch_id = str(entry.get("batch_id") or "").strip()
            if event_type:
                tags.append(f"event_type:{event_type}")
            if batch_id:
                tags.append(f"batch_id:{batch_id}")
            rows.append({
                "role": "user",
                "text": text,
                "ts": str(entry.get("ts") or payload.get("ts") or "").strip(),
                "path": str(entry.get("path") or "").strip(),
                "tags": tags,
            })

        for block in blocks:
            if not isinstance(block, dict):
                continue
            block_type = str(block.get("type") or "").strip()
            if block_type not in {"assistant.completion", "conv.working.summary"}:
                continue
            block_turn_id = str(block.get("turn_id") or block.get("turn") or "").strip()
            if block_turn_id and block_turn_id != turn_id:
                continue
            text = str(block.get("text") or "").strip()
            if not text:
                continue
            meta = block.get("meta") if isinstance(block.get("meta"), dict) else {}
            tags = ["chat:assistant", f"turn:{turn_id}", MINIMAL_TURN_TRANSCRIPT_TAG]
            anchors_text = ""
            if block_type == "conv.working.summary":
                tags.extend(["chat:summary", "kind:working.summary"])
                scope = str(meta.get("summary_scope") or "").strip()
                if scope:
                    tags.append(f"summary_scope:{scope}")
                try:
                    from kdcube_ai_app.apps.chat.sdk.context.vector.anchors import (
                        parse_retrieval_anchors,
                    )

                    anchors_text = parse_retrieval_anchors(text)
                except Exception:
                    anchors_text = ""
            elif meta.get("error"):
                tags.append("chat:error")
            rows.append({
                "role": "assistant",
                "text": text,
                "ts": str(block.get("ts") or payload.get("end_ts") or payload.get("ts") or "").strip(),
                "path": str(
                    block.get("path")
                    or (
                        f"conv:ws:{turn_id}.conv.working.summary.attempt.1"
                        if block_type == "conv.working.summary"
                        else f"conv:ar:{turn_id}.assistant.completion"
                    )
                ).strip(),
                "tags": tags,
                "anchors_text": anchors_text,
            })

        if not rows:
            return 0

        now = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
        embeddings: List[Optional[List[float]]] = [None] * len(rows)
        if self.model_service is not None:
            try:
                from kdcube_ai_app.apps.chat.sdk.util import truncate_text_by_tokens

                embedding_texts = [truncate_text_by_tokens(row["text"]) for row in rows]
                generated = list(await self.model_service.embed_texts(embedding_texts))
                if len(generated) != len(rows):
                    raise ValueError(
                        f"embedding count mismatch: expected {len(rows)}, got {len(generated)}"
                    )
                embeddings = generated
            except Exception:
                logger.warning(
                    "minimal turn transcript embedding failed; lexical rows remain "
                    "conversation_id=%s turn_id=%s",
                    conversation_id,
                    turn_id,
                    exc_info=True,
                )

        persisted = 0
        for ordinal, (row, embedding) in enumerate(zip(rows, embeddings)):
            identity = "\x00".join((
                conversation_id,
                turn_id,
                row["role"],
                str(row.get("path") or ""),
                str(ordinal),
            ))
            message_id = "turn-transcript-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]
            try:
                await self.idx.add_message(
                    user_id=user,
                    conversation_id=conversation_id,
                    turn_id=turn_id,
                    bundle_id=bundle_id,
                    agent_id=agent_id,
                    role=row["role"],
                    text=row["text"],
                    hosted_uri="index_only",
                    ts=row.get("ts") or now,
                    tags=row["tags"],
                    ttl_days=365,
                    user_type=CONVERSATION_TRANSCRIPT_INDEX_LABEL,
                    embedding=embedding,
                    message_id=message_id,
                    anchors_text=str(row.get("anchors_text") or ""),
                )
                persisted += 1
            except Exception:
                logger.warning(
                    "minimal turn transcript row persistence failed "
                    "conversation_id=%s turn_id=%s role=%s ordinal=%d",
                    conversation_id,
                    turn_id,
                    row["role"],
                    ordinal,
                    exc_info=True,
                )
        return persisted

    async def save_turn_log_as_artifact(
            self,
            *,
            tenant: str, project: str, user: str,
            conversation_id: str, user_type: str,
            turn_id: str,
            bundle_id: str,
            agent_id: Optional[str] = None,
            payload: Optional[Dict[str, Any]] = None,
            extra_tags: Optional[List[str]] = None,
            recording_kind: str = "rich",
            index_transcript: bool = False,
    ) -> Dict[str, Any]:
        """Writes artifact to store and/or index (see index_only/store_only flags)."""
        from kdcube_ai_app.apps.chat.sdk.runtime.harness.timeline.turn_log import TurnLog
        payload = payload or {}
        log = TurnLog.from_dict(payload)
        index_text = TurnLog.build_index_text(payload) or ""

        tags = TURN_LOG_TAGS_BASE + [f"turn:{turn_id}"]
        if extra_tags:
            tags.extend([t for t in extra_tags if isinstance(t, str) and t.strip()])
        hosted_uri, message_id, rn = await self.store.put_message(
            tenant=tenant, project=project, user=user, fingerprint=None,
            conversation_id=conversation_id,
            bundle_id=bundle_id,
            role="artifact", text=index_text,
            id="turn.log",
            payload=payload,
            meta={"kind": "turn.log", "turn_id": turn_id},
            embedding=None, user_type=user_type, turn_id=turn_id,
        )
        await self.idx.add_message(
            user_id=user, conversation_id=conversation_id,
            turn_id=turn_id,
            bundle_id=bundle_id,
            agent_id=agent_id,
            role="artifact",
            text=index_text, hosted_uri=hosted_uri, ts=log.ts,
            tags=tags,
            ttl_days=365, user_type=user_type, embedding=None, message_id=message_id
        )
        # Existence prevents a second TurnLog. Recording kind separately tells
        # replay exporters whether this log already owns dynamic events/streams.
        # Mark immediately after the durable log/index write: the searchable
        # transcript is an independent best-effort projection and must not make
        # a successfully persisted TurnLog appear absent to another fallback.
        try:
            from kdcube_ai_app.apps.chat.sdk.solutions.conversation.record import mark_turn_log_recorded
            mark_turn_log_recorded(recording_kind)
        except Exception:
            pass
        if index_transcript:
            try:
                await self.save_minimal_turn_transcript_rows(
                    user=user,
                    conversation_id=conversation_id,
                    turn_id=turn_id,
                    bundle_id=bundle_id,
                    agent_id=agent_id,
                    payload=payload,
                )
            except Exception:
                logger.warning(
                    "minimal turn transcript projection failed after TurnLog persistence "
                    "conversation_id=%s turn_id=%s",
                    conversation_id,
                    turn_id,
                    exc_info=True,
                )
        return {"hosted_uri": hosted_uri, "message_id": message_id, "rn": rn}

    async def materialize_turn(
            self,
            *,
            turn_id: str,
            scope: str = "conversation",         # kept for API compatibility, not used directly now
            days: int = 365,
            ctx: Optional[dict] = None,
            user_id: Optional[str] = None,
            conversation_id: Optional[str] = None,
            bundle_id: Optional[str] = None,
            with_payload: bool = True,
            include_turn_log_payload: bool = True,
            turn_log_payload_override: Optional[Dict[str, Any]] = None,
            extra_artifact_tags: Optional[Sequence[str]] = None,
    ) -> dict:
        """
        Returns the user msg, assistant reply, and user-visible artifacts for the turn.

        Uses ConvIndex.search_context with an explicit turn_id filter, which leverages
        the (user_id, conversation_id, turn_id) index instead of doing multiple
        tag-based recent() calls.
        """

        # Resolve scope/user/conv/bundle from ctx if needed
        ctx_loaded = self._load_ctx(ctx)
        user, conv, bundle = self._scope_from_ctx(
            ctx_loaded,
            user_id=user_id,
            conversation_id=conversation_id,
            bundle_id=bundle_id,
        )

        # If we don't know user or conversation, we can't hit the index safely
        if not user or not conv:
            return {
                "user": None,
                "assistant": None,
                "presentation": None,
                "citables": None,
                "solver_failure": None,
                "turn_log": None,
                "files": None,
            }

        # 1) Fetch all messages for this turn
        rows = await self.idx.fetch_recent(
            user_id=user,
            conversation_id=conv,
            turn_id=turn_id,                         # <--- uses our index directly
            roles=("artifact",),
            limit=64,
            days=days,
            bundle_id=bundle,
        )

        if not rows:
            return {
                "user": None,
                "assistant": None,
                "presentation": None,
                "citables": None,
                "solver_failure": None,
                "turn_log": None,
                "files": None,
            }

        def _make_item(r: Dict[str, Any]) -> Dict[str, Any]:
            ts = r.get("ts")
            return {
                "id": r["id"],
                "message_id": r.get("message_id"),
                "role": r["role"],
                "text": r.get("text") or "",
                "ts": ts.isoformat() if hasattr(ts, "isoformat") else ts,
                "tags": list(r.get("tags") or []),
                "turn_id": r.get("turn_id"),
                "bundle_id": r.get("bundle_id"),
                "hosted_uri": r.get("hosted_uri"),
            }

        user_item: Optional[Dict[str, Any]] = None
        assistant_item: Optional[Dict[str, Any]] = None
        presentation_item: Optional[Dict[str, Any]] = None
        solver_failure_item: Optional[Dict[str, Any]] = None
        citables_item: Optional[Dict[str, Any]] = None
        turn_log_item: Optional[Dict[str, Any]] = None
        files_item: Optional[Dict[str, Any]] = None
        extra_items: Dict[str, Dict[str, Any]] = {}
        extra_tags = {
            (t if t.startswith("artifact:") else f"artifact:{t}")
            for t in (extra_artifact_tags or [])
            if isinstance(t, str) and t.strip()
        }

        # rows are ordered newest-first by ts; first hit per slot wins (same semantics
        # as the old recent(..., limit=1) + first()).
        for r in rows:
            item = _make_item(r)
            role = r["role"]
            tags = set(r.get("tags") or [])

            if role == "user":
                if user_item is None:
                    user_item = item
                continue

            if role == "assistant":
                if assistant_item is None:
                    assistant_item = item
                continue

            if "artifact:turn.log" in tags:
                if turn_log_item is None:
                    turn_log_item = item
                continue

            if extra_tags:
                extra_hits = tags & extra_tags
                for hit in extra_hits:
                    if hit not in extra_items:
                        extra_items[hit] = item

        # 2) Optionally materialize payloads (ConversationStore blobs) for the items we found
        if with_payload:
            items_to_materialize = [
                it
                for it in [
                    user_item,
                    assistant_item,
                    presentation_item,
                    solver_failure_item,
                    citables_item,
                    (turn_log_item if include_turn_log_payload else None),
                    files_item,
                ]
                if it is not None and it.get("hosted_uri") and it.get("hosted_uri") != "index_only"
            ]
            if extra_items:
                items_to_materialize.extend(
                    it for it in extra_items.values()
                    if it.get("hosted_uri") and it.get("hosted_uri") != "index_only"
                )
            await self._materialize_payloads_for_items(
                items_to_materialize,
                s3_field="hosted_uri",
                out_field="payload",
            )

            if turn_log_payload_override is not None:
                if turn_log_item is None:
                    turn_log_item = {
                        "id": None,
                        "message_id": None,
                        "role": "artifact",
                        "text": "",
                        "ts": None,
                        "tags": ["artifact:turn.log", "source:override"],
                        "turn_id": turn_id,
                        "bundle_id": bundle,
                        "hosted_uri": None,
                    }
                turn_log_item["payload"] = turn_log_payload_override

            if extra_items:
                sources_item = extra_items.get(SOURCES_POOL_ARTIFACT_TAG)
                sources_payload = sources_item.get("payload") if sources_item else None
                sources_pool = None
                if isinstance(sources_payload, dict) and "sources_pool" in sources_payload:
                    sources_pool = sources_payload.get("sources_pool")
                elif isinstance(sources_payload, list):
                    sources_pool = sources_payload
                if sources_pool is not None and turn_log_item and isinstance(turn_log_item.get("payload"), dict):
                    turn_log_item["payload"]["sources_pool"] = sources_pool

            # Prefer user/assistant text from turn_log payload (source of truth).
            try:
                turn_log_payload = (turn_log_item.get("payload") if turn_log_item else None)
                if isinstance(turn_log_payload, dict):
                    tl_user = turn_log_payload.get("user") or {}
                    tl_prompt = tl_user.get("prompt") or {}
                    prompt_text = (tl_prompt.get("text") or tl_prompt.get("prompt") or "").strip()
                    if prompt_text:
                        user_item = {
                            "id": None,
                            "message_id": tl_prompt.get("message_id"),
                            "role": "user",
                            "text": prompt_text,
                            "ts": turn_log_item.get("ts"),
                            "tags": ["source:turn_log"],
                            "turn_id": turn_log_item.get("turn_id"),
                            "bundle_id": turn_log_item.get("bundle_id"),
                            "hosted_uri": None,
                        }

                    tl_asst = turn_log_payload.get("assistant") or {}
                    tl_comp = tl_asst.get("completion") or {}
                    comp_text = (tl_comp.get("text") or tl_comp.get("completion") or "").strip()
                    if comp_text:
                        assistant_item = {
                            "id": None,
                            "message_id": tl_comp.get("message_id"),
                            "role": "assistant",
                            "text": comp_text,
                            "ts": turn_log_item.get("ts"),
                            "tags": ["source:turn_log"],
                            "turn_id": turn_log_item.get("turn_id"),
                            "bundle_id": turn_log_item.get("bundle_id"),
                            "hosted_uri": None,
                        }
            except Exception:
                logger.exception("Failed to extract user/assistant text from turn_log payload")
            # Prefer citables/files from turn_log (source of truth).
            try:
                turn_log_payload = (turn_log_item.get("payload") if turn_log_item else None)
                if isinstance(turn_log_payload, dict):
                    sources_pool = turn_log_payload.get("sources_pool") or []
                    used_sources = [
                        s for s in sources_pool
                        if isinstance(s, dict) and s.get("used") is True and s.get("url")
                    ]
                    if used_sources:
                        citables_item = {
                            "id": None,
                            "message_id": None,
                            "role": "artifact",
                            "text": "",
                            "ts": turn_log_item.get("ts"),
                            "tags": ["artifact:solver.program.citables", "source:turn_log"],
                            "turn_id": turn_log_item.get("turn_id"),
                            "bundle_id": turn_log_item.get("bundle_id"),
                            "hosted_uri": None,
                            "payload": {"items": used_sources},
                        }
                    assistant = turn_log_payload.get("assistant") or {}
                    assistant_files = assistant.get("files") or []
                    if assistant_files:
                        files_item = {
                            "id": None,
                            "message_id": None,
                            "role": "artifact",
                            "text": "",
                            "ts": turn_log_item.get("ts"),
                            "tags": ["artifact:solver.program.files", "source:turn_log"],
                            "turn_id": turn_log_item.get("turn_id"),
                            "bundle_id": turn_log_item.get("bundle_id"),
                            "hosted_uri": None,
                            "payload": {"files": assistant_files},
                        }
            except Exception:
                logger.exception("Failed to derive citables/files from turn_log payload")

            # Resolve inline citations in assistant completion using the turn sources pool.
            try:
                from kdcube_ai_app.apps.chat.sdk.tools.citations import (
                    build_citation_map_from_sources,
                    replace_citation_tokens_batch,
                )
                turn_log_payload = (turn_log_item.get("payload") if turn_log_item else None)
                sources_pool = (turn_log_payload or {}).get("sources_pool") or []
                citation_map = build_citation_map_from_sources(sources_pool)
                if citation_map:
                    if assistant_item and isinstance(assistant_item.get("text"), str):
                        assistant_item["text"] = replace_citation_tokens_batch(
                            assistant_item["text"], citation_map
                        )
                    if isinstance(turn_log_payload, dict):
                        asst = turn_log_payload.get("assistant") or {}
                        completion = asst.get("completion")
                        if isinstance(completion, dict) and isinstance(completion.get("text"), str):
                            completion["text"] = replace_citation_tokens_batch(
                                completion["text"], citation_map
                            )
            except Exception:
                logger.exception("Failed to resolve citations in assistant completion")

        return {
            "user": user_item,
            "assistant": assistant_item,
            "presentation": presentation_item,
            "citables": citables_item,
            "solver_failure": solver_failure_item,
            "turn_log": turn_log_item,
            "files": files_item,
        }


    async def remove_user_reaction(self, *,
                                   turn_id: str,
                                   user_id: str,
                                   conversation_id: str) -> bool:
        try:
            existing = await self.recent(
                kinds=("artifact:turn.log.reaction",),
                scope="conversation",
                days=3650,
                limit=100,
                user_id=user_id,
                conversation_id=conversation_id,
                roles=("artifact",),
                any_tags=["origin:user"],
                all_tags=[f"turn:{turn_id}"],
                with_payload=True,
            )
            items = existing.get("items") or []
            removed_count = 0
            for item in items:
                payload = item.get("payload") or {}
                reaction_data = payload.get("reaction") or {}
                origin = reaction_data.get("origin")
                if origin == "user":
                    try:
                        await self.idx.delete_message(id=int(item["id"]))
                        removed_count += 1
                        logger.info(f"Removed user reaction id={item['id']} for turn {turn_id}")
                    except Exception as e:
                        logger.warning(f"Failed to delete reaction id={item['id']}: {e}")
            return removed_count > 0
        except Exception as e:
            logger.error(f"Failed to remove user reaction for turn {turn_id}: {e}", exc_info=True)
            return False

    async def clear_user_feedback_in_turn_log(
            self,
            *,
            tenant: str,
            project: str,
            user: str,
            user_type: str,
            conversation_id: str,
            turn_id: str,
            bundle_id: Optional[str] = None,
    ) -> bool:
        """
        Remove all user-origin feedbacks (and matching timeline entries) from the
        artifact:turn.log blob. Preserves ts/text/embedding in index.
        Returns True if a turn log existed and was updated.
        """
        # Fetch latest turn log for the turn (with payload)
        existing = await self.search(
            query=None,
            kinds=("artifact:turn.log",),
            roles=("artifact",),
            scope="conversation",
            user_id=user,
            conversation_id=conversation_id,
            days=3650,
            top_k=1,
            include_deps=False,
            with_payload=True,
            all_tags=[f"turn:{turn_id}"],
        )
        items = existing.get("items") or []
        if not items:
            return False

        turn_log_item = items[0]
        inferred_bundle_id = bundle_id or turn_log_item.get("bundle_id")
        payload = turn_log_item.get("payload") or {}
        tl = payload.get("turn_log") or {}
        changed = False

        # Strip feedbacks with origin == "user"
        fbs = list(tl.get("feedbacks") or [])
        new_fbs = [fb for fb in fbs if (fb.get("origin") != "user")]
        if len(new_fbs) != len(fbs):
            tl["feedbacks"] = new_fbs
            changed = True

        # Strip timeline entries that were feedbacks authored by user
        entries = list(tl.get("entries") or [])
        new_entries = []
        for e in entries:
            data = e.get("data") or {}
            if e.get("area") == "feedback" and data.get("origin") == "user":
                changed = True
                continue
            new_entries.append(e)
        if changed:
            tl["entries"] = new_entries
            payload["turn_log"] = tl
            # Leave payload["text"] untouched (optional: you could also rewrite printable text)

            original_ts = turn_log_item.get("ts")
            original_embedding = turn_log_item.get("embedding")
            original_tags = turn_log_item.get("tags") or []

            # Build compact turn_log index text for SQL entry
            index_text = ""
            try:
                from kdcube_ai_app.apps.chat.sdk.runtime.harness.timeline.turn_log import TurnLog
                index_text = TurnLog.build_index_text(payload)
            except Exception:
                index_text = ""

            # Write new blob
            hosted_uri, message_id, rn = await self.store.put_message(
                tenant=tenant, project=project, user=user, fingerprint=None,
                conversation_id=conversation_id, bundle_id=inferred_bundle_id,
                role="artifact", text="", id="turn.log",
                payload=payload,
                meta={"kind": "turn.log", "turn_id": turn_id},
                embedding=original_embedding,
                user_type=user_type, turn_id=turn_id,
            )

            # Update only hosted_uri/tags; preserve ts
            artifact_tag = "artifact:turn.log"
            tags = list(dict.fromkeys((original_tags or []) + [artifact_tag, f"turn:{turn_id}"]))
            await self.idx.update_message(
                id=int(turn_log_item["id"]),
                hosted_uri=hosted_uri,
                tags=tags,
                ts=original_ts,
                text=index_text if index_text else "",
                bundle_id=inferred_bundle_id,
            )
            return True

        return False
    async def append_reaction_to_turn_log(self, *,
                                          turn_id: str, reaction: dict,
                                          tenant: str, project: str, user: str,
                                          fingerprint: Optional[str],
                                          user_type: str, conversation_id: str,
                                          bundle_id: Optional[str] = None,
                                          origin: str = "machine"):
        """
        Add a reaction to a turn log.

        Args:
            origin: "user" (explicit feedback) or "machine" (inferred feedback)
                   If origin="user", removes any existing user reaction first (only one allowed)
        """
        # Ensure origin is in reaction data
        reaction = {**reaction, "origin": origin}

        # For user reactions, remove any existing user reaction first
        if origin == "user":
            await self.remove_user_reaction(
                turn_id=turn_id,
                user_id=user,
                conversation_id=conversation_id
            )

        inferred_bundle_id = bundle_id
        if inferred_bundle_id is None:
            existing = await self.search(
                query=None,
                kinds=("artifact:turn.log",),
                roles=("artifact",),
                scope="conversation",
                user_id=user,
                conversation_id=conversation_id,
                days=3650,
                top_k=1,
                include_deps=False,
                with_payload=False,
                all_tags=[f"turn:{turn_id}"],
            )
            items = existing.get("items") or []
            if items:
                inferred_bundle_id = items[0].get("bundle_id")

        payload = {"reaction": reaction}
        try:
            from kdcube_ai_app.apps.chat.sdk.solutions.react.feeback import Feedback
            fb_helper = Feedback(ctx_client=None, logger_obj=logger)
            reaction_text = fb_helper.format_reaction_text(reaction)
        except Exception:
            reaction_text = str(reaction)

        # Build tags with origin
        tags = ["artifact:turn.log.reaction", f"turn:{turn_id}", f"origin:{origin}"]

        # persist as a small artifact tied to the same turn
        hosted_uri, message_id, rn = await self.store.put_message(
            tenant=tenant, project=project, user=user,
            conversation_id=conversation_id,
            bundle_id=inferred_bundle_id,
            role="artifact",
            text=reaction_text,
            payload=payload,
            meta={"kind": "turn.log.reaction", "turn_id": turn_id, "origin": origin},
            id="turn.log.reaction",
            embedding=None, user_type=user_type, turn_id=turn_id,
            fingerprint=fingerprint
        )
        await self.idx.add_message(
            user_id=user, conversation_id=conversation_id, turn_id=turn_id,
            bundle_id=inferred_bundle_id,
            role="artifact",
            text=reaction_text, hosted_uri=hosted_uri, ts=payload["reaction"]["ts"],
            tags=tags,
            ttl_days=365, user_type=user_type, embedding=None, message_id=message_id
        )

    async def apply_feedback_to_turn_log(
            self,
            *,
            tenant: str,
            project: str,
            user: str,
            user_type: str,
            conversation_id: str,
            turn_id: str,
            bundle_id: Optional[str] = None,
            feedback: dict,  # {"text": str, "confidence": float, "ts": str, "from_turn_id": str, "origin": str, "reaction": str}
    ) -> Optional[dict]:
        """
        Fetch the turn log, append feedback to its structure,
        then write new S3 blob and update only hosted_uri in index (preserving ts, text, embedding).

        Returns the updated turn log payload or None if turn not found.
        """
        try:
            # 1) Fetch the existing turn log
            existing = await self.search(
                query=None,
                kinds=("artifact:turn.log",),
                roles=("artifact",),
                scope="conversation",
                user_id=user,
                conversation_id=conversation_id,
                days=365,
                top_k=1,
                include_deps=False,
                with_payload=True,
                all_tags=[f"turn:{turn_id}"],
            )

            items = existing.get("items") or []
            if not items:
                logger.warning(f"Turn log not found for turn_id={turn_id}")
                return None

            turn_log_item = items[0]
            inferred_bundle_id = bundle_id or turn_log_item.get("bundle_id")
            payload = turn_log_item.get("payload") or {}

            # 2) Extract current turn_log array and text
            turn_log_dict = payload.get("turn_log") or {}
            if not isinstance(turn_log_dict, dict):
                logger.error(f"turn_log is not a dict for turn_id={turn_id}, skipping feedback")
                return None


            # 3) Create feedback entry
            feedback_entry = {
                "type": "feedback",
                "ts": feedback.get("ts") or (datetime.datetime.utcnow().isoformat() + "Z"),
                "text": feedback.get("text", ""),
                "confidence": feedback.get("confidence", 0.0),
                "from_turn_id": feedback.get("from_turn_id"),  # The turn where feedback was given
                "origin": feedback.get("origin", "machine"),   # NEW: user or machine
                "reaction": feedback.get("reaction"),          # NEW: ok | not_ok | null
            }

            # 4) Add to feedbacks array (create if doesn't exist)
            if "feedbacks" not in turn_log_dict:
                turn_log_dict["feedbacks"] = []

            # For user feedbacks, remove any existing user feedback first (only one allowed)
            if feedback_entry["origin"] == "user":
                turn_log_dict["feedbacks"] = [
                    fb for fb in turn_log_dict["feedbacks"]
                    if fb.get("origin") != "user"
                ]

            turn_log_dict["feedbacks"].append(feedback_entry)

            # 5) Also add to entries array for chronological view
            entries = turn_log_dict.get("entries") or []
            reaction_str = f" [{feedback_entry['reaction']}]" if feedback_entry.get("reaction") else ""
            entries.append({
                "t": feedback_entry["ts"][11:19],  # Extract HH:MM:SS
                "area": "feedback",
                "msg": f"{feedback.get('text', '')}{reaction_str}",
                "level": "info",
                "data": {
                    "confidence": feedback.get("confidence", 0.0),
                    "from_turn_id": feedback.get("from_turn_id"),
                    "origin": feedback_entry["origin"],
                    "reaction": feedback_entry.get("reaction")
                }
            })
            turn_log_dict["entries"] = entries

            # 6) Update text representation (append feedback as a new line)
            current_text = payload.get("text") or ""
            origin_label = "USER" if feedback_entry["origin"] == "user" else "AUTO"
            feedback_text_line = (
                f"\n[{origin_label} FEEDBACK{reaction_str} from turn {feedback.get('from_turn_id', 'unknown')} "
                f"at {feedback_entry['ts'][:19]}] {feedback.get('text', '')}"
            )
            updated_text = current_text + feedback_text_line

            # 7) Update payload
            payload["turn_log"] = turn_log_dict
            payload["text"] = updated_text
            payload["updated_at"] = datetime.datetime.utcnow().isoformat() + "Z"

            # 8) Preserve original metadata
            original_ts = turn_log_item.get("ts")
            original_embedding = turn_log_item.get("embedding")  # Preserve embedding!
            original_tags = turn_log_item.get("tags") or []

            # Build compact turn_log index text for SQL entry
            index_text = ""
            try:
                from kdcube_ai_app.apps.chat.sdk.runtime.harness.timeline.turn_log import TurnLog
                index_text = TurnLog.build_index_text(payload)
            except Exception:
                index_text = ""

            # 9) Write NEW S3 blob with updated payload
            hosted_uri, message_id, rn = await self.store.put_message(
                tenant=tenant,
                project=project,
                user=user,
                fingerprint=None,
                conversation_id=conversation_id,
                bundle_id=inferred_bundle_id,
                role="artifact",
                text="",  # Not used for S3 storage
                id="turn.log",
                payload=payload,
                meta={"kind": "turn.log", "turn_id": turn_id},
                embedding=original_embedding,  # PRESERVE original embedding
                user_type=user_type,
                turn_id=turn_id,
            )

            # 10) Update index: ONLY hosted_uri and embedding, preserve ts and text
            artifact_tag = "artifact:turn.log"
            unique_tags = [f"turn:{turn_id}"]
            merged_tags = list(dict.fromkeys(
                original_tags + [artifact_tag] + unique_tags
            ))

            await self.idx.update_message(
                id=int(turn_log_item["id"]),
                hosted_uri=hosted_uri,
                tags=merged_tags,
                ts=original_ts,  # PRESERVE original timestamp
                text=index_text if index_text else "",
                bundle_id=inferred_bundle_id,
            )

            logger.info(
            f"Applied feedback to turn {turn_id}: "
            f"feedbacks_count={len(turn_log_dict.get('feedbacks', []))}, "
            f"entries_count={len(entries)}, "
            f"new_hosted_uri={hosted_uri}, "
            f"ts_preserved={original_ts}, "
            f"embedding_preserved={original_embedding is not None}, "
            f"origin={feedback_entry['origin']}, "
            f"reaction={feedback_entry.get('reaction')}"
            )
            return payload

        except Exception as e:
            logger.error(f"Failed to apply feedback to turn log: {e}")
            logger.error(traceback.format_exc())
            return None

    async def fetch_turns_with_feedbacks(
            self,
            *,
            user_id: str,
            conversation_id: str,
            turn_ids: Optional[List[str]] = None,
            days: int = 365,
            bundle_id: Optional[str] = None,
            ctx: Optional[dict] = None,
    ) -> Dict[str, Any]:
        """
        Return per-turn package for turns that have feedbacks (reaction artifacts and/or
        non-empty feedbacks array in the turn log).

        Shape:
        {
          "user_id": ...,
          "conversation_id": ...,
          "bundle_id": "...",            # present only when all returned turns share one bundle
          "bundle_ids": ["...", "..."],  # inferred distinct bundle ids from fetched rows
          "turns": [
            {
              "turn_id": "t-001",
              "bundle_id": "...",              # inferred from fetched turn rows
              "turn_log": <payload dict of artifact:turn.log>,
              "assistant": <assistant message item with payload>,
              "user": <user message item with payload>,
              "feedbacks": [ ... ],               # from turn_log.turn_log.feedbacks (if present)
              "reactions": [ <reaction items> ]   # optional convenience (raw artifacts with payload)
            },
            ...
          ]
        }
        """

        # For this endpoint, missing external bundle_id means "do not filter by bundle".
        # Preserve other context fields if present, but strip ambient bundle fields so
        # nested search/recent/materialize_turn calls do not silently reintroduce a
        # bundle filter from request/accounting context.
        query_ctx = dict(self._load_ctx(ctx) or {})
        if bundle_id is None:
            query_ctx.pop("bundle_id", None)
            query_ctx.pop("app_bundle_id", None)

        # Helper to read a single recent item for role/kind with payload
        async def _first_recent(
                *,
                roles: tuple[str, ...],
                all_tags: List[str]
        ) -> Optional[dict]:
            res = await self.recent(
                scope="conversation",
                days=days,
                limit=1,
                user_id=user_id,
                conversation_id=conversation_id,
                roles=roles,
                all_tags=all_tags,
                with_payload=True,
                bundle_id=bundle_id,
                ctx=query_ctx,
            )
            return (res.get("items") or [None])[0]

        # 1) If caller didn't specify turn_ids, discover turns with feedback by scanning reaction artifacts
        discovered_turn_ids: List[str] = []
        if not turn_ids:
            reactions = await self.search(
                query=None,
                kinds=("artifact:turn.log.reaction",),
                roles=("artifact",),
                scope="conversation",
                user_id=user_id,
                conversation_id=conversation_id,
                days=days,
                top_k=500,               # reasonable upper bound
                include_deps=False,
                with_payload=True,
                sort="hybrid",
                bundle_id=bundle_id,
                ctx=query_ctx,
            )
            for it in (reactions.get("items") or []):
                tid = it.get("turn_id")
                if tid:
                    discovered_turn_ids.append(tid)

            # Also consider any turn logs that already contain feedbacks even if reaction artifacts were pruned
            # (we only do a light pass: fetch the latest 200 turn logs and inspect payload)
            # This keeps it safe/fast while covering corner cases.
            turn_logs_recent = await self.search(
                query=None,
                kinds=("artifact:turn.log",),
                roles=("artifact",),
                scope="conversation",
                user_id=user_id,
                conversation_id=conversation_id,
                days=days,
                top_k=200,
                include_deps=False,
                with_payload=True,
                sort="hybrid",
                bundle_id=bundle_id,
                ctx=query_ctx,
            )
            for it in (turn_logs_recent.get("items") or []):
                tid = it.get("turn_id")
                if not tid:
                    continue
                payload = it.get("payload") or {}
                tl = payload.get("turn_log") or {}
                fbs = tl.get("feedbacks") or []
                if fbs and tid not in discovered_turn_ids:
                    discovered_turn_ids.append(tid)

            # Dedup while preserving order (most recent first from search already)
            seen = set()
            ordered = []
            for tid in discovered_turn_ids:
                if tid in seen:
                    continue
                seen.add(tid)
                ordered.append(tid)
            turn_ids = ordered

        # Guard: if still empty, return empty result quickly
        if not turn_ids:
            return {"user_id": user_id, "conversation_id": conversation_id, "turns": []}

        # 2) Build per-turn package
        if not turn_ids:
            return {"user_id": user_id, "conversation_id": conversation_id, "turns": []}

        # 2) Build per-turn package concurrently, with bounded concurrency
        sem = asyncio.Semaphore(MAX_CONCURRENT_ARTIFACT_FETCHES)

        async def _build_turn(tid: str) -> Dict[str, Any]:
            async with sem:
                # Materialize via existing helpers for consistency
                mat = await self.materialize_turn(
                    turn_id=tid,
                    scope="conversation",
                    days=days,
                    user_id=user_id,
                    conversation_id=conversation_id,
                    bundle_id=bundle_id,
                    ctx=query_ctx,
                    with_payload=True,
                )

                turn_log_item = mat.get("turn_log") or {}
                turn_log_payload = (turn_log_item.get("payload") if turn_log_item else None)

                # Extract feedbacks from blocks if present
                feedbacks = []
                if isinstance(turn_log_payload, dict):
                    blocks = turn_log_payload.get("blocks")
                    if isinstance(blocks, list):
                        for blk in blocks:
                            if not isinstance(blk, dict):
                                continue
                            if (blk.get("type") or "") == "stage.feedback":
                                feedbacks.append({
                                    "ts": blk.get("ts"),
                                    "text": blk.get("text"),
                                })

                # Optional: also return raw reaction artifacts (already persisted separately)
                reactions = await self.recent(
                    kinds=("artifact:turn.log.reaction",),
                    scope="conversation",
                    days=days,
                    limit=50,
                    user_id=user_id,
                    conversation_id=conversation_id,
                    roles=("artifact",),
                    all_tags=[f"turn:{tid}"],
                    with_payload=True,
                    bundle_id=bundle_id,
                    ctx=query_ctx,
                )

                # For assistant/user messages, prefer materialized bundle
                assistant = mat.get("assistant")
                user_msg = mat.get("user")

                # Fallback: if for some reason materialize_turn didn't find them, try once directly
                if not assistant:
                    assistant = await _first_recent(roles=("assistant",), all_tags=[f"turn:{tid}"])
                if not user_msg:
                    user_msg = await _first_recent(roles=("user",), all_tags=[f"turn:{tid}"])

                inferred_bundle_id = (
                    turn_log_item.get("bundle_id")
                    or (assistant or {}).get("bundle_id")
                    or (user_msg or {}).get("bundle_id")
                    or next((item.get("bundle_id") for item in (reactions.get("items") or []) if item.get("bundle_id")), None)
                )

                return {
                    "turn_id": tid,
                    "bundle_id": inferred_bundle_id,
                    "turn_log": turn_log_payload,                 # full object as requested
                    "assistant": assistant,                       # full item incl. payload
                    "user": user_msg,                             # full item incl. payload
                    "feedbacks": feedbacks,                       # extracted from turn log payload
                    "reactions": reactions.get("items") or [],    # optional convenience
                }

        out_turns = await asyncio.gather(*(_build_turn(tid) for tid in turn_ids))
        bundle_ids: List[str] = []
        seen_bundle_ids = set()
        for turn in out_turns:
            inferred_bundle_id = turn.get("bundle_id")
            if inferred_bundle_id and inferred_bundle_id not in seen_bundle_ids:
                seen_bundle_ids.add(inferred_bundle_id)
                bundle_ids.append(inferred_bundle_id)

        result = {"user_id": user_id, "conversation_id": conversation_id, "turns": out_turns}
        if bundle_ids:
            result["bundle_ids"] = bundle_ids
            if len(bundle_ids) == 1:
                result["bundle_id"] = bundle_ids[0]
        return result

    async def fetch_feedback_conversations_in_period(
            self,
            *,
            user_id: str,
            tenant: str,
            project: str,
            start_iso: str,
            end_iso: str,
            include_turns: bool = False,
            limit: int = 100,
            cursor: Optional[str] = None,
            bundle_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Aggregate conversations (and optionally turns) that have feedback reactions within a time window,
        using ONLY reaction artifacts (artifact:turn.log.reaction).

        Returns:
          {
            "tenant": tenant,
            "project": project,
            "window": {"start": start_iso, "end": end_iso},
            "items": [
              {
                "conversation_id": "...",
                "last_activity_at": "...",  # from list_user_conversations (overall) or fallback to last reaction ts
                "started_at": "...",        # from list_user_conversations
                "feedback_counts": {
                   "total": N, "user": a, "machine": b, "ok": c, "not_ok": d, "neutral": e
                },
                # present only when include_turns=True
                "turns": [
                  {
                    "turn_id": "...",
                    "ts": "<first reaction ts in window for this turn>",
                    "feedbacks": [
                      {
                        "turn_id": "...",
                        "ts": "...",
                        "text": "...",
                        "reaction": "ok" | "not_ok" | "neutral" | None,
                        "confidence": 1.0,
                        "origin": "user" | "machine",
                        "rn": "<meta.rn>"
                      },
                      ...
                    ]
                  },
                  ...
                ]
              },
              ...
            ],
            "next_cursor": "opaque-or-null"
          }
        """
        import base64, json
        import datetime as _dt

        # ------- helpers -------
        def _parse_iso(ts: str) -> _dt.datetime:
            s = ts.strip()
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            return _dt.datetime.fromisoformat(s)

        def _encode_cursor(idx: int) -> str:
            payload = json.dumps({"i": int(idx)}, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            return base64.urlsafe_b64encode(payload).decode("ascii")

        def _decode_cursor(cur: Optional[str]) -> int:
            if not cur:
                return 0
            try:
                data = base64.urlsafe_b64decode(cur.encode("ascii"))
                obj = json.loads(data.decode("utf-8"))
                return int(obj.get("i", 0))
            except Exception:
                return 0

        # ------- validate window -------
        start_dt = _parse_iso(start_iso)
        end_dt = _parse_iso(end_iso)
        if end_dt < start_dt:
            raise ValueError("end must be >= start")

        # ------- pull ONLY reaction artifacts in window, across user's conversations -------
        reactions_res = await self.search(
            query=None,
            kinds=("artifact:turn.log.reaction",),
            scope="user",               # across all conversations for this user
            days=3650,                  # wide, bounded by timestamp_filters
            top_k=5000,                 # generous cap; grouping will reduce
            include_deps=False,
            with_payload=True,
            roles=("artifact",),
            sort="recency",
            timestamp_filters=[
                {"op": ">=", "value": start_dt.isoformat()},
                {"op": "<=", "value": end_dt.isoformat()},
            ],
            user_id=user_id,
            conversation_id=None,
            bundle_id=bundle_id,
        )
        items = reactions_res.get("items") or []
        if not items:
            return {
                "tenant": tenant,
                "project": project,
                "window": {"start": start_iso, "end": end_iso},
                "items": [],
                "next_cursor": None,
            }

        # ------- group by conversation, then by turn, aggregating counts and feedbacks -------
        by_conv: Dict[str, Dict[str, Any]] = {}
        for it in items:
            # reaction payload layout (as in your example)
            # it['payload'] = {
            #   'conversation_id': ...,
            #   'payload': {'reaction': {...}},
            #   'meta': {'rn': ..., 'turn_id': ... , 'origin': ...},
            #   ...
            # }
            p = (it.get("payload") or {})
            conversation_id = p.get("conversation_id")
            if not conversation_id:
                logger.warning("fetch_feedback_conversations_in_period: missing conversation_id in reaction payload; skipping")
                continue

            meta = p.get("meta") or {}
            rn = meta.get("rn")  # required in each feedback item
            # Prefer meta.turn_id; fall back to top-level turn_id
            tid = meta.get("turn_id") or it.get("turn_id")
            if not tid:
                # If somehow no turn_id, skip
                logger.warning("fetch_feedback_conversations_in_period: missing turn_id in reaction; skipping")
                continue

            reaction_obj = (p.get("payload") or {}).get("reaction") or {}
            # Use reaction.ts when present (authoritative), fall back to index ts
            ts = reaction_obj.get("ts") or it.get("ts")
            # Normalize fields
            origin = (reaction_obj.get("origin") or "").strip() or None
            reaction_val = reaction_obj.get("reaction")  # "ok" | "not_ok" | "neutral" | None
            confidence = reaction_obj.get("confidence", 0.0)
            text = reaction_obj.get("text", "")

            # Conversation bucket
            conv_bucket = by_conv.setdefault(conversation_id, {
                "conversation_id": conversation_id,
                "counts": {"total": 0, "user": 0, "machine": 0, "ok": 0, "not_ok": 0, "neutral": 0},
                "period_last_ts": None,  # latest reaction ts seen in window for this conversation
                "turns": {},             # turn_id -> { "first_ts": ..., "feedbacks": [ ... ] }
            })

            # Update conversation-level counts
            conv_bucket["counts"]["total"] += 1
            if origin == "user":
                conv_bucket["counts"]["user"] += 1
            elif origin == "machine":
                conv_bucket["counts"]["machine"] += 1
            if reaction_val == "ok":
                conv_bucket["counts"]["ok"] += 1
            elif reaction_val == "not_ok":
                conv_bucket["counts"]["not_ok"] += 1
            elif reaction_val in (None, "neutral"):
                conv_bucket["counts"]["neutral"] += 1

            # Update conversation's latest ts
            if ts and ((conv_bucket["period_last_ts"] is None) or (ts > conv_bucket["period_last_ts"])):
                conv_bucket["period_last_ts"] = ts

            # Turn bucket
            t = conv_bucket["turns"].setdefault(tid, {
                "turn_id": tid,
                "first_ts": ts,     # earliest reaction ts for this turn within window
                "feedbacks": [],    # list of reaction-derived feedbacks
            })
            if ts and (t["first_ts"] is None or ts < t["first_ts"]):
                t["first_ts"] = ts

            # Append feedback (include rn)
            t["feedbacks"].append({
                "turn_id": tid,
                "ts": ts,
                "text": text,
                "reaction": reaction_val,
                "confidence": confidence,
                "origin": origin,
                "rn": rn,
            })

        if not by_conv:
            return {
                "tenant": tenant,
                "project": project,
                "window": {"start": start_iso, "end": end_iso},
                "items": [],
                "next_cursor": None,
            }

        # ------- enrich with conversation meta (started_at / last_activity_at) -------
        conv_meta_rows = await self.idx.list_user_conversations(
            user_id=user_id,
            since=None,
            limit=None,
            days=3650,
            include_conv_start_text=False,
            bundle_id=bundle_id,
        )
        meta_map = {r["conversation_id"]: r for r in (conv_meta_rows or [])}

        # Build conversation list (sorted by last_activity desc, fallback to period_last_ts)
        conv_list: List[Dict[str, Any]] = []
        for cid, data in by_conv.items():
            meta = meta_map.get(cid) or {}
            conv_list.append({
                "conversation_id": cid,
                "started_at": meta.get("started_at"),
                "last_activity_at": meta.get("last_activity_at") or data.get("period_last_ts"),
                "counts": data["counts"],
                "turns": data["turns"],  # keep dict for now (turn_id -> {...})
            })

        hidden = await self._conversations_being_deleted(user_id, [c["conversation_id"] for c in conv_list])
        if hidden:
            conv_list = [c for c in conv_list if c["conversation_id"] not in hidden]
        conv_list.sort(key=lambda x: (x.get("last_activity_at") or ""), reverse=True)

        # ------- pagination over conversations -------
        start_idx = _decode_cursor(cursor)
        end_idx = min(len(conv_list), start_idx + max(1, int(limit)))
        page = conv_list[start_idx:end_idx]
        next_cursor = _encode_cursor(end_idx) if end_idx < len(conv_list) else None

        # ------- build final items -------
        items_out: List[Dict[str, Any]] = []
        for row in page:
            turns_out = None
            if include_turns:
                # Convert {turn_id: {...}} → list, sort by first_ts asc for readability,
                # and sort feedbacks within each turn by ts asc.
                turns_map = row["turns"] or {}
                turns_out = []
                for tid, tb in turns_map.items():
                    fbs = list(tb.get("feedbacks") or [])
                    fbs.sort(key=lambda fb: fb.get("ts") or "")
                    turns_out.append({
                        "turn_id": tid,
                        "ts": tb.get("first_ts"),
                        "feedbacks": fbs,
                    })
                turns_out.sort(key=lambda t: t.get("ts") or "")

            items_out.append({
                "conversation_id": row["conversation_id"],
                "last_activity_at": row["last_activity_at"],
                "started_at": row["started_at"],
                "feedback_counts": {
                    "total": row["counts"]["total"],
                    "user": row["counts"]["user"],
                    "machine": row["counts"]["machine"],
                    "ok": row["counts"]["ok"],
                    "not_ok": row["counts"]["not_ok"],
                    "neutral": row["counts"]["neutral"],
                },
                **({"turns": turns_out} if include_turns else {}),
            })

        return {
            "tenant": tenant,
            "project": project,
            "window": {"start": start_iso, "end": end_iso},
            "items": items_out,
            "next_cursor": next_cursor,
        }


    async def save_artifact(
            self,
            *,
            kind: str,
            tenant: str, project: str, user_id: str,
            conversation_id: str, user_type: str,
            turn_id: str,
            content: dict,
            content_str: Optional[str] = None,
            meta: Optional[Dict[str, Any]] = None,
            extra_tags: Optional[List[str]] = None,
            bundle_id: Optional[str] = None,
            agent_id: Optional[str] = None,
            index_only: bool = False,
            store_only: bool = False,
            embedding: Optional[List[float]] = None,
            ttl_days: Optional[int] = None,
            anchors_text: str = "",
    ) -> Dict[str, Any]:
        """Writes artifact to store and/or index.

        Notes:
          - content_str is the text persisted into the index row (conv_messages.text).
          - anchors_text is the row's verbatim, top-weight lexical field (the same
            field a turn summary's Retrieval-anchors land in); empty keeps the
            row body-only.
          - index_only=True  => skip blob store, write index only (hosted_uri="index_only").
          - store_only=True  => write blob store only, skip index row.
        """

        artifact_tag = f"artifact:{kind}" if not kind.startswith("artifact:") else kind
        tags = [f"turn:{turn_id}", artifact_tag]
        if not content_str:
            content_str = json.dumps(content, ensure_ascii=False) if isinstance(content, dict) else str(content)
        if extra_tags:
            tags.extend([t for t in extra_tags if isinstance(t, str) and t.strip()])
        if index_only and store_only:
            raise ValueError("save_artifact: index_only and store_only cannot both be True.")
        hosted_uri = None
        message_id = None
        rn = None
        if not index_only:
            base_meta = {"kind": kind, "turn_id": turn_id}
            if meta:
                base_meta.update({k: v for k, v in meta.items() if v is not None})
            hosted_uri, message_id, rn = await self.store.put_message(
                tenant=tenant, project=project, user=user_id, fingerprint=None,
                conversation_id=conversation_id,
                bundle_id=bundle_id,
                role="artifact",
                text=content_str,
                id=kind,
                payload=content,
                meta=base_meta,
                embedding=None, user_type=user_type, turn_id=turn_id,
            )
        else:
            hosted_uri = "index_only"
        if not store_only:
            ttl_days = int(ttl_days or 365)
            await self.idx.add_message(
                user_id=user_id, conversation_id=conversation_id, turn_id=turn_id,
                bundle_id=bundle_id, agent_id=agent_id, role="artifact",
                text=content_str, hosted_uri=hosted_uri, ts=datetime.datetime.utcnow().isoformat()+"Z",
                tags=tags,
                ttl_days=ttl_days, user_type=user_type, embedding=embedding, message_id=message_id,
                anchors_text=str(anchors_text or ""),
            )
        return {"hosted_uri": hosted_uri, "message_id": message_id, "rn": rn}

    async def _find_latest_artifact_by_tags(
            self, *, kind: str, user_id: str, conversation_id: str, all_tags: list[str]
    ) -> Optional[dict]:
        """
        Find the latest *index row* for an artifact of `kind` that contains ALL `all_tags`.
        Returns a slim row dict (id, message_id, role, text, hosted_uri, ts, tags).
        """
        artifact_tag = f"artifact:{kind}" if not kind.startswith("artifact:") else kind
        # ensure the kind tag is in all_tags
        tags = list(dict.fromkeys(list(all_tags or []) + [artifact_tag]))

        res = await self.idx.fetch_recent(
            user_id=user_id,
            conversation_id=conversation_id,
            roles=("artifact",),
            all_tags=tags,       # ALL tags must be present
            limit=1,
            days=365
        )
        return (res[0] if res else None)

    async def upsert_artifact(
            self,
            *,
            kind: str,
            tenant: str, project: str, user_id: str,
            conversation_id: str, user_type: str,
            turn_id: str,
            bundle_id: str,
            content: dict,
            unique_tags: List[str],
            preserve_ts: bool = False,
            original_ts: Optional[str] = None,
            index_only: bool = False,
    ) -> Dict[str, Any]:
        """
        Idempotent write of a single logical artifact (e.g., a memory bucket) identified
        by its unique_tags (e.g., ["mem:bucket:<id>"]). If an index row exists, update
        that row (text, hosted_uri, tags, ts) in place; otherwise create a fresh artifact.

        If preserve_ts=True, keep the original timestamp instead of updating to now.
        Returns: {"mode": "update"|"insert", "id": <conv_messages.id>, "message_id": "...", "hosted_uri": "..."}
        """
        # 1) find the existing row
        artifact_tag = f"artifact:{kind}" if not kind.startswith("artifact:") else kind
        all_tags = [artifact_tag] + list(unique_tags or [])
        existing = await self._find_latest_artifact_by_tags(
            kind=kind, user_id=user_id, conversation_id=conversation_id, all_tags=all_tags
        )

        # Normalize payload string (what we also index as text)
        content_str = json.dumps(content, ensure_ascii=False)

        if not existing:
            # No prior row -> normal create
            saved = await self.save_artifact(
                kind=kind,
                tenant=tenant, project=project, user_id=user_id, conversation_id=conversation_id,
                user_type=user_type, turn_id=turn_id, bundle_id=bundle_id,
                content=content, content_str=content_str, extra_tags=unique_tags,
                index_only=index_only,
            )
            return {"mode": "insert", **saved}

        # 2) Write a new message blob and then point the index row at it
        hosted_uri = None
        message_id = existing.get("message_id")
        rn = None
        if not index_only:
            hosted_uri, message_id, rn = await self.store.put_message(
                tenant=tenant, project=project, user=user_id, fingerprint=None,
                conversation_id=conversation_id, bundle_id=bundle_id,
                role="artifact", text=content_str,
                id=kind,
                payload=content,
                meta={"kind": kind, "turn_id": turn_id},
                embedding=None, user_type=user_type, turn_id=turn_id,
            )
        else:
            hosted_uri = "index_only"

        # 3) update the existing index row in place
        # Determine timestamp: preserve original or update to now
        if preserve_ts and original_ts:
            update_ts = original_ts
        elif preserve_ts:
            # Try to get from existing record
            update_ts = existing.get("ts")
        else:
            # Normal behavior: update to now
            update_ts = datetime.datetime.utcnow().isoformat() + "Z"

        # Merge/normalize tags (keep artifact kind + unique tags)
        tags = list(dict.fromkeys((existing.get("tags") or []) +
                                  [artifact_tag, f"turn:{turn_id}"] +
                                  list(unique_tags or [])))

        await self.idx.update_message(
            id=int(existing["id"]),
            text=content_str,
            tags=tags,
            hosted_uri=hosted_uri,
            ts=update_ts,  # Use preserved or new timestamp
        )
        return {"mode": "update", "id": int(existing["id"]), "message_id": message_id, "hosted_uri": hosted_uri}

    async def _conversations_being_deleted(self, user_id: str, conversation_ids: Sequence[str]) -> set:
        """Conversations with an open deletion: hidden from listings until the deletion finishes."""
        checker = getattr(self.idx, "conversations_being_deleted", None)
        if checker is None or not conversation_ids:
            return set()
        return await checker(user_id=user_id, conversation_ids=list(conversation_ids))

    async def list_conversations(
            self,
            user_id: str,
            *,
            last_n: Optional[int] = None,
            started_after: Optional[Union[str, datetime]] = None,
            days: int = 365,
            include_titles: bool = True,
            bundle_id: Optional[str] = None,
            agent_id: Optional[str] = None,
            ctx: Optional[dict] = None,
    ) -> Dict[str, Any]:
        """
        List conversations for a user.

        Filters:
          - started_after: only conversations with any activity on/after this timestamp
          - last_n: return only the newest N conversations by last activity

        Returns:
          {
            "user_id": ...,
            "items": [
              {
                "conversation_id": "...",
                "started_at": "<ISO8601 or null>",
                "last_activity_at": "<ISO8601>",
                ["title": "..."]
              }, ...
            ]
          }
        """
        # Fetch latest timeline artifacts and group by conversation
        tag = f"artifact:{TIMELINE_KIND}"
        fetch_limit = max(5000, int(last_n or 0) * 5) if last_n else 5000
        rows = await self.idx.fetch_recent(
            user_id=user_id,
            roles=("artifact",),
            any_tags=[tag],
            days=days,
            limit=fetch_limit,
            bundle_id=bundle_id,
            agent_id=agent_id,
            ctx=ctx,
        )

        by_conv: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            cid = r.get("conversation_id")
            if not cid or cid in by_conv:
                continue
            txt = r.get("text") or ""
            parsed = {}
            if txt:
                try:
                    parsed = json.loads(txt)
                except Exception:
                    parsed = {}
            started_at = parsed.get("conversation_started_at") or None
            last_activity_at = parsed.get("last_activity_at") or r.get("ts")
            if last_activity_at is not None:
                try:
                    last_activity_at = isoz(str(last_activity_at)) if not isinstance(last_activity_at, str) else isoz(last_activity_at)
                except Exception:
                    pass
            title = parsed.get("conversation_title") if include_titles else None
            item = {
                "conversation_id": cid,
                "started_at": started_at,
                "last_activity_at": last_activity_at,
            }
            if include_titles and title:
                item["title"] = str(title).strip()
            # A fork-seeded conversation (subagent child) carries its backref
            # on the timeline; expose it so clients can render the row under
            # its parent instead of as a top-level conversation.
            forked_from = _timeline_forked_from(parsed)
            if forked_from:
                item["forked_from"] = forked_from
            by_conv[cid] = item

        items = list(by_conv.values())
        hidden = await self._conversations_being_deleted(user_id, [i["conversation_id"] for i in items])
        if hidden:
            items = [i for i in items if i["conversation_id"] not in hidden]
        if started_after is not None:
            try:
                cutoff = ts_key(started_after)
            except Exception:
                cutoff = float("-inf")
            items = [i for i in items if ts_key(i.get("last_activity_at")) >= cutoff]

        items.sort(key=lambda x: ts_key(x.get("last_activity_at")), reverse=True)
        if last_n:
            items = items[: max(1, int(last_n))]

        return {"user_id": user_id, "items": items}

    async def get_conversation_details(
        self,
        user_id: str,
        conversation_id: str,
        *,
        bundle_id: Optional[str] = None,
        bundle_ids: Optional[Sequence[str]] = None,
        agent_id: Optional[str] = None,
        ctx: Optional[dict] = None,
    ):
        """
        Reconstructed from conv timeseries
        :param user_id:
        :param conversation_id:
        :return:
        """
        query_ctx = dict(self._load_ctx(ctx) or {})
        if bundle_id is None:
            query_ctx.pop("bundle_id", None)
            query_ctx.pop("app_bundle_id", None)
        # 1) Load the latest timeline artifact and extract conversation details.
        conversation_title = None
        conversation_started_at = None
        sources_pool = []
        timeline_bundle_id = None
        conversation_forked_from = None
        try:
            res_ws = await self.recent(
                kinds=[f"artifact:{TIMELINE_KIND}"],
                roles=("artifact",),
                limit=1,
                user_id=user_id,
                conversation_id=conversation_id,
                with_payload=False,
                bundle_id=bundle_id,
                bundle_ids=bundle_ids,
                agent_id=agent_id,
                ctx=query_ctx,
            )
            ws_items = list(res_ws.get("items") or [])
            if ws_items:
                timeline_metadata = ws_items[0]
                timeline_bundle_id = timeline_metadata.get("bundle_id")
                timeline_metadata = json.loads(timeline_metadata.get("text") or "") or {}
                title = (timeline_metadata.get("conversation_title") or "").strip()
                if title:
                    conversation_title = title
                conversation_started_at = (timeline_metadata.get("conversation_started_at") or "").strip() or None
                if isinstance(timeline_metadata.get("sources_pool"), list):
                    sources_pool = timeline_metadata.get("sources_pool") or []
                conversation_forked_from = _timeline_forked_from(timeline_metadata)
        except Exception:
            conversation_title = None
            conversation_started_at = None
            conversation_forked_from = None
        ui_artifacts_tags = UI_ARTIFACT_TAGS
        # 3) Get raw turn-tag occurrences (chronological, duplicates preserved)
        occurrences = await self.idx.get_conversation_turn_ids_from_tags(
            user_id=user_id,
            conversation_id=conversation_id,
            bundle_id=bundle_id,
            bundle_ids=bundle_ids,
            agent_id=agent_id,
            ctx=query_ctx,
        )
        # 4) Aggregate to first/last timestamps per turn_id, preserving first-seen order
        turns_map: Dict[str, Dict[str, str|List]] = {}
        order: List[str] = []
        started_at = conversation_started_at
        last_activity_at = None
        bundle_ids: List[str] = []
        seen_bundle_ids = set()

        for occ in occurrences:

            tid = occ.get("turn_id")
            ts = occ.get("ts")
            if not tid or not ts:
                continue
            if not started_at:
                started_at = ts

            tags = occ.get("tags") or []
            occ_bundle_id = occ.get("bundle_id")
            if occ_bundle_id and occ_bundle_id not in seen_bundle_ids:
                seen_bundle_ids.add(occ_bundle_id)
                bundle_ids.append(occ_bundle_id)
            hit = next((t for t in tags if t in ui_artifacts_tags), None)
            turn_ui_artifacts = turns_map.get(tid, {}).get("artifacts", [])
            if hit:
                turn_ui_artifacts.append({"message_id": occ.get("mid"), "type": hit})
            if tid not in turns_map:
                turns_map[tid] = {
                    "turn_id": tid,
                    "ts_first": ts,
                    "ts_last": ts,
                    "artifacts": turn_ui_artifacts,
                    "bundle_id": occ_bundle_id,
                }
                order.append(tid)
            else:
                # update last-seen timestamp
                turns_map[tid]["ts_last"] = ts
                if not turns_map[tid].get("bundle_id") and occ_bundle_id:
                    turns_map[tid]["bundle_id"] = occ_bundle_id
                last_activity_at = ts

        if timeline_bundle_id and timeline_bundle_id not in seen_bundle_ids:
            seen_bundle_ids.add(timeline_bundle_id)
            bundle_ids.append(timeline_bundle_id)

        turns = [turns_map[tid] for tid in order]
        result = {
            "user_id": user_id,
            "conversation_id": conversation_id,
            "conversation_title": conversation_title,
            "started_at": started_at,
            "last_activity_at": last_activity_at,
            "turns": turns,
            "sources_pool": sources_pool
        }
        if conversation_forked_from:
            result["forked_from"] = conversation_forked_from
        if bundle_ids:
            result["bundle_ids"] = bundle_ids
            if len(bundle_ids) == 1:
                result["bundle_id"] = bundle_ids[0]
        return result

    async def conversation_exists(
            self,
            *,
            user_id: str,
            conversation_id: str,
            bundle_id: Optional[str] = None,
            bundle_ids: Optional[Sequence[str]] = None,
    ) -> bool:
        """
        Best-effort check whether a conversation exists for a given user.

        Strategy:
          1) Look for the conv.start fingerprint (artifact:turn.fingerprint.v1 + conv.start tag)
          2) Fallback: check if there is any turn activity in the index for this conversation.

        Returns:
          True if conversation appears to exist, False otherwise.
        """
        if not user_id or not conversation_id:
            return False

        try:
            # 1) Check conv.start fingerprint within this conversation
            if bundle_ids is None:
                data = await self.search(
                    query=None,
                    embedding=None,
                    kinds=(FINGERPRINT_KIND,),
                    scope="conversation",
                    days=3650,
                    top_k=1,
                    include_deps=False,
                    with_payload=False,
                    ctx=None,
                    user_id=user_id,
                    conversation_id=conversation_id,
                    any_tags=None,
                    all_tags=[CONV_START_FPS_TAG],
                    not_tags=None,
                    timestamp_filters=None,
                    bundle_id=bundle_id,
                )

                if data.get("items"):
                    return True

            # 2) Fallback: any turn activity seen via tags
            occ = await self.idx.get_conversation_turn_ids_from_tags(
                user_id=user_id,
                conversation_id=conversation_id,
                bundle_id=bundle_id,
                bundle_ids=bundle_ids,
            )
            return bool(occ)

        except Exception as e:
            logger.error(
                f"conversation_exists check failed for user={user_id}, "
                f"conversation_id={conversation_id}: {e}",
                exc_info=True,
            )
            # Best-effort: on error, treat as non-existent
            return False

    async def fetch_conversation_artifacts(
        self,
        *,
        user_id: str,
        conversation_id: str,
        turn_ids: Optional[List[str]] = None,
        materialize: bool = False,
        days: int = 365,
        bundle_id: Optional[str] = None,
        bundle_ids: Optional[Sequence[str]] = None,
        agent_id: Optional[str] = None,
        ctx: Optional[dict] = None,
    ) -> Dict[str, Any]:
        # For this endpoint, missing external bundle_id means "do not filter by bundle".
        # Preserve other context fields if present, but strip ambient bundle fields so
        # nested index/recent/materialize_turn calls do not silently reintroduce a
        # bundle filter from request/accounting context.
        query_ctx = dict(self._load_ctx(ctx) or {})
        if bundle_id is None:
            query_ctx.pop("bundle_id", None)
            query_ctx.pop("app_bundle_id", None)

        # 1) Collect UI-visible artifacts per turn (existing behavior)
        occ = await self.idx.get_conversation_turn_ids_from_tags(
            user_id=user_id,
            conversation_id=conversation_id,
            days=days,
            bundle_id=bundle_id,
            bundle_ids=bundle_ids,
            agent_id=agent_id,
            turn_ids=turn_ids or None,
            ctx=query_ctx,
        )

        conversation_title = None
        timeline_sources_pool: List[Dict[str, Any]] = []
        conversation_forked_from = None
        try:
            # Fetch timeline artifact and read conversation_title from its payload
            res_ws = await self.recent(
                kinds=(f"artifact:{TIMELINE_KIND}",),
                roles=("artifact",),
                limit=1,
                days=days,
                user_id=user_id,
                conversation_id=conversation_id,
                with_payload=False,
                bundle_id=bundle_id,
                bundle_ids=bundle_ids,
                agent_id=agent_id,
                ctx=query_ctx,
            )
            ws_items = list(res_ws.get("items") or [])
            if ws_items:
                timeline_metadata = ws_items[0]
                timeline_metadata = json.loads(timeline_metadata.get("text") or "") or {}
                title = (timeline_metadata.get("conversation_title") or "").strip()
                if title:
                    conversation_title = title
                if isinstance(timeline_metadata.get("sources_pool"), list):
                    timeline_sources_pool = timeline_metadata.get("sources_pool") or []
                conversation_forked_from = _timeline_forked_from(timeline_metadata)
                logger.info(
                    "fetch_conversation_artifacts: timeline title=%s conversation_id=%s items=%d",
                    "set" if conversation_title else "missing",
                    conversation_id,
                    len(ws_items),
                )
            else:
                logger.info(
                    "fetch_conversation_artifacts: no timeline items conversation_id=%s",
                    conversation_id,
                )
        except Exception:
            timeline_sources_pool = []
            conversation_title = None
            conversation_forked_from = None

        if not occ and not (turn_ids or []):
            result = {
                "user_id": user_id,
                "conversation_id": conversation_id,
                "conversation_title": conversation_title,
                "turns": []
            }
            if conversation_forked_from:
                result["forked_from"] = conversation_forked_from
            return result

        turns_map: Dict[str, Dict[str, Any]] = {}
        order: List[str] = []
        to_materialize: List[Dict[str, Any]] = []
        skip_types = {"artifact:user.attachment", "artifact:assistant.file"}

        if turn_ids:
            for tid in turn_ids:
                if tid in turns_map:
                    continue
                turns_map[tid] = {"turn_id": tid, "artifacts": []}
                order.append(tid)

        for r in occ:
            tid = r["turn_id"]
            tags = set(r.get("tags") or [])
            if tid not in turns_map:
                turns_map[tid] = {"turn_id": tid, "artifacts": []}
                order.append(tid)

            tag_hits = UI_ARTIFACT_TAGS & tags
            if not tag_hits:
                continue

            tag_type = next(iter(tag_hits))
            if tag_type in skip_types:
                continue

            # only user-origin reactions are considered "feedback"
            if "artifact:turn.log.reaction" in tag_hits and "origin:user" not in tags:
                continue

            item: Dict[str, Any] = {
                "message_id": r.get("mid"),
                "type": tag_type,
                "ts": r.get("ts"),
                "hosted_uri": r.get("hosted_uri"),
                "bundle_id": r.get("bundle_id"),
            }

            turns_map[tid]["artifacts"].append(item)

            if materialize and item.get("hosted_uri") and item.get("hosted_uri") != "index_only":
                # Keep a reference so we can materialize later
                to_materialize.append(item)

        # 2) Materialize artifacts concurrently (bounded)
        if materialize and to_materialize:
            sem = asyncio.Semaphore(MAX_CONCURRENT_ARTIFACT_FETCHES)

            tasks = [self._materialize_artifact(item, sem) for item in to_materialize]
            results = await asyncio.gather(*tasks, return_exceptions=True)

            # Determine which items to drop (payload/meta missing)
            drop_ids = set()
            for item, result in zip(to_materialize, results):
                if isinstance(result, Exception):
                    # Extremely defensive: keep artifact but mark as not loaded
                    item["data"] = None
                    continue
                if result is False:
                    drop_ids.add(id(item))

            if drop_ids:
                # Remove dropped artifacts while preserving order
                for turn in turns_map.values():
                    turn["artifacts"] = [
                        a for a in turn["artifacts"] if id(a) not in drop_ids
                    ]
        async def _materialize_turn_log_artifacts(
            tid: str,
            sources_pool_for_conv: List[Dict[str, Any]],
        ) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, bool], List[Dict[str, Any]]]:
            mat = await self.materialize_turn(
                turn_id=tid,
                scope="conversation",
                days=days,
                user_id=user_id,
                conversation_id=conversation_id,
                bundle_id=bundle_id,
                with_payload=True,
                ctx=query_ctx,
            )
            turn_log_item = mat.get("turn_log") or {}
            turn_log_payload = unwrap_payload(turn_log_item)
            if not isinstance(turn_log_payload, dict):
                return [], [], {}, []

            ts = turn_log_payload.get("ts") or turn_log_item.get("ts")
            out: List[Dict[str, Any]] = []
            sources_pool = turn_log_payload.get("sources_pool") or []
            # Structured fork descriptors written at the turn's end
            # (react.delegate fork markers lifted onto the turn log):
            # [{child_conversation_id, charter_goal, forked_at}] — what
            # clients use to inline child-conversation threads at this turn.
            forks = [
                f for f in (turn_log_payload.get("forks") or [])
                if isinstance(f, dict) and f.get("child_conversation_id")
            ]

            blocks = turn_log_payload.get("blocks")
            if not isinstance(blocks, list):
                blocks = []
            replace_types: Dict[str, bool] = {}
            view: Dict[str, Any] = {}

            if blocks:
                view = build_turn_view(
                    turn_id=tid,
                    blocks=blocks,
                    sources_pool=(sources_pool or sources_pool_for_conv or []),
                )
                for entry in iter_turn_user_input_entries(blocks, turn_id=tid):
                    row_meta: Dict[str, Any] = {"source": "turn_log"}
                    for key in ("path", "batch_id", "event_ids"):
                        value = entry.get(key)
                        if value:
                            row_meta[key] = value
                    meta = entry.get("meta") if isinstance(entry.get("meta"), dict) else {}
                    for key in ("message_id", "stream_id", "sequence", "event_kind", "event_type", "is_continuation", "target_turn_id", "active_turn_id_at_ingress", "owner_turn_id"):
                        if meta.get(key) is not None:
                            row_meta[key] = meta.get(key)
                    row_data: Dict[str, Any] = {
                        "text": str(entry.get("text") or ""),
                        "event_type": entry.get("user_event_type") or "event.user.prompt",
                        "contexts": entry.get("contexts") or [],
                        "attachments": entry.get("attachments") or [],
                        "meta": row_meta,
                    }
                    if row_meta.get("is_continuation") is not None:
                        row_data["is_continuation"] = bool(row_meta.get("is_continuation"))
                    replace_types["chat:user"] = True
                    out.append({
                        "message_id": None,
                        "type": "chat:user",
                        "ts": entry.get("ts") or ts or "",
                        "hosted_uri": None,
                        "bundle_id": turn_log_item.get("bundle_id"),
                        "data": row_data,
                    })

                for _blk in blocks:
                    if not isinstance(_blk, dict):
                        continue
                    _blk_tid = str(_blk.get("turn_id") or "").strip()
                    if _blk_tid and _blk_tid != tid:
                        continue
                    _btype = (_blk.get("type") or "").strip()
                    _text = (_blk.get("text") or "").strip()
                    if not _text:
                        continue
                    _row_type: Optional[str] = None
                    _row_data: Dict[str, Any] = {}
                    _path = str(_blk.get("path") or "").strip()
                    _blk_meta = _blk.get("meta") if isinstance(_blk.get("meta"), dict) else {}
                    _row_meta: Dict[str, Any] = {"source": "turn_log"}
                    if _path:
                        _row_meta["path"] = _path
                    for _key in ("message_id", "stream_id", "sequence", "event_kind", "event_type", "is_continuation", "target_turn_id", "active_turn_id_at_ingress", "owner_turn_id"):
                        if _blk_meta.get(_key) is not None:
                            _row_meta[_key] = _blk_meta.get(_key)
                    if _btype in {"user.prompt", "user.followup", "user.followup.preserved", "user.steer", "user.steer.preserved"}:
                        continue
                    if _btype == "assistant.completion":
                        _row_type = "chat:assistant"
                        _row_data = {"text": _text, "meta": _row_meta}
                    elif _btype in _SUBAGENT_COMPLETION_BLOCK_TYPES:
                        # The continuation turn opened by a subagent completion:
                        # its triggering input was authored by the helper, not
                        # the user. Surface it as the turn's user-input record
                        # carrying the authored_by/agent_title/handoff persona
                        # so a reloaded turn renders the helper in place of the
                        # "You" bubble (mirrors the live chat.start.data path).
                        _persona = _subagent_completion_persona_from_block_meta(_blk_meta)
                        if not _persona:
                            continue
                        _row_type = "chat:user"
                        _row_data = {
                            "text": str(_persona.get("handoff") or ""),
                            "event_type": _btype,
                            "contexts": [],
                            "attachments": [],
                            "meta": _row_meta,
                            **_persona,
                        }
                    else:
                        continue

                    _row_ts = (_blk.get("ts") or ts or "")
                    if _row_type == "chat:user":
                        if _row_meta.get("is_continuation") is not None:
                            _row_data["is_continuation"] = bool(_row_meta.get("is_continuation"))
                        replace_types["chat:user"] = True
                    elif _row_type == "chat:assistant":
                        replace_types["chat:assistant"] = True
                    out.append({
                        "message_id": None,
                        "type": _row_type,
                        "ts": _row_ts,
                        "hosted_uri": None,
                        "bundle_id": turn_log_item.get("bundle_id"),
                        "data": _row_data,
                    })

                for a in view.get("attachments") or []:
                    attachment_meta = {"kind": "user.attachment", "turn_id": tid}
                    for key in ("artifact_path", "event_kind", "event_type", "is_continuation", "message_id", "sequence", "ts"):
                        if a.get(key) is not None:
                            attachment_meta[key] = a.get(key)
                    out.append({
                        "message_id": a.get("message_id"),
                        "type": "artifact:user.attachment",
                        "ts": a.get("ts") or ts,
                        "hosted_uri": a.get("hosted_uri"),
                        "bundle_id": turn_log_item.get("bundle_id"),
                        "data": {"payload": a, "meta": attachment_meta},
                    })

                for f in view.get("files") or []:
                    if isinstance(f, dict):
                        from kdcube_ai_app.apps.chat.sdk.runtime.harness.workspace.references import normalize_file_payload
                        f = normalize_file_payload(f)
                    file_meta = {"kind": "assistant.file", "turn_id": tid}
                    for key in ("artifact_path", "tool_id", "tool_call_id", "call_id", "sub_type", "ts"):
                        if f.get(key) is not None:
                            file_meta[key] = f.get(key)
                    out.append({
                        "message_id": f.get("message_id"),
                        "type": "artifact:assistant.file",
                        "ts": f.get("ts") or ts,
                        "hosted_uri": f.get("hosted_uri"),
                        "bundle_id": turn_log_item.get("bundle_id"),
                        "data": {"payload": f, "meta": file_meta},
                    })

                followups = [x for x in (view.get("followups") or []) if isinstance(x, str)]
                if followups:
                    out.append({
                        "message_id": None,
                        "type": "artifact:conv.user_shortcuts",
                        "ts": ts,
                        "hosted_uri": None,
                        "bundle_id": turn_log_item.get("bundle_id"),
                        "data": {"payload": {"items": followups}, "meta": {"kind": "conv.user_shortcuts", "turn_id": tid}},
                    })

                clar_qs = [x for x in (view.get("clarification_questions") or []) if isinstance(x, str)]
                if clar_qs:
                    out.append({
                        "message_id": None,
                        "type": "artifact:conv.clarification_questions",
                        "ts": ts,
                        "hosted_uri": None,
                        "bundle_id": turn_log_item.get("bundle_id"),
                        "data": {"payload": {"items": clar_qs}, "meta": {"kind": "conv.clarification_questions", "turn_id": tid}},
                    })

                timeline_items = [i for i in (view.get("timeline_text") or []) if isinstance(i, dict) and i.get("text")]
                if timeline_items:
                    cleaned: List[Dict[str, Any]] = []
                    for it in timeline_items:
                        item: Dict[str, Any] = {}
                        for key in ("artifact_name", "text", "ts_first", "ts_last"):
                            val = it.get(key)
                            if val is not None:
                                item[key] = val
                        if item.get("text"):
                            cleaned.append(item)
                    if cleaned:
                        out.append({
                            "message_id": None,
                            "type": "artifact:conv.timeline_text.stream",
                            "ts": ts,
                            "hosted_uri": None,
                            "bundle_id": turn_log_item.get("bundle_id"),
                            "data": {
                                "payload": {"version": "v1", "items": cleaned},
                                "meta": {"kind": "conv.timeline_text.stream", "turn_id": tid},
                            },
                        })

                thinking_items = [i for i in (view.get("thinking") or []) if isinstance(i, dict) and i.get("text")]
                if thinking_items:
                    out.append({
                        "message_id": None,
                        "type": "artifact:conv.thinking.stream",
                        "ts": ts,
                        "hosted_uri": None,
                        "bundle_id": turn_log_item.get("bundle_id"),
                        "data": {
                            "payload": {"version": "v1", "items": thinking_items},
                            "meta": {"kind": "conv.thinking.stream", "turn_id": tid},
                        },
                    })

            # Synthesized artifacts expected by frontend from turn_log data
            if not sources_pool:
                sources_pool = list(sources_pool_for_conv or [])
            used_sources = [s for s in (view.get("citations") or []) if isinstance(s, dict) and s.get("url")]
            if used_sources:
                ts_candidates = []
                for s in used_sources:
                    if not isinstance(s, dict):
                        continue
                    for k in ("fetched_at", "fetched", "ts"):
                        val = (s.get(k) or "").strip() if isinstance(s.get(k), str) else s.get(k)
                        if val:
                            ts_candidates.append(val)
                            break
                citables_ts = max(ts_candidates) if ts_candidates else ts
                out.append({
                    "message_id": None,
                    "type": "artifact:solver.program.citables",
                    "ts": citables_ts,
                    "hosted_uri": None,
                    "bundle_id": turn_log_item.get("bundle_id"),
                    "data": {"payload": {"items": used_sources}, "meta": {"kind": "solver.program.citables", "turn_id": tid}},
                })

            # Per-file artifacts are emitted above; no grouped solver.program.files artifact.

            return out, sources_pool, replace_types, forks

        if order:
            sem = asyncio.Semaphore(MAX_CONCURRENT_ARTIFACT_FETCHES)

            async def _build_turn_artifacts(
                tid: str,
            ) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, bool], List[Dict[str, Any]]]:
                async with sem:
                    return await _materialize_turn_log_artifacts(tid, timeline_sources_pool)

            turn_artifacts = await asyncio.gather(*(_build_turn_artifacts(tid) for tid in order))
            sources_pool_by_turn: Dict[str, List[Dict[str, Any]]] = {}
            replace_by_turn: Dict[str, Dict[str, bool]] = {}
            for tid, result in zip(order, turn_artifacts):
                artifacts, sources_pool, replace_types, turn_forks = result
                if artifacts:
                    turns_map[tid]["artifacts"].extend(artifacts)
                if isinstance(sources_pool, list) and sources_pool:
                    sources_pool_by_turn[tid] = sources_pool
                if replace_types:
                    replace_by_turn[tid] = replace_types
                if turn_forks:
                    turns_map[tid]["forks"] = turn_forks

            if replace_by_turn:
                for tid, rep in replace_by_turn.items():
                    if not rep:
                        continue
                    kept = []
                    for a in (turns_map.get(tid) or {}).get("artifacts") or []:
                        if a.get("type") in rep and (a.get("data") or {}).get("meta", {}).get("source") != "turn_log":
                            continue
                        kept.append(a)
                    turns_map[tid]["artifacts"] = kept

            if materialize and sources_pool_by_turn:
                for tid in order:
                    sources_pool = sources_pool_by_turn.get(tid) or []
                    if not sources_pool:
                        continue
                    citation_map = citation_utils.build_citation_map_from_sources(sources_pool)
                    if not citation_map:
                        continue
                    for item in (turns_map.get(tid) or {}).get("artifacts") or []:
                        if item.get("type") != "chat:assistant":
                            continue
                        data = item.get("data") or {}
                        raw_text = (data.get("text") or "").strip()
                        if not raw_text:
                            continue
                        opts = citation_utils.CitationRenderOptions(
                            mode="links",
                            embed_images=False,
                            keep_unresolved=False,
                            first_only=False,
                        )
                        rendered = citation_utils.replace_citation_tokens_batch(raw_text, citation_map, opts)
                        data["text"] = rendered

            for tid in order:
                artifacts_for_turn = (turns_map.get(tid) or {}).get("artifacts") or []
                turns_map[tid]["artifacts"] = [
                    item
                    for _idx, item in sorted(
                        enumerate(artifacts_for_turn),
                        key=lambda pair: (ts_key((pair[1] or {}).get("ts")), pair[0]),
                    )
                ]

        bundle_ids: List[str] = []
        seen_bundle_ids = set()
        for turn in (turns_map.get(tid) for tid in order):
            if not turn:
                continue
            for artifact in turn.get("artifacts") or []:
                inferred_bundle_id = artifact.get("bundle_id")
                if inferred_bundle_id and inferred_bundle_id not in seen_bundle_ids:
                    seen_bundle_ids.add(inferred_bundle_id)
                    bundle_ids.append(inferred_bundle_id)

        result = {
            "user_id": user_id,
            "conversation_id": conversation_id,
            "conversation_title": conversation_title,
            "turns": [turns_map[tid] for tid in order],
        }
        if conversation_forked_from:
            result["forked_from"] = conversation_forked_from
        if bundle_ids:
            result["bundle_ids"] = bundle_ids
            if len(bundle_ids) == 1:
                result["bundle_id"] = bundle_ids[0]
        return result

    async def get_conversation_state(
            self,
            *,
            user_id: str,
            conversation_id: str,
            bundle_id: Optional[str] = None,
            bundle_ids: Optional[Sequence[str]] = None,
            missing_as_idle: bool = True,
    ) -> Optional[dict]:
        row = await self.idx.get_conversation_state_row(
            user_id=user_id,
            conversation_id=conversation_id,
            bundle_id=bundle_id,
            bundle_ids=bundle_ids,
        )
        if not row:
            return {"state": "idle", "updated_at": None, "meta": {}} if missing_as_idle else None
        tags = set(row.get("tags") or [])
        state = "idle"
        for t in tags:
            if isinstance(t, str) and t.startswith("conv.state:"):
                state = t.split(":", 1)[1]
                break
        payload = {}
        try:
            if row.get("hosted_uri"):
                payload = await self.store.get_message(row["hosted_uri"])
        except Exception:
            payload = {}
        return {
            "state": state,
            "updated_at": row.get("ts"),
            "meta": (payload.get("payload") or {}) if isinstance(payload, dict) else {},
        }

    async def set_conversation_state(
            self,
            *,
            tenant: str,
            project: str,
            user_id: str,
            conversation_id: str,
            new_state: str,                     # 'idle' | 'in_progress' | 'error'
            by_instance: str | None = None,
            request_id: str | None = None,
            last_turn_id: str | None = None,    # <— still stored in S3 payload; also passed to index as tag
            require_not_in_progress: bool = False,
            user_type: str = "system",
            bundle_id: str | None = None,
    ) -> dict:
        """
        Returns: {
          "ok": bool,
          "updated_at": str,
          "state": str | None,
          "current_turn_id": str | None,
          "row": {...}   # index row if available
        }
        """
        now_iso = datetime.datetime.utcnow().isoformat() + "Z"
        payload = {
            "state": new_state,
            "updated_at": now_iso,
            **({"by_instance": by_instance} if by_instance else {}),
            **({"request_id": request_id} if request_id else {}),
            **({"last_turn_id": last_turn_id} if last_turn_id else {}),
        }

        # Persist a tiny artifact for lineage
        hosted_uri, message_id, rn = await self.store.put_message(
            tenant=tenant, project=project, user=user_id, fingerprint=None,
            conversation_id=conversation_id, turn_id="conv", role="artifact", text="",
            id="conversation.state", bundle_id=bundle_id, payload=payload,
            meta={"kind": "conversation.state"},
            embedding=None, user_type=user_type,
            msg_ts=now_iso.replace(":", "-"),
        )

        res = await self.idx.try_set_conversation_state_cas(
            user_id=user_id, conversation_id=conversation_id,
            new_state=new_state, hosted_uri=hosted_uri, now_ts=now_iso,
            require_not_in_progress=require_not_in_progress,
            last_turn_id=last_turn_id,   # <— NEW
            bundle_id=bundle_id,
        )

        return {
            "ok": bool(res.get("ok")),
            "updated_at": now_iso,
            "state": res.get("state"),
            "current_turn_id": res.get("current_turn_id"),
            "row": res.get("row"),
        }

    async def register_conversation(
            self,
            *,
            tenant: str,
            project: str,
            user_id: str,
            conversation_id: str,
            bundle_id: str,
            user_type: str = "system",
    ) -> Optional[dict]:
        """Make a conversation known (owner, application) before its first turn.

        Connection Hub seeds a conversation's capability slice only after the
        registry shows the conversation owned by this user in this application;
        the picker can write before the first message, so it registers the
        conversation first. An existing state row is returned unchanged (its
        state, turn and application are never overwritten).
        """
        row = await self.idx.get_conversation_state_row(user_id=user_id, conversation_id=conversation_id)
        if row:
            return row
        if await self.idx.open_conversation_deletion(user_id=user_id, conversation_id=conversation_id):
            # Registering it now would leave state behind the deletion.
            return None
        now_iso = datetime.datetime.utcnow().isoformat() + "Z"
        hosted_uri, _message_id, _rn = await self.store.put_message(
            tenant=tenant, project=project, user=user_id, fingerprint=None,
            conversation_id=conversation_id, turn_id="conv", role="artifact", text="",
            id="conversation.state", bundle_id=bundle_id,
            payload={"state": "idle", "updated_at": now_iso, "registered_by": "capability_selection"},
            meta={"kind": "conversation.state"},
            embedding=None, user_type=user_type,
            msg_ts=now_iso.replace(":", "-"),
        )
        return await self.idx.register_conversation_state(
            user_id=user_id, conversation_id=conversation_id, bundle_id=bundle_id,
            hosted_uri=hosted_uri, now_ts=now_iso,
        )

    async def delete_conversation(
            self,
            *,
            tenant: str,
            project: str,
            user_id: str,
            conversation_id: str,
            user_type: str,
            bundle_id: Optional[str] = None,
            bundle_ids: Optional[Sequence[str]] = None,
            fingerprint: Optional[str] = None,
            actor: Optional[str] = None,
            reason: str = "user delete",
            lock_wait_s: float = DELETE_LOCK_WAIT_S,
    ) -> Dict[str, int]:
        """
        Hard-delete a conversation for a user:

          1) Remove its messages from both index tiers (hot rows and edges,
             archived cold records) and their bodies, through retention's
             audited `delete_messages` (actor defaults to the user).
             Raises `ConversationDeleteUnavailable` (retryable, HTTP 503) and
             deletes nothing when the cold tier cannot be resolved
             (code conversation_delete_cold_unavailable) or the retention
             lock stays held for `lock_wait_s` (ConversationDeleteBusy).
          2) Only when step 1 took the whole conversation (no app filter, or
             one that leaves no message of the conversation outside it):
             best-effort delete of what is left in ConversationStore under
             conversation/attachments/executions for this conversation. A
             deletion that leaves other apps' messages stops after step 1:
             the conversation's storage also holds their bodies and
             attachments, and step 1 already deleted, with a ledger row each,
             every object the filter selects.

        Returns a dict with counts:
          {
            "deleted_messages": ...,
            "deleted_storage_messages": ...,
            "deleted_storage_attachments": ...,
            "deleted_storage_executions": ...
          }
        """
        # 1) Delete index rows in both tiers, with their bodies
        retention = self.idx.retention(store=self.store)
        if retention is None:
            # A hot-only delete would leave the archived messages behind: refuse, retryably.
            logger.error(f"Cold tier unavailable: conversation={conversation_id} is not deleted")
            raise ConversationDeleteUnavailable(
                "the conversation's cold tier is unavailable; nothing was deleted, try again later",
                code="conversation_delete_cold_unavailable",
            )
        # user_or_fp is the stable id used in RNs and storage folders; same logic as put_message/attachments
        try:
            who, user_or_fp = self.store._who_and_id(user_id, fingerprint)  # type: ignore[attr-defined]
        except Exception:
            # Fallback: use raw user_id
            user_or_fp = user_id
        deleted = await retention.delete_messages(
            actor=actor or user_id,
            user_id=user_id,
            conversation_id=conversation_id,
            bundle_id=bundle_id,
            bundle_ids=bundle_ids,
            reason=reason,
            lock_wait_s=lock_wait_s,
            storage_owner=user_or_fp,
        )
        deleted_rows = int(deleted.get("hot_rows") or 0) + int(deleted.get("cold_rows") or 0)

        # 2) Delete what is left of the whole conversation's storage, unless the scope is filtered
        storage_counts = {"messages": 0, "attachments": 0, "executions": 0}
        # Retention says whether the filter left anything of the conversation
        # (an app filter covering every app with messages there is the whole).
        filtered = bool(bundle_id) or bundle_ids is not None
        if deleted.get("whole_conversation", not filtered):
            try:
                storage_counts = await self.store.delete_conversation(
                    tenant=tenant,
                    project=project,
                    user_type=user_type,
                    user_or_fp=user_or_fp,
                    conversation_id=conversation_id,
                )
            except Exception as e:
                logger.error(
                    f"Failed to delete blobs for conversation={conversation_id}: {e}",
                    exc_info=True
                )

        return {
            "deletion_id": str(deleted.get("deletion_id") or ""),
            "deleted_messages": int(deleted_rows or 0),
            "deleted_storage_messages": int(storage_counts.get("messages", 0) or 0),
            "deleted_storage_attachments": int(storage_counts.get("attachments", 0) or 0),
            "deleted_storage_executions": int(storage_counts.get("executions", 0) or 0),
        }

    async def delete_turn(
            self,
            *,
            tenant: str,
            project: str,
            user_id: str,
            conversation_id: str,
            turn_id: str,
            user_type: str,
            bundle_id: Optional[str] = None,
            fingerprint: Optional[str] = None,
            where: str = "index_only",   # "index_only" | "full"
    ) -> Dict[str, int]:
        """
        Delete a single turn.

        where:
          - "index_only" (default): remove from ConvIndex only (conv_messages + edges),
            keep ConversationStore blobs.
          - "full": also delete blobs for this turn from ConversationStore.

        Returns:
          {
            "deleted_messages": <int>,              # index rows
            "deleted_storage_messages": <int>,      # store message blobs (if full)
            "deleted_storage_attachments": <int>,   # store attachments (if full)
            "deleted_storage_executions": <int>,    # store executions (if full)
          }
        """
        if not user_id or not conversation_id or not turn_id:
            logger.warning(
                "delete_turn called with missing identifiers: "
                "user_id=%r conversation_id=%r turn_id=%r bundle_id=%r",
                user_id, conversation_id, turn_id, bundle_id,
            )
            return {
                "deleted_messages": 0,
                "deleted_storage_messages": 0,
                "deleted_storage_attachments": 0,
                "deleted_storage_executions": 0,
            }

        # 1) Always delete from index (this is what you want for rollback)
        try:
            deleted_rows = await self.idx.delete_turn(
                user_id=user_id,
                conversation_id=conversation_id,
                turn_id=turn_id,
                bundle_id=bundle_id,
            )
        except Exception as e:
            logger.error(
                "ConvIndex.delete_turn failed for user=%s conv=%s turn=%s bundle=%s: %s",
                user_id, conversation_id, turn_id, bundle_id, e, exc_info=True
            )
            deleted_rows = 0

        storage_counts = {"messages": 0, "attachments": 0, "executions": 0}

        # 2) Optionally delete from storage as well
        if where == "full":
            try:
                # user_or_fp is the stable id used in RNs; same logic as put_message/attachments
                try:
                    who, user_or_fp = self.store._who_and_id(user_id, fingerprint)  # type: ignore[attr-defined]
                except Exception:
                    # Fallback: use raw user_id
                    user_or_fp = user_id

                storage_counts = await self.store.delete_turn(
                    tenant=tenant,
                    project=project,
                    user_type=user_type,
                    user_or_fp=user_or_fp,
                    conversation_id=conversation_id,
                    turn_id=turn_id,
                )
            except Exception as e:
                logger.error(
                    "ConversationStore.delete_turn failed for user=%s conv=%s turn=%s: %s",
                    user_id, conversation_id, turn_id, e, exc_info=True
                )

        logger.info(
            "delete_turn(where=%s) user=%s conv=%s turn=%s bundle=%s "
            "→ idx_rows=%d, store=%s",
            where, user_id, conversation_id, turn_id, bundle_id,
            deleted_rows, storage_counts,
        )

        return {
            "deleted_messages": int(deleted_rows or 0),
            "deleted_storage_messages": int(storage_counts.get("messages", 0) or 0),
            "deleted_storage_attachments": int(storage_counts.get("attachments", 0) or 0),
            "deleted_storage_executions": int(storage_counts.get("executions", 0) or 0),
        }

async def search_context(
        conv_idx,
        ctx_client,
        model_service,
        targets: list[dict],
        user: str,
        conv: str,
        *,
        scope: str = "conversation",
        top_k: int = 5,
        days: int = 365,
        half_life_days: float = 7.0,
        scoring_mode: str = "hybrid",
        sim_weight: float = 0.8,
        rec_weight: float = 0.2,
        custom_score_fn: Optional[Callable] = None,
        with_payload: bool = False,
        timestamp_filters: Optional[List[Dict[str, Any]]] = None,
        include_recovery_sessions: bool = False,
        agent_id: Optional[str] = None,
        bundle_id: Optional[str] = None,
        rank_weights: Optional[Dict[str, float]] = None,
        logger = None,
) -> tuple[str | None, list[dict]]:
    """
    Unified search across turn logs with flexible scoring.

    rank_weights (rrf_hybrid only): optional {semantic, lexical, recency} floats,
    clamped to [0, 2]. `semantic` scales the semantic arm's RRF contribution,
    `lexical` scales the lexical AND trigram arms, `recency` scales the recency
    lift. None (or all-1.0) reproduces the unweighted math exactly.

    Materialization strategy:
    - Collects all hits from all targets
    - Sorts by score
    - If with_payload=True, materializes only top_k results

    Returns:
        (best_turn_id, all_hits_sorted)
    """

    def _resolve_roles_and_tags(where: str):
        search_tags = None
        if where in ("summary", "working_summary", "working.summary"):
            # Working summaries are indexed as assistant-role rows tagged
            # kind:working.summary / chat:summary (see fetch_turn_catalog's ws
            # join). Scoping the arm to those tags makes a summary-targeted
            # search match summary content only, not every assistant row.
            where = "assistant"
            search_tags = ["kind:working.summary", "chat:summary"]
        elif where in ("notes", "react_note", "react.notes"):
            where = "artifact"
            search_tags = ["kind:react.note"]
        elif where in ("assistant_artifact", "artifact", "project_log"):
            where = "artifact"
            search_tags = ["artifact:react.log.presentation", "artifact:solver.failure"]
        if where == "user":
            search_roles = ("user", "artifact")
            search_tags = ["chat:user", "artifact:user.attachment"]
        else:
            search_roles = (where,)
        return where, search_roles, search_tags

    async def _search_one(where: str, query: str, embedding: List[float]|None = None) -> list[dict]:
        try:
            if embedding is not None:
                qvec = embedding
            elif model_service is not None:
                [qvec] = await model_service.embed_texts([query])
            else:
                return []
            where, search_roles, search_tags = _resolve_roles_and_tags(where)
            res = await conv_idx.search_turn_logs_via_content(
                user_id=user,
                conversation_id=conv,
                query_embedding=qvec,
                search_roles=search_roles,
                search_tags=search_tags,
                top_k=top_k,
                days=days,
                scope=scope,
                half_life_days=half_life_days,
                timestamp_filters=timestamp_filters,
                include_recovery_sessions=include_recovery_sessions,
                agent_id=agent_id,
                bundle_id=bundle_id,
            )
            return res or []
        except Exception as e:
            if logger:
                logger.log(f"Search failed for where={where}: {e}", "WARN")
            return []

    async def _search_one_lexical(where: str, query: str) -> list[dict]:
        try:
            where, search_roles, search_tags = _resolve_roles_and_tags(where)
            res = await conv_idx.search_turn_logs_via_content_lexical(
                user_id=user,
                conversation_id=conv,
                query_text=query,
                search_roles=search_roles,
                search_tags=search_tags,
                top_k=top_k,
                days=days,
                scope=scope,
                half_life_days=half_life_days,
                timestamp_filters=timestamp_filters,
                include_recovery_sessions=include_recovery_sessions,
                agent_id=agent_id,
                bundle_id=bundle_id,
            )
            return res or []
        except Exception as e:
            if logger:
                logger.log(f"Lexical search failed for where={where}: {e}", "WARN")
            return []

    async def _search_one_trigram(where: str, query: str) -> list[dict]:
        try:
            where, search_roles, search_tags = _resolve_roles_and_tags(where)
            res = await conv_idx.search_turn_logs_via_content_trigram(
                user_id=user,
                conversation_id=conv,
                query_text=query,
                search_roles=search_roles,
                search_tags=search_tags,
                top_k=top_k,
                days=days,
                scope=scope,
                half_life_days=half_life_days,
                timestamp_filters=timestamp_filters,
                include_recovery_sessions=include_recovery_sessions,
                agent_id=agent_id,
                bundle_id=bundle_id,
            )
            return res or []
        except Exception as e:
            if logger:
                logger.log(f"Trigram search failed for where={where}: {e}", "WARN")
            return []

    async def _search_one_cold(where: str, query: str) -> list[dict]:
        # Archived turns join the fusion only through a date filter; a
        # ConvIndex without the cold arm (or no retention) contributes none.
        search_cold = getattr(conv_idx, "search_cold_turns", None)
        if not callable(search_cold):
            return []
        try:
            where, search_roles, search_tags = _resolve_roles_and_tags(where)
            res = await search_cold(
                user_id=user,
                conversation_id=conv,
                query_text=query,
                search_roles=search_roles,
                search_tags=search_tags,
                top_k=top_k,
                scope=scope,
                half_life_days=half_life_days,
                timestamp_filters=timestamp_filters,
                include_recovery_sessions=include_recovery_sessions,
                agent_id=agent_id,
                bundle_id=bundle_id,
            )
            return res or []
        except Exception as e:
            if logger:
                logger.log(f"Cold search failed for where={where}: {e}", "WARN")
            return []

    # Collect all hits
    hits = []

    # RRF constants — k=60 is the de-facto literature default. _RECENCY_LIFT
    # is the max multiplicative boost a top-recency hit gets over an
    # arbitrarily-old hit with the same RRF rank: final_score = rrf * (1 + L*rec).
    # At L=1.0 a today-row is worth 2x a month-old row at the same RRF rank;
    # week-old still gets 1.5x; month-old gets ~1.05x. That's strong enough to
    # break ties decisively toward recent turns without crowding out older
    # high-quality matches. Tuneable from telemetry — earlier 0.25 was too
    # conservative; recency was barely discriminating.
    _RRF_K = 60
    _RECENCY_LIFT = 1.0

    # Optional per-arm weights for the rrf_hybrid fusion. Normalized/clamped
    # here so every caller gets the same semantics; missing keys stay 1.0 (the
    # unweighted math, byte-identical to passing no weights at all).
    _weights = normalize_rank_weights(rank_weights) or {}
    w_sem = _weights.get("semantic", 1.0)
    w_lex = _weights.get("lexical", 1.0)
    w_rec = _weights.get("recency", 1.0)

    # Tag-scoped virtual targets ride other index roles (summaries on assistant
    # rows, notes on artifact rows). A hit produced by such an arm is labeled
    # with the TARGET vocabulary so callers/UIs see what was actually matched,
    # not the storage role it happens to ride on.
    _VIRTUAL_TARGET_LABELS = {
        "summary": "summary",
        "working_summary": "summary",
        "working.summary": "summary",
        "notes": "notes",
        "react_note": "notes",
        "react.notes": "notes",
    }

    def _row_to_hit(r: dict, *, query: str, where: str, score_override: Optional[float] = None,
                     sim_override: Optional[float] = None, rec_override: Optional[float] = None,
                     extra: Optional[dict] = None) -> dict:
        sim = float(r.get("sim") or 0.0)
        rec = float(r.get("rec") or 0.0)
        score = float(r.get("score") or 0.0)
        if sim == 0.0 and "relevance_score" in r:
            sim = float(r.get("relevance_score") or 0.0)
            score = sim if score == 0.0 else score
        if sim_override is not None:
            sim = float(sim_override)
        if rec_override is not None:
            rec = float(rec_override)
        if score_override is not None:
            final_score = float(score_override)
        else:
            final_score = score
        tid = r.get("turn_id") or _turn_id_from_tags_safe(r.get("tags") or [])
        hit = {
            "turn_id": tid,
            "conversation_id": r.get("conversation_id") or conv,
            "bundle_id": r.get("bundle_id"),
            "role": r.get("role", "artifact"),
            "ts": r.get("ts"),
            "sim": sim,
            "rec": rec,
            "score": final_score,
            "original_score": score,
            "matched_via_role": _VIRTUAL_TARGET_LABELS.get(where) or r.get("matched_role"),
            "source_query": query,
            "source_where": where,
            "text": r.get("text", ""),
            "matched_text": r.get("matched_text", ""),
            "hosted_uri": r.get("hosted_uri"),
            # Where the matched row was read from. Only the cold arm
            # sets it; every index row is hot.
            "storage": r.get("storage") or "hot",
        }
        if extra:
            hit.update(extra)
        if "deps" in r:
            hit["deps"] = r["deps"]
        return hit

    for t in targets:
        if not isinstance(t, dict):
            if logger:
                logger.log(f"search_context: skipping non-dict target {t!r}", "WARN")
            continue
        where = t.get("where", "assistant")
        query = (t.get("query") or "")[:256]
        if not query:
            continue

        if scoring_mode == "rrf_hybrid":
            # Three parallel retrievers: semantic (cosine on embedding),
            # lexical (BM25F via ts_rank_cd on search_tsv, simple+english union),
            # trigram (word_similarity on anchors and body — catches spelling
            # variants like Vinnitsa/Vinnytsia that token-equality misses).
            # A fourth arm reads archived (cold) turns, only when the search
            # has a date filter that reaches past the archive watermark.
            sem_rows, lex_rows, trgm_rows, cold_rows = await asyncio.gather(
                _search_one(where, query, embedding=t.get("embedding")),
                _search_one_lexical(where, query),
                _search_one_trigram(where, query),
                _search_one_cold(where, query),
            )

            def _rank_map(rows: list[dict]) -> dict:
                # ConvIndex returns rows already ordered by their respective relevance.
                ranks: dict = {}
                for idx, r in enumerate(rows):
                    tid = r.get("turn_id") or _turn_id_from_tags_safe(r.get("tags") or [])
                    if tid and tid not in ranks:
                        ranks[tid] = idx + 1
                return ranks

            sem_rank = _rank_map(sem_rows)
            lex_rank = _rank_map(lex_rows)
            trgm_rank = _rank_map(trgm_rows)
            cold_rank = _rank_map(cold_rows)

            # Prefer the semantic row's payload (text/hosted_uri/log artifact);
            # fall back to lexical, then trigram, when only those produced the turn.
            by_tid: dict = {}
            for r in sem_rows:
                tid = r.get("turn_id") or _turn_id_from_tags_safe(r.get("tags") or [])
                if tid and tid not in by_tid:
                    by_tid[tid] = ("sem", r)
            for r in lex_rows:
                tid = r.get("turn_id") or _turn_id_from_tags_safe(r.get("tags") or [])
                if tid and tid not in by_tid:
                    by_tid[tid] = ("lex", r)
            for r in trgm_rows:
                tid = r.get("turn_id") or _turn_id_from_tags_safe(r.get("tags") or [])
                if tid and tid not in by_tid:
                    by_tid[tid] = ("trgm", r)
            for r in cold_rows:
                tid = r.get("turn_id") or _turn_id_from_tags_safe(r.get("tags") or [])
                if tid and tid not in by_tid:
                    by_tid[tid] = ("cold", r)

            for tid, (origin, row) in by_tid.items():
                # Weighted RRF: semantic weight scales the semantic arm;
                # lexical weight scales BOTH lexical and trigram arms (they are
                # two faces of the same text-match signal); recency weight
                # scales the recency lift. All 1.0 -> exactly the classic sum.
                rrf_score = 0.0
                if tid in sem_rank:
                    rrf_score += w_sem * (1.0 / (_RRF_K + sem_rank[tid]))
                if tid in lex_rank:
                    rrf_score += w_lex * (1.0 / (_RRF_K + lex_rank[tid]))
                if tid in trgm_rank:
                    rrf_score += w_lex * (1.0 / (_RRF_K + trgm_rank[tid]))
                # The cold arm is a text match over archived turns: it carries
                # the lexical weight, and an archived turn has no hot arm.
                if tid in cold_rank:
                    rrf_score += w_lex * (1.0 / (_RRF_K + cold_rank[tid]))
                rec = float(row.get("rec") or 0.0)
                final_score = rrf_score * (1.0 + w_rec * _RECENCY_LIFT * rec)
                extra = {
                    "rrf_score": rrf_score,
                    "sem_rank": sem_rank.get(tid),
                    "lex_rank": lex_rank.get(tid),
                    "trgm_rank": trgm_rank.get(tid),
                    "cold_rank": cold_rank.get(tid),
                    "primary_source": origin,
                }
                hits.append(_row_to_hit(
                    row, query=query, where=where,
                    score_override=final_score, rec_override=rec, extra=extra,
                ))
            continue

        rows = await _search_one(where, query, embedding=t.get("embedding"))
        for r in rows:
            sim = float(r.get("sim") or 0.0)
            rec = float(r.get("rec") or 0.0)
            score = float(r.get("score") or 0.0)
            if sim == 0.0 and "relevance_score" in r:
                sim = float(r.get("relevance_score") or 0.0)
                score = sim if score == 0.0 else score

            if scoring_mode == "hybrid":
                final_score = score
            elif scoring_mode == "sim_only":
                final_score = sim
            elif scoring_mode == "custom" and custom_score_fn:
                final_score = custom_score_fn(sim, rec, r.get("ts"))
            else:
                final_score = sim_weight * sim + rec_weight * rec

            hits.append(_row_to_hit(
                r, query=query, where=where,
                score_override=final_score, sim_override=sim, rec_override=rec,
            ))

    # Dedupe hits by (conversation_id, turn_id). A turn that matched multiple
    # targets ("user" + "assistant" + ...) produces one entry per matching
    # target today; that means the same turn appears in `hits` N times with
    # identical snippet sets downstream. Collapse them: keep the best-scored
    # entry's scoring fields, aggregate matched_via_role / source_query /
    # source_where into lists so the caller can see which targets matched.
    deduped: Dict[tuple, dict] = {}
    for h in hits:
        key = (h.get("conversation_id") or "", h.get("turn_id") or "")
        if not key[1]:
            continue
        prev = deduped.get(key)
        if prev is None:
            mvr = h.get("matched_via_role")
            sq = h.get("source_query")
            sw = h.get("source_where")
            h["matched_via_roles"] = [mvr] if mvr else []
            h["source_queries"] = [sq] if sq else []
            h["source_wheres"] = [sw] if sw else []
            deduped[key] = h
            continue
        for field, val in (
            ("matched_via_roles", h.get("matched_via_role")),
            ("source_queries", h.get("source_query")),
            ("source_wheres", h.get("source_where")),
        ):
            if val and val not in prev[field]:
                prev[field].append(val)
        if (h.get("score") or 0.0) > (prev.get("score") or 0.0):
            # Newer entry is the higher-scoring target — adopt its scoring
            # fields and the payload it points at (so downstream materialization
            # uses the best row).
            for k in ("score", "sim", "rec", "original_score", "rrf_score",
                      "sem_rank", "lex_rank", "primary_source",
                      "matched_via_role", "source_query", "source_where",
                      "text", "matched_text", "hosted_uri", "role", "ts", "storage"):
                if k in h:
                    prev[k] = h[k]
    hits = list(deduped.values())

    # Sort all hits by score (descending)
    hits.sort(key=lambda h: h["score"], reverse=True)

    # Best turn is the highest scoring one
    best_tid = hits[0]["turn_id"] if hits else None

    # Materialize payloads for top_k results only
    if with_payload and hits:
        top_hits = hits[:top_k]
        try:
            await ctx_client._materialize_payloads_for_items(
                top_hits,
                s3_field="hosted_uri",
                out_field="payload",
                max_concurrent=MAX_CONCURRENT_ARTIFACT_FETCHES,
            )
        except Exception as e:
            if logger:
                logger.log(f"Failed to materialize payloads for search_context: {e}", "WARN")
        final_hits = top_hits
    else:
        final_hits = hits[:top_k] if top_k else hits

    return best_tid, final_hits
