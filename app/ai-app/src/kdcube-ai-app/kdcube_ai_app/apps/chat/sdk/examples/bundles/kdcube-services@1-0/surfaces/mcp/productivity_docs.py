# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Google Docs tool declarations for the productivity MCP surface.

Mirrors ``productivity_sheets``: each tool declares the connected-account
claims it needs (``DOCS_PRODUCTIVITY_TOOLS``) and, at execution time, enforces
them via the shared ``enforce_tool`` callback before running the governed
``GoogleDocsService``. The Annotated parameter descriptions teach the natural
chains: search -> get -> edit; list_comments -> reply/resolve.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import PurePath
from typing import Annotated, Any

from pydantic import Field

from connection_hub.mcp_metadata import (
    destructive_annotations,
    read_only_annotations,
    write_annotations,
)
from kdcube_ai_app.apps.chat.sdk.integrations.google.docs_proxy import MAX_IMPORT_BYTES
from kdcube_ai_app.apps.chat.sdk.integrations.inline_files import SMALL_IN_A_CALL

from ...services.productivity.google_docs import (
    DOCS_COMMENT_CLAIM,
    DOCS_DELETE_CLAIM,
    DOCS_READ_CLAIM,
    DOCS_WRITE_CLAIM,
    DRIVE_READ_CLAIM,
    DRIVE_WRITE_CLAIM,
)
from ...services.productivity.mail_files import MailFiles, refused


EnforceTool = Callable[[str, str, str], Awaitable[dict[str, Any] | None]]

# The three claim bundles a Docs tool can require, in the SAME shape
# application tool configs use (ToolClaimPolicy.from_tool_config). ``claims``
# speak the PROVIDER's claim vocabulary - what a connected Google account row
# can hold. Write and comment tools require read as well: an edit that cannot
# first read the document is not a useful grant.
_READ_CLAIMS = [DOCS_READ_CLAIM]
_WRITE_CLAIMS = [DOCS_READ_CLAIM, DOCS_WRITE_CLAIM]
_COMMENT_CLAIMS = [DOCS_READ_CLAIM, DOCS_COMMENT_CLAIM]
# Trashing a document is not editing one: the file's fate is its own claim.
_DELETE_CLAIMS = [DOCS_READ_CLAIM, DOCS_DELETE_CLAIM]
# Drive-as-files claims: raw upload and folder listing live outside the Docs
# scopes because docs:write's drive.file cannot reach pre-existing folders.
_DRIVE_READ_CLAIMS = [DRIVE_READ_CLAIM]
_DRIVE_WRITE_CLAIMS = [DRIVE_WRITE_CLAIM]


def _requirement(claims: list[str]) -> dict[str, Any]:
    return {
        "connections": {
            "delegated_to_kdcube": {
                "connected_accounts": [
                    {"provider_id": "google", "claims": list(claims)},
                ],
            },
        },
    }


#: The kind of the tools that use Drive's files as they are, not as documents.
DRIVE_SERVICE = ("drive", "Drive")
# The project server's ordinary call budget is 25 seconds. Leave time to
# stage the checked bytes and reply with the short link.
_DRIVE_CHECK_SECONDS = 20.0

DOCS_PRODUCTIVITY_TOOLS: dict[str, dict[str, Any]] = {
    # ── flexible / tab-aware (evaluation surface, side by side with the
    #    narrow typed tools; graph-faithful read + bounded native batch edit) ──
    "productivity_docs_get_structure": {
        "label": "Read Google Doc structure",
        "description": "Read the document's structural graph and tabs with element and table-cell indices.",
        **_requirement(_READ_CLAIMS),
    },
    "productivity_docs_list_tabs": {
        "label": "List Google Doc tabs",
        "description": "List a document's tabs without returning body content.",
        **_requirement(_READ_CLAIMS),
    },
    "productivity_docs_batch_edit": {
        "label": "Batch-edit Google Doc",
        "description": "Apply bounded native Docs edits with explicit tab scope.",
        **_requirement(_WRITE_CLAIMS),
    },
    # ── read (docs:read) ──────────────────────────────────────────────────
    "productivity_docs_search": {
        "label": "Find Google Docs",
        "description": (
            "Find native Google Docs and compatible document import sources "
            "visible to the user's connected Google account."
        ),
        **_requirement(_READ_CLAIMS),
    },
    "productivity_docs_get": {
        "label": "Read Google Doc",
        "description": "Read a document's title, text, full tab inventory, and revision.",
        **_requirement(_READ_CLAIMS),
    },
    "productivity_docs_export": {
        "label": "Export Google Doc",
        "description": "Export a document to PDF, DOCX, or another format.",
        **_requirement(_READ_CLAIMS),
    },
    "productivity_docs_read_image": {
        "label": "Read Google Doc image",
        "description": "Read one inline image of a document as bytes.",
        **_requirement(_READ_CLAIMS),
    },
    "productivity_docs_list_comments": {
        "label": "List Google Doc comments",
        "description": "List comments on a document with their replies.",
        **_requirement(_READ_CLAIMS),
    },
    "productivity_docs_get_comment": {
        "label": "Read Google Doc comment",
        "description": "Read one comment thread on a document.",
        **_requirement(_READ_CLAIMS),
    },
    # ── write (docs:write) ────────────────────────────────────────────────
    "productivity_docs_create": {
        "label": "Create Google Doc",
        "description": "Create a document, optionally with initial text.",
        **_requirement(_WRITE_CLAIMS),
    },
    "productivity_docs_copy": {
        "label": "Copy Google Doc",
        "description": (
            "Copy a native document, or convert a DOCX, ODT, or RTF source "
            "into a new native Google Doc."
        ),
        **_requirement(_WRITE_CLAIMS),
    },
    "productivity_docs_insert_text": {
        "label": "Insert Google Doc text",
        "description": "Insert text at an index in a selected document tab.",
        **_requirement(_WRITE_CLAIMS),
    },
    "productivity_docs_append_text": {
        "label": "Append Google Doc text",
        "description": "Append text to the end of a selected document tab.",
        **_requirement(_WRITE_CLAIMS),
    },
    "productivity_docs_replace_text": {
        "label": "Replace Google Doc text",
        "description": "Replace text in selected tabs or explicitly in every tab.",
        **_requirement(_WRITE_CLAIMS),
    },
    "productivity_docs_apply_text_style": {
        "label": "Style Google Doc text",
        "description": "Apply bold, italic, size, or link styling to a text range.",
        **_requirement(_WRITE_CLAIMS),
    },
    "productivity_docs_insert_page_break": {
        "label": "Insert Google Doc page break",
        "description": "Insert a page break at an index in a document.",
        **_requirement(_WRITE_CLAIMS),
    },
    "productivity_docs_set_cells": {
        "label": "Write Google Doc table cells",
        "description": "Write text into cells of one table row, named by column.",
        **_requirement(_WRITE_CLAIMS),
    },
    "productivity_docs_add_row": {
        "label": "Add a Google Doc table row",
        "description": "Add one row to a named table and optionally fill it.",
        **_requirement(_WRITE_CLAIMS),
    },
    "productivity_docs_add_tab": {
        "label": "Add a Google Doc tab",
        "description": "Add a tab to a document.",
        **_requirement(_WRITE_CLAIMS),
    },
    "productivity_docs_update_tab": {
        "label": "Rename or move a Google Doc tab",
        "description": "Rename a tab or change its place in the document.",
        **_requirement(_WRITE_CLAIMS),
    },
    "productivity_docs_delete_tab": {
        "label": "Delete a Google Doc tab",
        "description": "Delete a tab and everything in it.",
        **_requirement(_WRITE_CLAIMS),
    },
    "productivity_docs_trash": {
        "label": "Trash Google Doc",
        "description": "Move a document to the Drive trash, recoverable until Drive empties it.",
        **_requirement(_DELETE_CLAIMS),
    },
    "productivity_docs_restore": {
        "label": "Restore Google Doc",
        "description": "Bring a trashed document back out of the Drive trash.",
        **_requirement(_DELETE_CLAIMS),
    },
    "productivity_docs_embed_image": {
        "label": "Embed Google Doc image",
        "description": (
            "Embed an inline image from a public URL into a document or one of "
            "its table cells."
        ),
        **_requirement(_WRITE_CLAIMS),
    },
    "productivity_docs_request_upload": {
        "label": "Upload a file for Google Docs",
        "description": "Get the address for the source file of a Google Docs import.",
        "says": {"place_for_files": True},
        **_requirement(_WRITE_CLAIMS),
    },
    "productivity_docs_import": {
        "label": "Import Google Doc",
        "says": {"not_given": ["content_base64", "files"], "shown_files": ["files"]},
        "description": "Import Markdown, HTML, or another source into a new document.",
        **_requirement(_WRITE_CLAIMS),
    },
    # ── drive files as themselves (drive:read / drive:write) ─────────────
    "productivity_drive_request_upload": {
        "service": DRIVE_SERVICE,
        "label": "Prepare a file for Drive",
        "description": "Get the address for one file to upload to Google Drive.",
        "says": {"place_for_files": True},
        **_requirement(_DRIVE_WRITE_CLAIMS),
    },
    "productivity_drive_upload_file": {
        "service": DRIVE_SERVICE,
        "label": "Upload file to Drive",
        "says": {"not_given": ["content_base64", "files"], "shown_files": ["files"]},
        "description": (
            "Upload one file to Google Drive without conversion, optionally "
            "into a named folder. Access depends on the destination folder’s sharing settings."
        ),
        **_requirement(_DRIVE_WRITE_CLAIMS),
    },
    "productivity_drive_download_file": {
        "service": DRIVE_SERVICE,
        "label": "Download Drive file",
        "description": "Get a short download link for an original Drive file up to 25 MiB.",
        **_requirement(_DRIVE_READ_CLAIMS),
    },
    "productivity_drive_list_folder": {
        "service": DRIVE_SERVICE,
        "label": "List Drive folder",
        "description": "List one Drive folder's direct children.",
        **_requirement(_DRIVE_READ_CLAIMS),
    },
    # ── comment (docs:comment) ────────────────────────────────────────────
    "productivity_docs_create_comment": {
        "label": "Comment on Google Doc",
        "description": "Comment on a document or on text in it.",
        **_requirement(_COMMENT_CLAIMS),
    },
    "productivity_docs_update_comment": {
        "label": "Edit Google Doc comment",
        "description": "Rewrite a comment or one of its replies.",
        **_requirement(_COMMENT_CLAIMS),
    },
    "productivity_docs_reply_comment": {
        "label": "Reply to Google Doc comment",
        "description": "Reply to an existing comment thread on a document.",
        **_requirement(_COMMENT_CLAIMS),
    },
    "productivity_docs_resolve_comment": {
        "label": "Resolve Google Doc comment",
        "description": "Resolve a comment thread on a document.",
        **_requirement(_COMMENT_CLAIMS),
    },
    "productivity_docs_delete_comment": {
        "label": "Delete Google Doc comment",
        "description": "Delete a comment thread from a document.",
        **_requirement(_COMMENT_CLAIMS),
    },
}


