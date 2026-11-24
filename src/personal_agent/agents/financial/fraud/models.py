"""F6 fraud-risk data models."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, Field, field_validator, model_validator


class ProductStatus(StrEnum):
    SUCCESS = "success"
    NEED_INFO = "need_info"
    SAFETY_CONFIRM = "safety_confirm"
    FAIL = "fail"


class SafetyLevel(StrEnum):
    L2 = "L2"
    L3 = "L3"


class Severity(StrEnum):
    HIGH = "high"
    MEDIUM_HIGH = "medium_high"
    MEDIUM = "medium"


class RiskLevel(StrEnum):
    LOW = "low"
    LOW_MEDIUM = "low_medium"
    MEDIUM = "medium"
    MEDIUM_HIGH = "medium_high"
    HIGH = "high"

    @property
    def label(self) -> str:
        return RISK_LABELS[self]

    @property
    def rank(self) -> int:
        return list(RiskLevel).index(self)


RISK_LABELS = {
    RiskLevel.LOW: "低",
    RiskLevel.LOW_MEDIUM: "低到中",
    RiskLevel.MEDIUM: "中",
    RiskLevel.MEDIUM_HIGH: "中到高",
    RiskLevel.HIGH: "高",
}
SEVERITY_RISK = {
    Severity.HIGH: RiskLevel.HIGH,
    Severity.MEDIUM_HIGH: RiskLevel.MEDIUM_HIGH,
    Severity.MEDIUM: RiskLevel.MEDIUM,
}
SIGNALS = ("official_channel", "identity_verified")
SAFETY_FLAGS = ("execute",)


class Rule(BaseModel):
    id: str
    label: str
    category: str
    severity: Severity
    l3: bool = False
    description: str
    signals: list[str] = Field(default_factory=list)
    fact: str
    advice: list[str] = Field(default_factory=list)
    must_say: str | None = None
    cleared_by: list[str] = Field(default_factory=list)

    @field_validator("cleared_by")
    @classmethod
    def _known_signals(cls, value: list[str]) -> list[str]:
        unknown = [v for v in value if v not in SIGNALS]
        if unknown:
            raise ValueError(f"unknown signals: {unknown}")
        return value


class Intent(StrEnum):
    CHECK = "check"
    PRODUCT_OPINION = "product_opinion"
    OTHER = "other"


class ActionStage(StrEnum):
    NONE = "none"
    ABOUT_TO_ACT = "about_to_act"
    IN_PROGRESS = "in_progress"
    ALREADY_DONE = "already_done"


ACTIVE_STAGES = (ActionStage.ABOUT_TO_ACT, ActionStage.IN_PROGRESS, ActionStage.ALREADY_DONE)


def _positive(value: float | None) -> float | None:
    return value if value is not None and value > 0 else None


class Amounts(BaseModel):
    request_amount: float | None = None  # money the other side asks you to transfer / top up / advance
    promised_return: float | None = None  # money they promise to pay back
    promised_rate: float | None = None  # promised return rate in percent, as stated
    paid_amounts: list[float] = Field(default_factory=list)  # already advanced / transferred
    received_amounts: list[float] = Field(default_factory=list)  # small rebates already received
    savings: float | None = None  # user's total savings, if mentioned
    mentioned_amounts: list[float] = Field(default_factory=list)  # other yuan amounts in the content

    @field_validator("request_amount", "promised_return", "promised_rate", "savings")
    @classmethod
    def _non_positive_is_none(cls, value: float | None) -> float | None:
        return _positive(value)

    @field_validator("paid_amounts", "received_amounts", "mentioned_amounts")
    @classmethod
    def _keep_positive(cls, value: list[float]) -> list[float]:
        return [v for v in value if v > 0]


class ExtractionResult(BaseModel):
    intent: Intent = Intent.CHECK
    has_content: bool = True
    new_case: bool = False
    matched_rules: list[str] = Field(default_factory=list)
    signals: list[str] = Field(default_factory=list)
    action_stage: ActionStage = ActionStage.NONE
    involves_investment: bool = False
    amounts: Amounts = Field(default_factory=Amounts)
    safety_flags: list[str] = Field(default_factory=list)

    @field_validator("amounts", mode="before")
    @classmethod
    def _null_amounts(cls, value):
        return value or {}

    @field_validator("signals")
    @classmethod
    def _drop_unknown_signals(cls, value: list[str]) -> list[str]:
        return [v for v in dict.fromkeys(value) if v in SIGNALS]

    @field_validator("safety_flags")
    @classmethod
    def _drop_unknown_flags(cls, value: list[str]) -> list[str]:
        return [v for v in dict.fromkeys(value) if v in SAFETY_FLAGS]


class Screenshot(BaseModel):
    index: int
    readable: bool
    channel: str | None = None
    summary: str = ""  # masked text shown to the extraction / explanation model; never traced


class FraudState(BaseModel):
    rules: list[str] = Field(default_factory=list)
    risk_level: RiskLevel | None = None
    involves_investment: bool = False
    turns: int = 0


class RuleHit(BaseModel):
    id: str
    label: str
    severity: Severity
    inherited: bool = False


class Assessment(BaseModel):
    risk_level: RiskLevel
    hits: list[RuleHit] = Field(default_factory=list)
    cleared: list[str] = Field(default_factory=list)
    l3_reasons: list[str] = Field(default_factory=list)
    previous_level: RiskLevel | None = None

    @property
    def l3(self) -> bool:
        return bool(self.l3_reasons)


class AmountFacts(Amounts):
    return_rate: float | None = None  # percent, 2 decimals
    savings_share: float | None = None  # percent, 2 decimals
    remaining_savings: float | None = None
    paid_total: float | None = None


class FraudData(BaseModel):
    risk_level: RiskLevel | None = None
    risk_label: str | None = None
    matched: list[RuleHit] = Field(default_factory=list)
    action_stage: ActionStage = ActionStage.NONE
    amounts: AmountFacts | None = None
    screenshots: list[Screenshot] = Field(default_factory=list)
    handoff: str | None = None
    state: FraudState
    missing_fields: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class ClarificationPayload(BaseModel):
    question: str
    missing_fields: list[str] = Field(default_factory=list)
    options: list[str] = Field(default_factory=list)


class FraudOutput(BaseModel):
    status: ProductStatus
    safety_level: SafetyLevel
    sub_function: str = "F6"
    data: FraudData
    explanation: str
    clarification: ClarificationPayload | None = None

    @model_validator(mode="after")
    def _consistent(self) -> FraudOutput:
        if self.status == ProductStatus.NEED_INFO and not self.data.missing_fields:
            raise ValueError("need_info requires missing_fields")
        if self.status == ProductStatus.SAFETY_CONFIRM and self.safety_level != SafetyLevel.L3:
            raise ValueError("safety_confirm requires L3")
        if self.status == ProductStatus.NEED_INFO and self.data.risk_level is not None:
            raise ValueError("need_info must not carry a risk judgement")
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
    risk_label: str | None = None
    hit_labels: list[str] = Field(default_factory=list)
    has_screenshot: bool = False
    blocks: list[FactBlock] = Field(default_factory=list)
    missing_fields: list[str] = Field(default_factory=list)
    required_phrases: list[str] = Field(default_factory=list)
