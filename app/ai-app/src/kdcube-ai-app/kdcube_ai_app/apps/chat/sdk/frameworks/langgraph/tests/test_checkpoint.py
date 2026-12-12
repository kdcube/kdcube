# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter
"""Strict checkpoint deserialization, set in code.

A checkpoint written by langgraph-checkpoint 3.0.1 (the default, permissive
serializer) holds LangChain messages, an app's own dataclass stored under its
load-path module name, and LangMem's RunningSummary. Read back strictly, the
messages and the allowed RunningSummary are rebuilt, the app's class comes back
as a dict of its fields, and nothing falls back to pickle.
"""
from __future__ import annotations

import base64
import dataclasses
from typing import Annotated, List, TypedDict

import pytest

pytest.importorskip("langgraph.checkpoint.serde.jsonplus")

from langchain_core.messages import AIMessage, HumanMessage  # noqa: E402
from langgraph.graph import END, START, StateGraph  # noqa: E402
from langgraph.graph.message import add_messages  # noqa: E402

from kdcube_ai_app.apps.chat.sdk.frameworks.langgraph import (  # noqa: E402
    memory_checkpointer,
    strict_checkpoint_serializer,
)

RUNNING_SUMMARY = ("langmem.short_term.summarization", "RunningSummary")

# Synthetic state serialized by langgraph-checkpoint 3.0.1's JsonPlusSerializer():
# two messages, a KBHit dataclass from module
# kdcube_bundle_0123456789abcdef.solution.lg_solution.knowledge (not importable
# here, as after an app moves), and a RunningSummary.
OLD_CHECKPOINT = base64.b64decode(
    "g6htZXNzYWdlc5LHnAWUvWxhbmdjaGFpbl9jb3JlLm1lc3NhZ2VzLmh1bWFurEh1bWFuTWVzc2FnZYanY29udGVudLVXaGF0"
    "IGlzIGEgY2hlY2twb2ludD+xYWRkaXRpb25hbF9rd2FyZ3OAsXJlc3BvbnNlX21ldGFkYXRhgKR0eXBlpWh1bWFupG5hbWXA"
    "omlkomgxs21vZGVsX3ZhbGlkYXRlX2pzb27HwgWUumxhbmdjaGFpbl9jb3JlLm1lc3NhZ2VzLmFpqUFJTWVzc2FnZYmnY29u"
    "dGVudLRBIHNhdmVkIGdyYXBoIHN0YXRlLrFhZGRpdGlvbmFsX2t3YXJnc4CxcmVzcG9uc2VfbWV0YWRhdGGApHR5cGWiYWmk"
    "bmFtZcCiaWSiYTGqdG9vbF9jYWxsc5CyaW52YWxpZF90b29sX2NhbGxzkK51c2FnZV9tZXRhZGF0YcCzbW9kZWxfdmFsaWRh"
    "dGVfanNvbqdrYl9oaXRzkceNApPZPWtkY3ViZV9idW5kbGVfMDEyMzQ1Njc4OWFiY2RlZi5zb2x1dGlvbi5sZ19zb2x1dGlv"
    "bi5rbm93bGVkZ2WlS0JIaXSDpXRpdGxlq0NoZWNrcG9pbnRzpHRleHS/TGFuZ0dyYXBoIHNhdmVzIHN0YXRlIHBlciBzdGVw"
    "LqVzY29yZcs/7R64UeuFH69ydW5uaW5nX3N1bW1hcnnHngKT2SBsYW5nbWVtLnNob3J0X3Rlcm0uc3VtbWFyaXphdGlvbq5S"
    "dW5uaW5nU3VtbWFyeYOnc3VtbWFyebhBc2tlZCBhYm91dCBjaGVja3BvaW50cy62c3VtbWFyaXplZF9tZXNzYWdlX2lkc8cS"
    "AJOoYnVpbHRpbnOjc2V0kaJoMbpsYXN0X3N1bW1hcml6ZWRfbWVzc2FnZV9pZKJoMQ=="
)


def _old_state(**kwargs):
    return strict_checkpoint_serializer(**kwargs).loads_typed(("msgpack", OLD_CHECKPOINT))


def test_an_old_checkpoint_loads_strictly_with_messages_rebuilt():
    pytest.importorskip("langmem.short_term.summarization")
    state = _old_state(allowed_types=[RUNNING_SUMMARY])

    assert [type(m) for m in state["messages"]] == [HumanMessage, AIMessage]
    assert state["messages"][0].content == "What is a checkpoint?"
    assert state["kb_hits"] == [{"title": "Checkpoints", "text": "LangGraph saves state per step.", "score": 0.91}]
    assert type(state["running_summary"]).__name__ == "RunningSummary"
    assert state["running_summary"].summarized_message_ids == {"h1"}


def test_a_third_party_type_not_allowed_is_not_rebuilt():
    state = _old_state()

    assert isinstance(state["running_summary"], dict)
    assert state["running_summary"]["summary"] == "Asked about checkpoints."


def test_an_importable_class_outside_the_allowlist_is_not_rebuilt():
    @dataclasses.dataclass
    class Payload:
        value: str

    Payload.__module__ = __name__
    globals()["Payload"] = Payload
    permissive = __import__("langgraph.checkpoint.serde.jsonplus", fromlist=["JsonPlusSerializer"])
    written = permissive.JsonPlusSerializer(allowed_msgpack_modules=True).dumps_typed({"p": Payload("x")})

    assert strict_checkpoint_serializer().loads_typed(written) == {"p": {"value": "x"}}
    assert strict_checkpoint_serializer(allowed_types=[Payload]).loads_typed(written) == {"p": Payload("x")}


def test_pickle_is_never_a_fallback():
    with pytest.raises(NotImplementedError):
        strict_checkpoint_serializer().loads_typed(("pickle", b"\x80\x04N."))


@pytest.mark.parametrize("entry", ["langmem.RunningSummary", ("only-module",), ("", "Name"), 3])
def test_allowed_types_takes_classes_or_module_name_pairs(entry):
    with pytest.raises(TypeError):
        strict_checkpoint_serializer(allowed_types=[entry])


class _State(TypedDict):
    messages: Annotated[list, add_messages]
    kb_hits: List[dict]


@pytest.mark.asyncio
async def test_a_graph_continues_from_an_old_checkpoint_state():
    def answer(state: _State) -> dict:
        titles = [hit["title"] for hit in state["kb_hits"]]
        return {"messages": [AIMessage(f"Seen: {', '.join(titles)}")]}

    builder = StateGraph(_State)
    builder.add_node("answer", answer)
    builder.add_edge(START, "answer")
    builder.add_edge("answer", END)
    saver = memory_checkpointer()
    graph = builder.compile(checkpointer=saver)
    config = {"configurable": {"thread_id": "old"}}
    old = _old_state()
    await graph.aupdate_state(config, {"messages": old["messages"], "kb_hits": old["kb_hits"]})

    result = await graph.ainvoke({"messages": [HumanMessage("And now?")]}, config)

    assert result["messages"][-1].content == "Seen: Checkpoints"
    assert len(result["messages"]) == 4
