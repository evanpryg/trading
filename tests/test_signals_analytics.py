from datetime import datetime, timedelta, timezone

import pytest

from starlight_agent.core.permissions import get_or_provision_user, system_user
from starlight_agent.db import dumps, execute, query_one, to_iso, utcnow
from starlight_agent.modules.signals import analytics as an
from starlight_agent.orchestrator.registry import CommandContext, get_registry, run_handler

NOW = datetime.now(timezone.utc)


def add_group(chat_id, title):
    execute("INSERT INTO monitored_groups(chat_id, title, added_at) VALUES (?,?,?)", (chat_id, title, utcnow()))


_mid = [0]


def add_signal(chat_id, title, direction="long", pair="BTCUSDT", at=None, status="valid", entry=92500.0,
               sl=None, tps=None, duplicate_of=None, conflicts=None, errors=None):
    _mid[0] += 1
    at = at or NOW - timedelta(hours=1)
    if sl is None:
        sl = entry * (0.99 if direction == "long" else 1.01)
    if tps is None:
        tps = [entry * (1.02 if direction == "long" else 0.98)]
    cur = execute(
        "INSERT INTO trading_signals(source_chat_id, source_title, message_id, received_at, pair, direction, entry_low, "
        "entry_high, stop_loss, take_profits_json, confidence, status, validation_errors, parser, raw_text, "
        "fingerprint, duplicate_of, conflicts_with, created_at, updated_at) VALUES "
        "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (chat_id, title, _mid[0], to_iso(at), pair, direction, entry, entry, sl, dumps(tps), 0.9, status,
         dumps(errors) if errors else None, "regex", f"{pair} {direction}", f"fp{_mid[0]}", duplicate_of,
         dumps(conflicts) if conflicts else None, utcnow(), utcnow()))
    return cur.lastrowid


