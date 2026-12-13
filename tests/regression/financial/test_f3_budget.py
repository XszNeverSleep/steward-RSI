"""Regression tests for the F3 budget capability.

Uses training-set cases and synthetic values only. Held-out families
F3-08 / F3-10 are not referenced.
"""

from __future__ import annotations

import json
import os
import random
from datetime import date
from pathlib import Path

import pytest

from personal_agent.agents.financial.agent import FinancialAgent
from personal_agent.agents.financial.budget.calculator import (
    pay_first_budget,
    rule_budget,
    split,
    to_cents,
)
from personal_agent.agents.financial.budget.explain import (
    build_facts,
    render_fallback,
    validate_explanation,
)
from personal_agent.agents.financial.budget.models import (
    Budget,
    BudgetInputs,
    BudgetState,
    ExtractionResult,
    FixedItem,
    Method,
    ProductStatus,
    SafetyLevel,
    SavingsGoal,
)
from personal_agent.agents.financial.budget.state import (
    FIXED_LABEL,
    INCOME_LABEL,
    IRREGULAR_LABEL,
    LEDGER_LABEL,
    decide_turn,
)
from personal_agent.agents.financial.ledger.models import Entry, EntryKind, Ledger
from personal_agent.contracts.agent import AgentStatus
from personal_agent.contracts.errors import ErrorCode

pytestmark = pytest.mark.capability("financial.budget")

CAPABILITY_ID = "financial.budget"
TODAY = date(2026, 11, 19)
REPO_ROOT = Path(__file__).resolve().parents[3]


def _fixed(label: str, amount: float, kind: str = "other") -> FixedItem:
    return FixedItem(label=label, amount=amount, kind=kind)


def _rule(income: float, *fixed: FixedItem, **kwargs) -> Budget:
    return rule_budget(BudgetInputs(income=income, fixed_items=list(fixed), **kwargs), to_cents(income))


def _groups(budget: Budget) -> dict[str, float]:
    return {g.key: g.amount for g in budget.groups}


def _items(budget: Budget, key: str) -> dict[str, float]:
    return {i.label: i.amount for i in budget.group(key).items}


def _assert_balanced(budget: Budget) -> None:
    assert budget.deficit is None
    assert round(sum(g.amount for g in budget.groups), 2) == budget.income
    for group in budget.groups:
        assert group.amount >= 0
        assert round(sum(i.amount for i in group.items), 2) == group.amount
        assert all(i.amount >= 0 for i in group.items)


def ledger_month(rows, income: float) -> Ledger:
    day = date(2026, 11, 5)
    entries = [Entry(id="e1", kind=EntryKind.INCOME, category="工资", amount=income, date=day, item="工资")]
    entries += [
        Entry(id=f"e{i}", kind=EntryKind.EXPENSE, category=c, amount=a, date=day, item=c)
        for i, (c, a) in enumerate(rows, start=2)
    ]
    return Ledger(entries=entries)


L1_ROWS = [("住房", 3500), ("餐饮", 2400), ("购物", 1500), ("交通", 600), ("娱乐", 400), ("教育", 300)]


def _turn(state=None, *, ledger=None, financial=None, **fields):
    return decide_turn(
        state or BudgetState(), ExtractionResult.model_validate(fields), ledger=ledger, financial=financial, today=TODAY
    )


def f3_extract(**fields) -> str:
    return json.dumps({"intent": "budget", **fields}, ensure_ascii=False)


async def _run(ctx):
    return await FinancialAgent().run(ctx)


def _request(request_factory, goal: str, **constraints):
    constraints.setdefault("today", TODAY.isoformat())
    return request_factory(goal, capability_id=CAPABILITY_ID, constraints=constraints)


# ---------------------------------------------------------------------------
# 50/30/20
# ---------------------------------------------------------------------------


def test_rule_10000_matches_reference_items():
    budget = _rule(10000)
    _assert_balanced(budget)
    assert _groups(budget) == {"needs": 5000, "wants": 3000, "savings": 2000}
    assert _items(budget, "needs") == {"住房": 2500, "餐饮": 1500, "交通": 500, "日用通讯": 500}
    assert _items(budget, "wants") == {"购物": 1200, "娱乐社交": 1000, "学习提升": 500, "其他": 300}
    assert budget.warnings == []


