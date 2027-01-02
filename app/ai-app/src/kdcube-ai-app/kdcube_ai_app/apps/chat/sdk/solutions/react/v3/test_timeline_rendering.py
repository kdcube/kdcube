# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Elena Viter

from __future__ import annotations

import asyncio
import base64
import json
from types import ModuleType

import pytest

from kdcube_ai_app.apps.chat.sdk.events import event_source_declaration
from kdcube_ai_app.apps.chat.sdk.events.subsystem import EventSourceSubsystem
from kdcube_ai_app.apps.chat.sdk.runtime.harness.workspace import artifact_outdir_for
from kdcube_ai_app.apps.chat.sdk.solutions.react.events.policies import announce_event_policy
from kdcube_ai_app.apps.chat.sdk.solutions.react.v2.timeline import Timeline
from kdcube_ai_app.apps.chat.sdk.solutions.react.proto import RuntimeCtx
from kdcube_ai_app.apps.chat.sdk.solutions.react.round import ReactRound
from kdcube_ai_app.apps.chat.sdk.solutions.react.v2.plan import (
    build_plan_ack_block,
    build_plan_block,
    create_plan_snapshot,
)


def _run(coro):
    return asyncio.run(coro)


def _module(name: str, **attrs):
    mod = ModuleType(name)
    for key, value in attrs.items():
        setattr(mod, key, value)
    return mod


@pytest.mark.asyncio
async def test_event_timeline_projection_renders_json_without_mutating_storage():
    def list_event_sources():
        return [
            event_source_declaration(
                event_source_id="bundle.snapshot",
                policies=[
                    {
                        "react_phase": "timeline_projection",
                        "event_policy_id": "react.timeline_projection.snapshot_default",
                    }
                ],
            )
        ]

    event_sources = EventSourceSubsystem(modules=[{"mod": _module("snapshot_events", list_event_sources=list_event_sources)}])
    ctx = RuntimeCtx(
        turn_id="turn_cur",
        started_at="2026-02-09T00:00:00Z",
        event_sources=event_sources,
        event_source_pipeline_enabled=True,
    )
    tl = Timeline(runtime=ctx)
    raw_event = {
        "event_id": "ev_1",
        "event_source_id": "bundle.snapshot",
        "event_type": "event.snapshot",
        "logical_path": "conv:ev:turn_cur.events/ev_1",
        "story_id": "issue:BUG-1",
        "reactive": False,
        "status": "success",
        "ret": {
            "title": "Issue draft snapshot",
            "snapshot_ref": "nmsp:snapshots/BUG-1/latest",
            "fields": {"title": "Browser crash"},
        },
    }
    tl.blocks.append(
        tl._block(
            type="event.snapshot",
            author="user",
            turn_id="turn_cur",
            ts="2026-02-09T00:00:00Z",
            path="conv:ev:turn_cur.events/ev_1",
            mime="application/json",
            text=json.dumps(raw_event, indent=2),
            meta={
                "event_source_id": "bundle.snapshot",
                "event_id": "ev_1",
                "event_type": "event.snapshot",
            },
        )
    )

    rendered = await tl.render(cache_last=False, include_sources=False, include_announce=False)
    text = "\n".join(str(block.get("text") or "") for block in rendered if isinstance(block, dict))

    assert "[SNAPSHOT EVENT]" in text
    assert "event_source_id: bundle.snapshot" in text
    assert "story_id: issue:BUG-1" in text
    assert "snapshot_ref: nmsp:snapshots/BUG-1/latest" in text
    assert '"fields"' not in text
    assert tl.blocks[0]["mime"] == "application/json"
    assert json.loads(tl.blocks[0]["text"]) == raw_event
    assert "event_render_policy" not in (tl.blocks[0].get("meta") or {})


@pytest.mark.asyncio
async def test_announce_production_runs_after_cache_markers_and_stays_uncached():
    @announce_event_policy(event_policy_id="bundle.announce.canvas")
    def announce_canvas(target, *, timeline_blocks, source, **_ctx):
        latest = [
            block
            for block in timeline_blocks
            if (block.get("meta") or {}).get("event_source_id") == source.event_source_id
        ][-1]
        target.append({
            "type": "announce.canvas",
            "text": f"ANNOUNCE canvas ready: {latest.get('path')}",
            "meta": {"event_source_id": source.event_source_id},
        })
        return target

    def list_event_sources():
        return [
            event_source_declaration(
                event_source_id="bundle.canvas",
                policies=[
                    {
                        "react_phase": "timeline_projection",
                        "event_policy_id": "react.timeline_projection.canvas_default",
                    },
                    {
                        "react_phase": "announce_production",
                        "event_policy_id": "bundle.announce.canvas",
                    },
                ],
            )
        ]

    event_sources = EventSourceSubsystem(modules=[{
        "mod": _module(
            "canvas_events",
            list_event_sources=list_event_sources,
            announce_canvas=announce_canvas,
        )
    }])
    ctx = RuntimeCtx(
        turn_id="turn_cur",
        started_at="2026-02-09T00:00:00Z",
        event_sources=event_sources,
        event_source_pipeline_enabled=True,
    )
    tl = Timeline(runtime=ctx)
    tl.blocks.extend([
        tl._block(type="turn.header", author="system", turn_id="turn_cur", ts=ctx.started_at, text=""),
        tl._block(
            type="event.canvas",
            author="user",
            turn_id="turn_cur",
            ts=ctx.started_at,
            path="conv:ev:turn_cur.events/ev_canvas",
            mime="application/json",
            text=json.dumps({
                "event_id": "ev_canvas",
                "event_source_id": "bundle.canvas",
                "event_type": "event.canvas",
                "logical_path": "conv:ev:turn_cur.events/ev_canvas",
                "status": "success",
                "ret": {"canvas_id": "canvas:user:main", "revision": 3},
            }),
            meta={
                "event_source_id": "bundle.canvas",
                "event_id": "ev_canvas",
                "event_type": "event.canvas",
            },
        ),
    ])

    rendered = await tl.render(cache_last=True, include_sources=False, include_announce=True)
    text_blocks = [block for block in rendered if isinstance(block, dict) and block.get("type") == "text"]
    all_text = "\n".join(str(block.get("text") or "") for block in text_blocks)
    announce_blocks = [block for block in text_blocks if "ANNOUNCE canvas ready" in str(block.get("text") or "")]

    assert "[CANVAS EVENT]" in all_text
    assert "event_source_id: bundle.canvas" in all_text
    assert "ANNOUNCE canvas ready: conv:ev:turn_cur.events/ev_canvas" in all_text
    assert announce_blocks and not announce_blocks[0].get("cache")
    assert not any((block.get("meta") or {}).get("event_render_policy") for block in tl.blocks)


def test_bind_params_normalizes_visible_physical_artifact_ref_to_logical_ref(tmp_path):
    artifact = artifact_outdir_for(tmp_path) / "turn_cur" / "files" / "report.html"
    artifact.parent.mkdir(parents=True)
    artifact.write_text("<html>ok</html>", encoding="utf-8")
    ctx = RuntimeCtx(turn_id="turn_cur", started_at="2026-02-09T00:00:00Z", outdir=str(tmp_path))
    tl = Timeline(runtime=ctx)
    tl.blocks.append({
        "type": "react.tool.result",
        "turn_id": "turn_cur",
        "path": "conv:fi:turn_cur.files/report.html",
        "mime": "text/html",
        "text": "<html>ok</html>",
        "meta": {
            "artifact_path": "conv:fi:turn_cur.files/report.html",
            "physical_path": "turn_cur/files/report.html",
            "visibility": "external",
        },
    })

    params, _lineage, violations = tl.bind_params_with_refs(
        base_params={"content": "ref:turn_cur/files/report.html"},
        tool_id="rendering_tools.write_pdf",
        visible_paths=tl.visible_paths(),
    )

    assert violations == []
    assert params["content"] == "<html>ok</html>"


def test_bind_params_resolves_visible_canonical_artifact_ref(tmp_path):
    artifact = artifact_outdir_for(tmp_path) / "turn_cur" / "files" / "report.html"
    artifact.parent.mkdir(parents=True)
    artifact.write_text("<html>bare</html>", encoding="utf-8")
    ctx = RuntimeCtx(turn_id="turn_cur", started_at="2026-02-09T00:00:00Z", outdir=str(tmp_path))
    tl = Timeline(runtime=ctx)
    tl.blocks.append({
        "type": "react.tool.result",
        "turn_id": "turn_cur",
        "path": "conv:fi:turn_cur.files/report.html",
        "mime": "text/html",
        "text": "<html>bare</html>",
        "meta": {
            "artifact_path": "conv:fi:turn_cur.files/report.html",
            "physical_path": "turn_cur/files/report.html",
            "visibility": "external",
        },
    })

    params, _lineage, violations = tl.bind_params_with_refs(
        base_params={"content": "ref:conv:fi:turn_cur.files/report.html"},
        tool_id="rendering_tools.write_pdf",
        visible_paths=tl.visible_paths(),
    )

    assert violations == []
    assert params["content"] == "<html>bare</html>"


