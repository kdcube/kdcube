# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The administration of the first-sign-in list, in the names of the field list (version 1).

The inner layer takes the list store and the acting administrator's e-mail as arguments. The request layer takes the
person's request and checks that it is an administrator's browser session (cookie only). Refusals come back as
``{"error": <code>}``; ``unavailable`` only when nothing was saved; a write that was saved but whose state could not be
answers ``unavailable`` only when nothing was saved; a write whose outcome is unknown is raised.
"""

from __future__ import annotations

import logging
from typing import Any

from kdcube_ai_app.auth.bundle.first_sign_in_store import (
    FirstSignInStore,
    FirstSignInStoreError,
    FirstSignInStoreUncertain,
    norm,
)

logger = logging.getLogger(__name__)

ERROR_NOT_ADMINISTRATOR = "not_administrator"
ERROR_YOURSELF = "yourself"
ERROR_PROTECTED = "protected"
ERROR_ALREADY_THERE = "already_there"
ERROR_ADDRESS_INVALID = "address_invalid"
ERROR_UNKNOWN_PERSON = "unknown_person"
ERROR_NO_PLACE_LEFT = "no_place_left"
ERROR_UNKNOWN_REQUEST = "unknown_request"
ERROR_PLACES_INVALID = "places_invalid"
ERROR_UNAVAILABLE = "unavailable"
MAX_PLACES = 1_000_000
MAX_ADDRESS_LENGTH = 254


def _valid_address(address: str) -> bool:
    value = norm(address)
    return (3 <= len(value) <= MAX_ADDRESS_LENGTH and value.count("@") == 1 and not value.startswith("@")
            and not value.endswith("@") and " " not in value and value.isprintable())


def _flat(answer: dict[str, Any], extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """The page's answer: the same fields as the state, plus what the action says. No outcome, added or cleared."""
    state = dict(answer.get("state") or {})
    action = {key: value for key, value in answer.items() if key not in ("state", "outcome", "added", "cleared")}
    return {**state, **action, **(extra or {})}


async def state(store: FirstSignInStore, actor: str) -> dict[str, Any]:
    try:
        return await store.read_state()
    except FirstSignInStoreError:
        return {"error": ERROR_UNAVAILABLE}


async def add_address(store: FirstSignInStore, actor: str, *, address: str | None = None,
                      person: str | None = None) -> dict[str, Any]:
    """An address is listed again (its marks clear, the people with it come back), or one person is let in again."""
    if (address is None) == (person is None):
        return {"error": ERROR_ADDRESS_INVALID}
    try:
        if person is not None:
            answer = await store.let_in_person(subject=person, actor=norm(actor))
            if answer["outcome"] == "unknown_person":
                return {"error": ERROR_UNKNOWN_PERSON}
            if answer["outcome"] == "no_place_left":
                return {"error": ERROR_NO_PLACE_LEFT}
            return _flat(answer)
        target = norm(address)
        if not _valid_address(target):
            return {"error": ERROR_ADDRESS_INVALID}
        answer = await store.add_address(address=target, actor=norm(actor))
    except FirstSignInStoreUncertain:
        raise
    except FirstSignInStoreError:
        return {"error": ERROR_UNAVAILABLE}
    if not answer["added"] and not answer["cleared"]:
        return {"error": ERROR_ALREADY_THERE}
    return _flat(answer)


async def refuse(store: FirstSignInStore, actor: str, *, address: str | None = None) -> dict[str, Any]:
    """A request to come in is refused. Allowing one is ``add_address``, which also takes the request away."""
    target = norm(address)
    if not _valid_address(target):
        return {"error": ERROR_ADDRESS_INVALID}
    try:
        answer = await store.refuse_request(address=target, actor=norm(actor))
    except FirstSignInStoreUncertain:
        raise
    except FirstSignInStoreError:
        return {"error": ERROR_UNAVAILABLE}
    if answer.get("error") == "unknown_request":
        return {"error": ERROR_UNKNOWN_REQUEST}
    return _flat(answer)


