"""Steward models: routing plan, questions to the user, session and long-term memory."""

from __future__ import annotations

import uuid
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

MAX_STEPS = 3
MAX_CONVERSATION = 100  # verbatim window; the agent summarizes it with a model call
HISTORY_DIGEST_LIMIT = 80

# Long-term facts the Steward may keep. Health data never goes here — it stays in the
# health agent's own encrypted store.
STORED_FIELDS = {
    "monthly_income": ("月收入", "元"),
    "monthly_expense": ("月支出", "元"),
    "monthly_surplus": ("月结余", "元"),
    "monthly_debt_payment": ("每月还贷", "元"),
    "liquid_savings": ("可动用存款", "元"),
    "total_assets": ("总资产", "元"),
    "total_debt": ("总负债", "元"),
}

# Stable body data the user typed into a Steward form may be kept in the shared encrypted
# memory so follow-up health questions do not ask again. Conditions/medications/report
# values are deliberately excluded; those belong in the health profile with its own consent.
# Structured keys of remembered events that are part of the system contract (not user prose).
MEMORY_SYSTEM_FIELDS = {"label", "amount", "period", "amount_monthly"}

HEALTH_MEMORY_FIELDS = {
    "height_cm": ("身高", "cm"),
    "weight_kg": ("体重", "kg"),
    "age": ("年龄", "岁"),
    "sex": ("性别", None),
    "activity": ("活动水平", None),
    "goal": ("目标", None),
}


class QuestionOption(BaseModel):
    value: str
    label: str


class AskQuestion(BaseModel):
    id: str
    label: str
    kind: Literal["single_choice", "number", "text", "confirm"] = "text"
    field: str | None = None
    options: list[QuestionOption] = Field(default_factory=list)
    unit: str | None = None
    required: bool = True
    # Allowed range for number questions, enforced by the card before submitting.
    min: float | None = None
    max: float | None = None
    min_exclusive: bool = False
    max_exclusive: bool = False
    integer: bool = False


class AskSource(BaseModel):
    agent_id: str
    task_id: str | None = None
    kind: Literal["fields", "consent", "questionnaire", "freeform", "cross_domain_consent"] = "fields"


class AskPayload(BaseModel):
    ask_id: str
    intro: str = ""
    source: AskSource
    questions: list[AskQuestion] = Field(default_factory=list)

    @staticmethod
    def new_id() -> str:
        return f"ask_{uuid.uuid4().hex[:10]}"


class PendingAsk(BaseModel):
    ask_id: str
    agent_id: str
    kind: str
    task_id: str
    token: str = ""
    fields: list[str] = Field(default_factory=list)
    question_fields: dict[str, str] = Field(default_factory=dict)  # question id -> field name
    question_kinds: dict[str, str] = Field(default_factory=dict)  # question id -> kind
    question_labels: dict[str, str] = Field(default_factory=dict)  # question id -> label
    question_units: dict[str, str | None] = Field(default_factory=dict)  # question id -> unit
    original_goal: str = ""
    memory_refs: list[str] = Field(default_factory=list)  # re-attached when the task resumes
    autofill_used: bool = False


class PassValue(BaseModel):
    from_step: str
    kind: Literal["constraint", "fact"] = "fact"
    label: str = ""


class PlanStep(BaseModel):
    id: str
    domain: Literal["financial", "health"]
    goal: str = Field(min_length=1)
    # Verbatim slice of the user's message that belongs to this step. Health screens the user's
    # own words, but a mixed request must not make it judge the financial clause as out of scope.
    user_text: str = ""
    # Only the step that needs to inspect the attached image receives it; otherwise a course
    # poster would be treated as a medical image by the health agent.
    media: bool = False
    # Ids of remembered events this step needs; the Steward hands over the stored text itself
    # so the router never has to copy (or rephrase) memory into the goal.
    memory_refs: list[str] = Field(default_factory=list)
    after: list[str] = Field(default_factory=list)
    pass_from: list[PassValue] = Field(default_factory=list)


class MentionedFact(BaseModel):
    key: str
    value: float | str | None = None
    quote: str = ""  # must appear in the user's own words
    approx: bool = False  # "1 万左右": use the stated number, remember it is approximate


class MemoryCandidate(BaseModel):
    """A durable event/fact the router judges worth remembering, in the user's own context."""

    domain: Literal["health", "financial", "life", "other"] = "other"
    kind: Literal["fact", "event", "preference", "goal", "concern", "commitment"] = "event"
    text: str = Field(min_length=1, max_length=300)
    fields: dict[str, Any] = Field(default_factory=dict)
    quote: str = Field(default="", max_length=300)
    confidence: float = Field(default=0.0, ge=0, le=1)
    # Id of a remembered event this one restates or updates; the store swaps it out. Not persisted.
    replaces: str = Field(default="", exclude=True)


