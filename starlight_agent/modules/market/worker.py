"""Market worker (name 'market'): polls Bybit V5 PUBLIC market data, stores snapshots + klines.

* Symbols: settings.market_symbols + pairs of signals in status valid/active + symbols of open/pending
  paper trades (extra symbols capped at 30).
* Every tick (settings.market_poll_seconds): one snapshot per symbol and incremental 1m / 60m klines
  (bounded pages per tick, so a fresh install backfills gradually instead of bursting).
* Retention: 7 days of 1m, 180 days of 1h, 14 days of snapshots (pruned hourly).
* Network failures (this laptop's DNS blocks api.bybit.com -> TLS name mismatch) -> state
  'unreachable', exponential backoff (poll * 2^n, max 15 min), the tick never raises.
* Per-symbol API errors (unknown pair from a signal) -> state 'degraded', the symbol is skipped for 1h.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any

from ...core.activity import activity
from ...db import query, utcnow
from ...workers.base import Worker
from .service import (build_snapshot, last_kline_ms, prune_klines, prune_snapshots, store_klines,
                      store_snapshot)
from .alt_sources import ChainSource, build_market_source
from .sources import INTERVAL_MS, MarketDataSource, SourceApiError, SourceUnreachable
from .util import now_ms

MAX_EXTRA_SYMBOLS = 30
# market_klines.source="bybit" is the *feed key* paper trading reads (DbKlineSource("bybit")), whichever
# provider filled it (Bybit, or Gate/Binance via ChainSource when Bybit is blocked; see worker info.provider).
KLINE_INTERVALS = {"1": 7, "60": 180}          # interval -> retention / backfill days
KLINE_PAGES_PER_TICK = 2                       # 1000-bar pages per (symbol, interval) per tick
SNAPSHOT_RETENTION_DAYS = 14
MAX_BACKOFF_SEC = 900
BAD_SYMBOL_SKIP_SEC = 3600
PRUNE_EVERY_SEC = 3600


def watched_symbols(base: tuple[str, ...] | list[str]) -> list[str]:
    """Configured symbols first, then recent signal pairs / paper-trade symbols (max 30 extra)."""
    out: list[str] = []
    for s in base:
        if s and s not in out:
            out.append(s)
    rows = query(
        "SELECT symbol FROM ("
        "  SELECT pair AS symbol, MAX(received_at) AS t FROM trading_signals WHERE status IN ('valid','active') GROUP BY pair"
        "  UNION ALL"
        "  SELECT symbol, MAX(created_at) AS t FROM paper_trades WHERE mode='live_sim' AND status IN ('pending','open') "
        "  GROUP BY symbol"
        ") GROUP BY symbol ORDER BY MAX(t) DESC")
    extra = 0
    for r in rows:
        s = (r["symbol"] or "").upper()
        if s and s not in out and extra < MAX_EXTRA_SYMBOLS:
            out.append(s)
            extra += 1
    return out


class MarketWorker(Worker):
    name = "market"
    consumes_tasks = True

    def __init__(self, settings=None, source: MarketDataSource | None = None):
        super().__init__(settings)
        self.tick_interval = float(self.settings.market_poll_seconds)
        self.source = source
        self._own_source = source is None
        self.failures = 0
        self.next_try_mono = 0.0
        self.bad_symbols: dict[str, float] = {}
        self._last_prune = 0.0
        self.info = {"state": "starting", "source": self.settings.market_source,
                     "base_url": self.settings.market_base_url}

    async def setup(self) -> None:
        if self.source is None:
            self.source = build_market_source(self.settings)

    async def teardown(self) -> None:
        if self._own_source and self.source is not None:
            await self.source.aclose()

    # ------------------------------------------------------------------ tick
    async def tick(self) -> None:
        """Never raises: every failure becomes worker state (heartbeat publishes self.info)."""
        if self.source is None:
            await self.setup()
        if time.monotonic() < self.next_try_mono:
            return
        prev_state = self.info.get("state")
        try:
            report = await self.poll_once()
        except SourceUnreachable as e:
            self.failures += 1
            delay = min(MAX_BACKOFF_SEC, self.tick_interval * 2 ** (self.failures - 1))
            self.next_try_mono = time.monotonic() + delay
            self.info.update(state="unreachable", error=str(e)[:300], failures=self.failures,
                             next_retry_in_sec=int(delay), last_error_at=utcnow())
            if prev_state != "unreachable":
                self.log.warning("market source unreachable: %s (backoff %ss)", e, int(delay))
                activity(self.name, "unreachable", f"Sumber data pasar tidak terjangkau: {str(e)[:200]}",
                         level="warning")
            return
        except Exception as e:  # unexpected bug/DB issue: degrade, keep running
            self.failures += 1
            self.next_try_mono = time.monotonic() + min(MAX_BACKOFF_SEC, self.tick_interval * 2 ** (self.failures - 1))
            self.log.exception("market poll failed")
            self.info.update(state="degraded", error=f"{type(e).__name__}: {e}"[:300], last_error_at=utcnow())
            return
        self.failures = 0
        self.next_try_mono = 0.0
        state = "degraded" if report["errors"] else "ok"
        if isinstance(self.source, ChainSource):
            self.info.update(provider=self.source.last_used, providers=self.source.status())
        self.info.update(state=state, last_ok_at=utcnow(), symbols=report["symbols"],
                         snapshots=report["snapshots"], klines=report["klines"],
                         symbol_errors=report["errors"] or None, failures=0)
        self.info.pop("error", None)
        self.info.pop("next_retry_in_sec", None)
        if prev_state in ("unreachable", "degraded") and state == "ok":
            activity(self.name, "recovered", "Sumber data pasar kembali normal")
        self._maybe_prune()

    async def poll_once(self) -> dict[str, Any]:
        """One polling round. Raises SourceUnreachable if the exchange cannot be reached at all."""
        assert self.source is not None
        now_mono = time.monotonic()
        self.bad_symbols = {s: t for s, t in self.bad_symbols.items() if t > now_mono}
        symbols = [s for s in watched_symbols(self.settings.market_symbols) if s not in self.bad_symbols]
        errors: dict[str, str] = {}
        n_snap = n_kl = 0
        reached = False
        for sym in symbols:
            try:
                n_kl += await self.sync_klines(sym)
                snap = await build_snapshot(self.source, sym, kline_source="bybit")
                reached = True
                if snap is None:
                    errors[sym] = "symbol tidak ditemukan"
                    self.bad_symbols[sym] = now_mono + BAD_SYMBOL_SKIP_SEC
                    continue
                store_snapshot(snap, source=self.source.name)
                n_snap += 1
            except SourceApiError as e:
                reached = True
                errors[sym] = str(e)[:150]
                self.bad_symbols[sym] = now_mono + BAD_SYMBOL_SKIP_SEC
            except SourceUnreachable:
                if not reached:
                    raise              # nothing works: let tick() back off
                errors[sym] = "unreachable"
        return {"symbols": len(symbols), "snapshots": n_snap, "klines": n_kl, "errors": errors}

    async def sync_klines(self, symbol: str) -> int:
        """Incremental kline sync; re-fetches the newest stored candle (it may still be forming)."""
        assert self.source is not None
        total = 0
        now = now_ms()
        for interval, days in KLINE_INTERVALS.items():
            step = INTERVAL_MS[interval]
            last = last_kline_ms("bybit", symbol, interval)
            oldest = (now - days * 86_400_000) // step * step
            start = max(last, oldest) if last is not None else oldest
            end = min(now, start + KLINE_PAGES_PER_TICK * 1000 * step - step)
            kl = await self.source.get_klines(symbol, interval, start, end)
            total += store_klines("bybit", symbol, interval, kl)
        return total

    def _maybe_prune(self) -> None:
        if time.monotonic() - self._last_prune < PRUNE_EVERY_SEC:
            return
        self._last_prune = time.monotonic()
        try:
            n = prune_klines(KLINE_INTERVALS, datetime.now(timezone.utc))
            m = prune_snapshots(SNAPSHOT_RETENTION_DAYS)
            if n or m:
                self.log.info("pruned %s klines, %s snapshots", n, m)
        except Exception:
            self.log.exception("prune failed")
