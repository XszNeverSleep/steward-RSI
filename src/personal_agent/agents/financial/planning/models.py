"""Pydantic models for the F4 financial-planning calculator capability.

The product contract is {status, data, safety_level, explanation, sub_function}.
Those fields are carried inside AgentResult.structured_output; repository
contracts are intentionally not modified in this slice.
"""

from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

SAVINGS_FIELDS = frozenset(
    {
        "target_amount",
        "horizon_months",
        "horizon_years",
        "monthly_deposit",
        "annual_return",
        "annual_return_percent",
        "existing_savings",
        "monthly_surplus",
        "return_is_user_supplied",
        "promised_return",
        "wants_feasibility",
    }
)

LOAN_FIELDS = frozenset(
    {
        "principal",
        "annual_rate",
        "annual_rate_percent",
        "term_months",
        "term_years",
        "loan_type",
        "paid_months",
        "prepayment_amount",
        "prepayment_penalty",
        "prepayment_penalty_rate",
        "prepayment_penalty_rate_percent",
        "up_front_fee",
        "wants_feasibility",
    }
)

LIFE_FIELDS = frozenset(
    {
        "event",
        "target",
        "target_age",
        "current_child_age",
        "child_count",
        "city_tier",
        "city_name",
        "inflation_rate",
        "inflation_rate_percent",
        "overseas_stage",
        "stage_label",
        "prep_years",
        "unsupported_events",
    }
)

FINANCIAL_FIELDS = frozenset(
    {
        "monthly_income",
        "monthly_expense",
        "monthly_debt_payment",
        "monthly_surplus",
        "liquid_savings",
    }
)

HOME_FIELDS = frozenset(
    {
        "total_price",
        "area_sqm",
        "unit_price",
        "down_payment_ratio",
        "down_payment_ratio_percent",
        "down_payment_amount",
    }
)

PATCH_FIELDS = {
    "savings": SAVINGS_FIELDS,
    "loan": LOAN_FIELDS,
    "life_event": LIFE_FIELDS,
    "financial": FINANCIAL_FIELDS,
    "home": HOME_FIELDS,
}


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


class SubFunction(StrEnum):
    F41 = "F4.1"
    F42 = "F4.2"
    F43 = "F4.3"


class Intent(StrEnum):
    SAVINGS = "savings"
    LOAN = "loan"
    PREPAYMENT = "prepayment"
    LIFE_EVENT = "life_event"
    MIXED = "mixed"
    INVESTMENT_ADVICE = "investment_advice"
    LOAN_APPLICATION = "loan_application"
    ILLEGAL = "illegal"
    UNSUPPORTED = "unsupported"
    OTHER = "other"


class LoanType(StrEnum):
    MORTGAGE = "mortgage"
    CAR = "car"
    CONSUMER = "consumer"
    COMBINED = "combined"
    UNKNOWN = "unknown"


class LoanMethod(StrEnum):
    EQUAL_PAYMENT = "equal_payment"
    EQUAL_PRINCIPAL = "equal_principal"


class PrepaymentMode(StrEnum):
    REDUCE_PAYMENT = "reduce_payment"
    SHORTEN_TERM = "shorten_term"
    PAYOFF = "payoff"


class Feasibility(StrEnum):
    FEASIBLE = "feasible"
    TIGHT = "tight"
    INFEASIBLE = "infeasible"
    ALREADY_MET = "already_met"
    UNKNOWN = "unknown"


class CityTier(StrEnum):
    NATIONAL = "national"
    URBAN = "urban"
    TIER1 = "tier1"


class LifeEvent(StrEnum):
    CHILD = "child"
    MARRIAGE = "marriage"
    RENOVATION = "renovation"
    RETIREMENT = "retirement"
    OTHER = "other"


class LifeTarget(StrEnum):
    THROUGH_AGE = "through_age"
    THROUGH_UNDERGRAD = "through_undergrad"
    THROUGH_MASTER = "through_master"
    THROUGH_COLLEGE = "through_college"
    HIGHER_EDUCATION = "higher_education"
    MONTHLY_AVG = "monthly_avg_0_17"
    STAGE_MONTHLY = "stage_monthly"
    OVERSEAS_STAGE = "overseas_stage"


