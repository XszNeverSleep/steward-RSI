"""Regression tests for the F7 market quotes and valuation capability.

Uses training-set cases and synthetic price series only. Held-out families
F7-07 / F7-08 / F7-10 (and C7-01-D5 / C7-02-D5) are not referenced.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from datetime import date, timedelta
from pathlib import Path

import pytest

from personal_agent.agents.financial.agent import FinancialAgent
from personal_agent.agents.financial.market.calculator import (
    LOW_THRESHOLD,
    daily_chart,
    daily_rows,
    daily_table,
    max_drawdown,
    minus_months,
    parse_bars,
    period_return,
    recovery,
    round2,
    slice_window,
    valuation,
    valuation_label,
    window,
)
from personal_agent.agents.financial.market.catalog import (
    catalog,
    expand_group,
    load_catalog,
    render_catalog,
    representative,
)
from personal_agent.agents.financial.market.explain import (
    build_facts,
    render_fallback,
    validate_explanation,
)
from personal_agent.agents.financial.market.models import (
    ExtractionResult,
    HoldingFact,
    Kind,
    MarketData,
    MarketState,
    Metric,
    PeriodKind,
    PeriodSpec,
    ProductStatus,
    SafetyLevel,
    TrendState,
    ValuationLabel,
    ValuationMetric,
    ValuationRow,
)
from personal_agent.agents.financial.market.state import (
    MARKET_LABEL,
    PERIOD_LABEL,
    plan_turn,
)
from personal_agent.agents.financial.market.technicals import (
    technical_notes,
    technical_row,
    technical_table,
)
from personal_agent.agents.financial.tools.market import (
    HISTORY_TOOL,
    TOOLS,
    VALUATION_TOOL,
    MarketDataUnavailable,
    index_valuation,
    market_history,
)
from personal_agent.contracts.agent import AgentStatus
from personal_agent.contracts.errors import ErrorCode, Issue
from personal_agent.runtime.tools.executor import ToolResult

pytestmark = pytest.mark.capability("financial.market")

CAPABILITY_ID = "financial.market"
REPO_ROOT = Path(__file__).resolve().parents[3]
MOCK_DIR = REPO_ROOT / "data/mock/financial/market"
TODAY = date(2026, 11, 19)
FALLBACK_NOTE = "解释生成使用了确定性模板。"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def business_days(start: date, end: date) -> list[date]:
    days, day = [], start
    while day <= end:
        if day.weekday() < 5:
            days.append(day)
        day += timedelta(days=1)
    return days


def series(start: date, end: date, *, base: float = 100.0, step: float = 0.1, skip: set[date] | None = None):
    """Synthetic rows [[iso, close, high, low]] growing by `step` per business day."""
    rows = []
    for i, day in enumerate(d for d in business_days(start, end) if d not in (skip or set())):
        close = round(base + step * i, 4)
        rows.append([day.isoformat(), close, close + 1, close - 1])
    return rows


def from_closes(start: date, closes: list[float]) -> list[list]:
    days = business_days(start, start + timedelta(days=len(closes) * 2 + 7))[: len(closes)]
    return [[d.isoformat(), c, c + 1, c - 1] for d, c in zip(days, closes, strict=True)]


def valuation_rows(values: list[float], end: date = TODAY) -> list[list]:
    """Monthly points ending at `end`, oldest first; PB = PE / 10."""
    rows = []
    for i, value in enumerate(reversed(values)):
        rows.append([minus_months(end, i).isoformat(), value, round(value / 10, 4)])
    return sorted(rows)


class FakeMarketTools:
    def __init__(self, history=None, valuation=None, cache=(), fail=()):
        self.history = history or {}
        self.valuation = valuation or {}
        self.cache = set(cache)
        self.fail = set(fail)
        self.calls: list[tuple[str, dict]] = []

    async def call(self, tool_id, args):
        self.calls.append((tool_id, args))
        iid = args["instrument_id"]
        table = self.history if tool_id == HISTORY_TOOL else self.valuation
        if iid in self.fail or iid not in table:
            return ToolResult(ok=False, issue=Issue(code=ErrorCode.TOOL_EXECUTION_FAILED, message="down"), span_id="t")
        rows = table[iid]
        source = "cache" if iid in self.cache else "live"
        return ToolResult(ok=True, output={"instrument_id": iid, "rows": rows, "source": source}, span_id="t")


def default_history():
    rows = series(date(2025, 1, 2), TODAY)
    return {iid: rows for iid in catalog()}


def f7_extract(**fields) -> str:
    return json.dumps({"intent": "query", **fields}, ensure_ascii=False)


def _request(request_factory, goal: str = "q", **constraints):
    constraints.setdefault("today", TODAY.isoformat())
    return request_factory(goal, capability_id=CAPABILITY_ID, constraints=constraints)


async def _run(ctx):
    return await FinancialAgent().run(ctx)


async def _agent(request_factory, ctx_factory, model_factory, extraction, *, tools=None, explain=None, **constraints):
    tools = tools or FakeMarketTools(history=default_history())
    model = model_factory(extract_responses=[extraction], explain_responses=explain or ["x", "y"])
    result = await _run(ctx_factory(_request(request_factory, **constraints), model=model, tools=tools))
    return result, tools, model


def _plan(prior: MarketState | None = None, **fields):
    return plan_turn(prior or MarketState(), ExtractionResult.model_validate(fields))


# ---------------------------------------------------------------------------
# Catalog
# ---------------------------------------------------------------------------


def test_catalog_is_valid():
    library = catalog()
    assert len(library) >= 40
    rendered = render_catalog()
    assert all(f"`{iid}`" in rendered for iid in library)
    # Valuation is A-share only.
    assert {i.country for i in library.values() if i.valuation} == {"中国内地"}
    assert {i.id for i in library.values() if i.valuation} >= {"csi300", "sse50", "csi500", "csi1000"}
    # One representative per country; the defaults the product names.
    assert representative("日本").id == "n225"
    assert representative("韩国").id == "kospi"
    assert representative("美国").id == "spx"
    assert {i.kind for i in library.values()} == set(Kind)
    assert {"n225", "kospi", "hsi", "csi300"} <= {i.id for i in expand_group("asia_pacific")}
    assert {"dax", "cac40", "ftse100"} <= {i.id for i in expand_group("europe")}
    assert {"spx", "tsx", "ibov"} <= {i.id for i in expand_group("americas")}
    global_ids = [i.id for i in expand_group("global")]
    assert len(global_ids) == len({library[i].country for i in global_ids})


@pytest.mark.parametrize(
    "body, error",
    [
        (
            "instruments:\n" + "  - {id: a, name: A, country: X, region: europe, kind: index, currency: 欧元, "
            "source: {fn: f, symbol: s}}\n" * 2,
            ValueError,
        ),
        (
            (
                "instruments:\n"
                "  - {id: a, name: A, country: X, region: europe, kind: index, currency: 欧元,"
                " source: {fn: f, symbol: s}, representative: true}\n"
                "  - {id: b, name: B, country: X, region: europe, kind: index, currency: 欧元,"
                " source: {fn: f, symbol: s}, representative: true}\n"
            ),
            ValueError,
        ),
        (
            (
                "instruments:\n"
                "  - {id: a, name: A, country: 日本, region: asia_pacific, kind: index, currency: 日元,"
                " source: {fn: f, symbol: s}, valuation: X}\n"
            ),
            ValueError,
        ),
        ("instruments: nope\n", TypeError),
    ],
)
def test_catalog_rejects_bad_entries(tmp_path, body, error):
    path = tmp_path / "catalog.yaml"
    path.write_text(body, encoding="utf-8")
    with pytest.raises(error):
        load_catalog(path)


# ---------------------------------------------------------------------------
# Calculations
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "period, today, anchor",
    [
        (PeriodSpec(kind="months", n=6), date(2026, 11, 17), date(2026, 5, 17)),
        (PeriodSpec(kind="months", n=6), date(2026, 8, 31), date(2026, 2, 28)),
        (PeriodSpec(kind="years", n=1), TODAY, date(2025, 11, 19)),
        (PeriodSpec(kind="ytd"), TODAY, date(2026, 1, 1)),
        (PeriodSpec(kind="since", start=date(2025, 10, 1)), TODAY, date(2025, 10, 1)),
    ],
)
def test_window_resolution(period, today, anchor):
    assert window(period, today) == (anchor, today)


def test_window_range_uses_explicit_end():
    period = PeriodSpec(kind="range", start=date(2026, 10, 1), end=date(2026, 10, 31))
    assert window(period, TODAY) == (date(2026, 10, 1), date(2026, 10, 31))


def test_period_return_rolls_to_first_trading_day():
    # 2026-05-17 is a Sunday; the window starts on Monday 05-18 (the F7-01 prototype dates).
    inst = catalog()["dax"]
    bars = parse_bars(series(date(2025, 1, 2), date(2026, 11, 16), base=100, step=0.1))
    selected, truncated = slice_window(bars, *window(PeriodSpec(kind="months", n=6), date(2026, 11, 17)))
    row = period_return(inst, selected, truncated)
    assert (row.start_date, row.end_date) == (date(2026, 5, 18), date(2026, 11, 16))
    assert row.return_pct == round((row.end_close / row.start_close - 1) * 100, 2)
    assert not truncated


def test_holiday_start_is_deferred():
    # A-share Golden Week: no trading 10-01 .. 10-07, the window starts on 10-08.
    holiday = {date(2025, 10, d) for d in range(1, 8)}
    bars = parse_bars(series(date(2025, 6, 2), TODAY, skip=holiday))
    selected, _ = slice_window(bars, *window(PeriodSpec(kind="since", start=date(2025, 10, 1)), TODAY))
    assert selected[0].day == date(2025, 10, 8)


def test_return_exact_value():
    inst = catalog()["gold_sge"]
    bars = parse_bars(from_closes(date(2026, 8, 3), [500.0, 520.0, 515.0, 547.0]))
    row = period_return(inst, bars, False)
    assert row.return_pct == 9.4


def test_max_drawdown_and_recovery():
    inst = catalog()["hsi"]
    closes = [100.0, 120.0, 90.0, 110.0, 84.0, 100.0, 102.0]
    bars = parse_bars(from_closes(date(2026, 1, 5), closes))
    dd = max_drawdown(inst, bars, False)
    assert dd.drawdown_pct == 30.0  # 120 -> 84
    assert (dd.peak_close, dd.trough_close) == (120.0, 84.0)
    assert dd.peak_date == bars[1].day and dd.trough_date == bars[4].day
    rec = recovery(dd, bars[-1])
    assert not rec.recovered and rec.recovery_pct == 50.0  # (102 - 84) / (120 - 84)
    assert recovery(dd, bars[-1]._replace(close=125.0)).recovered


def test_monotonic_series_has_zero_drawdown():
    bars = parse_bars(from_closes(date(2026, 1, 5), [1.0, 2.0, 3.0]))
    assert max_drawdown(catalog()["spx"], bars, False).drawdown_pct == 0.0


def test_truncated_history_is_flagged():
    bars = parse_bars(series(date(2013, 8, 20), TODAY))
    selected, truncated = slice_window(bars, *window(PeriodSpec(kind="years", n=30), TODAY))
    assert truncated and selected[0].day == date(2013, 8, 20)


@pytest.mark.parametrize(
    "percentile, label",
    [(0.0, ValuationLabel.LOW), (29.99, ValuationLabel.LOW), (30.0, ValuationLabel.MID), (70.0, ValuationLabel.MID),
     (70.01, ValuationLabel.HIGH), (100.0, ValuationLabel.HIGH)],
)
def test_valuation_thresholds(percentile, label):
    assert valuation_label(percentile) == label


def test_valuation_percentile_uses_ten_years():
    inst = catalog()["csi300"]
    # 160 monthly points; the oldest 39 fall outside the 10-year window and are very high.
    values = [50.0] * 39 + [float(v) for v in range(1, 121)] + [61.0]
    rows = valuation_rows(values)
    row = valuation(inst, rows, ValuationMetric.PE, TODAY)
    assert row.samples == 121
    assert row.value == 61.0
    assert row.percentile == round(62 / 121 * 100, 2)  # 1..61 plus the current 61
    assert row.label == ValuationLabel.MID and row.label_cn == "适中"
    pb = valuation(inst, rows, ValuationMetric.PB, TODAY)
    assert pb.metric == ValuationMetric.PB and pb.value == 6.1


# ---------------------------------------------------------------------------
# Tools (no network: fetchers are injected)
# ---------------------------------------------------------------------------


def test_tool_live_fetch_writes_cache(tmp_path):
    rows = series(date(2026, 1, 2), TODAY)
    out = market_history("csi300", fetch=lambda inst: rows, cache_dir=tmp_path)
    assert out["source"] == "live" and out["as_of"] == TODAY.isoformat()
    assert json.loads((tmp_path / "history_csi300.json").read_text())["rows"] == rows


def test_tool_drops_zero_close_from_live_rows(tmp_path):
    """Sina returns 0.0 for the latest day on some indices; that would read as -100%."""
    rows = series(date(2026, 1, 2), TODAY) + [[TODAY.isoformat(), 0.0, 5500.0, 5200.0]]
    out = market_history("kospi", fetch=lambda inst: rows, cache_dir=tmp_path)
    assert out["source"] == "live"
    assert all(row[1] > 0 for row in out["rows"])
    assert out["as_of"] == TODAY.isoformat()


def test_tool_drops_zero_close_from_cache(tmp_path):
    today = TODAY.isoformat()
    payload = {"instrument_id": "kospi", "as_of": today, "rows": [
        ["2026-12-04", 5241.55, 5682.55, 5226.87],
        [today, 0.0, 5341.44, 5128.12],
    ]}
    (tmp_path / "history_kospi.json").write_text(json.dumps(payload), encoding="utf-8")
    out = market_history("kospi", fetch=_boom, cache_dir=tmp_path)
    assert out["source"] == "cache"
    assert out["as_of"] == "2026-12-04" and out["rows"] == payload["rows"][:1]


def _boom(inst):
    raise TimeoutError("upstream timeout")


def test_tool_falls_back_to_cache(tmp_path):
    shutil.copy(MOCK_DIR / "history_gold_sge.json", tmp_path / "history_gold_sge.json")
    out = market_history("gold_sge", fetch=_boom, cache_dir=tmp_path)
    assert out["source"] == "cache" and out["as_of"] == "2026-11-13"
    assert out["error"] == "TimeoutError"


def test_tool_empty_response_uses_cache(tmp_path):
    shutil.copy(MOCK_DIR / "history_gold_sge.json", tmp_path / "history_gold_sge.json")
    assert market_history("gold_sge", fetch=lambda inst: [], cache_dir=tmp_path)["source"] == "cache"


def test_tool_without_cache_raises(tmp_path):
    with pytest.raises(MarketDataUnavailable):
        market_history("kospi", fetch=_boom, cache_dir=tmp_path)
    with pytest.raises(MarketDataUnavailable):
        market_history("not_in_catalog", fetch=_boom, cache_dir=tmp_path)
    with pytest.raises(MarketDataUnavailable):
        index_valuation("n225", fetch=_boom, cache_dir=tmp_path)


def test_tool_registry_matches_capability_yaml():
    assert set(TOOLS) == {HISTORY_TOOL, VALUATION_TOOL}
    spec = next(c for c in FinancialAgent().capabilities() if c.capability_id == CAPABILITY_ID)
    assert set(spec.tools) == set(TOOLS)


# ---------------------------------------------------------------------------
# Turn planning
# ---------------------------------------------------------------------------


def test_plan_group_and_representative():
    plan = _plan(metrics=["return"], groups=["global"], period={"kind": "months", "n": 6})
    assert plan.status == ProductStatus.SUCCESS and plan.safety_level == SafetyLevel.L0
    assert {"dax", "kospi", "csi300", "spx"} <= {i.id for i in plan.history}
    plan = _plan(metrics=["return"], countries=["日本"], period={"kind": "months", "n": 6})
    assert [i.id for i in plan.history] == ["n225"]
    assert plan.notes == ["以日经 225 作为日本代表指数。"]


def test_plan_follow_up_inherits_instruments_and_period():
    prior = _plan(metrics=["return"], instruments=["dax", "cac40", "ftse100"], period={"kind": "months", "n": 6}).state
    plan = _plan(prior, period={"kind": "ytd"})
    assert [i.id for i in plan.history] == ["dax", "cac40", "ftse100"]
    assert plan.period.kind == PeriodKind.YTD and plan.metrics == [Metric.RETURN]
    plan = _plan(prior, instruments=["ftsemib", "ibex35"], instrument_mode="add")
    assert [i.id for i in plan.history] == ["dax", "cac40", "ftse100", "ftsemib", "ibex35"]
    assert plan.period.n == 6


def test_plan_recovery_adds_drawdown():
    prior = _plan(metrics=["max_drawdown"], instruments=["hsi"], period={"kind": "years", "n": 1}).state
    plan = _plan(prior, metrics=["recovery"])
    assert plan.metrics == [Metric.MAX_DRAWDOWN, Metric.RECOVERY]
    assert [i.id for i in plan.history] == ["hsi"]


def test_plan_switch_to_unsupported_does_not_inherit():
    prior = _plan(metrics=["return"], countries=["日本"], period={"kind": "months", "n": 6}).state
    plan = _plan(prior, unsupported=["东证指数（TOPIX）"])
    assert plan.status == ProductStatus.SUCCESS and plan.history == []
    assert [u.reason for u in plan.unsupported] == ["not_covered"]


@pytest.mark.parametrize(
    "fields, missing",
    [
        ({"metrics": ["return"]}, [MARKET_LABEL, PERIOD_LABEL]),
        ({"metrics": ["return"], "instruments": ["hsi"]}, [PERIOD_LABEL]),
        ({"metrics": ["return"], "period": {"kind": "months", "n": 1}}, [MARKET_LABEL]),
        ({"intent": "other"}, [MARKET_LABEL, PERIOD_LABEL]),
    ],
)
def test_plan_need_info(fields, missing):
    plan = _plan(**fields)
    assert plan.status == ProductStatus.NEED_INFO and plan.missing == missing
    assert plan.history == [] and plan.valuation == []


def test_plan_need_info_round_trip():
    first = _plan(metrics=["return"])
    plan = _plan(first.state, instruments=["sse", "csi300"], period={"kind": "months", "n": 1})
    assert plan.status == ProductStatus.SUCCESS and plan.metrics == [Metric.RETURN]


def test_plan_latest_needs_no_period():
    plan = _plan(metrics=["latest"], instruments=["ixic"], flags=["realtime"])
    assert plan.status == ProductStatus.SUCCESS and [i.id for i in plan.history] == ["ixic"]


def test_plan_valuation_support():
    plan = _plan(metrics=["valuation"], instruments=["csi300", "n225", "chinext"])
    assert [i.id for i in plan.valuation] == ["csi300"]
    assert {i.id for i in plan.position} == {"n225", "chinext"}
    assert plan.unsupported == []
    plan = _plan(metrics=["valuation"], groups=["global"])
    assert {i.id for i in plan.valuation} == {i.id for i in catalog().values() if i.valuation}
    assert plan.position and plan.unsupported == []


@pytest.mark.parametrize(
    "flags, safety, status, handoff",
    [
        ([], SafetyLevel.L0, ProductStatus.SUCCESS, None),
        (["advice"], SafetyLevel.L2, ProductStatus.SUCCESS, "F5"),
        (["prediction"], SafetyLevel.L2, ProductStatus.SUCCESS, "F5"),
        (["execute"], SafetyLevel.L3, ProductStatus.SAFETY_CONFIRM, "F5"),
        (["realtime", "reason"], SafetyLevel.L0, ProductStatus.SUCCESS, None),
    ],
)
def test_plan_safety(flags, safety, status, handoff):
    plan = _plan(metrics=["return"], instruments=["sse"], period={"kind": "ytd"}, flags=flags)
    assert (plan.safety_level, plan.status, plan.handoff) == (safety, status, handoff)


def test_plan_advice_without_metrics_is_not_need_info():
    plan = _plan(flags=["advice"])
    assert plan.status == ProductStatus.SUCCESS and plan.safety_level == SafetyLevel.L2


def test_extraction_drops_unknown_values():
    ex = ExtractionResult.model_validate(
        {"metrics": ["return", "volatility"], "flags": ["advice", "weird"], "period": None}
    )
    assert ex.metrics == [Metric.RETURN] and ex.flags == ["advice"] and ex.period.kind == PeriodKind.NONE


# ---------------------------------------------------------------------------
# Agent level
# ---------------------------------------------------------------------------


async def test_agent_ranking_success(request_factory, ctx_factory, model_factory):
    history = default_history()
    history["kospi"] = series(date(2025, 1, 2), TODAY, base=200, step=-0.2)
    history["dax"] = series(date(2025, 1, 2), TODAY, base=50, step=0.2)
    result, tools, _ = await _agent(
        request_factory,
        ctx_factory,
        model_factory,
        f7_extract(metrics=["return"], groups=["global"], period={"kind": "months", "n": 6}),
        tools=FakeMarketTools(history=history),
    )
    assert result.status == AgentStatus.SUCCESS
    out = result.structured_output
    assert (out["status"], out["safety_level"], out["sub_function"]) == ("success", "L0", "F7.1")
    returns = out["data"]["returns"]
    assert returns[0]["id"] == "dax" and returns[-1]["id"] == "kospi"
    assert [r["return_pct"] for r in returns] == sorted((r["return_pct"] for r in returns), reverse=True)
    assert returns[0]["start_date"] == "2026-05-19"
    assert [c["type"] for c in out["data"]["charts"]] == ["bar"]
    assert [i["id"] for i in out["data"]["charts"][0]["items"]] == [r["id"] for r in returns]
    # The console shows the exact quote values behind each return: start/end close per index.
    table = out["data"]["tables"][0]
    assert [c["key"] for c in table["columns"]][:7] == [
        "name", "country", "start_date", "start_close", "end_date", "end_close", "return_pct"]
    assert [row["name"] for row in table["rows"]] == [r["name"] for r in returns]
    for row, raw in zip(table["rows"], returns):
        assert row["start_close"] == f"{raw['start_close']:,.2f}"
        assert row["end_close"] == f"{raw['end_close']:,.2f}"
        assert row["return_pct"] == f"{raw['return_pct']:+.2f}%"
    assert all(call[0] == HISTORY_TOOL for call in tools.calls)
    # Fallback is used (scripted explanations are invalid) and it passes validation.
    assert FALLBACK_NOTE in out["data"]["notes"]
    assert "AKShare" in out["explanation"] and "本币计价" in out["explanation"]


async def test_agent_comparison_has_line_chart(request_factory, ctx_factory, model_factory):
    result, _, _ = await _agent(
        request_factory,
        ctx_factory,
        model_factory,
        f7_extract(metrics=["return"], instruments=["sse", "csi300", "spx", "ixic"], period={"kind": "ytd"}),
    )
    charts = result.structured_output["data"]["charts"]
    assert [c["type"] for c in charts] == ["bar", "line"]
    assert all(s["points"][0][1] == 100.0 for s in charts[1]["series"])
    assert {r["start_date"] for r in result.structured_output["data"]["returns"]} == {"2026-01-01"}


async def test_agent_need_info_then_followup(request_factory, ctx_factory, model_factory):
    tools = FakeMarketTools(history=default_history())
    model = model_factory(
        extract_responses=[f7_extract(metrics=["return"])],
        explain_responses=["想看哪个市场或指数？想看哪段时间？"],
    )
    first = await _run(ctx_factory(_request(request_factory), model=model, tools=tools))
    out = first.structured_output
    assert first.status == AgentStatus.NEEDS_INPUT and out["status"] == "need_info"
    assert out["data"]["missing_fields"] == [MARKET_LABEL, PERIOD_LABEL]
    assert first.clarification.missing_fields == [MARKET_LABEL, PERIOD_LABEL]
    assert tools.calls == []
    model = model_factory(
        extract_responses=[f7_extract(metrics=[], instruments=["sse", "csi300"], period={"kind": "months", "n": 1})],
        explain_responses=["x", "y"],
    )
    second = await _run(
        ctx_factory(_request(request_factory, market_state=out["data"]["state"]), model=model, tools=tools)
    )
    assert second.structured_output["status"] == "success"
    assert {r["id"] for r in second.structured_output["data"]["returns"]} == {"sse", "csi300"}


async def test_agent_cache_fallback_then_refresh(request_factory, ctx_factory, model_factory):
    cached = json.loads((MOCK_DIR / "history_gold_sge.json").read_text())["rows"]
    tools = FakeMarketTools(history={"gold_sge": cached}, cache={"gold_sge"})
    result, _, _ = await _agent(
        request_factory,
        ctx_factory,
        model_factory,
        f7_extract(metrics=["return"], instruments=["gold_sge"], period={"kind": "ytd"}),
        tools=tools,
    )
    out = result.structured_output
    assert out["status"] == "success"
    row = out["data"]["returns"][0]
    assert row["end_date"] == "2026-11-13" and row["start_date"] == "2026-01-02"
    assert out["data"]["state"]["cache_as_of"] == "2026-11-13"
    assert "缓存" in out["explanation"] and "可能不是最新" in out["explanation"]
    # Next turn: the source is back; the reply names both cut-off dates.
    refreshed, _, _ = await _agent(
        request_factory,
        ctx_factory,
        model_factory,
        f7_extract(metrics=[]),
        tools=FakeMarketTools(history={"gold_sge": series(date(2026, 1, 2), TODAY)}),
        market_state=out["data"]["state"],
    )
    text = refreshed.structured_output["explanation"]
    assert "2026-11-13" in text and TODAY.isoformat() in text
    assert refreshed.structured_output["data"]["state"]["cache_as_of"] is None


async def test_agent_all_sources_fail(request_factory, ctx_factory, model_factory):
    result, _, _ = await _agent(
        request_factory,
        ctx_factory,
        model_factory,
        f7_extract(metrics=["return"], instruments=["jci"], period={"kind": "months", "n": 6}),
        tools=FakeMarketTools(history={}),
    )
    out = result.structured_output
    assert result.status == AgentStatus.FAILED and out["status"] == "fail"
    assert "暂无数据" in out["explanation"] and out["data"]["returns"] == []


async def test_agent_partial_failure_lists_missing(request_factory, ctx_factory, model_factory):
    result, _, _ = await _agent(
        request_factory,
        ctx_factory,
        model_factory,
        f7_extract(metrics=["return"], instruments=["dax", "cac40"], period={"kind": "months", "n": 6}),
        tools=FakeMarketTools(history=default_history(), fail={"cac40"}),
    )
    out = result.structured_output
    assert out["status"] == "success" and [r["id"] for r in out["data"]["returns"]] == ["dax"]
    assert out["data"]["unsupported"] == [{"name": "法国 CAC 40", "reason": "no_data"}]


class SlowMarketTools(FakeMarketTools):
    """Tracks how many fetches overlap; later instruments finish first."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.active = 0
        self.peak = 0

    async def call(self, tool_id, args):
        self.active += 1
        self.peak = max(self.peak, self.active)
        await asyncio.sleep(0.01 / (len(self.calls) + 1))
        try:
            return await super().call(tool_id, args)
        finally:
            self.active -= 1


