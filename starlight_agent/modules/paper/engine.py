"""Paper-trading simulation core - pure Python, no I/O, no exchange access. SIMULATION ONLY.

Rules (documented here because the numbers users see depend on them):

Sizing
  risk_amount = equity * risk_pct / 100;  qty = risk_amount / |fill - stop_loss|
  leverage    = signal leverage (or 1), capped at SimConfig.max_leverage (10x)
  notional    = qty * fill, capped at equity * leverage (qty is reduced when the cap binds)
  A signal without a stop-loss or without any take-profit is not simulated (status 'cancelled').

Entry
  * Last price inside the entry zone -> market fill immediately at last price.
  * Otherwise a pending order waits at the zone edge nearest to the current price. It fills on the
    first candle whose [low, high] range touches the zone, at the zone price nearest to that candle's
    open (= the edge when price comes from outside, the open itself when the candle gaps into the zone).
  * Unknown last price -> the first candle's open is used as the reference price.
  * Long with price already at/below SL (short: at/above SL) -> 'cancelled' (signal invalidated).
  * Not filled before expires_ms -> 'expired' (result exit_reason 'not_filled', zero PnL).

Costs
  * Slippage (slippage_bps) is applied ADVERSELY on every entry fill and on stop-loss / manual (market)
    exits: long buys at price*(1+s), long stop exits at price*(1-s); mirrored for shorts.
    Take-profit exits are limit orders and fill exactly at the TP price.
  * Fees (fee_bps) are charged on the entry notional and on every exit notional.

Exits
  * N take-profits -> N equal partial closes (2 TPs -> 50%/50%; the last TP closes the remainder).
  * After TP1 the stop-loss moves to the fill price (breakeven). Because of fees/slippage a breakeven
    stop still produces a small net loss on the remaining part.
  * Stop-loss hit -> close everything left: exit_reason 'sl' (no TP hit yet) or 'sl_after_tp'.
  * Gaps: a candle opening beyond the stop exits at the open (worse), never at the stop.
  * Ambiguity: if one candle touches both the stop and a TP we assume the STOP was hit first
    (conservative). On the candle that fills a pending order only the stop is checked (we cannot know
    whether the high/low happened before or after the fill). A stop moved to breakeven becomes active
    from the next candle.
  * All TPs hit -> 'tp'.

PnL
  realized (net) = sum of partial gross PnL - all fees paid so far
  unrealized     = (last - fill) * remaining_qty for longs (mirrored for shorts), before exit fees
  r_multiple     = net PnL / initial risk (qty * |fill - initial stop|)
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Protocol


class Candle(Protocol):
    open_time_ms: int
    open: float
    high: float
    low: float
    close: float


@dataclass
class SimConfig:
    fee_bps: float = 5.5
    slippage_bps: float = 3.0
    risk_pct: float = 1.0
    max_leverage: float = 10.0

    @property
    def fee(self) -> float:
        return self.fee_bps / 10_000

    @property
    def slip(self) -> float:
        return self.slippage_bps / 10_000


@dataclass
class SignalSpec:
    symbol: str
    direction: str                      # 'long' | 'short'
    entry_low: float | None
    entry_high: float | None
    stop_loss: float | None
    take_profits: list[float]
    leverage: float | None = None
    signal_id: int | None = None
    source_chat_id: int | None = None


@dataclass
class Position:
    symbol: str
    direction: str
    entry_low: float
    entry_high: float
    stop_loss: float
    initial_stop_loss: float
    take_profits: list[float]
    leverage: float = 1.0
    status: str = "pending"             # pending | open | closed | expired | cancelled
    order_price: float | None = None    # pending: zone edge we wait at
    created_ms: int = 0
    expires_ms: int | None = None
    fill_price: float | None = None
    qty: float = 0.0                    # initial filled quantity
    remaining_qty: float = 0.0
    notional: float = 0.0
    risk_amount: float = 0.0
    tp_hit: int = 0
    gross_realized: float = 0.0
    fees_paid: float = 0.0
    exit_value: float = 0.0             # sum(exit_price * qty) -> average exit price
    exit_qty: float = 0.0
    opened_ms: int | None = None
    closed_ms: int | None = None
    exit_reason: str | None = None
    last_price: float | None = None
    unrealized: float = 0.0
    note: str | None = None
    events: list[dict[str, Any]] = field(default_factory=list)

    # ---------------------------------------------------------------- derived
    @property
    def sign(self) -> int:
        return 1 if self.direction == "long" else -1

    @property
    def realized_net(self) -> float:
        return self.gross_realized - self.fees_paid

    @property
    def is_active(self) -> bool:
        return self.status in ("pending", "open")

    @property
    def avg_exit_price(self) -> float | None:
        return self.exit_value / self.exit_qty if self.exit_qty else None

    @property
    def r_multiple(self) -> float | None:
        return self.realized_net / self.risk_amount if self.risk_amount else None

    def to_state(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_state(cls, d: dict[str, Any]) -> "Position":
        known = {k: v for k, v in d.items() if k in cls.__dataclass_fields__}
        return cls(**known)

    def result(self) -> dict[str, Any]:
        """Final result row (paper_trade_results) for a closed / expired position."""
        dur = None
        if self.closed_ms is not None:
            start = self.opened_ms if self.opened_ms is not None else self.created_ms
            dur = max(0, (self.closed_ms - start) // 1000)
        return {
            "exit_price": self.avg_exit_price,
            "exit_reason": self.exit_reason,
            "gross_pnl": self.gross_realized,
            "fees": self.fees_paid,
            "net_pnl": self.realized_net,
            "r_multiple": self.r_multiple,
            "duration_sec": dur,
        }


class SimError(ValueError):
    pass


# ------------------------------------------------------------------ helpers

def _zone(spec: SignalSpec) -> tuple[float, float] | None:
    lo, hi = spec.entry_low, spec.entry_high
    if lo is None and hi is None:
        return None
    lo = hi if lo is None else lo
    hi = lo if hi is None else hi
    return (min(lo, hi), max(lo, hi))


def _event(pos: Position, kind: str, ts: int, **kw: Any) -> dict[str, Any]:
    ev = {"type": kind, "ts_ms": ts, **{k: v for k, v in kw.items() if v is not None}}
    pos.events.append(ev)
    return ev


def _clamp(x: float, lo: float, hi: float) -> float:
    return lo if x < lo else hi if x > hi else x


# ------------------------------------------------------------------ lifecycle

def new_position(spec: SignalSpec, cfg: SimConfig, *, now_ms: int, expires_ms: int | None,
                 equity: float, last_price: float | None) -> Position:
    """Create the simulated order for a signal; fills immediately when last price is inside the zone."""
    zone = _zone(spec)
    tps = [float(t) for t in (spec.take_profits or []) if t is not None]
    if spec.direction not in ("long", "short"):
        raise SimError(f"bad direction {spec.direction}")
    lev = max(1.0, min(float(spec.leverage or 1.0), cfg.max_leverage))
    pos = Position(symbol=spec.symbol, direction=spec.direction,
                   entry_low=zone[0] if zone else 0.0, entry_high=zone[1] if zone else 0.0,
                   stop_loss=float(spec.stop_loss) if spec.stop_loss is not None else 0.0,
                   initial_stop_loss=float(spec.stop_loss) if spec.stop_loss is not None else 0.0,
                   take_profits=tps, leverage=lev, created_ms=now_ms, expires_ms=expires_ms)
    problem = None
    if zone is None:
        problem = "no_entry"
    elif spec.stop_loss is None:
        problem = "no_stop_loss"
    elif not tps:
        problem = "no_take_profit"
    elif spec.direction == "long" and not (spec.stop_loss < zone[0] and all(t > zone[1] for t in tps)):
        problem = "levels_inconsistent"
    elif spec.direction == "short" and not (spec.stop_loss > zone[1] and all(t < zone[0] for t in tps)):
        problem = "levels_inconsistent"
    if problem:
        pos.status = "cancelled"
        pos.note = problem
        pos.closed_ms = now_ms
        _event(pos, "cancelled", now_ms, reason=problem)
        return pos
    # TPs are processed nearest-first
    pos.take_profits = sorted(tps, reverse=spec.direction == "short")
    _event(pos, "created", now_ms)
    if last_price is not None:
        _place(pos, last_price, now_ms, cfg, equity, market=True)
    return pos


def _invalidated(pos: Position, ref: float) -> bool:
    return (pos.direction == "long" and ref <= pos.stop_loss) or (pos.direction == "short" and ref >= pos.stop_loss)


def _place(pos: Position, ref: float, ts: int, cfg: SimConfig, equity: float, *, market: bool) -> None:
    """Given a reference price: fill now if inside the zone, otherwise wait at the nearest edge."""
    if _invalidated(pos, ref):
        pos.status = "cancelled"
        pos.note = "price_beyond_stop"
        pos.closed_ms = ts
        _event(pos, "cancelled", ts, reason="price_beyond_stop", price=ref)
        return
    if pos.entry_low <= ref <= pos.entry_high:
        if market:
            _fill(pos, ref, ts, cfg, equity)
        return
    pos.order_price = pos.entry_high if ref > pos.entry_high else pos.entry_low
    _event(pos, "order", ts, price=pos.order_price)


def _fill(pos: Position, raw_price: float, ts: int, cfg: SimConfig, equity: float) -> None:
    fill = raw_price * (1 + cfg.slip * pos.sign)               # adverse slippage
    per_unit = (fill - pos.initial_stop_loss) * pos.sign       # >0 when the stop is on the right side
    if per_unit <= 0 or equity <= 0:
        pos.status = "cancelled"
        pos.note = "invalid_stop_after_fill" if equity > 0 else "no_equity"
        pos.closed_ms = ts
        _event(pos, "cancelled", ts, reason=pos.note, price=fill)
        return
    risk_amount = equity * cfg.risk_pct / 100
    qty = risk_amount / per_unit
    max_notional = equity * pos.leverage
    if qty * fill > max_notional:
        qty = max_notional / fill
    pos.fill_price = fill
    pos.qty = pos.remaining_qty = qty
    pos.notional = qty * fill
    pos.risk_amount = qty * per_unit
    fee = pos.notional * cfg.fee
    pos.fees_paid += fee
    pos.status = "open"
    pos.opened_ms = ts
    pos.order_price = None
    pos.last_price = raw_price
    _event(pos, "fill", ts, price=fill, qty=qty, fee=fee)


def _exit(pos: Position, price: float, qty: float, ts: int, cfg: SimConfig, kind: str) -> None:
    qty = min(qty, pos.remaining_qty)
    gross = (price - pos.fill_price) * qty * pos.sign
    fee = price * qty * cfg.fee
    pos.gross_realized += gross
    pos.fees_paid += fee
    pos.exit_value += price * qty
    pos.exit_qty += qty
    pos.remaining_qty -= qty
    if pos.remaining_qty <= pos.qty * 1e-9:
        pos.remaining_qty = 0.0
    _event(pos, kind, ts, price=price, qty=qty, pnl=gross, fee=fee)


def _close(pos: Position, ts: int, reason: str) -> None:
    pos.status = "closed"
    pos.closed_ms = ts
    pos.exit_reason = reason
    pos.unrealized = 0.0
    _event(pos, "closed", ts, reason=reason, net=pos.realized_net)


def expire(pos: Position, ts: int) -> bool:
    """Pending order past its expiry -> 'expired' / not_filled with zero PnL."""
    if pos.status != "pending":
        return False
    pos.status = "expired"
    pos.exit_reason = "not_filled"
    pos.closed_ms = ts
    pos.order_price = None
    _event(pos, "expired", ts)
    return True


def step(pos: Position, c: Candle, cfg: SimConfig, equity: float, interval_ms: int = 60_000) -> None:
    """Advance the simulation by one CLOSED candle."""
    if not pos.is_active:
        return
    ts = c.open_time_ms
    if pos.status == "pending":
        if pos.expires_ms is not None and ts >= pos.expires_ms:
            expire(pos, pos.expires_ms)
            return
        if pos.order_price is None:                      # never priced: use this candle's open
            _place(pos, c.open, ts, cfg, equity, market=False)
            if not pos.is_active:
                return
        if c.low <= pos.entry_high and c.high >= pos.entry_low:
            _fill(pos, _clamp(c.open, pos.entry_low, pos.entry_high), ts, cfg, equity)
            if pos.status == "open":
                _check_stop(pos, c, cfg, ts + interval_ms)   # fill candle: stop only (conservative)
                pos.last_price = c.close
                mark(pos, c.close)
        return
    _check_exits(pos, c, cfg, ts + interval_ms)
    if pos.status == "open":
        mark(pos, c.close)


def _stop_touched(pos: Position, c: Candle) -> bool:
    return c.low <= pos.stop_loss if pos.direction == "long" else c.high >= pos.stop_loss


def _check_stop(pos: Position, c: Candle, cfg: SimConfig, ts: int) -> bool:
    if not _stop_touched(pos, c):
        return False
    base = min(c.open, pos.stop_loss) if pos.direction == "long" else max(c.open, pos.stop_loss)
    price = base * (1 - cfg.slip * pos.sign)                 # adverse slippage on stop exits
    reason = "sl_after_tp" if pos.tp_hit else "sl"
    _exit(pos, price, pos.remaining_qty, ts, cfg, reason)
    _close(pos, ts, reason)
    return True


def _check_exits(pos: Position, c: Candle, cfg: SimConfig, ts: int) -> None:
    if _check_stop(pos, c, cfg, ts):                         # SL first when both are touched
        return
    n = len(pos.take_profits)
    while pos.tp_hit < n:
        tp = pos.take_profits[pos.tp_hit]
        touched = c.high >= tp if pos.direction == "long" else c.low <= tp
        if not touched:
            break
        last = pos.tp_hit == n - 1
        qty = pos.remaining_qty if last else pos.qty / n
        _exit(pos, tp, qty, ts, cfg, f"tp{pos.tp_hit + 1}")
        pos.tp_hit += 1
        if pos.tp_hit == 1 and not last:
            pos.stop_loss = pos.fill_price                   # breakeven after TP1
            _event(pos, "breakeven", ts, price=pos.stop_loss)
    if pos.tp_hit >= n or pos.remaining_qty <= 0:
        _close(pos, ts, "tp")


def mark(pos: Position, price: float) -> float:
    pos.last_price = price
    if pos.status == "open" and pos.fill_price is not None:
        pos.unrealized = (price - pos.fill_price) * pos.remaining_qty * pos.sign
    else:
        pos.unrealized = 0.0
    return pos.unrealized


def close_market(pos: Position, price: float, ts: int, cfg: SimConfig, reason: str = "manual") -> None:
    """Force-close an open position at market (slippage applies); pending orders are expired."""
    if pos.status == "pending":
        expire(pos, ts)
        return
    if pos.status != "open":
        return
    _exit(pos, price * (1 - cfg.slip * pos.sign), pos.remaining_qty, ts, cfg, reason)
    _close(pos, ts, reason)


def simulate(spec: SignalSpec, candles: list[Candle], cfg: SimConfig, *, start_ms: int,
             expires_ms: int | None, equity: float, last_price: float | None = None,
             interval_ms: int = 60_000) -> Position:
    """Run one signal through a candle series (oldest-first). Used by tests and the backtester."""
    pos = new_position(spec, cfg, now_ms=start_ms, expires_ms=expires_ms, equity=equity, last_price=last_price)
    for c in candles:
        if not pos.is_active:
            break
        if c.open_time_ms < start_ms:
            continue
        step(pos, c, cfg, equity, interval_ms)
    return pos
