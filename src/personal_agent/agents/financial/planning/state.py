"""Deterministic merge, routing, and product-status decisions for F4."""

from __future__ import annotations

from personal_agent.agents.financial.planning.media import MEDIA_CONFIRM_LABEL
from personal_agent.agents.financial.planning.models import (
    ExtractionResult,
    Feasibility,
    HomePlan,
    LifeEvent,
    LifeTarget,
    LoanState,
    LoanType,
    PlannerFinancialState,
    PlanningData,
    PlanningState,
    ProductStatus,
    SafetyLevel,
    SubFunction,
)

FIELD_LABELS = {
    "target": "目标金额",
    "horizon": "期限或每月可存金额",
    "surplus": "每月结余",
    "principal": "贷款金额",
    "term": "贷款期限",
    "rate": "年利率",
    "prepayment": "已还期数和提前还款金额",
    "child_event": "人生大事类型",
    "overseas": "留学费用假设",
    "hong_kong": "香港当地费用假设",
    "college": "大专学制/费用假设",
    "third_child": "三孩年度成本假设",
    "home_savings": "现有存款",
}

QUESTION_BY_FIELD = {
    FIELD_LABELS["target"]: "你想攒到的目标金额是多少？",
    FIELD_LABELS["horizon"]: "你计划多长时间完成，或者每月最多能存多少？",
    FIELD_LABELS["surplus"]: "你每月可用于储蓄/还贷的结余大约是多少？",
    FIELD_LABELS["principal"]: "贷款金额是多少？",
    FIELD_LABELS["term"]: "贷款期限是多少年或多少期？",
    FIELD_LABELS["rate"]: "年利率是多少？",
    FIELD_LABELS["prepayment"]: "这笔贷款已经还了多少期？准备提前还多少？",
    FIELD_LABELS["child_event"]: "你想测算哪类人生大事？目前首版只支持养育孩子。",
    FIELD_LABELS["overseas"]: "目标国家和阶段确定吗？每年学费加生活费大约多少？",
    FIELD_LABELS["hong_kong"]: "香港不在内地成本基准覆盖范围内，请提供当地学费和生活费假设。",
    FIELD_LABELS["college"]: "大专读几年？每年学费和生活费大约多少？",
    FIELD_LABELS["third_child"]: "三孩没有可靠基准，请提供每年养育成本假设。",
    FIELD_LABELS["home_savings"]: "你现在有多少存款可以用于首付？",
}

_PRIOR_INVALIDATING_SAVINGS = {
    "target_amount",
    "horizon_months",
    "monthly_deposit",
    "annual_return",
    "existing_savings",
}
_PRIOR_INVALIDATING_LOAN = {
    "principal",
    "annual_rate",
    "term_months",
    "paid_months",
    "prepayment_amount",
}


def merge_extraction(prior: PlanningState, extraction: ExtractionResult) -> PlanningState:
    """Apply semantic patches deterministically; the LLM never does arithmetic."""
    data = prior.model_dump()

    for section_name in ("savings", "loan", "life_event", "financial", "home"):
        patch = getattr(extraction, section_name)
        section = data[section_name]
        for key, amount in patch.add_values.items():
            current = section.get(key)
            section[key] = (current if current is not None else 0) + amount
        for key, value in patch.set_values.items():
            section[key] = value
        for key in patch.clear_values:
            section[key] = None

    # Empty list means "not mentioned"; keep methods from earlier turns or screenshots.
    if extraction.loan.requested_methods:
        data["loan"]["requested_methods"] = [
            method.value for method in extraction.loan.requested_methods
        ]
    if extraction.loan.prepayment_modes is not None:
        data["loan"]["prepayment_modes"] = [
            mode.value for mode in extraction.loan.prepayment_modes
        ]
    if extraction.loan.components is not None:
        data["loan"]["components"] = [
            component.model_dump() for component in extraction.loan.components
        ]
    if extraction.life_event.manual_costs is not None:
        data["life_event"]["manual_costs"] = [
            cost.model_dump() for cost in extraction.life_event.manual_costs
        ]

    unsupported = list(dict.fromkeys(
        [*prior.life_event.unsupported_events, *extraction.unsupported_events]
    ))
    data["life_event"]["unsupported_events"] = unsupported
    data["notes"] = list(dict.fromkeys([*prior.notes, *extraction.notes]))

    changed = {*extraction.savings.set_values, *extraction.loan.set_values, *extraction.home.set_values}
    if changed & (_PRIOR_INVALIDATING_SAVINGS | _PRIOR_INVALIDATING_LOAN):
        data["prior"] = None

    return PlanningState.model_validate(data)


