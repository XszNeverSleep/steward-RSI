from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field

from personal_agent.contracts.errors import Issue
from personal_agent.contracts.media import ContentPart, MediaRef
from personal_agent.contracts.versions import CONTRACT_VERSION


class AgentStatus(StrEnum):
    SUCCESS = "success"
    PARTIAL = "partial"
    FAILED = "failed"
    BLOCKED = "blocked"  # budget / permission / policy stop
    NEEDS_INPUT = "needs_input"  # see AgentResult.clarification


class Budget(BaseModel):
    max_steps: int | None = None
    max_tokens: int | None = None
    max_cost_usd: float | None = None
    timeout_s: float | None = None


class Usage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    model_calls: int = 0
    tool_calls: int = 0
    latency_s: float = 0.0


class ClarificationRequest(BaseModel):
    question: str
    missing_fields: list[str] = Field(default_factory=list)
    options: list[str] = Field(default_factory=list)
    resume_token: str  # opaque; passed back via AgentRequest.clarification_answers


class AgentRequest(BaseModel):
    task_id: str
    trace_id: str
    parent_task_id: str | None = None
    parent_span_id: str | None = None
    invocation_id: str
    capability_id: str | None = None  # None = let the agent decide
    goal: str
    inputs: list[ContentPart] = Field(default_factory=list)
    constraints: dict[str, Any] = Field(default_factory=dict)
    context_ref: str | None = None  # e.g. user profile / session state reference
    tool_scope: list[str] | None = None  # None = agent default scope
    media_scope: list[str] = Field(default_factory=list)  # media_ids this agent may read
    budget: Budget = Field(default_factory=Budget)
    clarification_answers: dict[str, Any] = Field(default_factory=dict)
    contract_version: str = CONTRACT_VERSION


class AgentResult(BaseModel):
    status: AgentStatus
    structured_output: dict[str, Any] | None = None
    summary: str = ""
    evidence_refs: list[str] = Field(default_factory=list)  # span_ids / artifact refs
    media_refs: list[MediaRef] = Field(default_factory=list)
    issues: list[Issue] = Field(default_factory=list)
    clarification: ClarificationRequest | None = None
    usage: Usage = Field(default_factory=Usage)
    trace_id: str
    contract_version: str = CONTRACT_VERSION
