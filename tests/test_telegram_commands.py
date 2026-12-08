"""Telegram module with the DB: dialog sync, monitored groups, message storage, search, commands."""
from datetime import datetime, timedelta, timezone

import pytest

from starlight_agent.core import tasks as taskq
from starlight_agent.core.permissions import get_or_provision_user, system_user
from starlight_agent.db import query, query_one, utcnow
from starlight_agent.modules.telegram import chats as chatsmod
from starlight_agent.modules.telegram import commands as tgc
from starlight_agent.modules.telegram import messages as msgs
from starlight_agent.modules.telegram.search import SearchQuery, search_messages
from starlight_agent.modules.telegram.user_worker import (handle_deleted, handle_edited_message,
                                                          handle_new_message, sync_due)
from starlight_agent.orchestrator import registry
from starlight_agent.orchestrator.registry import CommandContext, build_registry, run_handler

from test_telegram_pure import Channel, Chat, Dialog, Msg, User

NOW = datetime.now(timezone.utc)
SIG = -1001000001111
NEWS = -1001000002222


@pytest.fixture
def reg(monkeypatch):
    r = build_registry(["starlight_agent.modules.telegram.commands"])
    monkeypatch.setattr(registry, "_REGISTRY", r)
    return r


class FakeClient:
    def __init__(self, dialogs=(), fail_ids=(), history=()):
        self.dialogs = list(dialogs)
        self.deleted: list[int] = []
        self.fail_ids = set(fail_ids)
        self.history = list(history)

    async def iter_dialogs(self, **kw):
        for d in self.dialogs:
            yield d

    async def get_input_entity(self, chat_id):
        return ("peer", chat_id)

    async def delete_dialog(self, entity):
        cid = entity[1]
        if cid in self.fail_ids:
            raise RuntimeError("CHANNEL_PRIVATE")
        self.deleted.append(cid)

    async def iter_messages(self, chat_id, limit=None, wait_time=None):
        for m in self.history[:limit]:
            yield m


def dialogs():
    return [
        Dialog(SIG, Channel(1000001111, "Crypto Signals VIP", megagroup=True), "Crypto Signals VIP",
               Msg("LONG BTC 90000", NOW - timedelta(hours=1)), unread=5),
        Dialog(NEWS, Channel(1000002222, "Berita Pasar"), "Berita Pasar", Msg("update", NOW - timedelta(days=1))),
        Dialog(501, User(501, "Ibu", contact=True), "Ibu", Msg("sudah makan?", NOW - timedelta(hours=3), out=True)),
        Dialog(502, User(502, "Rina"), "Rina",
               Msg("Investasi modal kecil profit harian! bit.ly/cuan", NOW - timedelta(days=2)), unread=4),
        Dialog(503, User(503, "FreeBot", bot=True), "Free USDT Bot",
               Msg("Claim giveaway USDT now", NOW - timedelta(days=5)), unread=11),
        Dialog(-3333, Chat(3333, "Reuni SMA"), "Reuni SMA", Msg("halo", NOW - timedelta(days=200))),
    ]


def ctx(user=None, resources=None, reply_chat_id=None):
    from starlight_agent.config import get_settings

    return CommandContext(user=user or system_user(), settings=get_settings(), resources=resources or {},
                          reply_chat_id=reply_chat_id)


async def run(reg, name, params=None, **kw):
    cmd = reg.get(name)
    return await run_handler(cmd, ctx(**kw), cmd.params_model.model_validate(params or {}))


# ---------------------------------------------------------------- sync + categories

