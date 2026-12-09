# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The transient Data Bus lane: its per-service gate and the application's declaration.

``platform.services.<component>.service.data_bus_transient`` holds ``enabled``
(default off) and ``max_bytes``. Nothing on the transient lane (client
transient publishes and Data Bus presence batches) is published or consumed
until a descriptor turns the gate on for that service. There is no environment
fallback. ``config_scopes`` re-exports the class for the service settings.

An application declares its transient subjects with the application property
``data_bus.transient_subjects`` (a list of subjects) and marks each of their
handlers ``@data_bus_handler(..., delivery="transient")``. Proc runs
``resolve_transient_declaration`` when it loads the application: only the
subjects declared in both places are active on the transient lane, and a
mismatch leaves just those subjects inactive (never the application's durable
handlers). Ingress reads the same property to route a client publish.
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping

from pydantic import BaseModel, ConfigDict, Field

DEFAULT_TRANSIENT_MAX_BYTES = 64 * 1024

# The application property that lists the subjects delivered on the transient lane.
TRANSIENT_SUBJECTS_PROPERTY = "data_bus.transient_subjects"

# How long the per-message run marker lives: one proc replica runs a transient message, the others skip it while
# the marker exists. A message id reused within this window is dropped.
TRANSIENT_DEDUPE_SECONDS = 60

# The refusal codes ingress answers for a transient subject (ack ``rejected[].error_type``).
TRANSIENT_DISABLED = "transient_disabled"                  # the ingress gate is off
TRANSIENT_NO_SUBSCRIBER = "transient_no_subscriber"        # PUBLISH reached no proc replica: the message is lost
TRANSIENT_TOO_LARGE = "transient_too_large"                # the payload is over max_bytes
TRANSIENT_PUBLISH_FAILED = "transient_publish_failed"      # Redis did not take the PUBLISH

# The codes proc logs when it leaves a transient subject inactive at load (the durable handlers keep running).
TRANSIENT_SUBJECTS_INVALID = "transient_subjects_invalid"            # the property is not a list of subjects
TRANSIENT_SUBJECT_WITHOUT_HANDLER = "transient_subject_without_handler"  # listed, but no handler: ignored
TRANSIENT_SUBJECT_HANDLER_DURABLE = "transient_subject_handler_durable"  # listed, but its handler is durable: ignored
TRANSIENT_HANDLER_NOT_LISTED = "transient_handler_not_listed"        # transient handler the property omits: idle
TRANSIENT_PROPS_UNAVAILABLE = "transient_props_unavailable"          # the props could not be read: all idle


class DataBusTransientConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    enabled: bool = Field(default=False, strict=True)
    max_bytes: int = Field(default=DEFAULT_TRANSIENT_MAX_BYTES, gt=0, strict=True)

    @classmethod
    def from_descriptor(cls, path: str):
        # Read through config_scopes at call time: one descriptor reader for every service setting.
        from kdcube_ai_app.apps.chat.sdk import config_scopes

        value = config_scopes._load_assembly_plain(path)
        return cls.model_validate({} if value is None else value)


def transient_gate() -> DataBusTransientConfig:
    """This service's transient gate, from its descriptor (the cached settings)."""
    from kdcube_ai_app.apps.chat.sdk.config import get_settings

    return get_settings().PLATFORM.SERVICE.DATA_BUS_TRANSIENT


def transient_subjects(props: Mapping[str, Any] | None) -> frozenset[str]:
    """The subjects an application lists in ``data_bus.transient_subjects``; empty when it lists none.

    The value must be a list of non-empty subject strings. Anything else raises ``ValueError``: a malformed
    declaration is never read as "no transient subjects", which would store what the application meant not to.
    """
    data = (props or {}).get("data_bus") if isinstance(props, Mapping) else None
    if not isinstance(data, Mapping) or data.get("transient_subjects") is None:
        return frozenset()
    raw = data.get("transient_subjects")
    if not isinstance(raw, (list, tuple)):
        raise ValueError(f"{TRANSIENT_SUBJECTS_PROPERTY} must be a list of subjects")
    subjects: set[str] = set()
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{TRANSIENT_SUBJECTS_PROPERTY} must list non-empty subject strings")
        subjects.add(item.strip())
    return frozenset(subjects)


def resolve_transient_declaration(
        handler_specs: Iterable[Any],
        props: Mapping[str, Any] | None,
) -> tuple[frozenset[str], tuple[tuple[str, str], ...]]:
    """The subjects active on the transient lane, and why any other declared one is not.

    Active means listed in ``data_bus.transient_subjects`` **and** handled by a ``delivery="transient"`` handler.
    Every other case is reported as ``(code, subject)`` and stays inactive: a listed subject whose handler is
    missing or durable is ignored, a transient handler the property omits is not subscribed, a malformed property
    or unreadable props (``props is None``) leave every transient handler idle. Nothing here stops a durable
    handler.
    """
    specs = list(handler_specs)
    declared = sorted(str(getattr(spec, "subject", "")) for spec in specs
                      if getattr(spec, "delivery", "durable") == "transient")
    if props is None:
        return frozenset(), tuple((TRANSIENT_PROPS_UNAVAILABLE, subject) for subject in declared)
    try:
        listed = transient_subjects(props)
    except ValueError:
        return frozenset(), ((TRANSIENT_SUBJECTS_INVALID, TRANSIENT_SUBJECTS_PROPERTY),)
    by_subject = {str(getattr(spec, "subject", "")): spec for spec in specs}
    problems: list[tuple[str, str]] = []
    for subject in sorted(listed):
        spec = by_subject.get(subject)
        if spec is None:
            problems.append((TRANSIENT_SUBJECT_WITHOUT_HANDLER, subject))
        elif getattr(spec, "delivery", "durable") != "transient":
            problems.append((TRANSIENT_SUBJECT_HANDLER_DURABLE, subject))
    problems.extend((TRANSIENT_HANDLER_NOT_LISTED, subject) for subject in declared if subject not in listed)
    return frozenset(subject for subject in declared if subject in listed), tuple(problems)
