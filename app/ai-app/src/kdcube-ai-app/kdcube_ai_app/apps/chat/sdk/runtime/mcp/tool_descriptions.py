# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""What a function looks like as an MCP tool, worked out once where the program alone decides it.

An app's MCP server is built anew for every request, with its tools as functions inside. Reading their signatures and
making the schemas is most of that work. ``described`` keeps the result in the function's own module, so it goes when
the app is loaded anew, and only under proof that nothing of a request is in it (``_from_the_program``):

- the function stands inside another one of the module, and the texts of its types and its default values are equal to
  constants written there. Where a value came from can't be seen; each value has a description of its own, and what is
  kept says no more than the program does;
- the types are built-in ones, put together with names of the module. What each name stands for is part of the key, so
  a name that means something else gives another description.

Everything else is described at every request. The function itself, its tool name, title, description, notes and icons
are never kept: they are always the ones given.
"""

from __future__ import annotations

import ast
import builtins
import copy
import inspect
import types
import typing
from collections.abc import Callable, Iterator
from typing import Any

from mcp.server.mcpserver.tools.base import Tool
from mcp.shared.tool_name_validation import validate_and_warn_tool_name
from pydantic import Field
from pydantic.fields import FieldInfo

_KEPT = "__kdcube_tool_descriptions__"
_KEPT_NAMES = "__kdcube_tool_type_names__"  # text of a type -> the names in it, for texts proven to be the program's
# Each function of a module in its few variants; a module that makes more than this gains nothing from keeping them.
_MOST_PER_MODULE = 1000
_PLAIN = (type(None), bool, int, float, str)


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
    """``Tool.from_function`` with the same answer."""
    given = {"title": title, "annotations": annotations, "icons": icons, "meta": meta}
    look = _look_of(fn)
    if look is not None:
        kept = fn.__globals__.setdefault(_KEPT, {})
        found = kept.get((look, structured_output))
        if found is not None:
            tool, _names_stand_for = found
            if name:
                validate_and_warn_tool_name(name)
            return tool.model_copy(update={
                **given, "fn": fn, "name": name or fn.__name__, "description": description or fn.__doc__ or "",
                **_own_schemas(tool)})
    tool = Tool.from_function(fn, name=name, description=description, structured_output=structured_output, **given)
    if look is not None and not tool.resolved_params and _from_the_program(fn):
        names = fn.__globals__.setdefault(_KEPT_NAMES, {})
        names.update((text, _names_in(text)) for text in fn.__annotations__.values())
        if len(kept) >= _MOST_PER_MODULE:
            kept.clear()
        kept[look, structured_output] = (
            tool.model_copy(update={
                **dict.fromkeys(given), "fn": _nothing, "name": "", "description": "",
                **_own_schemas(tool)}),
            # Named by their ids in the key: kept, so that no id is used again for something else.
            (fn.__code__, [_stands_for(fn, one) for one in _all_names(fn)]),
        )
    return tool


def _own_schemas(tool: Tool) -> dict[str, Any]:
    """Copies of what the tool takes and of what it answers, so that a change of one is never seen by another."""
    return {
        "parameters": copy.deepcopy(tool.parameters),
        "fn_metadata": tool.fn_metadata.model_copy(update={
            "output_schema": copy.deepcopy(tool.fn_metadata.output_schema)}),
    }


def _nothing() -> None:
    """Stands in a kept description for the function."""


def _look_of(fn: Any) -> tuple[Any, ...] | None:
    """What a description is made from, or ``None`` for a function of which nothing is kept."""
    if (type(fn) is not types.FunctionType or hasattr(fn, "__wrapped__") or hasattr(fn, "__signature__")
            or getattr(fn, "__type_params__", ()) or fn.__name__ != fn.__code__.co_name or fn.__name__ == "<lambda>"):
        return None
    types_of, stand_for, known = [], [], fn.__globals__.get(_KEPT_NAMES, {})
    for parameter, text in fn.__annotations__.items():
        names = None
        if isinstance(text, str):
            names = known[text] if text in known else _names_in(text)
        if names is None:
            return None
        types_of.append((parameter, text))
        stand_for += [_told_by(_stands_for(fn, one)) for one in names]
    defaults = [*enumerate(fn.__defaults__ or ()), *(fn.__kwdefaults__ or {}).items()]
    if any(type(value) not in _PLAIN for _, value in defaults):
        return None
    # Whether it is awaited: ``markcoroutinefunction`` marks the function and leaves its code as it is.
    return (id(fn.__code__), tuple(types_of), tuple(stand_for),
            tuple((where, type(value), repr(value)) for where, value in defaults), inspect.iscoroutinefunction(fn))


def _told_by(value: Any) -> tuple[int, str]:
    """Which object it is, and for a type put together of others what it says now: a ``Field`` in it can be changed."""
    return id(value), "" if typing.get_origin(value) is None else repr(value)


def _names_in(text: str) -> tuple[str, ...] | None:
    """The names in the text of a type, or ``None`` when it has more than names, constants and ``Field(...)``.

    An attribute, a comprehension or any other call could give something else each time it is read.
    """
    try:
        whole = ast.parse(text, mode="eval")
    except SyntaxError:
        return None
    for node in ast.walk(whole):
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id != "Field":
                return None
        elif not isinstance(node, (ast.Expression, ast.Name, ast.Load, ast.Subscript, ast.Tuple, ast.List, ast.Constant,
                                   ast.BinOp, ast.BitOr, ast.Add, ast.UnaryOp, ast.USub, ast.keyword)):
            return None
    return tuple(dict.fromkeys(node.id for node in ast.walk(whole) if isinstance(node, ast.Name)))


def _all_names(fn: Any) -> list[str]:
    return [one for text in fn.__annotations__.values() for one in _names_in(text) or ()]


def _stands_for(fn: Any, name: str) -> Any:
    return fn.__globals__[name] if name in fn.__globals__ else getattr(builtins, name, None)


def _from_the_program(fn: Any) -> bool:
    """Whether all a description is made from stands in the code of the function's module. Asked before one is kept."""
    outer = inspect.unwrap(fn.__globals__.get(fn.__qualname__.split(".", 1)[0]) or _nothing)
    around = getattr(outer, "__code__", None)
    if around is None or not any(one is fn.__code__ for one in _constants(around)):
        return False
    written = {(type(one), one) for one in _constants(around) if type(one) in _PLAIN}
    if any((str, text) not in written for text in fn.__annotations__.values()):
        return False
    if any(value is not None and type(value) is not bool and (type(value), value) not in written
           for value in [*(fn.__defaults__ or ()), *(fn.__kwdefaults__ or {}).values()]):
        return False
    return all(_is_plain(_stands_for(fn, one)) for one in _all_names(fn)) \
        and not any(_names_a_type_in_quotes(text) for text in fn.__annotations__.values())


