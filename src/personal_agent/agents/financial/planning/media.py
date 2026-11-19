"""F4.2 repayment-plan screenshots: M0 template, candidate fields, user confirmation.

Values read from an image are never used directly: they wait in
PlanningState.media_pending until the user confirms or corrects them.
"""

from __future__ import annotations

from personal_agent.agents.financial.planning.models import (
    ExtractionResult,
    LoanMethod,
    MediaFieldCandidate,
    PlanningState,
)
from personal_agent.contracts.media import ExtractedField, MediaParseResult
from personal_agent.runtime.media.parser import CONFIRM_THRESHOLD, FieldSpec, ParseTemplate

MEDIA_CONFIRM_LABEL = "确认截图识别结果"

REPAYMENT_PLAN = ParseTemplate(
    doc_type="repayment_plan",
    description="银行 App 的房贷/车贷/消费贷还款计划或贷款详情截图",
    fields=[
        FieldSpec(name="loan_amount", label="贷款总额/合同金额", kind="money", unit="元", key=True),
        FieldSpec(name="remaining_principal", label="剩余本金", kind="money", unit="元", key=True),
        FieldSpec(name="annual_rate", label="年利率", kind="percent", unit="%", key=True),
        FieldSpec(name="total_terms", label="总期数", kind="number", unit="期", key=True),
        FieldSpec(name="paid_terms", label="已还期数", kind="number", unit="期", key=True),
        FieldSpec(name="remaining_terms", label="剩余期数", kind="number", unit="期", key=True),
        FieldSpec(name="repayment_method", label="还款方式（等额本息/等额本金）"),
    ],
    instructions=(
        "金额以元为单位输出数字；图上写“万”时 unit 写“万元”。"
        "利率按图上显示的百分数原样输出，不要自行纠正小数点。"
        "期数或金额里有看不清、像字母的字符时，value 输出原文字符串（如“2l6”），不要自行纠正。"
    ),
)

_LOOKALIKE = str.maketrans({"l": "1", "I": "1", "i": "1", "|": "1", "O": "0", "o": "0"})
_UNIT_SUFFIXES = ("万元", "万", "元", "%", "期", "个月")


def _parse_number(text: str) -> float | None:
    cleaned = text.replace(",", "").replace("，", "").strip()
    for suffix in _UNIT_SUFFIXES:
        if cleaned.endswith(suffix):
            cleaned = cleaned.removesuffix(suffix).strip()
            break
    try:
        return float(cleaned)
    except ValueError:
        return None


def _read(field: ExtractedField) -> tuple[str, float | None, float | None]:
    """Returns (raw display, numeric value, lookalike-corrected suggestion)."""
    unit = field.unit or ""
    if isinstance(field.value, float):
        return f"{field.value:g}{unit}", field.value, None
    raw = str(field.value or "")
    value = _parse_number(raw)
    suggested = None
    if value is None:
        suggested = _parse_number(raw.translate(_LOOKALIKE))
    return raw, value, suggested


def _wan(field: ExtractedField, raw: str) -> float:
    return 10000.0 if "万" in (field.unit or "") or "万" in raw else 1.0


def _candidate(
    target: str,
    label: str,
    field: ExtractedField,
    *,
    from_remaining: bool = False,
) -> MediaFieldCandidate:
    raw, value, suggested = _read(field)
    unit = "期"
    if target == "principal":
        scale = _wan(field, raw)
        value = value * scale if value is not None else None
        suggested = suggested * scale if suggested is not None else None
        unit = "元"
        if not raw.endswith(("元", "万")):
            raw = f"{raw}元"
    elif target == "annual_rate":
        unit = "%"
        percent = value if value is not None else suggested
        if percent is not None and (0 < percent < 0.5 or percent > 24):
            # Likely a misplaced decimal point, e.g. 0.39% for 3.9%.
            suggested = percent * 10 if percent < 0.5 else percent / 10
        value = value / 100 if value is not None else None
        suggested = suggested / 100 if suggested is not None else None
        if not raw.endswith("%"):
            raw = f"{raw}%"
    elif not raw.endswith("期"):
        raw = f"{raw}期"
    return MediaFieldCandidate(
        field=target,
        label=label,
        raw=raw,
        value=value,
        suggested=suggested,
        unit=unit,
        confidence=field.confidence,
        low_confidence=field.confidence < CONFIRM_THRESHOLD or value is None,
        from_remaining=from_remaining,
    )


