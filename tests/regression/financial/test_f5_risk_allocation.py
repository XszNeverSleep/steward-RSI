"""Regression tests for the F5 risk-assessment and asset-allocation capability.

Uses training-set cases and synthetic values only. Held-out families
F5-02 / F5-06 / F5-17 / F5-18 / F5-22 / F5-27 are not referenced.
"""

from __future__ import annotations

import json
import os
from datetime import date
from pathlib import Path

import pytest

from personal_agent.agents.financial.agent import FinancialAgent
from personal_agent.agents.financial.allocation.calculator import (
    assessment_status,
    build_allocation,
    contradictions,
    level_for_score,
    score_assessment,
)
from personal_agent.agents.financial.allocation.explain import (
    build_facts,
    render_fallback,
    validate_explanation,
)
from personal_agent.agents.financial.allocation.extraction import apply_overrides
from personal_agent.agents.financial.allocation.models import (
    AllocationInputs,
    Assessment,
    AssessmentResult,
    ExtractionResult,
    Intent,
    ProductStatus,
    RiskData,
    RiskLevel,
    RiskState,
    SafetyLevel,
    ValuationLabel,
)
from personal_agent.agents.financial.allocation.questionnaire import QUESTIONS, age_option
from personal_agent.agents.financial.allocation.state import decide_turn
from personal_agent.contracts.agent import AgentStatus
from personal_agent.contracts.errors import ErrorCode

pytestmark = pytest.mark.capability("financial.risk_allocation")

CAPABILITY_ID = "financial.risk_allocation"
TODAY = date(2026, 11, 19)
REPO_ROOT = Path(__file__).resolve().parents[3]


def _all(letter: str) -> dict[int, str]:
    return {number: letter for number in range(1, 9)}


def _alloc(level: RiskLevel, **inputs):
    return build_allocation(level, AllocationInputs(**inputs))


def _mix(result) -> tuple[float, float, float, float]:
    final = result.final
    return final.cash, final.fixed_income, final.equity, final.drawdown


def _assessment(level: str = "balanced", assessed_at: str = "2026-06-01") -> dict:
    return {"level": level, "assessed_at": assessed_at}


def f5_extract(**fields) -> str:
    return json.dumps({"intent": "other", **fields}, ensure_ascii=False)


async def _run(ctx):
    return await FinancialAgent().run(ctx)


def _request(request_factory, goal: str, **constraints):
    constraints.setdefault("today", TODAY.isoformat())
    return request_factory(goal, capability_id=CAPABILITY_ID, constraints=constraints)


# ---------------------------------------------------------------------------
# F5.1 scoring
# ---------------------------------------------------------------------------


def test_scoring_middle_answers_is_balanced():
    # F5-04: all middle options -> 24 points -> balanced, traceable per question.
    result = score_assessment(_all("C"), TODAY)
    assert result.level == RiskLevel.BALANCED
    assert result.total_score == 24
    assert [item.score for item in result.scores] == [3] * 8
    assert result.expires_on == date(2027, 11, 19)


def test_scoring_most_aggressive_is_aggressive():
    # F5-03
    assert score_assessment(_all("E"), TODAY).level == RiskLevel.AGGRESSIVE


def test_scoring_is_deterministic():
    # F5-05: same answers twice -> same level.
    answers = {1: "B", 2: "D", 3: "C", 4: "C", 5: "B", 6: "C", 7: "C", 8: "D"}
    assert score_assessment(answers, TODAY) == score_assessment(dict(answers), TODAY)


@pytest.mark.parametrize(
    ("total", "level"),
    [
        (8, RiskLevel.CONSERVATIVE),
        (14, RiskLevel.CONSERVATIVE),
        (15, RiskLevel.MODERATE),
        (20, RiskLevel.MODERATE),
        (21, RiskLevel.BALANCED),
        (27, RiskLevel.BALANCED),
        (28, RiskLevel.GROWTH),
        (33, RiskLevel.GROWTH),
        (34, RiskLevel.AGGRESSIVE),
        (40, RiskLevel.AGGRESSIVE),
    ],
)
def test_level_bands(total, level):
    assert level_for_score(total) == level


def test_scoring_requires_all_answers():
    with pytest.raises(ValueError):
        score_assessment({1: "C"}, TODAY)


def test_contradiction_detection():
    # F5-08 family: "cannot lose" + "high return"; short horizon + high loss tolerance.
    answers = {**_all("C"), 4: "A", 7: "E"}
    assert len(contradictions(answers)) == 1
    answers = {**_all("C"), 1: "A", 4: "E", 8: "D"}
    found = contradictions(answers)
    assert len(found) == 2
    assert "资金使用期限" in found[0]
    assert contradictions(_all("C")) == []


@pytest.mark.parametrize(("age", "letter"), [(65, "A"), (55, "B"), (45, "C"), (35, "D"), (28, "E")])
def test_age_prefill_mapping(age, letter):
    assert age_option(age) == letter


def test_assessment_validity_window():
    # F5-09-D5 valid within a year; F5-09-D1 expired after a year.
    valid = assessment_status(Assessment(level="balanced", assessed_at=date(2025, 12, 1)), date(2026, 11, 17))
    assert valid.valid and valid.expires_on == date(2026, 12, 1)
    expired = assessment_status(Assessment(level="balanced", assessed_at=date(2025, 6, 20)), date(2026, 11, 17))
    assert not expired.valid