def test_bind_params_normalizes_current_turn_files_ref_when_visible(tmp_path):
    artifact = artifact_outdir_for(tmp_path) / "turn_cur" / "files" / "ai_security_news" / "slides.html"
    artifact.parent.mkdir(parents=True)
    artifact.write_text("<html>slides</html>", encoding="utf-8")
    ctx = RuntimeCtx(turn_id="turn_cur", started_at="2026-02-09T00:00:00Z", outdir=str(tmp_path))
    tl = Timeline(runtime=ctx)
    tl.blocks.append({
        "type": "react.tool.result",
        "turn_id": "turn_cur",
        "path": "conv:fi:turn_cur.files/ai_security_news/slides.html",
        "mime": "text/html",
        "text": "<html>slides</html>",
        "meta": {
            "artifact_path": "conv:fi:turn_cur.files/ai_security_news/slides.html",
            "physical_path": "turn_cur/files/ai_security_news/slides.html",
            "visibility": "external",
        },
    })

    params, _lineage, violations = tl.bind_params_with_refs(
        base_params={"content": "ref:files/ai_security_news/slides.html"},
        tool_id="rendering_tools.write_pptx",
        visible_paths=tl.visible_paths(),
    )

    assert params["content"] == "<html>slides</html>"
    assert violations == [{
        "code": "ref_path_normalized",
        "severity": "warning",
        "path": "files/ai_security_news/slides.html",
        "param": "content",
        "resolved_ref": "conv:fi:turn_cur.files/ai_security_news/slides.html",
        "message": (
            "Accepted shorthand `ref:files/ai_security_news/slides.html` because it matched visible artifact "
            "`ref:conv:fi:turn_cur.files/ai_security_news/slides.html`. Prefer the canonical ref next time."
        ),
    }]


def test_bind_params_reports_logical_ref_hint_for_unresolved_physical_ref():
    ctx = RuntimeCtx(turn_id="turn_cur", started_at="2026-02-09T00:00:00Z")
    tl = Timeline(runtime=ctx)

    params, _lineage, violations = tl.bind_params_with_refs(
        base_params={"content": "ref:turn_cur/files/missing.html"},
        tool_id="rendering_tools.write_pdf",
        visible_paths=tl.visible_paths(),
    )

    assert params["content"] is None
    assert violations == [{
        "code": "ref_not_visible",
        "path": "turn_cur/files/missing.html",
        "param": "content",
        "suggested_ref": "conv:fi:turn_cur.files/missing.html",
        "message": "ref: bindings use logical artifact paths such as conv:fi:conv_<conversation_id>.turn_<id>.files/<file>, not physical turn/<namespace>/<file> paths.",
    }]


def test_bind_params_reports_canonical_hint_for_unresolved_files_shorthand():
    ctx = RuntimeCtx(turn_id="turn_cur", started_at="2026-02-09T00:00:00Z")
    tl = Timeline(runtime=ctx)

    params, _lineage, violations = tl.bind_params_with_refs(
        base_params={"content": "ref:files/missing.html"},
        tool_id="rendering_tools.write_pdf",
        visible_paths=tl.visible_paths(),
    )

    assert params["content"] is None
    assert violations == [{
        "code": "ref_not_visible",
        "path": "files/missing.html",
        "param": "content",
        "suggested_ref": "conv:fi:turn_cur.files/missing.html",
        "message": "ref: bindings use logical artifact paths such as conv:fi:conv_<conversation_id>.turn_<id>.files/<file>, not physical turn/<namespace>/<file> paths.",
    }]


def test_multimodal_token_estimate_counts_model_message_data_blocks():
    ctx = RuntimeCtx(turn_id="turn_mm", started_at="2026-02-09T00:00:00Z")
    tl = Timeline(runtime=ctx)

    image_b64 = (
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8"
        "/x8AAwMCAO+/p9sAAAAASUVORK5CYII="
    )
    pdf_b64 = base64.b64encode(
        b"%PDF-1.4\n1 0 obj << /Type /Page >> endobj\n%%EOF"
    ).decode("ascii")

    tokens = tl._estimate_model_message_tokens([
        {"type": "image", "data": image_b64, "media_type": "image/png"},
        {
            "type": "document",
            "source": {
                "type": "base64",
                "media_type": "application/pdf",
                "data": pdf_b64,
            },
        },
    ])

    assert tokens >= 4101


def test_multimodal_token_estimate_counts_visible_timeline_blocks_only():
    ctx = RuntimeCtx(turn_id="turn_mm", started_at="2026-02-09T00:00:00Z")
    tl = Timeline(runtime=ctx)
    pdf_b64 = base64.b64encode(
        b"%PDF-1.4\n1 0 obj << /Type /Page >> endobj\n%%EOF"
    ).decode("ascii")

    visible = tl._estimate_block_tokens(
        tl._block(
            type="user.attachment",
            author="user",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            mime="application/pdf",
            path="conv:fi:turn_mm.user.attachments/doc.pdf",
            text="[USER ATTACHMENT] doc.pdf",
            base64=pdf_b64,
        )
    )
    hidden = tl._estimate_block_tokens(
        tl._block(
            type="user.attachment",
            author="user",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            mime="application/pdf",
            path="conv:fi:turn_mm.user.attachments/doc.pdf",
            base64=pdf_b64,
            meta={"hidden": True, "replacement_text": "[HIDDEN] doc.pdf"},
        )
    )

    assert visible >= 4100
    assert hidden < visible


def test_generated_pdf_tool_result_is_not_attached_as_model_document():
    ctx = RuntimeCtx(turn_id="turn_pdf", started_at="2026-02-09T00:00:00Z")
    tl = Timeline(runtime=ctx)
    pdf_b64 = base64.b64encode(
        b"%PDF-1.4\n1 0 obj << /Type /Page >> endobj\n%%EOF"
    ).decode("ascii")

    tl.blocks.extend([
        tl._block(type="turn.header", author="system", turn_id=ctx.turn_id, ts=ctx.started_at, text=""),
        tl._block(
            type="react.tool.result",
            author="agent",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            mime="application/pdf",
            path="conv:fi:turn_pdf.files/report.pdf",
            text="[FILE] report.pdf",
            base64=pdf_b64,
        ),
    ])

    rendered = _run(tl.render(cache_last=True))
    text = "\n".join(b.get("text", "") for b in rendered if b.get("type") == "text")

    assert tl._estimate_blocks_tokens(tl.blocks) < 4100
    assert not any(b.get("type") == "document" for b in rendered)
    assert "[BINARY FILE NOT ATTACHED DIRECTLY TO MODEL]" in text
    assert "generated PDF/tool artifact" in text
    assert "provider_tokens_estimate_if_attached:" in text


def test_invalid_image_tool_result_is_omitted_from_model_input():
    ctx = RuntimeCtx(turn_id="turn_bad_image", started_at="2026-02-09T00:00:00Z")
    tl = Timeline(runtime=ctx)
    invalid_b64 = base64.b64encode(b"x" * 32).decode("ascii")
    artifact_path = "conv:fi:turn_bad_image.files/extracted_image.png"

    tl.blocks.extend([
        tl._block(type="turn.header", author="system", turn_id=ctx.turn_id, ts=ctx.started_at, text=""),
        tl._block(
            type="react.tool.result",
            author="agent",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            mime="image/png",
            path=artifact_path,
            base64=invalid_b64,
        ),
    ])

    rendered = _run(tl.render(cache_last=True))
    text = "\n".join(b.get("text", "") for b in rendered if b.get("type") == "text")

    assert not any(b.get("type") == "image" for b in rendered)
    assert "[IMAGE OMITTED FROM MODEL INPUT]" in text
    assert f"path: {artifact_path}" in text
    assert "reason: invalid_image_data" in text


