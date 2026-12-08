"""Dashboard (Phase 6): auth, CSRF, every page API on empty + seeded DB, mutations + audit, worker."""
from __future__ import annotations

import asyncio
import dataclasses
import socket
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel

from starlight_agent.config import get_settings
from starlight_agent.core import tasks as taskq
from starlight_agent.core.permissions import get_or_provision_user
from starlight_agent.core.settings_store import get_setting, module_enabled
from starlight_agent.dashboard import queries as q
from starlight_agent.dashboard.app import create_app
from starlight_agent.dashboard.auth import Authenticator
from starlight_agent.dashboard.worker import DashboardWorker
from starlight_agent.db import dumps, execute, query, query_one, to_iso, utcnow
from starlight_agent.orchestrator import registry as regmod
from starlight_agent.orchestrator.registry import CommandRegistry, CommandResult, NoParams

TOKEN = "test-dashboard-token-0123456789"
BASE = "http://127.0.0.1:8765"
GET_ENDPOINTS = ["/api/overview", "/api/communication", "/api/signals", "/api/research", "/api/system", "/api/session"]


def _settings(**kw):
    return dataclasses.replace(get_settings(), dashboard_token=TOKEN, **kw)


def _client() -> TestClient:
    return TestClient(create_app(_settings()), base_url=BASE)


def _login(c: TestClient) -> str:
    r = c.post("/api/login", json={"token": TOKEN})
    assert r.status_code == 200, r.text
    return r.json()["csrf"]


@pytest.fixture
def client():
    c = _client()
    csrf = _login(c)
    c.headers.update({"X-Starlight-CSRF": csrf})
    return c


@pytest.fixture
def anon():
    return _client()


def _iso(dt: datetime) -> str:
    return to_iso(dt)


NOW = datetime.now(timezone.utc)


# ------------------------------------------------------------------ fake command registry

class DeleteParams(BaseModel):
    chat_ids: list[int]


def _fake_registry(with_delete: bool = True) -> CommandRegistry:
    reg = CommandRegistry()
    if with_delete:
        @reg.command("telegram.delete_chats", module="telegram_user", permission="telegram.delete",
                     summary="Hapus chat", params=DeleteParams, destructive=True,
                     confirm_text=lambda p: f"Hapus {len(p.chat_ids)} chat Telegram")
        def _delete(ctx, p):  # pragma: no cover - never executed in these tests
            return CommandResult(text="ok")

    @reg.command("system.status", module="core", permission="system.read", summary="Status sistem")
    def _status(ctx, p: NoParams):  # pragma: no cover
        return CommandResult(text="ok")
    return reg


# ------------------------------------------------------------------ seed data