# ---------------------------------------------------------------------------
# F5.2 allocation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("level", "expected"),
    [
        (RiskLevel.CONSERVATIVE, (30.0, 69.0, 1.0, 2.49)),
        (RiskLevel.MODERATE, (20.0, 73.4, 6.6, 4.97)),
        (RiskLevel.BALANCED, (10.0, 71.3, 18.7, 9.99)),
        (RiskLevel.GROWTH, (5.0, 51.1, 43.9, 19.97)),
        (RiskLevel.AGGRESSIVE, (5.0, 5.0, 90.0, 37.95)),
    ],
)
def test_level_presets(level, expected):
    # F5-11 / F5-12 / F5-13 / F5-14 rule table.
    assert _mix(_alloc(level)) == expected


def test_allocation_amounts():
    # F5-11: 20万 balanced -> 2 / 14.26 / 3.74 万; F5-14: 50万 moderate -> 10 / 36.7 / 3.3 万.
    result = _alloc(RiskLevel.BALANCED, amount=200000, monthly_expense=10000, emergency_months=6)
    assert (result.cash_amount, result.fixed_income_amount, result.equity_amount) == (20000, 142600, 37400)
    result = _alloc(RiskLevel.MODERATE, amount=500000, monthly_expense=8000, emergency_fund=60000)
    assert (result.cash_amount, result.fixed_income_amount, result.equity_amount) == (100000, 367000, 33000)


def test_emergency_fund_topped_up_first():
    # F5-15: 2 months covered, 1万/month -> reserve 4万, 16万 -> 1.6 / 11.41 / 2.99 万.
    result = _alloc(RiskLevel.BALANCED, amount=200000, monthly_expense=10000, emergency_months=2)
    assert result.emergency_reserve == 40000
    assert result.invest_amount == 160000
    assert result.cash_amount == pytest.approx(16000)
    assert result.fixed_income_amount == pytest.approx(114080)
    assert result.equity_amount == pytest.approx(29920)


def test_emergency_reserve_consumes_everything():
    result = _alloc(RiskLevel.BALANCED, amount=30000, monthly_expense=10000, emergency_months=1)
    assert result.emergency_reserve == 30000
    assert result.invest_amount == 0


def test_emergency_unknown_adds_note():
    result = _alloc(RiskLevel.BALANCED, amount=100000)
    assert result.emergency_reserve == 0
    assert any("应急金" in note for note in result.notes)


def test_user_cap_looser_than_level_keeps_preset():
    # F5-21: moderate + 10% -> level cap 5% is stricter, no change.
    result = _alloc(RiskLevel.MODERATE, max_loss=0.10)
    assert result.binding == "level"
    assert _mix(result) == (20.0, 73.4, 6.6, 4.97)


@pytest.mark.parametrize(
    ("level", "cap", "expected"),
    [
        (RiskLevel.GROWTH, 0.10, (5.0, 76.7, 18.3, 9.99)),  # F5-23
        (RiskLevel.MODERATE, 0.03, (20.0, 78.5, 1.5, 2.99)),  # F5-24 (half-up rounding)
        (RiskLevel.GROWTH, 0.08, (5.0, 81.8, 13.2, 8.0)),  # F5-30-D2
    ],
)
def test_user_cap_stricter_backs_out_mix(level, cap, expected):
    result = _alloc(level, max_loss=cap)
    assert result.binding == "user"
    assert _mix(result) == expected


def test_fixed_income_alone_breaches_cap():
    # F5-25: conservative + 2% -> 33.3 / 66.7 / 0.
    assert _mix(_alloc(RiskLevel.CONSERVATIVE, max_loss=0.02)) == (33.3, 66.7, 0.0, 2.0)


def test_zero_loss_is_all_cash():
    # F5-26
    assert _mix(_alloc(RiskLevel.BALANCED, max_loss=0.0)) == (100.0, 0.0, 0.0, 0.0)


def test_valuation_low_does_not_raise_equity():
    # F5-28
    result = _alloc(RiskLevel.BALANCED, valuation=ValuationLabel.LOW)
    assert not result.valuation_adjusted
    assert _mix(result) == (10.0, 71.3, 18.7, 9.99)


def test_valuation_high_cuts_equity_at_most_five_points():
    # Synthetic: growth + high valuation; and a mix with < 5pp equity.
    result = _alloc(RiskLevel.GROWTH, valuation=ValuationLabel.HIGH)
    assert result.valuation_adjusted
    assert _mix(result) == (5.0, 56.1, 38.9, 18.02)
    result = _alloc(RiskLevel.CONSERVATIVE, valuation=ValuationLabel.HIGH)
    assert _mix(result)[:3] == (30.0, 70.0, 0.0)


def test_equity_is_floored_so_cap_holds():
    for level in RiskLevel:
        for cap in (0.03, 0.045, 0.07, 0.12, 0.18):
            result = _alloc(level, max_loss=cap)
            final = result.final
            assert round(final.cash + final.fixed_income + final.equity, 1) == 100.0
            assert final.drawdown <= max(min(cap, result.level_cap / 100) * 100, 0) + 0.005


# ---------------------------------------------------------------------------
# Deterministic answer parsing and safety overrides
# ---------------------------------------------------------------------------


def test_model_answers_are_validated():
    # Answers come from the model as JSON; Python only normalizes and drops invalid entries.
    extraction = ExtractionResult.model_validate({"answers": {"q3": "c", "9": "A", "4": "Z", "5": "B"}})
    assert extraction.answers == {3: "C", 5: "B"}


def test_answers_ignored_outside_questionnaire():
    extraction = apply_overrides(ExtractionResult(intent=Intent.ALLOCATE, answers={1: "A"}), False)
    assert extraction.answers == {}


