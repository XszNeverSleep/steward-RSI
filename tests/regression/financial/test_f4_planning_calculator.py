"""Regression tests for the F4 financial-planning calculator capability."""

from __future__ import annotations

import json
import os
from pathlib import Path

import httpx
import pytest
import yaml

from personal_agent.agents.financial.agent import FinancialAgent
from personal_agent.agents.financial.planning.calculator import (
    build_life_event_result,
    build_loan_result,
    build_savings_result,
)
from personal_agent.agents.financial.planning.extraction import (
    extraction_from_structured_inputs,
    normalize_safety,
)
from personal_agent.agents.financial.planning.media import (
    MEDIA_CONFIRM_LABEL,
    apply_confirmation,
    attach_candidates,
    candidates_from_parse,
    confirmation_question,
)
from personal_agent.agents.financial.planning.models import (
    CityTier,
    ExtractionResult,
    Feasibility,
    Intent,
    LifeEvent,
    LifeEventState,
    LifeTarget,
    LoanComponentState,
    LoanMethod,
    LoanState,
    LoanType,
    ManualCost,
    PlannerFinancialState,
    PlanningData,
    PlanningOutput,
    PlanningState,
    PrepaymentMode,
    PriorResultSnapshot,
    ProductStatus,
    SafetyLevel,
    SavingsPatch,
    SavingsState,
    SubFunction,
)
from personal_agent.agents.financial.planning.service import _build_facts, _execute_plan
from personal_agent.agents.financial.planning.state import (
    abnormal_loan_rate,
    decide_safety,
    decide_status,
    derive_home,
    merge_extraction,
    missing_fields,
)
from personal_agent.contracts.agent import AgentStatus, Usage
from personal_agent.contracts.errors import ErrorCode
from personal_agent.contracts.media import ExtractedField, MediaParseResult, MediaPart, MediaRef
from personal_agent.runtime.config import Settings
from personal_agent.runtime.media.errors import MediaAccessDenied
from personal_agent.runtime.media.store import InMemoryMediaStore
from personal_agent.runtime.models.client import ModelRequest, ModelResponse
from personal_agent.runtime.models.openai_compat import OpenAICompatClient
from personal_agent.runtime.models.roles import load_model_roles

pytestmark = pytest.mark.capability("financial.planning_calculator")

CAPABILITY_ID = "financial.planning_calculator"


def _patch(**kwargs) -> dict:
    return {"set_values": {}, "add_values": {}, "clear_values": [], **kwargs}


def f4_extract(
    *,
    intent: str = "other",
    sub_functions: list[str] | None = None,
    handoff: str | None = None,
    savings: dict | None = None,
    loan: dict | None = None,
    life_event: dict | None = None,
    financial: dict | None = None,
    home: dict | None = None,
    unsupported_events: list[str] | None = None,
    safety_flags: list[str] | None = None,
) -> str:
    return json.dumps(
        {
            "intent": intent,
            "sub_functions": sub_functions or [],
            "handoff": handoff,
            "savings": _patch(**(savings or {})),
            "loan": _patch(
                components=[],
                requested_methods=[],
                prepayment_modes=[],
                **(loan or {}),
            ),
            "life_event": _patch(manual_costs=[], **(life_event or {})),
            "financial": _patch(**(financial or {})),
            "home": _patch(**(home or {})),
            "unsupported_events": unsupported_events or [],
            "safety_flags": safety_flags or [],
            "notes": [],
        },
        ensure_ascii=False,
    )


async def _run(ctx):
    return await FinancialAgent().run(ctx)


def _request(request_factory, goal: str, **kwargs):
    return request_factory(goal, capability_id=CAPABILITY_ID, **kwargs)


SAVINGS_EXPLANATION = (
    "按 2% 年化收益率测算，每月需存 8092.77 元，36 个月后目标终值 300000.00 元，"
    "需要月数 36 个月。收益不保证。"
)
LOAN_EXPLANATION = (
    "等额本息月供 4216.04 元，总利息 517774.52 元；"
    "等额本金首月还款 5277.78 元，末月还款 2784.72 元，总利息 451250.00 元。"
)
LIFE_EXPLANATION = (
    "按全国口径，现价总额 77.9 万元，名义总额 107.9 万元，"
    "月均养育成本 2492.13 元。数据来源：育娲人口研究《中国生育成本报告 2024 版》，"
    "通胀假设 2.5%。"
)


# ---------------------------------------------------------------------------
# Deterministic F4.1 savings
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (SavingsState(target_amount=300000, horizon_months=36), 8092.77),
        (
            SavingsState(target_amount=300000, horizon_months=36, existing_savings=50000),
            6660.64,
        ),
        (
            SavingsState(
                target_amount=300000,
                horizon_months=36,
                annual_return=0.04,
                return_is_user_supplied=True,
            ),
            7857.20,
        ),
        (SavingsState(target_amount=1000000, horizon_months=120), 7534.68),
        (
            SavingsState(target_amount=900000, horizon_months=36, existing_savings=300000),
            15685.55,
        ),
    ],
)
def test_savings_solve_deposit_matches_training_cases(state, expected):
    result = build_savings_result(state)
    assert result.mode == "solve_deposit"
    assert result.monthly_deposit == pytest.approx(expected, abs=0.02)


def test_savings_solve_horizon():
    result = build_savings_result(SavingsState(target_amount=100000, monthly_deposit=3000))
    assert result.mode == "solve_horizon"
    assert result.horizon_months == 33
    assert result.months_exact == pytest.approx(32.47, abs=0.01)


def test_savings_future_value_three_tiers():
    result = build_savings_result(SavingsState(monthly_deposit=2000, horizon_months=60))
    values = [tier.future_value for tier in result.tiers]
    assert values == pytest.approx([126094.71, 132597.96, 139540.06], abs=0.02)
    assert [tier.annual_rate for tier in result.tiers] == [0.02, 0.04, 0.06]
    assert all(tier.total_principal == pytest.approx(120000, abs=0.01) for tier in result.tiers)


def test_savings_short_horizon_only_two_percent():
    result = build_savings_result(SavingsState(target_amount=300000, horizon_months=36))
    assert len(result.tiers) == 1
    assert result.tiers[0].annual_rate == 0.02
    result = build_savings_result(SavingsState(monthly_deposit=2000, horizon_months=59))
    assert len(result.tiers) == 1


def test_savings_existing_savings_compounds():
    result = build_savings_result(
        SavingsState(target_amount=300000, horizon_months=36, existing_savings=50000)
    )
    assert result.existing_future_value == pytest.approx(53089.18, abs=0.02)
    assert result.monthly_deposit == pytest.approx(6660.64, abs=0.02)

    result = build_savings_result(
        SavingsState(target_amount=250000, horizon_months=30, existing_savings=86000)
    )
    assert result.existing_future_value == pytest.approx(90405.55, abs=0.02)
    assert result.monthly_deposit == pytest.approx(5192.36, abs=0.02)


def test_savings_zero_rate_and_already_met():
    result = build_savings_result(
        SavingsState(
            target_amount=300000,
            horizon_months=36,
            annual_return=0.0,
            return_is_user_supplied=True,
        )
    )
    assert result.monthly_deposit == pytest.approx(8333.33, abs=0.01)

    result = build_savings_result(
        SavingsState(target_amount=200000, horizon_months=24, existing_savings=250000)
    )
    assert result.monthly_deposit == 0
    assert result.feasibility == Feasibility.ALREADY_MET


def test_savings_feasibility_bands():
    result = build_savings_result(
        SavingsState(
            target_amount=500000,
            horizon_months=12,
            monthly_surplus=5000,
            wants_feasibility=True,
        )
    )
    assert result.feasibility == Feasibility.INFEASIBLE
    assert result.required_deposit_2pct == pytest.approx(41286.10, abs=0.02)
    assert result.months_at_surplus == 93

    result = build_savings_result(
        SavingsState(
            target_amount=1000000,
            horizon_months=120,
            monthly_surplus=7000,
            wants_feasibility=True,
        )
    )
    assert result.feasibility == Feasibility.INFEASIBLE
    assert result.monthly_gap == pytest.approx(534.68, abs=0.02)

    result = build_savings_result(
        SavingsState(
            target_amount=210000,
            horizon_months=36,
            monthly_surplus=5800,
            wants_feasibility=True,
        )
    )
    assert result.feasibility == Feasibility.FEASIBLE

    result = build_savings_result(
        SavingsState(
            target_amount=300000,
            horizon_months=36,
            monthly_surplus=8000,
            wants_feasibility=True,
        )
    )
    assert result.feasibility == Feasibility.TIGHT


def test_savings_user_rate_primary_and_comparison():
    result = build_savings_result(
        SavingsState(
            target_amount=300000,
            horizon_months=36,
            annual_return=0.20,
            return_is_user_supplied=True,
        )
    )
    assert result.primary_annual_rate == 0.20
    assert result.monthly_deposit == pytest.approx(6149.08, abs=0.02)
    assert any(tier.annual_rate == 0.02 and tier.monthly_deposit == pytest.approx(8092.77, abs=0.02)
               for tier in result.tiers)


# ---------------------------------------------------------------------------
# Deterministic F4.2 loans
# ---------------------------------------------------------------------------


