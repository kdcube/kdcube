# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The administration of the first-sign-in list, in the names of the field list (version 1).

The inner layer takes the list store and the acting administrator's e-mail as arguments. The request layer takes the
person's request and checks that it is an administrator's browser session (cookie only). Refusals come back as
``{"error": <code>}``; ``unavailable`` only when nothing was saved; a write that was saved but whose state could not be
answers ``unavailable`` only when nothing was saved; a write whose outcome is unknown is raised.

An app that has checked the person itself, by rules of its own, uses ``first_sign_in_for_app``; for a call that no
browser made and whose signature it has proven, ``first_sign_in_for_signed_call``.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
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
ERROR_NOT_ALLOWED = "not_allowed"
ERROR_OWN_BROWSER_ONLY = "own_browser_only"
ERROR_QUERY_INVALID = "query_invalid"
ERROR_PAGE_INVALID = "page_invalid"
ERROR_NOT_ADMINISTRATOR = "not_administrator"
MAX_PAGE = 1_000_000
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


async def accounts(store: FirstSignInStore, actor: str, *, query: str = "", page: int = 1,
                   server_accounts: frozenset[str] = frozenset()) -> dict[str, Any]:
    """Ten of all accounts, and how many there are. ``administrator`` is what the last sign-in recorded."""
    from kdcube_ai_app.auth.role_hierarchy import SUPER_ADMIN_ROLE

    if not isinstance(query, str) or len(query) > MAX_ADDRESS_LENGTH or "\x00" in query:
        return {"error": ERROR_QUERY_INVALID}
    if isinstance(page, bool) or not isinstance(page, int) or not 1 <= page <= MAX_PAGE:
        return {"error": ERROR_PAGE_INVALID}
    try:
        return await store.read_accounts(query=query, page=page, administrator_role=SUPER_ADMIN_ROLE,
                                         server_accounts=server_accounts)
    except FirstSignInStoreError:
        return {"error": ERROR_UNAVAILABLE}


async def add_address(store: FirstSignInStore, actor: str, *, address: str | None = None,
                      person: str | None = None, follow: Any = None) -> dict[str, Any]:
    """An address is listed again (its marks clear, the people with it come back), or one person is let in again.

    ``follow`` lets their agents work again. The person is in either way: what fails there is tried again by itself.
    """
    if (address is None) == (person is None):
        return {"error": ERROR_ADDRESS_INVALID}
    try:
        if person is not None:
            answer = await store.let_in_person(subject=person, actor=norm(actor))
            if answer["outcome"] == "unknown_person":
                return {"error": ERROR_UNKNOWN_PERSON}
            if answer["outcome"] == "no_place_left":
                return {"error": ERROR_NO_PLACE_LEFT}
            return await _followed(store, _flat(answer), follow)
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
    return await _followed(store, _flat(answer), follow if answer["cleared"] else None)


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
                   actor_subject: str | None = None, end_sessions: Any = None,
                   follow: Any = None) -> dict[str, Any]:
    """Accounts are found on the session store's users table, by the mail they record and by the list's own rows.

    The check for ``yourself`` covers every account behind the address, and the administrator's own subject, so that a
    row with another address cannot take an administrator off. ``protected`` is decided for each account: one with a
    protected address of its own stays as it is, and the others behind the same address are taken off. It refuses when
    the given address or person is protected, or when no account would be left to take off.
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
        mails = {account: set(await store.mails_of([account])) for account in accounts}
        spared = [account for account in accounts if mails[account] & protected]
        if address is not None and target in protected or person in spared or accounts and spared == accounts:
            return {"error": ERROR_PROTECTED}
        if (norm(actor) in {mail for own in mails.values() for mail in own}
                or address is not None and norm(actor) == target
                or (actor_subject is not None and actor_subject in accounts)):
            return {"error": ERROR_YOURSELF}
        accounts = [account for account in accounts if account not in spared]
        answer = await store.take_off(
            address=None if address is None else target, subject=person, subjects=accounts, actor=norm(actor),
            **({"spared": spared} if spared else {}))
        answer["_accounts"], answer["_spared"] = accounts, spared
    except FirstSignInStoreUncertain:
        raise
    except FirstSignInStoreError:
        return {"error": ERROR_UNAVAILABLE}
    if answer.get("error") == "unknown_person":
        return {"error": ERROR_UNKNOWN_PERSON}
    marked = answer.pop("_marked", accounts)
    # Together: agents lose their access at once, whatever ending the sessions takes, and the other way round.
    left, answer = await asyncio.gather(
        _left_to_follow(store, follow, only=marked), _end_sessions_and_check(store, answer, end_sessions))
    return _with_what_is_left(answer, left)


async def _followed(store: FirstSignInStore, answer: dict[str, Any], follow: Any) -> dict[str, Any]:
    """The connections of the person's agents follow the saved change. ``failed_step: "connections"`` when some don't yet."""
    return _with_what_is_left(answer, await _left_to_follow(store, follow))


def _with_what_is_left(answer: dict[str, Any], left: int) -> dict[str, Any]:
    return {**answer, "failed_step": answer.get("failed_step") or "connections"} if left else answer


async def _left_to_follow(store: FirstSignInStore, follow: Any, *, only: list[str] | None = None) -> int:
    """``only``: just the changes of these accounts, which then wait for nobody else's."""
    if follow is None:
        return 0
    try:
        return await follow(store, only=only)
    except Exception as exc:  # noqa: BLE001 - kinds only in the log
        logger.error("first sign-in list: agents' connections did not follow (%s)", type(exc).__name__)
        return 1