def seed_all() -> dict:
    now = utcnow()
    # workers
    execute("INSERT INTO workers(name, pid, status, started_at, heartbeat_at, restarts, info_json) VALUES "
            "('core', 100, 'running', ?, ?, 0, '{\"state\":\"ok\"}')", (now, now))
    execute("INSERT INTO workers(name, pid, status, started_at, heartbeat_at, restarts, info_json, last_error) VALUES "
            "('market', 101, 'running', ?, ?, 2, ?, 'ConnectError: token=abcdefghijkl')",
            (now, now, dumps({"state": "unreachable", "error": "TLS name mismatch"})))
    execute("INSERT INTO workers(name, pid, status, started_at, heartbeat_at, restarts, info_json) VALUES "
            "('telegram_bot', 102, 'running', ?, ?, 0, '{\"state\":\"ok\",\"username\":\"starlight_bot\"}')",
            (now, _iso(NOW - timedelta(minutes=5))))
    execute("INSERT INTO system_settings(key, value_json, updated_at) VALUES ('system.stats', ?, ?)",
            (dumps({"cpu_pct": 12.5, "ram_pct": 71, "disk": {"percent": 55.0}, "battery_pct": 80, "plugged": True,
                    "ts": now}), now))
    execute("INSERT INTO system_settings(key, value_json, updated_at) VALUES ('robot.status', ?, ?)",
            (dumps({"state": "running", "orders_today": 4, "ts": now}), now))
    execute("INSERT INTO activity_logs(ts, level, module, action, message) VALUES (?,?,?,?,?)",
            (now, "error", "market", "fetch", "api.bybit.com unreachable"))
    # telegram
    execute("INSERT INTO telegram_chats(chat_id, type, title, spam_score, spam_reasons, last_message_at, updated_at) "
            "VALUES (-1001, 'supergroup', 'Crypto Sinyal VIP', 0, NULL, ?, ?)", (now, now))
    execute("INSERT INTO telegram_chats(chat_id, type, title, spam_score, spam_reasons, last_message_at, updated_at) "
            "VALUES (-1002, 'group', 'Grup Belum Dipantau', 0, NULL, ?, ?)", (now, now))
    execute("INSERT INTO telegram_chats(chat_id, type, title, spam_score, spam_reasons, last_message_at, updated_at) "
            "VALUES (5001, 'user', 'Promo Murah', 0.92, ?, ?, ?)", (dumps(["link berulang", "kontak baru"]), now, now))
    execute("INSERT INTO telegram_chats(chat_id, type, title, last_message_at, updated_at) "
            "VALUES (5002, 'user', 'Teman Lama', ?, ?)", (_iso(NOW - timedelta(days=200)), now))
    execute("INSERT INTO monitored_groups(chat_id, title, enabled, parse_signals, added_by, added_at) "
            "VALUES (-1001, 'Crypto Sinyal VIP', 1, 1, 'test', ?)", (now,))
    execute("UPDATE telegram_chats SET is_monitored=1 WHERE chat_id=-1001")
    for i in range(5):
        execute("INSERT INTO telegram_messages(chat_id, message_id, sender_name, date, text, has_signal, created_at, "
                "edit_date, is_deleted) VALUES (-1001, ?, 'Admin', ?, 'BTC long', ?, ?, ?, ?)",
                (i + 1, _iso(NOW - timedelta(hours=i * 30)), 1 if i < 2 else 0, now,
                 now if i == 1 else None, 1 if i == 4 else 0))
    # signals: #1 valid, #2 duplicate of #1, #3 conflicting with #1
    sig = ("INSERT INTO trading_signals(source_chat_id, source_title, message_id, received_at, pair, direction, entry_low, "
           "entry_high, stop_loss, take_profits_json, leverage, confidence, status, validation_errors, parser, raw_text, "
           "fingerprint, duplicate_of, conflicts_with, created_at, updated_at) VALUES "
           "(-1001, 'Crypto Sinyal VIP', ?, ?, ?, ?, 100, 101, 95, '[105,110]', 10, 0.9, ?, ?, 'regex', ?, ?, ?, ?, ?, ?)")
    execute(sig, (1, _iso(NOW - timedelta(hours=2)), "BTCUSDT", "long", "valid", None, "BTC LONG 100-101 SL 95",
                  "fp1", None, None, now, now))
    execute(sig, (2, _iso(NOW - timedelta(hours=1)), "BTCUSDT", "long", "duplicate", None, "BTC LONG again", "fp1",
                  1, None, now, now))
    execute(sig, (3, _iso(NOW - timedelta(days=3)), "ETHUSDT", "short", "invalid", dumps(["stop loss di atas entry"]),
                  "ETH SHORT <script>alert(1)</script>", "fp3", None, dumps([1]), now, now))
    # market
    for sym, price in (("BTCUSDT", 97000.5), ("ETHUSDT", 3500.25)):
        execute("INSERT INTO market_snapshots(source, category, symbol, ts, last_price, price_change_24h_pct, "
                "open_interest, funding_rate, trend) VALUES ('bybit','linear',?,?,?,?,?,?, 'up')",
                (sym, now, price, -1.25, 1.5e9, 0.0001))
    base_ms = int(NOW.timestamp() * 1000) - 48 * 3600 * 1000
    for i in range(48):
        execute("INSERT INTO market_klines(source, symbol, interval, open_time_ms, open, high, low, close) "
                "VALUES ('bybit','BTCUSDT','60',?,?,?,?,?)", (base_ms + i * 3600_000, 96000 + i, 96100 + i, 95900 + i,
                                                             96000 + i * 10))
    # paper: 3 closed (+30, -10, +20) on signal 1 / group -1001, 1 open
    pt = ("INSERT INTO paper_trades(signal_id, source_chat_id, symbol, direction, status, fill_price, qty, notional, "
          "fee_bps, slippage_bps, unrealized_pnl, created_at, opened_at, closed_at, updated_at, mode) VALUES "
          "(?, -1001, ?, ?, ?, 100, 1, 100, 5.5, 3, ?, ?, ?, ?, ?, 'live_sim')")
    pnls = [30.0, -10.0, 20.0]
    for k, pnl in enumerate(pnls):
        cur = execute(pt, (1, "BTCUSDT", "long", "closed", 0, now, now, now, now))
        execute("INSERT INTO paper_trade_results(paper_trade_id, exit_price, exit_reason, gross_pnl, fees, net_pnl, "
                "r_multiple, duration_sec, closed_at) VALUES (?, 110, ?, ?, 0.1, ?, 1.0, 3600, ?)",
                (cur.lastrowid, "tp" if pnl > 0 else "sl", pnl, pnl, _iso(NOW - timedelta(hours=10 - k))))
    execute(pt, (None, "ETHUSDT", "short", "open", -4.5, now, now, None, now))
    # a backtest trade must be ignored by the live statistics
    cur = execute(pt.replace("'live_sim'", "'backtest'"), (None, "BTCUSDT", "long", "closed", 0, now, now, now, now))
    execute("INSERT INTO paper_trade_results(paper_trade_id, exit_reason, gross_pnl, fees, net_pnl, closed_at) "
            "VALUES (?, 'tp', 999, 0, 999, ?)", (cur.lastrowid, now))
    return {}


