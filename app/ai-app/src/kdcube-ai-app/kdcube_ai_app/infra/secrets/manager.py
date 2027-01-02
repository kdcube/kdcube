# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

from __future__ import annotations

import json
import logging
import os
import re
import asyncio
import threading
import time
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional
from urllib.parse import quote, urlparse

from kdcube_ai_app.infra.aws.shared_clients import shared_async_client
from kdcube_ai_app.infra.secrets import records as secret_records
from kdcube_ai_app.storage.uri import local_file_uri_path

logger = logging.getLogger("kdcube.secrets.manager")

_SECRET_INVENTORY_SUFFIX = ".__keys"
PLATFORM_SECRET_PREFIX = "platform."
PLATFORM_SECRET_INVENTORY_KEY = "platform.__keys"
BUNDLE_SECRET_INVENTORY_KEY = "bundles.__keys"
USER_SECRET_INVENTORY_KEY = "users.__keys"
DEPLOYMENT_SECRET_INVENTORY_KEYS = (
    PLATFORM_SECRET_INVENTORY_KEY,
    BUNDLE_SECRET_INVENTORY_KEY,
    USER_SECRET_INVENTORY_KEY,
)
_MAX_SECRET_INVENTORY_KEYS = 4096
_MAX_SECRET_INVENTORY_BYTES = 4 * 1024 * 1024
_MAX_SECRET_PROVIDER_KEY_CHARS = 1024
_AWS_SECRET_INVENTORY_SCHEMA = "kdcube.aws_secret_inventory.v1"
_AWS_SECRET_STRING_MAX_BYTES = 64 * 1024
_EPHEMERAL_SECRET_NAMESPACE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_EPHEMERAL_SECRET_REF = re.compile(r"^[a-f0-9]{32}$")
_EPHEMERAL_EXPIRES_AT_TAG = "kdcube:expires-at"
_EPHEMERAL_PURGE_INTERVAL_SECONDS = 300.0
_AWS_EPHEMERAL_PURGE_MAX_PAGES = 3
_EPHEMERAL_PURGE_LOCK = threading.Lock()


def _first_non_empty(*values: Any) -> Optional[str]:
    for value in values:
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return None


def _ephemeral_secret_parts(namespace: str, secret_ref: str) -> tuple[str, str]:
    clean_namespace = str(namespace or "").strip().lower()
    clean_ref = str(secret_ref or "").strip().lower()
    if not _EPHEMERAL_SECRET_NAMESPACE.fullmatch(clean_namespace):
        raise SecretsManagerError("Ephemeral secret namespace is invalid")
    if not _EPHEMERAL_SECRET_REF.fullmatch(clean_ref):
        raise SecretsManagerError("Ephemeral secret reference is invalid")
    return clean_namespace, clean_ref


def _runtime_owner(bundle_id: str | None) -> str:
    """The owner bundle of runtime records, or ``platform`` for a bundle-less caller."""
    from kdcube_ai_app.infra.secrets.runtime_file import RuntimeFileError, runtime_owner

    try:
        return runtime_owner(bundle_id)
    except RuntimeFileError:
        raise SecretsManagerError("runtime_secret_owner_invalid") from None


def _runtime_owner_segment(bundle_id: str | None, separator: str) -> str:
    """A bundle-owned record gains its owner as one segment; a platform record keeps its existing key."""
    return "" if bundle_id is None else f"{_runtime_owner(bundle_id)}{separator}"


def _ephemeral_provider_key(namespace: str, secret_ref: str, bundle_id: str | None = None) -> str:
    clean_namespace, clean_ref = _ephemeral_secret_parts(namespace, secret_ref)
    return f"platform.runtime.{_runtime_owner_segment(bundle_id, '.')}{clean_namespace}.{clean_ref}"


def _ephemeral_inventory_key(namespace: str, bundle_id: str | None = None) -> str:
    clean_namespace = str(namespace or "").strip().lower()
    if not _EPHEMERAL_SECRET_NAMESPACE.fullmatch(clean_namespace):
        raise SecretsManagerError("Ephemeral secret namespace is invalid")
    return f"platform.runtime.{_runtime_owner_segment(bundle_id, '.')}{clean_namespace}.__keys"


def _ephemeral_expires_at(value: str | None) -> int:
    try:
        payload = json.loads(value or "")
        expires_at = int(payload.get("expires_at") or 0) if isinstance(payload, dict) else 0
    except (TypeError, ValueError):
        expires_at = 0
    if expires_at <= 0:
        raise SecretsManagerError("Ephemeral secret envelope is invalid")
    return expires_at


async def _run_blocking_critical_section(fn) -> Any:
    task = asyncio.create_task(asyncio.to_thread(fn))
    cancelled = False
    while not task.done():
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        task.result()
        raise asyncio.CancelledError
    return task.result()


def _normalize_component_name(component: Optional[str]) -> str:
    raw = (component or "").strip().lower()
    if raw in {"proc", "processor", "worker", "chat-proc", "chat_proc"}:
        return "proc"
    if raw in {"ingress", "rest", "chat-rest", "chat_rest"}:
        return "ingress"
    return raw or "ingress"


def _normalize_provider_name(provider: Optional[str], *, url: Optional[str] = None) -> str:
    raw = (provider or "").strip().lower().replace("_", "-")
    if raw in {"local", "service", "sidecar", "secrets-service"}:
        return "secrets-service"
    if raw in {"aws", "aws-sm", "awssm"}:
        return "aws-sm"
    if raw in {"file", "yaml", "yaml-file", "secrets-file"}:
        return "secrets-file"
    if raw in {"memory", "in-memory", "inmemory", "none", "env", "disabled"}:
        return "in-memory"
    if raw:
        return raw
    if _first_non_empty(url):
        return "secrets-service"
    return "in-memory"


def _default_aws_sm_prefix(
    *,
    explicit: Optional[str] = None,
    tenant: Optional[str] = None,
    project: Optional[str] = None,
) -> str:
    if explicit:
        return explicit
    if tenant and project:
        return f"kdcube/{tenant}/{project}"
    return "kdcube"


def _get_httpx():
    import httpx

    return httpx


def _secret_inventory_prefix(key: str) -> str | None:
    text = str(key or "").strip()
    if not text.endswith(_SECRET_INVENTORY_SUFFIX):
        return None
    prefix = text[: -len("__keys")]
    return prefix if prefix else None


def _reject_inventory_constant(_value: str) -> None:
    raise ValueError("nonstandard inventory value")


def _parse_secret_inventory(
    raw: str | None,
    *,
    metadata_key: str,
) -> list[str]:
    prefix = _secret_inventory_prefix(metadata_key)
    if prefix is None:
        raise SecretsManagerError("Secret inventory key is invalid")
    if raw is None:
        return []
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > (
        _MAX_SECRET_INVENTORY_BYTES
    ):
        raise SecretsManagerError("Secret inventory response is invalid")
    try:
        values = json.loads(raw, parse_constant=_reject_inventory_constant)
    except (TypeError, ValueError) as exc:
        raise SecretsManagerError("Secret inventory response is invalid") from exc
    if not isinstance(values, list) or len(values) > _MAX_SECRET_INVENTORY_KEYS:
        raise SecretsManagerError("Secret inventory response is invalid")
    keys: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            raise SecretsManagerError("Secret inventory response is invalid")
        item = value.strip()
        if (
            not item
            or len(item) > _MAX_SECRET_PROVIDER_KEY_CHARS
            or not item.startswith(prefix)
            or _secret_inventory_prefix(item) is not None
        ):
            raise SecretsManagerError("Secret inventory response is invalid")
        keys.add(item)
    return sorted(keys)


def _parse_aws_deployment_inventory(raw: str | None) -> list[str]:
    if raw is None:
        raise SecretsManagerError("AWS secret inventory is not initialized")
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > (
        _AWS_SECRET_STRING_MAX_BYTES
    ):
        raise SecretsManagerError("AWS secret inventory response is invalid")
    try:
        payload = json.loads(raw, parse_constant=_reject_inventory_constant)
    except (TypeError, ValueError) as exc:
        raise SecretsManagerError("AWS secret inventory response is invalid") from exc
    if not isinstance(payload, dict) or payload.get("schema") != (
        _AWS_SECRET_INVENTORY_SCHEMA
    ):
        raise SecretsManagerError("AWS secret inventory response is invalid")
    values = payload.get("keys")
    if not isinstance(values, list) or len(values) > _MAX_SECRET_INVENTORY_KEYS:
        raise SecretsManagerError("AWS secret inventory response is invalid")
    keys: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            raise SecretsManagerError("AWS secret inventory response is invalid")
        try:
            key = validate_secret_provider_key(value)
        except SecretsManagerError as exc:
            raise SecretsManagerError(
                "AWS secret inventory response is invalid"
            ) from exc
        if _secret_inventory_prefix(key) is not None:
            raise SecretsManagerError("AWS secret inventory response is invalid")
        keys.add(key)
    if len(keys) != len(values):
        raise SecretsManagerError("AWS secret inventory response is invalid")
    return sorted(keys)


def _serialize_aws_deployment_inventory(keys: Iterable[str]) -> str:
    normalized = sorted(
        {
            validate_secret_provider_key(key)
            for key in keys
            if _secret_inventory_prefix(str(key or "").strip()) is None
        }
    )
    if len(normalized) > _MAX_SECRET_INVENTORY_KEYS:
        raise SecretsManagerWriteError("AWS secret inventory capacity exceeded")
    rendered = json.dumps(
        {"schema": _AWS_SECRET_INVENTORY_SCHEMA, "keys": normalized},
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )
    if len(rendered.encode("utf-8")) > _AWS_SECRET_STRING_MAX_BYTES:
        raise SecretsManagerWriteError("AWS secret inventory capacity exceeded")
    return rendered


class SecretsManagerError(RuntimeError):
    pass


class SecretsManagerWriteError(SecretsManagerError):
    pass


class SecretsManagerLeaseLost(SecretsManagerWriteError):
    """A durable write's cooperative lease was lost; its result is unqualified."""


@dataclass(frozen=True)
class SecretsManagerConfig:
    provider: str
    component: str
    tenant: Optional[str] = None
    project: Optional[str] = None
    url: Optional[str] = None
    token: Optional[str] = None
    admin_token: Optional[str] = None
    aws_region: Optional[str] = None
    aws_profile: Optional[str] = None
    aws_sm_prefix: str = "kdcube"
    redis_url: Optional[str] = None
    global_secrets_yaml: Optional[str] = None
    bundle_secrets_yaml: Optional[str] = None
    runtime_secrets_root: Optional[str] = None
    runtime_secret_namespaces: tuple[str, ...] = ()
    read_timeout_seconds: float = 2.0
    write_timeout_seconds: float = 5.0


