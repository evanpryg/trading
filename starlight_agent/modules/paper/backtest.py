"""Backtest: replay stored (or given) signals against historical klines. SIMULATION ONLY.

* Candles come from a MarketDataSource: DbKlineSource (what the market worker stored), optionally
  topped up from Bybit public klines when reachable (FallbackSource), or any in-memory source.
* 1m candles are preferred; when a signal's window has no 1m data the 60m series is used (coarser,
  the engine's SL-first rule keeps it conservative).
* Sizing uses start balance + net PnL of earlier trades already closed at the signal time.
  paper.max_open_trades is respected on the simulated timeline.
* Open positions at the end of data are closed at the last close (exit_reason 'manual');
  orders still pending at the end of data are dropped (cancelled, no result).
* Rows are written with mode='backtest' and backtest_run=<run id>; live_sim statistics never include them.
"""
from __future__ import annotations

import asyncio
import logging
import secrets
import sys
from datetime import datetime, timezone
from typing import Any

from ...config import get_settings
from ...core.settings_store import get_setting
from ...db import dumps, execute, query, utcnow
from ..market.sources import (INTERVAL_MS, BybitPublicSource, DbKlineSource, Kline, MarketDataError,
                              MarketDataSource, SourceApiError, build_bybit_source)
from ..market.util import iso_to_ms, now_ms
from . import engine
from .analytics import DISCLAIMER, fmt_num, summarize
from .store import insert_trade, sim_config, spec_from_signal

log = logging.getLogger("paper.backtest")

DEFAULT_HORIZON_DAYS = 14
BACKTEST_SIGNAL_STATUSES = ("valid", "active", "closed", "expired")


class FallbackSource(MarketDataSource):
    """Primary (DB) first; the secondary (Bybit) only fills ranges the primary does not cover.
    A secondary failure disables it for the rest of the run - it never fails the backtest."""

    name = "db+bybit"

    def __init__(self, primary: MarketDataSource, secondary: MarketDataSource | None):
        self.primary, self.secondary = primary, secondary
        self.secondary_used = False
        self.secondary_error: str | None = None
        self.symbol_errors: dict[str, str] = {}

    async def get_ticker(self, symbol: str) -> dict | None:
        return await self.primary.get_ticker(symbol)

    async def get_klines(self, symbol: str, interval: str, start_ms: int, end_ms: int) -> list[Kline]:
        kl = await self.primary.get_klines(symbol, interval, start_ms, end_ms)
        step = INTERVAL_MS.get(interval, 60_000)
        covered = kl and kl[0].open_time_ms <= start_ms + 5 * step and kl[-1].open_time_ms >= end_ms - 5 * step
        if covered or self.secondary is None:
            return kl
        try:
            more = await self.secondary.get_klines(symbol, interval, start_ms, end_ms)
        except SourceApiError as e:          # this symbol/interval only (e.g. pair not listed): keep the source
            self.symbol_errors[f"{symbol}/{interval}"] = str(e)[:120]
            return kl
        except MarketDataError as e:
            self.secondary_error = str(e)[:200]
            log.info("backtest: secondary source disabled: %s", e)
            await self.secondary.aclose()
            self.secondary = None
            return kl
        self.secondary_used = self.secondary_used or bool(more)
        merged = {k.open_time_ms: k for k in kl}
        merged.update({k.open_time_ms: k for k in more})
        return [merged[t] for t in sorted(merged)]

    async def aclose(self) -> None:
        if self.secondary is not None:
            await self.secondary.aclose()


def load_signals(days: int, group: int | None = None, now: int | None = None) -> list[dict[str, Any]]:
    now = now or now_ms()
    since = datetime.fromtimestamp((now - days * 86_400_000) / 1000, tz=timezone.utc).isoformat()
    sql = (f"SELECT * FROM trading_signals WHERE received_at >= ? AND status IN "
           f"({','.join('?' * len(BACKTEST_SIGNAL_STATUSES))})")
    params: list[Any] = [since, *BACKTEST_SIGNAL_STATUSES]
    if group is not None:
        sql += " AND source_chat_id = ?"
        params.append(group)
    sql += " ORDER BY received_at, id"
    return [dict(r) for r in query(sql, tuple(params))]


