# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Elena Viter

# chat/emitters.py
from __future__ import annotations

import asyncio
from datetime import datetime

from dataclasses import dataclass, field
from typing import Any, Optional, Callable, Awaitable, Dict, List, Tuple, Set, Iterable, Mapping
import os, logging, time, inspect

from kdcube_ai_app.apps.chat.sdk.comm.event_filter import IEventFilter, EventFilterInput
from kdcube_ai_app.apps.chat.sdk.comm.recording import (
    DEFAULT_MAX_RECORDED_EVENTS,
    filter_recorded_items,
    make_recorded_item,
    portable_filter,
    selector_allows,
    selector_privacy,
)
from kdcube_ai_app.apps.chat.sdk.config import get_settings
from kdcube_ai_app.apps.chat.sdk.event_identity import DEFAULT_REACT_AGENT_ID, normalize_agent_id
from kdcube_ai_app.apps.chat.sdk.protocol import (
    ChatEnvelope, ServiceCtx, ConversationCtx, ExternalEventRouting, _iso_now, ExternalEventPayload
)
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.publisher import DataBusPublisher
from kdcube_ai_app.apps.chat.sdk.util import ensure_event_markdown
from kdcube_ai_app.infra.orchestration.app.communicator import ServiceCommunicator

logger = logging.getLogger(__name__)

PROJECT_BROADCAST_ROOM = "__project__"
_MISSING = object()
SessionChannelKey = Tuple[str, str, str]

# map protocol type → client socket event
_EVENT_MAP = {
    "chat.start": "chat_start",
    "chat.step": "chat_step",
    "chat.delta": "chat_delta",
    "chat.complete": "chat_complete",
    "chat.error": "chat_error",
    "chat.service": "chat_service",
    "chat.compaction": "chat_compaction",
}

# inside chat/emitters.py (anywhere above ChatCommunicator)
def _now_ms() -> int:
    return int(time.time() * 1000)


def _touch_current_task_activity(kind: str) -> None:
    try:
        from kdcube_ai_app.apps.chat.sdk.runtime.comm_ctx import touch_current_task_activity
        touch_current_task_activity(kind)
    except Exception:
        logger.debug("Failed to touch current task activity kind=%s", kind, exc_info=True)

@dataclass
class _DeltaChunk:
    ts: int
    idx: int
    text: str

@dataclass
class _DeltaAggregate:
    conversation_id: str
    turn_id: str
    agent: str
    marker: str
    ts_first: int = 0
    ts_last: int = 0
    format: Optional[str] = None
    artifact_name: Optional[str] = None
    title: Optional[str] = None
    extra: Dict[str, Any] = field(default_factory=dict)

    chunks: List[_DeltaChunk] = field(default_factory=list)

    def append(self, *, ts: int, idx: int, text: str):
        if idx == 0 and self.chunks:
            self.chunks = []
            self.ts_first = 0
        if not self.ts_first:
            self.ts_first = ts
        self.ts_last = ts
        self.chunks.append(_DeltaChunk(ts=ts, idx=idx, text=text))

    def merged_text(self) -> str:
        # preserve original order by idx, then ts
        return "".join([c.text for c in sorted(self.chunks, key=lambda c: (c.idx, c.ts))])


class _RecordingScope:
    def __init__(
            self,
            comm: "ChatCommunicator",
            filter: Any = None,
            *,
            scope: Any = None,
            mode: str = "append",
            max_events: Optional[int] = None,
            sink: Optional[Callable[..., Any]] = None,
            send_on_exit: bool = False,
            send_filter: Any = _MISSING,
            clear_on_success: bool = True,
    ):
        self.comm = comm
        self.filter = filter
        self.scope = scope
        self.mode = mode
        self.max_events = max_events
        self.sink = sink
        self.send_on_exit = bool(send_on_exit)
        self.send_filter = send_filter
        self.clear_on_success = bool(clear_on_success)
        self.result: Optional[dict[str, Any]] = None
        self._prev_enabled: Optional[bool] = None
        self._prev_filter: Any = None
        self._prev_rules: Optional[list[dict[str, Any]]] = None
        self._prev_max_events: Optional[int] = None
        self._prev_sink: Any = _MISSING

    def __enter__(self) -> "_RecordingScope":
        self._prev_enabled = bool(getattr(self.comm, "_recording_enabled", False))
        self._prev_filter = getattr(self.comm, "_recording_filter", None)
        self._prev_rules = [dict(rule) for rule in getattr(self.comm, "_recording_rules", [])]
        self._prev_max_events = int(getattr(self.comm, "_recording_max_events", DEFAULT_MAX_RECORDED_EVENTS))
        if self.sink is not None:
            self._prev_sink = getattr(self.comm, "event_sink", None)

        self.comm.record(
            self.filter,
            scope=self.scope,
            mode=self.mode,
            max_events=self.max_events,
        )
        if self.sink is not None:
            self.comm.set_event_sink(self.sink)
        return self

    def _restore(self) -> None:
        if self._prev_enabled is not None:
            self.comm._recording_enabled = self._prev_enabled
        if self._prev_rules is not None:
            self.comm._recording_rules = [dict(rule) for rule in self._prev_rules]
        self.comm._recording_filter = self._prev_filter
        if self._prev_max_events is not None:
            self.comm._recording_max_events = self._prev_max_events
        if self._prev_sink is not _MISSING:
            self.comm.set_event_sink(self._prev_sink)

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self._restore()

    async def __aenter__(self) -> "_RecordingScope":
        return self.__enter__()

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        try:
            if self.send_on_exit:
                filter_arg = self.filter if self.send_filter is _MISSING else self.send_filter
                self.result = await self.comm.send_recorded_events(
                    filter_arg,
                    clear_on_success=self.clear_on_success,
                )
        finally:
            self._restore()


def exact_live_delivery_listener(callback):
    """Opt in a trusted Socket.IO guard; ordinary transports never see its envelopes."""
    callback._kdcube_exact_live_delivery = True
    return callback


