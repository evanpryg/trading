"""Market snapshot builder, trend derivation and kline storage (read-only market intelligence)."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Iterable

from ...db import execute, parse_iso, query, query_one, to_iso, transaction, utcnow
from .sources import INTERVAL_MS, Kline, MarketDataSource, SourceApiError

log = logging.getLogger("market.service")

TREND_INTERVAL = "60"
TREND_BARS = 120


# ------------------------------------------------------------------ trend (pure)

def ema(values: list[float], period: int) -> list[float]:
    """Exponential moving average seeded with the SMA of the first `period` values."""
    if period <= 0 or len(values) < period:
        return []
    k = 2 / (period + 1)
    out = [sum(values[:period]) / period]
    for v in values[period:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def derive_trend(closes: list[float], fast: int = 20, slow: int = 50, slope_bars: int = 5,
                 min_spread: float = 0.001) -> str | None:
    """'up' / 'down' / 'sideways' from EMA20 vs EMA50 (1h) and the EMA20 slope; None if not enough data.

    up:   EMA20 above EMA50 by > 0.1% and EMA20 rising over the last `slope_bars` bars
    down: EMA20 below EMA50 by > 0.1% and EMA20 falling
    else: sideways
    """
    if len(closes) < slow + slope_bars:
        return None
    ef, es = ema(closes, fast), ema(closes, slow)
    if len(ef) <= slope_bars or not es:
        return None
    spread = (ef[-1] - es[-1]) / es[-1] if es[-1] else 0.0
    slope = ef[-1] - ef[-1 - slope_bars]
    if spread > min_spread and slope > 0:
        return "up"
    if spread < -min_spread and slope < 0:
        return "down"
    return "sideways"


# ------------------------------------------------------------------ klines storage

def store_klines(source: str, symbol: str, interval: str, klines: Iterable[Kline]) -> int:
    rows = [(source, symbol, interval, k.open_time_ms, k.open, k.high, k.low, k.close, k.volume, k.turnover)
            for k in klines]
    if not rows:
        return 0
    with transaction() as conn:
        conn.executemany(
            "INSERT INTO market_klines(source, symbol, interval, open_time_ms, open, high, low, close, volume, turnover) "
            "VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(source, symbol, interval, open_time_ms) DO UPDATE SET "
            "open=excluded.open, high=excluded.high, low=excluded.low, close=excluded.close, "
            "volume=excluded.volume, turnover=excluded.turnover", rows)
    return len(rows)


def last_kline_ms(source: str, symbol: str, interval: str) -> int | None:
    r = query_one("SELECT MAX(open_time_ms) AS m FROM market_klines WHERE source=? AND symbol=? AND interval=?",
                  (source, symbol, interval))
    return r["m"] if r and r["m"] is not None else None


def recent_closes(source: str, symbol: str, interval: str = TREND_INTERVAL, bars: int = TREND_BARS) -> list[float]:
    rows = query("SELECT close FROM market_klines WHERE source=? AND symbol=? AND interval=? "
                 "ORDER BY open_time_ms DESC LIMIT ?", (source, symbol, interval, bars))
    return [r["close"] for r in reversed(rows)]


def prune_klines(retention_days: dict[str, int], now: datetime | None = None) -> int:
    now = now or datetime.now(timezone.utc)
    total = 0
    for interval, days in retention_days.items():
        cutoff = int((now - timedelta(days=days)).timestamp() * 1000)
        total += execute("DELETE FROM market_klines WHERE interval=? AND open_time_ms < ?",
                         (interval, cutoff)).rowcount
    return total


def prune_snapshots(days: int, now: datetime | None = None) -> int:
    cutoff = to_iso((now or datetime.now(timezone.utc)) - timedelta(days=days))
    return execute("DELETE FROM market_snapshots WHERE ts < ?", (cutoff,)).rowcount


# ------------------------------------------------------------------ snapshots

async def build_snapshot(src: MarketDataSource, symbol: str, *, kline_source: str = "bybit") -> dict | None:
    """Ticker (+ OI / funding fallbacks) + derived 1h trend. Returns None when the symbol is unknown."""
    t = await src.get_ticker(symbol)
    if t is None:
        return None
    snap = dict(t)
    snap["symbol"] = symbol
    if snap.get("open_interest") is None:
        try:
            oi = await src.get_open_interest(symbol, "1h", 1)
            snap["open_interest"] = oi[0]["open_interest"] if oi else None
        except SourceApiError:
            pass
    if snap.get("funding_rate") is None:
        try:
            fr = await src.get_funding(symbol, 1)
            snap["funding_rate"] = fr[0]["funding_rate"] if fr else None
        except SourceApiError:
            pass
    snap["trend"] = derive_trend(recent_closes(kline_source, symbol))
    return snap


SNAP_COLS = ("last_price", "mark_price", "index_price", "price_change_24h_pct", "high_24h", "low_24h",
             "volume_24h", "turnover_24h", "open_interest", "funding_rate", "next_funding_at", "trend")


def store_snapshot(snap: dict, *, source: str = "bybit", category: str = "linear", ts: str | None = None) -> int:
    cur = execute(
        f"INSERT INTO market_snapshots(source, category, symbol, ts, {', '.join(SNAP_COLS)}) "
        f"VALUES (?,?,?,?,{','.join('?' * len(SNAP_COLS))})",
        (source, category, snap["symbol"], ts or utcnow(), *(snap.get(c) for c in SNAP_COLS)),
    )
    return int(cur.lastrowid)


def latest_snapshot(symbol: str) -> dict | None:
    r = query_one("SELECT * FROM market_snapshots WHERE symbol=? ORDER BY ts DESC LIMIT 1", (symbol,))
    return dict(r) if r else None


def latest_price(symbol: str, max_age_sec: int | None = None, now: datetime | None = None) -> tuple[float | None, str | None]:
    """Best known last price (snapshot, else last 1m close). Returns (price, ts_iso)."""
    now = now or datetime.now(timezone.utc)
    cands: list[tuple[str, float]] = []
    s = query_one("SELECT last_price, ts FROM market_snapshots WHERE symbol=? AND last_price IS NOT NULL "
                  "ORDER BY ts DESC LIMIT 1", (symbol,))
    if s:
        cands.append((s["ts"], s["last_price"]))
    k = query_one("SELECT close, open_time_ms FROM market_klines WHERE symbol=? AND interval='1' "
                  "ORDER BY open_time_ms DESC LIMIT 1", (symbol,))
    if k:
        ts = datetime.fromtimestamp((k["open_time_ms"] + INTERVAL_MS["1"]) / 1000, tz=timezone.utc)
        cands.append((to_iso(min(ts, now)), k["close"]))
    if not cands:
        return None, None
    ts, price = max(cands, key=lambda c: c[0])
    if max_age_sec is not None:
        if (now - parse_iso(ts)).total_seconds() > max_age_sec:
            return None, ts
    return price, ts

