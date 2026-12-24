# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Count a call on the budget of the Card it proves, where only the called address can prove it.

An app's MCP address and the token address of the delegated credentials get their proof with the call itself, after the
gateway. Counted before that, everybody behind one network address with the same program shares one visitor's budget.

So the gateway leaves such a call uncounted (``RATE_BUDGET_AFTER_PROOF``) and the address counts it, once:

- on the Card, when the live Card was found (``count_on_card``), also when the Card doesn't allow what was asked;
- on the visitor, when nothing was proven (``count_on_visitor``): a made-up or ended credential stays there.

A call the address didn't count is counted on the visitor when it ends (``count_if_not_counted``). Each function does
nothing for a call the gateway has counted, and for one that is counted already.
"""

from __future__ import annotations

import dataclasses
from typing import Any, Mapping

from fastapi import Request

from kdcube_ai_app.auth.sessions import RequestContext, UserSession, UserType

_STATE = "_count_after_proof"


@dataclasses.dataclass
class _Uncounted:
    gateway: Any
    session: UserSession
    context: RequestContext
    endpoint: str
    refuse: Any
    counted: bool = False


def leave_uncounted(request: Request, *, gateway: Any, session: UserSession, context: RequestContext, endpoint: str,
                    refuse: Any) -> None:
    """Remember a call the gateway let through without counting it. ``refuse`` turns a full budget into the answer."""

    # A copy: the handler writes the proven identity into the session it is given.
    setattr(request.state, _STATE, _Uncounted(gateway, dataclasses.replace(session), context, endpoint, refuse))


def _uncounted(request: Request) -> _Uncounted | None:
    call = getattr(getattr(request, "state", None), _STATE, None)
    return call if isinstance(call, _Uncounted) and not call.counted else None


async def _count(request: Request, call: _Uncounted, session: UserSession) -> None:
    call.counted = True
    with call.refuse(request):
        await call.gateway.count_request(session, call.context, call.endpoint)


async def count_on_visitor(request: Request) -> None:
    call = _uncounted(request)
    if call is not None:
        await _count(request, call, call.session)


async def count_on_card(request: Request, access_id: str = "", user_type: UserType | None = None) -> None:
    """Count the call on the Card ``access_id``, or on the one the delegated guard found for this request.

    Without a Card it is the visitor's. ``user_type`` says whose limits hold for the Card's budget. A renewal and a
    refused call end before that is known: they have a budget of their own beside the Card's, with the limits of a
    registered person, who stands behind every Card. On the Card's own counter a smaller limit would refuse a busy
    agent its renewal. For the same reason a Card with less than a registered person's role (``external``) has a budget
    of its own here: its other channels count it as registered, on the Card's counter.
    """

    call = _uncounted(request)
    if call is None:
        return
    access_id = str(access_id or _card_found_by_the_guard(request)).strip()
    session = call.session
    if access_id:
        subject = f"card:{access_id}"
        if user_type is None:
            subject += ":role-unknown"
        elif user_type in (UserType.ANONYMOUS, UserType.EXTERNAL):
            subject += ":external"
        session = dataclasses.replace(session, user_type=user_type or UserType.REGISTERED, rate_limit_subject=subject)
    await _count(request, call, session)


def _card_found_by_the_guard(request: Request) -> str:
    # The guard writes this only after it verified the bearer and read the live Card.
    found = getattr(request.state, "delegated_credential", None)
    record = found.get("grant_record") if isinstance(found, Mapping) else None
    return str(record.get("registry_access_id") or "") if isinstance(record, Mapping) else ""


async def count_if_not_counted(request: Request) -> None:
    """The end of a call: its answer stands, so a full budget refuses nothing here."""

    from fastapi import HTTPException

    try:
        await count_on_visitor(request)
    except HTTPException:
        pass


__all__ = ["count_if_not_counted", "count_on_card", "count_on_visitor", "leave_uncounted"]
