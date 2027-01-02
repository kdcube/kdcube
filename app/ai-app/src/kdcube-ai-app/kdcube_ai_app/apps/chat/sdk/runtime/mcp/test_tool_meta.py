# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A server built on KDCube says about its tools what it decides at the listing."""

from __future__ import annotations

import pytest

from kdcube_ai_app.apps.chat.sdk.runtime.mcp.server import KDCubeMCPServer


@pytest.mark.asyncio
async def test_a_tool_says_what_the_server_decides_at_each_listing():
    said: dict[str, dict] = {}

    async def _meta():
        return said

    server = KDCubeMCPServer("shelves", tool_meta=_meta)

    @server.tool(name="count", meta={"own": 1})
    async def _count() -> int:
        return 3

    assert [(tool.name, tool.meta) for tool in await server.list_tools()] == [("count", {"own": 1})]

    @server.tool(name="paint")
    async def _paint() -> int:
        return 1

    said.update(count={"shelf": "a"}, paint={"shelf": "b"}, gone={"shelf": "c"})
    assert {tool.name: tool.meta for tool in await server.list_tools()} == {
        "count": {"own": 1, "shelf": "a"}, "paint": {"shelf": "b"},
    }
    said.clear()
    assert {tool.name: tool.meta for tool in await server.list_tools()} == {"count": {"own": 1}, "paint": None}


@pytest.mark.asyncio
async def test_a_server_without_it_lists_as_before():
    server = KDCubeMCPServer("shelves")

    @server.tool(name="count")
    async def _count() -> int:
        return 3

    assert [tool.meta for tool in await server.list_tools()] == [None]