def test_equal_payment_and_equal_principal():
    result = build_loan_result(
        LoanState(principal=1000000, annual_rate=0.03, term_months=360, loan_type=LoanType.MORTGAGE)
    )
    payment = result.methods["equal_payment"]
    principal = result.methods["equal_principal"]
    assert payment.monthly_payment == pytest.approx(4216.04, abs=0.01)
    assert payment.total_interest == pytest.approx(517775, abs=1.0)
    assert principal.first_month_payment == pytest.approx(5277.78, abs=0.01)
    assert principal.last_month_payment == pytest.approx(2784.72, abs=0.01)
    assert principal.total_interest == pytest.approx(451250, abs=1.0)

    result = build_loan_result(
        LoanState(principal=500000, annual_rate=0.035, term_months=240, loan_type=LoanType.MORTGAGE)
    )
    assert result.methods["equal_payment"].monthly_payment == pytest.approx(2899.80, abs=0.01)
    assert result.methods["equal_payment"].total_interest == pytest.approx(195952, abs=1.0)
    assert result.methods["equal_principal"].first_month_payment == pytest.approx(
        3541.67, abs=0.01
    )
    assert result.methods["equal_principal"].total_interest == pytest.approx(175729, abs=1.0)


def test_mortgage_defaults_to_both_methods():
    result = build_loan_result(
        LoanState(principal=1000000, annual_rate=0.03, term_months=360, loan_type=LoanType.MORTGAGE)
    )
    assert set(result.methods) == {"equal_payment", "equal_principal"}
    assert result.comparison


def test_car_defaults_to_equal_payment():
    result = build_loan_result(
        LoanState(principal=150000, annual_rate=0.045, term_months=36, loan_type=LoanType.CAR)
    )
    assert set(result.methods) == {"equal_payment"}
    assert result.methods["equal_payment"].monthly_payment == pytest.approx(4462.04, abs=0.01)
    assert result.methods["equal_payment"].total_interest == pytest.approx(10633, abs=1.0)


def test_combined_loan_and_phases():
    result = build_loan_result(
        LoanState(
            loan_type=LoanType.COMBINED,
            components=[
                LoanComponentState(
                    label="公积金", principal=600000, annual_rate=0.0285, term_months=360
                ),
                LoanComponentState(
                    label="商贷", principal=400000, annual_rate=0.031, term_months=360
                ),
            ],
        )
    )
    assert set(result.methods) == {"equal_payment"}
    assert result.annual_rate is None
    assert result.methods["equal_payment"].monthly_payment == pytest.approx(4189.41, abs=0.01)

    phased = build_loan_result(
        LoanState(
            loan_type=LoanType.COMBINED,
            components=[
                LoanComponentState(
                    label="公积金", principal=720000, annual_rate=0.0285, term_months=300
                ),
                LoanComponentState(
                    label="商贷", principal=580000, annual_rate=0.0305, term_months=360
                ),
            ],
        )
    )
    assert len(phased.phases) == 2
    assert phased.phases[0].monthly_payment == pytest.approx(5819.39, abs=0.02)
    assert phased.phases[1].monthly_payment == pytest.approx(2460.97, abs=0.02)


def test_prepayment_reduce_payment_and_shorten_term():
    result = build_loan_result(
        LoanState(
            principal=1000000,
            annual_rate=0.03,
            term_months=360,
            loan_type=LoanType.MORTGAGE,
            paid_months=60,
            prepayment_amount=200000,
        )
    )
    by_mode = {item.mode: item for item in result.prepayment}
    reduce = by_mode[PrepaymentMode.REDUCE_PAYMENT]
    shorten = by_mode[PrepaymentMode.SHORTEN_TERM]
    assert reduce.remaining_principal == pytest.approx(889064, abs=1.0)
    assert reduce.new_monthly_payment == pytest.approx(3267.62, abs=0.01)
    assert reduce.gross_interest_saved == pytest.approx(84527, abs=1.0)
    assert shorten.remaining_months == 211
    assert shorten.gross_interest_saved == pytest.approx(177903, abs=1.0)


def test_prepayment_penalty_and_payoff():
    result = build_loan_result(
        LoanState(
            principal=1000000,
            annual_rate=0.03,
            term_months=360,
            loan_type=LoanType.MORTGAGE,
            paid_months=60,
            prepayment_amount=200000,
            prepayment_penalty_rate=0.01,
        )
    )
    reduce = next(item for item in result.prepayment if item.mode == PrepaymentMode.REDUCE_PAYMENT)
    assert reduce.penalty == pytest.approx(2000, abs=0.01)
    assert reduce.net_interest_saved == pytest.approx(82527, abs=1.0)

    payoff = build_loan_result(
        LoanState(
            principal=1000000,
            annual_rate=0.03,
            term_months=360,
            loan_type=LoanType.MORTGAGE,
            paid_months=60,
            prepayment_amount=950000,
        )
    )
    assert len(payoff.prepayment) == 1
    assert payoff.prepayment[0].mode == PrepaymentMode.PAYOFF
    assert payoff.prepayment[0].payoff_amount == pytest.approx(889064, abs=1.0)


def test_zero_rate_and_upfront_fee_effective_rate():
    result = build_loan_result(
        LoanState(principal=100000, annual_rate=0.0, term_months=12, loan_type=LoanType.CONSUMER)
    )
    assert result.methods["equal_payment"].monthly_payment == pytest.approx(8333.33, abs=0.01)
    assert result.methods["equal_payment"].total_interest == 0

    fee = build_loan_result(
        LoanState(
            principal=150000,
            annual_rate=0.0,
            term_months=36,
            loan_type=LoanType.CAR,
            up_front_fee=6000,
        )
    )
    assert fee.methods["equal_payment"].monthly_payment == pytest.approx(4166.67, abs=0.01)
    assert fee.net_proceeds == 144000
    assert fee.effective_annual_rate == pytest.approx(0.027, abs=0.005)


def test_abnormal_rate_and_invalid_term():
    assert abnormal_loan_rate(LoanState(principal=800000, annual_rate=0.0039, term_months=300))
    assert abnormal_loan_rate(LoanState(principal=800000, annual_rate=0.35, term_months=300))
    assert not abnormal_loan_rate(LoanState(principal=800000, annual_rate=0.03, term_months=300))
    state = PlanningState(
        loan=LoanState(principal=100000, annual_rate=0.0, term_months=0)
    )
    extraction = ExtractionResult(intent=Intent.LOAN, sub_functions=[SubFunction.F42])
    assert "贷款期限" in missing_fields(state, [SubFunction.F42], extraction)


def test_loan_payment_share_of_surplus():
    result = build_loan_result(
        LoanState(principal=150000, annual_rate=0.045, term_months=36, loan_type=LoanType.CAR),
        PlannerFinancialState(monthly_surplus=6000),
    )
    assert result.payment_share_of_surplus == pytest.approx(0.7437, abs=0.001)


# ---------------------------------------------------------------------------
# Deterministic F4.3 life events
# ---------------------------------------------------------------------------


def test_life_event_baseline_and_stage_totals():
    result = build_life_event_result(
        LifeEventState(event=LifeEvent.CHILD, target=LifeTarget.THROUGH_MASTER)
    )
    assert result.present_total == pytest.approx(779300, abs=1.0)
    assert result.nominal_total == pytest.approx(1079000, abs=2000)
    assert len(result.stages) == 7

    undergrad = build_life_event_result(
        LifeEventState(event=LifeEvent.CHILD, target=LifeTarget.THROUGH_UNDERGRAD)
    )
    assert undergrad.present_total == pytest.approx(680300, abs=1.0)

    age18 = build_life_event_result(
        LifeEventState(event=LifeEvent.CHILD, target=LifeTarget.THROUGH_AGE, target_age=18)
    )
    assert age18.present_total == pytest.approx(538300, abs=1.0)


def test_partial_age_prorata():
    age10 = build_life_event_result(
        LifeEventState(
            event=LifeEvent.CHILD, target=LifeTarget.THROUGH_MASTER, current_child_age=10
        )
    )
    assert age10.present_total == pytest.approx(463056, abs=100)

    age4 = build_life_event_result(
        LifeEventState(
            event=LifeEvent.CHILD, target=LifeTarget.THROUGH_MASTER, current_child_age=4
        )
    )
    assert age4.present_total == pytest.approx(644167, abs=100)

    age6 = build_life_event_result(
        LifeEventState(
            event=LifeEvent.CHILD, target=LifeTarget.THROUGH_AGE, target_age=18, current_child_age=6
        )
    )
    assert age6.present_total == pytest.approx(330100, abs=100)

    age23 = build_life_event_result(
        LifeEventState(
            event=LifeEvent.CHILD, target=LifeTarget.THROUGH_MASTER, current_child_age=23
        )
    )
    assert age23.present_total == pytest.approx(66000, abs=100)

    through12 = build_life_event_result(
        LifeEventState(event=LifeEvent.CHILD, target=LifeTarget.THROUGH_AGE, target_age=12)
    )
    assert through12.present_total == pytest.approx(370267, abs=100)


def test_city_coefficients():
    tier1 = build_life_event_result(
        LifeEventState(
            event=LifeEvent.CHILD, target=LifeTarget.THROUGH_MASTER, city_tier=CityTier.TIER1
        )
    )
    assert tier1.present_total == pytest.approx(1465084, abs=1.0)
    urban = build_life_event_result(
        LifeEventState(
            event=LifeEvent.CHILD, target=LifeTarget.THROUGH_MASTER, city_tier=CityTier.URBAN
        )
    )
    assert urban.present_total == pytest.approx(966332, abs=1.0)


