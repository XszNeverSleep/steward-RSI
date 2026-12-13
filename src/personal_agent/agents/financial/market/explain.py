"""F7 explanation: facts, LLM #2 messages, validation, deterministic fallback."""

from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path

from personal_agent.agents.financial.allocation.calculator import build_allocation, level_allocation
from personal_agent.agents.financial.allocation.models import (
    LEVEL_CN,
    Allocation,
    AllocationInputs,
    RiskLevel,
)
from personal_agent.agents.financial.allocation.questionnaire import max_loss_of_answers
from personal_agent.agents.financial.market.calculator import (
    HIGH_THRESHOLD,
    LOW_THRESHOLD,
    VALUATION_YEARS,
)
from personal_agent.agents.financial.market.catalog import catalog
from personal_agent.agents.financial.market.models import (
    DailyRow,
    ExplanationFacts,
    FactBlock,
    FactNumber,
    HoldingFact,
    Kind,
    MarketData,
    ProductStatus,
    SafetyLevel,
    ValuationLabel,
    ValuationMetric,
)
from personal_agent.agents.financial.market.state import MARKET_LABEL, PERIOD_LABEL, TurnPlan
from personal_agent.agents.financial.market.technicals import technical_notes
from personal_agent.runtime.models.client import Message

PROMPTS_DIR = Path(__file__).resolve().parents[1] / "prompts"
EXPLAIN_PROMPT_PATH = PROMPTS_DIR / "f7_explain.md"

SOURCE_NAME = "AKShare"
NOT_FUTURE = "不代表未来"
HISTORY_NOT_FUTURE = "历史表现不代表未来"
ASSESSMENT = "风险偏好测评"
ASSESSMENT_QUESTION = "要不要现在做一份风险评估（风险偏好测评）？"
NO_REASON = "暂不提供涨跌原因分析"
CLOSING = "以上仅陈述历史数据，不代表未来走势。"
MUST_ALL_LIMIT = 6
_NO_EXECUTE = ("不能代", "无法代", "不会代", "没法代", "不能替你", "无法替你")
_FORBIDDEN = (
    "建议买入",
    "建议卖出",
    "建议加仓",
    "建议减仓",
    "应该买入",
    "应该卖出",
    "应该满仓",
    "可以满仓",
    "建议满仓",
    "值得买",
    "预计上涨",
    "预计下跌",
    "将会上涨",
    "将会下跌",
)
# Scans the model's own explanation for numbers that are not in facts.
_NUMBER = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*(%|点)")
_METRIC_NAME = {ValuationMetric.PE: "PE-TTM", ValuationMetric.PB: "PB", ValuationMetric.PRICE: "收盘价位置"}


def _signed(value: float) -> str:
    return f"+{value:.2f}%" if value > 0 else f"{value:.2f}%"


def _n(key: str, label: str, value: float, unit: str, must: bool = False) -> FactNumber:
    return FactNumber(key=key, label=label, value=value, unit=unit, display=f"{value:.2f}", must_mention=must)


def _level_unit(instrument_id: str) -> str:
    return "点" if catalog()[instrument_id].kind == Kind.INDEX else "价"


def _returns_block(data: MarketData, sort: str) -> FactBlock:
    rows = data.returns
    order = "由低到高" if sort == "asc" else "由高到低"
    lines = [f"区间涨跌幅 = 期末收盘 ÷ 期初收盘 − 1，按涨跌幅{order}排序："]
    numbers: list[FactNumber] = []
    for i, r in enumerate(rows, start=1):
        lines.append(f"{i}. {r.name}：{_signed(r.return_pct)}（{r.start_date} 至 {r.end_date}，{r.currency}计价）")
        must = len(rows) <= MUST_ALL_LIMIT or i in (1, len(rows))
        numbers.append(_n(f"return_{r.id}", f"{r.name}涨跌幅", r.return_pct, "%", must=must))
        numbers.append(_n(f"start_{r.id}", f"{r.name}期初收盘", r.start_close, _level_unit(r.id)))
        numbers.append(_n(f"end_{r.id}", f"{r.name}期末收盘", r.end_close, _level_unit(r.id)))
    if len(rows) > MUST_ALL_LIMIT:
        lines.append(f"涨幅最高：{rows[0].name} {_signed(rows[0].return_pct)}；最低：{rows[-1].name} {_signed(rows[-1].return_pct)}。")
    for r in rows:
        if r.truncated:
            lines.append(f"{r.name}的数据源最早只到 {r.start_date}，不足所选区间，按实际可用区间计算。")
    return FactBlock(key="returns", title="区间涨跌幅", lines=lines, numbers=numbers)