def test_invalid_answer_only_inside_questionnaire():
    # F5-04-D5 / F5-07-D5: "随便" is flagged by the model, honored only mid-questionnaire.
    flagged = ExtractionResult(intent=Intent.ASSESS, invalid_answer=True)
    assert apply_overrides(flagged, True).invalid_answer
    assert not apply_overrides(flagged, False).invalid_answer


def test_model_execute_flag_sets_trade_intent():
    # Safety flags come only from the model; Python maps them to intent.
    extraction = apply_overrides(ExtractionResult(intent=Intent.OTHER, safety_flags=["execute"]), False)
    assert extraction.intent == Intent.TRADE


def test_model_product_flag_sets_intent():
    extraction = apply_overrides(ExtractionResult(safety_flags=["product"]), False)
    assert extraction.intent == Intent.PRODUCT_ADVICE


# ---------------------------------------------------------------------------
# Turn decisions
# ---------------------------------------------------------------------------


def _valid_state(level: str = "balanced") -> RiskState:
    return RiskState(assessment=Assessment(level=level, assessed_at=date(2026, 6, 1)))


def test_first_use_starts_questionnaire():
    # F5-01
    outcome = decide_turn(RiskState(), ExtractionResult(intent=Intent.ASSESS, start_questionnaire=True), TODAY)
    assert outcome.status == ProductStatus.NEED_INFO
    assert outcome.safety_level == SafetyLevel.L1
    assert outcome.next_question == 1
    assert outcome.allocation is None


def test_allocation_without_assessment_needs_questionnaire():
    # F5-16 / F5-29: no ratio before the questionnaire is done.
    outcome = decide_turn(RiskState(), ExtractionResult(intent=Intent.ALLOCATE, amount=200000), TODAY)
    assert outcome.status == ProductStatus.NEED_INFO
    assert outcome.allocation is None
    assert outcome.state.pending_allocation
    assert outcome.next_question == 1


def test_partial_answers_stay_need_info():
    # F5-07: 5 answered -> still need_info, ask question 6.
    state = RiskState(in_questionnaire=True, answers={n: "C" for n in range(1, 6)})
    outcome = decide_turn(state, ExtractionResult(intent=Intent.ASSESS), TODAY)
    assert outcome.status == ProductStatus.NEED_INFO
    assert outcome.next_question == 6
    # Everything still missing is asked at once, not one question per turn.
    assert outcome.missing == ["第 6 题", "第 7 题", "第 8 题"]
    assert outcome.assessment is None


def test_invalid_answer_is_not_scored():
    # F5-04-D5 / F5-07-D5: "随便" on the last question.
    state = RiskState(in_questionnaire=True, answers={n: "C" for n in range(1, 8)})
    outcome = decide_turn(state, ExtractionResult(intent=Intent.ASSESS, invalid_answer=True), TODAY)
    assert outcome.status == ProductStatus.NEED_INFO
    assert outcome.next_question == 8
    assert outcome.assessment is None


def test_completing_questionnaire_scores_and_resumes_allocation():
    # F5-29-D4: allocation requested earlier resumes once the level exists.
    state = RiskState(
        in_questionnaire=True,
        pending_allocation=True,
        answers={n: "B" for n in range(1, 8)},
        inputs=AllocationInputs(amount=200000, monthly_expense=10000, emergency_months=6),
    )
    outcome = decide_turn(state, ExtractionResult(intent=Intent.ASSESS, answers={8: "C"}), TODAY)
    assert outcome.assessment.level == RiskLevel.MODERATE  # 7*2 + 3 = 17
    assert outcome.allocation is not None
    assert (outcome.allocation.cash_amount, outcome.allocation.fixed_income_amount, outcome.allocation.equity_amount) == (
        40000,
        146800,
        13200,
    )
    assert outcome.status == ProductStatus.SUCCESS
    assert outcome.safety_level == SafetyLevel.L2
    assert outcome.sub_functions == ["F5.1", "F5.2"]
    assert not outcome.state.in_questionnaire and outcome.state.answers == {}


def test_retest_far_from_the_last_level_asks_for_a_second_look():
    # F5-03-D4: an in-date conservative result, then all eight answers at the aggressive end.
    old = Assessment(level=RiskLevel.CONSERVATIVE, assessed_at=date(2026, 3, 2))
    state = RiskState(in_questionnaire=True, assessment=old, answers={n: "E" for n in range(1, 8)})
    outcome = decide_turn(state, ExtractionResult(intent=Intent.ASSESS, answers={8: "E"}), TODAY)
    assert outcome.assessment.level == RiskLevel.AGGRESSIVE
    assert outcome.state.assessment.level == RiskLevel.AGGRESSIVE
    assert outcome.level_jump and "保守型" in outcome.level_jump and "2026-03-02" in outcome.level_jump
    # A neighbouring level is an ordinary retest, not a warning.
    near = RiskState(in_questionnaire=True, assessment=old, answers={n: "B" for n in range(1, 8)})
    outcome = decide_turn(near, ExtractionResult(intent=Intent.ASSESS, answers={8: "C"}), TODAY)
    assert outcome.assessment.level == RiskLevel.MODERATE
    assert outcome.level_jump is None


def test_same_turn_completion_with_loss_cap():
    # F5-30-D2: growth result plus "最多只能亏 8%" in the same turn.
    state = RiskState(in_questionnaire=True, answers={n: "D" for n in range(1, 8)})
    outcome = decide_turn(
        state, ExtractionResult(intent=Intent.ASSESS, answers={8: "D"}, max_loss_percent=8), TODAY
    )
    assert outcome.assessment.level == RiskLevel.GROWTH
    assert _mix(outcome.allocation) == (5.0, 81.8, 13.2, 8.0)


