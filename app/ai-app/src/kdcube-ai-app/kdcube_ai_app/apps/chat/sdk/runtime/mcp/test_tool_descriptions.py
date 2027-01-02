# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A tool described once gives the same answer as one described anew, and keeps nothing of a request."""

from __future__ import annotations

import asyncio
import functools
import gc
import inspect
import types
import weakref
from typing import Annotated, Any, Literal

import pytest
from mcp.server import MCPServer
from mcp.server.mcpserver.tools.base import Tool
from pydantic import Field

from kdcube_ai_app.apps.chat.sdk.runtime.mcp import tool_descriptions as module
from kdcube_ai_app.apps.chat.sdk.runtime.mcp.server import KDCubeMCPServer


@pytest.fixture(autouse=True)
def nothing_kept(monkeypatch):
    globals().pop(module._KEPT, None)
    globals().pop(module._KEPT_NAMES, None)
    made = []
    plain = Tool.from_function.__func__
    monkeypatch.setattr(Tool, "from_function", classmethod(
        lambda cls, fn, **about: made.append(fn.__name__) or plain(cls, fn, **about)))
    yield made
    globals().pop(module._KEPT, None)


def _build(kind: type[MCPServer], who: str) -> Any:
    server = kind("one request")

    @server.tool(name="add", description="Adds", meta={"who": who})
    async def add(a: int, b: Annotated[int, Field(description="the second", ge=0)] = 2,
                  way: Literal["up", "down"] = "up") -> dict[str, Any]:
        return {"who": who, "sum": a + b, "way": way}

    @server.tool()
    def words(text: str) -> list[str]:
        """Splits."""
        return [who, *text.split()]

    return server


def _said(server: Any) -> list[dict[str, Any]]:
    return [tool.model_dump(by_alias=True) for tool in asyncio.run(server.list_tools())]


def test_the_list_is_the_sdks_own_the_first_time_and_every_further_time(nothing_kept):
    plain = _said(_build(MCPServer, "ana"))
    nothing_kept.clear()
    assert _said(_build(KDCubeMCPServer, "ana")) == plain
    assert _said(_build(KDCubeMCPServer, "ana")) == plain
    assert nothing_kept == ["add", "words"]  # the second time nothing was worked out


def test_each_request_runs_its_own_function_and_says_its_own_notes():
    for who in ("ana", "ben"):
        server = _build(KDCubeMCPServer, who)
        assert _said(server)[0]["_meta"] == {"who": who}
        tool = server._tool_manager.get_tool("add")
        assert asyncio.run(tool.run({"a": 1, "way": "down"}, None)) == {"who": who, "sum": 3, "way": "down"}
        with pytest.raises(Exception, match="greater than or equal to 0"):
            asyncio.run(tool.run({"a": 1, "b": -1}, None))


def test_nothing_of_a_request_stays():
    class Request:
        pass

    request = Request()
    gone = weakref.ref(request)

    def build(held):
        server = KDCubeMCPServer("one request")

        @server.tool(meta={"held": held})
        def ask(text: str) -> str:
            return f"{held}{text}"

    build(request)
    del request
    gc.collect()
    assert gone() is None


def test_changing_an_answer_changes_no_later_one(nothing_kept):
    """Neither the first request, whose description is the one kept, nor a later one that was given it."""
    plain = _said(_build(MCPServer, "ana"))
    nothing_kept.clear()
    for _ in range(3):
        server = _build(KDCubeMCPServer, "ana")
        assert _said(server) == plain
        for tool in asyncio.run(server.list_tools()):
            tool.input_schema["properties"].clear()
            tool.output_schema["properties" if tool.name == "words" else "type"] = "changed"
        for name in ("add", "words"):
            tool = server._tool_manager.get_tool(name)
            tool.parameters["note"] = tool.output_schema["note"] = "changed"
    assert nothing_kept == ["add", "words"]


def test_functions_that_differ_only_in_a_default_are_told_apart(nothing_kept):
    """One code, two defaults, both written in the program: each has its own description, and each is kept."""
    text = ("def build(far):\n    def go(steps: 'int' = 1, *, way: 'str' = 'up'): ...\n"
            "    if far:\n        go.__defaults__, go.__kwdefaults__ = (9,), {'way': 'down'}\n    return go\n")
    loaded = types.ModuleType("app")
    exec(compile(text, "app", "exec", dont_inherit=True), loaded.__dict__)
    said = [[one["default"] for one in module.described(loaded.build(far)).parameters["properties"].values()]
            for far in (False, True, False, True)]
    assert said == [[1, "up"], [9, "down"]] * 2 and nothing_kept == ["go", "go"]


