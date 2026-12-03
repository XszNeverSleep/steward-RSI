"""Structured clarification questions shared by the capabilities and the backbone.

A caller (Steward / dev console) renders these as form controls instead of parsing
the free-text question. Kept free of capability imports so both sides can use it.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

# Chinese labels for the financial slots the clarify step can ask for; no computation here.
FIELD_LABELS = {
    "monthly_income": "月收入",
    "monthly_expense": "月支出",
    "monthly_debt_payment": "每月还贷",
    "liquid_savings": "可动用存款",
    "total_assets": "总资产",
    "total_debt": "总负债",
    "budget_fixed_total": "每月固定支出总额",
    "budget_savings_amount": "本次预算储蓄目标金额",
    "budget_savings_percent": "本次预算储蓄目标比例",
}

# Capabilities report missing values with their own Chinese wording; map it back to the slot
# so a caller can answer with the profile key the backbone understands.
LABEL_TO_FIELD = {
    "每月总收入": "monthly_income",
    "月收入": "monthly_income",
    "每月总支出": "monthly_expense",
    "月支出": "monthly_expense",
    "每月实际开销": "monthly_expense",
    "存款": "liquid_savings",
    "可动用存款": "liquid_savings",
    "每月还贷": "monthly_debt_payment",
    "总资产": "total_assets",
    "总负债": "total_debt",
}


class QuestionOption(BaseModel):
    value: str
    label: str


class QuestionSpec(BaseModel):
    """One machine-readable question a caller can render as a form control."""

    id: str
    label: str
    kind: Literal["single_choice", "number", "text", "confirm"] = "text"
    field: str | None = None  # profile / capability field the answer fills, when known
    options: list[QuestionOption] = Field(default_factory=list)
    unit: str | None = None
    todo_id: int | None = None


def label_to_field(label: str) -> str | None:
    return LABEL_TO_FIELD.get(label.strip())


def question_for_missing(entry: str, *, index: int, prefix: str = "") -> QuestionSpec:
    """A missing-value entry as an input: number (元) when we know the slot, otherwise free text."""
    field = label_to_field(entry)
    return QuestionSpec(
        id=f"{prefix}{index}",
        label=entry,
        kind="number" if field else "text",
        field=field,
        unit="元" if field else None,
    )