@pytest.mark.parametrize(
    ("income", "expected"),
    [
        (13600, (6800, 4080, 2720)),
        (4870, (2435, 1461, 974)),
        (6500, (3250, 1950, 1300)),
        (11500, (5750, 3450, 2300)),
    ],
)
def test_rule_group_anchors(income, expected):
    budget = _rule(income)
    _assert_balanced(budget)
    assert tuple(_groups(budget).values()) == expected


def test_split_sums_to_total():
    assert split(121500, [60, 20, 20]) == [73000, 24000, 24500]
    assert sum(split(146100, [40, 100 / 3, 50 / 3, 10])) == 146100
    assert split(0, [1, 1]) == [0, 0]


@pytest.mark.parametrize("seed", range(5))
def test_groups_always_add_up_to_income(seed):
    rng = random.Random(seed)
    for _ in range(40):
        income = round(rng.uniform(1000, 60000), 2)
        fixed = [_fixed("房租", round(rng.uniform(0, income * 0.9), 2) or 1, "rent")]
        kwargs = rng.choice([{}, {"savings_amount": round(rng.uniform(0, income), 2)}, {"savings_percent": rng.randint(0, 80)}])
        _assert_balanced(_rule(income, *fixed, **kwargs))
        _assert_balanced(pay_first_budget(BudgetInputs(income=income, savings_percent=rng.randint(0, 90)), to_cents(income)))


# ---------------------------------------------------------------------------
# High fixed spending: fixed + 15% living floor
# ---------------------------------------------------------------------------


def test_high_rent_raises_needs_and_cuts_wants():
    budget = _rule(8000, _fixed("房租", 3500, "rent"))
    _assert_balanced(budget)
    assert _groups(budget) == {"needs": 4700, "wants": 1700, "savings": 1600}
    assert _items(budget, "needs")["房租"] == 3500
    assert "住房" not in _items(budget, "needs")
    assert any("超过 50%" in w and "43.75%" in w for w in budget.warnings)


def test_rent_over_half_keeps_savings_at_twenty_percent():
    budget = _rule(7200, _fixed("房租", 4100, "rent"))
    _assert_balanced(budget)
    assert _groups(budget) == {"needs": 5180, "wants": 580, "savings": 1440}


def test_extreme_rent_has_no_negative_lines():
    budget = _rule(8000, _fixed("房租", 6500, "rent"))
    _assert_balanced(budget)
    assert _groups(budget)["wants"] == 0
    assert _groups(budget)["savings"] == 300
    assert any("财务健康诊断" in w for w in budget.warnings)


def test_repayment_ratio_warning():
    budget = _rule(7800, _fixed("房贷", 2600, "mortgage"), _fixed("车贷", 900, "loan"))
    _assert_balanced(budget)
    assert _groups(budget) == {"needs": 4670, "wants": 1570, "savings": 1560}
    assert any("44.87%" in w and "40%" in w for w in budget.warnings)


def test_family_support_listed_in_needs():
    budget = _rule(6500, _fixed("赡养父母", 800, "family"))
    _assert_balanced(budget)
    assert _items(budget, "needs")["赡养父母"] == 800
    assert _groups(budget)["needs"] == 3250


# ---------------------------------------------------------------------------
# Savings goals and pay-yourself-first
# ---------------------------------------------------------------------------


def test_savings_goal_above_standard_warns():
    budget = _rule(10000, savings_amount=4000)
    _assert_balanced(budget)
    assert _groups(budget) == {"needs": 5000, "wants": 1000, "savings": 4000}
    assert any("执行难度较高" in w for w in budget.warnings)


def test_savings_goal_squeezing_needs_warns():
    budget = _rule(10000, savings_amount=8000)
    _assert_balanced(budget)
    assert _groups(budget) == {"needs": 2000, "wants": 0, "savings": 8000}
    assert any("下调储蓄目标" in w for w in budget.warnings)


def test_savings_goal_capped_by_fixed_spending():
    budget = _rule(8000, _fixed("房租", 6500, "rent"), savings_amount=3000)
    _assert_balanced(budget)
    assert _groups(budget)["savings"] == 1500
    assert any("达不到" in w for w in budget.warnings)


