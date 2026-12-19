# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A Data Bus handler that admits its message itself, once, right before it acts.

Normally the worker admits a message before its handler runs: it reads the sender's live delegated Card, writes the
fresh rights onto the actor and refuses what the Card no longer covers. A handler that waits first (for a work slot,
for example) and must decide on the Card as it is when it acts would then read the Card a second time.

Such a handler declares ``@data_bus_handler(..., admission="handler")`` and its application lists the subject in the
property ``data_bus.handler_admitted_subjects``. Only when both are present, and only for a sender with a Card, the
worker leaves its own admission out. The handler runs with an actor that has no rights (``actor_before_admission``)
and calls ``await ctx.admit()``: the worker's whole admission, at that moment. Nothing is kept: a second call reads
the Card again, and each run of the handler starts without rights.

Every other case is admitted by the worker, as before. Taking the subject out of the property brings that back.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Iterable, Mapping

from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.actor_compaction import BINDING_INPUTS
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.types import (
    DATA_BUS_ADMISSION_HANDLER,
    DATA_BUS_ADMISSION_WORKER,
    DataBusResult,
)

# The application property that lists the subjects whose handlers admit their messages themselves.
HANDLER_ADMITTED_SUBJECTS_PROPERTY = "data_bus.handler_admitted_subjects"

# The codes proc logs when a declared subject stays admitted by the worker.
HANDLER_ADMITTED_SUBJECTS_INVALID = "handler_admitted_subjects_invalid"              # not a list of subjects
HANDLER_ADMITTED_SUBJECT_WITHOUT_HANDLER = "handler_admitted_subject_without_handler"  # listed, no such handler
HANDLER_ADMITTED_SUBJECT_NOT_DECLARED = "handler_admitted_subject_not_declared"      # listed, the handler does not

# The refusal a caller gets when such a handler answers with success and never admitted the message.
HANDLER_NOT_ADMITTED = "handler_not_admitted"

# Who sent the message. Roles, permissions, grants and operations are not among them, nor is any other key.
_SENDER_KEYS = ("user_id", "session_id", "username", "email", "fingerprint", "timezone", "utc_offset_min",
                "principal_kind", "principal_id", "delegate_identity", "source_bundle_id", "source_agent_id")
_SENDER_AUTHORITY_KEYS = ("delegated_resource", "client_id", "grantor_user_id", "delegate_identity")


def handler_admitted_subjects(props: Mapping[str, Any] | None) -> frozenset[str]:
    """The subjects listed in ``data_bus.handler_admitted_subjects``; ``ValueError`` when it is not such a list."""
    data = props.get("data_bus") if isinstance(props, Mapping) else None
    raw = data.get("handler_admitted_subjects") if isinstance(data, Mapping) else None
    if raw is None:
        return frozenset()
    if not isinstance(raw, (list, tuple)) or any(not isinstance(item, str) or not item.strip() for item in raw):
        raise ValueError(f"{HANDLER_ADMITTED_SUBJECTS_PROPERTY} must be a list of non-empty subjects")
    return frozenset(item.strip() for item in raw)


def resolve_handler_admission(
        handler_specs: Iterable[Any],
        props: Mapping[str, Any] | None,
) -> tuple[frozenset[str], tuple[tuple[str, str], ...]]:
    """The subjects whose handlers admit themselves, and ``(code, subject)`` for each listed one that does not.

    Active means declared in the code and listed in the property. Everything else stays with the worker.
    """
    try:
        listed = handler_admitted_subjects(props)
    except ValueError:
        return frozenset(), ((HANDLER_ADMITTED_SUBJECTS_INVALID, HANDLER_ADMITTED_SUBJECTS_PROPERTY),)
    by_subject = {str(getattr(spec, "subject", "")): spec for spec in handler_specs}
    active: set[str] = set()
    problems: list[tuple[str, str]] = []
    for subject in sorted(listed):
        spec = by_subject.get(subject)
        if spec is None:
            problems.append((HANDLER_ADMITTED_SUBJECT_WITHOUT_HANDLER, subject))
        elif getattr(spec, "admission", DATA_BUS_ADMISSION_WORKER) != DATA_BUS_ADMISSION_HANDLER:
            problems.append((HANDLER_ADMITTED_SUBJECT_NOT_DECLARED, subject))
        else:
            active.add(subject)
    return frozenset(active), tuple(problems)


def actor_before_admission(actor: Mapping[str, Any] | None) -> dict[str, Any]:
    """Who sent the message, without any right: the sender's ids and the Card's binding, nothing else."""
    source = dict(actor or {})
    authority = source.get("identity_authority")
    authority = authority if isinstance(authority, Mapping) else {}
    sender_authority = {key: authority[key] for key in _SENDER_AUTHORITY_KEYS if key in authority}
    binding = authority.get("delegated_card_binding")
    if isinstance(binding, Mapping):
        sender_authority["delegated_card_binding"] = {key: binding[key] for key in BINDING_INPUTS if key in binding}
    return {
        **{key: source[key] for key in _SENDER_KEYS if key in source},
        "user_type": "anonymous",
        "roles": [],
        "permissions": [],
        "identity_authority": sender_authority,
    }


def _operation_names(operations: Iterable[str]) -> tuple[str, ...]:
    if isinstance(operations, (str, bytes)):
        raise TypeError("ctx.admit(operations=...) takes a list of operation names")
    names = tuple(operations)
    if any(not isinstance(name, str) or not name.strip() for name in names):
        raise ValueError("ctx.admit(operations=...) takes non-empty operation names")
    return tuple(dict.fromkeys(name.strip() for name in names))


@dataclass(frozen=True)
class DataBusAdmission:
    """The answer of ``ctx.admit()``: the admitted actor, or the finished result the handler returns instead."""

    actor: dict[str, Any]
    rejection: DataBusResult | None = None


class LateAdmission:
    """The admission one run of one handler makes itself; ``admitted`` is the outcome of its latest call."""

    def __init__(
        self,
        *,
        sender: dict[str, Any],
        admit: Callable[[tuple[str, ...] | None], Awaitable[tuple[dict[str, Any] | None, DataBusResult | None]]],
        apply: Callable[[dict[str, Any]], None],
    ) -> None:
        self._sender = sender
        self._admit = admit
        self._apply = apply
        self.admitted = False

    async def __call__(self, operations: Iterable[str] | None = None) -> DataBusAdmission:
        # An earlier answer never outlives the next question: without its own success this call leaves no rights.
        self.admitted = False
        self._apply(dict(self._sender))
        actor, rejection = await self._admit(None if operations is None else _operation_names(operations))
        if rejection is not None or actor is None:
            return DataBusAdmission(actor=dict(self._sender), rejection=rejection)
        self._apply(actor)
        self.admitted = True
        return DataBusAdmission(actor=dict(actor))


__all__ = [
    "DataBusAdmission",
    "HANDLER_ADMITTED_SUBJECTS_INVALID",
    "HANDLER_ADMITTED_SUBJECTS_PROPERTY",
    "HANDLER_ADMITTED_SUBJECT_NOT_DECLARED",
    "HANDLER_ADMITTED_SUBJECT_WITHOUT_HANDLER",
    "HANDLER_NOT_ADMITTED",
    "LateAdmission",
    "actor_before_admission",
    "handler_admitted_subjects",
    "resolve_handler_admission",
]