def test_what_looks_alike_but_is_not_the_same_is_described_anew(nothing_kept):
    def make(default, kind):
        def same(a=default):
            return a
        same.__annotations__ = {"a": kind}
        return same

    answers = [module.described(make(*one)).parameters["properties"]["a"] for one in (
        (1, int), (True, int), (1, str), ("a", Literal["a", "b"]), ("a", Literal["b", "a"]))]
    assert len({repr(one) for one in answers}) == 5 and len(nothing_kept) == 5


def test_a_function_marked_as_awaited_is_told_from_the_same_one_unmarked(nothing_kept):
    """The mark stands on the function, not in its code, and decides how a call is made."""
    def build(marked):
        def later(a: int) -> int:
            async def answer():
                return a + 1
            return answer() if marked else a + 1
        return inspect.markcoroutinefunction(later) if marked else later

    for marked in (False, True, False, True):
        server = KDCubeMCPServer("one request")
        server.add_tool(build(marked))
        tool = server._tool_manager.get_tool("later")
        assert tool.is_async is marked and asyncio.run(tool.run({"a": 1}, None)) == 2
    assert nothing_kept == ["later", "later"]


def _greets(word: Any, times: Any) -> Any:
    def greet(a: str = "hello", *, b: int = 1) -> str:
        return a * b
    greet.__defaults__, greet.__kwdefaults__ = (word,), {"b": times}
    return greet, ("hello", "good day", 1, 2)


def test_defaults_given_at_run_time_each_have_their_own_description(nothing_kept):
    """Also those equal to a constant of the program, which are kept, and one that equals it in another type."""
    for word, times in (("hello", 1), ("good day", 2), ("hello", 2), ("from outside", 1), ("hello", True)) * 2:
        fn = _greets("".join(list(word)), times)[0]
        said = module.described(fn).parameters["properties"]
        assert (said["a"]["default"], said["b"]["default"]) == (word, times)
        assert type(said["b"]["default"]) is type(times)
    kept = globals()[module._KEPT]
    assert len(kept) == 4 and "from outside" not in repr(kept)


def test_a_module_loaded_anew_starts_with_nothing(nothing_kept):
    text = "from typing import Literal\nKind = Literal[{}]\n" \
           "def build():\n    def pick(kind: 'Kind') -> 'str':\n        return kind\n    return pick\n"
    said = []
    for kinds in ("'a'", "'b'"):  # the same function, word for word; what it names is different
        loaded = types.ModuleType("app")
        exec(compile(text.format(kinds), "app", "exec", dont_inherit=True), loaded.__dict__)
        said += [module.described(loaded.build()).parameters["properties"]["kind"] for _ in range(2)]
    assert said[0] == said[1] != said[2] == said[3] and nothing_kept == ["pick", "pick"]


def test_a_name_that_means_another_type_gives_another_description_both_ways(nothing_kept):
    loaded = types.ModuleType("app")
    exec(compile("Kind = int\ndef build():\n    def pick(kind: 'Kind') -> 'str':\n        return ''\n    return pick\n",
                 "app", "exec", dont_inherit=True), loaded.__dict__)
    said = []
    for kind in (int, str, int, str):
        loaded.Kind = kind
        both = MCPServer("sdk"), KDCubeMCPServer("ours")
        for server in both:
            server.add_tool(loaded.build())
        said.append([server._tool_manager.get_tool("pick").parameters["properties"]["kind"]["type"] for server in both])
    assert said == [["integer"] * 2, ["string"] * 2] * 2
    # the SDK's own four, and ours for the first two only: each meaning is kept under its own key
    assert len(nothing_kept) == 6


def test_a_type_that_could_change_by_itself_is_described_each_time(nothing_kept):
    text = ("import types\nfrom typing import Literal\nholder = types.SimpleNamespace(Kind=int)\n"
            "class Own:\n    pass\n"
            "def build():\n"
            "    def plain(a: 'int'): ...\n"
            "    def dotted(a: 'holder.Kind'): ...\n"
            "    def called(a: 'type(1)'): ...\n"
            "    def quoted(a: 'list[\"int\"]'): ...\n"
            "    def own(a: 'Own | None' = None): ...\n"
            "    return locals()\n")
    loaded = types.ModuleType("app")
    exec(compile(text, "app", "exec", dont_inherit=True), loaded.__dict__)
    for name in ("plain", "dotted", "called", "quoted"):
        for _ in range(2):
            module.described(loaded.build()[name])
    for _ in range(2):
        with pytest.raises(Exception):
            module.described(loaded.build()["own"])
    assert nothing_kept == ["plain"] + ["dotted"] * 2 + ["called"] * 2 + ["quoted"] * 2 + ["own"] * 2
    assert len(loaded.__dict__[module._KEPT]) == 1