def test_tool_result_summary_accepts_string_error_payload():
    ctx = RuntimeCtx(turn_id="turn_tool_error", started_at="2026-02-09T00:00:00Z")
    tl = Timeline(runtime=ctx)

    payload = {
        "artifact_path": "conv:tc:turn_tool_error.tc_1.result",
        "mime": "text/plain",
        "kind": "file",
        "visibility": "internal",
        "tool_call_id": "tc_1",
        "description": "Tool call failed before producing a structured error object",
        "status": "error",
        "error": "subprocess failed while importing module",
    }
    tl.blocks.extend([
        tl._block(type="turn.header", author="system", turn_id=ctx.turn_id, ts=ctx.started_at, text=""),
        tl._block(
            type="react.tool.result",
            author="agent",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            mime="application/json",
            path="conv:tc:turn_tool_error.tc_1.result",
            text=json.dumps(payload),
        ),
    ])

    rendered = _run(tl.render(cache_last=True))
    text = "\n".join(b.get("text", "") for b in rendered if b.get("type") == "text")

    assert "[TOOL RESULT" in text
    assert "Status: error" in text
    assert "subprocess failed while importing module" in text


def test_react_read_pdf_result_is_attached_as_model_document():
    ctx = RuntimeCtx(turn_id="turn_pdf_read", started_at="2026-02-09T00:00:00Z")
    tl = Timeline(runtime=ctx)
    pdf_b64 = base64.b64encode(
        b"%PDF-1.4\n1 0 obj << /Type /Page >> endobj\n%%EOF"
    ).decode("ascii")

    tl.blocks.extend([
        tl._block(type="turn.header", author="system", turn_id=ctx.turn_id, ts=ctx.started_at, text=""),
        tl._block(
            type="react.tool.call",
            author="agent",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            mime="application/json",
            path="conv:tc:turn_pdf_read.read1.call",
            text=json.dumps({"tool_id": "react.read", "tool_call_id": "read1", "params": {"paths": ["conv:fi:turn_pdf_read.files/report.pdf"]}}),
        ),
        tl._block(
            type="react.tool.result",
            author="agent",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            mime="application/pdf",
            path="conv:fi:turn_pdf_read.files/report.pdf",
            base64=pdf_b64,
            meta={"tool_call_id": "read1", "tool_id": "react.read"},
        ),
    ])

    rendered = _run(tl.render(cache_last=True))

    assert tl._estimate_blocks_tokens(tl.blocks) >= 4100
    assert any(b.get("type") == "document" for b in rendered)


def test_timeline_rendering_with_attachment_and_tool_blocks():
    ctx = RuntimeCtx(turn_id="turn_123", started_at="2026-02-09T00:00:00Z")
    tl = Timeline(runtime=ctx)

    tl.blocks.extend([
        tl._block(type="turn.header", author="system", turn_id=ctx.turn_id, ts=ctx.started_at, text="[TURN turn_123]"),
        tl._block(
            type="user.prompt",
            author="user",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            path="conv:ar:turn_123.user.prompt",
            text="[USER MESSAGE]\n[path: conv:ar:turn_123.user.prompt]\nhello",
        ),
        tl._block(
            type="user.attachment.meta",
            author="user",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            path="conv:fi:turn_123.user.attachments/menu.pdf",
            text="[USER ATTACHMENT] menu.pdf | application/pdf\n[logical_path: conv:fi:turn_123.user.attachments/menu.pdf]\n[physical_path: exists (derive)]",
            meta={"physical_path": "turn_123/attachments/menu.pdf"},
        ),
        tl._block(
            type="user.attachment",
            author="user",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            path="conv:fi:turn_123.user.attachments/menu.pdf",
            mime="application/pdf",
            base64="QUJD",
        ),
        tl._block(
            type="user.attachment.meta",
            author="user",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            path="conv:fi:turn_123.user.attachments/notes.txt",
            text="[USER ATTACHMENT] notes.txt | text/plain\n[logical_path: conv:fi:turn_123.user.attachments/notes.txt]\n[physical_path: exists (derive)]",
            meta={"physical_path": "turn_123/attachments/notes.txt"},
        ),
        tl._block(
            type="user.attachment.text",
            author="user",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            path="conv:fi:turn_123.user.attachments/notes.txt",
            text="[USER ATTACHMENT TEXT]\n[path: conv:fi:turn_123.user.attachments/notes.txt]\nhello notes",
        ),
        tl._block(
            type="react.tool.call",
            author="agent",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            mime="application/json",
            path="conv:tc:turn_123.abc.call",
            text='{"tool_id":"web_tools.web_search","tool_call_id":"abc"}',
        ),
        # react.write (display + file)
        tl._block(
            type="react.tool.call",
            author="agent",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            mime="application/json",
            path="conv:tc:turn_123.write1.call",
            text='{"tool_id":"react.write","tool_call_id":"write1","params":{"path":"turn_123/files/draft.md","kind":"file"}}',
        ),
        tl._block(
            type="react.tool.result",
            author="agent",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            mime="application/json",
            path="conv:tc:turn_123.write1.result",
            text='{"artifact_path":"conv:fi:turn_123.files/draft.md","physical_path":"turn_123/files/draft.md","tool_call_id":"write1","kind":"file","visibility":"external"}',
        ),
        tl._block(
            type="react.tool.result",
            author="agent",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            mime="text/markdown",
            path="conv:fi:turn_123.files/draft.md",
            text="# Draft\\n",
        ),
        # exec tool call referencing the file written above
        tl._block(
            type="react.tool.call",
            author="agent",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            mime="application/json",
            path="conv:tc:turn_123.exec1.call",
            text='{"tool_id":"exec_tools.execute_code_python","tool_call_id":"exec1","params":{"code":"open(\'turn_123/files/draft.md\').read()"}}',
        ),
    ])

    rendered = _run(tl.render(cache_last=True))
    text_blocks = [b for b in rendered if b.get("type") == "text"]
    doc_blocks = [b for b in rendered if b.get("type") == "document"]
    assert all(b.get("type") in {"text", "document", "image"} for b in rendered)

    assert any("TURN turn_123" in b.get("text", "") for b in text_blocks)
    assert any("[path: conv:ar:turn_123.user.prompt]" in b.get("text", "") for b in text_blocks)
    assert any("[logical_path: conv:fi:turn_123.user.attachments/menu.pdf]" in b.get("text", "") for b in text_blocks)
    assert any("[physical_path: exists (derive)]" in b.get("text", "") for b in text_blocks)
    assert any("conv:fi:turn_123.user.attachments/notes.txt" in b.get("text", "") for b in text_blocks)
    assert any("hello notes" in b.get("text", "") for b in text_blocks)
    assert any("conv:fi:turn_123.files/draft.md" in b.get("text", "") for b in text_blocks)
    assert doc_blocks, "Expected a document block for the PDF attachment"


def test_empty_current_round_renders_self_explaining_hint():
    """A live round with nothing in it yet (only react.round.start) must render
    an in-band hint inside its frame, so the model does not misread the empty
    box abutting the user prompt as a truncated message. Regression: the agent
    reported the user's message as 'cut off' at the ROUND 1 frame."""
    ctx = RuntimeCtx(turn_id="turn_empty", started_at="2026-02-09T00:00:00Z")
    tl = Timeline(runtime=ctx)
    tl.blocks.extend([
        tl._block(type="turn.header", author="system", turn_id=ctx.turn_id, ts=ctx.started_at, text="[TURN turn_empty]"),
        tl._block(
            type="user.prompt",
            author="user",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            path="conv:ar:turn_empty.user.prompt",
            text="[USER MESSAGE]\ncan you look for last message in my gmail account",
        ),
        # the live current round — begins with round.start and nothing else yet
        {
            **tl._block(
                type="react.round.start",
                author="react",
                turn_id=ctx.turn_id,
                ts=ctx.started_at,
                path="conv:ar:turn_empty.react.round.start.tc_0",
                text="",
                meta={"tool_call_id": "tc_0", "iteration": 0},
            ),
            "call_id": "tc_0",
        },
    ])

    rendered = _run(tl.render(cache_last=True))
    joined = "\n".join(b.get("text", "") for b in rendered if b.get("type") == "text")

    assert "ROUND 1" in joined
    assert "has not produced anything yet" in joined
    # the user message and the round frame are both present and distinct
    assert "gmail account" in joined
    # the hint sits between the ROUND header and its footer
    round_pos = joined.index("ROUND 1")
    hint_pos = joined.index("has not produced anything yet")
    footer_pos = joined.index("└", round_pos)
    assert round_pos < hint_pos < footer_pos