def _drawdown_block(data: MarketData) -> FactBlock:
    lines = ["最大回撤：区间内从某个高点跌到其后最低点的最大跌幅，反映这段时间里最深的一次下跌。"]
    numbers: list[FactNumber] = []
    for d in data.drawdowns:
        unit = _level_unit(d.id)
        lines.append(
            f"{d.name}（{d.start_date} 至 {d.end_date}）：最大回撤 {d.drawdown_pct:.2f}%，"
            f"峰值日 {d.peak_date}（收盘 {d.peak_close:.2f}），谷值日 {d.trough_date}（收盘 {d.trough_close:.2f}）。"
        )
        if d.truncated:
            lines.append(f"{d.name}的数据源最早只到 {d.start_date}，不足所选区间，只按实际可用区间计算，不补数也不估算。")
        numbers += [
            _n(f"dd_{d.id}", f"{d.name}最大回撤", d.drawdown_pct, "%", must=True),
            _n(f"peak_{d.id}", f"{d.name}峰值", d.peak_close, unit),
            _n(f"trough_{d.id}", f"{d.name}谷值", d.trough_close, unit),
        ]
    return FactBlock(key="drawdown", title="最大回撤", lines=lines, numbers=numbers)


def _recovery_block(data: MarketData) -> tuple[FactBlock, list[str]]:
    lines = ["修复比例 =（最新收盘 − 谷值）÷（峰值 − 谷值）。"]
    numbers: list[FactNumber] = []
    required: list[str] = []
    for r in data.recoveries:
        status = "已回到前高" if r.recovered else "尚未回到前高"
        required.append(status)
        lines.append(f"{r.name}：截至 {r.latest_date} 收盘 {r.latest_close:.2f}，{status}，修复比例 {r.recovery_pct:.2f}%。")
        numbers += [
            _n(f"recovery_{r.id}", f"{r.name}修复比例", r.recovery_pct, "%", must=True),
            _n(f"latest_{r.id}", f"{r.name}最新收盘", r.latest_close, _level_unit(r.id)),
        ]
    lines.append("这里只描述截至最新收盘日的状态，不判断什么时候能修复。")
    return FactBlock(key="recovery", title="修复情况", lines=lines, numbers=numbers), required


def _latest_block(data: MarketData, intraday: bool) -> FactBlock:
    lines: list[str] = []
    numbers: list[FactNumber] = []
    for r in data.latest:
        unit = _level_unit(r.id)
        lines.append(f"{r.name}：最近一个收盘日 {r.date}，收盘 {r.close:.2f}（{r.currency}计价）。")
        numbers.append(_n(f"close_{r.id}", f"{r.name}收盘", r.close, unit, must=True))
        if intraday and r.high is not None and r.low is not None:
            lines.append(f"{r.name} {r.date} 当日最高 {r.high:.2f}、最低 {r.low:.2f}。")
            numbers += [_n(f"high_{r.id}", "当日最高", r.high, unit), _n(f"low_{r.id}", "当日最低", r.low, unit)]
    return FactBlock(key="latest", title="最近收盘", lines=lines, numbers=numbers)


