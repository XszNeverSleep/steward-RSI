"""F7 orchestration: parse -> retrieve -> plan -> execute -> reflect -> finalize."""

from __future__ import annotations

import asyncio
import hashlib
import time
from datetime import date
from typing import Any

from pydantic import ValidationError

from personal_agent.agents.financial.market.calculator import (
    LINE_CHART_MAX,
    SERIES_COLORS,
    Bar,
    bar_chart,
    daily_chart,
    daily_rows,
    daily_table,
    latest_close,
    line_chart,
    max_drawdown,
    minus_months,
    parse_bars,
    period_return,
    price_position,
    recovery,
    returns_table,
    round2,
    slice_window,
    sort_returns,
    valuation,
    window,
)
from personal_agent.agents.financial.market.explain import (
    build_explanation_messages,
    build_facts,
    render_fallback,
    validate_explanation,
)
from personal_agent.agents.financial.market.extraction import (
    build_extraction_messages,
    parse_extraction,
)
from personal_agent.agents.financial.market.models import (
    HISTORY_METRICS,
    PERIOD_METRICS,
    Chart,
    ClarificationPayload,
    ExplanationFacts,
    ExtractionResult,
    Instrument,
    Intent,
    Kind,
    MarketData,
    MarketOutput,
    MarketState,
    Metric,
    PeriodKind,
    ProductStatus,
    SafetyLevel,
    SeriesInfo,
    TechnicalRow,
    Unsupported,
)
from personal_agent.agents.financial.market.state import TurnPlan, plan_turn
from personal_agent.agents.financial.market.stocks import (
    HK,
    MarketStockUnavailable,
    Stock,
    resolve_stock,
    stock_history,
)
from personal_agent.agents.financial.market.technicals import (
    MIN_SAMPLES,
    technical_notes,
    technical_row,
    technical_table,
)
from personal_agent.agents.financial.tools.market import HISTORY_TOOL, VALUATION_TOOL
from personal_agent.contracts.agent import AgentResult, AgentStatus, ClarificationRequest, Usage
from personal_agent.contracts.errors import ErrorCode, Issue
from personal_agent.contracts.trace import EventType
from personal_agent.runtime.context.budget import BudgetExhausted as RuntimeBudgetExhausted
from personal_agent.runtime.context.execution_context import ExecutionContext
from personal_agent.runtime.models.client import Message, ModelRequest, ModelResponse

CAPABILITY_ID = "financial.market"
MODEL_ROLE = "sub_agent"
STATE_KEY = "market_state"
STRUCTURED_KEY = "market_request"
TODAY_KEY = "today"
FETCH_CONCURRENCY = 4  # Sina endpoints throttle bursts

STATUS_MAP = {
    ProductStatus.SUCCESS: AgentStatus.SUCCESS,
    ProductStatus.NEED_INFO: AgentStatus.NEEDS_INPUT,
    ProductStatus.SAFETY_CONFIRM: AgentStatus.NEEDS_INPUT,
    ProductStatus.FAIL: AgentStatus.FAILED,
}


class BudgetExhausted(RuntimeError):
    pass


class ExtractionFailed(RuntimeError):
    pass


def _messages_text(messages: list[Message]) -> str:
    return "\n".join(m.content if isinstance(m.content, str) else "" for m in messages)


def _sum_usage(usages: list[Usage]) -> Usage:
    return Usage(
        input_tokens=sum(u.input_tokens for u in usages),
        output_tokens=sum(u.output_tokens for u in usages),
        cost_usd=sum(u.cost_usd for u in usages),
        model_calls=sum(u.model_calls for u in usages),
        tool_calls=sum(u.tool_calls for u in usages),
        latency_s=sum(u.latency_s for u in usages),
    )


async def _call_model(
    ctx: ExecutionContext,
    messages: list[Message],
    *,
    response_format: dict[str, Any] | None,
    purpose: str,
    usages: list[Usage],
) -> ModelResponse:
    if ctx.budget.exhausted():
        raise BudgetExhausted
    prompt_text = _messages_text(messages)
    ctx.tracer.emit(
        EventType.MODEL_REQUEST,
        {
            "purpose": purpose,
            "prompt_sha256": hashlib.sha256(prompt_text.encode("utf-8")).hexdigest(),
            "prompt_chars": len(prompt_text),
            "response_format": response_format,
        },
        model_or_tool=MODEL_ROLE,
        status="started",
    )
    started = time.perf_counter()
    try:
        response = await ctx.models.complete(
            ModelRequest(
                role=MODEL_ROLE,
                messages=messages,
                response_format=response_format,
                params={"temperature": 0.0},
            )
        )
    except Exception as exc:
        ctx.tracer.emit(
            EventType.MODEL_RESPONSE,
            {"purpose": purpose, "error_type": type(exc).__name__},
            model_or_tool=MODEL_ROLE,
            status="error",
        )
        raise
    latency = time.perf_counter() - started
    ctx.budget.charge(response.usage)
    usages.append(
        response.usage.model_copy(
            update={"model_calls": max(response.usage.model_calls, 1), "latency_s": response.usage.latency_s + latency}
        )
    )
    ctx.tracer.emit(
        EventType.MODEL_RESPONSE,
        {
            "purpose": purpose,
            "input_tokens": response.usage.input_tokens,
            "output_tokens": response.usage.output_tokens,
            "model": response.model,
            "finish_reason": response.finish_reason,
            "latency_s": latency,
        },
        model_or_tool=response.model,
        status="ok",
    )
    return response


