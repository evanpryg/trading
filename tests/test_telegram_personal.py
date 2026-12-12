"""Private-chat hygiene: deleted accounts and chats without any real message."""
from datetime import datetime, timedelta, timezone

import pytest

from starlight_agent.core import tasks as taskq
from starlight_agent.core.permissions import User as AppUser, get_or_provision_user
from starlight_agent.db import query, query_one
from starlight_agent.modules.telegram import chats as chatsmod
from starlight_agent.modules.telegram import personal as pm
from starlight_agent.orchestrator import registry
from starlight_agent.orchestrator.intent import keyword_match
from starlight_agent.orchestrator.registry import CommandContext, build_registry, run_handler

from test_telegram_pure import Dialog, Msg, User

NOW = datetime.now(timezone.utc)


class Svc:                      # "X joined Telegram"
    def __init__(self):
        self.action, self.message, self.date, self.out = object(), "", NOW, False


class Real(Msg):
    action = None


class Client:
    def __init__(self, dialogs, history):
        self.dialogs, self.history, self.calls = dialogs, history, []

    async def iter_dialogs(self, **kw):
        for d in self.dialogs:
            yield d

    async def iter_messages(self, entity, limit=None, **kw):
        self.calls.append(entity.id)
        for m in self.history.get(entity.id, [])[:limit]:
            yield m


def dialogs():
    return [
        Dialog(701, User(701, "", deleted=True), "", None),
        Dialog(702, User(702, "Andi", contact=True), "Andi", Svc()),
        Dialog(703, User(703, "Budi", contact=True), "Budi", Real("halo", NOW - timedelta(days=400))),
        Dialog(704, User(704, "Sinta"), "Sinta", None),
        Dialog(705, User(705, "Saya", is_self=True), "Saved Messages", None),
        Dialog(777000, User(777000, "Telegram"), "Telegram", Svc()),
        Dialog(706, User(706, "Bot", bot=True), "Some Bot", None),
        Dialog(707, User(707, "Rapat"), "Rapat", Svc()),
    ]


HISTORY = {702: [Svc()], 703: [Real("halo", NOW)], 704: [], 707: [Real("foto", NOW), Svc()]}


@pytest.fixture
def reg(monkeypatch):
    r = build_registry(["starlight_agent.modules.telegram.commands"])
    monkeypatch.setattr(registry, "_REGISTRY", r)
    return r


def ctx(user, resources=None, reply_chat_id=None):
    from starlight_agent.config import get_settings

    return CommandContext(user=user, settings=get_settings(), resources=resources or {}, reply_chat_id=reply_chat_id)


async def run(reg, name, params=None, user=None, **kw):
    cmd = reg.get(name)
    return await run_handler(cmd, ctx(user or get_or_provision_user(111), **kw),
                             cmd.params_model.model_validate(params or {}))


def test_classify():
    assert pm.classify(User(1, deleted=True), [Real("x", NOW)]) == "deleted_account"
    assert pm.classify(User(1), []) == "no_interaction"
    assert pm.classify(User(1), [Svc(), Svc()]) == "no_interaction"
    assert pm.classify(User(1), [Svc(), Real("sticker", NOW)]) == "interaction"
    assert pm.classify(User(1), [Svc()] * pm.HISTORY_PROBE) == "interaction"   # don't guess on long histories
    assert pm.is_excluded(User(1, is_self=True), 1) and pm.is_excluded(User(2), 777000)
    assert pm.is_excluded(User(3, bot=True), 3) and not pm.is_excluded(User(4), 4)


async def test_scan_classifies_and_skips_protected(reg):
    await chatsmod.sync_dialogs(Client(dialogs(), HISTORY), page_pause=0)
    client = Client(dialogs(), HISTORY)
    res = await pm.scan_personal(client, pause=0)
    assert [c["chat_id"] for c in res["deleted_account"]] == [701]
    assert sorted(c["chat_id"] for c in res["no_interaction"]) == [702, 704]
    assert res["counts"]["interaction"] == 2 and res["checked"] == 5
    assert 701 not in client.calls and 705 not in client.calls and 777000 not in client.calls
    st = {r["chat_id"]: r["personal_status"] for r in query("SELECT chat_id, personal_status FROM telegram_chats")}
    assert st[701] == "deleted_account" and st[703] == "interaction" and st.get(705) is None
    assert st.get(777000) is None and st.get(706) is None


async def test_cleanup_personal_needs_scan_then_confirmation(reg, monkeypatch):
    monkeypatch.setattr(pm, "TELEGRAM_SERVICE_ID", 777000)
    await chatsmod.sync_dialogs(Client(dialogs(), HISTORY), page_pause=0)
    first = await run(reg, "telegram.cleanup_personal")
    assert first.follow_up == {"command": "telegram.personal_scan", "params": {}}

    res = await run(reg, "telegram.personal_scan", resources={"client": Client(dialogs(), HISTORY)})
    assert "Akun terhapus: 1" in res.text and "bersihkan chat pribadi" in res.text

    out = await run(reg, "telegram.cleanup_personal", {"kind": "akun_terhapus"}, reply_chat_id=111)
    assert out.data["chat_ids"] == [701] and out.data["status"] == "awaiting_confirmation"
    assert out.buttons and out.buttons[0][0]["data"].startswith("confirm:")
    task = query_one("SELECT kind, status, payload_json FROM tasks WHERE id=?", (out.data["task_id"],))
    assert task["kind"] == "telegram.delete_chats" and task["status"] == "awaiting_confirmation"

    both = await run(reg, "telegram.cleanup_personal", {"exclude_ids": [702], "limit": 1})
    assert both.data["chat_ids"] == [701] and both.data["remaining"] == 1   # 704 left for the next batch

    viewer = AppUser(id=99, telegram_user_id=5, role="viewer")
    assert (await run(reg, "telegram.cleanup_personal", user=viewer)).data["status"] == "denied"


def test_personal_cleaning_phrases_no_longer_route_from_the_bot():
    """Cleaning commands are hidden from the bot (inbox is clean); the commands themselves still exist."""
    r = build_registry()
    assert r.get("telegram.personal_scan").hidden and r.get("telegram.cleanup_personal").hidden
    for text in ("pindai chat pribadi", "cari chat deleted account", "bersihkan chat pribadi",
                 "hapus chat deleted account"):
        intent, _ = keyword_match(text, r)
        assert intent.command not in ("telegram.personal_scan", "telegram.cleanup_personal"), (text, intent.command)
