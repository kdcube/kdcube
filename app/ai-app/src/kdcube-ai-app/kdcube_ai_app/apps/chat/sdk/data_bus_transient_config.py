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
handlers ``@data_bus_handler(..., delivery="transient")``. The two must agree:
``check_transient_declaration`` is what proc runs when it loads the
application, and ingress reads the same property to route a client publish.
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
TRANSIENT_SUBJECTS_INVALID = "transient_subjects_invalid"  # the application property is malformed
TRANSIENT_PUBLISH_FAILED = "transient_publish_failed"      # Redis did not take the PUBLISH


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


def check_transient_declaration(handler_specs: Iterable[Any], props: Mapping[str, Any] | None) -> frozenset[str]:
    """Check that the property and the handlers' ``delivery`` agree; return the transient subjects.

    Refused (``ValueError``): a malformed property, a listed subject whose handler is durable or missing, and a
    transient handler the property does not list.
    """
    listed = transient_subjects(props)
    by_subject = {str(getattr(spec, "subject", "")): spec for spec in handler_specs}
    for subject in sorted(listed):
        spec = by_subject.get(subject)
        if spec is None:
            raise ValueError(f"{TRANSIENT_SUBJECTS_PROPERTY} lists {subject!r}, which has no Data Bus handler")
        if getattr(spec, "delivery", "durable") != "transient":
            raise ValueError(f"{TRANSIENT_SUBJECTS_PROPERTY} lists {subject!r}, whose handler is durable")
    for subject, spec in sorted(by_subject.items()):
        if getattr(spec, "delivery", "durable") == "transient" and subject not in listed:
            raise ValueError(f"The transient handler for {subject!r} is not listed in {TRANSIENT_SUBJECTS_PROPERTY}")
    return listed