def add_paper(signal_id, net, reason="tp", r=1.0, mode="live_sim"):
    cur = execute("INSERT INTO paper_trades(signal_id, symbol, direction, status, fee_bps, slippage_bps, mode, "
                  "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                  (signal_id, "BTCUSDT", "long", "closed", 5.5, 3, mode, utcnow(), utcnow()))
    execute("INSERT INTO paper_trade_results(paper_trade_id, exit_reason, gross_pnl, fees, net_pnl, r_multiple, "
            "closed_at) VALUES (?,?,?,?,?,?,?)", (cur.lastrowid, reason, net, 0.1, net, r, utcnow()))


@pytest.fixture
def data():
    add_group(-100, "Alpha Signals")
    add_group(-200, "Beta Crypto")
    a1 = add_signal(-100, "Alpha Signals", "long", at=NOW - timedelta(hours=3))
    a2 = add_signal(-100, "Alpha Signals", "long", at=NOW - timedelta(hours=2), entry=93000)
    add_signal(-100, "Alpha Signals", "long", at=NOW - timedelta(hours=2), status="invalid",
               errors=["sl_side: x"])
    b1 = add_signal(-200, "Beta Crypto", "short", at=NOW - timedelta(hours=2, minutes=30), status="conflicting")
    add_signal(-200, "Beta Crypto", "long", at=NOW - timedelta(hours=1), status="duplicate", duplicate_of=a2)
    add_signal(-200, "Beta Crypto", "long", pair="ETHUSDT", entry=3500, at=NOW - timedelta(days=20))
    return {"a1": a1, "a2": a2, "b1": b1}


def test_group_stats_without_paper(data):
    stats = {g["chat_id"]: g for g in an.group_stats()}
    a, b = stats[-100], stats[-200]
    assert a["total"] == 3 and a["invalid"] == 1 and a["valid_ratio"] == pytest.approx(2 / 3)
    assert a["paper"] is None
    assert b["duplicates"] == 1 and b["cross_group_duplicates"] == 1 and b["conflicting"] == 1
    assert b["in_conflict"] == 1
    assert an.fmt_paper(a["paper"]) == "paper: belum ada hasil"


def test_group_stats_with_paper(data):
    add_paper(data["a1"], 10.0, r=2.0)
    add_paper(data["a2"], -4.0, reason="sl", r=-1.0)
    add_paper(data["a2"], 0.0, reason="not_filled", r=None)
    stats = {g["chat_id"]: g for g in an.group_stats()}
    p = stats[-100]["paper"]
    assert p["trades"] == 2 and p["not_filled"] == 1 and p["wins"] == 1 and p["losses"] == 1
    assert p["win_rate"] == pytest.approx(0.5) and p["profit_factor"] == pytest.approx(2.5)
    assert p["avg_r"] == pytest.approx(0.5) and p["net_pnl"] == pytest.approx(6.0)
    assert "WR 50%" in an.fmt_paper(p)
    add_paper(data["b1"], 3.0)
    pb = {g["chat_id"]: g for g in an.group_stats()}[-200]["paper"]
    assert pb["profit_factor"] is None and pb["profit_factor_infinite"] is True
    assert "PF ∞" in an.fmt_paper(pb)


def test_analyze_pair_agreement_and_levels(data):
    res = an.analyze_pair("btc", since=NOW - timedelta(days=7))
    assert res["pair"] == "BTCUSDT" and res["total"] == 5 and res["usable"] == 4
    g = {x["chat_id"]: x for x in res["groups"]}
    assert g[-100]["long"] == 2 and g[-100]["invalid"] == 1
    assert g[-100]["avg_sl_pct"] == pytest.approx(1.0) and g[-100]["avg_rr_tp1"] == pytest.approx(2.0)
    assert g[-200]["short"] == 1 and g[-200]["long"] == 1
    assert res["conflicts"] >= 1 and res["agreements"] >= 1
    assert res["has_paper"] is False


def test_analyze_pair_only_selected_groups(data):
    res = an.analyze_pair("BTCUSDT", chat_ids=[-200], since=NOW - timedelta(days=7))
    assert [x["chat_id"] for x in res["groups"]] == [-200]
    assert res["agreements"] == 0 and res["conflicts"] == 0


def test_resolve_period_and_groups(data):
    now = datetime(2026, 12, 8, 3, 0, tzinfo=timezone.utc)       # 10:00 WIB, Tuesday
    since, until, label = an.resolve_period("hari ini", now=now)
    assert since == datetime(2026, 12, 7, 17, 0, tzinfo=timezone.utc) and until is None and label == "hari ini"
    since, _, _ = an.resolve_period("minggu ini", now=now)
    assert since == datetime(2026, 12, 6, 17, 0, tzinfo=timezone.utc)                # Monday 00:00 WIB
    since, until, _ = an.resolve_period("kemarin", now=now)
    assert until - since == timedelta(days=1)
    since, _, label = an.resolve_period("7 hari", now=now)
    assert since == now - timedelta(days=7) and label == "7 hari terakhir"
    assert an.resolve_period("24 jam", now=now)[0] == now - timedelta(hours=24)
    assert an.resolve_period("semua", now=now)[:2] == (None, None)
    since, until, _ = an.resolve_period(date_from="2026-12-01", date_to="01/12/2026", now=now)
    assert until - since == timedelta(days=1)
    assert an.find_group_ids("alpha") == [-100]
    assert an.find_group_ids("-200") == [-200]
    assert an.find_group_ids("tidakada") == []
    assert an.to_wib("2026-12-08T03:00:00+00:00") == "08/12 10:00"


# ----------------------------------------------------------------------------- commands


def ctx():
    from starlight_agent.config import get_settings
    return CommandContext(user=system_user(), settings=get_settings())


async def call(name, **params):
    cmd = get_registry().get(name)
    return await run_handler(cmd, ctx(), cmd.params_model.model_validate(params))


def test_commands_registered():
    reg = get_registry()
    for name, module in [("signals.list", "core"), ("signals.detail", "core"), ("signals.analyze", "core"),
                         ("signals.stats", "core"), ("signals.reparse", "signals")]:
        cmd = reg.get(name)
        assert cmd is not None and cmd.module == module and not cmd.destructive
        assert 2 <= len(cmd.examples) <= 4 and cmd.keywords


async def test_cmd_list_filters(data):
    r = await call("signals.list", period="7 hari")
    assert r.data["total"] == 5 and "Sinyal" in r.text and "bukan saran" in r.text
    r = await call("signals.list", period="7 hari", group="beta", status="duplikat")
    assert r.data["total"] == 1 and r.data["signals"][0]["status"] == "duplicate"
    r = await call("signals.list", period="semua", pair="eth")
    assert r.data["total"] == 1 and "ETHUSDT" in r.text
    r = await call("signals.list", period="hari ini", group="tidakada")
    assert "tidak ditemukan" in r.text
    r = await call("signals.list", status="aneh")
    assert "tidak dikenal" in r.text


async def test_cmd_detail(data):
    r = await call("signals.detail", id=data["b1"])
    assert f"#{data['b1']}" in r.text and "SHORT" in r.text and "Paper trade: belum ada" in r.text
    add_paper(data["a1"], 5.0)
    r = await call("signals.detail", id=data["a1"])
    assert "Paper #" in r.text and "+5.00" in r.text
    r = await call("signals.detail", id=99999)
    assert "tidak ditemukan" in r.text


async def test_cmd_analyze_and_stats(data):
    r = await call("signals.analyze", pair="BTC", groups="Alpha, Beta", period="7 hari")
    assert "Analisis sinyal BTCUSDT" in r.text and "Alpha Signals" in r.text and "Beta Crypto" in r.text
    assert "berlawanan" in r.text and "bukan saran" in r.text
    assert "Belum ada hasil paper" in r.text
    r = await call("signals.analyze", pair="DOGE")
    assert "Belum ada sinyal" in r.text
    r = await call("signals.analyze", pair="BTC", groups=["nonexistent"])
    assert "tidak ditemukan" in r.text
    add_paper(data["a1"], 5.0)
    r = await call("signals.stats", period="semua")
    assert "Alpha Signals" in r.text and "WR 100%" in r.text and "lintas grup" in r.text
    assert {g["chat_id"] for g in r.data["groups"]} == {-100, -200}
    import json
    json.dumps(r.data)                                            # JSON-serialisable


async def test_cmd_stats_empty():
    r = await call("signals.stats")
    assert "Belum ada sinyal" in r.text


async def test_cmd_reparse_and_dispatch_permissions():
    from starlight_agent.orchestrator.dispatch import enqueue_command
    owner = get_or_provision_user(111)
    out = enqueue_command(owner, "signals.reparse", {"id": 1})
    assert out.status == "queued"
    assert query_one("SELECT module FROM tasks WHERE id=?", (out.task_id,))["module"] == "signals"
    r = await call("signals.reparse", id=12345)
    assert "tidak ditemukan" in r.text