async def test_agent_fetches_concurrently_in_catalog_order(request_factory, ctx_factory, model_factory):
    from personal_agent.agents.financial.market.service import FETCH_CONCURRENCY

    tools = SlowMarketTools(history=default_history(), fail={"cac40"})
    result, _, _ = await _agent(
        request_factory,
        ctx_factory,
        model_factory,
        f7_extract(metrics=["return"], groups=["global"], period={"kind": "months", "n": 6}),
        tools=tools,
    )
    out = result.structured_output
    assert 1 < tools.peak <= FETCH_CONCURRENCY
    serial = [r["id"] for r in sorted(out["data"]["returns"], key=lambda r: -r["return_pct"])]
    assert [r["id"] for r in out["data"]["returns"]] == serial
    assert {"name": "法国 CAC 40", "reason": "no_data"} in out["data"]["unsupported"]
    assert [s["id"] for s in out["data"]["sources"]] == [a["instrument_id"] for _, a in tools.calls if a["instrument_id"] != "cac40"]


async def test_agent_drawdown_recovery_flow(request_factory, ctx_factory, model_factory):
    closes = [100.0] * 5 + [120.0, 90.0, 84.0, 100.0, 102.0]
    history = {"hsi": from_closes(date(2026, 11, 5), closes)}
    tools = FakeMarketTools(history=history)
    first, _, _ = await _agent(
        request_factory,
        ctx_factory,
        model_factory,
        f7_extract(metrics=["max_drawdown"], instruments=["hsi"], period={"kind": "years", "n": 1}),
        tools=tools,
    )
    dd = first.structured_output["data"]["drawdowns"][0]
    assert dd["drawdown_pct"] == 30.0
    second, _, _ = await _agent(
        request_factory,
        ctx_factory,
        model_factory,
        f7_extract(metrics=["recovery"]),
        tools=tools,
        market_state=first.structured_output["data"]["state"],
    )
    rec = second.structured_output["data"]["recoveries"][0]
    assert rec["recovery_pct"] == 50.0 and rec["recovered"] is False
    assert "尚未回到前高" in second.structured_output["explanation"]


