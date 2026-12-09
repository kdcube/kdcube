# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The transient Data Bus lane gate of one service, read from its descriptor.

``platform.services.<component>.service.data_bus_transient`` holds ``enabled``
(default off) and ``max_bytes``. Nothing on the transient lane (Data Bus
presence batches included) is published until a descriptor turns the gate on
for that service. There is no environment fallback. The transient lane itself
owns and extends this module; ``config_scopes`` re-exports the class for the
service settings.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

DEFAULT_TRANSIENT_MAX_BYTES = 64 * 1024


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