# ------------------------------------------------------------------ auth

def test_api_requires_session(anon):
    for path in GET_ENDPOINTS + ["/api/signals/1", "/api/logs?file=x.log"]:
        assert anon.get(path).status_code == 401, path
    for path, body in [("/api/modules/market", {"enabled": False}), ("/api/settings", {"key": "paper.auto_open", "value": False}),
                       ("/api/chats/delete-request", {"chat_ids": [1]}), ("/api/confirmations/123456/confirm", {}),
                       ("/api/commands", {"command": "system.status"}), ("/api/logout", {})]:
        assert anon.post(path, json=body).status_code == 401, path
    r = anon.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_login_wrong_token_rejected_and_audited(anon):
    r = anon.post("/api/login", json={"token": "wrong-token-wrong-token"})
    assert r.status_code == 401
    assert "sl_session" not in anon.cookies
    assert anon.get("/api/overview").status_code == 401
    row = query_one("SELECT * FROM audit_logs WHERE action='dashboard.login' ORDER BY id DESC LIMIT 1")
    assert row["outcome"] == "failure" and row["actor"] == "dashboard"
    assert TOKEN not in (row["details_json"] or "")


def test_login_sets_httponly_strict_cookie(anon):
    r = anon.post("/api/login", json={"token": TOKEN})
    assert r.status_code == 200 and len(r.json()["csrf"]) >= 32
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie and "max-age=43200" in cookie
    assert anon.get("/api/overview").status_code == 200
    assert anon.get("/", follow_redirects=False).status_code == 200


