"""Deterministic F5 scoring and allocation. All numbers come from here."""

from __future__ import annotations

import math
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from personal_agent.agents.financial.allocation.models import (
    LEVEL_CN,
    Allocation,
    AllocationInputs,
    AllocationResult,
    Assessment,
    AssessmentResult,
    AssessmentStatus,
    QuestionScore,
    RiskLevel,
    ValuationLabel,
)
from personal_agent.agents.financial.allocation.questionnaire import (
    CONTRADICTIONS,
    LEVEL_BANDS,
    QUESTION_COUNT,
    QUESTIONS,
    option_text,
    score_of,
)

FIXED_STRESS = 0.03
EQUITY_STRESS = 0.42
EQUITY_CAP = 0.90
VALUATION_CUT = 0.05
EMERGENCY_MONTHS = 6

# level -> (drawdown cap, fixed cash share)
PRESETS: dict[RiskLevel, tuple[float, float]] = {
    RiskLevel.CONSERVATIVE: (0.025, 0.30),
    RiskLevel.MODERATE: (0.05, 0.20),
    RiskLevel.BALANCED: (0.10, 0.10),
    RiskLevel.GROWTH: (0.20, 0.05),
    RiskLevel.AGGRESSIVE: (0.40, 0.05),
}


def level_for_score(total: int) -> RiskLevel:
    for upper, level in LEVEL_BANDS:
        if total <= upper:
            return RiskLevel(level)
    raise ValueError(f"score out of range: {total}")


def expiry_of(assessed_at: date) -> date:
    try:
        return assessed_at.replace(year=assessed_at.year + 1)
    except ValueError:  # Feb 29
        return assessed_at.replace(year=assessed_at.year + 1, day=28)


def contradictions(answers: dict[int, str]) -> list[str]:
    found: list[str] = []
    for q1, letters1, q2, letters2 in CONTRADICTIONS:
        a1, a2 = answers.get(q1), answers.get(q2)
        if a1 and a2 and a1 in letters1 and a2 in letters2:
            found.append(
                f"“{QUESTIONS[q1 - 1].topic}”选了“{option_text(q1, a1)}”，"
                f"“{QUESTIONS[q2 - 1].topic}”却选了“{option_text(q2, a2)}”"
            )
    return found


def score_assessment(
    answers: dict[int, str],
    today: date,
    prefilled: list[int] | None = None,
) -> AssessmentResult:
    if len(answers) != QUESTION_COUNT:
        raise ValueError("all questions must be answered before scoring")
    prefilled_set = set(prefilled or [])
    scores = [
        QuestionScore(
            number=question.number,
            topic=question.topic,
            letter=answers[question.number],
            option=option_text(question.number, answers[question.number]),
            score=score_of(answers[question.number]),
            prefilled=question.number in prefilled_set,
        )
        for question in QUESTIONS
    ]
    total = sum(item.score for item in scores)
    level = level_for_score(total)
    return AssessmentResult(
        level=level,
        level_cn=LEVEL_CN[level],
        total_score=total,
        scores=scores,
        assessed_at=today,
        expires_on=expiry_of(today),
        contradictions=contradictions(answers),
    )


def assessment_status(assessment: Assessment, today: date) -> AssessmentStatus:
    expires_on = expiry_of(assessment.assessed_at)
    return AssessmentStatus(
        level=assessment.level,
        level_cn=LEVEL_CN[assessment.level],
        assessed_at=assessment.assessed_at,
        expires_on=expires_on,
        valid=today <= expires_on,
    )


def round_half_up(value: float, digits: int = 2) -> float:
    quantum = Decimal(1).scaleb(-digits)
    return float(Decimal(str(value)).quantize(quantum, rounding=ROUND_HALF_UP))


