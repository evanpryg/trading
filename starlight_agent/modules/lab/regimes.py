"""Regime test: the same 27 frozen strategies on long crypto history (Binance spot daily bars, 2019 onwards), split into
bull / bear windows that were FIXED BEFORE looking at any result.

Why: the site only has ~2 years and they were a bear market, so shorts looked great and trend rules looked bad for
reasons unrelated to skill. A strategy only deserves trust if it makes money in every regime, not just the one that
flatters it. Data source differs from the site (exchange spot closes), which is stated wherever results are shown.
Perp-based strategies (short, long/short) pay/receive REAL funding history; three scenarios are always computed so a
conclusion never rests on one funding assumption: 'real', 'none' (ignored) and 'adverse' (flat 0.03%/day both sides).
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timezone

import httpx

from ...db import query_one, transaction
from . import data as D
from .evaluate import _arrays, _portfolio, run_sim
from .simulator import pooled, simulate
from .strategies import BENCHMARK, STRATEGIES, WARMUP, Strategy

log = logging.getLogger("lab.regimes")

BINANCE_URL = "https://data-api.binance.vision/api/v3/klines"
HIST_START_MS = int(datetime(2019, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)
HIST_SYMBOLS = {"BTC": "BTCUSDT", "ETH": "ETHUSDT", "BNB": "BNBUSDT", "SOL": "SOLUSDT", "XRP": "XRPUSDT"}
MIN_REGIME_TRADES = 8          # fewer pooled trades in a regime than this = not enough to call it profitable


def hist_symbol(code: str) -> str:
    return f"hist:{code}"


@dataclass(frozen=True)
class Regime:
    key: str
    label: str
    start: str            # inclusive, UTC date
    end: str | None       # inclusive, None = until the latest closed bar


# Fixed up front (BTC cycle: 2020-21 run-up to the Nov-2021 high, then the 2022 bear, the 2023-24 recovery, and the
# decline of the site's own window). Not tuned afterwards.
REGIMES = [
    Regime("naik_2020_21", "Naik 2020–21", "2020-10-01", "2021-11-09"),
    Regime("turun_2021_22", "Turun 2021–22", "2021-11-10", "2022-12-31"),
    Regime("naik_2023_24", "Naik 2023–24", "2023-01-01", "2024-12-10"),
    Regime("turun_2024_26", "Turun 2024–26 (jendela situs)", "2024-12-11", None),
]


def _ms(date_s: str) -> int:
    return int(datetime.fromisoformat(date_s).replace(tzinfo=timezone.utc).timestamp() * 1000)


# ----------------------------------------------------------------------------- history download

async def fetch_history(client: httpx.AsyncClient | None = None, gap_sec: float = 0.4) -> dict[str, str]:
    """Download daily klines per coin (1000 per page) into lab_bars under 'hist:<COIN>'."""
    own = client is None
    client = client or httpx.AsyncClient(timeout=30, headers={"User-Agent": D.USER_AGENT})
    out: dict[str, str] = {}
    try:
        for code, pair in HIST_SYMBOLS.items():
            try:
                start, total = HIST_START_MS, 0
                while True:
                    r = await client.get(BINANCE_URL, params={"symbol": pair, "interval": "1d", "startTime": start,
                                                              "limit": 1000})
                    r.raise_for_status()
                    rows = r.json()
                    if not rows:
                        break
                    bars = []
                    for k in rows:
                        o, h, l, c, v = (float(k[i]) for i in (1, 2, 3, 4, 5))
                        if o > 0 and h >= l > 0:
                            bars.append((int(k[0]), o, h, l, c, v))
                    total += D.store_bars(hist_symbol(code), bars)
                    if len(rows) < 1000:
                        break
                    start = int(rows[-1][0]) + 1
                    await asyncio.sleep(gap_sec)
                out[code] = f"ok {total} bar"
            except Exception as e:
                out[code] = f"error {type(e).__name__}: {e}"[:160]
            await asyncio.sleep(gap_sec)
    finally:
        if own:
            await client.aclose()
    return out


FUNDING_URL = "https://api.gateio.ws/api/v4/futures/usdt/funding_rate"


async def fetch_funding(client: httpx.AsyncClient | None = None, gap_sec: float = 0.12) -> dict[str, str]:
    """Real perpetual-swap funding history (Gate.io USDT futures; Binance/Bybit/OKX futures are blocked by this ISP).
    Pages backwards 30 days at a time until the exchange has nothing older."""
    own = client is None
    client = client or httpx.AsyncClient(timeout=30, headers={"User-Agent": D.USER_AGENT})
    out: dict[str, str] = {}
    try:
        for code in HIST_SYMBOLS:
            try:
                to, total = int(datetime.now(timezone.utc).timestamp()), 0
                for _ in range(400):
                    r = await client.get(FUNDING_URL, params={"contract": f"{code}_USDT", "limit": 1000, "to": to})
                    r.raise_for_status()
                    rows = r.json()
                    if not rows:
                        break
                    data = [(code, int(x["t"]) * 1000, float(x["r"])) for x in rows]
                    with transaction() as conn:
                        conn.executemany("INSERT OR REPLACE INTO lab_funding(code, ts_ms, rate) VALUES (?,?,?)", data)
                    total += len(data)
                    oldest = min(int(x["t"]) for x in rows)
                    if oldest >= to:
                        break
                    to = oldest - 1
                    await asyncio.sleep(gap_sec)
                out[code] = f"ok {total} baris"
            except Exception as e:
                out[code] = f"error {type(e).__name__}: {e}"[:160]
    finally:
        if own:
            await client.aclose()
    return out


def funding_ready() -> bool:
    row = query_one("SELECT COUNT(DISTINCT code) AS n FROM lab_funding")
    return bool(row and row["n"] >= 3)


def history_ready() -> bool:
    row = query_one("SELECT COUNT(DISTINCT symbol) AS n FROM lab_bars WHERE symbol LIKE 'hist:%'")
    return bool(row and row["n"] >= 3)


# ----------------------------------------------------------------------------- regime evaluation

def _universe(at_ms: int | None) -> dict[str, dict]:
    uni = {}
    for code in HIST_SYMBOLS:
        bars = D.load_bars(hist_symbol(code), at_ms)
        if len(bars) > WARMUP + 60:
            uni[code] = _arrays(bars)
    return uni


def _slice(b: dict, start_ms: int, end_ms: int | None) -> tuple[dict, int] | None:
    ts = b["ts"]
    end = len(ts) if end_ms is None else next((i for i, t in enumerate(ts) if t > end_ms), len(ts))
    idx = next((i for i, t in enumerate(ts[:end]) if t >= start_ms), None)
    if idx is None or idx < WARMUP or end - idx < 40:
        return None
    return {k: v[:end] for k, v in b.items()}, idx


def _run_one(st: Strategy, uni: dict[str, dict], reg: Regime, atr_mult: float | None = None,
             book: dict | None = None, scenario: str = "real") -> dict:
    sims, used = {}, {}
    for code, b in uni.items():
        cut = _slice(b, _ms(reg.start), _ms(reg.end) + 86_399_999 if reg.end else None)
        if cut is None:
            continue
        bb, idx = cut
        sims[code] = run_sim(st, bb, "crypto", code, idx, book, scenario, atr_mult)
        used[code] = bb
    trades = [t for s in sims.values() for t in s["trades"]]
    p = pooled(trades)
    ret, mdd = _portfolio([(s["equity"], used[k]["ts"]) for k, s in sims.items()], from_ts=_ms(reg.start)) if sims else (0.0, 0.0)
    return {"assets": len(sims), "trades": p["trades"], "pf": p["pf"], "win_rate": p["win_rate"], "ret": ret, "mdd": mdd}


def _scenario_row(per: dict) -> dict:
    valid = [v for v in per.values() if v["assets"]]
    profitable = [v["ret"] > 0 and (v["pf"] or 0) > 1 and v["trades"] >= MIN_REGIME_TRADES for v in valid]
    chain = 1.0
    for v in valid:
        chain *= 1 + v["ret"]                       # regimes do not overlap
    return {"per_regime": per, "regimes_profitable": sum(profitable), "regimes_total": len(valid),
            "robust": bool(valid) and all(profitable), "chained_return": chain - 1,
            "worst_return": min((v["ret"] for v in valid), default=None),
            "trades": sum(v["trades"] for v in valid)}


SCENARIOS = ("real", "none", "adverse")


def run_regimes(at_ms: int | None = None) -> dict:
    uni = _universe(at_ms)
    book = D.load_funding_book()
    regimes = []
    for reg in REGIMES:
        bh = _run_one(BENCHMARK, uni, reg, atr_mult=0)
        regimes.append({"key": reg.key, "label": reg.label, "from": reg.start, "to": reg.end or "sekarang",
                        "assets": bh["assets"], "bh_return": bh["ret"], "bh_mdd": bh["mdd"]})
    rows = []
    for st in STRATEGIES:
        # spot long-only strategies do not depend on funding: simulate once and reuse for every scenario
        scen_names = SCENARIOS if st.shorts else ("real",)
        scen = {name: _scenario_row({reg.key: _run_one(st, uni, reg, book=book, scenario=name) for reg in REGIMES})
                for name in scen_names}
        for name in SCENARIOS:
            scen.setdefault(name, scen["real"])
        base = scen["real"] if (book or not st.shorts) else scen["none"]
        rows.append({"name": st.name, "label": st.label, "shorts": st.shorts, **base,
                     "scenarios": {k: {f: v[f] for f in ("regimes_profitable", "regimes_total", "robust",
                                                         "worst_return", "chained_return")} for k, v in scen.items()}})
    rows.sort(key=lambda r: (r["robust"], r["regimes_profitable"], r["worst_return"] if r["worst_return"] is not None else -9),
              reverse=True)
    return {"source": "Binance spot, penutupan harian UTC (bukan data situs)",
            "funding": ("riwayat funding asli Gate.io USDT futures" if book else "tidak ada data funding"),
            "regimes": regimes, "strategies": rows, "assets": sorted(uni)}
