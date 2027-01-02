# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Live Data Bus session routing for bundle-scoped federated clients."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections import deque
import time
import uuid
from dataclasses import dataclass, replace
from typing import Any, Awaitable, Callable, Mapping

from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.exact_route import (
    DataBusExactRoute, DataBusExactRouteError, require_current_credential_session, exact_delivery_enabled,
)
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.exact_route_store import read_exact_record

from connection_hub.delegated_credentials.live_grant import (
    LiveGrantCardError,
    live_grants_for_resource,
    resolve_live_grant_for,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.serving import (
    delegated_card_store,
)
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.live_session_lease import (
    DEFAULT_TRANSPORT_LEASE_SECONDS,
    prune_mismatched_member,
    prune_missing_member,
    register_lease,
    register_rights_lease,
    release_lease,
    renew_credential_lease,
    renew_lease_deadline,
    routing_member,
)
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.connection_rights_store import MAX_RIGHTS_LEASE_SECONDS

LIVE_SESSION_SCHEMA = "kdcube.data_bus.live_session.v1"
LIVE_SESSION_INDEX_TTL_SECONDS = 3600
# Bounds for sessions_many: socket authority checks running at once, and
# principals or socket records per Redis pipeline.
LIVE_SESSION_BATCH_CONCURRENCY = 16
LIVE_SESSION_BATCH_CHUNK = 64
# Principals per MGET when reading "last seen" keys.
LAST_SEEN_BATCH_CHUNK = 64


def _principal_digest(principal: str) -> str:
    return hashlib.sha256(str(principal).encode("utf-8")).hexdigest()


def _scope_prefix(*, tenant: str, project: str, bundle_id: str) -> str:
    return f"kdcube:data-bus-live:{tenant}:{project}:{bundle_id}"


def seen_key(*, tenant: str, project: str, bundle_id: str, principal: str) -> str:
    """The principal's "last seen" key: unix seconds of its latest registration or renewal."""
    return (
        f"{_scope_prefix(tenant=tenant, project=project, bundle_id=bundle_id)}:"
        f"seen:{_principal_digest(principal)}"
    )


def _seen_seconds(raw: Any) -> int | None:
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", "replace")
    if raw is None or isinstance(raw, bool):
        return None
    try:
        return int(str(raw).strip())
    except ValueError:
        return None


def _configured_seen_ttl() -> int:
    from kdcube_ai_app.apps.chat.sdk.config import get_settings

    return get_settings().PLATFORM.SERVICE.DATA_BUS_PRESENCE.seen_ttl_seconds


@dataclass(frozen=True, slots=True)
class DataBusLiveSession:
    principal: str
    session_id: str
    socket_id: str
    expires_at: int
    registration_id: str = ""
    connection_rights: bool = False
    connection_rights_deadline: float | None = None


class DataBusLiveSessionRegistry:
    """Redis-backed routing index for currently connected federated sockets."""

    def __init__(
        self, redis: Any, *, lease_seconds: int = DEFAULT_TRANSPORT_LEASE_SECONDS,
        seen_ttl_seconds: int | None = None,
    ) -> None:
        if redis is None:
            raise ValueError("A Redis client is required for live Data Bus sessions.")
        self.redis = redis
        if lease_seconds <= 0:
            raise ValueError("A live transport lease must have a positive duration.")
        self.lease_seconds = int(lease_seconds)
        if seen_ttl_seconds is not None and (type(seen_ttl_seconds) is not int or seen_ttl_seconds <= 0):
            raise ValueError("A last-seen TTL must be a positive integer.")
        # None: read the descriptor (data_bus_presence.seen_ttl_seconds) at each write.
        self._seen_ttl_seconds = seen_ttl_seconds

    @property
    def seen_ttl_seconds(self) -> int:
        if self._seen_ttl_seconds is not None:
            return self._seen_ttl_seconds
        return _configured_seen_ttl()

    @staticmethod
    def _index_key(*, tenant: str, project: str, bundle_id: str, principal: str) -> str:
        return (
            f"{_scope_prefix(tenant=tenant, project=project, bundle_id=bundle_id)}:"
            f"principal:{_principal_digest(principal)}"
        )

    @staticmethod
    def _socket_key(socket_id: str) -> str:
        return f"kdcube:data-bus-live:socket:{socket_id}"

    async def register(
        self,
        *,
        tenant: str,
        project: str,
        bundle_id: str,
        principal: str,
        session_id: str,
        socket_id: str,
        expires_at: int,
        authorization_scope: Mapping[str, Any] | None = None,
        on_registering: Callable[[DataBusLiveSession], Awaitable[int | None]] | None = None,
    ) -> DataBusLiveSession:
        expiry = int(expires_at)
        registration_id = str(uuid.uuid4())
        session = DataBusLiveSession(str(principal), str(session_id), str(socket_id), expiry, registration_id)
        record = {
            "schema": LIVE_SESSION_SCHEMA,
            "tenant": str(tenant),
            "project": str(project),
            "bundle_id": str(bundle_id),
            "principal": str(principal),
            "session_id": str(session_id),
            "socket_id": str(socket_id),
            "expires_at": expiry,
            "registration_id": registration_id,
        }
        authority = dict(authorization_scope or {})
        if str(authority.get("credential_kind") or "") == "delegated_card":
            record["authorization"] = {
                "credential_kind": "delegated_card",
                "access_id": str(authority.get("access_id") or ""),
                "resource": str(authority.get("resource") or ""),
                "client_id": str(authority.get("client_id") or ""),
                "grantor_user_id": str(authority.get("grantor_user_id") or ""),
                "delegate_identity": str(
                    authority.get("delegate_identity") or ""
                ),
            }
            if authority.get("credential_session_id"):
                record["authorization"]["credential_session_id"] = str(authority["credential_session_id"])
        member = routing_member(session_id=session_id, socket_id=socket_id)
        index_key = self._index_key(
            tenant=tenant,
            project=project,
            bundle_id=bundle_id,
            principal=principal,
        )
        # Install local routing before the shared lease makes the route visible.
        if on_registering is not None:
            silence = await on_registering(session)
            if silence is not None:
                record.update(connection_rights=True, connection_rights_silence=silence)
                deadline = await register_rights_lease(
                    self.redis, socket_key=self._socket_key(socket_id), index_key=index_key,
                    member=member, record=record, lease_seconds=self.lease_seconds,
                    index_ttl=LIVE_SESSION_INDEX_TTL_SECONDS,
                    seen_key=seen_key(tenant=tenant, project=project, bundle_id=bundle_id, principal=principal),
                    seen_ttl=self.seen_ttl_seconds,
                )
                return replace(session, connection_rights=True, connection_rights_deadline=deadline)
        await register_lease(
            self.redis, socket_key=self._socket_key(socket_id), index_key=index_key,
            member=member, record=record, now=int(time.time()), lease_seconds=self.lease_seconds,
            index_ttl=LIVE_SESSION_INDEX_TTL_SECONDS,
            seen_key=seen_key(tenant=tenant, project=project, bundle_id=bundle_id, principal=principal),
            seen_ttl=self.seen_ttl_seconds,
        )
        return session

    async def renew(
        self, *, tenant: str, project: str, bundle_id: str, session: DataBusLiveSession,
    ) -> bool:
        return bool(await self.renew_deadline(tenant=tenant, project=project, bundle_id=bundle_id, session=session))

    async def renew_deadline(
        self, *, tenant: str, project: str, bundle_id: str, session: DataBusLiveSession,
    ) -> float | None:
        seconds = min(self.lease_seconds, MAX_RIGHTS_LEASE_SECONDS) if session.connection_rights else self.lease_seconds
        return await renew_lease_deadline(
            self.redis, socket_key=self._socket_key(session.socket_id),
            index_key=self._index_key(tenant=tenant, project=project,
                                      bundle_id=bundle_id, principal=session.principal),
            member=routing_member(session_id=session.session_id, socket_id=session.socket_id),
            registration_id=session.registration_id, now=int(time.time()),
            lease_seconds=seconds, index_ttl=LIVE_SESSION_INDEX_TTL_SECONDS,
            seen_key=seen_key(tenant=tenant, project=project, bundle_id=bundle_id,
                              principal=session.principal),
            seen_ttl=self.seen_ttl_seconds,
        )

    async def renew_credential(
        self, *, tenant: str, project: str, bundle_id: str, session: DataBusLiveSession,
        expires_at: int, authorization: Mapping[str, Any],
    ) -> str | None:
        """Renew this registration's credential in place; None when applied, else the reason.

        The socket, routing member and registration id stay, so room bindings and
        exact routes keep naming the same registration. Only the credential's expiry
        and credential session move, and only while the old credential is still in
        force and the Card binding is unchanged; a refusal changes nothing.
        """
        return await renew_credential_lease(
            self.redis, socket_key=self._socket_key(session.socket_id),
            index_key=self._index_key(tenant=tenant, project=project,
                                      bundle_id=bundle_id, principal=session.principal),
            member=routing_member(session_id=session.session_id, socket_id=session.socket_id),
            registration_id=session.registration_id, now=int(time.time()),
            expires_at=int(expires_at), authorization=authorization,
            lease_seconds=self.lease_seconds, index_ttl=LIVE_SESSION_INDEX_TTL_SECONDS,
        )

    async def unregister(self, *, socket_id: str, registration_id: str | None = None) -> None:
        socket_key = self._socket_key(socket_id)
        raw = await self.redis.get(socket_key)
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8")
        if not raw:
            return
        try:
            record = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            return
        if not isinstance(record, Mapping):
            return
        if registration_id is not None and record.get("registration_id") != registration_id:
            return
        member = json.dumps(
            {
                "session_id": str(record.get("session_id") or ""),
                "socket_id": str(record.get("socket_id") or socket_id),
            },
            ensure_ascii=True,
            sort_keys=True,
            separators=(",", ":"),
        )
        index_key = self._index_key(
            tenant=str(record.get("tenant") or ""),
            project=str(record.get("project") or ""),
            bundle_id=str(record.get("bundle_id") or ""),
            principal=str(record.get("principal") or ""),
        )
        await release_lease(self.redis, socket_key=socket_key, index_key=index_key,
                            member=member, raw_record=raw, ended_registration=str(record.get("registration_id") or ""))

    async def sessions(
        self,
        *,
        tenant: str,
        project: str,
        bundle_id: str,
        principal: str,
        now: int | None = None,
    ) -> tuple[str, ...]:
        current = int(time.time() if now is None else now)
        index_key = self._index_key(
            tenant=tenant,
            project=project,
            bundle_id=bundle_id,
            principal=principal,
        )
        await self.redis.zremrangebyscore(index_key, "-inf", current)
        raw_members = await self.redis.zrangebyscore(index_key, current, "+inf")
        session_ids: set[str] = set()
        for raw in raw_members or ():
            if isinstance(raw, (bytes, bytearray)):
                raw = raw.decode("utf-8")
            try:
                member = json.loads(str(raw))
            except (TypeError, json.JSONDecodeError):
                continue
            if not isinstance(member, Mapping) or not member.get("session_id"):
                continue
            socket_id = str(member.get("socket_id") or "").strip()
            if not socket_id:
                continue
            if socket_id:
                socket_key = self._socket_key(socket_id)
                raw_record = await self.redis.get(socket_key)
                if not raw_record:
                    await prune_missing_member(self.redis, socket_key=socket_key,
                                               index_key=index_key, member=raw)
                    continue
                try:
                    record = json.loads(raw_record)
                except (TypeError, ValueError):
                    record = None
                expected = {"tenant": str(tenant), "project": str(project),
                            "bundle_id": str(bundle_id), "principal": str(principal),
                            "session_id": str(member["session_id"]), "socket_id": socket_id}
                if not isinstance(record, Mapping) or any(record.get(k) != v for k, v in expected.items()):
                    # A stale index must never route through a socket now bound
                    # to another principal or scope. Keep that other socket.
                    await prune_mismatched_member(self.redis, socket_key=socket_key,
                                                 index_key=index_key, member=raw,
                                                 raw_record=raw_record)
                    continue
                lease_expiry = record.get("lease_expires_at")
                credential_expiry = record.get("expires_at")
                if (record.get("schema") != LIVE_SESSION_SCHEMA
                        or not record.get("registration_id")
                        or record.get("connection_rights_closed_at") is not None
                        or type(lease_expiry) is not int
                        or type(credential_expiry) is not int
                        or lease_expiry <= current
                        or lease_expiry > credential_expiry):
                    # A pre-lease record cannot prove recent transport liveness.
                    # Exact-value removal preserves a concurrently renewed SID;
                    # successful reconnect installs a bounded registration.
                    if not record.get("connection_rights"):
                        await release_lease(self.redis, socket_key=socket_key, index_key=index_key,
                                            member=raw, raw_record=raw_record)
                    continue
                if record.get("connection_rights_refused"):
                    continue
                live = await self._live_authority(socket_id=socket_id, raw_record=raw_record)
                if live is False:
                    await release_lease(self.redis, socket_key=socket_key, index_key=index_key,
                                        member=raw, raw_record=raw_record)
                    continue
                if live is None:
                    # Authority lookup is unavailable. Keep the record for a
                    # later retry, but fail closed for this delivery.
                    continue
            session_ids.add(str(member["session_id"]))
        return tuple(sorted(session_ids))

    async def sessions_many(
        self,
        *,
        tenant: str,
        project: str,
        bundle_id: str,
        principals: Any,
        now: int | None = None,
        concurrency: int = LIVE_SESSION_BATCH_CONCURRENCY,
        chunk: int = LIVE_SESSION_BATCH_CHUNK,
    ) -> dict[str, tuple[str, ...]]:
        """``sessions()`` for several principals with fewer sequential round trips.

        The result equals calling ``sessions()`` per principal at one ``now``:
        the same prune and range per index, the same per-record branches and
        cleanup helpers, and each surviving socket's own live authority. The
        routing reads of up to ``chunk`` principals share one non-transactional
        pipeline; socket records are read ``chunk`` at a time with pipelined
        GETs (a wrong-type key raises, as GET does in ``sessions()``); at most
        ``concurrency`` authority checks run at once. Nothing is kept after the
        call. A routing or record read error propagates as it arises; among
        authority-phase failures the earliest (principal, socket) one is raised,
        unwrapped. No atomic snapshot across principals or Cards is implied.
        """

        if type(concurrency) is not int or concurrency <= 0:
            raise ValueError("concurrency must be a positive integer")
        if type(chunk) is not int or chunk <= 0:
            raise ValueError("chunk must be a positive integer")
        unique = list(dict.fromkeys(str(principal) for principal in principals))
        if not unique:
            return {}
        # One observation of now for every principal and socket of this call.
        current = int(time.time() if now is None else now)
        if not callable(getattr(self.redis, "pipeline", None)):
            # A client without pipelines takes the serial path, at the same now.
            return {
                principal: await self.sessions(
                    tenant=tenant, project=project, bundle_id=bundle_id,
                    principal=principal, now=current,
                )
                for principal in unique
            }
        found: dict[str, set[str]] = {principal: set() for principal in unique}
        for start in range(0, len(unique), chunk):
            group = unique[start:start + chunk]
            index_keys = [
                self._index_key(tenant=tenant, project=project, bundle_id=bundle_id, principal=principal)
                for principal in group
            ]
            pipe = self.redis.pipeline(transaction=False)
            for index_key in index_keys:
                pipe.zremrangebyscore(index_key, "-inf", current)
                pipe.zrangebyscore(index_key, current, "+inf")
            replies = await pipe.execute(raise_on_error=True)
            routes: list[tuple[str, str, Any, dict[str, Any], str]] = []
            for position, principal in enumerate(group):
                for raw in replies[2 * position + 1] or ():
                    if isinstance(raw, (bytes, bytearray)):
                        raw = raw.decode("utf-8")
                    try:
                        member = json.loads(str(raw))
                    except (TypeError, json.JSONDecodeError):
                        continue
                    if not isinstance(member, Mapping) or not member.get("session_id"):
                        continue
                    socket_id = str(member.get("socket_id") or "").strip()
                    if not socket_id:
                        continue
                    routes.append((principal, index_keys[position], raw, dict(member), socket_id))
            for record_start in range(0, len(routes), chunk):
                # Each chunk is read, checked and authorized inside its own
                # call, so no raw or parsed record of it outlives the chunk.
                await self._process_record_chunk(
                    routes[record_start:record_start + chunk], found,
                    tenant=tenant, project=project, bundle_id=bundle_id,
                    current=current, concurrency=concurrency,
                )
        return {principal: tuple(sorted(found[principal])) for principal in unique}

    async def _process_record_chunk(
        self, part: list, found: dict[str, set[str]], *, tenant: str, project: str,
        bundle_id: str, current: int, concurrency: int,
    ) -> None:
        """One chunk of routing members: GET their records, today's branches, then authority."""

        pipe = self.redis.pipeline(transaction=False)
        for _principal, _index_key, _raw, _member, socket_id in part:
            pipe.get(self._socket_key(socket_id))
        records = await pipe.execute(raise_on_error=True)
        qualifying = []
        for (principal, index_key, raw, member, socket_id), raw_record in zip(part, records):
            socket_key = self._socket_key(socket_id)
            if not raw_record:
                await prune_missing_member(self.redis, socket_key=socket_key,
                                           index_key=index_key, member=raw)
                continue
            try:
                record = json.loads(raw_record)
            except (TypeError, ValueError):
                record = None
            expected = {"tenant": str(tenant), "project": str(project),
                        "bundle_id": str(bundle_id), "principal": str(principal),
                        "session_id": str(member["session_id"]), "socket_id": socket_id}
            if not isinstance(record, Mapping) or any(record.get(k) != v for k, v in expected.items()):
                await prune_mismatched_member(self.redis, socket_key=socket_key,
                                             index_key=index_key, member=raw,
                                             raw_record=raw_record)
                continue
            lease_expiry = record.get("lease_expires_at")
            credential_expiry = record.get("expires_at")
            if (record.get("schema") != LIVE_SESSION_SCHEMA
                    or not record.get("registration_id")
                    or record.get("connection_rights_closed_at") is not None
                    or type(lease_expiry) is not int
                    or type(credential_expiry) is not int
                    or lease_expiry <= current
                    or lease_expiry > credential_expiry):
                if not record.get("connection_rights"):
                    await release_lease(self.redis, socket_key=socket_key, index_key=index_key,
                                        member=raw, raw_record=raw_record)
                continue
            if record.get("connection_rights_refused"):
                continue
            qualifying.append((principal, index_key, raw, str(member["session_id"]),
                               socket_id, raw_record))
        await self._authorize_routes(qualifying, found, concurrency=concurrency)

    async def _authorize_routes(self, routes: list, found: dict[str, set[str]], *, concurrency: int) -> None:
        """Each route's own live authority, at most ``concurrency`` at once, owned and drained.

        A worker whose own await is cancelled while this call is not records
        that cancellation as its failure: the TaskGroup treats a cancelled
        child as finished, so without the record the call would return a
        partial map in which the lost routes read as offline. After every
        worker has finished, the earliest recorded failure is raised as it
        is (an Exception or that CancelledError), never an ExceptionGroup and
        never a partial result. A cancellation of this call itself is the
        TaskGroup's: it cancels and drains the workers and propagates.
        """

        if not routes:
            return
        queue = deque(enumerate(routes))
        failures: list[tuple[int, BaseException]] = []

        async def work() -> None:
            while queue and not failures:
                position, (principal, index_key, raw, session_id, socket_id, raw_record) = queue.popleft()
                try:
                    live = await self._live_authority(socket_id=socket_id, raw_record=raw_record)
                    if live is False:
                        await release_lease(self.redis, socket_key=self._socket_key(socket_id),
                                            index_key=index_key, member=raw, raw_record=raw_record)
                        continue
                    if live is None:
                        # Authority unavailable: keep the route for a retry, exclude it now.
                        continue
                    found[principal].add(session_id)
                except Exception as exc:  # noqa: BLE001 - re-raised below, unwrapped
                    failures.append((position, exc))
                except asyncio.CancelledError as exc:
                    # Recorded, then re-raised so this child ends cancelled and
                    # stops; the remaining workers stop dispatching.
                    failures.append((position, exc))
                    raise

        async with asyncio.TaskGroup() as group:
            for _ in range(min(concurrency, len(routes))):
                group.create_task(work())
        if failures:
            raise min(failures, key=lambda failure: failure[0])[1]

    async def _live_authority(self, *, socket_id: str, raw_record: str | bytes | None = None) -> bool | None:
        raw = raw_record if raw_record is not None else await self.redis.get(self._socket_key(socket_id))
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8")
        if not raw:
            return False
        try:
            record = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            return False
        if not isinstance(record, Mapping):
            return False
        authorization = record.get("authorization")
        if not isinstance(authorization, Mapping):
            return True
        if str(authorization.get("credential_kind") or "") != "delegated_card":
            return True
        access_id = str(authorization.get("access_id") or "").strip()
        resource = str(authorization.get("resource") or "").strip()
        if not access_id or not resource:
            return False
        tenant = str(record.get("tenant") or "")
        project = str(record.get("project") or "")
        return await self._card_authority(
            tenant=tenant, project=project, access_id=access_id, resource=resource,
            client_id=str(authorization.get("client_id") or "").strip(),
            grantor=str(authorization.get("grantor_user_id") or "").strip(),
            delegate=str(authorization.get("delegate_identity") or "").strip(),
        )

    async def _card_authority(self, *, tenant: str, project: str, access_id: str, resource: str,
                              client_id: str, grantor: str, delegate: str) -> bool | None:
        try:
            # A record written before the grantor was kept resolves without
            # the store; a missing projection then reads as unknown, not
            # revoked.
            card = await resolve_live_grant_for(
                self.redis,
                operations=(),  # only whether the Card is valid and covers the resource
                tenant=tenant,
                project=project,
                access_id=access_id,
                expected_client_id=client_id,
                expected_grantor_subject=grantor,
                expected_delegate_subject=delegate,
                card_store=delegated_card_store(tenant=tenant, project=project),
            )
        except LiveGrantCardError:
            return None
        except Exception:
            return None
        if card is None:
            return False
        return live_grants_for_resource(card, resource) is not None

    async def validate_room_card_authority(self, route: DataBusExactRoute) -> None:
        """Check the grant's recorded Card without requiring a current transport socket."""
        if route.expires_at <= int(time.time()):
            raise DataBusExactRouteError("exact_credential_session_expired")
        live = await self._card_authority(
            tenant=route.tenant, project=route.project, access_id=route.access_id, resource=route.resource,
            client_id=route.client_id, grantor=route.grantor_user_id, delegate=route.delegate_identity,
        )
        if live is not True:
            raise DataBusExactRouteError("exact_card_authority_unavailable" if live is None
                                         else "exact_card_authority_refused")
        await require_current_credential_session(route)

    async def connected(self, **scope: Any) -> bool:
        return bool(await self.sessions(**scope))

    async def exact_route(
        self, *, tenant: str, project: str, bundle_id: str, principal: str,
        session_id: str, socket_id: str, registration_id: str,
    ) -> DataBusExactRoute:
        """Bind only coordinates captured by trusted ingress, never caller JSON."""
        route = await self._exact_record(
            tenant=tenant, project=project, bundle_id=bundle_id, principal=principal,
            session_id=session_id, socket_id=socket_id, registration_id=registration_id,
        )
        return await self.validate_exact(route, tenant=tenant, project=project,
                                         bundle_id=bundle_id, principal=principal)

    async def exact_route_for_message(self, message: Any) -> DataBusExactRoute:
        """Resolve a server-normalized DataBusMessage's authenticated reply route.

        Use inside an admitted handler. Application authorization and enrollment
        remain the handler's responsibility; constructing a message is no proof.
        """
        reply = message.reply or {}
        actor = message.actor or {}
        if (reply.get("transport") != "socketio"
                or actor.get("session_id") != reply.get("session_id")):
            raise DataBusExactRouteError("exact_ingress_binding_missing")
        return await self.exact_route(
            tenant=message.tenant, project=message.project, bundle_id=message.bundle_id,
            principal=actor.get("rate_limit_subject"), session_id=reply.get("session_id"),
            socket_id=reply.get("socket_id"), registration_id=reply.get("registration_id"),
        )

    async def _exact_record(
        self, *, tenant: str, project: str, bundle_id: str, principal: str,
        session_id: str, socket_id: str, registration_id: str,
    ) -> DataBusExactRoute:
        try:
            if not all(type(v) is str and v for v in (
                    tenant, project, bundle_id, principal, session_id, socket_id, registration_id)):
                raise DataBusExactRouteError("exact_registration_mismatch")
            index = self._index_key(tenant=tenant, project=project,
                                    bundle_id=bundle_id, principal=principal)
            member = routing_member(session_id=session_id, socket_id=socket_id)
            raw = await read_exact_record(
                self.redis, socket_key=self._socket_key(socket_id), index_key=index,
                registration_id=registration_id, member=member, now=int(time.time()),
            )
            record = json.loads(raw) if raw else {}
            expected = dict(tenant=tenant, project=project, bundle_id=bundle_id,
                            principal=principal, session_id=session_id,
                            socket_id=socket_id, registration_id=registration_id)
            if (not all(type(v) is str and v for v in expected.values())
                    or not isinstance(record, Mapping)
                    or record.get("schema") != LIVE_SESSION_SCHEMA
                    or any(record.get(k) != v for k, v in expected.items())):
                raise DataBusExactRouteError("exact_registration_mismatch")
            auth = record.get("authorization")
            if not isinstance(auth, Mapping) or auth.get("credential_kind") != "delegated_card":
                raise DataBusExactRouteError("exact_credential_binding_missing")
            route = DataBusExactRoute(
                **expected,
                # Absent when the Card was issued without a credential session.
                credential_session_id=auth.get("credential_session_id", ""),
                **{name: auth.get(name) for name in (
                    "access_id", "client_id", "resource",
                    "grantor_user_id", "delegate_identity")},
                expires_at=record.get("expires_at"),
                lease_expires_at=record.get("lease_expires_at"),
            )
            if record.get("lease_index_key") != index or record.get("lease_member") != member:
                raise DataBusExactRouteError("exact_registration_mismatch")
            now = int(time.time())
            if not now < route.lease_expires_at <= route.expires_at:
                raise DataBusExactRouteError("exact_transport_lease_expired")
            return route
        except DataBusExactRouteError:
            raise
        except (TypeError, ValueError, UnicodeError):
            raise DataBusExactRouteError("exact_route_invalid") from None
        except Exception:
            raise DataBusExactRouteError("exact_route_store_unavailable") from None

    async def exact_routes(
        self, *, tenant: str, project: str, bundle_id: str, principal: str,
    ) -> tuple[DataBusExactRoute, ...]:
        """The principal's live exact routes in this scope, newest lease first.

        For an application that must address a Card's own socket before that
        Card has sent anything (a room it opens for a person's request). Safe
        for the same reason as ``exact_route``: every coordinate comes from the
        records ingress wrote at registration, read through the principal's own
        lease index, never from caller JSON. A registration that fails its
        binding (replaced, lease ended, malformed, not a delegated Card) is
        skipped; a store failure raises ``exact_route_store_unavailable`` and is
        never an empty answer. Nothing is written. The Card's current authority
        is not checked here: ``validate_exact`` (which ``exact_route`` and the
        room's ``open`` run) does that on the route the caller picks.
        """
        now = int(time.time())
        index_key = self._index_key(tenant=tenant, project=project, bundle_id=bundle_id, principal=principal)
        try:
            raw_members = await self.redis.zrangebyscore(index_key, now, "+inf")
        except Exception:
            raise DataBusExactRouteError("exact_route_store_unavailable") from None
        routes: list[DataBusExactRoute] = []
        for raw in raw_members or ():
            try:
                member = json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw))
            except (TypeError, ValueError, UnicodeError):
                continue
            if not isinstance(member, Mapping):
                continue
            session_id, socket_id = member.get("session_id"), member.get("socket_id")
            if type(session_id) is not str or type(socket_id) is not str or not session_id or not socket_id:
                continue
            try:
                raw_record = await self.redis.get(self._socket_key(socket_id))
            except Exception:
                raise DataBusExactRouteError("exact_route_store_unavailable") from None
            try:
                record = json.loads(raw_record) if raw_record else None
            except (TypeError, ValueError, UnicodeError):
                record = None
            registration_id = record.get("registration_id") if isinstance(record, Mapping) else None
            if type(registration_id) is not str or not registration_id:
                continue
            try:
                routes.append(await self._exact_record(
                    tenant=tenant, project=project, bundle_id=bundle_id, principal=principal,
                    session_id=session_id, socket_id=socket_id, registration_id=registration_id))
            except DataBusExactRouteError as exc:
                if exc.code == "exact_route_store_unavailable":
                    raise
        return tuple(sorted(routes, key=lambda route: route.lease_expires_at, reverse=True))

    async def exact_registered(self, route: DataBusExactRoute) -> bool:
        """Whether the registration a route names is still live: its socket connected and its lease current.

        Reads only the registration, never the Card's authority (``validate_exact`` does both). False when the
        socket disconnected or its lease ran out; a store failure still raises.
        """
        if type(route) is not DataBusExactRoute:
            raise DataBusExactRouteError("exact_route_invalid")
        try:
            current = await self._exact_record(**{name: getattr(route, name) for name in (
                "tenant", "project", "bundle_id", "principal", "session_id", "socket_id", "registration_id")})
        except DataBusExactRouteError as exc:
            if exc.code in {"exact_registration_mismatch", "exact_transport_lease_expired"}:
                return False
            raise
        # A credential renewed in place keeps the registration live.
        return route.same_registration(current)

    async def registered_route(
        self, *, tenant: str, project: str, bundle_id: str, principal: str,
        session_id: str, socket_id: str, registration_id: str,
    ) -> DataBusExactRoute:
        """The registration's current route as ingress recorded it, without the Card's authority.

        For ingress's own in-place renewal, which checks the new
        credential itself and must name the binding it replaces even when the
        old credential session has just been retired. Never for delivery.
        """
        return await self._exact_record(
            tenant=tenant, project=project, bundle_id=bundle_id, principal=principal,
            session_id=session_id, socket_id=socket_id, registration_id=registration_id,
        )

    async def validate_exact(
        self, route: DataBusExactRoute, *, tenant: str, project: str,
        bundle_id: str, principal: str,
    ) -> DataBusExactRoute:
        """Recheck registration, lease, original session and current Card authority."""
        scope = {"tenant": tenant, "project": project, "bundle_id": bundle_id, "principal": principal}
        await self.current_exact_registration(route, **scope)
        live = await self._live_authority(socket_id=route.socket_id)
        if live is not True:
            raise DataBusExactRouteError("exact_card_authority_unavailable" if live is None
                                         else "exact_card_authority_refused")
        await require_current_credential_session(route)
        # A disconnect/reconnect or expiry during either authority await fences
        # this invocation, even when it kept the same principal/session/socket.
        return await self.current_exact_registration(route, **scope)

    async def current_exact_registration(
        self, route: DataBusExactRoute, *, tenant: str, project: str,
        bundle_id: str, principal: str,
    ) -> DataBusExactRoute:
        """The route as registered now, in this scope and with the same binding.

        Says nothing about the Card: whoever acts on the route runs ``validate_exact``.
        """
        if type(route) is not DataBusExactRoute:
            raise DataBusExactRouteError("exact_route_invalid")
        if (route.tenant, route.project, route.bundle_id, route.principal) != (
                tenant, project, bundle_id, principal):
            raise DataBusExactRouteError("exact_route_scope_mismatch")
        current = await self._exact_record(**{name: getattr(route, name) for name in (
            "tenant", "project", "bundle_id", "principal", "session_id", "socket_id", "registration_id")})
        if not route.same_binding(current):
            raise DataBusExactRouteError("exact_registration_mismatch")
        return current