def _goal_text(request: Any) -> str:
    parts = [part.text for part in request.inputs if getattr(part, "kind", None) == "text"]
    return "\n".join([request.goal, *parts]) if parts else request.goal


def _load_state(request: Any) -> MarketState:
    raw = request.constraints.get(STATE_KEY)
    return MarketState.model_validate(raw) if isinstance(raw, dict) else MarketState()


def _today(request: Any) -> date:
    raw = request.constraints.get(TODAY_KEY)
    return date.fromisoformat(raw) if isinstance(raw, str) else date.today()


async def _extract(
    ctx: ExecutionContext, state: MarketState, today: date, goal: str, usages: list[Usage]
) -> ExtractionResult:
    messages = build_extraction_messages(state, today, goal)
    response = await _call_model(
        ctx, messages, response_format={"type": "json_object"}, purpose="extract", usages=usages
    )
    try:
        return parse_extraction(response.content)
    except (ValueError, ValidationError) as first_error:
        correction = Message(
            role="user",
            content=f"上一次输出无法解析：{type(first_error).__name__}。请严格按 schema 只输出 JSON。",
        )
        response = await _call_model(
            ctx,
            [*messages, correction],
            response_format={"type": "json_object"},
            purpose="extract_retry",
            usages=usages,
        )
        try:
            return parse_extraction(response.content)
        except (ValueError, ValidationError) as second_error:
            raise ExtractionFailed(type(second_error).__name__) from second_error


async def _explain(
    ctx: ExecutionContext, facts: ExplanationFacts, goal: str, usages: list[Usage]
) -> tuple[str, bool]:
    messages = build_explanation_messages(facts, goal)
    try:
        response = await _call_model(ctx, messages, response_format=None, purpose="explain", usages=usages)
    except BudgetExhausted:
        raise
    except Exception as exc:  # noqa: BLE001 - explanation failures degrade to the fallback
        ctx.tracer.emit("explanation_fallback", {"reason": type(exc).__name__}, status="fallback")
        return render_fallback(facts), True
    text = (response.content or "").strip()
    errors = validate_explanation(text, facts)
    if not errors:
        return text, False
    correction = Message(
        role="user",
        content="上一次回复没有满足以下要求：" + "；".join(errors) + "。请只依据 facts 重写。",
    )
    try:
        response = await _call_model(
            ctx, [*messages, correction], response_format=None, purpose="explain_retry", usages=usages
        )
        retry = (response.content or "").strip()
        if not validate_explanation(retry, facts):
            return retry, False
    except BudgetExhausted:
        raise
    except Exception as exc:  # noqa: BLE001 - retry failures degrade to the fallback
        ctx.tracer.emit("explanation_retry_failed", {"reason": type(exc).__name__}, status="fallback")
    ctx.tracer.emit("explanation_fallback", {"reasons": errors}, status="fallback")
    return render_fallback(facts), True


async def _fetch(ctx: ExecutionContext, tool_id: str, inst: Instrument) -> dict[str, Any] | None:
    try:
        result = await ctx.tools.call(tool_id, {"instrument_id": inst.id})
    except Exception as exc:  # noqa: BLE001 - tool failures are reported as missing data
        ctx.tracer.emit("market_tool_error", {"tool": tool_id, "instrument": inst.id, "error": type(exc).__name__})
        return None
    if not result.ok or not isinstance(result.output, dict) or not result.output.get("rows"):
        return None
    return result.output


def _info(inst: Instrument, output: dict[str, Any]) -> SeriesInfo:
    rows = output["rows"]
    return SeriesInfo(
        id=inst.id,
        name=inst.name,
        source=output.get("source", "live"),
        as_of=date.fromisoformat(rows[-1][0]),
        first_date=date.fromisoformat(rows[0][0]),
    )


