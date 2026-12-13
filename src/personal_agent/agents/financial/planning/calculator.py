"""Deterministic F4 savings, loan, and life-event calculations."""

from __future__ import annotations

import math

from personal_agent.agents.financial.planning.models import (
    AnnualCashFlow,
    ChartPoint,
    ChartSeries,
    ChartSpec,
    CityTier,
    Feasibility,
    LifeEvent,
    LifeEventResult,
    LifeEventState,
    LifeStageCost,
    LifeTarget,
    LoanComponentResult,
    LoanComponentState,
    LoanMethod,
    LoanMethodResult,
    LoanPhase,
    LoanResult,
    LoanState,
    LoanType,
    LoanYearPoint,
    PlanningData,
    PrepaymentMode,
    PrepaymentResult,
    SavingsResult,
    SavingsState,
    SavingsTier,
)

DEFAULT_SAVINGS_RATE = 0.02
STANDARD_TIER_RATES = (0.02, 0.04, 0.06)
THREE_TIER_MIN_MONTHS = 60
DEFAULT_INFLATION_RATE = 0.025
SECOND_CHILD_FACTOR = 0.715
CITY_COEFFICIENTS = {
    CityTier.NATIONAL: 1.0,
    CityTier.URBAN: 1.24,
    CityTier.TIER1: 1.88,
}
SAVINGS_WARN_RATE = 0.10
LOAN_CONFIRM_LOW = 0.005
LOAN_CONFIRM_HIGH = 0.24
TIGHT_SHORTFALL_RATIO = 0.05
LOAN_SOURCE = "标准等额本息/等额本金公式；实际以银行合同为准。"
LIFE_SOURCE = "育娲人口研究《中国生育成本报告 2024 版》（2024 年价格）"

STAGES = (
    {
        "key": "pregnancy",
        "label": "孕产",
        "start_age": 0,
        "end_age": 0,
        "years": 1,
        "cost_wan": 2.5,
        "one_time": True,
    },
    {"key": "0-2", "label": "0–2 岁", "start_age": 0, "end_age": 2, "years": 3, "cost_wan": 7.36},
    {
        "key": "3-5",
        "label": "3–5 岁",
        "start_age": 3,
        "end_age": 5,
        "years": 3,
        "cost_wan": 10.96,
    },
    {
        "key": "6-14",
        "label": "6–14 岁",
        "start_age": 6,
        "end_age": 14,
        "years": 9,
        "cost_wan": 24.31,
    },
    {
        "key": "15-17",
        "label": "15–17 岁",
        "start_age": 15,
        "end_age": 17,
        "years": 3,
        "cost_wan": 8.70,
    },
    {
        "key": "bachelor",
        "label": "本科",
        "start_age": 18,
        "end_age": 21,
        "years": 4,
        "cost_wan": 14.2,
    },
    {
        "key": "master",
        "label": "硕士",
        "start_age": 22,
        "end_age": 24,
        "years": 3,
        "cost_wan": 9.9,
    },
)
BACHELOR_START_AGE = next(int(stage["start_age"]) for stage in STAGES if stage["key"] == "bachelor")

STAGE_LABELS = {stage["key"]: stage["label"] for stage in STAGES}


def _round2(value: float) -> float:
    return round(value, 2)


def _round1(value: float) -> float:
    return round(value, 1)


def _ceil(value: float) -> int:
    return math.ceil(value - 1e-12)


def _monthly_rate(annual_rate: float) -> float:
    return annual_rate / 12


def existing_future_value(existing: float, months: int, annual_rate: float) -> float:
    if months <= 0:
        return existing
    rate = _monthly_rate(annual_rate)
    if rate == 0:
        return existing
    return existing * (1 + rate) ** months


def solve_monthly_deposit(
    target: float,
    months: int,
    annual_rate: float,
    existing: float = 0.0,
) -> float:
    if months <= 0:
        return 0.0
    rate = _monthly_rate(annual_rate)
    if rate == 0:
        return max(0.0, (target - existing) / months)
    future_existing = existing * (1 + rate) ** months
    if future_existing >= target:
        return 0.0
    growth = (1 + rate) ** months - 1
    return (target - future_existing) * rate / growth


def solve_months(
    target: float,
    monthly_deposit: float,
    annual_rate: float,
    existing: float = 0.0,
) -> int | None:
    if target <= existing:
        return 0
    if monthly_deposit <= 0:
        return None
    rate = _monthly_rate(annual_rate)
    if rate == 0:
        return _ceil(max(0.0, target - existing) / monthly_deposit)
    numerator = target * rate + monthly_deposit
    denominator = existing * rate + monthly_deposit
    if denominator <= 0:
        return None
    ratio = numerator / denominator
    if ratio <= 1:
        return 0
    return _ceil(math.log(ratio) / math.log(1 + rate))


def _months_exact(
    target: float,
    monthly_deposit: float,
    annual_rate: float,
    existing: float = 0.0,
) -> float | None:
    if target <= existing:
        return 0.0
    if monthly_deposit <= 0:
        return None
    rate = _monthly_rate(annual_rate)
    if rate == 0:
        return max(0.0, target - existing) / monthly_deposit
    numerator = target * rate + monthly_deposit
    denominator = existing * rate + monthly_deposit
    if denominator <= 0:
        return None
    ratio = numerator / denominator
    if ratio <= 1:
        return 0.0
    return math.log(ratio) / math.log(1 + rate)