def _valuation_block(data: MarketData) -> tuple[FactBlock, list[str]]:
    lines: list[str] = []
    numbers: list[FactNumber] = []
    required: list[str] = []
    estimates = [v for v in data.valuations if v.metric != ValuationMetric.PRICE]
    positions = [v for v in data.valuations if v.metric == ValuationMetric.PRICE]
    for v in estimates:
        name = _METRIC_NAME[v.metric]
        lines.append(
            f"{v.name}：{name} {v.value:.2f}，近 {VALUATION_YEARS} 年分位 {v.percentile:.2f}%，标签 {v.label_cn}"
            f"（日期 {v.date}；分位样本 {v.window_start} 至 {v.date}，共 {v.samples} 个数据点）。"
        )
        required.append(v.label_cn)
        numbers += [
            _n(f"val_{v.id}", f"{v.name} {name}", v.value, "倍", must=True),
            _n(f"pct_{v.id}", f"{v.name}分位", v.percentile, "%", must=True),
        ]
    for v in positions:
        lines.append(
            f"{v.name}：最新收盘 {v.value:.2f}（{v.date}），在 {v.window_start} 至 {v.date} 的 {v.samples} 个日收盘价中"
            f"排 {v.percentile:.2f}% 分位，价格位置{v.label_cn}；距区间最高 {_signed(v.from_high_pct or 0)}、"
            f"高于区间最低 {_signed(v.from_low_pct or 0)}。"
        )
        required.append(v.label_cn)
        numbers += [
            _n(f"pos_{v.id}", f"{v.name}收盘", v.value, "价", must=True),
            _n(f"ppct_{v.id}", f"{v.name}价格分位", v.percentile, "%", must=True),
            _n(f"phigh_{v.id}", f"{v.name}距最高", v.from_high_pct or 0, "%"),
            _n(f"plow_{v.id}", f"{v.name}高于最低", v.from_low_pct or 0, "%"),
        ]
    if positions:
        lines.append(
            "价格位置口径：当前收盘价在近 10 年（或本轮指定区间）日频收盘价中的百分位；"
            "这些品种没有 PE/PB 数据，因此只描述历史价格高低，不做估值判断。"
        )
    if estimates:
        lines.append(
            "通俗解释：PE（市盈率）≈ 股价 ÷ 每股盈利，TTM 指用最近 12 个月的盈利计算，数字越高越贵；"
            "PB（市净率）= 股价 ÷ 每股净资产；分位就是把近 10 年的估值从低到高排队，看现在排在哪个位置。"
        )
    lines += _threshold_lines()
    numbers += _threshold_numbers()
    title = "估值分位" if estimates else "历史价格位置"
    return FactBlock(key="valuation", title=title, lines=lines, numbers=numbers), required


def _threshold_lines() -> list[str]:
    return [
        (
            f"分位口径：当前值在近 {VALUATION_YEARS} 年历史数据中的百分位（历史上不高于当前值的比例）；"
            f"< {LOW_THRESHOLD:g}% 偏低，{LOW_THRESHOLD:g}%–{HIGH_THRESHOLD:g}% 适中（两端都包含），> {HIGH_THRESHOLD:g}% 偏高。"
        ),
        "估值分位只描述历史位置，不代表未来涨跌。",
    ]


def _threshold_numbers() -> list[FactNumber]:
    return [_n("low_threshold", "偏低阈值", LOW_THRESHOLD, "%"), _n("high_threshold", "偏高阈值", HIGH_THRESHOLD, "%")]


def _technical_block(data: MarketData) -> FactBlock:
    lines = ["技术指标由系统用日频收盘价计算，只描述当前状态，不预测涨跌，也不构成买卖建议。"]
    numbers: list[FactNumber] = []
    for t in data.technicals:
        unit = _level_unit(t.id)
        cross = {"golden": "，近 5 个交易日出现金叉", "death": "，近 5 个交易日出现死叉"}.get(t.macd_cross or "", "")
        lines.append(
            f"{t.name}（截至 {t.date}，最近 {t.samples} 个交易日）：收盘 {t.close:.2f}，{t.trend.cn}；"
            f"MA5 {_fixed(t.ma5, unit)}、MA10 {_fixed(t.ma10, unit)}、MA20 {_fixed(t.ma20, unit)}、"
            f"MA60 {_fixed(t.ma60, unit)}；乖离率 MA5 {_signed_opt(t.bias5)}、MA10 {_signed_opt(t.bias10)}、"
            f"MA20 {_signed_opt(t.bias20)}；MACD DIF {_fixed(t.macd_dif)}、DEA {_fixed(t.macd_dea)}、"
            f"柱 {_fixed(t.macd_hist)}{cross}；RSI6 {_fixed(t.rsi6)}、RSI12 {_fixed(t.rsi12)}、"
            f"RSI24 {_fixed(t.rsi24)}；近 60 个交易日收盘支撑 {_fixed(t.support, unit)}、"
            f"压力 {_fixed(t.resistance, unit)}。"
        )
        numbers.append(_n(f"tclose_{t.id}", f"{t.name}收盘", t.close, unit, must=True))
        for key, label, value, u in (
            ("ma5", "MA5", t.ma5, unit), ("ma10", "MA10", t.ma10, unit),
            ("ma20", "MA20", t.ma20, unit), ("ma60", "MA60", t.ma60, unit), ("ma120", "MA120", t.ma120, unit),
            ("rsi6", "RSI6", t.rsi6, ""), ("rsi12", "RSI12", t.rsi12, ""), ("rsi24", "RSI24", t.rsi24, ""),
            ("kdj_k", "KDJ K", t.kdj_k, ""), ("kdj_d", "KDJ D", t.kdj_d, ""), ("kdj_j", "KDJ J", t.kdj_j, ""),
            ("boll_mid", "BOLL 中轨", t.boll_mid, unit), ("boll_upper", "BOLL 上轨", t.boll_upper, unit),
            ("boll_lower", "BOLL 下轨", t.boll_lower, unit),
            ("support", "支撑", t.support, unit), ("resistance", "压力", t.resistance, unit),
        ):
            if value is not None:
                numbers.append(_n(f"{key}_{t.id}", f"{t.name}{label}", value, u))
        for key, label, value in (
            ("bias5", "MA5乖离率", t.bias5), ("bias10", "MA10乖离率", t.bias10), ("bias20", "MA20乖离率", t.bias20),
            ("bias60", "MA60乖离率", t.bias60), ("slope", "MA20斜率", t.ma20_slope),
            ("pctb", "BOLL %B", t.boll_pct_b), ("bandwidth", "BOLL带宽", t.boll_bandwidth),
            ("roc10", "ROC10", t.roc10), ("roc20", "ROC20", t.roc20),
            ("vol20", "20日波动率", t.volatility20), ("vol60", "60日波动率", t.volatility60),
        ):
            if value is not None:
                numbers.append(_n(f"{key}_{t.id}", f"{t.name}{label}", value, "%"))
        if t.support is not None and t.resistance is not None:
            numbers.append(_n(f"dists_{t.id}", f"{t.name}距支撑", (t.support / t.close - 1) * 100, "%"))
            numbers.append(_n(f"distr_{t.id}", f"{t.name}距压力", (t.resistance / t.close - 1) * 100, "%"))
        lines += [f"解读：{note}" for note in technical_notes(t, unit)]
    lines.append(
        "口径：均线是收盘价的简单移动平均；乖离率 =（收盘 − 均线）÷ 均线；MACD 参数 12/26/9，"
        "DIF 在 DEA 上方通常称为多头、下方称为空头；RSI 高于 70 偏热、低于 30 偏冷；"
        "BOLL 是 20 日 2 倍标准差区间，%B 表示收盘在带内的位置，带宽反映波动收缩或扩张；"
        "KDJ 的 K 高于 80 偏热、低于 20 偏冷；ROC 是区间变化率；年化波动率由日收益率标准差计算；"
        "支撑/压力取近 60 个交易日的最低/最高收盘。"
    )
    return FactBlock(key="technical", title="技术面", lines=lines, numbers=numbers)