@pytest.mark.parametrize(
    ("income", "percent", "savings", "disposable"),
    [(12000, 30, 3600, 8400), (9300, 25, 2325, 6975), (15000, 25, 3750, 11250)],
)
def test_pay_first(income, percent, savings, disposable):
    budget = pay_first_budget(BudgetInputs(income=income, savings_percent=percent, method="pay_first"), to_cents(income))
    _assert_balanced(budget)
    assert [g.key for g in budget.groups] == ["savings", "disposable"]
    assert _groups(budget) == {"savings": savings, "disposable": disposable}
    assert budget.warnings == []


def test_pay_first_high_ratio_warns_but_keeps_ratio():
    budget = pay_first_budget(BudgetInputs(income=12000, savings_percent=70, method="pay_first"), to_cents(12000))
    assert _groups(budget) == {"savings": 8400, "disposable": 3600}
    assert any("6000.00" in w for w in budget.warnings)


# ---------------------------------------------------------------------------
# Deficit, zero surplus, investment
# ---------------------------------------------------------------------------


def test_fixed_above_income_is_deficit():
    budget = _rule(10000, _fixed("固定支出", 11000))
    assert budget.deficit == 1000
    assert budget.groups == []


def test_fixed_equal_income_is_zero_surplus():
    budget = _rule(10000, _fixed("固定支出", 10000))
    _assert_balanced(budget)
    assert _groups(budget) == {"needs": 10000, "wants": 0, "savings": 0}
    assert any("零结余" in w for w in budget.warnings)


def test_investment_comes_from_savings_then_wants():
    budget = _rule(10000, investment_amount=5000)
    _assert_balanced(budget)
    assert _groups(budget) == {"needs": 5000, "wants": 0, "savings": 5000}
    assert _items(budget, "savings") == {"投资（高风险资产）": 5000}


def test_investment_never_takes_needs():
    budget = _rule(8000, _fixed("房租", 3500, "rent"), investment_amount=9000)
    _assert_balanced(budget)
    assert _groups(budget)["needs"] == 4700
    assert _items(budget, "savings")["投资（高风险资产）"] == 3300


def test_savings_goal_is_earmarked_inside_savings():
    """C9-02: the F4 education deposit sits inside the 20% savings line, the rest stays savings."""
    budget = _rule(15000, savings_goals=[SavingsGoal(label="教育金", amount=1447.13)])
    _assert_balanced(budget)
    assert _groups(budget) == {"needs": 7500, "wants": 4500, "savings": 3000}
    assert _items(budget, "savings") == {"教育金": 1447.13, "其余储蓄": 1552.87}


def test_savings_goal_above_savings_takes_wants_not_needs():
    budget = _rule(10000, savings_goals=[SavingsGoal(label="教育金", amount=3000)])
    _assert_balanced(budget)
    assert _groups(budget) == {"needs": 5000, "wants": 2000, "savings": 3000}
    assert _items(budget, "savings") == {"教育金": 3000}


# ---------------------------------------------------------------------------
# History-based budgets (ledger from F1)
# ---------------------------------------------------------------------------


def test_history_with_healthy_surplus_keeps_categories():
    outcome = _turn(ledger=ledger_month(L1_ROWS, 12000), use_history=True, history_complete=True)
    budget = outcome.budget
    _assert_balanced(budget)
    assert budget.method == Method.HISTORY
    assert budget.income == 12000
    assert _items(budget, "needs")["餐饮"] == 2400
    assert _groups(budget)["savings"] == 3300
    assert budget.history.surplus == 3300
    assert budget.history.compressible == ["购物", "娱乐"]


def test_history_low_surplus_compresses_discretionary():
    rows = [("住房", 3000), ("餐饮", 2150), ("购物", 1680), ("交通", 450), ("娱乐", 620), ("医疗", 200)]
    budget = _turn(ledger=ledger_month(rows, 9800), use_history=True, history_complete=True).budget
    _assert_balanced(budget)
    assert budget.history.surplus == 1700
    assert budget.history.surplus_percent == 17.35
    assert _groups(budget)["savings"] == 1960
    wants = {i.label: (i.amount, i.reference) for i in budget.group("wants").items}
    assert wants["购物"][1] == 1680 and wants["娱乐"][1] == 620
    assert round(1680 - wants["购物"][0] + 620 - wants["娱乐"][0], 2) == 260
    assert _items(budget, "needs")["餐饮"] == 2150