class ChatRelayCommunicator:
    """
    Single interface for publishing and subscribing chat events (via Redis).
    The web Socket.IO relay subscribes and forwards to browser clients.
    """

    def __init__(
            self,
            *,
            redis_url: Optional[str] = None,
            channel: str = "chat.events",
            orchestrator_identity: Optional[str] = None,
            comm: Optional[ServiceCommunicator] = None,
    ):
        redis_url = redis_url or get_settings().REDIS_URL
        self._comm = comm or ServiceCommunicator(
            redis_url=redis_url,
            orchestrator_identity=orchestrator_identity
                                  or get_settings().PLATFORM.SERVICE.CB_RELAY_IDENTITY
                                  or "kdcube.relay.chatbot",
        )
        self._channel = channel

        self._callbacks: Set[Callable[[dict], Awaitable[None]]] = set()
        self._session_refcounts: Dict[SessionChannelKey, int] = {}
        self._project_refcounts: Dict[Tuple[str, str], int] = {}
        self._listener_started = False
        self._sub_lock = asyncio.Lock()

    def _session_key(self, session_id: str, tenant: str | None, project: str | None) -> SessionChannelKey:
        return tenant or "-", project or "-", session_id

    def session_refcounts_debug(self) -> Dict[str, int]:
        return {
            f"{tenant}:{project}:{session_id}": count
            for (tenant, project, session_id), count in self._session_refcounts.items()
        }

    def _base_channel(self, tenant: str | None = None, project: str | None = None) -> str:
        # keep old behavior if tenant/project not provided
        if tenant or project:
            t = tenant or "-"
            p = project or "-"
            return f"{t}:{p}:{self._channel}"
        return self._channel

    # ---------- publish ----------
    async def publish_guarded(self, *, session_id: str, tenant: str, project: str, message: dict) -> int:
        """A guarded envelope (``delivery_binding``, ``room_binding`` or ``link_binding``) on one session's channel.

        Only listeners marked ``exact_live_delivery_listener`` receive it; returns the receiver count.
        """
        return await self._comm.publish_guarded(self._session_channel(session_id, tenant, project), message)

    def _session_channel(self, session_id: str, tenant: str | None = None, project: str | None = None) -> str:
        base = self._base_channel(tenant, project)
        return f"{base}.{session_id}"

    def _project_channel(self, tenant: str | None = None, project: str | None = None) -> str:
        return f"{self._base_channel(tenant, project)}.{PROJECT_BROADCAST_ROOM}"

    def _derive_session_id(self, env: ChatEnvelope, explicit: str | None) -> str | None:
        if explicit:
            return explicit

        # Try to read from the envelope's conversation
        try:
            conv = getattr(env, "conversation", None)
            if isinstance(conv, dict):
                return conv.get("session_id")
            return getattr(conv, "session_id", None)
        except Exception:
            return None

    async def _pub(self, env: ChatEnvelope, *, target_sid: Optional[str], session_id: Optional[str]):
        # Always publish TYPE-MAPPED event so the relay only emits
        event = _EVENT_MAP[env.type]
        sid = self._derive_session_id(env, session_id)
        return await self._comm.pub(
            event=event,
            data=env.dump_model(),
            target_sid=target_sid,
            session_id=sid,
            # channel=self._channel,
            channel=self._session_channel(sid,
                                          tenant=env.service.tenant,
                                          project=env.service.project),
        )
    async def emit_envelope(self, env: ChatEnvelope, *, target_sid: Optional[str] = None, session_id: Optional[str] = None):
        """Low-level: publish a prebuilt envelope."""
        return await self._pub(env, target_sid=target_sid, session_id=session_id)

    async def emit_project(
            self,
            *,
            event: str,
            data: dict,
            tenant: str,
            project: str,
    ) -> int:
        channel = self._project_channel(tenant=tenant, project=project)
        # Publish trace pairs with the SSEHub project-event delivery log: the
        # two lines together show a broadcast's channel on both sides of the
        # relay. Project events are low-volume, so INFO is affordable.
        logger.info(
            "[ChatRelayCommunicator] emit_project event=%s type=%s channel=%s",
            event,
            (data or {}).get("type"),
            channel,
        )
        return await self._comm.pub(
            event=event,
            data=data,
            target_sid=None,
            session_id=PROJECT_BROADCAST_ROOM,
            channel=channel,
        )

    async def emit_start(self, service: ServiceCtx, conv: ConversationCtx, *, message: str, queue_stats: Dict[str, Any] | None = None, target_sid: Optional[str] = None, session_id: Optional[str] = None):
        return await self._pub(ChatEnvelope.start(service, conv, message=message, queue_stats=queue_stats), target_sid=target_sid, session_id=session_id)

    async def emit_step(self, service: ServiceCtx, conv: ConversationCtx, *, step: str, status: str, title: Optional[str] = None, data: Any = None, agent: Optional[str] = None, target_sid: Optional[str] = None, session_id: Optional[str] = None):
        return await self._pub(ChatEnvelope.step(service, conv, step=step, status=status, title=title, data=data, agent=agent), target_sid=target_sid, session_id=session_id)

    async def emit_delta(self, service: ServiceCtx, conv: ConversationCtx, *, text: str, index: int, marker: str = "answer", target_sid: Optional[str] = None, session_id: Optional[str] = None):
        return await self._pub(ChatEnvelope.delta(service, conv, text=text, index=index, marker=marker), target_sid=target_sid, session_id=session_id)

    async def emit_complete(self, service: ServiceCtx, conv: ConversationCtx, *, data: Any = None, target_sid: Optional[str] = None, session_id: Optional[str] = None):
        return await self._pub(ChatEnvelope.complete(service, conv, data=data), target_sid=target_sid, session_id=session_id)

    async def emit_error(self, service: ServiceCtx, conv: ConversationCtx, *, error: str, title: Optional[str] = "Workflow Error", step: str = "workflow", target_sid: Optional[str] = None, session_id: Optional[str] = None):
        return await self._pub(ChatEnvelope.error(service, conv, error=error, title=title, step=step), target_sid=target_sid, session_id=session_id)

    async def emit_conv_status(
            self,
            svc: ServiceCtx,
            conv: ConversationCtx,
            routing: ExternalEventRouting,
            *,
            state: str,
            updated_at: str,
            completion: str | None = None,
            current_turn_id: str | None = None,
            target_sid: str | None = None,
    ):
        payload = {
            "type": "conv.status",
            "timestamp": datetime.utcnow().isoformat() + "Z",
            "service": {
                "request_id": svc.request_id,
                "tenant": svc.tenant,
                "project": svc.project,
                "user": svc.user,
                "bundle_id": routing.bundle_id
            },
            "conversation": {
                "session_id": conv.session_id,
                "conversation_id": conv.conversation_id,
                "turn_id": conv.turn_id,
            },
            "event": {"step": "conv.state", "status": state},
            "data": {
                "state": state,
                "updated_at": updated_at,
                **({"current_turn_id": current_turn_id} if current_turn_id else {}),
                **({"completion": completion} if completion else {}),
                "origin_stream_id": routing.socket_id
            },
        }
        session_id = routing.session_id

        return await self._comm.pub(
            event="conv_status",
            data=payload,
            target_sid=target_sid,
            session_id=session_id,
            channel=self._session_channel(session_id,
                                          tenant=svc.tenant,
                                          project=svc.project),

        )

    def add_listener(self, cb: Callable[[dict], Awaitable[None]]):
        if cb:
            self._callbacks.add(cb)

    # optional, if you want symmetry
    def remove_listener(self, cb: Callable[[dict], Awaitable[None]]):
        try:
            self._callbacks.discard(cb)
        except Exception:
            pass

    async def _ensure_listener(self):
        alive_fn = getattr(self._comm, "listener_alive", None)

        if self._listener_started and alive_fn and not alive_fn():
            logger.warning(
                "[ChatRelayCommunicator] listener flag TRUE but task DEAD; resetting. "
                "relay_id=%s comm_id=%s",
                id(self), id(self._comm)
            )
            self._listener_started = False

        if self._listener_started:
            return

        await self._comm.start_listener(self._dispatch)
        self._listener_started = True

    async def _dispatch(self, message: dict):
        guarded = any(name in message for name in ("delivery_binding", "room_binding", "link_binding"))
        for cb in list(self._callbacks):
            if guarded and getattr(getattr(cb, "__func__", cb), "_kdcube_exact_live_delivery", False) is not True:
                continue
            try:
                await cb(message)
            except Exception:
                if guarded:
                    logger.warning("Exact relay callback failed reason=exact_delivery_listener_unavailable")
                else:
                    logger.exception("Relay callback failed")

    async def _release_transport_if_idle(self) -> None:
        """Return the pubsub's pooled Redis connection once nothing is subscribed.

        A redis-py PubSub checks a DEDICATED connection out of the shared pool and
        holds it until it is explicitly closed. Unsubscribing every channel does
        not return it -- only stop_listener() closes it, and nothing on the
        session-release path called that. So every finished turn leaked exactly one
        pooled connection, permanently, until the pool was exhausted and every
        Redis call in the process began failing with "Too many connections" --
        including the stale-turn takeover meant to recover from it. See issue #245.

        The listener must be STOPPED, not worked around: closing the pubsub while
        the listener task is iterating listen() makes that iteration raise, and the
        listener's own error handler calls _reconnect_pubsub(), which immediately
        checks out a REPLACEMENT connection. Releasing "only when no listener is
        running" is therefore not a safe subset of this fix -- it is a no-op, because
        on this path a listener is always running.

        This lives at the refcount owner rather than inside
        ServiceCommunicator.unsubscribe_some() because only this object knows that
        no further channel is expected. unsubscribe_some() is a channel-level
        operation and has non-relay callers that manage their listener explicitly.

        Re-subscribing after teardown is safe: acquire_*/reconcile_* call
        subscribe_add() -- which recreates the pubsub when it is None -- before
        _ensure_listener(), which restarts the listener task when it is not alive.
        """
        if self._session_refcounts or self._project_refcounts:
            return
        has_subs = getattr(self._comm, "_has_active_subscriptions", None)
        stop = getattr(self._comm, "stop_listener", None)
        if not callable(has_subs) or not callable(stop):
            # Duck-typed/stub communicator (tests, alternate transports): it does
            # not own a pooled pubsub connection, so there is nothing to release.
            return
        if has_subs():
            return
        await stop()
        self._listener_started = False
        logger.info(
            "[ChatRelayCommunicator] relay transport idle; released pubsub "
            "relay_id=%s comm_id=%s",
            id(self), id(self._comm),
        )

    async def acquire_session_channel(self, session_id: str, tenant: str, project: str, *, callback=None):
        if not session_id:
            return
        async with self._sub_lock:
            if callback:
                self.add_listener(callback)
            ch = self._session_channel(session_id, tenant=tenant, project=project)
            key = self._session_key(session_id, tenant, project)
            logger.info(
                "[ChatRelayCommunicator] acquire session=%s count_before=%s channel=%s "
                "tenant=%s project=%s relay_id=%s comm_id=%s listener_started=%s",
                session_id, self._session_refcounts.get(key, 0), ch,
                tenant, project, id(self), id(self._comm), self._listener_started
            )
            count = self._session_refcounts.get(key, 0)
            if count == 0:
                await self._comm.subscribe_add(ch)

            self._session_refcounts[key] = count + 1
            await self._ensure_listener()

    async def release_session_channel(self, session_id: str, tenant: str, project: str):
        if not session_id:
            return
        async with self._sub_lock:
            key = self._session_key(session_id, tenant, project)
            count = self._session_refcounts.get(key, 0)
            ch = self._session_channel(session_id, tenant=tenant, project=project)
            logger.info(
                "[ChatRelayCommunicator] release session=%s count_before=%s channel=%s "
                "tenant=%s project=%s relay_id=%s comm_id=%s",
                session_id, self._session_refcounts.get(key, 0), ch,
                tenant, project, id(self), id(self._comm)
            )
            if count <= 1:
                self._session_refcounts.pop(key, None)
                await self._comm.unsubscribe_some(self._session_channel(session_id, tenant=tenant, project=project))
                await self._release_transport_if_idle()
            else:
                self._session_refcounts[key] = count - 1

    async def acquire_project_channel(self, tenant: str, project: str, *, callback=None):
        key = (tenant or "-", project or "-")
        async with self._sub_lock:
            if callback:
                self.add_listener(callback)
            count = self._project_refcounts.get(key, 0)
            if count == 0:
                await self._comm.subscribe_add(self._project_channel(tenant=tenant, project=project))
            self._project_refcounts[key] = count + 1
            await self._ensure_listener()

    async def release_project_channel(self, tenant: str, project: str):
        key = (tenant or "-", project or "-")
        async with self._sub_lock:
            count = self._project_refcounts.get(key, 0)
            if count <= 1:
                self._project_refcounts.pop(key, None)
                await self._comm.unsubscribe_some(self._project_channel(tenant=tenant, project=project))
                await self._release_transport_if_idle()
            else:
                self._project_refcounts[key] = count - 1

    async def reconcile_sessions(
            self,
            session_counts: Dict[Any, Tuple[str, str, int]],
            *,
            reason: str = "manual",
    ):
        """
        Rebuild relay subscriptions and refcounts from the authoritative SSE hub state.
        session_counts: {(tenant, project, session_id): (tenant, project, count)}
        The old {session_id: (tenant, project, count)} shape is still accepted.
        """
        async with self._sub_lock:
            desired: Set[SessionChannelKey] = set()

            # Ensure all desired sessions are subscribed and refcounted
            for raw_key, (tenant, project, count) in session_counts.items():
                if isinstance(raw_key, tuple) and len(raw_key) == 3:
                    key = self._session_key(str(raw_key[2]), str(raw_key[0]), str(raw_key[1]))
                    session_id = str(raw_key[2])
                else:
                    session_id = str(raw_key)
                    key = self._session_key(session_id, tenant, project)
                desired.add(key)
                self._session_refcounts[key] = max(int(count), 1)
                await self._comm.subscribe_add(self._session_channel(session_id, tenant=tenant, project=project))

            # Unsubscribe stale sessions
            stale = [key for key in list(self._session_refcounts.keys()) if key not in desired]
            for tenant, project, session_id in stale:
                await self._comm.unsubscribe_some(self._session_channel(session_id, tenant=tenant, project=project))
                self._session_refcounts.pop((tenant, project, session_id), None)
            if stale:
                await self._release_transport_if_idle()

        if session_counts:
            await self._ensure_listener()
        logger.info(
            "[ChatRelayCommunicator] reconciled sessions reason=%s desired=%s current=%s",
            reason, len(session_counts), len(self._session_refcounts),
        )

    async def reconcile_project_channels(
            self,
            project_counts: Dict[Tuple[str, str], int],
            *,
            reason: str = "manual",
    ):
        """
        Rebuild project relay subscriptions/refcounts from SSE hub state.
        project_counts: {(tenant, project): count}
        """
        async with self._sub_lock:
            desired = set(project_counts.keys())
            for (tenant, project), count in project_counts.items():
                key = (tenant or "-", project or "-")
                self._project_refcounts[key] = max(int(count), 1)
                await self._comm.subscribe_add(self._project_channel(tenant=tenant, project=project))

            stale = [key for key in list(self._project_refcounts.keys()) if key not in desired]
            for tenant, project in stale:
                await self._comm.unsubscribe_some(self._project_channel(tenant=tenant, project=project))
                self._project_refcounts.pop((tenant, project), None)
            if stale:
                await self._release_transport_if_idle()

        if project_counts:
            await self._ensure_listener()
        logger.info(
            "[ChatRelayCommunicator] reconciled project channels reason=%s desired=%s current=%s",
            reason, len(project_counts), len(self._project_refcounts),
        )

    async def subscribe(self, callback):
        """
        Legacy: global subscribe.
        """
        self.add_listener(callback)
        await self._comm.subscribe(self._channel)
        await self._ensure_listener()

    async def unsubscribe(self):
        await self._comm.stop_listener()
        self._listener_started = False
        self._callbacks.clear()

    async def emit_conversation_status(
            self,
            request_id: str,
            tenant: str,
            project: str,
            bundle_id: str,
            user_id: str,
            session_id: str,
            conversation_id: str,
            state: str,
            updated_at: str | None = None,
            turn_id: str | None = None,
            target_sid: str | None = None,
    ):
        if not updated_at:
            updated_at = datetime.utcnow().isoformat() + "Z"
        payload = {
            "type": "conv.status",
            "timestamp": updated_at,
            "service": {
                "request_id":request_id,
                "tenant": tenant,
                "project": project,
                "user": user_id,
                "bundle_id": bundle_id
            },
            "conversation": {
                "session_id": session_id,
                "conversation_id": conversation_id,
                "turn_id": turn_id,
            },
            "event": {"step": "conv.state", "status": state},
            "data": {
                "state": state,
                "updated_at": updated_at,
                **({"current_turn_id": turn_id} if turn_id else {}),
            },
        }
        session_id = session_id

        return await self._comm.pub(
            event="conv_status",
            data=payload,
            target_sid=target_sid,
            session_id=session_id,
            channel=self._channel,
        )
    # ---------- binding helpers (nice for processors) ----------

    class _Bound:
        def __init__(self, parent: "ChatRelayCommunicator", service: ServiceCtx, conv: ConversationCtx, *, target_sid: Optional[str], session_id: Optional[str]):
            self._p = parent
            self._svc = service
            self._conv = conv
            self._sid = target_sid
            self._room = session_id

        @property
        def service(self) -> ServiceCtx:
            return self._svc

        @property
        def conversation(self) -> ConversationCtx:
            return self._conv

        @property
        def target_sid(self) -> Optional[str]:
            return self._sid

        @property
        def session_id(self) -> Optional[str]:
            return self._room

        async def emit_start(self, message: str, queue_stats: Dict[str, Any] | None = None): return await self._p.emit_start(self._svc, self._conv, message=message, queue_stats=queue_stats, target_sid=self._sid, session_id=self._room)
        async def emit_step(self, step: str, status: str, *, title: Optional[str] = None, data: Any = None, agent: Optional[str] = None): return await self._p.emit_step(self._svc, self._conv, step=step, status=status, title=title, data=data, agent=agent, target_sid=self._sid, session_id=self._room)
        async def emit_delta(self, text: str, index: int, *, marker: str = "answer"): return await self._p.emit_delta(self._svc, self._conv, text=text, index=index, marker=marker, target_sid=self._sid, session_id=self._room)
        async def emit_complete(self, data: Any | None = None): return await self._p.emit_complete(self._svc, self._conv, data=data or {}, target_sid=self._sid, session_id=self._room)
        async def emit_error(self, error: str, *, title: Optional[str] = "Workflow Error", step: str = "workflow"): return await self._p.emit_error(self._svc, self._conv, error=error, title=title, step=step, target_sid=self._sid, session_id=self._room)

    def bind(self, *, service: ServiceCtx, conversation: ConversationCtx, target_sid: Optional[str] = None, session_id: Optional[str] = None) -> "_Bound":
        return ChatRelayCommunicator._Bound(self, service, conversation, target_sid=target_sid, session_id=session_id)

    async def emit(
            self,
            *,
            event: str,
            data: dict,
            tenant: str,
            project: str,
            room: Optional[str] = None,
            target_sid: Optional[str] = None,
            session_id: Optional[str] = None,
            delivery_binding: Optional[dict] = None,
    ) -> int:
        """Publish to the session's channel; return how many ingress replicas received it (0: none)."""
        sid = session_id or room
        if not sid:
            # best-effort fallback; your system seems to expect session sharding
            try:
                sid = ((data or {}).get("conversation") or {}).get("session_id")
            except Exception:
                sid = None

        return await self._comm.pub(
            event=event,
            data=data,
            target_sid=target_sid,
            session_id=sid,
            channel=self._session_channel(sid, tenant=tenant, project=project),
            **({"delivery_binding": delivery_binding} if delivery_binding is not None else {}),
        )


