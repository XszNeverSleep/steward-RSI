"""Tool executor for the dev console: runs the financial tools (AKShare + cache)."""

from __future__ import annotations

import asyncio
import inspect
from typing import Any

from personal_agent.agents.financial.tools.market import TOOLS
from personal_agent.contracts.errors import ErrorCode, Issue
from personal_agent.runtime.tools.executor import ToolResult


class LocalToolExecutor:
    """Implements the runtime ToolExecutor protocol over a plain tool dict."""

    def __init__(self, tools: dict[str, Any] | None = None) -> None:
        self.tools = dict(tools if tools is not None else TOOLS)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call(self, tool_id: str, args: dict[str, Any]) -> ToolResult:
        self.calls.append((tool_id, args))
        tool = self.tools.get(tool_id)
        if tool is None:
            return ToolResult(
                ok=False,
                issue=Issue(code=ErrorCode.TOOL_NOT_PERMITTED, message=f"unknown tool: {tool_id}"),
                span_id="tool",
            )
        try:
            if inspect.iscoroutinefunction(tool):
                output = await tool(**args)
            else:
                # AKShare does blocking network I/O; keep the event loop free.
                output = await asyncio.to_thread(tool, **args)
        except Exception as exc:  # noqa: BLE001 - tool failures are reported, not raised
            return ToolResult(
                ok=False,
                issue=Issue(code=ErrorCode.TOOL_EXECUTION_FAILED, message=type(exc).__name__),
                span_id="tool",
            )
        return ToolResult(ok=True, output=output, span_id="tool")
