# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

from __future__ import annotations

import dataclasses
import asyncio
import inspect
import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Mapping, Optional
from kdcube_ai_app.apps.utils.private_errors import ERRORS_LOGGED
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.timing import Phase, Outcome, observe


DATA_BUS_INGRESS_SCHEMA = "kdcube.data_bus.ingress.v1"
DATA_BUS_MESSAGE_SCHEMA = "kdcube.data_bus.message.v1"
DATA_BUS_RESULT_SCHEMA = "kdcube.data_bus.result.v1"
# The presence batch each ingress replica publishes on an opted-in app's live channel; the proc transient lane
# hands it to the app's transient handler for this subject.
DATA_BUS_PRESENCE_HEARD_SCHEMA = "kdcube.data_bus.presence_heard.v1"
DATA_BUS_PRESENCE_HEARD_SUBJECT = "data_bus.presence.heard"

DATA_BUS_ORDERING_PARALLEL = "parallel"
DATA_BUS_ORDERING_SERIAL_PER_PARTITION = "serial_per_partition"
DATA_BUS_ORDERINGS = frozenset({
    DATA_BUS_ORDERING_PARALLEL,
    DATA_BUS_ORDERING_SERIAL_PER_PARTITION,
})

DATA_BUS_PARTITION_NONE = "none"
DATA_BUS_PARTITION_OBJECT_REF = "object_ref"
DATA_BUS_PARTITIONS = frozenset({
    DATA_BUS_PARTITION_NONE,
    DATA_BUS_PARTITION_OBJECT_REF,
})

DATA_BUS_IDEMPOTENCY_OPTIONAL = "optional"
DATA_BUS_IDEMPOTENCY_REQUIRED = "required"
DATA_BUS_IDEMPOTENCY = frozenset({
    DATA_BUS_IDEMPOTENCY_OPTIONAL,
    DATA_BUS_IDEMPOTENCY_REQUIRED,
})

# How a handler's messages travel. "durable" is the stream (result record, retry, DLQ); "transient" is the
# app's live Pub/Sub channel: at most once, stored nowhere. Only subjects the app lists in its
# data_bus.transient_subjects property may be transient (see data_bus_transient_config).
DATA_BUS_DELIVERY_DURABLE = "durable"
DATA_BUS_DELIVERY_TRANSIENT = "transient"
DATA_BUS_DELIVERY_MODES = (DATA_BUS_DELIVERY_DURABLE, DATA_BUS_DELIVERY_TRANSIENT)

# Who admits a message: the worker before the handler runs, or the handler itself with ctx.admit().
DATA_BUS_ADMISSION_WORKER = "worker"
DATA_BUS_ADMISSION_HANDLER = "handler"
DATA_BUS_ADMISSION_MODES = (DATA_BUS_ADMISSION_WORKER, DATA_BUS_ADMISSION_HANDLER)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def now_ms() -> int:
    return int(time.time() * 1000)


def timestamp_message_id(prefix: str = "dbmsg") -> str:
    ns = time.time_ns()
    seconds, nanos = divmod(ns, 1_000_000_000)
    current = datetime.fromtimestamp(seconds, tz=timezone.utc)
    safe_prefix = "".join(ch if ch.isalnum() or ch in {"_", "-"} else "_" for ch in str(prefix or "").strip())
    safe_prefix = safe_prefix.strip("_-") or "dbmsg"
    return f"{safe_prefix}_{current:%Y-%m-%d-%H-%M-%S}-{nanos:09d}"


def ensure_json_object(value: Any, *, field_name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, Mapping):
        return dict(value)
    raise TypeError(f"{field_name} must be a JSON object")


def ensure_json_serializable(value: Any, *, field_name: str) -> Any:
    try:
        json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise TypeError(f"{field_name} must be JSON-serializable") from exc
    return value


def normalize_subject(value: Any) -> str:
    subject = str(value or "").strip()
    if not subject:
        raise ValueError("Data Bus message subject is required")
    return subject