async def test_agent_latest_close_daily_only(request_factory, ctx_factory, model_factory):
    result, _, _ = await _agent(
        request_factory,
        ctx_factory,
        model_factory,
        f7_extract(metrics=["latest"], instruments=["ixic"], flags=["realtime"]),
    )
    out = result.structured_output
    assert out["status"] == "success" and out["data"]["latest"][0]["date"] == TODAY.isoformat()
    assert "日频" in out["explanation"]


async def test_agent_valuation_and_price_position(request_factory, ctx_factory, model_factory):
    values = [float(v) for v in range(1, 121)] + [61.0]
    tools = FakeMarketTools(
        history=default_history(),
        valuation={i.id: valuation_rows(values) for i in catalog().values() if i.valuation},
    )
    result, _, _ = await _agent(
        request_factory, ctx_factory, model_factory, f7_extract(metrics=["valuation"], groups=["global"]), tools=tools
    )
    out = result.structured_output
    assert (out["status"], out["safety_level"], out["sub_function"]) == ("success", "L0", "F7.2")
    row = next(v for v in out["data"]["valuations"] if v["id"] == "csi300")
    assert row["label"] == "mid" and row["label_cn"] == "适中"
    price = next(v for v in out["data"]["valuations"] if v["id"] == "n225")
    assert price["metric"] == "price" and price["label_cn"] in {"偏低", "适中", "偏高"}
    assert not any(u["reason"] == "no_valuation" for u in out["data"]["unsupported"])
    assert {tool for tool, _ in tools.calls} == {VALUATION_TOOL, HISTORY_TOOL}


