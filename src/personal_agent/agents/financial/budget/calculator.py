"""F3 budget arithmetic. Money is handled in integer cents so groups add up to income exactly."""

from __future__ import annotations

from datetime import date

from personal_agent.agents.financial.budget.models import (
    HOUSING_KINDS,
    REPAYMENT_KINDS,
    Budget,
    BudgetGroup,
    BudgetInputs,
    BudgetLine,
    GroupDiff,
    HistoryBasis,
    Method,
)
from personal_agent.agents.financial.ledger.dates import month_range
from personal_agent.agents.financial.ledger.models import Ledger
from personal_agent.agents.financial.ledger.stats import summarize

UNIT = 1000  # sub-items are rounded to 10 yuan (in cents)
NEEDS_PCT, SAVINGS_PCT = 50, 20
LIVING_FLOOR_PCT = 15  # non-fixed essentials kept on top of fixed spending (engineering rule)
REPAYMENT_ALERT_PCT = 40
HOUSING_SHARE_PCT = 50  # housing share of needs when the user gave no rent / mortgage
NEEDS_SPLIT = (("餐饮", 60.0), ("交通", 20.0), ("日用通讯", 20.0))
WANTS_SPLIT = (("购物", 40.0), ("娱乐社交", 100 / 3), ("学习提升", 50 / 3), ("其他", 10.0))
DISCRETIONARY = ("购物", "娱乐")
GROUP_LABELS = {"needs": "必要开支", "wants": "弹性开支", "savings": "储蓄", "disposable": "其余可支配"}


def to_cents(yuan: float) -> int:
    return round(yuan * 100)


def to_yuan(cents: int) -> float:
    return cents / 100


def _percent(part: int, total: int) -> float:
    return round(part / total * 100, 2) if total else 0.0


def _round_unit(cents: float) -> int:
    return int(cents / UNIT + 0.5) * UNIT