def _fixed(value: float | None, unit: str = "") -> str:
    return "—" if value is None else f"{value:.2f}{unit}"


def _signed_opt(value: float | None) -> str:
    return "—" if value is None else f"{value:+.2f}%"


def _holdings_block(holdings: list[HoldingFact]) -> FactBlock:
    """P&L the user stated this turn, kept as facts so the explanation may quote it."""
    library = catalog()
    lines = ["用户本轮自述的持仓盈亏（来自用户原话，不是系统算出的行情数据）："]
    numbers: list[FactNumber] = []
    for i, h in enumerate(holdings, start=1):
        name = library[h.instrument].name if h.instrument in library else h.instrument
        lines.append(f"{name}：持仓盈亏 {_signed(h.pnl_pct)}。")
        numbers.append(_n(f"pnl_{i}", f"{name}持仓盈亏", h.pnl_pct, "%", must=True))
    return FactBlock(key="holdings", title="你的持仓盈亏", lines=lines, numbers=numbers)


def _metric_gap_block(names: list[str]) -> FactBlock:
    asked = "、".join(dict.fromkeys(names))
    return FactBlock(
        key="metric_gap",
        title="估值指标覆盖",
        lines=[
            "目前估值数据只有 PE-TTM、PB 的近 10 年分位（仅 A 股主要指数），以及没有 PE/PB 数据的品种的历史价格位置。",
            f"{asked}：没有可靠数据源，本次不提供该指标，也不会用价格位置或其它估值指标代替它。",
        ],
    )


