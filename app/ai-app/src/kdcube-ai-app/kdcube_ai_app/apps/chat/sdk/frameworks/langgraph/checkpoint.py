# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter
"""LangGraph checkpointers that deserialize only what they are told to.

A checkpoint is read back by unpacking the Python objects it names. With
LangGraph's default serializer, any importable class in a checkpoint row is
rebuilt on load, so whoever can write to the checkpoint store can make the
process construct arbitrary objects. These helpers set LangGraph's strict mode
in code: the serializer rebuilds LangGraph's and LangChain's own types (its
built-in safe set) plus the exact third-party types the agent names, and never
falls back to pickle. A type outside that set is not rebuilt; LangGraph returns
its serialized fields instead and logs the type once.

Keep checkpoint state to LangChain messages, primitives, and dicts and lists of
them. A class defined in an app is stored under the module name the app was
loaded with, which depends on where the app is installed, so it cannot be
allowed by name; convert it to a dict before it enters the state. Allow a
third-party class only when it is stable and needed in the state, for example
LangMem's ``RunningSummary``.

    from kdcube_ai_app.apps.chat.sdk.frameworks.langgraph import open_postgres_checkpointer

    async with open_postgres_checkpointer(dsn, allowed_types=[RunningSummary]) as saver:
        graph = builder.compile(checkpointer=saver)
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Iterable, Union

AllowedType = Union[type, tuple[str, str]]


def _allowlist(allowed_types: Iterable[AllowedType]) -> tuple[AllowedType, ...] | None:
    entries: list[AllowedType] = []
    for entry in allowed_types:
        valid = isinstance(entry, type) or (
            isinstance(entry, tuple) and len(entry) == 2 and all(isinstance(part, str) and part for part in entry))
        if not valid:
            raise TypeError(f"allowed_types takes classes or (module, name) pairs, not {entry!r}")
        entries.append(entry)
    # LangGraph turns a class into its own lookup key. An empty allowlist is
    # LangGraph's strict mode with its built-in safe set only.
    return tuple(entries) or None


def strict_checkpoint_serializer(allowed_types: Iterable[AllowedType] = ()) -> Any:
    """A LangGraph serializer in strict mode: the built-in safe set plus ``allowed_types``, no pickle."""

    from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

    return JsonPlusSerializer(pickle_fallback=False, allowed_msgpack_modules=_allowlist(allowed_types))


@asynccontextmanager
async def open_postgres_checkpointer(conn_string: str, *,
                                     allowed_types: Iterable[AllowedType] = ()) -> AsyncIterator[Any]:
    """Open LangGraph's ``AsyncPostgresSaver`` with the strict serializer, after its ``setup()``.

    ``setup()`` creates or migrates the checkpoint tables in the connection's
    search path; LangGraph requires it before first use.
    """

    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

    serde = strict_checkpoint_serializer(allowed_types)
    async with AsyncPostgresSaver.from_conn_string(conn_string, serde=serde) as saver:
        await saver.setup()
        yield saver


def memory_checkpointer(*, allowed_types: Iterable[AllowedType] = ()) -> Any:
    """LangGraph's in-memory saver with the same strict serializer (no history across processes)."""

    from langgraph.checkpoint.memory import InMemorySaver

    return InMemorySaver(serde=strict_checkpoint_serializer(allowed_types))


__all__ = ["AllowedType", "memory_checkpointer", "open_postgres_checkpointer", "strict_checkpoint_serializer"]