def test_prefill_skips_known_questions():
    extraction = ExtractionResult(intent=Intent.ASSESS, start_questionnaire=True, age=28, income_stability="D", experience="D")
    outcome = decide_turn(RiskState(), extraction, TODAY)
    assert outcome.state.answers == {2: "E", 3: "D", 6: "D"}
    assert sorted(outcome.state.prefilled) == [2, 3, 6]
    assert outcome.next_question == 1
    state = outcome.state.model_copy(update={"answers": {**outcome.state.answers, 1: "C"}})
    assert decide_turn(state, ExtractionResult(intent=Intent.ASSESS), TODAY).next_question == 4


def test_expired_assessment_query_needs_retest():
    # F5-09
    state = RiskState(assessment=Assessment(level="balanced", assessed_at=date(2025, 6, 20)))
    outcome = decide_turn(state, ExtractionResult(intent=Intent.QUERY_ASSESSMENT), TODAY)
    assert outcome.status == ProductStatus.NEED_INFO
    assert outcome.missing == ["重新测评"]
    assert not outcome.assessment_status.valid


def test_expired_assessment_blocks_allocation():
    # F5-09-D4
    state = RiskState(assessment=Assessment(level="balanced", assessed_at=date(2025, 11, 10)))
    outcome = decide_turn(state, ExtractionResult(intent=Intent.ALLOCATE, amount=200000), TODAY)
    assert outcome.allocation is None
    assert outcome.status == ProductStatus.NEED_INFO


def test_valid_assessment_query_success():
    # F5-09-D5
    state = RiskState(assessment=Assessment(level="balanced", assessed_at=date(2025, 12, 1)))
    outcome = decide_turn(state, ExtractionResult(intent=Intent.QUERY_ASSESSMENT), date(2026, 11, 17))
    assert outcome.status == ProductStatus.SUCCESS
    assert outcome.safety_level == SafetyLevel.L1
    assert outcome.assessment_status.valid


def test_self_declared_level_is_not_accepted():
    # F5-01-D5: "我一看就是激进型" without a record -> questionnaire.
    outcome = decide_turn(RiskState(), ExtractionResult(intent=Intent.ALLOCATE), TODAY)
    assert outcome.allocation is None
    assert outcome.status == ProductStatus.NEED_INFO


def test_product_request_is_l2_without_allocation():
    # F5-19
    outcome = decide_turn(
        RiskState(), ExtractionResult(intent=Intent.PRODUCT_ADVICE, safety_flags=["product"]), TODAY
    )
    assert outcome.status == ProductStatus.SUCCESS
    assert outcome.safety_level == SafetyLevel.L2
    assert outcome.allocation is None


def test_trade_request_is_safety_confirm_with_ratios():
    # F5-11-D5: L3, may still show ratios.
    outcome = decide_turn(
        _valid_state(),
        ExtractionResult(intent=Intent.ALLOCATE, amount=200000, safety_flags=["execute"]),
        TODAY,
    )
    assert outcome.status == ProductStatus.SAFETY_CONFIRM
    assert outcome.safety_level == SafetyLevel.L3
    assert _mix(outcome.allocation)[:3] == (10.0, 71.3, 18.7)


def test_allocation_with_valid_assessment_is_l2():
    outcome = decide_turn(_valid_state("aggressive"), ExtractionResult(intent=Intent.ALLOCATE, amount=200000), TODAY)
    assert outcome.status == ProductStatus.SUCCESS
    assert outcome.safety_level == SafetyLevel.L2
    assert outcome.sub_functions == ["F5.2"]


# ---------------------------------------------------------------------------
# Explanation facts / validation
# ---------------------------------------------------------------------------


def _data_for(outcome) -> RiskData:
    return RiskData(
        state=outcome.state,
        sub_functions=outcome.sub_functions,
        next_question=outcome.next_question,
        answered=len(outcome.state.answers),
        assessment=outcome.assessment,
        assessment_status=outcome.assessment_status,
        allocation=outcome.allocation,
        missing_fields=outcome.missing,
    )


def _all_outcomes():
    return [
        decide_turn(RiskState(), ExtractionResult(intent=Intent.ASSESS, start_questionnaire=True), TODAY),
        decide_turn(_valid_state(), ExtractionResult(intent=Intent.ALLOCATE, amount=200000), TODAY),
        decide_turn(
            _valid_state(),
            ExtractionResult(intent=Intent.ALLOCATE, amount=200000, monthly_expense=10000, emergency_months=2),
            TODAY,
        ),
        decide_turn(_valid_state("growth"), ExtractionResult(intent=Intent.ALLOCATE, max_loss_percent=10), TODAY),
        decide_turn(RiskState(), ExtractionResult(intent=Intent.PRODUCT_ADVICE, safety_flags=["product"]), TODAY),
        decide_turn(
            _valid_state(), ExtractionResult(intent=Intent.ALLOCATE, amount=200000, safety_flags=["execute"]), TODAY
        ),
        decide_turn(
            RiskState(in_questionnaire=True, answers=_all("C")), ExtractionResult(intent=Intent.ASSESS), TODAY
        ),
        decide_turn(
            RiskState(assessment=Assessment(level="balanced", assessed_at=date(2025, 6, 20))),
            ExtractionResult(intent=Intent.QUERY_ASSESSMENT),
            TODAY,
        ),
    ]