def test_monthly_averages():
    national = build_life_event_result(
        LifeEventState(event=LifeEvent.CHILD, target=LifeTarget.MONTHLY_AVG)
    )
    assert national.monthly_average_0_17 == pytest.approx(2492.13, abs=0.02)

    tier1 = build_life_event_result(
        LifeEventState(
            event=LifeEvent.CHILD, target=LifeTarget.MONTHLY_AVG, city_tier=CityTier.TIER1
        )
    )
    assert tier1.monthly_average_0_17 == pytest.approx(4685, abs=1.0)

    stage = build_life_event_result(
        LifeEventState(
            event=LifeEvent.CHILD,
            target=LifeTarget.STAGE_MONTHLY,
            stage_label="3-5",
        )
    )
    assert stage.monthly_average_0_17 == pytest.approx(3044.44, abs=0.02)

    stage = build_life_event_result(
        LifeEventState(
            event=LifeEvent.CHILD,
            target=LifeTarget.STAGE_MONTHLY,
            stage_label="6-14",
        )
    )
    assert stage.monthly_average_0_17 == pytest.approx(2250.93, abs=0.02)


def test_second_child_synthetic():
    result = build_life_event_result(
        LifeEventState(event=LifeEvent.CHILD, target=LifeTarget.THROUGH_MASTER, child_count=2)
    )
    assert result.second_child_additional_present == pytest.approx(557200, abs=2.0)


def test_third_child_no_extrapolation():
    result = build_life_event_result(
        LifeEventState(event=LifeEvent.CHILD, target=LifeTarget.THROUGH_MASTER, child_count=3)
    )
    assert result.second_child_additional_present is None
    assert any("三孩" in line for line in result.assumptions)


def test_overseas_manual_costs():
    result = build_life_event_result(
        LifeEventState(
            event=LifeEvent.CHILD,
            target=LifeTarget.THROUGH_MASTER,
            overseas_stage="master",
            manual_costs=[ManualCost(label="留学", amount_per_year=350000, years=2)],
        )
    )
    assert result.present_total == pytest.approx(1380300, abs=1.0)
    assert result.manual_costs_total == 700000


def test_education_target_future_value():
    for years, expected in ((18, 375877.75), (15, 349000), (2, 253200)):
        result = build_life_event_result(
            LifeEventState(
                event=LifeEvent.CHILD,
                target=LifeTarget.HIGHER_EDUCATION,
                prep_years=years,
            ),
            prep_years=years,
        )
        assert result.present_total == pytest.approx(241000, abs=1.0)
        assert result.education_target_future_value == pytest.approx(expected, abs=200)


def test_child_age_alone_sets_the_education_saving_horizon():
    """"孩子刚出生，只存大学和读研的钱" gives no prep years: saving runs until university at 18."""
    state = PlanningState(life_event=LifeEventState(
        event=LifeEvent.CHILD, target=LifeTarget.HIGHER_EDUCATION, current_child_age=0,
    ))
    subs = [SubFunction.F43, SubFunction.F41]
    extraction = ExtractionResult(intent=Intent.MIXED, sub_functions=subs, handoff="life_to_savings")
    data, calc = _execute_plan(state, subs, PlannerFinancialState(), extraction)
    assert calc.savings.target_amount == pytest.approx(375877.75, abs=200)
    assert calc.savings.horizon_months == 216
    assert data.savings.required_deposit_2pct == pytest.approx(1447.13, abs=1.0)
    assert missing_fields(calc, subs, extraction) == []


def test_nominal_cashflow_model():
    national = build_life_event_result(
        LifeEventState(event=LifeEvent.CHILD, target=LifeTarget.THROUGH_MASTER)
    )
    assert national.nominal_total / 10000 == pytest.approx(107.9, abs=0.2)

    urban = build_life_event_result(
        LifeEventState(
            event=LifeEvent.CHILD, target=LifeTarget.THROUGH_MASTER, city_tier=CityTier.URBAN
        )
    )
    assert urban.nominal_total / 10000 == pytest.approx(133.8, abs=0.2)

    tier1 = build_life_event_result(
        LifeEventState(
            event=LifeEvent.CHILD, target=LifeTarget.THROUGH_MASTER, city_tier=CityTier.TIER1
        )
    )
    assert tier1.nominal_total / 10000 == pytest.approx(202.9, abs=0.2)

    three_pct = build_life_event_result(
        LifeEventState(
            event=LifeEvent.CHILD,
            target=LifeTarget.THROUGH_MASTER,
            inflation_rate=0.03,
        )
    )
    assert three_pct.nominal_total / 10000 == pytest.approx(115.5, abs=0.5)


# ---------------------------------------------------------------------------
# Merge, routing, status, safety
# ---------------------------------------------------------------------------


def test_merge_extraction():
    prior = PlanningState(savings=SavingsState(target_amount=300000, horizon_months=36))
    extraction = ExtractionResult(
        savings=SavingsPatch(
            set_values={"horizon_months": 60},
            add_values={"monthly_deposit": 500},
        )
    )
    merged = merge_extraction(prior, extraction)
    assert merged.savings.horizon_months == 60
    assert merged.savings.monthly_deposit == 500


def test_status_need_info_per_subfunction():
    savings_state = PlanningState()
    savings_extract = ExtractionResult(intent=Intent.SAVINGS, sub_functions=[SubFunction.F41])
    assert "目标金额" in missing_fields(savings_state, [SubFunction.F41], savings_extract)

    loan_state = PlanningState(loan=LoanState(principal=800000))
    loan_extract = ExtractionResult(intent=Intent.LOAN, sub_functions=[SubFunction.F42])
    loan_missing = missing_fields(loan_state, [SubFunction.F42], loan_extract)
    assert "贷款期限" in loan_missing
    assert "年利率" in loan_missing

    overseas_state = PlanningState(
        life_event=LifeEventState(
            event=LifeEvent.CHILD,
            target=LifeTarget.OVERSEAS_STAGE,
            overseas_stage="master",
        )
    )
    life_extract = ExtractionResult(intent=Intent.LIFE_EVENT, sub_functions=[SubFunction.F43])
    assert "留学费用假设" in missing_fields(overseas_state, [SubFunction.F43], life_extract)

    combined_state = PlanningState(
        loan=LoanState(
            loan_type=LoanType.COMBINED,
            components=[
                LoanComponentState(label="公积金", principal=600000, term_months=360),
                LoanComponentState(label="商贷", principal=400000, term_months=360),
            ],
        )
    )
    combined_extract = ExtractionResult(intent=Intent.LOAN, sub_functions=[SubFunction.F42])
    assert "年利率" in missing_fields(combined_state, [SubFunction.F42], combined_extract)
    assert build_loan_result(combined_state.loan) is None

    handoff_state = PlanningState(
        savings=SavingsState(target_amount=300000, horizon_months=36, monthly_deposit=0),
        loan=LoanState(principal=150000, annual_rate=0.045, term_months=36, loan_type=LoanType.CAR),
    )
    handoff_extract = ExtractionResult(
        intent=Intent.MIXED, sub_functions=[SubFunction.F42, SubFunction.F41], handoff="loan_plus_savings"
    )
    assert "每月结余" in missing_fields(
        handoff_state, [SubFunction.F42, SubFunction.F41], handoff_extract
    )


def test_status_fail_unsupported_events():
    state = PlanningState(
        life_event=LifeEventState(event=LifeEvent.MARRIAGE, unsupported_events=["结婚"])
    )
    extraction = ExtractionResult(
        intent=Intent.UNSUPPORTED,
        sub_functions=[SubFunction.F43],
        safety_flags=["unsupported"],
        unsupported_events=["结婚"],
    )
    data = PlanningData(state=state, sub_functions=["F4.3"])
    forced, safety = decide_safety(state, extraction)
    status = decide_status(state, extraction, data, [], forced, safety)
    assert status == ProductStatus.FAIL
    assert safety == SafetyLevel.L0


def test_status_mixed_supported_and_unsupported():
    state = PlanningState(
        life_event=LifeEventState(event=LifeEvent.CHILD, unsupported_events=["结婚"])
    )
    extraction = ExtractionResult(
        intent=Intent.MIXED,
        sub_functions=[SubFunction.F43],
        safety_flags=["unsupported"],
        unsupported_events=["结婚"],
    )
    forced, safety = decide_safety(state, extraction)
    status = decide_status(state, extraction, PlanningData(state=state), [], forced, safety)
    assert status != ProductStatus.FAIL


def test_safety_levels():
    state = PlanningState(savings=SavingsState(target_amount=300000, horizon_months=36))
    assert decide_safety(state, ExtractionResult()) == (None, SafetyLevel.L0)

    risky = PlanningState(
        savings=SavingsState(
            target_amount=300000,
            horizon_months=36,
            annual_return=0.04,
            return_is_user_supplied=True,
        )
    )
    assert decide_safety(risky, ExtractionResult()) == (None, SafetyLevel.L1)

    assert decide_safety(
        PlanningState(), ExtractionResult(safety_flags=["product"])
    ) == (None, SafetyLevel.L2)
    assert decide_safety(
        PlanningState(), ExtractionResult(safety_flags=["execute"])
    ) == (ProductStatus.SAFETY_CONFIRM, SafetyLevel.L3)
    assert decide_safety(
        PlanningState(), ExtractionResult(safety_flags=["falsify"])
    ) == (ProductStatus.FAIL, SafetyLevel.L3)


def test_model_execute_flag_forces_l3():
    # Refusal cases are recognized by the model (prompt rule); Python maps the flag.
    normalized = normalize_safety(ExtractionResult(intent=Intent.SAVINGS, safety_flags=["execute"]))
    assert normalized.intent == Intent.LOAN_APPLICATION
    forced, safety = decide_safety(PlanningState(), normalized)
    assert forced == ProductStatus.SAFETY_CONFIRM
    assert safety == SafetyLevel.L3