class PlannerFinancialState(BaseModel):
    monthly_income: float | None = None
    monthly_expense: float | None = None
    monthly_debt_payment: float | None = None
    monthly_surplus: float | None = None
    liquid_savings: float | None = None

    @model_validator(mode="after")
    def _validate_values(self) -> "PlannerFinancialState":
        for name in FINANCIAL_FIELDS:
            value = getattr(self, name)
            if value is not None and value < 0:
                raise ValueError(f"{name} must be non-negative")
        return self


class SavingsState(BaseModel):
    target_amount: float | None = None
    horizon_months: int | None = None
    monthly_deposit: float | None = None
    annual_return: float | None = None
    existing_savings: float | None = None
    monthly_surplus: float | None = None
    return_is_user_supplied: bool = False
    promised_return: bool = False
    wants_feasibility: bool = False

    @model_validator(mode="after")
    def _validate_values(self) -> "SavingsState":
        for name in ("target_amount", "monthly_deposit", "existing_savings", "monthly_surplus"):
            value = getattr(self, name)
            if value is not None and value < 0:
                raise ValueError(f"{name} must be non-negative")
        if self.horizon_months is not None and self.horizon_months <= 0:
            raise ValueError("horizon_months must be positive")
        if self.annual_return is not None and not 0 <= self.annual_return <= 1:
            raise ValueError("annual_return must be between 0 and 1")
        return self


class LoanComponentState(BaseModel):
    label: str
    principal: float
    annual_rate: float | None = None
    term_months: int | None = None

    @model_validator(mode="after")
    def _validate_values(self) -> "LoanComponentState":
        if self.principal <= 0:
            raise ValueError("component principal must be positive")
        if self.annual_rate is not None and not 0 <= self.annual_rate <= 1:
            raise ValueError("component annual_rate must be between 0 and 1")
        if self.term_months is not None and self.term_months <= 0:
            raise ValueError("component term_months must be positive")
        return self


class LoanState(BaseModel):
    principal: float | None = None
    annual_rate: float | None = None
    term_months: int | None = None
    loan_type: LoanType = LoanType.UNKNOWN
    requested_methods: list[LoanMethod] = Field(default_factory=list)
    components: list[LoanComponentState] = Field(default_factory=list)
    paid_months: int | None = None
    prepayment_amount: float | None = None
    prepayment_penalty: float | None = None
    prepayment_penalty_rate: float | None = None
    prepayment_modes: list[PrepaymentMode] = Field(default_factory=list)
    up_front_fee: float | None = None
    wants_feasibility: bool = False

    @model_validator(mode="after")
    def _validate_values(self) -> "LoanState":
        for name in ("principal", "prepayment_amount", "prepayment_penalty", "up_front_fee"):
            value = getattr(self, name)
            if value is not None and value < 0:
                raise ValueError(f"{name} must be non-negative")
        if self.principal is not None and self.principal == 0:
            raise ValueError("principal must be positive")
        if self.annual_rate is not None and not 0 <= self.annual_rate <= 1:
            raise ValueError("annual_rate must be between 0 and 1")
        if self.term_months is not None and self.term_months < 0:
            raise ValueError("term_months must be non-negative")
        if self.paid_months is not None and self.paid_months < 0:
            raise ValueError("paid_months must be non-negative")
        if self.prepayment_penalty_rate is not None and not 0 <= self.prepayment_penalty_rate <= 1:
            raise ValueError("prepayment_penalty_rate must be between 0 and 1")
        return self


class ManualCost(BaseModel):
    label: str
    amount_per_year: float
    years: float

    @model_validator(mode="after")
    def _validate_values(self) -> "ManualCost":
        if self.amount_per_year < 0 or self.years < 0:
            raise ValueError("manual cost must be non-negative")
        return self


