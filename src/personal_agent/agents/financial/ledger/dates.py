"""Resolve model-described dates and periods against a fixed `today`."""

from __future__ import annotations

import calendar
from datetime import date, timedelta

from personal_agent.agents.financial.ledger.models import DateSpec, PeriodSpec

WEEKDAY_CN = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def resolve_date(spec: DateSpec | None, today: date) -> date | None:
    """Return the date, or None when the spec names a day that does not exist."""
    if spec is None:
        return today
    if spec.month is not None or spec.day is not None:
        month = spec.month or today.month
        if spec.day is None:
            return None
        year = spec.year or today.year
        try:
            resolved = date(year, month, spec.day)
        except ValueError:
            return None
        if spec.year is None and resolved > today:
            try:
                resolved = date(year - 1, month, spec.day)
            except ValueError:
                return None
        return resolved
    if spec.weekday is not None:
        monday = today - timedelta(days=today.weekday()) + timedelta(weeks=spec.week_offset or 0)
        return monday + timedelta(days=spec.weekday - 1)
    return today + timedelta(days=spec.relative_days or 0)


def invalid_date_text(spec: DateSpec | None) -> str | None:
    if spec is None or spec.day is None:
        return None
    return f"{spec.month or '?'} 月 {spec.day} 号"


def _shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    index = year * 12 + (month - 1) + delta
    return index // 12, index % 12 + 1


def _fmt(day: date) -> str:
    return f"{day.month:02d}-{day.day:02d}"


def resolve_period(spec: PeriodSpec, today: date) -> tuple[date, date, str]:
    """Inclusive [start, end] plus a user-facing label."""
    if spec.kind == "rolling_days":
        days = spec.days or 7
        start = today - timedelta(days=days - 1)
        return start, today, f"最近 {days} 天（{_fmt(start)} 至 {_fmt(today)}）"
    if spec.kind == "day":
        day = today + timedelta(days=spec.offset)
        return day, day, f"{day.isoformat()}"
    if spec.kind == "week":
        monday = today - timedelta(days=today.weekday()) + timedelta(weeks=spec.offset)
        sunday = monday + timedelta(days=6)
        name = {0: "本周", -1: "上周", -2: "上上周"}.get(spec.offset, "该周")
        return monday, sunday, f"{name}（{_fmt(monday)} 周一 至 {_fmt(sunday)} 周日）"
    if spec.kind == "month":
        if spec.month is not None:
            year, month = spec.year or today.year, spec.month
        else:
            year, month = _shift_month(today.year, today.month, spec.offset)
        last = calendar.monthrange(year, month)[1]
        name = {0: "本月", -1: "上月"}.get(spec.offset, "") if spec.month is None else ""
        label = f"{name}（{year}-{month:02d}）" if name else f"{year}-{month:02d}"
        return date(year, month, 1), date(year, month, last), label
    if spec.kind == "quarter":
        if spec.quarter is not None:
            year, quarter = spec.year or today.year, spec.quarter
        else:
            index = today.year * 4 + (today.month - 1) // 3 + spec.offset
            year, quarter = index // 4, index % 4 + 1
        first_month = (quarter - 1) * 3 + 1
        end_month = first_month + 2
        start = date(year, first_month, 1)
        end = date(year, end_month, calendar.monthrange(year, end_month)[1])
        return start, end, f"{year} 年第 {quarter} 季度（{first_month} 月至 {end_month} 月）"
    year = spec.year or today.year + spec.offset
    return date(year, 1, 1), date(year, 12, 31), f"{year} 年"


def month_range(day: date) -> tuple[date, date]:
    return date(day.year, day.month, 1), date(day.year, day.month, calendar.monthrange(day.year, day.month)[1])


def previous_period(spec: PeriodSpec, today: date) -> tuple[date, date, str]:
    """The period of the same length right before `spec`."""
    start, end, _ = resolve_period(spec, today)
    before = start - timedelta(days=1)
    if spec.kind == "month":
        return resolve_period(PeriodSpec(kind="month", year=before.year, month=before.month), today)
    if spec.kind == "quarter":
        return resolve_period(
            PeriodSpec(kind="quarter", year=before.year, quarter=(before.month - 1) // 3 + 1), today
        )
    if spec.kind == "year":
        return resolve_period(PeriodSpec(kind="year", year=before.year), today)
    length = (end - start).days + 1
    prev_start = start - timedelta(days=length)
    return prev_start, before, f"{_fmt(prev_start)} 至 {_fmt(before)}"


def weekday_cn(day: date) -> str:
    return WEEKDAY_CN[day.weekday()]
