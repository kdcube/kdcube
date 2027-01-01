import logging
import json
from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.sdk.solutions.react.tools.common import (
    add_block,
    apply_unified_diff,
    diagnose_unified_diff_mismatch,
    tool_call_block,
)
from kdcube_ai_app.apps.chat.sdk.solutions.react.events import block_event_id, block_event_source_id
from kdcube_ai_app.apps.chat.sdk.solutions.react.round import ReactRound
import kdcube_ai_app.apps.chat.sdk.solutions.react.round as react_round
from kdcube_ai_app.apps.chat.sdk.solutions.react.timeline import resolve_artifact_from_timeline


class _RuntimeCtx:
    turn_id = "turn_test"


class _Ctx:
    runtime_ctx = _RuntimeCtx()

    def __init__(self):
        self.blocks = []

    def contribute(self, *, blocks):
        self.blocks.extend(blocks)


def test_python_unified_diff_fallback_offsets_wrong_hunk_start():
    text = "alpha\nbeta\ngamma\ndelta\n"
    patch_text = "\n".join([
        "--- a/demo.txt",
        "+++ b/demo.txt",
        "@@ -1,2 +1,3 @@",
        " gamma",
        "+inserted",
        " delta",
        "",
    ])

    patched, err = apply_unified_diff(text, patch_text)

    assert err is None
    assert patched == "alpha\nbeta\ngamma\ninserted\ndelta\n"


def test_python_unified_diff_fallback_offsets_later_hunk_after_prior_edit():
    text = "alpha\nbeta\ngamma\ndelta\n"
    patch_text = "\n".join([
        "--- a/demo.txt",
        "+++ b/demo.txt",
        "@@ -1,1 +1,2 @@",
        " alpha",
        "+inserted-a",
        "@@ -1,1 +1,2 @@",
        " gamma",
        "+inserted-g",
        "",
    ])

    patched, err = apply_unified_diff(text, patch_text)

    assert err is None
    assert patched == "alpha\ninserted-a\nbeta\ngamma\ninserted-g\ndelta\n"


def test_python_unified_diff_fallback_requires_exact_unicode_context():
    text = (
        "    def test_wrong_method_on_health(self):\n"
        "        # POST is not registered \u2192 405\n"
        "        r = client.post(\"/health\")\n"
        "        assert r.status_code == 405\n"
    )
    patch_text = "\n".join([
        "--- a/test_app.py",
        "+++ b/test_app.py",
        "@@ -1,4 +1,7 @@",
        "     def test_wrong_method_on_health(self):",
        "         # POST is not registered -> 405",
        "         r = client.post(\"/health\")",
        "         assert r.status_code == 405",
        "+",
        "+class TestDataValidation:",
        "+    pass",
        "",
    ])

    patched, err = apply_unified_diff(text, patch_text)

    assert patched is None
    assert err == "hunk_mismatch"


def test_unified_diff_mismatch_diagnostic_reports_expected_and_actual_context():
    text = (
        "    def test_wrong_method_on_health(self):\n"
        "        # POST is not registered \u2192 405\n"
        "        r = client.post(\"/health\")\n"
        "        assert r.status_code == 405\n"
    )
    patch_text = "\n".join([
        "--- a/test_app.py",
        "+++ b/test_app.py",
        "@@ -1,4 +1,7 @@",
        "     def test_wrong_method_on_health(self):",
        "         # POST is not registered -> 405",
        "         r = client.post(\"/health\")",
        "         assert r.status_code == 405",
        "+",
        "+class TestDataValidation:",
        "+    pass",
        "",
    ])

    diagnostic = diagnose_unified_diff_mismatch(text, patch_text)

    assert diagnostic["hunk_index"] == 1
    assert diagnostic["requested_start_line"] == 1
    mismatch = diagnostic["first_mismatch"]
    assert mismatch["patch_line"] == 5
    assert mismatch["target_line"] == 2
    assert "-> 405" in mismatch["expected"]
    assert "\u2192 405" in mismatch["actual"]
    assert diagnostic["matched_old_context_lines_at_requested_start"] == 1


