"""Deterministic F2 metric calculations and rating bands."""

from personal_agent.agents.financial.diagnosis.models import (
    ChartAxis,
    ChartSpec,
    FinancialState,
    Metric,
    Rating,
)

PRIMARY_METRICS = (
    ("savings_rate", "储蓄率", "percent"),
    ("debt_to_income", "负债收入比", "percent"),
    ("emergency_months", "应急金覆盖", "months"),
    ("debt_to_asset", "资产负债率", "percent"),
)

SAVINGS_HEALTHY = 20.0
DTI_HEALTHY = 40.0
DTI_RISK = 50.0
EMERGENCY_HEALTHY = 6.0
EMERGENCY_WATCH = 3.0
DTA_HEALTHY = 50.0
DTA_WATCH = 70.0


def _round1(value: float) -> float:
    return round(value, 1)


def _percent(value: float) -> str:
    return f"{value:.1f}%"


def _months(value: float) -> str:
    return f"{value:.1f} 个月"


def _savings_rating(value: float) -> Rating:
    if value >= SAVINGS_HEALTHY:
        return Rating.HEALTHY
    if value >= 0:
        return Rating.WATCH
    return Rating.RISK


def _dti_rating(value: float) -> Rating:
    if value <= DTI_HEALTHY:
        return Rating.HEALTHY
    if value < DTI_RISK:
        return Rating.WATCH
    return Rating.RISK


def _emergency_rating(value: float) -> Rating:
    if value >= EMERGENCY_HEALTHY:
        return Rating.HEALTHY
    if value >= EMERGENCY_WATCH:
        return Rating.WATCH
    return Rating.RISK


def _dta_rating(value: float) -> Rating:
    if value <= DTA_HEALTHY:
        return Rating.HEALTHY
    if value <= DTA_WATCH:
        return Rating.WATCH
    return Rating.RISK


def income_basis(state: FinancialState) -> str | None:
    if state.monthly_income is not None:
        return "monthly"
    if state.monthly_income_min is not None and state.monthly_income_max is not None:
        return "range"
    if state.annual_income is not None:
        if state.year_end_bonus is not None:
            return "annual_plus_bonus"
        return "annual"
    return None


def rating_income(state: FinancialState) -> float | None:
    """Income used for rating; a range is rated at its lower bound."""
    if state.monthly_income is not None:
        return state.monthly_income
    if state.monthly_income_min is not None:
        return state.monthly_income_min
    if state.annual_income is not None:
        return state.annual_income / 12
    return None


def compute_metrics(state: FinancialState) -> dict[str, Metric]:
    metrics: dict[str, Metric] = {}
    income = rating_income(state)
    expense = state.monthly_expense
    basis = income_basis(state)

    if income is not None and expense is not None:
        if income > 0:
            raw_rate = (income - expense) / income * 100
            rate = _round1(raw_rate)
            value_range = None
            if basis == "range" and state.monthly_income_max is not None:
                max_rate = _round1(
                    (state.monthly_income_max - expense) / state.monthly_income_max * 100
                )
                value_range = [rate, max_rate]
            metrics["savings_rate"] = Metric(
                key="savings_rate",
                label="储蓄率",
                value=rate,
                value_range=value_range,
                unit="percent",
                rating=_savings_rating(raw_rate),
                threshold="≥20%",
            )
            if basis == "annual_plus_bonus" and state.annual_income is not None:
                fixed_income = (state.annual_income - (state.year_end_bonus or 0)) / 12
                if fixed_income > 0:
                    raw_fixed_rate = (fixed_income - expense) / fixed_income * 100
                    fixed_rate = _round1(raw_fixed_rate)
                    metrics["savings_rate_fixed"] = Metric(
                        key="savings_rate_fixed",
                        label="储蓄率（月度固定收入口径）",
                        value=fixed_rate,
                        unit="percent",
                        rating=_savings_rating(raw_fixed_rate),
                        threshold="≥20%",
                    )
        else:
            metrics["savings_rate"] = Metric(
                key="savings_rate",
                label="储蓄率",
                unit="percent",
                rating=Rating.NA,
                threshold="≥20%",
                reason="收入为 0，储蓄率无法计算",
            )

    if income is not None and state.monthly_debt_payment is not None:
        if income > 0:
            raw_ratio = state.monthly_debt_payment / income * 100
            ratio = _round1(raw_ratio)
            metrics["debt_to_income"] = Metric(
                key="debt_to_income",
                label="负债收入比",
                value=ratio,
                unit="percent",
                rating=_dti_rating(raw_ratio),
                threshold="≤40%",
            )
        else:
            metrics["debt_to_income"] = Metric(
                key="debt_to_income",
                label="负债收入比",
                unit="percent",
                rating=Rating.NA,
                threshold="≤40%",
                reason="收入为 0，负债收入比无法计算",
            )

    if state.liquid_savings is not None and expense is not None:
        if expense > 0:
            raw_months = state.liquid_savings / expense
            months = _round1(raw_months)
            metrics["emergency_months"] = Metric(
                key="emergency_months",
                label="应急金覆盖",
                value=months,
                unit="months",
                rating=_emergency_rating(raw_months),
                threshold="≥6 个月",
            )
        else:
            metrics["emergency_months"] = Metric(
                key="emergency_months",
                label="应急金覆盖",
                unit="months",
                rating=Rating.NA,
                threshold="≥6 个月",
                reason="月支出为 0，应急金月数无法计算",
            )

    if state.total_assets is not None and state.total_debt is not None:
        if state.total_assets > 0:
            raw_ratio = state.total_debt / state.total_assets * 100
            ratio = _round1(raw_ratio)
            metrics["debt_to_asset"] = Metric(
                key="debt_to_asset",
                label="资产负债率",
                value=ratio,
                unit="percent",
                rating=_dta_rating(raw_ratio),
                threshold="≤50%",
            )
        else:
            metrics["debt_to_asset"] = Metric(
                key="debt_to_asset",
                label="资产负债率",
                unit="percent",
                rating=Rating.NA,
                threshold="≤50%",
                reason="总资产为 0，资产负债率无法计算",
            )

    return metrics


