# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Elena Viter

# chat/ingress/socketio/chat.py
"""
Modular Socket.IO chat handler with gateway integration and Redis relay.
Redis pub/sub listener relays chat events (chat.events) to clients
uses a standardized ExternalEventPayload schema (chat/sdk/protocol.py).
"""

from __future__ import annotations
import asyncio
import os
import uuid
import logging
from kdcube_ai_app.apps.chat.sdk.config import get_settings
from datetime import datetime
from typing import Any, Dict, List, Mapping, Optional

import socketio
from socketio.exceptions import ConnectionRefusedError

from kdcube_ai_app.apps.utils.request_trace import (
    bind_trace,
    normalize_request_id,
    request_id_or_new,
    update_trace,
)
from fastapi import HTTPException

from kdcube_ai_app.auth.AuthManager import AuthenticationError
from kdcube_ai_app.auth.sessions import UserSession, UserType, RequestContext
from kdcube_ai_app.auth.session_record import request_context_storage_record
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.federated_tokens.data_bus import (
    FederatedTokenError,
    FederatedTokenExpired,
    verify_federated_data_bus_token,
)
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.live_sessions import (
    DataBusLiveSessionRegistry,
)
from kdcube_ai_app.apps.chat.ingress.socketio.origin import socket_origin_allowed
from kdcube_ai_app.apps.chat.ingress.socketio.socket_scope import (
    CHAT, DATA_BUS, TOKEN_EXPIRED, TRANSPORTS, LinkSocketEnds, is_link_scope, transport_allowed, transport_refused,
)
from kdcube_ai_app.apps.chat.ingress.socketio.live_lease import DataBusSocketLeases, close_rights_transport
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.connection_rights import CAPABILITY, CONFIRM_EVENT

from kdcube_ai_app.apps.chat.sdk.protocol import (
    ServiceCtx, ConversationCtx,
)
from kdcube_ai_app.apps.chat.emitters import ChatRelayCommunicator, exact_live_delivery_listener
from kdcube_ai_app.apps.chat.ids import new_turn_id

from kdcube_ai_app.apps.chat.ingress.ingress_core import (
    IngressConfig,
    RawAttachment,
    run_gateway_checks,
    map_gateway_error,
    process_chat_message,
    resolve_ingress_conversation_id,
    get_conversation_status, build_ws_connect_request_context, upgrade_session_from_tokens,
    owned_stream_session, resolve_socket_caller_session,
    build_ws_chat_request_context,
)
from kdcube_ai_app.apps.chat.ingress.socketio.data_bus import attach_data_bus_socketio_handlers
from kdcube_ai_app.apps.chat.ingress.socketio.delegated_data_bus_auth import (
    admit_delegated_data_bus_bearer,
)
from kdcube_ai_app.apps.chat.sdk.protocol import external_event_attachment_payloads, external_events_text
from kdcube_ai_app.infra.service_hub.multimodality import MESSAGE_MAX_BYTES
from kdcube_ai_app.apps.middleware.token_extract import resolve_socket_auth_tokens

logger = logging.getLogger(__name__)


def _socket_event_request_id(args: tuple) -> str:
    """A Socket.IO event has no HTTP header: take a well-formed ``request_id``
    from the event payload (a client or a test can set one), else mint one."""
    first = args[0] if args else None
    if isinstance(first, dict):
        supplied = normalize_request_id(first.get("request_id"))
        if supplied:
            return supplied
    return request_id_or_new()


def _http_exception_message(exc: HTTPException) -> str:
    detail = exc.detail
    if isinstance(detail, dict):
        return str(detail.get("error") or detail.get("detail") or "Chat request failed")
    return str(detail or "Chat request failed")


def _live_service_event_log_level(event: Any, data: Any) -> Optional[int]:
    """Data Bus replies, one per command, log at DEBUG; Connection Hub events at INFO."""
    if event != "chat_service" or not isinstance(data, dict):
        return None
    event_type = str(data.get("type") or "")
    if event_type.startswith("kdcube.data_bus."):
        return logging.DEBUG
    if event_type.startswith("connection_hub."):
        return logging.INFO
    return None

async def _reject_anonymous(
        *,
        endpoint: str,
        session: UserSession,
        chat_comm,
        sid: Optional[str],
):
    if session.user_type != UserType.ANONYMOUS:
        return

    svc = ServiceCtx(request_id=request_id_or_new(), user=session.user_id or session.fingerprint)
    conv = ConversationCtx(
        session_id=session.session_id,
        conversation_id=session.session_id,
        turn_id=new_turn_id(),
    )
    err_detail = f"Anonymous sessions are not allowed for {endpoint}"

    # keep error payload consistent with your other emit_error usage
    await chat_comm.emit_error(
        svc,
        conv,
        error=err_detail,
        target_sid=sid,
        session_id=session.session_id,
    )
    return False