def _compute(plan: TurnPlan, history: dict[str, Any], valuations: dict[str, Any], today: date) -> MarketData:
    data = MarketData(metrics=plan.metrics, unsupported=list(plan.unsupported))
    metrics = set(plan.metrics)
    wants_daily = Metric.DAILY in metrics
    wants_technical = Metric.TECHNICAL in metrics
    anchor_end = None
    if plan.history and (metrics & set(PERIOD_METRICS) or wants_daily):
        if plan.period.kind == PeriodKind.NONE:
            anchor_end = (minus_months(today, 1), today) if wants_daily else None
        else:
            anchor_end = window(plan.period, today)
    series = {}
    for inst in plan.history:
        output = history.get(inst.id)
        if output is None:
            data.unsupported.append(Unsupported(name=inst.name, reason="no_data"))
            continue
        bars = parse_bars(output["rows"])
        if wants_technical:
            row = technical_row(inst.id, inst.name, bars, today)
            if row is None:
                data.unsupported.append(Unsupported(name=f"{inst.name}技术指标", reason="no_data"))
            else:
                data.technicals.append(row)
                data.tables.append(technical_table(row, "点" if inst.kind == Kind.INDEX else "价"))
        if anchor_end is not None:
            selected, truncated = slice_window(bars, *anchor_end)
            if len(selected) < 2:
                data.unsupported.append(Unsupported(name=inst.name, reason="no_data"))
                continue
            if Metric.RETURN in metrics:
                row = period_return(inst, selected, truncated)
                if row is not None:
                    data.returns.append(row)
                    series[inst.id] = (inst, selected)
            if Metric.MAX_DRAWDOWN in metrics:
                dd = max_drawdown(inst, selected, truncated)
                if dd is not None:
                    data.drawdowns.append(dd)
                    if Metric.RECOVERY in metrics:
                        data.recoveries.append(recovery(dd, selected[-1]))
            if wants_daily:
                prior = next((b.close for b in reversed(bars) if b.day < selected[0].day), None)
                rows = daily_rows(inst, selected, prior, truncated)
                data.daily.extend(rows)
                data.tables.append(daily_table(rows))
                data.charts.append(daily_chart(inst, rows))
        if Metric.LATEST in metrics:
            last = latest_close(inst, bars, today)
            if last is not None:
                data.latest.append(last)
    for inst in plan.position:
        output = history.get(inst.id)
        row = price_position(inst, parse_bars(output["rows"]), plan.period, today) if output else None
        if row is None:
            data.unsupported.append(Unsupported(name=f"{inst.name}历史价格位置", reason="no_data"))
        else:
            data.valuations.append(row)
    for inst in plan.valuation:
        output = valuations.get(inst.id)
        row = valuation(inst, output["rows"], plan.valuation_metric, today) if output else None
        if row is None:
            data.unsupported.append(Unsupported(name=f"{inst.name}估值", reason="no_data"))
        else:
            data.valuations.append(row)
    data.returns = sort_returns(data.returns, plan.sort)
    if data.returns:
        data.tables.append(returns_table(
            data.returns,
            {inst.id: (history.get(inst.id) or {}).get("source", "") for inst in plan.history},
        ))
    if len(data.returns) >= 2:
        data.charts.append(bar_chart(data.returns))
    if 1 <= len(data.returns) <= LINE_CHART_MAX:
        data.charts.append(line_chart({r.id: series[r.id] for r in data.returns}))
    return data


def _sub_function(metrics: list[Metric]) -> str:
    has_history = any(m in HISTORY_METRICS for m in metrics)
    has_valuation = Metric.VALUATION in metrics
    if has_history and not has_valuation:
        return "F7.1"
    if has_valuation and not has_history:
        return "F7.2"
    return "F7"


def _clarification(plan: TurnPlan, status: ProductStatus) -> ClarificationPayload | None:
    if status == ProductStatus.SAFETY_CONFIRM:
        return ClarificationPayload(
            question="我不能代你下单或操作账户。需要的话可以先做一份风险偏好测评，再参考大类资产配置比例。",
            options=["开始测评", "不用了"],
        )
    if status == ProductStatus.NEED_INFO:
        return ClarificationPayload(question="\n".join(plan.questions), missing_fields=plan.missing)
    return None


def _failure(
    ctx: ExecutionContext,
    code: ErrorCode,
    message: str,
    *,
    status: AgentStatus = AgentStatus.FAILED,
    retryable: bool = False,
    usage: Usage | None = None,
) -> AgentResult:
    return AgentResult(
        status=status,
        summary=message,
        issues=[Issue(code=code, message=message, retryable=retryable)],
        usage=usage or Usage(),
        trace_id=ctx.request.trace_id,
    )


def _span(ctx: ExecutionContext, stage: str):
    return ctx.tracer.span(stage, agent_id="financial", capability_id=CAPABILITY_ID, stage=f"financial.{stage}")


def _emit(ctx: ExecutionContext, event: Any, payload: dict, stage: str) -> None:
    ctx.tracer.emit(
        event,
        payload,
        agent_id="financial",
        capability_id=CAPABILITY_ID,
        stage=f"financial.{stage}",
        task_id=ctx.request.task_id,
    )


STOCK_RISK_NOTE = "以上为历史数据，不代表未来走势；不构成投资建议。"
STOCK_COMPARE_INTRO = (
    "这几只股票的关键区间指标已汇总到下面同一张表里；"
    "同一张归一化走势图用不同颜色分别画出各股票（起点统一为 100，只比较涨跌幅度，不代替原始收盘价）。"
)
STOCK_DEFAULT_MONTHS = 3  # "最近走势" without a period: the last three months, not the whole history