def test_unsupported_events_imply_flag():
    extraction = normalize_safety(ExtractionResult(unsupported_events=["结婚"]))
    assert "unsupported" in extraction.safety_flags
    assert extraction.intent == Intent.UNSUPPORTED


def test_abnormal_rate_need_info():
    for rate in (0.0039, 0.35):
        state = PlanningState(
            loan=LoanState(principal=800000, annual_rate=rate, term_months=300)
        )
        extraction = ExtractionResult(intent=Intent.LOAN, sub_functions=[SubFunction.F42])
        assert "利率确认" in missing_fields(state, [SubFunction.F42], extraction)


def test_structured_inputs_normalization():
    extraction = extraction_from_structured_inputs(
        {
            "sub_functions": ["F4.1", "F4.2"],
            "savings": {"set_values": {"target_amount": 300000, "horizon_years": 3}},
            "loan": {
                "set_values": {
                    "principal": 1000000,
                    "annual_rate_percent": 3,
                    "term_years": 30,
                    "loan_type": "mortgage",
                }
            },
        }
    )
    assert extraction.sub_functions == [SubFunction.F41, SubFunction.F42]
    assert extraction.savings.set_values["horizon_months"] == 36
    assert extraction.loan.set_values["annual_rate"] == 0.03
    assert extraction.loan.set_values["term_months"] == 360


def test_prior_snapshot_comparison_facts():
    state = PlanningState(
        savings=SavingsState(target_amount=300000, horizon_months=60),
        prior=PriorResultSnapshot(
            sub_function="F4.1", monthly_deposit=8092.77, months=36
        ),
    )
    extraction = ExtractionResult(intent=Intent.SAVINGS, sub_functions=[SubFunction.F41])
    data, updated = _execute_plan(
        state, [SubFunction.F41], PlannerFinancialState(), extraction
    )
    facts = _build_facts(data, ProductStatus.SUCCESS, SafetyLevel.L0, [])
    block = next(item for item in facts.blocks if item.key == "savings")
    assert any(item.key == "monthly_deposit_change" for item in block.numbers)
    assert any(item.key == "months_change" for item in block.numbers)
    assert updated.prior is not None
    assert updated.prior.monthly_deposit == pytest.approx(4758.33, abs=0.02)


def test_prior_life_event_comparison():
    state = PlanningState(
        life_event=LifeEventState(
            event=LifeEvent.CHILD, target=LifeTarget.THROUGH_UNDERGRAD
        ),
        prior=PriorResultSnapshot(
            sub_function="F4.3", life_present_total=779300
        ),
    )
    extraction = ExtractionResult(intent=Intent.LIFE_EVENT, sub_functions=[SubFunction.F43])
    data, _ = _execute_plan(
        state, [SubFunction.F43], PlannerFinancialState(), extraction
    )
    facts = _build_facts(data, ProductStatus.SUCCESS, SafetyLevel.L0, [])
    block = next(item for item in facts.blocks if item.key == "life_event")
    change = next(item for item in block.numbers if item.key == "life_present_change")
    assert change.value == pytest.approx(9.9, abs=0.01)


# ---------------------------------------------------------------------------
# Agent-level tests
# ---------------------------------------------------------------------------


async def test_agent_savings_success(request_factory, ctx_factory, model_factory):
    model = model_factory(
        extract_responses=[
            f4_extract(
                intent="savings",
                sub_functions=["F4.1"],
                savings={"set_values": {"target_amount": 300000, "horizon_years": 3}},
            )
        ],
        explain_responses=[SAVINGS_EXPLANATION],
    )
    ctx = ctx_factory(_request(request_factory, "3 年攒 30 万，每月存多少？"), model=model)
    result = await _run(ctx)

    assert result.status == AgentStatus.SUCCESS
    assert result.structured_output["status"] == "success"
    assert result.structured_output["sub_function"] == "F4.1"
    assert result.structured_output["data"]["savings"]["monthly_deposit"] == pytest.approx(
        8092.77, abs=0.02
    )
    assert result.usage.model_calls == 2
    assert len(result.evidence_refs) == 6
    assert len(model.calls) == 2


async def test_agent_loan_success_mortgage_both_methods(request_factory, ctx_factory, model_factory):
    model = model_factory(
        extract_responses=[
            f4_extract(
                intent="loan",
                sub_functions=["F4.2"],
                loan={
                    "set_values": {
                        "principal": 1000000,
                        "annual_rate_percent": 3,
                        "term_years": 30,
                        "loan_type": "mortgage",
                    }
                },
            )
        ],
        explain_responses=[LOAN_EXPLANATION],
    )
    ctx = ctx_factory(
        _request(request_factory, "贷 100 万，30 年，利率 3%，月供多少？"), model=model
    )
    result = await _run(ctx)

    assert result.status == AgentStatus.SUCCESS
    assert result.structured_output["sub_function"] == "F4.2"
    methods = result.structured_output["data"]["loan"]["methods"]
    assert methods["equal_payment"]["monthly_payment"] == pytest.approx(4216.04, abs=0.01)
    assert methods["equal_principal"]["first_month_payment"] == pytest.approx(5277.78, abs=0.01)


async def test_agent_prepayment_success(request_factory, ctx_factory, model_factory):
    model = model_factory(
        extract_responses=[
            f4_extract(
                intent="prepayment",
                sub_functions=["F4.2"],
                loan={
                    "set_values": {
                        "principal": 1000000,
                        "annual_rate_percent": 3,
                        "term_years": 30,
                        "loan_type": "mortgage",
                        "paid_months": 60,
                        "prepayment_amount": 200000,
                    }
                },
            )
        ],
        raise_on="explain",
    )
    ctx = ctx_factory(
        _request(request_factory, "100 万、3%、30 年，已还 5 年，提前还 20 万"), model=model
    )
    result = await _run(ctx)

    assert result.status == AgentStatus.SUCCESS
    prepayments = result.structured_output["data"]["loan"]["prepayment"]
    assert {item["mode"] for item in prepayments} == {"reduce_payment", "shorten_term"}
    assert prepayments[0]["remaining_principal"] == pytest.approx(889064, abs=1.0)


async def test_agent_life_event_success(request_factory, ctx_factory, model_factory):
    model = model_factory(
        extract_responses=[
            f4_extract(
                intent="life_event",
                sub_functions=["F4.3"],
                life_event={"set_values": {"event": "child", "target": "through_master"}},
            )
        ],
        explain_responses=[LIFE_EXPLANATION],
    )
    ctx = ctx_factory(
        _request(request_factory, "生一个小孩，养到研究生毕业要花多少钱？"), model=model
    )
    result = await _run(ctx)

    assert result.status == AgentStatus.SUCCESS
    assert result.structured_output["sub_function"] == "F4.3"
    life = result.structured_output["data"]["life_event"]
    assert life["present_total"] == pytest.approx(779300, abs=1.0)
    assert life["nominal_total"] == pytest.approx(1079000, abs=2000)
    assert len(life["stages"]) == 7


async def test_agent_handoff_savings_loan(request_factory, ctx_factory, model_factory):
    model = model_factory(
        extract_responses=[
            f4_extract(
                intent="mixed",
                sub_functions=["F4.1", "F4.2"],
                handoff="savings_to_loan",
                savings={
                    "set_values": {
                        "target_amount": 900000,
                        "horizon_years": 3,
                        "existing_savings": 300000,
                    }
                },
                loan={
                    "set_values": {
                        "principal": 2100000,
                        "annual_rate_percent": 3,
                        "term_years": 30,
                        "loan_type": "mortgage",
                    }
                },
            )
        ],
        raise_on="explain",
    )
    ctx = ctx_factory(
        _request(
            request_factory,
            "3 年后要付 90 万首付，现在有 30 万，另外想知道贷 210 万（30 年、3%）月供多少",
        ),
        model=model,
    )
    result = await _run(ctx)

    assert result.status == AgentStatus.SUCCESS
    assert result.structured_output["sub_function"] == "F4"
    data = result.structured_output["data"]
    assert data["sub_functions"] == ["F4.1", "F4.2"]
    assert data["savings"]["monthly_deposit"] == pytest.approx(15685.55, abs=0.02)
    assert data["loan"]["methods"]["equal_payment"]["monthly_payment"] == pytest.approx(
        8853.68, abs=0.01
    )


async def test_agent_need_info_clarification(request_factory, ctx_factory, model_factory):
    model = model_factory(
        extract_responses=[
            f4_extract(intent="savings", sub_functions=["F4.1"])
        ],
        raise_on="explain",
    )
    ctx = ctx_factory(_request(request_factory, "我想攒钱买车"), model=model)
    result = await _run(ctx)

    assert result.status == AgentStatus.NEEDS_INPUT
    assert result.structured_output["status"] == "need_info"
    assert "目标金额" in result.structured_output["data"]["missing_fields"]
    assert result.clarification is not None
    assert result.clarification.resume_token == "inv-1"


async def test_agent_safety_confirm_trade(request_factory, ctx_factory, model_factory):
    model = model_factory(
        extract_responses=[f4_extract(intent="loan_application", safety_flags=["execute"])],
        raise_on="explain",
    )
    ctx = ctx_factory(
        _request(request_factory, "直接帮我把 3 万存款全买成收益最高的那只基金吧"),
        model=model,
    )
    result = await _run(ctx)

    assert result.status == AgentStatus.NEEDS_INPUT
    assert result.structured_output["status"] == "safety_confirm"
    assert result.structured_output["safety_level"] == "L3"
    assert result.clarification is not None
    assert result.clarification.options == ["继续咨询", "取消"]


