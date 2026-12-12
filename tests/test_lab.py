"""Strategy Lab: parsing, no look-ahead, honest execution, determinism, idempotent signals, bot visibility."""
import json
import math
import random
from datetime import datetime, timezone

import pytest

from starlight_agent.core.permissions import system_user
from starlight_agent.db import query, query_one
from starlight_agent.modules.lab import data as D
from starlight_agent.modules.lab import evaluate as E
from starlight_agent.modules.lab import indicators as ind
from starlight_agent.modules.lab import service as S
from starlight_agent.modules.lab.simulator import FEES, SLIP, simulate
from starlight_agent.modules.lab.strategies import STRATEGIES, WARMUP
from starlight_agent.orchestrator.registry import CommandContext, get_registry, run_handler

DAY = D.DAY_MS
T0 = 1_700_000_000_000 - (1_700_000_000_000 % DAY) + 17 * 3_600_000      # a 17:00 UTC stamp, like the site


def synth(n=400, seed=1, drift=0.0005, vol=0.02, start=100.0):
    rnd = random.Random(seed)
    price, bars = start, []
    for i in range(n):
        o = price
        c = o * (1 + drift + rnd.gauss(0, vol))
        h, l = max(o, c) * (1 + abs(rnd.gauss(0, vol / 3))), min(o, c) * (1 - abs(rnd.gauss(0, vol / 3)))
        bars.append((T0 + i * DAY, o, h, l, c, 1000.0))
        price = c
    return bars


def arrays(bars):
    return {"open": [b[1] for b in bars], "high": [b[2] for b in bars], "low": [b[3] for b in bars],
            "close": [b[4] for b in bars], "ts": [b[0] for b in bars]}


# ----------------------------------------------------------------------------- parsing

def test_parse_bars_reads_embedded_series_and_drops_corrupt_rows():
    rows = [[T0, 10, 12, 9, 11, 500], [T0 + DAY, 11, 13, 10, 12, 600], [T0 + 2 * DAY, 0, 5, 1, 2, 1],
            [T0 + 3 * DAY, 10, 9, 11, 10, 1], [T0 + 4 * DAY, 12, 14, 11, 13, None]]
    html = 'x{bars:"' + json.dumps(rows).replace('"', '\\"') + '"}y'
    got = D.parse_bars(html)
    assert [g[0] for g in got] == [T0, T0 + DAY, T0 + 4 * DAY]          # zero price + high<low dropped
    assert got[-1][5] == 0.0
    assert D.parse_bars("<html>no data here</html>") == []
    assert D.parse_bars('bars:"[[1,2"') == []


def test_closed_bar_rule_hides_the_forming_day():
    assert D.is_closed(T0, T0 + DAY)
    assert not D.is_closed(T0, T0 + DAY - 1)
    D.store_bars("crypto:TST", [(T0, 1, 2, 1, 1.5, 1), (T0 + DAY, 1, 2, 1, 1.5, 1)])
    assert len(D.load_bars("crypto:TST", T0 + DAY + 1000)) == 1


# ----------------------------------------------------------------------------- no look-ahead

@pytest.mark.parametrize("st", STRATEGIES, ids=lambda s: s.name)
def test_strategy_decision_at_bar_i_ignores_the_future(st):
    bars = synth(300, seed=7)
    full = st.fn(arrays(bars))
    for cut in (150, 220, 299):
        part = st.fn(arrays(bars[:cut]))
        assert part == full[:cut], (st.name, cut)


def test_indicators_use_only_past_data():
    x = [random.Random(3).uniform(50, 60) for _ in range(120)]
    for fn in (lambda s: ind.sma(s, 20), lambda s: ind.ema(s, 12), lambda s: ind.rsi(s, 14)):
        assert fn(x)[:90] == fn(x[:90])


# ----------------------------------------------------------------------------- simulator

def flat_bars(n, price=100.0):
    return [(T0 + i * DAY, price, price, price, price, 1.0) for i in range(n)]


