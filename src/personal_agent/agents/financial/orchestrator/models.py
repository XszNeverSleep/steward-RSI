"""Orchestrator models: todo list, step records, LLM decisions, state and output."""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from personal_agent.agents.financial.questions import QuestionSpec

MAX_TODOS = 6
MAX_QUESTIONS = 3
# Financial slots the clarify step may fill from the user's own words.
PROFILE_FIELDS = (
    "monthly_income",
    "monthly_expense",
    "monthly_surplus",
    "monthly_debt_payment",
    "liquid_savings",
    "total_assets",
    "total_debt",
)


class ProductStatus(StrEnum):
    SUCCESS = "success"
    NEED_INFO = "need_info"
    SAFETY_CONFIRM = "safety_confirm"
    FAIL = "fail"


SAFETY_ORDER = ("L0", "L1", "L2", "L3")


class TodoStatus(StrEnum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    DONE = "done"
    PARTIAL = "partial"  # need_info, but later steps continued with the partial result
    FAILED = "failed"
    BLOCKED = "blocked"  # waiting for the user (need_info)
    STOPPED = "stopped"  # safety gate fired on this step
    SKIPPED = "skipped"


class CommittedMonthly(BaseModel):
    """A recurring monthly commitment not already inside monthly_expense."""

    label: str = Field(min_length=1, max_length=40)
    amount: float = Field(gt=0, allow_inf_nan=False)


class BudgetTaskInputs(BaseModel):
    fixed_total: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    savings_amount: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    savings_percent: float | None = Field(default=None, ge=0, le=100, allow_inf_nan=False)
    savings_tolerance_percent: float | None = Field(default=None, ge=0, le=100, allow_inf_nan=False)
    # Money already committed every month (an index-fund plan, rent paid outside the ledger,
    # a premium): it cannot go to the new expense, so affordability is judged after it.
    committed_monthly: list[CommittedMonthly] = Field(default_factory=list)
    # Monthly deposits a plan already requires (F4's education fund): F3 earmarks them in savings.
    savings_goals: list[CommittedMonthly] = Field(default_factory=list)


class TodoDraft(BaseModel):
    capability: str
    goal: str = Field(min_length=1)
    ledger_access: Literal["read_only", "write"] = "read_only"
    core: bool = False  # directly answers the user's question; unresolved need_info here blocks the run

    @field_validator("capability", mode="before")
    @classmethod
    def _upper(cls, value: Any) -> Any:
        return value.strip().upper() if isinstance(value, str) else value


class Todo(TodoDraft):
    id: int
    status: TodoStatus = TodoStatus.PENDING


class PlanDecision(BaseModel):
    mode: Literal["new", "resume", "direct_reply", "clarify"] = "new"
    reply_kind: Literal["chitchat", "out_of_scope"] | None = None
    todos: list[TodoDraft] = Field(default_factory=list)
    questions: list[str] = Field(default_factory=list)  # clarify: everything to ask, at once
    question_fields: list[str | None] = Field(default_factory=list)  # aligned with questions
    profile: dict[str, Any] = Field(default_factory=dict)  # financial numbers the user already gave
    budget_inputs: BudgetTaskInputs = Field(default_factory=BudgetTaskInputs)
    resume_answers: dict[int, str] = Field(default_factory=dict)  # unfinished todo id -> relevant answer only
    missing_fields: list[str] = Field(default_factory=list)  # clarify: PROFILE_FIELDS keys still missing

    @model_validator(mode="after")
    def _check(self) -> PlanDecision:
        if self.mode == "new" and not 1 <= len(self.todos) <= MAX_TODOS:
            raise ValueError(f"new plan needs 1..{MAX_TODOS} todos")
        if self.todos and not any(t.core for t in self.todos):
            self.todos[-1].core = True
        if self.mode == "direct_reply" and self.reply_kind is None:
            self.reply_kind = "out_of_scope"
        if self.mode == "clarify":
            if not 1 <= len(self.questions) <= MAX_QUESTIONS:
                raise ValueError(f"clarify needs 1..{MAX_QUESTIONS} questions")
            if self.question_fields and len(self.question_fields) != len(self.questions):
                raise ValueError("question_fields must line up with questions")
            if self.todos:
                raise ValueError("clarify must not include todos; plan after the answers arrive")
        elif self.questions:
            raise ValueError("questions are only allowed in clarify mode")
        self.profile = clean_profile(self.profile)
        self.missing_fields = [f for f in dict.fromkeys(self.missing_fields) if f in PROFILE_FIELDS]
        self.question_fields = [
            f if f in (*PROFILE_FIELDS, "budget_fixed_total", "budget_savings_amount", "budget_savings_percent")
            else None for f in self.question_fields
        ]
        if self.mode != "clarify":
            self.missing_fields = []
            self.question_fields = []
        return self


def clean_profile(profile: dict[str, Any]) -> dict[str, float]:
    cleaned: dict[str, float] = {}
    for key, value in profile.items():
        if key not in PROFILE_FIELDS or isinstance(value, bool):
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if number >= 0:
            cleaned[key] = number
    return cleaned


class ReflectDecision(BaseModel):
    decision: Literal["continue", "revise", "finish"]
    todos: list[TodoDraft] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check(self) -> ReflectDecision:
        if len(self.todos) > MAX_TODOS:
            raise ValueError("too many todos")
        return self


class StepRecord(BaseModel):
    todo_id: int
    capability: str
    capability_id: str
    status: ProductStatus
    safety_level: str = "L0"
    sub_function: str | None = None
    signals: list[str] = Field(default_factory=list)
    issue: str | None = None
    explanation: str = ""
    data: dict[str, Any] = Field(default_factory=dict)
    clarification: dict[str, Any] | None = None


class OrchestratorState(BaseModel):
    """Round-tripped via constraints["orchestrator_state"]."""

    todos: list[Todo] = Field(default_factory=list)
    context: dict[str, Any] = Field(default_factory=dict)  # constraint blackboard shared by capabilities
    pending_request: str | None = None  # original question waiting for the user's answers
    clarify_rounds: int = 0
    question_routes: dict[str, dict[str, Any]] = Field(default_factory=dict)
    pending_steps: list[StepRecord] = Field(default_factory=list)

    @property
    def blocked(self) -> Todo | None:
        return next((t for t in self.todos if t.status == TodoStatus.BLOCKED), None)


class ClarificationPayload(BaseModel):
    question: str
    missing_fields: list[str] = Field(default_factory=list)
    options: list[str] = Field(default_factory=list)
    questions: list[QuestionSpec] = Field(default_factory=list)


class OrchestratorData(BaseModel):
    todos: list[Todo] = Field(default_factory=list)
    steps: list[StepRecord] = Field(default_factory=list)
    charts: list[dict[str, Any]] = Field(default_factory=list)  # hoisted from steps for the front end
    tables: list[dict[str, Any]] = Field(default_factory=list)  # hoisted tabular results for the front end
    reply_kind: str | None = None
    state: OrchestratorState = Field(default_factory=OrchestratorState)
    notes: list[str] = Field(default_factory=list)


class OrchestratorOutput(BaseModel):
    status: ProductStatus
    safety_level: str
    sub_function: str
    data: OrchestratorData
    explanation: str
    clarification: ClarificationPayload | None = None


def max_safety(levels: list[str]) -> str:
    known = [lvl for lvl in levels if lvl in SAFETY_ORDER]
    return max(known, key=SAFETY_ORDER.index) if known else "L0"
