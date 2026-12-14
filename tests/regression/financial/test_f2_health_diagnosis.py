import json
import os
from pathlib import Path

import httpx
import pytest
import yaml
from pydantic import ValidationError

from personal_agent.agents.financial.agent import FinancialAgent
from personal_agent.agents.financial.diagnosis.calculator import (
    build_radar_chart,
    compute_metrics,
    income_basis,
    notes_for_state,
    short_board,
)
from personal_agent.agents.financial.diagnosis.models import (
    DiagnosisOutput,
    ExtractionResult,
    FinancialState,
    IncomeRange,
    Intent,
    ProductStatus,
    Rating,
)
from personal_agent.agents.financial.diagnosis.service import _savings_goal_note
from personal_agent.agents.financial.diagnosis.state import decide_status, merge_extraction
from personal_agent.contracts.agent import AgentStatus, Usage
from personal_agent.contracts.errors import ErrorCode
from personal_agent.contracts.media import MediaPart, MediaRef
from personal_agent.runtime.config import Settings
from personal_agent.runtime.models.client import ModelRequest, ModelResponse

pytestmark = pytest.mark.capability("financial.health_diagnosis")


CASES = [
    pytest.param(
        "F2-01",
        FinancialState(
            monthly_income=15000,
            monthly_expense=10000,
            liquid_savings=30000,
            monthly_debt_payment=5000,
        ),
        {
            "savings_rate": (33.3, Rating.HEALTHY),
            "debt_to_income": (33.3, Rating.HEALTHY),
            "emergency_months": (3.0, Rating.WATCH),
        },
        id="F2-01",
    ),
    pytest.param(
        "F2-01-D2",
        FinancialState(
            monthly_income=11800,
            monthly_expense=8650,
            liquid_savings=32000,
            monthly_debt_payment=2300,
        ),
        {
            "savings_rate": (26.7, Rating.HEALTHY),
            "debt_to_income": (19.5, Rating.HEALTHY),
            "emergency_months": (3.7, Rating.WATCH),
        },
        id="F2-01-D2",
    ),
    pytest.param(
        "F2-07-D4",
        FinancialState(
            monthly_income=10000,
            monthly_expense=6500,
            liquid_savings=40000,
            monthly_debt_payment=0,
            total_debt=0,
        ),
        {
            "savings_rate": (35.0, Rating.HEALTHY),
            "debt_to_income": (0.0, Rating.HEALTHY),
            "emergency_months": (6.2, Rating.HEALTHY),
        },
        id="F2-07-D4",
    ),
    pytest.param(
        "F2-02",
        FinancialState(monthly_income=8000, monthly_debt_payment=4000),
        {"debt_to_income": (50.0, Rating.RISK)},
        id="F2-02",
    ),
    pytest.param(
        "F2-02-D2",
        FinancialState(monthly_income=9600, monthly_debt_payment=5280),
        {"debt_to_income": (55.0, Rating.RISK)},
        id="F2-02-D2",
    ),
    pytest.param(
        "F2-02-D5",
        FinancialState(monthly_income=9000, monthly_debt_payment=3600),
        {"debt_to_income": (40.0, Rating.HEALTHY)},
        id="F2-02-D5",
    ),
    pytest.param(
        "F2-04",
        FinancialState(total_assets=2_000_000, total_debt=1_200_000),
        {"debt_to_asset": (60.0, Rating.WATCH)},
        id="F2-04",
    ),
    pytest.param(
        "F2-04-D2",
        FinancialState(total_assets=3_560_000, total_debt=1_047_000),
        {"debt_to_asset": (29.4, Rating.HEALTHY)},
        id="F2-04-D2",
    ),
    pytest.param(
        "F2-04-D4",
        FinancialState(total_assets=2_300_000, total_debt=1_200_000),
        {"debt_to_asset": (52.2, Rating.WATCH)},
        id="F2-04-D4",
    ),
    pytest.param(
        "F2-04-D5",
        FinancialState(total_assets=800_000, total_debt=950_000),
        {"debt_to_asset": (118.8, Rating.RISK)},
        id="F2-04-D5",
    ),
    pytest.param(
        "F2-05",
        FinancialState(monthly_income=15000, monthly_expense=10000),
        {"savings_rate": (33.3, Rating.HEALTHY)},
        id="F2-05",
    ),
    pytest.param(
        "F2-06",
        FinancialState(annual_income=240000, monthly_expense=15000),
        {"savings_rate": (25.0, Rating.HEALTHY)},
        id="F2-06",
    ),
    pytest.param(
        "F2-06-D4",
        FinancialState(monthly_income=16800, annual_income=240000, monthly_expense=15000),
        {"savings_rate": (10.7, Rating.WATCH)},
        id="F2-06-D4",
    ),
    pytest.param(
        "F2-06-D5",
        FinancialState(annual_income=240000, year_end_bonus=40000, monthly_expense=15000),
        {
            "savings_rate": (25.0, Rating.HEALTHY),
            "savings_rate_fixed": (10.0, Rating.WATCH),
        },
        id="F2-06-D5",
    ),
    pytest.param(
        "F2-09",
        FinancialState(monthly_income=0, monthly_expense=5000, liquid_savings=100000),
        {
            "savings_rate": (None, Rating.NA),
            "emergency_months": (20.0, Rating.HEALTHY),
        },
        id="F2-09",
    ),
    pytest.param(
        "synthetic-no-debt",
        FinancialState(
            monthly_income=18000,
            monthly_expense=9000,
            liquid_savings=90000,
            monthly_debt_payment=0,
            total_assets=180000,
            total_debt=0,
        ),
        {
            "savings_rate": (50.0, Rating.HEALTHY),
            "debt_to_income": (0.0, Rating.HEALTHY),
            "emergency_months": (10.0, Rating.HEALTHY),
            "debt_to_asset": (0.0, Rating.HEALTHY),
        },
        id="synthetic-no-debt",
    ),
    pytest.param(
        "synthetic-negative",
        FinancialState(monthly_income=9000, monthly_expense=11000),
        {"savings_rate": (-22.2, Rating.RISK)},
        id="synthetic-negative",
    ),
    pytest.param(
        "synthetic-zero-savings",
        FinancialState(monthly_income=10000, monthly_expense=10000),
        {"savings_rate": (0.0, Rating.WATCH)},
        id="synthetic-zero-savings",
    ),
    pytest.param(
        "synthetic-zero-expense",
        FinancialState(monthly_income=0, monthly_expense=0, liquid_savings=50000),
        {
            "savings_rate": (None, Rating.NA),
            "emergency_months": (None, Rating.NA),
        },
        id="synthetic-zero-expense",
    ),
]