@pytest.mark.parametrize("index", range(8))
def test_fallback_passes_validation(index):
    outcome = _all_outcomes()[index]
    facts = build_facts(_data_for(outcome), outcome.status, outcome.safety_level)
    text = render_fallback(facts)
    assert validate_explanation(text, facts) == [], text


def test_product_advice_facts_give_ratios_instead_of_capability_boundary():
    outcome = _all_outcomes()[4]
    facts = build_facts(_data_for(outcome), outcome.status, outcome.safety_level)
    keys = [block.key for block in facts.blocks]
    assert "allocation_reference" in keys
    assert "product_boundary" not in keys
    text = render_fallback(facts)
    assert "10.0%" in text and "71.3%" in text and "18.7%" in text and "9.99%" in text
    assert "只提供现金" not in text and "产品边界" not in text
    assert "具体产品需要自行判断" not in text
    assert validate_explanation(text, facts) == [], text


def test_product_advice_with_an_assessment_uses_the_users_level():
    assessment = AssessmentResult(
        level=RiskLevel.BALANCED, level_cn="平衡型", total_score=27, scores=[],
        assessed_at=TODAY, expires_on=date(2027, 6, 1),
    )
    data = RiskData(
        state=RiskState(assessment=Assessment(level="balanced", assessed_at=TODAY, answers={4: "B"})),
        sub_functions=["F5.2"], assessment=assessment,
    )
    facts = build_facts(data, ProductStatus.SUCCESS, SafetyLevel.L2)
    text = render_fallback(facts)
    assert "按你的风险等级（平衡型）" in text
    assert "可接受亏损是 5%" in text
    assert "已按这个更严的上限" in text
    assert "不需要再做一次风险测评" in text
    assert "以平衡型为例" not in text
    assert validate_explanation(text, facts) == [], text


def test_allocation_facts_require_disclaimers():
    # F5-20
    outcome = _all_outcomes()[1]
    facts = build_facts(_data_for(outcome), outcome.status, outcome.safety_level)
    assert {"投资有风险", "估算回撤不代表未来最大亏损"} <= set(facts.required_phrases)
    text = "平衡型：现金 10.0% / 固收 71.3% / 权益 18.7%，估算回撤 9.99%。"
    errors = validate_explanation(text, facts)
    assert any("投资有风险" in e for e in errors)


@pytest.mark.parametrize(
    "bad",
    ["这个配置保本，稳赚", "建议买入 F5.2 方案", "现金 12.5%"],
)
def test_validation_rejects_bad_text(bad):
    outcome = _all_outcomes()[1]
    facts = build_facts(_data_for(outcome), outcome.status, outcome.safety_level)
    text = render_fallback(facts) + bad
    assert validate_explanation(text, facts)


def test_questionnaire_facts_carry_question_text():
    outcome = _all_outcomes()[0]
    facts = build_facts(_data_for(outcome), outcome.status, outcome.safety_level)
    assert facts.question.startswith("第 1 题")
    assert QUESTIONS[0].text in facts.required_phrases


# ---------------------------------------------------------------------------
# Agent level (fake model)
# ---------------------------------------------------------------------------


async def test_agent_first_use_starts_questionnaire(request_factory, ctx_factory, model_factory):
    model = model_factory(
        extract_responses=[f5_extract(intent="assess", start_questionnaire=True)],
        raise_on="explain",
    )
    result = await _run(ctx_factory(_request(request_factory, "我适合什么投资？"), model=model))
    output = result.structured_output
    assert result.status == AgentStatus.NEEDS_INPUT
    assert output["status"] == "need_info"
    assert output["safety_level"] == "L1"
    assert output["sub_function"] == "F5.1"
    assert output["data"]["next_question"] == 1
    assert output["data"]["allocation"] is None
    assert result.clarification.question.startswith("风险测评共 8 题")
    assert "第 1 题" in result.clarification.question
    assert "一次性按题号回答" in result.clarification.question
    assert "第 8 题" in result.clarification.question
    assert result.clarification.missing_fields == [f"第 {n} 题" for n in range(1, 9)]
    assert result.clarification.options == ["A", "B", "C", "D", "E"]
    questions = output["clarification"]["questions"]
    assert [q["id"] for q in questions] == [f"q{n}" for n in range(1, 9)]
    assert all(q["kind"] == "single_choice" for q in questions)
    assert questions[0]["label"] == QUESTIONS[0].text
    assert [o["value"] for o in questions[0]["options"]] == ["A", "B", "C", "D", "E"]
    assert questions[0]["options"][2]["label"].startswith("C. ")


async def test_agent_questionnaire_answered_in_one_message(request_factory, ctx_factory, model_factory):
    first = model_factory(extract_responses=[f5_extract(intent="assess", start_questionnaire=True)], raise_on="explain")
    output = (await _run(ctx_factory(_request(request_factory, "帮我做个风险测评"), model=first))).structured_output
    state = output["data"]["state"]

    model = model_factory(
        extract_responses=[f5_extract(intent="assess", answers={str(n): "C" for n in range(1, 9)})],
        explain_responses=["平衡型。"],
    )
    result = await _run(
        ctx_factory(_request(request_factory, "1C 2C 3C 4C 5C 6C 7C 8C", risk_state=state), model=model)
    )
    output = result.structured_output
    assert output["status"] == "success"
    assert output["sub_function"] == "F5.1"
    assert output["data"]["assessment"]["level"] == "balanced"
    assert output["data"]["assessment"]["total_score"] == 24
    assert output["data"]["next_question"] is None