async def test_sync_dialogs_categorises_and_marks_gone():
    summary = await chatsmod.sync_dialogs(FakeClient(dialogs()), page_pause=0)
    assert summary["stored"] == 6 and not summary["truncated"]
    cats = {r["chat_id"]: r["category"] for r in query("SELECT chat_id, category FROM telegram_chats")}
    assert cats == {SIG: "group", NEWS: "channel", 501: "personal", 502: "spam_candidate",
                    503: "spam_candidate", -3333: "inactive"}
    row = chatsmod.chat_row(502)
    assert row["spam_score"] >= 0.6 and row["spam_reasons"] and row["first_seen_at"]
    s = chatsmod.chats_summary()
    assert s["total"] == 6 and s["by_category"]["spam_candidate"] == 2 and s["last_sync_at"]
    # 503 disappears from the account -> marked deleted on the next full sync
    await chatsmod.sync_dialogs(FakeClient(dialogs()[:5]), page_pause=0)
    assert chatsmod.chat_row(-3333)["is_deleted"] == 1
    assert chatsmod.chat_row(502)["is_deleted"] == 0


def test_sync_due():
    assert sync_due(None, 30)
    assert not sync_due(utcnow(), 30)
    assert sync_due((NOW - timedelta(minutes=31)).isoformat(), 30)


async def test_find_and_resolve_chat():
    await chatsmod.sync_dialogs(FakeClient(dialogs()), page_pause=0)
    assert chatsmod.find_chats("crypto signals")[0]["chat_id"] == SIG
    assert chatsmod.find_chats("crypto signal vip")[0]["chat_id"] == SIG   # fuzzy
    row, alts = chatsmod.resolve_chat("1000001111", types=chatsmod.GROUP_TYPES)   # bare id -> -100 prefixed
    assert row["chat_id"] == SIG and not alts
    row, _ = chatsmod.resolve_chat("501", types=chatsmod.GROUP_TYPES)        # private chat is not a group
    assert row is None
    row, _ = chatsmod.resolve_chat("Berita Pasar", types=chatsmod.GROUP_TYPES)
    assert row["chat_id"] == NEWS


# ---------------------------------------------------------------- monitor + message storage

async def test_monitor_add_remove_and_message_flow(reg):
    await chatsmod.sync_dialogs(FakeClient(dialogs()), page_pause=0)
    res = await run(reg, "telegram.monitor_add", {"chat": "crypto signals"})
    assert res.data["ok"] and res.data["chat_id"] == SIG
    g = query_one("SELECT * FROM monitored_groups WHERE chat_id=?", (SIG,))
    assert g["enabled"] == 1 and g["parse_signals"] == 1 and g["title"] == "Crypto Signals VIP"
    assert chatsmod.chat_row(SIG)["is_monitored"] == 1
    assert "sudah dipantau" in (await run(reg, "telegram.monitor_add", {"chat": str(SIG)})).text
    lst = await run(reg, "telegram.monitor_list")
    assert len(lst.data["groups"]) == 1

    # new message in monitored group -> stored, signal_checked=0
    m = Msg("LONG BTCUSDT entry 90000 sl 88000", NOW)
    m.id, m.sender_id, m.edit_date = 10, 900, None
    rid = await handle_new_message(SIG, m, User(900, "Trader", "Joe"))
    row = query_one("SELECT * FROM telegram_messages WHERE id=?", (rid,))
    assert row["signal_checked"] == 0 and row["sender_name"] == "Trader Joe" and row["text"].startswith("LONG")
    # unmonitored chat -> ignored
    other = Msg("hi", NOW)
    other.id, other.sender_id = 11, 1
    assert await handle_new_message(NEWS, other) is None
    # signals worker marks it checked; an edit with new text resets it, same row
    query("UPDATE telegram_messages SET signal_checked=1, has_signal=1 WHERE id=?", (rid,))
    m.message, m.edit_date = "LONG BTCUSDT entry 91000 sl 88000", NOW + timedelta(minutes=1)
    assert await handle_edited_message(SIG, m) == rid
    row = query_one("SELECT * FROM telegram_messages WHERE id=?", (rid,))
    assert row["signal_checked"] == 0 and row["edit_date"] and "91000" in row["text"]
    assert query_one("SELECT COUNT(*) n FROM telegram_messages")["n"] == 1
    # deletion (channel event carries chat id)
    assert await handle_deleted(SIG, [10]) == 1
    row = query_one("SELECT * FROM telegram_messages WHERE id=?", (rid,))
    assert row["is_deleted"] == 1 and row["deleted_at"]

    rm = await run(reg, "telegram.monitor_remove", {"chat": "Crypto Signals VIP"})
    assert rm.data["ok"]
    assert query_one("SELECT enabled FROM monitored_groups WHERE chat_id=?", (SIG,))["enabled"] == 0
    assert chatsmod.chat_row(SIG)["is_monitored"] == 0
    m2 = Msg("SHORT ETH", NOW)
    m2.id, m2.sender_id = 12, 900
    assert await handle_new_message(SIG, m2) is None