def test_non_empty_round_has_no_empty_hint():
    """A round that produced content must NOT carry the empty-round hint."""
    ctx = RuntimeCtx(turn_id="turn_busy", started_at="2026-02-09T00:00:00Z")
    tl = Timeline(runtime=ctx)
    tl.blocks.extend([
        tl._block(type="turn.header", author="system", turn_id=ctx.turn_id, ts=ctx.started_at, text="[TURN turn_busy]"),
        tl._block(
            type="user.prompt", author="user", turn_id=ctx.turn_id, ts=ctx.started_at,
            path="conv:ar:turn_busy.user.prompt", text="[USER MESSAGE]\nhello",
        ),
        {
            **tl._block(
                type="react.round.start", author="react", turn_id=ctx.turn_id, ts=ctx.started_at,
                path="conv:ar:turn_busy.react.round.start.tc_0", text="",
                meta={"tool_call_id": "tc_0", "iteration": 0},
            ),
            "call_id": "tc_0",
        },
        tl._block(
            type="react.tool.call", author="agent", turn_id=ctx.turn_id, ts=ctx.started_at,
            mime="application/json", path="conv:tc:turn_busy.tc_0.call",
            text='{"tool_id":"web_tools.web_search","tool_call_id":"tc_0"}',
            meta={"tool_call_id": "tc_0", "iteration": 0},
        ),
    ])

    rendered = _run(tl.render(cache_last=True))
    joined = "\n".join(b.get("text", "") for b in rendered if b.get("type") == "text")
    assert "ROUND 1" in joined
    assert "has not produced anything yet" not in joined


def test_large_tool_result_is_rendered_as_preview_with_shape():
    ctx = RuntimeCtx(
        turn_id="turn_large",
        started_at="2026-05-08T00:00:00Z",
        tool_result_preview_max_text_symbols=600,
    )
    tl = Timeline(runtime=ctx)
    payload = {
        "ok": True,
        "new_count": 50,
        "messages": [
            {
                "message_id": "m1",
                "from": "Sender <sender@example.com>",
                "subject": "Large newsletter",
                "date": "Fri, 08 May 2026 00:00:00 +0000",
                "snippet": "hello",
                "body_excerpt": "A" * 5000,
            },
            {
                "message_id": "m2",
                "from": "Other <other@example.com>",
                "subject": "Second",
                "date": "Fri, 08 May 2026 00:01:00 +0000",
                "snippet": "hello",
                "body_excerpt": "B" * 5000,
            },
        ],
    }
    raw_text = json.dumps(payload, ensure_ascii=False)

    tl.blocks.extend([
        tl._block(type="turn.header", author="system", turn_id=ctx.turn_id, ts=ctx.started_at, text=""),
        tl._block(
            type="react.tool.call",
            author="agent",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            mime="application/json",
            path="conv:tc:turn_large.tc_email.call",
            text=json.dumps({
                "tool_id": "email.process_user_emails",
                "tool_call_id": "tc_email",
                "params": {"account": "writer@company.example", "limit": 50},
            }),
        ),
        tl._block(
            type="react.tool.result",
            author="agent",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            mime="application/json",
            path="conv:tc:turn_large.tc_email.result",
            text=raw_text,
        ),
    ])

    rendered = _run(tl.render(cache_last=True))
    joined = "\n".join(b.get("text", "") for b in rendered if b.get("type") == "text")

    assert tl.blocks[-1]["text"] == raw_text
    assert "[TOOL RESULT PREVIEW TRUNCATED]" in joined
    assert "mime: application/json" in joined
    assert "payload:" in joined
    assert "full_text_chars:" in joined
    assert "shape_depth: 4" in joined
    assert '"messages":' in joined
    assert '"type": "list[2]"' in joined
    assert "ranged react.read items" in joined
    assert len(joined) < len(raw_text)
    assert "A" * 1000 not in joined


def test_large_text_artifact_is_rendered_as_bounded_preview():
    ctx = RuntimeCtx(
        turn_id="turn_artifact",
        started_at="2026-05-08T00:00:00Z",
        tool_result_preview_max_text_symbols=140,
    )
    tl = Timeline(runtime=ctx)
    artifact_text = "\n".join(
        f"line {idx}: " + ("X" * 40)
        for idx in range(1, 30)
    )

    tl.blocks.extend([
        tl._block(type="turn.header", author="system", turn_id=ctx.turn_id, ts=ctx.started_at, text=""),
        tl._block(
            type="react.tool.call",
            author="agent",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            mime="application/json",
            path="conv:tc:turn_artifact.tc_write.call",
            text=json.dumps({
                "tool_id": "react.write",
                "tool_call_id": "tc_write",
                "params": {"path": "files/report.md", "channel": "canvas", "kind": "display"},
            }),
        ),
        tl._block(
            type="react.tool.result",
            author="agent",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            mime="text/markdown",
            path="conv:fi:turn_artifact.files/report.md",
            text=artifact_text,
            meta={
                "tool_call_id": "tc_write",
                "text_symbols": len(artifact_text),
                "size_bytes": len(artifact_text.encode("utf-8")),
                "line_count": 29,
                "physical_path": "turn_artifact/files/report.md",
            },
        ),
    ])

    rendered = _run(tl.render(cache_last=True))
    joined = "\n".join(b.get("text", "") for b in rendered if b.get("type") == "text")

    assert tl.blocks[-1]["text"] == artifact_text
    assert "[ARTIFACT PREVIEW TRUNCATED]" in joined
    assert "logical_path: conv:fi:turn_artifact.files/report.md" in joined
    assert "physical_path: exists (derive)" in joined
    assert "preview_lines: [1-" in joined
    assert "line_numbers: lines" in joined
    assert "Use react.rg on the file to find relevant regions before editing." in joined
    assert "line 29:" not in joined
    assert len(joined) < len(artifact_text)


def test_small_text_artifact_is_rendered_with_line_numbers():
    ctx = RuntimeCtx(
        turn_id="turn_small_artifact",
        started_at="2026-05-08T00:00:00Z",
        tool_result_preview_max_text_symbols=1000,
    )
    tl = Timeline(runtime=ctx)
    artifact_text = "alpha\nbeta\ngamma\n"

    tl.blocks.extend([
        tl._block(type="turn.header", author="system", turn_id=ctx.turn_id, ts=ctx.started_at, text=""),
        tl._block(
            type="react.tool.call",
            author="agent",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            mime="application/json",
            path="conv:tc:turn_small_artifact.tc_write.call",
            text=json.dumps({
                "tool_id": "react.write",
                "tool_call_id": "tc_write",
                "params": {"path": "files/demo/a.txt", "channel": "canvas", "kind": "display"},
            }),
        ),
        tl._block(
            type="react.tool.result",
            author="agent",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            mime="text/plain",
            path="conv:fi:turn_small_artifact.files/demo/a.txt",
            text=artifact_text,
            meta={
                "tool_call_id": "tc_write",
                "text_symbols": len(artifact_text),
                "size_bytes": len(artifact_text.encode("utf-8")),
                "line_count": 3,
                "physical_path": "turn_small_artifact/files/demo/a.txt",
            },
        ),
    ])

    rendered = _run(tl.render(cache_last=True))
    joined = "\n".join(b.get("text", "") for b in rendered if b.get("type") == "text")

    assert tl.blocks[-1]["text"] == artifact_text
    assert "logical_path: conv:fi:turn_small_artifact.files/demo/a.txt" in joined
    assert "lines: [1-3]/3" in joined
    assert "line_numbers: lines" in joined
    assert "     1\talpha" in joined
    assert "     2\tbeta" in joined
    assert "[ARTIFACT PREVIEW TRUNCATED]" not in joined


def test_preformatted_text_file_preview_is_not_line_numbered_twice():
    ctx = RuntimeCtx(
        turn_id="turn_exec_preview",
        started_at="2026-05-08T00:00:00Z",
        tool_result_preview_max_text_symbols=1000,
    )
    tl = Timeline(runtime=ctx)
    preview_text = "\n".join([
        "[TEXT FILE PREVIEW]",
        "path: turn_exec_preview/files/demo/a.py",
        "lines: [1-2]/2",
        "line_count: 2",
        "text_symbols: 21",
        "visible_text_symbols: 21",
        "preview_cap_text_symbols: 8000",
        "line_numbers: lines",
        "",
        "     1\talpha = 1",
        "     2\tbeta = 2",
    ])

    tl.blocks.extend([
        tl._block(type="turn.header", author="system", turn_id=ctx.turn_id, ts=ctx.started_at, text=""),
        tl._block(
            type="react.tool.call",
            author="agent",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            mime="application/json",
            path="conv:tc:turn_exec_preview.tc_exec.call",
            text=json.dumps({
                "tool_id": "exec_tools.execute_code_python",
                "tool_call_id": "tc_exec",
                "params": {"prog_name": "write_file"},
            }),
        ),
        tl._block(
            type="react.tool.result",
            author="agent",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            mime="text/plain",
            path="conv:fi:turn_exec_preview.files/demo/a.py",
            text=preview_text,
            meta={
                "tool_call_id": "tc_exec",
                "text_symbols": 21,
                "size_bytes": 21,
                "line_count": 2,
                "physical_path": "turn_exec_preview/files/demo/a.py",
                "projection": {
                    "phase": "block_production",
                    "producer": "exec_tools.execute_code_python",
                    "format": "text_file_preview.v1",
                    "already_rendered": True,
                },
            },
        ),
    ])

    rendered = _run(tl.render(cache_last=True))
    joined = "\n".join(b.get("text", "") for b in rendered if b.get("type") == "text")

    assert "logical_path: conv:fi:turn_exec_preview.files/demo/a.py" in joined
    assert "[TEXT FILE PREVIEW]" in joined
    assert "path: turn_exec_preview/files/demo/a.py" in joined
    assert "     1\talpha = 1" in joined
    assert "     2\tbeta = 2" in joined
    assert "     1\t[TEXT FILE PREVIEW]" not in joined
    assert "content:\n     1\t[TEXT FILE PREVIEW]" not in joined