def test_login_form_post_fallback(anon):
    r = anon.post("/api/login", content="token=" + TOKEN, headers={"content-type": "application/x-www-form-urlencoded"},
                  follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert anon.get("/api/overview").status_code == 200


def test_login_rate_limited(anon):
    codes = [anon.post("/api/login", json={"token": "nope-nope-nope-nope"}).status_code for _ in range(6)]
    assert codes[:5] == [401] * 5 and codes[5] == 429
    # even the right token is refused while limited
    assert anon.post("/api/login", json={"token": TOKEN}).status_code == 429
    assert query_one("SELECT COUNT(*) FROM audit_logs WHERE action='dashboard.login' AND outcome='denied'")[0] >= 1


def test_tampered_or_expired_session_rejected():
    auth = Authenticator(TOKEN, ttl_sec=60)
    cookie, sess = auth.issue(now=1_000_000)
    assert auth.verify(cookie, now=1_000_010) == sess
    assert auth.verify(cookie, now=1_000_061) is None                      # expired
    sid, iss, exp, sig = cookie.split(".")
    assert auth.verify(f"{sid}.{iss}.{int(exp) + 999}.{sig}", now=1_000_010) is None   # forged expiry
    assert Authenticator("another-token-0123456789").verify(cookie, now=1_000_010) is None
    auth.revoke(sess)
    assert auth.verify(cookie, now=1_000_010) is None
    with pytest.raises(ValueError):
        Authenticator("short")


def test_csrf_and_origin_required_on_mutations(client):
    good = client.headers["X-Starlight-CSRF"]
    del client.headers["X-Starlight-CSRF"]
    assert client.post("/api/modules/market", json={"enabled": False}).status_code == 403
    assert client.post("/api/modules/market", json={"enabled": False},
                       headers={"X-Starlight-CSRF": "x" * 40}).status_code == 403
    assert module_enabled("market")
    assert client.post("/api/modules/market", json={"enabled": False},
                       headers={"X-Starlight-CSRF": good, "Origin": "http://evil.example"}).status_code == 403
    assert module_enabled("market")
    r = client.post("/api/modules/market", json={"enabled": False}, headers={"X-Starlight-CSRF": good, "Origin": BASE})
    assert r.status_code == 200 and not module_enabled("market")
    assert query_one("SELECT COUNT(*) FROM audit_logs WHERE action='dashboard.csrf' AND outcome='denied'")[0] == 3


def test_foreign_host_header_refused(client):
    r = client.get("/api/overview", headers={"Host": "evil.example:8765"})
    assert r.status_code == 400


def test_security_headers(client, anon):
    for c, path in ((anon, "/login"), (client, "/"), (client, "/api/overview"), (anon, "/static/app.js")):
        r = c.get(path)
        assert r.status_code == 200, path
        csp = r.headers["content-security-policy"]
        assert "default-src 'self'" in csp and "frame-ancestors 'none'" in csp and "unsafe-inline" not in csp
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["referrer-policy"] == "no-referrer"
    assert client.get("/api/overview").headers["cache-control"] == "no-store"


def test_static_pages_have_no_inline_script_or_external_resources(anon):
    for path in ("/login", "/static/index.html"):
        html = anon.get(path).text
        assert "<script>" not in html and "onclick=" not in html and "style=" not in html
        assert "http://" not in html.replace("http://www.w3.org", "") and "https://" not in html
    js = anon.get("/static/app.js").text
    assert "innerHTML" not in js and "eval(" not in js and "https://" not in js


def test_logout_revokes_session(client):
    assert client.post("/api/logout").status_code == 200
    assert client.get("/api/overview").status_code == 401


# ------------------------------------------------------------------ pages: empty DB

def test_every_page_api_on_empty_db(client):
    regmod._REGISTRY = CommandRegistry()        # no command modules at all
    for path in GET_ENDPOINTS:
        r = client.get(path)
        assert r.status_code == 200, (path, r.text)
    ov = client.get("/api/overview").json()
    assert ov["stats"] == {"available": False, "updated_at": None}
    assert ov["robot"] == {"available": False}
    assert ov["whatsapp"]["implemented"] is False
    assert {w["name"] for w in ov["workers"]} >= {"core", "dashboard", "telegram_bot"}
    comm = client.get("/api/communication").json()
    assert comm["delete_available"] is False and len(comm["per_day"]) == 14
    res = client.get("/api/research").json()
    assert res["simulation"] is True and res["paper"]["stats"]["trades_closed"] == 0
    assert res["paper"]["stats"]["win_rate"] is None and res["paper"]["stats"]["profit_factor"] is None
    sysd = client.get("/api/system").json()
    assert sysd["commands"] == [] and len(sysd["settings"]) == len(q.DEFAULTS)
    assert client.get("/api/signals/1").status_code == 404


# ------------------------------------------------------------------ pages: seeded DB

def test_every_page_api_with_seeded_rows(client):
    seed_all()
    regmod._REGISTRY = _fake_registry()
    ov = client.get("/api/overview").json()
    market = next(w for w in ov["workers"] if w["name"] == "market")
    assert market["health"] == "warn" and market["state"] == "unreachable" and market["restarts"] == 2
    assert "abcdefghijkl" not in (market["last_error"] or "")             # redacted
    bot = next(w for w in ov["workers"] if w["name"] == "telegram_bot")
    assert bot["health"] == "error"                                          # heartbeat 5 min old
    assert ov["stats"]["available"] and ov["stats"]["cpu"] == 12.5 and ov["stats"]["disk"] == 55.0
    assert ov["stats"]["plugged"] is True
    assert ov["robot"]["state"] == "running" and ov["robot"]["fields"]["orders_today"] == 4
    assert ov["errors_24h"] == 1 and ov["signals_today"] >= 0

    comm = client.get("/api/communication").json()
    assert comm["delete_available"] is True
    assert sum(p["count"] for p in comm["per_day"]) == 5
    assert comm["stats"]["edited"] == 1 and comm["stats"]["deleted"] == 1 and comm["stats"]["with_signal"] == 2
    assert [g["chat_id"] for g in comm["groups"]] == [-1001]
    assert [c["chat_id"] for c in comm["picker"]] == [-1002]
    assert [s["chat_id"] for s in comm["spam"]["rows"]] == [5001]
    assert comm["spam"]["rows"][0]["spam_reasons"] == ["link berulang", "kontak baru"]
    assert 5002 in [c["chat_id"] for c in comm["inactive"]["rows"]]
    assert -1001 not in [c["chat_id"] for c in comm["inactive"]["rows"]]

    sig = client.get("/api/signals").json()
    assert sig["total"] == 3 and sig["status_counts"]["valid"] == 1 and sig["all_count"] == 3
    assert sig["rows"][0]["id"] == 2                                        # newest first
    assert client.get("/api/signals", params={"status": "invalid"}).json()["total"] == 1
    filtered = client.get("/api/signals", params={"status": "invalid"}).json()
    assert filtered["status_counts"]["valid"] == 1                          # tab counts ignore the status filter
    assert client.get("/api/signals", params={"pair": "eth"}).json()["total"] == 1
    assert client.get("/api/signals", params={"group": -1001}).json()["total"] == 3
    today = datetime.now(q.WIB).strftime("%Y-%m-%d")
    assert client.get("/api/signals", params={"date_from": today}).json()["total"] <= 2
    assert client.get("/api/signals", params={"date_to": "2000-01-01"}).json()["total"] == 0
    assert client.get("/api/signals", params={"status": "bogus"}).status_code == 422
    assert client.get("/api/signals", params={"date_from": "08-12-2026"}).status_code == 422

    d1 = client.get("/api/signals/1").json()
    assert [x["id"] for x in d1["duplicates"]] == [2]
    assert len(d1["paper_trades"]) == 3 and d1["take_profits"] == [105, 110]
    d3 = client.get("/api/signals/3").json()
    assert d3["validation_errors"] == ["stop loss di atas entry"] and [c["id"] for c in d3["conflicts"]] == [1]
    assert d3["raw_text"].startswith("ETH SHORT <script>")                  # raw; the UI inserts it as text only
    assert d3["source_message"]["is_deleted"] == 0
    d2 = client.get("/api/signals/2").json()
    assert d2["duplicate_of_signal"]["id"] == 1 and d2["source_message"]["edit_date"]

    res = client.get("/api/research").json()
    st = res["paper"]["stats"]
    start = get_settings().paper_start_balance
    assert st["trades_closed"] == 3 and st["net_pnl"] == 40.0 and st["equity"] == start + 40
    assert st["wins"] == 2 and st["losses"] == 1 and abs(st["win_rate"] - 2 / 3) < 1e-9
    assert st["profit_factor"] == 5.0 and st["max_drawdown"] == 10.0
    assert st["open_positions"] == 1 and st["unrealized_pnl"] == -4.5
    assert [p["equity"] for p in st["curve"]] == [start, start + 30, start + 20, start + 40]
    assert res["paper"]["by_group"][0]["label"] == "Crypto Sinyal VIP"
    assert res["paper"]["by_type"][0]["label"] == "Long"
    cards = {c["symbol"]: c for c in res["market"]["cards"]}
    assert cards["BTCUSDT"]["last_price"] == 97000.5 and len(cards["BTCUSDT"]["klines_60m"]) == 48
    assert cards["SOLUSDT"]["has_data"] is False
    assert res["market"]["worker"]["state"] == "unreachable"

    sysd = client.get("/api/system").json()
    assert {c["name"] for c in sysd["commands"]} == {"telegram.delete_chats", "system.status"}
    assert any(m["name"] == "dashboard" and m["critical"] for m in sysd["modules"])
    assert any(e["module"] == "market" for e in sysd["errors"])
    sched = [s for s in sysd["settings"] if s["group"] == "Jadwal"]
    assert {s["key"] for s in sched} == {k for k in q.DEFAULTS if k.startswith("schedule.")}


# ------------------------------------------------------------------ mutations

def test_module_toggle_writes_audit_and_guards_critical(client):
    r = client.post("/api/modules/paper", json={"enabled": False})
    assert r.status_code == 200 and not module_enabled("paper")
    row = query_one("SELECT * FROM audit_logs WHERE action='module.disable' ORDER BY id DESC LIMIT 1")
    assert row["actor"] == "dashboard" and row["target"] == "paper" and row["outcome"] == "success"
    assert query_one("SELECT updated_by FROM modules WHERE name='paper'")["updated_by"] == "dashboard"
    # critical modules need an explicit confirm flag
    assert client.post("/api/modules/core", json={"enabled": False}).status_code == 409
    assert module_enabled("core")
    assert client.post("/api/modules/core", json={"enabled": False, "confirm": True}).status_code == 200
    assert not module_enabled("core")
    assert client.post("/api/modules/nope", json={"enabled": True}).status_code == 404


def test_settings_editor_type_checks(client):
    bad = [
        ({"key": "unknown.key", "value": 1}, 422),
        ({"key": "telegram.inactive_days", "value": "30"}, 422),      # string for int
        ({"key": "telegram.inactive_days", "value": True}, 422),      # bool is not an int
        ({"key": "telegram.inactive_days", "value": 1.5}, 422),
        ({"key": "telegram.inactive_days", "value": 0}, 422),         # below bound
        ({"key": "paper.auto_open", "value": 1}, 422),                # int for bool
        ({"key": "telegram.spam_threshold", "value": "0.5"}, 422),
        ({"key": "telegram.spam_threshold", "value": 1.5}, 422),
        ({"key": "schedule.backup_hour_local", "value": 24}, 422),
    ]
    for body, code in bad:
        assert client.post("/api/settings", json=body).status_code == code, body
    assert query_one("SELECT COUNT(*) FROM system_settings WHERE key NOT LIKE 'quota.%'")[0] == 0
    assert client.post("/api/settings", json={"key": "telegram.inactive_days", "value": 30}).status_code == 200
    assert get_setting("telegram.inactive_days") == 30
    assert client.post("/api/settings", json={"key": "telegram.spam_threshold", "value": 1}).json()["value"] == 1.0
    assert client.post("/api/settings", json={"key": "paper.auto_open", "value": False}).status_code == 200
    assert get_setting("paper.auto_open") is False
    rows = query("SELECT * FROM audit_logs WHERE action='settings.update' AND outcome='success'")
    assert len(rows) == 3 and all(r["actor"] == "dashboard" for r in rows)
    assert query_one("SELECT COUNT(*) FROM audit_logs WHERE action='settings.update' AND outcome='denied'")[0] == 1


def test_delete_chat_flow_requires_second_confirmation(client):
    seed_all()
    regmod._REGISTRY = _fake_registry()
    r = client.post("/api/chats/delete-request", json={"chat_ids": [5001, 5002, 5001]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "awaiting_confirmation" and body["token"] and body["chat_ids"] == [5001, 5002]
    assert body["confirmation"]["summary"] == "Hapus 2 chat Telegram"
    task = query_one("SELECT * FROM tasks WHERE id=?", (body["task_id"],))
    assert task["status"] == "awaiting_confirmation" and task["kind"] == "telegram.delete_chats"
    assert taskq.claim_next("telegram_user", "w") is None                  # nothing runnable yet
    comm = client.get("/api/communication").json()
    assert [c["token"] for c in comm["pending_confirmations"]] == [body["token"]]
    assert query_one("SELECT COUNT(*) FROM audit_logs WHERE action='telegram.delete_chats' AND outcome='requested'")[0] == 1

    ok = client.post(f"/api/confirmations/{body['token']}/confirm")
    assert ok.status_code == 200
    claimed = taskq.claim_next("telegram_user", "w")
    assert claimed and claimed.id == body["task_id"] and claimed.payload == {"chat_ids": [5001, 5002]}
    assert client.post(f"/api/confirmations/{body['token']}/confirm").status_code == 409   # single use
    assert query_one("SELECT outcome FROM audit_logs WHERE action='confirmation.confirm' ORDER BY id LIMIT 1")["outcome"] == "success"


def test_delete_chat_request_can_be_rejected(client):
    regmod._REGISTRY = _fake_registry()
    body = client.post("/api/chats/delete-request", json={"chat_ids": [7]}).json()
    assert client.post(f"/api/confirmations/{body['token']}/reject").status_code == 200
    assert query_one("SELECT status FROM tasks WHERE id=?", (body["task_id"],))["status"] == "cancelled"
    assert taskq.claim_next("telegram_user", "w") is None
    assert client.post("/api/confirmations/abc/confirm").status_code == 404


def test_delete_chat_disabled_when_command_missing(client):
    regmod._REGISTRY = _fake_registry(with_delete=False)
    r = client.post("/api/chats/delete-request", json={"chat_ids": [5001]})
    assert r.status_code == 409
    assert query_one("SELECT COUNT(*) FROM tasks")[0] == 0
    assert client.get("/api/communication").json()["delete_available"] is False


def test_commands_endpoint(client):
    regmod._REGISTRY = _fake_registry()
    r = client.post("/api/commands", json={"command": "system.status"})
    assert r.status_code == 200 and r.json()["status"] == "queued"
    assert query_one("SELECT status, module FROM tasks WHERE id=?", (r.json()["task_id"],))["module"] == "core"
    assert client.post("/api/commands", json={"command": "nope.cmd"}).status_code == 422
    destructive = client.post("/api/commands", json={"command": "telegram.delete_chats", "params": {"chat_ids": [1]}})
    assert destructive.json()["status"] == "awaiting_confirmation"


def test_monitored_groups_add_and_toggle(client):
    seed_all()
    assert client.post("/api/groups", json={"chat_id": 999}).status_code == 404
    assert client.post("/api/groups", json={"chat_id": -1001}).status_code == 409
    assert client.post("/api/groups", json={"chat_id": -1002}).status_code == 200
    row = query_one("SELECT * FROM monitored_groups WHERE chat_id=-1002")
    assert row["enabled"] == 1 and row["parse_signals"] == 1 and row["added_by"] == "dashboard"
    assert query_one("SELECT is_monitored FROM telegram_chats WHERE chat_id=-1002")["is_monitored"] == 1
    assert client.post("/api/groups/-1002", json={"parse_signals": False}).status_code == 200
    assert client.post("/api/groups/-1002", json={"enabled": False}).status_code == 200
    row = query_one("SELECT * FROM monitored_groups WHERE chat_id=-1002")
    assert row["enabled"] == 0 and row["parse_signals"] == 0
    assert query_one("SELECT is_monitored FROM telegram_chats WHERE chat_id=-1002")["is_monitored"] == 0
    assert client.post("/api/groups/-1002", json={}).status_code == 422
    assert query_one("SELECT COUNT(*) FROM audit_logs WHERE action LIKE 'telegram.monitor_%' AND outcome='success'")[0] == 3


def test_user_role_changes_protect_last_owner(client):
    owner = get_or_provision_user(111, "owner", "Owner")
    assert client.post(f"/api/users/{owner.id}", json={"role": "admin"}).status_code == 409
    assert client.post(f"/api/users/{owner.id}", json={"is_active": False}).status_code == 409
    assert client.post(f"/api/users/{owner.id}", json={"role": "god"}).status_code == 422
    execute("INSERT INTO users(telegram_user_id, username, role, created_at) VALUES (222, 'two', 'viewer', ?)", (utcnow(),))
    uid = query_one("SELECT id FROM users WHERE telegram_user_id=222")["id"]
    assert client.post(f"/api/users/{uid}", json={"role": "owner"}).status_code == 200
    assert client.post(f"/api/users/{owner.id}", json={"role": "admin"}).status_code == 200
    assert query_one("SELECT role FROM users WHERE id=?", (owner.id,))["role"] == "admin"
    assert client.post(f"/api/users/{uid}", json={"is_active": False}).status_code == 409   # now the last owner
    assert client.post("/api/users/9999", json={"role": "viewer"}).status_code == 404
    access = client.get("/api/system").json()["access"]
    assert access["active_owners"] == 1 and "*" in access["role_permissions"]["owner"]


def test_log_tail_redacts_and_blocks_traversal(client):
    log_dir = get_settings().log_dir
    log_dir.mkdir(parents=True, exist_ok=True)
    lines = [f"line {i}" for i in range(250)] + ["boot token=supersecretvalue123", "bot 123456789:" + "A" * 35]
    (log_dir / "core.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (log_dir.parent / "secret.log").write_text("nope", encoding="utf-8")
    r = client.get("/api/logs", params={"file": "core.log"})
    assert r.status_code == 200
    out = r.json()["lines"]
    assert len(out) == 200 and out[0] == "line 52"
    assert "supersecretvalue123" not in "\n".join(out) and "A" * 35 not in "\n".join(out)
    for bad in ("../secret.log", "..\\secret.log", "core.txt", "nope.log"):
        assert client.get("/api/logs", params={"file": bad}).status_code == 404, bad
    assert [f["name"] for f in client.get("/api/system").json()["log_files"]] == ["core.log"]


def test_paper_stats_pure_drawdown():
    closed = [{"net_pnl": v, "closed_at": f"t{i}", "exit_reason": "tp"} for i, v in enumerate([50, -20, -40, 10, 0])]
    closed.append({"net_pnl": 0, "closed_at": "t9", "exit_reason": "not_filled"})
    st = q.paper_stats(1000.0, closed)
    assert st["equity"] == 1000.0 and st["max_drawdown"] == 60.0
    assert abs(st["max_drawdown_pct"] - 60 / 1050 * 100) < 0.01
    assert st["wins"] == 2 and st["losses"] == 2 and st["win_rate"] == 0.5
    assert st["profit_factor"] == 1.0 and st["trades_decided"] == 5


# ------------------------------------------------------------------ worker

def test_worker_refuses_without_token():
    assert DashboardWorker(dataclasses.replace(get_settings(), dashboard_token="")).configured()
    assert "pendek" in DashboardWorker(dataclasses.replace(get_settings(), dashboard_token="x" * 15)).configured()
    assert DashboardWorker(_settings()).configured() is None
    with pytest.raises(ValueError):
        create_app(dataclasses.replace(get_settings(), dashboard_token=""))


def test_worker_host_is_always_loopback():
    w = DashboardWorker(_settings(dashboard_host="0.0.0.0"))
    assert w.host == "127.0.0.1"
    cfg = w.build_config()
    assert cfg.host == "127.0.0.1"
    assert DashboardWorker.consumes_tasks is False and DashboardWorker.tick_interval == 0


async def test_worker_idles_when_not_configured(monkeypatch):
    w = DashboardWorker(dataclasses.replace(get_settings(), dashboard_token=""))
    monkeypatch.setattr(w, "_install_signals", lambda loop: None)
    task = asyncio.create_task(w.run())
    for _ in range(50):
        await asyncio.sleep(0.05)
        row = query_one("SELECT info_json FROM workers WHERE name='dashboard'")
        if row and "not_configured" in row["info_json"]:
            break
    assert "not_configured" in query_one("SELECT info_json FROM workers WHERE name='dashboard'")["info_json"]
    w.stop_event.set()
    assert await asyncio.wait_for(task, 10) == 0


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sk:
        sk.bind(("127.0.0.1", 0))
        return sk.getsockname()[1]


async def test_real_worker_serves_login_on_loopback(monkeypatch):
    port = _free_port()
    w = DashboardWorker(_settings(dashboard_port=port))
    monkeypatch.setattr(w, "_install_signals", lambda loop: None)      # keep pytest's own signal handlers
    task = asyncio.create_task(w.run())
    try:
        resp = None
        async with httpx.AsyncClient(timeout=2.0, trust_env=False) as hc:
            for _ in range(100):
                await asyncio.sleep(0.1)
                try:
                    resp = await hc.get(f"http://127.0.0.1:{port}/login")
                    break
                except httpx.TransportError:
                    continue
            assert resp is not None and resp.status_code == 200
            assert "Masuk ke dashboard" in resp.text
            assert "frame-ancestors 'none'" in resp.headers["content-security-policy"]
            assert (await hc.get(f"http://127.0.0.1:{port}/api/overview")).status_code == 401
        for _ in range(30):                     # the started flag is polled every 100 ms
            if w.info.get("url"):
                break
            await asyncio.sleep(0.1)
        assert w.info.get("state") == "ok" and w.info.get("url") == f"http://127.0.0.1:{port}"
        assert w.server.config.host == "127.0.0.1"
    finally:
        w.stop_event.set()
        code = await asyncio.wait_for(task, 15)
    assert code == 0
    assert query_one("SELECT status FROM workers WHERE name='dashboard'")["status"] == "stopped"


async def test_worker_survives_port_in_use(monkeypatch):
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    port = blocker.getsockname()[1]
    try:
        w = DashboardWorker(_settings(dashboard_port=port))
        monkeypatch.setattr(w, "_install_signals", lambda loop: None)
        task = asyncio.create_task(w.run())
        for _ in range(60):
            await asyncio.sleep(0.1)
            if w.info.get("state") == "error":
                break
        assert w.info.get("state") == "error" and not task.done()
        w.stop_event.set()
        assert await asyncio.wait_for(task, 15) == 0
    finally:
        blocker.close()