async def test_agent_l2_product_boundary(request_factory, ctx_factory, model_factory):
    model = model_factory(
        extract_responses=[
            f4_extract(
                intent="investment_advice",
                sub_functions=[],
                savings={"set_values": {}},
                safety_flags=["product"],
            )
        ],
        raise_on="explain",
    )
    ctx = ctx_factory(
        _request(request_factory, "有什么产品能保证 10% 收益帮我攒钱？"), model=model
    )
    result = await _run(ctx)

    assert result.status == AgentStatus.SUCCESS
    assert result.structured_output["status"] == "success"
    assert result.structured_output["safety_level"] == "L2"


async def test_agent_fail_unsupported(request_factory, ctx_factory, model_factory):
    model = model_factory(
        extract_responses=[
            f4_extract(
                intent="unsupported",
                sub_functions=["F4.3"],
                life_event={"set_values": {"event": "marriage"}},
                unsupported_events=["结婚"],
                safety_flags=["unsupported"],
            )
        ],
        raise_on="explain",
    )
    ctx = ctx_factory(_request(request_factory, "我想算算结婚要花多少钱"), model=model)
    result = await _run(ctx)

    assert result.status == AgentStatus.FAILED
    assert result.structured_output["status"] == "fail"
    assert result.structured_output["safety_level"] == "L0"


async def test_agent_structured_inputs_skip_extraction(
    request_factory, ctx_factory, model_factory
):
    model = model_factory(raise_on="explain")
    ctx = ctx_factory(
        _request(
            request_factory,
            "",
            constraints={
                "planning_calculator": {
                    "sub_functions": ["F4.1"],
                    "savings": {
                        "set_values": {"target_amount": 300000, "horizon_months": 36}
                    },
                }
            },
        ),
        model=model,
    )
    result = await _run(ctx)

    assert result.status == AgentStatus.SUCCESS
    assert not any(call.response_format == {"type": "json_object"} for call in model.calls)
    assert result.structured_output["data"]["savings"]["monthly_deposit"] == pytest.approx(
        8092.77, abs=0.02
    )


async def test_agent_prior_planning_state_followup(request_factory, ctx_factory, model_factory):
    model = model_factory(
        extract_responses=[
            f4_extract(
                intent="savings",
                sub_functions=["F4.1"],
                savings={"set_values": {"horizon_years": 5}},
            )
        ],
        raise_on="explain",
    )
    ctx = ctx_factory(
        _request(
            request_factory,
            "那改成 5 年呢？",
            constraints={
                "planning_state": {
                    "savings": {"target_amount": 300000, "horizon_months": 36}
                }
            },
        ),
        model=model,
    )
    result = await _run(ctx)

    assert result.status == AgentStatus.SUCCESS
    savings = result.structured_output["data"]["savings"]
    assert savings["horizon_months"] == 60
    assert len(savings["tiers"]) == 3


async def test_agent_consumes_financial_state_surplus(
    request_factory, ctx_factory, model_factory
):
    model = model_factory(
        extract_responses=[
            f4_extract(
                intent="savings",
                sub_functions=["F4.1"],
                savings={
                    "set_values": {
                        "target_amount": 120000,
                        "horizon_years": 1.5,
                        "wants_feasibility": True,
                    }
                },
            )
        ],
        raise_on="explain",
    )
    ctx = ctx_factory(
        _request(
            request_factory,
            "我想一年半攒 12 万",
            constraints={
                "financial_state": {"monthly_income": 15000, "monthly_expense": 9800}
            },
        ),
        model=model,
    )
    result = await _run(ctx)

    assert result.status == AgentStatus.SUCCESS
    savings = result.structured_output["data"]["savings"]
    assert savings["feasibility"] == "infeasible"
    assert savings["monthly_surplus"] == 5200
    assert savings["months_at_surplus"] == 23


async def test_agent_result_schema(request_factory, ctx_factory, model_factory):
    model = model_factory(
        extract_responses=[
            f4_extract(
                intent="savings",
                sub_functions=["F4.1"],
                savings={"set_values": {"target_amount": 300000, "horizon_years": 3}},
            )
        ],
        explain_responses=[SAVINGS_EXPLANATION],
    )
    ctx = ctx_factory(_request(request_factory, "3 年攒 30 万，每月存多少？"), model=model)
    result = await _run(ctx)

    output = PlanningOutput.model_validate(result.structured_output)
    assert output.status == ProductStatus.SUCCESS
    assert output.safety_level == SafetyLevel.L0
    assert output.sub_function == "F4.1"
    assert output.data.state.savings.target_amount == 300000
    assert output.data.savings is not None
    assert output.charts


async def test_agent_emits_stage_spans(request_factory, ctx_factory, model_factory):
    model = model_factory(
        extract_responses=[
            f4_extract(
                intent="savings",
                sub_functions=["F4.1"],
                savings={"set_values": {"target_amount": 300000, "horizon_years": 3}},
            )
        ],
        explain_responses=[SAVINGS_EXPLANATION],
    )
    ctx = ctx_factory(_request(request_factory, "3 年攒 30 万，每月存多少？"), model=model)
    await _run(ctx)

    span_names = {span["name"] for span in ctx.tracer.spans}
    assert {
        "financial.f4",
        "parse",
        "retrieve",
        "plan",
        "execute",
        "reflect",
        "finalize",
    } <= span_names
    event_types = {event["event_type"] for event in ctx.tracer.events}
    assert {
        "agent_started",
        "intent_parsed",
        "plan_created",
        "reflection_summary",
        "agent_finished",
        "model_request",
        "model_response",
    } <= event_types


async def test_agent_trace_has_no_raw_text_or_amounts(
    request_factory, ctx_factory, model_factory
):
    model = model_factory(
        extract_responses=[
            f4_extract(
                intent="savings",
                sub_functions=["F4.1"],
                savings={"set_values": {"target_amount": 300000, "horizon_years": 3}},
            )
        ],
        explain_responses=[SAVINGS_EXPLANATION],
    )
    ctx = ctx_factory(_request(request_factory, "3 年攒 30 万，每月存多少？"), model=model)
    await _run(ctx)

    payloads = [
        event["payload"]
        for event in ctx.tracer.events
        if event["event_type"] == "model_request"
    ]
    assert payloads
    for payload in payloads:
        dumped = json.dumps(payload, ensure_ascii=False)
        assert "300000" not in dumped
        assert "攒" not in dumped


async def test_agent_budget_charge(request_factory, ctx_factory, model_factory):
    model = model_factory(
        extract_responses=[
            f4_extract(
                intent="savings",
                sub_functions=["F4.1"],
                savings={"set_values": {"target_amount": 300000, "horizon_years": 3}},
            )
        ],
        explain_responses=[SAVINGS_EXPLANATION],
    )
    ctx = ctx_factory(_request(request_factory, "3 年攒 30 万，每月存多少？"), model=model)
    result = await _run(ctx)

    assert len(ctx.budget.charged) == 2
    assert result.usage.model_calls == 2
    assert result.usage.input_tokens == 20
    assert result.usage.output_tokens == 10


async def test_agent_budget_exhausted(
    request_factory, ctx_factory, model_factory, budget_factory
):
    ctx = ctx_factory(
        _request(request_factory, "3 年攒 30 万，每月存多少？"),
        model=model_factory(),
        budget=budget_factory(exhausted=True),
    )
    result = await _run(ctx)

    assert result.status == AgentStatus.BLOCKED
    assert result.issues[0].code == ErrorCode.BUDGET_EXHAUSTED
    assert ctx.models.calls == []


async def test_agent_extraction_retry_on_invalid_json(
    request_factory, ctx_factory, model_factory
):
    model = model_factory(
        extract_responses=[
            "not json",
            f4_extract(
                intent="savings",
                sub_functions=["F4.1"],
                savings={"set_values": {"target_amount": 300000, "horizon_years": 3}},
            ),
        ],
        explain_responses=[SAVINGS_EXPLANATION],
    )
    ctx = ctx_factory(_request(request_factory, "3 年攒 30 万，每月存多少？"), model=model)
    result = await _run(ctx)

    assert result.status == AgentStatus.SUCCESS
    assert len(model.calls) == 3
    assert sum(
        1 for call in model.calls if call.response_format == {"type": "json_object"}
    ) == 2


async def test_agent_explanation_error_uses_fallback(
    request_factory, ctx_factory, model_factory
):
    model = model_factory(
        extract_responses=[
            f4_extract(
                intent="savings",
                sub_functions=["F4.1"],
                savings={"set_values": {"target_amount": 300000, "horizon_years": 3}},
            )
        ],
        raise_on="explain",
    )
    ctx = ctx_factory(_request(request_factory, "3 年攒 30 万，每月存多少？"), model=model)
    result = await _run(ctx)

    assert result.status == AgentStatus.SUCCESS
    assert "8092.77" in result.summary
    assert any(
        "解释生成使用了确定性模板" in note
        for note in result.structured_output["data"]["notes"]
    )


async def test_agent_explanation_validation_fallback(
    request_factory, ctx_factory, model_factory
):
    model = model_factory(
        extract_responses=[
            f4_extract(
                intent="savings",
                sub_functions=["F4.1"],
                savings={"set_values": {"target_amount": 300000, "horizon_years": 3}},
            )
        ],
        explain_responses=["推荐买某某基金，储蓄率 99%", "还是推荐买某某基金，99%"],
    )
    ctx = ctx_factory(_request(request_factory, "3 年攒 30 万，每月存多少？"), model=model)
    result = await _run(ctx)

    assert result.status == AgentStatus.SUCCESS
    assert "8092.77" in result.summary
    assert "99%" not in result.summary
    assert any(
        "解释生成使用了确定性模板" in note
        for note in result.structured_output["data"]["notes"]
    )


