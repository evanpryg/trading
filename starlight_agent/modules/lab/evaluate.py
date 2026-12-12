"""Run every strategy on every tradable asset: backtest leaderboard, forward-test report, daily signal flips.

Ranking is by CONSISTENCY (share of asset x time-fold cells in which the strategy made money), not by best return -
a strategy that made its profit in one lucky stretch is exactly what we want to rank low. Every number carries its
sample size; a strategy with too few trades is labelled instead of being declared a winner.
"""
from __future__ import annotations

import statistics
from datetime import datetime, timezone

from . import data as D
from .simulator import asset_summary, max_drawdown, pooled, simulate
from .strategies import BENCHMARK, STRATEGIES, VERSION, WARMUP, Strategy

MIN_TRADES = 30          # pooled closed trades before a strategy is ranked as "cukup data"
MIN_FOLD_CELLS = 20
OOS_FRACTION = 0.4       # last 40% of the evaluated bars = out-of-sample view
MIN_BARS = WARMUP + 80


def now_ms() -> int:
    return int(datetime.now(timezone.utc).timestamp() * 1000)


def _arrays(bars: list[dict]) -> dict:
    return {k: [b[k] for b in bars] for k in ("open", "high", "low", "close")} | {"ts": [b["ts_ms"] for b in bars]}


def load_universe(at_ms: int | None = None) -> dict[str, dict]:
    """{symbol: {'asset', 'b'}} for tradable assets with enough closed bars."""
    at = at_ms if at_ms is not None else now_ms()
    out = {}
    for a in D.ASSETS:
        if not a.tradable:
            continue
        bars = D.load_bars(a.symbol, at)
        if len(bars) >= MIN_BARS:
            out[a.symbol] = {"asset": a, "b": _arrays(bars)}
    return out


ADVERSE_CARRY = 0.0003      # 0.03%/day (= 0.01% per 8h) charged on every held bar, both sides: a stress-test scenario


def run_sim(st: Strategy, b: dict, kind: str, code: str, start: int, book: dict | None = None, scenario: str = "real",
            atr_mult: float | None = None) -> dict:
    """Simulate one strategy on one asset. Perp-based strategies (shorts=True) pay/receive funding:
    scenario 'real' = actual Gate.io history (none if missing), 'none' = ignore funding, 'adverse' = flat cost both sides.
    Spot long-only strategies are never charged."""
    kw = {} if atr_mult is None else {"atr_mult": atr_mult}
    if st.shorts and kind == "crypto":
        if scenario == "real" and book:
            kw["funding"] = D.funding_per_bar(book, code, b["ts"])
        elif scenario == "adverse":
            kw["carry"] = ADVERSE_CARRY
    return simulate(b, st.fn(b), kind, start, **kw)


def _for(st: Strategy, uni: dict[str, dict]) -> dict[str, dict]:
    """Assets a strategy may trade (short variants: crypto only)."""
    return {s: u for s, u in uni.items() if st.kinds is None or u["asset"].kind in st.kinds}


def _portfolio(curves: list[tuple[list[float], list[int]]], from_ts: int | None = None) -> tuple[float, float]:
    """Equal-weight portfolio of per-asset equity curves aligned by WIB date. -> (total_return, max_drawdown)."""
    series = []
    for eq, ts in curves:
        d = {}
        for v, t in zip(eq, ts):
            if from_ts is None or t >= from_ts:
                d[D.bar_date(t)] = v
        if d:
            series.append(d)
    if not series:
        return 0.0, 0.0
    dates = sorted(set().union(*[s.keys() for s in series]))
    last = [1.0] * len(series)
    port = []
    for day in dates:
        for k, s in enumerate(series):
            if day in s:
                last[k] = s[day]
        port.append(sum(last) / len(last))
    return port[-1] - 1, max_drawdown([1.0] + port, 0)


