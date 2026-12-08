from datetime import datetime, timedelta, timezone

import pytest

from starlight_agent.core.settings_store import set_setting
from starlight_agent.db import execute, loads, query, query_one, to_iso, utcnow
from starlight_agent.modules.signals import engine
from starlight_agent.modules.signals.models import split_errors

T0 = datetime(2026, 12, 8, 3, 0, tzinfo=timezone.utc)
NOW = T0 + timedelta(hours=1)

SIG_LONG = "BTCUSDT LONG\nEntry: 92500\nSL: 92000\nTP1: 93000\nTP2: 93500"
SIG_LONG_B = "BUY BTC/USDT\nEntry Zone: 92400-92600\nStop Loss: 91900\nTake Profit: 93000 / 93500"
SIG_SHORT = "BTCUSDT SHORT\nEntry: 92800\nSL: 93300\nTP: 92000 / 91500"


def add_group(chat_id, title, enabled=1, parse=1):
    execute("INSERT INTO monitored_groups(chat_id, title, enabled, parse_signals, added_at) VALUES (?,?,?,?,?)",
            (chat_id, title, enabled, parse, utcnow()))


def add_msg(chat_id, message_id, text, at, *, is_deleted=0):
    execute("INSERT INTO telegram_messages(chat_id, message_id, sender_id, sender_name, date, text, is_deleted, "
            "created_at) VALUES (?,?,?,?,?,?,?,?)", (chat_id, message_id, 5, "admin", to_iso(at), text, is_deleted,
                                                       utcnow()))


def sig_row(chat_id, message_id):
    return query_one("SELECT * FROM trading_signals WHERE source_chat_id=? AND message_id=?", (chat_id, message_id))


@pytest.fixture
def groups():
    add_group(-100, "Alpha Signals")
    add_group(-200, "Beta Crypto")
    add_group(-300, "Gamma VIP")


async def run(now=NOW):
    return await engine.process_pending(100, now=now)


async def test_valid_signal_stored_and_message_marked(groups):
    add_msg(-100, 1, SIG_LONG, T0)
    stats = await run()
    assert stats["signals"] == 1
    r = sig_row(-100, 1)
    assert r["status"] == "valid" and r["parser"] == "regex" and r["pair"] == "BTCUSDT"
    assert loads(r["take_profits_json"]) == [93000, 93500]
    assert r["source_title"] == "Alpha Signals"
    assert r["confidence"] == pytest.approx(0.9)
    assert r["expires_at"] == to_iso(T0 + timedelta(hours=24))
    m = query_one("SELECT signal_checked, has_signal FROM telegram_messages WHERE chat_id=-100 AND message_id=1")
    assert m["signal_checked"] == 1 and m["has_signal"] == 1
    _, notes = split_errors(loads(r["validation_errors"], []))
    assert any("snapshot" in n for n in notes)       # price check skipped without market data


async def test_only_enabled_parse_groups_processed(groups):
    add_group(-400, "Disabled", enabled=0)
    add_group(-500, "NoParse", parse=0)
    add_msg(-400, 1, SIG_LONG, T0)
    add_msg(-500, 1, SIG_LONG, T0)
    add_msg(-999, 1, SIG_LONG, T0)                  # not monitored at all
    await run()
    assert query_one("SELECT COUNT(*) n FROM trading_signals")["n"] == 0
    assert query_one("SELECT COUNT(*) n FROM telegram_messages WHERE signal_checked=0")["n"] == 3


async def test_update_and_chatter_do_not_create_signals(groups):
    add_msg(-100, 1, "TP1 hit ✅", T0)
    add_msg(-100, 2, "BTC naik terus nih", T0)
    stats = await run()
    assert stats == {"processed": 2, "signals": 0, "updates": 1, "errors": 0}
    assert query_one("SELECT COUNT(*) n FROM trading_signals")["n"] == 0
    assert query_one("SELECT COUNT(*) n FROM telegram_messages WHERE signal_checked=1 AND has_signal=0")["n"] == 2


async def test_cross_group_duplicate_within_window(groups):
    add_msg(-100, 1, SIG_LONG, T0)
    add_msg(-200, 7, SIG_LONG_B, T0 + timedelta(minutes=10))   # entry mid 92500 -> same fingerprint mid
    add_msg(-300, 9, SIG_LONG, T0 + timedelta(minutes=20))
    await run()
    a, b, c = sig_row(-100, 1), sig_row(-200, 7), sig_row(-300, 9)
    assert a["status"] == "valid"
    assert b["status"] == "duplicate" and b["duplicate_of"] == a["id"]
    assert c["status"] == "duplicate" and c["duplicate_of"] == a["id"]