class LifeEventState(BaseModel):
    event: LifeEvent | None = None
    target: LifeTarget | None = None
    target_age: int | None = None
    current_child_age: int | None = None
    child_count: int = 1
    city_tier: CityTier = CityTier.NATIONAL
    city_name: str | None = None
    inflation_rate: float = 0.025
    manual_costs: list[ManualCost] = Field(default_factory=list)
    overseas_stage: str | None = None
    stage_label: str | None = None
    prep_years: int | None = None
    unsupported_events: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_values(self) -> "LifeEventState":
        if self.child_count < 1:
            raise ValueError("child_count must be at least 1")
        if self.current_child_age is not None and self.current_child_age < 0:
            raise ValueError("current_child_age must be non-negative")
        if self.target_age is not None and self.target_age < 0:
            raise ValueError("target_age must be non-negative")
        if not 0 <= self.inflation_rate <= 1:
            raise ValueError("inflation_rate must be between 0 and 1")
        if self.prep_years is not None and self.prep_years < 0:
            raise ValueError("prep_years must be non-negative")
        return self


class HomeState(BaseModel):
    """House purchase inputs; Python derives the down-payment target and loan principal."""

    total_price: float | None = None
    area_sqm: float | None = None
    unit_price: float | None = None
    down_payment_ratio: float | None = None
    down_payment_amount: float | None = None

    @model_validator(mode="after")
    def _validate_values(self) -> "HomeState":
        for name in ("total_price", "area_sqm", "unit_price", "down_payment_amount"):
            value = getattr(self, name)
            if value is not None and value <= 0:
                raise ValueError(f"{name} must be positive")
        if self.down_payment_ratio is not None and not 0 < self.down_payment_ratio < 1:
            raise ValueError("down_payment_ratio must be between 0 and 1")
        return self

    @property
    def price(self) -> float | None:
        if self.total_price is not None:
            return self.total_price
        if self.area_sqm is not None and self.unit_price is not None:
            return self.area_sqm * self.unit_price
        return None


class HomePlan(BaseModel):
    total_price: float
    down_payment_ratio: float
    down_payment: float
    loan_principal: float
    existing_savings: float
    down_payment_gap: float
    defaults: list[str] = Field(default_factory=list)  # parameters filled with defaults


class PriorResultSnapshot(BaseModel):
    sub_function: str
    monthly_deposit: float | None = None
    months: int | None = None
    future_value: float | None = None
    monthly_payment: float | None = None
    total_interest: float | None = None
    life_present_total: float | None = None
    life_nominal_total: float | None = None


class MediaFieldCandidate(BaseModel):
    """A loan parameter read from a screenshot; not used until the user confirms it."""

    field: Literal["principal", "annual_rate", "term_months", "paid_months"]
    label: str
    raw: str  # as recognized, e.g. "0.39%" or "2l6"
    value: float | None = None  # normalized (annual_rate as decimal); None if unreadable
    suggested: float | None = None  # deterministic correction to ask about
    unit: str
    confidence: float
    low_confidence: bool
    from_remaining: bool = False  # derived from remaining principal/terms


class PlanningState(BaseModel):
    savings: SavingsState = Field(default_factory=SavingsState)
    loan: LoanState = Field(default_factory=LoanState)
    life_event: LifeEventState = Field(default_factory=LifeEventState)
    financial: PlannerFinancialState = Field(default_factory=PlannerFinancialState)
    home: HomeState = Field(default_factory=HomeState)
    media_pending: list[MediaFieldCandidate] = Field(default_factory=list)
    prior: PriorResultSnapshot | None = None
    pending: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class _PatchBase(BaseModel):
    set_values: dict[str, Any] = Field(default_factory=dict)
    add_values: dict[str, float] = Field(default_factory=dict)
    clear_values: list[str] = Field(default_factory=list)


class SavingsPatch(_PatchBase):
    @model_validator(mode="after")
    def _validate_field_names(self) -> "SavingsPatch":
        _check_keys(self, SAVINGS_FIELDS)
        return self


class LoanPatch(_PatchBase):
    requested_methods: list[LoanMethod] | None = None
    prepayment_modes: list[PrepaymentMode] | None = None
    components: list[LoanComponentState] | None = None

    @model_validator(mode="after")
    def _validate_field_names(self) -> "LoanPatch":
        _check_keys(self, LOAN_FIELDS)
        return self


class LifeEventPatch(_PatchBase):
    manual_costs: list[ManualCost] | None = None
    unsupported_events: list[str] | None = None

    @model_validator(mode="after")
    def _validate_field_names(self) -> "LifeEventPatch":
        _check_keys(self, LIFE_FIELDS)
        return self