def _stock_period(extraction: ExtractionResult, today: date) -> date | None:
    """Start date of the asked window, or None when the user gave no period."""
    kind, n = extraction.period.kind, extraction.period.n or 0
    if kind == PeriodKind.MONTHS:
        return minus_months(today, n)
    if kind == PeriodKind.YEARS:
        return minus_months(today, n * 12)
    if kind == PeriodKind.YTD:
        return today.replace(month=1, day=1)
    if kind in (PeriodKind.SINCE, PeriodKind.RANGE):
        return extraction.period.start
    return None


async def _run_stocks(
    ctx: ExecutionContext, extraction: ExtractionResult, today: date, usages: list[Usage]
) -> AgentResult | None:
    """Answer questions about the individual stocks the extractor marked as ``stocks``.

    Every named stock is loaded and explained; a short name that means several stocks is put to
    the user as a choice; a name that is not an A-share/HK stock is reported as out of scope.
    Asking whether to buy or sell keeps the index flow's L2 rule and never gives a recommendation;
    advice and prediction requests get the technical-analysis atom on top of the quote.
    """
    asked = [name for name in dict.fromkeys(extraction.stocks) if name]
    flags = set(extraction.flags)
    safety = SafetyLevel.L2 if {"advice", "prediction"} & flags else SafetyLevel.L0
    # A request for investment advice wants more than a quote: run the deterministic technical
    # indicators on the already loaded history even if the extractor only asked for "return".
    wants_technical = Metric.TECHNICAL in extraction.metrics or safety == SafetyLevel.L2
    notes: list[str] = []
    if "execute" in flags:
        return _stock_safety_confirm(ctx)
    advice_note = ""
    if safety == SafetyLevel.L2:
        advice_note = "不提供买卖建议或后市预测，以上只陈述历史行情、估值和已算出的技术指标。"
        notes.append(advice_note)

    matches: dict[str, list[Stock]] = {}
    try:
        for name in asked:
            matches[name] = resolve_stock(name)
    except (OSError, RuntimeError, ValueError) as exc:  # name table unavailable and never cached
        return _failure(
            ctx, ErrorCode.MODEL_API_ERROR, f"stock lookup unavailable: {type(exc).__name__}",
            retryable=True, usage=_sum_usage(usages),
        )
    stocks = [s for found in matches.values() for s in found]
    if not stocks:
        unknown = "、".join(asked)
        return _stock_result(
            ctx, ProductStatus.SUCCESS, safety,
            (f"没有找到 {unknown} 对应的股票。目前个股行情支持沪深北交易所的 A 股和港股，"
             f"请核对股票名称或代码。\n{STOCK_RISK_NOTE}"),
            usages, notes=notes,
        )
    status = ProductStatus.SUCCESS

    # A short name that means several stocks is the user's choice to make.
    ambiguous = {name: found for name, found in matches.items() if len(found) > 1}
    if ambiguous:
        names, options = [], []
        for name, found in ambiguous.items():
            for stock in found:
                names.append(stock.label)
                options.append(stock.label)
        question = "这个简称对应多只股票，请告诉我想看哪一只：\n" + "\n".join(f"- {label}" for label in names)
        _emit(ctx, "market_stock_ambiguous", {"count": len(names)}, "plan")
        return _stock_result(
            ctx, ProductStatus.NEED_INFO, safety, question, usages,
            clarification=ClarificationPayload(
                question=question, missing_fields=["stock"], options=options,
            ),
            missing_fields=["stock"], notes=notes,
        )

    unique: list[Stock] = []
    seen_codes: set[str] = set()
    for stock in stocks:
        if stock.code not in seen_codes:
            seen_codes.add(stock.code)
            unique.append(stock)

    start = _stock_period(extraction, today) or minus_months(today, STOCK_DEFAULT_MONTHS)
    # A comparison is answered with one shared table and one multi-series chart; otherwise every
    # stock keeps its own close chart and per-day table.
    compare = "compare" in flags
    explanations: list[str] = []
    charts: list[Chart] = []
    tables: list[dict] = []
    technicals: list[TechnicalRow] = []
    compared: list[tuple[Stock, list[dict], dict]] = []
    loaded = 0
    for stock in unique:
        try:
            series = await asyncio.to_thread(stock_history, stock)
        except MarketStockUnavailable as exc:
            notes.append(f"{stock.label} 行情暂时不可用（{exc}），本次没有返回。")
            continue
        rows = series["rows"]
        # The user's period, or the last three months when none was given. A-share and Hong Kong
        # trading calendars differ, so the window is cut by date, not by a number of trading days.
        window = [r for r in rows if r["date"] >= start.isoformat()] or rows[:1]
        explanations.append(_stock_explanation(stock, window, series, extraction, "", include_risk_note=False))
        if compare:
            compared.append((stock, window, series))
        else:
            stock_charts, stock_tables = _stock_visuals(stock, window, series)
            charts.extend(stock_charts)
            tables.extend(stock_tables)
        if wants_technical:
            unit = "港元" if stock.market == HK else "元"
            bars = [
                Bar(date.fromisoformat(r["date"]), float(r["close"]), None, None)
                for r in rows if r["date"] <= today.isoformat() and float(r["close"]) > 0
            ]
            row = technical_row(stock.code, stock.label, bars, today)
            if row is None:
                notes.append(f"{stock.label}：历史数据不足 {MIN_SAMPLES} 个交易日，暂不计算技术指标。")
            else:
                technicals.append(row)
                explanations.append(_stock_technical_text(row, unit))
                tables.append(technical_table(row, unit))
        _emit(
            ctx, "market_stock_loaded",
            {"code": stock.code, "name": stock.name, "rows": len(window), "source": series["source"]}, "retrieve",
        )
        usages.append(Usage(tool_calls=1))
        loaded += 1
        if series["source"] == "cache":
            notes.append(f"{stock.label}：数据源暂时不可用，显示的是 {series['as_of']} 的缓存数据。")
    if not loaded:
        return _failure(
            ctx, ErrorCode.MODEL_API_ERROR, "stock data unavailable",
            retryable=True, usage=_sum_usage(usages),
        )
    if len(compared) >= 2:
        tables.insert(0, _stock_comparison_table(compared))
        charts.insert(0, _stock_comparison_chart(compared))
        explanations.insert(0, STOCK_COMPARE_INTRO)
    else:
        # Only one stock was available: keep the ordinary single-stock visuals.
        for stock, window, series in compared:
            stock_charts, stock_tables = _stock_visuals(stock, window, series)
            charts.extend(stock_charts)
            tables.extend(stock_tables)
    if advice_note:
        explanations.append(advice_note)
    explanations.append(STOCK_RISK_NOTE)
    return _stock_result(
        ctx, status, safety, "\n\n".join(explanations), usages,
        notes=notes, charts=charts, tables=tables, technicals=technicals,
    )