async def test_monitor_add_unknown_or_ambiguous(reg):
    res = await run(reg, "telegram.monitor_add", {"chat": "Crypto"})       # no chats yet -> sync follow-up
    assert res.follow_up == {"command": "telegram.sync", "params": {}}
    res = await run(reg, "telegram.monitor_add", {"chat": "-1009999", "parse_signals": False})
    assert res.data["ok"]                                                    # raw id accepted before sync
    assert query_one("SELECT parse_signals FROM monitored_groups WHERE chat_id=-1009999")["parse_signals"] == 0


def test_deleted_without_chat_id_only_when_unique():
    from starlight_agent.db import execute

    for cid in (-555, -556):
        execute("INSERT INTO monitored_groups(chat_id, title, added_at) VALUES (?,?,?)", (cid, "g", utcnow()))
    for cid, mid in ((-555, 70), (-556, 70), (-555, 71), (SIG, 71)):
        msgs.save_new(msgs.MessageRecord(chat_id=cid, message_id=mid, date=utcnow(), text="x"))
    assert msgs.mark_deleted(None, [70]) == 0      # ambiguous between two basic groups
    assert msgs.mark_deleted(None, [71]) == 1      # unique among non-channel chats (SIG is a channel)
    assert query_one("SELECT is_deleted FROM telegram_messages WHERE chat_id=-555 AND message_id=71")["is_deleted"] == 1
    assert query_one("SELECT is_deleted FROM telegram_messages WHERE chat_id=? AND message_id=71",
                     (SIG,))["is_deleted"] == 0


# ---------------------------------------------------------------- search

def _seed_messages():
    from starlight_agent.db import execute

    execute("INSERT INTO monitored_groups(chat_id, title, added_at) VALUES (?,?,?)", (SIG, "Crypto Signals VIP", utcnow()))
    execute("INSERT INTO monitored_groups(chat_id, title, added_at) VALUES (?,?,?)", (NEWS, "Berita Pasar", utcnow()))
    rows = [
        (SIG, 1, 900, "Trader Joe", NOW - timedelta(hours=1), "LONG BTCUSDT entry 90000"),
        (SIG, 2, 900, "Trader Joe", NOW - timedelta(days=2), "#ETH short di 3500"),
        (SIG, 3, 901, "Budi", NOW - timedelta(days=10), "$btc dump dulu baru naik"),
        (NEWS, 4, 902, "Admin", NOW - timedelta(hours=5), "WBTC dan BTCDOM bukan BTC"),
        (NEWS, 5, 902, "Admin", NOW - timedelta(hours=6), "Pasar sepi, WBTC tenang"),
    ]
    for cid, mid, sid, sname, dt, text in rows:
        msgs.save_new(msgs.MessageRecord(chat_id=cid, message_id=mid, sender_id=sid, sender_name=sname,
                                         date=dt.isoformat(), text=text))