class RouteDecision(BaseModel):
    understanding: str = ""  # the router's one-line reading of what the user wants, written before it classifies
    intent: Literal["task", "chitchat", "out_of_scope", "memory", "answer", "cancel"] = "task"
    memory_op: Literal["view", "forget", "set"] | None = None
    memory_key: str | None = None
    memory_scope: Literal["all", "health"] = "all"  # summary only: whole memory or health only
    steps: list[PlanStep] = Field(default_factory=list)
    answers: dict[str, Any] = Field(default_factory=dict)  # question id -> value, when intent == answer
    mentioned_facts: list[MentionedFact] = Field(default_factory=list)
    memories: list[MemoryCandidate] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_plan(self) -> RouteDecision:
        if len(self.steps) > MAX_STEPS:
            raise ValueError(f"at most {MAX_STEPS} steps")
        seen: set[str] = set()
        for i, step in enumerate(self.steps):
            if step.id in seen:
                raise ValueError(f"duplicate step id: {step.id}")
            if any(dep not in seen for dep in step.after):
                raise ValueError(f"step {step.id} depends on a later or unknown step")
            if any(p.from_step not in seen for p in step.pass_from):
                raise ValueError(f"step {step.id} passes a value from a later or unknown step")
            seen.add(step.id)
            if i == 0 and (step.after or step.pass_from):
                raise ValueError("the first step cannot depend on anything")
        return self


class MemoryFact(BaseModel):
    key: str
    value: float | str
    unit: str | None = None
    approx: bool = False
    domain: str = "financial"
    source: str = "user_said"
    quote: str = ""
    saved_at: str = ""


class MemoryEvent(MemoryCandidate):
    """A natural-language/structured event in the durable timeline, separate from facts."""

    id: str = Field(default_factory=lambda: f"ev-{uuid.uuid4().hex[:10]}")
    at: str = ""
    source: str = "user_said"


class MemoryDoc(BaseModel):
    version: int = 1
    owner: str = "local"
    facts: dict[str, MemoryFact] = Field(default_factory=dict)
    preferences: list[dict[str, Any]] = Field(default_factory=list)
    declined: list[str] = Field(default_factory=list)
    domain_state: dict[str, Any] = Field(default_factory=dict)
    events: list[MemoryEvent] = Field(default_factory=list)


class SessionState(BaseModel):
    """Round-tripped via constraints["steward_session"] / structured_output.session."""

    messages: list[dict[str, Any]] = Field(default_factory=list)  # {role, domain, text}
    history_summary: str = ""  # model-written rolling summary of messages older than the window
    history_digest: list[str] = Field(default_factory=list)  # legacy deterministic digest
    pending: list[PendingAsk] = Field(default_factory=list)
    pending_plan: dict[str, Any] | None = None  # plan waiting for cross-domain consent
    financial_state: dict[str, Any] | None = None  # financial orchestrator state
    last_domain: str | None = None
    # Most recent failed task (domain/goal/reason). A short "现在可以了"/"再试一次" replays it.
    last_failed: dict[str, Any] | None = None
    # Structured answer to the last health-data query, for "这睡眠ok吗"-style follow-ups.
    last_health_query: dict[str, Any] | None = None
    # Answers submitted so far per sub-agent task; promoted once the task succeeds.
    collected_answers: dict[str, dict[str, Any]] = Field(default_factory=dict)
    # Consecutive health free-form re-asks (no resume token). Reset when the user starts a new task.
    freeform_asks: int = 0
    # Times each "agent:field" was put on a card in the current task; stops endless re-asks.
    field_asks: dict[str, int] = Field(default_factory=dict)

    def remember(self, role: str, text: str, domain: str | None = None) -> None:
        self.messages.append({"role": role, "domain": domain, "text": text})
        # Keep the window intact: StewardAgent summarizes the oldest MAX_CONVERSATION messages
        # with one model call at the start of a turn, then continues with a new window.


class StewardOutput(BaseModel):
    status: Literal["success", "need_info", "safety_confirm", "fail"]
    safety_level: str = "L0"
    sub_function: str = "none"
    explanation: str = ""
    # The user-facing answer. Several domains answering at once used to leave the two reports side
    # by side; now the Steward writes one reply to the user and keeps the reports as the process.
    answer: str = ""
    sections: list[dict[str, Any]] = Field(default_factory=list)
    note: str = ""  # cross-domain conclusion when several sections answered
    charts: list[dict[str, Any]] = Field(default_factory=list)
    tables: list[dict[str, Any]] = Field(default_factory=list)
    steps: list[dict[str, Any]] = Field(default_factory=list)
    ask: AskPayload | None = None
    memory: dict[str, Any] = Field(default_factory=dict)
    session: dict[str, Any] = Field(default_factory=dict)
    notes: list[str] = Field(default_factory=list)
