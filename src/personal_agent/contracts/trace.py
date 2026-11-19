from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, Field


class EventType(StrEnum):
    TASK_STARTED = "task_started"
    INTENT_PARSED = "intent_parsed"
    PLAN_CREATED = "plan_created"
    AGENT_HANDOFF = "agent_handoff"
    AGENT_STARTED = "agent_started"
    MODEL_REQUEST = "model_request"
    MODEL_RESPONSE = "model_response"
    TOOL_CALL = "tool_call"
    TOOL_RESULT = "tool_result"
    MEDIA_CONVERTED = "media_converted"
    MEDIA_PARSED = "media_parsed"
    CLARIFICATION_REQUESTED = "clarification_requested"
    BUDGET_EXHAUSTED = "budget_exhausted"
    REFLECTION_SUMMARY = "reflection_summary"
    AGENT_FINISHED = "agent_finished"
    TASK_FINISHED = "task_finished"
    VERIFICATION_FINISHED = "verification_finished"
    OPTIMIZATION_STARTED = "optimization_started"
    OPTIMIZATION_FINISHED = "optimization_finished"
    REGRESSION_FINISHED = "regression_finished"
    APPROVAL_DECISION = "approval_decision"


class TraceEvent(BaseModel):
    event_id: str
    trace_id: str
    span_id: str
    parent_span_id: str | None = None
    run_id: str | None = None
    task_id: str | None = None
    agent_id: str | None = None
    capability_id: str | None = None
    stage: str | None = None  # lifecycle stage_id, links span to Lifecycle Stage Registry
    event_type: EventType | str  # str allows agent-specific extensions
    timestamp: datetime
    status: str | None = None
    latency_s: float | None = None
    model_or_tool: str | None = None
    payload_ref: str | None = None  # redacted snapshot in artifact store; never raw secrets/media
    media_ids: list[str] = Field(default_factory=list)
    version_ref: str | None = None  # RunManifest id
