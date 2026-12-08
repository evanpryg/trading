"""Bot worker (routing, outbox delivery, sender) and worker configuration checks - all offline."""
import sqlite3
import sys
import types
from datetime import datetime, timedelta, timezone

import pytest

from starlight_agent.config import get_settings
from starlight_agent.core.notify import notify
from starlight_agent.db import query_one
from starlight_agent.modules.telegram import bot_worker
from starlight_agent.modules.telegram.bot_worker import (TelegramBotWorker, TelethonSender, route_callback,
                                                         route_message)
from starlight_agent.modules.telegram.client import (bot_configured, session_has_auth_key, session_path,
                                                     user_configured)
from starlight_agent.modules.telegram.outbox import build_buttons, deliver_pending
from starlight_agent.modules.telegram.user_worker import TelegramUserWorker


class FakeSend:
    def __init__(self, fail_for=(), exc=RuntimeError("boom")):
        self.sent: list[tuple[int, str, object]] = []
        self.fail_for = set(fail_for)
        self.exc = exc

    async def __call__(self, chat_id, text, buttons):
        if chat_id in self.fail_for:
            raise self.exc
        self.sent.append((chat_id, text, buttons))


def row(nid):
    return query_one("SELECT * FROM notifications WHERE id=?", (nid,))


# ---------------------------------------------------------------- outbox

async def test_outbox_owner_broadcast_and_direct_chat_with_buttons():
    b = [[{"text": "Ya", "data": "confirm:123456"}, {"text": "Batal", "data": "reject:123456"}]]
    n1 = notify("laporan harian")                      # chat_id NULL -> all owners
    n2 = notify("balasan", chat_id=777, buttons=b)
    send = FakeSend()
    stats = await deliver_pending(send, (111, 222))
    assert stats["sent"] == 2
    assert [(c, t) for c, t, _ in send.sent] == [(111, "laporan harian"), (222, "laporan harian"), (777, "balasan")]
    assert send.sent[2][2] == b
    assert row(n1)["status"] == "sent" and row(n1)["sent_at"] and row(n2)["status"] == "sent"
    assert (await deliver_pending(send, (111, 222)))["sent"] == 0   # nothing left


async def test_outbox_retries_without_duplicates_then_fails():
    nid = notify("penting")
    send = FakeSend(fail_for={222})
    now = datetime.now(timezone.utc)
    await deliver_pending(send, (111, 222), now=now)
    r = row(nid)
    assert r["status"] == "pending" and r["attempts"] == 1 and "boom" in r["error"] and r["next_attempt_at"]
    assert [c for c, _, _ in send.sent] == [111]
    # not due yet -> untouched
    await deliver_pending(send, (111, 222), now=now)
    assert row(nid)["attempts"] == 1
    for i in range(1, 6):
        await deliver_pending(send, (111, 222), now=now + timedelta(hours=i))
    r = row(nid)
    assert r["status"] == "failed" and r["attempts"] == 5
    assert [c for c, _, _ in send.sent] == [111]             # owner 111 never got a duplicate
    # recovery path: the failing owner is fixed -> a new message reaches both
    n2 = notify("lagi")
    send.fail_for.clear()
    await deliver_pending(send, (111, 222), now=now + timedelta(hours=10))
    assert row(n2)["status"] == "sent"


async def test_outbox_connection_errors_do_not_burn_attempts():
    nid = notify("x", chat_id=5)
    send = FakeSend(fail_for={5}, exc=ConnectionError("offline"))
    stats = await deliver_pending(send, (111,))
    assert stats["postponed"] == 1
    r = row(nid)
    assert r["attempts"] == 0 and r["status"] == "pending" and r["next_attempt_at"]


async def test_outbox_no_owner_ids_fails_broadcast():
    nid = notify("x")
    await deliver_pending(FakeSend(), ())
    assert row(nid)["status"] == "failed"