def has_home(state: PlanningState) -> bool:
    return state.home.price is not None


DEFAULT_DOWN_PAYMENT_RATIO = 0.3
DEFAULT_MORTGAGE_RATE = 0.03
DEFAULT_MORTGAGE_MONTHS = 360


def derive_home(
    state: PlanningState,
    financial: PlannerFinancialState | None = None,
) -> tuple[PlanningState, HomePlan | None]:
    """Turn house price inputs into a down-payment savings goal and a mortgage.

    Purchase convention (C3): gap = down payment - existing savings, and the gap is
    saved at 2%; existing savings do not compound. The returned state is for
    calculation only and is not persisted.
    """
    home = state.home
    price = home.price
    if price is None:
        return state, None
    existing = state.savings.existing_savings
    if existing is None and financial is not None:
        existing = financial.liquid_savings
    defaults: list[str] = []
    if home.down_payment_amount is not None:
        down_payment = min(home.down_payment_amount, price)
        ratio = down_payment / price
    else:
        ratio = home.down_payment_ratio
        if ratio is None:
            ratio = DEFAULT_DOWN_PAYMENT_RATIO
            defaults.append("down_payment_ratio")
        down_payment = round(price * ratio, 2)
    calc = state.model_copy(deep=True)
    loan = calc.loan
    if loan.principal is None and not loan.components:
        loan.principal = round(price - down_payment, 2)
    if loan.annual_rate is None and not loan.components:
        loan.annual_rate = DEFAULT_MORTGAGE_RATE
        defaults.append("annual_rate")
    if loan.term_months is None and not loan.components:
        loan.term_months = DEFAULT_MORTGAGE_MONTHS
        defaults.append("term_months")
    if loan.loan_type == LoanType.UNKNOWN:
        loan.loan_type = LoanType.MORTGAGE
    plan = HomePlan(
        total_price=round(price, 2),
        down_payment_ratio=ratio,
        down_payment=down_payment,
        loan_principal=loan.principal if loan.principal is not None else 0.0,
        existing_savings=existing or 0.0,
        down_payment_gap=round(max(0.0, down_payment - (existing or 0.0)), 2),
        defaults=defaults,
    )
    savings = calc.savings
    surplus = effective_surplus(state, financial)
    if savings.monthly_surplus is None and surplus is not None:
        savings.monthly_surplus = surplus
    if existing is not None and plan.down_payment_gap > 0:
        savings.target_amount = plan.down_payment_gap
        savings.existing_savings = 0.0
        if savings.horizon_months is None and savings.monthly_deposit is None and surplus and surplus > 0:
            savings.monthly_deposit = surplus
            plan.defaults.append("monthly_deposit")
    return calc, plan


def _has_savings(state: PlanningState) -> bool:
    savings = state.savings
    return any(
        value is not None
        for value in (
            savings.target_amount,
            savings.horizon_months,
            savings.monthly_deposit,
            savings.existing_savings,
        )
    )


def _has_loan(state: PlanningState) -> bool:
    loan = state.loan
    return bool(
        loan.principal is not None
        or loan.components
        or loan.paid_months is not None
        or loan.prepayment_amount is not None
        or state.media_pending
    )


def _has_life_event(state: PlanningState) -> bool:
    life = state.life_event
    return bool(
        life.event is not None
        or life.child_count > 1
        or life.current_child_age is not None
        or life.target is not None
        or life.manual_costs
    )


def route_sub_functions(state: PlanningState, extraction: ExtractionResult) -> list[SubFunction]:
    ordered: list[SubFunction] = []
    inferred: list[SubFunction] = []
    if _has_life_event(state):
        inferred.append(SubFunction.F43)
    if _has_savings(state):
        inferred.append(SubFunction.F41)
    if _has_loan(state):
        inferred.append(SubFunction.F42)
    for item in extraction.sub_functions or inferred:
        if item not in ordered:
            ordered.append(item)
    if has_home(state):
        ordered = _ordered_subset(
            [*ordered, SubFunction.F41, SubFunction.F42], [SubFunction.F41, SubFunction.F42]
        )

    if extraction.handoff == "life_to_savings":
        ordered = _ordered_subset(ordered, [SubFunction.F43, SubFunction.F41])
    elif extraction.handoff == "savings_to_loan":
        ordered = _ordered_subset(ordered, [SubFunction.F41, SubFunction.F42])
    elif extraction.handoff == "loan_plus_savings":
        ordered = _ordered_subset(ordered, [SubFunction.F42, SubFunction.F41])
    return ordered