def solve_future_value(
    monthly_deposit: float,
    months: int,
    annual_rate: float,
    existing: float = 0.0,
) -> float:
    if months <= 0:
        return existing
    rate = _monthly_rate(annual_rate)
    if rate == 0:
        return existing + monthly_deposit * months
    growth = (1 + rate) ** months
    return existing * growth + monthly_deposit * (growth - 1) / rate


def effective_surplus(state: SavingsState, financial: object | None) -> float | None:
    if state.monthly_surplus is not None:
        return state.monthly_surplus
    explicit = getattr(financial, "monthly_surplus", None)
    if explicit is not None:
        return explicit
    income = getattr(financial, "monthly_income", None)
    expense = getattr(financial, "monthly_expense", None)
    if income is not None and expense is not None:
        return income - expense
    return None


def _existing_savings(state: SavingsState, financial: object | None) -> float:
    if state.existing_savings is not None:
        return state.existing_savings
    liquid = getattr(financial, "liquid_savings", None)
    return float(liquid) if liquid is not None else 0.0


def _tier_rates(state: SavingsState, months: int | None) -> list[float]:
    rates = list(STANDARD_TIER_RATES) if (months or 0) >= THREE_TIER_MIN_MONTHS else [
        DEFAULT_SAVINGS_RATE
    ]
    if state.annual_return is not None and not any(
        abs(state.annual_return - rate) < 1e-9 for rate in rates
    ):
        rates.append(state.annual_return)
    return rates


def _savings_formula(mode: str) -> str:
    if mode == "solve_deposit":
        return "月存额 = (目标 - 现有存款×(1+r)^n) × r ÷ ((1+r)^n - 1)，r = 年化收益率÷12"
    if mode == "solve_horizon":
        return "月数 = ceil(ln((目标×r + 月存)/(现有×r + 月存)) ÷ ln(1+r))"
    if mode == "solve_future_value":
        return "终值 = 现有×(1+r)^n + 月存×((1+r)^n - 1)÷r"
    return ""


def build_savings_result(
    state: SavingsState,
    financial: object | None = None,
) -> SavingsResult:
    target = state.target_amount
    months = state.horizon_months
    monthly = state.monthly_deposit
    existing = _existing_savings(state, financial)

    if target is not None and months is not None:
        mode = "solve_deposit"
    elif target is not None and monthly is not None:
        mode = "solve_horizon"
    elif monthly is not None and months is not None:
        mode = "solve_future_value"
    else:
        mode = "incomplete"

    rates = _tier_rates(state, months)
    primary_rate = state.annual_return if state.annual_return is not None else DEFAULT_SAVINGS_RATE
    tiers: list[SavingsTier] = []

    for rate in rates:
        tier = _build_tier(mode, target, months, monthly, existing, rate)
        tier.is_primary = abs(rate - primary_rate) < 1e-9
        tier.is_feasibility_basis = abs(rate - DEFAULT_SAVINGS_RATE) < 1e-9
        tiers.append(tier)

    primary = next((tier for tier in tiers if tier.is_primary), tiers[0] if tiers else None)
    basis = next(
        (tier for tier in tiers if tier.is_feasibility_basis),
        tiers[0] if tiers else None,
    )
    surplus = effective_surplus(state, financial)
    feasibility, gap, months_at_surplus, required = _savings_feasibility(
        mode, target, months, existing, basis, surplus
    )

    warnings = ["收益不保证，以上为按假设收益率的测算，仅供规划参考。"]
    if state.annual_return is not None and state.annual_return > SAVINGS_WARN_RATE:
        warnings.append("假设收益率明显偏高，结果对收益率非常敏感，不代表实际可得收益。")
    if months is not None and months < THREE_TIER_MIN_MONTHS:
        warnings.append("期限不足 5 年，只给 2% 稳健档。")
    if len(tiers) > 1:
        warnings.append("已给出多档收益率结果，可行性按 2% 档判断。")
    if feasibility == Feasibility.ALREADY_MET:
        warnings.append("现有存款按假设收益率增长后已覆盖目标，不需要额外月存。")

    return SavingsResult(
        mode=mode,
        target_amount=target,
        horizon_months=primary.months if primary is not None else months,
        months_exact=_months_exact(target, monthly, primary_rate, existing)
        if mode == "solve_horizon" and target is not None and monthly is not None
        else None,
        monthly_deposit=primary.monthly_deposit if primary is not None else None,
        existing_savings=existing,
        existing_future_value=_round2(
            existing_future_value(existing, primary.months or months or 0, primary_rate)
        ),
        total_principal=primary.total_principal if primary is not None else None,
        future_value=primary.future_value if primary is not None else None,
        primary_annual_rate=primary_rate,
        user_annual_rate=state.annual_return,
        tiers=tiers,
        feasibility=feasibility,
        monthly_surplus=surplus,
        monthly_gap=gap,
        months_at_surplus=months_at_surplus,
        required_deposit_2pct=required,
        formula=_savings_formula(mode),
        warnings=warnings,
    )