async def test_near_entry_duplicate_and_window_end(groups):
    add_msg(-100, 1, SIG_LONG, T0)
    # entry within 0.3 % but different SL/TP -> still duplicate
    add_msg(-200, 1, "BTCUSDT LONG\nEntry: 92700\nSL: 91000\nTP: 95000", T0 + timedelta(minutes=30))
    # same call > 120 min after every earlier copy (also the duplicate repost) -> new valid signal
    add_msg(-300, 1, SIG_LONG, T0 + timedelta(minutes=160))
    await run(now=T0 + timedelta(hours=3))
    assert sig_row(-200, 1)["status"] == "duplicate"
    assert sig_row(-300, 1)["status"] == "valid"


async def test_conflicting_signals_are_linked(groups):
    add_msg(-100, 1, SIG_LONG, T0)
    add_msg(-200, 1, SIG_SHORT, T0 + timedelta(minutes=30))
    add_msg(-300, 1, SIG_SHORT.replace("92800", "92900"), T0 + timedelta(minutes=600))  # outside 240 min window
    await run(now=T0 + timedelta(hours=11))
    a, b, c = sig_row(-100, 1), sig_row(-200, 1), sig_row(-300, 1)
    assert a["status"] == "valid"                       # older keeps its status
    assert b["status"] == "conflicting"
    assert loads(b["conflicts_with"]) == [a["id"]]
    assert loads(a["conflicts_with"]) == [b["id"]]
    assert c["status"] == "valid" and c["conflicts_with"] is None


async def test_conflict_window_setting_respected(groups):
    set_setting("signals.conflict_window_minutes", 10)
    add_msg(-100, 1, SIG_LONG, T0)
    add_msg(-200, 1, SIG_SHORT, T0 + timedelta(minutes=30))
    await run()
    assert sig_row(-200, 1)["status"] == "valid"


async def test_expiry_with_time_control(groups):
    add_msg(-100, 1, SIG_LONG, T0)
    add_msg(-200, 1, "ETHUSDT LONG\nEntry: 3500\nSL: 3450\nTP: 3600", T0)
    await run()
    eth = sig_row(-200, 1)
    execute("INSERT INTO paper_trades(signal_id, symbol, direction, fee_bps, slippage_bps, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?)", (eth["id"], "ETHUSDT", "long", 5.5, 3, utcnow(), utcnow()))
    assert engine.expire_signals(now=T0 + timedelta(hours=23)) == 0
    assert engine.expire_signals(now=T0 + timedelta(hours=25)) == 1
    assert sig_row(-100, 1)["status"] == "expired"
    assert sig_row(-200, 1)["status"] == "valid"       # has a paper trade -> not expired
    set_setting("schedule.signal_expiry_hours", 1)
    add_msg(-300, 1, SIG_SHORT, T0 + timedelta(hours=30))
    await run(now=T0 + timedelta(hours=30, minutes=30))
    assert engine.expire_signals(now=T0 + timedelta(hours=31, minutes=1)) == 1


async def test_old_signal_processed_late_is_expired_immediately(groups):
    add_msg(-100, 1, SIG_LONG, T0)
    await run(now=T0 + timedelta(hours=48))
    assert sig_row(-100, 1)["status"] == "expired"


async def test_edited_message_updates_same_row(groups):
    add_msg(-100, 1, SIG_LONG, T0)
    await run()
    first = sig_row(-100, 1)
    execute("UPDATE telegram_messages SET text=?, edit_date=?, signal_checked=0 WHERE chat_id=-100 AND message_id=1",
            (SIG_LONG.replace("SL: 92000", "SL: 91800"), to_iso(T0 + timedelta(minutes=5))))
    await run()
    rows = query("SELECT * FROM trading_signals")
    assert len(rows) == 1
    assert rows[0]["id"] == first["id"] and rows[0]["stop_loss"] == 91800
    assert rows[0]["status"] == "valid"            # not a duplicate of itself
    # edit into a non-signal -> keep row, mark invalid
    execute("UPDATE telegram_messages SET text='maaf salah kirim', edit_date=?, signal_checked=0 "
            "WHERE chat_id=-100 AND message_id=1", (to_iso(T0 + timedelta(minutes=9)),))
    await run()
    r = sig_row(-100, 1)
    assert r["status"] == "invalid" and "source_edited" in r["validation_errors"]


