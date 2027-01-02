# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""What one component hands in for the deletion of a person's data: the platform one part, and each app its own.

An app that keeps something of a person has a method ``person_data(context)`` on its entrypoint and returns a
:class:`Part`. The platform knows no app by name.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Protocol, Sequence

from .declaration import Declaration
from .look import PersonIdentities
from .stores import Store

METHOD = "person_data"


class Hold(Protocol):
    """Keeps a person from acting while they are deleted. Holding twice, or lifting what isn't held, does no harm."""

    async def hold(self, person: PersonIdentities) -> None: ...

    async def lift(self, person: PersonIdentities) -> None: ...


@dataclass(frozen=True)
class PersonDataContext:
    """What a part may need to reach its own things."""

    tenant: str
    project: str
    schema: str
    pool: Any
    redis: Any
    settings: Any


@dataclass(frozen=True)
class Part:
    declaration: Declaration
    stores: Sequence[Store] = ()
    holds: Sequence[Hold] = ()
    more_schemas: Sequence[str] = ()   # schemas of its own, beside the project's, in which its tables lie too


@dataclass(frozen=True)
class Parts:
    places: dict[str, tuple[Declaration, ...]]   # schema -> who keeps tables there
    stores: tuple[Store, ...]
    holds: tuple[Hold, ...]
    silent: tuple[str, ...] = ()   # apps that hand in nothing: what they keep outside the database isn't known


def joined(schema: str, parts: Iterable[Part], silent: Iterable[str] = ()) -> Parts:
    parts = tuple(parts)
    places: dict[str, tuple[Declaration, ...]] = {schema: tuple(part.declaration for part in parts)}
    for part in parts:
        for more in part.more_schemas:
            places[more] = (*places.get(more, ()), part.declaration)
    stores = tuple(store for part in parts for store in part.stores)
    names = [store.name for store in stores]
    if len(set(names)) != len(names):
        raise ValueError("two stores have the same name, so one would hide the other's number")
    return Parts(places, stores, tuple(hold for part in parts for hold in part.holds), tuple(silent))


async def part_of(app: Any, context: PersonDataContext) -> Part | None:
    """What this app hands in, or None when it has nothing to say."""
    ask = getattr(app, METHOD, None)
    if ask is None:
        return None
    part = await ask(context)
    if not isinstance(part, Part):
        raise TypeError(f"{METHOD} of an app has to return a Part")
    return part


__all__ = ["Hold", "METHOD", "Part", "Parts", "PersonDataContext", "joined", "part_of"]
