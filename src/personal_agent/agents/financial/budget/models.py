"""Pydantic models for the F3 budget capability.

The product contract {status, data, safety_level, explanation, sub_function}
is carried inside AgentResult.structured_output.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator


class ProductStatus(StrEnum):
    SUCCESS = "success"
    NEED_INFO = "need_info"
    SAFETY_CONFIRM = "safety_confirm"
    FAIL = "fail"


class SafetyLevel(StrEnum):
    L1 = "L1"
    L3 = "L3"


class Method(StrEnum):
    RULE = "50_30_20"
    PAY_FIRST = "pay_first"
    HISTORY = "history"


class FixedKind(StrEnum):
    RENT = "rent"
    MORTGAGE = "mortgage"
    LOAN = "loan"
    FAMILY = "family"
    OTHER = "other"


HOUSING_KINDS = (FixedKind.RENT, FixedKind.MORTGAGE)
REPAYMENT_KINDS = (FixedKind.MORTGAGE, FixedKind.LOAN)


class FixedItem(BaseModel):
    label: str
    amount: float = Field(gt=0)
    kind: FixedKind = FixedKind.OTHER

    @field_validator("kind", mode="before")
    @classmethod
    def _coerce_kind(cls, value):
        return value if value in FixedKind._value2member_map_ else FixedKind.OTHER


class SavingsGoal(BaseModel):
    """Money earmarked inside the savings line every month (e.g. an education fund from F4)."""

    label: str = Field(min_length=1)
    amount: float = Field(gt=0)


class BudgetInputs(BaseModel):
    income: float | None = Field(default=None, gt=0)
    income_irregular: bool = False
    fixed_items: list[FixedItem] = Field(default_factory=list)
    fixed_total: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    savings_amount: float | None = Field(default=None, ge=0)
    savings_percent: float | None = Field(default=None, ge=0, le=100)
    method: Method = Method.RULE
    history_complete: bool = False
    category_overrides: dict[str, float] = Field(default_factory=dict)  # history mode, e.g. rent going up
    investment_amount: float | None = Field(default=None, gt=0)
    savings_goals: list[SavingsGoal] = Field(default_factory=list)


class BudgetLine(BaseModel):
    label: str
    amount: float
    reference: float | None = None  # history amount the line was derived from


class BudgetGroup(BaseModel):
    key: Literal["savings", "needs", "wants", "disposable"]
    label: str
    amount: float
    percent: float
    items: list[BudgetLine] = Field(default_factory=list)


class GroupDiff(BaseModel):
    key: str
    label: str
    previous: float
    current: float
    diff: float


class HistoryBasis(BaseModel):
    month: str
    income: float
    spending: float
    surplus: float
    surplus_percent: float
    categories: list[BudgetLine]
    compressible: list[str] = Field(default_factory=list)


class Budget(BaseModel):
    method: Method
    income: float
    groups: list[BudgetGroup] = Field(default_factory=list)
    fixed_total: float = 0.0
    deficit: float | None = None  # fixed spending above income: no balanced budget
    warnings: list[str] = Field(default_factory=list)
    history: HistoryBasis | None = None
    diffs: list[GroupDiff] = Field(default_factory=list)

    def group(self, key: str) -> BudgetGroup | None:
        return next((g for g in self.groups if g.key == key), None)


class BudgetState(BaseModel):
    """Round-tripped via constraints["budget_state"]."""

    inputs: BudgetInputs = Field(default_factory=BudgetInputs)
    last_budget: Budget | None = None


class Intent(StrEnum):
    BUDGET = "budget"
    ADJUST = "adjust"
    OTHER = "other"


class ExtractionResult(BaseModel):
    """LLM #1 output: semantic fields only, never arithmetic."""

    intent: Intent = Intent.OTHER
    income: float | None = None
    income_irregular: bool = False
    fixed_total: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    fixed_items: list[FixedItem] = Field(default_factory=list)
    remove_fixed: list[str] = Field(default_factory=list)
    savings_amount: float | None = None
    savings_percent: float | None = None
    method: Method | None = None
    use_history: bool = False
    history_complete: bool | None = None
    category_overrides: dict[str, float] = Field(default_factory=dict)
    investment_amount: float | None = None
    savings_goals: list[SavingsGoal] = Field(default_factory=list)  # only from caller handoff
    safety_flags: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)

    @field_validator("fixed_items", mode="before")
    @classmethod
    def _drop_bad_items(cls, value):
        if not isinstance(value, list):
            return []
        return [v for v in value if isinstance(v, dict) and isinstance(v.get("amount"), int | float) and v["amount"] > 0]

    @field_validator("safety_flags", mode="before")
    @classmethod
    def _coerce_flags(cls, value):
        return [str(v) for v in value] if isinstance(value, list) else []


class BudgetData(BaseModel):
    state: BudgetState
    budget: Budget | None = None
    current_savings_rate: float | None = None  # percent, from F2 context
    missing_fields: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class ClarificationPayload(BaseModel):
    question: str
    missing_fields: list[str] = Field(default_factory=list)
    options: list[str] = Field(default_factory=list)


class BudgetOutput(BaseModel):
    status: ProductStatus
    safety_level: SafetyLevel
    sub_function: str = "F3"
    data: BudgetData
    explanation: str
    clarification: ClarificationPayload | None = None

    @model_validator(mode="after")
    def _validate_status(self) -> BudgetOutput:
        if self.status == ProductStatus.NEED_INFO and not self.data.missing_fields:
            raise ValueError("need_info requires missing fields")
        if self.status == ProductStatus.SAFETY_CONFIRM and self.safety_level != SafetyLevel.L3:
            raise ValueError("safety_confirm requires L3")
        budget = self.data.budget
        if budget is not None and budget.deficit is None:
            total = round(sum(g.amount for g in budget.groups), 2)
            if abs(total - budget.income) > 0.005:
                raise ValueError("budget groups must add up to income")
            if any(g.amount < 0 or any(i.amount < 0 for i in g.items) for g in budget.groups):
                raise ValueError("budget lines must be non-negative")
        return self


class FactNumber(BaseModel):
    key: str
    label: str
    value: float
    unit: str
    display: str
    must_mention: bool = True


class FactBlock(BaseModel):
    key: str
    title: str
    numbers: list[FactNumber] = Field(default_factory=list)
    lines: list[str] = Field(default_factory=list)


class ExplanationFacts(BaseModel):
    status: ProductStatus
    safety_level: SafetyLevel
    blocks: list[FactBlock] = Field(default_factory=list)
    missing_fields: list[str] = Field(default_factory=list)
    required_phrases: list[str] = Field(default_factory=list)