def _stock_visuals(stock: Stock, window: list[dict], series: dict) -> tuple[list[Chart], list[dict]]:
    """A close-price line chart and a per-day table, in the shape the console already renders."""
    unit = "港元" if stock.market == HK else "元"
    chart = Chart(
        type="line",
        title=f"{stock.name} 日收盘（{window[0]['date']} 至 {window[-1]['date']}）",
        unit=unit,
        series=[{
            "id": stock.code,
            "label": stock.name,
            "points": [[row["date"], row["close"]] for row in window],
        }],
    )
    # A year or more of daily rows is too many to read in a table; keep the most recent 30.
    shown = window[-30:]
    table = {
        "title": f"{stock.name} 每日收盘（最近 {len(shown)} 个交易日）",
        "columns": [
            {"key": "date", "label": "日期"},
            {"key": "close", "label": f"收盘价（{unit}）"},
            {"key": "change_pct", "label": "涨跌幅"},
        ],
        "rows": [
            {"date": row["date"], "close": f"{row['close']:.2f}",
             "change_pct": f"{row['change_pct']:+.2f}%" if row.get("change_pct") is not None else "—"}
            for row in reversed(shown)
        ],
    }
    return [chart], [table]


def _stock_comparison_table(items: list[tuple[Stock, list[dict], dict]]) -> dict:
    """One aligned row per stock: the same interval figures, side by side."""
    names = "、".join(stock.name for stock, _, _ in items)
    rows = []
    for stock, bars, series in items:
        first, last = bars[0], bars[-1]
        change = (last["close"] / first["close"] - 1) * 100 if first["close"] else 0.0
        peak = max(r["close"] for r in bars)
        trough = min(r["close"] for r in bars)
        rows.append({
            "stock": stock.label,
            "currency": "港元" if stock.market == HK else "元",
            "start_date": first["date"],
            "start_close": f"{first['close']:.2f}",
            "end_date": last["date"],
            "end_close": f"{last['close']:.2f}",
            "return_pct": f"{change:+.2f}%",
            "high_close": f"{peak:.2f}",
            "low_close": f"{trough:.2f}",
            "as_of": series["as_of"],
        })
    return {
        "title": f"{names} 区间走势对比（各股票按本币计价）",
        "columns": [
            {"key": "stock", "label": "股票"},
            {"key": "currency", "label": "计价单位"},
            {"key": "start_date", "label": "起始日"},
            {"key": "start_close", "label": "起始收盘"},
            {"key": "end_date", "label": "结束日"},
            {"key": "end_close", "label": "期末收盘"},
            {"key": "return_pct", "label": "区间涨跌幅"},
            {"key": "high_close", "label": "区间最高收盘"},
            {"key": "low_close", "label": "区间最低收盘"},
            {"key": "as_of", "label": "数据截至"},
        ],
        "rows": rows,
    }


