"""Paper-trading statistics (pure functions + DB loaders). SIMULATION ONLY, not financial advice.

Definitions
  * filled trade   : a closed trade that actually entered (exit_reason != 'not_filled')
  * win / loss     : net_pnl > 0 / net_pnl < 0 (breakeven = 0 counts as neither win nor loss,
                     but is part of the filled-trade denominator of win rate)
  * win rate       : wins / filled trades
  * profit factor  : sum(net wins) / |sum(net losses)|  (None when there are no losses)
  * expectancy     : average net PnL per filled trade
  * avg R          : average r_multiple over filled trades
  * max drawdown   : largest peak-to-trough drop of the equity curve start_balance + cumulative net
                     PnL ordered by close time (absolute and % of the peak)
  * tp1 reached    : trades with at least one take-profit hit
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable

from ...db import loads, parse_iso, query, to_iso
from ..market.util import WIB

DISCLAIMER = "🧪 Simulasi paper trading - bukan saran keuangan."


def summarize(trades: Iterable[dict[str, Any]], start_balance: float = 1000.0) -> dict[str, Any]:
    rows = sorted(trades, key=lambda t: (t.get("closed_at") or "", t.get("id") or 0))
    filled = [t for t in rows if t.get("exit_reason") != "not_filled"]
    not_filled = len(rows) - len(filled)
    nets = [float(t.get("net_pnl") or 0) for t in filled]
    wins = [x for x in nets if x > 0]
    losses = [x for x in nets if x < 0]
    rs = [float(t["r_multiple"]) for t in filled if t.get("r_multiple") is not None]
    gross_win, gross_loss = sum(wins), -sum(losses)
    equity, peak, mdd, mdd_pct = start_balance, start_balance, 0.0, 0.0
    for x in nets:
        equity += x
        peak = max(peak, equity)
        dd = peak - equity
        if dd > mdd:
            mdd = dd
        if peak > 0:
            mdd_pct = max(mdd_pct, dd / peak * 100)
    n = len(filled)
    return {
        "trades": n,
        "not_filled": not_filled,
        "wins": len(wins),
        "losses": len(losses),
        "breakeven": n - len(wins) - len(losses),
        "tp1_reached": sum(1 for t in filled if int(t.get("tp_hit") or 0) >= 1),
        "full_tp": sum(1 for t in filled if t.get("exit_reason") == "tp"),
        "stopped": sum(1 for t in filled if t.get("exit_reason") in ("sl", "sl_after_tp")),
        "win_rate": (len(wins) / n * 100) if n else None,
        "profit_factor": (gross_win / gross_loss) if gross_loss > 0 else None,
        "expectancy": (sum(nets) / n) if n else None,
        "avg_r": (sum(rs) / len(rs)) if rs else None,
        "total_net_pnl": sum(nets),
        "total_fees": sum(float(t.get("fees") or 0) for t in filled),
        "max_drawdown": mdd,
        "max_drawdown_pct": mdd_pct,
        "end_equity": start_balance + sum(nets),
    }


def group_by(trades: list[dict[str, Any]], key: Callable[[dict[str, Any]], Any],
             start_balance: float = 1000.0) -> dict[str, dict[str, Any]]:
    buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for t in trades:
        buckets[str(key(t))].append(t)
    return {k: summarize(v, start_balance) for k, v in sorted(buckets.items())}


def n_tps(t: dict[str, Any]) -> int:
    tps = t.get("take_profits")
    if tps is None:
        tps = loads(t.get("take_profits_json"), []) or []
    return len(tps)


def signal_type_keys() -> dict[str, Callable[[dict[str, Any]], Any]]:
    return {
        "direction": lambda t: t.get("direction"),
        "leverage": lambda t: "dengan_leverage" if float(t.get("leverage") or 1) > 1 else "tanpa_leverage",
        "num_tps": lambda t: f"{n_tps(t)}_tp",
    }


def breakdown(trades: list[dict[str, Any]], start_balance: float = 1000.0) -> dict[str, Any]:
    out: dict[str, Any] = {"overall": summarize(trades, start_balance),
                           "by_group": group_by(trades, lambda t: t.get("source_title") or t.get("source_chat_id"),
                                                start_balance)}
    for name, fn in signal_type_keys().items():
        out[f"by_{name}"] = group_by(trades, fn, start_balance)
    out["by_day"] = group_by(trades, lambda t: wib_day(t.get("closed_at")), start_balance)
    return out


def wib_day(iso: str | None) -> str:
    dt = parse_iso(iso)
    return dt.astimezone(WIB).strftime("%Y-%m-%d") if dt else "-"


# ------------------------------------------------------------------ periods

def period_range(period: str | None = None, days: int | None = None,
                 now: datetime | None = None) -> tuple[datetime | None, str]:
    """('hari ini'|'minggu ini'|'bulan ini'|'semua'|'7 hari'...) -> (start_utc or None, label)."""
    now = (now or datetime.now(timezone.utc)).astimezone(WIB)
    if days:
        return (now - timedelta(days=days)).astimezone(timezone.utc), f"{days} hari terakhir"
    p = (period or "minggu ini").strip().lower().replace("_", " ")
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if p in ("hari ini", "today", "hariini", "day"):
        return midnight.astimezone(timezone.utc), "hari ini"
    if p in ("kemarin", "yesterday"):
        return (midnight - timedelta(days=1)).astimezone(timezone.utc), "sejak kemarin"
    if p in ("minggu ini", "this week", "week", "pekan ini", "mingguan"):
        return (midnight - timedelta(days=midnight.weekday())).astimezone(timezone.utc), "minggu ini"
    if p in ("minggu lalu", "last week", "pekan lalu", "prev week", "previous week"):
        return (midnight - timedelta(days=midnight.weekday() + 7)).astimezone(timezone.utc), "sejak awal minggu lalu"
    if p in ("bulan lalu", "last month", "prev month", "previous month"):
        first = midnight.replace(day=1)
        return (first - timedelta(days=1)).replace(day=1).astimezone(timezone.utc), "sejak awal bulan lalu"
    if p in ("bulan ini", "this month", "month", "bulanan"):
        return midnight.replace(day=1).astimezone(timezone.utc), "bulan ini"
    if p in ("semua", "all", "total", "sepanjang waktu"):
        return None, "sepanjang waktu"
    digits = "".join(ch for ch in p if ch.isdigit())
    if digits:
        d = int(digits)
        return (now - timedelta(days=d)).astimezone(timezone.utc), f"{d} hari terakhir"
    return (midnight - timedelta(days=midnight.weekday())).astimezone(timezone.utc), "minggu ini"


# ------------------------------------------------------------------ DB loaders

def load_closed(*, since: datetime | None = None, group: int | None = None, mode: str = "live_sim",
                backtest_run: str | None = None) -> list[dict[str, Any]]:
    sql = ("SELECT t.*, r.exit_price, r.exit_reason, r.gross_pnl, r.fees, r.net_pnl, r.r_multiple, r.duration_sec, "
           "r.closed_at AS result_closed_at, s.source_title FROM paper_trades t "
           "JOIN paper_trade_results r ON r.paper_trade_id = t.id "
           "LEFT JOIN trading_signals s ON s.id = t.signal_id WHERE t.mode = ?")
    params: list[Any] = [mode]
    if backtest_run:
        sql += " AND t.backtest_run = ?"
        params.append(backtest_run)
    if since is not None:
        sql += " AND r.closed_at >= ?"
        params.append(to_iso(since))
    if group is not None:
        sql += " AND t.source_chat_id = ?"
        params.append(group)
    sql += " ORDER BY r.closed_at, t.id"
    out = []
    for r in query(sql, tuple(params)):
        d = dict(r)
        d["closed_at"] = d.pop("result_closed_at")
        out.append(d)
    return out


def total_realized(mode: str = "live_sim", backtest_run: str | None = None) -> float:
    """Net realized PnL of all trades (closed results + partial closes of still-open trades)."""
    if backtest_run:
        r = query("SELECT COALESCE(SUM(realized_pnl),0) AS s FROM paper_trades WHERE mode=? AND backtest_run=?",
                  (mode, backtest_run))
    else:
        r = query("SELECT COALESCE(SUM(realized_pnl),0) AS s FROM paper_trades WHERE mode=?", (mode,))
    return float(r[0]["s"]) if r else 0.0


def fmt_num(x: float | None, digits: int = 2, suffix: str = "") -> str:
    return "-" if x is None else f"{x:,.{digits}f}{suffix}"
