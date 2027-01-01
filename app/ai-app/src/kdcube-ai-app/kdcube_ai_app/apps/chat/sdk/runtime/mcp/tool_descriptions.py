# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""What a function looks like as an MCP tool, worked out once for each version of its module.

An app's MCP server is built anew for every request, with its tools as functions inside. Reading their signatures and
making the schemas is most of that work, and it comes out the same each time. ``described`` keeps it in the function's
own module, so it goes when the app is loaded anew. Kept are names, types and schemas; the function itself, with the
request it belongs to, is always the one given.
"""

from __future__ import annotations

import copy
import types
from collections.abc import Callable, Hashable
from typing import Any

from mcp.server.mcpserver.tools.base import Tool

_KEPT = "__kdcube_tool_descriptions__"
# For a module whose functions look different at every request: then nothing is gained, and nothing grows.
_MOST_PER_MODULE = 1000


def described(
    fn: Callable[..., Any],
    *,
    name: str | None = None,
    title: str | None = None,
    description: str | None = None,
    annotations: Any = None,
    icons: Any = None,
    meta: dict[str, Any] | None = None,
    structured_output: bool | None = None,
) -> Tool:
    """``Tool.from_function`` with the same answer, without working out again what the function's text already says."""
    look = _look_of(fn)
    if look is not None:
        look = (*look, name, description, structured_output)
        kept = fn.__globals__.setdefault(_KEPT, {})
        found = kept.get(look)
        if found is not None:
            tool, _alive = found
            return tool.model_copy(update={
                "fn": fn, "title": title, "annotations": annotations, "icons": icons, "meta": meta,
                "parameters": copy.deepcopy(tool.parameters),
            })
    tool = Tool.from_function(
        fn, name=name, title=title, description=description, annotations=annotations, icons=icons, meta=meta,
        structured_output=structured_output)
    # A parameter that another function fills holds that function, with the request it belongs to.
    if look is not None and not tool.resolved_params:
        if len(kept) >= _MOST_PER_MODULE:
            kept.clear()
        kept[look] = (
            tool.model_copy(update={
                "fn": _nothing, "title": None, "annotations": None, "icons": None, "meta": None,
                "parameters": copy.deepcopy(tool.parameters)}),
            [one.__globals__ for one in _chain(fn)],  # named by their ids in the key: kept alive, so no id is used again
        )
    return tool


def _nothing() -> None:
    """Stands in a kept description for the function, which is never kept."""


def _chain(fn: Any) -> list[Any]:
    """The function and whatever its decorators say they wrap: a signature is read from the innermost."""
    found = [fn]
    while (inner := getattr(found[-1], "__wrapped__", None)) is not None and len(found) < 20:
        found.append(inner)
    return found


def _look_of(fn: Any) -> tuple[Hashable, ...] | None:
    """All a description is made from, or ``None`` where that can't be told; then nothing is kept."""
    look: list[Hashable] = []
    for one in _chain(fn):
        if type(one) is not types.FunctionType or hasattr(one, "__signature__") or getattr(one, "__type_params__", ()):
            return None
        values = [*sorted(one.__annotations__.items()), *enumerate(one.__defaults__ or ()),
                  *sorted((one.__kwdefaults__ or {}).items())]
        # Equal is not enough: 1 == True, and Literal["a", "b"] == Literal["b", "a"].
        look += [one.__code__, id(one.__globals__), one.__name__, one.__doc__,
                 tuple((key, type(value), value, repr(value)) for key, value in values)]
    try:
        hash(tuple(look))
    except TypeError:
        return None
    return tuple(look)


__all__ = ["described"]