def test_search_filters():
    _seed_messages()
    ids = lambda q: [r["message_id"] for r in search_messages(q)]  # noqa: E731
    assert ids(SearchQuery(asset="BTC")) == [1, 4, 3]           # 5 only mentions WBTC
    assert ids(SearchQuery(asset="btcusdt", days=3)) == [1, 4]
    assert ids(SearchQuery(asset="ETH")) == [2]
    assert ids(SearchQuery(keyword="entry long")) == [1]          # all words, any order, case-insensitive
    assert ids(SearchQuery(sender="budi")) == [3]
    assert ids(SearchQuery(sender="902")) == [4, 5]
    assert ids(SearchQuery(chat="berita")) == [4, 5]
    assert ids(SearchQuery(chat="1000001111")) == [1, 2, 3]
    d = (NOW - timedelta(days=10)).astimezone(timezone(timedelta(hours=7))).date()
    assert ids(SearchQuery(date_from=d.isoformat(), date_to=d.isoformat())) == [3]
    q = SearchQuery(date_from="kemarin lusa")
    search_messages(q)
    assert q.errors


async def test_search_and_stats_commands(reg):
    _seed_messages()
    res = await run(reg, "telegram.search_messages", {"asset": "#BTC", "limit": 5})
    assert [m["message_id"] for m in res.data["messages"]] == [1, 4, 3]
    assert "aset BTC" in res.text
    res = await run(reg, "telegram.search_messages", {})
    assert res.data["messages"] == []
    stats = await run(reg, "telegram.group_stats")
    by = {g["chat_id"]: g for g in stats.data["groups"]}
    assert by[SIG]["msgs_24h"] == 1 and by[SIG]["msgs_7d"] == 2 and by[SIG]["msgs_total"] == 3
    assert by[NEWS]["msgs_24h"] == 2


# ---------------------------------------------------------------- reports

async def test_reports_with_empty_db_follow_up_sync(reg):
    for name in ("telegram.spam_scan", "telegram.chats_summary", "telegram.inactive"):
        res = await run(reg, name)
        assert res.follow_up == {"command": "telegram.sync", "params": {}}


async def test_reports(reg):
    await chatsmod.sync_dialogs(FakeClient(dialogs()), page_pause=0)
    scan = await run(reg, "telegram.spam_scan")
    assert {c["chat_id"] for c in scan.data["candidates"]} == {502, 503}
    assert "502" in scan.text and scan.buttons[0][0]["data"] == "cmd:telegram.cleanup_spam"
    summ = await run(reg, "telegram.chats_summary")
    assert summ.data["total"] == 6 and "Kandidat spam: 2" in summ.text
    ina = await run(reg, "telegram.inactive", {"days": 30})
    assert [c["chat_id"] for c in ina.data["chats"]] == [-3333]
    found = await run(reg, "telegram.find_chat", {"query": "ibu"})
    assert found.data["chats"][0]["chat_id"] == 501
    ign = await run(reg, "telegram.spam_ignore", {"chat": "502"})
    assert ign.data["ok"]
    assert chatsmod.chat_row(502)["category"] != "spam_candidate"
    scan = await run(reg, "telegram.spam_scan")
    assert {c["chat_id"] for c in scan.data["candidates"]} == {503}
    # spam_ignored survives the next sync
    await chatsmod.sync_dialogs(FakeClient(dialogs()), page_pause=0)
    assert chatsmod.chat_row(502)["category"] == "personal"


# ---------------------------------------------------------------- live-client commands

async def test_sync_command_scheduled_is_silent(reg):
    client = FakeClient(dialogs())
    res = await run(reg, "telegram.sync", resources={"client": client})
    assert res.text == "" and res.data["stored"] == 6                       # system user, no chat: silent
    res = await run(reg, "telegram.sync", resources={"client": client})
    assert res.data.get("skipped") == "recent"
    owner = get_or_provision_user(111)
    res = await run(reg, "telegram.sync", user=owner, reply_chat_id=111, resources={"client": client})
    assert "Sinkronisasi chat selesai" in res.text
    with pytest.raises(RuntimeError, match="telegram-login"):
        await run(reg, "telegram.sync", user=owner, reply_chat_id=111)


