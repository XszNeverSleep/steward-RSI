"""F7 market data tools: AKShare daily history and A-share PE/PB, with a local JSON cache.

Tool ids: financial.market_history, financial.index_valuation. The shared `@tool` decorator and
ToolRegistry are still stubs, so these are plain functions; the agent reaches them only through
`ctx.tools.call(tool_id, args)`.
"""

from __future__ import annotations

import json
import math
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from personal_agent.agents.financial.market.catalog import catalog
from personal_agent.agents.financial.market.models import Instrument

HISTORY_TOOL = "financial.market_history"
VALUATION_TOOL = "financial.index_valuation"
CACHE_ENV = "PA_MARKET_CACHE_DIR"
DEFAULT_CACHE_DIR = Path(__file__).resolve().parents[5] / "artifacts" / "market_cache"

Fetcher = Callable[[Instrument], list[list[Any]]]

# AKShare (and the mini_racer V8 it embeds) is not thread-safe: concurrent first calls crash
# the process with "FATAL address_pool_manager.cc" and some sources raise AttributeError.
_AKSHARE_LOCK = threading.Lock()


class MarketDataUnavailable(RuntimeError):
    pass


def _cache_dir(cache_dir: Path | None) -> Path:
    return cache_dir or Path(os.environ.get(CACHE_ENV) or DEFAULT_CACHE_DIR)


def _day(value: Any) -> str:
    return str(value)[:10]


def _num(value: Any) -> float | None:
    if value is None:
        return None
    number = float(value)
    return None if math.isnan(number) else number


def _valid_rows(rows: list[list[Any]]) -> list[list[Any]]:
    """Drop rows whose close is missing or non-positive.

    Sina sometimes returns 0.0 as a placeholder for the latest day (seen for KOSPI, N225,
    SENSEX and JCI). A zero close would be read as a -100% return, so it is never data.
    """
    return [r for r in rows if len(r) > 1 and isinstance(r[1], (int, float)) and r[1] > 0]


def fetch_history(inst: Instrument) -> list[list[Any]]:
    """[[iso_date, close, high, low], ...] ascending, from AKShare."""
    with _AKSHARE_LOCK:
        return _fetch_history(inst)


def _fetch_history(inst: Instrument) -> list[list[Any]]:
    import akshare as ak

    src = inst.source
    if src.fn == "fx_central_parity_safe":
        df = ak.fx_central_parity_safe()
        rows = [[_day(d), _num(v), None, None] for d, v in zip(df["日期"], df[src.symbol], strict=True)]
        rows = [[d, round(c * src.scale, 6), h, low] for d, c, h, low in rows if c is not None and c > 0]
    else:
        df = getattr(ak, src.fn)(symbol=src.symbol)
        rows = []
        for d, c, h, low in zip(df["date"], df["close"], df["high"], df["low"], strict=True):
            close = _num(c)
            if close is None or close <= 0:
                continue
            high, lo = _num(h), _num(low)
            rows.append([
                _day(d),
                round(close * src.scale, 6),
                round(high * src.scale, 6) if high is not None else None,
                round(lo * src.scale, 6) if lo is not None else None,
            ])
    return sorted(rows, key=lambda r: r[0])


def fetch_valuation(inst: Instrument) -> list[list[Any]]:
    """[[iso_date, pe_ttm, pb], ...] ascending, from Legulegu via AKShare."""
    with _AKSHARE_LOCK:
        return _fetch_valuation(inst)


def _fetch_valuation(inst: Instrument) -> list[list[Any]]:
    import akshare as ak

    pe = ak.stock_index_pe_lg(symbol=inst.valuation)
    pb = ak.stock_index_pb_lg(symbol=inst.valuation)
    pb_by_day = {_day(d): _num(v) for d, v in zip(pb["日期"], pb["市净率"], strict=True)}
    rows = [[_day(d), _num(v), pb_by_day.get(_day(d))] for d, v in zip(pe["日期"], pe["滚动市盈率"], strict=True)]
    return sorted((r for r in rows if r[1] is not None), key=lambda r: r[0])


def _load(kind: str, instrument_id: str, fetch: Fetcher, cache_dir: Path | None) -> dict[str, Any]:
    inst = catalog().get(instrument_id)
    if inst is None:
        raise MarketDataUnavailable(f"unknown instrument: {instrument_id}")
    if kind == "valuation" and not inst.valuation:
        raise MarketDataUnavailable(f"no valuation source: {instrument_id}")
    path = _cache_dir(cache_dir) / f"{kind}_{instrument_id}.json"
    try:
        rows = fetch(inst)
        rows = _valid_rows(rows)
        if not rows:
            raise MarketDataUnavailable("empty response")
    except Exception as exc:
        if not path.exists():
            raise MarketDataUnavailable(f"{type(exc).__name__}; no cache") from exc
        cached = json.loads(path.read_text(encoding="utf-8"))
        rows = _valid_rows(cached.get("rows") or [])
        if not rows:
            raise MarketDataUnavailable(f"{type(exc).__name__}; cache has no valid row") from exc
        return {**cached, "rows": rows, "as_of": rows[-1][0], "source": "cache",
                "error": type(exc).__name__}
    payload = {"instrument_id": instrument_id, "rows": rows, "as_of": rows[-1][0]}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return {**payload, "source": "live"}


def market_history(
    instrument_id: str, *, fetch: Fetcher = fetch_history, cache_dir: Path | None = None
) -> dict[str, Any]:
    return _load("history", instrument_id, fetch, cache_dir)


def index_valuation(
    instrument_id: str, *, fetch: Fetcher = fetch_valuation, cache_dir: Path | None = None
) -> dict[str, Any]:
    return _load("valuation", instrument_id, fetch, cache_dir)


TOOLS = {HISTORY_TOOL: market_history, VALUATION_TOOL: index_valuation}
