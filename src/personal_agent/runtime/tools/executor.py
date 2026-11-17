from typing import Any, Protocol

from pydantic import BaseModel, Field

from personal_agent.contracts.errors import Issue
from personal_agent.contracts.media import MediaRef


class ToolResult(BaseModel):
    ok: bool
    output: Any = None
    media_refs: list[MediaRef] = Field(default_factory=list)
    issue: Issue | None = None
    span_id: str


class ToolExecutor(Protocol):
    """Validates args, checks tool_scope/media_scope, applies timeout, emits tool_call/tool_result."""

    async def call(self, tool_id: str, args: dict[str, Any]) -> ToolResult: ...