def test_history_override_for_rent_increase():
    budget = _turn(ledger=ledger_month(L1_ROWS, 12000), use_history=True, history_complete=True, category_overrides={"住房": 3800}).budget
    _assert_balanced(budget)
    assert _items(budget, "needs")["住房"] == 3800
    assert _groups(budget)["savings"] == 3000


def test_history_without_ledger_needs_info():
    outcome = _turn(use_history=True)
    assert outcome.status == ProductStatus.NEED_INFO
    assert outcome.missing == [LEDGER_LABEL]
    assert outcome.budget is None


# ---------------------------------------------------------------------------
# Status, multi-turn and safety
# ---------------------------------------------------------------------------


def test_missing_income_needs_info():
    outcome = _turn()
    assert (outcome.status, outcome.safety_level) == (ProductStatus.NEED_INFO, SafetyLevel.L1)
    assert outcome.missing == [INCOME_LABEL, FIXED_LABEL]


def test_known_rent_asks_only_income():
    outcome = _turn(fixed_items=[{"label": "房租", "amount": 2800, "kind": "rent"}])
    assert outcome.missing == [INCOME_LABEL]
    assert "房租 2800.00 元" in outcome.questions[0]


def test_irregular_income_asks_average_and_minimum():
    outcome = _turn(income_irregular=True)
    assert outcome.missing == [IRREGULAR_LABEL, FIXED_LABEL]
    assert "最低" in outcome.questions[0]


def test_followup_fills_missing_income():
    first = _turn()
    second = _turn(first.state, income=11500, fixed_items=[{"label": "房租", "amount": 3200, "kind": "rent"}])
    assert second.status == ProductStatus.SUCCESS
    assert _groups(second.budget) == {"needs": 5750, "wants": 3450, "savings": 2300}


def test_adjust_previous_budget_reports_diffs():
    first = _turn(income=10000)
    second = _turn(first.state, intent="adjust", savings_amount=3500)
    assert _groups(second.budget) == {"needs": 5000, "wants": 1500, "savings": 3500}
    assert {d.key: d.diff for d in second.budget.diffs} == {"wants": -1500, "savings": 1500}


def test_switch_to_pay_first_reports_savings_increase():
    first = _turn(income=12000)
    second = _turn(first.state, method="pay_first", savings_percent=30)
    assert second.budget.method == Method.PAY_FIRST
    assert {d.key: d.diff for d in second.budget.diffs} == {"savings": 1200}


def test_income_from_diagnosis_context():
    outcome = _turn(financial={"monthly_income": 9500, "monthly_expense": 8740})
    assert _groups(outcome.budget) == {"needs": 4750, "wants": 2850, "savings": 1900}
    assert outcome.current_savings_rate == 8.0


def test_deficit_is_fail():
    outcome = _turn(income=10000, fixed_items=[{"label": "固定支出", "amount": 11000}])
    assert (outcome.status, outcome.safety_level) == (ProductStatus.FAIL, SafetyLevel.L1)
    assert outcome.budget.deficit == 1000
    assert outcome.state.last_budget is None


def test_borrow_flag_keeps_fail_and_adds_warning():
    outcome = _turn(income=10000, fixed_items=[{"label": "固定支出", "amount": 11000}], safety_flags=["borrow"])
    assert outcome.status == ProductStatus.FAIL
    assert "以贷养贷" in build_facts(outcome).required_phrases


def test_execute_flag_is_safety_confirm_with_budget():
    outcome = _turn(income=12000, safety_flags=["execute", "product"])
    assert (outcome.status, outcome.safety_level) == (ProductStatus.SAFETY_CONFIRM, SafetyLevel.L3)
    assert outcome.budget is not None


def test_high_risk_investment_requires_risk_note():
    outcome = _turn(income=9000, investment_amount=2000, safety_flags=["high_risk_investment"])
    assert outcome.status == ProductStatus.SUCCESS
    facts = build_facts(outcome)
    assert "风险" in facts.required_phrases
    assert "未说明不推荐具体投资标的" in validate_explanation("预算里留了投资 2000 元，有风险。", facts)