def normalize_optional_string(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def data_bus_stream_key(*, tenant: str, project: str, bundle_id: str, kind: str = "messages") -> str:
    return f"kdcube:data-bus:{tenant}:{project}:{bundle_id}:{kind}"


def data_bus_live_channel(*, tenant: str, project: str, bundle_id: str) -> str:
    """The app's Pub/Sub channel for signals that are not stored (transient messages, presence batches)."""
    return f"kdcube:data-bus:{tenant}:{project}:{bundle_id}:live"


def data_bus_live_run_key(*, tenant: str, project: str, bundle_id: str, message_id: str) -> str:
    """The short-lived marker that lets exactly one proc replica run a transient message (SET NX EX)."""
    return f"kdcube:data-bus:{tenant}:{project}:{bundle_id}:live-run:{message_id}"


def data_bus_group_name(*, tenant: str, project: str, bundle_id: str) -> str:
    return f"kdcube:data-bus:{tenant}:{project}:{bundle_id}:handlers"


@dataclass(frozen=True)
class DataBusHandlerSpec:
    method_name: str
    subject: str
    operation_id: str = ""
    operation_id_explicit: bool = False
    partition_by: str = DATA_BUS_PARTITION_NONE
    ordering: str = DATA_BUS_ORDERING_PARALLEL
    idempotency: str = DATA_BUS_IDEMPOTENCY_OPTIONAL
    user_types: tuple[str, ...] = ()
    roles: tuple[str, ...] = ()
    # How many of this handler's messages one application worker runs at once (opt-in; 1 keeps the serial loop).
    max_concurrency: int = 1
    # "durable" (the stream) or "transient" (the live channel, at most once, stored nowhere).
    delivery: str = DATA_BUS_DELIVERY_DURABLE
    # "worker" (before the handler runs) or "handler" (the handler calls ctx.admit(); see handler_admission).
    admission: str = DATA_BUS_ADMISSION_WORKER
    # What the platform does with the text of this method's errors (kdcube_ai_app.apps.utils.private_errors).
    errors: str = ERRORS_LOGGED


DATA_BUS_MAX_CONCURRENCY_LIMIT = 64
# The application property that sets its handlers' time limit (the operator: "then lets have the bus timeout
# configureable per app"); without it DATA_BUS_HANDLER_TIMEOUT_SECONDS applies.
DATA_BUS_HANDLER_TIMEOUT_PROPERTY = "data_bus.handler_timeout_seconds"
DATA_BUS_HANDLER_TIMEOUT_LIMIT_SECONDS = 24 * 3600


def validate_handler_runtime_values(*, max_concurrency: Any = 1) -> int:
    """A handler's max_concurrency, checked: an integer from 1 to 64."""

    if isinstance(max_concurrency, bool) or not isinstance(max_concurrency, int):
        raise ValueError("max_concurrency must be an integer")
    if not 1 <= max_concurrency <= DATA_BUS_MAX_CONCURRENCY_LIMIT:
        raise ValueError(f"max_concurrency must be between 1 and {DATA_BUS_MAX_CONCURRENCY_LIMIT}")
    return max_concurrency


def application_handler_timeout(value: Any) -> float | None:
    """The application's handler timeout from its property: seconds above 0 and at most a day, else None.

    A number or a numeric string (descriptor values arrive as text). None means the platform default applies; the
    caller logs a value it could not use.
    """

    if value is None or isinstance(value, bool):
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    if not 0 < seconds <= DATA_BUS_HANDLER_TIMEOUT_LIMIT_SECONDS:
        return None
    return seconds


@dataclass(frozen=True)
class DataBusMessage:
    message_id: str
    tenant: str
    project: str
    bundle_id: str
    subject: str
    object_ref: str | None = None
    idempotency_key: str | None = None
    actor: dict[str, Any] = field(default_factory=dict)
    payload: dict[str, Any] = field(default_factory=dict)
    reply: dict[str, Any] | None = None
    trace: dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=utc_now_iso)
    schema: str = DATA_BUS_MESSAGE_SCHEMA

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "DataBusMessage":
        data = dict(value or {})
        return cls(
            schema=str(data.get("schema") or DATA_BUS_MESSAGE_SCHEMA),
            message_id=str(data.get("message_id") or timestamp_message_id()),
            tenant=str(data.get("tenant") or ""),
            project=str(data.get("project") or ""),
            bundle_id=str(data.get("bundle_id") or ""),
            subject=normalize_subject(data.get("subject")),
            object_ref=normalize_optional_string(data.get("object_ref")),
            idempotency_key=normalize_optional_string(data.get("idempotency_key")),
            actor=ensure_json_object(data.get("actor"), field_name="actor"),
            payload=ensure_json_object(data.get("payload"), field_name="payload"),
            reply=(
                ensure_json_object(data.get("reply"), field_name="reply")
                if data.get("reply") is not None
                else None
            ),
            trace=ensure_json_object(data.get("trace"), field_name="trace"),
            created_at=str(data.get("created_at") or utc_now_iso()),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "message_id": self.message_id,
            "tenant": self.tenant,
            "project": self.project,
            "bundle_id": self.bundle_id,
            "subject": self.subject,
            "object_ref": self.object_ref,
            "idempotency_key": self.idempotency_key,
            "actor": dict(self.actor or {}),
            "payload": dict(self.payload or {}),
            "reply": dict(self.reply or {}) if self.reply is not None else None,
            "trace": dict(self.trace or {}),
            "created_at": self.created_at,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True)

    @classmethod
    def from_json(cls, value: str | bytes) -> "DataBusMessage":
        if isinstance(value, bytes):
            value = value.decode("utf-8")
        decoded = json.loads(value or "{}")
        if not isinstance(decoded, Mapping):
            raise ValueError("Data Bus stream json field must decode to an object")
        return cls.from_dict(decoded)