async def run_backtest(signals: list[dict[str, Any]] | None = None, *, days: int = 30, group: int | None = None,
                       source: MarketDataSource | None = None, cfg: engine.SimConfig | None = None,
                       start_balance: float | None = None, horizon_days: float = DEFAULT_HORIZON_DAYS,
                       max_open: int | None = None, expiry_hours: float | None = None,
                       persist: bool = True, now: int | None = None) -> dict[str, Any]:
    """Replay signals; returns {'run_id', 'summary', 'trades', 'skipped', 'data_source'}."""
    settings = get_settings()
    now = now or now_ms()
    cfg = cfg or sim_config(settings)
    start_balance = float(settings.paper_start_balance if start_balance is None else start_balance)
    max_open = int(max_open if max_open is not None else (get_setting("paper.max_open_trades") or 10))
    expiry_ms = int(float(expiry_hours if expiry_hours is not None else
                          (get_setting("paper.trade_expiry_hours") or 72)) * 3_600_000)
    sigs = signals if signals is not None else load_signals(days, group, now)
    if group is not None and signals is not None:
        sigs = [s for s in sigs if s.get("source_chat_id") == group]
    sigs = sorted(sigs, key=lambda s: (s.get("received_at") or "", s.get("id") or 0))
    src = source or DbKlineSource("bybit")
    run_id = f"bt-{datetime.now(timezone.utc):%Y%m%d%H%M%S}-{secrets.token_hex(2)}"
    if persist:
        execute("INSERT INTO paper_backtest_runs(id, created_at, days, group_chat_id, data_source, params_json) "
                "VALUES (?,?,?,?,?,?)", (run_id, utcnow(), days, group, getattr(src, "name", "?"),
                                         dumps({"risk_pct": cfg.risk_pct, "fee_bps": cfg.fee_bps,
                                                "slippage_bps": cfg.slippage_bps, "max_open": max_open,
                                                "signals": len(sigs)})))
    done: list[engine.Position] = []
    results: list[dict[str, Any]] = []
    skipped: dict[str, int] = {}
    try:
        for sig in sigs:
            start = iso_to_ms(sig.get("received_at"))
            if start is None:
                skipped["no_time"] = skipped.get("no_time", 0) + 1
                continue
            active = [p for p in done if (p.opened_ms or p.created_ms) <= start < (p.closed_ms or 1 << 62)]
            if len(active) >= max_open:
                skipped["max_open"] = skipped.get("max_open", 0) + 1
                continue
            spec = spec_from_signal(sig)
            end = min(now, start + int(horizon_days * 86_400_000))
            interval = "1"
            candles = await src.get_klines(spec.symbol, "1", start - 60_000, end)
            if not candles:
                interval = "60"
                candles = await src.get_klines(spec.symbol, "60", start - 3_600_000, end)
            step_ms = INTERVAL_MS[interval]
            # only candles that start after the signal (no look-ahead into the signal's own minute)
            candles = [c for c in candles if c.open_time_ms >= start // step_ms * step_ms + step_ms]
            if not candles:
                skipped["no_data"] = skipped.get("no_data", 0) + 1
                continue
            equity = start_balance + sum(p.realized_net for p in done if p.closed_ms is not None and p.closed_ms <= start)
            pos = engine.simulate(spec, candles, cfg, start_ms=start, expires_ms=start + expiry_ms,
                                  equity=equity, interval_ms=step_ms)
            if pos.status == "open":
                engine.close_market(pos, candles[-1].close, candles[-1].open_time_ms + step_ms, cfg, "manual")
                pos.note = "end_of_data"
            elif pos.status == "pending":
                pos.status, pos.note, pos.closed_ms = "cancelled", "end_of_data", candles[-1].open_time_ms + step_ms
            if pos.status == "cancelled":
                skipped[pos.note or "cancelled"] = skipped.get(pos.note or "cancelled", 0) + 1
            done.append(pos)
            if persist:
                insert_trade(pos, cfg, signal_id=sig.get("id"), source_chat_id=sig.get("source_chat_id"),
                             mode="backtest", backtest_run=run_id)
            if pos.status in ("closed", "expired"):
                r = pos.result() if pos.status == "closed" else {"exit_reason": "not_filled", "net_pnl": 0.0,
                                                                  "gross_pnl": 0.0, "fees": 0.0, "r_multiple": None}
                results.append({**r, "closed_at": datetime.fromtimestamp(pos.closed_ms / 1000, tz=timezone.utc).isoformat(),
                                "tp_hit": pos.tp_hit, "direction": pos.direction, "leverage": pos.leverage,
                                "take_profits": pos.take_profits, "source_chat_id": sig.get("source_chat_id"),
                                "source_title": sig.get("source_title"), "signal_id": sig.get("id"),
                                "symbol": pos.symbol, "interval": interval})
    except Exception as e:
        if persist:
            execute("UPDATE paper_backtest_runs SET status='failed', error=?, finished_at=? WHERE id=?",
                    (f"{type(e).__name__}: {e}"[:500], utcnow(), run_id))
        raise
    summary = summarize(results, start_balance)
    data_source = getattr(src, "name", "?")
    if isinstance(src, FallbackSource):
        data_source = "db+bybit" if src.secondary_used else "db"
    out = {"run_id": run_id if persist else None, "summary": summary, "trades": len(results),
           "signals": len(sigs), "skipped": skipped, "data_source": data_source, "days": days, "group": group,
           "results": results}
    if persist:
        execute("UPDATE paper_backtest_runs SET status='done', finished_at=?, summary_json=?, data_source=? WHERE id=?",
                (utcnow(), dumps({k: v for k, v in out.items() if k != "results"}), data_source, run_id))
    return out


def default_source(settings=None, use_network: bool = True) -> MarketDataSource:
    settings = settings or get_settings()
    from ..market.alt_sources import build_market_source

    secondary: MarketDataSource | None = build_market_source(settings) if use_network else None
    return FallbackSource(DbKlineSource("bybit"), secondary)


def format_report(res: dict[str, Any]) -> str:
    s = res["summary"]
    lines = [
        f"🧪 *Backtest {res.get('run_id') or ''}*".rstrip(),
        f"Periode: {res['days']} hari{f' | grup {res['group']}' if res.get('group') is not None else ''} | data: {res['data_source']}",
        f"Sinyal: {res['signals']} | disimulasikan: {res['trades']} | dilewati: {sum(res['skipped'].values())}",
    ]
    if res["skipped"]:
        lines.append("Alasan dilewati: " + ", ".join(f"{k}={v}" for k, v in sorted(res["skipped"].items())))
    lines += [
        f"Terisi: {s['trades']} | tidak terisi: {s['not_filled']}",
        f"TP1 tercapai: {s['tp1_reached']} | full TP: {s['full_tp']} | kena SL: {s['stopped']}",
        f"Win rate: {fmt_num(s['win_rate'], 1, '%')} | PF: {fmt_num(s['profit_factor'])} | avg R: {fmt_num(s['avg_r'])}",
        f"Net PnL: {fmt_num(s['total_net_pnl'])} USDT | MDD: {fmt_num(s['max_drawdown'])} ({fmt_num(s['max_drawdown_pct'], 1, '%')})",
        DISCLAIMER,
    ]
    return "\n".join(lines)


def run_backtest_cli(days: int = 30, group: int | None = None) -> int:
    """CLI entry (contract #6): `python -m starlight_agent backtest --days N [--group ID]`."""
    from ...db import migrate

    migrate()

    async def _go() -> dict[str, Any]:
        src = default_source()
        try:
            return await run_backtest(days=days, group=group, source=src)
        finally:
            await src.aclose()

    try:
        res = asyncio.run(_go())
    except Exception as e:
        log.exception("backtest failed")
        print(f"Backtest gagal: {e}")
        return 1
    text = format_report(res).replace("*", "")
    enc = getattr(sys.stdout, "encoding", None) or "utf-8"
    print(text.encode(enc, errors="replace").decode(enc, errors="replace"))   # Windows cp1252 consoles
    return 0