def test_tool_call_block_logs_payload(caplog):
    ctx = _Ctx()
    with caplog.at_level(logging.INFO, logger="kdcube.react.artifacts"):
        tool_call_block(
            ctx_browser=ctx,
            tool_call_id="tc_test",
            tool_id="email.process_user_emails",
            payload={"account": "writer@company.example", "notes": "do not log notes"},
        )

    assert len(ctx.blocks) == 1
    assert "[react.tool.call]" in caplog.text
    assert "turn_id=turn_test" in caplog.text
    assert "call_id=tc_test" in caplog.text
    assert "tool_id=email.process_user_emails" in caplog.text
    assert '"account": "writer@company.example"' in caplog.text
    assert "do not log notes" not in caplog.text


def test_tool_call_block_event_identity_is_derived_from_tool_fields():
    ctx = _Ctx()
    tool_call_block(
        ctx_browser=ctx,
        tool_call_id="tc_old",
        tool_id="react.read",
        payload={"tool_id": "react.read", "tool_call_id": "tc_old", "params": {"paths": ["sk:x"]}},
    )
    assert "event_source_id" not in ctx.blocks[0]
    assert "event_id" not in ctx.blocks[0]
    assert block_event_source_id(ctx.blocks[0]) == "react.read"
    assert block_event_id(ctx.blocks[0]) == "tc_old"

    ctx_enabled = _Ctx()
    ctx_enabled.runtime_ctx = SimpleNamespace(turn_id="turn_test", event_source_pipeline_enabled=True)
    tool_call_block(
        ctx_browser=ctx_enabled,
        tool_call_id="tc_new",
        tool_id="react.read",
        payload={"tool_id": "react.read", "tool_call_id": "tc_new", "params": {"paths": ["sk:x"]}},
    )
    assert "event_source_id" not in ctx_enabled.blocks[0]
    assert "event_id" not in ctx_enabled.blocks[0]
    assert block_event_source_id(ctx_enabled.blocks[0]) == "react.read"
    assert block_event_id(ctx_enabled.blocks[0]) == "tc_new"


def test_tool_blocks_inherit_current_react_iteration():
    ctx = _Ctx()
    ctx.runtime_ctx._current_react_iteration = 4

    tool_call_block(
        ctx_browser=ctx,
        tool_call_id="tc_iter",
        tool_id="react.read",
        payload={"tool_id": "react.read", "tool_call_id": "tc_iter", "params": {"paths": ["sk:x"]}},
    )
    add_block(ctx, {
        "turn": "turn_test",
        "type": "react.tool.result",
        "call_id": "tc_iter",
        "mime": "application/json",
        "path": "conv:tc:turn_test.tc_iter.result",
        "text": '{"ok": true}',
        "meta": {"tool_call_id": "tc_iter"},
    })

    assert ctx.blocks[0]["meta"]["iteration"] == 4
    assert ctx.blocks[1]["meta"]["iteration"] == 4
    delattr(ctx.runtime_ctx, "_current_react_iteration")


@pytest.mark.asyncio
async def test_react_round_execute_uses_origin_iteration_after_state_advance(monkeypatch):
    ctx = _Ctx()
    react = SimpleNamespace(ctx_browser=ctx)

    async def fake_read_handler(*, react=None, ctx_browser, state, tool_call_id):
        assert ctx_browser.runtime_ctx._current_react_iteration == 2
        add_block(ctx_browser, {
            "turn": "turn_test",
            "type": "react.tool.result",
            "call_id": tool_call_id,
            "mime": "application/json",
            "path": "conv:tc:turn_test.tc_iter.result",
            "text": '{"ok": true}',
            "meta": {"tool_call_id": tool_call_id},
        })
        return state

    monkeypatch.setattr(react_round.react_tools, "handle_react_read", fake_read_handler)
    state = {
        "iteration": 3,
        "pending_tool_origin_iteration": 2,
        "pending_tool_call_id": "tc_iter",
        "last_decision": {
            "action": "call_tool",
            "tool_call": {
                "tool_id": "react.read",
                "params": {"paths": ["sk:x"]},
            },
        },
    }

    await ReactRound.execute(react=react, state=state)

    assert ctx.blocks[0]["meta"]["iteration"] == 2
    assert not hasattr(ctx.runtime_ctx, "_current_react_iteration")


