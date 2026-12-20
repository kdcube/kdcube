# SPDX-License-Identifier: MIT

"""A Card socket's pass: the worker decides a fresh command of its own socket without reading the Card.

Every other case reads the Card as before: another socket, an ended pass, a command that waited, no key, Strict.
The Card reads are counted, so "no read" is measured, not assumed.
"""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import time
import zlib
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials import card_pass
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.card_pass import (
    CARD_CHECKS_PROPERTY,
    PASS_FIELD,
    SENT_AT_FIELD,
    PassNotUsable,
    issue_pass,
    read_pass,
)
from connection_hub.delegated_credentials.access_pass import PASS_MAX_LENGTH, sign_pass
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus import worker as worker_module
from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.worker import _resolve_live_delegated_actor

RESOURCE, CARD, SOCKET = "https://service.example.test/mcp", "aut_0123456789abcdef", "socket-1"
POLICY = {"operation_roles": {"made.up.read": "viewer", "made.up.write": "editor"}}


@dataclasses.dataclass(frozen=True)
class _Card:
    access_id: str = CARD
    client_id: str = "client"
    grantor_subject: str = "owner"
    delegate_subject: str = "agent"
    card_revision: int = 7
    expires_at: int = dataclasses.field(default_factory=lambda: int(time.time()) + 7200)
    resource_grants: dict = dataclasses.field(default_factory=lambda: {RESOURCE: ("use",)})
    resource_operations: dict = dataclasses.field(
        default_factory=lambda: {RESOURCE: ("made.up.read", "made.up.write")})
    properties: dict = dataclasses.field(default_factory=lambda: {"kdcube.application_operations": POLICY})

    def resource_operations_among(self, names):
        wanted = set(names)
        return {r: tuple(n for n in held if n in wanted or n == "*") for r, held in self.resource_operations.items()}

    def application_policy_for(self, operation):
        return self.properties.get("kdcube.application_operations")


def _pem(key: ec.EllipticCurvePrivateKey) -> str:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption()).decode("ascii")


@pytest.fixture
def keys():
    return card_pass._parse_keys(_pem(ec.generate_private_key(ec.SECP256R1())), "")


@pytest.fixture
def reads(monkeypatch, keys):
    """The Card reads the worker makes; each answers the same Card."""
    counted: list[str] = []

    async def read_whole(redis, **kwargs):
        counted.append("whole")
        return _Card()

    async def read_named(redis, *, operations, **kwargs):
        counted.append("named")
        return _Card()

    async def the_keys():
        return keys

    monkeypatch.setattr(worker_module, "resolve_live_grant_card", read_whole)
    monkeypatch.setattr(worker_module, "resolve_live_grant_for", read_named)
    monkeypatch.setattr(worker_module, "delegated_card_store", lambda **scope: None)
    monkeypatch.setattr(worker_module, "pass_keys", the_keys)
    return counted


def _actor(token: str | None = None, *, sent_at: float | None = None) -> dict[str, Any]:
    authority: dict[str, Any] = {"delegated_resource": RESOURCE, "delegated_card_binding": {
        "access_id": CARD, "client_id": "client", "grantor_user_id": "owner", "delegate_identity": "agent"}}
    if token is not None:
        authority[PASS_FIELD] = token
        authority[SENT_AT_FIELD] = time.time() if sent_at is None else sent_at
    return {"user_id": "owner", "identity_authority": authority}


async def _decide(actor, *, connection_id=SOCKET, operations=None):
    return (await _resolve_live_delegated_actor(None, tenant="t", project="p", actor=actor, operations=operations,
                                                connection_id=connection_id))["identity_authority"]


