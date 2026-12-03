# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Redis custody for short-lived one-time state payloads.

Browser login and account-connect attempts live for minutes, and most of them
are abandoned: a visitor opens the sign-in page and never returns. Their
payload (the callback state, the nonce, the PKCE verifier and the return path)
therefore belongs in a store whose records expire by themselves.

``RedisOneTimeStatePayloadStore`` implements Connection Hub's
``OneTimeStateSecretStore`` protocol on Redis:

- every record carries a Redis TTL equal to its own expiry, so an abandoned
  attempt disappears with no purge, listing permission or billable resource;
- the value is sealed with AES-GCM under a key derived from a deployment
  secret and the namespace, bound to its record reference, so a Redis read
  alone does not reveal the payload and a value cannot be moved to another
  record;
- the single-use claim and the Redis restart fence stay with
  ``connection_hub.one_time_state.SecretBackedOneTimeStateStore`` and its
  run-bound pointer, unchanged.

A secret manager (for example AWS Secrets Manager) is the wrong custody for
this state: it has no expiry, it bills each record for a month however briefly
it lives, and anyone who opens a sign-in page can create one.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import inspect
import os
import re
import time
from typing import Any, Awaitable, Callable, Union

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from redis.exceptions import RedisError


SealSecret = Union[str, bytes]
SealSecretSource = Union[SealSecret, Callable[[], Union[SealSecret, Awaitable[SealSecret]]]]

_SEALED_PREFIX = "kdc1."
_NAMESPACE_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
_REF_PATTERN = re.compile(r"^[0-9a-f]{32}$")
_KEY_LABEL = b"kdcube.one-time-state.payload.v1\0"
_NONCE_BYTES = 12


class OneTimeStatePayloadError(ValueError):
    """A payload record that cannot be written or read as requested."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class OneTimeStateUnavailable(RuntimeError):
    """A one-time attempt could not be stored or read.

    ``code`` is stable and safe to show and log; ``reason`` is a short,
    user-facing sentence. Neither carries the underlying exception text, which
    is chained as ``__cause__`` for the server log only.
    """

    def __init__(self, code: str, *, reason: str) -> None:
        super().__init__(code)
        self.code = code
        self.reason = reason


_CUSTODY_FAILURES: tuple[type[BaseException], ...] = (
    OneTimeStatePayloadError,
    RedisError,
    OSError,
    TimeoutError,
)


def is_custody_failure(exc: BaseException, *extra: type[BaseException]) -> bool:
    """Whether ``exc`` means the one-time state store itself failed (Redis
    unreachable or erroring, the seal secret missing, an invalid record), as
    opposed to a caller error. ``extra`` adds the caller's own store errors."""

    return isinstance(exc, _CUSTODY_FAILURES + tuple(extra))


class RedisOneTimeStatePayloadStore:
    """``OneTimeStateSecretStore`` whose records are sealed Redis values with a TTL."""

    def __init__(
        self,
        redis: Any,
        *,
        prefix: str,
        namespace: str,
        seal_secret: SealSecretSource,
        clock: Callable[[], float] | None = None,
    ) -> None:
        normalized = str(namespace or "").strip().lower()
        if not _NAMESPACE_PATTERN.fullmatch(normalized):
            raise OneTimeStatePayloadError("one_time_payload_namespace_invalid")
        base = str(prefix or "").strip().strip(":")
        if not base:
            raise OneTimeStatePayloadError("one_time_payload_prefix_missing")
        self._redis = redis
        self._prefix = f"{base}:payload:{normalized}"
        self._namespace = normalized
        self._seal_secret = seal_secret
        self._clock = clock
        self._aead: AESGCM | None = None

    @property
    def namespace(self) -> str:
        return self._namespace

    def key(self, secret_ref: str) -> str:
        ref = str(secret_ref or "").strip().lower()
        if not _REF_PATTERN.fullmatch(ref):
            raise OneTimeStatePayloadError("one_time_payload_ref_invalid")
        return f"{self._prefix}:{ref}"

    def _now(self) -> int:
        return int((self._clock or time.time)())

    async def _cipher(self) -> AESGCM:
        if self._aead is not None:
            return self._aead
        source = self._seal_secret
        secret = source() if callable(source) else source
        if inspect.isawaitable(secret):
            secret = await secret
        raw = secret.encode("utf-8") if isinstance(secret, str) else bytes(secret or b"")
        if not raw.strip():
            raise OneTimeStatePayloadError("one_time_payload_seal_secret_missing")
        key = hmac.new(raw, _KEY_LABEL + self._namespace.encode("ascii"), hashlib.sha256).digest()
        self._aead = AESGCM(key)
        return self._aead

    def _aad(self, ref: str) -> bytes:
        return f"{self._namespace}\0{ref}".encode("ascii")

    async def set(self, *, secret_ref: str, value: str, expires_at: int) -> None:
        key = self.key(secret_ref)
        ttl = int(expires_at) - self._now()
        if ttl < 1:
            raise OneTimeStatePayloadError("one_time_payload_already_expired")
        nonce = os.urandom(_NONCE_BYTES)
        sealed = (await self._cipher()).encrypt(
            nonce,
            str(value).encode("utf-8"),
            self._aad(key.rsplit(":", 1)[-1]),
        )
        encoded = _SEALED_PREFIX + base64.urlsafe_b64encode(nonce + sealed).decode("ascii")
        await self._redis.set(key, encoded, ex=ttl)

    async def get(self, *, secret_ref: str) -> str | None:
        key = self.key(secret_ref)
        raw = await self._redis.get(key)
        if raw is None:
            return None
        text = raw.decode("ascii") if isinstance(raw, bytes) else str(raw)
        if not text.startswith(_SEALED_PREFIX):
            return None
        try:
            blob = base64.urlsafe_b64decode(text[len(_SEALED_PREFIX):].encode("ascii"))
            if len(blob) <= _NONCE_BYTES:
                return None
            opened = (await self._cipher()).decrypt(
                blob[:_NONCE_BYTES],
                blob[_NONCE_BYTES:],
                self._aad(key.rsplit(":", 1)[-1]),
            )
        except (InvalidTag, ValueError):
            # A value sealed under another secret or for another record is
            # treated as absent: the attempt restarts, nothing is revealed.
            return None
        return opened.decode("utf-8")

    async def delete(self, *, secret_ref: str) -> None:
        await self._redis.delete(self.key(secret_ref))

    async def purge_expired(self, *, now: int, limit: int) -> int:
        """Redis expires each record with its own TTL; nothing is left to purge."""

        del now, limit
        return 0


__all__ = [
    "OneTimeStatePayloadError",
    "OneTimeStateUnavailable",
    "RedisOneTimeStatePayloadStore",
    "is_custody_failure",
]
