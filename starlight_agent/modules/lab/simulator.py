"""Single-asset simulator (long and short) with honest execution.

* A decision made at the CLOSE of bar i is filled at the OPEN of bar i+1 (never at the price that produced it).
* Fees + slippage on both sides. Costs are ASSUMPTIONS (see FEES/SLIP), not the site's published numbers except the
  0.20% crypto fee shown in its order form. Shorts are modelled as an unleveraged perpetual-style short (collateral =
  position size).
* Funding (perpetual swaps only): `funding[i]` = sum of the funding rates paid during bar i (positive: longs pay shorts).
  A held long pays it, a held short receives it. `carry` is a flat adverse cost per held bar on BOTH sides, for stress
  tests. Spot long-only strategies pass neither.
* Protective stop at entry -/+ ATR_STOP_MULT x ATR(14), checked on the bar's low (long) / high (short); a gap through
  the stop fills at the open. After a stop-out the strategy must change its desired side before it may re-enter.
* The whole capital is allocated to one position at a time (per asset); equity is marked to the close.
desired[i] is the wanted position after bar i closes: 1 long, -1 short, 0 flat.
"""
from __future__ import annotations

from . import indicators as ind

FEES = {"crypto": (0.0020, 0.0020), "commodity": (0.0020, 0.0020), "stock": (0.0015, 0.0025)}   # (buy, sell)
SLIP = {"crypto": 0.0005, "commodity": 0.0005, "stock": 0.0010}
ATR_STOP_MULT = 3.0
FOLDS = 4


def simulate(b: dict, desired: list[int], kind: str, start: int, atr_mult: float = ATR_STOP_MULT,
             funding: list[float] | None = None, carry: float = 0.0) -> dict:
    o, h, l, c, ts = b["open"], b["high"], b["low"], b["close"], b["ts"]
    n = len(c)
    fee_buy, fee_sell = FEES[kind]
    slip = SLIP[kind]
    a = ind.atr(h, l, c, 14)
    cash = 1.0
    side = 0                       # 0 flat, 1 long, -1 short
    units = margin = entry_px = stop = cash_before = 0.0
    entry_i = -1
    blocked = 0                    # side we were just stopped out of; must change before re-entering
    equity = [1.0] * n
    in_pos = [False] * n
    trades: list[dict] = []

    def close_trade(i: int, px: float, reason: str) -> None:
        nonlocal cash, side, units, margin
        if side == 1:
            exit_px = px * (1 - slip)
            value, fee = units * exit_px, fee_sell
        else:
            exit_px = px * (1 + slip)
            value, fee = margin + units * (entry_px - exit_px), fee_buy
        cash = max(value, 0.0) * (1 - fee)
        trades.append({"entry_i": entry_i, "exit_i": i, "entry_ts": ts[entry_i], "exit_ts": ts[i], "side": side,
                       "entry": entry_px, "exit": exit_px, "ret": cash / cash_before - 1, "reason": reason})
        side, units, margin = 0, 0.0, 0.0

    def mark(i: int) -> float:
        if side == 1:
            return units * c[i]
        if side == -1:
            return max(margin + units * (entry_px - c[i]), 0.0)
        return cash

    for i in range(max(start, 1), n):
        prev = desired[i - 1]
        if side != 0 and prev != side:
            close_trade(i, o[i], "sinyal")
        if side == 0 and prev != 0 and prev != blocked:
            cash_before = cash
            side, entry_i = prev, i
            if side == 1:
                entry_px = o[i] * (1 + slip)
                units = cash * (1 - fee_buy) / entry_px
            else:
                entry_px = o[i] * (1 - slip)
                margin = cash * (1 - fee_sell)
                units = margin / entry_px
            cash = 0.0
            ref = a[i - 1]
            if atr_mult and ref:
                stop = entry_px - atr_mult * ref if side == 1 else entry_px + atr_mult * ref
            else:
                stop = 0.0
        if side != 0 and stop:
            hit_open = (o[i] <= stop) if side == 1 else (o[i] >= stop)
            hit_range = (l[i] <= stop) if side == 1 else (h[i] >= stop)
            if hit_open or hit_range:
                s = side
                close_trade(i, o[i] if hit_open else stop, "stop")
                blocked = s
        if blocked and desired[i] != blocked:
            blocked = 0
        if side != 0 and (funding is not None or carry):
            f = funding[i] if funding is not None else 0.0
            if side == 1:
                units *= max(1.0 - f - carry, 0.0)
            else:
                margin = max(margin + (f - carry) * units * c[i], 0.0)
        in_pos[i] = side != 0
        equity[i] = mark(i)
    for i in range(0, max(start, 1)):
        equity[i] = 1.0

    last = n - 1
    pending = None
    if last >= 1:
        if side != 0 and desired[last] != side:
            pending = "exit"
        elif side == 0 and desired[last] != 0 and desired[last] != blocked:
            pending = "enter"
    open_pos = None
    if side != 0:
        open_pos = {"entry_i": entry_i, "entry_ts": ts[entry_i], "entry": entry_px, "stop": stop or None, "side": side,
                    "ret_now": side * (c[last] / entry_px - 1)}
    return {"trades": trades, "equity": equity, "in_pos": in_pos, "open": open_pos, "pending": pending, "start": start}


# ----------------------------------------------------------------------------- metrics

def pooled(trades: list[dict]) -> dict:
    rets = [t["ret"] for t in trades]
    wins = [r for r in rets if r > 0]
    losses = [r for r in rets if r < 0]
    gw, gl = sum(wins), -sum(losses)
    return {
        "trades": len(rets), "wins": len(wins), "losses": len(losses),
        "win_rate": (len(wins) / len(rets)) if rets else None,
        "pf": (gw / gl) if gl > 0 else (float("inf") if gw > 0 else None),
        "avg_ret": (sum(rets) / len(rets)) if rets else None,
    }


def max_drawdown(equity: list[float], start: int) -> float:
    peak, mdd = 0.0, 0.0
    for v in equity[start:]:
        peak = max(peak, v)
        if peak > 0:
            mdd = max(mdd, 1 - v / peak)
    return mdd


def fold_stats(sim: dict, n: int, start: int, folds: int = FOLDS) -> list[dict]:
    """Chronological folds over the evaluated range: return, and whether the strategy was in the market at all."""
    out = []
    span = n - start
    if span < folds * 20:
        return out
    eq, ip = sim["equity"], sim["in_pos"]
    for k in range(folds):
        s = start + span * k // folds
        e = start + span * (k + 1) // folds        # exclusive
        base = eq[s - 1] if s - 1 >= 0 else 1.0
        out.append({"ret": eq[e - 1] / base - 1 if base else 0.0, "traded": any(ip[s:e])})
    return out


def asset_summary(sim: dict, b: dict) -> dict:
    n = len(b["close"])
    start = sim["start"]
    p = pooled(sim["trades"])
    eq = sim["equity"]
    p.update(total_return=eq[-1] - 1, mdd=max_drawdown(eq, start),
             exposure=sum(sim["in_pos"][start:]) / max(1, n - start), folds=fold_stats(sim, n, start),
             open=sim["open"], pending=sim["pending"])
    return p
