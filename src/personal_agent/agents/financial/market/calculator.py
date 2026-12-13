"""Deterministic F7 calculations: windows, returns, drawdowns, recovery, valuation percentiles, charts."""

from __future__ import annotations

from calendar import monthrange
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, NamedTuple

from personal_agent.agents.financial.market.models import (
    Chart,
    DailyRow,
    DrawdownRow,
    Instrument,
    Kind,
    LatestRow,
    PeriodKind,
    PeriodSpec,
    RecoveryRow,
    ReturnRow,
    ValuationLabel,
    ValuationMetric,
    ValuationRow,
)

LOW_THRESHOLD = 30.0
HIGH_THRESHOLD = 70.0
VALUATION_YEARS = 10
LINE_CHART_MAX = 5
# The console colors line series by position; keep the legend labels in the same order.
SERIES_COLORS = ("蓝色", "绿色", "金黄色", "橙色", "紫色")


class Bar(NamedTuple):
    day: date
    close: float
    high: float | None
    low: float | None


def round2(value: float) -> float:
    return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def pct(ratio: float) -> float:
    return round2(ratio * 100)


def parse_bars(rows: list[list[Any]]) -> list[Bar]:
    return [Bar(date.fromisoformat(r[0]), float(r[1]), r[2], r[3]) for r in rows]


def minus_months(day: date, months: int) -> date:
    total = day.year * 12 + day.month - 1 - months
    year, month = divmod(total, 12)
    month += 1
    return date(year, month, min(day.day, monthrange(year, month)[1]))


def window(period: PeriodSpec, today: date) -> tuple[date, date]:
    """(anchor, end): the window starts at the first trading day on or after the anchor."""
    end = period.end if period.kind == PeriodKind.RANGE and period.end else today
    if period.kind == PeriodKind.MONTHS:
        return minus_months(today, period.n or 0), end
    if period.kind == PeriodKind.YEARS:
        return minus_months(today, 12 * (period.n or 0)), end
    if period.kind == PeriodKind.YTD:
        return date(today.year, 1, 1), end
    if period.kind in (PeriodKind.SINCE, PeriodKind.RANGE) and period.start:
        return period.start, end
    raise ValueError("period is not resolvable")


def slice_window(bars: list[Bar], anchor: date, end: date) -> tuple[list[Bar], bool]:
    """Bars inside the window and whether the series starts after the anchor (not enough history)."""
    selected = [b for b in bars if anchor <= b.day <= end]
    truncated = bool(bars) and bars[0].day > anchor
    return selected, truncated


def period_return(inst: Instrument, bars: list[Bar], truncated: bool) -> ReturnRow | None:
    if len(bars) < 2:
        return None
    first, last = bars[0], bars[-1]
    return ReturnRow(
        id=inst.id,
        name=inst.name,
        country=inst.country,
        currency=inst.currency,
        start_date=first.day,
        end_date=last.day,
        start_close=first.close,
        end_close=last.close,
        return_pct=pct(last.close / first.close - 1),
        truncated=truncated,
    )


def sort_returns(rows: list[ReturnRow], order: str) -> list[ReturnRow]:
    return sorted(rows, key=lambda r: r.return_pct, reverse=order != "asc")


def max_drawdown(inst: Instrument, bars: list[Bar], truncated: bool) -> DrawdownRow | None:
    if len(bars) < 2:
        return None
    peak = worst_peak = worst_trough = bars[0]
    worst = 0.0
    for bar in bars:
        if bar.close > peak.close:
            peak = bar
        drop = bar.close / peak.close - 1
        if drop < worst:
            worst, worst_peak, worst_trough = drop, peak, bar
    return DrawdownRow(
        id=inst.id,
        name=inst.name,
        start_date=bars[0].day,
        end_date=bars[-1].day,
        drawdown_pct=pct(-worst),
        peak_date=worst_peak.day,
        peak_close=worst_peak.close,
        trough_date=worst_trough.day,
        trough_close=worst_trough.close,
        truncated=truncated,
    )


