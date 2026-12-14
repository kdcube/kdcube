"""lg-solution keeps its retrieval hits as dicts, and reads checkpoints written before.

The app's modules load under a path-derived module name, as on the platform, so
a KBHit stored by the old permissive serializer names a module the strict
checkpointer will not rebuild. It comes back as the dict of its fields, and
``state_record`` reads it the same as a new dict or a live KBHit.
"""
from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("langgraph.checkpoint.serde.jsonplus")

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer  # noqa: E402

from kdcube_ai_app.apps.chat.sdk.frameworks.langgraph import strict_checkpoint_serializer  # noqa: E402
from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import load_dynamic_module_for_path  # noqa: E402

BUNDLE_ROOT = Path(__file__).resolve().parents[1]


def _knowledge():
    _n, module = load_dynamic_module_for_path(BUNDLE_ROOT / "solution" / "lg_solution" / "knowledge.py")
    return module


def _memory():
    _n, module = load_dynamic_module_for_path(BUNDLE_ROOT / "solution" / "lg_solution" / "memory.py")
    return module


def _allowed_types():
    _n, module = load_dynamic_module_for_path(BUNDLE_ROOT / "entrypoint.py")
    return module.CHECKPOINT_ALLOWED_TYPES


def test_a_hit_enters_the_state_as_a_dict_of_its_fields():
    knowledge, memory = _knowledge(), _memory()

    assert knowledge.state_record(knowledge.KBHit("T", "text", 0.5)) == {"title": "T", "text": "text", "score": 0.5}
    assert knowledge.state_record(memory.MemoryHit("likes tea", 0.7)) == {"text": "likes tea", "score": 0.7}
    record = {"title": "T", "text": "text", "score": 0.5}
    assert knowledge.state_record(record) is record


def test_a_hit_checkpointed_as_a_dataclass_reads_back_as_its_fields():
    knowledge = _knowledge()
    old = JsonPlusSerializer(allowed_msgpack_modules=True).dumps_typed(
        {"kb_hits": [knowledge.KBHit("Checkpoints", "saved per step", 0.9)]})

    loaded = strict_checkpoint_serializer(_allowed_types()).loads_typed(old)

    [hit] = loaded["kb_hits"]
    assert isinstance(hit, dict)
    assert knowledge.state_record(hit)["title"] == "Checkpoints"


def test_only_langmem_running_summary_is_allowed_beyond_the_safe_set():
    assert _allowed_types() == (("langmem.short_term.summarization", "RunningSummary"),)