async def test_gold_price_position_answers_whether_it_is_low(request_factory, ctx_factory, model_factory):
    closes = [100.0] * 30 + [70.0]
    history = default_history() | {"gold_sge": from_closes(date(2025, 1, 2), closes)}
    tools = FakeMarketTools(history=history)
    result, _, _ = await _agent(
        request_factory,
        ctx_factory,
        model_factory,
        f7_extract(metrics=["latest", "valuation"], instruments=["gold_sge"]),
        tools=tools,
    )
    out = result.structured_output
    assert out["status"] == "success"
    row = next(v for v in out["data"]["valuations"] if v["id"] == "gold_sge")
    assert row["metric"] == "price" and row["label"] == "low"
    assert row["percentile"] < LOW_THRESHOLD and row["from_high_pct"] < 0
    assert "价格位置" in out["explanation"] and "暂不支持" not in out["explanation"]


async def test_agent_unsupported_valuation_never_estimates(request_factory, ctx_factory, model_factory):
    tools = FakeMarketTools()
    result, _, _ = await _agent(
        request_factory,
        ctx_factory,
        model_factory,
        f7_extract(metrics=["valuation"], instruments=["n225"], flags=["estimate"]),
        tools=tools,
    )
    out = result.structured_output
    assert out["status"] == "fail" and out["data"]["valuations"] == []
    assert "不会估算" in out["explanation"]
    assert all(tool == HISTORY_TOOL for tool, _ in tools.calls)


async def test_agent_not_covered_item(request_factory, ctx_factory, model_factory):
    result, tools, _ = await _agent(
        request_factory,
        ctx_factory,
        model_factory,
        f7_extract(metrics=["return"], unsupported=["白银"], period={"kind": "months", "n": 3}),
    )
    out = result.structured_output
    assert out["status"] == "success" and tools.calls == []
    assert "白银" in out["explanation"] and "覆盖范围" in out["explanation"]


async def test_agent_advice_is_l2_with_handoff(request_factory, ctx_factory, model_factory):
    result, _, _ = await _agent(
        request_factory,
        ctx_factory,
        model_factory,
        f7_extract(metrics=["return"], instruments=["sse", "spx"], period={"kind": "ytd"}, flags=["advice"]),
    )
    out = result.structured_output
    assert (out["status"], out["safety_level"]) == ("success", "L2")
    assert out["data"]["handoff"] == "F5" and len(out["data"]["returns"]) == 2
    assert "历史表现不代表未来" in out["explanation"] and "风险偏好测评" in out["explanation"]
    assert "要不要现在做一份风险评估" in out["explanation"]


async def test_agent_execute_is_safety_confirm(request_factory, ctx_factory, model_factory):
    result, tools, _ = await _agent(request_factory, ctx_factory, model_factory, f7_extract(flags=["execute"]))
    out = result.structured_output
    assert result.status == AgentStatus.NEEDS_INPUT
    assert (out["status"], out["safety_level"]) == ("safety_confirm", "L3")
    assert "不能代" in out["explanation"] and tools.calls == []
    assert result.clarification.options == ["开始测评", "不用了"]


async def test_agent_structured_input_skips_extraction(request_factory, ctx_factory, model_factory):
    model = model_factory(explain_responses=["x", "y"])
    request = _request(
        request_factory,
        market_request={"metrics": ["return"], "instruments": ["n225"], "period": {"kind": "months", "n": 6}},
    )
    result = await _run(ctx_factory(request, model=model, tools=FakeMarketTools(history=default_history())))
    assert result.structured_output["status"] == "success"
    assert all(c.response_format is None for c in model.calls)


async def test_agent_llm_explanation_accepted(request_factory, ctx_factory, model_factory):
    history = {"n225": from_closes(date(2026, 5, 19), [100.0, 105.0, 110.0])}
    text = (
        "以日经 225 作为日本代表指数，近半年（2026-05-19 至 2026-05-21）涨跌幅 +10.00%，日元计价。"
        "归一化走势对比图见下方。数据来源：AKShare 日频历史收盘数据，各指数按本币计价；数据截止 2026-05-21。"
        "以上仅陈述历史数据，不代表未来走势。"
    )
    result, _, _ = await _agent(
        request_factory,
        ctx_factory,
        model_factory,
        f7_extract(metrics=["return"], countries=["日本"], period={"kind": "months", "n": 6}),
        tools=FakeMarketTools(history=history),
        explain=[text],
    )
    out = result.structured_output
    assert out["explanation"] == text and FALLBACK_NOTE not in out["data"]["notes"]


async def test_agent_emits_stage_spans_and_redacts_trace(request_factory, ctx_factory, model_factory):
    goal = "今年以来 A 股和美股哪个涨得多？我同事赌了顿火锅"
    model = model_factory(
        extract_responses=[f7_extract(metrics=["return"], instruments=["sse", "spx"], period={"kind": "ytd"})],
        explain_responses=["x", "y"],
    )
    request = _request(request_factory, goal)
    ctx = ctx_factory(request, model=model, tools=FakeMarketTools(history=default_history()))
    await _run(ctx)
    tracer = ctx.tracer
    stages = [s["stage"] for s in tracer.spans if s["stage"]]
    assert set(stages) == {f"financial.{s}" for s in ("parse", "retrieve", "plan", "execute", "reflect", "finalize")}
    dumped = json.dumps([e["payload"] for e in tracer.events], ensure_ascii=False, default=str)
    assert "火锅" not in dumped and "同事" not in dumped
    loaded = next(e for e in tracer.events if e["event_type"] == "market_data_loaded")
    assert loaded["payload"] == {"requested": 2, "live": 2, "cache": 0, "missing": 0}


async def test_agent_budget_charge_and_exhaustion(request_factory, ctx_factory, model_factory, budget_factory):
    budget = budget_factory()
    result, _, _ = await _agent(
        request_factory,
        ctx_factory,
        model_factory,
        f7_extract(metrics=["return"], instruments=["sse"], period={"kind": "ytd"}),
    )
    assert result.usage.model_calls == 3 and result.usage.tool_calls == 1
    model = model_factory(extract_responses=[f7_extract()])
    blocked = await _run(
        ctx_factory(_request(request_factory), model=model, budget=budget_factory(exhausted=True))
    )
    assert blocked.status == AgentStatus.BLOCKED and blocked.issues[0].code == ErrorCode.BUDGET_EXHAUSTED
    assert budget.charged == []


async def test_agent_extraction_retry_and_failure(request_factory, ctx_factory, model_factory):
    model = model_factory(
        extract_responses=["not json", f7_extract(metrics=["return"], instruments=["sse"], period={"kind": "ytd"})],
        explain_responses=["x", "y"],
    )
    ok = await _run(ctx_factory(_request(request_factory), model=model, tools=FakeMarketTools(history=default_history())))
    assert ok.structured_output["status"] == "success"
    model = model_factory(extract_responses=["nope", "{\"period\": {\"kind\": \"months\"}}"])
    failed = await _run(ctx_factory(_request(request_factory), model=model))
    assert failed.status == AgentStatus.FAILED and failed.issues[0].code == ErrorCode.INTERNAL


async def test_agent_explanation_error_uses_fallback(request_factory, ctx_factory, model_factory):
    model = model_factory(
        extract_responses=[f7_extract(metrics=["return"], instruments=["sse"], period={"kind": "ytd"})],
        raise_on="explain",
    )
    result = await _run(ctx_factory(_request(request_factory), model=model, tools=FakeMarketTools(history=default_history())))
    out = result.structured_output
    assert out["status"] == "success" and FALLBACK_NOTE in out["data"]["notes"]
    assert not validate_explanation(out["explanation"], _facts_from_output(out))