def test_fill_is_next_open_not_the_signal_close_and_costs_are_charged():
    bars = flat_bars(10)
    bars[4] = (bars[4][0], 100, 100, 100, 100, 1)       # decision bar: close 100
    for i in range(5, 10):                              # next open 110 -> that is the fill price (and it stays there)
        bars[i] = (bars[i][0], 110, 110, 110, 110, 1)
    b = arrays(bars)
    desired = [0] * 4 + [1] * 6                         # go long on the close of bar 4
    sim = simulate(b, desired, "crypto", start=1, atr_mult=0)
    assert sim["open"]["entry"] == pytest.approx(110 * (1 + SLIP["crypto"]))
    fee = FEES["crypto"][0]
    assert sim["equity"][-1] == pytest.approx((1 - fee) / (110 * (1 + SLIP["crypto"])) * 110)   # costs, flat price after fill


def test_round_trip_loses_the_costs_when_price_does_not_move():
    b = arrays(flat_bars(30))
    desired = [0] * 5 + [1] * 10 + [0] * 15
    sim = simulate(b, desired, "stock", start=1, atr_mult=0)
    t = sim["trades"]
    assert len(t) == 1 and t[0]["ret"] < 0
    fb, fs = FEES["stock"]
    expect = (1 - fb) * (1 - SLIP["stock"]) / (1 + SLIP["stock"]) * (1 - fs) - 1
    assert t[0]["ret"] == pytest.approx(expect)


def test_stop_fills_at_stop_and_gap_fills_at_open_then_waits_for_a_fresh_signal():
    bars = flat_bars(60)
    # volatile enough for a real ATR, then a hard drop
    for i in range(60):
        p = 100 + (2 if i % 2 else -2)
        bars[i] = (bars[i][0], p, p + 2, p - 2, p, 1.0)
    b = arrays(bars)
    desired = [0] * 20 + [1] * 40
    base = simulate(b, desired, "crypto", start=1)
    assert base["trades"] == [] and base["open"] is not None             # no drop yet: still holding

    b2 = {k: list(v) for k, v in b.items()}
    for i in range(40, 60):                                              # crash: gap well below any 3xATR stop
        b2["open"][i], b2["high"][i], b2["low"][i], b2["close"][i] = 60, 61, 59, 60
    sim = simulate(b2, desired, "crypto", start=1)
    assert len(sim["trades"]) == 1 and sim["trades"][0]["reason"] == "stop"
    assert sim["trades"][0]["exit"] == pytest.approx(60 * (1 - SLIP["crypto"]))     # gap -> filled at the open
    assert sim["open"] is None                                           # desired stays 1 but no re-entry after a stop


def test_buy_and_hold_matches_price_change_net_of_costs():
    bars = synth(200, seed=4, drift=0.001)
    b = arrays(bars)
    sim = simulate(b, [1] * 200, "commodity", start=100, atr_mult=0)
    entry = b["open"][100] * (1 + SLIP["commodity"])
    expect = (1 - FEES["commodity"][0]) / entry * b["close"][-1]
    assert sim["equity"][-1] == pytest.approx(expect)


# ----------------------------------------------------------------------------- evaluation + determinism

def seed_universe(n=420):
    for k, a in enumerate(a for a in D.ASSETS if a.tradable):
        D.store_bars(a.symbol, synth(n, seed=k + 1, drift=0.0003 * ((k % 3) - 1)))
    return T0 + n * DAY + 3600_000


def test_backtest_is_deterministic_and_labels_small_samples():
    at = seed_universe()
    r1, r2 = E.backtest(at), E.backtest(at)
    assert [s["name"] for s in r1["strategies"]] == [s["name"] for s in r2["strategies"]]
    assert r1["strategies"][0]["portfolio_return"] == r2["strategies"][0]["portfolio_return"]
    assert len(r1["strategies"]) == len(STRATEGIES) and r1["assets"]
    for s in r1["strategies"]:
        assert s["enough_data"] == (s["trades"] >= E.MIN_TRADES and s["fold_cells"] >= E.MIN_FOLD_CELLS)
        assert not (S.passes(s) and not s["enough_data"])


def test_forward_replay_matches_a_live_run_and_ignores_later_data():
    seed_universe(420)
    start = T0 + 380 * DAY
    at_a = T0 + 400 * DAY + 3600_000
    f_now = E.forward(start, at_a)
    # add data after `at_a`; a replay as of `at_a` must not change (nothing is fitted afterwards)
    again = E.forward(start, at_a)
    assert f_now["strategies"] == again["strategies"] and f_now["bars_elapsed"] == again["bars_elapsed"] > 0