class SocketIOChatHandler:
    """
    Socket.IO chat handler with FULL gateway gating + Redis relay.
    Emits to clients only via ChatRelayCommunicator (same one the processor uses).
    """

    def __init__(
        self,
        app,
        gateway_adapter,
        chat_queue_manager,
        allowed_origins,
        instance_id: str,
        redis_url: str,
    ):
        self.app = app
        self.gateway_adapter = gateway_adapter
        self.chat_queue_manager = chat_queue_manager
        self.allowed_origins = allowed_origins
        self.instance_id = instance_id
        self.redis_url = redis_url

        self._comm = ChatRelayCommunicator(
            redis_url=redis_url,
            channel="chat.events",
            orchestrator_identity=get_settings().PLATFORM.SERVICE.CB_RELAY_IDENTITY,
        )
        self._listener_started = False
        self._exact_delivery_stopped = False
        self._stopping = False

        self.sio = self._create_socketio_server()
        self._setup_event_handlers()

        self._session_refcounts: Dict[str, int] = {}
        self._sid_to_session_id: Dict[str, str] = {}
        self._sid_to_tenant_project: Dict[str, dict] = {}
        self._live_leases = DataBusSocketLeases(self.sio) if self.sio else None

    def _data_bus_leases(self) -> DataBusSocketLeases:
        leases = getattr(self, "_live_leases", None)
        if leases is None:
            leases = self._live_leases = DataBusSocketLeases(self.sio)
        return leases

    # ---------- Socket.IO core ----------

    def _create_socketio_server(self):
        try:
            mgr = socketio.AsyncRedisManager(self.redis_url)
            max_bytes = MESSAGE_MAX_BYTES + (1024 * 1024)
            # The heartbeat is descriptor-owned (service.socketio); its defaults
            # are Engine.IO's, and it bounds the Data Bus routing lease.
            heartbeat = get_settings().PLATFORM.SERVICE.SOCKETIO

            sio = socketio.AsyncServer(
                cors_allowed_origins=self._origin_allowed,
                async_mode="asgi",
                client_manager=mgr,
                logger=True,
                # Engine.IO packet logging includes full transient payloads.
                engineio_logger=False,
                max_http_buffer_size=max_bytes,
                ping_interval=heartbeat.ping_interval_seconds,
                ping_timeout=heartbeat.ping_timeout_seconds,
            )
            return sio
        except Exception as e:
            logger.exception("Socket.IO init failed: %s", e)
            return None

    def _setup_event_handlers(self):
        if not self.sio:
            return

        @self.sio.on("connect")
        async def _on_connect(sid, environ, auth):
            return await self._handle_connect(sid, environ, auth)

        @self.sio.on("disconnect")
        async def _on_disconnect(sid):
            return await self._handle_disconnect(sid)

        @self.sio.on("chat_message")
        async def _on_chat_message(sid, *args):
            with bind_trace(request_id=_socket_event_request_id(args)):
                return await self._handle_chat_message(sid,  *args)

        @self.sio.on("ping")
        async def _on_ping(sid, data):
            await self.sio.emit("pong", {"timestamp": datetime.utcnow().isoformat() + "Z"}, to=sid)

        @self.sio.on("conv_status.get")
        async def _on_conv_status_subscribe(sid, data):
            with bind_trace(request_id=_socket_event_request_id((data,))):
                return await self._handle_conv_status_subscribe(data, sid)

        attach_data_bus_socketio_handlers(self)

        @self.sio.on("data_bus.room.join")
        async def _on_data_bus_room_join(sid, data):
            socket_session = await self.sio.get_session(sid)
            if not transport_allowed(socket_session, DATA_BUS):
                return transport_refused()
            return await self._data_bus_rooms().join(sid=sid, socket_session=socket_session or {}, data=data)

        @self.sio.on("data_bus.room.send")
        async def _on_data_bus_room_send(sid, data):
            return await self._data_bus_rooms().send(sid=sid, data=data)

        @self.sio.on("data_bus.link.join")
        async def _on_data_bus_link_join(sid, data):
            socket_session = await self.sio.get_session(sid)
            return await self._data_bus_links().join(sid=sid, socket_session=socket_session or {}, data=data)

        @self.sio.on("data_bus.link.send")
        async def _on_data_bus_link_send(sid, data):
            return await self._data_bus_links().send(sid=sid, data=data)

        @self.sio.on("data_bus.link.check")
        async def _on_data_bus_link_check(sid, data):
            return await self._data_bus_links().check(sid=sid, data=data)

        @self.sio.on("data_bus.credential.renew")
        async def _on_data_bus_credential_renew(sid, data):
            return await self._credential_renewal().renew(sid, data)

        @self.sio.on(CONFIRM_EVENT)
        async def _on_connection_rights_confirmed(sid, data):
            sockets = getattr(self, "_right_sockets", None)
            if sockets is not None:
                sockets.confirm(sid, data)

    def _credential_renewal(self):
        renewal = getattr(self, "_card_credential_renewal", None)
        if renewal is None:
            from kdcube_ai_app.apps.chat.ingress.socketio.credential_renewal import CardCredentialRenewal

            renewal = self._card_credential_renewal = CardCredentialRenewal(self)
        return renewal

    def _data_bus_rooms(self):
        rooms = getattr(self, "_rooms", None)
        if rooms is None:
            from kdcube_ai_app.apps.chat.ingress.socketio.rooms import DataBusRoomIngress

            rooms = self._rooms = DataBusRoomIngress(self)
        return rooms

    def _data_bus_links(self):
        links = getattr(self, "_links", None)
        if links is None:
            from kdcube_ai_app.apps.chat.ingress.socketio.links import DataBusLinkIngress

            # The room ingress records which socket's credential is being renewed right now; links wait for that too.
            self._data_bus_rooms()
            links = self._links = DataBusLinkIngress(self)
        return links

    def _link_socket_ends(self):
        ends = getattr(self, "_link_ends", None)
        if ends is None:
            ends = self._link_ends = LinkSocketEnds(self.sio)
        return ends

    def _authority_changes(self):
        changes = getattr(self, "_changes", None)
        if changes is None:
            from kdcube_ai_app.apps.chat.ingress.socketio.authority_changes import AuthorityChanges

            changes = self._changes = AuthorityChanges(lambda: getattr(self.app.state, "redis_async", None))
        return changes

    def _card_pass_sockets(self):
        passes = getattr(self, "_card_passes", None)
        if passes is None:
            from kdcube_ai_app.apps.chat.ingress.socketio.card_passes import CardPasses

            passes = self._card_passes = CardPasses(self.sio, lambda: getattr(self.app.state, "redis_async", None))
        return passes

    def _access_changed_sockets(self):
        sockets = getattr(self, "_access_changed", None)
        if sockets is None:
            from kdcube_ai_app.apps.chat.ingress.socketio.authority_changes import AccessChangedSockets

            sockets = self._access_changed = AccessChangedSockets(self.sio, self._authority_changes())
        return sockets

    def _right_registration(self, sid: str, scope: Mapping[str, Any]):
        if scope.get("credential_kind") != "delegated_card":
            return {}
        config = get_settings().PLATFORM.SERVICE.SOCKETIO.connection_rights
        if not config.enabled:
            return {}
        sockets = getattr(self, "_right_sockets", None)
        if sockets is None:
            from kdcube_ai_app.apps.chat.ingress.socketio.connection_rights import ConnectionRightSockets

            sockets = self._right_sockets = ConnectionRightSockets(
                self.sio, lambda: getattr(self.app.state, "redis_async", None),
                confirm_within=config.confirm_within_seconds,
            )

        async def register(session):
            ready = await sockets.connected(
                sid, registration=session.registration_id, scope=(scope["tenant"], scope["project"]),
                bundle=scope["bundle_id"], card=scope["access_id"],
            )
            return config.max_client_silence_seconds if ready else None

        return {"on_registering": register}

    # ---------- Relay (pub/sub -> socket) ----------

    @exact_live_delivery_listener
    async def _on_pubsub_message(self, message: dict):
        """
        Relay events published by workers/processors to connected sockets.
        { event, data, target_sid?, session_id? }

        Every replica that holds a socket of the session is subscribed to its
        channel and receives the event itself, so each emits to its own sockets
        (ignore_queue) instead of sending it through Redis a second time.
        """
        if "room_binding" in message:
            # A Data Bus room: final delivery to one member socket held here, ordered per socket.
            self._data_bus_rooms().submit(message)
            return  # room envelopes never enter the legacy fan-out path
        if "link_binding" in message:
            await self._data_bus_links().deliver(message)
            return  # link envelopes never enter the legacy fan-out path
        if "delivery_binding" in message:
            if getattr(self, "_exact_delivery_stopped", False):
                logger.debug("[socketio.relay] exact_delivery_stopped")
                return
            from kdcube_ai_app.apps.chat.ingress.socketio.exact_delivery import ExactLiveDeliveryQueue

            queue = getattr(self, "_exact_live_delivery", None)
            if queue is None:
                queue = self._exact_live_delivery = ExactLiveDeliveryQueue(self)
            queue.submit(message)  # No authority await on the shared listener loop.
            return  # guarded messages never enter the legacy fan-out path
        try:
            event = message.get("event")
            data = message.get("data") or {}
            target_sid = message.get("target_sid")
            session_id = message.get("session_id")
            if not event:
                return
            log_level = _live_service_event_log_level(event, data)
            if target_sid:
                if log_level is not None:
                    logger.log(
                        log_level,
                        "[socketio.relay] emitting live service event type=%s target_sid=%s session_id=%s message_id=%s",
                        data.get("type"),
                        target_sid,
                        session_id,
                        (data.get("data") or {}).get("message_id") if isinstance(data.get("data"), dict) else None,
                    )
                await self.sio.emit(event, data, room=target_sid, ignore_queue=True)
            elif session_id:
                if log_level is not None:
                    logger.log(
                        log_level,
                        "[socketio.relay] broadcasting live service event type=%s session_id=%s message_id=%s",
                        data.get("type"),
                        session_id,
                        (data.get("data") or {}).get("message_id") if isinstance(data.get("data"), dict) else None,
                    )
                await self.sio.emit(event, data, room=session_id, ignore_queue=True)
        except Exception as e:
            logger.error("[chat relay] emit failed: %s", e)

    async def start(self):
        """
        Initialize WS relay. We no longer subscribe to a global channel here.
        Subscriptions are done lazily per-session in _ensure_session_subscription.
        """
        if self._listener_started or getattr(self, "_stopping", False) or not self.sio:
            return

        # Nothing to subscribe yet; just mark initialized.
        self._exact_delivery_stopped = False
        self._listener_started = True
        # This replica's Data Bus presence batches; each pass checks the
        # transient gate and the app property, so a stock deployment publishes nothing.
        redis = getattr(getattr(getattr(self, "app", None), "state", None), "redis_async", None)
        run_heard = getattr(getattr(self, "_live_leases", None), "run_heard", None)
        running = getattr(self, "_presence_heard_task", None)
        if redis is not None and callable(run_heard) and (running is None or running.done()):
            self._presence_heard_task = asyncio.create_task(run_heard(redis=redis))
        logger.info("Socket.IO chat handler initialized (dynamic session subscriptions enabled).")

    async def stop(self):
        """
        WS shutdown hook. We don't stop the shared Redis listener here, because
        SSE may still be using it. Global stop is handled by SSEHub.stop() / app shutdown.
        """
        # Fence lazy queue creation before the first await and throughout lease
        # teardown. A concurrent start must not reopen admission during stop.
        self._stopping = True
        self._exact_delivery_stopped = True
        self._listener_started = False
        try:
            exact = getattr(self, "_exact_live_delivery", None)
            if exact is not None:
                await exact.close()
                self._exact_live_delivery = None
            if getattr(self, "_links", None) is not None:
                self._links.stop()
            if getattr(self, "_access_changed", None) is not None:
                self._access_changed.stop()
            if getattr(self, "_right_sockets", None) is not None:
                await self._right_sockets.stop()
            if getattr(self, "_card_passes", None) is not None:
                self._card_passes.stop()
            if getattr(self, "_changes", None) is not None:
                self._changes.stop()
            heard, self._presence_heard_task = getattr(self, "_presence_heard_task", None), None
            if heard is not None:
                heard.cancel()
                await asyncio.gather(heard, return_exceptions=True)
            if getattr(self, "_live_leases", None) is not None:
                await self._live_leases.stop_all()
        finally:
            self._exact_live_delivery = None
            self._stopping = False
        logger.info("Socket.IO chat handler stopped")

    # ---------- CONNECT with GATING (restored) ----------

    def _origin_allowed(self, origin, environ):
        return socket_origin_allowed(origin, environ, self.allowed_origins)

    async def _handle_connect(self, sid, environ, auth):
        logger.info("WS connect attempt sid=%s", sid)

        origin = environ.get("HTTP_ORIGIN")
        if not self._origin_allowed(origin, environ):
            logger.warning("WS connect rejected: origin '%s' not allowed", origin)
            return False

        auth = auth or {}
        user_session_id = auth.get("user_session_id")
        federated_claims = None
        data_bus_scope = None
        federated_token = (
            auth.get("federated_token")
            or auth.get("federated_data_bus_token")
            or auth.get("data_bus_token")
        )
        delegated_bearer_token = auth.get("delegated_bearer_token")
        delegated_resource = str(auth.get("delegated_resource") or "").strip()

        # Build connect RequestContext from transport. This is used both by
        # ordinary platform sessions and by scoped federated Data Bus sessions.
        ctx = build_ws_connect_request_context(environ, auth)

        if delegated_bearer_token:
            if federated_token or user_session_id:
                logger.warning("WS connect rejected: ambiguous Data Bus credentials")
                return False
            tenant = str(auth.get("tenant") or "").strip()
            project = str(auth.get("project") or "").strip()
            bundle_id = str(auth.get("bundle_id") or "").strip()
            try:
                admission = await admit_delegated_data_bus_bearer(
                    app=self.app,
                    gateway_adapter=self.gateway_adapter,
                    tenant=tenant,
                    project=project,
                    bundle_id=bundle_id,
                    resource=delegated_resource,
                    bearer_token=str(delegated_bearer_token),
                    context=ctx,
                )
                session = admission.session
                data_bus_scope = admission.scope
                logger.info(
                    "WS delegated Card connect verified sid=%s tenant=%s project=%s bundle_id=%s session_id=%s card_id=%s resource=%s",
                    sid,
                    tenant,
                    project,
                    bundle_id,
                    session.session_id,
                    data_bus_scope.get("access_id"),
                    data_bus_scope.get("resource"),
                )
            except Exception as e:
                logger.warning(
                    "WS connect rejected: delegated Card admission failed: %s", e
                )
                return False
        elif federated_token:
            tenant = str(auth.get("tenant") or "").strip()
            project = str(auth.get("project") or "").strip()
            bundle_id = str(auth.get("bundle_id") or "").strip()
            if not tenant or not project or not bundle_id:
                logger.warning("WS connect rejected: federated token requires tenant/project/bundle_id")
                return False
            redis = getattr(getattr(self.app, "state", None), "redis_async", None)
            if redis is None:
                logger.warning("WS connect rejected: redis unavailable for federated token verification")
                return False
            try:
                verified = await verify_federated_data_bus_token(
                    token=str(federated_token),
                    tenant=tenant,
                    project=project,
                    bundle_id=bundle_id,
                    redis=redis,
                    session_manager=self.gateway_adapter.gateway.session_manager,
                    transports=TRANSPORTS,
                )
                session = verified.session
                federated_claims = verified.claims
                data_bus_scope = {
                    "schema": "kdcube.data_bus.federated_scope.v1",
                    "credential_kind": "derived_session",
                    "tenant": tenant,
                    "project": project,
                    "bundle_id": bundle_id,
                    "expires_at": int(federated_claims.get("exp") or 0),
                    "allowed_transports": list(federated_claims.get("allowed_transports") or ()),
                    "link_purposes": list(federated_claims.get("link_purposes") or ()),
                }
                logger.info(
                    "WS federated connect verified sid=%s tenant=%s project=%s bundle_id=%s session_id=%s user_id=%s user_type=%s",
                    sid,
                    tenant,
                    project,
                    bundle_id,
                    session.session_id,
                    session.user_id,
                    session.user_type.value if hasattr(session.user_type, "value") else session.user_type,
                )
            except FederatedTokenExpired as e:
                logger.warning("WS connect rejected: federated token expired: %s", e)
                raise ConnectionRefusedError(TOKEN_EXPIRED) from None
            except FederatedTokenError as e:
                logger.warning("WS connect rejected: federated token invalid: %s", e)
                raise ConnectionRefusedError("federated_token_invalid") from None
            except Exception as e:
                logger.error("WS connect failed during federated token verification: %s", e)
                raise ConnectionRefusedError("federated_token_unavailable") from None

            if user_session_id and user_session_id != session.session_id:
                logger.warning("WS connect rejected: federated token session mismatch")
                return False
        else:
            if not user_session_id:
                logger.warning("WS connect rejected: missing user_session_id")
                return False

            # 1) load base session
            try:
                session = await self.gateway_adapter.gateway.session_manager.get_session_by_id(user_session_id)
                if not session:
                    logger.warning("WS connect rejected: unknown session_id=%s", user_session_id)
                    return False
            except Exception as e:
                logger.error("WS connect failed to load session %s: %s", user_session_id, e)
                return False

            # 1b) the id alone proves nothing: follow it only for the caller this
            # connection's own credentials prove, resolved as for an HTTP request
            try:
                caller = await resolve_socket_caller_session(
                    gateway_adapter=self.gateway_adapter, environ=environ, auth=auth,
                )
            except Exception as e:
                logger.warning("WS connect rejected: caller credentials did not resolve: %s", e)
                return False
            owned = owned_stream_session(requested=session, caller=caller)
            if owned is None:
                logger.warning("WS connect rejected: session %s does not belong to the caller", user_session_id)
                return False
            session = owned

            # 2) extract tokens from Socket.IO auth payload (fallback to cookies)
            bearer_token, id_token = resolve_socket_auth_tokens(auth, environ)

            # 3) upgrade session if tokens present (mirrors SSE)
            try:
                session = await upgrade_session_from_tokens(
                    session=session,
                    ctx=ctx,
                    bearer_token=bearer_token,
                    id_token=id_token,
                    gateway_adapter=self.gateway_adapter,
                    chat_comm=self._comm,
                    stream_id=sid,
                )
            except AuthenticationError:
                # upgrade_session_from_tokens already emitted an error
                return False
            except Exception as e:
                logger.error("WS session upgrade failed: %s", e)
                return False

        # 5) optional policy gate for anonymous
        if os.environ.get("CHAT_WS_REJECT_ANONYMOUS", "0") == "1":
            ok = await _reject_anonymous(endpoint="/socket.io/connect", session=session, sid=sid, chat_comm=self._comm)
            if ok is False:
                return False

        # # 6) gateway protections
        # gw_res = await run_gateway_checks(
        #     gateway_adapter=self.gateway_adapter,
        #     session=session,
        #     context=ctx,
        #     endpoint="/socket.io/connect",
        # )
        # if gw_res.kind != "ok":
        #     mapped = map_gateway_error(gw_res)
        #     try:
        #         await self.sio.emit("chat_error", {
        #             "error": mapped["message"],
        #             "retry_after": mapped.get("retry_after"),
        #             "timestamp": datetime.utcnow().isoformat() + "Z",
        #         }, to=sid)
        #     finally:
        #         return False

        # 7) save socket session metadata (store ctx too!)
        acquired_session_id = None
        live_session = None
        try:
            tenant = auth.get("tenant")
            project = auth.get("project")
            client_role = str(auth.get("client_role") or "user").strip() or "user"
            socket_meta = {
                "user_session": session.serialize_to_dict(),
                "request_context": request_context_storage_record(
                    ctx,
                    include_network_identity=True,
                ),
                "authenticated": session.user_type.value != "anonymous",
                "project": project,
                "tenant": tenant,
                "client_role": client_role,
                "conversation_id": auth.get("conversation_id"),
                "turn_id": auth.get("turn_id"),
                "bundle_id": auth.get("bundle_id"),
                "federated_claims": federated_claims,
                "data_bus_scope": data_bus_scope,
                # The connect Origin, kept for Data Bus room membership (an exact allowlist, never "*").
                "origin": str(environ.get("HTTP_ORIGIN") or ""),
            }

            await self.sio.save_session(sid, socket_meta)

            # join room for *current* session (could be upgraded). A connection for links alone stays out of it, so it
            # hears nothing the session's other windows are told.
            link_only = is_link_scope(data_bus_scope)
            if not link_only:
                await self.sio.enter_room(sid, session.session_id)

            # track sid → session_id and ensure Redis subscription
            self._sid_to_session_id[sid] = session.session_id
            self._sid_to_tenant_project[sid] = {"tenant": tenant, "project": project}
            traffic = getattr(self.app.state, "person_traffic", None)
            if traffic is not None and session.user_type.value != "anonymous":
                # A delegated Card's socket counts for the person who granted the Card.
                granted = data_bus_scope.get("grantor_user_id") if isinstance(data_bus_scope, Mapping) else None
                delegated = isinstance(data_bus_scope, Mapping) and data_bus_scope.get("credential_kind") == "delegated_card"
                traffic.connected(sid, self.sio.manager.eio_sid_from_sid(sid, "/"), tenant or get_settings().TENANT,
                                  project or get_settings().PROJECT, granted or session.user_id, delegated=delegated)
            await self._comm.acquire_session_channel(
                session.session_id,
                callback=self._on_pubsub_message,
                tenant=tenant,
                project=project,
            )
            acquired_session_id = session.session_id

            # Presence means this socket can actually receive a push. Publish
            # the routing index only after its room and Redis subscription are
            # ready, otherwise a concurrent event can be reported as delivered
            # while it has nowhere to fan out.
            if link_only:
                # Not a live route of the application: nothing is sent to it but the messages of its links.
                self._link_socket_ends().started(sid, expires_at=data_bus_scope["expires_at"])
            elif isinstance(data_bus_scope, Mapping):
                principal = str(
                    getattr(session, "rate_limit_subject", None)
                    or session.user_id
                    or ""
                ).strip()
                expires_at = int(data_bus_scope.get("expires_at") or 0)
                if not principal or expires_at <= 0:
                    raise ValueError("federated Data Bus session is missing principal or expiry")
                leases = self._data_bus_leases()
                registry = DataBusLiveSessionRegistry(
                    getattr(self.app.state, "redis_async", None),
                    lease_seconds=leases.lease_seconds,
                )
                live_session = await registry.register(
                    tenant=str(tenant or ""),
                    project=str(project or ""),
                    bundle_id=str(auth.get("bundle_id") or ""),
                    principal=principal,
                    session_id=session.session_id,
                    socket_id=sid,
                    expires_at=expires_at,
                    authorization_scope=data_bus_scope,
                    **self._right_registration(sid, data_bus_scope),
                )
                await leases.start(
                    registry=registry, session=live_session, tenant=str(tenant or ""),
                    project=str(project or ""), bundle_id=str(auth.get("bundle_id") or ""),
                )
                socket_meta["data_bus_registration_id"] = live_session.registration_id
                await self.sio.save_session(sid, socket_meta)
                if data_bus_scope.get("credential_kind") == "delegated_card":
                    try:
                        await self._card_pass_sockets().connected(sid, data_bus_scope=data_bus_scope)
                    except Exception:  # noqa: BLE001 - without a pass its commands are checked on the Card
                        logger.warning("WS Card pass not issued sid=%s", sid, exc_info=True)

            capabilities = []
            rights_greeting = {}
            if isinstance(data_bus_scope, Mapping) and data_bus_scope.get("credential_kind") == "delegated_card":
                capabilities.append("data_bus.credential_renew.v1")
                if live_session.connection_rights:
                    if not self._right_sockets.capable(sid):
                        raise RuntimeError("Connection-right reader became unavailable during admission")
                    capabilities.append(CAPABILITY)
                    silence = get_settings().PLATFORM.SERVICE.SOCKETIO.connection_rights.max_client_silence_seconds
                    rights_greeting = {"connection_rights": {"client_silence_seconds": min(40, max(1, silence - 5)),
                                                            "max_client_silence_seconds": silence}}
            await self.sio.emit("session_info", {
                "session_id": session.session_id,
                "user_type": session.user_type.value,
                "user_id": session.user_id,
                "username": session.username,
                "project": project,
                "tenant": tenant,
                "client_role": client_role,
                "capabilities": capabilities,
                **rights_greeting,
                "connected_at": datetime.utcnow().isoformat() + "Z"
            }, to=sid)

            if isinstance(data_bus_scope, Mapping):
                self._access_changed_sockets().connected(
                    sid, tenant=str(tenant or ""), project=str(project or ""), data_bus_scope=data_bus_scope)
            logger.info("WS connected: sid=%s -> room=%s role=%s", sid, session.session_id, client_role)
            return True

        except Exception as e:
            logger.error("WS connect finalization failed: %s", e)
            if live_session is not None and live_session.connection_rights:
                # This handler still owns the acquired session channel.
                self._sid_to_session_id.pop(sid, None)
                await close_rights_transport(self.sio, sid)
            if getattr(self, "_right_sockets", None) is not None:
                self._right_sockets.disconnected(sid)
            if getattr(self, "_card_passes", None) is not None:
                self._card_passes.disconnected(sid)
            if getattr(self, "_link_ends", None) is not None:
                self._link_ends.stopped(sid)
            if getattr(self, "_live_leases", None) is not None:
                await self._live_leases.stop(sid)
            if isinstance(data_bus_scope, Mapping) and live_session is not None:
                redis = getattr(getattr(self.app, "state", None), "redis_async", None)
                if redis is not None:
                    try:
                        await DataBusLiveSessionRegistry(redis).unregister(
                            socket_id=sid, registration_id=live_session.registration_id,
                        )
                    except Exception:
                        logger.warning(
                            "Failed to roll back live Data Bus socket sid=%s",
                            sid,
                            exc_info=True,
                        )
            if acquired_session_id:
                try:
                    await self._comm.release_session_channel(
                        acquired_session_id,
                        tenant=tenant,
                        project=project,
                    )
                except Exception:
                    logger.warning(
                        "Failed to release Data Bus session channel session_id=%s",
                        acquired_session_id,
                        exc_info=True,
                    )
            self._sid_to_session_id.pop(sid, None)
            self._sid_to_tenant_project.pop(sid, None)
            if getattr(self.app.state, "person_traffic", None) is not None:
                self.app.state.person_traffic.disconnected(sid)
            return False

    async def _handle_disconnect(self, sid):
        logger.info("Chat client disconnected: %s", sid)
        leases = getattr(self, "_live_leases", None)
        session = leases.session(sid) if leases is not None else None
        if session is not None and session.connection_rights:
            await close_rights_transport(self.sio, sid)
        if getattr(self, "_right_sockets", None) is not None:
            self._right_sockets.disconnected(sid)
        traffic = getattr(getattr(self.app, "state", None), "person_traffic", None)
        if traffic is not None:
            traffic.disconnected(sid)
        if getattr(self, "_rooms", None) is not None:
            await self._rooms.disconnect_owner_clients(sid)
        if getattr(self, "_link_ends", None) is not None:
            self._link_ends.stopped(sid)
        if getattr(self, "_links", None) is not None:
            await self._links.disconnected(sid)
        if getattr(self, "_access_changed", None) is not None:
            self._access_changed.disconnected(sid)
        if getattr(self, "_card_passes", None) is not None:
            self._card_passes.disconnected(sid)
        registration_id = None
        if getattr(self, "_live_leases", None) is not None:
            registration_id = self._live_leases.registration_id(sid)
            await self._live_leases.stop(sid)
        redis = getattr(getattr(self.app, "state", None), "redis_async", None)
        if redis is not None:
            try:
                await DataBusLiveSessionRegistry(redis).unregister(
                    socket_id=sid, registration_id=registration_id,
                )
            except Exception as error:
                from kdcube_ai_app.infra.metrics.pool_stats import redis_pool_stats

                stats = redis_pool_stats(redis) or {}
                logger.warning(
                    "Failed to unregister live Data Bus socket error_type=%s pool_max=%s in_use=%s available=%s",
                    type(error).__name__, stats.get("max_connections"),
                    stats.get("in_use"), stats.get("available"),
                )
        session_id = self._sid_to_session_id.pop(sid, None)
        if session_id:
            tenant_project = self._sid_to_tenant_project.pop(sid, None) or {}
            try:
                await self._comm.release_session_channel(
                    session_id, tenant=tenant_project.get("tenant"),
                    project=tenant_project.get("project"),
                )
            except Exception as error:
                from kdcube_ai_app.infra.metrics.pool_stats import redis_pool_stats

                stats = redis_pool_stats(redis) or {}
                logger.warning(
                    "Socket disconnect relay cleanup failed error_type=%s pool_max=%s in_use=%s available=%s",
                    type(error).__name__, stats.get("max_connections"),
                    stats.get("in_use"), stats.get("available"),
                )


    # ---------- CHAT MESSAGE with GATING (restored) ----------

    async def _handle_chat_message(self, sid, *args):
        if not args:
            logger.info("chat_message with no args")
            return {"ok": False, "error": "No data provided"}

        data = args[0]
        if not isinstance(data, dict):
            return {
                "ok": False,
                "status": 400,
                "error_type": "invalid_chat_message_payload",
                "error": 'chat_message payload must be an object with top-level "external_events"',
            }
        if "message" in data:
            return {
                "ok": False,
                "status": 400,
                "error_type": "invalid_chat_message_payload",
                "error": 'chat_message no longer accepts nested "message"; send top-level external_events[]',
            }
        message_data = data
        logger.info(
            "chat_message sid=%s events=%s...",
            sid,
            len((message_data or {}).get("external_events") or []),
        )

        try:
            socket_session = await self.sio.get_session(sid)
            if not transport_allowed(socket_session, CHAT):
                return transport_refused()
            ctx_data = (socket_session or {}).get("request_context")

            user_session_data = (socket_session or {}).get("user_session", {})

            # Rebuild lightweight UserSession
            session = UserSession(
                session_id=user_session_data.get("session_id", "unknown"),
                user_type=UserType(user_session_data.get("user_type", "anonymous")),
                fingerprint=user_session_data.get("fingerprint", "unknown"),
                user_id=user_session_data.get("user_id"),
                username=user_session_data.get("username"),
                email=user_session_data.get("email"),
                roles=user_session_data.get("roles", []),
                permissions=user_session_data.get("permissions", []),
                timezone=user_session_data.get("timezone", "unknown"),
                identity_authority=user_session_data.get("identity_authority") or None,
            )
            update_trace(user_id=session.user_id, session_id=session.session_id)

            # rebuild ctx if we stored it on connect; else fallback
            if ctx_data:
                context = RequestContext(**ctx_data)
            else:
                context = build_ws_chat_request_context()

            # An anonymous message is refused here by default, as over SSE.
            # Separate from the connect gate: a visitor may still open the socket.
            if os.environ.get("CHAT_WS_REJECT_ANONYMOUS_MESSAGE", "1") == "1":
                ok = await _reject_anonymous(endpoint="/socket.io/chat", session=session, sid=sid, chat_comm=self._comm)
                if ok is False:
                    return {
                        "ok": False,
                        "status": 401,
                        "error_type": "anonymous_not_allowed",
                        "error": "Anonymous sessions are not allowed for /socket.io/chat",
                    }
            gw_res = await run_gateway_checks(
                gateway_adapter=self.gateway_adapter,
                session=session,
                context=context,
                endpoint="/socket.io/chat",
            )
            if gw_res.kind != "ok":
                mapped = map_gateway_error(gw_res)
                svc = ServiceCtx(request_id=request_id_or_new(), user=session.user_id)
                conv = ConversationCtx(
                    session_id=session.session_id,
                    conversation_id=message_data.get("conversation_id") or session.session_id,
                    turn_id=new_turn_id(),
                )
                await self._comm.emit_error(
                    svc,
                    conv,
                    error=mapped["message"],
                    target_sid=sid,
                    session_id=session.session_id,
                )
                return {
                    "ok": False,
                    "status": mapped["status"],
                    "error_type": mapped["error_type"],
                    "error": mapped["message"],
                    "retry_after": mapped.get("retry_after"),
                }

            # ---------- attachments (Socket.IO → RawAttachment) ----------
            max_mb = getattr(self, "max_upload_mb", 20)
            attachments_meta = external_event_attachment_payloads((message_data or {}).get("external_events") or [])
            raw_attachments: List[RawAttachment] = []

            for idx, f in enumerate(attachments_meta):
                mime = f.get("mime", "application/octet-stream")
                name = f.get("filename") or f.get("name") or "file"
                raw = args[1 + idx] if len(args) > 1 + idx else None
                if raw and isinstance(raw, (bytes, bytearray, memoryview)):
                    raw_bytes = bytes(raw)
                    raw_attachments.append(
                        RawAttachment(
                            content=raw_bytes,
                            name=name,
                            mime=mime,
                            meta={},  # you can pass f itself here if you want to merge custom meta
                        )
                    )

            turn_id = new_turn_id()
            message_data["turn_id"] = turn_id
            try:
                conversation_id, conversation_created = await resolve_ingress_conversation_id(
                    app=self.app,
                    session=session,
                    message_data=message_data,
                )
            except HTTPException as exc:
                svc = ServiceCtx(request_id=request_id_or_new(), user=session.user_id)
                conv = ConversationCtx(
                    session_id=session.session_id,
                    conversation_id=str(message_data.get("conversation_id") or "unknown"),
                    turn_id=turn_id,
                )
                error_message = _http_exception_message(exc)
                await self._comm.emit_error(
                    svc,
                    conv,
                    error=error_message,
                    target_sid=sid,
                    session_id=session.session_id,
                )
                return {
                    "ok": False,
                    "status": exc.status_code,
                    "error": error_message,
                    "conversation_id": message_data.get("conversation_id"),
                }

            payload = message_data.get("payload")
            if not isinstance(payload, dict):
                payload = {}
            message_data["payload"] = payload
            text = external_events_text((message_data or {}).get("external_events") or [])

            # ---------- delegate to core business logic ----------
            ingress_cfg = IngressConfig(
                transport="socket",
                entrypoint="/socket.io/chat",
                component="chat.socket",
                instance_id=self.instance_id,
                stream_id=sid,
                metadata={
                    "socket_id": sid,
                    "entrypoint": "/socket.io/chat",
                },
            )

            result = await process_chat_message(
                app=self.app,
                chat_queue_manager=self.chat_queue_manager,
                chat_comm=self._comm,
                session=session,
                request_context=context,
                message_data=message_data,
                message_text=text,
                raw_attachments=raw_attachments,
                ingress=ingress_cfg,
            )

            if not result.ok:
                # process_chat_message already emitted proper conv_status + error
                # For WS we don't need to raise; just return.
                logger.warning(
                    "chat_message rejected sid=%s error_type=%s error=%s",
                    sid,
                    result.error_type,
                    result.error,
                )
                return {
                    "ok": False,
                    "status": result.http_status or 400,
                    "error_type": result.error_type,
                    "error": result.error,
                    "reason": result.reason,
                    "retry_after": result.retry_after,
                    "queue_stats": result.queue_stats,
                    "conversation_id": result.conversation_id or conversation_id,
                }

            return {
                "ok": True,
                "status": result.reason or "processing_started",
                "task_id": result.task_id,
                "session_id": result.session_id,
                "conversation_id": result.conversation_id,
                "turn_id": result.turn_id,
                "active_turn_id": result.active_turn_id,
                "target_turn_id": result.target_turn_id,
                "queued_turn_id": result.queued_turn_id,
                "event_id": result.event_id,
                "external_event_sequence": result.external_event_sequence,
                "live_owner_detected": result.live_owner_detected,
                "conversation_created": conversation_created,
                "user_type": result.user_type,
                "is_continuation": bool(result.is_continuation),
                "message": (
                    "Continuation accepted; available to the active conversation owner"
                    if result.is_continuation
                    else "External event recorded"
                    if result.reason == "external_event_recorded"
                    else "Queued; streaming via Socket.IO"
                ),
            }

        except Exception as e:
            logger.exception("chat_message error: %s", e)
            try:
                svc = ServiceCtx(request_id=request_id_or_new())
                conv = ConversationCtx(
                    session_id="unknown",
                    conversation_id="unknown",
                    turn_id=new_turn_id(),
                )
                await self._comm.emit_error(
                    svc,
                    conv,
                    error=str(e),
                    target_sid=sid,
                )
            except Exception:
                pass

    # ---------- subscr ----------
    async def _handle_conv_status_subscribe(self, data, sid):
        socket_session = await self.sio.get_session(sid)
        if not transport_allowed(socket_session, CHAT):
            return transport_refused()
        user_session = (socket_session or {}).get("user_session", {})

        session = UserSession(
            session_id=user_session.get("session_id", "unknown"),
            user_type=UserType(user_session.get("user_type", "anonymous")),
            fingerprint=user_session.get("fingerprint", "unknown"),
            user_id=user_session.get("user_id"),
            username=user_session.get("username"),
            email=user_session.get("email"),
            roles=user_session.get("roles", []),
            permissions=user_session.get("permissions", []),
            timezone=user_session.get("timezone", "Europe/Berlin"),
            identity_authority=user_session.get("identity_authority") or None,
        )
        update_trace(user_id=session.user_id, session_id=session.session_id)

        conv_id = (data or {}).get("conversation_id") or session.session_id
        bundle_id = (data or {}).get("bundle_id")

        tenant_project = self._sid_to_tenant_project.get(sid) or {}
        status = await get_conversation_status(
            app=self.app,
            chat_comm=self._comm,
            session=session,
            bundle_id=bundle_id,
            conversation_id=conv_id,
            stream_id=sid,
            tenant=tenant_project.get("tenant"),
            project=tenant_project.get("project"),
        )
        # We don't send a separate WS ACK; conv_status event itself is enough.
        return status


    # ---------- ASGI app ----------

    def get_asgi_app(self):
        return socketio.ASGIApp(self.sio) if self.sio else None


def create_socketio_chat_handler(
    app,
    gateway_adapter,
    chat_queue_manager,
    allowed_origins,
    instance_id,
    redis_url,
    chat_comm: ChatRelayCommunicator,
):
    return SocketIOChatHandler(
        app=app,
        gateway_adapter=gateway_adapter,
        chat_queue_manager=chat_queue_manager,
        allowed_origins=allowed_origins,
        instance_id=instance_id,
        redis_url=redis_url,
    )