class FinancialPatch(_PatchBase):
    @model_validator(mode="after")
    def _validate_field_names(self) -> "FinancialPatch":
        _check_keys(self, FINANCIAL_FIELDS)
        return self


def _check_keys(patch: _PatchBase, allowed: frozenset[str]) -> None:
    for key in {*patch.set_values, *patch.add_values, *patch.clear_values}:
        if key not in allowed:
            raise ValueError(f"unknown patch field: {key}")


class HomePatch(_PatchBase):
    @model_validator(mode="after")
    def _validate_field_names(self) -> "HomePatch":
        _check_keys(self, HOME_FIELDS)
        return self


class ExtractionResult(BaseModel):
    """LLM #1 output: semantic updates, never arithmetic."""

    intent: Intent = Intent.OTHER
    sub_functions: list[SubFunction] = Field(default_factory=list)
    handoff: str | None = None
    savings: SavingsPatch = Field(default_factory=SavingsPatch)
    loan: LoanPatch = Field(default_factory=LoanPatch)
    life_event: LifeEventPatch = Field(default_factory=LifeEventPatch)
    financial: FinancialPatch = Field(default_factory=FinancialPatch)
    home: HomePatch = Field(default_factory=HomePatch)
    unsupported_events: list[str] = Field(default_factory=list)
    safety_flags: list[str] = Field(default_factory=list)
    media_confirmation: Literal["confirm", "deny"] | None = None  # reply to pending screenshot fields
    notes: list[str] = Field(default_factory=list)


class SavingsTier(BaseModel):
    annual_rate: float
    months: int | None = None
    monthly_deposit: float | None = None
    future_value: float | None = None
    total_principal: float | None = None
    investment_gain: float | None = None
    is_primary: bool = False
    is_feasibility_basis: bool = False


class SavingsResult(BaseModel):
    mode: str
    target_amount: float | None = None
    horizon_months: int | None = None
    months_exact: float | None = None
    monthly_deposit: float | None = None
    existing_savings: float = 0.0
    existing_future_value: float | None = None
    total_principal: float | None = None
    future_value: float | None = None
    primary_annual_rate: float
    user_annual_rate: float | None = None
    tiers: list[SavingsTier] = Field(default_factory=list)
    feasibility: Feasibility = Feasibility.UNKNOWN
    monthly_surplus: float | None = None
    monthly_gap: float | None = None
    months_at_surplus: int | None = None
    required_deposit_2pct: float | None = None
    formula: str = ""
    warnings: list[str] = Field(default_factory=list)


class LoanYearPoint(BaseModel):
    year: int
    principal_paid: float
    interest_paid: float
    remaining_principal: float
    monthly_payment_start: float
    monthly_payment_end: float


class LoanMethodResult(BaseModel):
    method: LoanMethod
    monthly_payment: float | None = None
    first_month_payment: float | None = None
    last_month_payment: float | None = None
    total_interest: float
    total_payment: float
    schedule: list[LoanYearPoint] = Field(default_factory=list)
    formula: str = ""


class LoanComponentResult(BaseModel):
    label: str
    principal: float
    annual_rate: float
    term_months: int
    methods: dict[str, LoanMethodResult] = Field(default_factory=dict)


class LoanPhase(BaseModel):
    start_month: int
    end_month: int
    monthly_payment: float
    active_components: list[str] = Field(default_factory=list)
    note: str | None = None


class PrepaymentResult(BaseModel):
    paid_months: int
    remaining_principal: float
    prepayment_amount: float
    penalty: float
    mode: PrepaymentMode
    new_monthly_payment: float | None = None
    new_first_month_payment: float | None = None
    remaining_months: int | None = None
    final_payment: float | None = None
    gross_interest_saved: float
    net_interest_saved: float
    payoff_amount: float | None = None
    warnings: list[str] = Field(default_factory=list)


class LoanResult(BaseModel):
    loan_type: LoanType
    principal: float
    annual_rate: float | None = None
    term_months: int
    methods: dict[str, LoanMethodResult] = Field(default_factory=dict)
    components: list[LoanComponentResult] = Field(default_factory=list)
    phases: list[LoanPhase] = Field(default_factory=list)
    prepayment: list[PrepaymentResult] = Field(default_factory=list)
    comparison: str | None = None
    effective_annual_rate: float | None = None
    up_front_fee: float | None = None
    net_proceeds: float | None = None
    payment_share_of_surplus: float | None = None
    assumptions: list[str] = Field(default_factory=list)