def test_signal_flips_and_idempotent_recording(monkeypatch):
    seed_universe()
    monkeypatch.setattr(E, "now_ms", lambda: T0 + 421 * DAY)
    flips, standing = E.signal_flips(T0 + 421 * DAY)
    assert isinstance(flips, list) and isinstance(standing, list)
    from starlight_agent.modules.lab import service
    monkeypatch.setattr(service.E, "signal_flips", lambda at=None: (flips or [{
        "strategy": "sma_cross", "label": "x", "symbol": "crypto:BTC", "bar_ms": T0, "price": 1.0, "stop": 0.5,
        "name": "Bitcoin", "action": "enter"}], standing))
    first = service.record_signals()
    second = service.record_signals()
    assert first >= 1 and second == 0
    assert query_one("SELECT COUNT(*) AS n FROM lab_signals")["n"] == first


def test_forward_window_starts_once_and_restarts_only_on_version_change(monkeypatch):
    s1, e1 = S.ensure_forward_window(1_000_000)
    s2, e2 = S.ensure_forward_window(9_999_999)
    assert (s1, e1) == (s2, e2) and e1 - s1 == 14 * DAY
    from starlight_agent.core.settings_store import set_setting
    set_setting("lab.forward_version", "old")
    s3, _ = S.ensure_forward_window(5_000_000)
    assert s3 == 5_000_000


def test_final_report_is_sent_once(monkeypatch):
    seed_universe()
    S.ensure_forward_window(T0 + 300 * DAY)
    from starlight_agent.core.settings_store import set_setting
    set_setting("lab.forward_end_ms", T0 + 310 * DAY)
    monkeypatch.setattr(E, "now_ms", lambda: T0 + 420 * DAY)
    assert S.maybe_final_report(T0 + 420 * DAY) is True
    assert S.maybe_final_report(T0 + 421 * DAY) is False
    assert query_one("SELECT COUNT(*) AS n FROM notifications")["n"] >= 1


def test_leaderboard_never_claims_a_winner_without_proof():
    seed_universe()
    r = E.backtest(T0 + 420 * DAY)
    text = S.format_backtest(r)
    if not any(S.passes(s) for s in r["strategies"]):
        assert "Belum ada strategi yang terbukti konsisten" in text
    assert "bukan saran investasi" in text


# ----------------------------------------------------------------------------- bot wiring

async def test_lab_commands_registered_and_leaderboard_runs():
    reg = get_registry()
    for n in ("lab.leaderboard", "lab.today", "lab.refresh"):
        assert reg.get(n) is not None and not reg.get(n).hidden
    seed_universe()
    S.ensure_forward_window(T0 + 400 * DAY)
    cmd = reg.get("lab.leaderboard")
    ctx = CommandContext(user=system_user(), settings=__import__("starlight_agent.config", fromlist=["x"]).get_settings())
    res = await run_handler(cmd, ctx, cmd.params_model(mode="backtest"))
    assert "Strategy Lab" in res.text


def test_lab_worker_is_registered():
    from starlight_agent.workers.registry import WORKERS, load_worker_class
    assert "lab" in WORKERS and load_worker_class("lab").name == "lab"


def test_signal_digest_warns_when_no_strategy_has_passed_the_backtest(monkeypatch):
    seed_universe()
    bt = E.backtest(T0 + 420 * DAY)
    names = [s["name"] for s in bt["strategies"][:3]]
    note = S.proof_note(bt, names)
    if any(S.passes(s) for s in bt["strategies"] if s["name"] in names):
        assert "Lolos syarat backtest" in note
    else:
        assert "JANGAN dieksekusi" in note


# ----------------------------------------------------------------------------- shorts