def test_build_buttons():
    rows = build_buttons([[{"text": "OK", "data": "confirm:1"}], [{"text": "Docs", "url": "https://example.com"}],
                          [{"text": "too long", "data": "x" * 80}]])
    assert len(rows) == 2
    d0, d1 = rows[0][0].to_dict(), rows[1][0].to_dict()
    assert d0["type"]["data"] == b"confirm:1" and d1["type"]["url"] == "https://example.com"
    assert build_buttons(None) is None and build_buttons([]) is None


# ---------------------------------------------------------------- sender

class FloodWaitError(Exception):
    def __init__(self, seconds):
        super().__init__(f"wait {seconds}")
        self.seconds = seconds


class EntityBoundsInvalidError(Exception):
    pass


class FakeTgClient:
    def __init__(self, errors=()):
        self.errors = list(errors)
        self.calls = []

    async def send_message(self, chat_id, text, buttons=None, parse_mode=None, link_preview=True):
        self.calls.append((chat_id, text, buttons, parse_mode))
        if self.errors:
            raise self.errors.pop(0)


async def test_sender_floodwait_markdown_and_split():
    slept = []

    async def fake_sleep(s):
        slept.append(s)

    c = FakeTgClient(errors=[FloodWaitError(3)])
    s = TelethonSender(c, sleep=fake_sleep)
    await s.send(111, "Balas *YA 123*", [[{"text": "Ya", "data": "confirm:123"}]])
    assert slept == [4] and len(c.calls) == 2
    assert c.calls[-1][1] == "Balas **YA 123**" and c.calls[-1][3] == "md" and c.calls[-1][2]
    # bad markdown entities -> plain-text resend
    c = FakeTgClient(errors=[EntityBoundsInvalidError()])
    await TelethonSender(c, sleep=fake_sleep).send(111, "a *b* c")
    assert c.calls[-1][1] == "a *b* c" and c.calls[-1][3] is None
    # long FloodWait is raised to the outbox (postponed there)
    c = FakeTgClient(errors=[FloodWaitError(3600)])
    with pytest.raises(FloodWaitError):
        await TelethonSender(c, sleep=fake_sleep).send(111, "x")
    # long text split; buttons only on the last part
    c = FakeTgClient()
    await TelethonSender(c, sleep=fake_sleep).send(1, "baris\n" * 1500, [[{"text": "OK", "data": "x"}]])
    assert len(c.calls) == 3 and c.calls[0][2] is None and c.calls[-1][2]


# ---------------------------------------------------------------- routing to the orchestrator

@pytest.fixture
def fake_handler(monkeypatch):
    mod = types.ModuleType("starlight_agent.orchestrator.handler")
    mod.calls = []

    async def handle_incoming(telegram_user_id, chat_id, text, username=None, display_name=None):
        mod.calls.append(("msg", telegram_user_id, chat_id, text, username, display_name))
        return f"echo:{text}"

    async def handle_callback(telegram_user_id, chat_id, data):
        mod.calls.append(("cb", telegram_user_id, chat_id, data))
        return "ok"

    mod.handle_incoming, mod.handle_callback = handle_incoming, handle_callback
    monkeypatch.setitem(sys.modules, "starlight_agent.orchestrator.handler", mod)
    return mod


async def test_route_message_filters(fake_handler):
    base = dict(sender_id=111, chat_id=111, text="scan spam", is_private=True, is_bot=False, is_self=False)
    assert await route_message(**base, username="me", display_name="Me") == "echo:scan spam"
    assert fake_handler.calls[-1] == ("msg", 111, 111, "scan spam", "me", "Me")
    assert await route_message(**{**base, "is_private": False}) is None
    assert await route_message(**{**base, "is_bot": True}) is None
    assert await route_message(**{**base, "is_self": True}) is None
    assert await route_message(**{**base, "text": "   "}) is None
    assert len(fake_handler.calls) == 1
    assert await route_callback(sender_id=111, chat_id=111, data=b"confirm:123456", is_private=True) == "ok"
    assert fake_handler.calls[-1] == ("cb", 111, 111, "confirm:123456")
    assert await route_callback(sender_id=111, chat_id=-5, data=b"x", is_private=False) is None