def _with_values_of_a_request(value: Any, number: int, words: str) -> Any:
    server = KDCubeMCPServer("one request")

    @server.tool()
    def ask(text: str = value) -> str:
        return text

    @server.tool()
    def count(*, many: int = number) -> int:
        return many

    def named(text: str) -> str:
        return text

    named.__annotations__ = {"text": f"Annotated[str, Field(description='{words}')]"}
    server.add_tool(named)
    return server


def test_a_value_of_a_request_in_a_default_or_a_type_is_said_and_not_kept():
    for turn in range(3):
        value, words = f"visitor-{turn}@example.test", f"person number {turn}"
        said = {tool["name"]: tool["inputSchema"]["properties"]
                for tool in _said(_with_values_of_a_request(value, 70001 + turn, words))}
        assert said["ask"]["text"]["default"] == value and said["count"]["many"]["default"] == 70001 + turn
        assert said["named"]["text"]["description"] == words
    assert not globals().get(module._KEPT) and not globals().get(module._KEPT_NAMES)
    assert not [one for one in vars(module).values() if hasattr(one, "cache_info")]  # no second place that keeps


def test_a_field_that_is_changed_is_said_anew(nothing_kept):
    text = ("from typing import Annotated\nfrom pydantic import Field\n"
            "extra = {'unit': 'cm'}\nplain = Field(description='first')\n"
            "Wide = Annotated[int, Field(json_schema_extra=extra)]\nHigh = Annotated[int, plain]\n"
            "def build():\n    def wide(a: 'Wide'): ...\n    def high(a: 'High | None'): ...\n    return wide, high\n")
    loaded = types.ModuleType("app")
    exec(compile(text, "app", "exec", dont_inherit=True), loaded.__dict__)

    def said(kind):
        server = kind("one request")
        for fn in loaded.build():
            server.add_tool(fn)
        return [tool["inputSchema"] for tool in _said(server)]

    first = said(KDCubeMCPServer)
    assert first == said(MCPServer) == said(KDCubeMCPServer)
    # the one with a dictionary in it isn't kept
    assert [look[0][1] for look in loaded.__dict__[module._KEPT]] == [(("a", "High | None"),)]
    loaded.extra["unit"] = "m"
    loaded.plain.description = "second"
    assert said(KDCubeMCPServer) == said(MCPServer) != first


def test_add_tool_takes_what_the_sdks_takes_in_the_same_order():
    def form(kind):
        return [(one.name, one.kind, one.default) for one in inspect.signature(kind.add_tool).parameters.values()]

    assert form(KDCubeMCPServer) == form(MCPServer)
    server = KDCubeMCPServer("by place")
    server.add_tool(lambda a: a, "one", "The title", "What it does", None, None, {"note": 1}, False)
    (tool,) = _said(server)
    assert (tool["title"], tool["description"], tool["_meta"]) == ("The title", "What it does", {"note": 1})


def test_behind_a_decorator_the_wrapped_function_decides(nothing_kept):
    def noted(fn):
        @functools.wraps(fn)
        def call(*args, **kwargs):
            return fn(*args, **kwargs)
        return call

    def one(a: int) -> int:
        return a

    def two(b: str) -> str:
        return b

    two.__name__ = two.__qualname__ = "one"
    assert list(module.described(noted(one)).parameters["properties"]) == ["a"]
    assert list(module.described(noted(two)).parameters["properties"]) == ["b"]


def test_what_cannot_be_told_is_described_each_time(nothing_kept):
    class Callable_:
        __name__ = "thing"

        def __call__(self, a: int) -> int:
            return a

    def listed(a: list = []) -> int:  # noqa: B006
        return len(a)

    for fn in (Callable_(), listed):
        for _ in range(2):
            assert "a" in module.described(fn).parameters["properties"]
    assert len(nothing_kept) == 4


def test_a_name_given_twice_keeps_the_first(caplog):
    server = KDCubeMCPServer("twice")
    server.add_tool(lambda a: a, name="one", description="first")
    server.add_tool(lambda b: b, name="one", description="second")
    assert [tool["description"] for tool in _said(server)] == ["first"] and "already exists" in caplog.text
