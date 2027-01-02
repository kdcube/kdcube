"""The check of generated JSON and YAML against a schema never opens what the schema names."""
from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from kdcube_ai_app.apps.chat.sdk.tools import text_proc_utils
from kdcube_ai_app.apps.chat.sdk.tools.text_proc_utils import _validate_json_schema


@pytest.fixture
def listener():
    asked = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"type": "object"}')

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", asked
    server.shutdown()
    server.server_close()


def _schemas(address):
    return {
        "at the top": {"$ref": f"{address}/schema"},
        "inside": {"type": "object", "properties": {"a": {"$ref": f"{address}/schema#/x"}}},
        "in a list": {"allOf": [{"type": "object"}, {"$ref": f"{address}/schema"}]},
        "relative to its own id": {"$id": f"{address}/own", "properties": {"a": {"$ref": "other"}}},
        "dynamic": {"$dynamicRef": f"{address}/schema"},
        "older draft": {"$schema": "http://json-schema.org/draft-07/schema#", "$ref": f"{address}/schema"},
    }


@pytest.mark.parametrize("where", list(_schemas("")))
@pytest.mark.parametrize("text, parse", [('{"a": 1}', text_proc_utils._parse_json), ("a: 1", text_proc_utils._parse_yaml)],
                         ids=["json", "yaml"])
def test_a_schema_that_names_an_address_is_refused_and_nothing_is_opened(listener, where, text, parse):
    address, asked = listener
    value, error = parse(text)
    assert error is None
    ok, reason = _validate_json_schema(value, json.dumps(_schemas(address)[where]))
    assert asked == []
    assert not ok and reason.startswith("schema_ref_unknown") and address not in reason


def test_a_schema_in_a_file_is_not_opened(tmp_path):
    schema = tmp_path / "schema.json"
    schema.write_text('{"type": "object"}')
    assert _validate_json_schema({}, json.dumps({"$ref": schema.as_uri()}))[0] is False


def test_a_schema_may_refer_to_itself_and_to_the_drafts():
    tree = {"$ref": "#/$defs/node", "$defs": {"node": {
        "type": "object", "required": ["name"],
        "properties": {"name": {"type": "string"}, "children": {"type": "array", "items": {"$ref": "#/$defs/node"}}}}}}
    assert _validate_json_schema({"name": "a", "children": [{"name": "b"}]}, json.dumps(tree)) == (True, "schema_ok")
    ok, reason = _validate_json_schema({"name": "a", "children": [{}]}, json.dumps(tree))
    assert not ok and reason.startswith("schema_validation_error")
    named = {"$id": "https://schemas.example.test/own", "$ref": "https://schemas.example.test/own#/$defs/n",
             "$defs": {"n": {"type": "integer"}}}
    assert _validate_json_schema(1, json.dumps(named))[0] is True
    draft = {"$ref": "https://json-schema.org/draft/2020-12/schema"}
    assert _validate_json_schema({"type": "object"}, json.dumps(draft))[0] is True
    assert _validate_json_schema({"type": 7}, json.dumps(draft))[0] is False


def test_the_schemas_of_the_web_search_still_pass(monkeypatch):
    from kdcube_ai_app.apps.chat.sdk.tools.web import with_llm

    used = []

    async def generate(**kwargs):
        used.append(kwargs["schema_json"])
        return "{}"

    monkeypatch.setattr(with_llm, "generate_content_llm", generate)
    asyncio.run(with_llm.sources_reconciler(object(), "o", ["q"], [{"sid": 1, "title": "t", "text": "x"}]))
    pages = [{"sid": sid, "content": "x"} for sid in (1, 2, 3)]   # up to two are kept without asking
    asyncio.run(with_llm.sources_content_filter(object(), "o", ["q"], pages))
    reconciler, chosen = used
    kept = [{"sid": 1, "o_relevance": 0.9, "q_relevance": [{"qid": "1", "score": 0.5}]}]
    assert _validate_json_schema(kept, reconciler) == (True, "schema_ok")
    assert _validate_json_schema([{"sid": "one"}], reconciler)[0] is False
    assert _validate_json_schema([1, 2], chosen) == (True, "schema_ok")
    assert _validate_json_schema(["one"], chosen)[0] is False