@dataclass
class ChatCommunicator:
    """
    Unified chat communicator that:
      - knows your service & conversation context
      - builds standard envelopes
      - publishes via a transport emitter (relay/socket/etc)
    """
    emitter: ChatRelayCommunicator
    tenant: str
    project: str
    user_id: str
    user_type: str
    service: Dict[str, Any]                  # {request_id, tenant, project, user}
    conversation: Dict[str, Any]             # {session_id, conversation_id, turn_id, socket_id?}
    room: Optional[str] = None               # default fan-out room (session_id)
    target_sid: Optional[str] = None         # optional exact socket target
    delivery_binding: Optional[dict] = None # server-derived exact registration proof
    event_filter: Optional[IEventFilter] = None
    event_sink: Optional[Callable[..., Any]] = None
    activity_listeners: Set[Callable[[dict], Awaitable[None]]] = field(default_factory=set, init=False, repr=False)
    data_bus: DataBusPublisher = field(default=None, init=False, repr=False)

    def __post_init__(self):
        # default room = session_id
        self.room = self.room or self.conversation.get("session_id")
        self.target_sid = self.target_sid or self.conversation.get("socket_id")
        redis_url = None
        try:
            relay_comm = getattr(getattr(self, "emitter", None), "_comm", None)
            redis_url = getattr(relay_comm, "redis_url", None)
        except Exception:
            redis_url = None
        self.data_bus = DataBusPublisher(
            redis_url=redis_url,
            tenant=self.tenant,
            project=self.project,
            actor_provider=self._data_bus_actor,
            reply_provider=self._data_bus_reply,
        )
        self._delta_cache: dict[Tuple[str, str, str, str, str, str, str], _DeltaAggregate] = {}
        self._recording_enabled: bool = False
        self._recording_filter: Any = None
        self._recording_rules: list[dict[str, Any]] = []
        self._recording_max_events: int = DEFAULT_MAX_RECORDED_EVENTS
        self._recorded_events: list[dict[str, Any]] = []
        self._recorded_event_ids: set[str] = set()
        self._recording_dropped: int = 0
        # self.event_filter: IEventFilter = self.event_filter or DefaultEventFilter()

    def _data_bus_actor(self) -> dict[str, Any]:
        actor: dict[str, Any] = {
            "user_id": self.user_id,
            "user_type": self.user_type,
            "session_id": self.conversation.get("session_id") if isinstance(self.conversation, Mapping) else None,
        }
        try:
            service = dict(self.service or {})
        except Exception:
            service = {}
        user_obj = service.get("user_obj")
        if isinstance(user_obj, Mapping):
            for key in (
                "username",
                "email",
                "fingerprint",
                "roles",
                "permissions",
                "identity_authority",
                "timezone",
                "utc_offset_min",
            ):
                if user_obj.get(key) not in (None, "", [], {}):
                    actor[key] = user_obj.get(key)
        return {key: value for key, value in actor.items() if value not in (None, "", [], {})}

    def _data_bus_reply(self) -> dict[str, Any]:
        session_id = self.conversation.get("session_id") if isinstance(self.conversation, Mapping) else None
        socket_id = self.target_sid or (
            self.conversation.get("socket_id") if isinstance(self.conversation, Mapping) else None
        )
        if not session_id:
            return {}
        reply = {
            "transport": "communicator",
            "session_id": session_id,
        }
        if socket_id:
            reply["socket_id"] = socket_id
        return reply

    def add_activity_listener(self, cb: Callable[[dict], Awaitable[None]]) -> None:
        """Subscribe to this communicator's already-enveloped activity stream."""
        if cb:
            self.activity_listeners.add(cb)

    def remove_activity_listener(self, cb: Callable[[dict], Awaitable[None]]) -> None:
        try:
            self.activity_listeners.discard(cb)
        except Exception:
            pass

    # ---------- comm recording / event sinks ----------
    def set_event_sink(self, sink: Optional[Callable[..., Any]]) -> None:
        """Install a batch sink used by send_recorded_events."""
        self.event_sink = sink

    def _recording_scope(self, scope: Any = None) -> Any:
        if scope is None:
            return None
        portable = portable_filter(scope)
        if portable is None:
            raise ValueError("comm.record scope must be JSON-serializable")
        return portable

    @staticmethod
    def _recording_scope_key(scope: Any = None) -> str:
        import json as _json
        try:
            return _json.dumps(scope, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        except Exception:
            return str(scope)

    def _sync_recording_filter_compat(self) -> None:
        filters = [rule.get("filter") for rule in self._recording_rules]
        if not filters:
            self._recording_filter = None
        elif len(filters) == 1:
            self._recording_filter = filters[0]
        else:
            self._recording_filter = {"any": filters}

    def _portable_recording_rules(self) -> list[dict[str, Any]]:
        rules: list[dict[str, Any]] = []
        for rule in self._recording_rules:
            selector = rule.get("filter")
            if selector is None:
                portable_selector = None
                portable_ok = True
            else:
                portable_selector = portable_filter(selector)
                portable_ok = portable_selector is not None
            if not portable_ok:
                continue
            rules.append({
                "scope": rule.get("scope"),
                "filter": portable_selector,
            })
        return rules

    def _portable_recording_filter(self) -> tuple[bool, Any]:
        rules = self._portable_recording_rules()
        if not rules:
            return False, None
        filters = [rule.get("filter") for rule in rules]
        if len(filters) == 1:
            return True, filters[0]
        return True, {"any": filters}

    @staticmethod
    def _merge_recording_privacy(rules: list[dict[str, Any]]) -> dict[str, Any]:
        privacy: dict[str, Any] = {}
        data_keys: list[str] = []
        seen_keys: set[str] = set()
        for rule in rules:
            p = selector_privacy(rule.get("filter"))
            if bool(p.get("include_data")):
                privacy["include_data"] = True
            if bool(p.get("include_delta_text")):
                privacy["include_delta_text"] = True
            value = p.get("data_keys")
            values = value if isinstance(value, (list, tuple, set)) else ([value] if value is not None else [])
            for key in values:
                skey = str(key)
                if skey not in seen_keys:
                    seen_keys.add(skey)
                    data_keys.append(skey)
        if data_keys:
            privacy["data_keys"] = data_keys
        return privacy

    def record(
            self,
            filter: Any = None,
            *,
            scope: Any = None,
            mode: str = "append",
            max_events: Optional[int] = None,
    ) -> "ChatCommunicator":
        """
        Enable bounded recording of future post-firewall comm envelopes.

        ``filter`` reuses EventFilterInput vocabulary. Serializable selectors can
        be propagated into isolated runtimes; callables/IEventFilter instances are
        process-local. ``scope`` is JSON-serializable metadata that identifies
        the owner of this recording selector.
        """
        self._recording_enabled = True
        scope_value = self._recording_scope(scope)
        rule = {
            "scope": scope_value,
            "scope_key": self._recording_scope_key(scope_value),
            "filter": filter,
        }
        if max_events is not None:
            try:
                self._recording_max_events = max(0, int(max_events))
            except Exception:
                self._recording_max_events = DEFAULT_MAX_RECORDED_EVENTS
        mode_name = str(mode or "append").lower()
        if mode_name == "replace":
            self._recording_rules = [rule]
            self.clear_recorded_events()
        else:
            self._recording_rules.append(rule)
        self._sync_recording_filter_compat()
        return self

    def recording(
            self,
            filter: Any = None,
            *,
            scope: Any = None,
            mode: str = "append",
            max_events: Optional[int] = None,
            sink: Optional[Callable[..., Any]] = None,
            send_on_exit: bool = False,
            send_filter: Any = _MISSING,
            clear_on_success: bool = True,
    ) -> _RecordingScope:
        """Temporarily add a scoped recording selector and restore it on exit."""
        return _RecordingScope(
            self,
            filter,
            scope=scope,
            mode=mode,
            max_events=max_events,
            sink=sink,
            send_on_exit=send_on_exit,
            send_filter=send_filter,
            clear_on_success=clear_on_success,
        )

    def stop_recording(self) -> None:
        self._recording_enabled = False

    def recording_config(self) -> dict[str, Any]:
        portable_ok, portable_selector = self._portable_recording_filter()
        return {
            "enabled": bool(self._recording_enabled),
            "filter": portable_selector if portable_ok else None,
            "scopes": self._portable_recording_rules(),
            "max_events": int(self._recording_max_events),
            "recorded": len(self._recorded_events),
            "dropped": int(self._recording_dropped),
        }

    def _trim_recorded_events(self) -> None:
        max_events = max(0, int(self._recording_max_events or 0))
        overflow = len(self._recorded_events) - max_events
        if overflow <= 0:
            return
        dropped = self._recorded_events[:overflow]
        self._recorded_events = self._recorded_events[overflow:]
        for item in dropped:
            rid = item.get("record_id")
            if rid:
                self._recorded_event_ids.discard(str(rid))
        self._recording_dropped += len(dropped)

    def _record_activity(self, *, event: str, data: dict, broadcast: bool, filter_input: EventFilterInput) -> None:
        if not self._recording_enabled:
            return
        try:
            matched_rules = []
            for rule in self._recording_rules or [{"scope": None, "scope_key": "null", "filter": self._recording_filter}]:
                if selector_allows(
                    rule.get("filter"),
                    user_type=self.user_type,
                    user_id=self.user_id,
                    event=filter_input,
                    data=data,
                ):
                    matched_rules.append(rule)
            if not matched_rules:
                return
            privacy_selector = {"privacy": self._merge_recording_privacy(matched_rules)}
            item = make_recorded_item(
                socket_event=event,
                data=data or {},
                broadcast=broadcast,
                event=filter_input,
                selector=privacy_selector,
            )
            item["recording"] = {
                "scopes": [rule.get("scope") for rule in matched_rules],
            }
            rid = str(item.get("record_id") or "")
            if rid and rid in self._recorded_event_ids:
                return
            self._recorded_events.append(item)
            if rid:
                self._recorded_event_ids.add(rid)
            self._trim_recorded_events()
        except Exception:
            logger.debug("Chat communicator recording failed", exc_info=True)

    def export_recorded_events(self, filter: Any = None) -> list[dict[str, Any]]:
        return filter_recorded_items(
            self._recorded_events,
            filter,
            user_type=self.user_type,
            user_id=self.user_id,
        )

    def clear_recorded_events(self, filter: Any = None) -> int:
        if filter is None:
            n = len(self._recorded_events)
            self._recorded_events.clear()
            self._recorded_event_ids.clear()
            return n

        selected = self.export_recorded_events(filter)
        selected_ids = {str(item.get("record_id")) for item in selected if item.get("record_id")}
        return self._clear_recorded_event_ids(selected_ids)

    def _clear_recorded_event_ids(self, record_ids: set[str]) -> int:
        if not record_ids:
            return 0
        before = len(self._recorded_events)
        self._recorded_events = [
            item for item in self._recorded_events
            if str(item.get("record_id") or "") not in record_ids
        ]
        self._recorded_event_ids = {
            str(item.get("record_id"))
            for item in self._recorded_events
            if item.get("record_id")
        }
        return before - len(self._recorded_events)

    def dump_recorded_events(self, path) -> bool:
        try:
            from pathlib import Path
            import json as _json
            p = Path(path)
            p.parent.mkdir(parents=True, exist_ok=True)
            data = {
                "items": self.export_recorded_events(),
                "dropped": int(self._recording_dropped),
            }
            p.write_text(_json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            return True
        except Exception:
            return False

    def merge_recorded_events(self, items: list[dict]) -> None:
        for item in (items or []):
            if not isinstance(item, dict):
                continue
            rid = str(item.get("record_id") or "")
            if rid and rid in self._recorded_event_ids:
                continue
            self._recorded_events.append(dict(item))
            if rid:
                self._recorded_event_ids.add(rid)
            self._trim_recorded_events()

    def merge_recorded_events_from_file(self, path) -> None:
        try:
            from pathlib import Path
            import json as _json
            p = Path(path)
            if not p.exists():
                return
            data = _json.loads(p.read_text(encoding="utf-8"))
            items = data.get("items") if isinstance(data, dict) else None
            if isinstance(items, list):
                self.merge_recorded_events(items)
        except Exception:
            return

    async def send_recorded_events(
            self,
            filter: Any = None,
            *,
            clear_on_success: bool = True,
            sink: Optional[Callable[..., Any]] = None,
    ) -> dict[str, Any]:
        """
        Send a filtered snapshot of recorded comm items through the configured
        event sink. With no configured sink this is a bounded no-op and leaves
        the buffer untouched.
        """
        batch = self.export_recorded_events(filter)
        if not batch:
            return {"ok": True, "sent": 0, "skipped": 0, "disabled": False}

        sink_cb = sink or self.event_sink
        if sink_cb is None:
            return {"ok": True, "sent": 0, "skipped": len(batch), "disabled": True}

        try:
            result = sink_cb(batch, comm=self, filter=filter)
            if inspect.isawaitable(result):
                result = await result
            sent = len(batch)
            if isinstance(result, dict):
                sent = int(result.get("sent", result.get("accepted", sent)) or 0)
            if clear_on_success and sent >= len(batch):
                sent_ids = {str(item.get("record_id")) for item in batch if item.get("record_id")}
                self._clear_recorded_event_ids(sent_ids)
            return {
                "ok": True,
                "sent": sent,
                "skipped": max(0, len(batch) - sent),
                "disabled": False,
                "sink_result": result if isinstance(result, dict) else None,
            }
        except Exception as exc:
            logger.warning("Chat communicator telemetry/event sink failed: %s", exc, exc_info=True)
            return {
                "ok": False,
                "sent": 0,
                "skipped": len(batch),
                "disabled": False,
                "error": str(exc),
            }

    async def _notify_activity_listeners(self, *, event: str, data: dict, broadcast: bool) -> None:
        if not self.activity_listeners:
            return
        activity = {
            "event": event,
            "broadcast": bool(broadcast),
            "data": data,
            "type": (data or {}).get("type") if isinstance(data, dict) else None,
            "conversation": (data or {}).get("conversation") if isinstance(data, dict) else None,
            "ts": int(time.time() * 1000),
        }
        for cb in list(self.activity_listeners):
            try:
                await cb(activity)
            except Exception:
                logger.exception("Chat communicator activity listener failed")

    # ---------- low-level ----------
    def _build_filter_input(self, socket_event: str, data: dict | None, broadcast: bool) -> EventFilterInput:
        # tolerant extraction: works for enveloped and semi-enveloped payloads
        d = data or {}
        ev = d.get("event") or {}

        return EventFilterInput(
            socket_event=socket_event,
            type=d.get("type") or ev.get("type"),
            agent=ev.get("agent"),
            step=ev.get("step"),
            status=ev.get("status"),
            broadcast=broadcast,
            route=d.get("route")
        )
    async def emit(self, event: str, data: dict, broadcast: bool = False) -> int | None:
        """Emit one event through the relay.

        Returns Redis PUBLISH's receiver count when the relay reports it (0 means
        no ingress replica holds a connection for the target session), or None
        when the event filter dropped the event or the count is unknown.
        """
        if self.delivery_binding is not None and (broadcast or not self.target_sid):
            raise RuntimeError("exact_delivery_target_required")
        # Single choke point
        ev_in = self._build_filter_input(event, data, broadcast)
        try:
            if self.event_filter:
                if not self.event_filter.allow_event(
                    user_type=self.user_type,
                    user_id=self.user_id,
                    event=ev_in,
                    data=data,
                ):
                    return None
        except Exception:
            # fail-open: don't break runtime if a custom filter crashes
            pass

        receivers = await self.emitter.emit(
            event=event,
            data=data,
            room=self.room,
            target_sid=None if broadcast else self.target_sid,
            session_id=self.conversation.get("session_id"),
            tenant=self.tenant,
            project=self.project,
            **({"delivery_binding": self.delivery_binding} if self.delivery_binding is not None else {}),
        )
        typ = ""
        try:
            typ = str((data or {}).get("type") or event or "").strip().lower()
        except Exception:
            typ = str(event or "emit")
        _touch_current_task_activity(f"comm.emit:{typ or 'event'}")
        self._record_activity(event=event, data=data, broadcast=broadcast, filter_input=ev_in)
        await self._notify_activity_listeners(event=event, data=data, broadcast=broadcast)
        return receivers if type(receivers) is int else None

    # ----- internal buffer helpers -----
    def _record_delta(self, *, text: str, index: int, agent: str, marker: str, format: str, artifact_name: str, title: Optional[str] = None, extra: Optional[dict] = None):
        if not text:
            return
        conv_id = (self.conversation or {}).get("conversation_id") or ""
        turn_id = (self.conversation or {}).get("turn_id") or ""
        title_norm = title or ""
        key = (conv_id, turn_id, agent or "assistant", marker or "answer", format, artifact_name, title_norm)
        agg = self._delta_cache.get(key)
        if not agg:
            agg = _DeltaAggregate(conversation_id=conv_id, turn_id=turn_id,
                                  agent=agent or "assistant", marker=marker or "answer",
                                  format=format, artifact_name=artifact_name, title=title_norm)
            self._delta_cache[key] = agg
        if extra:
            for k, v in extra.items():
                if k not in agg.extra and v is not None:
                    agg.extra[k] = v
        agg.append(ts=_now_ms(), idx=int(index), text=text)

    def get_delta_aggregates(self, *, conversation_id: str | None = None,
                             turn_id: str | None = None,
                             agent: str | None = None,
                             marker: str | None = None,
                             merge_text: bool = True) -> list[dict]:
        """
        Returns a list of dicts:
          {agent, marker, conversation_id, turn_id, ts_first, ts_last, text, chunks:[{ts, idx, text}]}
        Filter by any of the fields if provided.
        """
        out = []
        for (cid, tid, a, m, f, an, title), agg in self._delta_cache.items():
            if conversation_id and cid != conversation_id: continue
            if turn_id and tid != turn_id: continue
            if agent and a != agent: continue
            if marker and m != marker: continue
            out.append({
                "conversation_id": cid,
                "turn_id": tid,
                "agent": a,
                "marker": m,
                "format": f,
                "artifact_name": an,
                "title": title,
                "extra": dict(agg.extra or {}),
                "ts_first": agg.ts_first,
                "ts_last": agg.ts_last,
                "text": agg.merged_text() if merge_text else "",
                "chunks": [{"ts": c.ts, "idx": c.idx, "text": c.text} for c in agg.chunks],
            })
        # order by first appearance
        out.sort(key=lambda r: (r["ts_first"], r["agent"], r["marker"]))
        return out

    def clear_delta_aggregates(self, *, conversation_id: str | None = None,
                               turn_id: str | None = None):
        """Clear cache for a specific turn (or everything if not specified)."""
        if not conversation_id and not turn_id:
            self._delta_cache.clear()
            return
        keys = list(self._delta_cache.keys())
        for k in keys:
            cid, tid, *_ = k
            if conversation_id and cid != conversation_id: continue
            if turn_id and tid != turn_id: continue
            self._delta_cache.pop(k, None)

    # ---------- export / persist / merge ----------
    def export_delta_cache(self, *, conversation_id: str | None = None,
                           turn_id: str | None = None,
                           agent: str | None = None,
                           marker: str | None = None,
                           merge_text: bool = False) -> list[dict]:
        """
        Snapshot the delta cache (optionally filtered). Default merge_text=False
        to keep raw chunks; the host can re-merge deterministically.
        """
        return self.get_delta_aggregates(
            conversation_id=conversation_id,
            turn_id=turn_id,
            agent=agent,
            marker=marker,
            merge_text=merge_text,
        )

    def dump_delta_cache(self, path) -> bool:
        """
        Write the current delta cache to a JSON file:
          {"items":[ ...aggregates... ]}
        Returns True on success, False on failure.
        """
        try:
            from pathlib import Path
            p = Path(path)
            p.parent.mkdir(parents=True, exist_ok=True)
            data = {"items": self.export_delta_cache(merge_text=False)}
            import json as _json
            p.write_text(_json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            return True
        except Exception:
            return False

    def merge_delta_cache(self, items: list[dict]) -> None:
        """
        Merge exported aggregates (items) into this communicator's cache.
        Deduplicates chunks by (idx, ts, text) per aggregate key.
        """
        def _k(it: dict) -> tuple[str, str, str, str, str, str, str]:
            return (
                it.get("conversation_id") or "",
                it.get("turn_id") or "",
                it.get("agent") or "assistant",
                it.get("marker") or "answer",
                it.get("format") or "markdown",
                it.get("artifact_name") or "Unknown",
                it.get("title") or "",
            )

        for it in (items or []):
            key = _k(it)
            agg = self._delta_cache.get(key)
            if not agg:
                agg = _DeltaAggregate(
                    conversation_id=key[0], turn_id=key[1],
                    agent=key[2], marker=key[3],
                    format=key[4], artifact_name=key[5], title=key[6]
                )
                self._delta_cache[key] = agg
            if isinstance(it.get("extra"), dict):
                for k, v in it["extra"].items():
                    if k not in agg.extra and v is not None:
                        agg.extra[k] = v
            # dedupe chunks
            existing = {(c.idx, c.ts, c.text) for c in agg.chunks}
            for c in (it.get("chunks") or []):
                idx = int(c.get("idx") or 0)
                ts  = int(c.get("ts") or 0)
                txt = c.get("text") or ""
                sig = (idx, ts, txt)
                if sig in existing:
                    continue
                agg.append(ts=ts, idx=idx, text=txt)
            # keep text merged ordering stable
            agg.chunks.sort(key=lambda c: (c.idx, c.ts))

    def merge_delta_cache_from_file(self, path) -> None:
        """Load {"items":[...]} and merge into this comm."""
        try:
            from pathlib import Path
            import json as _json
            p = Path(path)
            if not p.exists():
                return
            data = _json.loads(p.read_text(encoding="utf-8"))
            items = data.get("items") if isinstance(data, dict) else None
            if isinstance(items, list):
                self.merge_delta_cache(items)
        except Exception:
            return

    # ---------- envelopes ----------
    def _identity_metadata(self) -> Dict[str, Any]:
        service = self.service if isinstance(self.service, Mapping) else {}
        metadata: Dict[str, Any] = {}
        agent_id = service.get("agent_id")
        if agent_id:
            metadata["agent_id"] = str(agent_id)
        for key in ("app_bundle_id", "bundle_id", "component", "surface_ref", "source_surface_ref"):
            value = service.get(key)
            if value:
                metadata[key] = str(value)
        return metadata

    def _base_env(self, typ: str) -> Dict[str, Any]:
        env = {
            "type": typ,
            "timestamp": _iso_now(),
            "ts": int(time.time() * 1000),
            "service": dict(self.service or {}),
            "conversation": {
                "session_id": self.conversation.get("session_id"),
                "conversation_id": self.conversation.get("conversation_id"),
                "turn_id": self.conversation.get("turn_id"),
            },
            "event": {"step": "event", "status": "update"},
        }
        metadata = self._identity_metadata()
        if metadata:
            env["metadata"] = metadata
        return env

    async def emit_enveloped(self, env: dict):
        # sniff and record deltas coming through the generic path
        try:
            if (env or {}).get("type") in ("chat.delta", "chat.assistant.delta"):
                d = (env or {}).get("delta") or {}
                text = (d.get("text") or env.get("text") or "")
                idx  = int(d.get("index") or env.get("idx") or 0)
                marker = (d.get("marker") or "answer")
                eve = env.get("event") or {}
                agent  = eve.get("agent") or "assistant"
                format  = eve.get("format") or "markdown"
                artifact_name  = eve.get("artifact_name") or "Unknown"
                title = eve.get("title") or None
                extra = (env or {}).get("extra")
                self._record_delta(
                    text=text,
                    index=idx,
                    agent=agent,
                    marker=marker,
                    format=format,
                    artifact_name=artifact_name,
                    title=title,
                    extra=extra if isinstance(extra, dict) else None,
                )
        except Exception:
            pass

        typ = (env or {}).get("type")
        route = {
            "chat.start": "chat_start",
            "chat.step": "chat_step",
            "chat.delta": "chat_delta",
            "chat.complete": "chat_complete",
            "chat.error": "chat_error",
            "chat.compaction": "chat_compaction",
        }.get(typ, "chat_step")
        await self.emit(route, env)

    # ---------- high-level helpers ----------
    async def start(self, *, message: str, queue_stats: Optional[dict] = None,
                    persona: Optional[dict] = None) -> None:
        env = self._base_env("chat.start")
        env["event"] = {"step": "turn", "status": "started", "title": "Turn Started"}
        env["data"] = {"message": message, "queue_stats": queue_stats or {}}
        # A helper-authored triggering event (a subagent completion opening this
        # continuation turn) names its persona on chat.start.data: the client
        # reads authored_by/agent_title/handoff off it to render the helper in
        # place of the "You" bubble. Absent (user turns) -> nothing added.
        if isinstance(persona, dict) and persona:
            env["data"].update(persona)
        await self.emit("chat_start", env)

    async def step(self, *, step: str, status: str, title: Optional[str] = None,
                   agent: Optional[str] = None, data: Optional[dict] = None, markdown: Optional[str] = None):
        env = self._base_env("chat.step")
        env["event"].update({"step": step, "status": status, "title": title, "agent": agent})
        env["data"] = data or {}
        if markdown:
            env["event"]["markdown"] = markdown
        await self.emit("chat_step", env, broadcast=False)

    async def delta(self, *, text: str, index: int,
                    marker: str = "answer", agent: str = "assistant",
                    completed: bool = False, **kwargs):
        env = self._base_env("chat.delta")
        env["event"].update({"agent": agent, "step": "stream", "status": "running", "title": "Assistant Delta"})
        env["delta"] = {"text": text, "marker": marker, "index": int(index), "completed": completed }
        # back-compat mirrors
        env["text"] = text
        env["idx"] = int(index)
        if kwargs:
            env["extra"] = kwargs

        # record before sending
        try:
            self._record_delta(text=text, index=index,
                               agent=agent,
                               marker=marker,
                               format=kwargs.get("format"),
                               artifact_name=kwargs.get("artifact_name"),
                               title=kwargs.get("title"),
                               extra=kwargs)
        except Exception:
            pass

        await self.emit("chat_delta", env, broadcast=False)

    async def complete(self, *, data: dict):
        env = self._base_env("chat.complete")
        env["event"].update({"agent": "answer_generator", "step": "stream", "status": "completed", "title": "Turn Completed"})
        env["data"] = data or {}
        await self.emit("chat_complete", env)

    async def error(self, *, message: str, data: Optional[dict] = None, agent: str | None = None, step: str = "chat.error", title: str = "Workflow Error"):
        env = self._base_env("chat.error")
        env["event"].update({ "agent": agent, "step": step, "status": "error", "title": title })
        env["data"] = { "error": message, **(data or {}) }
        await self.emit("chat_error", env)

    async def event(
            self,
            *,
            agent: str | None,
            type: str,                   # e.g. "chat.followups"
            title: str | None = None,
            step: str = "event",
            data: dict | None = None,
            markdown: str | None = None,
            route: str | None = None,    # optional override for socket event name
            status: str = "update",      # e.g. "started" | "completed" | "update"
            auto_markdown: bool = True, # try to fill in event.markdown if missing
            broadcast: bool = False,
    ):
        """
        Generic typed chat event with full wrapping (service/conversation).

        - everything payload-like goes into env["data"].
        - if `route` not given, emit on type-derived socket event: type.replace(".", "_").
        - no 'compose' handling, no 'chat_step' routing here.
        """
        env = self._base_env(type)
        env["event"].update({
            "agent": agent,
            "title": title,
            "status": status,
            "step": step,
        })
        env["data"] = data or {}
        if markdown:
            env["event"]["markdown"] = markdown
        elif auto_markdown:
            try:
                ensure_event_markdown(env)  # fills env['event']['markdown'] if missing
            except Exception:
                import traceback
                print(traceback.format_exc())

        socket_event = _EVENT_MAP.get(route) or _EVENT_MAP.get(type) or "chat_step"
        if route:
            env["route"] = route
        await self.emit(event=socket_event, data=env, broadcast=broadcast)

    async def service_event(
            self,
            *,
            type: str,                      # logical type, e.g. "accounting.usage"
            step: str,                      # e.g. "accounting" / "workflow"
            status: str,                    # "started" | "running" | "completed" | "error" | "skipped"
            title: str | None = None,
            data: dict | None = None,
            agent: str | None = None,
            markdown: str | None = None,
            auto_markdown: bool = True,
            broadcast: bool = False,
    ) -> int | None:
        """
        Emit a service-level event over the `chat_service` socket route, using the
        communicator's own service / conversation context.

        This is intentionally minimal: you only provide semantic bits (type, step, status, etc.);
        tenant/project/user/session/turn are taken from `self`.

        Returns the receiver count from :meth:`emit`: for a session-targeted
        event, 0 means no ingress replica holds a connection for that session.
        """
        # base envelope with timestamp, ts, service, conversation, event
        env = self._base_env(type)
        env["event"].update({
            "agent": agent,
            "title": title,
            "status": status,
            "step": step,
        })
        env["data"] = data or {}

        if markdown:
            env["event"]["markdown"] = markdown
        elif auto_markdown:
            try:
                ensure_event_markdown(env)
            except Exception:
                import traceback
                print(traceback.format_exc())

        # let downstream know which socket route this came through
        env["route"] = "chat_service"

        return await self.emit(
            event="chat_service",   # actual Socket.IO / pubsub event name
            data=env,
            broadcast=broadcast,
        )

    async def project_event(
            self,
            *,
            type: str,
            step: str,
            status: str,
            title: str | None = None,
            data: dict | None = None,
            agent: str | None = None,
            markdown: str | None = None,
            auto_markdown: bool = True,
    ) -> None:
        """
        Emit a service-level event to subscribers of the current tenant/project
        SSE project topic. This is distinct from ``broadcast=True`` on
        ``service_event``: that flag fans out only within the current user
        session, while project events target clients that explicitly subscribed
        to tenant/project events.
        """
        env = self._base_env(type)
        env["conversation"]["session_id"] = PROJECT_BROADCAST_ROOM
        env["event"].update({
            "agent": agent,
            "title": title,
            "status": status,
            "step": step,
        })
        env["data"] = data or {}

        if markdown:
            env["event"]["markdown"] = markdown
        elif auto_markdown:
            try:
                ensure_event_markdown(env)
            except Exception:
                import traceback
                print(traceback.format_exc())

        env["route"] = "chat_service"
        emit_project = getattr(self.emitter, "emit_project", None)
        if emit_project is None:
            await self.emit("chat_service", env, broadcast=True)
            return
        await emit_project(
            event="chat_service",
            data=env,
            tenant=self.tenant,
            project=self.project,
        )

    def _export_comm_spec_for_runtime(self) -> dict:
        """
        Produce a minimal, process-safe JSON spec to rebuild a communicator in the runtime.
        We try to extract redis_url/channel from the relay-based emitter; fall back to env/defaults.
        """
        comm = self

        # Defaults if we can't introspect
        channel   = "chat.events"
        service   = {}
        conversation = {}
        room = None
        target_sid = None
        user_id = None
        user_type = None
        tenant = None
        project = None
        recording = None
        data_bus = None

        if comm is not None:
            # payloads for identity
            try:
                service = dict(comm.service or {})
            except Exception:
                pass
            try:
                conversation = dict(comm.conversation or {})
            except Exception:
                pass
            room = getattr(comm, "room", None)
            target_sid = getattr(comm, "target_sid", None)
            user_id = getattr(comm, "user_id", None)
            user_type = getattr(comm, "user_type", None)
            tenant = getattr(comm, "tenant", None)
            project = getattr(comm, "project", None)

            # Try to extract redis details from Relay adapter
            try:
                emitter = getattr(comm, "emitter", None)
                relay = getattr(emitter, "_relay", None)
                # ChatRelayCommunicator has _comm (ServiceCommunicator) and _channel
                if relay is not None:
                    channel = getattr(relay, "_channel", channel)
                    relay_comm = getattr(relay, "_comm", None)
                    redis_url = getattr(relay_comm, "redis_url", None)
                    if redis_url:
                        data_bus = {"redis_url": redis_url}
            except Exception:
                pass
            try:
                if getattr(comm, "_recording_enabled", False):
                    portable_rules = []
                    portable_rules_fn = getattr(comm, "_portable_recording_rules", None)
                    if callable(portable_rules_fn):
                        portable_rules = portable_rules_fn()
                    portable_ok = False
                    portable_selector = None
                    portable_filter_fn = getattr(comm, "_portable_recording_filter", None)
                    if callable(portable_filter_fn):
                        portable_ok, portable_selector = portable_filter_fn()
                    if portable_rules and portable_ok:
                        recording = {
                            "enabled": True,
                            "filter": portable_selector,
                            "scopes": portable_rules,
                            "max_events": int(getattr(comm, "_recording_max_events", DEFAULT_MAX_RECORDED_EVENTS)),
                        }
            except Exception:
                recording = None

        return {
            "channel": channel,
            "service": service,
            "conversation": conversation,
            "room": room,
            "target_sid": target_sid,
            "user_id": user_id,
            "user_type": user_type,
            "tenant": tenant,
            "project": project,
            "recording": recording,
            "data_bus": data_bus,
        }

def build_relay_from_env() -> ChatRelayCommunicator:

    settings = get_settings()
    redis_url = settings.REDIS_URL
    channel = os.getenv("CHAT_RELAY_CHANNEL", "chat.events")
    return ChatRelayCommunicator(redis_url=redis_url, channel=channel)

def build_comm_from_comm_context(
        task: ExternalEventPayload,
        *,
        relay: Optional[ChatRelayCommunicator] = None,
        event_filter: Optional[IEventFilter] = None,
) -> ChatCommunicator:
    # if not provided, create a NEW relay instance
    relay = relay or build_relay_from_env()

    session_id = task.routing.session_id
    socket_id = task.routing.socket_id
    request_id = task.request.request_id

    agent_id = DEFAULT_REACT_AGENT_ID
    try:
        agent_id = normalize_agent_id(getattr(getattr(task, "event", None), "agent_id", None))
    except Exception:
        agent_id = DEFAULT_REACT_AGENT_ID

    svc = ServiceCtx(
        request_id=request_id,
        tenant=task.actor.tenant_id,
        project=task.actor.project_id,
        user=task.user.user_id or task.user.fingerprint,
        user_obj=task.user,
    )

    conv = ConversationCtx(
        session_id=session_id,
        conversation_id=(task.routing.conversation_id or session_id),
        turn_id=task.routing.turn_id,
    )
    # IMPORTANT: new communicator instance every time
    service_payload = svc.model_dump()
    service_payload["agent_id"] = agent_id
    return ChatCommunicator(
        emitter=relay,
        service=service_payload,
        conversation=conv.model_dump(),
        room=session_id,
        target_sid=socket_id,
        tenant=task.actor.tenant_id,
        project=task.actor.project_id,
        user_id=task.user.user_id,
        user_type=task.user.user_type,
        event_filter=event_filter,
    )