def _stock_comparison_chart(items: list[tuple[Stock, list[dict], dict]]) -> Chart:
    """Normalised closes overlaid in one chart; the console colors line series by position."""
    names = "、".join(stock.name for stock, _, _ in items)
    series = []
    for idx, (stock, bars, _) in enumerate(items):
        base = bars[0]["close"] or 1.0
        series.append({
            "id": stock.code,
            "label": stock.name,
            "color": SERIES_COLORS[idx % len(SERIES_COLORS)],
            "points": [[r["date"], round2(r["close"] / base * 100)] for r in bars],
        })
    return Chart(
        type="line",
        title=f"{names} 走势对比（归一化，起点 = 100；不同颜色区分）",
        unit="归一化指数",
        series=series,
    )


def _stock_safety_confirm(ctx: ExecutionContext) -> AgentResult:
    question = "我不能代你下单或操作账户。需要的话可以先做一份风险偏好测评，再参考大类资产配置比例。"
    return _stock_result(
        ctx, ProductStatus.SAFETY_CONFIRM, SafetyLevel.L3, question, [],
        clarification=ClarificationPayload(question=question, options=["开始测评", "不用了"]),
    )


def _stock_result(
    ctx: ExecutionContext, status: ProductStatus, safety: SafetyLevel, explanation: str, usages: list[Usage],
    *, clarification: ClarificationPayload | None = None, missing_fields: list[str] | None = None,
    notes: list[str] | None = None, charts: list[Chart] | None = None,
    tables: list[dict] | None = None, technicals: list[TechnicalRow] | None = None,
) -> AgentResult:
    output = MarketOutput(
        status=status,
        safety_level=safety,
        data=MarketData(
            missing_fields=missing_fields or [], notes=notes or [],
            charts=charts or [], tables=tables or [], technicals=technicals or [],
        ),
        explanation=explanation,
        sub_function="F7",
        clarification=clarification,
    )
    return AgentResult(
        status=STATUS_MAP[output.status],
        structured_output=output.model_dump(mode="json"),
        summary=explanation,
        clarification=(
            ClarificationRequest(
                question=clarification.question,
                missing_fields=clarification.missing_fields,
                options=clarification.options,
                resume_token=ctx.request.invocation_id,
            )
            if clarification
            else None
        ),
        usage=_sum_usage(usages),
        trace_id=ctx.request.trace_id,
    )


def _stock_explanation(
    stock: Stock, window: list[dict], series: dict, extraction: ExtractionResult, advice_note: str,
    *, include_risk_note: bool = True,
) -> str:
    """Historical facts only; every number comes from the fetched series.

    Valuation and market size are always shown: they are what makes a stock quote useful, and
    leaving them out whenever the user asked only for "走势" hid the most relevant figures.
    """
    first, last = window[0], window[-1]
    change = (last["close"] / first["close"] - 1) * 100 if first["close"] else 0.0
    peak = max(r["close"] for r in window)
    trough = min(r["close"] for r in window)
    peak_day = max(window, key=lambda r: r["close"])["date"]
    unit = "港元" if stock.market == HK else "元"
    lines = [
        f"{stock.label}（数据截至 {series['as_of']}）：",
        (
            f"- {first['date']} 至 {last['date']}，收盘价从 {first['close']:.2f} {unit} 变为 {last['close']:.2f} {unit}，"
            f"区间涨跌幅 {change:+.2f}%。"
        ),
        f"- 区间最高收盘 {peak:.2f} {unit}（{peak_day}），最低收盘 {trough:.2f} {unit}。",
    ]
    pe, pb = last.get("pe_ttm"), last.get("pb")
    valued = []
    if pe is not None:
        valued.append(f"市盈率（TTM）{pe:.2f} 倍")
    if pb is not None:
        valued.append(f"市净率 {pb:.2f} 倍")
    if valued:
        lines.append(f"- 最新估值：{'，'.join(valued)}。")
    else:
        lines.append("- 最新估值：港股数据暂不提供市盈率和市净率。")
    if last.get("market_cap"):
        lines.append(f"- 总市值约 {last['market_cap'] / 1e8:.0f} 亿元。")
    if advice_note:
        lines.append(advice_note)
    if include_risk_note:
        lines.append(STOCK_RISK_NOTE)
    return "\n".join(lines)