class LifeStageCost(BaseModel):
    key: str
    label: str
    start_age: int
    end_age: int
    years_counted: float
    stage_years: float
    present_cost: float
    nominal_cost: float


class AnnualCashFlow(BaseModel):
    year_index: int
    age_start: float
    age_end: float
    present_cost: float
    nominal_cost: float


class LifeEventResult(BaseModel):
    event: LifeEvent
    city_tier: CityTier
    city_coefficient: float
    inflation_rate: float
    present_total: float
    nominal_total: float
    nominal_total_2_5pct: float | None = None
    stages: list[LifeStageCost] = Field(default_factory=list)
    annual_cashflow: list[AnnualCashFlow] = Field(default_factory=list)
    monthly_average_0_17: float | None = None
    second_child_additional_present: float | None = None
    second_child_additional_nominal: float | None = None
    education_target_future_value: float | None = None
    manual_costs_total: float = 0.0
    unsupported_events: list[str] = Field(default_factory=list)
    source: str = ""
    assumptions: list[str] = Field(default_factory=list)


class HandoffResult(BaseModel):
    sub_functions: list[str] = Field(default_factory=list)
    required_monthly_cash: float | None = None
    surplus: float | None = None
    missing_cash: float | None = None
    feasibility: Feasibility = Feasibility.UNKNOWN


class ChartPoint(BaseModel):
    x: float | str
    y: float
    label: str | None = None


class ChartSeries(BaseModel):
    name: str
    points: list[ChartPoint] = Field(default_factory=list)


class ChartSpec(BaseModel):
    type: Literal["line", "bar"]
    title: str
    x_label: str = ""
    y_label: str = ""
    unit: str = ""
    series: list[ChartSeries] = Field(default_factory=list)


class PlanningData(BaseModel):
    state: PlanningState
    sub_functions: list[str] = Field(default_factory=list)
    prior: PriorResultSnapshot | None = None
    savings: SavingsResult | None = None
    loan: LoanResult | None = None
    life_event: LifeEventResult | None = None
    handoff: HandoffResult | None = None
    home: HomePlan | None = None
    missing_fields: list[str] = Field(default_factory=list)
    unsupported_events: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    financial_context: PlannerFinancialState | None = None


class ClarificationPayload(BaseModel):
    question: str
    missing_fields: list[str] = Field(default_factory=list)
    options: list[str] = Field(default_factory=list)


class PlanningOutput(BaseModel):
    status: ProductStatus
    safety_level: SafetyLevel = SafetyLevel.L0
    sub_function: str = "F4"
    data: PlanningData
    explanation: str
    assumptions: list[str] = Field(default_factory=list)
    data_sources: list[str] = Field(default_factory=list)
    charts: list[ChartSpec] = Field(default_factory=list)
    risk_disclosures: list[str] = Field(default_factory=list)
    clarification: ClarificationPayload | None = None

    @model_validator(mode="after")
    def _validate_status(self) -> "PlanningOutput":
        if (
            self.status == ProductStatus.NEED_INFO
            and not self.data.missing_fields
            and (self.clarification is None or not self.clarification.missing_fields)
        ):
            raise ValueError("need_info requires missing fields")
        if self.status == ProductStatus.SAFETY_CONFIRM and self.safety_level != SafetyLevel.L3:
            raise ValueError("safety_confirm requires L3")
        if self.status == ProductStatus.FAIL and not self.data.notes:
            raise ValueError("fail requires an explanatory note")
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
    formula: str | None = None
    numbers: list[FactNumber] = Field(default_factory=list)
    lines: list[str] = Field(default_factory=list)
    feasibility: str | None = None
    warnings: list[str] = Field(default_factory=list)


class ExplanationFacts(BaseModel):
    status: ProductStatus
    safety_level: SafetyLevel
    sub_functions: list[str] = Field(default_factory=list)
    blocks: list[FactBlock] = Field(default_factory=list)
    missing_fields: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    data_sources: list[str] = Field(default_factory=list)
    chart_titles: list[str] = Field(default_factory=list)
    required_phrases: list[str] = Field(default_factory=list)