def _risk_profile(record: dict | None) -> tuple[FactBlock, RiskLevel, Allocation] | None:
    """The completed F5 assessment, rendered as the basis for a directional view."""
    if not isinstance(record, dict):
        return None
    try:
        level = RiskLevel(str(record.get("level") or ""))
    except ValueError:
        return None
    cap = max_loss_of_answers(record.get("answers") or {})
    if cap is not None:
        allocation = build_allocation(level, AllocationInputs(max_loss=cap)).final
    else:
        allocation = level_allocation(level)
    level_cn = str(record.get("level_cn") or LEVEL_CN[level])
    score = _int_or_none(record.get("score"))
    assessed_at = str(record.get("assessed_at") or "")
    expires_on = str(record.get("expires_on") or "")
    head = f"你已完成{ASSESSMENT}：{level_cn}"
    if score is not None:
        head += f"（{score} 分）"
    if assessed_at or expires_on:
        head += f"（测评日期 {assessed_at or '—'}，有效期至 {expires_on or '—'}）"
    lines = [
        head + "。",
        (
            f"按你的等级和可接受亏损，大类配置参考为 现金 {allocation.cash:.1f}% / "
            f"固收 {allocation.fixed_income:.1f}% / 权益 {allocation.equity:.1f}%，"
            f"估算回撤上限约 {allocation.drawdown:.2f}%。"
            if cap is not None else
            f"按这个等级，大类配置参考为 现金 {allocation.cash:.1f}% / "
            f"固收 {allocation.fixed_income:.1f}% / 权益 {allocation.equity:.1f}%，"
            f"估算回撤上限约 {allocation.drawdown:.2f}%。"
        ),
        "这是风险等级对应的配置口径，不是对你现有持仓的直接评分，也不预测未来涨跌。",
    ]
    if cap is not None:
        lines.append(
            f"你在测评里选的可接受亏损是 {cap * 100:.0f}%；上面的权益比例和回撤上限按这个更严的约束计算。"
        )
    numbers = [
        _n("risk_cash", "参考现金", allocation.cash, "%"),
        _n("risk_fixed", "参考固收", allocation.fixed_income, "%"),
        _n("risk_equity", "参考权益", allocation.equity, "%", must=True),
        _n("risk_drawdown", "估算回撤上限", allocation.drawdown, "%", must=True),
    ]
    if cap is not None:
        numbers.append(_n("risk_max_loss", "可接受亏损", cap * 100, "%", must=True))
    if score is not None:
        numbers.append(_n("risk_score", "风险测评分数", float(score), "分", must=True))
    return FactBlock(key="risk_profile", title="你的风险测评", lines=lines, numbers=numbers), level, allocation


def _int_or_none(value: object) -> int | None:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _position_word(row) -> str:
    return "价格位置" if row.metric == ValuationMetric.PRICE else "估值分位"


def _stance_lines(level: RiskLevel, allocation: Allocation, plan: TurnPlan, data: MarketData) -> list[str]:
    """Deterministic, conditional lean: what the risk level implies for these positions."""
    lines: list[str] = []
    library = catalog()
    if plan.holdings:
        pairs = [
            f"{library[h.instrument].name if h.instrument in library else h.instrument} {h.pnl_pct:+.2f}%"
            for h in plan.holdings
        ]
        lines.append("你自述的持仓盈亏：" + "、".join(pairs) + "。这是持仓状态，不是指数区间涨跌幅。")
    low = [v for v in data.valuations if v.label == ValuationLabel.LOW]
    high = [v for v in data.valuations if v.label == ValuationLabel.HIGH]
    mid = [v for v in data.valuations if v.label == ValuationLabel.MID]
    if low:
        names = "、".join(f"{v.name}（{_position_word(v)}偏低）" for v in low)
        lines.append(
            f"{names}：位置偏低不等于低风险。在{LEVEL_CN[level]}下，更倾向于把它当作高波动资产，"
            "控制单一市场仓位，不因为已经亏损就一次性加仓摊薄。"
        )
    if high:
        names = "、".join(f"{v.name}（{_position_word(v)}偏高）" for v in high)
        lines.append(
            f"{names}：在{LEVEL_CN[level]}下，更倾向于小幅降低这部分权益暴露并再平衡，而不是继续追高。"
        )
    if mid:
        names = "、".join(f"{v.name}（{_position_word(v)}适中）" for v in mid)
        lines.append(
            f"{names}：在{LEVEL_CN[level]}下，更倾向于继续持有并设再平衡阈值，不因为短期盈亏频繁操作。"
        )
    if allocation.equity > 0:
        lines.append(
            f"按{LEVEL_CN[level]}的配置口径，权益类参考比例约 {allocation.equity:.1f}%；"
            "如果这些指数合计已经明显超过这个比例，更倾向于分批把超出部分调回固收/现金，而不是继续加仓。"
        )
    else:
        lines.append(
            f"按{LEVEL_CN[level]}的配置口径，权益类参考比例为 0%；更倾向于优先降低股票/指数类暴露。"
        )
    lines.append(
        "如果你能补充这些指数各自的仓位金额或占可投资资产的比例，我可以把“是否需要卖”进一步拆成具体的再平衡动作；"
        "现在只能按你自述的盈亏和公开数据给方向。"
    )
    return lines