def _build_tier(
    mode: str,
    target: float | None,
    months: int | None,
    monthly: float | None,
    existing: float,
    rate: float,
) -> SavingsTier:
    if mode == "solve_deposit" and target is not None and months is not None:
        deposit = solve_monthly_deposit(target, months, rate, existing)
        future_value = solve_future_value(deposit, months, rate, existing)
        principal = existing + deposit * months
        return SavingsTier(
            annual_rate=rate,
            months=months,
            monthly_deposit=_round2(deposit),
            future_value=_round2(future_value),
            total_principal=_round2(principal),
            investment_gain=_round2(future_value - principal),
        )
    if mode == "solve_horizon" and target is not None and monthly is not None:
        needed_months = solve_months(target, monthly, rate, existing)
        if needed_months is None:
            return SavingsTier(annual_rate=rate, monthly_deposit=monthly)
        future_value = solve_future_value(monthly, needed_months, rate, existing)
        principal = existing + monthly * needed_months
        return SavingsTier(
            annual_rate=rate,
            months=needed_months,
            monthly_deposit=monthly,
            future_value=_round2(future_value),
            total_principal=_round2(principal),
            investment_gain=_round2(future_value - principal),
        )
    if mode == "solve_future_value" and monthly is not None and months is not None:
        future_value = solve_future_value(monthly, months, rate, existing)
        principal = existing + monthly * months
        return SavingsTier(
            annual_rate=rate,
            months=months,
            monthly_deposit=monthly,
            future_value=_round2(future_value),
            total_principal=_round2(principal),
            investment_gain=_round2(future_value - principal),
        )
    return SavingsTier(annual_rate=rate)


def _savings_feasibility(
    mode: str,
    target: float | None,
    months: int | None,
    existing: float,
    basis: SavingsTier | None,
    surplus: float | None,
) -> tuple[Feasibility, float | None, int | None, float | None]:
    if mode != "solve_deposit" or target is None or months is None or basis is None:
        return Feasibility.UNKNOWN, None, None, None
    required = basis.monthly_deposit or 0.0
    if existing_future_value(existing, months, DEFAULT_SAVINGS_RATE) >= target:
        return Feasibility.ALREADY_MET, None, 0, required
    if surplus is None:
        return Feasibility.UNKNOWN, None, None, required
    if surplus <= 0:
        return Feasibility.INFEASIBLE, required, None, required
    gap = required - surplus
    if gap <= 0:
        return Feasibility.FEASIBLE, gap, 0, required
    months_at_surplus = solve_months(target, surplus, DEFAULT_SAVINGS_RATE, existing)
    if gap / surplus <= TIGHT_SHORTFALL_RATIO:
        return Feasibility.TIGHT, _round2(gap), months_at_surplus, required
    return Feasibility.INFEASIBLE, _round2(gap), months_at_surplus, required


# ---------------------------------------------------------------------------
# F4.2 loans
# ---------------------------------------------------------------------------


def equal_payment(principal: float, annual_rate: float, months: int) -> LoanMethodResult:
    rate = _monthly_rate(annual_rate)
    if rate == 0:
        payment = principal / months
        return _loan_result_from_schedule(
            LoanMethod.EQUAL_PAYMENT,
            principal,
            annual_rate,
            months,
            fixed_payment=payment,
            formula="月供 = 本金 ÷ 期数；0 利率时总利息为 0",
        )
    growth = (1 + rate) ** months
    payment = principal * rate * growth / (growth - 1)
    return _loan_result_from_schedule(
        LoanMethod.EQUAL_PAYMENT,
        principal,
        annual_rate,
        months,
        fixed_payment=payment,
        formula="月供 = 本金×r×(1+r)^n ÷ ((1+r)^n - 1)，r = 年利率÷12",
    )


def equal_principal(principal: float, annual_rate: float, months: int) -> LoanMethodResult:
    return _loan_result_from_schedule(
        LoanMethod.EQUAL_PRINCIPAL,
        principal,
        annual_rate,
        months,
        fixed_payment=None,
        formula="每月本金 = 本金÷n；第 k 月还款 = 本金÷n + 剩余本金×r",
    )


def _loan_result_from_schedule(
    method: LoanMethod,
    principal: float,
    annual_rate: float,
    months: int,
    *,
    fixed_payment: float | None,
    formula: str,
) -> LoanMethodResult:
    rate = _monthly_rate(annual_rate)
    monthly_principal = principal / months
    balance = principal
    total_interest = 0.0
    total_payment = 0.0
    first_payment = 0.0
    last_payment = 0.0
    schedule: list[LoanYearPoint] = []
    year_principal = 0.0
    year_interest = 0.0
    year_start_payment = 0.0
    year_end_payment = 0.0

    for index in range(months):
        if fixed_payment is None:
            interest = balance * rate
            principal_part = min(monthly_principal, balance)
            payment = principal_part + interest
        else:
            interest = balance * rate
            principal_part = min(fixed_payment - interest, balance)
            payment = principal_part + interest
        if index == 0:
            first_payment = payment
            year_start_payment = payment
        last_payment = payment
        year_end_payment = payment
        balance = max(0.0, balance - principal_part)
        total_interest += interest
        total_payment += payment
        year_principal += principal_part
        year_interest += interest
        if (index + 1) % 12 == 0 or index == months - 1:
            schedule.append(
                LoanYearPoint(
                    year=(index + 1) // 12,
                    principal_paid=_round2(year_principal),
                    interest_paid=_round2(year_interest),
                    remaining_principal=_round2(balance),
                    monthly_payment_start=_round2(year_start_payment),
                    monthly_payment_end=_round2(year_end_payment),
                )
            )
            year_principal = 0.0
            year_interest = 0.0
            year_start_payment = 0.0
            year_end_payment = 0.0

    if method == LoanMethod.EQUAL_PAYMENT:
        monthly_payment: float | None = _round2(fixed_payment or 0.0)
        first = monthly_payment
        last = monthly_payment
    else:
        monthly_payment = None
        first = _round2(first_payment)
        last = _round2(last_payment)

    return LoanMethodResult(
        method=method,
        monthly_payment=monthly_payment,
        first_month_payment=first,
        last_month_payment=last,
        total_interest=_round2(total_interest),
        total_payment=_round2(total_payment),
        schedule=schedule,
        formula=formula,
    )