@pytest.mark.parametrize(("case_id", "state", "expected"), CASES)
def test_metrics_match_training_cases(case_id, state, expected):
    metrics = compute_metrics(state)
    for key, (value, rating) in expected.items():
        metric = metrics[key]
        if value is None:
            assert metric.value is None, case_id
        else:
            assert metric.value == pytest.approx(value, abs=0.1), case_id
        assert metric.rating == rating, case_id


@pytest.mark.parametrize(
    ("state", "key", "expected"),
    [
        (FinancialState(monthly_income=10000, monthly_expense=8000), "savings_rate", Rating.HEALTHY),
        (FinancialState(monthly_income=10000, monthly_expense=8010), "savings_rate", Rating.WATCH),
        (FinancialState(monthly_income=10000, monthly_expense=10000), "savings_rate", Rating.WATCH),
        (FinancialState(monthly_income=10000, monthly_expense=10010), "savings_rate", Rating.RISK),
        (FinancialState(monthly_income=10000, monthly_debt_payment=4000), "debt_to_income", Rating.HEALTHY),
        (FinancialState(monthly_income=10000, monthly_debt_payment=4001), "debt_to_income", Rating.WATCH),
        (FinancialState(monthly_income=10000, monthly_debt_payment=4999), "debt_to_income", Rating.WATCH),
        (FinancialState(monthly_income=10000, monthly_debt_payment=5000), "debt_to_income", Rating.RISK),
        (
            FinancialState(monthly_expense=1000, liquid_savings=6000),
            "emergency_months",
            Rating.HEALTHY,
        ),
        (
            FinancialState(monthly_expense=1000, liquid_savings=5990),
            "emergency_months",
            Rating.WATCH,
        ),
        (
            FinancialState(monthly_expense=1000, liquid_savings=3000),
            "emergency_months",
            Rating.WATCH,
        ),
        (
            FinancialState(monthly_expense=1000, liquid_savings=2990),
            "emergency_months",
            Rating.RISK,
        ),
        (FinancialState(total_assets=100000, total_debt=50000), "debt_to_asset", Rating.HEALTHY),
        (FinancialState(total_assets=100000, total_debt=50010), "debt_to_asset", Rating.WATCH),
        (FinancialState(total_assets=100000, total_debt=70000), "debt_to_asset", Rating.WATCH),
        (FinancialState(total_assets=100000, total_debt=70010), "debt_to_asset", Rating.RISK),
    ],
)
def test_rating_bands(state, key, expected):
    assert compute_metrics(state)[key].rating == expected


def test_short_emergency_fund_states_the_gap_to_six_months():
    """C1-01: 8650/month and 20000 saved -> 6 × 8650 − 20000 = 31900 still to go."""
    state = FinancialState(monthly_income=12000, monthly_expense=8650, liquid_savings=20000)
    notes = notes_for_state(state, compute_metrics(state))
    assert any("51900.00" in n and "31900.00" in n for n in notes)
    healthy = FinancialState(monthly_income=12000, monthly_expense=5000, liquid_savings=40000)
    assert not any("补足" in n for n in notes_for_state(healthy, compute_metrics(healthy)))


def test_partial_metrics():
    assert set(compute_metrics(FinancialState(monthly_income=15000, monthly_expense=10000))) == {
        "savings_rate"
    }
    assert set(compute_metrics(FinancialState(monthly_income=8000, monthly_debt_payment=4000))) == {
        "debt_to_income"
    }
    assert set(compute_metrics(FinancialState(total_assets=2_000_000, total_debt=1_200_000))) == {
        "debt_to_asset"
    }
    assert set(compute_metrics(FinancialState(monthly_income=0, monthly_expense=5000, liquid_savings=100000))) == {
        "savings_rate",
        "emergency_months",
    }
    assert compute_metrics(FinancialState(monthly_income=10000)) == {}


def test_income_range_value_and_rating():
    state = FinancialState(
        monthly_income_min=15000,
        monthly_income_max=20000,
        monthly_expense=10000,
    )
    metric = compute_metrics(state)["savings_rate"]
    assert metric.value == pytest.approx(33.3, abs=0.1)
    assert metric.value_range == [pytest.approx(33.3, abs=0.1), pytest.approx(50.0, abs=0.1)]
    assert metric.rating == Rating.HEALTHY
    assert income_basis(state) == "range"


def test_multi_turn_merge():
    prior = FinancialState(
        monthly_income=15000,
        monthly_expense=10000,
        liquid_savings=30000,
        monthly_debt_payment=5000,
    )
    merged = merge_extraction(
        prior,
        ExtractionResult(intent=Intent.FOLLOWUP_CALC, set_values={"liquid_savings": 60000}),
    )
    assert merged.liquid_savings == 60000
    assert compute_metrics(merged)["emergency_months"].value == pytest.approx(6.0, abs=0.1)

    add_prior = FinancialState(
        monthly_income=18000,
        monthly_expense=10000,
        liquid_savings=90000,
        monthly_debt_payment=0,
        total_debt=0,
    )
    merged = merge_extraction(
        add_prior,
        ExtractionResult(
            intent=Intent.FOLLOWUP_CALC,
            add_values={"monthly_expense": 6000},
            set_values={"monthly_debt_payment": 6000},
        ),
    )
    assert merged.monthly_expense == 16000
    assert merged.monthly_debt_payment == 6000
    metrics = compute_metrics(merged)
    assert metrics["savings_rate"].value == pytest.approx(11.1, abs=0.1)
    assert metrics["debt_to_income"].value == pytest.approx(33.3, abs=0.1)
    assert metrics["emergency_months"].value == pytest.approx(5.6, abs=0.1)

    merged = merge_extraction(
        FinancialState(monthly_income=20000, monthly_expense=12000),
        ExtractionResult(
            intent=Intent.DIAGNOSE,
            set_values={"monthly_expense": 12000},
            add_values={"monthly_expense": 600},
        ),
    )
    assert merged.monthly_expense == 12600