async def _end_sessions_and_check(store: FirstSignInStore, answer: dict[str, Any], end_sessions: Any) -> dict[str, Any]:
    """The sessions ended with the marks; now what processes keep of them goes, once more after a second read of the
    accounts, and the sessions of whoever signed in with the address meanwhile.

    The marks are already saved. A failure here answers ``failed_step: "sessions"`` and keeps the marks; the same
    press, repeated, ends the sessions again. Nothing is written per sign-in or per request.
    """
    accounts, spared = list(answer.pop("_accounts", [])), set(answer.pop("_spared", []))
    ended = int(answer.pop("_ended", 0))
    if end_sessions is None:
        return _flat(answer, {"sessions_ended": None, "failed_step": "sessions"})
    try:
        ended += int(await end_sessions(accounts))
        ended += int(await end_sessions(accounts))
        address = (answer.get("address") or {}).get("address")
        # Who signed in with this address while it was marked has no mark and is not switched off; the next sign-in is
        # refused. Not when the address was let in again meanwhile.
        late = sorted({*await store.accounts_for_email(address)} - {*accounts} - spared) if address else []
        if late and await store.address_kept_out(address):
            ended += int(await end_sessions(late, only_off=False))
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


async def _end_sessions(accounts: list[str], *, only_off: bool = True) -> int:
    """Ends every live session of these accounts through the bound session store. Raises if it cannot.

    Only while an account is switched off: a let-in that came meanwhile, and the sign-in after it, stay."""
    from kdcube_ai_app.auth.session_authority_runtime import bundle_session_store_for

    store = bundle_session_store_for(tenant=None, project=None)
    if store is None:
        raise RuntimeError("no session store bound")
    total = 0
    for account in accounts:
        total += int(await store.invalidate_user(account, only_off=only_off) or 0)
    return total


async def _follow(store: FirstSignInStore, *, only: list[str] | None = None) -> int:
    from kdcube_ai_app.auth.bundle.first_sign_in_follow import follow
    from kdcube_ai_app.auth.session_authority_runtime import bundle_session_store_for
    from kdcube_ai_app.infra.redis.client import get_async_redis_client

    sessions = bundle_session_store_for(tenant=None, project=None)
    if sessions is None:
        raise RuntimeError("no session store bound")
    return await follow(store, sessions=sessions, redis=get_async_redis_client(_platform_settings().REDIS_URL),
                        only=only)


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


