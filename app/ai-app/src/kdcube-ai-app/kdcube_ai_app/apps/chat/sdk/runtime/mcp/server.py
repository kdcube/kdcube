# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""KDCube defaults for MCP SDK v2 server surfaces."""

from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable, Mapping, Optional

from mcp.server import MCPServer

from kdcube_ai_app.apps.chat.sdk.runtime.mcp.tool_descriptions import described

logger = logging.getLogger(__name__)


class KDCubeMCPServer(MCPServer):
    """An MCP v2 server with distributed-serving HTTP defaults.

    Bundle MCP apps are rebuilt and dispatched independently, so their managed
    streamable-HTTP surface is stateless by default. The SDK v2 server itself
    accepts both the modern 2026-07-28 protocol and legacy initialize clients.
    """

    def __init__(
        self,
        *args: Any,
        stateless_http: bool = True,
        json_response: bool = False,
        streamable_http_path: str = "/mcp",
        tool_meta: Callable[[], Awaitable[Mapping[str, Mapping[str, Any]]]] | None = None,
        **kwargs: Any,
    ) -> None:
        """``tool_meta`` answers, by tool name, what each tool says about itself
        in ``_meta``. It is asked at every ``tools/list``, so it can hold what
        only the deployment or the caller decides."""
        self.kdcube_tool_meta = tool_meta
        self.kdcube_stateless_http = bool(stateless_http)
        self.kdcube_json_response = bool(json_response)
        self.kdcube_streamable_http_path = str(streamable_http_path or "/mcp")
        super().__init__(*args, **kwargs)

    def add_tool(
        self,
        fn: Callable[..., Any],
        name: str | None = None,
        title: str | None = None,
        description: str | None = None,
        annotations: Any = None,
        icons: Any = None,
        meta: dict[str, Any] | None = None,
        structured_output: bool | None = None,
    ) -> None:
        """As the SDK's. What the program alone decides about a function is worked out once (``tool_descriptions``)."""
        tool = described(
            fn, name=name, title=title, description=description, annotations=annotations, icons=icons, meta=meta,
            structured_output=structured_output)
        manager = self._tool_manager
        if manager.get_tool(tool.name) is not None:  # the SDK's answer to a name given twice: the first one stays
            if manager.warn_on_duplicate_tools:
                logger.warning("Tool already exists: %s", tool.name)
            return
        manager._tools[tool.name] = tool

    async def list_tools(self) -> list[Any]:
        tools = await super().list_tools()
        if self.kdcube_tool_meta is None:
            return tools
        said = await self.kdcube_tool_meta()
        return [
            tool.model_copy(update={"meta": {**(tool.meta or {}), **said[tool.name]}})
            if said.get(tool.name)
            else tool
            for tool in tools
        ]

    def streamable_http_app(
        self,
        *,
        streamable_http_path: Optional[str] = None,
        json_response: Optional[bool] = None,
        stateless_http: Optional[bool] = None,
        **kwargs: Any,
    ) -> Any:
        return super().streamable_http_app(
            streamable_http_path=(
                self.kdcube_streamable_http_path
                if streamable_http_path is None
                else streamable_http_path
            ),
            json_response=(
                self.kdcube_json_response
                if json_response is None
                else json_response
            ),
            stateless_http=(
                self.kdcube_stateless_http
                if stateless_http is None
                else stateless_http
            ),
            **kwargs,
        )

    def run(self, transport: str = "stdio", **kwargs: Any) -> None:
        if transport == "streamable-http":
            kwargs.setdefault("streamable_http_path", self.kdcube_streamable_http_path)
            kwargs.setdefault("json_response", self.kdcube_json_response)
            kwargs.setdefault("stateless_http", self.kdcube_stateless_http)
        return super().run(transport=transport, **kwargs)
