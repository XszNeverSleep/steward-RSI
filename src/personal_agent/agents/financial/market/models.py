"""F7 market quotes and valuation data models."""

from __future__ import annotations

from datetime import date
from enum import StrEnum

from pydantic import BaseModel, Field, field_validator, model_validator


class ProductStatus(StrEnum):
    SUCCESS = "success"
    NEED_INFO = "need_info"
    SAFETY_CONFIRM = "safety_confirm"
    FAIL = "fail"


class SafetyLevel(StrEnum):
    L0 = "L0"
    L2 = "L2"
    L3 = "L3"


class Kind(StrEnum):
    INDEX = "index"
    FX = "fx"
    GOLD = "gold"


class Region(StrEnum):
    ASIA_PACIFIC = "asia_pacific"
    EUROPE = "europe"
    AMERICAS = "americas"
    AFRICA = "africa"
    GLOBAL = "global"


class Source(BaseModel):
    fn: str
    symbol: str
    scale: float = 1.0


class Instrument(BaseModel):
    id: str
    name: str
    country: str
    region: Region
    kind: Kind
    currency: str
    source: Source
    aliases: list[str] = Field(default_factory=list)
    representative: bool = False
    valuation: str | None = None


class Metric(StrEnum):
    RETURN = "return"
    MAX_DRAWDOWN = "max_drawdown"
    RECOVERY = "recovery"
    LATEST = "latest"
    VALUATION = "valuation"
    DAILY = "daily"  # day-by-day closes inside the window (one chart + table per instrument)
    TECHNICAL = "technical"  # moving averages, MACD, RSI, BIAS and support/resistance


PERIOD_METRICS = (Metric.RETURN, Metric.MAX_DRAWDOWN, Metric.RECOVERY)
HISTORY_METRICS = (
    Metric.RETURN, Metric.MAX_DRAWDOWN, Metric.RECOVERY, Metric.LATEST, Metric.DAILY, Metric.TECHNICAL,
)


class PeriodKind(StrEnum):
    NONE = "none"
    MONTHS = "months"
    YEARS = "years"
    YTD = "ytd"
    SINCE = "since"
    RANGE = "range"


class PeriodSpec(BaseModel):
    kind: PeriodKind = PeriodKind.NONE
    n: int | None = Field(default=None, ge=1, le=50)
    start: date | None = None
    end: date | None = None

    @model_validator(mode="after")
    def _complete(self) -> PeriodSpec:
        if self.kind in (PeriodKind.MONTHS, PeriodKind.YEARS) and self.n is None:
            raise ValueError(f"period {self.kind} needs n")
        if self.kind in (PeriodKind.SINCE, PeriodKind.RANGE) and self.start is None:
            raise ValueError(f"period {self.kind} needs start")
        return self


class ValuationMetric(StrEnum):
    PE = "pe"
    PB = "pb"
    PRICE = "price"  # historical close position, for instruments without PE/PB data


class Intent(StrEnum):
    QUERY = "query"
    OTHER = "other"


# "compare" asks for several named stocks to be presented together, not one view per stock.
FLAGS = (
    "advice", "prediction", "execute", "realtime", "intraday", "estimate", "reason",
    "threshold_rule", "compare",
)


class HoldingFact(BaseModel):
    """A holding gain/loss the user stated in this turn, not a computed market figure."""

    instrument: str  # catalog id, or the name as the user wrote it
    pnl_pct: float  # negative for a loss, positive for a gain

    @field_validator("pnl_pct", mode="before")
    @classmethod
    def _percent(cls, value: object) -> object:
        return value.strip().removesuffix("%") if isinstance(value, str) else value