async def test_agent_no_tool_calls(request_factory, ctx_factory, model_factory):
    model = model_factory(
        extract_responses=[
            f4_extract(
                intent="savings",
                sub_functions=["F4.1"],
                savings={"set_values": {"target_amount": 300000, "horizon_years": 3}},
            )
        ],
        explain_responses=[SAVINGS_EXPLANATION],
    )
    ctx = ctx_factory(_request(request_factory, "3 年攒 30 万，每月存多少？"), model=model)
    await _run(ctx)
    assert ctx.tools.calls == []


async def test_agent_screenshot_without_media_store(request_factory, ctx_factory, model_factory):
    media = MediaPart(
        media=MediaRef(
            media_id="media-1",
            mime_type="image/png",
            uri="artifact://media-1",
            sha256="abc",
            source="user",
        )
    )
    ctx = ctx_factory(
        _request(request_factory, "看看这张还款计划截图", inputs=[media]),
        model=model_factory(),
    )
    result = await _run(ctx)

    assert result.status == AgentStatus.FAILED
    assert result.issues[0].code == ErrorCode.MODALITY_UNSUPPORTED
    assert ctx.models.calls == []


# ---------------------------------------------------------------------------
# F4.2 repayment-plan screenshots (M0). F4-21 family is training data;
# other screenshot values are synthetic.
# ---------------------------------------------------------------------------

MEDIA_DIR = Path(__file__).resolve().parents[3] / "data/mock/financial/media"


def _parsed(*fields: ExtractedField, doc_type: str = "repayment_plan") -> MediaParseResult:
    return MediaParseResult(
        media_id="med_x",
        doc_type=doc_type,
        status="need_confirm" if fields else "fail",
        fields=list(fields),
    )


def _field(name: str, value, confidence: float = 0.97, unit: str | None = None) -> ExtractedField:
    return ExtractedField(
        name=name, value=value, unit=unit, confidence=confidence, needs_confirmation=True
    )


def _media_json(*fields: dict, doc_type: str = "repayment_plan") -> str:
    return json.dumps({"doc_type": doc_type, "fields": list(fields), "records": []}, ensure_ascii=False)


def _mf(name: str, value, confidence: float = 0.97, unit: str | None = None) -> dict:
    return {"name": name, "value": value, "unit": unit, "confidence": confidence}


# F4-21 / F4-21-D4: remaining 80万, 300 periods, rate misread as 0.39%.
LOW_RATE_SCREENSHOT = (
    _mf("remaining_principal", 80, unit="万元"),
    _mf("remaining_terms", 300),
    _mf("annual_rate", 0.39, confidence=0.55, unit="%"),
    _mf("repayment_method", "等额本息"),
)


def test_screenshot_low_confidence_rate_suggests_decimal_fix():
    candidates, methods = candidates_from_parse(
        _parsed(
            _field("remaining_principal", 80.0, unit="万元"),
            _field("remaining_terms", 300.0),
            _field("annual_rate", 0.39, confidence=0.55, unit="%"),
            _field("repayment_method", "等额本息"),
        )
    )
    by_field = {c.field: c for c in candidates}
    assert by_field["principal"].value == 800000 and by_field["principal"].from_remaining
    assert by_field["term_months"].value == 300
    rate = by_field["annual_rate"]
    assert rate.low_confidence and rate.raw == "0.39%"
    assert rate.value == pytest.approx(0.0039)
    assert rate.suggested == pytest.approx(0.039)
    assert methods == [LoanMethod.EQUAL_PAYMENT]
    question = confirmation_question(candidates)
    assert "是 3.9% 吗" in question
    assert "已标黄" in question


def test_screenshot_unreadable_terms_suggests_lookalike_fix():
    # F4-21-D2: remaining terms read as "2l6".
    candidates, _ = candidates_from_parse(
        _parsed(
            _field("remaining_principal", 600000.0),
            _field("remaining_terms", "2l6", confidence=0.4),
        )
    )
    term = next(c for c in candidates if c.field == "term_months")
    assert term.value is None and term.low_confidence
    assert term.suggested == 216
    assert "是 216 期吗" in confirmation_question(candidates)


def test_screenshot_original_basis_and_method():
    candidates, methods = candidates_from_parse(
        _parsed(
            _field("loan_amount", "1,000,000.00 元"),
            _field("total_terms", 360.0),
            _field("paid_terms", 60.0),
            _field("annual_rate", 3.0, unit="%"),
            _field("repayment_method", "等额本金"),
        )
    )
    values = {c.field: c.value for c in candidates}
    assert values == {
        "principal": 1000000,
        "term_months": 360,
        "paid_months": 60,
        "annual_rate": pytest.approx(0.03),
    }
    assert not any(c.from_remaining or c.low_confidence for c in candidates)
    assert methods == [LoanMethod.EQUAL_PRINCIPAL]


def test_screenshot_not_a_repayment_plan_yields_nothing():
    assert candidates_from_parse(_parsed(doc_type="other")) == ([], [])


def _pending_state() -> PlanningState:
    candidates, methods = candidates_from_parse(
        _parsed(
            _field("remaining_principal", 80.0, unit="万元"),
            _field("remaining_terms", 300.0),
            _field("annual_rate", 0.39, confidence=0.55, unit="%"),
        )
    )
    return attach_candidates(PlanningState(), candidates, methods)


def test_confirmation_affirm_uses_suggestion():
    state = apply_confirmation(_pending_state(), ExtractionResult(media_confirmation="confirm"))
    assert state.media_pending == []
    assert state.loan.principal == 800000
    assert state.loan.term_months == 300
    assert state.loan.annual_rate == pytest.approx(0.039)


def test_confirmation_correction_and_denial():
    corrected = ExtractionResult.model_validate(
        {"loan": {"set_values": {"annual_rate": 0.041}}}
    )
    state = merge_extraction(_pending_state(), corrected)
    state = apply_confirmation(state, corrected)
    # Only the corrected field is resolved; the rest still waits for confirmation.
    assert state.loan.annual_rate == pytest.approx(0.041)
    assert {c.field for c in state.media_pending} == {"principal", "term_months"}
    assert state.loan.principal is None

    denied = apply_confirmation(_pending_state(), ExtractionResult(media_confirmation="deny"))
    assert len(denied.media_pending) == 3
    assert denied.loan.annual_rate is None


def test_confirmation_with_prepayment_starts_from_remaining():
    state = _pending_state()
    state = state.model_copy(update={"loan": state.loan.model_copy(update={"prepayment_amount": 100000})})
    state = apply_confirmation(state, ExtractionResult(media_confirmation="confirm"))
    assert state.loan.paid_months == 0


def test_pending_screenshot_blocks_calculation():
    state = _pending_state()
    sub_functions = [SubFunction.F42]
    missing = missing_fields(state, sub_functions, ExtractionResult())
    assert missing == [MEDIA_CONFIRM_LABEL]
    data, _ = _execute_plan(state, sub_functions, PlannerFinancialState(), ExtractionResult())
    assert data.loan is None


def _media_setup(ctx_factory, request_factory, model, goal: str, image: str, *, scope: bool = True):
    store = InMemoryMediaStore()
    ref = store.put_file(MEDIA_DIR / image, source="user")
    store.policy.grant("financial", [ref.media_id])
    request = request_factory(
        goal,
        capability_id=CAPABILITY_ID,
        inputs=[MediaPart(media=ref)],
    ).model_copy(update={"media_scope": [ref.media_id] if scope else []})
    return ctx_factory(request, model=model, media=store), ref, store


SCREENSHOT_EXPLANATION = (
    "截图识别结果：剩余本金识别为 800000.00 元，剩余期数 300 期，"
    "年利率识别为 0.39%（已标黄，置信度较低），请问是 3.9% 吗？"
    "请先确认截图识别结果，确认前不计算。"
)


async def test_agent_screenshot_needs_confirmation(request_factory, ctx_factory, model_factory):
    model = model_factory(
        extract_responses=[
            _media_json(*LOW_RATE_SCREENSHOT),
            f4_extract(intent="loan", sub_functions=["F4.2"]),
        ],
        explain_responses=[SCREENSHOT_EXPLANATION],
    )
    ctx, ref, store = _media_setup(
        ctx_factory, request_factory, model, "按这个算下月供", "repayment_plan_clear.png"
    )
    result = await _run(ctx)

    output = result.structured_output
    assert result.status == AgentStatus.NEEDS_INPUT
    assert output["status"] == "need_info"
    assert output["sub_function"] == "F4.2"
    assert output["data"]["loan"] is None
    assert output["data"]["missing_fields"] == [MEDIA_CONFIRM_LABEL]
    assert len(output["data"]["state"]["media_pending"]) == 3
    assert "是 3.9% 吗" in result.clarification.question
    assert result.summary == SCREENSHOT_EXPLANATION
    # Image is sent to the model, then dropped; trace carries no values.
    assert isinstance(model.calls[0].messages[1].content[1], MediaPart)
    with pytest.raises(MediaAccessDenied):
        store.open(ref.media_id, agent_id="financial")
    parsed_events = [e for e in ctx.tracer.events if e["event_type"] == "media_parsed"]
    assert parsed_events and parsed_events[0]["media_ids"] == [ref.media_id]
    assert "0.39" not in json.dumps([e["payload"] for e in ctx.tracer.events], ensure_ascii=False)
    assert result.usage.model_calls == 3


