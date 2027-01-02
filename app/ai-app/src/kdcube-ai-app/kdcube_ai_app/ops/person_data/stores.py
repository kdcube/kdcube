# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""One person's data outside the database: files, secrets and Redis keys.

Each store counts and removes by exact names only, and both use the same list. Removing twice does no harm. Nothing
here returns or logs a name, a path or a key.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any, Iterable, Protocol, Sequence

from .look import PersonIdentities


class StoreRefused(Exception):
    """An id that can't be told apart from a folder or a key of somebody else. Nothing was changed."""


class Store(Protocol):
    """A store that keeps files with the person's name on purpose also has ``mentioned(person)``, their number, and
    ``mentioned_why``, the reason. Both are said in every answer."""

    name: str
    why: str

    async def count(self, person: PersonIdentities) -> int: ...

    async def remove(self, person: PersonIdentities) -> int: ...


# How a conversation's folders may be grouped by the kind of user, in older and newer layouts.
_KINDS = ("registered", "anonymous", "privileged", "paid")


def _folder_name(value: str) -> str:
    if value in (".", "..", *_KINDS) or "/" in value or "\\" in value or value != value.strip():
        raise StoreRefused("an id of this person can't be a folder's name")
    return value


@dataclass(frozen=True)
class FolderStore:
    """Whole folders that carry a person's id. ``bases`` are the folders directly above them."""

    backend: Any
    bases: tuple[str, ...]
    name: str = "files"
    why: str = "their own files"

    def _folders(self, person: PersonIdentities) -> list[str]:
        names = [_folder_name(value) for value in (person.subject, *person.agents)]
        return [f"{base.strip('/')}/{name}/" for base in self.bases for name in names]

    async def count(self, person: PersonIdentities) -> int:
        return sum([len(await self.backend.list_files_a(folder)) for folder in self._folders(person)])

    async def remove(self, person: PersonIdentities) -> int:
        folders = self._folders(person)   # every name is checked before the first folder goes
        return sum([int(await self.backend.delete_tree_a(folder) or 0) for folder in folders])


def conversation_bases(root_prefix: str, tenant: str, project: str) -> tuple[str, ...]:
    """Where ``ConversationStore`` keeps messages, attachments and executions."""
    above = "/".join(part for part in (root_prefix.strip("/"), "tenants", tenant, "projects", project) if part)
    return tuple(f"{above}/{what}{kind}" for what in ("conversation", "attachments", "executions")
                 for kind in ("", *(f"/{each}" for each in _KINDS)))


@dataclass(frozen=True)
class SecretStore:
    """Secrets kept under a person's id, whatever the app."""

    manager: Any
    inventory: str = "users.__keys"
    name: str = "secrets"
    why: str = "their own secrets"

    async def _keys(self, person: PersonIdentities) -> list[str]:
        # An id may contain a dot, so the word behind it has to fit as well.
        starts = tuple(f"users.{value}.{word}." for value in (person.subject, *person.agents)
                       for word in ("secrets", "bundles"))
        return [key for key in await self.manager.list_secret_keys(self.inventory) if key.startswith(starts)]

    async def count(self, person: PersonIdentities) -> int:
        return len(await self._keys(person))

    async def remove(self, person: PersonIdentities) -> int:
        keys = await self._keys(person)
        if keys:
            await self.manager.delete_many(keys)
        for value in (person.subject, *person.agents):   # a folder without a secret still carries the id as its name
            await self.manager.drop_empty_user_folders(value)
        return len(keys)


@dataclass(frozen=True)
class RedisStore:
    """Keys by their exact form. ``forms`` are patterns in which ``{id}`` and ``{hash}`` stand for the person."""

    redis: Any
    forms: tuple[str, ...]
    name: str = "redis"
    why: str = "copies, limits and sessions kept for a while"

    def _pattern(self, person: PersonIdentities) -> re.Pattern[str]:
        ids = (person.subject, *person.agents)
        either = "|".join(re.escape(value) for value in ids)
        hashes = "|".join(hashlib.sha256(value.encode("utf-8")).hexdigest() for value in ids)
        return re.compile("|".join(
            form.replace("{id}", f"(?:{either})").replace("{hash}", f"(?:{hashes})") for form in self.forms))

    async def _keys(self, person: PersonIdentities) -> set[Any]:
        pattern = self._pattern(person)
        return {key async for key in self.redis.scan_iter(match="*", count=1000)
                if pattern.fullmatch(key.decode("utf-8", "replace") if isinstance(key, bytes) else key)}

    async def count(self, person: PersonIdentities) -> int:
        return len(await self._keys(person))

    async def remove(self, person: PersonIdentities) -> int:
        # One by one: on a cluster two keys may lie on two servers.
        return sum([int(await self.redis.delete(key)) for key in await self._keys(person)])


def platform_key_forms(tenant: str, project: str) -> tuple[str, ...]:
    """Every key of the platform that carries a person's id or its hash (see ``redis-key-registry-README.md``)."""
    here, scope = re.escape(f"{tenant}:{project}:"), re.escape(f"{tenant}:{project}")
    sign_in, economics = here + "kdcube:auth:bundle-session:", "kdcube:economics:"
    counted = "(?:reqs|toks|toks_resv|locks|commit|month_anchor|day_anchor|last_turn_tokens|last_turn_at)"
    return (
        here + "kdcube:session:(?:paid|registered|external|privileged|anonymous):{id}",
        sign_in + "(?:user|user-version|user-sessions):{id}",
        sign_in + "lock:user:{hash}",
        sign_in + "projection:[^:]+:user-sessions:{hash}",
        rf"{economics}rl:[^:]+:{scope}:{{id}}:{counted}(?::.*)?",
        rf"{economics}rl:bundles:{scope}:{{id}}",
        rf"{economics}plan\.balance:(?:plan_override|user_credits):{scope}:{{id}}",
        rf"quota_lock:{scope}:{{id}}:[^:]+:[^:]+",
        here + r"kdcube:lock:conversation:" + scope + r":{id}:[^:]+",
        rf"kdcube:config:bundles:user-secrets:{scope}:[^:]+:{{id}}",
    )


async def count_all(stores: Iterable[Store], person: PersonIdentities) -> dict[str, int]:
    return {store.name: await store.count(person) for store in stores}


async def what_stays(stores: Iterable[Store], person: PersonIdentities) -> dict[str, dict[str, Any]]:
    """What the stores keep on purpose although it names the person."""
    found = {}
    for store in stores:
        if hasattr(store, "mentioned") and (number := await store.mentioned(person)):
            found[store.name] = {"files": number, "why": store.mentioned_why}
    return found


async def remove_all(stores: Sequence[Store], person: PersonIdentities) -> dict[str, int]:
    """Every store is counted first, so that one that refuses stops all of them before the first removal."""
    await count_all(stores, person)
    return {store.name: await store.remove(person) for store in stores}


__all__ = ["FolderStore", "RedisStore", "SecretStore", "Store", "StoreRefused", "conversation_bases", "count_all",
           "platform_key_forms", "remove_all", "what_stays"]
