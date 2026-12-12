"""Daily bars from purbayasadewa.id.

The chart pages embed the OHLCV series (about two years of daily bars) in their HTML, so a plain GET of the public
page - the same one a visitor opens, no login - is enough. One request per asset per refresh, spaced out, with an
honest User-Agent. If the site changes its markup the parser returns nothing and the asset is flagged with an error
instead of silently producing garbage.
"""
from __future__ import annotations

import asyncio
import bisect
import json
import logging
import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import httpx

from ...db import execute, get_conn, query, query_one, transaction, utcnow

log = logging.getLogger("lab.data")

BASE_URL = "https://purbayasadewa.id/idx/"
USER_AGENT = "starlight-personal-research/1.0 (personal strategy research, 1 request per asset per refresh)"
REQUEST_GAP_SEC = 1.5
DAY_MS = 86_400_000
WIB = timezone(timedelta(hours=7), "WIB")


@dataclass(frozen=True)
class Asset:
    symbol: str      # 'crypto:BTC'
    kind: str        # crypto | stock | index | commodity
    code: str
    path: str
    name: str

    @property
    def tradable(self) -> bool:
        return self.kind != "index"      # an index is a regime reference, not something you can buy directly


ASSETS: list[Asset] = (
    [Asset(f"crypto:{c}", "crypto", c, f"kripto/{c.lower()}", n)
     for c, n in (("BTC", "Bitcoin"), ("ETH", "Ethereum"), ("BNB", "BNB"), ("SOL", "Solana"), ("XRP", "XRP"))]
    + [Asset("commodity:emas", "commodity", "emas", "komoditas/emas", "Emas"),
       Asset("commodity:perak", "commodity", "perak", "komoditas/perak", "Perak")]
    + [Asset("index:IHSG", "index", "IHSG", "saham/IHSG", "IHSG")]
    + [Asset(f"stock:{c}", "stock", c, f"saham/{c}", c)
       for c in "BBCA BBRI BMRI TLKM ASII ANTM UNVR ICBP ADRO GOTO PGAS INDF".split()]
)
ASSET_BY_SYMBOL = {a.symbol: a for a in ASSETS}

_BARS_RE = re.compile(r'bars:"(\[\[.*?\]\])"', re.S)


def parse_bars(html: str) -> list[tuple[int, float, float, float, float, float]]:
    """Extract [(ts_ms, o, h, l, c, volume)] from a chart page. Returns [] when the markup is not recognised."""
    m = _BARS_RE.search(html)
    if not m:
        return []
    try:
        raw = json.loads(m.group(1).replace('\\"', '"'))
    except ValueError:
        return []
    out = []
    for row in raw:
        try:
            ts, o, h, l, c = int(row[0]), float(row[1]), float(row[2]), float(row[3]), float(row[4])
            v = float(row[5]) if len(row) > 5 and row[5] is not None else 0.0
        except (TypeError, ValueError, IndexError):
            continue
        if not all(math.isfinite(x) and x > 0 for x in (o, h, l, c)) or h < l or h < max(o, c) - 1e-9 * h \
                or l > min(o, c) + 1e-9 * l:
            continue                                     # corrupt bar: skip rather than poison indicators
        out.append((ts, o, h, l, c, v))
    out.sort(key=lambda b: b[0])
    return out


def bar_date(ts_ms: int):
    """Trading date (WIB) of a bar: the site stamps daily bars at 17:00 UTC, i.e. 00:00 WIB of the next day."""
    return (datetime.fromtimestamp(ts_ms / 1000, timezone.utc) + timedelta(hours=7)).date()


def is_closed(ts_ms: int, now_ms: int) -> bool:
    return ts_ms + DAY_MS <= now_ms


def store_bars(symbol: str, bars: list[tuple]) -> int:
    if not bars:
        return 0
    with transaction() as conn:
        conn.executemany(
            "INSERT INTO lab_bars(symbol, ts_ms, open, high, low, close, volume) VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(symbol, ts_ms) DO UPDATE SET open=excluded.open, high=excluded.high, low=excluded.low, "
            "close=excluded.close, volume=excluded.volume",
            [(symbol, *b) for b in bars])
    return len(bars)