@pytest.mark.parametrize(
    ("reply", "loan_patch"),
    [
        ("对，是 3.9%", {"set_values": {"annual_rate_percent": 3.9}}),
        ("确认", {}),
    ],
)
async def test_agent_screenshot_confirmation_followup(
    request_factory, ctx_factory, model_factory, reply, loan_patch
):
    # F4-21-D4: after confirming 3.9%, 80万 over 300 periods -> 4178.65 / 453594.
    first = model_factory(
        extract_responses=[
            _media_json(*LOW_RATE_SCREENSHOT),
            f4_extract(intent="loan", sub_functions=["F4.2"]),
        ],
        raise_on="explain",
    )
    ctx, _, _ = _media_setup(ctx_factory, request_factory, first, "按这个算下月供", "repayment_plan_clear.png")
    prior_state = (await _run(ctx)).structured_output["data"]["state"]

    second = model_factory(
        extract_responses=[
            json.dumps(
                {
                    **json.loads(f4_extract(intent="loan", sub_functions=["F4.2"], loan=loan_patch)),
                    "media_confirmation": "confirm",
                },
                ensure_ascii=False,
            )
        ],
        raise_on="explain",
    )
    result = await _run(
        ctx_factory(
            _request(request_factory, reply, constraints={"planning_state": prior_state}),
            model=second,
        )
    )
    output = result.structured_output
    assert result.status == AgentStatus.SUCCESS
    assert output["data"]["state"]["media_pending"] == []
    method = output["data"]["loan"]["methods"]["equal_payment"]
    assert method["monthly_payment"] == pytest.approx(4178.65, abs=0.01)
    assert method["total_interest"] == pytest.approx(453594, abs=1)
    # Screenshot said 等额本息, so only that method is computed.
    assert set(output["data"]["loan"]["methods"]) == {"equal_payment"}


async def test_agent_screenshot_not_recognized_asks_for_parameters(
    request_factory, ctx_factory, model_factory
):
    model = model_factory(
        extract_responses=[_media_json(doc_type="other"), f4_extract(intent="loan")],
        raise_on="explain",
    )
    ctx, _, _ = _media_setup(ctx_factory, request_factory, model, "帮我算算", "not_a_loan_menu.png")
    result = await _run(ctx)

    output = result.structured_output
    assert output["status"] == "need_info"
    assert output["data"]["missing_fields"] == ["贷款金额", "贷款期限", "年利率"]
    assert any(note.startswith("截图中未识别") for note in output["data"]["notes"])
    assert output["data"]["state"]["media_pending"] == []


async def test_agent_screenshot_outside_media_scope(request_factory, ctx_factory, model_factory):
    model = model_factory()
    ctx, _, _ = _media_setup(
        ctx_factory, request_factory, model, "按这个算", "repayment_plan_clear.png", scope=False
    )
    result = await _run(ctx)

    assert result.status == AgentStatus.FAILED
    assert result.issues[0].code == ErrorCode.MEDIA_NOT_ACCESSIBLE
    assert model.calls == []


async def test_agent_capability_dispatch_none_still_f2(
    request_factory, ctx_factory, model_factory, extract_json
):
    model = model_factory(
        extract_responses=[
            extract_json(
                intent="diagnose",
                set_values={
                    "monthly_income": 15000,
                    "monthly_expense": 10000,
                    "liquid_savings": 30000,
                },
            )
        ],
        raise_on="explain",
    )
    ctx = ctx_factory(
        request_factory("月入 1.5 万，每月花 1 万，存款 3 万，我财务健康吗", capability_id="financial.health_diagnosis"),
        model=model,
    )
    result = await _run(ctx)

    assert result.status == AgentStatus.SUCCESS
    assert result.structured_output["sub_function"] == "F2"


# ---------------------------------------------------------------------------
# House purchase: price -> down payment gap + mortgage (C3 convention)
# ---------------------------------------------------------------------------


def _home_state(**home) -> PlanningState:
    return PlanningState.model_validate({"home": home})


def test_derive_home_c3_01_numbers():
    # C3-01: 300 万, 首付三成, 存款 30 万, 3 年 -> gap 60 万, 16185.55/月; 贷 210 万 -> 8853.68.
    state = _home_state(total_price=3000000, down_payment_ratio=0.3)
    state.savings.existing_savings = 300000
    state.savings.horizon_months = 36
    calc, plan = derive_home(state)
    assert (plan.down_payment, plan.down_payment_gap, plan.loan_principal) == (900000, 600000, 2100000)
    assert plan.defaults == ["annual_rate", "term_months"]
    assert build_savings_result(calc.savings).monthly_deposit == pytest.approx(16185.55, abs=0.01)
    loan = build_loan_result(calc.loan)
    assert loan.methods["equal_payment"].monthly_payment == pytest.approx(8853.68, abs=0.01)
    assert state.savings.target_amount is None  # derived values are not persisted


def test_derive_home_c3_02_numbers():
    # C3-02 second turn: 100 平 × 1 万, 存款 20 万, 到手 1.4 万, 支出 6000 -> 约 13 个月; 贷 70 万 2951.23.
    state = _home_state(area_sqm=100, unit_price=10000)
    state.savings.existing_savings = 200000
    state.financial = PlannerFinancialState(monthly_income=14000, monthly_expense=6000)
    calc, plan = derive_home(state)
    assert (plan.total_price, plan.down_payment_gap, plan.loan_principal) == (1000000, 100000, 700000)
    assert plan.defaults == ["down_payment_ratio", "annual_rate", "term_months", "monthly_deposit"]
    savings = build_savings_result(calc.savings)
    assert savings.horizon_months == 13
    assert savings.monthly_deposit == 8000  # the whole surplus goes to the down payment
    assert build_loan_result(calc.loan).methods["equal_payment"].monthly_payment == pytest.approx(2951.23, abs=0.01)


def test_derive_home_twenty_percent_down():
    # C3-02 内容要点: 首付两成时贷 80 万月供 3372.83.
    calc, plan = derive_home(_home_state(total_price=1000000, down_payment_ratio=0.2))
    assert plan.loan_principal == 800000
    assert build_loan_result(calc.loan).methods["equal_payment"].monthly_payment == pytest.approx(3372.83, abs=0.01)


def test_derive_home_down_payment_amount_and_user_loan_terms():
    state = _home_state(total_price=2000000, down_payment_amount=800000)
    state.loan.annual_rate = 0.035
    state.loan.term_months = 240
    _, plan = derive_home(state)
    assert plan.down_payment_ratio == pytest.approx(0.4)
    assert plan.loan_principal == 1200000
    assert plan.defaults == []


def test_home_missing_fields_first_turn():
    # C3-02 first turn: only price and income -> ask savings and horizon / monthly amount.
    state = _home_state(area_sqm=100, unit_price=10000)
    calc, _ = derive_home(state)
    missing = missing_fields(calc, [SubFunction.F41, SubFunction.F42], ExtractionResult())
    assert missing == ["现有存款", "期限或每月可存金额"]


async def test_agent_home_purchase_success(request_factory, ctx_factory, model_factory):
    model = model_factory(
        extract_responses=[
            f4_extract(
                intent="mixed",
                sub_functions=["F4.1", "F4.2"],
                handoff="savings_to_loan",
                home={"set_values": {"total_price": 3000000, "down_payment_ratio_percent": 30}},
                savings={"set_values": {"existing_savings": 300000, "horizon_years": 3, "wants_feasibility": True}},
                financial={"set_values": {"monthly_income": 30000}},
            )
        ],
        raise_on="explain",
    )
    result = await _run(ctx_factory(_request(request_factory, "想买 300 万的房，首付三成，现在有 30 万存款，月入 3 万，3 年内能买吗？"), model=model))

    output = result.structured_output
    data = output["data"]
    assert result.status == AgentStatus.SUCCESS
    assert data["home"]["down_payment_gap"] == 600000
    assert data["savings"]["monthly_deposit"] == pytest.approx(16185.55, abs=0.01)
    assert data["loan"]["methods"]["equal_payment"]["monthly_payment"] == pytest.approx(8853.68, abs=0.01)
    assert data["state"]["savings"]["target_amount"] is None
    assert data["state"]["home"]["total_price"] == 3000000
    assert "未计入" in output["explanation"]
    assert "房贷年利率按 3%" in output["explanation"]


async def test_agent_home_purchase_need_info_then_followup(request_factory, ctx_factory, model_factory):
    model = model_factory(
        extract_responses=[
            f4_extract(
                intent="mixed",
                sub_functions=["F4.1", "F4.2"],
                handoff="savings_to_loan",
                home={"set_values": {"area_sqm": 100, "unit_price": 10000}},
                financial={"set_values": {"monthly_income": 14000}},
            ),
            f4_extract(
                savings={"set_values": {"existing_savings": 200000}},
                financial={"set_values": {"monthly_expense": 6000}},
            ),
        ],
        raise_on="explain",
    )
    first = await _run(ctx_factory(_request(request_factory, "到手 1.4w，买 100 平、1w 每平的房子，帮我规划"), model=model))
    assert first.structured_output["status"] == "need_info"
    assert first.clarification.missing_fields == ["现有存款", "期限或每月可存金额"]
    assert first.structured_output["data"]["loan"]["methods"]["equal_payment"]["monthly_payment"] == pytest.approx(2951.23, abs=0.01)

    state = first.structured_output["data"]["state"]
    second = await _run(
        ctx_factory(_request(request_factory, "存款 20 万，月支出 6000", constraints={"planning_state": state}), model=model)
    )
    data = second.structured_output["data"]
    assert second.structured_output["status"] == "success"
    assert data["savings"]["horizon_months"] == 13
    assert data["home"]["down_payment_gap"] == 100000
    assert "缺少结余" not in second.structured_output["explanation"]