def test_tool_call_block_caps_large_payload_text_but_keeps_recoverable_payload(caplog):
    ctx = _Ctx()
    large_content = "0123456789abcdef" * 400
    with caplog.at_level(logging.INFO, logger="kdcube.react.artifacts"):
        tool_call_block(
            ctx_browser=ctx,
            tool_call_id="tc_big",
            tool_id="rendering_tools.write_html",
            payload={
                "tool_id": "rendering_tools.write_html",
                "tool_call_id": "tc_big",
                "params": {
                    "path": "turn_test/files/page.html",
                    "content": large_content,
                },
            },
        )

    assert len(ctx.blocks) == 1
    block = ctx.blocks[0]
    assert block["meta"]["tool_call_preview_capped"] is True
    assert block["meta"]["tool_call_payload_capped"] is True
    assert block["meta"]["full_payload_preserved"] is True
    assert block["payload"]["params"]["content"] == large_content
    assert large_content not in block["text"]
    rendered_payload = json.loads(block["text"])
    assert rendered_payload["tool_call_preview_capped"] is True
    assert rendered_payload["tool_call_payload_capped"] is True
    assert rendered_payload["full_payload_preserved"] is True
    content_marker = rendered_payload["params"]["content"]
    assert content_marker["truncated"] is True
    assert content_marker["text_symbols"] == len(large_content)
    assert content_marker["full_value_ref"] == "conv:tc:turn_test.tc_big.call"
    assert content_marker["full_value_field"] == "params.content"
    assert "saved full tool-call payload" in content_marker["recover_with"]
    assert large_content not in caplog.text

    resolved = resolve_artifact_from_timeline({"blocks": ctx.blocks, "sources_pool": []}, "conv:tc:turn_test.tc_big.call")
    assert resolved["payload"]["params"]["content"] == large_content
    assert resolved["text"] == block["text"]


def test_tool_result_block_logs_text_payload(caplog):
    ctx = _Ctx()
    with caplog.at_level(logging.INFO, logger="kdcube.react.artifacts"):
        add_block(ctx, {
            "turn": "turn_test",
            "type": "react.tool.result",
            "call_id": "tc_test",
            "mime": "application/json",
            "path": "conv:tc:turn_test.tc_test.result",
            "text": '{"ok": true, "file_count": 20}',
            "meta": {"tool_call_id": "tc_test"},
        })

    assert len(ctx.blocks) == 1
    assert "[react.tool.result]" in caplog.text
    assert "turn_id=turn_test" in caplog.text
    assert "call_id=tc_test" in caplog.text
    assert '{"ok": true, "file_count": 20}' in caplog.text


def test_tool_result_binary_block_omits_base64(caplog):
    ctx = _Ctx()
    with caplog.at_level(logging.INFO, logger="kdcube.react.artifacts"):
        add_block(ctx, {
            "turn": "turn_test",
            "type": "react.tool.result",
            "call_id": "tc_test",
            "mime": "application/pdf",
            "path": "conv:fi:turn_test.files/invoice.pdf",
            "base64": "a" * 1024,
            "meta": {"tool_call_id": "tc_test", "physical_path": "turn_test/files/invoice.pdf"},
        })

    assert "[react.tool.result]" in caplog.text
    assert "application/pdf" in caplog.text
    assert "<omitted 1024 chars>" in caplog.text
    assert "aaaaaaaaaaaaaaaa" not in caplog.text