async def test_a_fresh_command_with_its_own_sockets_pass_reads_no_card(keys, reads):
    token = issue_pass(keys, _Card(), connection_id=SOCKET, resource=RESOURCE, number=1)
    by_pass = await _decide(_actor(token))
    assert reads == [], "the pass is the Card: nothing is read"
    by_card = await _decide(_actor())
    assert reads == ["whole"]
    assert by_pass == by_card, "the worker projects the pass exactly as the Card it would have read"
    assert PASS_FIELD not in by_pass and SENT_AT_FIELD not in by_pass, "the pass never reaches a handler"


async def test_a_handler_that_names_its_operations_is_decided_by_the_pass_alike(keys, reads):
    token = issue_pass(keys, _Card(), connection_id=SOCKET, resource=RESOURCE, number=1)
    by_pass = await _decide(_actor(token), operations=("made.up.read",))
    assert reads == []
    by_card = await _decide(_actor(), operations=("made.up.read",))
    assert reads == ["named"]
    assert by_pass == by_card
    assert by_pass["operations"] == ["made.up.read"]


@pytest.mark.parametrize("case", ["other socket", "expired", "waited", "other card", "no connection", "tampered",
                                  "other delegate"])
async def test_every_other_command_reads_the_card(keys, reads, case):
    now = time.time()
    card = _Card(access_id="aut_other0000000000") if case == "other card" else _Card()
    token = issue_pass(keys, card, connection_id=SOCKET, resource=RESOURCE, number=1,
                       now=now - 7200 if case == "expired" else None)
    if case == "tampered":
        head, claims, signature = token.split(".")
        token = ".".join((head, claims[:-2] + ("A" if claims[-2] != "A" else "B") + claims[-1], signature))
    actor = _actor(token, sent_at=now - 11 if case == "waited" else None)
    if case == "other delegate":
        actor["identity_authority"]["delegated_card_binding"]["delegate_identity"] = "another-agent"
    connection = {"other socket": "socket-2", "no connection": ""}.get(case, SOCKET)
    authority = await _decide(actor, connection_id=connection)
    assert reads == ["whole"], f"{case}: the Card is read, as without a pass"
    assert PASS_FIELD not in authority


async def test_without_a_key_nothing_is_issued_and_the_card_is_read(monkeypatch, keys, reads):
    token = issue_pass(keys, _Card(), connection_id=SOCKET, resource=RESOURCE, number=1)

    async def no_keys():
        return None

    monkeypatch.setattr(worker_module, "pass_keys", no_keys)
    await _decide(_actor(token))
    assert reads == ["whole"]

    async def secret(key, default=None):
        return ""

    import kdcube_ai_app.apps.chat.sdk.config as config

    monkeypatch.setattr(config, "get_secret", secret)
    assert await card_pass.pass_keys() is None, "a running process never makes a key: the bootstrap does"


def test_a_strict_card_gets_no_pass(keys):
    strict = _Card(properties={CARD_CHECKS_PROPERTY: "strict"})
    assert issue_pass(keys, strict, connection_id=SOCKET, resource=RESOURCE, number=1) is None
    assert issue_pass(keys, _Card(), connection_id=SOCKET, resource=RESOURCE, number=1) is not None


def test_a_pass_ends_with_its_card_and_is_bound_to_its_socket_card_and_resource(keys):
    soon = int(time.time()) + 60
    token = issue_pass(keys, _Card(expires_at=soon), connection_id=SOCKET, resource=RESOURCE, number=3)
    held = read_pass(keys, token, connection_id=SOCKET, access_id=CARD, resource=RESOURCE)
    assert held.number == 3 and held.card_revision == 7
    assert read_pass(keys, token, connection_id=SOCKET, access_id=CARD, resource=RESOURCE, client_id="client",
                     grantor_subject="owner", delegate_subject="agent").number == 3, "the binding the Card path checks"
    with pytest.raises(PassNotUsable) as ended:
        read_pass(keys, token, connection_id=SOCKET, access_id=CARD, resource=RESOURCE, now=soon + 10)
    assert ended.value.code == "pass_expired"
    for wrong, code in (({"connection_id": "socket-2"}, "pass_other_connection"),
                        ({"access_id": "aut_other0000000000"}, "pass_other_card"),
                        ({"resource": "https://other.example.test/mcp"}, "pass_other_resource"),
                        ({"client_id": "other-client"}, "pass_other_binding"),
                        ({"grantor_subject": "someone-else"}, "pass_other_binding"),
                        ({"delegate_subject": "another-agent"}, "pass_other_binding")):
        with pytest.raises(PassNotUsable) as refused:
            read_pass(keys, token, **{"connection_id": SOCKET, "access_id": CARD, "resource": RESOURCE, **wrong})
        assert refused.value.code == code
    assert issue_pass(keys, _Card(expires_at=int(time.time()) - 1), connection_id=SOCKET, resource=RESOURCE,
                      number=1) is None, "an ended Card gives no pass"


