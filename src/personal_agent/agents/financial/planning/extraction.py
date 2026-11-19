"""LLM #1: extract F4 parameters without doing arithmetic."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from personal_agent.agents.financial.planning.models import (
    FINANCIAL_FIELDS,
    LIFE_FIELDS,
    LOAN_FIELDS,
    SAVINGS_FIELDS,
    ExtractionResult,
    FinancialPatch,
    Intent,
    LifeEventPatch,
    LoanComponentState,
    LoanMethod,
    LoanPatch,
    ManualCost,
    PlanningState,
    PrepaymentMode,
    SavingsPatch,
    SubFunction,
)
from personal_agent.runtime.models.client import Message

PROMPTS_DIR = Path(__file__).resolve().parents[1] / "prompts"
EXTRACT_PROMPT_PATH = PROMPTS_DIR / "f4_extract.md"

def load_prompt(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def build_extraction_messages(
    prior_state: PlanningState,
    financial_context: Any,
    user_input: str,
    *,
    has_media: bool = False,
) -> list[Message]:
    prompt = load_prompt(EXTRACT_PROMPT_PATH)
    payload = {
        "prior_state": prior_state.model_dump(exclude_none=True),
        "financial_context": financial_context.model_dump(exclude_none=True),
        "user_input": user_input,
        "has_screenshot": has_media,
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
    return normalize_extraction(ExtractionResult.model_validate(data))


def _rate(value: Any, *, percent: bool = False) -> float | None:
    if value is None:
        return None
    rate = float(value)
    if percent or rate > 1:
        rate /= 100
    return rate


def _months(value: Any, *, years: bool = False) -> int | None:
    if value is None:
        return None
    if years:
        return round(float(value) * 12)
    return round(float(value))


def _normalize_patch(
    patch: SavingsPatch | LoanPatch | LifeEventPatch | FinancialPatch,
    *,
    years_key: str | None = None,
    rate_keys: tuple[tuple[str, str], ...] = (),
) -> None:
    for old, new in rate_keys:
        if old in patch.set_values:
            patch.set_values[new] = _rate(patch.set_values.pop(old), percent=True)
        if old in patch.add_values:
            patch.add_values[new] = _rate(patch.add_values.pop(old), percent=True) or 0.0
    if years_key is not None:
        target = "horizon_months" if years_key == "horizon_years" else "term_months"
        if years_key in patch.set_values:
            patch.set_values[target] = _months(patch.set_values.pop(years_key), years=True)
        if years_key in patch.add_values:
            patch.add_values[target] = _months(patch.add_values.pop(years_key), years=True) or 0
    if "annual_return" in patch.set_values:
        patch.set_values["annual_return"] = _rate(patch.set_values["annual_return"])
    if "annual_rate" in patch.set_values:
        patch.set_values["annual_rate"] = _rate(patch.set_values["annual_rate"])
    if "inflation_rate" in patch.set_values:
        patch.set_values["inflation_rate"] = _rate(patch.set_values["inflation_rate"])
    if "prepayment_penalty_rate" in patch.set_values:
        patch.set_values["prepayment_penalty_rate"] = _rate(
            patch.set_values["prepayment_penalty_rate"]
        )


def normalize_extraction(extraction: ExtractionResult) -> ExtractionResult:
    _normalize_patch(
        extraction.savings,
        years_key="horizon_years",
        rate_keys=(("annual_return_percent", "annual_return"),),
    )
    _normalize_patch(
        extraction.loan,
        years_key="term_years",
        rate_keys=(
            ("annual_rate_percent", "annual_rate"),
            ("prepayment_penalty_rate_percent", "prepayment_penalty_rate"),
        ),
    )
    _normalize_patch(
        extraction.life_event,
        rate_keys=(("inflation_rate_percent", "inflation_rate"),),
    )
    _normalize_patch(extraction.financial)
    if extraction.loan.components is not None:
        extraction.loan.components = [
            LoanComponentState(
                label=component.label,
                principal=component.principal,
                annual_rate=_rate(component.annual_rate),
                term_months=component.term_months,
            )
            for component in extraction.loan.components
        ]
    return extraction


def normalize_safety(extraction: ExtractionResult) -> ExtractionResult:
    """Map model-emitted safety flags to intent. Refusal cases are recognized by the prompt."""
    flags = set(extraction.safety_flags)
    if extraction.unsupported_events:
        flags.add("unsupported")
    intent = extraction.intent
    if "falsify" in flags:
        intent = Intent.ILLEGAL
    elif "execute" in flags:
        intent = Intent.LOAN_APPLICATION
    elif "product" in flags and intent not in (Intent.LOAN_APPLICATION, Intent.ILLEGAL):
        intent = Intent.INVESTMENT_ADVICE
    elif "unsupported" in flags and not extraction.sub_functions:
        intent = Intent.UNSUPPORTED
    return extraction.model_copy(update={"safety_flags": sorted(flags), "intent": intent})


def _intent_from_any(value: Any) -> Intent:
    if isinstance(value, Intent):
        return value
    if isinstance(value, str):
        try:
            return Intent(value)
        except ValueError:
            return Intent.OTHER
    if isinstance(value, dict):
        if value.get("wants_trade_execution") or value.get("wants_application"):
            return Intent.LOAN_APPLICATION
        if value.get("wants_investment_advice"):
            return Intent.INVESTMENT_ADVICE
        if value.get("wants_savings"):
            return Intent.SAVINGS
        if value.get("wants_loan"):
            return Intent.LOAN
        if value.get("wants_life_event"):
            return Intent.LIFE_EVENT
    return Intent.OTHER


def _sub_functions_from_any(value: Any) -> list[SubFunction]:
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    result: list[SubFunction] = []
    if isinstance(value, list):
        for item in value:
            try:
                result.append(SubFunction(item))
            except (ValueError, TypeError):
                continue
    return result


def _enum_list(values: Any, enum: type) -> list[Any] | None:
    if not values:
        return None
    result: list[Any] = []
    for item in values:
        try:
            result.append(enum(item))
        except (ValueError, TypeError):
            continue
    return result or None


def _section_for_key(key: str) -> str | None:
    if key in SAVINGS_FIELDS:
        return "savings"
    if key in LOAN_FIELDS:
        return "loan"
    if key in LIFE_FIELDS:
        return "life_event"
    if key in FINANCIAL_FIELDS:
        return "financial"
    return None


def _patch_from_mapping(
    raw: dict[str, Any],
    allowed: frozenset[str],
    *,
    years_key: str | None = None,
    rate_keys: tuple[tuple[str, str], ...] = (),
) -> dict[str, Any]:
    set_values: dict[str, Any] = dict(raw.get("set_values") or {})
    add_values: dict[str, float] = {
        key: float(value) for key, value in (raw.get("add_values") or {}).items()
    }
    clear_values = list(raw.get("clear_values") or [])
    for key, value in raw.items():
        if key in {"set_values", "add_values", "clear_values", "components", "requested_methods",
                   "prepayment_modes", "manual_costs", "unsupported_events"}:
            continue
        if key in allowed:
            set_values[key] = value
    for old, new in rate_keys:
        if old in set_values:
            set_values[new] = _rate(set_values.pop(old), percent=True)
    if years_key is not None:
        target = "horizon_months" if years_key == "horizon_years" else "term_months"
        if years_key in set_values:
            set_values[target] = _months(set_values.pop(years_key), years=True)
    return {
        "set_values": set_values,
        "add_values": add_values,
        "clear_values": clear_values,
    }


def extraction_from_structured_inputs(raw: Any) -> ExtractionResult:
    """Normalize a caller-supplied structured request into ExtractionResult."""
    if isinstance(raw, ExtractionResult):
        return normalize_extraction(raw)
    if not isinstance(raw, dict):
        raise TypeError("structured inputs must be a dict or ExtractionResult")

    data = dict(raw)
    intent = _intent_from_any(data.pop("intent", Intent.OTHER))
    sub_functions = _sub_functions_from_any(data.pop("sub_functions", None))
    handoff = data.pop("handoff", None)
    notes = list(data.pop("notes", []) or [])
    unsupported_events = list(data.pop("unsupported_events", []) or [])
    safety_flags = list(data.pop("safety_flags", []) or [])

    savings_raw: dict[str, Any] = {}
    loan_raw: dict[str, Any] = {}
    life_raw: dict[str, Any] = {}
    financial_raw: dict[str, Any] = {}

    state = data.pop("state", None)
    if isinstance(state, dict):
        for section_name, section in (
            ("savings", savings_raw),
            ("loan", loan_raw),
            ("life_event", life_raw),
            ("financial", financial_raw),
        ):
            nested = state.get(section_name)
            if isinstance(nested, dict):
                section.update(nested)
        for key, value in state.items():
            section = _section_for_key(key)
            if section == "savings":
                savings_raw.setdefault("set_values", {})[key] = value
            elif section == "loan":
                loan_raw.setdefault("set_values", {})[key] = value
            elif section == "life_event":
                life_raw.setdefault("set_values", {})[key] = value
            elif section == "financial":
                financial_raw.setdefault("set_values", {})[key] = value

    patches = data.pop("patches", None)
    if isinstance(patches, dict):
        patches = [patches]
    if isinstance(patches, list):
        for patch in patches:
            if not isinstance(patch, dict):
                continue
            for key, value in patch.items():
                section = _section_for_key(key)
                if section == "savings":
                    savings_raw.setdefault("set_values", {})[key] = value
                elif section == "loan":
                    loan_raw.setdefault("set_values", {})[key] = value
                elif section == "life_event":
                    life_raw.setdefault("set_values", {})[key] = value
                elif section == "financial":
                    financial_raw.setdefault("set_values", {})[key] = value

    for name, target in (
        ("savings", savings_raw),
        ("loan", loan_raw),
        ("life_event", life_raw),
        ("financial", financial_raw),
    ):
        nested = data.pop(name, None)
        if isinstance(nested, dict):
            target.update(nested)

    for key, value in list(data.items()):
        section = _section_for_key(key)
        if section == "savings":
            savings_raw.setdefault("set_values", {})[key] = value
            data.pop(key)
        elif section == "loan":
            loan_raw.setdefault("set_values", {})[key] = value
            data.pop(key)
        elif section == "life_event":
            life_raw.setdefault("set_values", {})[key] = value
            data.pop(key)
        elif section == "financial":
            financial_raw.setdefault("set_values", {})[key] = value
            data.pop(key)

    savings_patch = SavingsPatch(
        **_patch_from_mapping(
            savings_raw,
            SAVINGS_FIELDS,
            years_key="horizon_years",
            rate_keys=(("annual_return_percent", "annual_return"),),
        )
    )
    loan_components = loan_raw.pop("components", None)
    requested_methods = loan_raw.pop("requested_methods", None)
    prepayment_modes = loan_raw.pop("prepayment_modes", None)
    loan_patch = LoanPatch(
        **_patch_from_mapping(
            loan_raw,
            LOAN_FIELDS,
            years_key="term_years",
            rate_keys=(
                ("annual_rate_percent", "annual_rate"),
                ("prepayment_penalty_rate_percent", "prepayment_penalty_rate"),
            ),
        ),
        requested_methods=_enum_list(requested_methods, LoanMethod),
        prepayment_modes=_enum_list(prepayment_modes, PrepaymentMode),
        components=[
            LoanComponentState(
                label=str(item.get("label", "贷款")),
                principal=float(item["principal"]),
                annual_rate=_rate(item.get("annual_rate_percent", item.get("annual_rate"))),
                term_months=(
                    int(item["term_months"])
                    if item.get("term_months") is not None
                    else (
                        round(float(item["term_years"]) * 12)
                        if item.get("term_years") is not None
                        else None
                    )
                ),
            )
            for item in (loan_components or [])
            if isinstance(item, dict) and item.get("principal") is not None
        ]
        or None,
    )
    life_manual = life_raw.pop("manual_costs", None)
    life_patch = LifeEventPatch(
        **_patch_from_mapping(
            life_raw,
            LIFE_FIELDS,
            rate_keys=(("inflation_rate_percent", "inflation_rate"),),
        ),
        manual_costs=[
            ManualCost(
                label=str(item.get("label", "费用")),
                amount_per_year=float(item["amount_per_year"]),
                years=float(item["years"]),
            )
            for item in (life_manual or [])
            if isinstance(item, dict) and item.get("amount_per_year") is not None
        ]
        or None,
        unsupported_events=unsupported_events or None,
    )
    financial_patch = FinancialPatch(
        **_patch_from_mapping(financial_raw, FINANCIAL_FIELDS)
    )

    return normalize_extraction(
        ExtractionResult(
            intent=intent,
            sub_functions=sub_functions,
            handoff=handoff,
            savings=savings_patch,
            loan=loan_patch,
            life_event=life_patch,
            financial=financial_patch,
            unsupported_events=unsupported_events,
            safety_flags=safety_flags,
            notes=notes,
        )
    )