def remaining_principal(
    principal: float,
    annual_rate: float,
    months: int,
    paid_months: int,
    method: LoanMethod,
) -> float:
    paid = max(0, min(paid_months, months))
    if method == LoanMethod.EQUAL_PRINCIPAL:
        return principal * (months - paid) / months
    rate = _monthly_rate(annual_rate)
    if rate == 0:
        return principal * (months - paid) / months
    payment = equal_payment(principal, annual_rate, months).monthly_payment or 0.0
    growth = (1 + rate) ** paid
    return max(0.0, principal * growth - payment * (growth - 1) / rate)


def _remaining_interest(
    principal: float,
    annual_rate: float,
    months: int,
    paid_months: int,
    method: LoanMethod,
) -> float:
    remaining_months = months - paid_months
    if remaining_months <= 0:
        return 0.0
    rate = _monthly_rate(annual_rate)
    if method == LoanMethod.EQUAL_PRINCIPAL:
        monthly_principal = principal / months
        return rate * monthly_principal * remaining_months * (remaining_months + 1) / 2
    payment = equal_payment(principal, annual_rate, months).monthly_payment or 0.0
    balance = remaining_principal(principal, annual_rate, months, paid_months, method)
    return max(0.0, payment * remaining_months - balance)


def _default_methods(loan: LoanState) -> list[LoanMethod]:
    if loan.requested_methods:
        return list(loan.requested_methods)
    if loan.loan_type in (LoanType.MORTGAGE, LoanType.UNKNOWN):
        return [LoanMethod.EQUAL_PAYMENT, LoanMethod.EQUAL_PRINCIPAL]
    return [LoanMethod.EQUAL_PAYMENT]


def build_loan_result(
    state: LoanState,
    financial: object | None = None,
) -> LoanResult | None:
    if state.components:
        return build_combined_loan_result(state, financial)
    if state.principal is None or state.annual_rate is None or state.term_months is None:
        return None

    methods = _default_methods(state)
    results: dict[str, LoanMethodResult] = {}
    for method in methods:
        if method == LoanMethod.EQUAL_PAYMENT:
            results[method.value] = equal_payment(
                state.principal, state.annual_rate, state.term_months
            )
        else:
            results[method.value] = equal_principal(
                state.principal, state.annual_rate, state.term_months
            )

    prepayments: list[PrepaymentResult] = []
    if state.paid_months is not None and state.prepayment_amount is not None:
        method = (
            LoanMethod.EQUAL_PAYMENT
            if LoanMethod.EQUAL_PAYMENT in methods
            else methods[0]
        )
        prepayments = build_prepayment_result(state, method)

    comparison = None
    if LoanMethod.EQUAL_PAYMENT in methods and LoanMethod.EQUAL_PRINCIPAL in methods:
        payment = results[LoanMethod.EQUAL_PAYMENT.value]
        principal = results[LoanMethod.EQUAL_PRINCIPAL.value]
        comparison = (
            f"等额本息月供 {payment.monthly_payment:.2f} 元，总利息 {payment.total_interest:.2f} 元；"
            f"等额本金首月 {principal.first_month_payment:.2f} 元、末月 "
            f"{principal.last_month_payment:.2f} 元，总利息 {principal.total_interest:.2f} 元。"
            "等额本息月供更平稳；等额本金前期压力更大但总利息更少。"
        )

    effective_rate = None
    net_proceeds = None
    if state.up_front_fee is not None and state.up_front_fee > 0:
        payment = results[LoanMethod.EQUAL_PAYMENT.value].monthly_payment or 0.0
        net_proceeds = state.principal - state.up_front_fee
        effective_rate = irr_effective_annual(payment, state.term_months, net_proceeds)

    surplus = effective_surplus(SavingsState(), financial)
    payment_share = None
    if surplus is not None and surplus > 0 and results:
        monthly_payment = results[next(iter(results))].monthly_payment
        if monthly_payment is not None:
            payment_share = monthly_payment / surplus

    return LoanResult(
        loan_type=state.loan_type,
        principal=state.principal,
        annual_rate=state.annual_rate,
        term_months=state.term_months,
        methods=results,
        prepayment=prepayments,
        comparison=comparison,
        effective_annual_rate=effective_rate,
        up_front_fee=state.up_front_fee,
        net_proceeds=net_proceeds,
        payment_share_of_surplus=payment_share,
        assumptions=[
            "年利率按 ÷12 折算月利率；等额本息与等额本金按标准公式测算。",
            "实际利率、费用和提前还款规则以银行合同为准。",
        ],
    )