def test_a_rotated_key_still_reads_the_passes_of_the_previous_one():
    old, new = (_pem(ec.generate_private_key(ec.SECP256R1())) for _ in range(2))
    before = card_pass._parse_keys(old, "")
    token = issue_pass(before, _Card(), connection_id=SOCKET, resource=RESOURCE, number=1)
    after = card_pass._parse_keys(new, old)
    assert read_pass(after, token, connection_id=SOCKET, access_id=CARD, resource=RESOURCE).access_id == CARD
    with pytest.raises(PassNotUsable):
        read_pass(card_pass._parse_keys(new, ""), token, connection_id=SOCKET, access_id=CARD, resource=RESOURCE)


def test_a_pass_that_would_be_too_long_is_not_issued(keys):
    # Names that don't compress: deflating can't bring them under Connection Hub's limit.
    many = _Card(resource_operations={RESOURCE: tuple(
        hashlib.sha256(str(n).encode()).hexdigest()[:24] for n in range(600))})
    assert issue_pass(keys, many, connection_id=SOCKET, resource=RESOURCE, number=1) is None


# Operation names shaped like an application's: dotted words, a verb, and a short distinguishing part, so they
# compress no better than the board's own (the live admin Cards' names deflate about 3.5 to 1; these less well).
_NOUNS = ("work", "plan", "item", "note", "mail", "project", "agent", "machine", "review", "journal", "worker",
          "card", "report", "assignment", "person", "terminal", "knowledge", "release", "source", "relay")
_VERBS = ("read", "list", "create", "update", "append", "delete", "search", "index", "set", "get", "open", "close",
          "renew", "attach", "send", "settle", "receive")


def _operations(count: int) -> tuple[str, ...]:
    names = []
    for n in range(count):
        digest = hashlib.sha256(f"operation {n}".encode()).digest()
        names.append(f"{_NOUNS[digest[0] % len(_NOUNS)]}.{_NOUNS[digest[1] % len(_NOUNS)]}."
                     f"{_VERBS[digest[2] % len(_VERBS)]}_{digest[3:5].hex()}")
    return tuple(names)


def _claims(token: str) -> dict:
    payload = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


@pytest.mark.parametrize("count", [159, 221])
def test_the_largest_live_card_shape_gets_a_pass_and_reads_its_operations_back(keys, count):
    # 159 is the largest admin Card on the live board, 221 every distinct operation on any live Card. Before the
    # operations were deflated, neither got a pass. Names of this shape fit up to about 230 on one Card.
    operations = _operations(count)
    assert len(json.dumps(list(operations))) > PASS_MAX_LENGTH, "plain, these names alone pass the limit"
    card = _Card(resource_operations={RESOURCE: operations})
    token = issue_pass(keys, card, connection_id=SOCKET, resource=RESOURCE, number=1)
    assert token is not None and len(token) <= PASS_MAX_LENGTH
    assert "o" not in _claims(token) and _claims(token)["oz"], "the operations ride deflated"
    held = read_pass(keys, token, connection_id=SOCKET, access_id=CARD, resource=RESOURCE)
    assert held.resource_operations == {RESOURCE: operations}
    assert held.resource_operations_among(operations[:3]) == {RESOURCE: operations[:3]}


