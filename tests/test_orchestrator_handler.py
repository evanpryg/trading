"""handle_incoming / handle_callback (contract #1)."""
from __future__ import annotations

import re

import pytest

from starlight_agent.core import tasks as taskq
from starlight_agent.core.settings_store import set_setting
from starlight_agent.db import execute, loads, query, query_one, utcnow
from starlight_agent.orchestrator import handler, intent as intent_mod, registry
from starlight_agent.orchestrator.handler import handle_callback, handle_incoming
from starlight_agent.orchestrator.intent import AIIntentChoice

from test_orchestrator_intent import FakeAI, build_test_registry

OWNER = 111
CHAT = 111


@pytest.fixture(autouse=True)
def test_registry(monkeypatch):
    handler.reset_rate_limits()
    intent_mod.clear_cache()
    registry._REGISTRY = build_test_registry()
    monkeypatch.setattr(handler, "get_ai_client", lambda: None)
    yield registry._REGISTRY
    handler.reset_rate_limits()


def _viewer(tg_id: int = 333) -> None:
    execute("INSERT INTO users(telegram_user_id, username, display_name, role, created_at) VALUES (?,?,?,?,?)",
            (tg_id, "v", "Viewer", "viewer", utcnow()))


def _token(text: str) -> str:
    m = re.search(r"YA (\d{6})", text)
    assert m, text
    return m.group(1)


async def test_unknown_user_gets_id_and_denied_audit():
    reply = await handle_incoming(222, 222, "tampilkan sinyal hari ini", username="stranger")
    assert "222" in reply and "tidak diizinkan" in reply
    row = query_one("SELECT * FROM audit_logs WHERE actor='tg:222'")
    assert row["outcome"] == "denied"
    assert query("SELECT * FROM tasks") == []
    # flood protection: strangers get silence after a few attempts
    replies = [await handle_incoming(222, 222, "halo") for _ in range(5)]
    assert None in replies


async def test_help_lists_commands_grouped_with_examples():
    reply = await handle_incoming(OWNER, CHAT, "/help")
    assert "/signals.list" in reply and "Sinyal trading" in reply
    assert "contoh:" not in reply          # overview is compact; examples only per area
    assert "/telegram.cleanup_spam ⚠️" in reply
    reply = await handle_incoming(OWNER, CHAT, "bantuan sinyal")
    assert "/signals.list" in reply and "contoh:" in reply and "/telegram.spam_scan" not in reply
    _viewer()
    reply = await handle_incoming(333, 333, "/start")
    assert "/signals.list" in reply and "/telegram.cleanup_spam" not in reply


async def test_natural_language_command_is_queued():
    reply = await handle_incoming(OWNER, CHAT, "Starlight, tampilkan semua sinyal trading yang masuk hari ini.")
    assert reply.startswith("⏳")
    t = query_one("SELECT * FROM tasks")
    assert t["kind"] == "signals.list" and t["status"] == "queued" and t["module"] == "core"
    assert t["reply_chat_id"] == CHAT
    assert loads(t["payload_json"])["period"] == "today"
    act = query_one("SELECT * FROM activity_logs WHERE action='command'")
    assert act and loads(act["data_json"])["command"] == "signals.list"


async def test_destructive_requires_confirmation_then_ya_code():
    reply = await handle_incoming(OWNER, CHAT, "Starlight, bersihkan chat spam Telegram saya.")
    token = _token(reply)
    t = query_one("SELECT * FROM tasks")
    assert t["kind"] == "telegram.cleanup_spam" and t["status"] == "awaiting_confirmation"
    n = query_one("SELECT * FROM notifications WHERE chat_id=?", (CHAT,))
    buttons = loads(n["buttons_json"])
    assert buttons == [[{"text": "✅ Ya, jalankan", "data": f"confirm:{token}"},
                        {"text": "✖ Batal", "data": f"reject:{token}"}]]
    assert token in n["text"]
    assert taskq.claim_next("telegram_user", "w") is None
    reply = await handle_incoming(OWNER, CHAT, f"ya {token}")
    assert reply.startswith("✅")
    assert query_one("SELECT status FROM tasks WHERE id=?", (t["id"],))["status"] == "queued"
    # single use
    reply = await handle_incoming(OWNER, CHAT, f"YA {token}")
    assert reply.startswith("⚠️")