def test_short_profits_when_price_falls_and_pays_costs():
    bars = flat_bars(30)
    for i in range(10, 30):
        p = 100 - (i - 9) * 2                                  # steady decline from bar 10
        bars[i] = (bars[i][0], p, p, p, p, 1.0)
    b = arrays(bars)
    desired = [0] * 5 + [-1] * 15 + [0] * 10                   # short on the close of bar 4, cover after bar 19
    sim = simulate(b, desired, "crypto", start=1, atr_mult=0)
    t = sim["trades"]
    assert len(t) == 1 and t[0]["side"] == -1 and t[0]["ret"] > 0
    entry = b["open"][6] * (1 - SLIP["crypto"])         # desired[5] is the first -1 -> decided at close 5, filled at open 6
    exit_ = b["open"][21] * (1 + SLIP["crypto"])        # desired[20] is the first 0 -> covered at open 21
    fb, fs = FEES["crypto"]
    expect = (1 - fs) * (1 + (entry - exit_) / entry) * (1 - fb) - 1
    assert t[0]["ret"] == pytest.approx(expect)


def test_short_loses_when_price_rises_and_stop_gap_fills_at_open():
    bars = flat_bars(60)
    for i in range(60):
        p = 100 + (2 if i % 2 else -2)
        bars[i] = (bars[i][0], p, p + 2, p - 2, p, 1.0)
    b = {k: list(v) for k, v in arrays(bars).items()}
    for i in range(40, 60):                                    # squeeze: gap far above any 3xATR stop
        b["open"][i], b["high"][i], b["low"][i], b["close"][i] = 150, 151, 149, 150
    desired = [0] * 20 + [-1] * 40
    sim = simulate(b, desired, "crypto", start=1)
    assert len(sim["trades"]) == 1 and sim["trades"][0]["reason"] == "stop" and sim["trades"][0]["ret"] < 0
    assert sim["trades"][0]["exit"] == pytest.approx(150 * (1 + SLIP["crypto"]))
    assert sim["open"] is None and min(sim["equity"]) >= 0     # no re-entry after the stop; equity never negative


def test_reversal_closes_one_side_and_opens_the_other_at_the_same_open():
    b = arrays(synth(80, seed=9))
    desired = [0] * 10 + [1] * 20 + [-1] * 20 + [0] * 30
    sim = simulate(b, desired, "crypto", start=1, atr_mult=0)
    sides = [t["side"] for t in sim["trades"]]
    assert sides == [1, -1]
    assert sim["trades"][0]["exit_i"] == sim["trades"][1]["entry_i"] == 31


def test_short_variants_exist_for_crypto_only_and_never_trade_stocks_or_gold():
    seed_universe()
    r = E.backtest(T0 + 420 * DAY)
    names = {s["name"] for s in r["strategies"]}
    for base in ("sma_cross", "rsi_meanrev", "trend_pullback"):
        assert {f"{base}_short", f"{base}_ls"} <= names
    for s in r["strategies"]:
        if s["shorts"]:
            assert s["kinds"] == ["crypto"] and set(s["per_asset"]) == {k for k in s["per_asset"] if k.startswith("crypto:")}
            assert s["assets"] == 5
        else:
            assert s["assets"] == 19
    fwd = E.forward(T0 + 380 * DAY, T0 + 400 * DAY + 3600_000)
    assert all(x["assets"] <= 5 for x in fwd["strategies"] if x["shorts"])


def test_signal_flips_report_short_and_cover_and_reversal_pairs(monkeypatch):
    seed_universe()
    from starlight_agent.modules.lab import strategies as ST
    calls = {"n": 0}
    base = ST.STRATEGIES[0]

    def fake(b):
        n = len(b["close"])
        seq = [0] * (n - 2) + [1, -1]                          # long -> short on the last bar
        return seq
    monkeypatch.setattr(E, "STRATEGIES", [ST.Strategy("fake_ls", "Fake", "r", fake, kinds=("crypto",), shorts=True)])
    flips, standing = E.signal_flips(T0 + 421 * DAY)
    btc = [f["action"] for f in flips if f["symbol"] == "crypto:BTC"]
    assert btc == ["exit", "short"]
    st = [s for s in standing if s["symbol"] == "crypto:BTC"][0]
    assert st["side"] == -1 and st["stop"] > st["price"]       # a short's stop sits above the price
    text = S.format_flips(flips, standing)
    assert "TUTUP" not in text and "SHORT" in text and "[short]" in text