def test_large_internal_note_and_code_are_rendered_as_bounded_previews():
    ctx = RuntimeCtx(
        turn_id="turn_large_internal",
        started_at="2026-05-08T00:00:00Z",
        tool_result_preview_max_text_symbols=120,
    )
    tl = Timeline(runtime=ctx)
    html_text = "<!doctype html>\n" + "\n".join(f"<button>Button {idx}</button>" for idx in range(80))
    code_text = "html = '''\n" + html_text + "\n'''\nprint(len(html))"

    tl.blocks.extend([
        tl._block(type="turn.header", author="system", turn_id=ctx.turn_id, ts=ctx.started_at, text=""),
        tl._block(
            type="react.note",
            author="agent",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            path="conv:fi:turn_large_internal.files/app.html",
            text=html_text,
        ),
        tl._block(
            type="react.tool.code",
            author="agent",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            path="conv:fi:turn_large_internal.code.tc_exec",
            text=code_text,
            meta={"tool_call_id": "tc_exec"},
        ),
    ])

    rendered = _run(tl.render(cache_last=True))
    joined = "\n".join(b.get("text", "") for b in rendered if b.get("type") == "text")

    assert tl.blocks[1]["text"] == html_text
    assert tl.blocks[2]["text"] == code_text
    assert "[INTERNAL NOTE PREVIEW TRUNCATED]" in joined
    assert "[CODE PREVIEW TRUNCATED]" in joined
    code_section = joined[joined.index("[CODE PREVIEW TRUNCATED]"):]
    assert "Use react.rg on the file to find relevant regions before editing." not in code_section
    assert "Button 79" not in joined
    assert len(joined) < len(html_text) + len(code_text)


def test_file_artifact_render_includes_size_bytes():
    ctx = RuntimeCtx(turn_id="turn_file", started_at="2026-05-08T00:00:00Z")
    tl = Timeline(runtime=ctx)

    tl.blocks.extend([
        tl._block(type="turn.header", author="system", turn_id=ctx.turn_id, ts=ctx.started_at, text=""),
        tl._block(
            type="react.tool.call",
            author="agent",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            mime="application/json",
            path="conv:tc:turn_file.tc_exec.call",
            text=json.dumps({
                "tool_id": "exec_tools.execute_code_python",
                "tool_call_id": "tc_exec",
                "params": {"contract": [{"filename": "files/report.md"}]},
            }),
        ),
        tl._block(
            type="react.tool.result",
            author="agent",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            mime="application/json",
            path="conv:tc:turn_file.tc_exec.result",
            text=json.dumps({
                "artifact_path": "conv:fi:turn_file.files/report.md",
                "physical_path": "turn_file/files/report.md",
                "mime": "text/markdown",
                "kind": "file",
                "visibility": "external",
                "tool_call_id": "tc_exec",
                "text_symbols": 12000,
                "size_bytes": 12345,
            }),
        ),
        tl._block(
            type="react.tool.result",
            author="agent",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            mime="text/markdown",
            path="conv:fi:turn_file.files/report.md",
            text="# Report\n\n...[truncated]",
            meta={"tool_call_id": "tc_exec", "text_symbols": 12000, "size_bytes": 12345},
        ),
    ])

    rendered = _run(tl.render(cache_last=True))
    joined = "\n".join(b.get("text", "") for b in rendered if b.get("type") == "text")

    assert "- logical_path: conv:fi:turn_file.files/report.md | physical_path: exists (derive) | kind: file | visibility: external | text_symbols: 12000 | size_bytes: 12345" in joined
    assert "logical_path: conv:fi:turn_file.files/report.md | text_symbols: 12000 | size_bytes: 12345" in joined


def test_web_source_result_render_omits_items_stats_but_keeps_payload():
    ctx = RuntimeCtx(
        turn_id="turn_sources",
        started_at="2026-05-08T00:00:00Z",
        tool_result_preview_max_text_symbols=200,
    )
    tl = Timeline(runtime=ctx)
    payload = [
        {
            "sid": 1,
            "url": "https://example.com/security",
            "title": "Security Article",
            "text": "short preview",
            "content": "full source content " * 80,
        }
    ]

    tl.blocks.extend([
        tl._block(type="turn.header", author="system", turn_id=ctx.turn_id, ts=ctx.started_at, text=""),
        tl._block(
            type="react.tool.call",
            author="agent",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            mime="application/json",
            path="conv:tc:turn_sources.tc_search.call",
            text=json.dumps({
                "tool_id": "web_tools.web_search",
                "tool_call_id": "tc_search",
                "params": {"queries": ["security"]},
            }),
        ),
        tl._block(
            type="react.tool.result",
            author="agent",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            mime="application/json",
            path="conv:so:sources_pool[1]",
            text=json.dumps(payload, ensure_ascii=False),
            meta={
                "tool_call_id": "tc_search",
                "items_stats": {
                    "kind": "sources_pool",
                    "items_count": 1,
                    "content_rows": 1,
                    "total_content_symbols": len(payload[0]["content"]),
                },
            },
        ),
    ])

    rendered = _run(tl.render(cache_last=True))
    joined = "\n".join(b.get("text", "") for b in rendered if b.get("type") == "text")

    assert "items_stats:" not in joined
    assert '"items_count": 1' not in joined
    assert '"content_rows": 1' not in joined
    assert "[TOOL RESULT PREVIEW TRUNCATED]" not in joined
    assert "full source content full source content" in joined


def test_non_web_list_result_render_includes_items_stats():
    ctx = RuntimeCtx(
        turn_id="turn_items",
        started_at="2026-05-08T00:00:00Z",
        tool_result_preview_max_text_symbols=200,
    )
    tl = Timeline(runtime=ctx)
    payload = [{"name": "alpha", "score": 1}, {"name": "beta", "score": 2}]

    tl.blocks.extend([
        tl._block(type="turn.header", author="system", turn_id=ctx.turn_id, ts=ctx.started_at, text=""),
        tl._block(
            type="react.tool.call",
            author="agent",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            mime="application/json",
            path="conv:tc:turn_items.tc_items.call",
            text=json.dumps({
                "tool_id": "custom_tools.list_items",
                "tool_call_id": "tc_items",
                "params": {},
            }),
        ),
        tl._block(
            type="react.tool.result",
            author="agent",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            mime="application/json",
            path="conv:tc:turn_items.tc_items.result",
            text=json.dumps(payload, ensure_ascii=False),
            meta={
                "tool_call_id": "tc_items",
                "items_stats": {
                    "kind": "items",
                    "items_count": 2,
                    "item_keys": ["name", "score"],
                },
            },
        ),
    ])

    rendered = _run(tl.render(cache_last=True))
    joined = "\n".join(b.get("text", "") for b in rendered if b.get("type") == "text")

    assert "items_stats:" in joined
    assert '"items_count": 2' in joined
    assert '"item_keys": [' in joined
    assert "payload:" in joined


def test_react_read_output_is_not_capped_again_by_tool_result_preview():
    ctx = RuntimeCtx(
        turn_id="turn_read",
        started_at="2026-05-08T00:00:00Z",
        tool_result_preview_max_text_symbols=120,
    )
    tl = Timeline(runtime=ctx)
    read_preview = "\n".join([
        "A" * 300,
        "",
        "[READ PREVIEW TRUNCATED]",
        "path: conv:tc:turn_src.tc_big.result",
        "visible_text_symbols: 300",
    ])

    tl.blocks.extend([
        tl._block(type="turn.header", author="system", turn_id=ctx.turn_id, ts=ctx.started_at, text=""),
        tl._block(
            type="react.tool.call",
            author="agent",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            mime="application/json",
            path="conv:tc:turn_read.r_big.call",
            text=json.dumps({
                "tool_id": "react.read",
                "tool_call_id": "r_big",
                "params": {"paths": ["conv:tc:turn_src.tc_big.result"]},
            }),
        ),
        tl._block(
            type="react.tool.result",
            author="agent",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            mime="text/plain",
            path="conv:tc:turn_src.tc_big.result",
            text=read_preview,
            meta={"tool_call_id": "r_big", "tool_id": "react.read", "read_preview_truncated": True},
        ),
    ])

    rendered = _run(tl.render(cache_last=True))
    joined = "\n".join(b.get("text", "") for b in rendered if b.get("type") == "text")

    assert "[READ PREVIEW TRUNCATED]" in joined
    assert "[TOOL RESULT PREVIEW TRUNCATED]" not in joined
    assert "A" * 200 in joined


