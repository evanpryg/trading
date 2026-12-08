"""Pure simulation core: entries, exits, costs, sizing. No DB, no network."""
import pytest

from starlight_agent.modules.market.sources import Kline
from starlight_agent.modules.paper import engine
from starlight_agent.modules.paper.engine import Position, SignalSpec, SimConfig

M = 60_000
T0 = 1_700_000_000_000 // M * M
NOCOST = SimConfig(fee_bps=0, slippage_bps=0, risk_pct=1.0)


def K(i, o, h, l, c):  # noqa: E741
    return Kline(T0 + i * M, o, h, l, c)


def long_spec(**kw):
    d = dict(symbol="BTCUSDT", direction="long", entry_low=99, entry_high=101, stop_loss=90,
             take_profits=[110, 120], leverage=None)
    d.update(kw)
    return SignalSpec(**d)


def short_spec(**kw):
    d = dict(symbol="ETHUSDT", direction="short", entry_low=200, entry_high=202, stop_loss=210,
             take_profits=[180, 190], leverage=None)
    d.update(kw)
    return SignalSpec(**d)


def new(spec, cfg=NOCOST, last=100.0, equity=1000.0, expires=None):
    return engine.new_position(spec, cfg, now_ms=T0, expires_ms=expires, equity=equity, last_price=last)


def test_long_market_fill_tp1_then_breakeven_stop():
    pos = new(long_spec())
    assert pos.status == "open" and pos.fill_price == 100
    assert pos.qty == pytest.approx(1.0)              # 1% of 1000 = 10 risk / (100-90)
    assert pos.notional == pytest.approx(100.0)
    engine.step(pos, K(1, 100, 111, 99, 108), NOCOST, 1000)
    assert pos.tp_hit == 1 and pos.remaining_qty == pytest.approx(0.5)
    assert pos.stop_loss == pos.fill_price == 100      # breakeven after TP1
    assert pos.realized_net == pytest.approx(5.0)      # 0.5 * (110-100)
    assert pos.unrealized == pytest.approx(0.5 * 8)    # marked at close 108
    engine.step(pos, K(2, 102, 105, 99.5, 101), NOCOST, 1000)
    assert pos.status == "closed" and pos.exit_reason == "sl_after_tp"
    res = pos.result()
    assert res["net_pnl"] == pytest.approx(5.0) and res["r_multiple"] == pytest.approx(0.5)
    assert res["exit_price"] == pytest.approx(105.0)   # avg of 110 and 100


def test_short_both_tps_in_one_candle_full_tp():
    pos = new(short_spec(), last=201.0)
    assert pos.status == "open" and pos.take_profits == [190, 180]   # nearest first for shorts
    q = 10 / 9
    assert pos.qty == pytest.approx(q)
    engine.step(pos, K(1, 200, 203, 179, 181), NOCOST, 1000)
    assert pos.status == "closed" and pos.exit_reason == "tp" and pos.tp_hit == 2
    assert pos.realized_net == pytest.approx((11 + 21) / 2 * q)


def test_pending_limit_fills_at_zone_edge_and_checks_only_stop_on_fill_candle():
    pos = new(long_spec(entry_low=95, entry_high=96, stop_loss=90, take_profits=[97, 120]), last=100.0)
    assert pos.status == "pending" and pos.order_price == 96
    engine.step(pos, K(1, 99, 99.5, 97, 98), NOCOST, 1000)
    assert pos.status == "pending"
    # this candle reaches the zone AND would touch TP1 (97) - TPs are ignored on the fill candle
    engine.step(pos, K(2, 98, 98, 95.5, 97.5), NOCOST, 1000)
    assert pos.status == "open" and pos.fill_price == 96 and pos.tp_hit == 0
    assert pos.opened_ms == T0 + 2 * M


def test_gap_into_zone_fills_at_open():
    pos = new(long_spec(entry_low=95, entry_high=96, stop_loss=90, take_profits=[120]), last=100.0)
    engine.step(pos, K(1, 95.5, 95.8, 95.2, 95.6), NOCOST, 1000)
    assert pos.fill_price == 95.5


def test_unpriced_signal_uses_first_candle_open():
    pos = new(long_spec(), last=None)
    assert pos.status == "pending" and pos.order_price is None
    engine.step(pos, K(1, 100.5, 101, 100, 100.8), NOCOST, 1000)
    assert pos.status == "open" and pos.fill_price == 100.5


def test_pending_expires_not_filled():
    exp = T0 + 3 * M
    pos = new(long_spec(entry_low=95, entry_high=96), last=100.0, expires=exp)
    for i in range(1, 6):
        engine.step(pos, K(i, 99, 100, 98, 99), NOCOST, 1000)
    assert pos.status == "expired" and pos.exit_reason == "not_filled"
    assert pos.closed_ms == exp and pos.realized_net == 0 and pos.fees_paid == 0


def test_sl_first_when_candle_touches_both():
    pos = new(long_spec(take_profits=[110]))
    engine.step(pos, K(1, 100, 111, 89, 100), NOCOST, 1000)
    assert pos.status == "closed" and pos.exit_reason == "sl" and pos.tp_hit == 0
    assert pos.realized_net == pytest.approx(-10.0)
    assert pos.r_multiple == pytest.approx(-1.0)