async def set_places(store: FirstSignInStore, actor: str, *, places: Any) -> dict[str, Any]:
    if isinstance(places, bool) or not isinstance(places, int) or not 0 <= places <= MAX_PLACES:
        return {"error": ERROR_PLACES_INVALID}
    try:
        answer = await store.set_places(places=places, actor=norm(actor))
    except FirstSignInStoreUncertain:
        raise
    except FirstSignInStoreError:
        return {"error": ERROR_UNAVAILABLE}
    return _flat(answer)


async def take_off(store: FirstSignInStore, actor: str, *, address: str | None = None,
                   person: str | None = None, protected: frozenset[str] = frozenset(),
                   actor_subject: str | None = None, end_sessions: Any = None) -> dict[str, Any]:
    """Accounts are found on the session store's users table, by the mail they record and by the list's own rows.

    The check for ``yourself`` and ``protected`` covers every account behind the address, and the administrator's
    own subject, so that a row with another address cannot take an administrator off.
    """
    if (address is None) == (person is None):
        return {"error": ERROR_ADDRESS_INVALID}
    try:
        if address is not None:
            target = norm(address)
            if not _valid_address(target):
                return {"error": ERROR_ADDRESS_INVALID}
            accounts = sorted({*await store.accounts_for_email(target)})
        else:
            if not await store.person_known(person):
                return {"error": ERROR_UNKNOWN_PERSON}
            accounts = [person]
            for mail in await store.mails_of([person]):
                accounts = sorted({*accounts, *await store.accounts_for_email(mail)})
        # The checks cover every mail of every account, from the users table and from the list: a row without an
        # address is asked by its subject, and yourself is asked of each account of the administrator's own mail.
        mails = await store.mails_of(accounts)
        if address is not None:
            mails = sorted({*mails, norm(address)})
        if any(mail in protected for mail in mails):
            return {"error": ERROR_PROTECTED}
        if norm(actor) in mails or (actor_subject is not None and actor_subject in accounts):
            return {"error": ERROR_YOURSELF}
        if address is not None:
            answer = await store.take_off(address=target, subject=None, subjects=accounts, actor=norm(actor))
        else:
            answer = await store.take_off(address=None, subject=person, subjects=accounts, actor=norm(actor))
        answer["_accounts"] = accounts
    except FirstSignInStoreUncertain:
        raise
    except FirstSignInStoreError:
        return {"error": ERROR_UNAVAILABLE}
    if answer.get("error") == "unknown_person":
        return {"error": ERROR_UNKNOWN_PERSON}
    return await _end_sessions_and_check(store, answer, end_sessions)


async def _end_sessions_and_check(store: FirstSignInStore, answer: dict[str, Any], end_sessions: Any) -> dict[str, Any]:
    """Ends the live sessions of the accounts taken off, then once more after the second read of their accounts.

    The marks are already saved. A failure here answers ``failed_step: "sessions"`` and keeps the marks; the same
    press, repeated, ends the sessions again. Nothing is written per sign-in or per request.
    """
    accounts = list(answer.pop("_accounts", []))
    if end_sessions is None:
        return _flat(answer, {"sessions_ended": None, "failed_step": "sessions"})
    ended = 0
    try:
        ended += int(await end_sessions(accounts))
        again = sorted({*accounts, *(await store.accounts_for_email(answer["address"]["address"]))
                        } if "address" in answer and answer.get("address") else set(accounts))
        ended += int(await end_sessions(again))
    except Exception as exc:  # noqa: BLE001 - kinds only in the log, never an address
        logger.error("first sign-in list: ending sessions failed (%s)", type(exc).__name__)
        return _flat(answer, {"sessions_ended": None, "failed_step": "sessions"})
    return _flat(answer, {"sessions_ended": ended, "failed_step": None})


# ---- The request layer: who may call, from which browser. ----