async def test_delete_chats_requires_confirmation(reg):
    from starlight_agent.orchestrator.dispatch import enqueue_command

    await chatsmod.sync_dialogs(FakeClient(dialogs()), page_pause=0)
    owner = get_or_provision_user(111)
    out = enqueue_command(owner, "telegram.delete_chats", {"chat_ids": [502, NEWS]}, reply_chat_id=111)
    assert out.status == "awaiting_confirmation" and out.token
    assert query_one("SELECT status FROM tasks WHERE id=?", (out.task_id,))["status"] == "awaiting_confirmation"
    assert "Rina" in out.message and "KELUAR dari channel" in out.message
    assert taskq.claim_next("telegram_user", "w") is None          # nothing runs before YA
    # >50 ids rejected by the params model
    assert enqueue_command(owner, "telegram.delete_chats", {"chat_ids": list(range(1, 52))}).status == "invalid"


async def test_cleanup_spam_goes_through_gate(reg):
    await chatsmod.sync_dialogs(FakeClient(dialogs()), page_pause=0)
    owner = get_or_provision_user(111)
    res = await run(reg, "telegram.cleanup_spam", {"exclude_ids": [503]}, user=owner, reply_chat_id=111)
    assert res.data["status"] == "awaiting_confirmation" and res.data["chat_ids"] == [502]
    assert res.buttons[0][0]["data"].startswith("confirm:") and "YA" in res.text
    task = query_one("SELECT * FROM tasks WHERE id=?", (res.data["task_id"],))
    assert task["kind"] == "telegram.delete_chats" and task["status"] == "awaiting_confirmation"
    assert chatsmod.chat_row(502)["is_deleted"] == 0
    # a viewer cannot even request it
    from starlight_agent.core.permissions import User

    viewer = User(id=99, telegram_user_id=5, role="viewer")
    assert (await run(reg, "telegram.cleanup_spam", user=viewer)).data["status"] == "denied"


async def test_delete_chats_execution(reg, monkeypatch):
    monkeypatch.setattr(tgc, "DELETE_PAUSE", 0)
    await chatsmod.sync_dialogs(FakeClient(dialogs()), page_pause=0)
    client = FakeClient(fail_ids={503})
    owner = get_or_provision_user(111)
    res = await run(reg, "telegram.delete_chats", {"chat_ids": [502, 503, NEWS]}, user=owner,
                    resources={"client": client})
    assert client.deleted == [502, NEWS]
    assert [d["chat_id"] for d in res.data["done"]] == [502, NEWS]
    assert [f["chat_id"] for f in res.data["failed"]] == [503]
    assert chatsmod.chat_row(502)["is_deleted"] == 1 and chatsmod.chat_row(503)["is_deleted"] == 0
    audits = query("SELECT target, outcome FROM audit_logs WHERE action='telegram.delete_chats' ORDER BY id")
    assert [(a["target"], a["outcome"]) for a in audits] == [("502", "success"), ("503", "failure"),
                                                            (str(NEWS), "success")]
    # retry is idempotent: already-deleted chats are skipped
    res = await run(reg, "telegram.delete_chats", {"chat_ids": [502]}, user=owner, resources={"client": client})
    assert res.data["skipped"] == [502] and client.deleted == [502, NEWS]


async def test_backfill_marks_old_messages_checked(reg):
    from starlight_agent.db import execute

    execute("INSERT INTO monitored_groups(chat_id, title, added_at) VALUES (?,?,?)", (SIG, "Crypto Signals VIP", utcnow()))
    hist = []
    for i in range(3):
        m = Msg(f"LONG BTC {i}", NOW - timedelta(days=i + 1))
        m.id, m.sender_id, m.edit_date = 100 + i, 9, None
        hist.append(m)
    res = await run(reg, "telegram.backfill", {"chat": str(SIG), "limit": 2}, resources={"client": FakeClient(history=hist)})
    assert res.data["new"] == 2
    assert {r["signal_checked"] for r in query("SELECT signal_checked FROM telegram_messages")} == {1}
