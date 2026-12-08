"""Paper worker (name 'paper'): local simulation of trading signals. NO real orders, ever.

Each tick:
  1. auto-open (get_setting('paper.auto_open') AND settings.paper_auto_open): one simulated trade per
     trading_signals row with status 'valid' (received within paper.trade_expiry_hours, created after the
     last paper.reset, respecting paper.max_open_trades). Signals that cannot be simulated (no SL / no
     TP / inconsistent levels) get a 'cancelled' row so they are not retried.
  2. pending trades follow their signal: signal invalid/duplicate/conflicting -> cancelled,
     signal expired -> expired (not_filled), edited levels -> pending order re-placed.
  3. every pending/open trade is stepped through CLOSED 1m klines stored by the market worker since
     its last evaluation (fallback when no fresh klines exist: the latest snapshot price as a flat candle),
     pending orders past expiry -> expired, unrealized PnL marked from the latest price.
The worker never writes trading_signals (read-only use of the signals module's table).
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from ...core.notify import notify
from ...core.settings_store import get_setting
from ...db import parse_iso, query, query_one
from ...workers.base import Worker
from ..market.service import latest_price
from ..market.sources import DbKlineSource, Kline
from ..market.util import fmt_price, fmt_usd, iso_to_ms, now_ms
from . import engine
from .analytics import DISCLAIMER, total_realized
from .store import insert_trade, load_position, save_trade, sim_config, spec_from_signal

MINUTE = 60_000
PRICE_MAX_AGE_SEC = 300
DEAD_SIGNAL = {"invalid", "duplicate", "conflicting"}


def current_equity(settings) -> float:
    return float(settings.paper_start_balance) + total_realized("live_sim")


def auto_open_enabled(settings) -> bool:
    return bool(get_setting("paper.auto_open")) and bool(settings.paper_auto_open)


class PaperWorker(Worker):
    name = "paper"
    tick_interval = 20.0
    consumes_tasks = True

    async def tick(self) -> None:
        report = self.run_cycle(now_ms())
        self.info.update(state="ok", **report)

    # ------------------------------------------------------------------ cycle
    def run_cycle(self, now: int) -> dict[str, Any]:
        cfg = sim_config(self.settings)
        opened = self.open_new_trades(cfg, now) if auto_open_enabled(self.settings) else 0
        synced = self.sync_with_signals(now)
        evaluated = self.evaluate_open(cfg, now)
        row = query_one("SELECT COUNT(*) AS n FROM paper_trades WHERE mode='live_sim' AND status IN ('pending','open')")
        return {"opened": opened, "synced": synced, "evaluated": evaluated, "active": row["n"] if row else 0,
                "last_cycle_ms": now}

    def open_new_trades(self, cfg: engine.SimConfig, now: int) -> int:
        max_open = int(get_setting("paper.max_open_trades") or 10)
        expiry_h = float(get_setting("paper.trade_expiry_hours") or 72)
        reset_at = get_setting("paper.reset_at", "") or ""
        active = query_one("SELECT COUNT(*) AS n FROM paper_trades WHERE mode='live_sim' AND status IN ('pending','open')")["n"]
        room = max_open - active
        if room <= 0:
            return 0
        since = datetime.fromtimestamp((now - expiry_h * 3_600_000) / 1000, tz=timezone.utc).isoformat()
        sigs = query(
            "SELECT s.* FROM trading_signals s WHERE s.status='valid' AND s.received_at >= ? AND s.created_at > ? "
            "AND NOT EXISTS (SELECT 1 FROM paper_trades t WHERE t.signal_id = s.id AND t.mode='live_sim') "
            "AND NOT EXISTS (SELECT 1 FROM monitored_groups g WHERE g.chat_id = s.source_chat_id "
            "AND g.paper_auto = 0) "
            "ORDER BY s.received_at, s.id LIMIT ?", (since, reset_at, room * 3))
        equity = current_equity(self.settings)
        opened = 0
        for s in sigs:
            if opened >= room:
                break
            sig = dict(s)
            spec = spec_from_signal(sig)
            received_ms = iso_to_ms(sig["received_at"]) or now
            price, _ = latest_price(spec.symbol, PRICE_MAX_AGE_SEC)
            pos = engine.new_position(spec, cfg, now_ms=now, expires_ms=int(received_ms + expiry_h * 3_600_000),
                                      equity=equity, last_price=price)
            tid = insert_trade(pos, cfg, signal_id=sig["id"], source_chat_id=sig["source_chat_id"],
                               last_eval_ms=now // MINUTE * MINUTE)
            if pos.is_active:
                opened += 1
            self._announce(tid, pos, pos.events, sig.get("source_title"))
        return opened

    def sync_with_signals(self, now: int) -> int:
        rows = query("SELECT t.id, t.state_json, t.last_eval_ms, s.status AS sig_status, s.entry_low AS s_lo, "
                     "s.entry_high AS s_hi, s.stop_loss AS s_sl, s.take_profits_json AS s_tps, s.pair, s.direction AS s_dir, "
                     "s.leverage AS s_lev, s.id AS sid, s.source_chat_id, s.source_title "
                     "FROM paper_trades t JOIN trading_signals s ON s.id = t.signal_id "
                     "WHERE t.mode='live_sim' AND t.status='pending'")
        changed = 0
        for r in rows:
            pos = load_position(r)
            if pos is None:
                continue
            before = len(pos.events)
            if r["sig_status"] in DEAD_SIGNAL:
                pos.status, pos.note, pos.closed_ms = "cancelled", f"signal_{r['sig_status']}", now
                pos.events.append({"type": "cancelled", "ts_ms": now, "reason": pos.note})
            elif r["sig_status"] == "expired":
                engine.expire(pos, now)
            else:
                spec = spec_from_signal({"pair": r["pair"], "direction": r["s_dir"], "entry_low": r["s_lo"],
                                         "entry_high": r["s_hi"], "stop_loss": r["s_sl"],
                                         "take_profits_json": r["s_tps"], "leverage": r["s_lev"]})
                fresh = engine.new_position(spec, sim_config(self.settings), now_ms=pos.created_ms,
                                            expires_ms=pos.expires_ms, equity=1.0, last_price=None)
                same = (fresh.entry_low, fresh.entry_high, fresh.initial_stop_loss, fresh.take_profits) == \
                       (pos.entry_low, pos.entry_high, pos.initial_stop_loss, pos.take_profits)
                if same or fresh.status == "cancelled":
                    if fresh.status == "cancelled" and not same:
                        pos.status, pos.note, pos.closed_ms = "cancelled", f"edited_{fresh.note}", now
                        pos.events.append({"type": "cancelled", "ts_ms": now, "reason": pos.note})
                    else:
                        continue
                else:
                    pos.entry_low, pos.entry_high = fresh.entry_low, fresh.entry_high
                    pos.stop_loss = pos.initial_stop_loss = fresh.initial_stop_loss
                    pos.take_profits = fresh.take_profits
                    pos.order_price = None
                    pos.events.append({"type": "updated", "ts_ms": now})
            save_trade(r["id"], pos)
            changed += 1
            self._announce(r["id"], pos, pos.events[before:], r["source_title"])
        return changed

    def evaluate_open(self, cfg: engine.SimConfig, now: int) -> int:
        rows = query("SELECT t.*, s.source_title FROM paper_trades t LEFT JOIN trading_signals s ON s.id=t.signal_id "
                     "WHERE t.mode='live_sim' AND t.status IN ('pending','open') ORDER BY t.id")
        if not rows:
            return 0
        equity = current_equity(self.settings)
        src = DbKlineSource("bybit")
        n = 0
        for r in rows:
            pos = load_position(r)
            if pos is None:
                continue
            before = len(pos.events)
            last_eval = r["last_eval_ms"] or (pos.created_ms // MINUTE * MINUTE)
            candles = src.klines_sync(pos.symbol, "1", last_eval + 1, now - MINUTE)   # closed candles only
            if not candles:
                candles = self._snapshot_candle(pos.symbol, last_eval, now)
            for c in candles:
                engine.step(pos, c, cfg, equity, MINUTE)
                last_eval = c.open_time_ms
                if not pos.is_active:
                    break
            if pos.status == "pending" and pos.expires_ms is not None and now >= pos.expires_ms:
                engine.expire(pos, pos.expires_ms)
            if pos.status == "open":
                price, _ = latest_price(pos.symbol)
                if price is not None:
                    engine.mark(pos, price)
            save_trade(r["id"], pos, last_eval_ms=last_eval)
            n += 1
            if pos.status != "open" or pos.events[before:]:
                equity = current_equity(self.settings)
            self._announce(r["id"], pos, pos.events[before:], r["source_title"])
        return n

    @staticmethod
    def _snapshot_candle(symbol: str, last_eval: int, now: int) -> list[Kline]:
        """No fresh 1m klines (kline sync failing): use the latest snapshot as a flat candle."""
        fresh_kline = query_one("SELECT MAX(open_time_ms) AS m FROM market_klines WHERE symbol=? AND interval='1'",
                                (symbol,))
        if fresh_kline and fresh_kline["m"] and fresh_kline["m"] >= now - 5 * MINUTE:
            return []
        s = query_one("SELECT last_price, ts FROM market_snapshots WHERE symbol=? AND last_price IS NOT NULL "
                      "ORDER BY ts DESC LIMIT 1", (symbol,))
        if not s:
            return []
        ts = parse_iso(s["ts"])
        minute = int(ts.timestamp() * 1000) // MINUTE * MINUTE
        if minute <= last_eval or ts.timestamp() * 1000 < now - PRICE_MAX_AGE_SEC * 1000:
            return []
        p = float(s["last_price"])
        return [Kline(minute, p, p, p, p)]

    # ------------------------------------------------------------------ notifications
    def _announce(self, trade_id: int, pos: engine.Position, events: list[dict], source: str | None) -> None:
        if not events or not get_setting("paper.notify", True):
            return
        lines = []
        tag = f"#{trade_id} {pos.symbol} {pos.direction.upper()}"
        for ev in events:
            t = ev.get("type")
            if t == "fill":
                lines.append(f"✅ Entry simulasi {tag} @ {fmt_price(ev.get('price'))}")
            elif t == "order":
                lines.append(f"⏳ Order simulasi {tag} menunggu harga {fmt_price(ev.get('price'))}")
            elif t and t.startswith("tp"):
                lines.append(f"🎯 {t.upper()} tercapai {tag} @ {fmt_price(ev.get('price'))}")
            elif t == "breakeven":
                lines.append(f"🔒 SL {tag} dipindah ke entry (breakeven)")
            elif t == "closed":
                lines.append(f"🏁 {tag} ditutup ({ev.get('reason')}), PnL bersih {fmt_usd(ev.get('net'))}")
            elif t == "expired":
                lines.append(f"⌛ Order {tag} kedaluwarsa (tidak terisi)")
            elif t == "cancelled":
                lines.append(f"🚫 {tag} tidak disimulasikan ({ev.get('reason')})")
        if lines:
            head = f"📒 Paper trading{f' - {source}' if source else ''}"
            notify("\n".join([head, *lines, DISCLAIMER]))