def _signed(keys, **changes) -> str:
    now = int(time.time())
    claims = {"conn": SOCKET, "iat": now, "exp": now + 600, "n": 1, "res": RESOURCE, "aid": CARD, "cid": "client",
              "gs": "owner", "ds": "agent", "rev": 7, "cexp": now + 7200, "g": {RESOURCE: ["use"]}, **changes}
    return sign_pass(keys.signing, claims, key_id=keys.key_id)


def test_a_pass_signed_before_with_plain_operations_is_still_read(keys):
    token = _signed(keys, o={RESOURCE: ["made.up.read", "made.up.write"]})
    held = read_pass(keys, token, connection_id=SOCKET, access_id=CARD, resource=RESOURCE)
    assert held.resource_operations == {RESOURCE: ("made.up.read", "made.up.write")}


def test_a_pass_that_inflates_past_the_cap_is_refused_and_inflated_only_after_its_signature(keys):
    # Under a kilobyte that would inflate to 256 KB, four times the cap: refused at the cap, nothing more allocated.
    bomb = base64.urlsafe_b64encode(zlib.compress(
        json.dumps({RESOURCE: ["x" * 1024] * 256}).encode(), 9)).rstrip(b"=").decode()
    token = _signed(keys, oz=bomb)
    assert len(token) <= PASS_MAX_LENGTH
    with pytest.raises(PassNotUsable) as refused:
        read_pass(keys, token, connection_id=SOCKET, access_id=CARD, resource=RESOURCE)
    assert refused.value.code == "pass_operations_too_large"
    # The same bomb under a signature that doesn't hold is never inflated: the signature is refused first.
    other = card_pass._parse_keys(_pem(ec.generate_private_key(ec.SECP256R1())), "")
    with pytest.raises(PassNotUsable) as unsigned:
        read_pass(keys, _signed(other, oz=bomb), connection_id=SOCKET, access_id=CARD, resource=RESOURCE)
    assert unsigned.value.code == "pass_key_unknown"
    # And for another socket, the binding is refused before the operations are read.
    with pytest.raises(PassNotUsable) as elsewhere:
        read_pass(keys, token, connection_id=SOCKET, access_id="aut_other0000000000", resource=RESOURCE)
    assert elsewhere.value.code == "pass_other_card"


@pytest.mark.parametrize("oz", ["", "not base64 !", base64.urlsafe_b64encode(b"not deflate").decode(),
                                base64.urlsafe_b64encode(zlib.compress(b"[1, 2]")).decode(),
                                base64.urlsafe_b64encode(zlib.compress(b'{"r": "x"}')).decode(),
                                base64.urlsafe_b64encode(zlib.compress(b'{"r": []}')[:-3]).decode()])
def test_operations_that_are_not_what_a_pass_writes_are_refused(keys, oz):
    with pytest.raises(PassNotUsable) as refused:
        read_pass(keys, _signed(keys, oz=oz), connection_id=SOCKET, access_id=CARD, resource=RESOURCE)
    assert refused.value.code == "pass_claims_incomplete"


@pytest.mark.asyncio
async def test_the_pass_key_is_read_where_the_bootstrap_makes_it(monkeypatch):
    from kdcube_ai_app.infra.secrets import deployment_bootstrap as bootstrap
    import kdcube_ai_app.apps.chat.sdk.config as config

    asked = []
    made = bootstrap._new_card_pass_key()

    async def secret(key, default=None):
        asked.append(key)
        return made if key == bootstrap.CARD_PASS_SIGNING_KEY else ""

    monkeypatch.setattr(config, "get_secret", secret)
    keys = await card_pass.pass_keys()
    assert asked == [bootstrap.CARD_PASS_SIGNING_KEY, bootstrap.CARD_PASS_PREVIOUS_KEY]
    assert keys is not None and list(keys.verifying) == [keys.key_id]