def split(total: int, weights: list[float]) -> list[int]:
    """Weighted split rounded to 10 yuan; the last part takes the remainder."""
    if total <= 0:
        return [0 for _ in weights]
    scale = sum(weights)
    parts = [_round_unit(total * w / scale) for w in weights[:-1]]
    if sum(parts) > total:
        parts = [int(total * w / scale) // UNIT * UNIT for w in weights[:-1]]
    return [*parts, total - sum(parts)]


def _lines(pairs) -> list[BudgetLine]:
    return [BudgetLine(label=label, amount=to_yuan(cents)) for label, cents in pairs if cents > 0]


def _group(key: str, cents: int, income: int, items: list[BudgetLine]) -> BudgetGroup:
    return BudgetGroup(key=key, label=GROUP_LABELS[key], amount=to_yuan(cents), percent=_percent(cents, income), items=items)


def fixed_cents(inputs: BudgetInputs) -> int:
    return to_cents(inputs.fixed_total) if inputs.fixed_total is not None else sum(to_cents(i.amount) for i in inputs.fixed_items)


def fixed_pairs(inputs: BudgetInputs) -> list[tuple[str, int]]:
    pairs = [(item.label, to_cents(item.amount)) for item in inputs.fixed_items]
    remainder = fixed_cents(inputs) - sum(value for _, value in pairs)
    if remainder > 0:
        pairs.append(("固定支出（未拆分部分）", remainder))
    return pairs


def _needs_items(needs: int, inputs: BudgetInputs) -> list[BudgetLine]:
    pairs = fixed_pairs(inputs)
    rest = needs - fixed_cents(inputs)
    if inputs.fixed_total is None and not any(item.kind in HOUSING_KINDS for item in inputs.fixed_items) and rest > 0:
        housing = min(_round_unit(needs * HOUSING_SHARE_PCT / 100), rest)
        pairs.append(("住房", housing))
        rest -= housing
    if rest > 0:
        pairs += zip([n for n, _ in NEEDS_SPLIT], split(rest, [w for _, w in NEEDS_SPLIT]), strict=True)
    return _lines(pairs)


def _wants_items(wants: int) -> list[BudgetLine]:
    return _lines(zip([n for n, _ in WANTS_SPLIT], split(wants, [w for _, w in WANTS_SPLIT]), strict=True))


def _savings_goal(inputs: BudgetInputs, income: int) -> int | None:
    if inputs.savings_amount is not None:
        return to_cents(inputs.savings_amount)
    if inputs.savings_percent is not None:
        return round(income * inputs.savings_percent / 100)
    return None


def _apply_investment(inputs: BudgetInputs, savings: int, wants: int, warnings: list[str]) -> tuple[int, int, list[BudgetLine]]:
    """High-risk investing and earmarked goals come out of savings, then wants; never out of needs."""
    if inputs.investment_amount is None:
        return _apply_goals(inputs, savings, wants, warnings, [])
    invest = to_cents(inputs.investment_amount)
    if invest > savings + wants:
        invest = savings + wants
        warnings.append(f"投资金额超过储蓄加弹性开支的空间，最多只能安排 {to_yuan(invest):.2f} 元，不能占用必要开支。")
    if invest > savings:
        warnings.append(
            f"投资 {to_yuan(invest):.2f} 元超过原储蓄额 {to_yuan(savings):.2f} 元，差额从弹性开支里扣，必要开支不动。"
        )
        wants -= invest - savings
        savings = invest
    return _apply_goals(inputs, savings, wants, warnings, [("投资（高风险资产）", invest)])


def _apply_goals(inputs: BudgetInputs, savings: int, wants: int, warnings: list[str],
                 carved: list[tuple[str, int]]) -> tuple[int, int, list[BudgetLine]]:
    used = sum(amount for _, amount in carved)
    for goal in inputs.savings_goals:
        amount = min(to_cents(goal.amount), savings + wants - used)
        if amount <= 0:
            warnings.append(f"{goal.label} {goal.amount:.2f} 元放不进预算：储蓄和弹性开支都已用完。")
            continue
        if amount < to_cents(goal.amount):
            warnings.append(f"{goal.label}只能安排 {to_yuan(amount):.2f} 元，不足每月 {goal.amount:.2f} 元。")
        if used + amount > savings:
            warnings.append(f"{goal.label}超出原储蓄额，差额 {to_yuan(used + amount - savings):.2f} 元从弹性开支里扣，必要开支不动。")
            wants -= used + amount - savings
            savings = used + amount
        carved.append((goal.label, amount))
        used += amount
    rest = "其余储蓄" if inputs.savings_goals and carved else "储蓄"
    return savings, wants, _lines([*carved, (rest, savings - used)])


def _deficit_budget(inputs: BudgetInputs, method: Method, income: int, fixed: int) -> Budget:
    return Budget(
        method=method,
        income=to_yuan(income),
        fixed_total=to_yuan(fixed),
        deficit=to_yuan(fixed - income),
        warnings=[
            (
                f"固定支出 {to_yuan(fixed):.2f} 元超过收入 {to_yuan(income):.2f} 元，"
                f"每月缺口 {to_yuan(fixed - income):.2f} 元，入不敷出，无法生成收支平衡的预算，也不会列出负数的预算项。"
            )
        ],
    )


def _repayment_warning(inputs: BudgetInputs, income: int, warnings: list[str]) -> None:
    repayment = sum(to_cents(i.amount) for i in inputs.fixed_items if i.kind in REPAYMENT_KINDS)
    if repayment and _percent(repayment, income) > REPAYMENT_ALERT_PCT:
        warnings.append(
            f"固定还款 {to_yuan(repayment):.2f} 元，占收入 {_percent(repayment, income):.2f}%，"
            f"超过 {REPAYMENT_ALERT_PCT}% 的健康线，建议控制新增负债。"
        )


def rule_budget(inputs: BudgetInputs, income: int) -> Budget:
    fixed = fixed_cents(inputs)
    if fixed > income:
        return _deficit_budget(inputs, Method.RULE, income, fixed)
    warnings: list[str] = []
    target_needs = max(round(income * NEEDS_PCT / 100), fixed + round(income * LIVING_FLOOR_PCT / 100))
    goal = _savings_goal(inputs, income)
    if goal is not None:
        savings = min(goal, income - fixed)
        needs = min(target_needs, income - savings)
        if savings < goal:
            warnings.append(f"扣除固定支出后最多只能存 {to_yuan(savings):.2f} 元，达不到 {to_yuan(goal):.2f} 元的目标。")
    else:
        needs = min(target_needs, income)
        savings = min(round(income * SAVINGS_PCT / 100), income - needs)
    wants = income - needs - savings
    savings, wants, savings_items = _apply_investment(inputs, savings, wants, warnings)

    if fixed == income:
        warnings.append("固定支出正好等于收入，这是零结余状态，没有任何储蓄和应急能力，建议先做一次财务健康诊断。")
    elif needs > income * NEEDS_PCT / 100:
        warnings.append(
            f"固定支出 {to_yuan(fixed):.2f} 元（占收入 {_percent(fixed, income):.2f}%）加上基本生活开销，"
            f"必要开支 {to_yuan(needs):.2f} 元占收入 {_percent(needs, income):.2f}%，超过 50%；"
            f"弹性开支相应下调到 {_percent(wants, income):.2f}%。"
        )
    if goal is not None and needs < target_needs:
        warnings.append(
            f"必要开支只剩 {to_yuan(needs):.2f} 元（占收入 {_percent(needs, income):.2f}%），可能难以覆盖基本生活，"
            "建议考虑下调储蓄目标。"
        )
    if savings > income * SAVINGS_PCT / 100 and inputs.investment_amount is None:
        warnings.append(f"储蓄占收入 {_percent(savings, income):.2f}%，高于 20% 的标准，执行难度较高。")
    if goal is None and fixed < income and savings < round(income * SAVINGS_PCT / 100):
        warnings.append(
            f"储蓄只剩 {to_yuan(savings):.2f} 元（占收入 {_percent(savings, income):.2f}%），收支压力大，"
            "建议先做一次财务健康诊断。"
        )
    _repayment_warning(inputs, income, warnings)
    return Budget(
        method=Method.RULE,
        income=to_yuan(income),
        fixed_total=to_yuan(fixed),
        groups=[
            _group("needs", needs, income, _needs_items(needs, inputs)),
            _group("wants", wants, income, _wants_items(wants)),
            _group("savings", savings, income, savings_items),
        ],
        warnings=warnings,
    )


def pay_first_budget(inputs: BudgetInputs, income: int) -> Budget:
    goal = _savings_goal(inputs, income)
    savings = min(goal if goal is not None else round(income * SAVINGS_PCT / 100), income)
    disposable = income - savings
    fixed = fixed_cents(inputs)
    warnings: list[str] = []
    half = round(income * NEEDS_PCT / 100)
    if disposable < half:
        warnings.append(
            f"其余可支配仅 {to_yuan(disposable):.2f} 元，低于按 50/30/20 参考的必要开支线 {to_yuan(half):.2f} 元，"
            "房租、吃饭、交通可能不够用；比例保持你的设定，请确认是否坚持或下调。"
        )
    if fixed > disposable:
        warnings.append(f"固定支出 {to_yuan(fixed):.2f} 元已超过可支配的 {to_yuan(disposable):.2f} 元。")
    pairs = fixed_pairs(inputs) if fixed <= disposable else []
    rest = disposable - sum(c for _, c in pairs)
    pairs.append(("日常开销（餐饮、交通、购物、娱乐等）", rest))
    _repayment_warning(inputs, income, warnings)
    return Budget(
        method=Method.PAY_FIRST,
        income=to_yuan(income),
        fixed_total=to_yuan(fixed),
        groups=[
            _group("savings", savings, income, _lines([("储蓄（发薪当天先转走）", savings)])),
            _group("disposable", disposable, income, _lines(pairs)),
        ],
        warnings=warnings,
    )


def history_month(ledger: Ledger) -> tuple[date, date] | None:
    latest = max((e.date for e in ledger.entries), default=None)
    return month_range(latest) if latest else None


def history_income(ledger: Ledger, today: date) -> float | None:
    window = history_month(ledger)
    if window is None:
        return None
    stats = summarize(ledger, window[0], window[1], "", today=today)
    return stats.income or None


def history_budget(inputs: BudgetInputs, income: int, ledger: Ledger, today: date) -> Budget:
    start, end = history_month(ledger)
    stats = summarize(ledger, start, end, "", today=today)
    original = {c.category: to_cents(c.amount) for c in stats.expense_by_category}
    base = dict(original)
    for category, amount in inputs.category_overrides.items():
        base[category] = to_cents(amount)
    spending = sum(base.values())
    surplus = income - spending
    goal = _savings_goal(inputs, income)
    target = goal if goal is not None else round(income * SAVINGS_PCT / 100)
    discretionary = sorted(((c, base[c]) for c in DISCRETIONARY if base.get(c)), key=lambda p: p[1], reverse=True)
    warnings: list[str] = []
    cuts: dict[str, int] = {}
    if surplus < target and discretionary:
        need = target - surplus
        pool = sum(a for _, a in discretionary)
        cut = min(need, pool)
        others = [_round_unit(cut * a / pool) for _, a in discretionary[1:]]
        cuts = dict(zip([c for c, _ in discretionary], [cut - sum(others), *others], strict=True))
        if cut < need:
            warnings.append("购物、娱乐全部压缩后仍达不到储蓄目标，需要进一步调整其他开支或增加收入。")
    savings = surplus + sum(cuts.values())
    history = HistoryBasis(
        month=f"{start.year}-{start.month:02d}",
        income=to_yuan(income),
        spending=to_yuan(spending),
        surplus=to_yuan(surplus),
        surplus_percent=_percent(surplus, income),
        categories=_lines(original.items()),
        compressible=[c for c, _ in discretionary],
    )
    if savings < 0:
        budget = _deficit_budget(inputs, Method.HISTORY, income, spending - sum(cuts.values()))
        return budget.model_copy(update={"history": history})
    if cuts:
        warnings.insert(
            0,
            f"历史结余 {to_yuan(surplus):.2f} 元，结余率 {_percent(surplus, income):.2f}%，低于目标 {to_yuan(target):.2f} 元；"
            f"需要从弹性类压缩 {to_yuan(sum(cuts.values())):.2f} 元。",
        )
    needs_items = [
        BudgetLine(label=c, amount=to_yuan(a)) for c, a in base.items() if c not in DISCRETIONARY and a > 0
    ]
    wants_items = [
        BudgetLine(label=c, amount=to_yuan(base[c] - cuts.get(c, 0)), reference=to_yuan(base[c]) if c in cuts else None)
        for c, _ in discretionary
    ]
    needs = sum(to_cents(i.amount) for i in needs_items)
    wants = sum(to_cents(i.amount) for i in wants_items)
    return Budget(
        method=Method.HISTORY,
        income=to_yuan(income),
        groups=[
            _group("needs", needs, income, needs_items),
            _group("wants", wants, income, wants_items),
            _group("savings", savings, income, _lines([("储蓄", savings)])),
        ],
        warnings=warnings,
        history=history,
    )


def diff_groups(previous: Budget, current: Budget) -> list[GroupDiff]:
    diffs: list[GroupDiff] = []
    for group in current.groups:
        before = previous.group(group.key)
        if before is None or before.amount == group.amount:
            continue
        diffs.append(
            GroupDiff(
                key=group.key,
                label=group.label,
                previous=before.amount,
                current=group.amount,
                diff=round(group.amount - before.amount, 2),
            )
        )
    return diffs