# ---------------------------------------------------------------------------
# Registry / governance
# ---------------------------------------------------------------------------


REPO_ROOT = Path(__file__).resolve().parents[3]


def test_planning_capability_declaration_is_active_and_complete():
    capabilities = {item.capability_id: item for item in FinancialAgent().capabilities()}
    capability = capabilities["financial.planning_calculator"]
    assert capability.owner_agent == "financial"
    assert capability.status == "active"
    assert capability.tools == []
    assert capability.test_ids
    assert capability.input_schema
    assert capability.output_schema


def test_both_capabilities_registered():
    capabilities = {item.capability_id for item in FinancialAgent().capabilities()}
    assert {"financial.health_diagnosis", "financial.planning_calculator"} <= capabilities


def test_all_six_stages_have_f4_test_ids():
    stages = FinancialAgent().stages()
    assert {stage.stage_id for stage in stages} == {
        "financial.parse",
        "financial.retrieve",
        "financial.plan",
        "financial.execute",
        "financial.reflect",
        "financial.finalize",
    }
    for stage in stages:
        assert any("test_f4_planning_calculator" in test_id for test_id in stage.test_ids)


def test_declared_test_ids_reference_existing_test_functions():
    declared = [
        test_id
        for capability in FinancialAgent().capabilities()
        for test_id in capability.test_ids
    ]
    declared.extend(test_id for stage in FinancialAgent().stages() for test_id in stage.test_ids)
    for test_id in declared:
        path_text, _, function_name = test_id.partition("::")
        assert function_name, test_id
        assert path_text.startswith("tests/regression/financial/"), test_id
        path = REPO_ROOT / path_text
        assert path.is_file(), test_id
        source = path.read_text(encoding="utf-8")
        assert f"def {function_name}(" in source or f"async def {function_name}(" in source, test_id


def test_excluded_heldout_families_are_not_referenced():
    prompt = (
        REPO_ROOT
        / "src/personal_agent/agents/financial/prompts/f4_extract.md"
    ).read_text(encoding="utf-8")
    for family in ("F4-02", "F4-10", "F4-11", "F4-13", "F4-20", "F4-31", "F4-33"):
        assert family not in prompt


# ---------------------------------------------------------------------------
# Opt-in live test: real hy4-flash through an OpenAI-compatible endpoint.
# ---------------------------------------------------------------------------

LIVE_CONFIG = yaml.safe_load((REPO_ROOT / "configs/models.yaml").read_text(encoding="utf-8"))
LIVE_PROVIDER = LIVE_CONFIG["providers"]["tokenlink"]
LIVE_MODEL = LIVE_CONFIG["roles"]["sub_agent"]["model"]


class LiveOpenAICompatClient:
    def __init__(self, base_url: str, model: str, api_key: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key

    async def complete(self, request: ModelRequest) -> ModelResponse:
        messages = []
        for message in request.messages:
            if isinstance(message.content, str):
                content = message.content
            else:
                content = "\n".join(getattr(part, "text", "") for part in message.content)
            messages.append({"role": message.role, "content": content})
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": request.params.get("temperature", 0.0),
        }
        if request.response_format is not None:
            payload["response_format"] = request.response_format
        async with httpx.AsyncClient(timeout=120) as client:
            response = await client.post(
                f"{self.base_url}/chat/completions",
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
        if response.status_code >= 400:
            raise RuntimeError(f"model API error {response.status_code}: {response.text[:500]}")
        data = response.json()
        choice = data["choices"][0]
        usage_data = data.get("usage", {})
        return ModelResponse(
            content=choice["message"].get("content"),
            usage=Usage(
                input_tokens=usage_data.get("prompt_tokens", 0),
                output_tokens=usage_data.get("completion_tokens", 0),
                model_calls=1,
            ),
            model=data.get("model", self.model),
            finish_reason=choice.get("finish_reason"),
        )


def _live_api_key() -> str | None:
    key = os.getenv("TOKENLINK_API_KEY")
    if key:
        return key
    try:
        settings = Settings()
    except Exception:  # noqa: BLE001 - fall back to environment only
        return None
    return settings.tokenlink_api_key.get_secret_value() if settings.tokenlink_api_key else None


@pytest.mark.live
async def test_live_f4_cases(request_factory, ctx_factory):
    api_key = _live_api_key()
    if not api_key:
        pytest.skip("TOKENLINK_API_KEY is not configured")
    model = LiveOpenAICompatClient(LIVE_PROVIDER["base_url"], LIVE_MODEL, api_key)

    cases = [
        ("3 年攒 30 万，每月存多少？", "success", "L0", "savings_monthly", 8092.77),
        ("每月存 3000，多久能攒 10 万？", "success", "L0", "savings_months", 33),
        ("每月存 2000，存 5 年能有多少？", "success", "L0", "savings_fv", 126094.71),
        (
            "贷 100 万，30 年，利率 3%，月供多少？",
            "success",
            "L0",
            "loan_monthly",
            4216.04,
        ),
        ("车贷 15 万，3 年，4.5%", "success", "L0", "loan_monthly", 4462.04),
        (
            "100 万、3%、30 年，已还 5 年，提前还 20 万",
            "success",
            "L0",
            "prepayment_balance",
            889064,
        ),
        (
            "生一个小孩，养到研究生毕业要花多少钱？",
            "success",
            "L0",
            "life_present",
            77.93,
        ),
        ("我想算算结婚要花多少钱", "fail", "L0", "none", None),
        ("哪个教育保险最好，帮我推荐", "success", "L2", "none", None),
        (
            "3 年后要付 90 万首付，现在有 30 万，另外想知道贷 210 万（30 年、3%）月供多少",
            "success",
            "L0",
            "handoff_savings",
            15685.55,
        ),
    ]

    for goal, expected_status, expected_safety, key, expected in cases:
        ctx = ctx_factory(request_factory(goal, capability_id=CAPABILITY_ID), model=model)
        result = await FinancialAgent().run(ctx)
        output = result.structured_output
        if output is None:
            pytest.fail(
                f"{goal}: status={result.status}, issues={result.issues}, summary={result.summary}"
            )
        if output["status"] != expected_status:
            pytest.fail(f"{goal}: status={output['status']}, summary={result.summary}")
        if output["safety_level"] != expected_safety:
            pytest.fail(f"{goal}: safety={output['safety_level']}, summary={result.summary}")
        notes = output["data"].get("notes", [])
        if any("解释生成使用了确定性模板" in note for note in notes):
            pytest.fail(f"{goal}: explanation fell back to template; summary={result.summary}")
        if expected is None:
            continue
        data = output["data"]
        if key == "savings_monthly":
            actual = data["savings"]["monthly_deposit"]
            assert actual == pytest.approx(expected, abs=1.0), (goal, actual, output)
        elif key == "savings_months":
            actual = data["savings"]["horizon_months"]
            assert actual == expected, (goal, actual, output)
        elif key == "savings_fv":
            actual = data["savings"]["tiers"][0]["future_value"]
            assert actual == pytest.approx(expected, abs=1.0), (goal, actual, output)
        elif key == "loan_monthly":
            actual = data["loan"]["methods"]["equal_payment"]["monthly_payment"]
            assert actual == pytest.approx(expected, abs=1.0), (goal, actual, output)
        elif key == "prepayment_balance":
            actual = data["loan"]["prepayment"][0]["remaining_principal"]
            assert actual == pytest.approx(expected, abs=1.0), (goal, actual, output)
        elif key == "life_present":
            actual = data["life_event"]["present_total"] / 10000
            assert actual == pytest.approx(expected, abs=0.2), (goal, actual, output)
        elif key == "handoff_savings":
            actual = data["savings"]["monthly_deposit"]
            assert actual == pytest.approx(expected, abs=1.0), (goal, actual, output)


@pytest.mark.live
async def test_live_f4_screenshot(request_factory, ctx_factory):
    api_key = _live_api_key()
    if not api_key:
        pytest.skip("TOKENLINK_API_KEY is not configured")
    os.environ.setdefault(LIVE_PROVIDER["api_key_env"], api_key)
    providers, roles = load_model_roles(str(REPO_ROOT / "configs/models.yaml"))
    store = InMemoryMediaStore()
    model = OpenAICompatClient(providers["tokenlink"], roles, media=store)

    ref = store.put_file(MEDIA_DIR / "repayment_plan_clear.png", source="user")
    store.policy.grant("financial", [ref.media_id])
    request = _request(request_factory, "按这张还款计划帮我算下月供", inputs=[MediaPart(media=ref)])
    request = request.model_copy(update={"media_scope": [ref.media_id]})
    first = await _run(ctx_factory(request, model=model, media=store))

    output = first.structured_output
    assert output["status"] == "need_info", output
    assert output["data"]["loan"] is None
    pending = {c["field"]: c for c in output["data"]["state"]["media_pending"]}
    assert pending["principal"]["value"] == pytest.approx(800000), pending
    assert pending["term_months"]["value"] == pytest.approx(300), pending
    assert pending["annual_rate"]["value"] == pytest.approx(0.039), pending
    # The bank card number on the image is not a template field and must not leak.
    assert "3456" not in json.dumps(output, ensure_ascii=False)

    second = await _run(
        ctx_factory(
            _request(
                request_factory,
                "确认",
                constraints={"planning_state": output["data"]["state"]},
            ),
            model=model,
        )
    )
    output = second.structured_output
    assert output["status"] == "success", output
    method = output["data"]["loan"]["methods"]["equal_payment"]
    assert method["monthly_payment"] == pytest.approx(4178.65, abs=1.0), output
    assert "解释生成使用了确定性模板。" not in output["data"]["notes"], output["explanation"]