@dataclass(frozen=True)
class DataBusResult:
    message_id: str
    status: str = "ok"
    subject: str = ""
    object_ref: str | None = None
    data: dict[str, Any] = field(default_factory=dict)
    error: dict[str, Any] | None = None
    processed_at: str = field(default_factory=utc_now_iso)
    schema: str = DATA_BUS_RESULT_SCHEMA

    @classmethod
    def ok(cls, message: DataBusMessage, data: Mapping[str, Any] | None = None) -> "DataBusResult":
        return cls(
            message_id=message.message_id,
            status="ok",
            subject=message.subject,
            object_ref=message.object_ref,
            data=dict(data or {}),
        )

    @classmethod
    def conflict(cls, message: DataBusMessage, data: Mapping[str, Any] | None = None) -> "DataBusResult":
        return cls(
            message_id=message.message_id,
            status="conflict",
            subject=message.subject,
            object_ref=message.object_ref,
            data=dict(data or {}),
        )

    @classmethod
    def error_result(
        cls,
        message: DataBusMessage,
        *,
        code: str,
        message_text: str,
        details: Mapping[str, Any] | None = None,
        status: str = "error",
    ) -> "DataBusResult":
        return cls(
            message_id=message.message_id,
            status=status,
            subject=message.subject,
            object_ref=message.object_ref,
            error={
                "code": str(code or "error"),
                "message": str(message_text or "Data Bus handler failed"),
                "details": dict(details or {}),
            },
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "message_id": self.message_id,
            "status": self.status,
            "subject": self.subject,
            "object_ref": self.object_ref,
            "data": dict(self.data or {}),
            "error": dict(self.error or {}) if self.error is not None else None,
            "processed_at": self.processed_at,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True)