async def test_batal_and_confirm_keyword():
    reply = await handle_incoming(OWNER, CHAT, "hapus semua chat spam")
    token = _token(reply)
    reply = await handle_incoming(OWNER, CHAT, f"BATAL {token}")
    assert reply.startswith("✖")
    assert query_one("SELECT status FROM tasks")["status"] == "cancelled"
    reply = await handle_incoming(OWNER, CHAT, "/telegram.cleanup_spam")
    token2 = _token(reply)
    reply = await handle_incoming(OWNER, CHAT, f"confirm {token2}")
    assert reply.startswith("✅")


async def test_callbacks_confirm_reject_cmd_unknown():
    reply = await handle_incoming(OWNER, CHAT, "/telegram.cleanup_spam")
    token = _token(reply)
    assert (await handle_callback(OWNER, CHAT, f"reject:{token}")).startswith("✖")
    reply = await handle_incoming(OWNER, CHAT, "/telegram.cleanup_spam")
    token = _token(reply)
    assert (await handle_callback(OWNER, CHAT, f"confirm:{token}")).startswith("✅")
    reply = await handle_callback(OWNER, CHAT, "cmd:system.status")
    assert reply.startswith("⏳")
    assert query_one("SELECT * FROM tasks WHERE kind='system.status'")["status"] == "queued"
    reply = await handle_callback(OWNER, CHAT, "cmd:signals.list?pair=BTCUSDT&limit=3")
    t = query_one("SELECT * FROM tasks WHERE kind='signals.list'")
    assert loads(t["payload_json"])["pair"] == "BTCUSDT" and loads(t["payload_json"])["limit"] == 3
    assert "tidak dikenal" in await handle_callback(OWNER, CHAT, "cmd:nope.nothing")
    assert "tidak dikenal" in await handle_callback(OWNER, CHAT, "weird:data")
    assert "tidak diizinkan" in await handle_callback(222, 222, "cmd:system.status")


async def test_other_users_token_rejected():
    reply = await handle_incoming(OWNER, CHAT, "/telegram.cleanup_spam")
    token = _token(reply)
    _viewer(444)
    reply = await handle_callback(444, 444, f"confirm:{token}")
    assert "pengguna lain" in reply
    assert query_one("SELECT status FROM tasks")["status"] == "awaiting_confirmation"


async def test_permission_denied_for_viewer():
    _viewer()
    reply = await handle_incoming(333, 333, "bersihkan chat spam telegram")
    assert reply.startswith("⛔")
    assert query("SELECT * FROM tasks") == []
    reply = await handle_incoming(333, 333, "matikan modul market")
    assert reply.startswith("⛔")


async def test_invalid_params_explained():
    reply = await handle_incoming(OWNER, CHAT, "/system.module_disable modulngawur")
    assert reply.startswith("⚠️") and "tidak dikenal" in reply
    assert query("SELECT * FROM tasks") == []


async def test_rate_limit():
    set_setting("ratelimit.commands_per_minute", 2)
    handler.reset_rate_limits()
    r1 = await handle_incoming(OWNER, CHAT, "status sistem")
    r2 = await handle_incoming(OWNER, CHAT, "status sistem")
    r3 = await handle_incoming(OWNER, CHAT, "status sistem")
    assert r1.startswith("⏳") and r2.startswith("⏳")
    assert "Terlalu banyak" in r3
    assert len(query("SELECT * FROM tasks")) == 2


async def test_clarification_and_chitchat():
    assert "🤔" in await handle_incoming(OWNER, CHAT, "qwerty asdf zxcv")
    assert "Halo" in await handle_incoming(OWNER, CHAT, "halo")


async def test_long_private_text_is_truncated_in_activity_log():
    secret_tail = "RAHASIA" * 100
    await handle_incoming(OWNER, CHAT, "tampilkan sinyal hari ini " + secret_tail)
    for r in query("SELECT message FROM activity_logs"):
        assert len(r["message"]) <= 201


async def test_ai_path_through_handler(monkeypatch):
    ai = FakeAI(AIIntentChoice(command="system.status", params_json="{}", confidence=0.9, clarification=None))
    monkeypatch.setattr(handler, "get_ai_client", lambda: ai)
    reply = await handle_incoming(OWNER, CHAT, "gimana keadaan mesin kamu sekarang")
    assert reply.startswith("⏳") and ai.calls
    assert query_one("SELECT kind FROM tasks")["kind"] == "system.status"


async def test_internal_error_never_raises(monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("bug")

    monkeypatch.setattr(handler, "parse_intent", boom)
    reply = await handle_incoming(OWNER, CHAT, "tampilkan sinyal")
    assert reply.startswith("❌")