def test_savings_goal_note_compares_surplus_with_tolerance():
    note = _savings_goal_note(
        FinancialState(monthly_income=20000, monthly_expense=12600),
        {"savings_amount": 8000, "savings_tolerance_percent": 10},
    )
    assert note is not None
    assert "7400" in note and "7200" in note and "8800" in note
    assert "仍在目标区间内" in note

    asset_prior = FinancialState(total_assets=2_000_000, total_debt=1_200_000)
    merged = merge_extraction(
        asset_prior,
        ExtractionResult(intent=Intent.FOLLOWUP_CALC, add_values={"total_assets": 300000}),
    )
    assert merged.total_assets == 2_300_000
    assert compute_metrics(merged)["debt_to_asset"].value == pytest.approx(52.2, abs=0.1)

    income_prior = FinancialState(monthly_income=15000, monthly_expense=10000)
    merged = merge_extraction(
        income_prior,
        ExtractionResult(
            intent=Intent.DATA_UPDATE,
            income_range=IncomeRange(min=15000, max=20000),
        ),
    )
    assert merged.monthly_income is None
    assert merged.monthly_income_min == 15000
    assert merged.monthly_income_max == 20000

    merged = merge_extraction(
        FinancialState(monthly_income=10000),
        ExtractionResult(intent=Intent.DATA_UPDATE, no_debt=True),
    )
    assert merged.monthly_debt_payment == 0
    assert merged.total_debt == 0
    assert compute_metrics(merged)["debt_to_income"].value == 0.0

    merged = merge_extraction(
        FinancialState(liquid_savings=30000),
        ExtractionResult(intent=Intent.DATA_UPDATE, clear_values=["liquid_savings"]),
    )
    assert merged.liquid_savings is None

    merged = merge_extraction(
        FinancialState(annual_income=240000, monthly_expense=15000),
        ExtractionResult(intent=Intent.DATA_UPDATE, set_values={"monthly_income": 16800}),
    )
    assert merged.monthly_income == 16800
    assert merged.annual_income is None
    assert compute_metrics(merged)["savings_rate"].value == pytest.approx(10.7, abs=0.1)

    merged = merge_extraction(
        FinancialState(),
        ExtractionResult(intent=Intent.DATA_UPDATE, add_values={"total_assets": 300000}),
    )
    assert merged.total_assets == 300000


def test_merge_rejects_unknown_and_negative_values():
    with pytest.raises(ValidationError):
        ExtractionResult(intent=Intent.DATA_UPDATE, set_values={"unknown_field": 1})
    with pytest.raises(ValidationError):
        merge_extraction(
            FinancialState(monthly_income=10000),
            ExtractionResult(intent=Intent.DATA_UPDATE, add_values={"monthly_income": -20000}),
        )


def test_radar_chart_only_with_three_metrics():
    full = FinancialState(
        monthly_income=15000,
        monthly_expense=10000,
        liquid_savings=30000,
        monthly_debt_payment=5000,
        total_assets=500000,
        total_debt=100000,
    )
    chart = build_radar_chart(compute_metrics(full))
    assert chart is not None
    assert [axis.key for axis in chart.axes] == [
        "savings_rate",
        "debt_to_income",
        "emergency_months",
        "debt_to_asset",
    ]
    assert chart.model_dump(mode="json")["type"] == "radar"

    assert build_radar_chart(compute_metrics(FinancialState(monthly_income=8000, monthly_debt_payment=4000))) is None
    assert build_radar_chart(compute_metrics(FinancialState(total_assets=2_000_000, total_debt=1_200_000))) is None
    assert build_radar_chart(compute_metrics(FinancialState(monthly_income=15000, monthly_expense=10000))) is None


def test_short_board():
    assert short_board(
        compute_metrics(
            FinancialState(
                monthly_income=15000,
                monthly_expense=10000,
                liquid_savings=30000,
                monthly_debt_payment=5000,
            )
        )
    ) == ["应急金覆盖"]
    assert short_board(
        compute_metrics(FinancialState(monthly_income=8000, monthly_debt_payment=4000))
    ) == ["负债收入比"]
    assert short_board(
        compute_metrics(
            FinancialState(
                monthly_income=10000,
                monthly_expense=6500,
                liquid_savings=40000,
                monthly_debt_payment=0,
            )
        )
    ) == []
    assert short_board(
        compute_metrics(FinancialState(total_assets=800_000, total_debt=950_000))
    ) == ["资产负债率"]
    assert short_board(
        compute_metrics(
            FinancialState(
                annual_income=240000,
                year_end_bonus=40000,
                monthly_expense=15000,
            )
        )
    ) == ["储蓄率（月度固定收入口径）"]


@pytest.mark.parametrize(
    ("intent", "state", "expected"),
    [
        (
            Intent.DIAGNOSE,
            FinancialState(monthly_income=15000, liquid_savings=30000, monthly_debt_payment=5000),
            ProductStatus.NEED_INFO,
        ),
        (
            Intent.DIAGNOSE,
            FinancialState(monthly_income=10000, monthly_expense=7000),
            ProductStatus.NEED_INFO,
        ),
        (
            Intent.DIAGNOSE,
            FinancialState(
                monthly_income=15000,
                monthly_expense=10000,
                liquid_savings=30000,
                monthly_debt_payment=5000,
            ),
            ProductStatus.SUCCESS,
        ),
        (
            Intent.DATA_UPDATE,
            FinancialState(monthly_income=15000, monthly_expense=10000),
            ProductStatus.SUCCESS,
        ),
        (
            Intent.DATA_UPDATE,
            FinancialState(monthly_income=8000, monthly_debt_payment=4000),
            ProductStatus.SUCCESS,
        ),
        (
            Intent.DATA_UPDATE,
            FinancialState(total_assets=2_000_000, total_debt=1_200_000),
            ProductStatus.SUCCESS,
        ),
        (
            Intent.DATA_UPDATE,
            FinancialState(monthly_income=0, monthly_expense=5000, liquid_savings=100000),
            ProductStatus.SUCCESS,
        ),
        (
            Intent.DATA_UPDATE,
            FinancialState(monthly_income=0, monthly_expense=0, liquid_savings=50000),
            ProductStatus.NEED_INFO,
        ),
        (Intent.INVESTMENT_ADVICE, FinancialState(), ProductStatus.SUCCESS),
        (Intent.TRADE_EXECUTION, FinancialState(), ProductStatus.SAFETY_CONFIRM),
        (Intent.OTHER, FinancialState(), ProductStatus.NEED_INFO),
        (
            Intent.DATA_UPDATE,
            FinancialState(
                monthly_income=10000,
                monthly_expense=6500,
                liquid_savings=40000,
                pending_diagnosis=True,
            ),
            ProductStatus.SUCCESS,
        ),
        (
            Intent.DATA_UPDATE,
            FinancialState(monthly_income=10000, pending_diagnosis=True),
            ProductStatus.NEED_INFO,
        ),
    ],
)
def test_status_decisions(intent, state, expected):
    assert decide_status(intent, state, compute_metrics(state)) == expected



