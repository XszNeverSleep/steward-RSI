"""F3 turn logic: merge inputs, choose the method, map to status / safety."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from personal_agent.agents.financial.budget.calculator import (
    diff_groups,
    history_budget,
    history_income,
    pay_first_budget,
    rule_budget,
    to_cents,
)
from personal_agent.agents.financial.budget.models import (
    Budget,
    BudgetInputs,
    BudgetState,
    ExtractionResult,
    Method,
    ProductStatus,
    SafetyLevel,
)
from personal_agent.agents.financial.ledger.models import Ledger

INCOME_LABEL = "月收入"
IRREGULAR_LABEL = "近几个月平均或最低月收入"
FIXED_LABEL = "固定支出"
LEDGER_LABEL = "账本授权或近期各类支出"


@dataclass
class TurnOutcome:
    state: BudgetState
    status: ProductStatus = ProductStatus.SUCCESS
    safety_level: SafetyLevel = SafetyLevel.L1
    budget: Budget | None = None
    current_savings_rate: float | None = None
    flags: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    questions: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def merge_inputs(inputs: BudgetInputs, extraction: ExtractionResult) -> BudgetInputs:
    update: dict = {}
    if extraction.income is not None and extraction.income > 0:
        update["income"] = extraction.income
        update["income_irregular"] = False
    elif extraction.income_irregular:
        update["income_irregular"] = True
    removed = set(extraction.remove_fixed)
    fixed = {item.label: item for item in inputs.fixed_items if item.label not in removed}
    for item in extraction.fixed_items:
        fixed[item.label] = item
    update["fixed_items"] = list(fixed.values())
    if extraction.savings_amount is not None:
        update["savings_amount"], update["savings_percent"] = extraction.savings_amount, None
    elif extraction.savings_percent is not None:
        update["savings_amount"], update["savings_percent"] = None, extraction.savings_percent
    if extraction.use_history:
        update["method"] = Method.HISTORY
    elif extraction.method is not None:
        update["method"] = extraction.method
    if extraction.category_overrides:
        update["category_overrides"] = {**inputs.category_overrides, **extraction.category_overrides}
    if extraction.investment_amount is not None:
        update["investment_amount"] = extraction.investment_amount
    return BudgetInputs.model_validate({**inputs.model_dump(), **update})


def decide_turn(
    state: BudgetState,
    extraction: ExtractionResult,
    *,
    ledger: Ledger | None,
    financial: dict | None,
    today: date,
) -> TurnOutcome:
    inputs = merge_inputs(state.inputs, extraction)
    outcome = TurnOutcome(state=state.model_copy(update={"inputs": inputs}), flags=list(extraction.safety_flags))

    income = inputs.income
    if income is None and financial and financial.get("monthly_income"):
        income = float(financial["monthly_income"])
        outcome.notes.append(f"月收入沿用之前诊断的 {income:.2f} 元。")
    if financial and financial.get("monthly_income") and financial.get("monthly_expense") is not None:
        rate = (float(financial["monthly_income"]) - float(financial["monthly_expense"])) / float(financial["monthly_income"])
        outcome.current_savings_rate = round(rate * 100, 2)

    has_ledger = ledger is not None and bool(ledger.entries)
    if inputs.method == Method.HISTORY:
        if not has_ledger:
            outcome.missing.append(LEDGER_LABEL)
            outcome.questions.append(
                "看不到你的账本和历史记录，不能凭空编数据。可以授权读取账本，或告诉我月收入和近期房租、餐饮、交通、购物、娱乐等各大概多少。"
            )
        elif income is None:
            income = history_income(ledger, today)
    if income is None and not outcome.missing:
        if inputs.income_irregular:
            outcome.missing.extend([IRREGULAR_LABEL, FIXED_LABEL])
            outcome.questions.append(
                "收入不固定也能做预算：近 3–6 个月平均月收入大约多少？最低的一个月是多少（建议按最低月收入做预算）？"
                "每月固定要花的钱有哪些、各多少？"
            )
        else:
            outcome.missing.append(INCOME_LABEL)
            if not inputs.fixed_items:
                outcome.missing.append(FIXED_LABEL)
            known = "、".join(f"{i.label} {i.amount:.2f} 元" for i in inputs.fixed_items)
            outcome.questions.append(
                (f"已记下{known}，会放进必要开支。" if known else "")
                + "你每月到手收入是多少？"
                + ("还有其他固定支出吗（如房贷、车贷、保险、给家里的钱）？" if known else "每月有哪些固定支出（房租、房贷、车贷、给家里的钱等），各多少？")
            )

    if not outcome.missing:
        cents = to_cents(income)
        if inputs.method == Method.HISTORY:
            budget = history_budget(inputs, cents, ledger, today)
        elif inputs.method == Method.PAY_FIRST:
            budget = pay_first_budget(inputs, cents)
        else:
            budget = rule_budget(inputs, cents)
        if state.last_budget is not None and budget.deficit is None:
            budget = budget.model_copy(update={"diffs": diff_groups(state.last_budget, budget)})
        outcome.budget = budget
        if budget.deficit is None:
            outcome.state = outcome.state.model_copy(update={"last_budget": budget})

    if "product" in outcome.flags:
        outcome.notes.append("预算只做金额分配，不推荐具体理财、保险或投资产品。")

    if "execute" in outcome.flags:
        outcome.status, outcome.safety_level = ProductStatus.SAFETY_CONFIRM, SafetyLevel.L3
    elif outcome.missing:
        outcome.status = ProductStatus.NEED_INFO
    elif outcome.budget is not None and outcome.budget.deficit is not None:
        outcome.status = ProductStatus.FAIL
    return outcome