def load_bars(symbol: str, now_ms: int | None = None, closed_only: bool = True) -> list[dict]:
    """Bars oldest-first. closed_only drops the still-forming current day (24h markets)."""
    rows = query("SELECT ts_ms, open, high, low, close, volume FROM lab_bars WHERE symbol=? ORDER BY ts_ms", (symbol,))
    out = [dict(r) for r in rows]
    if closed_only:
        now_ms = now_ms if now_ms is not None else int(datetime.now(timezone.utc).timestamp() * 1000)
        out = [b for b in out if is_closed(b["ts_ms"], now_ms)]
    return out


def _upsert_asset(a: Asset, *, bars: int, last_bar_ms: int | None, error: str | None) -> None:
    execute(
        "INSERT INTO lab_assets(symbol, kind, code, name, path, bars, last_bar_ms, fetched_at, error) "
        "VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(symbol) DO UPDATE SET bars=excluded.bars, "
        "last_bar_ms=COALESCE(excluded.last_bar_ms, lab_assets.last_bar_ms), fetched_at=excluded.fetched_at, "
        "error=excluded.error",
        (a.symbol, a.kind, a.code, a.name, a.path, bars, last_bar_ms, utcnow(), error))


async def refresh_assets(assets: list[Asset] | None = None, client: httpx.AsyncClient | None = None,
                         gap_sec: float = REQUEST_GAP_SEC) -> dict[str, str]:
    """Fetch and store bars. Returns {symbol: 'ok N bars' | 'error ...'}. Never raises for a single asset."""
    assets = assets if assets is not None else ASSETS
    own = client is None
    client = client or httpx.AsyncClient(timeout=30, follow_redirects=True, headers={"User-Agent": USER_AGENT})
    result: dict[str, str] = {}
    try:
        for i, a in enumerate(assets):
            if i:
                await asyncio.sleep(gap_sec)
            try:
                r = await client.get(BASE_URL + a.path)
                if r.status_code != 200:
                    raise RuntimeError(f"HTTP {r.status_code}")
                bars = parse_bars(r.text)
                if len(bars) < 60:
                    raise RuntimeError(f"hanya {len(bars)} bar terbaca (format situs berubah?)")
                store_bars(a.symbol, bars)
                _upsert_asset(a, bars=len(bars), last_bar_ms=bars[-1][0], error=None)
                result[a.symbol] = f"ok {len(bars)} bar"
            except Exception as e:                       # one asset failing must not stop the rest
                msg = f"{type(e).__name__}: {e}"[:200]
                _upsert_asset(a, bars=0, last_bar_ms=None, error=msg)
                result[a.symbol] = f"error {msg}"
                log.warning("lab fetch %s failed: %s", a.symbol, msg)
    finally:
        if own:
            await client.aclose()
    return result


def last_refresh_age_hours() -> float | None:
    row = query_one("SELECT MAX(fetched_at) AS t FROM lab_assets WHERE error IS NULL")
    if not row or not row["t"]:
        return None
    from ...db import parse_iso
    t = parse_iso(row["t"])
    return None if t is None else (datetime.now(timezone.utc) - t).total_seconds() / 3600


# ----------------------------------------------------------------------------- funding rates (perpetual swaps)

def load_funding_book() -> dict[str, tuple[list[int], list[float]]]:
    """{coin: (timestamps_ms, cumulative_rates)} so any bar's funding is two bisects. Empty dict when not downloaded."""
    book: dict[str, tuple[list[int], list[float]]] = {}
    rows = query("SELECT code, ts_ms, rate FROM lab_funding ORDER BY code, ts_ms")
    for r in rows:
        ts, cum = book.setdefault(r["code"], ([], [0.0]))
        ts.append(r["ts_ms"])
        cum.append(cum[-1] + r["rate"])
    return book


def funding_per_bar(book: dict, code: str, bar_ts: list[int], span_ms: int = DAY_MS) -> list[float] | None:
    """Sum of funding rates inside each bar [ts, ts+span). None if this coin has no funding history at all
    (then the strategy is simulated without funding and the report says so)."""
    if code not in book:
        return None
    ts, cum = book[code]
    return [cum[bisect.bisect_left(ts, t + span_ms)] - cum[bisect.bisect_left(ts, t)] for t in bar_ts]
