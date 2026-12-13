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
BOLL_WINDOW, BOLL_K = 20, 2
KDJ_WINDOW = 9
ROC_WINDOWS = (10, 20)
VOL_WINDOWS = (20, 60)
TRADING_DAYS = 252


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


def _stdev(values: list[float]) -> float:
    if len(values) < 2:
        return 0.0
    mean = sum(values) / len(values)
    return (sum((value - mean) ** 2 for value in values) / (len(values) - 1)) ** 0.5


def _boll(values: list[float]) -> tuple[float | None, ...]:
    if len(values) < BOLL_WINDOW:
        return None, None, None, None, None
    window = values[-BOLL_WINDOW:]
    mid = sum(window) / BOLL_WINDOW
    sd = _stdev(window)
    upper, lower = mid + BOLL_K * sd, mid - BOLL_K * sd
    close = values[-1]
    pct_b = (close - lower) / (upper - lower) if upper > lower else None
    bandwidth = (upper - lower) / mid * 100 if mid else None
    return mid, upper, lower, pct_b, bandwidth


def _kdj(highs: list[float], lows: list[float], closes: list[float]) -> tuple[float, float, float]:
    k = d = 50.0
    for i in range(max(0, len(closes) - KDJ_WINDOW * 3), len(closes)):
        low = min(lows[max(0, i - KDJ_WINDOW + 1):i + 1])
        high = max(highs[max(0, i - KDJ_WINDOW + 1):i + 1])
        rsv = 50.0 if high == low else (closes[i] - low) / (high - low) * 100
        k = (2 * k + rsv) / 3
        d = (2 * d + k) / 3
    return k, d, 3 * k - 2 * d


def _roc(values: list[float], n: int) -> float | None:
    if len(values) <= n or not values[-1 - n]:
        return None
    return (values[-1] / values[-1 - n] - 1) * 100


def _volatility(values: list[float], n: int) -> float | None:
    if len(values) <= n:
        return None
    returns = [values[i] / values[i - 1] - 1 for i in range(len(values) - n, len(values))]
    return _stdev(returns) * (TRADING_DAYS ** 0.5) * 100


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
    ma120 = _sma(closes, 120)
    old_ma20 = _sma(closes[:-5], 20)
    slope = (ma20 / old_ma20 - 1) * 100 if ma20 and old_ma20 else None
    boll_mid, boll_upper, boll_lower, pct_b, bandwidth = _boll(closes)
    has_range = all(b.high is not None and b.low is not None for b in usable[-KDJ_WINDOW:])
    highs = [b.high if has_range else b.close for b in usable]
    lows = [b.low if has_range else b.close for b in usable]
    kdj_k, kdj_d, kdj_j = _kdj(highs, lows, closes)
    roc10, roc20 = (_roc(closes, n) for n in ROC_WINDOWS)
    vol20, vol60 = (_volatility(closes, n) for n in VOL_WINDOWS)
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
        ma120=round2(ma120) if ma120 is not None else None,
        bias5=bias(ma5),
        bias10=bias(ma10),
        bias20=bias(ma20),
        bias60=bias(ma60),
        ma20_slope=round2(slope) if slope is not None else None,
        boll_mid=round2(boll_mid) if boll_mid is not None else None,
        boll_upper=round2(boll_upper) if boll_upper is not None else None,
        boll_lower=round2(boll_lower) if boll_lower is not None else None,
        boll_pct_b=round2(pct_b) if pct_b is not None else None,
        boll_bandwidth=round2(bandwidth) if bandwidth is not None else None,
        kdj_k=round2(kdj_k),
        kdj_d=round2(kdj_d),
        kdj_j=round2(kdj_j),
        kdj_from_close=not has_range,
        roc10=round2(roc10) if roc10 is not None else None,
        roc20=round2(roc20) if roc20 is not None else None,
        volatility20=round2(vol20) if vol20 is not None else None,
        volatility60=round2(vol60) if vol60 is not None else None,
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


def _rsi_zone(row: TechnicalRow) -> str:
    values = [value for value in (row.rsi6, row.rsi12, row.rsi24) if value is not None]
    if any(value >= 70 for value in values):
        return "偏热"
    if any(value <= 30 for value in values):
        return "偏冷"
    return "中性"


def _kdj_zone(row: TechnicalRow) -> str:
    if row.kdj_k is None:
        return "—"
    if row.kdj_k >= 80:
        return "偏热"
    if row.kdj_k <= 20:
        return "偏冷"
    return "中性"