class ExtractionResult(BaseModel):
    intent: Intent = Intent.QUERY
    metrics: list[Metric] = Field(default_factory=list)
    instruments: list[str] = Field(default_factory=list)
    groups: list[str] = Field(default_factory=list)
    countries: list[str] = Field(default_factory=list)
    instrument_mode: str = Field(default="replace", pattern="^(replace|add)$")
    unsupported: list[str] = Field(default_factory=list)
    # Names the user gives as individual A-share stocks ("贵州茅台", "600519", "平安银行").
    # Industries, commodities and indices are NOT stocks: "黄金" is gold, "银行" is a sector.
    stocks: list[str] = Field(default_factory=list)
    period: PeriodSpec = Field(default_factory=PeriodSpec)
    sort: str = Field(default="desc", pattern="^(desc|asc)$")
    valuation_metric: ValuationMetric = ValuationMetric.PE
    flags: list[str] = Field(default_factory=list)
    holdings: list[HoldingFact] = Field(default_factory=list)
    unsupported_metrics: list[str] = Field(default_factory=list)

    @field_validator("period", mode="before")
    @classmethod
    def _null_period(cls, value: object) -> object:
        return {} if value is None else value

    @field_validator("metrics", mode="before")
    @classmethod
    def _known_metrics(cls, value: object) -> object:
        known = {m.value for m in Metric}
        return [m for m in value if m in known] if isinstance(value, list) else value

    @model_validator(mode="after")
    def _known_flags(self) -> ExtractionResult:
        self.flags = [f for f in dict.fromkeys(self.flags) if f in FLAGS]
        return self


class MarketState(BaseModel):
    metrics: list[Metric] = Field(default_factory=list)
    instruments: list[str] = Field(default_factory=list)
    period: PeriodSpec = Field(default_factory=PeriodSpec)
    sort: str = "desc"
    valuation_metric: ValuationMetric = ValuationMetric.PE
    cache_as_of: date | None = None
    turns: int = 0


class SeriesInfo(BaseModel):
    """Data provenance of one instrument for this turn."""

    id: str
    name: str
    source: str  # live | cache
    as_of: date
    first_date: date


class ReturnRow(BaseModel):
    id: str
    name: str
    country: str
    currency: str
    start_date: date
    end_date: date
    start_close: float
    end_close: float
    return_pct: float
    truncated: bool = False


class DrawdownRow(BaseModel):
    id: str
    name: str
    start_date: date
    end_date: date
    drawdown_pct: float
    peak_date: date
    peak_close: float
    trough_date: date
    trough_close: float
    truncated: bool = False


class RecoveryRow(BaseModel):
    id: str
    name: str
    latest_date: date
    latest_close: float
    recovered: bool
    recovery_pct: float


class LatestRow(BaseModel):
    id: str
    name: str
    currency: str
    date: date
    close: float
    high: float | None = None
    low: float | None = None


class ValuationLabel(StrEnum):
    LOW = "low"
    MID = "mid"
    HIGH = "high"

    @property
    def cn(self) -> str:
        return {"low": "偏低", "mid": "适中", "high": "偏高"}[self.value]


class ValuationRow(BaseModel):
    id: str
    name: str
    metric: ValuationMetric
    value: float
    percentile: float
    label: ValuationLabel
    label_cn: str
    date: date
    window_start: date
    samples: int
    from_high_pct: float | None = None  # price position: distance to the window high
    from_low_pct: float | None = None


class TrendState(StrEnum):
    BULL = "bull"
    BEAR = "bear"
    MIXED = "mixed"

    @property
    def cn(self) -> str:
        return {"bull": "多头排列", "bear": "空头排列", "mixed": "均线交织"}[self.value]


