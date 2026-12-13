"""Pydantic models for the F2 financial-health diagnosis capability.

The product contract is {status, data, safety_level, explanation, sub_function}.
Those fields are carried inside AgentResult.structured_output; the repository
contracts are intentionally not modified in this slice.
"""

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field, model_validator

STATE_NUMERIC_FIELDS = frozenset(
    {
        "monthly_income",
        "monthly_income_min",
        "monthly_income_max",
        "annual_income",
        "year_end_bonus",
        "monthly_expense",
        "monthly_surplus",
        "liquid_savings",
        "monthly_debt_payment",
        "total_assets",
        "total_debt",
    }
)


class Intent(StrEnum):
    DIAGNOSE = "diagnose"
    DATA_UPDATE = "data_update"
    FOLLOWUP_CALC = "followup_calc"
    INVESTMENT_ADVICE = "investment_advice"
    TRADE_EXECUTION = "trade_execution"
    OTHER = "other"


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


class Rating(StrEnum):
    HEALTHY = "healthy"
    WATCH = "watch"
    RISK = "risk"
    NA = "na"


class FinancialState(BaseModel):
    """Known values from the user. None means unknown, not zero."""

    monthly_income: float | None = None
    monthly_income_min: float | None = None
    monthly_income_max: float | None = None
    annual_income: float | None = None
    year_end_bonus: float | None = None
    monthly_expense: float | None = None
    monthly_surplus: float | None = None  # user-stated monthly remainder; derives expense if missing
    liquid_savings: float | None = None
    monthly_debt_payment: float | None = None
    total_assets: float | None = None
    total_debt: float | None = None
    pending_diagnosis: bool = False

    @model_validator(mode="after")
    def _validate_values(self) -> "FinancialState":
        for name in STATE_NUMERIC_FIELDS:
            value = getattr(self, name)
            if value is not None and value < 0:
                raise ValueError(f"{name} must be non-negative")
        if (self.monthly_income_min is None) != (self.monthly_income_max is None):
            raise ValueError("income range requires both min and max")
        if (
            self.monthly_income_min is not None
            and self.monthly_income_max is not None
            and self.monthly_income_min > self.monthly_income_max
        ):
            raise ValueError("income range min must be <= max")
        if (
            self.year_end_bonus is not None
            and self.annual_income is not None
            and self.year_end_bonus > self.annual_income
        ):
            raise ValueError("year_end_bonus must be <= annual_income")
        return self


class IncomeRange(BaseModel):
    min: float
    max: float

    @model_validator(mode="after")
    def _validate_order(self) -> "IncomeRange":
        if self.min < 0 or self.max < 0:
            raise ValueError("income range must be non-negative")
        if self.min > self.max:
            raise ValueError("income range min must be <= max")
        return self


class ExtractionResult(BaseModel):
    """LLM #1 output: semantic updates, never arithmetic."""

    intent: Intent = Intent.OTHER
    set_values: dict[str, float] = Field(default_factory=dict)
    add_values: dict[str, float] = Field(default_factory=dict)
    clear_values: list[str] = Field(default_factory=list)
    income_range: IncomeRange | None = None
    no_debt: bool | None = None
    notes: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_field_names(self) -> "ExtractionResult":
        for key in {*self.set_values, *self.add_values, *self.clear_values}:
            if key not in STATE_NUMERIC_FIELDS:
                raise ValueError(f"unknown state field: {key}")
        return self


class Metric(BaseModel):
    key: str
    label: str
    value: float | None = None
    value_range: list[float] | None = None
    unit: Literal["percent", "months"]
    rating: Rating
    threshold: str
    reason: str | None = None


class ChartAxis(BaseModel):
    key: str
    label: str
    value: float | None
    unit: str
    rating: Rating


class ChartSpec(BaseModel):
    type: Literal["radar"] = "radar"
    title: str = "财务健康雷达图"
    axes: list[ChartAxis] = Field(default_factory=list)


class DiagnosisData(BaseModel):
    state: FinancialState
    metrics: dict[str, Metric] = Field(default_factory=dict)
    missing_fields: list[str] = Field(default_factory=list)
    short_board: list[str] = Field(default_factory=list)
    income_basis: str | None = None
    notes: list[str] = Field(default_factory=list)


class ClarificationPayload(BaseModel):
    question: str
    missing_fields: list[str] = Field(default_factory=list)
    options: list[str] = Field(default_factory=list)


class DiagnosisOutput(BaseModel):
    status: ProductStatus
    safety_level: SafetyLevel = SafetyLevel.L0
    sub_function: str = "F2"
    data: DiagnosisData
    explanation: str
    assumptions: list[str] = Field(default_factory=list)
    data_sources: list[str] = Field(default_factory=list)
    charts: list[ChartSpec] = Field(default_factory=list)
    risk_disclosures: list[str] = Field(default_factory=list)
    clarification: ClarificationPayload | None = None


class MetricFact(BaseModel):
    key: str
    label: str
    value: float | None
    value_range: list[float] | None = None
    unit: str
    rating: str
    threshold: str
    reason: str | None = None


class ExplanationFacts(BaseModel):
    """Facts passed to LLM #2. All arithmetic is already done."""

    status: ProductStatus
    safety_level: SafetyLevel
    intent: Intent
    metrics: list[MetricFact] = Field(default_factory=list)
    missing_fields: list[str] = Field(default_factory=list)
    short_board: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    has_chart: bool = True
