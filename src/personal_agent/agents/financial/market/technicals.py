"""Deterministic technical indicators for F7: moving averages, MACD, RSI, BIAS and support/resistance.

All numbers are computed here from daily closes; the explanation model only describes them.
"""

from __future__ import annotations

from datetime import date

from personal_agent.agents.financial.market.calculator import Bar, round2
from personal_agent.agents.financial.market.models import TechnicalRow, TrendState

MA_WINDOWS = (5, 10, 20, 60)
RSI_WINDOWS = (6, 12, 24)
MACD_FAST, MACD_SLOW, MACD_SIGNAL = 12, 26, 9
CROSS_WINDOW = 5
SUPPORT_WINDOW = 60
LOOKBACK = 250
MIN_SAMPLES = 60  # MA60 needs a full window; shorter histories get no technical block


def _sma(values: list[float], n: int) -> float | None:
    if len(values) < n:
        return None
    return sum(values[-n:]) / n


def _ema(values: list[float], n: int) -> list[float]:
    k = 2 / (n + 1)
    out: list[float] = []
    for value in values:
        out.append(value if not out else out[-1] + k * (value - out[-1]))
    return out


def _rsi(values: list[float], n: int) -> float | None:
    if len(values) < n + 1:
        return None
    deltas = [values[i] - values[i - 1] for i in range(1, len(values))]
    gains = [max(delta, 0.0) for delta in deltas]
    losses = [max(-delta, 0.0) for delta in deltas]
    avg_gain = sum(gains[:n]) / n
    avg_loss = sum(losses[:n]) / n
    for i in range(n, len(deltas)):
        avg_gain = (avg_gain * (n - 1) + gains[i]) / n
        avg_loss = (avg_loss * (n - 1) + losses[i]) / n
    if avg_loss == 0:
        return 50.0 if avg_gain == 0 else 100.0
    return 100 - 100 / (1 + avg_gain / avg_loss)


def _macd(values: list[float]) -> tuple[float, float, float, str | None]:
    dif = [fast - slow for fast, slow in zip(_ema(values, MACD_FAST), _ema(values, MACD_SLOW), strict=True)]
    dea = _ema(dif, MACD_SIGNAL)
    hist = [2 * (d - e) for d, e in zip(dif, dea, strict=True)]
    cross = None
    previous = None
    for i in range(max(0, len(dif) - CROSS_WINDOW - 1), len(dif)):
        gap = dif[i] - dea[i]
        if previous is not None:
            if previous <= 0 < gap:
                cross = "golden"
            elif previous >= 0 > gap:
                cross = "death"
        previous = gap
    return dif[-1], dea[-1], hist[-1], cross


def _trend(ma5: float | None, ma10: float | None, ma20: float | None, ma60: float | None) -> TrendState:
    if None in (ma5, ma10, ma20, ma60):
        return TrendState.MIXED
    if ma5 > ma10 > ma20 > ma60:
        return TrendState.BULL
    if ma5 < ma10 < ma20 < ma60:
        return TrendState.BEAR
    return TrendState.MIXED


def technical_row(
    inst_id: str, name: str, bars: list[Bar], today: date, *, min_samples: int = MIN_SAMPLES,
) -> TechnicalRow | None:
    usable = [b for b in bars if b.day <= today and b.close > 0][-LOOKBACK:]
    if len(usable) < min_samples:
        return None
    closes = [b.close for b in usable]
    close = closes[-1]
    ma5, ma10, ma20, ma60 = (_sma(closes, n) for n in MA_WINDOWS)

    def bias(ma: float | None) -> float | None:
        return None if not ma else round2((close / ma - 1) * 100)

    dif, dea, hist, cross = _macd(closes)
    rsi6, rsi12, rsi24 = (_rsi(closes, n) for n in RSI_WINDOWS)
    recent = closes[-SUPPORT_WINDOW:]
    return TechnicalRow(
        id=inst_id,
        name=name,
        date=usable[-1].day,
        close=round2(close),
        samples=len(usable),
        trend=_trend(ma5, ma10, ma20, ma60),
        ma5=round2(ma5) if ma5 is not None else None,
        ma10=round2(ma10) if ma10 is not None else None,
        ma20=round2(ma20) if ma20 is not None else None,
        ma60=round2(ma60) if ma60 is not None else None,
        bias5=bias(ma5),
        bias10=bias(ma10),
        bias20=bias(ma20),
        macd_dif=round2(dif),
        macd_dea=round2(dea),
        macd_hist=round2(hist),
        macd_cross=cross,
        rsi6=round2(rsi6) if rsi6 is not None else None,
        rsi12=round2(rsi12) if rsi12 is not None else None,
        rsi24=round2(rsi24) if rsi24 is not None else None,
        support=round2(min(recent)),
        resistance=round2(max(recent)),
    )


def _fixed(value: float | None, unit: str = "") -> str:
    return "—" if value is None else f"{value:.2f}{unit}"


def _signed(value: float | None) -> str:
    return "—" if value is None else f"{value:+.2f}%"


def technical_table(row: TechnicalRow, unit: str = "点") -> dict:
    """Compact indicator table in the shape the console and testbench already render."""
    cross = {"golden": "，近 5 个交易日出现金叉", "death": "，近 5 个交易日出现死叉"}.get(row.macd_cross or "", "")
    return {
        "title": f"{row.name} 技术指标（截至 {row.date}）",
        "columns": [
            {"key": "item", "label": "指标"},
            {"key": "value", "label": "数值"},
            {"key": "note", "label": "说明"},
        ],
        "rows": [
            {
                "item": "趋势",
                "value": row.trend.cn,
                "note": "MA5 / MA10 / MA20 / MA60 的排列关系",
            },
            {
                "item": "均线",
                "value": " / ".join(_fixed(v, unit) for v in (row.ma5, row.ma10, row.ma20, row.ma60)),
                "note": "MA5 / MA10 / MA20 / MA60",
            },
            {
                "item": "乖离率",
                "value": " / ".join(_signed(v) for v in (row.bias5, row.bias10, row.bias20)),
                "note": "收盘价相对 MA5 / MA10 / MA20 的偏离",
            },
            {
                "item": "MACD",
                "value": f"DIF {_fixed(row.macd_dif)} / DEA {_fixed(row.macd_dea)} / 柱 {_fixed(row.macd_hist)}",
                "note": "参数 12 / 26 / 9" + cross,
            },
            {
                "item": "RSI",
                "value": " / ".join(_fixed(v) for v in (row.rsi6, row.rsi12, row.rsi24)),
                "note": "RSI6 / RSI12 / RSI24，高于 70 偏热，低于 30 偏冷",
            },
            {
                "item": "支撑 / 压力",
                "value": f"{_fixed(row.support, unit)} / {_fixed(row.resistance, unit)}",
                "note": "近 60 个交易日的最低 / 最高收盘",
            },
            {
                "item": "样本",
                "value": f"{row.samples} 个交易日",
                "note": "指标使用最近不超过 250 个交易日的收盘价",
            },
        ],
    }