def register_google_docs_tools(
    mcp: Any,
    *,
    service: Any,
    enforce_tool: EnforceTool,
    staged_files: MailFiles | None = None,
) -> None:
    """Register Google Docs read tools, bounded edits, and comment tools.

    ``service`` is a governed ``GoogleDocsService`` (the SAME implementation the
    named-services door uses, so credential resolution and Google execution have
    one code path for both doors). ``enforce_tool(tool_name, operation)`` runs
    ``_prepare`` + ``enforce_tool_requirements`` and returns a consent-denial
    envelope, or ``None`` when the call may proceed.
    """
    from mcp.types import ToolAnnotations

    docs = service
    _enforce = enforce_tool

    # ── read (docs:read) ──────────────────────────────────────────────────

    @mcp.tool(
        name="productivity_docs_search",
        title="Find Google Docs",
        description=(
            "Find documents visible to the approving user's connected Google "
            "account. Results include native Google Docs and compatible DOCX, ODT, "
            "or RTF import sources. A non-blank query checks the requested title and "
            "logical filename first, so '26_006' can exactly match '26_006.docx', "
            "then returns title-prefix matches. Check exact_title_match, "
            "native_document, and conversion_required before acting. Read native "
            "documents with productivity_docs_get; copy an import source to create "
            "an editable native document. Search uses Drive metadata and does not "
            "inspect tabs; get the chosen document before editing it. A blank query "
            "lists recent results."
        ),
        annotations=read_only_annotations(ToolAnnotations, title="Find Google Docs"),
        structured_output=False,
    )
    async def _productivity_docs_search(
        query: Annotated[
            str,
            Field(description="Optional document title or title prefix."),
        ] = "",
        limit: Annotated[
            int,
            Field(ge=1, le=50, description="Maximum document results, 1-50."),
        ] = 20,
        cursor: Annotated[
            str,
            Field(description="Optional next_cursor returned by an earlier search."),
        ] = "",
        account_id: Annotated[
            str,
            Field(
                description="Optional connected Google account id when several are available."
            ),
        ] = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_docs_search", "search", account_id)
        if denial is not None:
            return denial
        return await docs.execute(
            operation="search",
            claim=_READ_CLAIMS,
            tool_name="productivity_docs_search",
            payload={"query": query, "limit": limit, "cursor": cursor},
            account_id=account_id,
        )

    @mcp.tool(
        name="productivity_docs_get",
        title="Read Google Doc",
        description=(
            "Read a document by id or full Google Docs URL. Use search first when "
            "the id is unknown. Returns extracted text with tab markers, tab_count, "
            "and each tab's tab_id, title, hierarchy, and end_index. Read all tabs "
            "when useful. Before editing a multi-tab document, choose the intended "
            "tab; ambiguous writes are rejected with the available tabs. tables "
            "lists every table with its tab, position, nearest heading, size, "
            "header or first row, and a ready selector; pass all_tables or "
            "table_reads to read cell text, then write cells with "
            "productivity_docs_set_cells."
        ),
        annotations=read_only_annotations(ToolAnnotations, title="Read Google Doc"),
        structured_output=False,
    )
    async def _productivity_docs_get(
        document_ref: Annotated[
            str,
            Field(description="Document id or full Google Docs URL."),
        ],
        include_text: Annotated[
            bool,
            Field(description="Include the extracted plain-text body in the result."),
        ] = True,
        table_reads: Annotated[
            list[dict[str, Any]] | None,
            Field(
                description=(
                    "Optional tables to read cell text from, 1-5 selectors as "
                    "returned in tables[].selector, each optionally with rows "
                    "(\"1-50\") and header (header row count). Each table "
                    "returns up to 50 rows by default and next_rows when more "
                    "remain, within 2,000 cells per call."
                )
            ),
        ] = None,
        all_tables: Annotated[
            bool,
            Field(
                description=(
                    "Read cell text of every table, up to 5 tables and 2,000 "
                    "cells; tables_truncated says the document holds more."
                )
            ),
        ] = False,
        account_id: Annotated[
            str,
            Field(
                description="Optional connected Google account id when several are available."
            ),
        ] = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_docs_get", "get", account_id)
        if denial is not None:
            return denial
        payload: dict[str, Any] = {
            "document_ref": document_ref,
            "include_text": include_text,
        }
        if table_reads:
            payload["tables"] = table_reads
        elif all_tables:
            payload["tables"] = "all"
        return await docs.execute(
            operation="get",
            claim=_READ_CLAIMS,
            tool_name="productivity_docs_get",
            payload=payload,
            account_id=account_id,
        )

    @mcp.tool(
        name="productivity_docs_export",
        title="Export Google Doc",
        description=(
            "Export a document to a portable format. Returns base64-encoded bytes "
            "with the resolved mime type and extension. Use productivity_docs_get "
            "first when you only need the text; export is for producing a file."
        ),
        annotations=read_only_annotations(ToolAnnotations, title="Export Google Doc"),
        structured_output=False,
    )
    async def _productivity_docs_export(
        document_ref: Annotated[
            str,
            Field(description="Document id or full Google Docs URL."),
        ],
        format: Annotated[
            str,
            Field(
                description=(
                    "Export format: pdf, docx, odt, rtf, txt, html, epub, or "
                    "markdown."
                )
            ),
        ] = "pdf",
        account_id: Annotated[
            str,
            Field(
                description="Optional connected Google account id when several are available."
            ),
        ] = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_docs_export", "export", account_id)
        if denial is not None:
            return denial
        return await docs.execute(
            operation="export",
            claim=_READ_CLAIMS,
            tool_name="productivity_docs_export",
            payload={"document_ref": document_ref, "format": format},
            account_id=account_id,
        )

    @mcp.tool(
        name="productivity_docs_read_image",
        title="Read Google Doc image",
        description=(
            "Read one inline image of a document as bytes, for a caller that "
            "will look at it. Name the object_id productivity_docs_get reports "
            "on the cell that holds the image; omit it only when the document "
            "holds exactly one image, otherwise the refusal lists the images to "
            "choose from. Returns base64-encoded bytes with the mime type, plus "
            "the image's alt text, size in points and the cell it sits in. The "
            "document's own image URLs are short-lived and readable by anyone "
            "who holds them, so they are never returned."
        ),
        annotations=read_only_annotations(
            ToolAnnotations, title="Read Google Doc image"
        ),
        structured_output=False,
    )
    async def _productivity_docs_read_image(
        document_ref: Annotated[
            str,
            Field(description="Document id or full Google Docs URL."),
        ],
        object_id: Annotated[
            str,
            Field(
                description=(
                    "The image's object_id, as a table read reports it. Omit "
                    "when the document holds exactly one image."
                )
            ),
        ] = "",
        account_id: Annotated[
            str,
            Field(
                description="Optional connected Google account id when several are available."
            ),
        ] = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_docs_read_image", "read", account_id)
        if denial is not None:
            return denial
        return await docs.execute(
            operation="read_image",
            claim=_READ_CLAIMS,
            tool_name="productivity_docs_read_image",
            payload={"document_ref": document_ref, "object_id": object_id},
            account_id=account_id,
        )

    @mcp.tool(
        name="productivity_docs_list_comments",
        title="List Google Doc comments",
        description=(
            "List comments on a document, newest first, each with its replies "
            "and what it is attached to: scope (text, cell or document), the "
            "tab, where (paragraph, heading or table/row/column) and "
            "current_text, the text under it now. With tab_id, only comments "
            "attached in that tab. Resolved threads are hidden unless "
            "include_resolved is set. Pass a returned comment_id to "
            "productivity_docs_reply_comment or productivity_docs_resolve_comment."
        ),
        annotations=read_only_annotations(
            ToolAnnotations, title="List Google Doc comments"
        ),
        structured_output=False,
    )
    async def _productivity_docs_list_comments(
        document_ref: Annotated[
            str,
            Field(description="Document id or full Google Docs URL."),
        ],
        limit: Annotated[
            int,
            Field(ge=1, le=100, description="Maximum comments to return, 1-100."),
        ] = 50,
        include_resolved: Annotated[
            bool,
            Field(description="Include resolved comment threads."),
        ] = False,
        cursor: Annotated[
            str,
            Field(description="Optional next_cursor returned by an earlier call."),
        ] = "",
        tab_id: Annotated[
            str,
            Field(description="Only comments attached in this tab, from productivity_docs_get."),
        ] = "",
        account_id: Annotated[
            str,
            Field(
                description="Optional connected Google account id when several are available."
            ),
        ] = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_docs_list_comments", "list_comments", account_id)
        if denial is not None:
            return denial
        return await docs.execute(
            operation="list_comments",
            claim=_READ_CLAIMS,
            tool_name="productivity_docs_list_comments",
            payload={
                "document_ref": document_ref,
                "limit": limit,
                "include_resolved": include_resolved,
                "cursor": cursor,
                "tab_id": tab_id,
            },
            account_id=account_id,
        )

    @mcp.tool(
        name="productivity_docs_get_comment",
        title="Read Google Doc comment",
        description=(
            "Read one comment thread by id, including its quoted text and replies. "
            "Use productivity_docs_list_comments first to discover comment ids."
        ),
        annotations=read_only_annotations(
            ToolAnnotations, title="Read Google Doc comment"
        ),
        structured_output=False,
    )
    async def _productivity_docs_get_comment(
        document_ref: Annotated[
            str,
            Field(description="Document id or full Google Docs URL."),
        ],
        comment_id: Annotated[
            str,
            Field(
                description="Comment id returned by productivity_docs_list_comments."
            ),
        ],
        account_id: Annotated[
            str,
            Field(
                description="Optional connected Google account id when several are available."
            ),
        ] = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_docs_get_comment", "get_comment", account_id)
        if denial is not None:
            return denial
        return await docs.execute(
            operation="get_comment",
            claim=_READ_CLAIMS,
            tool_name="productivity_docs_get_comment",
            payload={"document_ref": document_ref, "comment_id": comment_id},
            account_id=account_id,
        )

    # ── write (docs:write) ────────────────────────────────────────────────

    @mcp.tool(
        name="productivity_docs_create",
        title="Create Google Doc",
        description=(
            "Create a document in the connected Google account, optionally seeding "
            "it with initial text. Returns the stable document_id and web_url; pass "
            "the id to the edit tools to keep building the document."
        ),
        annotations=write_annotations(ToolAnnotations, title="Create Google Doc"),
        structured_output=False,
    )
    async def _productivity_docs_create(
        title: Annotated[
            str,
            Field(min_length=1, max_length=300, description="New document title."),
        ],
        initial_text: Annotated[
            str,
            Field(description="Optional initial body text inserted at the top."),
        ] = "",
        idempotency_key: Annotated[
            str,
            Field(
                description=(
                    "Optional caller correlation key returned with the result. It "
                    "does not make Google's create operation exactly-once."
                )
            ),
        ] = "",
        account_id: Annotated[
            str,
            Field(
                description="Optional connected Google account id when several are available."
            ),
        ] = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_docs_create", "create", account_id)
        if denial is not None:
            return denial
        return await docs.execute(
            operation="create",
            claim=_WRITE_CLAIMS,
            tool_name="productivity_docs_create",
            payload={
                "title": title,
                "initial_text": initial_text,
                "idempotency_key": idempotency_key,
            },
            account_id=account_id,
        )

    @mcp.tool(
        name="productivity_docs_copy",
        title="Copy Google Doc",
        description=(
            "Copy a native Google Doc under a new title, or convert a compatible "
            "DOCX, ODT, or RTF search result into a new native Google Doc. The "
            "source stays unchanged. Search for both the source and intended target "
            "title first. A provider timeout may leave the outcome unknown, so "
            "search for the target before retrying. Returns the new native "
            "document_id and web_url."
        ),
        annotations=write_annotations(ToolAnnotations, title="Copy Google Doc"),
        structured_output=False,
    )
    async def _productivity_docs_copy(
        document_ref: Annotated[
            str,
            Field(
                description=(
                    "Source id or URL returned by document search. It may identify "
                    "a native Google Doc or a compatible import source."
                )
            ),
        ],
        title: Annotated[
            str,
            Field(min_length=1, max_length=300, description="New document title."),
        ],
        parent_id: Annotated[
            str,
            Field(
                description=(
                    "Optional Drive folder id for the copy. Omit it to let Google "
                    "use the source/default placement."
                )
            ),
        ] = "",
        idempotency_key: Annotated[
            str,
            Field(
                description=(
                    "Optional caller correlation key returned with the result. It "
                    "does not make Google's copy operation exactly-once."
                )
            ),
        ] = "",
        account_id: Annotated[
            str,
            Field(
                description="Optional connected Google account id when several are available."
            ),
        ] = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_docs_copy", "copy", account_id)
        if denial is not None:
            return denial
        return await docs.execute(
            operation="copy",
            claim=_WRITE_CLAIMS,
            tool_name="productivity_docs_copy",
            payload={
                "document_ref": document_ref,
                "title": title,
                "parent_id": parent_id,
                "idempotency_key": idempotency_key,
            },
            account_id=account_id,
        )

    @mcp.tool(
        name="productivity_docs_insert_text",
        title="Insert Google Doc text",
        description=(
            "Insert text at a body index. Omit index to insert at the end of the "
            "selected tab. Use productivity_docs_get first for tab_id, end_index, or the "
            "coordinates around the text you want to edit. To write a sentence "
            "that holds smart chips, pass pieces instead of text: a list like "
            '[{"text": "Owner "}, {"person": "a@b.com"}, {"text": " by "}, '
            '{"date": "2026-10-02"}, {"link": "https://example.com/plan"}], '
            "named in order and written at one index. Pass text or pieces, "
            "never both. To write a heading or a list as a unit rather than as "
            "raw text, pass style (title, subtitle, normal, heading_1 through "
            "heading_6) and/or list (bullet, number); items writes one "
            "paragraph per entry, each entry a string or a pieces list. A "
            "styled paragraph must start its own paragraph, so an index inside "
            "a sentence is refused. This changes the "
            "document each time it succeeds. tab_id is required for a multi-tab "
            "document."
        ),
        annotations=write_annotations(
            ToolAnnotations, title="Insert Google Doc text"
        ),
        structured_output=False,
    )
    async def _productivity_docs_insert_text(
        document_ref: Annotated[
            str,
            Field(description="Document id or full Google Docs URL."),
        ],
        text: Annotated[
            str,
            Field(description="Text to insert. Omit it when passing pieces."),
        ] = "",
        pieces: Annotated[
            list[dict[str, Any]] | None,
            Field(
                description=(
                    "Ordered pieces for a sentence that holds smart chips: "
                    '{"text": "..."}, {"person": "someone@example.com"}, '
                    '{"date": "2026-10-02"} or {"link": "https://..."}. '
                    "Google fills a person's name, a link's title and a date's "
                    "display text itself."
                )
            ),
        ] = None,
        items: Annotated[
            list[Any] | None,
            Field(
                description=(
                    "One paragraph per entry, each a string or a list of "
                    "pieces. Use it with style or list to write a heading or a "
                    "list as a unit."
                )
            ),
        ] = None,
        style: Annotated[
            str,
            Field(
                description=(
                    "Paragraph style for what this call writes: title, "
                    "subtitle, normal, or heading_1 through heading_6."
                )
            ),
        ] = "",
        list: Annotated[
            str,
            Field(description="Make the written paragraphs a list: bullet or number."),
        ] = "",
        index: Annotated[
            int | None,
            Field(ge=1, description="Optional 1-based body index; omit to append."),
        ] = None,
        tab_id: Annotated[
            str,
            Field(
                description=(
                    "Target tab_id returned by productivity_docs_get. Required "
                    "when the document has multiple tabs."
                )
            ),
        ] = "",
        preview: Annotated[
            bool,
            Field(
                description=(
                    "Write nothing and answer with what already sits at the "
                    "target, so a mis-aimed write is caught before it lands."
                )
            ),
        ] = False,
        account_id: Annotated[
            str,
            Field(
                description="Optional connected Google account id when several are available."
            ),
        ] = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_docs_insert_text", "insert", account_id)
        if denial is not None:
            return denial
        return await docs.execute(
            operation="insert_text",
            claim=_WRITE_CLAIMS,
            tool_name="productivity_docs_insert_text",
            payload={
                "preview": preview,
                "pieces": pieces,
                "items": items,
                "style": style,
                "list": list,
                "document_ref": document_ref,
                "text": text,
                "index": index,
                "tab_id": tab_id,
            },
            account_id=account_id,
        )

    @mcp.tool(
        name="productivity_docs_append_text",
        title="Append Google Doc text",
        description=(
            "Append text to the end of the selected tab. This changes the "
            "document each time it succeeds; repeating the call appends again "
            "rather than replacing. tab_id is required for a multi-tab document."
        ),
        annotations=write_annotations(
            ToolAnnotations, title="Append Google Doc text"
        ),
        structured_output=False,
    )
    async def _productivity_docs_append_text(
        document_ref: Annotated[
            str,
            Field(description="Document id or full Google Docs URL."),
        ],
        text: Annotated[
            str,
            Field(min_length=1, description="Text to append at the end of the body."),
        ],
        tab_id: Annotated[
            str,
            Field(
                description=(
                    "Target tab_id returned by productivity_docs_get. Required "
                    "when the document has multiple tabs."
                )
            ),
        ] = "",
        account_id: Annotated[
            str,
            Field(
                description="Optional connected Google account id when several are available."
            ),
        ] = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_docs_append_text", "append", account_id)
        if denial is not None:
            return denial
        return await docs.execute(
            operation="append_text",
            claim=_WRITE_CLAIMS,
            tool_name="productivity_docs_append_text",
            payload={
                "document_ref": document_ref,
                "text": text,
                "tab_id": tab_id,
            },
            account_id=account_id,
        )

    @mcp.tool(
        name="productivity_docs_replace_text",
        title="Replace Google Doc text",
        description=(
            "Replace every occurrence of each find string in selected tabs. "
            "Each replacement is {find, replace, match_case?}. Use "
            "productivity_docs_get first to confirm the text and tab ids. For a "
            "multi-tab document, pass tab_ids or explicitly set all_tabs=true. "
            "Returns occurrences_changed so you can verify what was matched."
        ),
        annotations=write_annotations(
            ToolAnnotations, title="Replace Google Doc text"
        ),
        structured_output=False,
    )
    async def _productivity_docs_replace_text(
        document_ref: Annotated[
            str,
            Field(description="Document id or full Google Docs URL."),
        ],
        replacements: Annotated[
            list[dict[str, Any]],
            Field(
                min_length=1,
                max_length=50,
                description=(
                    'One to fifty objects shaped {find: "old", replace: "new", '
                    "match_case?: bool}."
                ),
            ),
        ],
        tab_ids: Annotated[
            list[str] | None,
            Field(
                description=(
                    "Tabs in which to replace text. Use ids returned by "
                    "productivity_docs_get."
                )
            ),
        ] = None,
        all_tabs: Annotated[
            bool,
            Field(
                description=(
                    "Explicitly replace across every tab. Do not combine with tab_ids."
                )
            ),
        ] = False,
        preview: Annotated[
            bool,
            Field(
                description=(
                    "Write nothing and answer with what already sits at the "
                    "target, so a mis-aimed write is caught before it lands."
                )
            ),
        ] = False,
        account_id: Annotated[
            str,
            Field(
                description="Optional connected Google account id when several are available."
            ),
        ] = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_docs_replace_text", "replace", account_id)
        if denial is not None:
            return denial
        return await docs.execute(
            operation="replace_text",
            claim=_WRITE_CLAIMS,
            tool_name="productivity_docs_replace_text",
            payload={
                "preview": preview,
                "document_ref": document_ref,
                "replacements": replacements,
                "tab_ids": tab_ids,
                "all_tabs": all_tabs,
            },
            account_id=account_id,
        )

    @mcp.tool(
        name="productivity_docs_apply_text_style",
        title="Style Google Doc text",
        description=(
            "Apply character styling to a text range. Provide start_index and "
            "end_index and tab_id from productivity_docs_get plus at least one of bold, "
            "italic, underline, strikethrough, font_size, or link_url."
        ),
        annotations=write_annotations(
            ToolAnnotations, title="Style Google Doc text"
        ),
        structured_output=False,
    )
    async def _productivity_docs_apply_text_style(
        document_ref: Annotated[
            str,
            Field(description="Document id or full Google Docs URL."),
        ],
        start_index: Annotated[
            int,
            Field(ge=1, description="1-based start of the range to style."),
        ],
        end_index: Annotated[
            int,
            Field(ge=2, description="End of the range, greater than start_index."),
        ],
        bold: Annotated[bool | None, Field(description="Optional bold setting.")] = None,
        italic: Annotated[
            bool | None, Field(description="Optional italic setting.")
        ] = None,
        underline: Annotated[
            bool | None, Field(description="Optional underline setting.")
        ] = None,
        strikethrough: Annotated[
            bool | None, Field(description="Optional strikethrough setting.")
        ] = None,
        font_size: Annotated[
            int | None,
            Field(ge=6, le=96, description="Optional font size in points, 6-96."),
        ] = None,
        link_url: Annotated[
            str,
            Field(description="Optional http(s) URL to link the range to."),
        ] = "",
        tab_id: Annotated[
            str,
            Field(
                description=(
                    "Target tab_id returned by productivity_docs_get. Required "
                    "when the document has multiple tabs."
                )
            ),
        ] = "",
        preview: Annotated[
            bool,
            Field(
                description=(
                    "Write nothing and answer with what already sits at the "
                    "target, so a mis-aimed write is caught before it lands."
                )
            ),
        ] = False,
        account_id: Annotated[
            str,
            Field(
                description="Optional connected Google account id when several are available."
            ),
        ] = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_docs_apply_text_style", "format", account_id)
        if denial is not None:
            return denial
        return await docs.execute(
            operation="apply_text_style",
            claim=_WRITE_CLAIMS,
            tool_name="productivity_docs_apply_text_style",
            payload={
                "preview": preview,
                "document_ref": document_ref,
                "start_index": start_index,
                "end_index": end_index,
                "bold": bold,
                "italic": italic,
                "underline": underline,
                "strikethrough": strikethrough,
                "font_size": font_size,
                "link_url": link_url,
                "tab_id": tab_id,
            },
            account_id=account_id,
        )

    @mcp.tool(
        name="productivity_docs_set_cells",
        title="Write Google Doc table cells",
        description=(
            "Write text into cells of one table row without indices. Read the "
            "document with productivity_docs_get first: its tables list gives "
            "each table's selector and header; pass that selector unchanged. "
            "Name the row by 1-based number (header rows count) or by "
            "{where: {column, equals | contains}}, and cells as {column: text}: "
            "a key naming a header is that column, otherwise a digit key is a "
            "number. mode replace (default) overwrites, append and prepend keep "
            "the existing text. Nothing is written when a selector is ambiguous "
            "or a cell is refused (merged away, nested table, or images/chips "
            "under replace). remove_objects replaces them anyway and the "
            "result lists them as before_objects; an answer that removed "
            "someone's chip or image says so. This tool writes text and person "
            "chips; to put an image in a cell use productivity_docs_embed_image, "
            "which takes the same selector, row and column. This changes the "
            "document each time it succeeds."
        ),
        annotations=write_annotations(
            ToolAnnotations, title="Write Google Doc table cells"
        ),
        structured_output=False,
    )
    async def _productivity_docs_set_cells(
        document_ref: Annotated[
            str,
            Field(description="Document id or full Google Docs URL."),
        ],
        row: Annotated[
            dict[str, Any] | int,
            Field(
                description=(
                    "1-based row number, or {where: {column, equals | contains}} "
                    "matching exactly one data row."
                )
            ),
        ],
        cells: Annotated[
            dict[str, str] | list[dict[str, Any]],
            Field(
                description=(
                    "Column name or number mapped to the text to write, or a "
                    "list of {column, text}. A list entry may carry a smart "
                    "chip instead of text: person, date or link, as "
                    '{column, person: "someone@example.com"}, '
                    '{column, date: "2026-10-02"} or '
                    '{column, link: "https://example.com/plan"}.'
                )
            ),
        ],
        table: Annotated[
            dict[str, Any] | int | None,
            Field(
                description=(
                    "Table selector: {position}, {after_heading}, "
                    "{header_contains}, optionally combined with position; a "
                    "bare number is a position within the tab. Omit when "
                    "selector is given."
                )
            ),
        ] = None,
        selector: Annotated[
            dict[str, Any] | None,
            Field(
                description=(
                    "A tables[].selector from productivity_docs_get, passed "
                    "unchanged; it names the tab and the table."
                )
            ),
        ] = None,
        mode: Annotated[
            str,
            Field(description="replace (default), append, or prepend."),
        ] = "replace",
        header: Annotated[
            int | None,
            Field(
                ge=0,
                description=(
                    "Header row count when the document does not mark the "
                    "header, e.g. 1 to name columns by the first row."
                ),
            ),
        ] = None,
        remove_objects: Annotated[
            bool,
            Field(
                description=(
                    "Let replace remove images or chips a cell holds. The "
                    "result lists what was removed as before_objects."
                )
            ),
        ] = False,
        revision_id: Annotated[
            str,
            Field(
                description=(
                    "Optional revision_id from productivity_docs_get; the write "
                    "is refused if the document changed since."
                )
            ),
        ] = "",
        tab_id: Annotated[
            str,
            Field(
                description=(
                    "Target tab_id returned by productivity_docs_get. Required "
                    "when the document has multiple tabs."
                )
            ),
        ] = "",
        account_id: Annotated[
            str,
            Field(
                description="Optional connected Google account id when several are available."
            ),
        ] = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_docs_set_cells", "set_cells", account_id)
        if denial is not None:
            return denial
        return await docs.execute(
            operation="set_cells",
            claim=_WRITE_CLAIMS,
            tool_name="productivity_docs_set_cells",
            payload={
                "document_ref": document_ref,
                "selector": selector,
                "table": table,
                "row": row,
                "cells": cells,
                "mode": mode,
                "header": header,
                "remove_objects": remove_objects,
                "revision_id": revision_id,
                "tab_id": tab_id,
            },
            account_id=account_id,
        )

    @mcp.tool(
        name="productivity_docs_add_row",
        title="Add a Google Doc table row",
        description=(
            "Add one row to a table and, with cells, fill it in the same call. "
            "Name the table the way productivity_docs_set_cells does. The row "
            "goes to the end unless after_row names the row to put it below, by "
            "1-based number or {where: {column, equals | contains}}. cells takes "
            "the shapes set_cells takes, so appending a dated record is one call "
            "instead of index arithmetic. This changes the document each time it "
            "succeeds."
        ),
        annotations=write_annotations(ToolAnnotations, title="Add Google Doc table row"),
        structured_output=False,
    )
    async def _productivity_docs_add_row(
        document_ref: Annotated[
            str,
            Field(description="Document id or full Google Docs URL."),
        ],
        cells: Annotated[
            dict[str, str] | list[dict[str, Any]] | None,
            Field(
                description=(
                    "Optional cells for the new row, in the shapes "
                    "productivity_docs_set_cells takes."
                )
            ),
        ] = None,
        after_row: Annotated[
            dict[str, Any] | int | None,
            Field(
                description=(
                    "Put the new row below this one: a 1-based number (header "
                    "rows count) or {where: {column, equals | contains}}. Omit "
                    "to add the row at the end."
                )
            ),
        ] = None,
        table: Annotated[
            dict[str, Any] | int | None,
            Field(
                description=(
                    "Table selector: {position}, {after_heading}, "
                    "{header_contains}; a bare number is a position within the "
                    "tab. Omit when selector is given."
                )
            ),
        ] = None,
        selector: Annotated[
            dict[str, Any] | None,
            Field(
                description=(
                    "A tables[].selector from productivity_docs_get, passed "
                    "unchanged; it names the tab and the table."
                )
            ),
        ] = None,
        header: Annotated[
            int | None,
            Field(
                ge=0,
                description=(
                    "Header row count when the document does not mark the "
                    "header, e.g. 1 to name columns by the first row."
                ),
            ),
        ] = None,
        revision_id: Annotated[
            str,
            Field(
                description=(
                    "Optional revision_id from productivity_docs_get; the write "
                    "is refused if the document changed since."
                )
            ),
        ] = "",
        tab_id: Annotated[
            str,
            Field(
                description=(
                    "Target tab_id returned by productivity_docs_get. Required "
                    "when the document has multiple tabs."
                )
            ),
        ] = "",
        account_id: Annotated[
            str,
            Field(
                description="Optional connected Google account id when several are available."
            ),
        ] = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_docs_add_row", "add_row", account_id)
        if denial is not None:
            return denial
        return await docs.execute(
            operation="add_row",
            claim=_WRITE_CLAIMS,
            tool_name="productivity_docs_add_row",
            payload={
                "document_ref": document_ref,
                "selector": selector,
                "table": table,
                "after_row": after_row,
                "cells": cells,
                "header": header,
                "revision_id": revision_id,
                "tab_id": tab_id,
            },
            account_id=account_id,
        )

    @mcp.tool(
        name="productivity_docs_add_tab",
        title="Add a Google Doc tab",
        description=(
            "Add a tab to a document. Without a title Google names it; index "
            "places it among its siblings, zero-based, and parent_tab_id nests "
            "it under an existing tab. The result carries the new tab_id and the "
            "document's tabs. This changes the document each time it succeeds."
        ),
        annotations=write_annotations(ToolAnnotations, title="Add Google Doc tab"),
        structured_output=False,
    )
    async def _productivity_docs_add_tab(
        document_ref: Annotated[
            str,
            Field(description="Document id or full Google Docs URL."),
        ],
        title: Annotated[
            str,
            Field(description="Optional tab name."),
        ] = "",
        index: Annotated[
            int | None,
            Field(ge=0, description="Optional zero-based place among its siblings."),
        ] = None,
        parent_tab_id: Annotated[
            str,
            Field(description="Optional parent tab id; nests the new tab under it."),
        ] = "",
        account_id: Annotated[
            str,
            Field(
                description="Optional connected Google account id when several are available."
            ),
        ] = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_docs_add_tab", "add_tab", account_id)
        if denial is not None:
            return denial
        return await docs.execute(
            operation="add_tab",
            claim=_WRITE_CLAIMS,
            tool_name="productivity_docs_add_tab",
            payload={
                "document_ref": document_ref,
                "title": title,
                "index": index,
                "parent_tab_id": parent_tab_id,
            },
            account_id=account_id,
        )

    @mcp.tool(
        name="productivity_docs_update_tab",
        title="Rename or move a Google Doc tab",
        description=(
            "Rename a tab or move it among its siblings. Name the tab with "
            "tab_id from productivity_docs_list_tabs, and pass title, index, or "
            "both. This changes the document each time it succeeds."
        ),
        annotations=write_annotations(
            ToolAnnotations, title="Rename or move Google Doc tab"
        ),
        structured_output=False,
    )
    async def _productivity_docs_update_tab(
        document_ref: Annotated[
            str,
            Field(description="Document id or full Google Docs URL."),
        ],
        tab_id: Annotated[
            str,
            Field(description="Tab id from productivity_docs_list_tabs."),
        ],
        title: Annotated[
            str,
            Field(description="Optional new tab name."),
        ] = "",
        index: Annotated[
            int | None,
            Field(ge=0, description="Optional new zero-based place among its siblings."),
        ] = None,
        account_id: Annotated[
            str,
            Field(
                description="Optional connected Google account id when several are available."
            ),
        ] = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_docs_update_tab", "update_tab", account_id)
        if denial is not None:
            return denial
        payload: dict[str, Any] = {"document_ref": document_ref, "tab_id": tab_id}
        if title:
            payload["title"] = title
        if index is not None:
            payload["index"] = index
        return await docs.execute(
            operation="update_tab",
            claim=_WRITE_CLAIMS,
            tool_name="productivity_docs_update_tab",
            payload=payload,
            account_id=account_id,
        )

    @mcp.tool(
        name="productivity_docs_delete_tab",
        title="Delete a Google Doc tab",
        description=(
            "Delete one tab and everything in it. Google deletes its child tabs "
            "with it and the result lists them; a document keeps at least one "
            "tab, so deleting the only tab is refused. This changes the document "
            "each time it succeeds."
        ),
        annotations=destructive_annotations(ToolAnnotations, title="Delete Google Doc tab"),
        structured_output=False,
    )
    async def _productivity_docs_delete_tab(
        document_ref: Annotated[
            str,
            Field(description="Document id or full Google Docs URL."),
        ],
        tab_id: Annotated[
            str,
            Field(description="Tab id from productivity_docs_list_tabs."),
        ],
        account_id: Annotated[
            str,
            Field(
                description="Optional connected Google account id when several are available."
            ),
        ] = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_docs_delete_tab", "delete_tab", account_id)
        if denial is not None:
            return denial
        return await docs.execute(
            operation="delete_tab",
            claim=_WRITE_CLAIMS,
            tool_name="productivity_docs_delete_tab",
            payload={"document_ref": document_ref, "tab_id": tab_id},
            account_id=account_id,
        )

    @mcp.tool(
        name="productivity_docs_trash",
        title="Trash Google Doc",
        description=(
            "Move a document to the Drive trash. It keeps its id and stays "
            "recoverable with productivity_docs_restore until Drive empties the "
            "trash. This acts on the document itself, not its contents, and "
            "needs the docs:delete claim. A document this deployment did not "
            "create may be outside the granted Drive scope."
        ),
        annotations=destructive_annotations(ToolAnnotations, title="Trash Google Doc"),
        structured_output=False,
    )
    async def _productivity_docs_trash(
        document_ref: Annotated[
            str,
            Field(description="Document id or full Google Docs URL."),
        ],
        account_id: Annotated[
            str,
            Field(
                description="Optional connected Google account id when several are available."
            ),
        ] = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_docs_trash", "trash", account_id)
        if denial is not None:
            return denial
        return await docs.execute(
            operation="trash",
            claim=_DELETE_CLAIMS,
            tool_name="productivity_docs_trash",
            payload={"document_ref": document_ref},
            account_id=account_id,
        )

    @mcp.tool(
        name="productivity_docs_restore",
        title="Restore Google Doc",
        description=(
            "Bring a trashed document back out of the Drive trash, the "
            "counterpart of productivity_docs_trash under the same claim."
        ),
        annotations=write_annotations(ToolAnnotations, title="Restore Google Doc"),
        structured_output=False,
    )
    async def _productivity_docs_restore(
        document_ref: Annotated[
            str,
            Field(description="Document id or full Google Docs URL."),
        ],
        account_id: Annotated[
            str,
            Field(
                description="Optional connected Google account id when several are available."
            ),
        ] = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_docs_restore", "restore", account_id)
        if denial is not None:
            return denial
        return await docs.execute(
            operation="restore",
            claim=_DELETE_CLAIMS,
            tool_name="productivity_docs_restore",
            payload={"document_ref": document_ref},
            account_id=account_id,
        )

    @mcp.tool(
        name="productivity_docs_insert_page_break",
        title="Insert Google Doc page break",
        description=(
            "Insert a page break at a body index. Omit index to break at the end "
            "of the selected tab. Use productivity_docs_get for tab_id and the "
            "coordinates."
        ),
        annotations=write_annotations(
            ToolAnnotations, title="Insert Google Doc page break"
        ),
        structured_output=False,
    )
    async def _productivity_docs_insert_page_break(
        document_ref: Annotated[
            str,
            Field(description="Document id or full Google Docs URL."),
        ],
        index: Annotated[
            int | None,
            Field(ge=1, description="Optional 1-based body index; omit to append."),
        ] = None,
        tab_id: Annotated[
            str,
            Field(
                description=(
                    "Target tab_id returned by productivity_docs_get. Required "
                    "when the document has multiple tabs."
                )
            ),
        ] = "",
        account_id: Annotated[
            str,
            Field(
                description="Optional connected Google account id when several are available."
            ),
        ] = "",
    ) -> dict[str, Any]:
        denial = await _enforce(
            "productivity_docs_insert_page_break", "insert", account_id
        )
        if denial is not None:
            return denial
        return await docs.execute(
            operation="insert_page_break",
            claim=_WRITE_CLAIMS,
            tool_name="productivity_docs_insert_page_break",
            payload={
                "document_ref": document_ref,
                "index": index,
                "tab_id": tab_id,
            },
            account_id=account_id,
        )

    @mcp.tool(
        name="productivity_docs_embed_image",
        title="Embed Google Doc image",
        description=(
            "Embed an inline image in a document. image_uri must be a public "
            "http(s) URL that Google fetches once at insert time (PNG/JPEG/GIF, "
            "<=25MB, <=2000px per side). To place it in a table cell, pass the "
            "table (or the selector productivity_docs_get returned) with row "
            "and column, the same way productivity_docs_set_cells names a cell: "
            "the image lands after what the cell already holds. Pass index "
            "instead to place it at a body index, or omit both to append at the "
            "selected tab's end. Naming both a cell and an index is refused, as "
            "is a merged-away or nested-table cell."
        ),
        annotations=write_annotations(
            ToolAnnotations, title="Embed Google Doc image"
        ),
        structured_output=False,
    )
    async def _productivity_docs_embed_image(
        document_ref: Annotated[
            str,
            Field(description="Document id or full Google Docs URL."),
        ],
        image_uri: Annotated[
            str,
            Field(description="Public http(s) URL of the image to embed."),
        ],
        selector: Annotated[
            dict[str, Any] | None,
            Field(
                description=(
                    "A tables[].selector from productivity_docs_get, passed "
                    "unchanged; it names the tab and the table."
                )
            ),
        ] = None,
        table: Annotated[
            dict[str, Any] | int | None,
            Field(
                description=(
                    "Table selector: {position}, {after_heading}, "
                    "{header_contains}; a bare number is a position within the "
                    "tab. Omit when selector is given."
                )
            ),
        ] = None,
        row: Annotated[
            dict[str, Any] | int | None,
            Field(
                description=(
                    "1-based row number, or {where: {column, equals | contains}} "
                    "matching exactly one data row. Required to target a cell."
                )
            ),
        ] = None,
        column: Annotated[
            str | int | None,
            Field(
                description=(
                    "Column name from the header, or a 1-based number. Required "
                    "to target a cell."
                )
            ),
        ] = None,
        header: Annotated[
            int | None,
            Field(
                ge=0,
                description=(
                    "Header row count when the document does not mark the "
                    "header, e.g. 1 to name columns by the first row."
                ),
            ),
        ] = None,
        index: Annotated[
            int | None,
            Field(
                ge=1,
                description=(
                    "Optional 1-based body index; omit to append. Not allowed "
                    "together with a cell."
                ),
            ),
        ] = None,
        width_pt: Annotated[
            int | None,
            Field(
                ge=1,
                description=(
                    "Optional display width in points. Omit it for a cell and "
                    "the image is fitted to the column when it is wider."
                ),
            ),
        ] = None,
        height_pt: Annotated[
            int | None,
            Field(ge=1, description="Optional display height in points."),
        ] = None,
        tab_id: Annotated[
            str,
            Field(
                description=(
                    "Target tab_id returned by productivity_docs_get. Required "
                    "when the document has multiple tabs."
                )
            ),
        ] = "",
        account_id: Annotated[
            str,
            Field(
                description="Optional connected Google account id when several are available."
            ),
        ] = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_docs_embed_image", "insert", account_id)
        if denial is not None:
            return denial
        return await docs.execute(
            operation="embed_image",
            claim=_WRITE_CLAIMS,
            tool_name="productivity_docs_embed_image",
            payload={
                "document_ref": document_ref,
                "image_uri": image_uri,
                "selector": selector,
                "table": table,
                "row": row,
                "column": column,
                "header": header,
                "index": index,
                "width_pt": width_pt,
                "height_pt": height_pt,
                "tab_id": tab_id,
            },
            account_id=account_id,
        )

    async def _place(tool: str, filename: str, account_id: str) -> dict[str, Any]:
        denial = await _enforce(tool, "action", account_id)
        if denial is not None:
            return denial
        if staged_files is None:
            return refused("upload_not_configured", "This deployment has no upload path configured.", tool)
        return await staged_files.place(filename, where=tool)

    async def _with_source(
        tool: str, files: list[dict[str, Any]] | None, payload: dict[str, Any],
        run: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
    ) -> dict[str, Any]:
        if not files:
            return await run(payload)
        if payload.get("content") or payload.get("content_base64"):
            return refused("files_given_twice", "Give one uploaded file or inline content.", tool)
        if len(files) != 1:
            return refused("too_many_files", "This tool takes one uploaded file.", tool)
        if staged_files is None:
            return refused("upload_not_configured", "This deployment has no upload path configured.", tool)
        loaded, denial = await staged_files.read_bytes(files, where=tool)
        if denial is not None:
            return denial
        filename, data = loaded[0]
        if tool == "productivity_docs_import" and len(data) > MAX_IMPORT_BYTES:
            return refused("import_too_large", f"The uploaded document must be at most {MAX_IMPORT_BYTES // 2**20} MiB.", tool)
        denial = await staged_files.scan(data, where=tool)
        if denial is not None:
            return denial
        payload["staged_content"] = data
        if tool == "productivity_docs_import" and not payload["source_format"]:
            suffix = PurePath(filename).suffix.lower().removeprefix(".")
            payload["source_format"] = {"md": "markdown", "htm": "html"}.get(suffix, suffix)
        answer = await run(payload)
        if answer.get("ok"):
            await staged_files.drop(files)
        return answer

    @mcp.tool(
        name="productivity_docs_request_upload",
        title="Upload a source file for Google Docs",
        description="Get a URL for one source file. POST the bytes there and pass its descriptor to productivity_docs_import.",
        annotations=write_annotations(ToolAnnotations, title="Upload a source file for Google Docs"),
        structured_output=False,
    )
    async def _productivity_docs_request_upload(
        filename: Annotated[str, Field(min_length=1, max_length=300, description="Source file name with its extension.")],
        account_id: Annotated[str, Field(description="Optional connected Google account id.")] = "",
    ) -> dict[str, Any]:
        return await _place("productivity_docs_request_upload", filename, account_id)

    @mcp.tool(
        name="productivity_docs_import",
        title="Import Google Doc",
        description=(
            "Convert a source to Google Docs format in the linked account. "
            "Access depends on the destination folder's sharing settings. "
            "Attach a file by naming it in `files`. "
            "For inline text, pass content with source_format. "
            "Returns the new document_id."
        ),
        annotations=write_annotations(ToolAnnotations, title="Import Google Doc"),
        structured_output=False,
    )
    async def _productivity_docs_import(
        title: Annotated[
            str,
            Field(min_length=1, max_length=300, description="New document title."),
        ],
        content: Annotated[
            str,
            Field(description="Source text to convert; use for markdown/html/txt."),
        ] = "",
        content_base64: Annotated[
            str,
            Field(description="Base64 source bytes. " + SMALL_IN_A_CALL + " For more, use `files`."),
        ] = "",
        source_format: Annotated[
            str,
            Field(
                description=(
                    "Source format: markdown, html, txt, docx, odt, or rtf. Defaults to the uploaded file extension or markdown."
                )
            ),
        ] = "",
        parent_id: Annotated[
            str,
            Field(
                description=(
                    "Optional Drive folder id for the new document. Placement "
                    "into a pre-existing folder additionally requires the "
                    "drive:write claim on the connected account."
                )
            ),
        ] = "",
        idempotency_key: Annotated[
            str,
            Field(
                description=(
                    "Optional caller correlation key returned with the result. It "
                    "does not make Google's import operation exactly-once."
                )
            ),
        ] = "",
        account_id: Annotated[
            str,
            Field(
                description="Optional connected Google account id when several are available."
            ),
        ] = "",
        files: Annotated[
            list[dict[str, Any]] | None,
            Field(description='One uploaded source file with staged_ref, filename, size and sha256. Use productivity_docs_request_upload first. At most 10 MiB.'),
        ] = None,
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_docs_import", "import", account_id)
        if denial is not None:
            return denial
        # Folder placement widens the needed credential: drive.file (in
        # docs:write) cannot write into a pre-existing folder, so a parent_id
        # rides only on a drive:write credential. Resolution refuses with the
        # claim named when the account does not carry it.
        claims = _WRITE_CLAIMS + (_DRIVE_WRITE_CLAIMS if parent_id.strip() else [])
        return await _with_source(
            "productivity_docs_import", files,
            {"title": title, "content": content, "content_base64": content_base64, "source_format": source_format,
             "parent_id": parent_id, "idempotency_key": idempotency_key},
            lambda payload: docs.execute(operation="import", claim=claims, tool_name="productivity_docs_import",
                                         payload=payload, account_id=account_id),
        )

    # ── drive files as themselves (drive:read / drive:write) ─────────────

    @mcp.tool(
        name="productivity_drive_request_upload",
        title="Prepare a file for Google Drive",
        description="Get a URL for one file. POST the bytes there and pass its descriptor to productivity_drive_upload_file.",
        annotations=write_annotations(ToolAnnotations, title="Prepare a file for Google Drive"),
        structured_output=False,
    )
    async def _productivity_drive_request_upload(
        filename: Annotated[str, Field(min_length=1, max_length=300, description="File name with its extension.")],
        account_id: Annotated[str, Field(description="Optional connected Google account id.")] = "",
    ) -> dict[str, Any]:
        return await _place("productivity_drive_request_upload", filename, account_id)

    @mcp.tool(
        name="productivity_drive_upload_file",
        title="Upload file to Drive",
        description=(
            "Upload one file to the approving user's Google Drive WITHOUT "
            "conversion: a DOCX stays a DOCX, a PDF a PDF, a zip a zip. "
            "Attach the file by naming it in `files`. "
            "Optionally place it into a Drive folder by id. Access depends on the folder's sharing settings. Use "
            "productivity_docs_import instead when the goal is an editable "
            "Google Doc. Returns the new file_id and web_url."
        ),
        annotations=write_annotations(ToolAnnotations, title="Upload file to Drive"),
        structured_output=False,
    )
    async def _productivity_drive_upload_file(
        name: Annotated[
            str,
            Field(min_length=1, max_length=300, description="File name in Drive, extension included."),
        ],
        content_base64: Annotated[
            str,
            Field(description="Base64 file bytes. " + SMALL_IN_A_CALL + " For more, use `files`."),
        ] = "",
        mime_type: Annotated[
            str,
            Field(description="MIME type of the bytes; guessed as octet-stream when empty."),
        ] = "",
        parent_id: Annotated[
            str,
            Field(description="Optional Drive folder id to place the file into."),
        ] = "",
        idempotency_key: Annotated[
            str,
            Field(
                description=(
                    "Optional caller correlation key returned with the result. It "
                    "does not make Google's upload exactly-once."
                )
            ),
        ] = "",
        account_id: Annotated[
            str,
            Field(
                description="Optional connected Google account id when several are available."
            ),
        ] = "",
        files: Annotated[
            list[dict[str, Any]] | None,
            Field(description='One uploaded file with staged_ref, filename, size and sha256. Use productivity_drive_request_upload first. At most 25 MiB.'),
        ] = None,
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_drive_upload_file", "upload", account_id)
        if denial is not None:
            return denial
        return await _with_source(
            "productivity_drive_upload_file", files,
            {"name": name, "content_base64": content_base64, "mime_type": mime_type, "parent_id": parent_id,
             "idempotency_key": idempotency_key},
            lambda payload: docs.execute(operation="drive_upload", claim=_DRIVE_WRITE_CLAIMS,
                                         tool_name="productivity_drive_upload_file", payload=payload, account_id=account_id),
        )

    @mcp.tool(
        name="productivity_drive_download_file",
        title="Download Drive file",
        description=(
            "Get a short download link for an original Drive file up to 25 MiB, with its name, size and checksum. "
            "Use the file id from productivity_drive_list_folder. Use the matching read or export tool for native Google files."
        ),
        annotations=read_only_annotations(ToolAnnotations, title="Download Drive file"),
        structured_output=False,
    )
    async def _productivity_drive_download_file(
        file_id: Annotated[str, Field(min_length=1, max_length=512, description="Drive file id.")],
        account_id: Annotated[str, Field(description="Optional connected Google account id.")] = "",
    ) -> dict[str, Any]:
        tool = "productivity_drive_download_file"
        denial = await _enforce(tool, "download", account_id)
        if denial is not None:
            return denial
        if staged_files is None:
            return refused("download_not_configured", "There is no address for this file right now.", tool, retryable=True)

        deadline = asyncio.get_running_loop().time() + _DRIVE_CHECK_SECONDS
        try:
            async with asyncio.timeout_at(deadline):
                answer = await docs.execute(
                    operation="drive_download", claim=_DRIVE_READ_CLAIMS, tool_name=tool,
                    payload={"file_id": file_id}, account_id=account_id,
                )
        except TimeoutError:
            return refused("drive_file_timeout", "Drive took too long to return the file.", tool, retryable=True)
        if not answer.get("ok"):
            return answer
        ret = dict(answer.get("ret") or {})
        data = ret.pop("data", None)
        if not isinstance(data, bytes):
            return refused("drive_file_response_invalid", "Drive did not return the original file bytes.", tool)
        return await staged_files.give_bytes(
            {**answer, "ret": ret}, data, where=tool, require_scan=True, scan_deadline=deadline,
        )

    @mcp.tool(
        name="productivity_drive_list_folder",
        title="List Drive folder",
        description=(
            "List one Drive folder's direct children (files and subfolders) "
            "with ids, names, MIME types, sizes, and links. The verification "
            "read behind uploads and the browse behind a pasted folder link."
        ),
        annotations=read_only_annotations(ToolAnnotations, title="List Drive folder"),
        structured_output=False,
    )
    async def _productivity_drive_list_folder(
        folder_id: Annotated[
            str,
            Field(min_length=1, description="Drive folder id (the tail of its URL)."),
        ],
        limit: Annotated[
            int,
            Field(ge=1, le=100, description="Maximum children to return, 1-100."),
        ] = 50,
        cursor: Annotated[
            str,
            Field(description="Opaque continuation cursor from a previous result."),
        ] = "",
        account_id: Annotated[
            str,
            Field(
                description="Optional connected Google account id when several are available."
            ),
        ] = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_drive_list_folder", "list", account_id)
        if denial is not None:
            return denial
        return await docs.execute(
            operation="drive_list",
            claim=_DRIVE_READ_CLAIMS,
            tool_name="productivity_drive_list_folder",
            payload={"folder_id": folder_id, "limit": limit, "cursor": cursor},
            account_id=account_id,
        )

    # ── comment (docs:comment) ────────────────────────────────────────────

    @mcp.tool(
        name="productivity_docs_create_comment",
        title="Comment on Google Doc",
        description=(
            "Comment on text a document holds, without indices. quoted_text "
            "attaches the comment to that literal text, copied exactly from the "
            "document; when it appears more than once nothing is written and the "
            "answer lists the matches, and occurrence picks one. To comment on "
            "a table cell, name it with table or selector from "
            "productivity_docs_get, plus row (number or {where: {column, "
            "equals}}) and column: the comment attaches to that cell's text, and "
            "quoted_text, when given, is searched only inside it. Header and row "
            "labels identify a cell; they are not quoted_text. "
            "Without quoted_text or a cell the comment belongs to the whole "
            "document. The answer states scope, where (paragraph or "
            "table/row/column) and the new comment_id: check where names the "
            "place you meant. preview shows the target and writes nothing. This "
            "changes the document each time it succeeds."
        ),
        annotations=write_annotations(
            ToolAnnotations, title="Comment on Google Doc"
        ),
        structured_output=False,
    )
    async def _productivity_docs_create_comment(
        document_ref: Annotated[
            str,
            Field(description="Document id or full Google Docs URL."),
        ],
        content: Annotated[
            str,
            Field(min_length=1, description="Comment text."),
        ],
        quoted_text: Annotated[
            str,
            Field(description="Text to attach the comment to, copied exactly from the document."),
        ] = "",
        occurrence: Annotated[
            int | None,
            Field(ge=1, description="Which match of quoted_text, 1-based, when it appears more than once."),
        ] = None,
        match_case: Annotated[
            bool,
            Field(description="Match quoted_text case exactly (default true)."),
        ] = True,
        table: Annotated[
            dict[str, Any] | int | None,
            Field(
                description=(
                    "Table selector: {position}, {after_heading}, "
                    "{header_contains}; a bare number is a position within the "
                    "tab. Omit when selector is given."
                )
            ),
        ] = None,
        selector: Annotated[
            dict[str, Any] | None,
            Field(description="A tables[].selector from productivity_docs_get, passed unchanged."),
        ] = None,
        row: Annotated[
            dict[str, Any] | int | None,
            Field(description="1-based row number, or {where: {column, equals | contains}}."),
        ] = None,
        column: Annotated[
            str | int | None,
            Field(description="Column name (when the table has a header) or 1-based number."),
        ] = None,
        header: Annotated[
            int | None,
            Field(ge=0, description="Header row count when the document does not mark the header."),
        ] = None,
        tab_id: Annotated[
            str,
            Field(
                description=(
                    "Tab where quoted_text or the cell is found, from "
                    "productivity_docs_get. Required when the document has "
                    "multiple tabs and a target is given."
                )
            ),
        ] = "",
        preview: Annotated[
            bool,
            Field(description="Show the text the comment would attach to; write nothing."),
        ] = False,
        idempotency_key: Annotated[
            str,
            Field(
                description=(
                    "Optional caller correlation key returned with the result. It "
                    "does not make Google's comment operation exactly-once."
                )
            ),
        ] = "",
        account_id: Annotated[
            str,
            Field(
                description="Optional connected Google account id when several are available."
            ),
        ] = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_docs_create_comment", "comment", account_id)
        if denial is not None:
            return denial
        return await docs.execute(
            operation="create_comment",
            claim=_COMMENT_CLAIMS,
            tool_name="productivity_docs_create_comment",
            payload={
                "document_ref": document_ref,
                "content": content,
                "quoted_text": quoted_text,
                "occurrence": occurrence,
                "match_case": match_case,
                "table": table,
                "selector": selector,
                "row": row,
                "column": column,
                "header": header,
                "tab_id": tab_id,
                "preview": preview,
                "idempotency_key": idempotency_key,
            },
            account_id=account_id,
        )

    @mcp.tool(
        name="productivity_docs_reply_comment",
        title="Reply to Google Doc comment",
        description=(
            "Reply to an existing comment thread. Use "
            "productivity_docs_list_comments first to get the comment_id. This "
            "changes the document each time it succeeds."
        ),
        annotations=write_annotations(
            ToolAnnotations, title="Reply to Google Doc comment"
        ),
        structured_output=False,
    )
    async def _productivity_docs_reply_comment(
        document_ref: Annotated[
            str,
            Field(description="Document id or full Google Docs URL."),
        ],
        comment_id: Annotated[
            str,
            Field(
                description="Comment id returned by productivity_docs_list_comments."
            ),
        ],
        content: Annotated[
            str,
            Field(min_length=1, description="Reply text."),
        ],
        idempotency_key: Annotated[
            str,
            Field(
                description=(
                    "Optional caller correlation key returned with the result. It "
                    "does not make Google's reply operation exactly-once."
                )
            ),
        ] = "",
        account_id: Annotated[
            str,
            Field(
                description="Optional connected Google account id when several are available."
            ),
        ] = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_docs_reply_comment", "comment", account_id)
        if denial is not None:
            return denial
        return await docs.execute(
            operation="reply_comment",
            claim=_COMMENT_CLAIMS,
            tool_name="productivity_docs_reply_comment",
            payload={
                "document_ref": document_ref,
                "comment_id": comment_id,
                "content": content,
                "idempotency_key": idempotency_key,
            },
            account_id=account_id,
        )

    @mcp.tool(
        name="productivity_docs_update_comment",
        title="Edit Google Doc comment",
        description=(
            "Rewrite the text of a comment. Use productivity_docs_list_comments "
            "first to get the comment_id; pass reply_id to rewrite one reply "
            "instead of the comment. Google only lets the author rewrite their "
            "own comment. This changes the document each time it succeeds."
        ),
        annotations=write_annotations(
            ToolAnnotations, title="Edit Google Doc comment"
        ),
        structured_output=False,
    )
    async def _productivity_docs_update_comment(
        document_ref: Annotated[
            str,
            Field(description="Document id or full Google Docs URL."),
        ],
        comment_id: Annotated[
            str,
            Field(
                description="Comment id returned by productivity_docs_list_comments."
            ),
        ],
        content: Annotated[
            str,
            Field(description="The comment's new text."),
        ],
        reply_id: Annotated[
            str,
            Field(
                description=(
                    "Optional reply id inside that comment; rewrites the reply "
                    "instead of the comment itself."
                )
            ),
        ] = "",
        account_id: Annotated[
            str,
            Field(
                description="Optional connected Google account id when several are available."
            ),
        ] = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_docs_update_comment", "comment", account_id)
        if denial is not None:
            return denial
        return await docs.execute(
            operation="update_comment",
            claim=_COMMENT_CLAIMS,
            tool_name="productivity_docs_update_comment",
            payload={
                "document_ref": document_ref,
                "comment_id": comment_id,
                "reply_id": reply_id,
                "content": content,
            },
            account_id=account_id,
        )

    @mcp.tool(
        name="productivity_docs_resolve_comment",
        title="Resolve Google Doc comment",
        description=(
            "Resolve a comment thread by posting a resolving reply. Use "
            "productivity_docs_list_comments first to get the comment_id."
        ),
        annotations=write_annotations(
            ToolAnnotations, title="Resolve Google Doc comment"
        ),
        structured_output=False,
    )
    async def _productivity_docs_resolve_comment(
        document_ref: Annotated[
            str,
            Field(description="Document id or full Google Docs URL."),
        ],
        comment_id: Annotated[
            str,
            Field(
                description="Comment id returned by productivity_docs_list_comments."
            ),
        ],
        content: Annotated[
            str,
            Field(description="Optional resolving reply text."),
        ] = "",
        account_id: Annotated[
            str,
            Field(
                description="Optional connected Google account id when several are available."
            ),
        ] = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_docs_resolve_comment", "comment", account_id)
        if denial is not None:
            return denial
        return await docs.execute(
            operation="resolve_comment",
            claim=_COMMENT_CLAIMS,
            tool_name="productivity_docs_resolve_comment",
            payload={
                "document_ref": document_ref,
                "comment_id": comment_id,
                "content": content,
            },
            account_id=account_id,
        )

    @mcp.tool(
        name="productivity_docs_delete_comment",
        title="Delete Google Doc comment",
        description=(
            "Delete a comment thread from a document. This is destructive. Use "
            "productivity_docs_list_comments first and confirm the comment_id "
            "before calling."
        ),
        annotations=destructive_annotations(
            ToolAnnotations, title="Delete Google Doc comment"
        ),
        structured_output=False,
    )
    async def _productivity_docs_delete_comment(
        document_ref: Annotated[
            str,
            Field(description="Document id or full Google Docs URL."),
        ],
        comment_id: Annotated[
            str,
            Field(
                description="Comment id returned by productivity_docs_list_comments."
            ),
        ],
        account_id: Annotated[
            str,
            Field(
                description="Optional connected Google account id when several are available."
            ),
        ] = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_docs_delete_comment", "delete", account_id)
        if denial is not None:
            return denial
        return await docs.execute(
            operation="delete_comment",
            claim=_COMMENT_CLAIMS,
            tool_name="productivity_docs_delete_comment",
            payload={"document_ref": document_ref, "comment_id": comment_id},
            account_id=account_id,
        )

    # ── flexible / tab-aware (evaluation surface) ─────────────────────────
    # These run the graph-faithful proxy (docs_proxy_flex) instead of the
    # narrow typed one. Governance is preserved by the batch_edit allowlist +
    # bounds rather than per-operation narrowness; compare against the typed
    # tools above.

    @mcp.tool(
        name="productivity_docs_get_structure",
        title="Read Google Doc structure",
        description=(
            "Read a document's structural graph: every tab (with its tab_id and "
            "hierarchy) and, per tab, the ordered elements (headings, paragraphs, "
            "tables) with their start_index/end_index and style. Each table "
            "lists up to 50 rows of cells with start_index/end_index and "
            "content_start/content_end, the editable text range excluding the "
            "cell's final newline. Use this to reason about structure or to find "
            "exact indices/tab_id to target with productivity_docs_batch_edit. "
            "To write cells without indices, use productivity_docs_set_cells. "
            "Prefer productivity_docs_get for plain reading; use this when "
            "structure or tabs matter."
        ),
        annotations=read_only_annotations(ToolAnnotations, title="Read Google Doc structure"),
        structured_output=False,
    )
    async def _productivity_docs_get_structure(
        document_ref: Annotated[str, Field(description="Document id or full Google Docs URL.")],
        account_id: Annotated[
            str,
            Field(description="Optional connected Google account id when several are available."),
        ] = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_docs_get_structure", "get_structure", account_id)
        if denial is not None:
            return denial
        return await docs.execute(
            operation="get_structure",
            claim=_READ_CLAIMS,
            tool_name="productivity_docs_get_structure",
            payload={"document_ref": document_ref},
            account_id=account_id,
        )

    @mcp.tool(
        name="productivity_docs_list_tabs",
        title="List Google Doc tabs",
        description=(
            "Enumerate a document's tabs (tab_id, title, index, parent tab) "
            "without returning body content. Use before "
            "productivity_docs_get_structure or productivity_docs_batch_edit to "
            "pick a tab_id."
        ),
        annotations=read_only_annotations(ToolAnnotations, title="List Google Doc tabs"),
        structured_output=False,
    )
    async def _productivity_docs_list_tabs(
        document_ref: Annotated[str, Field(description="Document id or full Google Docs URL.")],
        account_id: Annotated[
            str,
            Field(description="Optional connected Google account id when several are available."),
        ] = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_docs_list_tabs", "list_tabs", account_id)
        if denial is not None:
            return denial
        return await docs.execute(
            operation="list_tabs",
            claim=_READ_CLAIMS,
            tool_name="productivity_docs_list_tabs",
            payload={"document_ref": document_ref},
            account_id=account_id,
        )

    @mcp.tool(
        name="productivity_docs_batch_edit",
        title="Batch-edit Google Doc",
        description=(
            "Apply a list (1-50) of native Google Docs batchUpdate requests in "
            "one call. A multi-tab document requires one tab_id. The only "
            "all-tabs batch is replaceAllText-only with explicit all_tabs=true. "
            "Each request is a "
            "single-key object of an allowlisted kind (insertText, "
            "deleteContentRange, replaceAllText, updateTextStyle, "
            "updateParagraphStyle, createParagraphBullets, insertTable, "
            "insertTableRow/Column, mergeTableCells, pinTableHeaderRows, "
            "insertInlineImage, insertPageBreak, "
            "createNamedRange, insertComment, ...). Pin a new table's header "
            "row to name its columns on later reads. insertComment attaches a "
            "comment to an explicit range; the answer reports "
            "comment_update_state and the new comment ids. Get indices/tab_id from "
            "productivity_docs_get_structure first. This is the flexible "
            "alternative to the single-purpose edit tools; unknown request kinds "
            "are rejected."
        ),
        annotations=destructive_annotations(ToolAnnotations, title="Batch-edit Google Doc"),
        structured_output=False,
    )
    async def _productivity_docs_batch_edit(
        document_ref: Annotated[str, Field(description="Document id or full Google Docs URL.")],
        requests: Annotated[
            list[dict[str, Any]],
            Field(description="1-50 native Docs batchUpdate requests, each a single allowlisted request kind."),
        ],
        tab_id: Annotated[
            str,
            Field(
                description=(
                    "Target tab_id from list_tabs/get_structure. Required when "
                    "the document has multiple tabs unless all_tabs=true is used "
                    "for a replaceAllText-only batch."
                )
            ),
        ] = "",
        all_tabs: Annotated[
            bool,
            Field(
                description=(
                    "Explicitly target every tab. Supported only when every "
                    "request is replaceAllText."
                )
            ),
        ] = False,
        account_id: Annotated[
            str,
            Field(description="Optional connected Google account id when several are available."),
        ] = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_docs_batch_edit", "batch_edit", account_id)
        if denial is not None:
            return denial
        return await docs.execute(
            operation="batch_edit",
            claim=_WRITE_CLAIMS,
            tool_name="productivity_docs_batch_edit",
            payload={
                "document_ref": document_ref,
                "requests": requests,
                "tab_id": tab_id,
                "all_tabs": all_tabs,
            },
            account_id=account_id,
        )