def test_gap_through_stop_exits_at_open():
    pos = new(long_spec())
    engine.step(pos, K(1, 85, 86, 84, 85), NOCOST, 1000)
    assert pos.avg_exit_price == 85 and pos.realized_net == pytest.approx(-15.0)


def test_fees_and_slippage_exact_numbers_long():
    cfg = SimConfig(fee_bps=10, slippage_bps=10, risk_pct=1.0)   # 0.1% fee, 0.1% slippage
    pos = new(long_spec(take_profits=[120]), cfg=cfg, last=100.0)
    assert pos.fill_price == pytest.approx(100.1)                 # adverse slippage on entry
    qty = 10 / 10.1                                               # risk 10 / (100.1 - 90)
    assert pos.qty == pytest.approx(qty)
    entry_fee = 100.1 * qty * 0.001
    assert pos.fees_paid == pytest.approx(entry_fee)
    assert pos.realized_net == pytest.approx(-entry_fee)          # entry fee is realized immediately
    engine.step(pos, K(1, 95, 96, 89, 92), cfg, 1000)
    exit_px = 90 * 0.999                                          # stop with adverse slippage = 89.91
    assert pos.avg_exit_price == pytest.approx(exit_px)
    gross = (exit_px - 100.1) * qty
    fees = entry_fee + exit_px * qty * 0.001
    assert pos.gross_realized == pytest.approx(gross)
    assert pos.fees_paid == pytest.approx(fees)
    assert pos.realized_net == pytest.approx(-10.277237623762, rel=1e-9)
    assert pos.r_multiple == pytest.approx(-1.0277237623762, rel=1e-9)


def test_fees_and_slippage_short_tp_exit_has_no_slippage():
    cfg = SimConfig(fee_bps=10, slippage_bps=10, risk_pct=1.0)
    pos = new(short_spec(take_profits=[190]), cfg=cfg, last=201.0)
    fill = 201 * 0.999
    assert pos.fill_price == pytest.approx(fill)
    qty = 10 / (210 - fill)
    engine.step(pos, K(1, 200, 200, 189, 190), cfg, 1000)
    assert pos.exit_reason == "tp" and pos.avg_exit_price == 190
    expected = (fill - 190) * qty - (fill * qty + 190 * qty) * 0.001
    assert pos.realized_net == pytest.approx(expected)


def test_sizing_cap_and_leverage():
    tight = dict(entry_low=100, entry_high=100, stop_loss=99.95, take_profits=[101])
    p1 = new(long_spec(**tight))                           # risk sizing wants 200 units = 20000 notional
    assert p1.notional == pytest.approx(1000) and p1.qty == pytest.approx(10)   # capped at equity * 1x
    p5 = new(long_spec(leverage=5, **tight))
    assert p5.notional == pytest.approx(5000)
    p20 = new(long_spec(leverage=20, **tight))               # simulation cap is 10x
    assert p20.leverage == 10 and p20.notional == pytest.approx(10000) and p20.qty == pytest.approx(100)
    # risk for R is the real (capped) risk: 100 * 0.05
    assert p20.risk_amount == pytest.approx(5.0)


def test_uncapped_size_uses_equity():
    pos = new(long_spec(), equity=2500.0)
    assert pos.qty == pytest.approx(2.5)


@pytest.mark.parametrize("kw,reason", [
    (dict(stop_loss=None), "no_stop_loss"),
    (dict(take_profits=[]), "no_take_profit"),
    (dict(entry_low=None, entry_high=None), "no_entry"),
    (dict(stop_loss=105), "levels_inconsistent"),
])
def test_unsimulatable_signals_are_cancelled(kw, reason):
    pos = new(long_spec(**kw))
    assert pos.status == "cancelled" and pos.note == reason


def test_price_already_beyond_stop_cancels():
    pos = new(long_spec(), last=89.0)
    assert pos.status == "cancelled" and pos.note == "price_beyond_stop"


def test_three_tps_equal_partials_and_state_roundtrip():
    pos = new(long_spec(take_profits=[103, 106, 109]))
    engine.step(pos, K(1, 100, 104, 99, 103), NOCOST, 1000)
    assert pos.tp_hit == 1 and pos.remaining_qty == pytest.approx(2 / 3)
    clone = Position.from_state(pos.to_state())
    assert clone == pos
    engine.step(clone, K(2, 103, 110, 102, 109), NOCOST, 1000)
    assert clone.status == "closed" and clone.exit_reason == "tp"
    assert clone.realized_net == pytest.approx((3 + 6 + 9) / 3)


def test_close_market_and_simulate_helper():
    pos = engine.simulate(long_spec(take_profits=[150]), [K(1, 100, 102, 98, 101), K(2, 101, 103, 100, 102)],
                          NOCOST, start_ms=T0, expires_ms=None, equity=1000)
    assert pos.status == "open" and pos.fill_price == 100   # unpriced -> first candle open
    engine.close_market(pos, 102, T0 + 3 * M, NOCOST)
    assert pos.status == "closed" and pos.exit_reason == "manual" and pos.realized_net == pytest.approx(2.0)