def _agg(strategy: Strategy, per_asset: dict[str, dict], sims: dict[str, dict], uni: dict[str, dict],
         bh: dict[str, dict]) -> dict:
    trades = [t for s in sims.values() for t in s["trades"]]
    p = pooled(trades)
    oos_trades = []
    for sym, s in sims.items():
        n = len(uni[sym]["b"]["close"])
        cut = s["start"] + int((n - s["start"]) * (1 - OOS_FRACTION))
        oos_trades += [t for t in s["trades"] if t["entry_i"] >= cut]
    oos = pooled(oos_trades)
    cells = [f for a in per_asset.values() for f in a["folds"] if f["traded"]]
    won = sum(1 for f in cells if f["ret"] > 0)
    rets = [a["total_return"] for a in per_asset.values()]
    bh_rets = [bh[s]["total_return"] for s in per_asset]
    beat = sum(1 for s, a in per_asset.items() if a["total_return"] > bh[s]["total_return"])
    port_ret, port_dd = _portfolio([(s["equity"], uni[k]["b"]["ts"]) for k, s in sims.items()])
    enough = p["trades"] >= MIN_TRADES and len(cells) >= MIN_FOLD_CELLS
    return {
        "name": strategy.name, "label": strategy.label, "rule": strategy.rule,
        "assets": len(per_asset), "trades": p["trades"], "win_rate": p["win_rate"], "pf": p["pf"],
        "avg_ret": p["avg_ret"], "oos_trades": oos["trades"], "oos_pf": oos["pf"], "oos_avg_ret": oos["avg_ret"],
        "fold_cells": len(cells), "fold_wins": won, "consistency": (won / len(cells)) if cells else None,
        "median_return": statistics.median(rets) if rets else None,
        "median_bh_return": statistics.median(bh_rets) if bh_rets else None,
        "beat_bh_pct": beat / len(per_asset) if per_asset else None,
        "profitable_assets_pct": sum(1 for r in rets if r > 0) / len(rets) if rets else None,
        "portfolio_return": port_ret, "portfolio_mdd": port_dd,
        "enough_data": enough,
    }


def backtest(at_ms: int | None = None) -> dict:
    uni = load_universe(at_ms)
    book = D.load_funding_book()
    bh_sims = {sym: simulate(u["b"], BENCHMARK.fn(u["b"]), u["asset"].kind, WARMUP, atr_mult=0) for sym, u in uni.items()}
    bh = {sym: asset_summary(s, uni[sym]["b"]) for sym, s in bh_sims.items()}
    bh_port, bh_dd = _portfolio([(s["equity"], uni[k]["b"]["ts"]) for k, s in bh_sims.items()])
    rows = []
    for st in STRATEGIES:
        sub_uni = _for(st, uni)
        sims = {sym: run_sim(st, u["b"], u["asset"].kind, u["asset"].code, WARMUP, book) for sym, u in sub_uni.items()}
        per_asset = {sym: asset_summary(s, uni[sym]["b"]) for sym, s in sims.items()}
        row = _agg(st, per_asset, sims, uni, bh)
        sub_bh_ret, sub_bh_dd = _portfolio([(bh_sims[k]["equity"], uni[k]["b"]["ts"]) for k in sims])
        row.update(shorts=st.shorts, kinds=list(st.kinds) if st.kinds else None,
                   bh_portfolio_return=sub_bh_ret, bh_portfolio_mdd=sub_bh_dd)
        row["per_asset"] = {k: {"return": v["total_return"], "trades": v["trades"], "win_rate": v["win_rate"],
                                "pf": v["pf"], "mdd": v["mdd"], "exposure": v["exposure"]} for k, v in per_asset.items()}
        rows.append(row)
    rows.sort(key=lambda r: (r["enough_data"], r["consistency"] if r["consistency"] is not None else -1,
                             r["portfolio_return"]), reverse=True)
    spans = {s: (D.bar_date(u["b"]["ts"][WARMUP]).isoformat(), D.bar_date(u["b"]["ts"][-1]).isoformat(), len(u["b"]["close"]))
             for s, u in uni.items()}
    return {
        "version": VERSION, "as_of": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "assets": {s: {"from": a, "to": b, "bars": n, "bh_return": bh[s]["total_return"], "bh_mdd": bh[s]["mdd"]}
                   for s, (a, b, n) in spans.items()},
        "benchmark": {"portfolio_return": bh_port, "portfolio_mdd": bh_dd,
                      "median_return": statistics.median([v["total_return"] for v in bh.values()]) if bh else None},
        "strategies": rows,
    }


