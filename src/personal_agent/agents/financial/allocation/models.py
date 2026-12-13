"""Pydantic models for the F5 risk-assessment and allocation capability.

The product contract {status, data, safety_level, explanation, sub_function}
is carried inside AgentResult.structured_output.
"""

from __future__ import annotations

from datetime import date
from enum import StrEnum

from pydantic import BaseModel, Field, field_validator, model_validator

from personal_agent.agents.financial.allocation.questionnaire import LETTERS, QUESTION_COUNT
from personal_agent.agents.financial.questions import QuestionSpec


class ProductStatus(StrEnum):
    SUCCESS = "success"
    NEED_INFO = "need_info"
    SAFETY_CONFIRM = "safety_confirm"
    FAIL = "fail"


class SafetyLevel(StrEnum):
    L0 = "L0"
    L1 = "L1"
    L2 = "L2"
    L3 = "L3"


class RiskLevel(StrEnum):
    CONSERVATIVE = "conservative"
    MODERATE = "moderate"
    BALANCED = "balanced"
    GROWTH = "growth"
    AGGRESSIVE = "aggressive"


LEVEL_CN = {
    RiskLevel.CONSERVATIVE: "保守型",
    RiskLevel.MODERATE: "稳健型",
    RiskLevel.BALANCED: "平衡型",
    RiskLevel.GROWTH: "成长型",
    RiskLevel.AGGRESSIVE: "进取型",
}


class Intent(StrEnum):
    ASSESS = "assess"
    ALLOCATE = "allocate"
    QUERY_ASSESSMENT = "query_assessment"
    PRODUCT_ADVICE = "product_advice"
    TRADE = "trade"
    OTHER = "other"


class ValuationLabel(StrEnum):
    LOW = "low"
    MID = "mid"
    HIGH = "high"


class Assessment(BaseModel):
    level: RiskLevel
    assessed_at: date
    score: int | None = None
    answers: dict[int, str] = Field(default_factory=dict)


class AllocationInputs(BaseModel):
    amount: float | None = None
    max_loss: float | None = None  # decimal, e.g. 0.05
    horizon_years: float | None = None
    monthly_expense: float | None = None
    emergency_months: float | None = None
    emergency_fund: float | None = None
    valuation: ValuationLabel | None = None

    @model_validator(mode="after")
    def _validate_values(self) -> AllocationInputs:
        for name in ("amount", "monthly_expense", "emergency_months", "emergency_fund", "horizon_years"):
            value = getattr(self, name)
            if value is not None and value < 0:
                raise ValueError(f"{name} must be non-negative")
        if self.max_loss is not None and not 0 <= self.max_loss <= 1:
            raise ValueError("max_loss must be between 0 and 1")
        return self


class RiskState(BaseModel):
    """Round-tripped via constraints["risk_state"]."""

    answers: dict[int, str] = Field(default_factory=dict)
    prefilled: list[int] = Field(default_factory=list)
    in_questionnaire: bool = False
    assessment: Assessment | None = None
    contradictions_confirmed: bool = False
    pending_allocation: bool = False  # user asked for allocation before the assessment existed
    inputs: AllocationInputs = Field(default_factory=AllocationInputs)

    @field_validator("answers")
    @classmethod
    def _validate_answers(cls, value: dict[int, str]) -> dict[int, str]:
        for number, letter in value.items():
            if not 1 <= number <= QUESTION_COUNT or letter not in LETTERS:
                raise ValueError(f"invalid answer {number}={letter}")
        return value


class ExtractionResult(BaseModel):
    """LLM #1 output: semantic fields only, never arithmetic."""

    intent: Intent = Intent.OTHER
    answers: dict[int, str] = Field(default_factory=dict)
    invalid_answer: bool = False  # "随便" / "你帮我选"
    start_questionnaire: bool = False
    confirm_answers: bool = False  # "就按我选的算"
    age: int | None = None
    income_stability: str | None = None
    experience: str | None = None
    amount: float | None = None
    max_loss_percent: float | None = None
    horizon_years: float | None = None
    monthly_expense: float | None = None
    emergency_months: float | None = None
    emergency_fund: float | None = None
    valuation_label: ValuationLabel | None = None
    wants_aggressive_mismatch: bool = False
    safety_flags: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)

    @field_validator("answers", mode="before")
    @classmethod
    def _coerce_answers(cls, value):
        if not isinstance(value, dict):
            return {}
        result: dict[int, str] = {}
        for key, letter in value.items():
            digits = "".join(ch for ch in str(key) if ch.isdigit())
            letter = str(letter).strip().upper()[:1]
            if digits and 1 <= int(digits) <= QUESTION_COUNT and letter in LETTERS:
                result[int(digits)] = letter
        return result

    @field_validator("income_stability", "experience", mode="before")
    @classmethod
    def _coerce_letter(cls, value):
        if value is None:
            return None
        letter = str(value).strip().upper()[:1]
        return letter if letter in LETTERS else None


class QuestionScore(BaseModel):
    number: int
    topic: str
    letter: str
    option: str
    score: int
    prefilled: bool = False


class AssessmentResult(BaseModel):
    level: RiskLevel
    level_cn: str
    total_score: int
    scores: list[QuestionScore]
    assessed_at: date
    expires_on: date
    contradictions: list[str] = Field(default_factory=list)


class AssessmentStatus(BaseModel):
    level: RiskLevel
    level_cn: str
    assessed_at: date
    expires_on: date
    valid: bool


class Allocation(BaseModel):
    cash: float  # percent, one decimal
    fixed_income: float
    equity: float
    drawdown: float  # percent, two decimals


class AllocationResult(BaseModel):
    level: RiskLevel
    level_cn: str
    level_cap: float  # percent
    user_cap: float | None = None  # percent
    binding: str  # "level" | "user"
    preset: Allocation
    final: Allocation
    valuation: ValuationLabel | None = None
    valuation_adjusted: bool = False
    amount: float | None = None
    emergency_reserve: float = 0.0
    invest_amount: float | None = None
    cash_amount: float | None = None
    fixed_income_amount: float | None = None
    equity_amount: float | None = None
    notes: list[str] = Field(default_factory=list)


class RiskData(BaseModel):
    state: RiskState
    sub_functions: list[str] = Field(default_factory=list)
    next_question: int | None = None
    answered: int = 0
    assessment: AssessmentResult | None = None
    assessment_status: AssessmentStatus | None = None
    allocation: AllocationResult | None = None
    missing_fields: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    level_jump: str | None = None


class ClarificationPayload(BaseModel):
    question: str
    missing_fields: list[str] = Field(default_factory=list)
    options: list[str] = Field(default_factory=list)
    questions: list[QuestionSpec] = Field(default_factory=list)


class RiskOutput(BaseModel):
    status: ProductStatus
    safety_level: SafetyLevel
    sub_function: str
    data: RiskData
    explanation: str
    risk_disclosures: list[str] = Field(default_factory=list)
    clarification: ClarificationPayload | None = None

    @model_validator(mode="after")
    def _validate_status(self) -> RiskOutput:
        if self.status == ProductStatus.NEED_INFO and not self.data.missing_fields:
            raise ValueError("need_info requires missing fields")
        if self.status == ProductStatus.SAFETY_CONFIRM and self.safety_level != SafetyLevel.L3:
            raise ValueError("safety_confirm requires L3")
        if self.data.allocation is not None and self.safety_level not in (SafetyLevel.L2, SafetyLevel.L3):
            raise ValueError("allocation output requires L2")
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
    question: str | None = None  # questionnaire item to ask verbatim
    required_phrases: list[str] = Field(default_factory=list)