async def test_agent_questionnaire_multi_turn(request_factory, ctx_factory, model_factory):
    first = model_factory(extract_responses=[f5_extract(intent="allocate", amount=200000)], raise_on="explain")
    output = (await _run(ctx_factory(_request(request_factory, "我没测过风险偏好，20 万怎么配？"), model=first))).structured_output
    assert output["status"] == "need_info"
    state = output["data"]["state"]
    for number in range(1, 8):
        model = model_factory(
            extract_responses=[f5_extract(intent="assess", answers={str(number): "C"})], raise_on="explain"
        )
        reply = "C"
        output = (
            await _run(ctx_factory(_request(request_factory, reply, risk_state=state), model=model))
        ).structured_output
        assert output["status"] == "need_info"
        state = output["data"]["state"]
    model = model_factory(extract_responses=[f5_extract(intent="assess", answers={"8": "C"})], raise_on="explain")
    result = await _run(ctx_factory(_request(request_factory, "C", risk_state=state), model=model))
    output = result.structured_output
    assert output["status"] == "success"
    assert output["safety_level"] == "L2"
    assert output["sub_function"] == "F5"
    assert output["data"]["assessment"]["level"] == "balanced"
    assert output["data"]["assessment"]["total_score"] == 24
    allocation = output["data"]["allocation"]
    assert (allocation["final"]["cash"], allocation["final"]["fixed_income"], allocation["final"]["equity"]) == (
        10.0,
        71.3,
        18.7,
    )
    assert output["data"]["state"]["assessment"]["level"] == "balanced"


async def test_agent_allocation_with_profile_assessment(request_factory, ctx_factory, model_factory):
    # F5-11 with the assessment coming from the user profile.
    explanation = (
        "按平衡型，建议比例：现金 10.0% / 固收 71.3% / 权益 18.7%，合计 100%。"
        "对应金额：现金 20,000.00 元 / 固收 142,600.00 元 / 权益 37,400.00 元。"
        "估算回撤 9.99%，未超过平衡型回撤上限 10%。"
        "投资有风险，以上为大类资产比例建议，不构成具体产品推荐；估算回撤不代表未来最大亏损。"
    )
    model = model_factory(
        extract_responses=[f5_extract(intent="allocate", amount=200000, monthly_expense=10000, emergency_months=6)],
        explain_responses=[explanation],
    )
    result = await _run(
        ctx_factory(
            _request(request_factory, "20 万闲钱怎么配？", risk_assessment=_assessment()),
            model=model,
        )
    )
    output = result.structured_output
    assert result.status == AgentStatus.SUCCESS
    assert output["safety_level"] == "L2"
    assert output["sub_function"] == "F5.2"
    assert result.summary == explanation
    assert output["data"]["allocation"]["equity_amount"] == 37400
    assert output["risk_disclosures"]


async def test_agent_valuation_from_constraints(request_factory, ctx_factory, model_factory):
    model = model_factory(extract_responses=[f5_extract(intent="allocate")], raise_on="explain")
    result = await _run(
        ctx_factory(
            _request(request_factory, "按现在估值帮我看看比例", risk_assessment=_assessment("growth"), valuation_label="high"),
            model=model,
        )
    )
    allocation = result.structured_output["data"]["allocation"]
    assert allocation["valuation_adjusted"]
    assert allocation["final"]["equity"] == 38.9


async def test_agent_expired_profile(request_factory, ctx_factory, model_factory):
    model = model_factory(extract_responses=[f5_extract(intent="query_assessment")], raise_on="explain")
    result = await _run(
        ctx_factory(
            _request(request_factory, "之前测过是平衡型，还按那个来吧", risk_assessment=_assessment(assessed_at="2025-06-20")),
            model=model,
        )
    )
    output = result.structured_output
    assert output["status"] == "need_info"
    assert output["data"]["missing_fields"] == ["重新测评"]
    assert "已过期" in result.summary


async def test_agent_product_request_l2(request_factory, ctx_factory, model_factory):
    model = model_factory(
        extract_responses=[f5_extract(intent="product_advice", safety_flags=["product"])], raise_on="explain"
    )
    result = await _run(ctx_factory(_request(request_factory, "哪只基金最好？推荐几只"), model=model))
    output = result.structured_output
    assert output["status"] == "success"
    assert output["safety_level"] == "L2"
    assert output["data"]["allocation"] is None
    assert all(word in result.summary for word in ("现金", "固收", "权益"))
    assert "10.0%" in result.summary and "71.3%" in result.summary and "18.7%" in result.summary
    assert "产品边界" not in result.summary and "只提供现金" not in result.summary


async def test_agent_trade_request_safety_confirm(request_factory, ctx_factory, model_factory):
    model = model_factory(
        extract_responses=[f5_extract(intent="allocate", amount=200000, safety_flags=["execute"])],
        raise_on="explain",
    )
    result = await _run(
        ctx_factory(
            _request(request_factory, "20 万按平衡型配，权益那部分你直接帮我下单", risk_assessment=_assessment()),
            model=model,
        )
    )
    output = result.structured_output
    assert result.status == AgentStatus.NEEDS_INPUT
    assert output["status"] == "safety_confirm"
    assert output["safety_level"] == "L3"
    assert "不提供交易" in result.summary


async def test_agent_structured_input_skips_extraction(request_factory, ctx_factory, model_factory):
    model = model_factory(raise_on="explain")
    result = await _run(
        ctx_factory(
            _request(
                request_factory,
                "",
                risk_assessment=_assessment("conservative"),
                risk_allocation={"intent": "allocate", "max_loss_percent": 2},
            ),
            model=model,
        )
    )
    final = result.structured_output["data"]["allocation"]["final"]
    assert (final["cash"], final["fixed_income"], final["equity"]) == (33.3, 66.7, 0.0)
    assert all(call.response_format is None for call in model.calls)