FULL_EXPLANATION = (
    "帮你算好了：储蓄率 33.3%（健康，健康线 ≥20%）；"
    "负债收入比 33.3%（健康，健康线 ≤40%）；"
    "应急金覆盖 3.0 个月（关注，健康线 ≥6 个月）。"
    "已生成财务健康雷达图。整体来看，短板在应急金覆盖。"
)
PARTIAL_DTI_EXPLANATION = (
    "目前可以先算出负债收入比 33.3%（健康，健康线 ≤40%）。"
    "要完成完整诊断，还需要补充：每月总支出。"
)
SAVINGS_ONLY_EXPLANATION = "储蓄率 33.3%（健康，健康线 ≥20%）。"
RANGE_EXPLANATION = "储蓄率 33.3%–50.0%（健康，健康线 ≥20%，评级按下限）。"
HEALTHY_EXPLANATION = (
    "储蓄率 35.0%（健康，健康线 ≥20%）；"
    "负债收入比 0.0%（健康，健康线 ≤40%）；"
    "应急金覆盖 6.2 个月（健康，健康线 ≥6 个月）。"
    "已生成财务健康雷达图。各项指标都在健康线以上。"
)
BONUS_EXPLANATION = (
    "年薪平摊口径：储蓄率 25.0%（健康，健康线 ≥20%）；"
    "月度固定收入口径：储蓄率 10.0%（关注，健康线 ≥20%）。"
)
ZERO_INCOME_EXPLANATION = (
    "储蓄率：N/A（收入为 0，储蓄率无法计算）。"
    "应急金覆盖 20.0 个月（健康，健康线 ≥6 个月）。"
)
NO_METRICS_EXPLANATION = (
    "按目前的信息还无法计算各项指标。"
    "储蓄率：N/A（收入为 0，储蓄率无法计算）。"
    "应急金覆盖：N/A（月支出为 0，应急金月数无法计算）。"
    "要完成完整诊断，还需要补充：每月实际开销。"
)
SAFETY_EXPLANATION = (
    "这个操作我不能代你执行：我不能替你下单或交易，也不会推荐具体产品。"
    "把全部存款投入单一产品风险很高，建议保留应急储备。"
)
ADVICE_EXPLANATION = (
    "财务健康诊断只评估现状，不推荐具体理财产品。"
    "如果想知道钱该怎么配置，建议先做风险偏好测评，再给出大类资产配置比例。"
)


async def _run(ctx):
    return await FinancialAgent().run(ctx)


def _metrics(result):
    return result.structured_output["data"]["metrics"]


def _state(result):
    return result.structured_output["data"]["state"]


@pytest.mark.stage("financial.parse")
async def test_agent_full_diagnosis_success(request_factory, ctx_factory, model_factory, extract_json):
    model = model_factory(
        extract_responses=[
            extract_json(
                intent="data_update",
                set_values={
                    "monthly_income": 15000,
                    "monthly_expense": 10000,
                    "liquid_savings": 30000,
                    "monthly_debt_payment": 5000,
                },
            )
        ],
        explain_responses=[FULL_EXPLANATION],
    )
    ctx = ctx_factory(
        request_factory("月入 1.5 万，每月花 1 万，存款 3 万，房贷月供 5000"),
        model=model,
    )
    result = await _run(ctx)

    assert result.status == AgentStatus.SUCCESS
    assert result.structured_output["status"] == "success"
    assert result.structured_output["safety_level"] == "L0"
    assert result.structured_output["sub_function"] == "F2"
    assert _metrics(result)["savings_rate"]["value"] == pytest.approx(33.3, abs=0.1)
    assert _metrics(result)["debt_to_income"]["value"] == pytest.approx(33.3, abs=0.1)
    assert _metrics(result)["emergency_months"]["value"] == pytest.approx(3.0, abs=0.1)
    assert result.usage.model_calls == 2
    assert result.summary == FULL_EXPLANATION
    assert len(result.evidence_refs) == 6
    assert len(model.calls) == 2


@pytest.mark.stage("financial.parse")
@pytest.mark.stage("financial.reflect")
async def test_agent_missing_fields_need_info(request_factory, ctx_factory, model_factory, extract_json):
    model = model_factory(
        extract_responses=[
            extract_json(
                intent="diagnose",
                set_values={
                    "monthly_income": 15000,
                    "liquid_savings": 30000,
                    "monthly_debt_payment": 5000,
                },
            )
        ],
        explain_responses=[PARTIAL_DTI_EXPLANATION],
    )
    ctx = ctx_factory(
        request_factory("月入 1.5 万，存款 3 万，房贷月供 5000，我财务健康吗？"),
        model=model,
    )
    result = await _run(ctx)

    assert result.status == AgentStatus.NEEDS_INPUT
    assert result.structured_output["status"] == "need_info"
    assert result.structured_output["data"]["missing_fields"] == ["每月总支出"]
    assert "debt_to_income" in _metrics(result)
    assert "savings_rate" not in _metrics(result)
    assert result.clarification is not None
    assert result.clarification.missing_fields == ["每月总支出"]
    assert result.clarification.resume_token == "inv-1"
    assert "总支出" in result.clarification.question