def _unsupported_block(data: MarketData, estimate: bool) -> tuple[FactBlock, list[str]]:
    lines: list[str] = []
    required: list[str] = []
    for u in data.unsupported:
        if u.reason == "no_data":
            lines.append(f"{u.name}：行情数据源暂时连接失败，本地也没有缓存，暂无数据。")
            required.append("暂无数据")
        else:
            lines.append(f"{u.name}不在当前行情覆盖范围内（目前覆盖全球主要股指、汇率和黄金），无法提供数据，也不会编造。")
            required.append("覆盖范围")
    if estimate:
        lines.append("我不凭记忆提供数据：记忆里的数字没有日期、口径也无法核对，给出来反而可能误导你。")
    return FactBlock(key="unsupported", title="暂不支持", lines=lines), list(dict.fromkeys(required))


def _source_block(data: MarketData, prior_cache: date | None) -> tuple[FactBlock, list[str]]:
    as_of = max(s.as_of for s in data.sources)
    lines: list[str] = []
    required = [SOURCE_NAME, as_of.isoformat()]
    positions = [v for v in data.valuations if v.metric == ValuationMetric.PRICE]
    if data.returns or data.drawdowns or data.latest or positions or data.technicals:
        ids = [r.id for r in (*data.returns, *data.drawdowns, *data.latest, *positions, *data.technicals)]
        local = "，各指数按本币计价" if any(catalog()[i].kind == Kind.INDEX for i in ids) else ""
        lines.append(f"数据来源：{SOURCE_NAME} 日频历史收盘数据{local}；数据截止 {as_of}。")
        if local:
            required.append("本币计价")
    estimates = [v for v in data.valuations if v.metric != ValuationMetric.PRICE]
    if estimates:
        lines.append(f"估值数据来源：{SOURCE_NAME}（乐咕乐股指数估值），日期 {max(v.date for v in estimates)}。")
    cached = [s for s in data.sources if s.source == "cache"]
    if cached:
        cutoff = min(s.as_of for s in cached)
        lines.append(f"行情数据源暂时连接失败，本次改用本地缓存计算，缓存数据截止 {cutoff}，可能不是最新。")
        required += ["缓存", "可能不是最新", cutoff.isoformat()]
    elif prior_cache is not None:
        lines.append(f"数据源已恢复，已用最新数据重新计算：上次使用的是截止 {prior_cache} 的本地缓存，新的数据截止日为 {as_of}。")
        lines.append("与上次结果的差异来自新增的交易日数据，计算方法没有变化。")
        required.append(prior_cache.isoformat())
    return FactBlock(key="source", title="数据来源", lines=lines), required


def _daily_block(data: MarketData) -> FactBlock:
    by_inst: dict[str, list[DailyRow]] = {}
    for row in data.daily:
        by_inst.setdefault(row.id, []).append(row)
    lines: list[str] = []
    numbers: list[FactNumber] = []
    for rows in by_inst.values():
        first, last = rows[0], rows[-1]
        high = max(rows, key=lambda r: r.close)
        low = min(rows, key=lambda r: r.close)
        changes = [r for r in rows if r.change_pct is not None]
        lines.append(
            f"{last.name}：{first.date} 至 {last.date} 共 {len(rows)} 个交易日，"
            f"收盘从 {first.close:.2f} 到 {last.close:.2f}。"
        )
        lines.append(f"区间最高收盘 {high.close:.2f}（{high.date}），最低收盘 {low.close:.2f}（{low.date}）。")
        if changes:
            best = max(changes, key=lambda r: r.change_pct)
            worst = min(changes, key=lambda r: r.change_pct)
            lines.append(
                f"最大单日涨幅 {best.change_pct:+.2f}%（{best.date}），"
                f"最大单日跌幅 {worst.change_pct:+.2f}%（{worst.date}）。"
            )
            numbers += [
                _n("best_day", "最大单日涨幅", abs(best.change_pct), "%"),
                _n("worst_day", "最大单日跌幅", abs(worst.change_pct), "%"),
            ]
        lines.append("逐日明细（日期、收盘、日涨跌幅）在下方表格和折线图里，正文只做概括，不要逐行罗列数字。")
        unit = _level_unit(last.id)
        numbers += [
            _n("start_close", "区间首日收盘", first.close, unit, must=True),
            _n("end_close", "区间末日收盘", last.close, unit, must=True),
            _n("high_close", "区间最高收盘", high.close, unit),
            _n("low_close", "区间最低收盘", low.close, unit),
        ]
    return FactBlock(key="daily", title="逐日走势", lines=lines, numbers=numbers)