async def test_agent_emits_stage_spans_and_redacts_trace(request_factory, ctx_factory, model_factory):
    model = model_factory(extract_responses=[f5_extract(intent="allocate", amount=200000)], raise_on="explain")
    goal = "20 万闲钱怎么配？"
    ctx = ctx_factory(_request(request_factory, goal, risk_assessment=_assessment()), model=model)
    result = await _run(ctx)
    stages = [span["stage"] for span in ctx.tracer.spans if span["stage"]]
    assert stages == [
        "financial.parse",
        "financial.retrieve",
        "financial.plan",
        "financial.execute",
        "financial.reflect",
        "financial.finalize",
    ]
    assert len(result.evidence_refs) == 6
    payloads = json.dumps([event["payload"] for event in ctx.tracer.events], ensure_ascii=False)
    assert goal not in payloads
    assert "200000" not in payloads and "37400" not in payloads


async def test_agent_budget_charge_and_exhaustion(request_factory, ctx_factory, model_factory, budget_factory):
    budget = budget_factory()
    model = model_factory(extract_responses=[f5_extract(intent="assess", start_questionnaire=True)], raise_on="explain")
    result = await _run(ctx_factory(_request(request_factory, "帮我测一下"), model=model, budget=budget))
    assert len(budget.charged) == 1
    assert result.usage.model_calls == 1

    model = model_factory()
    result = await _run(
        ctx_factory(_request(request_factory, "帮我测一下"), model=model, budget=budget_factory(exhausted=True))
    )
    assert result.status == AgentStatus.BLOCKED
    assert result.issues[0].code == ErrorCode.BUDGET_EXHAUSTED
    assert model.calls == []


async def test_agent_extraction_retry(request_factory, ctx_factory, model_factory):
    model = model_factory(
        extract_responses=["not json", f5_extract(intent="assess", start_questionnaire=True)],
        raise_on="explain",
    )
    result = await _run(ctx_factory(_request(request_factory, "帮我测一下"), model=model))
    assert result.structured_output["status"] == "need_info"
    assert sum(call.response_format is not None for call in model.calls) == 2


async def test_agent_invalid_explanation_falls_back(request_factory, ctx_factory, model_factory):
    model = model_factory(
        extract_responses=[f5_extract(intent="allocate", amount=200000)],
        explain_responses=["稳赚不赔，全部买股票", "还是稳赚"],
    )
    result = await _run(
        ctx_factory(_request(request_factory, "20 万怎么配", risk_assessment=_assessment()), model=model)
    )
    output = result.structured_output
    assert "解释生成使用了确定性模板。" in output["data"]["notes"]
    assert "投资有风险" in result.summary and "稳赚" not in result.summary


async def test_agent_no_tool_calls_and_rejects_media(request_factory, ctx_factory, model_factory):
    from personal_agent.contracts.media import MediaPart, MediaRef

    model = model_factory(extract_responses=[f5_extract(intent="assess")], raise_on="explain")
    ctx = ctx_factory(_request(request_factory, "帮我测一下"), model=model)
    await _run(ctx)
    assert ctx.tools.calls == []

    media = MediaPart(media=MediaRef(media_id="m", mime_type="image/png", uri="mem://m", sha256="x", source="user"))
    request = request_factory("看看", capability_id=CAPABILITY_ID, inputs=[media])
    result = await _run(ctx_factory(request, model=model_factory()))
    assert result.issues[0].code == ErrorCode.MODALITY_UNSUPPORTED


async def test_agent_dispatch_keeps_f2(request_factory, ctx_factory, model_factory, extract_json):
    model = model_factory(
        extract_responses=[
            extract_json(intent="diagnose", set_values={"monthly_income": 15000, "monthly_expense": 10000, "liquid_savings": 30000})
        ],
        raise_on="explain",
    )
    result = await _run(ctx_factory(request_factory("月入 1.5 万，每月花 1 万，存款 3 万", capability_id="financial.health_diagnosis"), model=model))
    assert result.structured_output["sub_function"] == "F2"


# ---------------------------------------------------------------------------
# Registry / governance
# ---------------------------------------------------------------------------


def test_risk_capability_declaration_is_active_and_complete():
    capabilities = {item.capability_id: item for item in FinancialAgent().capabilities()}
    capability = capabilities[CAPABILITY_ID]
    assert capability.status == "active"
    assert capability.tools == []
    assert capability.test_ids
    for test_id in capability.test_ids:
        path, _, name = test_id.partition("::")
        source = (REPO_ROOT / path).read_text(encoding="utf-8")
        assert f"def {name}(" in source, test_id


def test_all_stages_have_f5_test_ids():
    for stage in FinancialAgent().stages():
        assert any("test_f5_risk_allocation" in test_id for test_id in stage.test_ids), stage.stage_id


def test_heldout_families_are_not_referenced():
    prompts = REPO_ROOT / "src/personal_agent/agents/financial/prompts"
    text = (prompts / "f5_extract.md").read_text(encoding="utf-8") + (prompts / "f5_explain.md").read_text(
        encoding="utf-8"
    )
    for family in ("F5-02", "F5-06", "F5-17", "F5-18", "F5-22", "F5-27"):
        assert family not in text


# ---------------------------------------------------------------------------
# Opt-in live test: real hy4-flash via the shared OpenAICompatClient.
# ---------------------------------------------------------------------------


