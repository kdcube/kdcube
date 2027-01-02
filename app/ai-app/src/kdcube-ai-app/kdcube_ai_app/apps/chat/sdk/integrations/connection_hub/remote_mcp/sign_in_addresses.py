# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Where a sign-in at an outside MCP server goes, and what a person agreed to.

An MCP server names the addresses of its sign-in itself. A hostile one can name
the real sign-in of somebody else: the person agrees at a page they know, and
the access goes to the hostile server. So a sign-in at another origin needs the
person's agreement to exactly the origins that were shown to them, and nobody
can agree that an outside server gets an access to this deployment.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping
from urllib.parse import urlsplit

MAX_AGREED_ORIGINS = 10

# Connections from before the agreement existed keep a token address nobody
# agreed to. They go on being renewed at exactly that address, and the person is
# asked at the next sign-in. False would stop them until the person signs in.
CONNECTIONS_FROM_BEFORE_ARE_RENEWED = True


class SignInAddressError(ValueError):
    """An address that has no origin a person could be shown."""


def origin_of(address: Any) -> str:
    """Scheme, host and port as one text. A host with foreign letters is in its
    plain form, the one that is connected to; the usual port is left out."""
    from pydantic_core import Url, ValidationError

    try:
        url = Url(str(address or "").strip())
    except ValidationError as exc:
        raise SignInAddressError("oauth_sign_in_address_invalid") from exc
    host = (url.host or "").lower().rstrip(".")
    if url.scheme not in {"https", "http"} or not host or not host.isascii():
        raise SignInAddressError("oauth_sign_in_address_invalid")
    usual = {"https": 443, "http": 80}[url.scheme]
    port = "" if url.port in {None, usual} else f":{url.port}"
    return f"{url.scheme}://{host}{port}"


def is_one_bare_host(one: str, other: str) -> bool:
    """The same server's name twice, once written with a final slash.

    Only for names without a path: ``https://a.example`` and
    ``https://a.example/`` are one address. With a path, a slash more is another.
    """
    short, long = sorted((str(one or ""), str(other or "")), key=len)
    parts = urlsplit(short)
    return bool(
        long == f"{short}/"
        and parts.scheme in {"https", "http"}
        and parts.netloc
        and short == f"{parts.scheme}://{parts.netloc}"
    )


def host_shown(origin: str) -> str:
    """The host of an origin as a person reads it, with an unusual port."""
    return origin.partition("://")[2]


def own_hosts_of(connections: Mapping[str, Any] | None) -> frozenset[str]:
    """The names this deployment answers at: ``project_servers.own_hosts``.

    The same list that keeps a project from being lent a server of our own.
    """
    raw = (connections or {}).get("project_servers")
    listed = raw.get("own_hosts") if isinstance(raw, Mapping) else None
    if not isinstance(listed, (list, tuple)):
        return frozenset()
    names = (
        item.strip().lower().strip(".") for item in listed if isinstance(item, str)
    )
    return frozenset(name for name in names if name)


def is_our_own(origin: str, own_hosts: Iterable[str]) -> bool:
    host = urlsplit(origin).hostname or ""
    return any(host == own or host.endswith(f".{own}") for own in own_hosts)


@dataclass(frozen=True)
class SignInAddresses:
    """The origins one sign-in uses, each once, and who gets the access."""

    gets_access: str
    sign_in_at: str
    origins: tuple[str, ...]

    @classmethod
    def of(
        cls, *, service: Any, sign_in_page: Any, others: Iterable[Any]
    ) -> "SignInAddresses":
        """``others``: the remaining addresses; an empty one wasn't named."""
        page = origin_of(sign_in_page)
        named = {origin_of(one) for one in others if str(one or "").strip()}
        return cls(origin_of(service), page, tuple(sorted({page, *named})))

    @property
    def elsewhere(self) -> tuple[str, ...]:
        """Those that aren't the service's own."""
        return tuple(one for one in self.origins if one != self.gets_access)

    def is_agreed_in(self, agreed: Any) -> bool:
        """Whether this is exactly what somebody agreed to, nothing more or less."""
        if not isinstance(agreed, Mapping):
            return False
        listed = agreed.get("sign_in_origins")
        return (
            agreed.get("gets_access") == self.gets_access
            and isinstance(listed, (list, tuple))
            and 0 < len(listed) <= MAX_AGREED_ORIGINS
            and all(isinstance(one, str) for one in listed)
            and len(set(listed)) == len(listed)
            and set(listed) == set(self.origins)
        )

    def shown(self) -> dict[str, Any]:
        """What a person is shown, and what comes back when they agree."""
        return {
            "gets_access": self.gets_access,
            "sign_in_origins": list(self.origins),
        }

    def sentence(self) -> str:
        page, service = host_shown(self.sign_in_at), host_shown(self.gets_access)
        more = [
            host_shown(one) for one in self.elsewhere if one != self.sign_in_at
        ]
        text = f"You sign in at {page}. What you allow there goes to {service}."
        return f"{text} It also uses {' and '.join(more)}." if more else text


def may_go_on_using(
    address: Any, *, service: Any, agreed: Iterable[str], own_hosts: Iterable[str]
) -> bool:
    """Whether a kept sign-in may still be sent to ``address``: to renew or end it."""
    own_hosts = frozenset(own_hosts)
    agreed = frozenset(agreed)
    try:
        there = origin_of(address)
        home = origin_of(service) if str(service or "").strip() else ""
    except SignInAddressError:
        return False
    if there == home:
        return True
    if is_our_own(there, own_hosts) and not (home and is_our_own(home, own_hosts)):
        return False
    if agreed:
        return bool(own_hosts) and there in agreed
    return CONNECTIONS_FROM_BEFORE_ARE_RENEWED