async def _administrator(request: Any) -> tuple[bool, str, str | None]:
    """(is an administrator's cookie session, its verified e-mail or the empty text, its subject)."""
    from kdcube_ai_app.apps.chat.proc.rest.management.human_approval import (
        HumanApprovalError,
        resolve_browser_admin_session,
    )

    try:
        session = await resolve_browser_admin_session(request)
    except HumanApprovalError:
        return False, "", None
    return True, norm(session.email), str(session.subject or "") or None


async def _end_sessions(accounts: list[str]) -> int:
    """Ends every live session of these accounts through the bound session store. Raises if it cannot."""
    from kdcube_ai_app.auth.session_authority_runtime import bundle_session_store_for

    store = bundle_session_store_for(tenant=None, project=None)
    if store is None:
        raise RuntimeError("no session store bound")
    total = 0
    for account in accounts:
        total += int(await store.invalidate_user(account) or 0)
    return total


def _bound_store() -> FirstSignInStore | None:
    from kdcube_ai_app.auth.session_authority_runtime import _resolved_binding

    binding = _resolved_binding(None, None)
    return None if binding is None else binding.first_sign_in_list


def _platform_settings() -> Any:
    from kdcube_ai_app.apps.chat.sdk.config import get_settings

    return get_settings()


def _never_kept_out() -> frozenset[str] | None:
    """The protected addresses from the settings file, or None when the settings cannot be read (never open)."""
    from kdcube_ai_app.auth.bundle.login_lane import bundle_login_config

    try:
        config = bundle_login_config(_platform_settings())
    except Exception:  # noqa: BLE001
        return None
    if config is None:
        return None
    return config.first_sign_in.never_kept_out


async def _call(request: Any, inner: Any, **arguments: Any) -> dict[str, Any]:
    allowed, actor, _subject = await _administrator(request)
    if not allowed:
        return {"error": ERROR_NOT_ADMINISTRATOR}
    store = _bound_store()
    if store is None:
        return {"error": ERROR_UNAVAILABLE}
    return await inner(store, actor, **arguments)


async def first_sign_in_state(request: Any) -> dict[str, Any]:
    return await _call(request, state)


async def first_sign_in_add_address(request: Any, *, address: str | None = None,
                                    person: str | None = None) -> dict[str, Any]:
    return await _call(request, add_address, address=address, person=person)


async def first_sign_in_refuse(request: Any, *, address: str | None = None) -> dict[str, Any]:
    return await _call(request, refuse, address=address)


async def first_sign_in_set_places(request: Any, *, places: Any) -> dict[str, Any]:
    return await _call(request, set_places, places=places)


async def first_sign_in_take_off(request: Any, *, address: str | None = None,
                                 person: str | None = None) -> dict[str, Any]:
    allowed, actor, subject = await _administrator(request)
    if not allowed:
        return {"error": ERROR_NOT_ADMINISTRATOR}
    protected = _never_kept_out()
    store = _bound_store()
    if protected is None or store is None:
        return {"error": ERROR_UNAVAILABLE}
    return await take_off(store, actor, address=address, person=person, protected=protected,
                          actor_subject=subject, end_sessions=_end_sessions)


async def first_sign_in_limited() -> dict[str, Any]:
    """{limited: true} only where known-only sign-in is on. An unreadable or malformed setting is unavailable, never
    'not limited'. The parsing is inside the same try as the reading."""
    from kdcube_ai_app.auth.bundle.login_lane import bundle_login_config, login_authenticator_is_oidc

    try:
        settings = _platform_settings()
        platform_auth = settings.connection_hub_platform_auth_config()
        if not login_authenticator_is_oidc(platform_auth):
            return {"limited": False}
        config = bundle_login_config(settings)
        if config is None:
            return {"error": ERROR_UNAVAILABLE}
        known_only = bool(config.first_sign_in.known_only)
    except Exception:  # noqa: BLE001 - an unreadable or malformed setting is unavailable, never open
        return {"error": ERROR_UNAVAILABLE}
    if not known_only:
        return {"limited": False}
    if _bound_store() is None:
        return {"error": ERROR_UNAVAILABLE}
    return {"limited": True}