def has_computable_metric(metrics: dict[str, Metric]) -> bool:
    return any(metric.value is not None for metric in metrics.values())


def short_board(metrics: dict[str, Metric]) -> list[str]:
    ordered: list[Metric] = []
    for key, _label, _unit in PRIMARY_METRICS:
        metric = metrics.get(key)
        if metric is not None and metric.rating in (Rating.RISK, Rating.WATCH):
            ordered.append(metric)
    fixed = metrics.get("savings_rate_fixed")
    if fixed is not None and fixed.rating in (Rating.RISK, Rating.WATCH):
        ordered.append(fixed)
    ordered.sort(key=lambda m: 0 if m.rating == Rating.RISK else 1)
    return [metric.label for metric in ordered]


def build_radar_chart(metrics: dict[str, Metric]) -> ChartSpec | None:
    """A radar chart is meaningful only with at least three computed axes."""
    computed = [
        (key, label, unit)
        for key, label, unit in PRIMARY_METRICS
        if (metric := metrics.get(key)) is not None and metric.value is not None
    ]
    if len(computed) < 3:
        return None
    axes = []
    for key, label, unit in computed:
        metric = metrics[key]
        axes.append(
            ChartAxis(
                key=key,
                label=label,
                value=metric.value,
                unit=unit,
                rating=metric.rating,
            )
        )
    return ChartSpec(axes=axes)


def assumptions_for_state(state: FinancialState) -> list[str]:
    assumptions: list[str] = ["金额单位为人民币元；结果基于用户自述数据测算。"]
    if state.annual_income is not None:
        assumptions.append("年薪按 ÷12 折算为月收入（税前、未扣税）。")
    if state.year_end_bonus is not None:
        assumptions.append("年终奖单独列出，月度固定收入 = (年薪 - 年终奖) ÷ 12。")
    if state.monthly_income_min is not None:
        assumptions.append("收入按区间计算，储蓄率评级以区间下限为准。")
    if state.liquid_savings is not None:
        assumptions.append("存款按可随时动用的流动资金计算，用于应急金覆盖月数。")
    if state.total_assets is not None:
        assumptions.append("资产负债率使用总资产和总负债计算。")
    return assumptions


def notes_for_state(state: FinancialState, metrics: dict[str, Metric]) -> list[str]:
    notes: list[str] = []
    income = rating_income(state)
    if income == 0:
        notes.append("收入为 0 时，储蓄率和负债收入比标记为 N/A。")
    if state.monthly_expense == 0:
        notes.append("月支出为 0 时，应急金月数标记为 N/A。")
    if state.total_assets == 0:
        notes.append("总资产为 0 时，资产负债率标记为 N/A。")
    if state.monthly_debt_payment is None and state.total_debt is None:
        notes.append("未提及负债，负债收入比和资产负债率暂不计算。")
    if state.monthly_debt_payment == 0 and state.total_debt == 0:
        notes.append("用户明确表示无负债。")
    if "savings_rate_fixed" in metrics:
        notes.append("年薪+年终奖同时给出两种收入口径的储蓄率。")
    if state.monthly_income_min is not None:
        notes.append("收入为区间，储蓄率给出区间，评级按下限。")
    emergency = metrics.get("emergency_months")
    if emergency is not None and emergency.value is not None and emergency.rating != Rating.HEALTHY:
        target = EMERGENCY_HEALTHY * state.monthly_expense
        notes.append(
            f"应急金补足到 {EMERGENCY_HEALTHY:g} 个月需要 {EMERGENCY_HEALTHY:g} × 月支出 "
            f"{state.monthly_expense:.2f} 元 = {target:.2f} 元，现有存款 {state.liquid_savings:.2f} 元，"
            f"还差 {target - state.liquid_savings:.2f} 元。"
        )
    return notes


def display_value(metric: Metric) -> str:
    if metric.value is None:
        return "N/A"
    if metric.unit == "percent":
        return _percent(metric.value)
    return _months(metric.value)