def _server_accounts() -> frozenset[str] | None:
    """The server's own accounts from the settings file, or None when the settings cannot be read."""
    from kdcube_ai_app.auth.bundle.first_sign_in import server_accounts
    from kdcube_ai_app.auth.bundle.login_lane import bundle_login_config

    try:
        config = bundle_login_config(_platform_settings())
        return None if config is None else server_accounts(config.provider)
    except Exception:  # noqa: BLE001
        return None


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
    return await _call(request, add_address, address=address, person=person, follow=_follow)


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
                          actor_subject=subject, end_sessions=_end_sessions, follow=_follow)


async def first_sign_in_accounts(request: Any, *, query: str = "", page: int = 1) -> dict[str, Any]:
    own = _server_accounts()
    if own is None:
        return {"error": ERROR_UNAVAILABLE}
    return await _call(request, accounts, query=query, page=page, server_accounts=own)


#: What an app may ask for, and the fields it may give. Everything else a function takes is filled in here.
_FOR_APPS: dict[str, tuple[Any, frozenset[str]]] = {
    "state": (state, frozenset()),
    "accounts": (accounts, frozenset({"query", "page"})),
    "add_address": (add_address, frozenset({"address", "person"})),
    "refuse": (refuse, frozenset({"address"})),
    "set_places": (set_places, frozenset({"places"})),
    "take_off": (take_off, frozenset({"address", "person"})),
}
#: What a signed call from another server may ask for. How many people get in is decided in a person's own browser only.
_FOR_SIGNED_CALLS = frozenset({"state", "accounts", "add_address", "refuse", "take_off"})