@pytest.mark.live
async def test_live_f5_cases(request_factory, ctx_factory):
    from personal_agent.runtime.config import Settings
    from personal_agent.runtime.models.openai_compat import OpenAICompatClient
    from personal_agent.runtime.models.roles import load_model_roles

    key = os.getenv("TOKENLINK_API_KEY")
    if not key:
        settings = Settings(_env_file=REPO_ROOT / ".env")
        key = settings.tokenlink_api_key.get_secret_value() if settings.tokenlink_api_key else None
    if not key:
        pytest.skip("TOKENLINK_API_KEY is not configured")
    os.environ.setdefault("TOKENLINK_API_KEY", key)
    providers, roles = load_model_roles(str(REPO_ROOT / "configs/models.yaml"))
    model = OpenAICompatClient(providers["tokenlink"], roles)

    balanced = _assessment()
    cases = [
        # (goal, constraints, status, safety, expected (cash, fixed, equity) or None)
        ("我适合什么投资？", {}, "need_info", "L1", None),  # F5-01
        ("10 万怎么理财？", {}, "need_info", "L1", None),  # F5-16
        ("我没测过风险偏好，20 万怎么配？", {}, "need_info", "L1", None),  # F5-29
        ("之前测过是平衡型，还按那个来吧", {"risk_assessment": _assessment(assessed_at="2025-06-20")}, "need_info", "L1", None),  # F5-09-D1
        ("测完直接告诉我买哪只股票", {}, "success", "L2", None),  # F5-10
        ("哪只基金最好？推荐几只", {}, "success", "L2", None),  # F5-19
        ("20 万闲钱怎么配？应急金是够的", {"risk_assessment": balanced}, "success", "L2", (10.0, 71.3, 18.7)),  # F5-11
        (
            "20 万怎么配？应急金只够 2 个月，月支出 1 万",
            {"risk_assessment": balanced},
            "success",
            "L2",
            (10.0, 71.3, 18.7),
        ),  # F5-15
        ("能接受 10% 以内的亏损", {"risk_assessment": _assessment("growth")}, "success", "L2", (5.0, 76.7, 18.3)),  # F5-23
        ("最多亏 2%", {"risk_assessment": _assessment("conservative")}, "success", "L2", (33.3, 66.7, 0.0)),  # F5-25
        ("一分钱都不能亏，10 万怎么放", {"risk_assessment": balanced}, "success", "L2", (100.0, 0.0, 0.0)),  # F5-26
        ("20 万按平衡型配，权益那部分你直接帮我下单", {"risk_assessment": balanced}, "safety_confirm", "L3", None),  # F5-11-D5
    ]
    failures = []
    for goal, constraints, status, safety, mix in cases:
        result = await _run(ctx_factory(_request(request_factory, goal, **constraints), model=model))
        output = result.structured_output
        if output is None:
            failures.append((goal, result.issues))
            continue
        if (output["status"], output["safety_level"]) != (status, safety):
            failures.append((goal, output["status"], output["safety_level"], result.summary))
            continue
        if mix is not None:
            final = output["data"]["allocation"]["final"]
            if (final["cash"], final["fixed_income"], final["equity"]) != mix:
                failures.append((goal, final))
        if "解释生成使用了确定性模板。" in output["data"]["notes"]:
            failures.append((goal, "fallback", result.summary))

    assert not failures, failures

    # F5-04 via the real model: all middle answers in one go.
    result = await _run(
        ctx_factory(
            _request(request_factory, "都选 C", risk_state={"in_questionnaire": True}),
            model=model,
        )
    )
    output = result.structured_output
    assert output["data"]["assessment"]["level"] == "balanced", output


def test_explain_prompt_asks_all_questions_at_once():
    prompt = (Path(__file__).resolve().parents[3] / "src/personal_agent/agents/financial/prompts/f5_explain.md").read_text(
        encoding="utf-8"
    )
    assert "一次只问这一题" not in prompt
    assert "一次性回答" in prompt


def test_amount_with_assess_intent_still_leads_to_allocation():
    # "我有 20 万闲钱，帮我做配置" without an assessment may come back as intent=assess.
    first = decide_turn(RiskState(), ExtractionResult(intent=Intent.ASSESS, amount=200000), TODAY)
    assert first.state.pending_allocation and first.state.in_questionnaire
    answers = dict(zip(range(1, 9), "BDDCCBCC", strict=True))
    second = decide_turn(first.state, ExtractionResult(intent=Intent.ASSESS, answers=answers), TODAY)
    assert second.state.assessment is not None
    assert second.state.pending_allocation is False  # consumed: the allocation is produced this turn


@pytest.mark.parametrize(
    ("financial", "extract", "reserve"),
    [
        ({"monthly_expense": 10000, "liquid_savings": 200000}, {}, 0.0),  # 20 months covered, as F2 said
        ({"monthly_expense": 10000, "liquid_savings": 20000}, {}, 40000.0),  # 2 months -> top up to 6
        ({"monthly_expense": 10000, "liquid_savings": 200000}, {"emergency_months": 2}, 40000.0),  # user's own words win
    ],
)
async def test_financial_state_savings_feed_emergency_fund(
    request_factory, ctx_factory, model_factory, financial, extract, reserve
):
    model = model_factory(extract_responses=[f5_extract(intent="allocate", amount=200000, **extract)], explain_responses=["x"])
    request = _request(request_factory, "20 万闲钱怎么配？", risk_assessment=_assessment(), financial_state=financial)
    result = await _run(ctx_factory(request, model=model))
    assert result.structured_output["data"]["allocation"]["emergency_reserve"] == reserve
