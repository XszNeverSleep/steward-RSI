"""F1.2 statistics: pure functions over the ledger."""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import date, timedelta

from personal_agent.agents.financial.ledger.dates import month_range
from personal_agent.agents.financial.ledger.models import (
    LARGE_EXPENSE_RATIO,
    CategoryAmount,
    CategoryDiff,
    Comparison,
    DailyAmount,
    EntryKind,
    LargeExpense,
    Ledger,
    PeriodStats,
)


def money(value: float) -> float:
    return round(value + 0.0, 2)


def shares(amounts: list[float]) -> list[float]:
    """Percent with one decimal, largest-remainder so the parts sum to exactly 100.0."""
    total = sum(amounts)
    if total <= 0:
        return [0.0 for _ in amounts]
    raw = [a / total * 1000 for a in amounts]
    floors = [math.floor(r) for r in raw]
    leftover = 1000 - sum(floors)
    order = sorted(range(len(raw)), key=lambda i: raw[i] - floors[i], reverse=True)
    for i in order[:leftover]:
        floors[i] += 1
    return [f / 10 for f in floors]


def _by_category(entries, kind: EntryKind) -> list[CategoryAmount]:
    totals: dict[str, float] = defaultdict(float)
    for entry in entries:
        if entry.kind == kind:
            totals[entry.category] += entry.amount
    items = sorted(totals.items(), key=lambda item: item[1], reverse=True)
    percents = shares([amount for _, amount in items])
    return [
        CategoryAmount(category=name, amount=money(amount), percent=pct)
        for (name, amount), pct in zip(items, percents, strict=True)
    ]


def summarize(
    ledger: Ledger,
    start: date,
    end: date,
    label: str,
    *,
    today: date,
    category: str | None = None,
    daily: bool = False,
) -> PeriodStats:
    entries = [e for e in ledger.entries if start <= e.date <= end]
    income = money(sum(e.amount for e in entries if e.kind == EntryKind.INCOME))
    expense = money(sum(e.amount for e in entries if e.kind == EntryKind.EXPENSE))
    expense_by_category = _by_category(entries, EntryKind.EXPENSE)

    month_start, month_end = month_range(end)
    month_income = sum(
        e.amount for e in ledger.entries if e.kind == EntryKind.INCOME and month_start <= e.date <= month_end
    )
    threshold = money(month_income * LARGE_EXPENSE_RATIO) if month_income > 0 else None
    large = (
        [
            LargeExpense(entry_id=e.id, category=e.category, item=e.item, amount=e.amount, date=e.date)
            for e in entries
            if e.kind == EntryKind.EXPENSE and e.amount > threshold
        ]
        if threshold is not None
        else []
    )

    days: list[DailyAmount] = []
    if daily:
        totals: dict[date, float] = defaultdict(float)
        for e in entries:
            if e.kind == EntryKind.EXPENSE:
                totals[e.date] += e.amount
        day = start
        while day <= min(end, today):
            days.append(DailyAmount(date=day, amount=money(totals[day])))
            day += timedelta(days=1)

    ledger_start = ledger.started_at
    covered_from = ledger_start if ledger_start is not None and start < ledger_start <= end else None

    category_total = category_percent = None
    if category is not None:
        category_total = money(sum(e.amount for e in entries if e.category == category))
        category_percent = round(category_total / expense * 100, 1) if expense > 0 else None

    return PeriodStats(
        label=label,
        start=start,
        end=end,
        has_data=bool(entries),
        covered_from=covered_from,
        income=income,
        expense=expense,
        balance=money(income - expense),
        income_by_category=_by_category(entries, EntryKind.INCOME),
        expense_by_category=expense_by_category,
        top3=[item.category for item in expense_by_category[:3]],
        large_threshold=threshold,
        large_expenses=large,
        daily=days,
        category=category,
        category_total=category_total,
        category_percent=category_percent,
    )


def compare(current: PeriodStats, previous: PeriodStats) -> Comparison:
    now = {c.category: c.amount for c in current.expense_by_category}
    before = {c.category: c.amount for c in previous.expense_by_category}
    order = list(now) + [name for name in before if name not in now]
    diffs = [
        CategoryDiff(
            category=name,
            current=now.get(name, 0.0),
            previous=before.get(name, 0.0),
            diff=money(now.get(name, 0.0) - before.get(name, 0.0)),
        )
        for name in order
    ]
    changed = [d for d in diffs if d.diff != 0]
    biggest = max(changed, key=lambda d: abs(d.diff)) if changed else None
    return Comparison(
        previous=previous,
        expense_diff=money(current.expense - previous.expense),
        diffs=diffs,
        biggest=biggest,
    )


def charts(stats: PeriodStats) -> list[dict]:
    result: list[dict] = []
    if stats.expense > 0 and stats.category is None:
        result.append(
            {
                "type": "pie",
                "title": f"{stats.label}支出分类占比",
                "items": [{"label": c.category, "value": c.amount, "percent": c.percent} for c in stats.expense_by_category],
            }
        )
    if stats.daily:
        result.append(
            {
                "type": "bar",
                "title": f"{stats.label}每日支出",
                "items": [{"label": d.date.isoformat(), "value": d.amount} for d in stats.daily],
            }
        )
    return result