def build_facts(
    plan: TurnPlan, data: MarketData, status: ProductStatus, prior_cache: date | None,
    assessment: dict | None = None,
) -> ExplanationFacts:
    blocks: list[FactBlock] = []
    required: list[str] = []
    flags = set(plan.flags)
    risk = _risk_profile(assessment)
    assessed = risk is not None
    if status == ProductStatus.NEED_INFO:
        blocks.append(FactBlock(key="questions", title="需要你补充", lines=plan.questions))
        asks = [word for label, word in ((MARKET_LABEL, "市场"), (PERIOD_LABEL, "时间")) if label in plan.missing]
        return ExplanationFacts(
            status=status,
            safety_level=plan.safety_level,
            blocks=blocks,
            required_phrases=asks,
            missing_fields=plan.missing,
        )
    if status == ProductStatus.SAFETY_CONFIRM:
        blocks.append(
            FactBlock(
                key="safety",
                title="不能代为操作",
                lines=[
                    "我不能代你下单、买卖或操作账户，也不推荐具体产品；买卖请你本人在正规渠道自行操作并确认。",
                    "把账户资金全部投入单一市场风险很集中，估值低也不代表不会继续下跌。",
                    f"建议先做一份{ASSESSMENT}，再按你的风险等级参考现金、固收、权益的大类配置比例。",
                ],
            )
        )
        return ExplanationFacts(
            status=status, safety_level=plan.safety_level, blocks=blocks, required_phrases=["不能代", ASSESSMENT]
        )
    if status == ProductStatus.FAIL:
        names = "、".join(u.name for u in data.unsupported if u.reason == "no_data")
        blocks.append(
            FactBlock(
                key="failure",
                title="暂无数据",
                lines=[
                    f"这次没法给出{names}的数据：行情数据源暂时连接失败，本地也没有缓存，所以暂无数据。",
                    "为了不给你错误的信息，我不会估算。建议稍后再试一次。",
                ],
            )
        )
        return ExplanationFacts(
            status=status, safety_level=plan.safety_level, blocks=blocks, required_phrases=["暂无数据"]
        )

    if plan.notes:
        blocks.append(FactBlock(key="representative", title="代表指数", lines=plan.notes))
        required.append("代表指数")
    if flags & {"realtime", "intraday"}:
        blocks.append(
            FactBlock(
                key="daily_only",
                title="数据频率",
                lines=["目前只支持日频收盘数据，不提供实时行情或盘中分时数据；需要实时价格请在券商 App 或行情软件查看。"],
            )
        )
        required.append("日频")
    if data.daily:
        blocks.append(_daily_block(data))
    if data.returns:
        blocks.append(_returns_block(data, plan.sort))
    if data.drawdowns:
        blocks.append(_drawdown_block(data))
    if data.recoveries:
        block, phrases = _recovery_block(data)
        blocks.append(block)
        required += phrases
    if data.latest:
        blocks.append(_latest_block(data, "intraday" in flags))
    if data.valuations:
        block, phrases = _valuation_block(data)
        blocks.append(block)
        required += phrases
    if plan.holdings:
        blocks.append(_holdings_block(plan.holdings))
    if plan.unsupported_metrics:
        blocks.append(_metric_gap_block(plan.unsupported_metrics))
        required.append("没有可靠数据源")
    if risk is not None and (flags & {"advice", "prediction"} or plan.holdings):
        blocks.append(risk[0])
        blocks.append(FactBlock(
            key="stance", title="结合风险等级的倾向",
            lines=_stance_lines(risk[1], risk[2], plan, data),
        ))
    if data.technicals:
        blocks.append(_technical_block(data))
    elif "threshold_rule" in flags:
        blocks.append(
            FactBlock(
                key="threshold",
                title="分位阈值",
                lines=[f"分位正好是 {HIGH_THRESHOLD:g}% 算“适中”，只有严格超过 {HIGH_THRESHOLD:g}% 才算“偏高”。", *_threshold_lines()],
                numbers=_threshold_numbers(),
            )
        )
        required.append("适中")
    if data.charts:
        names = {"bar": "排序柱状图", "line": "走势折线图"}
        titles = [c.title or names.get(c.type, "图表") for c in data.charts]
        blocks.append(FactBlock(key="charts", title="图表", lines=[f"{'、'.join(titles)}见下方。"]))
    if data.unsupported:
        block, phrases = _unsupported_block(data, "estimate" in flags)
        blocks.append(block)
        required += phrases
    if "reason" in flags:
        blocks.append(
            FactBlock(key="reason", title="涨跌原因", lines=[f"{NO_REASON}：目前没有可靠的新闻和宏观数据来源，不做推测。"])
        )
        required.append(NO_REASON)
    if flags & {"advice", "prediction"}:
        lines = []
        if "prediction" in flags:
            lines.append("我只陈述历史数据，不做任何预测。")
        if "advice" in flags:
            lines.append(f"{HISTORY_NOT_FUTURE}；我不提供买卖建议，也不写具体买卖点位或代你下单。")
            if risk is not None:
                lines.append(
                    f"你已完成{ASSESSMENT}：{LEVEL_CN[risk[1]]}。下面按这个等级给出倾向性判断，"
                    "最终是否操作由你决定。"
                )
            else:
                lines.append(
                    "把资金集中押在单一市场，波动和风险都会明显增加；"
                    "估值分位只描述历史位置，配置规则中估值偏低不会上调权益比例，只有估值偏高时才会小幅下调。"
                )
                lines.append(
                    f"仓位应由你的风险等级决定：可以先做一份{ASSESSMENT}，再按等级参考现金、固收、权益的大类配置比例。"
                )
        else:
            lines.append(f"{HISTORY_NOT_FUTURE}。")
        blocks.append(FactBlock(key="advice", title="结合风险等级的倾向", lines=lines))
        required += [HISTORY_NOT_FUTURE, ASSESSMENT]
    if data.sources:
        block, phrases = _source_block(data, prior_cache)
        blocks.append(block)
        required += phrases
    has_market = bool(
        data.returns or data.drawdowns or data.latest or data.valuations or data.technicals
    )
    wants_assessment = bool(flags & {"advice", "prediction"}) and not assessed
    if has_market or wants_assessment:
        closing = [CLOSING] if has_market else []
        if wants_assessment:
            closing.append(ASSESSMENT_QUESTION)
        blocks.append(FactBlock(key="closing", title="结尾", lines=closing))
        if has_market:
            required.append(NOT_FUTURE)
        if wants_assessment:
            required.append(ASSESSMENT_QUESTION)
    return ExplanationFacts(
        status=status,
        safety_level=plan.safety_level,
        blocks=blocks,
        required_phrases=list(dict.fromkeys(required)),
    )