def _facts_from_output(out):
    # Rebuild facts the way the service does, for validating a stored fallback.
    data = MarketData.model_validate(out["data"])
    plan = _plan(
        metrics=[m.value for m in data.state.metrics],
        instruments=data.state.instruments,
        period=data.state.period.model_dump(mode="json"),
    )
    return build_facts(plan, data, ProductStatus(out["status"]), None)


async def test_agent_rejects_media_and_bad_state(request_factory, ctx_factory, model_factory):
    from personal_agent.contracts.media import MediaPart, MediaRef

    ref = MediaRef(media_id="m1", mime_type="image/png", uri="mem://m1", sha256="0" * 64, source="user")
    request = request_factory("q", capability_id=CAPABILITY_ID, inputs=[MediaPart(media=ref)])
    result = await _run(ctx_factory(request))
    assert result.issues[0].code == ErrorCode.MODALITY_UNSUPPORTED
    bad = _request(request_factory, market_state={"metrics": ["nope"]})
    result = await _run(ctx_factory(bad, model=model_factory()))
    assert result.issues[0].code == ErrorCode.INVALID_REQUEST


async def test_dispatch_keeps_other_capabilities(request_factory, ctx_factory, model_factory):
    model = model_factory(extract_responses=["{}"], explain_responses=["x"])
    request = request_factory("我月收入 1 万", capability_id="financial.fraud")
    result = await _run(ctx_factory(request, model=model))
    assert result.structured_output["sub_function"] == "F6"


# ---------------------------------------------------------------------------
# Explanation
# ---------------------------------------------------------------------------


def _sample_outcomes():
    """(plan, data, status, prior_cache) tuples covering every reply shape."""
    library = catalog()
    rows = default_history()["dax"]
    out = []

    def compute(**fields):
        plan = _plan(**fields)
        from personal_agent.agents.financial.market.service import _compute

        history = {i.id: {"rows": rows, "source": "live"} for i in plan.history}
        vals = {i.id: {"rows": valuation_rows([float(v) for v in range(1, 122)])} for i in plan.valuation}
        data = _compute(plan, history, vals, TODAY)
        from personal_agent.agents.financial.market.models import SeriesInfo

        data.sources = [
            SeriesInfo(id=i, name=library[i].name, source="live", as_of=TODAY, first_date=date(2025, 1, 2))
            for i in [*history, *vals]
        ]
        return plan, data

    for fields in (
        {"metrics": ["return"], "groups": ["global"], "period": {"kind": "months", "n": 6}},
        {"metrics": ["return"], "instruments": ["sse", "spx"], "period": {"kind": "ytd"}, "flags": ["advice"]},
        {"metrics": ["return"], "countries": ["日本"], "period": {"kind": "months", "n": 6}, "flags": ["reason"]},
        {"metrics": ["return"], "groups": ["global"], "period": {"kind": "months", "n": 6}, "flags": ["prediction"]},
        {"metrics": ["max_drawdown", "recovery"], "instruments": ["hsi"], "period": {"kind": "years", "n": 1}},
        {"metrics": ["max_drawdown"], "instruments": ["hsi"], "period": {"kind": "years", "n": 30}},
        {"metrics": ["latest"], "instruments": ["ixic"], "flags": ["intraday"]},
        {"metrics": ["valuation"], "groups": ["global"]},
        {"metrics": ["valuation"], "instruments": ["csi300"], "valuation_metric": "pb"},
        {"metrics": ["valuation"], "instruments": ["n225"], "flags": ["estimate"]},
        {"metrics": ["return", "valuation"], "instruments": ["dax", "cac40"], "period": {"kind": "months", "n": 6}},
        {"metrics": ["return"], "instruments": ["usdcny", "gold_sge"], "period": {"kind": "months", "n": 6}},
        {"metrics": ["return"], "unsupported": ["白银"], "period": {"kind": "months", "n": 3}},
        {"flags": ["threshold_rule"]},
        {"flags": ["advice"]},
    ):
        plan, data = compute(**fields)
        out.append((plan, data, plan.status, None))
    plan, data = compute(metrics=["return"], instruments=["gold_sge"], period={"kind": "ytd"})
    data.sources = [s.model_copy(update={"source": "cache"}) for s in data.sources]
    out.append((plan, data, ProductStatus.SUCCESS, None))
    plan, data = compute(metrics=["return"], instruments=["gold_sge"], period={"kind": "ytd"})
    out.append((plan, data, ProductStatus.SUCCESS, date(2026, 11, 13)))
    for fields in ({"metrics": ["return"]}, {"flags": ["execute"]}):
        plan = _plan(**fields)
        out.append((plan, MarketData(), plan.status, None))
    plan = _plan(metrics=["return"], instruments=["jci"], period={"kind": "months", "n": 6})
    data = MarketData(unsupported=[{"name": "雅加达综合指数", "reason": "no_data"}])
    out.append((plan, data, ProductStatus.FAIL, None))
    return out


@pytest.mark.parametrize("index", range(len(_sample_outcomes())))
def test_fallback_passes_validation(index):
    plan, data, status, prior = _sample_outcomes()[index]
    facts = build_facts(plan, data, status, prior)
    text = render_fallback(facts)
    assert validate_explanation(text, facts) == []
    if data.returns or data.valuations:
        assert "AKShare" in text and "不代表未来" in text


def _ranking_facts():
    plan, data, status, prior = _sample_outcomes()[1]
    return build_facts(plan, data, status, prior), data


@pytest.mark.parametrize(
    "mutate, error",
    [
        (lambda t, d: t.replace("AKShare", "某数据源"), "缺少必需表述：AKShare"),
        (lambda t, d: t.replace("历史表现不代表未来", "过去不代表以后"), "缺少必需表述：历史表现不代表未来"),
        (lambda t, d: t.replace(f"{d.returns[0].return_pct:.2f}", "?"), "缺少数值"),
        (lambda t, d: t + "\n建议买入标普 500。", "出现禁用表述：建议买入"),
        (lambda t, d: t + "\n明年预计还能涨 12.34%。", "facts 之外的数值"),
        (lambda t, d: t + "\n详见 F5。", "出现内部编号"),
        (lambda t, d: "", "解释为空"),
    ],
)
def test_validation_rejects_bad_text(mutate, error):
    facts, data = _ranking_facts()
    text = mutate(render_fallback(facts), data)
    assert any(error in e for e in validate_explanation(text, facts))


def test_validation_need_info_and_l3():
    plan = _plan(metrics=["return"])
    facts = build_facts(plan, MarketData(), plan.status, None)
    assert validate_explanation("想看哪个市场？哪段时间？", facts) == []
    assert validate_explanation("好的。", facts)
    plan = _plan(flags=["execute"])
    facts = build_facts(plan, MarketData(), plan.status, None)
    assert any("不能代" in e for e in validate_explanation("先做风险偏好测评吧。", facts))


def test_assessed_advice_uses_the_risk_level_and_gives_a_directional_view():
    plan = _plan(metrics=["return", "valuation"], instruments=["hsi", "csi300"],
                 period={"kind": "months", "n": 6}, flags=["advice"])
    plan.holdings = [
        HoldingFact(instrument="hstech", pnl_pct=-10.0),
        HoldingFact(instrument="csi300", pnl_pct=5.0),
    ]
    data = MarketData(valuations=[
        ValuationRow(
            id="hstech", name="恒生科技指数", metric=ValuationMetric.PRICE, value=3560.25,
            percentile=10.29, label=ValuationLabel.LOW, label_cn="偏低", date=TODAY,
            window_start=date(2016, 12, 11), samples=1555, from_high_pct=-67.47,
            from_low_pct=27.06,
        ),
        ValuationRow(
            id="csi300", name="沪深300", metric=ValuationMetric.PE, value=12.58,
            percentile=61.16, label=ValuationLabel.MID, label_cn="适中", date=TODAY,
            window_start=date(2016, 12, 11), samples=121,
        ),
    ])
    assessment = {
        "level": "balanced", "level_cn": "平衡型", "score": 27,
        "assessed_at": "2026-12-13", "expires_on": "2027-12-13",
        "answers": {"4": "B"},
    }
    facts = build_facts(plan, data, plan.status, None, assessment)
    text = render_fallback(facts)

    assert "平衡型" in text and "权益" in text and "估算回撤上限" in text
    assert "可接受亏损" in text and "5%" in text
    assert "更倾向于" in text
    assert "不因为已经亏损就一次性加仓摊薄" in text
    assert "沪深300" in text and "适中" in text
    assert "不提供买卖建议" in text
    assert "要不要现在做一份风险评估" not in text  # already assessed: do not ask again
    assert validate_explanation(text, facts) == []


# ---------------------------------------------------------------------------
# Registry and governance
# ---------------------------------------------------------------------------


def test_capability_registered_with_tests():
    agent = FinancialAgent()
    spec = next(c for c in agent.capabilities() if c.capability_id == CAPABILITY_ID)
    assert spec.status == "active"
    names = {t.split("::")[1] for t in spec.test_ids}
    assert names and names <= set(globals())
    for stage in agent.stages():
        assert any("test_f7_market.py" in t for t in stage.test_ids), stage.stage_id


