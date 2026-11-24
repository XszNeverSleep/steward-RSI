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


def completion_params(
    model: str, params: dict[str, Any], *, thinking_enabled: bool | None = None
) -> dict[str, Any]:
    result = {name: params[name] for name in ("temperature", "max_tokens") if name in params}
    effort = params.get("reasoning_effort")
    if thinking_enabled is not None:
        if type(thinking_enabled) is not bool:
            raise ValueError("思考开关必须为布尔值")
        effort = "high" if thinking_enabled else "no_think"
    if effort is not None:
        if model not in {"hy4", "hy4-flash"}:
            raise ValueError("当前模型尚未验证思考模式控制")
        if not isinstance(effort, str) or effort not in {"high", "no_think"}:
            raise ValueError("思考模式仅允许 high 或 no_think")
        result["reasoning_effort"] = effort
    return result


class ModelClient(Protocol):
    """Agents call models only through this; tracing/budget/retry are applied underneath."""

    async def complete(self, request: ModelRequest) -> ModelResponse: ...