def recovery(dd: DrawdownRow, latest: Bar) -> RecoveryRow:
    recovered = latest.close >= dd.peak_close
    gap = dd.peak_close - dd.trough_close
    ratio = 1.0 if recovered or gap <= 0 else (latest.close - dd.trough_close) / gap
    return RecoveryRow(
        id=dd.id,
        name=dd.name,
        latest_date=latest.day,
        latest_close=latest.close,
        recovered=recovered,
        recovery_pct=pct(max(ratio, 0.0)),
    )


def latest_close(inst: Instrument, bars: list[Bar], today: date) -> LatestRow | None:
    usable = [b for b in bars if b.day <= today]
    if not usable:
        return None
    last = usable[-1]
    return LatestRow(
        id=inst.id, name=inst.name, currency=inst.currency, date=last.day, close=last.close, high=last.high, low=last.low
    )


def valuation_label(percentile: float) -> ValuationLabel:
    if percentile < LOW_THRESHOLD:
        return ValuationLabel.LOW
    if percentile <= HIGH_THRESHOLD:
        return ValuationLabel.MID
    return ValuationLabel.HIGH


def valuation(inst: Instrument, rows: list[list[Any]], metric: ValuationMetric, today: date) -> ValuationRow | None:
    column = 1 if metric == ValuationMetric.PE else 2
    points = [(date.fromisoformat(r[0]), float(r[column])) for r in rows if r[column] is not None]
    points = [p for p in points if p[0] <= today]
    if not points:
        return None
    as_of, current = points[-1]
    start = minus_months(as_of, 12 * VALUATION_YEARS)
    history = [v for d, v in points if d >= start]
    percentile = pct(sum(1 for v in history if v <= current) / len(history))
    label = valuation_label(percentile)
    return ValuationRow(
        id=inst.id,
        name=inst.name,
        metric=metric,
        value=round2(current),
        percentile=percentile,
        label=label,
        label_cn=label.cn,
        date=as_of,
        window_start=max(start, points[0][0]),
        samples=len(history),
    )


def price_position(
    inst: Instrument, bars: list[Bar], period: PeriodSpec, today: date
) -> ValuationRow | None:
    """Where the latest close sits inside a window of daily closes (no PE/PB needed)."""
    usable = [b for b in bars if b.day <= today and b.close > 0]
    if not usable:
        return None
    anchor, end = window(period, today) if period.kind != PeriodKind.NONE else (
        minus_months(usable[-1].day, 12 * VALUATION_YEARS), usable[-1].day
    )
    selected = [b for b in usable if anchor <= b.day <= end]
    if not selected:
        return None
    closes = [b.close for b in selected]
    current = selected[-1]
    high, low = max(closes), min(closes)
    percentile = pct(sum(1 for v in closes if v <= current.close) / len(closes))
    label = valuation_label(percentile)
    return ValuationRow(
        id=inst.id,
        name=inst.name,
        metric=ValuationMetric.PRICE,
        value=round2(current.close),
        percentile=percentile,
        label=label,
        label_cn=label.cn,
        date=current.day,
        window_start=selected[0].day,
        samples=len(selected),
        from_high_pct=pct(current.close / high - 1),
        from_low_pct=pct(current.close / low - 1),
    )


def bar_chart(rows: list[ReturnRow]) -> Chart:
    return Chart(
        type="bar",
        title="区间涨跌幅排序",
        unit="%",
        items=[
            {
                "id": r.id,
                "label": r.name,
                "value": r.return_pct,
                "start_date": r.start_date.isoformat(),
                "end_date": r.end_date.isoformat(),
            }
            for r in rows
        ],
    )


def line_chart(series: dict[str, tuple[Instrument, list[Bar]]]) -> Chart:
    return Chart(
        type="line",
        title="归一化走势（起点 = 100）",
        unit="index",
        series=[
            {
                "id": inst.id,
                "label": inst.name,
                "color": SERIES_COLORS[idx % len(SERIES_COLORS)],
                "points": [[b.day.isoformat(), round2(b.close / bars[0].close * 100)] for b in bars],
            }
            for idx, (inst, bars) in enumerate(series.values())
        ],
    )