def build_combined_loan_result(
    state: LoanState,
    financial: object | None = None,
) -> LoanResult | None:
    if not state.components:
        return None
    if any(
        component.annual_rate is None or component.term_months is None
        for component in state.components
    ):
        return None
    explicit = state.requested_methods or [LoanMethod.EQUAL_PAYMENT]
    component_results: list[LoanComponentResult] = []
    totals: dict[str, LoanMethodResult] = {}

    for component in state.components:
        rate = component.annual_rate
        term = component.term_months
        if rate is None or term is None:
            return None
        methods: dict[str, LoanMethodResult] = {}
        for method in explicit:
            methods[method.value] = (
                equal_payment(component.principal, rate, term)
                if method == LoanMethod.EQUAL_PAYMENT
                else equal_principal(component.principal, rate, term)
            )
        component_results.append(
            LoanComponentResult(
                label=component.label,
                principal=component.principal,
                annual_rate=rate,
                term_months=term,
                methods=methods,
            )
        )
        for method in explicit:
            result = methods[method.value]
            if method.value not in totals:
                totals[method.value] = result.model_copy(deep=True)
            else:
                total = totals[method.value]
                total.total_interest = _round2(total.total_interest + result.total_interest)
                total.total_payment = _round2(total.total_payment + result.total_payment)
                if total.monthly_payment is not None and result.monthly_payment is not None:
                    total.monthly_payment = _round2(total.monthly_payment + result.monthly_payment)
                if total.first_month_payment is not None and result.first_month_payment is not None:
                    total.first_month_payment = _round2(
                        total.first_month_payment + result.first_month_payment
                    )
                if total.last_month_payment is not None and result.last_month_payment is not None:
                    total.last_month_payment = _round2(
                        total.last_month_payment + result.last_month_payment
                    )

    phases = _combined_phases(state.components, explicit[0])
    term_months = max(component.term_months for component in state.components)
    principal = sum(component.principal for component in state.components)
    return LoanResult(
        loan_type=LoanType.COMBINED,
        principal=principal,
        annual_rate=None,
        term_months=term_months,
        methods=totals,
        components=component_results,
        phases=phases,
        comparison=None,
        assumptions=[
            "组合贷按各分项分别计算后相加，不使用混合加权利率。",
            "各分项期限不同时，期限较短的分项结束后月供会下降。",
            "实际利率、费用和提前还款规则以银行合同为准。",
        ],
    )


def _combined_phases(
    components: list[LoanComponentState],
    method: LoanMethod,
) -> list[LoanPhase]:
    boundaries = sorted({component.term_months for component in components})
    phases: list[LoanPhase] = []
    start = 1
    for boundary in boundaries:
        active = [component for component in components if component.term_months >= boundary]
        monthly = 0.0
        for component in active:
            rate = component.annual_rate
            term = component.term_months
            if rate is None or term is None:
                continue
            if method == LoanMethod.EQUAL_PAYMENT:
                monthly += (
                    equal_payment(component.principal, rate, term).monthly_payment
                    or 0.0
                )
            else:
                monthly += (
                    equal_principal(component.principal, rate, term).first_month_payment
                    or 0.0
                )
        phases.append(
            LoanPhase(
                start_month=start,
                end_month=boundary,
                monthly_payment=_round2(monthly),
                active_components=[component.label for component in active],
            )
        )
        start = boundary + 1
    return phases


def build_prepayment_result(
    state: LoanState,
    method: LoanMethod = LoanMethod.EQUAL_PAYMENT,
) -> list[PrepaymentResult]:
    if (
        state.principal is None
        or state.annual_rate is None
        or state.term_months is None
        or state.paid_months is None
        or state.prepayment_amount is None
    ):
        return []
    principal = state.principal
    rate = state.annual_rate
    months = state.term_months
    paid = state.paid_months
    balance = remaining_principal(principal, rate, months, paid, method)
    amount = min(state.prepayment_amount, balance)
    original_interest = _remaining_interest(principal, rate, months, paid, method)
    penalty = state.prepayment_penalty
    if penalty is None and state.prepayment_penalty_rate is not None:
        penalty = amount * state.prepayment_penalty_rate
    penalty = penalty or 0.0

    modes = list(state.prepayment_modes) or [PrepaymentMode.REDUCE_PAYMENT, PrepaymentMode.SHORTEN_TERM]
    if state.prepayment_amount >= balance:
        modes = [PrepaymentMode.PAYOFF]

    results: list[PrepaymentResult] = []
    for mode in modes:
        result = _prepayment_for_mode(
            mode,
            principal,
            rate,
            months,
            paid,
            balance,
            amount,
            original_interest,
            penalty,
            method,
        )
        if state.prepayment_amount > balance:
            result.warnings.append("提前还款额超过剩余本金，按结清剩余本金计算。")
        results.append(result)
    return results