class ISecretsManager(ABC):
    provider_type: str

    async def qualify_runtime_custody(self, *, namespace: str, bundle_id: str | None = None) -> bool:
        """Qualify the namespace-bound common contract, never a provider label.

        Unknown/transient adapters cannot advertise production guarantees.
        Backend implementations own storage and authenticated scope checks;
        deployment replacement/negative-reader evidence remains host-owned.
        """
        return False

    async def qualify_host_vault(self) -> bool:
        """Confirm the running secrets-service backend, not a configuration label.

        Other provider implementations do not attest a host-vault broker.
        This is a reachability/backend check, not ACL or restart proof.
        """
        return False

    @abstractmethod
    async def get_secret(self, key: str) -> Optional[str]:
        raise NotImplementedError

    async def get_secret_strict(self, key: str) -> Optional[str]:
        """Read a key while distinguishing absence from provider failure.

        Providers whose normal reads already raise on failure inherit this
        default. A provider with compatibility-oriented tolerant reads must
        override this method.
        """

        return await self.get_secret(key)

    async def list_secret_keys(self, metadata_key: str) -> list[str]:
        """Return one provider-derived inventory without exposing values."""

        metadata_key = validate_secret_provider_key(
            metadata_key,
            require_inventory=True,
        )
        raw = await self.get_secret_strict(metadata_key)
        return _parse_secret_inventory(raw, metadata_key=metadata_key)

    async def list_all_secret_keys(self) -> list[str]:
        """Return the explicit union of platform, bundle, and user keys."""

        keys: set[str] = set()
        for metadata_key in DEPLOYMENT_SECRET_INVENTORY_KEYS:
            keys.update(await self.list_secret_keys(metadata_key))
        return sorted(keys)

    def can_write(self) -> bool:
        return False

    async def set_secret(self, key: str, value: str) -> None:
        raise SecretsManagerWriteError(f"{self.provider_type} provider does not support writes")

    async def create_bundle_secret(self, key: str, value: str) -> bool:
        """Create a durable bundle key only if absent, returning whether created.

        This is deployment bootstrap, separate from runtime ephemeral custody.
        Providers must preserve existing values and refuse unavailable storage;
        there is deliberately no read-then-set fallback.
        """
        raise SecretsManagerWriteError("Provider does not support create-only bundle secrets")

    async def delete_secret(self, key: str) -> None:
        raise SecretsManagerWriteError(f"{self.provider_type} provider does not support deletes")

    async def set_many(self, values: Mapping[str, str]) -> None:
        for key, value in values.items():
            await self.set_secret(key, value)

    async def delete_many(self, keys: Iterable[str]) -> None:
        for key in keys:
            await self.delete_secret(key)

    async def drop_empty_user_folders(self, user_id: str) -> int:
        """After a person's secrets are deleted: what a provider keeps under their name although it holds nothing."""
        return 0

    def _claim_ephemeral_purge(self, namespace: str, bundle_id: str | None = None) -> bool:
        """Throttle cleanup per manager, owner and namespace in this host process."""

        clean_namespace, _ = _ephemeral_secret_parts(namespace, "0" * 32)
        clean_namespace = f"{_runtime_owner(bundle_id)}/{clean_namespace}"
        moment = time.monotonic()
        with _EPHEMERAL_PURGE_LOCK:
            due_by_namespace = getattr(self, "_ephemeral_purge_after", None)
            if not isinstance(due_by_namespace, dict):
                due_by_namespace = {}
                self._ephemeral_purge_after = due_by_namespace
            if moment < float(due_by_namespace.get(clean_namespace) or 0.0):
                return False
            # Claim before I/O so concurrent login starts do not all scan the
            # provider. A failed best-effort purge is retried after the same
            # bounded interval, outside the login-start critical path.
            due_by_namespace[clean_namespace] = (
                moment + _EPHEMERAL_PURGE_INTERVAL_SECONDS
            )
            return True

    async def set_ephemeral_secret(
        self,
        *,
        namespace: str,
        bundle_id: str | None = None,
        secret_ref: str,
        value: str,
        expires_at: int,
    ) -> None:
        """Create one short-lived runtime secret outside tracked descriptors."""

        del expires_at
        await self.set_secret(_ephemeral_provider_key(namespace, secret_ref, bundle_id), value)

    async def create_ephemeral_secret(
        self,
        *,
        namespace: str,
        bundle_id: str | None = None,
        secret_ref: str,
        value: str,
        expires_at: int,
    ) -> bool:
        """Atomically create one runtime secret without replacing a record."""

        del namespace, bundle_id, secret_ref, value, expires_at
        raise SecretsManagerWriteError(
            f"{self.provider_type} provider does not support create-only runtime secrets"
        )

    async def get_ephemeral_secret(
        self,
        *,
        namespace: str,
        bundle_id: str | None = None,
        secret_ref: str,
    ) -> Optional[str]:
        return await self.get_secret_strict(
            _ephemeral_provider_key(namespace, secret_ref, bundle_id)
        )

    async def delete_ephemeral_secret(
        self,
        *,
        namespace: str,
        bundle_id: str | None = None,
        secret_ref: str,
    ) -> None:
        await self.delete_secret(_ephemeral_provider_key(namespace, secret_ref, bundle_id))

    async def purge_expired_ephemeral_secrets(
        self,
        *,
        namespace: str,
        bundle_id: str | None = None,
        now: int,
        limit: int = 100,
    ) -> int:
        """Delete expired host-vault records without exposing their values."""

        clean_namespace, _ = _ephemeral_secret_parts(namespace, "0" * 32)
        if not self._claim_ephemeral_purge(clean_namespace, bundle_id):
            return 0
        prefix = f"platform.runtime.{_runtime_owner_segment(bundle_id, '.')}{clean_namespace}."
        keys = await self.list_secret_keys(_ephemeral_inventory_key(namespace, bundle_id))
        removed = 0
        for key in keys:
            if removed >= max(1, int(limit)):
                break
            if not key.startswith(prefix) or not _EPHEMERAL_SECRET_REF.fullmatch(key[len(prefix):]):
                continue
            raw = await self.get_secret_strict(key)
            if raw is None or _ephemeral_expires_at(raw) > int(now):
                continue
            await self.delete_secret(key)
            removed += 1
        return removed

    async def get_user_secret(self, *, user_id: str, key: str, bundle_id: str | None = None) -> Optional[str]:
        return await self.get_secret(build_user_secret_key(user_id=user_id, key=key, bundle_id=bundle_id))

    async def set_user_secret(self, *, user_id: str, key: str, value: str, bundle_id: str | None = None) -> None:
        await self.set_secret(build_user_secret_key(user_id=user_id, key=key, bundle_id=bundle_id), value)

    async def delete_user_secret(self, *, user_id: str, key: str, bundle_id: str | None = None) -> None:
        await self.delete_secret(build_user_secret_key(user_id=user_id, key=key, bundle_id=bundle_id))

    async def list_user_secret_keys(self, *, user_id: str, bundle_id: str | None = None) -> list[str]:
        return await self.list_secret_keys(
            build_user_secret_metadata_key(user_id=user_id, bundle_id=bundle_id)
        )


class InMemorySecretsManager(ISecretsManager):
    provider_type = "in-memory"

    def __init__(self) -> None:
        self._data: dict[str, str] = {}
        self._lock = threading.RLock()

    async def get_secret(self, key: str) -> Optional[str]:
        key = validate_secret_provider_key(key)
        with self._lock:
            prefix = _secret_inventory_prefix(key)
            if prefix is not None:
                keys = sorted(
                    item
                    for item in self._data
                    if item.startswith(prefix)
                    and _secret_inventory_prefix(item) is None
                )
                return json.dumps(keys, ensure_ascii=False) if keys else None
            return self._data.get(key)

    def can_write(self) -> bool:
        return True

    async def set_secret(self, key: str, value: str) -> None:
        key = validate_secret_provider_key(key)
        with self._lock:
            if _secret_inventory_prefix(key) is not None:
                return
            self._data[key] = value

    async def create_bundle_secret(self, key: str, value: str) -> bool:
        key = validate_secret_provider_key(key)
        if _split_bundle_secret_key(key) is None or _secret_inventory_prefix(key) is not None:
            raise SecretsManagerWriteError("Create-only write requires a bundle secret key")
        with self._lock:
            if key in self._data:
                return False
            self._data[key] = value
            return True

    async def delete_secret(self, key: str) -> None:
        key = validate_secret_provider_key(key)
        with self._lock:
            if _secret_inventory_prefix(key) is not None:
                return
            self._data.pop(key, None)

    async def create_ephemeral_secret(
        self,
        *,
        namespace: str,
        bundle_id: str | None = None,
        secret_ref: str,
        value: str,
        expires_at: int,
    ) -> bool:
        del expires_at
        key = _ephemeral_provider_key(namespace, secret_ref, bundle_id)
        with self._lock:
            if key in self._data:
                return False
            self._data[key] = value
            return True


def _split_bundle_secret_key(key: str) -> tuple[str, str] | None:
    prefix = "bundles."
    marker = ".secrets."
    if not isinstance(key, str) or not key.startswith(prefix):
        return None
    rest = key[len(prefix):]
    idx = rest.find(marker)
    if idx < 0:
        return None
    bundle_id = rest[:idx].strip()
    tail = rest[idx + len(marker):].strip()
    if not bundle_id or not tail:
        return None
    return bundle_id, tail


def _split_platform_secret_key(key: str) -> str | None:
    if not isinstance(key, str) or not key.startswith(PLATFORM_SECRET_PREFIX):
        return None
    tail = key[len(PLATFORM_SECRET_PREFIX) :].strip()
    return tail or None


def build_user_secret_key(*, user_id: str, key: str, bundle_id: str | None = None) -> str:
    resolved_user_id = str(user_id or "").strip()
    resolved_key = str(key or "").strip().strip(".")
    if not resolved_user_id or not resolved_key:
        raise SecretsManagerError("User secret key requires non-empty user_id and key")
    if bundle_id is not None:
        resolved_bundle_id = str(bundle_id or "").strip()
        if not resolved_bundle_id:
            raise SecretsManagerError("User bundle secret key requires non-empty bundle_id")
        return f"users.{resolved_user_id}.bundles.{resolved_bundle_id}.secrets.{resolved_key}"
    return f"users.{resolved_user_id}.secrets.{resolved_key}"


def build_user_secret_metadata_key(*, user_id: str, bundle_id: str | None = None) -> str:
    return build_user_secret_key(user_id=user_id, key="__keys", bundle_id=bundle_id)


# CreateSecret allows letters, digits and /_+=.@-. Reserve "=" for UTF-8 byte escapes
# and encode "/" so an identifier occupies exactly one segment. Keep this codec and
# user-path selection in sync with the standalone config CLI's aws_sm_secrets module.
_AWS_SM_SEGMENT_PLAIN = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_+.@")
_AWS_SM_LEGACY_USER_PLAIN = _AWS_SM_SEGMENT_PLAIN | {"="}


def aws_sm_name_segment(value: str) -> str:
    return "".join(
        char if char in _AWS_SM_SEGMENT_PLAIN else "".join(f"={byte:02X}" for byte in char.encode("utf-8"))
        for char in value
    )


def aws_sm_name_segment_value(segment: str) -> str:
    raw = bytearray()
    index = 0
    while index < len(segment):
        char = segment[index]
        if char == "=":
            digits = segment[index + 1:index + 3]
            if len(digits) != 2 or any(digit not in "0123456789ABCDEF" for digit in digits):
                raise SecretsManagerError(f"AWS secret name segment {segment!r} has a malformed escape")
            raw.append(int(digits, 16))
            index += 3
        elif char in _AWS_SM_SEGMENT_PLAIN:
            raw.extend(char.encode("utf-8"))
            index += 1
        else:
            raise SecretsManagerError(f"AWS secret name segment {segment!r} has an unencoded character")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise SecretsManagerError(f"AWS secret name segment {segment!r} is not UTF-8") from None


def aws_sm_user_path(user_id: str) -> str:
    """Preserve valid stored names and isolate escaped users from literal legacy IDs."""
    if all(char in _AWS_SM_LEGACY_USER_PLAIN for char in user_id):
        return user_id
    # Every escaped ID contains "=", so it cannot collide with the legacy user's
    # literal "secrets" or "bundles" branch beneath users/encoded/.
    return f"encoded/{aws_sm_name_segment(user_id)}"


def _split_user_secret_key(key: str) -> tuple[str, str | None, str] | None:
    prefix = "users."
    marker_bundle = ".bundles."
    marker_secrets = ".secrets."
    if not isinstance(key, str) or not key.startswith(prefix):
        return None
    rest = key[len(prefix):]
    bundle_idx = rest.find(marker_bundle)
    secrets_idx = rest.find(marker_secrets)
    if secrets_idx < 0:
        return None
    if bundle_idx >= 0 and bundle_idx < secrets_idx:
        user_id = rest[:bundle_idx].strip()
        remainder = rest[bundle_idx + len(marker_bundle):]
        inner_secrets_idx = remainder.find(marker_secrets)
        if inner_secrets_idx < 0:
            return None
        bundle_id = remainder[:inner_secrets_idx].strip()
        tail = remainder[inner_secrets_idx + len(marker_secrets):].strip()
        if not user_id or not bundle_id or not tail:
            return None
        return user_id, bundle_id, tail
    user_id = rest[:secrets_idx].strip()
    tail = rest[secrets_idx + len(marker_secrets):].strip()
    if not user_id or not tail:
        return None
    return user_id, None, tail


def validate_secret_provider_key(
    key: str,
    *,
    require_inventory: bool = False,
) -> str:
    """Validate one canonical provider key without inferring its scope."""

    if not isinstance(key, str):
        raise SecretsManagerError("Secret provider key must be text")
    text = key.strip()
    if (
        not text
        or text != key
        or len(text) > _MAX_SECRET_PROVIDER_KEY_CHARS
        or ".." in text
    ):
        raise SecretsManagerError("Secret provider key is invalid")
    inventory = _secret_inventory_prefix(text) is not None
    if require_inventory and not inventory:
        raise SecretsManagerError("Secret inventory key is invalid")

    if text in {BUNDLE_SECRET_INVENTORY_KEY, USER_SECRET_INVENTORY_KEY}:
        return text
    if _split_platform_secret_key(text) is not None:
        return text
    if _split_bundle_secret_key(text) is not None:
        return text
    if _split_user_secret_key(text) is not None:
        return text
    raise SecretsManagerError(
        "Secret provider key must use platform.*, bundles.*.secrets.*, or users.*"
    )