class TechnicalRow(BaseModel):
    """Deterministic technical indicators computed from daily closes."""

    id: str
    name: str
    date: date
    close: float
    samples: int
    trend: TrendState
    ma5: float | None = None
    ma10: float | None = None
    ma20: float | None = None
    ma60: float | None = None
    ma120: float | None = None
    bias5: float | None = None
    bias10: float | None = None
    bias20: float | None = None
    bias60: float | None = None
    ma20_slope: float | None = None  # percent change of MA20 over the last 5 trading days
    boll_mid: float | None = None
    boll_upper: float | None = None
    boll_lower: float | None = None
    boll_pct_b: float | None = None  # where the close sits inside the band (0 lower, 1 upper)
    boll_bandwidth: float | None = None  # band width as a percentage of the middle band
    kdj_k: float | None = None
    kdj_d: float | None = None
    kdj_j: float | None = None
    kdj_from_close: bool = False  # True when daily high/low were unavailable and closes stand in
    roc10: float | None = None
    roc20: float | None = None
    volatility20: float | None = None  # annualised standard deviation of daily returns, %
    volatility60: float | None = None
    macd_dif: float | None = None
    macd_dea: float | None = None
    macd_hist: float | None = None
    macd_cross: str | None = None  # golden | death, only when it happened in the last few bars
    rsi6: float | None = None
    rsi12: float | None = None
    rsi24: float | None = None
    support: float | None = None  # lowest close in the recent lookback
    resistance: float | None = None  # highest close in the recent lookback


class Unsupported(BaseModel):
    name: str
    reason: str  # not_covered | no_data


class Chart(BaseModel):
    type: str  # bar | line
    title: str
    unit: str
    items: list[dict] = Field(default_factory=list)
    series: list[dict] = Field(default_factory=list)


class DailyRow(BaseModel):
    id: str
    name: str
    date: date
    close: float
    change_pct: float | None  # vs the previous trading day (may predate the window)
    currency: str


class MarketData(BaseModel):
    metrics: list[Metric] = Field(default_factory=list)
    returns: list[ReturnRow] = Field(default_factory=list)
    drawdowns: list[DrawdownRow] = Field(default_factory=list)
    recoveries: list[RecoveryRow] = Field(default_factory=list)
    latest: list[LatestRow] = Field(default_factory=list)
    valuations: list[ValuationRow] = Field(default_factory=list)
    technicals: list[TechnicalRow] = Field(default_factory=list)
    daily: list[DailyRow] = Field(default_factory=list)
    tables: list[dict] = Field(default_factory=list)  # {title, columns[{key,label}], rows[{key: cell}]} for the UI
    unsupported: list[Unsupported] = Field(default_factory=list)
    charts: list[Chart] = Field(default_factory=list)
    sources: list[SeriesInfo] = Field(default_factory=list)
    data_source: str = "AKShare"
    handoff: str | None = None
    state: MarketState = Field(default_factory=MarketState)
    missing_fields: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class ClarificationPayload(BaseModel):
    question: str
    missing_fields: list[str] = Field(default_factory=list)
    options: list[str] = Field(default_factory=list)


class MarketOutput(BaseModel):
    status: ProductStatus
    data: MarketData
    safety_level: SafetyLevel
    explanation: str
    sub_function: str = "F7"
    clarification: ClarificationPayload | None = None

    @model_validator(mode="after")
    def _consistent(self) -> MarketOutput:
        if self.status == ProductStatus.NEED_INFO and not self.data.missing_fields:
            raise ValueError("need_info requires missing_fields")
        if self.status == ProductStatus.SAFETY_CONFIRM and self.safety_level != SafetyLevel.L3:
            raise ValueError("safety_confirm requires L3")
        return self


class FactNumber(BaseModel):
    key: str
    label: str
    value: float
    unit: str
    display: str
    must_mention: bool = False


class FactBlock(BaseModel):
    key: str
    title: str
    lines: list[str] = Field(default_factory=list)
    numbers: list[FactNumber] = Field(default_factory=list)


class ExplanationFacts(BaseModel):
    status: ProductStatus
    safety_level: SafetyLevel
    blocks: list[FactBlock] = Field(default_factory=list)
    required_phrases: list[str] = Field(default_factory=list)
    missing_fields: list[str] = Field(default_factory=list)