def test_timeline_does_not_emit_non_pdf_binary_attachment_as_model_document():
    ctx = RuntimeCtx(turn_id="turn_123", started_at="2026-02-09T00:00:00Z")
    tl = Timeline(runtime=ctx)

    tl.blocks.extend([
        tl._block(type="turn.header", author="system", turn_id=ctx.turn_id, ts=ctx.started_at, text="[TURN turn_123]"),
        tl._block(
            type="user.attachment.meta",
            author="user",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            path="conv:fi:turn_123.user.attachments/template.xlsx",
            text="[USER ATTACHMENT] template.xlsx | application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            meta={
                "filename": "template.xlsx",
                "mime": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                "physical_path": "turn_123/attachments/template.xlsx",
            },
        ),
        tl._block(
            type="user.attachment",
            author="user",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            path="conv:fi:turn_123.user.attachments/template.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            base64="WFNTREFUQQ==",
        ),
    ])

    rendered = _run(tl.render(cache_last=True))
    assert not any(
        b.get("type") == "document"
        and b.get("media_type") != "application/pdf"
        for b in rendered
    )
    text = "\n".join(b.get("text", "") for b in rendered if b.get("type") == "text")
    assert "template.xlsx" in text
    assert "BINARY FILE NOT ATTACHED DIRECTLY TO MODEL" in text


def test_timeline_renders_plan_calls_but_hides_internal_plan_snapshots():
    ctx = RuntimeCtx(turn_id="turn_plan", started_at="2026-02-09T00:00:00Z")
    tl = Timeline(runtime=ctx)

    plan = create_plan_snapshot(
        plan={"steps": ["collect metrics", "compare trends"]},
        turn_id="turn_plan",
        created_ts=ctx.started_at,
    )
    tl.blocks.extend([
        tl._block(type="turn.header", author="system", turn_id=ctx.turn_id, ts=ctx.started_at, text="[TURN turn_plan]"),
        tl._block(
            type="react.notes",
            author="react",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            path="conv:ar:turn_plan.react.notes.tc_plan",
            text="Create the investigation plan.",
        ),
        tl._block(
            type="react.tool.call",
            author="react",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            mime="application/json",
            path="conv:tc:turn_plan.tc_plan.call",
            text=json.dumps(
                {
                    "tool_id": "react.plan",
                    "tool_call_id": "tc_plan",
                    "params": {"mode": "new", "steps": ["collect metrics", "compare trends"]},
                    "new_plan_id": plan.plan_id,
                    "new_snapshot_ref": f"conv:ar:plan.latest:{plan.plan_id}",
                },
                ensure_ascii=False,
            ),
        ),
        tl._block(
            type="react.tool.result",
            author="react",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            mime="text/markdown",
            path="conv:tc:turn_plan.tc_plan.result",
            text="\n".join([
                "mode: new",
                f"plan_id: {plan.plan_id}",
                f"latest_snapshot_ref: conv:ar:plan.latest:{plan.plan_id}",
            ]),
            meta={"tool_call_id": "tc_plan", "render_role": "summary"},
        ),
        build_plan_block(snap=plan, turn_id="turn_plan", ts=ctx.started_at),
        build_plan_ack_block(
            ack_items=[{"step": 1, "status": "done", "text": "collect metrics"}],
            turn_id="turn_plan",
            ts=ctx.started_at,
            iteration=1,
        ),
    ])

    rendered = _run(tl.render(cache_last=True))
    text_dump = "\n".join(b.get("text", "") for b in rendered if b.get("type") == "text")

    assert "[TOOL CALL tc_plan].call react.plan" in text_dump
    assert '"mode": "new"' in text_dump
    assert '"steps": [' in text_dump
    assert "[TOOL RESULT tc_plan].summary react.plan" in text_dump
    assert f"plan_id: {plan.plan_id}" in text_dump
    assert f"latest_snapshot_ref: conv:ar:plan.latest:{plan.plan_id}" in text_dump
    assert "[AI Agent say]: Create the investigation plan." in text_dump
    assert '"origin_turn_id": "turn_plan"' not in text_dump
    assert "conv:ar:turn_plan.react.plan.ack.1" not in text_dump


def test_timeline_renders_interrupted_raw_generation_even_when_raw_hidden():
    ctx = RuntimeCtx(turn_id="turn_raw", started_at="2026-04-12T00:00:00Z")
    tl = Timeline(runtime=ctx)

    tl.blocks.append(
        tl._block(
            type="react.decision.raw",
            author="react",
            turn_id=ctx.turn_id,
            ts=ctx.started_at,
            path="conv:ar:turn_raw.react.decision.raw.interrupted.1",
            text="<channel:thinking>draft</channel:thinking><channel:code>print(1)</channel:code>",
            meta={
                "interrupted": True,
                "reason": "steer.interrupted",
                "checkpoint": "decision.after",
                "cancelled_phase": "decision",
            },
        )
    )

    rendered = _run(tl.render(cache_last=True))
    text_dump = "\n".join(b.get("text", "") for b in rendered if b.get("type") == "text")

    assert "[REACT DECISION RAW INTERRUPTED]" in text_dump
    assert "checkpoint: decision.after" in text_dump
    assert "cancelled_phase: decision" in text_dump
    assert "<channel:thinking>draft</channel:thinking>" in text_dump


def test_iteration_round_groups_multi_action_tool_calls_and_followup():
    ctx = RuntimeCtx(turn_id="turn_multi_round", started_at="2026-05-13T21:03:29Z")
    tl = Timeline(runtime=ctx)
    tl.blocks.extend([
        tl._block(type="turn.header", author="system", turn_id=ctx.turn_id, ts=ctx.started_at, text="[TURN turn_multi_round]"),
        {
            **tl._block(
                type="react.round.start",
                author="react",
                turn_id=ctx.turn_id,
                ts="2026-05-13T21:03:33Z",
                path="conv:ar:turn_multi_round.react.round.start.tc_pending_0",
                text="thinking",
                meta={"tool_call_id": "tc_pending_0", "iteration": 0},
            ),
            "call_id": "tc_pending_0",
        },
        tl._block(
            type="user.followup",
            author="user",
            turn_id=ctx.turn_id,
            ts="2026-05-13T21:03:42Z",
            path="conv:ar:turn_multi_round.external.followup.evt_1",
            text="and also in presentation and docx please",
            meta={"target_turn_id": ctx.turn_id, "event_kind": "followup"},
        ),
        tl._block(
            type="react.notes",
            author="react",
            turn_id=ctx.turn_id,
            ts="2026-05-13T21:03:43Z",
            path="conv:ar:turn_multi_round.react.notes.tc_pending_0",
            text="Loading skill and searching in the same decision.",
            meta={"tool_call_id": "tc_pending_0", "iteration": 0, "action": "call_tool"},
        ),
        {
            **tl._block(
                type="react.tool.call",
                author="agent",
                turn_id=ctx.turn_id,
                ts="2026-05-13T21:03:43Z",
                mime="application/json",
                path="conv:tc:turn_multi_round.tc_read.call",
                text=json.dumps({"tool_id": "react.read", "tool_call_id": "tc_read", "params": {"paths": ["sk:product"]}}),
                meta={"tool_call_id": "tc_read", "iteration": 0},
            ),
            "call_id": "tc_read",
        },
        {
            **tl._block(
                type="react.tool.result",
                author="agent",
                turn_id=ctx.turn_id,
                ts="2026-05-13T21:03:43Z",
                mime="application/json",
                path="conv:tc:turn_multi_round.tc_read.result",
                text=json.dumps({"paths": [{"path": "sk:product", "status": "ok"}], "total_tokens": 10}),
                meta={"tool_call_id": "tc_read", "iteration": 0},
            ),
            "call_id": "tc_read",
        },
        {
            **tl._block(
                type="react.tool.call",
                author="agent",
                turn_id=ctx.turn_id,
                ts="2026-05-13T21:03:43Z",
                mime="application/json",
                path="conv:tc:turn_multi_round.tc_search.call",
                text=json.dumps({"tool_id": "web_tools.web_search", "tool_call_id": "tc_search", "params": {"queries": ["ai security"]}}),
                meta={"tool_call_id": "tc_search", "iteration": 0},
            ),
            "call_id": "tc_search",
        },
        {
            **tl._block(
                type="react.tool.result",
                author="agent",
                turn_id=ctx.turn_id,
                ts="2026-05-13T21:03:52Z",
                mime="application/json",
                path="conv:tc:turn_multi_round.tc_search.result",
                text=json.dumps([{"sid": 10, "title": "AI security news"}]),
                meta={"tool_call_id": "tc_search", "iteration": 0},
            ),
            "call_id": "tc_search",
        },
        {
            **tl._block(
                type="react.round.start",
                author="react",
                turn_id=ctx.turn_id,
                ts="2026-05-13T21:03:52Z",
                path="conv:ar:turn_multi_round.react.round.start.tc_pending_1",
                text="thinking",
                meta={"tool_call_id": "tc_pending_1", "iteration": 1},
            ),
            "call_id": "tc_pending_1",
        },
    ])

    rendered = _run(tl.render(cache_last=True))
    text_dump = "\n".join(b.get("text", "") for b in rendered if b.get("type") == "text")

    assert text_dump.count("┌──────── ROUND 1 ────────┐") == 1
    assert text_dump.count("┌──────── ROUND 2 ────────┐") == 1
    assert "┌──────── ROUND 3 ────────┐" not in text_dump
    round_1 = text_dump.split("┌──────── ROUND 1 ────────┐", 1)[1].split("┌──────── ROUND 2 ────────┐", 1)[0]
    assert "[FOLLOWUP DURING TURN]" in round_1
    assert "[TOOL CALL tc_read].call react.read" in round_1
    assert "[TOOL CALL tc_search].call web_tools.web_search" in round_1


