import sys
import types
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import BaseModel

from starlight_agent.core import tasks as taskq
from starlight_agent.core.settings_store import get_setting, set_module_enabled, set_setting
from starlight_agent.db import execute, query, query_one, to_iso, utcnow
from starlight_agent.orchestrator import registry as regmod
from starlight_agent.orchestrator.registry import CommandRegistry, CommandResult
from starlight_agent.workers import core as corew

WIB = timezone(timedelta(hours=7))


def wib(y, m, d, h, mi=0):
    return datetime(y, m, d, h, mi, tzinfo=WIB).astimezone(timezone.utc)


def test_daily_backup_once_per_local_day_after_hour():
    set_setting("schedule.backup_hour_local", 3)
    assert corew.maybe_backup(wib(2026, 12, 8, 2, 59)) is None          # too early
    p = corew.maybe_backup(wib(2026, 12, 8, 3, 5))
    assert p and p.endswith(".db")
    last = get_setting("backup.last")
    last["local_date"] = "2026-12-08"                                    # pin date (backup uses real clock)
    set_setting("backup.last", last)
    assert corew.maybe_backup(wib(2026, 12, 8, 23, 0)) is None          # already done today
    assert corew.maybe_backup(wib(2026, 12, 9, 2, 0)) is None
    assert corew.maybe_backup(wib(2026, 12, 9, 4, 0))                   # next day


def test_retention_purge():
    now = datetime.now(timezone.utc)
    old, new = to_iso(now - timedelta(days=100)), to_iso(now - timedelta(days=1))
    for mid, date, sig in [(1, old, 0), (2, old, 1), (3, new, 0)]:
        execute("INSERT INTO telegram_messages(chat_id, message_id, date, text, has_signal, created_at) "
                "VALUES (-100, ?, ?, 'x', ?, ?)", (mid, date, sig, utcnow()))
    execute("INSERT INTO activity_logs(ts, module, action, message) VALUES (?, 't', 'a', 'old')", (old,))
    execute("INSERT INTO activity_logs(ts, module, action, message) VALUES (?, 't', 'a', 'new')", (new,))
    execute("INSERT INTO notifications(text, status, created_at, sent_at) VALUES ('a','sent',?,?)", (old, old))
    execute("INSERT INTO notifications(text, status, created_at) VALUES ('b','pending',?)", (old,))
    execute("INSERT INTO notifications(text, status, created_at, sent_at) VALUES ('c','sent',?,?)", (new, new))
    res = corew.purge_retention(now)
    assert res["telegram_messages"] == 1 and res["notifications"] == 1 and res["activity_logs"] >= 1
    assert [r["message_id"] for r in query("SELECT message_id FROM telegram_messages ORDER BY message_id")] == [2, 3]
    assert {r["text"] for r in query("SELECT text FROM notifications")} == {"b", "c"}
    assert not query("SELECT 1 FROM activity_logs WHERE message='old'")
    # hourly gate
    assert corew.maybe_purge(now) is not None
    assert corew.maybe_purge(now + timedelta(minutes=10)) is None
    assert corew.maybe_purge(now + timedelta(minutes=61)) is not None


class _SyncParams(BaseModel):
    silent: bool = False


def _install_registry(with_sync: bool):
    reg = CommandRegistry()
    if with_sync:
        reg.command("telegram.sync", module="telegram_user", permission="telegram.read", summary="sync",
                    params=_SyncParams)(lambda ctx, p: CommandResult(text=""))
    regmod._REGISTRY = reg


def test_chat_sync_enqueue_rules():
    now = datetime.now(timezone.utc)
    _install_registry(False)
    assert corew.maybe_enqueue_chat_sync(now) is None                   # command not available
    _install_registry(True)
    tid = corew.maybe_enqueue_chat_sync(now)
    assert tid
    t = taskq.get_task(tid)
    assert t.module == "telegram_user" and t.kind == "telegram.sync" and t.status == "queued"
    assert t.payload == {"silent": True}                                # scheduled sync is silent
    assert corew.maybe_enqueue_chat_sync(now + timedelta(hours=2)) is None   # one already queued
    execute("UPDATE tasks SET status='done' WHERE id=?", (tid,))
    assert corew.maybe_enqueue_chat_sync(now + timedelta(minutes=5)) is None  # interval not elapsed
    assert corew.maybe_enqueue_chat_sync(now + timedelta(minutes=31))
    execute("UPDATE tasks SET status='done'")
    set_module_enabled("telegram_user", False)
    assert corew.maybe_enqueue_chat_sync(now + timedelta(hours=5)) is None


async def test_expire_signals_hook(monkeypatch):
    import starlight_agent.modules.signals as sigpkg

    calls = []
    fake = types.ModuleType("starlight_agent.modules.signals.engine")
    fake.expire_signals = lambda: calls.append(1) or 3
    monkeypatch.setitem(sys.modules, "starlight_agent.modules.signals.engine", fake)
    monkeypatch.setattr(sigpkg, "engine", fake, raising=False)
    assert await corew.maybe_expire_signals() == 3 and calls == [1]

    async def aexp():
        return 5
    fake.expire_signals = aexp
    assert await corew.maybe_expire_signals() == 5

    del fake.expire_signals                                               # AttributeError guarded
    assert await corew.maybe_expire_signals() is None


async def test_run_periodic_isolates_failures(monkeypatch):
    _install_registry(False)
    set_setting("schedule.backup_hour_local", 0)
    tid = taskq.enqueue("x.destroy", "core", {}, needs_confirmation=True)
    execute("INSERT INTO confirmations(token, task_id, action, summary, expires_at, created_at) "
            "VALUES ('123456', ?, 'x', 'y', ?, ?)", (tid, to_iso(datetime.now(timezone.utc) - timedelta(minutes=1)),
                                                     utcnow()))

    def boom(now=None):
        raise RuntimeError("disk on fire")
    monkeypatch.setattr(corew, "maybe_purge", boom)
    res = await corew.run_periodic()
    assert res["confirmations"] == 1
    assert res["retention"].startswith("error") and "disk on fire" in res["retention"]
    assert isinstance(res["backup"], str) and res["backup"].endswith(".db")   # other jobs still ran
    assert query_one("SELECT status FROM tasks WHERE id=?", (tid,))["status"] == "cancelled"


async def test_core_worker_tick_sets_info():
    _install_registry(False)
    set_setting("schedule.backup_hour_local", 25)                       # never
    w = corew.CoreWorker()
    assert w.name == "core" and w.consumes_tasks and w.tick_interval == 30
    await w.tick()
    assert w.info["state"] == "ok" and "confirmations" in w.info["last_jobs"]
