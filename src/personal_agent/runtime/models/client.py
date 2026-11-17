from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field

from personal_agent.contracts.agent import Usage
from personal_agent.contracts.media import ContentPart


class Message(BaseModel):
    role: Literal["system", "user", "assistant", "tool"]
    content: str | list[ContentPart]
    tool_call_id: str | None = None
    tool_calls: list[dict[str, Any]] | None = None


class ModelRequest(BaseModel):
    role: str  # model role from configs/models.yaml, NOT a concrete model name
    messages: list[Message]
    tools: list[dict[str, Any]] | None = None
    response_format: dict[str, Any] | None = None
    params: dict[str, Any] = Field(default_factory=dict)


class ModelResponse(BaseModel):
    content: str | None
    tool_calls: list[dict[str, Any]] = Field(default_factory=list)
    finish_reason: str | None = None
    usage: Usage = Field(default_factory=Usage)
    model: str
    raw_ref: str | None = None


class ModelClient(Protocol):
    """Agents call models only through this; tracing/budget/retry are applied underneath."""

    async def complete(self, request: ModelRequest) -> ModelResponse: ...
