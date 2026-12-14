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
    # Synchronous sink for text deltas. Only the final user-facing answer streams, so this stays
    # empty for every other call and a client that cannot stream simply ignores it.
    on_delta: Any = Field(default=None, exclude=True)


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


class ThinkingModelClient:
    """An immutable per-turn thinking policy, overriding agent-specific defaults."""

    def __init__(
        self, inner: ModelClient, thinking_enabled: bool, *, models_by_role: dict[str, str] | None = None
    ) -> None:
        if type(thinking_enabled) is not bool:
            raise ValueError("思考开关必须为布尔值")
        self.inner = inner
        self._effort = "high" if thinking_enabled else "no_think"
        self._models_by_role = dict(models_by_role) if models_by_role is not None else None

    async def complete(self, request: ModelRequest) -> ModelResponse:
        if self._models_by_role is not None:
            model = self._models_by_role[request.role]
            completion_params(model, {"reasoning_effort": self._effort})
        updated = request.model_copy(update={"params": request.params | {"reasoning_effort": self._effort}})
        return await self.inner.complete(updated)
