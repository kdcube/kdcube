# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Who may sign in to this deployment for the first time.

An identity provider proves who somebody is, not that this deployment wants them: with Google or LinkedIn anybody can
prove who they are. The selected provider's entry in the authority registry may say:

    first_sign_in:
      known_only: true
      addresses: ["ana@example.com"]
      places: 50

Then a person this deployment has a record of signs in as before, a listed address that the identity provider calls
verified signs in as before, and a new verified person who is not listed takes one of ``places`` while fewer than that
many are taken (counted under the lock of the sign-in; see the resolver). Everybody else is refused before any record,
role or session is made. Left out, everybody who proves who they are may sign in. ``places`` needs ``known_only: true``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from kdcube_ai_app.auth.AuthManager import AuthenticationError
from kdcube_ai_app.auth.addresses import address_key

REASON = "not_invited"
REASON_FULL = "no_place_left"
MESSAGE = "You don't have access here yet. Ask the person who runs this place to add your address."
MESSAGE_FULL = "All places here are taken. Ask the person who runs this place for one."


class FirstSignInRefused(AuthenticationError):
    """A proven person this deployment has no record of, and whose address is not on its list.

    ``email`` is what they signed in with, for the page they are shown. It stands in no message and goes into no log.
    """

    reason = REASON

    def __init__(self, email: str = "") -> None:
        super().__init__(MESSAGE)
        self.email = email


class FirstSignInFull(FirstSignInRefused):
    """A new verified person, not listed, while every place is taken. Refused before anything is written."""

    reason = REASON_FULL

    def __init__(self, email: str = "") -> None:
        AuthenticationError.__init__(self, MESSAGE_FULL)
        self.email = email


@dataclass(frozen=True)
class FirstSignIn:
    known_only: bool = False
    addresses: frozenset[str] = frozenset()
    places: int = 0
    never_kept_out: frozenset[str] = frozenset()

    def listed(self, *, email: Any, email_verified: Any) -> bool:
        """Listed and verified by the identity provider. ``email_verified`` counts only as the flag ``True``."""
        return email_verified is True and address_key(email) in self.addresses

    def takes_place(self, *, email: Any, email_verified: Any) -> bool:
        """A new person who may take one of the places: verified, not listed, and places are set."""
        return self.known_only and self.places > 0 and email_verified is True and not self.listed(
            email=email, email_verified=email_verified)

    def check(self, *, email: Any, email_verified: Any) -> None:
        """For a person without a record here. Listed and verified passes; everybody else is refused.

        With ``places`` set this still refuses everybody who is not listed: the bundle sign-in door never hands out a
        place, so ``places`` lets nobody in there.
        """
        if self.known_only and not self.listed(email=email, email_verified=email_verified):
            raise FirstSignInRefused(str(email or "").strip())


def first_sign_in(provider: Mapping[str, Any] | None) -> FirstSignIn:
    """The rule of one provider's entry. A rule that can't be read is an error, never an open door."""
    said = (provider or {}).get("first_sign_in")
    if said is None:
        return FirstSignIn()
    if not isinstance(said, Mapping) or set(said) - {"known_only", "addresses", "places", "never_kept_out"} \
            or not isinstance(said.get("known_only"), bool):
        raise ValueError("first_sign_in needs known_only (true or false), may have addresses and places, nothing else")
    addresses = said.get("addresses") or []
    if not isinstance(addresses, (list, tuple)) or not all(
            isinstance(one, str) and one.strip().count("@") == 1 and not one.strip().startswith("@") for one in addresses):
        raise ValueError("first_sign_in.addresses must be a list of whole e-mail addresses")
    protected = said.get("never_kept_out") or []
    if not isinstance(protected, (list, tuple)) or not all(
            isinstance(one, str) and one.strip().count("@") == 1 and not one.strip().startswith("@") for one in protected):
        raise ValueError("first_sign_in.never_kept_out must be a list of whole e-mail addresses")
    places = 0
    if "places" in said:
        value = said["places"]
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise ValueError("first_sign_in.places must be a whole number, 1 or more")
        if said["known_only"] is not True:
            raise ValueError("first_sign_in.places needs known_only: true")
        places = value
    return FirstSignIn(
        known_only=said["known_only"],
        addresses=frozenset(address_key(one) for one in addresses),
        places=places,
        never_kept_out=frozenset(address_key(one) for one in protected),
    )


def server_accounts(provider: Mapping[str, Any] | None) -> frozenset[str]:
    """The accounts that belong to the server itself and to no person, from ``server_accounts`` of the provider's entry:
    whole addresses, or account ids as they are. It only marks them where accounts are shown; it lets nobody in. It
    stands beside ``first_sign_in``, not in it, so that a version without it still reads that rule."""
    said = (provider or {}).get("server_accounts")
    if said is None:
        return frozenset()
    if not isinstance(said, (list, tuple)) or not all(isinstance(one, str) and one.strip() for one in said):
        raise ValueError("server_accounts must be a list of e-mail addresses or account ids")
    named = {one.strip() for one in said}
    return frozenset(named | {address_key(one) for one in named if "@" in one})


__all__ = [
    "FirstSignIn", "FirstSignInFull", "FirstSignInRefused", "MESSAGE", "MESSAGE_FULL", "REASON", "REASON_FULL",
    "first_sign_in", "server_accounts",
]
