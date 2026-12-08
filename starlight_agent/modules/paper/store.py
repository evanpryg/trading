"""Persistence of simulated positions (paper_trades / paper_trade_results). Simulation only."""
from __future__ import annotations

from typing import Any

from ...core.settings_store import get_setting
from ...db import dumps, loads, query_one, transaction, utcnow
from ..market.util import ms_to_iso
from .engine import Position, SignalSpec, SimConfig

DEFAULT_MAX_LEVERAGE = 10.0


def sim_config(settings) -> SimConfig:
    return SimConfig(
        fee_bps=float(settings.paper_fee_bps),
        slippage_bps=float(settings.paper_slippage_bps),
        risk_pct=float(get_setting("paper.risk_pct", settings.paper_risk_pct)),
        max_leverage=float(get_setting("paper.max_leverage", DEFAULT_MAX_LEVERAGE)),
    )


def spec_from_signal(sig: dict[str, Any]) -> SignalSpec:
    return SignalSpec(
        symbol=(sig["pair"] or "").upper(), direction=sig["direction"],
        entry_low=sig.get("entry_low"), entry_high=sig.get("entry_high"), stop_loss=sig.get("stop_loss"),
        take_profits=[float(x) for x in (loads(sig.get("take_profits_json"), []) or []) if x is not None],
        leverage=sig.get("leverage"), signal_id=sig.get("id"), source_chat_id=sig.get("source_chat_id"),
    )


def _cols(pos: Position) -> dict[str, Any]:
    return {
        "status": pos.status,
        "entry_low": pos.entry_low, "entry_high": pos.entry_high,
        "fill_price": pos.fill_price, "qty": pos.qty or None, "notional": pos.notional or None,
        "leverage": pos.leverage, "stop_loss": pos.stop_loss, "initial_stop_loss": pos.initial_stop_loss,
        "take_profits_json": dumps(pos.take_profits), "tp_hit": pos.tp_hit,
        "remaining_qty": pos.remaining_qty if pos.fill_price is not None else None,
        "unrealized_pnl": pos.unrealized, "realized_pnl": pos.realized_net, "last_price": pos.last_price,
        "opened_at": ms_to_iso(pos.opened_ms), "closed_at": ms_to_iso(pos.closed_ms),
        "expires_at": ms_to_iso(pos.expires_ms), "note": pos.note,
        "state_json": dumps(pos.to_state()),
    }


def insert_trade(pos: Position, cfg: SimConfig, *, signal_id: int | None, source_chat_id: int | None,
                 mode: str = "live_sim", backtest_run: str | None = None, last_eval_ms: int | None = None) -> int:
    now = utcnow()
    cols = _cols(pos)
    cols.update(signal_id=signal_id, source_chat_id=source_chat_id, symbol=pos.symbol, direction=pos.direction,
                risk_pct=cfg.risk_pct, fee_bps=cfg.fee_bps, slippage_bps=cfg.slippage_bps, mode=mode,
                backtest_run=backtest_run, created_at=ms_to_iso(pos.created_ms) or now, updated_at=now,
                last_eval_ms=last_eval_ms)
    with transaction() as conn:
        cur = conn.execute(f"INSERT INTO paper_trades({', '.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                           tuple(cols.values()))
        tid = int(cur.lastrowid)
        _write_result(conn, tid, pos)
    return tid


def save_trade(trade_id: int, pos: Position, *, last_eval_ms: int | None = None) -> None:
    cols = _cols(pos)
    cols["updated_at"] = utcnow()
    if last_eval_ms is not None:
        cols["last_eval_ms"] = last_eval_ms
    with transaction() as conn:
        conn.execute(f"UPDATE paper_trades SET {', '.join(f'{k}=?' for k in cols)} WHERE id=?",
                     (*cols.values(), trade_id))
        _write_result(conn, trade_id, pos)


def _write_result(conn, trade_id: int, pos: Position) -> None:
    if pos.status == "closed":
        r = pos.result()
    elif pos.status == "expired":
        r = {"exit_price": None, "exit_reason": "not_filled", "gross_pnl": 0.0, "fees": 0.0, "net_pnl": 0.0,
             "r_multiple": None, "duration_sec": (pos.closed_ms - pos.created_ms) // 1000 if pos.closed_ms else None}
    else:
        return
    conn.execute(
        "INSERT INTO paper_trade_results(paper_trade_id, exit_price, exit_reason, gross_pnl, fees, net_pnl, "
        "r_multiple, duration_sec, closed_at) VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(paper_trade_id) DO NOTHING",
        (trade_id, r["exit_price"], r["exit_reason"], r["gross_pnl"], r["fees"], r["net_pnl"], r["r_multiple"],
         r["duration_sec"], ms_to_iso(pos.closed_ms) or utcnow()))


def load_position(row: Any) -> Position | None:
    state = loads(row["state_json"]) if row["state_json"] else None
    return Position.from_state(state) if state else None


def get_trade_row(trade_id: int):
    return query_one("SELECT * FROM paper_trades WHERE id=?", (trade_id,))


def delete_trades(mode: str = "live_sim") -> int:
    with transaction() as conn:
        conn.execute("DELETE FROM paper_trade_results WHERE paper_trade_id IN (SELECT id FROM paper_trades WHERE mode=?)",
                     (mode,))
        n = conn.execute("DELETE FROM paper_trades WHERE mode=?", (mode,)).rowcount
    return n

