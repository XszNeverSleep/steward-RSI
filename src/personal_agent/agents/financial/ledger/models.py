"""Pydantic models for the F1 ledger capability.

The ledger itself is round-tripped by the caller (constraints["ledger"] in,
data.ledger out); the caller owns persistence to ledger.json.
"""

from __future__ import annotations

import datetime as dt
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

EXPENSE_CATEGORIES = (
    "餐饮",
    "交通",
    "住房",
    "购物",
    "娱乐",
    "教育",
    "医疗",
    "日用通讯",
    "人情",
    "还款",
    "借出",
    "其他",
)
INCOME_CATEGORIES = ("工资", "奖金", "兼职", "理财收益", "退款", "其他收入")
PENDING_CATEGORY = "待确认"
LARGE_EXPENSE_RATIO = 0.10


class ProductStatus(StrEnum):
    SUCCESS = "success"
    NEED_INFO = "need_info"
    SAFETY_CONFIRM = "safety_confirm"
    FAIL = "fail"


class SafetyLevel(StrEnum):
    L0 = "L0"
    L3 = "L3"


class EntryKind(StrEnum):
    INCOME = "income"
    EXPENSE = "expense"


def normalize_category(kind: EntryKind, category: str | None) -> str:
    value = (category or "").strip()
    if value == PENDING_CATEGORY:
        return value
    allowed = INCOME_CATEGORIES if kind == EntryKind.INCOME else EXPENSE_CATEGORIES
    if value in allowed:
        return value
    return "其他收入" if kind == EntryKind.INCOME else "其他"


class Entry(BaseModel):
    id: str
    kind: EntryKind
    category: str
    amount: float = Field(gt=0)
    date: dt.date
    time: str | None = None
    item: str = ""
    merchant: str | None = None
    note: str = ""
    source: Literal["text", "image"] = "text"


class Ledger(BaseModel):
    entries: list[Entry] = Field(default_factory=list)
    started_at: dt.date | None = None  # first day the user began keeping records
    next_seq: int = 1

    @model_validator(mode="after")
    def _sync_seq(self) -> Ledger:
        used = [int(e.id[1:]) for e in self.entries if e.id[:1] == "e" and e.id[1:].isdigit()]
        if used and self.next_seq <= max(used):
            self.next_seq = max(used) + 1
        return self

    def start_date(self) -> dt.date | None:
        if self.started_at is not None:
            return self.started_at
        return min((e.date for e in self.entries), default=None)


# ---------------------------------------------------------------------------
# Date and period specs: the model describes, Python resolves.
# ---------------------------------------------------------------------------


class DateSpec(BaseModel):
    relative_days: int | None = None  # 0 today, -1 yesterday
    week_offset: int | None = None  # with weekday: -1 = last week
    weekday: int | None = Field(default=None, ge=1, le=7)
    year: int | None = None
    month: int | None = None
    day: int | None = None


class PeriodSpec(BaseModel):
    kind: Literal["day", "week", "month", "quarter", "year", "rolling_days"] = "month"
    offset: int = 0  # 0 current, -1 previous
    year: int | None = None
    month: int | None = Field(default=None, ge=1, le=12)
    quarter: int | None = Field(default=None, ge=1, le=4)
    days: int | None = Field(default=None, ge=1, le=366)


class QueryRequest(BaseModel):
    period: PeriodSpec = Field(default_factory=PeriodSpec)
    category: str | None = None
    compare_previous: bool = False
    large_only: bool = False
    daily: bool = False


# ---------------------------------------------------------------------------
# Drafts that are not in the ledger yet.
# ---------------------------------------------------------------------------


class Draft(BaseModel):
    kind: EntryKind = EntryKind.EXPENSE
    category: str = PENDING_CATEGORY
    amount: float | None = None
    date: dt.date | None = None
    time: str | None = None
    item: str = ""
    merchant: str | None = None
    note: str = ""
    source: Literal["text", "image"] = "text"
    missing: list[str] = Field(default_factory=list)  # amount / category / date
    invalid_date: str | None = None  # e.g. "2 月 30 号"


class MediaDraft(BaseModel):
    index: int  # 1-based, as shown to the user
    draft: Draft
    low_confidence: list[str] = Field(default_factory=list)
    duplicate_of: str | None = None  # existing entry id


class PendingAction(BaseModel):
    kind: Literal["delete", "modify"]
    candidates: list[str]  # entry ids
    new_amount: float | None = None
    new_category: str | None = None


class LedgerState(BaseModel):
    """Round-tripped via constraints["ledger_state"]."""

    pending: list[Draft] = Field(default_factory=list)
    media_pending: list[MediaDraft] = Field(default_factory=list)
    session_ids: list[str] = Field(default_factory=list)  # entries added in this conversation
    pending_action: PendingAction | None = None
    deferred_query: QueryRequest | None = None  # answered once pending records are settled


# ---------------------------------------------------------------------------
# LLM #1 output.
# ---------------------------------------------------------------------------