def test_hidden_old_blocks_render_as_minimal_retrieval_refs():
    ctx = RuntimeCtx(turn_id="turn_current", started_at="2026-02-09T00:00:00Z")
    tl = Timeline(runtime=ctx)
    tl.blocks.extend([
        tl._block(type="turn.header", author="system", turn_id="turn_old", ts="2026-02-08T00:00:00Z", text="[TURN turn_old]"),
        tl._block(
            type="user.prompt",
            author="user",
            turn_id="turn_old",
            ts="2026-02-08T00:00:01Z",
            path="conv:ar:turn_old.user.prompt",
            text="long old user request",
        ),
        tl._block(
            type="react.tool.call",
            author="agent",
            turn_id="turn_old",
            ts="2026-02-08T00:00:02Z",
            mime="application/json",
            path="conv:tc:turn_old.tc_abc.call",
            text='{"tool_id":"email.process_user_emails","tool_call_id":"tc_abc","params":{"mailbox":"INBOX"}}',
        ),
        tl._block(
            type="react.tool.result",
            author="agent",
            turn_id="turn_old",
            ts="2026-02-08T00:00:03Z",
            mime="application/json",
            path="conv:tc:turn_old.tc_abc.result",
            text='{"tool_id":"email.process_user_emails","tool_call_id":"tc_abc","result":{"messages":[]}}',
        ),
        tl._block(
            type="assistant.completion",
            author="assistant",
            turn_id="turn_old",
            ts="2026-02-08T00:00:04Z",
            path="conv:ar:turn_old.assistant.completion",
            text="old answer",
        ),
        tl._block(
            type="conv.working.summary",
            author="assistant",
            turn_id="turn_old",
            ts="2026-02-08T00:00:04Z",
            path="conv:ws:turn_old.conv.working.summary",
            text=(
                "Goal: Fetch old email.\n"
                "Outcome: Completed from cached data.\n"
                "Key facts:\n"
                "- Gmail scan returned no messages.\n"
                "Refs:\n"
                "- user: conv:ar:turn_old.user.prompt\n"
                "- result: conv:tc:turn_old.tc_abc.result"
            ),
            meta={"kind": "working_summary"},
        ),
        tl._block(
            type="system.message",
            author="system",
            turn_id="turn_old",
            ts="2026-02-08T00:00:05Z",
            path="conv:ar:turn_old.system.message.cache_pruned",
            text="Context was pruned because the session TTL was exceeded.",
            meta={"kind": "cache_ttl_pruned"},
        ),
    ])
    for path in [
        "conv:ar:turn_old.user.prompt",
        "conv:tc:turn_old.tc_abc.call",
        "conv:tc:turn_old.tc_abc.result",
        "conv:ar:turn_old.assistant.completion",
        "conv:ar:turn_old.system.message.cache_pruned",
    ]:
        tl.hide_paths([path], "[TRUNCATED] verbose replacement")

    rendered = _run(tl.render(cache_last=False))
    text = "\n".join(b.get("text", "") for b in rendered if b.get("type") == "text")

    assert "[WORKING SUMMARY]" in text
    assert "[path: conv:ws:turn_old.conv.working.summary]" in text
    assert "Goal: Fetch old email." in text
    assert "Outcome: Completed from cached data." in text
    assert "- result: conv:tc:turn_old.tc_abc.result" in text
    assert "[pruned user message]" not in text
    assert "[pruned tool call]" not in text
    assert "[pruned tool result]" not in text
    assert "[ASSISTANT MESSAGE]" not in text
    assert "read=react.read" not in text
    assert "ROUND 1" not in text
    assert "Params:" not in text
    assert "cache_pruned" not in text


def test_live_thinking_renders_as_thinking_block_and_compacted_thinking_is_suppressed():
    ctx = RuntimeCtx(turn_id="turn_thinking", started_at="2026-05-13T10:00:00Z")
    tl = Timeline(runtime=ctx)
    tl.blocks.extend([
        tl._block(type="turn.header", author="system", turn_id=ctx.turn_id, ts=ctx.started_at, text="[TURN turn_thinking]"),
        {
            **tl._block(
                type="react.round.start",
                author="react",
                turn_id=ctx.turn_id,
                ts="2026-05-13T10:00:01Z",
                path="conv:ar:turn_thinking.react.round.start.tc_live",
                text="thinking",
                meta={"tool_call_id": "tc_live", "iteration": 0},
            ),
            "call_id": "tc_live",
        },
        {
            **tl._block(
                type="react.thinking",
                author="react",
                turn_id=ctx.turn_id,
                ts="2026-05-13T10:00:02Z",
                path="conv:ar:turn_thinking.react.thinking.0",
                text="Checking the requested format before calling the tool.",
                meta={"tool_call_id": "tc_live", "iteration": 0},
            ),
            "call_id": "tc_live",
        },
        tl._block(
            type="react.rounds.compacted",
            author="system",
            turn_id=ctx.turn_id,
            ts="2026-05-13T10:00:03Z",
            mime="application/json",
            path="conv:ar:turn_thinking.react.rounds.compacted",
            text=json.dumps(
                {
                    "turn_id": ctx.turn_id,
                    "events": [
                        {
                            "kind": "thinking",
                            "ts": "2026-05-13T10:00:03Z",
                            "text": "This compacted thinking must not render.",
                        },
                        {
                            "kind": "notes",
                            "ts": "2026-05-13T10:00:04Z",
                            "text": "Compacted note remains visible.",
                        },
                    ],
                },
                ensure_ascii=False,
            ),
        ),
    ])

    rendered = _run(tl.render(cache_last=True))
    text = "\n".join(str(block.get("text") or "") for block in rendered if isinstance(block, dict))

    assert "[thinking]" in text
    assert "Checking the requested format before calling the tool." in text
    assert "This compacted thinking must not render." not in text
    assert "Compacted note remains visible." in text


def test_live_thinking_rendering_can_be_disabled():
    ctx = RuntimeCtx(
        turn_id="turn_thinking_off",
        started_at="2026-05-13T10:00:00Z",
        render_thinking=False,
    )
    tl = Timeline(runtime=ctx)
    tl.blocks.extend([
        tl._block(type="turn.header", author="system", turn_id=ctx.turn_id, ts=ctx.started_at, text="[TURN turn_thinking_off]"),
        {
            **tl._block(
                type="react.thinking",
                author="react",
                turn_id=ctx.turn_id,
                ts="2026-05-13T10:00:02Z",
                path="conv:ar:turn_thinking_off.react.thinking.0",
                text="This thinking should be hidden.",
                meta={"tool_call_id": "tc_live", "iteration": 0},
            ),
            "call_id": "tc_live",
        },
        tl._block(
            type="react.notes",
            author="react",
            turn_id=ctx.turn_id,
            ts="2026-05-13T10:00:03Z",
            text="Visible note.",
            meta={"tool_call_id": "tc_live", "iteration": 0},
        ),
    ])

    rendered = _run(tl.render(cache_last=True))
    text = "\n".join(str(block.get("text") or "") for block in rendered if isinstance(block, dict))

    assert "[thinking]" not in text
    assert "This thinking should be hidden." not in text
    assert "Visible note." in text
    assert tl.build_turn_view().get("thinking") == []