class DataBusReply:
    def __init__(
        self,
        *,
        message: DataBusMessage,
        comm: Any | None = None,
    ) -> None:
        self.message = message
        self.comm = comm
        self.sent_count = 0

    async def accepted(self, data: Mapping[str, Any] | None = None) -> None:
        await self.event("kdcube.data_bus.accepted", data=dict(data or {}), status="running", broadcast=True)

    async def ok(self, data: Mapping[str, Any] | None = None) -> None:
        await self.event("kdcube.data_bus.result", data=dict(data or {}), status="completed", broadcast=True)

    async def conflict(self, data: Mapping[str, Any] | None = None) -> None:
        await self.event("kdcube.data_bus.conflict", data=dict(data or {}), status="completed", broadcast=True)

    async def error(
        self,
        code: str,
        message: str,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        await self.event(
            "kdcube.data_bus.error",
            data={
                "code": str(code or "error"),
                "message": str(message or "Data Bus handler failed"),
                "details": dict(details or {}),
            },
            status="error",
            broadcast=True,
        )

    async def event(
        self,
        type: str,
        data: Mapping[str, Any] | None = None,
        *,
        status: str = "running",
        title: str | None = None,
        step: str = "data_bus",
        broadcast: bool = False,
    ) -> None:
        reply_outcome = {
            "kdcube.data_bus.accepted": Outcome.ACCEPTED,
            "kdcube.data_bus.result": Outcome.RESULT,
            "kdcube.data_bus.conflict": Outcome.CONFLICT,
            "kdcube.data_bus.error": Outcome.ERROR,
        }.get(type if isinstance(type, str) else "", Outcome.OTHER)
        observe(Phase.REPLY_START, reply_outcome, message_id=self.message.message_id)
        if self.comm is None:
            observe(Phase.REPLY_END, Outcome.NO_ROUTE, message_id=self.message.message_id)
            return
        payload = {
            "message_id": self.message.message_id,
            "subject": self.message.subject,
            "object_ref": self.message.object_ref,
            "data": dict(data or {}),
        }
        try:
            result = self.comm.service_event(
                type=str(type or "kdcube.data_bus.event"),
                step=step,
                status=status,
                title=title,
                data=payload,
                agent="data_bus",
                broadcast=broadcast,
                auto_markdown=False,  # the caller reads data; the readable text would carry it a second time
            )
            if inspect.isawaitable(result):
                await result
        except asyncio.CancelledError:
            observe(Phase.REPLY_END, Outcome.CANCELLED, message_id=self.message.message_id)
            raise
        except Exception:
            observe(Phase.REPLY_END, Outcome.FAILED, message_id=self.message.message_id)
            raise
        self.sent_count += 1
        observe(Phase.REPLY_END, reply_outcome, message_id=self.message.message_id)


@dataclass(frozen=True)
class DataBusContext:
    tenant: str
    project: str
    bundle_id: str
    actor: dict[str, Any]
    auth_context: Any | None
    bundle: Any
    comm: Any | None
    reply: DataBusReply
    stream_id: str | None = None
    consumer_name: str | None = None
    handler: DataBusHandlerSpec | None = None
    # Set only when the worker left its admission to this handler (handler_admission.LateAdmission).
    late_admission: Any | None = None

    @property
    def admits_late(self) -> bool:
        """True when the actor has no rights yet and this handler calls ``await ctx.admit()`` before it acts.
        False when the worker has admitted the message, as for every handler that declares nothing."""
        return self.late_admission is not None

    async def admit(self, *, operations: Iterable[str] | None = None) -> Any:
        """Read the sender's live Card now and admit the message: ``.actor`` with the fresh rights, or
        ``.rejection``, the finished result to return.

        Await it in the handler's own task, right before the act. It also gives the fresh rights to ``ctx.actor``,
        to the bound auth context and to calls from this handler to other applications. Nothing is kept: each call
        reads the Card again.

        ``operations`` names everything this act decides on, so that only those leave Redis. The actor's operation
        lists then hold those of them the Card has, and ``operations_asked`` beside them says which were asked: an
        operation that is not there is unknown, not refused. Without names the lists are whole.
        """
        if self.late_admission is None:
            raise RuntimeError("The worker has admitted this message; ask ctx.admits_late before ctx.admit()")
        return await self.late_admission(operations)


def coerce_data_bus_result(result: Any, message: DataBusMessage) -> DataBusResult:
    if isinstance(result, DataBusResult):
        return result
    if result is None:
        return DataBusResult.ok(message)
    if dataclasses.is_dataclass(result) and hasattr(result, "to_dict"):
        result = result.to_dict()
    if isinstance(result, Mapping):
        status = str(result.get("status") or "ok")
        data = result.get("data")
        error = result.get("error")
        return DataBusResult(
            message_id=str(result.get("message_id") or message.message_id),
            status=status,
            subject=str(result.get("subject") or message.subject),
            object_ref=normalize_optional_string(result.get("object_ref")) or message.object_ref,
            data=dict(data or {}) if isinstance(data, Mapping) else {},
            error=dict(error or {}) if isinstance(error, Mapping) else None,
            processed_at=str(result.get("processed_at") or utc_now_iso()),
        )
    return DataBusResult.ok(message, {"result": ensure_json_serializable(result, field_name="handler result")})


def validate_handler_delivery(delivery: Any) -> str:
    """A handler's delivery, checked exactly: "durable" or "transient". A typo is refused, never a fallback."""

    if not isinstance(delivery, str) or delivery not in DATA_BUS_DELIVERY_MODES:
        raise ValueError(f"Unsupported Data Bus delivery: {delivery!r}; expected one of {DATA_BUS_DELIVERY_MODES}")
    return delivery


def validate_handler_admission(*, admission: Any, delivery: str, is_async: bool = True) -> str:
    """Who admits the handler's messages, checked exactly. Only a durable async handler can admit itself."""

    if not isinstance(admission, str) or admission not in DATA_BUS_ADMISSION_MODES:
        raise ValueError(f"Unsupported Data Bus admission: {admission!r}; expected one of {DATA_BUS_ADMISSION_MODES}")
    if admission == DATA_BUS_ADMISSION_HANDLER and delivery != DATA_BUS_DELIVERY_DURABLE:
        raise ValueError("A transient Data Bus handler cannot use admission='handler'")
    if admission == DATA_BUS_ADMISSION_HANDLER and not is_async:
        raise ValueError("A Data Bus handler with admission='handler' must be an async method")
    return admission


def validate_handler_delivery_values(*, delivery: Any, ordering: str) -> str:
    """The delivery, checked against the ordering: a transient message is never retried, so it takes no partition
    lock; serial_per_partition stays a durable handler's option."""

    resolved = validate_handler_delivery(delivery)
    if resolved == DATA_BUS_DELIVERY_TRANSIENT and ordering == DATA_BUS_ORDERING_SERIAL_PER_PARTITION:
        raise ValueError("A transient Data Bus handler cannot use ordering='serial_per_partition'")
    return resolved


def validate_handler_spec_values(
    *,
    subject: str,
    partition_by: str,
    ordering: str,
    idempotency: str,
) -> tuple[str, str, str, str]:
    resolved_subject = normalize_subject(subject)
    resolved_partition_by = str(partition_by or DATA_BUS_PARTITION_NONE).strip()
    if resolved_partition_by not in DATA_BUS_PARTITIONS:
        raise ValueError(f"Unsupported Data Bus partition_by: {partition_by!r}")
    resolved_ordering = str(ordering or DATA_BUS_ORDERING_PARALLEL).strip()
    if resolved_ordering not in DATA_BUS_ORDERINGS:
        raise ValueError(f"Unsupported Data Bus ordering: {ordering!r}")
    resolved_idempotency = str(idempotency or DATA_BUS_IDEMPOTENCY_OPTIONAL).strip()
    if resolved_idempotency not in DATA_BUS_IDEMPOTENCY:
        raise ValueError(f"Unsupported Data Bus idempotency: {idempotency!r}")
    if (
        resolved_ordering == DATA_BUS_ORDERING_SERIAL_PER_PARTITION
        and resolved_partition_by == DATA_BUS_PARTITION_NONE
    ):
        raise ValueError("serial_per_partition requires a partition_by value")
    return resolved_subject, resolved_partition_by, resolved_ordering, resolved_idempotency


def tuple_str(values: Any) -> tuple[str, ...]:
    return tuple(str(item).strip() for item in (values or ()) if str(item).strip())


HandlerCallable = Callable[[DataBusContext, DataBusMessage], Any]