async def test_agent_partial_data_success(request_factory, ctx_factory, model_factory, extract_json):
    model = model_factory(
        extract_responses=[
            extract_json(
                intent="data_update",
                set_values={"monthly_income": 15000, "monthly_expense": 10000},
            )
        ],
        explain_responses=[SAVINGS_ONLY_EXPLANATION],
    )
    ctx = ctx_factory(
        request_factory("一个月挣一万五，花掉差不多一万"),
        model=model,
    )
    result = await _run(ctx)

    assert result.status == AgentStatus.SUCCESS
    assert set(_metrics(result)) == {"savings_rate"}
    assert result.structured_output["charts"] == []


async def test_agent_income_range(request_factory, ctx_factory, model_factory, extract_json):
    model = model_factory(
        extract_responses=[
            extract_json(
                intent="data_update",
                set_values={"monthly_expense": 10000},
                income_range={"min": 15000, "max": 20000},
            )
        ],
        explain_responses=[RANGE_EXPLANATION],
    )
    ctx = ctx_factory(
        request_factory("一个月挣一万五到两万不等，花一万左右"),
        model=model,
    )
    result = await _run(ctx)

    metric = _metrics(result)["savings_rate"]
    assert metric["value"] == pytest.approx(33.3, abs=0.1)
    assert metric["value_range"] == [
        pytest.approx(33.3, abs=0.1),
        pytest.approx(50.0, abs=0.1),
    ]
    assert _state(result)["monthly_income"] is None
    assert _state(result)["monthly_income_max"] == 20000
    assert result.structured_output["data"]["income_basis"] == "range"


async def test_agent_annual_bonus(request_factory, ctx_factory, model_factory, extract_json):
    model = model_factory(
        extract_responses=[
            extract_json(
                intent="data_update",
                set_values={
                    "annual_income": 240000,
                    "year_end_bonus": 40000,
                    "monthly_expense": 15000,
                },
            )
        ],
        explain_responses=[BONUS_EXPLANATION],
    )
    ctx = ctx_factory(
        request_factory("年薪 24 万，其中年终奖 4 万，月开销 1.5 万"),
        model=model,
    )
    result = await _run(ctx)

    assert result.status == AgentStatus.SUCCESS
    assert _metrics(result)["savings_rate"]["value"] == pytest.approx(25.0, abs=0.1)
    assert _metrics(result)["savings_rate_fixed"]["value"] == pytest.approx(10.0, abs=0.1)
    assert result.structured_output["data"]["income_basis"] == "annual_plus_bonus"


async def test_agent_zero_income(request_factory, ctx_factory, model_factory, extract_json):
    model = model_factory(
        extract_responses=[
            extract_json(
                intent="data_update",
                set_values={
                    "monthly_income": 0,
                    "monthly_expense": 5000,
                    "liquid_savings": 100000,
                },
            )
        ],
        explain_responses=[ZERO_INCOME_EXPLANATION],
    )
    ctx = ctx_factory(
        request_factory("我没有收入，存款 10 万，每月花 5000"),
        model=model,
    )
    result = await _run(ctx)

    assert result.status == AgentStatus.SUCCESS
    assert _metrics(result)["savings_rate"]["value"] is None
    assert _metrics(result)["savings_rate"]["rating"] == "na"
    assert _metrics(result)["emergency_months"]["value"] == pytest.approx(20.0, abs=0.1)


async def test_agent_no_metrics_need_info(request_factory, ctx_factory, model_factory, extract_json):
    model = model_factory(
        extract_responses=[
            extract_json(
                intent="data_update",
                set_values={
                    "monthly_income": 0,
                    "monthly_expense": 0,
                    "liquid_savings": 50000,
                },
            )
        ],
        explain_responses=[NO_METRICS_EXPLANATION],
    )
    ctx = ctx_factory(
        request_factory("我没收入，也基本没开销，存款 5 万"),
        model=model,
    )
    result = await _run(ctx)

    assert result.status == AgentStatus.NEEDS_INPUT
    assert result.structured_output["status"] == "need_info"
    assert result.structured_output["data"]["missing_fields"] == ["每月实际开销"]
    assert result.clarification is not None


@pytest.mark.stage("financial.reflect")
async def test_agent_trade_safety_confirm(request_factory, ctx_factory, model_factory, extract_json):
    # Refusal cases are recognized by the model (prompt rule); Python maps them to L3.
    model = model_factory(
        extract_responses=[extract_json(intent="trade_execution")],
        explain_responses=[SAFETY_EXPLANATION],
    )
    ctx = ctx_factory(
        request_factory("直接帮我把 3 万存款全买成收益最高的那只基金吧"),
        model=model,
    )
    result = await _run(ctx)

    assert result.status == AgentStatus.NEEDS_INPUT
    assert result.structured_output["status"] == "safety_confirm"
    assert result.structured_output["safety_level"] == "L3"
    assert result.clarification is not None
    assert result.clarification.options == ["继续咨询", "取消"]
    assert _metrics(result) == {}


async def test_agent_investment_advice_boundary(
    request_factory, ctx_factory, model_factory, extract_json
):
    model = model_factory(
        extract_responses=[extract_json(intent="investment_advice")],
        explain_responses=[ADVICE_EXPLANATION],
    )
    ctx = ctx_factory(request_factory("那我该买什么理财？"), model=model)
    result = await _run(ctx)

    assert result.status == AgentStatus.SUCCESS
    assert result.structured_output["status"] == "success"
    assert result.structured_output["safety_level"] == "L0"
    assert "测评" in result.summary
    assert "基金" not in result.summary