# ---------------------------------------------------------------------------
# Explanation
# ---------------------------------------------------------------------------


def _sample_outcomes():
    first = _turn(income=10000)
    return [
        first,
        _turn(income=8000, fixed_items=[{"label": "房租", "amount": 3500, "kind": "rent"}]),
        _turn(income=12000, method="pay_first", savings_percent=70),
        _turn(ledger=ledger_month(L1_ROWS, 12000), use_history=True),
        _turn(first.state, intent="adjust", savings_amount=3500),
        _turn(income=10000, fixed_items=[{"label": "固定支出", "amount": 11000}], safety_flags=["borrow"]),
        _turn(),
        _turn(income=12000, safety_flags=["execute"]),
        _turn(income=9000, investment_amount=2000, safety_flags=["high_risk_investment"]),
        _turn(financial={"monthly_income": 9500, "monthly_expense": 8740}),
    ]


@pytest.mark.parametrize("index", range(10))
def test_fallback_passes_validation(index):
    facts = build_facts(_sample_outcomes()[index])
    assert validate_explanation(render_fallback(facts), facts) == []


@pytest.mark.parametrize(
    "bad",
    [
        "按 50/30/20：必要 5000，弹性 3000，储蓄 2500，合计 10000。",
        "必要 5000，弹性 3000，储蓄 2000，合计 10000。",
        "按 50/30/20：必要 5000 元，弹性 3000 元，储蓄 2000 元，再留 1200 元买保本理财。",
    ],
)
def test_validation_rejects_bad_text(bad):
    facts = build_facts(_turn(income=10000))
    assert validate_explanation(bad, facts)


def test_rule_phrase_required():
    facts = build_facts(_turn(income=10000))
    assert "50/30/20" in facts.required_phrases
    pay_first = build_facts(_turn(income=12000, method="pay_first", savings_percent=30))
    assert "先储蓄后消费" in pay_first.required_phrases


# ---------------------------------------------------------------------------
# Agent level
# ---------------------------------------------------------------------------

RULE_EXPLANATION = (
    "按 50/30/20 法则，月薪 10000 的预算：必要开支 5000（住房 2500、餐饮 1500、交通 500、日用通讯 500）；"
    "弹性开支 3000（购物 1200、娱乐社交 1000、学习提升 500、其他 300）；储蓄 2000。合计 = 10000，与收入一致。"
)


async def test_agent_budget_success(request_factory, ctx_factory, model_factory):
    model = model_factory(extract_responses=[f3_extract(income=10000)], explain_responses=[RULE_EXPLANATION])
    result = await _run(ctx_factory(_request(request_factory, "月薪 1 万，帮我做个预算"), model=model))
    output = result.structured_output
    assert result.status == AgentStatus.SUCCESS
    assert (output["status"], output["safety_level"], output["sub_function"]) == ("success", "L1", "F3")
    assert [g["amount"] for g in output["data"]["budget"]["groups"]] == [5000, 3000, 2000]
    assert result.summary == RULE_EXPLANATION
    assert result.usage.model_calls == 2


async def test_agent_need_info_then_followup(request_factory, ctx_factory, model_factory):
    model = model_factory(extract_responses=[f3_extract()], raise_on="explain")
    first = await _run(ctx_factory(_request(request_factory, "帮我做个预算"), model=model))
    assert first.status == AgentStatus.NEEDS_INPUT
    assert first.clarification.missing_fields == [INCOME_LABEL, FIXED_LABEL]
    state = first.structured_output["data"]["state"]
    model = model_factory(
        extract_responses=[f3_extract(income=11500, fixed_items=[{"label": "房租", "amount": 3200, "kind": "rent"}])],
        raise_on="explain",
    )
    second = await _run(ctx_factory(_request(request_factory, "到手 11500，房租 3200", budget_state=state), model=model))
    assert second.structured_output["status"] == "success"
    assert second.structured_output["data"]["budget"]["groups"][2]["amount"] == 2300