async def first_sign_in_for_app(request: Any, action: str, *, allowed: bool,
                                given: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """The list for an app that has checked the person itself, for example that they administer one of its projects.

    The functions above ask for the administrator of the whole platform. Here the app answers for that question:
    ``allowed`` is the outcome of its own check for exactly this person and this action, and only ``True`` passes.
    What the app cannot answer for stays as it is above: the request comes from the person's own signed-in browser (a
    cookie, no bearer), the actor is who that session says and never a name the app gives, and nobody takes off
    themselves or a protected address. ``given`` holds the fields of the action, as above.
    """
    from kdcube_ai_app.apps.chat.proc.rest.management.human_approval import _cookie_auth_only, _subject
    from kdcube_ai_app.auth.sessions import UserType

    if allowed is not True or not _may_be_given(action, given):
        return {"error": ERROR_NOT_ALLOWED}
    session = getattr(request.state, "user_session", None)
    subject = _subject(session) if session is not None else ""
    if (not _cookie_auth_only(request) or not subject
            or getattr(session, "user_type", UserType.ANONYMOUS) is UserType.ANONYMOUS):
        return {"error": ERROR_OWN_BROWSER_ONLY}
    return await _for_app(action, given, actor=norm(getattr(session, "email", None)), subject=subject)


async def first_sign_in_for_signed_call(action: str, *, proven: bool, administrator: str, noted_as: str,
                                        given: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """The list for a call from another server, which no person's browser made.

    ``proven`` is the app's word that it checked the call's signature against a public key from its own settings, that
    the call was meant for this server, is fresh and came for the first time; only ``True`` passes. A bearer, a cookie
    or an address in the call proves none of that, and this function takes no request, so that none can stand in for it.

    The call acts for ``administrator``, an address from the app's settings and never from the call. That it counts is
    read here each time: it is one of ``never_kept_out``, and a verified, open account with it is administrator of the
    platform now. Else ``not_administrator``, with ``why`` in one word. ``noted_as`` is what the list's log names as
    who did it, for example "from our other server"; it can't be an address, because a signature proves no person.
    The number of places can't be changed this way (``not_allowed``).
    """
    if proven is not True or action not in _FOR_SIGNED_CALLS or not _may_be_given(action, given):
        return {"error": ERROR_NOT_ALLOWED}
    if not isinstance(noted_as, str) or not noted_as.strip() or "@" in noted_as or len(noted_as) > MAX_ADDRESS_LENGTH:
        return {"error": ERROR_NOT_ALLOWED}
    store, protected = _bound_store(), _never_kept_out()
    if store is None or protected is None:
        return {"error": ERROR_UNAVAILABLE}
    address = norm(administrator)
    if not address or address not in protected:
        return {"error": ERROR_NOT_ADMINISTRATOR, "why": "not_protected"}
    try:
        mine, why = await _administrator_accounts(store, address)
    except Exception as exc:  # noqa: BLE001 - kinds only in the log, never an address
        logger.error("first sign-in list: administrator of a signed call not read (%s)", type(exc).__name__)
        return {"error": ERROR_UNAVAILABLE}
    if not mine:
        return {"error": ERROR_NOT_ADMINISTRATOR, "why": why}
    person = (given or {}).get("person")
    return await _for_app(action, given, actor=noted_as.strip(), subject=person if person in mine else mine[0])


async def _administrator_accounts(store: FirstSignInStore, address: str) -> tuple[list[str], str]:
    """(the accounts of this address that administer the platform now, or why there is none).

    By the grants in the settings as they are now. Where roles come from a group at the identity provider, only the
    last sign-in knows them, which is also what an open session of the person has.
    """
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.authority_providers.bundle_login import (
        resolve_platform_grants,
    )
    from kdcube_ai_app.auth.bundle.login_lane import bundle_login_config
    from kdcube_ai_app.auth.role_hierarchy import SUPER_ADMIN_ROLE
    from kdcube_ai_app.auth.session_authority_runtime import bundle_session_store_for

    config = bundle_login_config(_platform_settings())
    sessions = bundle_session_store_for(tenant=None, project=None)
    mine, why = [], "no_account"
    for account in await store.accounts_for_email(address):
        person = await sessions.get_user(account)
        if not person:
            continue
        if person.get("disabled"):
            why = "switched_off"
        elif norm(person.get("email")) != address or (person.get("metadata") or {}).get("email_verified") is not True:
            why = "address_unconfirmed"
        else:
            roles, _permissions, _source = resolve_platform_grants(
                authority_cfg=config.authority, provider_cfg=config.provider, sub=account,
                provider=str(person.get("provider") or ""), provider_subject=str(person.get("provider_subject") or ""),
                verified_claims={"email": address, "email_verified": True})
            by_group = bool(config.groups_claim) and SUPER_ADMIN_ROLE in (person.get("roles") or ())
            if SUPER_ADMIN_ROLE in roles or by_group:
                mine.append(account)
            else:
                why = "no_role"
    return mine, "" if mine else why


def _may_be_given(action: str, given: Mapping[str, Any] | None) -> bool:
    """Never a protection, an actor or a session switch from outside."""
    return action in _FOR_APPS and not set(given or {}) - _FOR_APPS[action][1]


async def _for_app(action: str, given: Mapping[str, Any] | None, *, actor: str, subject: str) -> dict[str, Any]:
    store = _bound_store()
    if store is None:
        return {"error": ERROR_UNAVAILABLE}
    fields = dict(given or {})
    if action == "accounts":
        fields["server_accounts"] = _server_accounts()
        if fields["server_accounts"] is None:
            return {"error": ERROR_UNAVAILABLE}
    if action == "take_off":
        fields.update(protected=_never_kept_out(), actor_subject=subject, end_sessions=_end_sessions)
        if fields["protected"] is None:
            return {"error": ERROR_UNAVAILABLE}
    if action in ("add_address", "take_off"):
        fields["follow"] = _follow
    return await _FOR_APPS[action][0](store, actor, **fields)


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