class FakeEvent:
    def __init__(self, sender, text="halo", out=False, is_private=True, chat_id=111):
        self._sender, self.raw_text, self.out, self.is_private, self.chat_id = sender, text, out, is_private, chat_id
        self.sender_id = getattr(sender, "id", None)

    async def get_sender(self):
        return self._sender


async def test_bot_worker_event_handler(fake_handler, monkeypatch):
    w = TelegramBotWorker()
    w.bot_id = 999
    replies = []

    async def fake_reply(chat_id, text):
        replies.append((chat_id, text))

    monkeypatch.setattr(w, "_reply", fake_reply)
    owner = types.SimpleNamespace(id=111, bot=False, username="me", first_name="Pak", last_name="Bos")
    await w._on_message(FakeEvent(owner, "status"))
    assert replies == [(111, "echo:status")]
    assert fake_handler.calls[-1] == ("msg", 111, 111, "status", "me", "Pak Bos")
    other_bot = types.SimpleNamespace(id=555, bot=True, username="spam_bot")
    await w._on_message(FakeEvent(other_bot, "hi", chat_id=555))
    await w._on_message(FakeEvent(owner, "group msg", is_private=False, chat_id=-100))
    await w._on_message(FakeEvent(owner, "mine", out=True))
    assert len(replies) == 1 and len(fake_handler.calls) == 1


async def test_bot_worker_deliver_once_uses_sender():
    w = TelegramBotWorker()
    c = FakeTgClient()
    w.sender = TelethonSender(c)
    notify("halo pemilik")
    stats = await w.deliver_once()
    assert stats["sent"] == 1 and c.calls[0][0] == 111       # owner id from conftest
    assert w.info["outbox"]["sent"] == 1


# ---------------------------------------------------------------- configuration

def test_bot_configured_reasons(monkeypatch):
    assert "TELEGRAM_API_ID" in bot_configured()
    monkeypatch.setenv("TELEGRAM_API_ID", "12345")
    monkeypatch.setenv("TELEGRAM_API_HASH", "abcdef0123456789")
    get_settings.cache_clear()
    assert "TELEGRAM_BOT_TOKEN" in bot_configured()
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:ABCdef")
    get_settings.cache_clear()
    assert bot_configured() is None
    assert TelegramBotWorker().configured() is None
    assert TelegramBotWorker.consumes_tasks is False


def test_user_configured_needs_authorised_session(monkeypatch):
    monkeypatch.setenv("TELEGRAM_API_ID", "12345")
    monkeypatch.setenv("TELEGRAM_API_HASH", "abcdef0123456789")
    get_settings.cache_clear()
    reason = TelegramUserWorker().configured()
    assert reason and "telegram-login" in reason
    path = session_path("user")
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE sessions (dc_id INTEGER PRIMARY KEY, server_address TEXT, port INTEGER, "
                 "auth_key BLOB, takeout_id INTEGER)")
    conn.execute("INSERT INTO sessions VALUES (2, '1.2.3.4', 443, NULL, NULL)")
    conn.commit()
    assert not session_has_auth_key(path)
    conn.execute("UPDATE sessions SET auth_key=?", (b"k" * 256,))
    conn.commit()
    conn.close()
    assert session_has_auth_key(path)
    assert user_configured() is None
    assert str(path).endswith("telegram\\user.session") or str(path).endswith("telegram/user.session")


def test_bot_worker_module_constants():
    assert bot_worker.HANDLER_MODULE == "starlight_agent.orchestrator.handler"
    assert TelegramBotWorker.name == "telegram_bot" and TelegramUserWorker.name == "telegram_user"