def _constants(code: types.CodeType) -> Iterator[Any]:
    """Every constant of a function's code and of the functions inside it."""
    for one in code.co_consts:
        yield one
        if isinstance(one, types.CodeType):
            yield from _constants(one)
        elif isinstance(one, tuple):
            yield from one


def _is_plain(value: Any) -> bool:
    """A built-in type, a constant, ``Field``, or a type put together of these: nothing that is looked up later."""
    if type(value) in _PLAIN or any(value is one for one in (
            Field, Any, typing.Annotated, typing.Literal, typing.Optional, typing.Union)):
        return True
    origin = typing.get_origin(value)
    if origin is typing.Literal:
        return True
    if origin is typing.Annotated:
        return _is_plain(value.__origin__) and all(
            type(one) is str or (type(one) is FieldInfo and one.annotation is None
                                 and all(type(said) in _PLAIN for said in _given_to(one)))
            for one in value.__metadata__)
    if origin is not None:
        return _is_plain(origin) and all(one is Ellipsis or _is_plain(one) for one in typing.get_args(value))
    if isinstance(value, type):
        return value.__module__ in ("builtins", "datetime", "decimal", "uuid") or value is types.UnionType \
            or value.__module__ == "collections.abc"
    return False


def _given_to(field: FieldInfo) -> list[Any]:
    """What a ``Field(...)`` was made with: no dictionary, list or function may be in it, as they can change inside."""
    given = getattr(field, "_attributes_set", None)
    return [field] if given is None else list(given.values())


def _names_a_type_in_quotes(text: str) -> bool:
    """A quoted name inside a type is looked up later. In ``Literal[...]`` and ``Field(...)`` quotes are only words."""
    def search(node: ast.AST) -> bool:
        if isinstance(node, ast.Call):
            return False
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and node.value.id == "Literal":
            return False
        if isinstance(node, ast.Constant):
            return isinstance(node.value, (str, bytes))
        return any(search(one) for one in ast.iter_child_nodes(node))
    return search(ast.parse(text, mode="eval"))


__all__ = ["described"]
