"""F7 turn planning: resolve instruments, metrics, period and safety from the model's extraction."""

from __future__ import annotations

from dataclasses import dataclass, field

from personal_agent.agents.financial.market.catalog import catalog, expand_group, representative
from personal_agent.agents.financial.market.models import (
    HISTORY_METRICS,
    PERIOD_METRICS,
    ExtractionResult,
    Instrument,
    Intent,
    MarketState,
    Metric,
    PeriodKind,
    PeriodSpec,
    ProductStatus,
    SafetyLevel,
    Unsupported,
    ValuationMetric,
)

MARKET_LABEL = "市场范围（哪个国家 / 地区或哪个指数）"
PERIOD_LABEL = "时间区间（如近 3 个月、今年以来、近一年）"
QUESTIONS = {
    MARKET_LABEL: "想看哪个市场或指数？例如 A 股、美股、港股、日经 225，或者全球主要股指。",
    PERIOD_LABEL: "想看哪段时间？例如近 1 个月、近半年、今年以来或近一年。",
}
OTHER_MARKETS = "除 A 股以外的其他市场（港股、美股、日本、欧洲等）"
_STANDALONE_FLAGS = {"advice", "prediction", "execute", "estimate", "threshold_rule"}


@dataclass
class TurnPlan:
    status: ProductStatus
    safety_level: SafetyLevel
    metrics: list[Metric]
    history: list[Instrument]
    valuation: list[Instrument]
    period: PeriodSpec
    sort: str
    valuation_metric: ValuationMetric
    flags: list[str]
    state: MarketState
    unsupported: list[Unsupported] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    questions: list[str] = field(default_factory=list)
    handoff: str | None = None


def _resolve(ex: ExtractionResult, prior: MarketState) -> tuple[list[Instrument], list[str], list[Unsupported], bool]:
    library = catalog()
    picked: list[Instrument] = [library[i] for i in ex.instruments if i in library]
    notes: list[str] = []
    unsupported = [Unsupported(name=name, reason="not_covered") for name in dict.fromkeys(ex.unsupported)]
    for country in ex.countries:
        inst = representative(country)
        if inst is None:
            unsupported.append(Unsupported(name=country, reason="not_covered"))
            continue
        picked.append(inst)
        notes.append(f"以{inst.name} 作为{country}代表指数。")
    grouped = False
    for group in ex.groups:
        members = expand_group(group)
        grouped = grouped or bool(members)
        picked += members
    inherited = [library[i] for i in prior.instruments if i in library]
    if ex.instrument_mode == "add":
        picked = inherited + picked
    elif not picked and not unsupported:
        picked = inherited
    unique = list({inst.id: inst for inst in picked}.values())
    return unique, notes, unsupported, grouped


def plan_turn(prior: MarketState, ex: ExtractionResult) -> TurnPlan:
    flags = list(ex.flags)
    if "execute" in flags:
        safety, status = SafetyLevel.L3, ProductStatus.SAFETY_CONFIRM
    elif {"advice", "prediction"} & set(flags):
        safety, status = SafetyLevel.L2, ProductStatus.SUCCESS
    else:
        safety, status = SafetyLevel.L0, ProductStatus.SUCCESS

    instruments, notes, unsupported, grouped = _resolve(ex, prior)
    metrics = list(dict.fromkeys(ex.metrics)) or (list(prior.metrics) if ex.intent == Intent.QUERY else [])
    if Metric.RECOVERY in metrics and Metric.MAX_DRAWDOWN not in metrics:
        metrics.insert(metrics.index(Metric.RECOVERY), Metric.MAX_DRAWDOWN)
    period = ex.period if ex.period.kind != PeriodKind.NONE else prior.period
    state = MarketState(
        metrics=metrics,
        instruments=[i.id for i in instruments],
        period=period,
        sort=ex.sort,
        valuation_metric=ex.valuation_metric,
        cache_as_of=prior.cache_as_of,
        turns=prior.turns + 1,
    )
    plan = TurnPlan(
        status=status,
        safety_level=safety,
        metrics=metrics,
        history=[],
        valuation=[],
        period=period,
        sort=ex.sort,
        valuation_metric=ex.valuation_metric,
        flags=flags,
        state=state,
        unsupported=unsupported,
        notes=notes,
        handoff="F5" if {"advice", "prediction", "execute"} & set(flags) else None,
    )
    if status == ProductStatus.SAFETY_CONFIRM:
        return plan

    standalone = bool(_STANDALONE_FLAGS & set(flags)) or bool(unsupported)
    if not metrics and not standalone:
        plan.missing = [PERIOD_LABEL] if instruments else [MARKET_LABEL, PERIOD_LABEL]
    elif metrics:
        if not instruments and not unsupported:
            plan.missing.append(MARKET_LABEL)
        if any(m in PERIOD_METRICS for m in metrics) and period.kind == PeriodKind.NONE:
            plan.missing.append(PERIOD_LABEL)
    if plan.missing:
        plan.status = ProductStatus.NEED_INFO
        plan.questions = [QUESTIONS[m] for m in plan.missing]
        return plan

    if any(m in HISTORY_METRICS for m in metrics):
        plan.history = instruments
    if Metric.VALUATION in metrics:
        if grouped:
            plan.valuation = [i for i in catalog().values() if i.valuation]
            plan.unsupported.append(Unsupported(name=OTHER_MARKETS, reason="no_valuation"))
        else:
            plan.valuation = [i for i in instruments if i.valuation]
            seen = {u.name for u in plan.unsupported}
            for inst in instruments:
                if inst.valuation:
                    continue
                name = inst.name if inst.country == "中国内地" else f"{inst.country}市场"
                if name not in seen:
                    seen.add(name)
                    plan.unsupported.append(Unsupported(name=name, reason="no_valuation"))
    return plan