def candidates_from_parse(
    result: MediaParseResult,
) -> tuple[list[MediaFieldCandidate], list[LoanMethod]]:
    if result.status == "fail" or result.doc_type != REPAYMENT_PLAN.doc_type:
        return [], []
    fields = {field.name: field for field in result.fields}
    remaining = "remaining_principal" in fields and "remaining_terms" in fields
    candidates: list[MediaFieldCandidate] = []

    if remaining:
        candidates.append(
            _candidate("principal", "剩余本金", fields["remaining_principal"], from_remaining=True)
        )
        candidates.append(
            _candidate("term_months", "剩余期数", fields["remaining_terms"], from_remaining=True)
        )
    else:
        principal = fields.get("loan_amount") or fields.get("remaining_principal")
        if principal is not None:
            label = "贷款金额" if principal.name == "loan_amount" else "剩余本金"
            candidates.append(_candidate("principal", label, principal))
        term = fields.get("total_terms") or fields.get("remaining_terms")
        if term is not None:
            label = "总期数" if term.name == "total_terms" else "剩余期数"
            candidates.append(_candidate("term_months", label, term))
        if "paid_terms" in fields:
            candidates.append(_candidate("paid_months", "已还期数", fields["paid_terms"]))
    if "annual_rate" in fields:
        candidates.append(_candidate("annual_rate", "年利率", fields["annual_rate"]))

    method_text = str(fields["repayment_method"].value) if "repayment_method" in fields else ""
    methods: list[LoanMethod] = []
    if "等额本金" in method_text:
        methods.append(LoanMethod.EQUAL_PRINCIPAL)
    if "等额本息" in method_text:
        methods.append(LoanMethod.EQUAL_PAYMENT)
    return candidates, methods


def attach_candidates(
    state: PlanningState,
    candidates: list[MediaFieldCandidate],
    methods: list[LoanMethod],
) -> PlanningState:
    loan = state.loan
    if methods and not loan.requested_methods:
        loan = loan.model_copy(update={"requested_methods": methods})
    return state.model_copy(update={"media_pending": candidates, "loan": loan})


def apply_confirmation(
    state: PlanningState,
    extraction: ExtractionResult,
) -> PlanningState:
    """Resolve pending screenshot fields from this turn's reply."""
    if not state.media_pending:
        return state
    corrected = set(extraction.loan.set_values)
    affirmed = extraction.media_confirmation == "confirm"
    loan = state.loan.model_copy()
    pending: list[MediaFieldCandidate] = []
    for candidate in state.media_pending:
        if candidate.field in corrected:
            continue
        value = candidate.suggested if candidate.suggested is not None else candidate.value
        if not affirmed or value is None:
            pending.append(candidate)
            continue
        setattr(loan, candidate.field, round(value) if candidate.unit == "期" else value)
    if (
        not pending
        and any(c.from_remaining for c in state.media_pending)
        and loan.prepayment_amount is not None
        and loan.paid_months is None
    ):
        loan.paid_months = 0  # remaining principal/terms: the loan starts "now"
    return state.model_copy(update={"loan": loan, "media_pending": pending})


def _format(candidate: MediaFieldCandidate, value: float) -> str:
    if candidate.unit == "%":
        return f"{value * 100:g}%"
    if candidate.unit == "元":
        return f"{value:.2f} 元"
    return f"{value:g} 期"


def suggestion_text(candidate: MediaFieldCandidate) -> str | None:
    return _format(candidate, candidate.suggested) if candidate.suggested is not None else None


def confirmation_lines(pending: list[MediaFieldCandidate]) -> list[str]:
    lines: list[str] = []
    for candidate in pending:
        head = f"{candidate.label}：识别为“{candidate.raw}”"
        if candidate.suggested is not None:
            note = "（已标黄，置信度较低）" if candidate.low_confidence else "（数值异常）"
            text = suggestion_text(candidate)
            sep = "" if text.endswith("期") else " "
            lines.append(f"{head}{note}，请问是 {text}{sep}吗？")
        elif candidate.value is None:
            lines.append(f"{head}（已标黄，无法辨认），请告诉我准确数值。")
        elif candidate.low_confidence:
            lines.append(f"{head}（已标黄，置信度较低），请确认是否正确。")
        else:
            lines.append(head)
    return lines


def confirmation_question(pending: list[MediaFieldCandidate]) -> str:
    return (
        "截图识别结果需要你先确认，确认前不会计算：\n"
        + "\n".join(confirmation_lines(pending))
        + "\n确认无误请回复“确认”，有误请直接告诉我正确数字。"
    )