def test_react_round_thinking_is_visible_when_rendering_enabled():
    ctx = RuntimeCtx(
        turn_id="turn_round_thinking",
        started_at="2026-05-13T10:00:00Z",
        render_thinking=True,
    )
    tl = Timeline(runtime=ctx)

    class _Browser:
        runtime_ctx = ctx

        def contribute(self, *, blocks):
            tl.contribute(list(blocks or []))

    tl.blocks.append(tl._block(type="turn.header", author="system", turn_id=ctx.turn_id, ts=ctx.started_at, text="[TURN turn_round_thinking]"))
    ReactRound.thinking(
        ctx_browser=_Browser(),
        text="I need to inspect the artifact before rendering it.",
        title="Decision",
        iteration=0,
        tool_call_id="tc_live",
    )

    rendered = _run(tl.render(cache_last=True))
    text = "\n".join(str(block.get("text") or "") for block in rendered if isinstance(block, dict))

    assert "[thinking]" in text
    assert "I need to inspect the artifact before rendering it." in text
    assert not any((blk.get("meta") or {}).get("hidden") for blk in tl.blocks if blk.get("type") == "react.thinking")


def test_react_round_thinking_persists_each_streamed_channel_instance():
    ctx = RuntimeCtx(
        turn_id="turn_round_thinking_instances",
        started_at="2026-08-18T14:12:08Z",
        render_thinking=True,
    )
    tl = Timeline(runtime=ctx)

    class _Browser:
        runtime_ctx = ctx

        def contribute(self, *, blocks):
            tl.contribute(list(blocks or []))

    ReactRound.thinking(
        ctx_browser=_Browser(),
        decision={
            "channels": {
                "thinking": {
                    "text": "same thoughtsame thought",
                    "instances": ["same thought", "same thought"],
                    "started_at": "2026-08-18T14:12:09Z",
                    "finished_at": "2026-08-18T14:12:10Z",
                },
            },
        },
        title="solver.react.v2.decision (4)",
        iteration=4,
        tool_call_id="tc_instances",
    )

    thinking_blocks = [block for block in tl.blocks if block.get("type") == "react.thinking"]
    assert [block.get("text") for block in thinking_blocks] == ["same thought", "same thought"]
    assert [block.get("path") for block in thinking_blocks] == [
        "conv:ar:turn_round_thinking_instances.react.thinking.4.i0",
        "conv:ar:turn_round_thinking_instances.react.thinking.4.i1",
    ]
    assert [(block.get("meta") or {}).get("title") for block in thinking_blocks] == [
        "solver.react.v2.decision (4).i0",
        "solver.react.v2.decision (4).i1",
    ]
    assert [(block.get("meta") or {}).get("channel_instance") for block in thinking_blocks] == [0, 1]
    assert [(block.get("meta") or {}).get("instance_count") for block in thinking_blocks] == [2, 2]

    thinking_items = tl.build_turn_view().get("thinking") or []
    assert [(item.get("agent"), item.get("text")) for item in thinking_items] == [
        ("solver.react.v2.decision (4).i0", "same thought"),
        ("solver.react.v2.decision (4).i1", "same thought"),
    ]


def test_assistant_completion_attempt_renders_until_committed_completion_exists():
    ctx = RuntimeCtx(
        turn_id="turn_answer_attempt",
        started_at="2026-05-13T10:00:00Z",
    )
    tl = Timeline(runtime=ctx)
    tl.blocks.extend([
        tl._block(type="turn.header", author="system", turn_id=ctx.turn_id, ts=ctx.started_at, text="[TURN turn_answer_attempt]"),
        tl._block(
            type="assistant.completion.attempt",
            author="assistant",
            turn_id=ctx.turn_id,
            ts="2026-05-13T10:00:10Z",
            path="conv:ar:turn_answer_attempt.assistant.completion.attempt.1",
            text="Draft final answer before all artifacts are done.",
            meta={"completion_attempt_index": 1, "iteration": 2, "provisional": True},
        ),
    ])

    rendered = _run(tl.render(cache_last=True))
    text = "\n".join(str(block.get("text") or "") for block in rendered if isinstance(block, dict))

    assert "[ASSISTANT MESSAGE ATTEMPT]" in text
    assert "[attempt: 1]" in text
    assert "Draft final answer before all artifacts are done." in text

    tl.blocks.append(
        tl._block(
            type="assistant.completion",
            author="assistant",
            turn_id=ctx.turn_id,
            ts="2026-05-13T10:00:20Z",
            path="conv:ar:turn_answer_attempt.assistant.completion",
            text="Committed final answer after all artifacts are done.",
        )
    )

    rendered = _run(tl.render(cache_last=True))
    text = "\n".join(str(block.get("text") or "") for block in rendered if isinstance(block, dict))

    assert "[ASSISTANT MESSAGE ATTEMPT]" not in text
    assert "Draft final answer before all artifacts are done." not in text
    assert "[ASSISTANT MESSAGE]" in text
    assert "Committed final answer after all artifacts are done." in text


def test_render_event_cursor_uses_source_block_when_event_block_is_hidden():
    ctx = RuntimeCtx(
        turn_id="turn_event_cursor",
        started_at="2026-05-13T10:00:00Z",
    )
    tl = Timeline(runtime=ctx)
    tl.blocks.extend([
        tl._block(type="turn.header", author="system", turn_id=ctx.turn_id, ts=ctx.started_at, text="[TURN turn_event_cursor]"),
        {
            "type": "user.followup",
            "author": "user",
            "turn_id": ctx.turn_id,
            "ts": "2026-05-13T10:00:05Z",
            "path": "conv:ar:turn_event_cursor.external.followup.evt_1",
            "text": "hidden followup text",
            "hidden": True,
            "replacement_text": "[hidden followup]",
            "meta": {
                "event_id": "evt_1",
                "message_id": "evt_1",
                "event_source_id": "event.user.followup",
                "event_kind": "followup",
                "timestamp": "2026-05-13T10:00:05Z",
                "sequence": 7,
            },
        },
    ])

    _run(tl.render(cache_last=True))

    cursor = tl.last_rendered_event_cursor
    assert cursor.timestamp == "2026-05-13T10:00:05Z"
    assert cursor.event_id == "evt_1"
    assert cursor.block_path == "conv:ar:turn_event_cursor.external.followup.evt_1"
    assert cursor.sequence == 7

    restored = Timeline.from_payload(tl.to_payload(), runtime=ctx)
    assert restored.last_rendered_event_cursor.to_dict() == cursor.to_dict()


@pytest.mark.asyncio
async def test_render_event_cursor_is_captured_before_render_time_sanitization(monkeypatch):
    ctx = RuntimeCtx(
        turn_id="turn_event_cursor_compacted",
        started_at="2026-05-13T10:00:00Z",
        max_tokens=50,
    )
    tl = Timeline(runtime=ctx)
    tl.blocks.extend([
        tl._block(type="turn.header", author="system", turn_id=ctx.turn_id, ts=ctx.started_at, text="[TURN turn_event_cursor_compacted]"),
        {
            "type": "user.followup",
            "author": "user",
            "turn_id": ctx.turn_id,
            "ts": "2026-05-13T10:00:06Z",
            "path": "conv:ar:turn_event_cursor_compacted.external.followup.evt_2",
            "text": "large followup text " * 100,
            "meta": {
                "event_id": "evt_2",
                "message_id": "evt_2",
                "event_source_id": "event.user.followup",
                "event_kind": "followup",
                "timestamp": "2026-05-13T10:00:06Z",
            },
        },
    ])

    async def fake_sanitize_context_blocks(**kwargs):
        blocks = list(kwargs.get("blocks") or [])
        return [
            blocks[0],
            {
                "type": "conv.range.summary",
                "author": "system",
                "turn_id": ctx.turn_id,
                "ts": "2026-05-13T10:00:07Z",
                "path": "conv:su:turn_event_cursor_compacted.conv.range.summary",
                "text": "summary produced from compacted followup",
                "meta": {"covered_turn_ids": [ctx.turn_id]},
            },
        ]

    monkeypatch.setattr(tl, "sanitize_context_blocks", fake_sanitize_context_blocks)

    await tl.render(cache_last=True)

    cursor = tl.last_rendered_event_cursor
    assert cursor.timestamp == "2026-05-13T10:00:06Z"
    assert cursor.event_id == "evt_2"
    assert cursor.block_path == "conv:ar:turn_event_cursor_compacted.external.followup.evt_2"