class DataBusLiveSessionPublisher:
    """Send a compact service event to every live session for one principal."""

    def __init__(
        self,
        *,
        redis: Any,
        tenant: str,
        project: str,
        bundle_id: str,
        relay: Any | None = None,
        communicator_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.registry = DataBusLiveSessionRegistry(redis)
        self.tenant = str(tenant)
        self.project = str(project)
        self.bundle_id = str(bundle_id)
        if relay is None:
            # Import lazily: chat.emitters imports the Data Bus publisher while
            # the data_bus package itself exports this helper.
            from kdcube_ai_app.apps.chat.emitters import ChatRelayCommunicator

            relay = ChatRelayCommunicator()
        self.relay = relay
        self.communicator_factory = communicator_factory

    async def connected(self, principal: str) -> bool:
        return await self.registry.connected(
            tenant=self.tenant,
            project=self.project,
            bundle_id=self.bundle_id,
            principal=principal,
        )

    async def connected_many(self, principals: Any) -> dict[str, bool]:
        """``connected()`` for several principals through one ``sessions_many`` call."""

        sessions = await self.registry.sessions_many(
            tenant=self.tenant,
            project=self.project,
            bundle_id=self.bundle_id,
            principals=principals,
        )
        return {principal: bool(found) for principal, found in sessions.items()}

    async def last_seen_many(self, principals: Any, *, chunk: int = LAST_SEEN_BATCH_CHUNK) -> dict[str, int | None]:
        """Each principal's "last seen" unix seconds, or None when none is kept.

        The live-session registry writes the seen key with every registration
        and successful renewal; it expires ``data_bus_presence.seen_ttl_seconds``
        after the latest one. Reads take one MGET per ``chunk`` principals and
        no call at all for an empty list. This says when a principal was last
        heard, not that it is connected now (``connected_many`` says that).
        """

        if type(chunk) is not int or chunk <= 0:
            raise ValueError("chunk must be a positive integer")
        unique = list(dict.fromkeys(str(principal) for principal in principals))
        seen: dict[str, int | None] = {}
        for start in range(0, len(unique), chunk):
            group = unique[start:start + chunk]
            keys = [
                seen_key(tenant=self.tenant, project=self.project, bundle_id=self.bundle_id, principal=principal)
                for principal in group
            ]
            values = await self.registry.redis.mget(keys)
            for principal, raw in zip(group, values or ()):
                seen[principal] = _seen_seconds(raw)
            for principal in group:
                seen.setdefault(principal, None)
        return seen

    async def publish(
        self,
        *,
        principal: str,
        event_type: str,
        data: Mapping[str, Any],
        status: str = "running",
    ) -> int:
        sessions = await self.registry.sessions(
            tenant=self.tenant,
            project=self.project,
            bundle_id=self.bundle_id,
            principal=principal,
        )
        for session_id in sessions:
            communicator_factory = self.communicator_factory
            if communicator_factory is None:
                from kdcube_ai_app.apps.chat.emitters import ChatCommunicator

                communicator_factory = ChatCommunicator

            comm = communicator_factory(
                emitter=self.relay,
                tenant=self.tenant,
                project=self.project,
                user_id=principal,
                user_type="external",
                service={
                    "request_id": str(uuid.uuid4()),
                    "tenant": self.tenant,
                    "project": self.project,
                    "user": principal,
                    "bundle_id": self.bundle_id,
                },
                conversation={
                    "session_id": session_id,
                    "conversation_id": session_id,
                    "turn_id": None,
                },
                room=session_id,
            )
            await comm.service_event(
                type=event_type,
                step="data_bus.push",
                status=status,
                data=dict(data),
                agent="data_bus",
                auto_markdown=False,
                broadcast=True,
            )
        return len(sessions)

    async def publish_exact(
        self, *, route: DataBusExactRoute, event_type: str,
        data: Mapping[str, Any], status: str = "running",
    ) -> None:
        """Queue transient delivery to one current registration through Redis.

        Return means queued, not delivered. The replica holding the socket checks
        the Card, the session and the registration immediately before it emits;
        the Card is read there and not here, so a refused Card is dropped there.
        """
        if not exact_delivery_enabled():
            raise DataBusExactRouteError("exact_delivery_disabled")
        if type(route) is not DataBusExactRoute:
            raise DataBusExactRouteError("exact_route_invalid")
        try:
            payload = json.dumps(dict(data), allow_nan=False, ensure_ascii=True)
            if len(payload.encode("utf-8")) > 65536:
                raise ValueError()
            private_data = json.loads(payload)
        except Exception:
            raise DataBusExactRouteError("exact_payload_invalid") from None
        await require_current_credential_session(route)
        # Last, so a registration replaced during the session read is refused.
        current = await self.registry.current_exact_registration(
            route, tenant=self.tenant, project=self.project,
            bundle_id=self.bundle_id, principal=route.principal,
        )
        if not exact_delivery_enabled():
            raise DataBusExactRouteError("exact_delivery_disabled")
        factory = self.communicator_factory
        if factory is None:
            from kdcube_ai_app.apps.chat.emitters import ChatCommunicator

            factory = ChatCommunicator
        comm = factory(
            emitter=self.relay, tenant=self.tenant, project=self.project,
            user_id=current.principal, user_type="external",
            service={"request_id": str(uuid.uuid4()), "tenant": self.tenant,
                     "project": self.project, "user": current.principal,
                     "bundle_id": self.bundle_id},
            conversation={"session_id": current.session_id,
                          "conversation_id": current.session_id,
                          "socket_id": current.socket_id, "turn_id": None},
            room=current.session_id, target_sid=current.socket_id,
            delivery_binding=current.to_dict(),
        )
        try:
            await comm.service_event(type=event_type, step="data_bus.push", status=status,
                                     data=private_data, agent="data_bus",
                                     auto_markdown=False, broadcast=False)
        except Exception as exc:
            from kdcube_ai_app.infra.orchestration.app.communicator import NoExactDeliverySubscribers

            if isinstance(exc, NoExactDeliverySubscribers):
                raise DataBusExactRouteError("exact_delivery_no_subscribers") from None
            raise DataBusExactRouteError("exact_delivery_transport_unavailable") from None


__all__ = [
    "DataBusLiveSession",
    "DataBusLiveSessionPublisher",
    "DataBusLiveSessionRegistry",
    "LIVE_SESSION_SCHEMA",
    "LIVE_SESSION_INDEX_TTL_SECONDS",
]
