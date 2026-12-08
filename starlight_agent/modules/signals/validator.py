"""Deterministic validation of a ParsedSignal (applies equally to regex- and AI-extracted signals).

validate(sig) -> list of error strings (empty = valid). Error strings are short Indonesian messages
prefixed by a machine code ('sl_side: ...'). The optional market price check uses the latest
market_snapshots row near the signal time; when no snapshot exists the check is skipped (noted).
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

from ...db import parse_iso, query_one, to_iso
from .models import ParsedSignal
from .parser import PAIR_FORMAT

SL_MIN_PCT = 0.0005      # 0.05 % of entry
SL_MAX_PCT = 0.50        # 50 % of entry
MAX_ENTRY_WIDTH = 0.30   # entry zone wider than 30 % of mid -> nonsense
PRICE_TOLERANCE = 0.30   # entry must be within +/-30 % of the market price (when known)
LEV_MIN, LEV_MAX = 1, 125
TP_MIN, TP_MAX = 1, 10


def _fmt(x: float) -> str:
    return f"{x:.8g}"


def validate(sig: ParsedSignal, *, reference_price: float | None = None) -> list[str]:
    errs: list[str] = []
    if not sig.pair or not PAIR_FORMAT.match(sig.pair):
        errs.append(f"pair: format pair tidak dikenali ({sig.pair})")
    if sig.direction not in ("long", "short"):
        errs.append("direction: arah harus long/short")

    numbers = [sig.entry_low, sig.entry_high, sig.stop_loss, sig.leverage, *sig.take_profits]
    if any(v is not None and (not isinstance(v, (int, float)) or not math.isfinite(v) or v <= 0) for v in numbers):
        errs.append("angka: semua harga/leverage harus angka positif")
        return errs

    lo, hi = sig.entry_low, sig.entry_high
    if lo is None and hi is None:
        errs.append("entry: harga entry tidak ada")
    elif lo is None or hi is None:
        lo = hi = lo if lo is not None else hi
    if lo is not None and hi is not None and lo > hi:
        errs.append(f"entry: entry_low ({_fmt(lo)}) > entry_high ({_fmt(hi)})")

    n_tp = len(sig.take_profits)
    if n_tp < TP_MIN:
        errs.append("tp: tidak ada take profit")
    elif n_tp > TP_MAX:
        errs.append(f"tp: terlalu banyak take profit ({n_tp} > {TP_MAX})")

    if sig.leverage is not None and not (LEV_MIN <= sig.leverage <= LEV_MAX):
        errs.append(f"leverage: {_fmt(sig.leverage)}x di luar batas {LEV_MIN}..{LEV_MAX}")

    if lo is None or hi is None or lo > hi:
        return errs
    mid = (lo + hi) / 2.0
    if (hi - lo) / mid > MAX_ENTRY_WIDTH:
        errs.append("entry: rentang entry terlalu lebar (>30%)")

    long = sig.direction == "long"
    sl = sig.stop_loss
    if sl is not None:
        if long and sl >= lo:
            errs.append(f"sl_side: SL ({_fmt(sl)}) harus di bawah entry untuk LONG")
        elif not long and sl <= hi:
            errs.append(f"sl_side: SL ({_fmt(sl)}) harus di atas entry untuk SHORT")
        dist = abs(mid - sl) / mid
        if dist < SL_MIN_PCT:
            errs.append(f"sl_distance: jarak SL {dist * 100:.3f}% terlalu dekat (<{SL_MIN_PCT * 100:.2f}%)")
        elif dist > SL_MAX_PCT:
            errs.append(f"sl_distance: jarak SL {dist * 100:.1f}% terlalu jauh (>{SL_MAX_PCT * 100:.0f}%)")

    tps = sig.take_profits
    if tps:
        if long and any(tp <= hi for tp in tps):
            errs.append("tp_side: semua TP harus di atas entry untuk LONG")
        if not long and any(tp >= lo for tp in tps):
            errs.append("tp_side: semua TP harus di bawah entry untuk SHORT")
        pairs = list(zip(tps, tps[1:]))
        if long and any(b <= a for a, b in pairs):
            errs.append("tp_order: TP LONG harus naik berurutan")
        if not long and any(b >= a for a, b in pairs):
            errs.append("tp_order: TP SHORT harus turun berurutan")

    if reference_price is not None and reference_price > 0:
        dev = abs(mid - reference_price) / reference_price
        if dev > PRICE_TOLERANCE:
            errs.append(f"price: entry {_fmt(mid)} menyimpang {dev * 100:.0f}% dari harga pasar {_fmt(reference_price)}")
    return errs


def reference_price(pair: str, at: datetime | str | None = None) -> float | None:
    """Last traded price for `pair` from market_snapshots close to `at` (default now).

    Uses the newest snapshot taken at most 1h after `at` and not older than 24h before it, so a
    stale snapshot never judges an old/new signal. Returns None when nothing suitable exists."""
    if isinstance(at, str):
        at = parse_iso(at)
    at = at or datetime.now(timezone.utc)
    row = query_one(
        "SELECT last_price FROM market_snapshots WHERE symbol=? AND ts<=? AND ts>=? AND last_price>0 "
        "ORDER BY ts DESC LIMIT 1",
        (pair, to_iso(at + timedelta(hours=1)), to_iso(at - timedelta(hours=24))),
    )
    if row:
        return float(row["last_price"])
    return kline_price(pair, at)


def kline_price(pair: str, at: datetime) -> float | None:
    """Price at `at` from stored candles, never looking ahead: the close of the latest 1m candle that
    opened within 2 minutes before `at`, else the OPEN of the 1h candle containing `at`."""
    ms = int(at.timestamp() * 1000)
    r = query_one("SELECT close FROM market_klines WHERE symbol=? AND interval='1' AND open_time_ms BETWEEN ? AND ? "
                  "AND close>0 ORDER BY open_time_ms DESC LIMIT 1", (pair, ms - 120_000, ms - 60_000))
    if r:
        return float(r["close"])
    r = query_one("SELECT open FROM market_klines WHERE symbol=? AND interval='60' AND open_time_ms BETWEEN ? AND ? "
                  "AND open>0 ORDER BY open_time_ms DESC LIMIT 1", (pair, ms - 3_600_000 + 1, ms))
    return float(r["open"]) if r else None


def validate_with_market(sig: ParsedSignal, at: datetime | str | None = None) -> tuple[list[str], list[str]]:
    """Full validation incl. market sanity. Returns (errors, notes)."""
    notes: list[str] = []
    ref = reference_price(sig.pair, at)
    if ref is None:
        notes.append("cek harga pasar dilewati (belum ada snapshot)")
    errs = validate(sig, reference_price=ref)
    if sig.stop_loss is None:
        notes.append("sinyal tanpa stop loss")
    return errs, notes
