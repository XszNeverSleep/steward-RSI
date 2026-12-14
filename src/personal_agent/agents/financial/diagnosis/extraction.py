"""LLM #1: extract intent and state updates without doing arithmetic."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from personal_agent.agents.financial.diagnosis.models import (
    STATE_NUMERIC_FIELDS,
    ExtractionResult,
    FinancialState,
    IncomeRange,
    Intent,
)
from personal_agent.runtime.models.client import Message

PROMPTS_DIR = Path(__file__).resolve().parents[1] / "prompts"
EXTRACT_PROMPT_PATH = PROMPTS_DIR / "f2_extract.md"


def load_prompt(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def build_extraction_messages(
    prior_state: FinancialState,
    user_input: str,
) -> list[Message]:
    prompt = load_prompt(EXTRACT_PROMPT_PATH)
    payload = {
        "prior_state": prior_state.model_dump(exclude_none=True),
        "user_input": user_input,
    }
    return [
        Message(role="system", content=prompt),
        Message(role="user", content=json.dumps(payload, ensure_ascii=False)),
    ]


def _strip_code_fence(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`").removeprefix("json")
    return text.strip()


def parse_extraction(content: str | None) -> ExtractionResult:
    if not content or not content.strip():
        raise ValueError("empty extraction response")
    data = json.loads(_strip_code_fence(content))
    if isinstance(data, dict) and isinstance(data.get("extraction"), dict):
        data = data["extraction"]
    return ExtractionResult.model_validate(data)


NUMBER = re.compile(r"(\d+(?:\.\d+)?)\s*(万|[wW]|千|[kK])?")
MONTHLY_PRICE = re.compile(
    r"(\d+(?:\.\d+)?)\s*元?\s*(?:/|每)\s*月|每月\s*(\d+(?:\.\d+)?)\s*元|月费\s*(\d+(?:\.\d+)?)"
)
SCALE = {"万": 10000, "w": 10000, "W": 10000, "千": 1000, "k": 1000, "K": 1000}


def _stated_amounts(text: str) -> set[float]:
    return {float(m.group(1)) * SCALE.get(m.group(2) or "", 1) for m in NUMBER.finditer(text)}


def ground_added_expense(extraction: ExtractionResult, user_input: str) -> ExtractionResult:
    """Undo a price the extractor multiplied by the sessions it includes.

    "月课 600 元/月、每月 2 节" is already a monthly price, but the model sometimes adds 1200. The
    extractor must not compute, so an added amount that appears nowhere in the text and is a whole
    multiple of exactly one stated monthly price is taken back to that price.
    """
    added = extraction.add_values.get("monthly_expense")
    if not added or added in _stated_amounts(user_input):
        return extraction
    prices = {float(next(g for g in m.groups() if g)) for m in MONTHLY_PRICE.finditer(user_input)}
    multiples = [p for p in prices if p > 0 and added > p and (added / p).is_integer()]
    if len(multiples) != 1:
        return extraction
    return extraction.model_copy(update={
        "add_values": extraction.add_values | {"monthly_expense": multiples[0]},
        "notes": [*extraction.notes, f"新增月支出按标价 {multiples[0]:g} 元/月计，不按节数相乘"],
    })


def _intent_from_any(value: Any) -> Intent:
    if isinstance(value, Intent):
        return value
    if isinstance(value, str):
        try:
            return Intent(value)
        except ValueError:
            return Intent.OTHER
    if isinstance(value, dict):
        if value.get("wants_trade_execution"):
            return Intent.TRADE_EXECUTION
        if value.get("wants_investment_advice"):
            return Intent.INVESTMENT_ADVICE
        if value.get("wants_health_diagnosis"):
            return Intent.DIAGNOSE
    return Intent.DATA_UPDATE


def _flatten_patch(patch: dict[str, Any], set_values: dict[str, float], add_values: dict[str, float]) -> None:
    for key, value in patch.items():
        if key not in STATE_NUMERIC_FIELDS:
            continue
        if isinstance(value, dict):
            op = value.get("op", "set")
            amount = value.get("value")
            if amount is None:
                continue
            target = add_values if op == "add" else set_values
            target[key] = float(amount)
        else:
            set_values[key] = float(value)


def extraction_from_structured_inputs(raw: Any) -> ExtractionResult:
    """Normalize a caller-supplied structured request into ExtractionResult.

    Supports both the flat shape:
        {"intent": "data_update", "monthly_income": 15000}
    and the handoff shape:
        {"state": {...}, "patches": [...], "intent": {"wants_health_diagnosis": true}}
    """
    if isinstance(raw, ExtractionResult):
        return raw
    if not isinstance(raw, dict):
        raise TypeError("structured inputs must be a dict or ExtractionResult")

    data = dict(raw)
    intent = _intent_from_any(data.pop("intent", Intent.DATA_UPDATE))
    notes = list(data.pop("notes", []) or [])
    no_debt = data.pop("no_debt", None)
    income_range_raw = data.pop("income_range", None)

    set_values: dict[str, float] = {}
    add_values: dict[str, float] = {}

    state = data.pop("state", None)
    if isinstance(state, dict):
        for key, value in state.items():
            if key in STATE_NUMERIC_FIELDS and value is not None:
                set_values[key] = float(value)
        if state.get("debt_status") == "none":
            no_debt = True
        if state.get("debt_status") == "present":
            no_debt = None

    patches = data.pop("patches", None)
    if isinstance(patches, dict):
        patches = [patches]
    if isinstance(patches, list):
        for patch in patches:
            if isinstance(patch, dict):
                _flatten_patch(patch, set_values, add_values)

    for key, value in list(data.items()):
        if key in STATE_NUMERIC_FIELDS:
            set_values[key] = float(value)
        elif key in {"set_values", "add_values", "clear_values"}:
            continue
        else:
            data.pop(key)

    set_values.update({k: float(v) for k, v in (data.pop("set_values", {}) or {}).items()})
    add_values.update({k: float(v) for k, v in (data.pop("add_values", {}) or {}).items()})
    clear_values = list(data.pop("clear_values", []) or [])

    income_range = None
    if income_range_raw is not None:
        income_range = (
            income_range_raw
            if isinstance(income_range_raw, IncomeRange)
            else IncomeRange.model_validate(income_range_raw)
        )

    return ExtractionResult(
        intent=intent,
        set_values=set_values,
        add_values=add_values,
        clear_values=clear_values,
        income_range=income_range,
        no_debt=no_debt,
        notes=notes,
    )