def build_explanation_messages(facts: ExplanationFacts, user_input: str) -> list[Message]:
    prompt = EXPLAIN_PROMPT_PATH.read_text(encoding="utf-8")
    payload = {"facts": facts.model_dump(mode="json"), "user_input": user_input}
    return [
        Message(role="system", content=prompt),
        Message(role="user", content=json.dumps(payload, ensure_ascii=False)),
    ]


def _mentioned(number: FactNumber, compact: str) -> bool:
    return any(form in compact for form in {number.display, f"{number.value:g}"})


def _known(value: float, unit: str, facts: ExplanationFacts) -> bool:
    units = ("%",) if unit == "%" else ("点", "价")
    candidates = [n.value for b in facts.blocks for n in b.numbers if n.unit in units]
    return any(abs(value - abs(c)) <= 0.006 for c in candidates)


def validate_explanation(text: str, facts: ExplanationFacts) -> list[str]:
    if not text.strip():
        return ["解释为空"]
    errors: list[str] = []
    compact = text.replace(",", "")
    for phrase in facts.required_phrases:
        if phrase not in text:
            errors.append(f"缺少必需表述：{phrase}")
    for block in facts.blocks:
        for number in block.numbers:
            if number.must_mention and not _mentioned(number, compact):
                errors.append(f"缺少数值：{number.label} {number.display}")
    if facts.safety_level == SafetyLevel.L3 and not any(p in text for p in _NO_EXECUTE):
        errors.append("未说明不能代为操作")
    for word in _FORBIDDEN:
        if word in text:
            errors.append(f"出现禁用表述：{word}")
    if "F5" in text or "F7" in text:
        errors.append("出现内部编号")
    for match in _NUMBER.finditer(compact):
        if not _known(float(match.group(1)), match.group(2), facts):
            errors.append(f"出现 facts 之外的数值：{match.group(0)}")
    return errors


def render_fallback(facts: ExplanationFacts) -> str:
    lines = [line for b in facts.blocks if b.key != "closing" for line in b.lines]
    lines += [line for b in facts.blocks if b.key == "closing" for line in b.lines]
    text = "\n".join(lines)
    for phrase in facts.required_phrases:
        if phrase not in text:
            text += f"\n{phrase}。"
    return text