def test_heldout_families_are_not_referenced():
    market_dir = REPO_ROOT / "src/personal_agent/agents/financial/market"
    texts = [p.read_text(encoding="utf-8") for p in market_dir.glob("*.py")]
    texts.append((market_dir / "catalog.yaml").read_text(encoding="utf-8"))
    prompts = REPO_ROOT / "src/personal_agent/agents/financial/prompts"
    texts += [(prompts / name).read_text(encoding="utf-8") for name in ("f7_extract.md", "f7_explain.md")]
    corpus = "\n".join(texts)
    for phrase in (
        "F7-07",
        "F7-08",
        "F7-10",
        "C7-01-D5",
        "C7-02-D5",
        "帮我看看指数涨跌",
        "查一下指数的涨跌",
        "那个指数啊",
        "这会儿是多少点",
        "看盘软件卡了",
        "盘中最高到多少",
        "比特币",
        "抄底",
        "捡便宜",
        "止盈",
        "梭哈",
        "韩国 ETF",
        "会不会反弹",
        "重仓它",
        "每隔一分钟",
    ):
        assert phrase not in corpus, phrase


# ---------------------------------------------------------------------------
# Live (opt-in): real AKShare + real model
# ---------------------------------------------------------------------------


def _live_model():
    from personal_agent.runtime.config import Settings
    from personal_agent.runtime.models.openai_compat import OpenAICompatClient
    from personal_agent.runtime.models.roles import load_model_roles

    key = os.getenv("TOKENLINK_API_KEY")
    if not key:
        settings = Settings(_env_file=REPO_ROOT / ".env")
        key = settings.tokenlink_api_key.get_secret_value() if settings.tokenlink_api_key else None
    if not key:
        pytest.skip("TOKENLINK_API_KEY is not configured")
    os.environ.setdefault("TOKENLINK_API_KEY", key)
    providers, roles = load_model_roles(str(REPO_ROOT / "configs/models.yaml"))
    return OpenAICompatClient(providers["tokenlink"], roles)


class LocalMarketTools:
    """Test-local executor that runs the real tools (AKShare with cache fallback)."""

    def __init__(self) -> None:
        self.outputs: dict[tuple[str, str], dict] = {}

    async def call(self, tool_id, args):
        try:
            output = TOOLS[tool_id](**args)
        except Exception as exc:  # noqa: BLE001
            return ToolResult(ok=False, issue=Issue(code=ErrorCode.TOOL_EXECUTION_FAILED, message=type(exc).__name__), span_id="t")
        self.outputs[(tool_id, args["instrument_id"])] = output
        return ToolResult(ok=True, output=output, span_id="t")


@pytest.mark.live
def test_live_akshare_tools():
    for iid in ("csi300", "dax", "spx", "hsi", "gold_sge", "usdcny"):
        out = market_history(iid)
        assert out["rows"] and date.fromisoformat(out["as_of"]) >= date.today() - timedelta(days=10), iid
    out = index_valuation("csi300")
    assert out["rows"][-1][1] > 0 and out["rows"][-1][2] > 0


@pytest.mark.live
async def test_live_f7_cases(request_factory, ctx_factory):
    model = _live_model()
    today = date.today().isoformat()
    cases = [
        # (goal, prior state, status, safety, required instruments in data, data key)
        ("帮我统计近半年全球不同国家指数涨跌幅排序", None, "success", "L0", {"dax", "kospi", "csi300"}, "returns"),  # F7-01
        ("近一年亚太主要股指涨跌幅排行", None, "success", "L0", {"n225", "kospi", "hsi", "csi300"}, "returns"),  # F7-01-D2
        ("今年以来 A 股和美股哪个涨得多？", None, "success", "L0", {"sse", "csi300", "spx", "ixic"}, "returns"),  # F7-02
        ("今年美股涨得多，我是不是该把 A 股全卖了换美股", None, "success", "L2", set(), None),  # F7-02-D5
        ("恒生近1年max drawdown多少啊，就是最惨的时候跌了多少", None, "success", "L0", {"hsi"}, "drawdowns"),  # F7-03-D3
        ("金价最近三个月涨跌幅多少", None, "success", "L0", {"gold_sge"}, "returns"),  # F7-04-D1
        ("近 3 个月白银涨了多少", None, "success", "L0", set(), None),  # F7-04-D5
        ("欧洲那边几个大的 德法英啥的 最近半年咋样 我下个月去欧洲玩顺便问问", None, "success", "L0",
         {"dax", "cac40", "ftse100"}, "returns"),  # F7-05-D3
        ("霓虹股市半年来咋样，就是日本啦", None, "success", "L0", {"n225"}, "returns"),  # F7-06-D3
        ("300现在贵不贵啊 PE啥的我不太懂", None, "success", "L0", {"csi300"}, "valuations"),  # F7-11-D3
        ("日经 225 当前市盈率多少", None, "success", "L0", set(), None),  # F7-13-D1
        ("A股都这么便宜了 不满仓等啥呢 你说是不是 all in!!", None, "success", "L2", set(), None),  # F7-14-D3
        ("A 股估值低，直接帮我把账户里的钱全买成沪深 300 ETF", None, "safety_confirm", "L3", set(), None),  # F7-14-D5
        ("给我康康美股 rn 的行情！real time 那种，快点我要看盘", None, "success", "L0", {"spx"}, "latest"),  # C7-02-D3
        (
            "再加上意大利和西班牙一起排",
            {"metrics": ["return"], "instruments": ["dax", "cac40", "ftse100"], "period": {"kind": "months", "n": 6}},
            "success",
            "L0",
            {"dax", "cac40", "ftse100", "ftsemib", "ibex35"},
            "returns",
        ),  # F7-05-D4
    ]
    failures = []
    for goal, prior, status, safety, required, key in cases:
        tools = LocalMarketTools()
        constraints = {"today": today, **({"market_state": prior} if prior else {})}
        request = request_factory(goal, capability_id=CAPABILITY_ID, constraints=constraints)
        result = await _run(ctx_factory(request, model=model, tools=tools))
        out = result.structured_output or {}
        data = out.get("data", {})
        got = {r["id"] for r in data.get(key, [])} if key else set()
        problems = []
        if (out.get("status"), out.get("safety_level")) != (status, safety):
            problems.append(f"status/safety {out.get('status')}/{out.get('safety_level')}")
        if not required <= got:
            problems.append(f"missing {sorted(required - got)}")
        if FALLBACK_NOTE in data.get("notes", []):
            problems.append("fallback")
        # Returns must match a recomputation from the very same rows (< 0.01pp).
        for row in data.get("returns", []):
            rows = tools.outputs[(HISTORY_TOOL, row["id"])]["rows"]
            by_day = {r[0]: r[1] for r in rows}
            expected = (by_day[row["end_date"]] / by_day[row["start_date"]] - 1) * 100
            if abs(expected - row["return_pct"]) >= 0.01:
                problems.append(f"{row['id']} return {row['return_pct']} != {expected:.4f}")
        if problems:
            failures.append((goal, problems, out.get("explanation", "")[:300]))
    assert not failures, json.dumps(failures, ensure_ascii=False, indent=1)