def _flatten_mapping(prefix: str, node: Any, out: dict[str, str], *, invalid: list[str] | None = None) -> None:
    """Flatten a nested secrets document; a secret record (``_secret: v1``) is one key (see ``records``).

    With ``invalid``, a malformed record's key is collected there and logged by name (never a value or field), and
    every other key still reads. Without it the document is refused, naming the key: a migration must not move
    half a document.
    """
    if invalid is None:
        try:
            secret_records.flatten(prefix, node, out)
        except secret_records.SecretRecordError as exc:
            raise SecretsManagerError(f"Secrets document holds an invalid secret record: {exc}") from None
        return
    found: list[str] = []
    secret_records.flatten(prefix, node, out, invalid=found)
    for key in found:
        logger.warning("Secret record skipped: code=%s key=%s", secret_records.RECORD_INVALID, key)
    invalid.extend(found)


def _flatten_global_secrets_descriptor(
    data: Mapping[str, Any], *, invalid: list[str] | None = None
) -> dict[str, str]:
    root = data.get("secrets") if isinstance(data.get("secrets"), dict) else data
    invalid_roots = sorted(
        str(key)
        for key in root
        if str(key) not in {"platform", "users"}
    )
    if invalid_roots:
        raise SecretsManagerError(
            "secrets.yaml contains unqualified or misplaced roots; run the "
            "platform namespace migration"
        )
    flattened: dict[str, str] = {}
    _flatten_mapping("", root, flattened, invalid=invalid)
    return flattened


def _flatten_bundle_secrets_descriptor(
    data: Mapping[str, Any], *, invalid: list[str] | None = None
) -> dict[str, str]:
    flattened: dict[str, str] = {}
    root = data.get("bundles") if isinstance(data.get("bundles"), dict) else data
    items = root.get("items") if isinstance(root, dict) else None
    if not isinstance(items, list):
        return flattened
    for item in items:
        if not isinstance(item, dict):
            continue
        bundle_id = str(item.get("id") or "").strip()
        if not bundle_id:
            continue
        secrets_block = item.get("secrets")
        if secrets_block is None:
            continue
        _flatten_mapping(f"bundles.{bundle_id}.secrets", secrets_block, flattened, invalid=invalid)
    return flattened


def _secret_inventory_metadata(flattened: Mapping[str, str]) -> dict[str, str]:
    keys_by_inventory: dict[str, set[str]] = {}
    for key in flattened:
        if _secret_inventory_prefix(key) is not None:
            continue
        bundle = _split_bundle_secret_key(key)
        if bundle is not None:
            bundle_id, _tail = bundle
            keys_by_inventory.setdefault(BUNDLE_SECRET_INVENTORY_KEY, set()).add(
                key
            )
            metadata_key = f"bundles.{bundle_id}.secrets.__keys"
        else:
            user = _split_user_secret_key(key)
            if user is None:
                if _split_platform_secret_key(key) is None:
                    continue
                keys_by_inventory.setdefault(
                    PLATFORM_SECRET_INVENTORY_KEY,
                    set(),
                ).add(key)
                continue
            user_id, bundle_id, _tail = user
            keys_by_inventory.setdefault(USER_SECRET_INVENTORY_KEY, set()).add(key)
            metadata_key = build_user_secret_metadata_key(
                user_id=user_id,
                bundle_id=bundle_id,
            )
        keys_by_inventory.setdefault(metadata_key, set()).add(key)
    return {
        metadata_key: json.dumps(sorted(keys), ensure_ascii=False)
        for metadata_key, keys in keys_by_inventory.items()
    }


def _parse_secret_mapping_payload(raw: str | None) -> dict[str, Any] | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except Exception:
        try:
            yaml = _yaml_module()
            parsed = yaml.safe_load(text)
        except Exception:
            return None
    return parsed if isinstance(parsed, dict) else None


def _resolve_nested_value(root: Any, path: str) -> Any:
    """The leaf at ``path``: a record's value, never a member of it; None beneath a record or when absent."""
    try:
        return secret_records.resolve(root, path)
    except secret_records.SecretRecordError as exc:
        raise SecretsManagerError(f"Secret {path!r} is an invalid secret record") from exc


def _storage_backend_and_key_from_uri(storage_uri: str) -> tuple[str, str]:
    raw = str(storage_uri or "").strip()
    if not raw:
        raise SecretsManagerError("Secrets file URI is empty")

    parsed = urlparse(raw)
    if parsed.scheme == "s3":
        bucket = (parsed.netloc or "").strip()
        key = (parsed.path or "").lstrip("/")
        if not bucket or not key:
            raise SecretsManagerError(f"Invalid S3 secrets file URI: {storage_uri}")
        prefix, _, leaf = key.rpartition("/")
        backend_uri = f"s3://{bucket}/{prefix}" if prefix else f"s3://{bucket}"
        return backend_uri, leaf

    file_path = local_file_uri_path(raw) if parsed.scheme == "file" else raw
    resolved = Path(file_path).expanduser().resolve()
    if not resolved.name:
        raise SecretsManagerError(f"Secrets file URI must point to a file: {storage_uri}")
    backend_uri = resolved.parent.as_uri()
    return backend_uri, resolved.name


def _yaml_module():
    try:
        import yaml  # type: ignore
    except Exception as exc:
        raise SecretsManagerError("PyYAML is required for the secrets-file provider") from exc
    return yaml


def _load_yaml_mapping_from_storage(storage_uri: str, *, missing_ok: bool = False) -> dict[str, Any]:
    yaml = _yaml_module()

    from kdcube_ai_app.storage.storage import create_storage_backend

    backend_uri, key = _storage_backend_and_key_from_uri(storage_uri)
    backend = create_storage_backend(backend_uri)
    try:
        # A store that does not answer raises here: read as "no such file" it would look like an empty one.
        if missing_ok and not backend.exists(key):
            return {}
        raw = backend.read_text(key)
    except Exception as exc:
        raise SecretsManagerError(f"Failed to read secrets descriptor: {storage_uri}") from exc

    try:
        # Prefer the libyaml-backed loader when available; it is semantically
        # equivalent to SafeLoader and substantially faster on large documents.
        c_safe_loader = getattr(yaml, "CSafeLoader", None)
        if c_safe_loader is not None:
            payload = yaml.load(raw, Loader=c_safe_loader) or {}
        else:
            payload = yaml.safe_load(raw) or {}
    except Exception as exc:
        raise SecretsManagerError(f"Failed to parse secrets YAML: {storage_uri}") from exc
    if not isinstance(payload, dict):
        raise SecretsManagerError(f"Secrets YAML must contain a mapping at top level: {storage_uri}")
    return payload