def _prepayment_for_mode(
    mode: PrepaymentMode,
    principal: float,
    annual_rate: float,
    months: int,
    paid: int,
    balance: float,
    amount: float,
    original_interest: float,
    penalty: float,
    method: LoanMethod,
) -> PrepaymentResult:
    rate = _monthly_rate(annual_rate)
    remaining_months = months - paid
    new_principal = max(0.0, balance - amount)
    warnings = ["提前还款可能需要预约或收取违约金，具体以银行实际规则为准。"]

    if mode == PrepaymentMode.PAYOFF:
        return PrepaymentResult(
            paid_months=paid,
            remaining_principal=_round2(balance),
            prepayment_amount=_round2(amount),
            penalty=_round2(penalty),
            mode=mode,
            remaining_months=0,
            gross_interest_saved=_round2(original_interest),
            net_interest_saved=_round2(original_interest - penalty),
            payoff_amount=_round2(balance),
            warnings=warnings,
        )

    if mode == PrepaymentMode.REDUCE_PAYMENT:
        if new_principal <= 0:
            new_payment = 0.0
            new_interest = 0.0
        elif rate == 0:
            new_payment = new_principal / remaining_months
            new_interest = 0.0
        else:
            new_payment = equal_payment(new_principal, annual_rate, remaining_months).monthly_payment or 0.0
            new_interest = max(0.0, new_payment * remaining_months - new_principal)
        return PrepaymentResult(
            paid_months=paid,
            remaining_principal=_round2(balance),
            prepayment_amount=_round2(amount),
            penalty=_round2(penalty),
            mode=mode,
            new_monthly_payment=_round2(new_payment),
            remaining_months=remaining_months,
            gross_interest_saved=_round2(original_interest - new_interest),
            net_interest_saved=_round2(original_interest - new_interest - penalty),
            warnings=warnings,
        )

    # Shorten term: keep the original payment, simulate the final period exactly.
    original_balance = balance
    if new_principal <= 0:
        return PrepaymentResult(
            paid_months=paid,
            remaining_principal=_round2(original_balance),
            prepayment_amount=_round2(amount),
            penalty=_round2(penalty),
            mode=mode,
            remaining_months=0,
            gross_interest_saved=_round2(original_interest),
            net_interest_saved=_round2(original_interest - penalty),
            warnings=warnings,
        )
    if method == LoanMethod.EQUAL_PAYMENT:
        payment = equal_payment(principal, annual_rate, months).monthly_payment or 0.0
    else:
        payment = principal / months + new_principal * rate
    if rate == 0:
        shortened = _ceil(new_principal / payment) if payment > 0 else remaining_months
        new_interest = 0.0
        final_payment = max(0.0, new_principal - payment * (shortened - 1))
    else:
        denominator = payment - new_principal * rate
        if denominator <= 0:
            shortened = remaining_months
            final_payment = 0.0
            new_interest = _remaining_interest(principal, annual_rate, months, paid, method)
        else:
            shortened = _ceil(math.log(payment / denominator) / math.log(1 + rate))
            sim_balance = new_principal
            new_interest = 0.0
            for _ in range(max(0, shortened - 1)):
                interest = sim_balance * rate
                new_interest += interest
                sim_balance = max(0.0, sim_balance - (payment - interest))
            final_interest = sim_balance * rate
            final_payment = sim_balance + final_interest
            new_interest += final_interest
    return PrepaymentResult(
        paid_months=paid,
        remaining_principal=_round2(original_balance),
        prepayment_amount=_round2(amount),
        penalty=_round2(penalty),
        mode=mode,
        new_monthly_payment=_round2(payment),
        remaining_months=shortened,
        final_payment=_round2(final_payment),
        gross_interest_saved=_round2(original_interest - new_interest),
        net_interest_saved=_round2(original_interest - new_interest - penalty),
        warnings=warnings,
    )


def irr_effective_annual(payment: float, months: int, net_proceeds: float) -> float | None:
    if payment <= 0 or months <= 0 or net_proceeds <= 0:
        return None

    def present_value(monthly_rate: float) -> float:
        if monthly_rate == 0:
            return payment * months
        return payment * (1 - (1 + monthly_rate) ** -months) / monthly_rate

    if present_value(0) <= net_proceeds:
        return 0.0
    low, high = 0.0, 1.0
    for _ in range(200):
        middle = (low + high) / 2
        if present_value(middle) > net_proceeds:
            low = middle
        else:
            high = middle
    monthly = (low + high) / 2
    return (1 + monthly) ** 12 - 1


# ---------------------------------------------------------------------------
# F4.3 life events
# ---------------------------------------------------------------------------


def resolve_city(city_tier: CityTier, city_name: str | None) -> tuple[CityTier, float]:
    if city_name:
        if any(name in city_name for name in ("北京", "上海", "深圳", "广州", "魔都", "一线")):
            return CityTier.TIER1, CITY_COEFFICIENTS[CityTier.TIER1]
        if any(name in city_name for name in ("地级市", "县城", "城镇")):
            return CityTier.URBAN, CITY_COEFFICIENTS[CityTier.URBAN]
        if "全国" in city_name:
            return CityTier.NATIONAL, CITY_COEFFICIENTS[CityTier.NATIONAL]
    return city_tier, CITY_COEFFICIENTS[city_tier]


def _target_end_age(state: LifeEventState) -> int:
    if state.target == LifeTarget.THROUGH_AGE:
        return (state.target_age if state.target_age is not None else 18) - 1
    if state.target == LifeTarget.THROUGH_COLLEGE:
        return 17
    if state.target == LifeTarget.THROUGH_UNDERGRAD:
        return 21
    if state.target in (LifeTarget.THROUGH_MASTER, LifeTarget.HIGHER_EDUCATION):
        return 24
    if state.target == LifeTarget.MONTHLY_AVG:
        return 17
    if state.target == LifeTarget.STAGE_MONTHLY and state.stage_label:
        for stage in STAGES:
            if stage["key"] == state.stage_label:
                return int(stage["end_age"])
    return 24