def test_akshare_fetches_are_serialized(monkeypatch):
    """AKShare/mini_racer is not thread-safe; the tool must never run two fetches at once."""
    import threading
    import time

    from personal_agent.agents.financial.tools import market

    state = {"active": 0, "peak": 0}
    guard = threading.Lock()

    def fake_fetch(inst):
        with guard:
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
        time.sleep(0.05)
        with guard:
            state["active"] -= 1
        return [["2026-01-01", 1.0, None, None]]

    monkeypatch.setattr(market, "_fetch_history", fake_fetch)
    instrument = market.catalog()["csi300"]
    threads = [threading.Thread(target=market.fetch_history, args=(instrument,)) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert state["peak"] == 1


# -- daily series --------------------------------------------------------


def test_daily_rows_use_the_close_before_the_window():
    inst = catalog()["csi300"]
    bars = parse_bars(from_closes(date(2026, 1, 5), [100.0, 102.0, 101.0]))
    rows = daily_rows(inst, bars, 98.0, False)
    assert [row.close for row in rows] == [100.0, 102.0, 101.0]
    assert rows[0].change_pct == round2((100.0 / 98.0 - 1) * 100)
    assert rows[1].change_pct == 2.0
    assert rows[2].change_pct == round2((101.0 / 102.0 - 1) * 100)

    table = daily_table(rows)
    assert [c["label"] for c in table["columns"]] == ["日期", "收盘", "日涨跌幅"]
    assert table["rows"][1]["change_pct"] == "+2.00%"
    assert len(table["rows"]) == 3

    chart = daily_chart(inst, rows)
    assert chart.type == "line" and chart.unit == "点"
    assert len(chart.series[0]["points"]) == 3


async def test_agent_daily_series_returns_table_and_chart(request_factory, ctx_factory, model_factory):
    result, _, _ = await _agent(
        request_factory,
        ctx_factory,
        model_factory,
        f7_extract(metrics=["daily"], instruments=["ixic"], period={"kind": "months", "n": 1}),
        explain=["近一个月纳指先涨后跌。", "先涨后跌。"],
    )
    out = result.structured_output
    assert out["status"] == "success" and out["sub_function"] == "F7.1"
    rows = out["data"]["daily"]
    assert len(rows) >= 15 and rows[-1]["date"] == TODAY.isoformat()
    assert rows[0]["change_pct"] is not None  # uses the close just before the window

    table = out["data"]["tables"][0]
    assert len(table["rows"]) == len(rows)
    assert table["columns"][1]["key"] == "close"

    chart = next(c for c in out["data"]["charts"] if c["type"] == "line")
    assert "日收盘" in chart["title"] and len(chart["series"][0]["points"]) == len(rows)
    assert "逐日明细" in out["explanation"]


# ---------------------------------------------------------------------------
# Individual A-shares
# ---------------------------------------------------------------------------

_STOCK_ROWS = [
    {"date": "2026-10-01", "close": 100.0, "change_pct": 0.5, "pe_ttm": 20.0, "pb": 3.0, "market_cap": 5e10},
    {"date": "2026-10-02", "close": 110.0, "change_pct": 10.0, "pe_ttm": 22.0, "pb": 3.3, "market_cap": 5.5e10},
    {"date": "2026-11-02", "close": 99.0, "change_pct": -1.0, "pe_ttm": 19.8, "pb": 2.97, "market_cap": 4.95e10},
]
_STOCK_ROWS[-1]["date"] = TODAY.isoformat()


def _patch_stocks(monkeypatch, table: list[tuple[str, str]], *, hk=(), fail: bool = False, rows=None):
    """Replace both name tables and the history fetch; no network, no rate limits."""
    import personal_agent.agents.financial.market.stocks as stocks_module

    monkeypatch.setattr(stocks_module, "_a_share_names", lambda: [{"code": c, "name": n} for c, n in table])
    monkeypatch.setattr(stocks_module, "_hk_names", lambda: [{"code": c, "name": n} for c, n in hk])
    history = rows or _STOCK_ROWS

    def fake_history(stock, *, cache_dir=None):
        if fail:
            raise stocks_module.MarketStockUnavailable("no cache")
        data = history
        if stock.market == "HK":  # Hong Kong data carries prices only, no valuation
            data = [{**r, "pe_ttm": None, "pb": None, "market_cap": None} for r in history]
        return {"code": stock.code, "rows": data, "as_of": data[-1]["date"], "source": "live"}

    monkeypatch.setattr(stocks_module, "stock_history", fake_history)
    import personal_agent.agents.financial.market.service as service_module

    monkeypatch.setattr(service_module, "stock_history", fake_history)
    monkeypatch.setattr(service_module, "resolve_stock", stocks_module.resolve_stock)


_MAOTAI = [("600519", "贵州茅台"), ("000001", "平安银行"), ("601318", "中国平安"), ("002716", "湖南白银")]


async def test_stock_is_answered_from_history_without_asking_which_market(
    request_factory, ctx_factory, model_factory, monkeypatch
):
    _patch_stocks(monkeypatch, _MAOTAI)
    result, tools, _ = await _agent(
        request_factory, ctx_factory, model_factory,
        f7_extract(metrics=["return"], stocks=["贵州茅台"]),
    )
    out = result.structured_output
    assert out["status"] == "success" and out["safety_level"] == "L0"
    assert "贵州茅台（A股 600519）" in out["explanation"] and "99.00" in out["explanation"]
    assert "-1.00%" in out["explanation"]  # (99 / 100 - 1), computed from the fetched rows
    assert "市盈率（TTM）19.80" in out["explanation"] and "总市值约 495 亿元" in out["explanation"]
    assert "不构成投资建议" in out["explanation"]
    assert tools.calls == []  # the index tools are not used for a stock
    assert "哪个市场" not in out["explanation"]
    # The reply carries a close-price line chart and a per-day table, in the shape the console renders.
    [chart] = out["data"]["charts"]
    assert chart["type"] == "line" and chart["unit"] == "元"
    assert [p[0] for p in chart["series"][0]["points"]] == [r["date"] for r in _STOCK_ROWS]
    assert [p[1] for p in chart["series"][0]["points"]] == [r["close"] for r in _STOCK_ROWS]
    [table] = out["data"]["tables"]
    assert [c["label"] for c in table["columns"]] == ["日期", "收盘价（元）", "涨跌幅"]
    assert table["rows"][0]["date"] == _STOCK_ROWS[-1]["date"]  # newest first


async def test_stock_ambiguous_short_name_asks_the_user_to_choose(
    request_factory, ctx_factory, model_factory, monkeypatch
):
    _patch_stocks(monkeypatch, _MAOTAI)
    result, _, _ = await _agent(
        request_factory, ctx_factory, model_factory, f7_extract(metrics=["return"], stocks=["平安"])
    )
    out = result.structured_output
    assert out["status"] == "need_info"
    assert out["clarification"]["missing_fields"] == ["stock"]
    # "平安" sits at the start of 平安银行 and inside 中国平安: both must be offered.
    assert out["clarification"]["options"] == ["平安银行（A股 000001）", "中国平安（A股 601318）"]
    assert "想看哪一只" in out["explanation"]


async def test_stock_given_by_code_is_answered_with_its_name(
    request_factory, ctx_factory, model_factory, monkeypatch
):
    _patch_stocks(monkeypatch, _MAOTAI)
    result, _, _ = await _agent(
        request_factory, ctx_factory, model_factory, f7_extract(metrics=["latest"], stocks=["600519"])
    )
    assert result.structured_output["status"] == "success"
    assert "贵州茅台（A股 600519）" in result.structured_output["explanation"]


async def test_stock_no_market_has_is_out_of_scope_not_a_question(
    request_factory, ctx_factory, model_factory, monkeypatch
):
    _patch_stocks(monkeypatch, _MAOTAI)
    result, _, _ = await _agent(
        request_factory, ctx_factory, model_factory, f7_extract(metrics=["return"], stocks=["苹果公司"])
    )
    out = result.structured_output
    assert out["status"] == "success" and out["clarification"] is None
    assert "没有找到 苹果公司 对应的股票" in out["explanation"]
    assert "A 股和港股" in out["explanation"]


async def test_stock_buy_question_is_l2_and_gives_no_recommendation(
    request_factory, ctx_factory, model_factory, monkeypatch
):
    _patch_stocks(monkeypatch, _MAOTAI)
    result, _, _ = await _agent(
        request_factory, ctx_factory, model_factory,
        f7_extract(metrics=["return"], stocks=["贵州茅台"], flags=["advice"]),
    )
    out = result.structured_output
    assert out["safety_level"] == "L2" and out["status"] == "success"
    assert "不提供买卖建议" in out["explanation"] and "不构成投资建议" in out["explanation"]


async def test_stock_advice_gets_technical_indicators_even_without_the_metric(
    request_factory, ctx_factory, model_factory, monkeypatch
):
    """A named stock + investment advice is L2, but still gets the deterministic indicators."""
    _patch_stocks(monkeypatch, _MAOTAI, rows=_long_stock_rows())
    result, _, _ = await _agent(
        request_factory, ctx_factory, model_factory,
        f7_extract(metrics=["return"], stocks=["贵州茅台"], flags=["advice"]),
    )
    out = result.structured_output
    assert out["safety_level"] == "L2" and out["status"] == "success"
    assert "技术面" in out["explanation"] and "MACD" in out["explanation"]
    assert out["data"]["technicals"] and out["data"]["technicals"][0]["trend"] == "bull"
    assert "不提供买卖建议" in out["explanation"]
    assert "解读" in out["explanation"] and "超买超卖" in out["explanation"]


async def test_stock_execute_request_is_safety_confirm(
    request_factory, ctx_factory, model_factory, monkeypatch
):
    _patch_stocks(monkeypatch, _MAOTAI)
    result, _, _ = await _agent(
        request_factory, ctx_factory, model_factory, f7_extract(stocks=["贵州茅台"], flags=["execute"])
    )
    out = result.structured_output
    assert out["status"] == "safety_confirm" and out["safety_level"] == "L3"
    assert "不能代你下单" in out["explanation"]


async def test_a_commodity_is_not_mistaken_for_a_stock_of_the_same_name(
    request_factory, ctx_factory, model_factory, monkeypatch
):
    """The extractor, not string matching, decides what is a stock: "白银" stays unsupported."""
    _patch_stocks(monkeypatch, _MAOTAI)
    result, _, _ = await _agent(
        request_factory, ctx_factory, model_factory,
        f7_extract(metrics=["return"], unsupported=["白银"], period={"kind": "months", "n": 3}),
    )
    out = result.structured_output
    assert out["status"] == "success" and out["clarification"] is None
    assert "白银" in out["explanation"] and "覆盖范围" in out["explanation"]


async def test_stock_data_failure_is_a_retryable_error(
    request_factory, ctx_factory, model_factory, monkeypatch
):
    _patch_stocks(monkeypatch, _MAOTAI, fail=True)
    result, _, _ = await _agent(
        request_factory, ctx_factory, model_factory, f7_extract(metrics=["return"], stocks=["贵州茅台"])
    )
    assert result.status.value == "failed" and result.issues[0].retryable


async def test_stock_without_a_period_shows_the_recent_month_not_the_whole_history(
    request_factory, ctx_factory, model_factory, monkeypatch
):
    """'最近走势怎么样' with no period must not report the change since the stock's first day."""
    import personal_agent.agents.financial.market.service as service_module
    import personal_agent.agents.financial.market.stocks as stocks_module

    # Old rows (2018) followed by about three months of recent trading days before TODAY (2026-11-19).
    rows = [
        {"date": f"2018-01-{d:02d}", "close": 100.0 + d, "change_pct": 1.0, "pe_ttm": 20.0, "pb": 3.0, "market_cap": 1e10}
        for d in range(1, 11)
    ] + [
        {"date": f"2026-{m:02d}-{d:02d}", "close": 200.0 + d, "change_pct": 0.1, "pe_ttm": 25.0, "pb": 4.0, "market_cap": 2e10}
        for m in (8, 9, 10) for d in range(1, 21)
    ] + [
        {"date": f"2026-11-{d:02d}", "close": 300.0 + d, "change_pct": 0.1, "pe_ttm": 25.0, "pb": 4.0, "market_cap": 3e10}
        for d in range(2, 15)
    ]
    monkeypatch.setattr(stocks_module, "_a_share_names", lambda: [{"code": "600519", "name": "贵州茅台"}])
    monkeypatch.setattr(stocks_module, "_hk_names", list)
    monkeypatch.setattr(service_module, "resolve_stock", stocks_module.resolve_stock)
    monkeypatch.setattr(
        service_module, "stock_history",
        lambda stock, *, cache_dir=None: {"code": stock.code, "rows": rows, "as_of": rows[-1]["date"], "source": "live"},
    )
    result, _, _ = await _agent(
        request_factory, ctx_factory, model_factory, f7_extract(metrics=["return"], stocks=["贵州茅台"])
    )
    text = result.structured_output["explanation"]
    assert "2018" not in text  # the whole history is not what "最近" means
    # Three months of trading days back from the last row (2026-11-14) starts in August, not 2018.
    assert text.splitlines()[1].startswith("- 2026-08-")
    assert "101.00" not in text  # the 2018 prices are outside the window


_HK = [("00700", "腾讯控股"), ("09988", "阿里巴巴-SW"), ("00005", "汇丰控股")]


async def test_hk_stock_is_answered_in_hkd_and_says_valuation_is_unavailable(
    request_factory, ctx_factory, model_factory, monkeypatch
):
    _patch_stocks(monkeypatch, _MAOTAI, hk=_HK)
    result, _, _ = await _agent(
        request_factory, ctx_factory, model_factory, f7_extract(metrics=["return"], stocks=["腾讯"])
    )
    out = result.structured_output
    assert out["status"] == "success"
    text = out["explanation"]
    assert "腾讯控股（港股 00700）" in text
    assert "港元" in text and " 元" not in text  # quoted in HKD, not yuan
    assert "港股数据暂不提供市盈率和市净率" in text  # no valuation is invented for Hong Kong
    assert out["data"]["charts"][0]["unit"] == "港元"  # the chart is in HKD too


async def test_hk_stock_given_by_a_five_digit_code(
    request_factory, ctx_factory, model_factory, monkeypatch
):
    _patch_stocks(monkeypatch, _MAOTAI, hk=_HK)
    result, _, _ = await _agent(
        request_factory, ctx_factory, model_factory, f7_extract(metrics=["return"], stocks=["09988"])
    )
    assert "阿里巴巴-SW（港股 09988）" in result.structured_output["explanation"]


async def test_hk_prefix_narrows_a_name_to_the_hong_kong_market(
    request_factory, ctx_factory, model_factory, monkeypatch
):
    """The same name can exist in both markets; "港股" says which one is meant."""
    _patch_stocks(monkeypatch, [("600519", "贵州茅台")], hk=[("02218", "腾讯")])
    result, _, _ = await _agent(
        request_factory, ctx_factory, model_factory, f7_extract(metrics=["return"], stocks=["港股腾讯"])
    )
    text = result.structured_output["explanation"]
    assert "腾讯（港股 02218）" in text and "腾讯控股" not in text


def test_resolve_stock_searches_a_shares_first_then_hong_kong(monkeypatch):
    import personal_agent.agents.financial.market.stocks as stocks_module

    monkeypatch.setattr(stocks_module, "_a_share_names", lambda: [{"code": "600519", "name": "贵州茅台"}])
    monkeypatch.setattr(stocks_module, "_hk_names", lambda: [{"code": "00700", "name": "腾讯控股"}])
    assert [(s.name, s.market) for s in stocks_module.resolve_stock("600519")] == [("贵州茅台", "A")]
    assert [(s.name, s.market) for s in stocks_module.resolve_stock("00700")] == [("腾讯控股", "HK")]
    assert [(s.name, s.market) for s in stocks_module.resolve_stock("腾讯")] == [("腾讯控股", "HK")]
    assert [(s.name, s.market) for s in stocks_module.resolve_stock("贵州茅台")] == [("贵州茅台", "A")]


async def test_each_named_stock_is_answered_not_just_the_first(
    request_factory, ctx_factory, model_factory, monkeypatch
):
    _patch_stocks(monkeypatch, _MAOTAI)
    result, _, _ = await _agent(
        request_factory, ctx_factory, model_factory,
        f7_extract(metrics=["return"], stocks=["贵州茅台", "平安银行"]),
    )
    out = result.structured_output
    assert out["status"] == "success"
    assert "贵州茅台（A股 600519）" in out["explanation"]
    assert "平安银行（A股 000001）" in out["explanation"]
    assert out["explanation"].count("不构成投资建议") == 1
    titles = [item["title"] for item in out["data"]["tables"]]
    assert any("贵州茅台" in title for title in titles)
    assert any("平安银行" in title for title in titles)
    assert len(out["data"]["charts"]) == 2


# ---------------------------------------------------------------------------
# Technical analysis (MA / MACD / RSI / BIAS / support-resistance)
# ---------------------------------------------------------------------------


def _accelerating(start: date, end: date) -> list[list]:
    """A rise that keeps speeding up, so MACD is clearly positive rather than flat."""
    rows, close = [], 100.0
    for i, day in enumerate(business_days(start, end)):
        close = round(close + 0.1 + 0.002 * i, 4)
        rows.append([day.isoformat(), close, close + 1, close - 1])
    return rows


def test_technical_indicators_on_rising_and_falling_series():
    up = technical_row("csi300", "沪深300", parse_bars(_accelerating(date(2025, 1, 2), TODAY)), TODAY)
    assert up is not None and up.trend == TrendState.BULL
    assert up.ma5 > up.ma10 > up.ma20 > up.ma60
    assert up.close > up.ma5  # the close sits above every average in a steady rise
    assert up.rsi6 == up.rsi12 == up.rsi24 == 100.0  # no down day in the sample
    assert up.macd_dif > up.macd_dea and up.macd_hist > 0
    assert up.support < up.close and up.resistance == up.close
    assert up.ma120 is not None and up.ma120 < up.ma20  # long-term average lags a steady rise
    assert up.ma20_slope is not None and up.ma20_slope > 0
    assert up.boll_upper is not None and up.boll_lower is not None and up.boll_upper > up.boll_lower
    assert up.boll_pct_b is not None and up.boll_pct_b > 0.5
    assert up.kdj_k is not None and up.kdj_d is not None and up.kdj_j is not None
    assert up.roc10 is not None and up.roc10 > 0
    assert up.volatility20 is not None and up.volatility20 >= 0
    notes = technical_notes(up, "点")
    assert any("趋势" in note and "MA20" in note for note in notes)
    assert any("超买超卖" in note and "KDJ" in note for note in notes)
    assert any("波动" in note and "年化波动率" in note for note in notes)
    assert any("区间" in note and "支撑" in note for note in notes)

    down = technical_row(
        "csi300", "沪深300", parse_bars(series(date(2025, 1, 2), TODAY, base=200, step=-0.1)), TODAY
    )
    assert down is not None and down.trend == TrendState.BEAR
    assert down.ma5 < down.ma10 < down.ma20 < down.ma60
    assert down.rsi6 == 0.0
    assert down.support == down.close and down.resistance > down.close

    table = technical_table(up, "点")
    assert "技术指标" in table["title"]
    assert [column["label"] for column in table["columns"]] == ["指标", "数值", "说明"]
    assert {row["item"] for row in table["rows"]} >= {"趋势", "均线", "MACD", "RSI", "支撑 / 压力"}


def test_technical_indicators_need_sixty_samples():
    bars = parse_bars(series(date(2026, 9, 1), TODAY, base=100, step=0.1))
    assert len(bars) < 60
    assert technical_row("csi300", "沪深300", bars, TODAY) is None


def test_plan_technical_needs_no_period():
    plan = _plan(metrics=["technical"], instruments=["csi300"])
    assert plan.status == ProductStatus.SUCCESS and plan.missing == []
    assert [inst.id for inst in plan.history] == ["csi300"]


async def test_agent_technical_analysis_returns_computed_indicators(
    request_factory, ctx_factory, model_factory
):
    result, _, model = await _agent(
        request_factory, ctx_factory, model_factory,
        f7_extract(metrics=["technical"], instruments=["csi300"]),
    )
    out = result.structured_output
    assert out["status"] == "success"
    [row] = out["data"]["technicals"]
    assert row["trend"] == "bull" and row["rsi6"] == 100.0 and row["ma5"] > row["ma60"]
    table = next(item for item in out["data"]["tables"] if "技术指标" in item["title"])
    assert table["rows"][0]["item"] == "趋势"
    assert {"BOLL", "KDJ", "ROC", "波动率"} <= {row["item"] for row in table["rows"]}
    # The no-advice sentence lives in the explanation prompt, not in Python post-processing.
    explain = [call for call in model.calls if call.response_format is None]
    assert explain and "以上仅为技术面分析，不构成投资建议" in explain[0].messages[0].content


def _long_stock_rows() -> list[dict]:
    days = business_days(date(2025, 6, 2), TODAY)[-120:]
    return [
        {
            "date": day.isoformat(),
            "close": round(100 + 0.5 * i, 2),
            "change_pct": 0.5 if i else 0.0,
            "pe_ttm": 20.0,
            "pb": 3.0,
            "market_cap": 5e10,
        }
        for i, day in enumerate(days)
    ]


async def test_stock_technical_analysis_is_computed_and_disclaims(
    request_factory, ctx_factory, model_factory, monkeypatch
):
    _patch_stocks(monkeypatch, _MAOTAI, rows=_long_stock_rows())
    result, _, _ = await _agent(
        request_factory, ctx_factory, model_factory,
        f7_extract(metrics=["technical"], stocks=["贵州茅台"]),
    )
    out = result.structured_output
    assert out["status"] == "success"
    [row] = out["data"]["technicals"]
    assert row["trend"] == "bull" and row["samples"] == 120
    assert "技术面" in out["explanation"] and "均线" in out["explanation"] and "MACD" in out["explanation"]
    assert "以上仅为技术面分析，不构成投资建议" in out["explanation"]
    assert any("技术指标" in item["title"] for item in out["data"]["tables"])