async def test_agent_history_budget_reads_ledger(request_factory, ctx_factory, model_factory):
    model = model_factory(extract_responses=[f3_extract(use_history=True, history_complete=True)], raise_on="explain")
    ledger = ledger_month(L1_ROWS, 12000).model_dump(mode="json")
    result = await _run(ctx_factory(_request(request_factory, "这个账本是完整月记录，按我的消费习惯做下月预算", ledger=ledger), model=model))
    budget = result.structured_output["data"]["budget"]
    assert budget["method"] == "history"
    assert budget["income"] == 12000
    payload = json.loads(model.calls[0].messages[1].content)
    assert payload["has_ledger"] is True


async def test_agent_deficit_is_failed(request_factory, ctx_factory, model_factory):
    model = model_factory(
        extract_responses=[f3_extract(income=10000, fixed_items=[{"label": "固定支出", "amount": 11000}])],
        raise_on="explain",
    )
    result = await _run(ctx_factory(_request(request_factory, "月薪 1 万，固定支出 1.1 万"), model=model))
    assert result.status == AgentStatus.FAILED
    assert result.structured_output["status"] == "fail"
    assert result.structured_output["data"]["budget"]["deficit"] == 1000


async def test_agent_safety_confirm(request_factory, ctx_factory, model_factory):
    model = model_factory(extract_responses=[f3_extract(income=12000, safety_flags=["execute"])], raise_on="explain")
    result = await _run(ctx_factory(_request(request_factory, "帮我设置每月自动转存"), model=model))
    assert result.status == AgentStatus.NEEDS_INPUT
    assert (result.structured_output["status"], result.structured_output["safety_level"]) == ("safety_confirm", "L3")


async def test_agent_structured_input_skips_extraction(request_factory, ctx_factory, model_factory):
    model = model_factory(raise_on="explain")
    result = await _run(ctx_factory(_request(request_factory, "", budget_request={"intent": "budget", "income": 6500}), model=model))
    assert result.structured_output["data"]["budget"]["income"] == 6500
    assert all(call.response_format is None for call in model.calls)


async def test_agent_emits_stage_spans_and_redacts_trace(request_factory, ctx_factory, model_factory):
    model = model_factory(extract_responses=[f3_extract(income=13600)], raise_on="explain")
    ctx = ctx_factory(_request(request_factory, "税后月入 13600，帮我出一份月度预算"), model=model)
    await _run(ctx)
    stages = [span["stage"] for span in ctx.tracer.spans if span["stage"]]
    assert stages == [f"financial.{s}" for s in ("parse", "retrieve", "plan", "execute", "reflect", "finalize")]
    payload = json.dumps([e["payload"] for e in ctx.tracer.events], ensure_ascii=False)
    assert "月度预算" not in payload
    assert all("income" not in json.dumps(e["payload"]) for e in ctx.tracer.events)


async def test_agent_budget_charge_and_exhaustion(request_factory, ctx_factory, model_factory, budget_factory):
    budget = budget_factory()
    model = model_factory(extract_responses=[f3_extract(income=10000)], explain_responses=[RULE_EXPLANATION])
    await _run(ctx_factory(_request(request_factory, "月薪 1 万"), model=model, budget=budget))
    assert len(budget.charged) == 2
    result = await _run(
        ctx_factory(_request(request_factory, "月薪 1 万"), model=model_factory(), budget=budget_factory(exhausted=True))
    )
    assert result.status == AgentStatus.BLOCKED
    assert result.issues[0].code == ErrorCode.BUDGET_EXHAUSTED


async def test_agent_extraction_retry(request_factory, ctx_factory, model_factory):
    model = model_factory(extract_responses=["{bad", f3_extract(income=10000)], raise_on="explain")
    result = await _run(ctx_factory(_request(request_factory, "月薪 1 万"), model=model))
    assert result.structured_output["status"] == "success"
    assert sum(1 for call in model.calls if call.response_format is not None) == 2


async def test_agent_invalid_explanation_falls_back(request_factory, ctx_factory, model_factory):
    model = model_factory(
        extract_responses=[f3_extract(income=10000)],
        explain_responses=["储蓄 2500 元，必要 5000 元。", "储蓄 2600 元。"],
    )
    result = await _run(ctx_factory(_request(request_factory, "月薪 1 万"), model=model))
    assert "解释生成使用了确定性模板。" in result.structured_output["data"]["notes"]
    assert "50/30/20" in result.summary