# ----------------------------------------------------------------------------- forward test

def forward(start_ms: int, at_ms: int | None = None) -> dict:
    """Same rules, same costs, started flat at `start_ms`. Deterministic replay: nothing is fitted after the fact."""
    uni = load_universe(at_ms)
    book = D.load_funding_book()
    rows = []
    n_days = 0
    for st in STRATEGIES:
        sims, per_asset, used = {}, {}, {}
        for sym, u in _for(st, uni).items():
            ts = u["b"]["ts"]
            idx = next((i for i, t in enumerate(ts) if t >= start_ms), None)
            if idx is None or idx < WARMUP:
                continue
            n_days = max(n_days, len(ts) - idx)
            sims[sym] = run_sim(st, u["b"], u["asset"].kind, u["asset"].code, idx, book)
            used[sym] = u
            per_asset[sym] = asset_summary(sims[sym], u["b"])
        trades = [t for s in sims.values() for t in s["trades"]]
        p = pooled(trades)
        port_ret, port_dd = _portfolio([(s["equity"], used[k]["b"]["ts"]) for k, s in sims.items()], from_ts=start_ms) \
            if sims else (0.0, 0.0)
        rows.append({"name": st.name, "label": st.label, "shorts": st.shorts, "assets": len(sims), "trades": p["trades"],
                     "win_rate": p["win_rate"], "pf": p["pf"], "avg_ret": p["avg_ret"],
                     "open_positions": sum(1 for a in per_asset.values() if a["open"]),
                     "portfolio_return": port_ret, "portfolio_mdd": port_dd})
    bh_curves, bh_used = [], {}
    for sym, u in uni.items():
        ts = u["b"]["ts"]
        idx = next((i for i, t in enumerate(ts) if t >= start_ms), None)
        if idx is None or idx < WARMUP:
            continue
        s = simulate(u["b"], BENCHMARK.fn(u["b"]), u["asset"].kind, idx, atr_mult=0)
        bh_curves.append((s["equity"], ts))
    bh_ret, bh_dd = _portfolio(bh_curves, from_ts=start_ms) if bh_curves else (0.0, 0.0)
    rows.sort(key=lambda r: r["portfolio_return"], reverse=True)
    return {"version": VERSION, "start_ms": start_ms, "bars_elapsed": n_days, "strategies": rows,
            "benchmark": {"portfolio_return": bh_ret, "portfolio_mdd": bh_dd}}


# ----------------------------------------------------------------------------- signals

def signal_flips(at_ms: int | None = None) -> tuple[list[dict], list[dict]]:
    """(flips on the latest closed bar, standing positions). A flip = desired side changed at the last close.
    Actions: enter (long), exit (close long), short, cover (close short); a reversal yields two records."""
    uni = load_universe(at_ms)
    flips, standing = [], []
    from . import indicators as ind
    for st in STRATEGIES:
        for sym, u in _for(st, uni).items():
            b = u["b"]
            des = st.fn(b)
            if len(des) < WARMUP + 2:
                continue
            a = ind.atr(b["high"], b["low"], b["close"], 14)[-1]
            close = b["close"][-1]
            prev, cur = des[-2], des[-1]
            rec = {"strategy": st.name, "label": st.label, "symbol": sym, "bar_ms": b["ts"][-1], "price": close,
                   "name": u["asset"].name}

            def stop_for(side: int):
                return (close - 3.0 * a if side == 1 else close + 3.0 * a) if a else None
            if prev != cur:
                if prev == 1:
                    flips.append(rec | {"action": "exit", "stop": None})
                elif prev == -1:
                    flips.append(rec | {"action": "cover", "stop": None})
                if cur == 1:
                    flips.append(rec | {"action": "enter", "stop": stop_for(1)})
                elif cur == -1:
                    flips.append(rec | {"action": "short", "stop": stop_for(-1)})
            if cur != 0:
                standing.append(rec | {"side": cur, "stop": stop_for(cur)})
    return flips, standing