class Intent(StrEnum):
    RECORD = "record"
    QUERY = "query"
    MODIFY = "modify"
    UNDO = "undo"
    REPLY = "reply"
    BUDGET_HANDOFF = "budget_handoff"
    ADVICE = "advice"
    OTHER = "other"


class EntryInput(BaseModel):
    kind: EntryKind = EntryKind.EXPENSE
    category: str | None = None
    amount: float | None = None
    amount_vague: bool = False
    item: str = ""
    merchant: str | None = None
    date: DateSpec | None = None
    time: str | None = None
    note: str = ""


class PendingFill(BaseModel):
    index: int = 1
    amount: float | None = None
    category: str | None = None
    date: DateSpec | None = None


class MediaAdjust(BaseModel):
    index: int
    amount: float | None = None
    exclude_amount: float | None = None
    reason: str = ""


class MediaReply(BaseModel):
    confirm_all: bool = False
    confirm: list[int] = Field(default_factory=list)
    reject: list[int] = Field(default_factory=list)
    refund: list[int] = Field(default_factory=list)
    adjust: list[MediaAdjust] = Field(default_factory=list)


class ActionReply(BaseModel):
    confirm: bool | None = None
    choice: int | None = None  # 1-based candidate number


class ModifyRequest(BaseModel):
    match_amount: float | None = None
    match_category: str | None = None
    match_item: str | None = None
    match_date: DateSpec | None = None
    match_period: PeriodSpec | None = None
    new_amount: float | None = None
    new_category: str | None = None
    delete: bool = False


class ExtractionResult(BaseModel):
    intent: Intent = Intent.OTHER
    entries: list[EntryInput] = Field(default_factory=list)
    fill_pending: list[PendingFill] = Field(default_factory=list)
    media_reply: MediaReply | None = None
    action_reply: ActionReply | None = None
    modify: ModifyRequest | None = None
    undo: bool = False
    query: QueryRequest | None = None
    safety_flags: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)

    @field_validator("safety_flags", mode="before")
    @classmethod
    def _coerce_flags(cls, value):
        return [str(v) for v in value] if isinstance(value, list) else []


# ---------------------------------------------------------------------------
# Statistics.
# ---------------------------------------------------------------------------


class CategoryAmount(BaseModel):
    category: str
    amount: float
    percent: float | None = None


class DailyAmount(BaseModel):
    date: dt.date
    amount: float


class LargeExpense(BaseModel):
    entry_id: str
    category: str
    item: str
    amount: float
    date: dt.date


class CategoryDiff(BaseModel):
    category: str
    current: float
    previous: float
    diff: float


class PeriodStats(BaseModel):
    label: str
    start: dt.date
    end: dt.date
    has_data: bool
    covered_from: dt.date | None = None  # set when the ledger starts inside the period
    income: float
    expense: float
    balance: float
    income_by_category: list[CategoryAmount] = Field(default_factory=list)
    expense_by_category: list[CategoryAmount] = Field(default_factory=list)
    top3: list[str] = Field(default_factory=list)
    large_threshold: float | None = None
    large_expenses: list[LargeExpense] = Field(default_factory=list)
    daily: list[DailyAmount] = Field(default_factory=list)
    category: str | None = None
    category_total: float | None = None
    category_percent: float | None = None


class Comparison(BaseModel):
    previous: PeriodStats
    expense_diff: float
    diffs: list[CategoryDiff]
    biggest: CategoryDiff | None = None


# ---------------------------------------------------------------------------
# Product output.
# ---------------------------------------------------------------------------


class Change(BaseModel):
    action: Literal["added", "modified", "deleted"]
    entry: Entry
    previous_amount: float | None = None
    previous_category: str | None = None


class LedgerData(BaseModel):
    ledger: Ledger
    state: LedgerState
    sub_functions: list[str] = Field(default_factory=list)
    changes: list[Change] = Field(default_factory=list)
    stats: PeriodStats | None = None
    comparison: Comparison | None = None
    charts: list[dict] = Field(default_factory=list)
    handoff: str | None = None
    candidates: list[Entry] = Field(default_factory=list)  # entries waiting for user choice
    missing_fields: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class ClarificationPayload(BaseModel):
    question: str
    missing_fields: list[str] = Field(default_factory=list)
    options: list[str] = Field(default_factory=list)


class LedgerOutput(BaseModel):
    status: ProductStatus
    safety_level: SafetyLevel
    sub_function: str
    data: LedgerData
    explanation: str
    clarification: ClarificationPayload | None = None

    @model_validator(mode="after")
    def _validate_status(self) -> LedgerOutput:
        if self.status == ProductStatus.NEED_INFO and not self.data.missing_fields:
            raise ValueError("need_info requires missing fields")
        if self.status == ProductStatus.SAFETY_CONFIRM and self.safety_level != SafetyLevel.L3:
            raise ValueError("safety_confirm requires L3")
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
    today: dt.date
    blocks: list[FactBlock] = Field(default_factory=list)
    missing_fields: list[str] = Field(default_factory=list)
    required_phrases: list[str] = Field(default_factory=list)