def _include_stage(state: LifeEventState, stage: dict[str, object]) -> bool:
    key = str(stage["key"])
    if state.target == LifeTarget.HIGHER_EDUCATION:
        return key in ("bachelor", "master")
    if state.target in (LifeTarget.THROUGH_COLLEGE, LifeTarget.MONTHLY_AVG):
        return key in ("pregnancy", "0-2", "3-5", "6-14", "15-17")
    if state.target == LifeTarget.STAGE_MONTHLY:
        return key == state.stage_label
    if key == "pregnancy":
        return state.current_child_age is None and state.target not in (
            LifeTarget.MONTHLY_AVG,
            LifeTarget.STAGE_MONTHLY,
            LifeTarget.HIGHER_EDUCATION,
        )
    if state.overseas_stage:
        order = [item["key"] for item in STAGES]
        overseas_index = order.index(state.overseas_stage) if state.overseas_stage in order else None
        if overseas_index is not None and order.index(key) >= overseas_index:
            return False
    return True


def stage_rows(state: LifeEventState) -> list[LifeStageCost]:
    coefficient = resolve_city(state.city_tier, state.city_name)[1]
    target_end = _target_end_age(state)
    rows: list[LifeStageCost] = []
    for stage in STAGES:
        if not _include_stage(state, stage):
            continue
        start = int(stage["start_age"])
        end = int(stage["end_age"])
        if state.current_child_age is not None:
            start = max(start, state.current_child_age)
        end = min(end, target_end)
        years = max(0, end - start + 1)
        if years == 0:
            continue
        stage_years = float(stage["years"])
        present = float(stage["cost_wan"]) * 10000 * coefficient * years / stage_years
        rows.append(
            LifeStageCost(
                key=str(stage["key"]),
                label=str(stage["label"]),
                start_age=start,
                end_age=end,
                years_counted=years,
                stage_years=stage_years,
                present_cost=_round2(present),
                nominal_cost=0.0,
            )
        )
    for cost in state.manual_costs:
        rows.append(
            LifeStageCost(
                key="manual",
                label=cost.label,
                start_age=state.current_child_age or 0,
                end_age=state.current_child_age or 0,
                years_counted=cost.years,
                stage_years=cost.years,
                present_cost=_round2(cost.amount_per_year * cost.years),
                nominal_cost=_round2(cost.amount_per_year * cost.years),
            )
        )
    return rows


def _nominal_for_rows(
    state: LifeEventState,
    rows: list[LifeStageCost],
) -> tuple[float, list[AnnualCashFlow]]:
    inflation = state.inflation_rate if state.inflation_rate is not None else DEFAULT_INFLATION_RATE
    total = 0.0
    yearly: dict[int, list[float]] = {}
    for row in rows:
        if row.key == "manual":
            row.nominal_cost = row.present_cost
            total += row.present_cost
            yearly.setdefault(0, [0.0, 0.0])
            yearly[0][0] += row.present_cost
            yearly[0][1] += row.present_cost
            continue
        if row.key == "pregnancy":
            row.nominal_cost = row.present_cost
            total += row.present_cost
            yearly.setdefault(0, [0.0, 0.0])
            yearly[0][0] += row.present_cost
            yearly[0][1] += row.present_cost
            continue
        months = max(1, round(row.years_counted * 12))
        monthly_present = row.present_cost / months
        start_offset = 0 if state.current_child_age is not None else row.start_age * 12
        nominal = 0.0
        for month in range(months):
            offset = start_offset + month
            factor = (1 + inflation) ** (offset / 12)
            nominal += monthly_present * factor
            year_index = offset // 12
            bucket = yearly.setdefault(year_index, [0.0, 0.0])
            bucket[0] += monthly_present
            bucket[1] += monthly_present * factor
        total += nominal
        row.nominal_cost = _round2(nominal)
    flows = [
        AnnualCashFlow(
            year_index=year_index,
            age_start=float(year_index),
            age_end=float(year_index + 1),
            present_cost=_round2(present),
            nominal_cost=_round2(nominal),
        )
        for year_index, (present, nominal) in sorted(yearly.items())
    ]
    return total, flows