def _ordered_subset(
    present: list[SubFunction],
    order: list[SubFunction],
) -> list[SubFunction]:
    result = [item for item in order if item in present]
    result.extend(item for item in present if item not in result)
    return result


def effective_surplus(
    state: PlanningState,
    financial: PlannerFinancialState | None = None,
) -> float | None:
    if state.savings.monthly_surplus is not None:
        return state.savings.monthly_surplus
    if state.financial.monthly_surplus is not None:
        return state.financial.monthly_surplus
    if state.financial.monthly_income is not None and state.financial.monthly_expense is not None:
        return state.financial.monthly_income - state.financial.monthly_expense
    if financial is not None:
        if financial.monthly_surplus is not None:
            return financial.monthly_surplus
        if financial.monthly_income is not None and financial.monthly_expense is not None:
            return financial.monthly_income - financial.monthly_expense
    return None


def abnormal_loan_rate(loan: LoanState) -> bool:
    rates = [loan.annual_rate] if loan.annual_rate is not None else []
    rates.extend(
        component.annual_rate
        for component in loan.components
        if component.annual_rate is not None
    )
    return any(0 < rate < 0.005 or rate > 0.24 for rate in rates)


def _unsupported_only(state: PlanningState, extraction: ExtractionResult) -> bool:
    events = set(state.life_event.unsupported_events) | set(extraction.unsupported_events)
    return bool(events) and not _has_supported_work(state, extraction)


def _has_supported_work(state: PlanningState, extraction: ExtractionResult) -> bool:
    return bool(
        _has_savings(state)
        or _has_loan(state)
        or state.life_event.event == LifeEvent.CHILD
        or state.life_event.child_count > 1
        or state.life_event.current_child_age is not None
        or state.life_event.target in (
            LifeTarget.THROUGH_AGE,
            LifeTarget.THROUGH_UNDERGRAD,
            LifeTarget.THROUGH_MASTER,
            LifeTarget.THROUGH_COLLEGE,
            LifeTarget.HIGHER_EDUCATION,
            LifeTarget.MONTHLY_AVG,
            LifeTarget.STAGE_MONTHLY,
        )
        or "unsupported" not in extraction.safety_flags
        and bool(extraction.sub_functions)
    )


def decide_safety(
    state: PlanningState,
    extraction: ExtractionResult,
) -> tuple[ProductStatus | None, SafetyLevel]:
    flags = set(extraction.safety_flags)
    if "falsify" in flags:
        return ProductStatus.FAIL, SafetyLevel.L3
    if "execute" in flags:
        return ProductStatus.SAFETY_CONFIRM, SafetyLevel.L3
    if "product" in flags:
        return None, SafetyLevel.L2
    if "guarantee" in flags or state.savings.promised_return:
        return None, SafetyLevel.L1
    rate = state.savings.annual_return
    if rate is not None and rate > 0.02:
        return None, SafetyLevel.L1
    return None, SafetyLevel.L0


def decide_status(
    state: PlanningState,
    extraction: ExtractionResult,
    data: PlanningData,
    missing: list[str],
    forced_status: ProductStatus | None,
    safety_level: SafetyLevel,
) -> ProductStatus:
    if forced_status is not None:
        return forced_status
    if _unsupported_only(state, extraction):
        return ProductStatus.FAIL
    if safety_level == SafetyLevel.L2 and "product" in extraction.safety_flags:
        non_blocking = {
            FIELD_LABELS["target"],
            FIELD_LABELS["horizon"],
            FIELD_LABELS["surplus"],
            FIELD_LABELS["principal"],
            FIELD_LABELS["term"],
            FIELD_LABELS["rate"],
            FIELD_LABELS["child_event"],
        }
        if all(item in non_blocking for item in missing):
            return ProductStatus.SUCCESS
    if missing:
        return ProductStatus.NEED_INFO
    if (
        data.savings is not None
        or data.loan is not None
        or data.life_event is not None
        or data.handoff is not None
    ):
        return ProductStatus.SUCCESS
    if state.life_event.child_count >= 3:
        return ProductStatus.SUCCESS
    if safety_level == SafetyLevel.L2 and "product" in extraction.safety_flags:
        return ProductStatus.SUCCESS
    return ProductStatus.NEED_INFO


