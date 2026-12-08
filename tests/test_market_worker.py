"""Market worker + market commands against the temp DB with fake sources (no network)."""
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from starlight_agent.core.permissions import system_user
from starlight_agent.db import dumps, execute, query, query_one, to_iso, utcnow
from starlight_agent.modules.market import commands as mc
from starlight_agent.modules.market.service import latest_price, prune_klines, store_klines, store_snapshot
from starlight_agent.modules.market.sources import (BybitPublicSource, Kline, MarketDataSource, SourceApiError,
                                                    SourceUnreachable)
from starlight_agent.modules.market.worker import MarketWorker, watched_symbols
from starlight_agent.modules.market.util import now_ms
from starlight_agent.orchestrator.registry import CommandContext, NoParams, build_registry


class FakeSource(MarketDataSource):
    name = "fake"

    def __init__(self, bad=(), unreachable=False):
        self.calls = 0
        self.bad = set(bad)
        self.unreachable = unreachable

    async def get_ticker(self, symbol):
        self.calls += 1
        if self.unreachable:
            raise SourceUnreachable("ConnectError: hostname mismatch")
        if symbol in self.bad:
            raise SourceApiError("retCode 10001: symbol invalid", 10001)
        return {"symbol": symbol, "last_price": 100.0, "mark_price": 100.1, "index_price": 99.9,
                "price_change_24h_pct": 1.5, "high_24h": 105.0, "low_24h": 95.0, "volume_24h": 1e6,
                "turnover_24h": 1e8, "open_interest": 5e5, "funding_rate": 0.0001,
                "next_funding_at": utcnow()}

    async def get_klines(self, symbol, interval, start_ms, end_ms):
        self.calls += 1
        if self.unreachable:
            raise SourceUnreachable("ConnectError: hostname mismatch")
        if symbol in self.bad:
            raise SourceApiError("retCode 10001: symbol invalid", 10001)
        step = 60_000 if interval == "1" else 3_600_000
        last = end_ms // step * step
        return [Kline(t, 100, 101, 99, 100.5) for t in range(max(start_ms, last - 4 * step), last + 1, step)]


def ctx():
    from starlight_agent.config import get_settings
    return CommandContext(user=system_user(), settings=get_settings())


def add_signal(pair, status="valid", **kw):
    now = utcnow()
    d = dict(source_chat_id=-100, source_title="Grup A", message_id=kw.pop("message_id", 1), received_at=now,
             pair=pair, direction="long", entry_low=99, entry_high=101, stop_loss=90, take_profits_json="[110,120]",
             status=status, parser="regex", raw_text="x", fingerprint="fp", created_at=now, updated_at=now)
    d.update(kw)
    cur = execute(f"INSERT INTO trading_signals({','.join(d)}) VALUES ({','.join('?' * len(d))})", tuple(d.values()))
    return cur.lastrowid


async def test_tick_stores_snapshots_and_klines():
    add_signal("DOGEUSDT")
    w = MarketWorker(source=FakeSource())
    await w.tick()
    assert w.info["state"] == "ok"
    syms = {r["symbol"] for r in query("SELECT DISTINCT symbol FROM market_snapshots")}
    assert syms == {"BTCUSDT", "ETHUSDT", "SOLUSDT", "DOGEUSDT"}
    assert query_one("SELECT COUNT(*) AS n FROM market_klines WHERE interval='1' AND symbol='BTCUSDT'")["n"] == 5
    assert query_one("SELECT COUNT(*) AS n FROM market_klines WHERE interval='60'")["n"] > 0
    snap = query_one("SELECT * FROM market_snapshots WHERE symbol='BTCUSDT'")
    assert snap["last_price"] == 100.0 and snap["source"] == "fake" and snap["category"] == "linear"  # provider name
    await w.tick()   # incremental: upsert, no duplicates
    assert query_one("SELECT COUNT(*) AS n FROM market_klines WHERE interval='1' AND symbol='BTCUSDT'")["n"] >= 5


async def test_unreachable_backs_off_without_raising():
    src = FakeSource(unreachable=True)
    w = MarketWorker(source=src)
    await w.tick()                                    # must not raise
    assert w.info["state"] == "unreachable" and "hostname mismatch" in w.info["error"]
    assert w.failures == 1 and w.info["next_retry_in_sec"] == int(w.tick_interval)
    calls = src.calls
    await w.tick()                                    # still inside backoff window -> no request
    assert src.calls == calls
    w.next_try_mono = 0
    await w.tick()
    assert w.failures == 2 and w.info["next_retry_in_sec"] == int(w.tick_interval * 2)
    assert query_one("SELECT COUNT(*) AS n FROM activity_logs WHERE module='market' AND action='unreachable'")["n"] == 1
    # recovery
    src.unreachable = False
    w.next_try_mono = 0
    await w.tick()
    assert w.info["state"] == "ok" and w.failures == 0 and "error" not in w.info


async def test_real_bybit_client_tls_mismatch_is_unreachable():
    def handler(req):
        raise httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: Hostname mismatch",
                                 request=req)

    src = BybitPublicSource("https://api.bybit.com", transport=httpx.MockTransport(handler), min_interval=0)
    w = MarketWorker(source=src)
    await w.tick()
    assert w.info["state"] == "unreachable"
    await src.aclose()


