"""The check of generated JSON and YAML against a schema ends within a fixed time, and an ordinary schema is checked as before."""
from __future__ import annotations

import asyncio
import datetime
import json
import time

import jsonschema
import pytest

from kdcube_ai_app.apps.chat.sdk.tools import text_proc_utils, with_llm_backends
from kdcube_ai_app.apps.chat.sdk.tools.text_proc_utils import _validate_json_schema

LONG = "a" * 40 + "!"
ENDLESS = "^(a+)+$"
DOUBLING = {"$ref": "#/$defs/n0", "$defs": {**{f"n{i}": {"allOf": [{"$ref": f"#/$defs/n{i + 1}"}] * 2} for i in range(40)},
                                           "n40": {"type": "string"}}}


def nested(kind: str, rest: str, levels: int = 40) -> dict:
    schema: dict = {}
    for _ in range(levels):
        schema = {kind: [schema], rest: {}}
    return schema


SCHEMAS = {
    "a pattern": (LONG, {"type": "string", "pattern": ENDLESS}),
    "a pattern of names": ({LONG: 1}, {"patternProperties": {ENDLESS: {}}}),
    "names beside a pattern": ({LONG: 1}, {"additionalProperties": False, "patternProperties": {ENDLESS: {}}}),
    "names not looked at": ({LONG: 1}, {"unevaluatedProperties": False, "allOf": [{"patternProperties": {ENDLESS: {}}}]}),
    "deep inside": ({"a": [LONG]}, {"properties": {"a": {"items": {"anyOf": [{"type": "null"}, {"pattern": ENDLESS}]}}}}),
    "references that double": ("x", DOUBLING),
    "names left over, nested": ({"a": 1}, nested("allOf", "unevaluatedProperties")),
    "names left over, any of": ({"a": 1}, nested("anyOf", "unevaluatedProperties")),
    "items left over, nested": ([1], nested("allOf", "unevaluatedItems")),
}


@pytest.mark.parametrize("what", list(SCHEMAS))
def test_a_schema_without_end_is_refused_in_time(what):
    value, schema = SCHEMAS[what]
    begun = time.monotonic()
    ok, reason = _validate_json_schema(value, json.dumps(schema))
    assert not ok and reason.startswith("schema_check_too_long")
    assert time.monotonic() - begun < text_proc_utils._SCHEMA_WALL_SECONDS + 5


@pytest.mark.parametrize("value, schema", [
    ("ab-12", {"type": "string", "pattern": "^[a-z]+-[0-9]+$"}),
    ("AB", {"type": "string", "pattern": "^[a-z]+$"}),
    ({"x_a": 1, "b": 2}, {"patternProperties": {"^x_": {"type": "integer"}}, "additionalProperties": False}),
    ({"n": {"n": {}}}, {"$ref": "#/$defs/n", "$defs": {"n": {"type": "object", "properties": {"n": {"$ref": "#/$defs/n"}}}}}),
    ({"on": datetime.date(2026, 1, 2)}, {"properties": {"on": {"type": "string", "pattern": "^2026"}}}),
    ("\u017c\u00f3\u0142w", {"type": "string", "pattern": "^x"}),
    ({"a": 1}, {"type": "object", "required": ["b"]}),
    ({"a": 1}, {"anyOf": [{"required": ["b"]}, {"required": ["a"]}]}),
    ({"a": 1, "b": 2}, {"allOf": [{"properties": {"a": {}}}], "unevaluatedProperties": False}),
    ([1, 1], {"type": "array", "uniqueItems": True}),
])
def test_an_ordinary_schema_gets_the_answer_of_the_library(value, schema):
    try:
        jsonschema.validate(value, schema)
        expected = (True, "schema_ok")
    except jsonschema.exceptions.ValidationError as e:
        expected = (False, f"schema_validation_error: {e.message}")
    assert _validate_json_schema(value, json.dumps(schema)) == expected


PLAIN = {"type": "object", "required": ["pattern"], "additionalProperties": False, "properties": {
    "pattern": {"type": ["string", "null"], "description": "a name, not a keyword", "enum": ["a", None]},
    "rows": {"type": "array", "maxItems": 3, "items": {"type": "integer", "minimum": 1}}}}


def test_a_plain_schema_starts_no_process(monkeypatch):
    monkeypatch.setattr(text_proc_utils.subprocess, "run", lambda *_a, **_k: pytest.fail("started a process"))
    assert _validate_json_schema({"pattern": "a", "rows": [1]}, json.dumps(PLAIN)) == (True, "schema_ok")
    assert _validate_json_schema({"pattern": "a", "rows": [0]}, json.dumps(PLAIN))[0] is False


@pytest.mark.parametrize("schema", [
    {"nobodyKnows": 1}, {"properties": {"a": {"not": {}}}}, {"items": {"oneOf": [{}]}}, {"additionalProperties": {"if": {}}},
    {"items": [{"type": "string"}]}, {"type": [{"$ref": "#"}]}, {"properties": ["a"]},
])
def test_every_other_schema_is_checked_apart(monkeypatch, schema):
    monkeypatch.setattr(text_proc_utils, "_validate_apart", lambda *_a: (False, "apart"))
    assert _validate_json_schema({"a": 1}, json.dumps(schema)) == (False, "apart")


def _deep(levels: int) -> tuple[dict, dict]:
    value, schema = {}, {"type": "object"}
    for _ in range(levels):
        value, schema = {"a": value}, {"type": "object", "properties": {"a": schema}}
    return value, schema


@pytest.mark.parametrize("value, schema", [
    _deep(400), ({}, _deep(400)[1]), (_deep(400)[0], {"$ref": "#/$defs/n", "$defs": {"n": {"properties": {"a": {"$ref": "#/$defs/n"}}}}}),
    (3, {"type": "nonsense"}), (3, {"minimum": "x"}), (3, {"multipleOf": 0}), (3, {"pattern": "("}),
], ids=["deep", "deep schema", "deep value", "unknown type", "minimum", "multiple of", "pattern"])
def test_a_schema_that_can_not_be_used_is_an_answer_and_no_error(value, schema):
    ok, reason = _validate_json_schema(value, json.dumps(schema))
    assert not ok and reason.startswith("schema_check_failed: ")


def test_others_go_on_while_an_answer_is_checked(monkeypatch):
    monkeypatch.setattr(with_llm_backends, "_validate_json_schema", lambda *_a: (time.sleep(0.5), (True, "schema_ok"))[1])

    async def both():
        check = asyncio.create_task(with_llm_backends._check_against_schema({}, "{}", ""))
        turns = 0
        while not check.done():
            await asyncio.sleep(0.01)
            turns += 1
        return turns, check.result()

    turns, result = asyncio.run(both())
    assert turns > 5 and result == (True, "schema_ok")


@pytest.mark.parametrize("first, looks, result", [
    ("schema_validation_error: x", 2, (True, "schema_ok_without_sidecar")),
    ("schema_check_too_long: x", 1, (False, "schema_check_too_long: x")),
])
def test_without_its_citations_an_answer_is_checked_again_only_when_time_was_left(monkeypatch, first, looks, result):
    seen = []

    def check(value, _schema):
        seen.append(value)
        return (False, first) if "sources" in value else (True, "schema_ok")

    monkeypatch.setattr(with_llm_backends, "_validate_json_schema", check)
    assert asyncio.run(with_llm_backends._check_against_schema({"a": 1, "sources": []}, "{}", "/sources")) == result
    assert len(seen) == looks and seen[0] == {"a": 1, "sources": []}