def _write_yaml_mapping_to_storage(storage_uri: str, payload: Mapping[str, Any]) -> None:
    yaml = _yaml_module()

    from kdcube_ai_app.storage.storage import create_storage_backend

    try:
        rendered = yaml.safe_dump(dict(payload), allow_unicode=True, sort_keys=False)
        parsed = urlparse(str(storage_uri or "").strip())
        if parsed.scheme in {"", "file"}:
            raw = str(storage_uri or "").strip()
            file_path = local_file_uri_path(raw) if parsed.scheme == "file" else raw
            resolved = Path(file_path).expanduser().resolve()
            resolved.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = resolved.with_name(f".{resolved.name}.tmp-{os.getpid()}-{uuid.uuid4().hex}")
            fd = -1
            try:
                fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                if os.name == "posix":
                    os.fchmod(fd, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    fd = -1
                    handle.write(rendered)
                    handle.flush()
                    os.fsync(handle.fileno())
                tmp_path.replace(resolved)
                if os.name == "posix":
                    resolved.chmod(0o600)
            finally:
                if fd >= 0:
                    os.close(fd)
                if tmp_path.exists():
                    tmp_path.unlink(missing_ok=True)
            return

        backend_uri, key = _storage_backend_and_key_from_uri(storage_uri)
        backend = create_storage_backend(backend_uri)
        backend.write_text(key, rendered)
    except Exception as exc:
        raise SecretsManagerWriteError(f"Failed to write secrets descriptor: {storage_uri}") from exc


def _set_nested_value(root: dict[str, Any], path: str, value: str) -> None:
    """Set a leaf; a record keeps its metadata; a write beneath a record is refused (see ``records``)."""
    try:
        secret_records.set_value(root, path, value)
    except secret_records.SecretRecordError as exc:
        if str(exc) == "secret_key_path_empty":
            raise SecretsManagerWriteError("Secret key path is empty") from exc
        raise SecretsManagerWriteError(f"{exc}: {path!r}") from exc


def _delete_nested_value(root: dict[str, Any], path: str) -> None:
    """Delete a leaf (a record whole) and prune emptied namespaces; a delete beneath a record is refused."""
    try:
        secret_records.delete(root, path)
    except secret_records.SecretRecordError as exc:
        raise SecretsManagerWriteError(f"{exc}: {path!r}") from exc


def _global_descriptor_root(data: dict[str, Any]) -> dict[str, Any]:
    root = data.get("secrets")
    if isinstance(root, dict):
        return root
    return data


def _bundle_descriptor_items(data: dict[str, Any]) -> list[dict[str, Any]]:
    bundles_root = data.get("bundles")
    if not isinstance(bundles_root, dict):
        bundles_root = {}
        data["bundles"] = bundles_root
    bundles_root.setdefault("version", "1")
    items = bundles_root.get("items")
    if not isinstance(items, list):
        items = []
        bundles_root["items"] = items
    if any(not isinstance(item, dict) for item in items):
        items = [item for item in items if isinstance(item, dict)]
        bundles_root["items"] = items
    return items


def _find_bundle_item(items: list[dict[str, Any]], bundle_id: str) -> dict[str, Any] | None:
    for item in items:
        if str(item.get("id") or "").strip() == bundle_id:
            return item
    return None


def resolve_runtime_secrets_root(
    runtime_secrets_root: str | None,
    *,
    global_secrets_yaml: str | None = None,
    bundle_secrets_yaml: str | None = None,
) -> str | None:
    """The secrets-file root for runtime records and per-user secrets.

    An explicit ``secrets.runtime.root`` wins. Otherwise the root is ``<folder of the secrets yaml>/secrets``
    (the global yaml first, then the bundle yaml), when that yaml is a local file. A remote or absent yaml
    gives ``None``. The root itself is created and checked (0700, owner, no symlink) on use.
    """
    explicit = _first_non_empty(runtime_secrets_root)
    if explicit:
        return explicit
    for uri in (global_secrets_yaml, bundle_secrets_yaml):
        raw = _first_non_empty(uri)
        if not raw:
            continue
        parsed = urlparse(raw)
        if parsed.scheme not in {"", "file"}:
            continue
        path = local_file_uri_path(raw) if parsed.scheme == "file" else raw
        return str(Path(path).expanduser().resolve().parent / "secrets")
    return None


def _is_user_secret_key(key: str) -> bool:
    """Per-user and app (bundle) secret keys: the secrets-file provider keeps them in the folder."""
    return (key in (USER_SECRET_INVENTORY_KEY, BUNDLE_SECRET_INVENTORY_KEY) or key.startswith("users.")
            or _split_bundle_secret_key(key) is not None)


class SecretsFileSecretsManager(ISecretsManager):
    provider_type = "secrets-file"
    _LOCK_TTL_SECONDS = 30
    _LOCK_WAIT_SECONDS = 10.0

    def __init__(self, config: SecretsManagerConfig) -> None:
        import kdcube_ai_app.infra.namespaces as namespaces

        self._global_uri = _first_non_empty(config.global_secrets_yaml)
        self._bundle_uri = _first_non_empty(config.bundle_secrets_yaml)
        if not self._global_uri and not self._bundle_uri:
            raise SecretsManagerError(
                "secrets-file provider requires GLOBAL_SECRETS_YAML and/or BUNDLE_SECRETS_YAML"
            )
        self._tenant = _first_non_empty(config.tenant) or "home"
        self._project = _first_non_empty(config.project) or "default-project"
        self._redis_url = _first_non_empty(config.redis_url)
        self._lock_key = namespaces.CONFIG.BUNDLES.SECRETS_FILE_LOCK_FMT.format(
            tenant=self._tenant,
            project=self._project,
        )
        self._lock = threading.RLock()
        self._redis = None

        # Runtime records and per-user secrets are not descriptor values. They live
        # under a dedicated persistent root: the configured one, else the default
        # <folder of the secrets yaml>/secrets. Runtime namespaces stay exact grants.
        self._runtime_secrets_root = resolve_runtime_secrets_root(
            config.runtime_secrets_root,
            global_secrets_yaml=self._global_uri,
            bundle_secrets_yaml=self._bundle_uri,
        )
        self._runtime_secret_namespaces = config.runtime_secret_namespaces

    def _load_current_data(self, invalid: list[str] | None = None) -> dict[str, str]:
        """Every key of both descriptors. A malformed record is skipped (its key goes to ``invalid``), so one bad
        record never takes down the other secrets."""
        invalid = [] if invalid is None else invalid
        merged: dict[str, str] = {}
        if self._global_uri:
            global_flat = _flatten_global_secrets_descriptor(
                _load_yaml_mapping_from_storage(self._global_uri, missing_ok=True), invalid=invalid
            )
            global_flat = {
                key: value
                for key, value in global_flat.items()
                if _secret_inventory_prefix(key) is None
            }
            merged.update(global_flat)
            merged.update(_secret_inventory_metadata(global_flat))
        if self._bundle_uri:
            bundle_flat = _flatten_bundle_secrets_descriptor(
                _load_yaml_mapping_from_storage(self._bundle_uri, missing_ok=True), invalid=invalid
            )
            bundle_flat = {
                key: value
                for key, value in bundle_flat.items()
                if _secret_inventory_prefix(key) is None
            }
            merged.update(bundle_flat)
            merged.update(_secret_inventory_metadata(bundle_flat))
        return merged

    def _get_redis(self):
        if not self._redis_url:
            return None
        if self._redis is not None:
            return self._redis
        try:
            from kdcube_ai_app.infra.redis.client import get_async_redis_client

            self._redis = get_async_redis_client(self._redis_url, decode_responses=True)
        except Exception:
            logger.debug("Failed to initialize Redis client for secrets-file provider", exc_info=True)
            self._redis = None
        return self._redis

    async def _acquire_distributed_lock(self) -> tuple[Any, str] | tuple[None, None]:
        redis = self._get_redis()
        if redis is None:
            return None, None
        token = uuid.uuid4().hex
        start = time.time()
        while (time.time() - start) < self._LOCK_WAIT_SECONDS:
            try:
                acquired = bool(await redis.set(self._lock_key, token, nx=True, ex=self._LOCK_TTL_SECONDS))
            except Exception:
                acquired = False
            if acquired:
                return redis, token
            await asyncio.sleep(0.25)
        raise SecretsManagerWriteError("Failed to acquire distributed secrets-file write lock")

    async def _release_distributed_lock(self, redis, token: str | None) -> None:
        if redis is None or not token:
            return
        try:
            await redis.eval(
                "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end",
                1,
                self._lock_key,
                token,
            )
        except Exception:
            logger.debug("Failed to release distributed secrets-file write lock", exc_info=True)

    async def get_secret(self, key: str) -> Optional[str]:
        key = validate_secret_provider_key(key)
        if _is_user_secret_key(key):
            return await asyncio.to_thread(self._read_user_secret, key)

        def read_value() -> Optional[str]:
            invalid: list[str] = []
            with self._lock:
                value = self._load_current_data(invalid).get(key)
            if key in invalid:
                raise SecretsManagerError(f"{secret_records.RECORD_INVALID}: {key}")
            return value

        return await asyncio.to_thread(read_value)

    def can_write(self) -> bool:
        return True

    def _user_store(self):
        """Per-user and app secrets: <root>/<bundle>/users/<user>/<key>.json and <root>/<bundle>/<key>.json,
        never the descriptor yaml: a person's secrets and what bundles.secrets.yaml held are read from
        folders."""
        from kdcube_ai_app.infra.secrets.user_secret_files import UserSecretFileStore

        if not self._runtime_secrets_root:
            raise SecretsManagerWriteError("user_secret_storage_unavailable")
        runtime_root = Path(self._runtime_secrets_root).resolve()
        for uri in (self._global_uri, self._bundle_uri):
            parsed = urlparse(uri or "")
            if parsed.scheme == "file" and runtime_root == Path(local_file_uri_path(uri)).resolve().parent:
                raise SecretsManagerWriteError("runtime_secret_storage_must_be_separate")
        return UserSecretFileStore(root=self._runtime_secrets_root)

    def _user_secret_call(self, operation: str, key: str, value: str | None = None):
        from kdcube_ai_app.infra.secrets.user_secret_files import UserSecretFileError

        try:
            store = self._user_store()
            if key == USER_SECRET_INVENTORY_KEY:
                return store.list_keys()
            if key == BUNDLE_SECRET_INVENTORY_KEY:
                return store.list_app_keys()
            bundle_match = _split_bundle_secret_key(key)
            if bundle_match is not None:
                bundle_id, tail = bundle_match
                if tail == "__keys":
                    return store.list_app_keys(bundle_id=bundle_id)
                if operation == "set":
                    return store.set_app(bundle_id=bundle_id, key=tail, value=value)
                return getattr(store, f"{operation}_app")(bundle_id=bundle_id, key=tail)
            user_id, bundle_id, tail = _split_user_secret_key(key)
            if tail == "__keys":
                return store.list_keys(user_id=user_id, bundle_id=bundle_id)
            call = getattr(store, operation)
            if operation == "set":
                return call(user_id=user_id, bundle_id=bundle_id, key=tail, value=value)
            return call(user_id=user_id, bundle_id=bundle_id, key=tail)
        except UserSecretFileError as exc:
            raise SecretsManagerWriteError(str(exc)) from None

    async def create_bundle_secret(self, key: str, value: str) -> bool:
        key = validate_secret_provider_key(key)
        bundle = _split_bundle_secret_key(key)
        if bundle is None or _secret_inventory_prefix(key) is not None:
            raise SecretsManagerWriteError("Create-only write requires a bundle secret key")
        from kdcube_ai_app.infra.secrets.user_secret_files import UserSecretFileError

        def create() -> bool:
            try:
                return self._user_store().create_app(bundle_id=bundle[0], key=bundle[1], value=value)
            except UserSecretFileError:
                raise SecretsManagerWriteError("Bundle secret storage is unavailable") from None

        return await _run_blocking_critical_section(create)

    def secret_source(self, key: str) -> Path | None:
        """The exact file a key's value is read from, for a file-validated cache; None when the value
        is not file-backed here (inventories, a remote yaml): such callers keep their time-bounded cache."""
        from kdcube_ai_app.infra.secrets.user_secret_files import UserSecretFileError

        try:
            key = validate_secret_provider_key(key)
            if _secret_inventory_prefix(key) is not None or key in (USER_SECRET_INVENTORY_KEY,
                                                                     BUNDLE_SECRET_INVENTORY_KEY):
                return None
            if _is_user_secret_key(key):
                store = self._user_store()
                bundle = _split_bundle_secret_key(key)
                if bundle is not None:
                    return store.app_path(bundle_id=bundle[0], key=bundle[1])
                user_id, bundle_id, tail = _split_user_secret_key(key)
                return store.user_path(user_id=user_id, bundle_id=bundle_id, key=tail)
            uri = self._global_uri or ""
            parsed = urlparse(uri)
            if not uri or parsed.scheme not in {"", "file"}:
                return None
            return Path(local_file_uri_path(uri) if parsed.scheme == "file" else uri).expanduser().resolve()
        except (SecretsManagerError, UserSecretFileError, ValueError):
            return None

    def secret_miss_signal(self, key: str) -> tuple | None:
        """The content signal under which a not-set platform secret may be remembered.

        A content hash, and only when the secrets are in files. Only a platform key read
        from the local secrets yaml files has one: the sha256 of the bytes of GLOBAL_SECRETS_YAML and of
        BUNDLE_SECRETS_YAML (both feed _load_current_data), "absent" for a file that does not exist. A key
        kept in a per-secret record file has none (its miss is decided by the file's existence on each
        lookup), nor does an inventory or a remote yaml.
        """
        import hashlib

        try:
            key = validate_secret_provider_key(key)
        except (SecretsManagerError, ValueError):
            return None
        if (_secret_inventory_prefix(key) is not None or key in (USER_SECRET_INVENTORY_KEY, BUNDLE_SECRET_INVENTORY_KEY)
                or _is_user_secret_key(key)):
            return None
        digests = []
        for uri in (self._global_uri, self._bundle_uri):
            if not uri:
                digests.append("unset")
                continue
            parsed = urlparse(uri)
            if parsed.scheme not in {"", "file"}:
                return None
            path = Path(local_file_uri_path(uri) if parsed.scheme == "file" else uri).expanduser()
            try:
                digests.append(hashlib.sha256(path.read_bytes()).hexdigest())
            except FileNotFoundError:
                digests.append("absent")
            except OSError:
                return None
        return ("sha256", *digests)

    def _read_user_secret(self, key: str) -> Optional[str]:
        result = self._user_secret_call("get", key)
        if isinstance(result, list):
            return json.dumps(result, ensure_ascii=False) if result else None
        return result

    async def set_secret(self, key: str, value: str) -> None:
        await self.set_many({key: value})

    async def delete_secret(self, key: str) -> None:
        await self.delete_many([key])

    @staticmethod
    def _ephemeral_secrets_are_unsupported() -> SecretsManagerWriteError:
        return SecretsManagerWriteError(
            "secrets-file cannot store short-lived runtime secrets in tracked descriptors"
        )

    def _runtime_store(self, namespace: str, bundle_id: str | None):
        from kdcube_ai_app.infra.secrets.runtime_file import RuntimeFileStore

        if not self._runtime_secrets_root:
            raise self._ephemeral_secrets_are_unsupported()
        runtime_root = Path(self._runtime_secrets_root).resolve()
        for uri in (self._global_uri, self._bundle_uri):
            parsed = urlparse(uri or "")
            if parsed.scheme == "file" and runtime_root == Path(local_file_uri_path(uri)).resolve().parent:
                raise SecretsManagerWriteError("runtime_secret_storage_must_be_separate")
        # <root>/<owner bundle or platform>/<namespace>/<ref>.json.
        return RuntimeFileStore(
            root=self._runtime_secrets_root,
            namespace=namespace,
            authorized_namespaces=self._runtime_secret_namespaces,
            owner=bundle_id,
        )

    async def _runtime_file_call(self, namespace: str, owner: str | None, operation: str, **kwargs):
        from kdcube_ai_app.infra.secrets.runtime_file import RuntimeFileError

        try:
            store = self._runtime_store(namespace, owner)
            return await _run_blocking_critical_section(
                lambda: getattr(store, operation)(**kwargs)
            )
        except RuntimeFileError as exc:
            raise SecretsManagerWriteError(str(exc)) from None

    async def qualify_runtime_custody(self, *, namespace: str, bundle_id: str | None = None) -> bool:
        try:
            await self._runtime_file_call(namespace, bundle_id, "qualify")
            return True
        except SecretsManagerError:
            return False

    async def set_ephemeral_secret(
        self,
        *,
        namespace: str,
        bundle_id: str | None = None,
        secret_ref: str,
        value: str,
        expires_at: int,
    ) -> None:
        # File runtime records are immutable, including the compatibility set
        # operation. A collision must never overwrite another original.
        created = await self.create_ephemeral_secret(
            namespace=namespace, bundle_id=bundle_id, secret_ref=secret_ref, value=value,
            expires_at=expires_at,
        )
        if not created:
            raise SecretsManagerWriteError("runtime_secret_create_conflict")

    async def create_ephemeral_secret(
        self,
        *,
        namespace: str,
        bundle_id: str | None = None,
        secret_ref: str,
        value: str,
        expires_at: int,
    ) -> bool:
        return await self._runtime_file_call(
            namespace, bundle_id, "create", secret_ref=secret_ref, value=value, expires_at=expires_at,
        )

    async def get_ephemeral_secret(
        self,
        *,
        namespace: str,
        bundle_id: str | None = None,
        secret_ref: str,
    ) -> Optional[str]:
        return await self._runtime_file_call(namespace, bundle_id, "get", secret_ref=secret_ref)

    async def delete_ephemeral_secret(
        self,
        *,
        namespace: str,
        bundle_id: str | None = None,
        secret_ref: str,
    ) -> None:
        await self._runtime_file_call(namespace, bundle_id, "delete", secret_ref=secret_ref)

    async def purge_expired_ephemeral_secrets(
        self,
        *,
        namespace: str,
        bundle_id: str | None = None,
        now: int,
        limit: int = 100,
    ) -> int:
        return await self._runtime_file_call(namespace, bundle_id, "purge_expired", now=now, limit=limit)

    async def set_many(self, values: Mapping[str, str]) -> None:
        normalized_values = {
            validate_secret_provider_key(key): value
            for key, value in values.items()
        }
        user_values = {key: value for key, value in normalized_values.items()
                       if _is_user_secret_key(key) and _secret_inventory_prefix(key) is None}
        if user_values:
            def write_user_values() -> None:
                for key, value in user_values.items():
                    self._user_secret_call("set", key, value)

            await _run_blocking_critical_section(write_user_values)
        normalized_values = {key: value for key, value in normalized_values.items()
                             if not _is_user_secret_key(key)}
        if not normalized_values:
            return
        redis, token = await self._acquire_distributed_lock()

        def write_values() -> None:
            with self._lock:
                global_data = (
                    _load_yaml_mapping_from_storage(self._global_uri, missing_ok=True) if self._global_uri else None
                )
                bundle_data = (
                    _load_yaml_mapping_from_storage(self._bundle_uri, missing_ok=True) if self._bundle_uri else None
                )
                global_dirty = False
                bundle_dirty = False
                for key, value in normalized_values.items():
                    if _secret_inventory_prefix(key) is not None:
                        continue
                    bundle_match = _split_bundle_secret_key(key)
                    if bundle_match:
                        bundle_id, tail = bundle_match
                        if tail == "__keys":
                            continue
                        if bundle_data is None:
                            raise SecretsManagerWriteError(
                                "BUNDLE_SECRETS_YAML is not configured for the secrets-file provider"
                            )
                        items = _bundle_descriptor_items(bundle_data)
                        item = _find_bundle_item(items, bundle_id)
                        if item is None:
                            item = {"id": bundle_id, "secrets": {}}
                            items.append(item)
                        secrets = item.get("secrets")
                        if not isinstance(secrets, dict):
                            secrets = {}
                            item["secrets"] = secrets
                        _set_nested_value(secrets, tail, value)
                        bundle_dirty = True
                    else:
                        if global_data is None:
                            raise SecretsManagerWriteError(
                                "GLOBAL_SECRETS_YAML is not configured for the secrets-file provider"
                            )
                        _set_nested_value(_global_descriptor_root(global_data), key, value)
                        global_dirty = True
                if global_dirty and global_data is not None:
                    _write_yaml_mapping_to_storage(self._global_uri, global_data)
                if bundle_dirty and bundle_data is not None:
                    _write_yaml_mapping_to_storage(self._bundle_uri, bundle_data)

        try:
            await _run_blocking_critical_section(write_values)
        finally:
            await self._release_distributed_lock(redis, token)

    async def drop_empty_user_folders(self, user_id: str) -> int:
        from kdcube_ai_app.infra.secrets.user_secret_files import UserSecretFileError

        try:
            return await _run_blocking_critical_section(
                lambda: self._user_store().drop_empty_folders(user_id=user_id))
        except UserSecretFileError as exc:
            raise SecretsManagerWriteError(str(exc)) from None

    async def delete_many(self, keys: Iterable[str]) -> None:
        key_list = [validate_secret_provider_key(key) for key in keys]
        user_keys = [key for key in key_list
                     if _is_user_secret_key(key) and _secret_inventory_prefix(key) is None]
        if user_keys:
            def delete_user_values() -> None:
                for key in user_keys:
                    self._user_secret_call("delete", key)

            await _run_blocking_critical_section(delete_user_values)
        key_list = [key for key in key_list if not _is_user_secret_key(key)]
        if not key_list:
            return
        redis, token = await self._acquire_distributed_lock()

        def delete_values() -> None:
            with self._lock:
                global_data = (
                    _load_yaml_mapping_from_storage(self._global_uri, missing_ok=True) if self._global_uri else None
                )
                bundle_data = (
                    _load_yaml_mapping_from_storage(self._bundle_uri, missing_ok=True) if self._bundle_uri else None
                )
                global_dirty = False
                bundle_dirty = False
                for key in key_list:
                    if _secret_inventory_prefix(key) is not None:
                        continue
                    bundle_match = _split_bundle_secret_key(key)
                    if bundle_match:
                        bundle_id, tail = bundle_match
                        if tail == "__keys":
                            continue
                        if bundle_data is None:
                            raise SecretsManagerWriteError(
                                "BUNDLE_SECRETS_YAML is not configured for the secrets-file provider"
                            )
                        items = _bundle_descriptor_items(bundle_data)
                        item = _find_bundle_item(items, bundle_id)
                        if item is None:
                            continue
                        secrets = item.get("secrets")
                        if not isinstance(secrets, dict):
                            continue
                        _delete_nested_value(secrets, tail)
                        if not secrets:
                            item.pop("secrets", None)
                        bundle_dirty = True
                    else:
                        if global_data is None:
                            raise SecretsManagerWriteError(
                                "GLOBAL_SECRETS_YAML is not configured for the secrets-file provider"
                            )
                        _delete_nested_value(_global_descriptor_root(global_data), key)
                        global_dirty = True
                if global_dirty and global_data is not None:
                    _write_yaml_mapping_to_storage(self._global_uri, global_data)
                if bundle_dirty and bundle_data is not None:
                    _write_yaml_mapping_to_storage(self._bundle_uri, bundle_data)

        try:
            await _run_blocking_critical_section(delete_values)
        finally:
            await self._release_distributed_lock(redis, token)


    async def migrate_user_secrets(self, *, dry_run: bool = False) -> dict[str, int]:
        """Move per-user secrets (secrets.yaml users.*) and app secrets (bundles.secrets.yaml, every item's
        secrets block) into the folder, once.

        Idempotent and value-free: it returns counts only. Before any change it refuses a bundle-less user
        leaf, an invalid bundle id, and a destination that already holds a different value. It then
        publishes each value atomically, reads every one back, and only then removes the moved subtrees: the
        users subtree from secrets.yaml and each item's secrets block from bundles.secrets.yaml (the item and
        its id stay), one atomic write per file plus a folder fsync. platform.* stays in secrets.yaml. A
        rerun after a crash at any step finds identical destinations and completes. The host runs it with
        kdcube stopped and a backup taken.
        """
        from kdcube_ai_app.infra.secrets.user_secret_files import UserSecretFileError

        # No lock (operator: "nolock"): the host runs this once with kdcube stopped.

        def fsync_parent(uri: str) -> None:
            parsed = urlparse(uri)
            if parsed.scheme not in {"", "file"}:
                return
            path = local_file_uri_path(uri) if parsed.scheme == "file" else uri
            folder = os.open(Path(path).expanduser().resolve().parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(folder)
            finally:
                os.close(folder)

        def migrate() -> dict[str, int]:
            with self._lock:
                store = self._user_store()
                moves: list[tuple[str, str, Any]] = []  # (key, value, (kind, bundle, user, tail))
                global_data = (_load_yaml_mapping_from_storage(self._global_uri, missing_ok=True)
                               if self._global_uri else None)
                bundle_data = (_load_yaml_mapping_from_storage(self._bundle_uri, missing_ok=True)
                               if self._bundle_uri else None)
                if global_data is not None:
                    leaves: dict[str, str] = {}
                    _flatten_mapping("users", _global_descriptor_root(global_data).get("users"), leaves)
                    for key, value in leaves.items():
                        user = _split_user_secret_key(key)
                        if user is None or user[1] is None or user[2] == "__keys":
                            raise SecretsManagerWriteError("user_secret_migration_bundle_less_source")
                        moves.append((key, value, ("user", user[1], user[0], user[2])))
                app_items = 0
                if bundle_data is not None:
                    for item in _bundle_descriptor_items(bundle_data):
                        if not isinstance(item, dict) or item.get("secrets") is None:
                            continue
                        app_items += 1
                        leaves = {}
                        _flatten_mapping(f"bundles.{str(item.get('id') or '').strip()}.secrets",
                                         item.get("secrets"), leaves)
                        for key, value in leaves.items():
                            bundle = _split_bundle_secret_key(key)
                            if bundle is None or bundle[1] == "__keys":
                                raise SecretsManagerWriteError("user_secret_migration_bundle_invalid")
                            moves.append((key, value, ("app", bundle[0], None, bundle[1])))

                def read(target):
                    kind, bundle_id, user_id, tail = target
                    if kind == "user":
                        return store.get(user_id=user_id, bundle_id=bundle_id, key=tail)
                    return store.get_app(bundle_id=bundle_id, key=tail)

                pending, present = [], 0
                for key, value, target in moves:
                    current = read(target)  # also validates the bundle id and every folder level
                    if current is None:
                        pending.append((key, value, target))
                    elif current == value:
                        present += 1
                    else:
                        raise SecretsManagerWriteError("user_secret_migration_destination_conflict")
                user_found = sum(1 for _key, _value, target in moves if target[0] == "user")
                counts = {"found": len(moves), "user_found": user_found, "app_found": len(moves) - user_found,
                          "written": 0, "already_present": present, "removed_from_yaml": 0,
                          "bundle_items_kept": app_items}
                if dry_run:
                    counts["would_write"] = len(pending)
                    return counts
                for _key, value, (kind, bundle_id, user_id, tail) in pending:
                    if kind == "user":
                        store.set(user_id=user_id, bundle_id=bundle_id, key=tail, value=value)
                    else:
                        store.set_app(bundle_id=bundle_id, key=tail, value=value)
                    counts["written"] += 1
                for _key, value, target in moves:
                    if read(target) != value:
                        raise SecretsManagerWriteError("user_secret_migration_readback_mismatch")
                if global_data is not None and "users" in _global_descriptor_root(global_data):
                    _global_descriptor_root(global_data).pop("users")
                    _write_yaml_mapping_to_storage(self._global_uri, global_data)
                    fsync_parent(self._global_uri)
                if bundle_data is not None and app_items:
                    for item in _bundle_descriptor_items(bundle_data):
                        if isinstance(item, dict):
                            item.pop("secrets", None)
                    _write_yaml_mapping_to_storage(self._bundle_uri, bundle_data)
                    fsync_parent(self._bundle_uri)
                counts["removed_from_yaml"] = len(moves)
                return counts

        try:
            return await _run_blocking_critical_section(migrate)
        except UserSecretFileError as exc:
            raise SecretsManagerWriteError(str(exc)) from None


# A healthy host-vault broker reports each certificate's expiry beside ok/code
# (host_vault/broker.py ``health``; transport.py ``expiry_status``).
_HOST_VAULT_CERTIFICATE_KEYS = ("server_certificate", "client_certificate")
_HOST_VAULT_HEALTH_KEYS = frozenset({"ok", "code", "deployment_id", *_HOST_VAULT_CERTIFICATE_KEYS})


def _is_certificate_status(value: Any) -> bool:
    """The broker's certificate expiry object: ``not_after``, ``days_left``, ``code``."""
    return (type(value) is dict and set(value) == {"not_after", "days_left", "code"}
            and value["code"] in {"ok", "expiring", "expired"}
            and type(value["not_after"]) is str and len(value["not_after"]) <= 64
            and (value["days_left"] is None
                 or (type(value["days_left"]) in (int, float) and value["days_left"] == value["days_left"])))


class SecretsServiceSecretsManager(ISecretsManager):
    provider_type = "secrets-service"

    def __init__(self, config: SecretsManagerConfig) -> None:
        self._url = (config.url or "").rstrip("/")
        if not self._url.strip():
            raise SecretsManagerError("secrets.url is required when secrets.provider is secrets-service")
        self._token = config.token
        self._admin_token = config.admin_token
        self._read_timeout = float(config.read_timeout_seconds)
        self._write_timeout = float(config.write_timeout_seconds)

    def _key_url(self, key: str) -> str:
        return f"{self._url}/secret/{quote(key, safe='')}"

    def _runtime_url(self, namespace: str, suffix: str) -> str:
        from kdcube_ai_app.infra.secrets.runtime_contract import valid_namespace

        if not valid_namespace(namespace):
            raise SecretsManagerWriteError("runtime_secret_scope_invalid")
        if not self._url:
            raise SecretsManagerWriteError("runtime_secret_storage_unavailable")
        return f"{self._url}/runtime-secrets/{quote(namespace, safe='')}/{suffix}"

    async def _runtime_request(self, *, namespace: str, operation: str, bundle_id: str | None = None,
                               secret_ref: str | None = None, payload: dict | None = None):
        # The owner bundle is validated here but not sent: the service authorizes and stores by the exact
        # enrolled namespace, so its records keep their current service-side location.
        _runtime_owner(bundle_id)
        if operation in {"get", "delete", "create"} and (type(secret_ref) is not str
                or _EPHEMERAL_SECRET_REF.fullmatch(secret_ref) is None):
            raise SecretsManagerWriteError("runtime_secret_reference_invalid")
        read = operation == "get"
        token = self._token if read else self._admin_token
        if not token:
            raise SecretsManagerWriteError("runtime_secret_scope_forbidden")
        suffix = f"secret/{secret_ref}" if operation in {"get", "delete"} else operation
        url = self._runtime_url(namespace, suffix)
        method = {"get": "get", "delete": "delete", "create": "post", "purge": "post"}[operation]
        arguments = {"headers": {"X-KDCUBE-SECRET-TOKEN" if read else "X-KDCUBE-ADMIN-TOKEN": token}}
        if payload is not None:
            arguments["json"] = payload
        try:
            async with _get_httpx().AsyncClient(
                timeout=self._read_timeout if read else self._write_timeout,
            ) as client:
                response = await getattr(client, method)(url, **arguments)
        except Exception:
            # A create timeout may have committed. Never fall back to a
            # generic overwrite, another provider, or a fresh reference.
            raise SecretsManagerWriteError("runtime_secret_outcome_unknown") from None
        if operation == "create" and response.status_code == 409:
            return False
        if operation == "get" and response.status_code == 404:
            return None
        if response.status_code != 200:
            raise SecretsManagerWriteError("runtime_secret_storage_unavailable")
        try:
            result = response.json()
            if operation == "get":
                if (type(result) is not dict or set(result) != {"value"}
                        or type(result["value"]) is not str
                        or len(result["value"].encode("utf-8")) > _AWS_SECRET_STRING_MAX_BYTES):
                    raise ValueError
                return result["value"]
            expected = {"status", "created"} if operation == "create" else (
                {"status", "removed"} if operation == "purge" else {"status"})
            if type(result) is not dict or set(result) != expected or result["status"] != "ok":
                raise ValueError
            if operation == "create":
                if result["created"] is not True:
                    raise ValueError
                return True
            if operation == "purge":
                if (type(result["removed"]) is not int
                        or not 0 <= result["removed"] <= payload["limit"]):
                    raise ValueError
                return result["removed"]
        except Exception:
            raise SecretsManagerWriteError("runtime_secret_response_invalid") from None
        return None

    async def qualify_runtime_custody(self, *, namespace: str, bundle_id: str | None = None) -> bool:
        from kdcube_ai_app.infra.secrets.runtime_contract import qualified, valid_namespace

        if not self._url or not self._token or not self._admin_token or not valid_namespace(namespace):
            return False
        try:
            _runtime_owner(bundle_id)
        except SecretsManagerError:
            return False
        try:
            async with _get_httpx().AsyncClient(timeout=self._read_timeout) as client:
                response = await client.get(
                    f"{self._url}/runtime-secrets/{quote(namespace, safe='')}/qualification",
                    headers={"X-KDCUBE-SECRET-TOKEN": self._token,
                             "X-KDCUBE-ADMIN-TOKEN": self._admin_token},
                )
            if response.status_code in {403, 404}:
                return False
            if response.status_code != 200:
                raise SecretsManagerError("Runtime secret qualification is unavailable")
            payload = response.json()
        except Exception:
            raise SecretsManagerError("Runtime secret qualification is unavailable") from None
        return qualified(payload, namespace=namespace)

    async def qualify_host_vault(self) -> bool:
        """Reject the temporary sidecar and unhealthy host-vault brokers."""
        if not self._url:
            raise SecretsManagerError("Secrets service is not configured")
        try:
            async with _get_httpx().AsyncClient(timeout=self._read_timeout) as client:
                # Health needs no secret header. Do not follow redirects to a
                # different backend or expose response text in errors.
                response = await client.get(f"{self._url}/health")
            if response.status_code != 200:
                raise SecretsManagerError("Secrets service backend is unavailable")
            payload = response.json()
        except Exception:
            raise SecretsManagerError("Secrets service backend is unavailable") from None
        vault = payload.get("vault") if type(payload) is dict else None
        return (type(payload) is dict and set(payload) == {"status", "vault"}
                and payload["status"] == "ok" and type(vault) is dict
                and {"ok", "code"} <= set(vault) <= _HOST_VAULT_HEALTH_KEYS
                and vault["ok"] is True and vault["code"] == "ok"
                and ("deployment_id" not in vault or (
                    type(vault["deployment_id"]) is str
                    and bool(vault["deployment_id"].strip())
                    and len(vault["deployment_id"]) <= 1024
                ))
                and all(_is_certificate_status(vault[name])
                        for name in _HOST_VAULT_CERTIFICATE_KEYS if name in vault))

    @staticmethod
    def _validate_write_response(response: Any, *, operation: str) -> int | None:
        if response.status_code == 409:
            raise SecretsManagerWriteError(f"secrets-service {operation} conflict")
        if response.status_code == 503:
            raise SecretsManagerWriteError(f"secrets-service {operation} unavailable")
        if response.status_code != 200:
            raise SecretsManagerWriteError(
                f"secrets-service {operation} failed with status {response.status_code}"
            )
        try:
            payload = response.json() or {}
        except Exception:
            raise SecretsManagerWriteError(
                f"secrets-service {operation} returned an invalid response"
            ) from None
        if payload.get("status") != "ok":
            raise SecretsManagerWriteError(
                f"secrets-service {operation} returned an invalid response"
            )
        generation = payload.get("generation")
        if generation is not None and (
            isinstance(generation, bool) or not isinstance(generation, int) or generation < 1
        ):
            raise SecretsManagerWriteError(
                f"secrets-service {operation} returned an invalid generation"
            )
        return generation

    async def _read_secret(self, key: str, *, strict: bool) -> Optional[str]:
        key = validate_secret_provider_key(key)
        if not self._url:
            if strict:
                raise SecretsManagerError("Secrets service is not configured")
            return None
        httpx = _get_httpx()
        headers: dict[str, str] = {}
        if self._token:
            headers["X-KDCUBE-SECRET-TOKEN"] = self._token
        try:
            async with httpx.AsyncClient(timeout=self._read_timeout) as client:
                response = await client.get(self._key_url(key), headers=headers)
            if response.status_code == 200:
                try:
                    payload = response.json()
                except Exception:
                    if strict:
                        raise SecretsManagerError(
                            "Secrets service returned an invalid read response"
                        ) from None
                    return None
                if not isinstance(payload, dict) or "value" not in payload:
                    if strict:
                        raise SecretsManagerError(
                            "Secrets service returned an invalid read response"
                        )
                    return None
                value = payload.get("value")
                return str(value) if value is not None else None
            if response.status_code == 404:
                return None
            if response.status_code == 403 and not strict:
                return None
            if response.status_code == 503:
                logger.warning("Secrets service GET unavailable")
            else:
                logger.warning("Secrets service GET failed with status %s", response.status_code)
            if strict:
                raise SecretsManagerError("Secrets service read failed")
        except SecretsManagerError:
            raise
        except Exception as exc:
            logger.debug("Secrets service GET failed: %s", type(exc).__name__)
            if strict:
                raise SecretsManagerError("Secrets service read request failed") from None
        return None

    async def get_secret(self, key: str) -> Optional[str]:
        return await self._read_secret(key, strict=False)

    async def get_secret_strict(self, key: str) -> Optional[str]:
        return await self._read_secret(key, strict=True)

    def can_write(self) -> bool:
        return bool(self._url and self._admin_token)

    async def set_secret(self, key: str, value: str) -> None:
        key = validate_secret_provider_key(key)
        if _secret_inventory_prefix(key) is not None:
            return
        if not self.can_write():
            raise SecretsManagerWriteError("secrets-service provider is not configured for writes")
        httpx = _get_httpx()
        try:
            async with httpx.AsyncClient(timeout=self._write_timeout) as client:
                response = await client.post(
                    f"{self._url}/set",
                    json={"key": key, "value": value},
                    headers={"X-KDCUBE-ADMIN-TOKEN": self._admin_token},
                )
        except Exception:
            raise SecretsManagerWriteError("secrets-service set request failed") from None
        self._validate_write_response(response, operation="set")

    async def create_bundle_secret(self, key: str, value: str) -> bool:
        key = validate_secret_provider_key(key)
        if _split_bundle_secret_key(key) is None or _secret_inventory_prefix(key) is not None:
            raise SecretsManagerWriteError("Create-only write requires a bundle secret key")
        if not self.can_write():
            raise SecretsManagerWriteError("secrets-service provider is not configured for writes")
        if not await self.qualify_host_vault():
            raise SecretsManagerWriteError("Create-only bundle bootstrap requires the durable host-vault backend")
        try:
            async with _get_httpx().AsyncClient(timeout=self._write_timeout) as client:
                response = await client.post(
                    f"{self._url}/set",
                    json={"key": key, "value": value, "expected_generation": 0},
                    headers={"X-KDCUBE-ADMIN-TOKEN": self._admin_token},
                )
        except Exception:
            raise SecretsManagerWriteError("secrets-service create request failed") from None
        if response.status_code == 409:
            return False
        self._validate_write_response(response, operation="create")
        return True

    async def create_ephemeral_secret(
        self,
        *,
        namespace: str,
        bundle_id: str | None = None,
        secret_ref: str,
        value: str,
        expires_at: int,
    ) -> bool:
        try:
            if (type(value) is not str or len(value.encode("utf-8")) > _AWS_SECRET_STRING_MAX_BYTES
                    or type(expires_at) is not int or expires_at <= 0):
                raise ValueError
        except (ValueError, UnicodeError):
            raise SecretsManagerWriteError("runtime_secret_value_invalid") from None
        return await self._runtime_request(namespace=namespace, operation="create", bundle_id=bundle_id,
            secret_ref=secret_ref, payload={"secret_ref": secret_ref, "value": value, "expires_at": expires_at})

    async def set_ephemeral_secret(self, *, namespace: str, secret_ref: str,
                                   value: str, expires_at: int, bundle_id: str | None = None) -> None:
        if not await self.create_ephemeral_secret(namespace=namespace, bundle_id=bundle_id, secret_ref=secret_ref,
                                                  value=value, expires_at=expires_at):
            raise SecretsManagerWriteError("runtime_secret_conflict")

    async def get_ephemeral_secret(self, *, namespace: str, secret_ref: str,
                                   bundle_id: str | None = None) -> str | None:
        return await self._runtime_request(namespace=namespace, operation="get", bundle_id=bundle_id,
                                           secret_ref=secret_ref)

    async def delete_ephemeral_secret(self, *, namespace: str, secret_ref: str,
                                      bundle_id: str | None = None) -> None:
        await self._runtime_request(namespace=namespace, operation="delete", bundle_id=bundle_id,
                                    secret_ref=secret_ref)

    async def purge_expired_ephemeral_secrets(self, *, namespace: str, now: int, limit: int = 100,
                                               bundle_id: str | None = None) -> int:
        if (type(now) is not int or now <= 0 or type(limit) is not int or not 1 <= limit <= 1000):
            raise SecretsManagerWriteError("runtime_secret_purge_invalid")
        return await self._runtime_request(namespace=namespace, operation="purge", bundle_id=bundle_id,
                                           payload={"now": now, "limit": limit})

    async def delete_secret(self, key: str) -> None:
        key = validate_secret_provider_key(key)
        if _secret_inventory_prefix(key) is not None:
            return
        if not self.can_write():
            raise SecretsManagerWriteError("secrets-service provider is not configured for writes")
        httpx = _get_httpx()
        try:
            async with httpx.AsyncClient(timeout=self._write_timeout) as client:
                response = await client.delete(
                    self._key_url(key),
                    headers={"X-KDCUBE-ADMIN-TOKEN": self._admin_token},
                )
        except Exception:
            raise SecretsManagerWriteError("secrets-service delete request failed") from None
        if response.status_code == 405:
            await self.set_secret(key, "")
            return
        if response.status_code in {204, 404}:
            return
        self._validate_write_response(response, operation="delete")


class AwsSecretsManagerSecretsManager(ISecretsManager):
    provider_type = "aws-sm"
    _LOCK_TTL_SECONDS = 30
    _LOCK_WAIT_SECONDS = 10.0

    def __init__(self, config: SecretsManagerConfig) -> None:
        import kdcube_ai_app.infra.namespaces as namespaces

        self._region = config.aws_region
        self._profile = config.aws_profile
        self._prefix = (config.aws_sm_prefix or "kdcube").strip("/") or "kdcube"
        self._tenant = _first_non_empty(config.tenant) or "home"
        self._project = _first_non_empty(config.project) or "default-project"
        self._redis_url = _first_non_empty(config.redis_url)
        self._lock_key_fmt = namespaces.CONFIG.BUNDLES.SECRETS_AWS_SM_LOCK_FMT
        self._redis = None
        self._lock = threading.RLock()
        self._write_lock = asyncio.Lock()
        self._reads: dict[tuple[int, str], asyncio.Task] = {}
        self._runtime_secret_namespaces = config.runtime_secret_namespaces

    async def qualify_runtime_custody(self, *, namespace: str, bundle_id: str | None = None) -> bool:
        from kdcube_ai_app.infra.secrets.runtime_contract import valid_namespace

        if not valid_namespace(namespace) or namespace not in self._runtime_secret_namespaces:
            return False
        try:
            owner = _runtime_owner_segment(bundle_id, "/")
        except SecretsManagerError:
            return False
        # Qualification here is the host's explicit namespace enrollment plus a
        # signed, read-only request proving AWS is reachable and authenticates
        # this principal. It is not proof of expiry-aware reads, a
        # replacement-safe purge or IAM namespace isolation; expired records are
        # kept until an operator removes them. Per-operation IAM stays
        # authoritative.
        try:
            async with self._client_cm() as client:
                result = await client.list_secrets(
                    Filters=[{"Key": "name", "Values": [f"{self._prefix}/runtime/{owner}{namespace}/"]}],
                    MaxResults=1,
                )
            if not isinstance(result, Mapping) or not isinstance(result.get("SecretList"), list):
                raise SecretsManagerError("Runtime secret qualification is unavailable")
            return True
        except Exception as exc:
            if self._error_code(exc) in {"AccessDenied", "AccessDeniedException", "UnauthorizedException"}:
                return False
            raise SecretsManagerError("Runtime secret qualification is unavailable") from None

    def _require_runtime_scope(self, namespace: str) -> None:
        """Require explicit host enrollment before every raw runtime operation."""
        if namespace not in self._runtime_secret_namespaces:
            raise SecretsManagerWriteError("runtime_secret_scope_forbidden")

    def _client_cm(self):
        """``async with`` over the event loop's kept client: building one per read holds up every other call."""
        return shared_async_client("secretsmanager", region_name=self._region, profile_name=self._profile)

    def _secret_id(self, key: str) -> str:
        key = validate_secret_provider_key(key)
        bundle_match = _split_bundle_secret_key(key)
        if bundle_match:
            bundle_id, _tail = bundle_match
            return f"{self._prefix}/bundles/{bundle_id}/secrets"
        user_match = _split_user_secret_key(key)
        if user_match:
            user_id, bundle_id, _tail = user_match
            user_segment = aws_sm_user_path(user_id)
            if bundle_id:
                return f"{self._prefix}/users/{user_segment}/bundles/{bundle_id}/secrets"
            return f"{self._prefix}/users/{user_segment}/secrets"
        return f"{self._prefix}/platform/secrets"

    def _inventory_secret_id(self) -> str:
        return f"{self._prefix}/inventory"

    def _ephemeral_secret_id(self, namespace: str, secret_ref: str, bundle_id: str | None = None) -> str:
        clean_namespace, clean_ref = _ephemeral_secret_parts(namespace, secret_ref)
        self._require_runtime_scope(clean_namespace)
        # <prefix>/runtime/[<owner bundle>/]<namespace>/<ref>.
        return f"{self._prefix}/runtime/{_runtime_owner_segment(bundle_id, '/')}{clean_namespace}/{clean_ref}"

    def _doc_lock_key(self, secret_id: str) -> str:
        safe = str(secret_id or "").replace("/", ":")
        return self._lock_key_fmt.format(
            tenant=self._tenant,
            project=self._project,
            doc=safe,
        )

    def _error_code(self, exc: Exception) -> str:
        response = getattr(exc, "response", None) or {}
        error = response.get("Error") if isinstance(response, dict) else {}
        return str((error or {}).get("Code") or "")

    def _get_redis(self):
        if not self._redis_url:
            return None
        if self._redis is not None:
            return self._redis
        try:
            from kdcube_ai_app.infra.redis.client import get_async_redis_client

            self._redis = get_async_redis_client(self._redis_url, decode_responses=True)
        except Exception:
            logger.debug("Failed to initialize Redis client for aws-sm provider", exc_info=True)
            self._redis = None
        return self._redis

    async def _acquire_distributed_lock(self, secret_id: str) -> tuple[Any, str] | tuple[None, None]:
        redis = self._get_redis()
        if redis is None:
            return None, None
        token = uuid.uuid4().hex
        lock_key = self._doc_lock_key(secret_id)
        start = time.time()
        while (time.time() - start) < self._LOCK_WAIT_SECONDS:
            try:
                acquired = bool(await redis.set(lock_key, token, nx=True, ex=self._LOCK_TTL_SECONDS))
            except Exception:
                acquired = False
            if acquired:
                return redis, token
            await asyncio.sleep(0.25)
        raise SecretsManagerWriteError(f"Failed to acquire distributed aws-sm write lock for {secret_id}")

    async def _release_distributed_lock(
        self, redis, token: str | None, secret_id: str, *, require_owned: bool = False,
    ) -> None:
        if redis is None or not token:
            if require_owned:
                raise SecretsManagerLeaseLost("AWS deployment write lease was lost")
            return
        lock_key = self._doc_lock_key(secret_id)
        try:
            removed = await redis.eval(
                "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end",
                1,
                lock_key,
                token,
            )
        except Exception:
            if require_owned:
                raise SecretsManagerLeaseLost("AWS deployment write lease could not be verified") from None
            logger.debug("Failed to release distributed aws-sm write lock", exc_info=True)
            return
        if require_owned and removed != 1:
            raise SecretsManagerLeaseLost("AWS deployment write lease was lost")

    async def _get_secret_string_by_id(
        self,
        secret_id: str,
        *,
        strict: bool,
    ) -> str | None:
        """Lookups of one document that are under way together share one read; its answer isn't kept.

        A strict read is always its own: a change is built on it.
        """
        if strict:
            return await self._read_secret_string(secret_id, strict=True)
        loop = asyncio.get_running_loop()
        key = (id(loop), secret_id)
        read = self._reads.get(key)
        if read is None:
            read = self._reads[key] = loop.create_task(self._read_secret_string(secret_id, strict=False))
            read.add_done_callback(lambda done: self._reads.pop(key, None) if self._reads.get(key) is done else None)
        return await asyncio.shield(read)

    def _forget_reads(self, secret_id: str) -> None:
        """After a write, nobody joins a read that began before it."""
        for key in [key for key in list(self._reads) if key[1] == secret_id]:
            self._reads.pop(key, None)

    async def _read_secret_string(
        self,
        secret_id: str,
        *,
        strict: bool,
    ) -> str | None:
        try:
            async with self._client_cm() as client:
                response = await client.get_secret_value(SecretId=secret_id)
        except Exception as exc:
            if self._error_code(exc) == "ResourceNotFoundException":
                return None
            logger.warning(
                "AWS Secrets Manager GET failed (%s)",
                type(exc).__name__,
            )
            if strict:
                raise SecretsManagerError("AWS Secrets Manager read failed") from None
            return None
        if "SecretString" in response:
            value = response.get("SecretString")
            return str(value) if value is not None else None
        binary = response.get("SecretBinary")
        if binary is None:
            if strict:
                raise SecretsManagerError(
                    "AWS Secrets Manager returned an invalid secret value"
                )
            return None
        try:
            if isinstance(binary, (bytes, bytearray)):
                return bytes(binary).decode("utf-8")
            return str(binary)
        except Exception:
            if strict:
                raise SecretsManagerError(
                    "AWS Secrets Manager returned an invalid secret value"
                ) from None
            return None

    async def _get_secret_mapping_by_id(
        self,
        secret_id: str,
        *,
        strict: bool,
    ) -> dict[str, Any] | None:
        raw = await self._get_secret_string_by_id(secret_id, strict=strict)
        payload = _parse_secret_mapping_payload(raw)
        if strict and raw is not None and payload is None:
            raise SecretsManagerError(
                "AWS Secrets Manager returned an invalid secret document"
            )
        return payload

    async def _load_grouped_payload_for_key(
        self,
        key: str,
        *,
        strict: bool,
    ) -> dict[str, Any] | None:
        bundle_match = _split_bundle_secret_key(key)
        if bundle_match:
            payload = await self._get_secret_mapping_by_id(
                self._secret_id(key),
                strict=strict,
            )
            return payload if isinstance(payload, dict) else None
        payload = await self._get_secret_mapping_by_id(
            self._secret_id(key),
            strict=strict,
        )
        return payload if isinstance(payload, dict) else None

    async def _put_secret_string_by_id(self, secret_id: str, value: str, *, key: str) -> None:
        try:
            async with self._client_cm() as client:
                try:
                    await client.put_secret_value(SecretId=secret_id, SecretString=value)
                    return
                except Exception as exc:
                    if self._error_code(exc) != "ResourceNotFoundException":
                        raise SecretsManagerWriteError(f"aws-sm put failed for {key}") from exc
                    await client.create_secret(Name=secret_id, SecretString=value)
        except SecretsManagerWriteError:
            raise
        except Exception as exc:
            raise SecretsManagerWriteError(f"aws-sm create failed for {key}") from exc
        finally:
            self._forget_reads(secret_id)

    async def _delete_secret_by_id(self, secret_id: str, *, key: str) -> None:
        try:
            async with self._client_cm() as client:
                await client.delete_secret(
                    SecretId=secret_id,
                    ForceDeleteWithoutRecovery=True,
                )
        except Exception as exc:
            code = self._error_code(exc)
            if code in {"ResourceNotFoundException", "InvalidRequestException"}:
                return
            raise SecretsManagerWriteError(f"aws-sm delete failed for {key}") from exc
        finally:
            self._forget_reads(secret_id)

    async def set_ephemeral_secret(
        self,
        *,
        namespace: str,
        bundle_id: str | None = None,
        secret_ref: str,
        value: str,
        expires_at: int,
    ) -> None:
        secret_id = self._ephemeral_secret_id(namespace, secret_ref, bundle_id)
        try:
            async with self._client_cm() as client:
                await client.create_secret(
                    Name=secret_id,
                    SecretString=value,
                    Tags=[
                        {
                            "Key": _EPHEMERAL_EXPIRES_AT_TAG,
                            "Value": str(int(expires_at)),
                        }
                    ],
                )
        except Exception as exc:
            raise SecretsManagerWriteError("aws-sm ephemeral create failed") from exc

    async def create_ephemeral_secret(
        self,
        *,
        namespace: str,
        bundle_id: str | None = None,
        secret_ref: str,
        value: str,
        expires_at: int,
    ) -> bool:
        _clean_namespace, clean_ref = _ephemeral_secret_parts(namespace, secret_ref)
        secret_id = self._ephemeral_secret_id(namespace, clean_ref, bundle_id)
        try:
            async with self._client_cm() as client:
                await client.create_secret(
                    Name=secret_id,
                    ClientRequestToken=clean_ref,
                    SecretString=value,
                    Tags=[
                        {
                            "Key": _EPHEMERAL_EXPIRES_AT_TAG,
                            "Value": str(int(expires_at)),
                        }
                    ],
                )
        except Exception as exc:
            if self._error_code(exc) == "ResourceExistsException":
                return False
            raise SecretsManagerWriteError(
                "aws-sm ephemeral create outcome is unknown"
            ) from exc
        return True

    async def get_ephemeral_secret(
        self,
        *,
        namespace: str,
        bundle_id: str | None = None,
        secret_ref: str,
    ) -> Optional[str]:
        return await self._get_secret_string_by_id(
            self._ephemeral_secret_id(namespace, secret_ref, bundle_id),
            strict=True,
        )

    async def delete_ephemeral_secret(
        self,
        *,
        namespace: str,
        bundle_id: str | None = None,
        secret_ref: str,
    ) -> None:
        secret_id = self._ephemeral_secret_id(namespace, secret_ref, bundle_id)
        await self._delete_secret_by_id(secret_id, key="ephemeral runtime secret")

    async def purge_expired_ephemeral_secrets(
        self,
        *,
        namespace: str,
        bundle_id: str | None = None,
        now: int,
        limit: int = 100,
    ) -> int:
        clean_namespace, _ = _ephemeral_secret_parts(namespace, "0" * 32)
        self._require_runtime_scope(clean_namespace)
        owner = _runtime_owner_segment(bundle_id, "/")
        if not self._claim_ephemeral_purge(clean_namespace, bundle_id):
            return 0
        name_prefix = f"{self._prefix}/runtime/{owner}{clean_namespace}/"
        removed = 0
        next_token: str | None = None
        pages = 0
        try:
            async with self._client_cm() as client:
                while (
                    removed < max(1, int(limit))
                    and pages < _AWS_EPHEMERAL_PURGE_MAX_PAGES
                ):
                    request: dict[str, Any] = {
                        "Filters": [{"Key": "name", "Values": [name_prefix]}],
                        "MaxResults": 100,
                        "IncludePlannedDeletion": False,
                    }
                    if next_token:
                        request["NextToken"] = next_token
                    response = await client.list_secrets(**request)
                    pages += 1
                    for item in response.get("SecretList") or []:
                        tags = {
                            str(tag.get("Key") or ""): str(tag.get("Value") or "")
                            for tag in item.get("Tags") or []
                            if isinstance(tag, Mapping)
                        }
                        try:
                            expires_at = int(tags.get(_EPHEMERAL_EXPIRES_AT_TAG) or 0)
                        except (TypeError, ValueError):
                            expires_at = 0
                        name = str(item.get("Name") or "")
                        if (not name.startswith(name_prefix)
                                or not _EPHEMERAL_SECRET_REF.fullmatch(name[len(name_prefix):])
                                or expires_at <= 0 or expires_at > int(now)):
                            continue
                        await client.delete_secret(
                            SecretId=name,
                            ForceDeleteWithoutRecovery=True,
                        )
                        removed += 1
                        if removed >= max(1, int(limit)):
                            break
                    next_token = str(response.get("NextToken") or "")
                    if not next_token:
                        break
        except Exception as exc:
            raise SecretsManagerWriteError("aws-sm ephemeral purge failed") from exc
        return removed

    async def _read_secret(self, key: str, *, strict: bool) -> Optional[str]:
        key = validate_secret_provider_key(key)
        if key.endswith(".__keys"):
            try:
                keys = await self.list_secret_keys(key)
            except SecretsManagerError:
                if strict:
                    raise
                return None
            return json.dumps(keys, ensure_ascii=False) if keys else None
        payload = await self._load_grouped_payload_for_key(key, strict=strict)
        if isinstance(payload, dict):
            bundle_match = _split_bundle_secret_key(key)
            if bundle_match:
                _bundle_id, tail = bundle_match
            else:
                user_match = _split_user_secret_key(key)
                if user_match:
                    _user_id, _bundle_id, tail = user_match
                else:
                    tail = _split_platform_secret_key(key)
                    if tail is None:
                        raise SecretsManagerError(
                            "Secret provider key scope is invalid"
                        )
            value = _resolve_nested_value(payload, tail)
            if value is not None:
                return str(value)
        return None

    async def get_secret(self, key: str) -> Optional[str]:
        return await self._read_secret(key, strict=False)

    async def get_secret_strict(self, key: str) -> Optional[str]:
        return await self._read_secret(key, strict=True)

    async def list_secret_keys(self, metadata_key: str) -> list[str]:
        metadata_key = validate_secret_provider_key(
            metadata_key,
            require_inventory=True,
        )
        prefix = _secret_inventory_prefix(metadata_key)
        if prefix is None:
            raise SecretsManagerError("Secret inventory key is invalid")
        keys = _parse_aws_deployment_inventory(
            await self._get_secret_string_by_id(
                self._inventory_secret_id(),
                strict=True,
            )
        )
        return [key for key in keys if key.startswith(prefix)]

    async def list_all_secret_keys(self) -> list[str]:
        return _parse_aws_deployment_inventory(
            await self._get_secret_string_by_id(
                self._inventory_secret_id(),
                strict=True,
            )
        )

    async def _inventory_for_mutation(self) -> set[str]:
        raw = await self._get_secret_string_by_id(
            self._inventory_secret_id(),
            strict=True,
        )
        if raw is None:
            return set()
        return set(_parse_aws_deployment_inventory(raw))

    async def _write_inventory(self, keys: Iterable[str]) -> None:
        await self._put_secret_string_by_id(
            self._inventory_secret_id(),
            _serialize_aws_deployment_inventory(keys),
            key="deployment inventory",
        )

    def can_write(self) -> bool:
        return True

    async def set_secret(self, key: str, value: str) -> None:
        if key.endswith(".__keys"):
            return
        await self.set_many({key: value})

    async def delete_secret(self, key: str) -> None:
        if key.endswith(".__keys"):
            return
        await self.delete_many([key])

    def _tail_for_key(self, key: str) -> str:
        key = validate_secret_provider_key(key)
        bundle_match = _split_bundle_secret_key(key)
        if bundle_match:
            _bundle_id, tail = bundle_match
            return tail
        user_match = _split_user_secret_key(key)
        if user_match:
            _user_id, _bundle_id, tail = user_match
            return tail
        platform_tail = _split_platform_secret_key(key)
        if platform_tail is None:
            raise SecretsManagerError("Secret provider key scope is invalid")
        return platform_tail

    async def create_bundle_secret(self, key: str, value: str) -> bool:
        key = validate_secret_provider_key(key)
        if _split_bundle_secret_key(key) is None or _secret_inventory_prefix(key) is not None:
            raise SecretsManagerWriteError("Create-only write requires a bundle secret key")
        inventory_id = self._inventory_secret_id()
        async with self._write_lock:
            # Use the same deployment lock as set_many/delete_many. AWS grouped
            # documents have no conditional leaf write. Refuse an unlocked
            # bootstrap rather than racing another SDK writer.
            redis, token = await self._acquire_distributed_lock(inventory_id)
            if redis is None or not token:
                raise SecretsManagerWriteError("Create-only AWS bootstrap requires the deployment write lock")
            try:
                payload = await self._load_grouped_payload_for_key(key, strict=True) or {}
                tail = self._tail_for_key(key)
                if _resolve_nested_value(payload, tail) is not None:
                    return False
                parent = payload
                for part in tail.split(".")[:-1]:
                    if part not in parent:
                        break
                    if not isinstance(parent[part], dict):
                        raise SecretsManagerWriteError("Bundle secret path conflicts with an existing value")
                    if secret_records.is_record(parent[part]):
                        raise SecretsManagerWriteError(f"{secret_records.BENEATH_RECORD}: {tail!r}")
                    parent = parent[part]
                inventory = await self._inventory_for_mutation()
                inventory.add(key)
                await self._write_inventory(inventory)
                _set_nested_value(payload, tail, value)
                await self._put_secret_string_by_id(
                    self._secret_id(key), json.dumps(payload, ensure_ascii=False), key=key,
                )
                return True
            finally:
                await self._release_distributed_lock(redis, token, inventory_id, require_owned=True)

    async def set_many(self, values: Mapping[str, str]) -> None:
        grouped: dict[str, dict[str, str]] = {}
        for raw_key, value in values.items():
            key = validate_secret_provider_key(raw_key)
            if str(key).endswith(".__keys"):
                continue
            grouped.setdefault(self._secret_id(key), {})[key] = value
        if not grouped:
            return
        inventory_id = self._inventory_secret_id()
        async with self._write_lock:
            redis, token = await self._acquire_distributed_lock(inventory_id)
            try:
                inventory = await self._inventory_for_mutation()
                inventory.update(
                    key for doc_values in grouped.values() for key in doc_values
                )
                await self._write_inventory(inventory)
                for secret_id, doc_values in grouped.items():
                    first_key = next(iter(doc_values.keys()))
                    payload = await self._load_grouped_payload_for_key(
                        first_key,
                        strict=True,
                    ) or {}
                    for key, value in doc_values.items():
                        _set_nested_value(payload, self._tail_for_key(key), value)
                    await self._put_secret_string_by_id(
                        secret_id,
                        json.dumps(payload, ensure_ascii=False),
                        key=first_key,
                    )
            finally:
                await self._release_distributed_lock(redis, token, inventory_id)

    async def delete_many(self, keys: Iterable[str]) -> None:
        grouped: dict[str, list[str]] = {}
        for raw_key in keys:
            key = validate_secret_provider_key(raw_key)
            if str(key).endswith(".__keys"):
                continue
            grouped.setdefault(self._secret_id(key), []).append(key)
        if not grouped:
            return
        inventory_id = self._inventory_secret_id()
        async with self._write_lock:
            redis, token = await self._acquire_distributed_lock(inventory_id)
            try:
                inventory = await self._inventory_for_mutation()
                for secret_id, doc_keys in grouped.items():
                    payload = await self._load_grouped_payload_for_key(
                        doc_keys[0],
                        strict=True,
                    ) or {}
                    for key in doc_keys:
                        _delete_nested_value(payload, self._tail_for_key(key))
                    if payload:
                        await self._put_secret_string_by_id(
                            secret_id,
                            json.dumps(payload, ensure_ascii=False),
                            key=doc_keys[0],
                        )
                    else:
                        await self._delete_secret_by_id(secret_id, key=doc_keys[0])
                inventory.difference_update(
                    key for doc_keys in grouped.values() for key in doc_keys
                )
                await self._write_inventory(inventory)
            finally:
                await self._release_distributed_lock(redis, token, inventory_id)


def build_secrets_manager_config(settings: Any | None = None) -> SecretsManagerConfig:
    runtime_namespaces = getattr(settings, "SECRETS_RUNTIME_NAMESPACES", None)
    if runtime_namespaces is None:
        runtime_namespaces = ()
    from kdcube_ai_app.infra.secrets.runtime_contract import valid_namespace
    if (not isinstance(runtime_namespaces, (list, tuple)) or len(runtime_namespaces) > 64
            or any(not valid_namespace(value) for value in runtime_namespaces)):
        raise SecretsManagerError("Runtime secret namespace policy is invalid")
    component = _normalize_component_name(
        getattr(settings, "GATEWAY_COMPONENT", None) or os.getenv("GATEWAY_COMPONENT")
    )
    url = _first_non_empty(
        getattr(settings, "SECRETS_URL", None),
        os.getenv("SECRETS_URL"),
    )
    global_secrets_yaml = _first_non_empty(
        getattr(settings, "GLOBAL_SECRETS_YAML", None),
        os.getenv("GLOBAL_SECRETS_YAML"),
    )
    bundle_secrets_yaml = _first_non_empty(
        getattr(settings, "BUNDLE_SECRETS_YAML", None),
        os.getenv("BUNDLE_SECRETS_YAML"),
    )
    provider = _normalize_provider_name(
        _first_non_empty(
            getattr(settings, "SECRETS_PROVIDER", None),
            os.getenv("SECRETS_PROVIDER"),
        ),
        url=url,
    )
    if provider == "secrets-service" and not url:
        raise SecretsManagerError("secrets.url is required when secrets.provider is secrets-service")
    if provider == "in-memory" and (global_secrets_yaml or bundle_secrets_yaml):
        provider = "secrets-file"
    tenant = _first_non_empty(getattr(settings, "TENANT", None))
    project = _first_non_empty(getattr(settings, "PROJECT", None))
    explicit_prefix = _first_non_empty(
        getattr(settings, "SECRETS_AWS_SM_PREFIX", None),
        getattr(settings, "SECRETS_SM_PREFIX", None),
    )
    return SecretsManagerConfig(
        provider=provider,
        component=component,
        tenant=tenant,
        project=project,
        url=url,
        token=_first_non_empty(
            getattr(settings, "SECRETS_TOKEN", None),
            os.getenv("SECRETS_TOKEN"),
        ),
        admin_token=_first_non_empty(
            getattr(settings, "SECRETS_ADMIN_TOKEN", None),
            os.getenv("SECRETS_ADMIN_TOKEN"),
        ),
        aws_region=_first_non_empty(
            getattr(settings, "SECRETS_AWS_REGION", None),
            os.getenv("SECRETS_AWS_REGION"),
            os.getenv("SECRETS_SM_REGION"),
            getattr(settings, "AWS_REGION", None),
            os.getenv("AWS_REGION"),
        ),
        aws_profile=_first_non_empty(
            getattr(settings, "AWS_PROFILE", None),
            os.getenv("AWS_PROFILE"),
        ),
        aws_sm_prefix=_default_aws_sm_prefix(
            explicit=explicit_prefix,
            tenant=tenant,
            project=project,
        ),
        redis_url=_first_non_empty(
            getattr(settings, "REDIS_URL", None),
            os.getenv("REDIS_URL"),
        ),
        global_secrets_yaml=global_secrets_yaml,
        bundle_secrets_yaml=bundle_secrets_yaml,
        runtime_secrets_root=_first_non_empty(getattr(settings, "SECRETS_RUNTIME_ROOT", None)),
        runtime_secret_namespaces=tuple(runtime_namespaces),
    )


def create_secrets_manager(config: SecretsManagerConfig) -> ISecretsManager:
    if config.provider == "secrets-service":
        return SecretsServiceSecretsManager(config)
    if config.provider == "aws-sm":
        return AwsSecretsManagerSecretsManager(config)
    if config.provider == "secrets-file":
        return SecretsFileSecretsManager(config)
    if config.provider == "in-memory":
        return InMemorySecretsManager()
    raise SecretsManagerError(f"Unsupported secrets provider: {config.provider}")


_manager_lock = threading.RLock()
_manager_cache_key: tuple[Any, ...] | None = None
_manager_cache: ISecretsManager | None = None


def get_secrets_manager(settings: Any | None = None) -> ISecretsManager:
    global _manager_cache, _manager_cache_key
    config = build_secrets_manager_config(settings)
    key = (
        config.provider,
        config.component,
        config.url,
        config.token,
        config.admin_token,
        config.aws_region,
        config.aws_profile,
        config.aws_sm_prefix,
        config.redis_url,
        config.global_secrets_yaml,
        config.bundle_secrets_yaml,
        config.runtime_secrets_root,
        config.runtime_secret_namespaces,
        config.read_timeout_seconds,
        config.write_timeout_seconds,
    )
    with _manager_lock:
        if _manager_cache is None or _manager_cache_key != key:
            _manager_cache = create_secrets_manager(config)
            _manager_cache_key = key
        return _manager_cache


def reset_secrets_manager_cache() -> None:
    global _manager_cache, _manager_cache_key
    with _manager_lock:
        _manager_cache = None
        _manager_cache_key = None