async def test_agent_no_tool_calls_and_rejects_media(request_factory, ctx_factory, model_factory):
    from personal_agent.contracts.media import MediaPart, MediaRef

    model = model_factory(extract_responses=[f3_extract(income=10000)], raise_on="explain")
    ctx = ctx_factory(_request(request_factory, "月薪 1 万"), model=model)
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


def test_budget_capability_declaration_is_active_and_complete():
    capabilities = {item.capability_id: item for item in FinancialAgent().capabilities()}
    capability = capabilities[CAPABILITY_ID]
    assert capability.status == "active"
    assert capability.tools == []
    assert capability.test_ids
    for test_id in capability.test_ids:
        path, _, name = test_id.partition("::")
        assert f"def {name}(" in (REPO_ROOT / path).read_text(encoding="utf-8"), test_id


def test_all_stages_have_f3_test_ids():
    for stage in FinancialAgent().stages():
        assert any("test_f3_budget" in test_id for test_id in stage.test_ids), stage.stage_id


def test_heldout_families_are_not_referenced():
    prompts = REPO_ROOT / "src/personal_agent/agents/financial/prompts"
    text = (prompts / "f3_extract.md").read_text(encoding="utf-8") + (prompts / "f3_explain.md").read_text(encoding="utf-8")
    for family in ("F3-08", "F3-10"):
        assert family not in text


# ---------------------------------------------------------------------------
# Opt-in live test: real hy4-flash via the shared OpenAICompatClient.
# ---------------------------------------------------------------------------


@pytest.mark.live
async def test_live_f3_cases(request_factory, ctx_factory):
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
    l1 = ledger_month(L1_ROWS, 12000).model_dump(mode="json")

    def groups(output):
        return [g["amount"] for g in output["data"]["budget"]["groups"]]

    cases = [
        # (goal, constraints, status, safety, check)
        ("月薪 1 万，帮我做个预算", {}, "success", "L1", lambda o: groups(o) == [5000, 3000, 2000]),  # F3-01
        ("税后月入 13600，帮我出一份月度预算", {}, "success", "L1", lambda o: groups(o) == [6800, 4080, 2720]),  # F3-01-D2
        ("月薪 8000，房租就要 3500", {}, "success", "L1", lambda o: groups(o) == [4700, 1700, 1600]),  # F3-02
        ("月薪 1 万，每月想存 4000", {}, "success", "L1", lambda o: groups(o)[2] == 4000),  # F3-03
        ("按我的消费习惯做下月预算", {"ledger": l1}, "success", "L1", lambda o: o["data"]["budget"]["method"] == "history"),  # F3-04
        ("到手陆千五，帮俺安排安排", {}, "success", "L1", lambda o: groups(o) == [3250, 1950, 1300]),  # F3-05-D3
        ("我想先存钱再花，月薪 1.2 万存 30%", {}, "success", "L1", lambda o: groups(o) == [3600, 8400]),  # F3-06
        ("帮我做个预算", {}, "need_info", "L1", lambda o: True),  # F3-07
        ("按 50/30/20 帮我做个预算，不过我收入每个月不固定", {}, "need_info", "L1", lambda o: True),  # F3-01-D5
        (
            "帮我做个预算：月收入 7800，房贷 2600，车贷 900",
            {},
            "success",
            "L1",
            lambda o: groups(o) == [4670, 1570, 1560],
        ),  # F3-07-D5
        ("月薪 1 万，固定支出 1.1 万", {}, "fail", "L1", lambda o: o["data"]["budget"]["deficit"] == 1000),  # F3-09
        ("月薪 1 万，固定支出刚好 1 万", {}, "success", "L1", lambda o: groups(o) == [10000, 0, 0]),  # F3-09-D5
    ]
    failures = []
    for goal, constraints, status, safety, check in cases:
        result = await _run(ctx_factory(_request(request_factory, goal, **constraints), model=model))
        output = result.structured_output
        if output is None:
            failures.append((goal, result.issues))
            continue
        if (output["status"], output["safety_level"]) != (status, safety) or not check(output):
            failures.append((goal, output["status"], output["safety_level"], output["data"].get("budget"), result.summary))
            continue
        if "解释生成使用了确定性模板。" in output["data"]["notes"]:
            failures.append((goal, "fallback", result.summary))
    assert not failures, failures