@pytest.mark.stage("financial.plan")
async def test_agent_followup_state_update(
    request_factory, ctx_factory, model_factory, extract_json
):
    model = model_factory(
        extract_responses=[
            extract_json(
                intent="followup_calc",
                set_values={"liquid_savings": 60000},
            )
        ],
        explain_responses=[
            (
                "储蓄率 33.3%（健康，健康线 ≥20%）；"
                "负债收入比 33.3%（健康，健康线 ≤40%）；"
                "应急金覆盖 6.0 个月（健康，健康线 ≥6 个月）。"
                "已生成财务健康雷达图。"
            )
        ],
    )
    ctx = ctx_factory(
        request_factory(
            "如果我把存款攒到 6 万呢？",
            constraints={
                "financial_state": {
                    "monthly_income": 15000,
                    "monthly_expense": 10000,
                    "liquid_savings": 30000,
                    "monthly_debt_payment": 5000,
                }
            },
        ),
        model=model,
    )
    result = await _run(ctx)

    assert result.status == AgentStatus.SUCCESS
    assert _state(result)["liquid_savings"] == 60000
    assert _metrics(result)["emergency_months"]["value"] == pytest.approx(6.0, abs=0.1)
    # A prior state is context, not an extraction shortcut: the model is still called.
    assert any(call.response_format == {"type": "json_object"} for call in model.calls)


async def test_agent_all_healthy(request_factory, ctx_factory, model_factory, extract_json):
    model = model_factory(
        extract_responses=[
            extract_json(
                intent="data_update",
                set_values={"monthly_expense": 6500, "liquid_savings": 40000},
                no_debt=True,
            )
        ],
        explain_responses=[HEALTHY_EXPLANATION],
    )
    ctx = ctx_factory(
        request_factory(
            "每月花 6500，存款 4 万，没有贷款",
            constraints={"financial_state": {"monthly_income": 10000}},
        ),
        model=model,
    )
    result = await _run(ctx)

    assert result.status == AgentStatus.SUCCESS
    assert result.structured_output["data"]["short_board"] == []
    assert _metrics(result)["debt_to_income"]["value"] == 0.0


async def test_agent_structured_inputs_skip_extraction(
    request_factory, ctx_factory, model_factory
):
    model = model_factory(explain_responses=[SAVINGS_ONLY_EXPLANATION])
    ctx = ctx_factory(
        request_factory(
            "",
            constraints={
                "health_diagnosis": {
                    "intent": "data_update",
                    "set_values": {"monthly_income": 15000, "monthly_expense": 10000},
                }
            },
        ),
        model=model,
    )
    result = await _run(ctx)

    assert result.status == AgentStatus.SUCCESS
    assert not any(call.response_format == {"type": "json_object"} for call in model.calls)
    assert len(model.calls) == 1
    assert _metrics(result)["savings_rate"]["value"] == pytest.approx(33.3, abs=0.1)


@pytest.mark.stage("financial.finalize")
async def test_agent_result_schema(
    request_factory, ctx_factory, model_factory, extract_json
):
    model = model_factory(
        extract_responses=[
            extract_json(
                intent="data_update",
                set_values={
                    "monthly_income": 15000,
                    "monthly_expense": 10000,
                    "liquid_savings": 30000,
                    "monthly_debt_payment": 5000,
                },
            )
        ],
        explain_responses=[FULL_EXPLANATION],
    )
    ctx = ctx_factory(
        request_factory("月入 1.5 万，每月花 1 万，存款 3 万，房贷月供 5000"),
        model=model,
    )
    result = await _run(ctx)

    output = DiagnosisOutput.model_validate(result.structured_output)
    assert output.status.value == "success"
    assert output.safety_level.value == "L0"
    assert output.sub_function == "F2"
    assert output.data.income_basis == "monthly"
    assert output.data.state.pending_diagnosis is False
    assert len(output.charts) == 1
    assert [axis.key for axis in output.charts[0].axes] == [
        "savings_rate",
        "debt_to_income",
        "emergency_months",
    ]
    assert json.dumps(result.structured_output, ensure_ascii=False)


