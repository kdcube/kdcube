# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Non-secret exact routing proof and current delegated-session admission.

Constructing a route is not authorization. Resolve it from authenticated ingress
coordinates, then validate it again on the socket-holding ingress replica.
"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass
from typing import Any, Mapping

EXACT_ROUTE_SCHEMA = "kdcube.data_bus.exact_route.v1"


def exact_delivery_enabled() -> bool:
    """Resolved service rollout gate; enable only after every ingress is upgraded."""
    # Keep config imports lazy: settings construction also loads SDK modules.
    from kdcube_ai_app.apps.chat.sdk.config import get_settings

    return get_settings().PLATFORM.SERVICE.DATA_BUS_EXACT_DELIVERY_ENABLED is True


class DataBusExactRouteError(RuntimeError):
    """A bounded reason safe for errors and logs; never includes input values."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class DataBusExactRoute:
    tenant: str
    project: str
    bundle_id: str
    principal: str
    session_id: str
    socket_id: str
    registration_id: str
    credential_session_id: str
    access_id: str
    client_id: str
    resource: str
    grantor_user_id: str
    delegate_identity: str
    expires_at: int
    lease_expires_at: int

    def __post_init__(self) -> None:
        for name in self.__dataclass_fields__:
            value = getattr(self, name)
            if name in {"expires_at", "lease_expires_at"}:
                if type(value) is not int or value <= 0:
                    raise DataBusExactRouteError("exact_route_invalid")
            elif name == "credential_session_id" and value == "":
                # A Card issued without a credential session (Connection Hub's
                # standard Card issuance): its authority is the live Card,
                # which validate_exact re-checks; see
                # require_current_credential_session.
                continue
            elif (type(value) is not str or not value or value != value.strip()
                  or len(value) > 2048 or any(ord(char) < 32 for char in value)):
                raise DataBusExactRouteError("exact_route_invalid")
        if self.principal != f"card:{self.access_id}":
            raise DataBusExactRouteError("exact_route_principal_mismatch")

    def to_dict(self) -> dict[str, Any]:
        return {"schema": EXACT_ROUTE_SCHEMA, **asdict(self)}

    @classmethod
    def from_mapping(cls, value: Any) -> DataBusExactRoute:
        if not isinstance(value, Mapping) or value.get("schema") != EXACT_ROUTE_SCHEMA:
            raise DataBusExactRouteError("exact_route_invalid")
        if set(value) != {"schema", *cls.__dataclass_fields__}:
            raise DataBusExactRouteError("exact_route_invalid")
        try:
            return cls(**{name: value[name] for name in cls.__dataclass_fields__})
        except (TypeError, ValueError):
            raise DataBusExactRouteError("exact_route_invalid") from None

    def same_binding(self, other: DataBusExactRoute) -> bool:
        # Heartbeats can advance the lease while an authority lookup is pending.
        return all(getattr(self, name) == getattr(other, name)
                   for name in self.__dataclass_fields__ if name != "lease_expires_at")

    def same_registration(self, other: DataBusExactRoute) -> bool:
        """The same live registration, allowing an in-place credential renewal of it (W294).

        Everything but the credential's expiry and credential session must match,
        and the other route's credential may only be the same or later. A
        reconnect is a new socket and registration id, so it never matches.
        """
        renewable = {"lease_expires_at", "expires_at", "credential_session_id"}
        return (all(getattr(self, name) == getattr(other, name)
                    for name in self.__dataclass_fields__ if name not in renewable)
                and other.expires_at >= self.expires_at)


async def require_current_credential_session(route: DataBusExactRoute) -> None:
    """Read scoped authoritative metadata; no bearer, signing key or projection.

    An old session retired by a same-Card rotation must fail even while the
    Card's access id and resource grant remain live. Migration-only deployments
    without the authoritative session store fail closed for exact delivery.

    A Card issued without a credential session (an empty
    ``credential_session_id``, which ingress records only from the
    authenticated bearer's own envelope) has no session to retire: its
    authority is the live Card, which ``validate_exact`` checks before this
    call and refuses when unknown or revoked. Nothing is read for it here.
    """
    if route.credential_session_id == "":
        return
    from kdcube_ai_app.auth.session_authority_runtime import bundle_session_store_for

    try:
        store = bundle_session_store_for(tenant=route.tenant, project=route.project)
        if store is None:
            raise DataBusExactRouteError("exact_credential_authority_unavailable")
        state = await store.get_validation_state(route.credential_session_id)
    except DataBusExactRouteError:
        raise
    except Exception:
        raise DataBusExactRouteError("exact_credential_authority_unavailable") from None
    if state is None:
        raise DataBusExactRouteError("exact_credential_session_inactive")
    record = state.session
    now = int(time.time())  # after the authoritative read, including contention
    if (state.session_state != "active" or not isinstance(record, Mapping)
            or record.get("active") is not True
            or record.get("session_id") != route.credential_session_id
            or record.get("sub") != route.delegate_identity
            or type(record.get("version")) is not int
            or record["version"] != state.version
            or state.user_state != "active" or not state.user
            or state.user_disabled or state.user.get("disabled")):
        raise DataBusExactRouteError("exact_credential_session_inactive")
    if min(state.idle_expires_at, state.hard_expires_at, route.expires_at) <= now:
        raise DataBusExactRouteError("exact_credential_session_expired")
