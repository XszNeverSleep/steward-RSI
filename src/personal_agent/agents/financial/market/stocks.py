"""Individual stock lookup: turns what the user said (name or code) into one stock, or asks.

The F7 catalog lists indices, gold and FX and is small enough to show the model. Individual
stocks number in the thousands, so they are resolved here instead: an exact name or code wins;
a short name that is contained in several stock names is returned as choices for the user to
pick from. Nothing is guessed.

Two markets, each with its own name table and history source:

* A-shares (Shanghai / Shenzhen / Beijing) from East Money through ``stock_value_em``, which
  also carries PE, PB and market cap.
* Hong Kong stocks from Sina (``stock_hk_hist_sina`` / ``stock_hk_spot_sina``), which has no
  valuation figures; Sina is used because the East Money endpoints rate-limit this host hard.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from datetime import date
from functools import cache
from pathlib import Path

import akshare as ak

from personal_agent.agents.financial.tools.market import _AKSHARE_LOCK

A_SHARE_CODE = re.compile(r"^[036]\d{5}$")  # Shenzhen 00/02/30, Shanghai 60/68; Beijing 4/8 below
BJ_CODE = re.compile(r"^[48]\d{5}$")
HK_CODE = re.compile(r"^\d{5}$")  # Hong Kong codes are 5 digits; "00700" and "700" both occur
STOCK_CACHE_DIR = Path("artifacts/market_cache")

A_SHARE = "A"
HK = "HK"
MARKET_LABEL = {A_SHARE: "A股", HK: "港股"}


class MarketStockUnavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class Stock:
    code: str
    name: str
    market: str = A_SHARE

    @property
    def label(self) -> str:
        return f"{self.name}（{MARKET_LABEL[self.market]} {self.code}）"


def _cache(name: str) -> Path:
    return STOCK_CACHE_DIR / name


def _normalize(text: str) -> str:
    """Drop spaces and fold full-width letters and digits to ASCII.

    Tables mix the two forms: "万  科Ａ", "腾讯控股－Ｒ". Folding only some letters (as an
    earlier version did) left names such as Ｒ unmatched by any rule written with ASCII.
    """
    text = re.sub(r"\s+", "", text)
    return "".join(
        chr(ord(ch) - 0xFEE0) if "！" <= ch <= "～" else ch for ch in text
    ).upper()


@cache
def _a_share_names() -> list[dict[str, str]]:
    """[{code, name}] for every A-share; cached on disk because the source rate-limits."""
    path = _cache("a_share_names.json")
    try:
        with _AKSHARE_LOCK:
            df = ak.stock_info_a_code_name()
        rows = [
            {"code": str(c).zfill(6), "name": str(n).strip()}
            for c, n in zip(df["code"], df["name"], strict=True)
        ]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        return rows
    except Exception:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
        raise


@cache
def _hk_names() -> list[dict[str, str]]:
    """[{code, name}] for Hong Kong stocks, from Sina's quote table (it carries the Chinese names)."""
    path = _cache("hk_names.json")
    try:
        with _AKSHARE_LOCK:
            df = ak.stock_hk_spot_sina()
        rows = [
            {"code": str(c).zfill(5), "name": str(n).strip()}
            for c, n in zip(df["代码"], df["中文名称"], strict=True)
            if str(n).strip() and str(n).strip() != "-"
        ]
        if not rows:
            raise ValueError("empty Hong Kong name table")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        return rows
    except Exception:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
        raise


def _lookup(query: str, rows: list[dict[str, str]], market: str, *, zero_pad: int, is_code) -> list[Stock]:
    """Exact code, then exact name, then names that start with the text (at most 8, for a choice)."""
    if not query:
        return []
    if is_code(query):
        code = query.zfill(zero_pad)
        return [Stock(r["code"], r["name"], market) for r in rows if r["code"] == code]
    exact = [Stock(r["code"], r["name"], market) for r in rows if _normalize(r["name"]) == query]
    if exact:
        return exact
    # A market prefix or suffix the table does not carry ("贵州茅台A股", "万科A", "腾讯港股").
    stripped = re.sub(r"^(港股|A股)|(A股|港股|股票|股份)$", "", query)
    if stripped != query:
        exact = [Stock(r["code"], r["name"], market) for r in rows if _normalize(r["name"]) == stripped]
        if exact:
            return exact
    # A short name can sit anywhere in a stock's name: "平安银行" starts with 平安, "中国平安"
    # only contains it. Keep every name that contains the text, with names starting with it
    # first; drop RMB counters, which are the same company as their main line.
    names = [(_normalize(r["name"]), r) for r in rows]
    starts = [r for n, r in names if n.startswith(query)]
    contains = [r for n, r in names if query in n and r not in starts]
    return [Stock(r["code"], r["name"], market) for r in [*starts, *contains] if not _is_other_trading_line(r)][:8]