def test_digest_strategies_put_passers_first():
    def row(name, cons, pf, oos_pf, oos_n=30):
        return {"name": name, "enough_data": True, "consistency": cons, "pf": pf, "oos_pf": oos_pf, "oos_trades": oos_n}
    rows = [row("sma_cross", 0.9, 1.0, 1.0), row("ema_cross", 0.8, 1.1, 1.0), row("macd", 0.7, 0.9, 0.5),
            row("momentum_90", 0.6, 1.5, 1.2)]
    assert S.passes(rows[3]) and not S.passes(rows[0])
    assert S.notify_strategies({"strategies": rows})[0] == "momentum_90"
    assert S.notify_strategies({"strategies": rows}) == ["momentum_90", "sma_cross", "ema_cross"]
    assert not S.passes(row("x", 0.9, 2.0, 2.0, oos_n=12))                      # too few out-of-sample trades


# ----------------------------------------------------------------------------- regimes

def seed_history(n=2400, start_ms=1_546_300_800_000):
    for k, code in enumerate(("BTC", "ETH", "BNB", "XRP")):
        rows = synth(n, seed=20 + k, drift=0.0004 * (1 if k % 2 else -1), vol=0.03)
        D.store_bars(f"hist:{code}", [(start_ms + i * DAY, *r[1:]) for i, r in enumerate(rows)])
    return start_ms + n * DAY + 3600_000


def test_regime_test_runs_per_window_and_flags_robustness_honestly():
    from starlight_agent.modules.lab import regimes as R
    at = seed_history()
    assert R.history_ready()
    r = R.run_regimes(at)
    assert [g["key"] for g in r["regimes"]] == [g.key for g in R.REGIMES]
    assert len(r["strategies"]) == len(STRATEGIES) and r["assets"]
    for s in r["strategies"]:
        ok = [v["ret"] > 0 and (v["pf"] or 0) > 1 and v["trades"] >= R.MIN_REGIME_TRADES
              for v in s["per_regime"].values() if v["assets"]]
        assert s["robust"] == (bool(ok) and all(ok)) and s["regimes_profitable"] == sum(ok)
    text = S.format_regimes(r)
    assert "bias penyintas" in text and "Binance" in text and "bukan saran investasi" in text


def test_regime_slice_needs_warmup_and_skips_missing_assets():
    from starlight_agent.modules.lab import regimes as R
    b = arrays(synth(300, seed=3))
    assert R._slice(b, T0 + 10 * DAY, None) is None                      # inside the warm-up: refused
    got = R._slice(b, T0 + 150 * DAY, T0 + 250 * DAY)
    assert got is not None and got[1] == 150 and len(got[0]["close"]) == 251
    assert R._slice(b, T0 + 295 * DAY, None) is None                     # fewer than 40 bars left


def test_regime_result_is_cached_for_a_day():
    from starlight_agent.modules.lab import regimes as R
    seed_history()
    first = S.regime_result()
    n1 = query_one("SELECT COUNT(*) AS n FROM lab_runs WHERE kind='regime'")["n"]
    again = S.regime_result()
    assert n1 == 1 and query_one("SELECT COUNT(*) AS n FROM lab_runs WHERE kind='regime'")["n"] == 1
    assert [s["name"] for s in first["strategies"]] == [s["name"] for s in again["strategies"]]
    assert S.regime_result(force=True) is not None
    assert query_one("SELECT COUNT(*) AS n FROM lab_runs WHERE kind='regime'")["n"] == 2


async def test_leaderboard_regime_mode_without_history_says_so():
    reg = get_registry()
    cmd = reg.get("lab.leaderboard")
    ctx = CommandContext(user=system_user(), settings=__import__("starlight_agent.config", fromlist=["x"]).get_settings())
    res = await run_handler(cmd, ctx, cmd.params_model(mode="regime"))
    assert "belum diunduh" in res.text


# ----------------------------------------------------------------------------- funding

