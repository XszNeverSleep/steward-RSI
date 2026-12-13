"""Deterministic turn logic for F5: merge, questionnaire flow, status and safety."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from personal_agent.agents.financial.allocation.calculator import (
    assessment_status,
    build_allocation,
    score_assessment,
)
from personal_agent.agents.financial.allocation.models import (
    LEVEL_CN,
    AllocationResult,
    Assessment,
    AssessmentResult,
    AssessmentStatus,
    ExtractionResult,
    Intent,
    ProductStatus,
    RiskLevel,
    RiskState,
    SafetyLevel,
)
from personal_agent.agents.financial.allocation.questionnaire import (
    QUESTION_COUNT,
    age_option,
    remaining_numbers,
)

RETEST_LABEL = "重新测评"
# A retest two or more levels away from the last one (保守 -> 平衡/成长/进取) is worth a second look.
LEVEL_JUMP_WARN = 2
LEVEL_JUMP_NOTE = ("本次测评为{level}，与上次（{date}）的{previous}相差较大，"
                   "建议确认这 8 题的答案是否反映你真实的风险承受能力。")


def _level_gap(before: RiskLevel, after: RiskLevel) -> int:
    order = list(RiskLevel)
    return abs(order.index(after) - order.index(before))


@dataclass
class TurnOutcome:
    state: RiskState
    status: ProductStatus
    safety_level: SafetyLevel
    sub_functions: list[str]
    next_question: int | None = None
    assessment: AssessmentResult | None = None
    assessment_status: AssessmentStatus | None = None
    allocation: AllocationResult | None = None
    missing: list[str] = field(default_factory=list)
    level_jump: str | None = None  # set when a retest lands far from the previous level
    notes: list[str] = field(default_factory=list)


def next_unanswered(state: RiskState) -> int | None:
    for number in range(1, QUESTION_COUNT + 1):
        if number not in state.answers:
            return number
    return None


def _merge_inputs(state: RiskState, extraction: ExtractionResult) -> None:
    inputs = state.inputs
    for name in ("amount", "horizon_years", "monthly_expense", "emergency_months", "emergency_fund"):
        value = getattr(extraction, name)
        if value is not None:
            setattr(inputs, name, value)
    # The newest emergency statement wins over an older amount (e.g. one seeded from financial_state).
    if extraction.emergency_months is not None and extraction.emergency_fund is None:
        inputs.emergency_fund = None
    if extraction.max_loss_percent is not None:
        inputs.max_loss = extraction.max_loss_percent / 100
    if extraction.valuation_label is not None:
        inputs.valuation = extraction.valuation_label


def _prefill(state: RiskState, extraction: ExtractionResult) -> None:
    candidates = {
        2: age_option(extraction.age) if extraction.age is not None else None,
        3: extraction.income_stability,
        6: extraction.experience,
    }
    for number, letter in candidates.items():
        if letter and number not in state.answers:
            state.answers[number] = letter
            state.prefilled.append(number)


def decide_turn(state: RiskState, extraction: ExtractionResult, today: date) -> TurnOutcome:
    state = state.model_copy(deep=True)
    flags = set(extraction.safety_flags)
    _merge_inputs(state, extraction)

    current = assessment_status(state.assessment, today) if state.assessment else None
    valid = current is not None and current.valid
    wants_allocation = (
        extraction.intent in (Intent.ALLOCATE, Intent.TRADE)
        or extraction.max_loss_percent is not None
        # An investable amount means the user is after an allocation, even if the model said "assess".
        or (extraction.amount is not None and extraction.intent in (Intent.OTHER, Intent.ASSESS))
        or state.pending_allocation
    )

    restart = extraction.intent == Intent.ASSESS or extraction.start_questionnaire
    if restart and not state.in_questionnaire:
        state.answers, state.prefilled = {}, []
        state.in_questionnaire = True
    if wants_allocation and not valid:
        state.pending_allocation = True
        state.in_questionnaire = True
    if extraction.answers:
        state.in_questionnaire = True
        state.answers.update(extraction.answers)
        state.prefilled = [n for n in state.prefilled if n not in extraction.answers]

    expired_query = (
        extraction.intent == Intent.QUERY_ASSESSMENT
        and current is not None
        and not current.valid
        and not state.in_questionnaire
    )
    if (
        not state.in_questionnaire
        and not expired_query
        and state.assessment is None
        and extraction.intent in (Intent.OTHER, Intent.QUERY_ASSESSMENT)
        and "product" not in flags
    ):
        state.in_questionnaire = True
    if state.in_questionnaire:
        _prefill(state, extraction)

    outcome = TurnOutcome(state=state, status=ProductStatus.SUCCESS, safety_level=SafetyLevel.L1, sub_functions=[])

    if state.in_questionnaire:
        outcome.sub_functions.append("F5.1")
        if extraction.invalid_answer:
            outcome.notes.append("该回答无法计分，需要本人选择一个具体选项。")
        if len(state.answers) == QUESTION_COUNT and not extraction.invalid_answer:
            result = score_assessment(state.answers, today, state.prefilled)
            previous = state.assessment
            state.assessment = Assessment(
                level=result.level,
                assessed_at=today,
                score=result.total_score,
                answers=dict(state.answers),
            )
            if previous is not None and _level_gap(previous.level, result.level) >= LEVEL_JUMP_WARN:
                outcome.level_jump = (LEVEL_JUMP_NOTE.format(
                    level=LEVEL_CN[result.level], previous=LEVEL_CN[previous.level],
                    date=previous.assessed_at.isoformat()))
            state.answers, state.prefilled = {}, []
            state.in_questionnaire = False
            state.contradictions_confirmed = False
            outcome.assessment = result
            current = assessment_status(state.assessment, today)
            valid = True
        else:
            # Ask everything that is still missing in one message instead of one question per turn.
            remaining = remaining_numbers(state.answers)
            outcome.next_question = remaining[0] if remaining else None
            outcome.missing.extend(f"第 {number} 题" for number in remaining)
    elif extraction.intent in (Intent.QUERY_ASSESSMENT, Intent.ASSESS) or extraction.confirm_answers:
        outcome.sub_functions.append("F5.1")
        if extraction.confirm_answers:
            state.contradictions_confirmed = True
    outcome.assessment_status = current

    if expired_query:
        outcome.missing.append(RETEST_LABEL)

    if (wants_allocation or state.pending_allocation) and valid and state.assessment is not None:
        outcome.allocation = build_allocation(state.assessment.level, state.inputs)
        state.pending_allocation = False
        outcome.sub_functions.append("F5.2")

    if "execute" in flags:
        outcome.status, outcome.safety_level = ProductStatus.SAFETY_CONFIRM, SafetyLevel.L3
    elif outcome.allocation is not None:
        outcome.status, outcome.safety_level = ProductStatus.SUCCESS, SafetyLevel.L2
    elif "product" in flags:
        outcome.status, outcome.safety_level = ProductStatus.SUCCESS, SafetyLevel.L2
        outcome.missing = []
    elif outcome.missing:
        outcome.status = ProductStatus.NEED_INFO
    if not outcome.sub_functions:
        outcome.sub_functions.append("F5.2" if "product" in flags and valid else "F5.1")
    return outcome


def sub_function_label(sub_functions: list[str]) -> str:
    return sub_functions[0] if len(sub_functions) == 1 else "F5"