def _is_other_trading_line(row: dict[str, str]) -> bool:
    """A Hong Kong RMB counter is the same company as its main line, so it is kept out of a
    choice list. It is recognised by its code (8xxxx / 9xxxx), not by its name: counters are
    suffixed -R / -WR / -SWR, but so are ordinary companies such as FORTIOR.
    """
    return row["code"].startswith(("8", "9"))


def resolve_stock(text: str) -> list[Stock]:
    """Every stock the text can mean, searching both markets.

    A 6-digit number is an A-share code and a 5-digit one a Hong Kong code. For a name, the
    market is not known in advance, so A-shares are searched first and Hong Kong only when the
    text says 港股 or nothing matched.
    """
    query = _normalize(text)
    if not query:
        return []
    if A_SHARE_CODE.match(query) or BJ_CODE.match(query):
        return _lookup(query, _a_share_names(), A_SHARE, zero_pad=6, is_code=lambda q: True)
    if HK_CODE.match(query):
        return _lookup(query, _hk_names(), HK, zero_pad=5, is_code=lambda q: True)
    if query.startswith("港股"):
        return _lookup(query.removeprefix("港股"), _hk_names(), HK, zero_pad=5, is_code=lambda q: False)
    found = _lookup(query, _a_share_names(), A_SHARE, zero_pad=6, is_code=lambda q: False)
    if found and len(found) == 1 and _normalize(found[0].name) == query:
        return found
    # A short name ("平安", "腾讯") or an unknown name: Hong Kong may hold the better match.
    return found + _lookup(query, _hk_names(), HK, zero_pad=5, is_code=lambda q: False)


def _number(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(number) else number


def _load(code: str, key: str, fetch) -> dict:
    """Fetch and cache; on failure fall back to the last good copy on disk."""
    path = _cache(f"{key}_{code}.json")
    try:
        rows = fetch(code)
        if not rows:
            raise ValueError("empty response")
        payload = {"code": code, "rows": rows, "as_of": rows[-1]["date"]}
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return {**payload, "source": "live"}
    except Exception as exc:
        if not path.exists():
            raise MarketStockUnavailable(f"{type(exc).__name__}; no cache") from exc
        cached = json.loads(path.read_text(encoding="utf-8"))
        return {**cached, "source": "cache", "error": type(exc).__name__}


def _a_share_rows(code: str) -> list[dict]:
    """Daily close, change, PE, PB and market cap from one East Money call (the quote endpoint
    that would otherwise be needed is the one that rate-limits hardest)."""
    with _AKSHARE_LOCK:
        df = ak.stock_value_em(symbol=code)
    rows = []
    for d, close, change, pe, pb, cap in zip(
        df["数据日期"], df["当日收盘价"], df["当日涨跌幅"], df["PE(TTM)"], df["市净率"], df["总市值"], strict=True
    ):
        close_value = _number(close)
        if close_value is None:
            continue
        rows.append({
            "date": str(d)[:10], "close": close_value, "change_pct": _number(change),
            "pe_ttm": _number(pe), "pb": _number(pb), "market_cap": _number(cap),
        })
    return rows


def _hk_rows(code: str) -> list[dict]:
    """Daily close and change from Sina; Hong Kong data carries no valuation figures."""
    with _AKSHARE_LOCK:
        df = ak.stock_hk_hist_sina(symbol=code)
    rows, previous = [], None
    for d, close in zip(df["date"], df["close"], strict=True):
        close_value = _number(close)
        if close_value is None:
            continue
        change = round((close_value / previous - 1) * 100, 4) if previous else 0.0
        rows.append({"date": str(d)[:10], "close": close_value, "change_pct": change,
                     "pe_ttm": None, "pb": None, "market_cap": None})
        previous = close_value
    return rows


def stock_history(stock: Stock, *, cache_dir: Path | None = None) -> dict:
    if stock.market == HK:
        return _load(stock.code, "stock_hk", _hk_rows)
    return _load(stock.code, "stock", _a_share_rows)


def latest_trade_date(rows: list[dict]) -> date | None:
    return date.fromisoformat(rows[-1]["date"]) if rows else None