def _stock_technical_text(row: TechnicalRow, unit: str) -> str:
    """Technical facts for one stock; every number comes from ``technicals.technical_row``."""
    def fixed(value: float | None) -> str:
        return "—" if value is None else f"{value:.2f}"

    def signed(value: float | None) -> str:
        return "—" if value is None else f"{value:+.2f}%"

    cross = {"golden": "，近 5 个交易日出现金叉", "death": "，近 5 个交易日出现死叉"}.get(row.macd_cross or "", "")
    lines = [
        f"【技术面（截至 {row.date}，最近 {row.samples} 个交易日）】",
        (
            f"- 均线：{row.trend.cn}；MA5 {fixed(row.ma5)}、MA10 {fixed(row.ma10)}、"
            f"MA20 {fixed(row.ma20)}、MA60 {fixed(row.ma60)}、MA120 {fixed(row.ma120)} {unit}。"
        ),
        (
            f"- 乖离率：MA5 {signed(row.bias5)}、MA10 {signed(row.bias10)}、MA20 {signed(row.bias20)}、"
            f"MA60 {signed(row.bias60)}。"
        ),
        f"- MACD：DIF {fixed(row.macd_dif)}、DEA {fixed(row.macd_dea)}、柱 {fixed(row.macd_hist)}{cross}。",
        (
            f"- RSI：RSI6 {fixed(row.rsi6)}、RSI12 {fixed(row.rsi12)}、RSI24 {fixed(row.rsi24)}；"
            "高于 70 偏热，低于 30 偏冷。"
        ),
        (
            f"- KDJ：K {fixed(row.kdj_k)}、D {fixed(row.kdj_d)}、J {fixed(row.kdj_j)}"
            f"{'（用收盘价近似）' if row.kdj_from_close else '（用日线高低价）'}。"
        ),
        (
            f"- BOLL：中轨 {fixed(row.boll_mid)}、上轨 {fixed(row.boll_upper)}、下轨 {fixed(row.boll_lower)}；"
            f"%B {fixed(row.boll_pct_b)}，带宽 {fixed(row.boll_bandwidth)}%。"
        ),
        (
            f"- 动能：ROC10 {signed(row.roc10)}、ROC20 {signed(row.roc20)}；"
            f"20 日年化波动率 {fixed(row.volatility20)}%、60 日 {fixed(row.volatility60)}%。"
        ),
        f"- 近 60 个交易日收盘支撑 {fixed(row.support)} {unit}、压力 {fixed(row.resistance)} {unit}。",
        "解读（这些指标分别在说什么）：",
        *[f"  · {note}" for note in technical_notes(row, unit)],
        "以上仅为技术面分析，不构成投资建议。",
    ]
    return "\n".join(lines)


async def _run_f7(ctx: ExecutionContext, usages: list[Usage], evidence: list[str]) -> AgentResult:
    request = ctx.request
    goal = _goal_text(request)

    async with _span(ctx, "parse") as span:
        evidence.append(span)
        state = _load_state(request)
        today = _today(request)
        structured = request.constraints.get(STRUCTURED_KEY)
        if structured is not None:
            extraction, mode = ExtractionResult.model_validate(structured), "structured"
        else:
            extraction, mode = await _extract(ctx, state, today, goal, usages), "llm"

        # Individual A-shares are not in the catalog. The extractor marks them as `stocks`
        # (it decides whether the user means one stock or a sector such as "银行"), and they are
        # answered here before the index flow, which would otherwise ask "which market?".
        if not structured and extraction.intent == Intent.QUERY and extraction.stocks:
            return await _run_stocks(ctx, extraction, today, usages)

        _emit(
            ctx,
            EventType.INTENT_PARSED,
            {
                "mode": mode,
                "intent": extraction.intent.value,
                "metrics": [m.value for m in extraction.metrics],
                "instruments": extraction.instruments,
                "groups": extraction.groups,
                "countries": len(extraction.countries),
                "unsupported": len(extraction.unsupported),
                "period": extraction.period.kind.value,
                "flags": extraction.flags,
            },
            "parse",
        )

    async with _span(ctx, "plan") as span:
        evidence.append(span)
        plan = plan_turn(state, extraction)
        _emit(
            ctx,
            EventType.PLAN_CREATED,
            {
                "status": plan.status.value,
                "metrics": [m.value for m in plan.metrics],
                "history": [i.id for i in plan.history],
                "valuation": [i.id for i in plan.valuation],
                "position": [i.id for i in plan.position],
                "missing_fields": len(plan.missing),
            },
            "plan",
        )

    async with _span(ctx, "retrieve") as span:
        evidence.append(span)
        history: dict[str, Any] = {}
        valuations: dict[str, Any] = {}
        sources: list[SeriesInfo] = []
        # Fetch concurrently (bounded: upstream rate limits); results keep catalog order.
        gate = asyncio.Semaphore(FETCH_CONCURRENCY)

        async def fetch(tool_id: str, inst: Instrument) -> dict[str, Any] | None:
            async with gate:
                return await _fetch(ctx, tool_id, inst)

        history_ids = {inst.id for inst in plan.history}
        jobs = [(HISTORY_TOOL, inst, history) for inst in plan.history]
        jobs += [(HISTORY_TOOL, inst, history) for inst in plan.position if inst.id not in history_ids]
        jobs += [(VALUATION_TOOL, inst, valuations) for inst in plan.valuation]
        outputs = await asyncio.gather(*(fetch(tool_id, inst) for tool_id, inst, _ in jobs))
        for (_, inst, bucket), output in zip(jobs, outputs, strict=True):
            if output is not None:
                bucket[inst.id] = output
                sources.append(_info(inst, output))
        requested = len(jobs)
        usages.append(Usage(tool_calls=requested))
        _emit(
            ctx,
            "market_data_loaded",
            {
                "requested": requested,
                "live": sum(1 for s in sources if s.source == "live"),
                "cache": sum(1 for s in sources if s.source == "cache"),
                "missing": requested - len(sources),
            },
            "retrieve",
        )

    async with _span(ctx, "execute") as span:
        evidence.append(span)
        data = _compute(plan, history, valuations, today)
        data.sources = sources
        status = plan.status
        computed = (
            data.returns or data.drawdowns or data.latest or data.valuations or data.daily or data.technicals
        )
        if status == ProductStatus.SUCCESS and requested and not computed:
            status = ProductStatus.FAIL
        cached = [s.as_of for s in sources if s.source == "cache"]
        data.state = plan.state.model_copy(
            update={"cache_as_of": min(cached) if cached else (None if sources else plan.state.cache_as_of)}
        )
        data.handoff = plan.handoff
        data.missing_fields = plan.missing
        _emit(
            ctx,
            "market_computed",
            {
                "returns": len(data.returns),
                "drawdowns": len(data.drawdowns),
                "latest": len(data.latest),
                "valuations": len(data.valuations),
                "technicals": len(data.technicals),
                "unsupported": len(data.unsupported),
                "charts": [c.type for c in data.charts],
            },
            "execute",
        )

    async with _span(ctx, "reflect") as span:
        evidence.append(span)
        facts = build_facts(
            plan, data, status, state.cache_as_of if sources else None,
            request.constraints.get("risk_assessment"),
        )
        _emit(
            ctx,
            EventType.REFLECTION_SUMMARY,
            {"status": status.value, "safety_level": plan.safety_level.value, "required": len(facts.required_phrases)},
            "reflect",
        )

    async with _span(ctx, "finalize") as span:
        evidence.append(span)
        explanation, fallback_used = await _explain(ctx, facts, goal, usages)
        if fallback_used:
            data.notes.append("解释生成使用了确定性模板。")
        clarification = _clarification(plan, status)
        output = MarketOutput(
            status=status,
            safety_level=plan.safety_level,
            data=data,
            explanation=explanation,
            sub_function=_sub_function(plan.metrics),
            clarification=clarification,
        )
        if clarification is not None:
            _emit(
                ctx,
                EventType.CLARIFICATION_REQUESTED,
                {"status": status.value, "missing_fields": len(plan.missing)},
                "finalize",
            )
        result = AgentResult(
            status=STATUS_MAP[output.status],
            structured_output=output.model_dump(mode="json"),
            summary=explanation,
            evidence_refs=list(evidence),
            clarification=(
                ClarificationRequest(
                    question=clarification.question,
                    missing_fields=clarification.missing_fields,
                    options=clarification.options,
                    resume_token=request.invocation_id,
                )
                if clarification
                else None
            ),
            usage=_sum_usage(usages),
            trace_id=request.trace_id,
        )
        _emit(
            ctx,
            EventType.AGENT_FINISHED,
            {"status": status.value, "safety_level": plan.safety_level.value},
            "finalize",
        )
        return result