async def test_bad_symbol_degrades_and_is_skipped():
    add_signal("FAKEUSDT")
    src = FakeSource(bad={"FAKEUSDT"})
    w = MarketWorker(source=src)
    await w.tick()
    assert w.info["state"] == "degraded" and "FAKEUSDT" in w.info["symbol_errors"]
    assert "FAKEUSDT" in w.bad_symbols
    w2_symbols = [s for s in watched_symbols(w.settings.market_symbols) if s not in w.bad_symbols]
    assert "FAKEUSDT" not in w2_symbols


def test_watched_symbols_caps_and_includes_paper():
    for i in range(40):
        add_signal(f"C{i}USDT", message_id=i + 10)
    add_signal("OLDUSDT", status="invalid", message_id=999)
    syms = watched_symbols(("BTCUSDT",))
    assert syms[0] == "BTCUSDT" and len(syms) == 31 and "OLDUSDT" not in syms


def test_prune_and_latest_price():
    now = datetime.now(timezone.utc)
    old = int((now - timedelta(days=8)).timestamp() * 1000)
    recent = now_ms() // 60_000 * 60_000 - 120_000
    store_klines("bybit", "BTCUSDT", "1", [Kline(old, 1, 1, 1, 1), Kline(recent, 2, 2, 2, 2)])
    assert prune_klines({"1": 7}) == 1
    p, ts = latest_price("BTCUSDT")
    assert p == 2
    store_snapshot({"symbol": "BTCUSDT", "last_price": 3.0})
    assert latest_price("BTCUSDT")[0] == 3.0
    assert latest_price("NONE")[0] is None


# ------------------------------------------------------------------ commands

def _set_worker(state, **info):
    execute("INSERT INTO workers(name, status, heartbeat_at, info_json) VALUES ('market','running',?,?) "
            "ON CONFLICT(name) DO UPDATE SET info_json=excluded.info_json",
            (utcnow(), dumps({"state": state, **info})))


async def test_market_price_fresh():
    store_snapshot({"symbol": "BTCUSDT", "last_price": 97000.5, "price_change_24h_pct": 2.11, "funding_rate": 0.0001,
                    "open_interest": 55000.2, "trend": "up"})
    _set_worker("ok")
    res = await mc.market_price(ctx(), mc.PriceParams(symbols="btc, xyz"))
    assert "BTCUSDT" in res.text and "97,000.50" in res.text and "+2.11%" in res.text
    assert "naik" in res.text and "+0.0100%" in res.text
    assert "XYZUSDT" in res.text and "Belum ada data" in res.text
    assert "tidak real-time" not in res.text
    assert res.data["missing"] == ["XYZUSDT"]


async def test_market_price_stale_unreachable_says_so_with_wib_time():
    old = datetime(2026, 12, 1, 3, 0, tzinfo=timezone.utc)            # 10:00 WIB
    store_snapshot({"symbol": "ETHUSDT", "last_price": 3500.0}, ts=to_iso(old))
    _set_worker("unreachable", error="ConnectError")
    res = await mc.market_price(ctx(), mc.PriceParams(symbol="eth"))
    assert "tidak real-time" in res.text and "tidak terjangkau" in res.text
    assert "01/12 10:00 WIB" in res.text


async def test_overview_and_status():
    for s in ("BTCUSDT", "ETHUSDT", "DOGEUSDT"):
        store_snapshot({"symbol": s, "last_price": 1.0, "trend": "sideways"})
    store_klines("bybit", "BTCUSDT", "1", [Kline(now_ms() // 60_000 * 60_000, 1, 1, 1, 1)])
    _set_worker("degraded", symbol_errors={"FAKEUSDT": "symbol invalid"})
    ov = await mc.market_overview(ctx(), NoParams())
    assert "SOLUSDT* belum ada data" in ov.text and "DOGEUSDT" in ov.text
    st = await mc.market_status(ctx(), NoParams())
    assert "degraded" in st.text and "FAKEUSDT" in st.text and "Kline 1m" in st.text


def test_commands_registered_with_examples():
    reg = build_registry(["starlight_agent.modules.market.commands"])
    for name in ("market.price", "market.overview", "market.status"):
        c = reg.get(name)
        assert c and c.module == "core" and c.permission == "market.read" and len(c.examples) >= 2 and c.keywords
        assert not c.destructive


async def test_worker_run_loop_survives_unreachable_and_stops_cleanly(monkeypatch):
    import asyncio

    from starlight_agent.workers.base import Worker

    monkeypatch.setattr(Worker, "_install_signals", lambda self, loop: None)
    w = MarketWorker(source=FakeSource(unreachable=True))
    task = asyncio.create_task(w.run())
    for _ in range(100):
        await asyncio.sleep(0.05)
        if w.info.get("state") == "unreachable":
            break
    w.stop_event.set()
    assert await asyncio.wait_for(task, 20) == 0
    row = query_one("SELECT status FROM workers WHERE name='market'")
    assert w.info["state"] == "unreachable" and row["status"] == "stopped"