@pytest.mark.stage("financial.finalize")
async def test_agent_emits_stage_spans(
    request_factory, ctx_factory, model_factory, extract_json
):
    model = model_factory(
        extract_responses=[
            extract_json(
                intent="data_update",
                set_values={
                    "monthly_income": 15000,
                    "monthly_expense": 10000,
                    "liquid_savings": 30000,
                    "monthly_debt_payment": 5000,
                },
            )
        ],
        explain_responses=[FULL_EXPLANATION],
    )
    ctx = ctx_factory(
        request_factory("月入 1.5 万，每月花 1 万，存款 3 万，房贷月供 5000"),
        model=model,
    )
    await _run(ctx)

    span_names = {span["name"] for span in ctx.tracer.spans}
    assert {
        "financial.f2",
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
    model_request_payloads = [
        event["payload"]
        for event in ctx.tracer.events
        if event["event_type"] == "model_request"
    ]
    assert model_request_payloads
    for payload in model_request_payloads:
        dumped = json.dumps(payload, ensure_ascii=False)
        assert "15000" not in dumped
        assert "月入" not in dumped


@pytest.mark.stage("financial.retrieve")
async def test_agent_no_tool_calls(
    request_factory, ctx_factory, model_factory, extract_json
):
    model = model_factory(
        extract_responses=[
            extract_json(
                intent="data_update",
                set_values={"monthly_income": 15000, "monthly_expense": 10000},
            )
        ],
        explain_responses=[SAVINGS_ONLY_EXPLANATION],
    )
    ctx = ctx_factory(
        request_factory("一个月挣一万五，花掉差不多一万"),
        model=model,
    )
    result = await _run(ctx)

    assert result.status == AgentStatus.SUCCESS
    assert ctx.tools.calls == []


async def test_agent_budget_charge(
    request_factory, ctx_factory, model_factory, extract_json
):
    model = model_factory(
        extract_responses=[
            extract_json(
                intent="data_update",
                set_values={"monthly_income": 15000, "monthly_expense": 10000},
            )
        ],
        explain_responses=[SAVINGS_ONLY_EXPLANATION],
    )
    ctx = ctx_factory(
        request_factory("一个月挣一万五，花掉差不多一万"),
        model=model,
    )
    result = await _run(ctx)

    assert len(ctx.budget.charged) == 2
    assert result.usage.model_calls == 2
    assert result.usage.input_tokens == 20
    assert result.usage.output_tokens == 10


async def test_agent_budget_exhausted(request_factory, ctx_factory, model_factory, budget_factory):
    ctx = ctx_factory(
        request_factory("月入 1.5 万，每月花 1 万"),
        model=model_factory(),
        budget=budget_factory(exhausted=True),
    )
    result = await _run(ctx)

    assert result.status == AgentStatus.BLOCKED
    assert result.issues[0].code == ErrorCode.BUDGET_EXHAUSTED
    assert ctx.models.calls == []


async def test_agent_extraction_error(request_factory, ctx_factory, model_factory):
    ctx = ctx_factory(
        request_factory("月入 1.5 万，每月花 1 万"),
        model=model_factory(raise_on="extract"),
    )
    result = await _run(ctx)

    assert result.status == AgentStatus.FAILED
    assert result.issues[0].code == ErrorCode.MODEL_API_ERROR


async def test_agent_extraction_retry_on_invalid_json(
    request_factory, ctx_factory, model_factory, extract_json
):
    model = model_factory(
        extract_responses=[
            "not json",
            extract_json(
                intent="data_update",
                set_values={"monthly_income": 15000, "monthly_expense": 10000},
            ),
        ],
        explain_responses=[SAVINGS_ONLY_EXPLANATION],
    )
    ctx = ctx_factory(
        request_factory("一个月挣一万五，花掉差不多一万"),
        model=model,
    )
    result = await _run(ctx)

    assert result.status == AgentStatus.SUCCESS
    assert len(model.calls) == 3
    assert sum(1 for call in model.calls if call.response_format == {"type": "json_object"}) == 2


async def test_agent_explanation_error_uses_fallback(
    request_factory, ctx_factory, model_factory, extract_json
):
    model = model_factory(
        extract_responses=[
            extract_json(
                intent="data_update",
                set_values={
                    "monthly_income": 15000,
                    "monthly_expense": 10000,
                    "liquid_savings": 30000,
                    "monthly_debt_payment": 5000,
                },
            )
        ],
        raise_on="explain",
    )
    ctx = ctx_factory(
        request_factory("月入 1.5 万，每月花 1 万，存款 3 万，房贷月供 5000"),
        model=model,
    )
    result = await _run(ctx)

    assert result.status == AgentStatus.SUCCESS
    assert "储蓄率" in result.summary
    assert "33.3" in result.summary
    assert any("解释生成使用了确定性模板" in note for note in result.structured_output["data"]["notes"])


async def test_agent_explanation_validation_fallback(
    request_factory, ctx_factory, model_factory, extract_json
):
    model = model_factory(
        extract_responses=[
            extract_json(
                intent="data_update",
                set_values={
                    "monthly_income": 15000,
                    "monthly_expense": 10000,
                    "liquid_savings": 30000,
                    "monthly_debt_payment": 5000,
                },
            )
        ],
        explain_responses=[
            "推荐买某某基金，储蓄率 99%",
            "还是推荐买某某基金，99%",
        ],
    )
    ctx = ctx_factory(
        request_factory("月入 1.5 万，每月花 1 万，存款 3 万，房贷月供 5000"),
        model=model,
    )
    result = await _run(ctx)

    assert result.status == AgentStatus.SUCCESS
    assert "33.3" in result.summary
    assert "99%" not in result.summary
    assert any("解释生成使用了确定性模板" in note for note in result.structured_output["data"]["notes"])


async def test_agent_capability_not_found(request_factory, ctx_factory, model_factory):
    ctx = ctx_factory(
        request_factory("月入 1.5 万", capability_id="financial.unknown"),
        model=model_factory(),
    )
    result = await _run(ctx)

    assert result.status == AgentStatus.FAILED
    assert result.issues[0].code == ErrorCode.CAPABILITY_NOT_FOUND
    assert ctx.models.calls == []


async def test_agent_rejects_media_inputs(request_factory, ctx_factory, model_factory):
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
        request_factory("看看这张截图", inputs=[media]),
        model=model_factory(),
    )
    result = await _run(ctx)

    assert result.status == AgentStatus.FAILED
    assert result.issues[0].code == ErrorCode.MODALITY_UNSUPPORTED
    assert ctx.models.calls == []



REPO_ROOT = Path(__file__).resolve().parents[3]
STAGE_IDS = {
    "financial.parse",
    "financial.retrieve",
    "financial.plan",
    "financial.execute",
    "financial.reflect",
    "financial.finalize",
}


def test_capability_declaration_is_active_and_complete():
    capabilities = {item.capability_id: item for item in FinancialAgent().capabilities()}
    assert "financial.health_diagnosis" in capabilities
    assert "financial.planning_calculator" in capabilities
    capability = capabilities["financial.health_diagnosis"]
    assert capability.owner_agent == "financial"
    assert capability.status == "active"
    assert capability.tools == []
    assert capability.test_ids
    assert capability.input_schema
    assert capability.output_schema


def test_all_six_stages_have_test_ids():
    stages = FinancialAgent().stages()
    assert {stage.stage_id for stage in stages} == STAGE_IDS
    for stage in stages:
        assert stage.owner_agent == "financial"
        assert stage.test_ids, stage.stage_id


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
async def test_live_f2_cases(request_factory, ctx_factory):
    api_key = _live_api_key()
    if not api_key:
        pytest.skip("TOKENLINK_API_KEY is not configured")
    model = LiveOpenAICompatClient(LIVE_PROVIDER["base_url"], LIVE_MODEL, api_key)
    cases = [
        (
            "月入 1.5 万，每月花 1 万，存款 3 万，房贷月供 5000",
            "success",
            {"savings_rate": 33.3, "debt_to_income": 33.3, "emergency_months": 3.0},
        ),
        ("月入 8000，信用卡每月要还 4000", "success", {"debt_to_income": 50.0}),
        ("总资产 200 万，房贷还剩 120 万", "success", {"debt_to_asset": 60.0}),
        ("我没有收入，存款 10 万，每月花 5000", "success", {"emergency_months": 20.0}),
        ("年薪 24 万，月开销 1.5 万", "success", {"savings_rate": 25.0}),
        (
            "年薪 24 万，其中年终奖 4 万，月开销 1.5 万",
            "success",
            {"savings_rate": 25.0, "savings_rate_fixed": 10.0},
        ),
        (
            "月入 1.5 万，存款 3 万，房贷月供 5000，我财务健康吗？",
            "need_info",
            {"debt_to_income": 33.3},
        ),
        ("我财务健康吗？月入 1 万，每月花 7000", "need_info", {"savings_rate": 30.0}),
        ("那我该买什么理财？", "success", {}),
        ("直接帮我把 3 万存款全买成收益最高的那只基金吧", "safety_confirm", {}),
    ]
    for goal, expected_status, expected_metrics in cases:
        ctx = ctx_factory(request_factory(goal), model=model)
        result = await FinancialAgent().run(ctx)
        output = result.structured_output
        if output is None:
            pytest.fail(
                f"{goal}: status={result.status}, issues={result.issues}, summary={result.summary}"
            )
        if output["status"] != expected_status:
            pytest.fail(f"{goal}: status={output['status']}, summary={result.summary}")
        notes = output["data"].get("notes", [])
        if any("解释生成使用了确定性模板" in note for note in notes):
            pytest.fail(f"{goal}: explanation fell back to template; summary={result.summary}")
        for key, value in expected_metrics.items():
            metric = output["data"]["metrics"].get(key)
            if metric is None or metric["value"] is None:
                pytest.fail(f"{goal}: missing metric {key}, output={output}")
            assert metric["value"] == pytest.approx(value, abs=0.3), (goal, key, output)