async def test_edit_after_paper_trade_keeps_levels(groups):
    add_msg(-100, 1, SIG_LONG, T0)
    await run()
    execute("UPDATE trading_signals SET status='active' WHERE source_chat_id=-100")
    execute("UPDATE telegram_messages SET text=?, edit_date=?, signal_checked=0",
            (SIG_LONG.replace("92000", "91000"), to_iso(T0 + timedelta(minutes=3))))
    await run()
    r = sig_row(-100, 1)
    assert r["status"] == "active" and r["stop_loss"] == 92000
    assert "diedit setelah paper trade" in r["validation_errors"]


async def test_deleted_source_keeps_signal_with_note(groups):
    add_msg(-100, 1, SIG_LONG, T0)
    await run()
    execute("UPDATE telegram_messages SET is_deleted=1, deleted_at=? WHERE chat_id=-100", (utcnow(),))
    assert engine.sweep_deleted_sources() == 1
    assert engine.sweep_deleted_sources() == 0
    r = sig_row(-100, 1)
    assert r["status"] == "valid"
    _, notes = split_errors(loads(r["validation_errors"]))
    assert engine.NOTE_SOURCE_DELETED in notes
    # a deleted message delivered unchecked is handled too
    add_msg(-200, 2, SIG_SHORT, T0, is_deleted=1)
    stats = await run()
    assert stats["processed"] == 1 and sig_row(-200, 2) is None


async def test_invalid_signal_gets_errors(groups):
    add_msg(-100, 1, "BTCUSDT LONG\nEntry: 92500\nSL: 93000\nTP: 93500", T0)   # SL above entry for LONG
    await run()
    r = sig_row(-100, 1)
    errors, _ = split_errors(loads(r["validation_errors"]))
    assert r["status"] == "invalid" and any(e.startswith("sl_side") for e in errors)


async def test_price_sanity_against_snapshot(groups):
    execute("INSERT INTO market_snapshots(source, category, symbol, ts, last_price) VALUES "
            "('bybit','linear','BTCUSDT',?,?)", (to_iso(T0 - timedelta(minutes=5)), 50000.0))
    add_msg(-100, 1, SIG_LONG, T0)
    await run()
    r = sig_row(-100, 1)
    assert r["status"] == "invalid" and "price:" in r["validation_errors"]


async def test_market_entry_uses_snapshot(groups):
    execute("INSERT INTO market_snapshots(source, category, symbol, ts, last_price) VALUES "
            "('bybit','linear','ETHUSDT',?,?)", (to_iso(T0 - timedelta(minutes=1)), 3500.0))
    add_msg(-100, 1, "SHORT ETHUSDT\nEntry: market\nSL: 3600\nTP: 3400", T0)
    add_msg(-200, 1, "SHORT SOLUSDT\nEntry: CMP\nSL: 190\nTP: 170", T0)   # no snapshot -> invalid
    await run()
    eth, sol = sig_row(-100, 1), sig_row(-200, 1)
    assert eth["status"] == "valid" and eth["entry_low"] == 3500
    assert sol["status"] == "invalid" and "entry:" in sol["validation_errors"]


async def test_min_confidence_setting(groups):
    set_setting("signals.min_confidence", 0.95)
    add_msg(-100, 1, SIG_LONG, T0)
    await run()
    assert "confidence:" in sig_row(-100, 1)["validation_errors"]


async def test_concurrent_edit_is_not_marked_checked(groups):
    add_msg(-100, 1, SIG_LONG, T0)
    stale = dict(query_one("SELECT * FROM telegram_messages WHERE chat_id=-100"))
    execute("UPDATE telegram_messages SET text=?, edit_date=? WHERE chat_id=-100",
            (SIG_SHORT, to_iso(T0 + timedelta(minutes=1))))
    await engine.process_message(stale, now=NOW)
    assert query_one("SELECT signal_checked FROM telegram_messages WHERE chat_id=-100")["signal_checked"] == 0
    await run()
    assert sig_row(-100, 1)["direction"] == "short"


async def test_reparse_signal(groups):
    add_msg(-100, 1, SIG_LONG, T0)
    await run()
    sid = sig_row(-100, 1)["id"]
    execute("UPDATE trading_signals SET status='invalid', validation_errors='[\"x\"]' WHERE id=?", (sid,))
    res = await engine.reparse_signal(sid, now=NOW)
    assert res["status"] == "valid" and res["signal_id"] == sid
    assert await engine.reparse_signal(9999) is None


async def test_worker_tick_processes_batch(groups):
    from starlight_agent.modules.signals.worker import SignalsWorker
    add_msg(-100, 1, SIG_LONG, datetime.now(timezone.utc))
    w = SignalsWorker()
    await w.setup()
    assert w.ai is None                              # AI disabled in tests
    await w.tick()
    assert sig_row(-100, 1)["status"] == "valid"
    assert w.info["totals"]["signals"] == 1
