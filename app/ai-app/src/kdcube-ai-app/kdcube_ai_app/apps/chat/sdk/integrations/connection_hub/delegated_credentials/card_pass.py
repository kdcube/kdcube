# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A Card pass: what a Card allowed one socket when it connected, checked by the worker without reading the Card.

Ingress reads the Card when a socket connects, and signs what the worker needs of it as a pass bound to that socket
(Connection Hub's ``access_pass``, ES256). It keeps the pass with the socket, the one thing a process knows about its
own connections, and sends it with each command. The worker checks the pass by calculation: it reads no Card for a
command that carries a valid pass of its own socket and waited less than ``PASS_FRESH_SECONDS``.

A changed Card or Control gives the socket a new pass, and an ended Card closes it (``ingress.socketio.card_passes``).

**Strict** is a Card whose effective properties hold ``kdcube.card_checks: strict`` (a project's Control can set it):
it gets no pass, so every command of it is checked on the real Card, as before. Setting it is a change of the Control,
so the stream takes the passes it concerns away within seconds.

A pass carries the Card's operations deflated (``oz``), so a Card with many of them still fits Connection Hub's
``PASS_MAX_LENGTH``: an admin Card's 160 operation names take about 1.4 KB that way instead of 5 KB. The worker
inflates them only after the signature and the binding hold, and never past ``MAX_INFLATED_OPERATIONS_BYTES``. A pass
signed before this (plain ``o``) is still read until it ends.

The signing key is made by the platform itself: KDCube's deployment bootstrap (``infra.secrets.deployment_bootstrap``)
creates it in the selected secrets provider at install and refresh when it is missing, so no person sets it. Without a
key (a deployment whose start doesn't run the bootstrap) no pass is issued and every command is checked on the Card,
as before.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import time
import zlib
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Iterable, Mapping

from connection_hub.delegated_credentials.access_pass import PASS_MAX_LENGTH, PassRefused, sign_pass, verify_pass
from kdcube_ai_app.apps.chat.sdk.application_operations import APPLICATION_OPERATION_POLICY_PROPERTY
from kdcube_ai_app.infra.secrets.deployment_bootstrap import CARD_PASS_PREVIOUS_KEY, CARD_PASS_SIGNING_KEY
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

# The secret holding the signing key (a P-256 private key, PEM), and the one it replaced, accepted while it may still
# be on a pass (``PASS_LIFETIME_SECONDS``). The bootstrap that makes the key owns the names.
SIGNING_KEY_SECRET = CARD_PASS_SIGNING_KEY
PREVIOUS_KEY_SECRET = CARD_PASS_PREVIOUS_KEY
# Where ingress puts the pass in a command's actor (``identity_authority``), and the time ingress sent the command.
PASS_FIELD = "delegated_card_pass"
SENT_AT_FIELD = "delegated_card_pass_sent_at"
# A pass is renewed by the socket's next connect, at the latest after this; the Card's own end comes first.
PASS_LIFETIME_SECONDS = 3600
# A command that waited longer than this is checked on the Card: what happened meanwhile may not be on its pass.
PASS_FRESH_SECONDS = 10
# The Card property that keeps a Card on the real Card for every command, and its value.
CARD_CHECKS_PROPERTY = "kdcube.card_checks"
STRICT = "strict"
_EVERY_OPERATION = "*"
# The most bytes a pass's operations may inflate to. The board's whole operation list is about 8 KB; a pass that
# inflates past this is refused, so a signed pass can never make the worker allocate more.
MAX_INFLATED_OPERATIONS_BYTES = 64 * 1024
# The claim that holds the operations deflated, and the claim of a pass signed before (plain).
_OPERATIONS_DEFLATED, _OPERATIONS_PLAIN = "oz", "o"


def _deflate_operations(operations: Mapping[str, Iterable[str]]) -> str:
    plain = json.dumps({str(key): list(values) for key, values in operations.items()}, separators=(",", ":"),
                       sort_keys=True, ensure_ascii=True).encode("ascii")
    return base64.urlsafe_b64encode(zlib.compress(plain, 9)).rstrip(b"=").decode("ascii")


def _inflate_operations(text: Any) -> dict[str, tuple[str, ...]]:
    """The operations a pass carries deflated. Raises ``PassNotUsable`` for anything but what ``_deflate`` made."""
    if not isinstance(text, str) or not text:
        raise PassNotUsable("pass_claims_incomplete")
    try:
        raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
        inflater = zlib.decompressobj()
        plain = inflater.decompress(raw, MAX_INFLATED_OPERATIONS_BYTES)
    except (binascii.Error, ValueError, zlib.error):
        raise PassNotUsable("pass_claims_incomplete") from None
    if inflater.unconsumed_tail or not inflater.eof:
        # More than the cap (the tail is what was not inflated), or not one whole deflate stream.
        raise PassNotUsable("pass_operations_too_large" if inflater.unconsumed_tail else "pass_claims_incomplete")
    try:
        operations = json.loads(plain)
    except ValueError:
        raise PassNotUsable("pass_claims_incomplete") from None
    if not isinstance(operations, dict) or not all(isinstance(values, list) for values in operations.values()):
        raise PassNotUsable("pass_claims_incomplete")
    return {str(key): tuple(str(v) for v in values) for key, values in operations.items()}


@dataclass(frozen=True)
class PassKeys:
    """The key that signs, and every key a pass may name, by ``kid``."""

    signing: ec.EllipticCurvePrivateKey
    key_id: str
    verifying: Mapping[str, ec.EllipticCurvePublicKey]


@dataclass(frozen=True)
class PassCard:
    """The Card as its pass says, with what the worker reads of a live Card, for the one connection's moment.

    ``resource_operations_among`` and ``application_policy_for`` answer like ``LiveGrantAnswer``'s, so the worker
    projects it with the same code as a Card it read.
    """

    access_id: str
    client_id: str
    grantor_subject: str
    delegate_subject: str
    card_revision: int
    expires_at: int
    resource_grants: Mapping[str, tuple[str, ...]]
    resource_operations: Mapping[str, tuple[str, ...]]
    number: int
    properties: Mapping[str, Any] = field(default_factory=dict)
    _application_policy: Any = None
    _has_policy: bool = False

    def resource_operations_among(self, names: Iterable[str]) -> dict[str, tuple[str, ...]]:
        wanted = {str(name) for name in names}
        return {resource: tuple(name for name in held if name in wanted or name == _EVERY_OPERATION)
                for resource, held in self.resource_operations.items()}

    def application_policy_for(self, operation: str) -> Any:
        return self._application_policy if self._has_policy else None


class PassNotUsable(Exception):
    """The command's pass does not count. ``code`` says why; the worker then answers as ``delegated_card_*``."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


async def pass_keys() -> PassKeys | None:
    """The keys from the secrets provider, or None when no signing key is there (then no pass is used)."""
    from kdcube_ai_app.apps.chat.sdk.config import get_secret

    current = await get_secret(SIGNING_KEY_SECRET, default="") or ""
    if not current.strip():
        return None
    previous = await get_secret(PREVIOUS_KEY_SECRET, default="") or ""
    return _parse_keys(current, previous)


@lru_cache(maxsize=4)
def _parse_keys(current: str, previous: str) -> PassKeys:
    # A pure function of the configured secrets: the same text always gives the same keys.
    signing = _private_key(current)
    verifying = {_key_id(signing.public_key()): signing.public_key()}
    if previous.strip():
        older = _private_key(previous).public_key()
        verifying.setdefault(_key_id(older), older)
    return PassKeys(signing=signing, key_id=_key_id(signing.public_key()), verifying=verifying)


def _private_key(pem: str) -> ec.EllipticCurvePrivateKey:
    key = serialization.load_pem_private_key(pem.strip().encode("ascii"), password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey) or key.curve.name != "secp256r1":
        raise ValueError("card_pass_key_not_p256")
    return key


def _key_id(key: ec.EllipticCurvePublicKey) -> str:
    der = key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return hashlib.sha256(der).hexdigest()[:16]


def pass_end(card: Any, moment: int) -> int:
    """When a pass of ``card`` issued at ``moment`` ends: with the pass's lifetime or the Card, whichever comes first."""
    return min(moment + PASS_LIFETIME_SECONDS,
               int(getattr(card, "expires_at", 0) or 0) or moment + PASS_LIFETIME_SECONDS)


def issue_pass(keys: PassKeys, card: Any, *, connection_id: str, resource: str, number: int,
               now: float | None = None) -> str | None:
    """A pass of ``card`` (a ``resolve_live_grant_card`` answer) for this socket, or None when none is given: a
    Strict Card, a Card that has ended, or a pass that would be too long.

    It ends with the pass's lifetime or the Card, whichever comes first.
    """
    moment = int(time.time() if now is None else now)
    end = pass_end(card, moment)
    if end <= moment:
        return None
    properties = dict(getattr(card, "properties", None) or {})
    if str(properties.get(CARD_CHECKS_PROPERTY) or "").strip().lower() == STRICT:
        return None
    claims: dict[str, Any] = {
        "conn": connection_id, "iat": moment, "exp": end, "n": int(number), "res": resource,
        "aid": card.access_id, "cid": card.client_id, "gs": card.grantor_subject, "ds": card.delegate_subject,
        "rev": int(card.card_revision), "cexp": int(card.expires_at),
        "g": {key: list(values) for key, values in card.resource_grants.items()},
        _OPERATIONS_DEFLATED: _deflate_operations(card.resource_operations),
    }
    if APPLICATION_OPERATION_POLICY_PROPERTY in properties:
        claims["p"] = properties[APPLICATION_OPERATION_POLICY_PROPERTY]
    try:
        token = sign_pass(keys.signing, claims, key_id=keys.key_id)
    except ValueError as exc:
        if str(exc) == "pass_too_long":
            return None
        raise
    return token if len(token) <= PASS_MAX_LENGTH else None


def read_pass(keys: PassKeys, token: str, *, connection_id: str, access_id: str, resource: str,
              client_id: str = "", grantor_subject: str = "", delegate_subject: str = "",
              now: float | None = None) -> PassCard:
    """The Card a pass holds, when it was signed for this socket, this Card and this resource and holds now.

    The client, grantor and delegate are compared like the Card read compares them (``expected_*``): each one the
    binding names must be the pass's.
    """
    try:
        claims = verify_pass(token, keys=keys.verifying, connection_id=connection_id, now=now)
    except PassRefused as exc:
        raise PassNotUsable(exc.code) from None
    if claims.get("aid") != access_id or not access_id:
        raise PassNotUsable("pass_other_card")
    if claims.get("res") != resource or not resource:
        raise PassNotUsable("pass_other_resource")
    for expected, claim in ((client_id, "cid"), (grantor_subject, "gs"), (delegate_subject, "ds")):
        if expected and claims.get(claim) != expected:
            raise PassNotUsable("pass_other_binding")
    try:
        return PassCard(
            access_id=str(claims["aid"]), client_id=str(claims["cid"]), grantor_subject=str(claims["gs"]),
            delegate_subject=str(claims["ds"]), card_revision=int(claims["rev"]), expires_at=int(claims["cexp"]),
            resource_grants={str(key): tuple(str(v) for v in values) for key, values in dict(claims["g"]).items()},
            # Inflated only here, after the signature and the binding held.
            resource_operations=(_inflate_operations(claims[_OPERATIONS_DEFLATED]) if _OPERATIONS_DEFLATED in claims
                                 else {str(key): tuple(str(v) for v in values)
                                       for key, values in dict(claims[_OPERATIONS_PLAIN]).items()}),
            number=int(claims["n"]),
            # The full-Card path reads the policy from ``properties``, the named path through application_policy_for.
            properties={APPLICATION_OPERATION_POLICY_PROPERTY: claims["p"]} if "p" in claims else {},
            _application_policy=claims.get("p"), _has_policy="p" in claims,
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        raise PassNotUsable("pass_claims_incomplete") from None


def command_is_fresh(sent_at: Any, *, now: float | None = None) -> bool:
    """Whether ingress sent the command less than ``PASS_FRESH_SECONDS`` ago (its own clock, never the client's)."""
    try:
        sent = float(sent_at)
    except (TypeError, ValueError):
        return False
    return 0 <= (time.time() if now is None else now) - sent <= PASS_FRESH_SECONDS


__all__ = [
    "CARD_CHECKS_PROPERTY", "MAX_INFLATED_OPERATIONS_BYTES", "STRICT", "PASS_FIELD", "PASS_FRESH_SECONDS", "PASS_LIFETIME_SECONDS", "PREVIOUS_KEY_SECRET", "PassCard", "PassKeys",
    "PassNotUsable", "SENT_AT_FIELD", "SIGNING_KEY_SECRET", "command_is_fresh", "issue_pass", "pass_keys",
    "read_pass",
]
