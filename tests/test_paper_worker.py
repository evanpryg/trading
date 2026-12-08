"""Paper worker, backtest and paper commands against the temp DB (no network)."""
from datetime import datetime, timedelta, timezone

import pytest

from starlight_agent.config import get_settings
from starlight_agent.core.permissions import get_or_provision_user, system_user
from starlight_agent.core.settings_store import set_setting
from starlight_agent.db import execute, query, query_one, to_iso
from starlight_agent.modules.market.service import store_klines, store_snapshot
from starlight_agent.modules.market.sources import DbKlineSource, Kline, MemoryKlineSource, SourceUnreachable
from starlight_agent.modules.paper import backtest as bt
from starlight_agent.modules.paper import commands as pc
from starlight_agent.modules.paper.engine import SimConfig
from starlight_agent.modules.paper.worker import PaperWorker
from starlight_agent.orchestrator import registry
from starlight_agent.orchestrator.registry import CommandContext, NoParams, build_registry

M = 60_000
NOCOST = SimConfig(fee_bps=0, slippage_bps=0, risk_pct=1.0)


def iso(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat()


def add_signal(pair="BTCUSDT", direction="long", lo=99.0, hi=101.0, sl=90.0, tps="[110,120]", status="valid",
               received_ms=None, msg=1, chat=-100, title="Grup A", lev=None):
    received = iso(received_ms) if received_ms else datetime.now(timezone.utc).isoformat()
    now = datetime.now(timezone.utc).isoformat()
    cur = execute(
        "INSERT INTO trading_signals(source_chat_id, source_title, message_id, received_at, pair, direction, entry_low, "
        "entry_high, stop_loss, take_profits_json, leverage, status, parser, raw_text, fingerprint, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (chat, title, msg, received, pair, direction, lo, hi, sl, tps, lev, status, "regex", "raw", f"fp{msg}", now, now))
    return cur.lastrowid


def ctx(resources=None):
    return CommandContext(user=system_user(), settings=get_settings(), resources=resources or {})


@pytest.fixture
def nocost(monkeypatch):
    monkeypatch.setattr("starlight_agent.modules.paper.worker.sim_config", lambda s: NOCOST)


def minute_now():
    return int(datetime.now(timezone.utc).timestamp() * 1000) // M * M


# ------------------------------------------------------------------ worker

def test_worker_opens_fills_and_closes_on_klines(nocost):
    now = minute_now()
    sid = add_signal()
    store_snapshot({"symbol": "BTCUSDT", "last_price": 100.0})
    w = PaperWorker()
    rep = w.run_cycle(now)
    assert rep["opened"] == 1
    t = query_one("SELECT * FROM paper_trades WHERE signal_id=?", (sid,))
    assert t["status"] == "open" and t["fill_price"] == 100 and t["mode"] == "live_sim" and t["qty"] == pytest.approx(1)
    # one trade per signal
    assert w.run_cycle(now)["opened"] == 0
    # closed candles after the fill: TP1 then TP2
    store_klines("bybit", "BTCUSDT", "1", [Kline(now + M, 100, 111, 99, 109), Kline(now + 2 * M, 109, 121, 108, 120)])
    w.run_cycle(now + 4 * M)
    t = query_one("SELECT * FROM paper_trades WHERE id=?", (t["id"],))
    assert t["status"] == "closed" and t["tp_hit"] == 2
    r = query_one("SELECT * FROM paper_trade_results WHERE paper_trade_id=?", (t["id"],))
    assert r["exit_reason"] == "tp" and r["net_pnl"] == pytest.approx(0.5 * 10 + 0.5 * 20)
    msgs = [n["text"] for n in query("SELECT text FROM notifications")]
    assert any("Entry simulasi" in m for m in msgs) and any("TP2" in m for m in msgs)
    assert all("bukan saran keuangan" in m for m in msgs)


def test_forming_candle_is_not_evaluated(nocost):
    now = minute_now()
    add_signal()
    store_snapshot({"symbol": "BTCUSDT", "last_price": 100.0})
    w = PaperWorker()
    w.run_cycle(now)
    store_klines("bybit", "BTCUSDT", "1", [Kline(now + M, 100, 130, 99, 125)])
    w.run_cycle(now + M + 30_000)          # candle still forming
    assert query_one("SELECT status, tp_hit FROM paper_trades")["tp_hit"] == 0


def test_pending_expires_and_signal_invalidation(nocost):
    now = minute_now()
    set_setting("paper.trade_expiry_hours", 1)
    s1 = add_signal(lo=90, hi=91, sl=80, msg=1, received_ms=now)            # price 100 -> pending
    s2 = add_signal(lo=90, hi=91, sl=80, msg=2, received_ms=now)
    store_snapshot({"symbol": "BTCUSDT", "last_price": 100.0})
    w = PaperWorker()
    w.run_cycle(now)
    assert {r["status"] for r in query("SELECT status FROM paper_trades")} == {"pending"}
    execute("UPDATE trading_signals SET status='invalid' WHERE id=?", (s2,))
    w.run_cycle(now + M)
    assert query_one("SELECT status, note FROM paper_trades WHERE signal_id=?", (s2,))["note"] == "signal_invalid"
    w.run_cycle(now + 61 * M)
    t = query_one("SELECT * FROM paper_trades WHERE signal_id=?", (s1,))
    assert t["status"] == "expired"
    r = query_one("SELECT * FROM paper_trade_results WHERE paper_trade_id=?", (t["id"],))
    assert r["exit_reason"] == "not_filled" and r["net_pnl"] == 0


def test_pending_follows_edited_signal(nocost):
    now = minute_now()
    sid = add_signal(lo=90, hi=91, sl=80)
    store_snapshot({"symbol": "BTCUSDT", "last_price": 100.0})
    w = PaperWorker()
    w.run_cycle(now)
    execute("UPDATE trading_signals SET entry_low=95, entry_high=96 WHERE id=?", (sid,))
    w.run_cycle(now + M)
    t = query_one("SELECT entry_low, entry_high, status FROM paper_trades WHERE signal_id=?", (sid,))
    assert (t["entry_low"], t["entry_high"], t["status"]) == (95, 96, "pending")


def test_max_open_and_auto_open_switch(nocost):
    now = minute_now()
    set_setting("paper.max_open_trades", 2)
    for i in range(4):
        add_signal(msg=i + 1)
    store_snapshot({"symbol": "BTCUSDT", "last_price": 100.0})
    w = PaperWorker()
    w.run_cycle(now)
    assert query_one("SELECT COUNT(*) AS n FROM paper_trades")["n"] == 2
    set_setting("paper.max_open_trades", 10)
    set_setting("paper.auto_open", False)
    w.run_cycle(now)
    assert query_one("SELECT COUNT(*) AS n FROM paper_trades")["n"] == 2


def test_group_paper_auto_off_skips_its_signals(nocost):
    now = minute_now()
    execute("INSERT INTO monitored_groups(chat_id, title, enabled, parse_signals, paper_auto, added_by, added_at) "
            "VALUES (-200, 'Grup B', 1, 1, 0, 'test', ?)", (datetime.now(timezone.utc).isoformat(),))
    add_signal(msg=1, chat=-100)
    off = add_signal(msg=2, chat=-200, title="Grup B")
    store_snapshot({"symbol": "BTCUSDT", "last_price": 100.0})
    PaperWorker().run_cycle(now)
    rows = query("SELECT signal_id FROM paper_trades")
    assert len(rows) == 1 and rows[0]["signal_id"] != off
    assert query_one("SELECT status FROM trading_signals WHERE id=?", (off,))["status"] == "valid"


def test_unsimulatable_signal_gets_cancelled_row_once(nocost):
    add_signal(sl=None)
    w = PaperWorker()
    w.run_cycle(minute_now())
    w.run_cycle(minute_now())
    rows = query("SELECT status, note FROM paper_trades")
    assert len(rows) == 1 and rows[0]["status"] == "cancelled" and rows[0]["note"] == "no_stop_loss"


# ------------------------------------------------------------------ backtest

def _klines(start, closes, spread=1.0):
    out, prev = [], closes[0]
    for i, c in enumerate(closes):
        out.append(Kline(start + i * M, prev, max(prev, c) + spread, min(prev, c) - spread, c))
        prev = c
    return out


async def test_backtest_in_memory_source():
    t0 = minute_now() - 3 * 86_400_000
    up = _klines(t0, [100, 100, 102, 105, 108, 112, 118, 122])          # long hits 110 then 120
    down = _klines(t0, [200, 201, 203, 206, 209, 212])                     # short stopped at 210
    src = MemoryKlineSource({("BTCUSDT", "1"): up, ("ETHUSDT", "1"): down})
    sigs = [
        {"id": None, "pair": "BTCUSDT", "direction": "long", "entry_low": 99, "entry_high": 101, "stop_loss": 90,
         "take_profits_json": "[110,120]", "received_at": iso(t0 - 1000), "source_chat_id": -1, "source_title": "A"},
        {"id": None, "pair": "ETHUSDT", "direction": "short", "entry_low": 199, "entry_high": 201, "stop_loss": 210,
         "take_profits_json": "[190]", "received_at": iso(t0 - 1000), "source_chat_id": -2, "source_title": "B"},
        {"id": None, "pair": "XRPUSDT", "direction": "long", "entry_low": 1, "entry_high": 1.1, "stop_loss": 0.9,
         "take_profits_json": "[2]", "received_at": iso(t0), "source_chat_id": -1, "source_title": "A"},
    ]
    res = await bt.run_backtest(sigs, source=src, cfg=NOCOST, start_balance=1000)
    s = res["summary"]
    assert res["trades"] == 2 and res["skipped"] == {"no_data": 1}
    assert s["wins"] == 1 and s["losses"] == 1 and s["tp1_reached"] == 1 and s["full_tp"] == 1
    long_r = next(r for r in res["results"] if r["symbol"] == "BTCUSDT")
    assert long_r["exit_reason"] == "tp" and long_r["net_pnl"] == pytest.approx(15.0)
    short_r = next(r for r in res["results"] if r["symbol"] == "ETHUSDT")
    assert short_r["exit_reason"] == "sl" and short_r["r_multiple"] == pytest.approx(-1.0)
    rows = query("SELECT mode, backtest_run FROM paper_trades")
    assert rows and all(r["mode"] == "backtest" and r["backtest_run"] == res["run_id"] for r in rows)
    run = query_one("SELECT * FROM paper_backtest_runs WHERE id=?", (res["run_id"],))
    assert run["status"] == "done"
    # live stats never include backtest rows
    st = await pc.paper_stats(ctx(), pc.StatsParams(period="semua"))
    assert st.data["overall"]["trades"] == 0
    st_bt = await pc.paper_stats(ctx(), pc.StatsParams(period="semua", backtest_run=res["run_id"]))
    assert st_bt.data["overall"]["trades"] == 2


def _seed_db_backtest():
    t0 = (minute_now() - 5 * 86_400_000) // 3_600_000 * 3_600_000
    add_signal(received_ms=t0 - 1000, msg=1)
    add_signal(received_ms=t0 - 1000, msg=2, chat=-200, title="Grup B", status="invalid")   # not replayed
    hourly = [Kline(t0 + i * 3_600_000, 100, 102, 98, 101) for i in range(3)] + \
             [Kline(t0 + 3 * 3_600_000, 101, 125, 100, 121)]
    store_klines("bybit", "BTCUSDT", "60", hourly)


async def test_backtest_from_db_signals_with_hourly_fallback():
    _seed_db_backtest()
    res = await bt.run_backtest(days=10, source=DbKlineSource("bybit"), cfg=NOCOST)
    assert res["signals"] == 1 and res["trades"] == 1 and res["results"][0]["interval"] == "60"
    assert res["results"][0]["exit_reason"] == "tp"


def test_backtest_cli(monkeypatch, capsys):
    _seed_db_backtest()
    monkeypatch.setattr(bt, "default_source", lambda *a, **k: bt.FallbackSource(DbKlineSource("bybit"), None))
    assert bt.run_backtest_cli(days=10, group=None) == 0
    out = capsys.readouterr().out
    assert "Backtest" in out and "bukan saran keuangan" in out


async def test_fallback_source_survives_unreachable_secondary():
    class Down(MemoryKlineSource):
        closed = False

        async def get_klines(self, *a):
            raise SourceUnreachable("dns")

        async def aclose(self):
            self.closed = True

    down = Down()
    fb = bt.FallbackSource(MemoryKlineSource({("BTCUSDT", "1"): [Kline(0, 1, 1, 1, 1)]}), down)
    kl = await fb.get_klines("BTCUSDT", "1", 0, 10 * M)
    assert len(kl) == 1 and fb.secondary is None and down.closed and "dns" in fb.secondary_error


# ------------------------------------------------------------------ commands

def _closed_trade(net, tp_hit, reason, closed_at, chat=-100):
    now = closed_at
    cur = execute("INSERT INTO paper_trades(symbol, direction, status, fee_bps, slippage_bps, tp_hit, source_chat_id, "
                  "take_profits_json, realized_pnl, mode, created_at, updated_at, closed_at) "
                  "VALUES ('BTCUSDT','long','closed',0,0,?,?, '[1,2]', ?, 'live_sim', ?, ?, ?)",
                  (tp_hit, chat, net, now, now, now))
    execute("INSERT INTO paper_trade_results(paper_trade_id, exit_reason, gross_pnl, fees, net_pnl, r_multiple, closed_at) "
            "VALUES (?,?,?,?,?,?,?)", (cur.lastrowid, reason, net, 0, net, net / 10, now))


async def test_stats_answers_target_question():
    now = datetime.now(timezone.utc)
    _closed_trade(15, 2, "tp", to_iso(now - timedelta(minutes=5)))
    _closed_trade(-10, 0, "sl", to_iso(now - timedelta(minutes=4)))
    _closed_trade(-0.2, 1, "sl_after_tp", to_iso(now - timedelta(minutes=3)))
    _closed_trade(50, 2, "tp", to_iso(now - timedelta(days=40)))           # outside 'minggu ini'
    res = await pc.paper_stats(ctx(), pc.StatsParams(days=7))
    assert "Mencapai target (min. TP1): *2* dari 3" in res.text
    assert "Win rate: *33.3%*" in res.text
    assert "bukan saran keuangan" in res.text and "Simulasi" in res.text
    assert res.data["overall"]["tp1_reached"] == 2
    g = await pc.paper_stats(ctx(), pc.StatsParams(period="semua", group="-999"))
    assert g.data["overall"]["trades"] == 0


async def test_positions_history_and_backtest_command(nocost):
    now = minute_now()
    add_signal()
    add_signal(lo=90, hi=91, sl=80, msg=2)
    store_snapshot({"symbol": "BTCUSDT", "last_price": 100.0})
    PaperWorker().run_cycle(now)
    pos = await pc.paper_positions(ctx(), NoParams())
    assert "Terbuka (1)" in pos.text and "Menunggu entry (1)" in pos.text and "bukan saran keuangan" in pos.text
    _closed_trade(5, 1, "tp", to_iso(datetime.now(timezone.utc)))
    hist = await pc.paper_history(ctx(), pc.HistoryParams(limit=5))
    assert "semua TP" in hist.text and "bukan saran keuangan" in hist.text
    res = await pc.paper_backtest(ctx({"backtest_source": MemoryKlineSource()}), pc.BacktestParams(days=7))
    assert "Backtest" in res.text and "bukan saran keuangan" in res.text and res.data["run_id"]


async def test_reset_requires_confirmation_and_prevents_reopen(nocost, monkeypatch):
    from starlight_agent.orchestrator.dispatch import enqueue_command

    monkeypatch.setattr(registry, "_REGISTRY", build_registry(["starlight_agent.modules.paper.commands"]))
    add_signal()
    store_snapshot({"symbol": "BTCUSDT", "last_price": 100.0})
    w = PaperWorker()
    w.run_cycle(minute_now())
    owner = get_or_provision_user(111)
    out = enqueue_command(owner, "paper.reset", {})
    assert out.status == "awaiting_confirmation" and out.token and "1 trade simulasi" in out.message
    res = await pc.paper_reset(ctx(), pc.ResetParams())
    assert res.data["live_sim_deleted"] == 1 and "bukan saran keuangan" in res.text
    w.run_cycle(minute_now())
    assert query_one("SELECT COUNT(*) AS n FROM paper_trades")["n"] == 0     # old signal not reopened


def test_paper_commands_registered():
    reg = build_registry(["starlight_agent.modules.paper.commands"])
    assert reg.get("paper.backtest").module == "paper"
    assert reg.get("paper.reset").destructive and reg.get("paper.reset").confirm_text
    for n in ("paper.stats", "paper.positions", "paper.history"):
        c = reg.get(n)
        assert c.module == "core" and c.permission == "paper.read" and len(c.examples) >= 2 and c.keywords