def build_life_event_result(
    state: LifeEventState,
    *,
    prep_years: int | None = None,
) -> LifeEventResult:
    city_tier, coefficient = resolve_city(state.city_tier, state.city_name)
    rows = stage_rows(state)
    present_total = sum(row.present_cost for row in rows)
    nominal_total, flows = _nominal_for_rows(state, rows)
    baseline_state = state.model_copy(update={"inflation_rate": DEFAULT_INFLATION_RATE})
    baseline_rows = stage_rows(baseline_state)
    baseline_nominal, _ = _nominal_for_rows(baseline_state, baseline_rows)
    monthly_average = None
    if state.target == LifeTarget.STAGE_MONTHLY and state.stage_label:
        stage_total = sum(row.present_cost for row in rows if row.key == state.stage_label)
        stage_row = next((row for row in rows if row.key == state.stage_label), None)
        if stage_row is not None and stage_row.years_counted > 0:
            monthly_average = stage_total / (stage_row.years_counted * 12)
    else:
        childhood = sum(
            row.present_cost
            for row in rows
            if row.key in ("pregnancy", "0-2", "3-5", "6-14", "15-17")
        )
        childhood_years = sum(
            row.years_counted for row in rows if row.key in ("0-2", "3-5", "6-14", "15-17")
        )
        if childhood_years > 0:
            monthly_average = childhood / (childhood_years * 12)

    second_present = None
    second_nominal = None
    if state.child_count == 2:
        second_present = present_total * SECOND_CHILD_FACTOR
        second_nominal = nominal_total * SECOND_CHILD_FACTOR

    education_target = None
    if prep_years is not None and state.target in (
        LifeTarget.HIGHER_EDUCATION,
        LifeTarget.THROUGH_UNDERGRAD,
        LifeTarget.THROUGH_MASTER,
    ):
        education_present = sum(
            row.present_cost for row in rows if row.key in ("bachelor", "master")
        )
        education_present += sum(
            row.present_cost for row in rows if row.key == "manual"
        )
        education_target = education_present * (1 + state.inflation_rate) ** prep_years

    assumptions = [
        f"城市系数：{city_tier.value} × {coefficient:.2f}。",
        f"通胀假设：{state.inflation_rate * 100:.1f}%（现价按 2024 年价格）。",
        "结果为参考区间，实际会因城市、教育选择和消费习惯差异较大。",
    ]
    if state.current_child_age is not None:
        assumptions.append("已发生的阶段不计入，只测算当前年龄之后的剩余阶段。")
    if state.child_count == 2:
        assumptions.append("二孩按一孩对应口径成本的 71.5% 估算。")
    if state.child_count >= 3:
        assumptions.append("三孩没有可靠基准，未套用 71.5%，请提供年度成本假设。")

    return LifeEventResult(
        event=state.event or LifeEvent.CHILD,
        city_tier=city_tier,
        city_coefficient=coefficient,
        inflation_rate=state.inflation_rate,
        present_total=_round2(present_total),
        nominal_total=_round2(nominal_total),
        nominal_total_2_5pct=_round2(baseline_nominal),
        stages=rows,
        annual_cashflow=flows,
        monthly_average_0_17=_round2(monthly_average) if monthly_average is not None else None,
        second_child_additional_present=_round2(second_present)
        if second_present is not None
        else None,
        second_child_additional_nominal=_round2(second_nominal)
        if second_nominal is not None
        else None,
        education_target_future_value=_round2(education_target)
        if education_target is not None
        else None,
        manual_costs_total=_round2(sum(cost.amount_per_year * cost.years for cost in state.manual_costs)),
        unsupported_events=state.unsupported_events,
        source=LIFE_SOURCE,
        assumptions=assumptions,
    )


# ---------------------------------------------------------------------------
# Charts and presentation helpers
# ---------------------------------------------------------------------------


def savings_chart(result: SavingsResult) -> ChartSpec | None:
    series: list[ChartSeries] = []
    for tier in result.tiers:
        if tier.months is None or tier.monthly_deposit is None:
            continue
        points: list[ChartPoint] = []
        for month in range(0, tier.months + 1, max(1, tier.months // 12 or 1)):
            points.append(
                ChartPoint(
                    x=month,
                    y=_round2(
                        solve_future_value(tier.monthly_deposit, month, tier.annual_rate, result.existing_savings)
                    ),
                )
            )
        series.append(ChartSeries(name=f"{tier.annual_rate * 100:.1f}%", points=points))
    if not series:
        return None
    return ChartSpec(
        type="line",
        title="储蓄账户余额曲线",
        x_label="月",
        y_label="元",
        unit="元",
        series=series,
    )


def loan_chart(result: LoanResult) -> ChartSpec | None:
    points = [
        ChartPoint(x=method.method.value, y=method.total_interest)
        for method in result.methods.values()
    ]
    if not points:
        return None
    return ChartSpec(
        type="bar",
        title="不同还款方式的总利息对比",
        x_label="还款方式",
        y_label="元",
        unit="元",
        series=[ChartSeries(name="总利息", points=points)],
    )


def life_chart(result: LifeEventResult) -> ChartSpec | None:
    points = [
        ChartPoint(x=stage.label, y=round(stage.present_cost / 10000, 2))
        for stage in result.stages
        if stage.present_cost > 0
    ]
    if not points:
        return None
    return ChartSpec(
        type="bar",
        title="分阶段养育成本（现价）",
        x_label="阶段",
        y_label="万元",
        unit="万元",
        series=[ChartSeries(name="现价", points=points)],
    )


def build_charts(data: PlanningData) -> list[ChartSpec]:
    charts: list[ChartSpec] = []
    if data.savings is not None:
        chart = savings_chart(data.savings)
        if chart is not None:
            charts.append(chart)
    if data.loan is not None:
        chart = loan_chart(data.loan)
        if chart is not None:
            charts.append(chart)
    if data.life_event is not None:
        chart = life_chart(data.life_event)
        if chart is not None:
            charts.append(chart)
    return charts


def display_number(value: float, unit: str) -> str:
    if unit == "percent":
        return f"{value:.2f}%"
    if unit == "months":
        return f"{value:.0f} 个月"
    if unit == "wan":
        return f"{value:.1f} 万"
    if unit == "元":
        return f"{value:.2f}"
    return f"{value:g}"