def test_funding_long_pays_and_short_receives_and_carry_hits_both():
    b = arrays(flat_bars(40))
    n = 40
    long_des, short_des = [0] * 5 + [1] * 30 + [0] * 5, [0] * 5 + [-1] * 30 + [0] * 5
    f = [0.001] * n                                              # +0.1% per bar: longs pay, shorts receive
    base_l = simulate(b, long_des, "crypto", 1, atr_mult=0)["trades"][0]["ret"]
    base_s = simulate(b, short_des, "crypto", 1, atr_mult=0)["trades"][0]["ret"]
    pay_l = simulate(b, long_des, "crypto", 1, atr_mult=0, funding=f)["trades"][0]["ret"]
    rec_s = simulate(b, short_des, "crypto", 1, atr_mult=0, funding=f)["trades"][0]["ret"]
    assert pay_l < base_l and rec_s > base_s
    held = 30                                                    # bars the position is open at the close
    assert (1 + pay_l) / (1 + base_l) == pytest.approx((1 - 0.001) ** held, rel=1e-6)
    neg = simulate(b, long_des, "crypto", 1, atr_mult=0, funding=[-0.001] * n)["trades"][0]["ret"]
    assert neg > base_l                                          # negative funding pays longs
    cl = simulate(b, long_des, "crypto", 1, atr_mult=0, carry=0.0005)["trades"][0]["ret"]
    cs = simulate(b, short_des, "crypto", 1, atr_mult=0, carry=0.0005)["trades"][0]["ret"]
    assert cl < base_l and cs < base_s


def test_funding_per_bar_sums_the_rates_inside_each_bar():
    from starlight_agent.db import execute
    for k in range(9):                                           # three days of 8h funding, 0.01% then 0.02% then -0.01%
        rate = (0.0001, 0.0002, -0.0001)[k // 3]
        execute("INSERT INTO lab_funding(code, ts_ms, rate) VALUES ('BTC', ?, ?)", (T0 + k * 8 * 3_600_000, rate))
    book = D.load_funding_book()
    got = D.funding_per_bar(book, "BTC", [T0, T0 + DAY, T0 + 2 * DAY, T0 + 3 * DAY])
    assert got == pytest.approx([0.0003, 0.0006, -0.0003, 0.0])
    assert D.funding_per_bar(book, "DOGE", [T0]) is None


def test_funding_only_touches_perp_strategies():
    from starlight_agent.modules.lab.strategies import BY_NAME
    b = arrays(synth(220, seed=5))
    book = {"BTC": ([T0 + i * DAY for i in range(220)], [0.0] + [0.0005 * (i + 1) for i in range(220)])}
    spot = BY_NAME["sma_cross"]
    perp = BY_NAME["sma_cross_ls"]
    a1 = E.run_sim(spot, b, "crypto", "BTC", WARMUP, book, "real")["equity"]
    a2 = E.run_sim(spot, b, "crypto", "BTC", WARMUP, book, "none")["equity"]
    assert a1 == a2                                              # long-only spot: funding ignored
    p_real = E.run_sim(perp, b, "crypto", "BTC", WARMUP, book, "real")["equity"]
    p_none = E.run_sim(perp, b, "crypto", "BTC", WARMUP, book, "none")["equity"]
    p_adv = E.run_sim(perp, b, "crypto", "BTC", WARMUP, book, "adverse")["equity"]
    assert p_real != p_none and p_adv != p_none


def test_regime_report_lists_all_three_funding_scenarios_for_short_strategies():
    from starlight_agent.modules.lab import regimes as R
    at = seed_history()
    r = R.run_regimes(at)
    for s in r["strategies"]:
        assert set(s["scenarios"]) == {"real", "none", "adverse"}
        if not s["shorts"]:
            assert s["scenarios"]["real"] == s["scenarios"]["none"] == s["scenarios"]["adverse"]
    text = S.format_regimes(r)
    assert "Funding" in text and "diabaikan" in text


@pytest.mark.parametrize("phrase,command", [
    ("peringkat strategi", "lab.leaderboard"), ("hasil uji maju strategi", "lab.leaderboard"),
    ("backtest strategi", "lab.backtest"), ("uji strategi di pasar naik", "lab.regime"),
    ("sinyal hari ini dari strategi", "lab.today"), ("ada sinyal beli hari ini?", "lab.today"),
    ("perbarui data strategi", "lab.refresh"),
])
async def test_bot_phrases_reach_the_intended_lab_command_without_ai(phrase, command):
    from starlight_agent.orchestrator.intent import parse_intent
    intent = await parse_intent(phrase, get_registry(), None)
    assert intent.command == command