def technical_notes(row: TechnicalRow, unit: str = "点") -> list[str]:
    """Plain-language meaning of the computed indicators: trend, position, momentum, risk."""

    def fixed(value: float | None) -> str:
        return "—" if value is None else f"{value:.2f}"

    notes: list[str] = []
    slope = None if row.ma20_slope is None else (
        "上行" if row.ma20_slope > 0.3 else "下行" if row.ma20_slope < -0.3 else "走平"
    )
    notes.append(
        f"趋势：{row.trend.cn}；MA20 近 5 个交易日{slope or '—'}（{_signed(row.ma20_slope)}）"
        f"——{_trend_meaning(row.trend)}"
    )

    if row.boll_pct_b is not None:
        if row.boll_pct_b > 1:
            position = "收盘在上轨之上，短期偏强但偏离布林带"
        elif row.boll_pct_b >= 0.8:
            position = "收盘靠近上轨，位于区间上沿"
        elif row.boll_pct_b > 0.2:
            position = "收盘在中轨附近，位于区间中部"
        elif row.boll_pct_b > 0:
            position = "收盘靠近下轨，位于区间下沿"
        else:
            position = "收盘在下轨之下，短期偏弱"
        width = "偏宽" if (row.boll_bandwidth or 0) > 15 else "偏窄" if (row.boll_bandwidth or 0) < 5 else "中等"
        notes.append(
            f"位置：BOLL 中轨 {fixed(row.boll_mid)}、上轨 {fixed(row.boll_upper)}、下轨 {fixed(row.boll_lower)}；"
            f"%B {fixed(row.boll_pct_b)}，带宽 {fixed(row.boll_bandwidth)}%——{position}，带宽{width}。"
        )

    macd_side = "DIF 在 DEA 上方（多头动能）" if (row.macd_dif or 0) > (row.macd_dea or 0) \
        else "DIF 在 DEA 下方（空头动能）"
    cross = {"golden": "，近 5 个交易日出现金叉", "death": "，近 5 个交易日出现死叉"}.get(row.macd_cross or "", "")
    roc10, roc20 = row.roc10 or 0.0, row.roc20 or 0.0
    if roc10 > 0 and roc20 > 0:
        roc_text = "短期和中期的区间动能都为正"
    elif roc10 < 0 and roc20 < 0:
        roc_text = "短期和中期的区间动能都为负"
    else:
        roc_text = f"短期动能为{'正' if roc10 > 0 else '负'}、中期为{'正' if roc20 > 0 else '负'}"
    notes.append(
        f"动能：{macd_side}{cross}，MACD 柱 {fixed(row.macd_hist)}；"
        f"ROC10 {_signed(row.roc10)}、ROC20 {_signed(row.roc20)}——{roc_text}。"
    )

    notes.append(
        f"超买超卖：RSI6 {fixed(row.rsi6)}、RSI12 {fixed(row.rsi12)}、RSI24 {fixed(row.rsi24)}，"
        f"{_rsi_zone(row)}；KDJ K {fixed(row.kdj_k)}、D {fixed(row.kdj_d)}、J {fixed(row.kdj_j)}，"
        f"{_kdj_zone(row)}{'（用收盘价近似，未用日内高低价）' if row.kdj_from_close else '（用日线高低价）'}。"
    )

    if row.volatility20 is not None:
        relation = "放大" if row.volatility60 and row.volatility20 > row.volatility60 * 1.2 \
            else "收敛" if row.volatility60 and row.volatility20 < row.volatility60 * 0.8 else "平稳"
        notes.append(
            f"波动：20 日年化波动率 {fixed(row.volatility20)}%，60 日 {fixed(row.volatility60)}%"
            f"——近期波动相对中期{relation}。"
        )

    if row.support is not None and row.resistance is not None:
        notes.append(
            f"区间：近 60 个交易日收盘支撑 {fixed(row.support)}、压力 {fixed(row.resistance)}；"
            f"现价距支撑 {_signed((row.support / row.close - 1) * 100)}、"
            f"距压力 {_signed((row.resistance / row.close - 1) * 100)}。"
        )

    if row.ma120 is not None or row.bias60 is not None:
        notes.append(
            f"长期：MA120 {fixed(row.ma120)}、MA60 乖离率 {_signed(row.bias60)}"
            f"——现价在长期均线{'上方' if (row.bias60 or 0) > 0 else '下方'}。"
        )
    return notes


def _trend_meaning(trend: TrendState) -> str:
    return {
        TrendState.BULL: "短中期均线向上排列，趋势结构偏强",
        TrendState.BEAR: "短中期均线向下排列，趋势结构偏弱",
        TrendState.MIXED: "均线交织，方向尚未形成一致",
    }[trend]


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
                "item": "长期均线",
                "value": f"MA120 {_fixed(row.ma120, unit)} / MA60 乖离 {_signed(row.bias60)}",
                "note": "现价相对长期均线的位置；MA20 近 5 日斜率 " + _signed(row.ma20_slope),
            },
            {
                "item": "BOLL",
                "value": f"中轨 {_fixed(row.boll_mid)} / 上轨 {_fixed(row.boll_upper)} / 下轨 {_fixed(row.boll_lower)}",
                "note": f"%B {_fixed(row.boll_pct_b)}，带宽 {_fixed(row.boll_bandwidth)}%；20 日 2 倍标准差",
            },
            {
                "item": "KDJ",
                "value": f"K {_fixed(row.kdj_k)} / D {_fixed(row.kdj_d)} / J {_fixed(row.kdj_j)}",
                "note": ("用收盘价近似" if row.kdj_from_close else "用日线高低价") + "；K 高于 80 偏热，低于 20 偏冷",
            },
            {
                "item": "ROC",
                "value": f"ROC10 {_signed(row.roc10)} / ROC20 {_signed(row.roc20)}",
                "note": "10 / 20 个交易日的区间变化率，衡量动能方向",
            },
            {
                "item": "波动率",
                "value": f"20 日 {_fixed(row.volatility20)}% / 60 日 {_fixed(row.volatility60)}%",
                "note": "日收益率标准差按 252 个交易日年化",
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