def drawdown_percent(fixed_pct: float, equity_pct: float) -> float:
    # Decimal keeps 2.985 -> 2.99 (binary floats would round it down).
    total = Decimal("0.03") * Decimal(str(fixed_pct)) + Decimal("0.42") * Decimal(str(equity_pct))
    return float(total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _from_permille(cash: int, fixed: int, equity: int) -> Allocation:
    return Allocation(
        cash=cash / 10,
        fixed_income=fixed / 10,
        equity=equity / 10,
        drawdown=drawdown_percent(fixed / 10, equity / 10),
    )


def _solve_permille(cap: float, cash_share: float) -> tuple[int, int, int]:
    """Back out (cash, fixed, equity) in 0.1pp units from a drawdown cap."""
    if cap <= 0:
        return 1000, 0, 0
    cash = round(cash_share * 1000)
    if FIXED_STRESS * (1 - cash_share) > cap:
        # Even all-fixed-income breaches the cap: drop equity and raise cash.
        fixed = round(cap / FIXED_STRESS * 1000)
        return 1000 - fixed, fixed, 0
    equity_share = (cap - FIXED_STRESS * (1 - cash_share)) / (EQUITY_STRESS - FIXED_STRESS)
    equity_share = min(EQUITY_CAP, equity_share)
    # Floor so the rounded mix never exceeds the cap.
    equity = math.floor(equity_share * 1000 + 1e-9)
    return cash, 1000 - cash - equity, equity


def emergency_reserve(inputs: AllocationInputs) -> float | None:
    """Amount to set aside to reach 6 months of expenses; None if unknown."""
    if inputs.monthly_expense is None:
        return None
    if inputs.emergency_fund is not None:
        existing = inputs.emergency_fund
    elif inputs.emergency_months is not None:
        existing = inputs.emergency_months * inputs.monthly_expense
    else:
        return None
    return max(0.0, EMERGENCY_MONTHS * inputs.monthly_expense - existing)


def level_allocation(level: RiskLevel) -> Allocation:
    """The level's baseline cash/fixed/equity split, before user caps or valuation cuts."""
    level_cap, cash_share = PRESETS[level]
    return _from_permille(*_solve_permille(level_cap, cash_share))


def build_allocation(level: RiskLevel, inputs: AllocationInputs) -> AllocationResult:
    level_cap, cash_share = PRESETS[level]
    preset = _from_permille(*_solve_permille(level_cap, cash_share))

    user_cap = inputs.max_loss
    binding = "user" if user_cap is not None and user_cap < level_cap else "level"
    cap = user_cap if binding == "user" else level_cap
    cash, fixed, equity = _solve_permille(cap, cash_share)

    notes: list[str] = []
    adjusted = False
    if inputs.valuation == ValuationLabel.HIGH and equity > 0:
        cut = min(round(VALUATION_CUT * 1000), equity)
        equity -= cut
        fixed += cut
        adjusted = True
    final = _from_permille(cash, fixed, equity)
    if level == RiskLevel.AGGRESSIVE and binding == "level":
        notes.append("权益已达 90% 上限，不再上调。")

    result = AllocationResult(
        level=level,
        level_cn=LEVEL_CN[level],
        level_cap=level_cap * 100,
        user_cap=user_cap * 100 if user_cap is not None else None,
        binding=binding,
        preset=preset,
        final=final,
        valuation=inputs.valuation,
        valuation_adjusted=adjusted,
        amount=inputs.amount,
        notes=notes,
    )
    if inputs.amount is None:
        return result

    reserve = emergency_reserve(inputs)
    if reserve is None:
        result.notes.append("未确认应急金是否充足；建议先预留 6 个月支出作为应急金。")
        reserve = 0.0
    reserve = min(reserve, inputs.amount)
    invest = inputs.amount - reserve
    result.emergency_reserve = round_half_up(reserve)
    result.invest_amount = round_half_up(invest)
    result.fixed_income_amount = round_half_up(invest * fixed / 1000)
    result.equity_amount = round_half_up(invest * equity / 1000)
    result.cash_amount = round_half_up(invest - result.fixed_income_amount - result.equity_amount)
    return result