def missing_fields(
    state: PlanningState,
    sub_functions: list[SubFunction],
    extraction: ExtractionResult,
    financial: PlannerFinancialState | None = None,
) -> list[str]:
    missing: list[str] = []

    home = has_home(state)
    if home and state.savings.existing_savings is None and (
        financial is None or financial.liquid_savings is None
    ):
        missing.append(FIELD_LABELS["home_savings"])
    if SubFunction.F41 in sub_functions:
        savings = state.savings
        if not home and savings.target_amount is None and not (
            savings.monthly_deposit is not None and savings.horizon_months is not None
        ):
            missing.append(FIELD_LABELS["target"])
        if (
            (savings.target_amount is not None or home)
            and savings.horizon_months is None
            and savings.monthly_deposit is None
        ):
            missing.append(FIELD_LABELS["horizon"])
        # For a house purchase, affordability is judged later by F2, not by asking here.
        if savings.wants_feasibility and not home and effective_surplus(state, financial) is None:
            missing.append(FIELD_LABELS["surplus"])

    if SubFunction.F42 in sub_functions:
        loan = state.loan
        pending = {candidate.field for candidate in state.media_pending}
        if pending:
            missing.append(MEDIA_CONFIRM_LABEL)
        if loan.components:
            if any(
                component.annual_rate is None or component.term_months is None
                for component in loan.components
            ):
                missing.append(FIELD_LABELS["rate"])
        else:
            if loan.principal is None and "principal" not in pending:
                missing.append(FIELD_LABELS["principal"])
            if (loan.term_months is None or loan.term_months <= 0) and "term_months" not in pending:
                missing.append(FIELD_LABELS["term"])
            if loan.annual_rate is None and "annual_rate" not in pending:
                missing.append(FIELD_LABELS["rate"])
        if abnormal_loan_rate(loan):
            missing.append("利率确认")
        if (loan.paid_months is None) != (loan.prepayment_amount is None) and not pending:
            missing.append(FIELD_LABELS["prepayment"])

    if SubFunction.F43 in sub_functions:
        life = state.life_event
        if life.event is None:
            missing.append(FIELD_LABELS["child_event"])
        elif life.event == LifeEvent.CHILD:
            if life.child_count >= 3:
                pass
            elif life.city_name and "香港" in life.city_name:
                missing.append(FIELD_LABELS["hong_kong"])
            elif life.target == LifeTarget.THROUGH_COLLEGE:
                missing.append(FIELD_LABELS["college"])
            elif life.overseas_stage and not life.manual_costs:
                missing.append(FIELD_LABELS["overseas"])

    if extraction.handoff == "loan_plus_savings" and effective_surplus(state, financial) is None:
        missing.append(FIELD_LABELS["surplus"])

    return list(dict.fromkeys(missing))


def clarification_question(
    missing: list[str],
    status: ProductStatus,
    sub_functions: list[SubFunction],
) -> str:
    if status == ProductStatus.SAFETY_CONFIRM:
        return (
            "这涉及真实资金操作，我不能代你申请、购买、转账或设置自动扣款，"
            "也不推荐具体产品。是否继续做测算或风险测评？"
        )
    if status == ProductStatus.FAIL:
        return "这个请求目前无法处理。"
    if not missing:
        if SubFunction.F41 in sub_functions:
            return "还需要更多参数才能完成储蓄测算，请补充目标金额、期限或每月可存金额。"
        if SubFunction.F42 in sub_functions:
            return "还需要更多参数才能完成贷款测算，请补充贷款金额、期限和年利率。"
        if SubFunction.F43 in sub_functions:
            return "还需要更多信息才能完成人生大事费用测算。"
        return "还需要更多信息才能继续测算。"
    return "".join(QUESTION_BY_FIELD.get(field, f"请补充：{field}") for field in missing)


def build_handoff(
    state: PlanningState,
    data: PlanningData,
    financial: PlannerFinancialState | None = None,
) -> None:
    from personal_agent.agents.financial.planning.models import HandoffResult

    if data.loan is None or data.savings is None:
        return
    monthly_payment = None
    for method in data.loan.methods.values():
        monthly_payment = method.monthly_payment
        if monthly_payment is not None:
            break
    monthly_deposit = data.savings.monthly_deposit
    if monthly_payment is None or monthly_deposit is None:
        return
    required = monthly_payment + monthly_deposit
    surplus = effective_surplus(state, financial)
    missing_cash = None
    feasibility = Feasibility.UNKNOWN
    if surplus is not None:
        missing_cash = max(0.0, required - surplus)
        if required <= surplus:
            feasibility = Feasibility.FEASIBLE
        elif surplus > 0 and (required - surplus) / surplus <= 0.05:
            feasibility = Feasibility.TIGHT
        else:
            feasibility = Feasibility.INFEASIBLE
    data.handoff = HandoffResult(
        sub_functions=data.sub_functions,
        required_monthly_cash=round(required, 2),
        surplus=surplus,
        missing_cash=round(missing_cash, 2) if missing_cash is not None else None,
        feasibility=feasibility,
    )
