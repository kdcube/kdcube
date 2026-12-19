# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The address question and its answer: the binding request of STUN (RFC 8489), and nothing else of it.

An end behind a router does not know the address it has outside. It asks, and the answer is the address and port the
question came from. ``answer`` is a plain function of one packet: it keeps nothing, and nothing here logs an address.
"""

from __future__ import annotations

import ipaddress
import struct

MAGIC_COOKIE = 0x2112A442
HEADER_BYTES = 20
REQUEST_MAX_BYTES = 548
"""Larger questions get no answer. Real ones are 20 to about 100 bytes."""

BINDING_REQUEST = 0x0001
BINDING_SUCCESS = 0x0101
BINDING_ERROR = 0x0111
ATTR_ERROR_CODE = 0x0009
ATTR_UNKNOWN_ATTRIBUTES = 0x000A
ATTR_XOR_MAPPED_ADDRESS = 0x0020
# What a question may carry although it must be understood: a name and its proof. This service has no accounts, asks for
# neither and does not look at them.
_IGNORED = frozenset({0x0006, 0x0008, 0x001C, 0x001E, 0x0014, 0x0015, 0x0024, 0x0025})
_OPTIONAL_FROM = 0x8000


def _attribute(kind: int, value: bytes) -> bytes:
    return struct.pack("!HH", kind, len(value)) + value + b"\0" * (-len(value) % 4)


def _message(kind: int, transaction: bytes, body: bytes) -> bytes:
    return struct.pack("!HHI", kind, len(body), MAGIC_COOKIE) + transaction + body


def _unknown(body: bytes) -> list[int] | None:
    """The attributes that must be understood and are not; None when the body is not a list of attributes."""
    found: list[int] = []
    at = 0
    while at < len(body):
        if len(body) - at < 4:
            return None
        kind, size = struct.unpack_from("!HH", body, at)
        at += 4 + size + (-size % 4)
        if at > len(body):
            return None
        if kind < _OPTIONAL_FROM and kind not in _IGNORED and kind not in found:
            found.append(kind)
    return found


def answer(packet: bytes, host: str, port: int) -> bytes | None:
    """The answer to one packet from ``host:port``, or None: no answer at all."""
    if not HEADER_BYTES <= len(packet) <= REQUEST_MAX_BYTES:
        return None
    kind, size, cookie = struct.unpack_from("!HHI", packet)
    if kind != BINDING_REQUEST or cookie != MAGIC_COOKIE or size % 4 or size != len(packet) - HEADER_BYTES:
        return None
    transaction = packet[8:HEADER_BYTES]
    unknown = _unknown(packet[HEADER_BYTES:])
    if unknown is None:
        return None
    if unknown:
        return _message(BINDING_ERROR, transaction,
                        _attribute(ATTR_ERROR_CODE, b"\0\0\x04\x14")
                        + _attribute(ATTR_UNKNOWN_ATTRIBUTES, struct.pack(f"!{len(unknown)}H", *unknown)))
    address = ipaddress.ip_address(host.split("%", 1)[0])
    # A socket for both families shows an IPv4 asker as ::ffff:a.b.c.d; the asker needs the IPv4 address.
    address = getattr(address, "ipv4_mapped", None) or address
    mask = struct.pack("!I", MAGIC_COOKIE) + transaction
    hidden = bytes(a ^ b for a, b in zip(address.packed, mask))
    return _message(BINDING_SUCCESS, transaction, _attribute(
        ATTR_XOR_MAPPED_ADDRESS,
        struct.pack("!BBH", 0, 1 if address.version == 4 else 2, port ^ (MAGIC_COOKIE >> 16)) + hidden))