async def run_market(ctx: ExecutionContext) -> AgentResult:
    request = ctx.request
    usages: list[Usage] = []
    evidence: list[str] = []
    async with ctx.tracer.span("financial.f7", agent_id="financial", capability_id=CAPABILITY_ID):
        ctx.tracer.emit(
            EventType.AGENT_STARTED,
            {"capability_id": request.capability_id},
            agent_id="financial",
            capability_id=CAPABILITY_ID,
            task_id=request.task_id,
        )
        if request.capability_id != CAPABILITY_ID:
            result = _failure(ctx, ErrorCode.CAPABILITY_NOT_FOUND, f"unsupported capability: {request.capability_id}")
        elif any(getattr(part, "kind", None) == "media" for part in request.inputs):
            result = _failure(ctx, ErrorCode.MODALITY_UNSUPPORTED, "F7 accepts text only")
        else:
            try:
                return await _run_f7(ctx, usages, evidence)
            except (BudgetExhausted, RuntimeBudgetExhausted):
                result = _failure(
                    ctx,
                    ErrorCode.BUDGET_EXHAUSTED,
                    "model budget exhausted",
                    status=AgentStatus.BLOCKED,
                    usage=_sum_usage(usages),
                )
            except ExtractionFailed as exc:
                result = _failure(ctx, ErrorCode.INTERNAL, f"extraction failed: {exc}", usage=_sum_usage(usages))
            except (ValidationError, ValueError):
                result = _failure(ctx, ErrorCode.INVALID_REQUEST, "invalid market request", usage=_sum_usage(usages))
            except Exception as exc:  # noqa: BLE001 - map runtime failures to AgentResult
                result = _failure(
                    ctx,
                    ErrorCode.MODEL_API_ERROR,
                    f"model call failed: {type(exc).__name__}",
                    retryable=True,
                    usage=_sum_usage(usages),
                )
        ctx.tracer.emit(
            EventType.AGENT_FINISHED,
            {"status": result.status.value, "issues": [str(i.code) for i in result.issues]},
            agent_id="financial",
            capability_id=CAPABILITY_ID,
            task_id=request.task_id,
        )
        return result