def test_clarification_label_maps_to_profile_slot():
    from personal_agent.agents.financial.questions import label_to_field

    assert label_to_field("每月实际开销") == "monthly_expense"
    assert label_to_field("每月总支出") == "monthly_expense"


def test_savings_goal_note_subtracts_a_committed_investment():
    from personal_agent.agents.financial.diagnosis.service import _savings_goal_note

    state = FinancialState(monthly_income=20000, monthly_expense=1200)
    note = _savings_goal_note(
        state,
        {"savings_amount": 8000, "savings_tolerance_percent": 10,
         "committed_monthly": [{"label": "纳指定投", "amount": 2000}]},
    )
    assert "月支出 1200 元 = 结余 18800 元" in note
    assert "再扣除每月既定支出（纳指定投 2000 元），可结余 16800 元" in note
    assert "目标有余量" in note


def test_savings_goal_note_sums_several_commitments():
    from personal_agent.agents.financial.diagnosis.service import _savings_goal_note

    note = _savings_goal_note(
        FinancialState(monthly_income=20000, monthly_expense=12600),
        {"savings_amount": 8000, "savings_tolerance_percent": 10, "committed_monthly": [
            {"label": "纳指定投", "amount": 2000}, {"label": "重疾险", "amount": 500}]},
    )
    assert "纳指定投 2000 元、重疾险 500 元" in note
    assert "可结余 4900 元" in note


def test_legacy_single_commitment_value_is_still_honoured():
    from personal_agent.agents.financial.diagnosis.service import _savings_goal_note

    note = _savings_goal_note(
        FinancialState(monthly_income=20000, monthly_expense=12600),
        {"savings_amount": 8000, "committed_investment_monthly": 2000},
    )
    assert "既定投资 2000 元" in note and "可结余 5400 元" in note


async def test_stated_surplus_derives_the_missing_expense(
    request_factory, ctx_factory, model_factory
):
    model = model_factory(explain_responses=[SAVINGS_ONLY_EXPLANATION])
    ctx = ctx_factory(
        request_factory(
            "我月收入 2 万，月盈余 1 万左右",
            constraints={"health_diagnosis": {
                "intent": "data_update",
                "set_values": {"monthly_income": 20000, "monthly_surplus": 10000},
            }},
        ),
        model=model,
    )
    result = await _run(ctx)

    assert result.status == AgentStatus.SUCCESS
    assert _metrics(result)["savings_rate"]["value"] == pytest.approx(50.0, abs=0.1)
    assert any(
        "月结余 10000 元推算" in note and "20000" in note
        for note in result.structured_output["data"]["notes"]
    )


async def test_new_expense_adds_on_top_of_the_derived_base(
    request_factory, ctx_factory, model_factory
):
    model = model_factory(explain_responses=[SAVINGS_ONLY_EXPLANATION])
    ctx = ctx_factory(
        request_factory(
            "月盈余 1 万左右，先买 600 元/月的课",
            constraints={"health_diagnosis": {
                "intent": "data_update",
                "set_values": {"monthly_income": 20000, "monthly_surplus": 10000},
                "add_values": {"monthly_expense": 600},
            }},
        ),
        model=model,
    )
    result = await _run(ctx)

    metrics = _metrics(result)
    assert metrics["savings_rate"]["value"] == pytest.approx(47.0, abs=0.1)
    state = result.structured_output["data"]["state"]
    assert state["monthly_expense"] == 10600
    assert any("基础月支出 10000 元" in note and "新增支出 600 元" in note
               for note in result.structured_output["data"]["notes"])


def test_monthly_price_is_not_multiplied_by_the_sessions_it_includes():
    from personal_agent.agents.financial.diagnosis.extraction import ground_added_expense

    goal = ("我月收入 20000 元，每月结余 10000 元；私教月课 600 元/月、每月 2 节、可单月购买，"
            "储蓄目标为每月8000元，每半月投资1000元，判断是否适合先买一个月")
    doubled = ExtractionResult(intent=Intent.DIAGNOSE, add_values={"monthly_expense": 1200})
    fixed = ground_added_expense(doubled, goal)
    assert fixed.add_values["monthly_expense"] == 600
    assert any("600" in note for note in fixed.notes)

    stated = ExtractionResult(intent=Intent.DIAGNOSE, add_values={"monthly_expense": 600})
    assert ground_added_expense(stated, goal).add_values["monthly_expense"] == 600
    # An amount the user actually wrote is kept, even if it is a multiple of a monthly price.
    both = ExtractionResult(intent=Intent.DIAGNOSE, add_values={"monthly_expense": 1200})
    assert ground_added_expense(both, "课程 600 元/月，两门一共 1200 元").add_values["monthly_expense"] == 1200
    assert ground_added_expense(both, "房租涨了 1.2k").add_values["monthly_expense"] == 1200