def chart_legend(chart: Chart) -> list[tuple[str, str]]:
    """Color-to-instrument pairs for a chart whose lines are distinguished only by color."""
    if chart.type != "line" or len(chart.series) < 2:
        return []
    return [
        (str(s["color"]), str(s["label"]))
        for s in chart.series
        if s.get("color") and s.get("label")
    ]


def legend_table(chart: Chart) -> dict[str, Any]:
    return {
        "title": f"{chart.title} · 曲线颜色对照",
        "columns": [
            {"key": "color", "label": "曲线颜色"},
            {"key": "name", "label": "指数/标的"},
        ],
        "rows": [{"color": color, "name": name} for color, name in chart_legend(chart)],
    }


def daily_rows(
    inst: Instrument, bars: list[Bar], prior_close: float | None, truncated: bool
) -> list[DailyRow]:
    """Per-trading-day closes inside the window; the first change uses the close before it."""
    rows: list[DailyRow] = []
    previous = prior_close
    for bar in bars:
        change = None if previous in (None, 0) else round2((bar.close / previous - 1) * 100)
        rows.append(
            DailyRow(
                id=inst.id,
                name=inst.name,
                date=bar.day,
                close=round2(bar.close),
                change_pct=change,
                currency=inst.currency,
            )
        )
        previous = bar.close
    return rows


def daily_chart(inst: Instrument, rows: list[DailyRow]) -> Chart:
    unit = "点" if inst.kind == Kind.INDEX else "价"
    return Chart(
        type="line",
        title=f"{inst.name} 日收盘（{rows[0].date} 至 {rows[-1].date}）",
        unit=unit,
        series=[
            {
                "id": inst.id,
                "label": inst.name,
                "points": [[row.date.isoformat(), row.close] for row in rows],
            }
        ],
    )


def returns_table(rows: list[ReturnRow], sources: dict[str, str] | None = None) -> dict[str, Any]:
    """Per-index start/end closes behind each return: the exact quote values that were used."""
    sources = sources or {}
    labels = {"live": "实时", "cache": "缓存"}
    ordered = sorted(rows, key=lambda r: r.return_pct, reverse=True)
    return {
        "title": "区间涨跌幅明细（起始/期末收盘来自行情接口）",
        "columns": [
            {"key": "name", "label": "指数"},
            {"key": "country", "label": "国家/地区"},
            {"key": "start_date", "label": "起始日"},
            {"key": "start_close", "label": "起始收盘"},
            {"key": "end_date", "label": "结束日"},
            {"key": "end_close", "label": "期末收盘"},
            {"key": "return_pct", "label": "区间涨跌幅"},
            {"key": "source", "label": "数据来源"},
        ],
        "rows": [
            {
                "name": row.name,
                "country": row.country,
                "start_date": row.start_date.isoformat(),
                "start_close": f"{row.start_close:,.2f}",
                "end_date": row.end_date.isoformat(),
                "end_close": f"{row.end_close:,.2f}",
                "return_pct": f"{row.return_pct:+.2f}%",
                "source": labels.get(sources.get(row.id, ""), sources.get(row.id, "—")),
            }
            for row in ordered
        ],
    }


def daily_table(rows: list[DailyRow]) -> dict[str, Any]:
    def signed(value: float | None) -> str:
        if value is None:
            return "—"
        return f"+{value:.2f}%" if value > 0 else f"{value:.2f}%"

    return {
        "title": f"{rows[0].name} 逐日明细（{rows[0].date} 至 {rows[-1].date}）",
        "columns": [
            {"key": "date", "label": "日期"},
            {"key": "close", "label": "收盘"},
            {"key": "change_pct", "label": "日涨跌幅"},
        ],
        "rows": [
            {
                "date": row.date.isoformat(),
                "close": f"{row.close:,.2f}",
                "change_pct": signed(row.change_pct),
            }
            for row in rows
        ],
    }
