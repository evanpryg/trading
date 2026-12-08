"""System commands (module 'core')."""
from __future__ import annotations

import pytest

from starlight_agent.config import get_settings
from starlight_agent.core import tasks as taskq
from starlight_agent.core.activity import activity
from starlight_agent.core.permissions import User, get_or_provision_user, system_user
from starlight_agent.core.settings_store import get_setting, module_enabled, set_setting
from starlight_agent.db import execute, loads, query, query_one, utcnow
from starlight_agent.modules.system import commands as sc
from starlight_agent.modules.system.timeutil import WIB, fmt_wib
from starlight_agent.orchestrator import registry
from starlight_agent.orchestrator.dispatch import enqueue_command
from starlight_agent.orchestrator.registry import CommandContext, build_registry, run_handler
from starlight_agent.workers.base import Worker

NAMES = {"system.help", "system.status", "system.tasks", "system.module_enable", "system.module_disable",
         "system.settings_get", "system.settings_set", "system.logs", "system.whoami"}


@pytest.fixture(autouse=True)
def sys_registry():
    registry._REGISTRY = build_registry(["starlight_agent.modules.system.commands"])
    yield registry._REGISTRY


@pytest.fixture
def owner() -> User:
    return get_or_provision_user(111, "me", "Owner")


def _viewer() -> User:
    execute("INSERT INTO users(telegram_user_id, username, display_name, role, created_at) VALUES (?,?,?,?,?)",
            (333, "v", "Viewer", "viewer", utcnow()))
    return get_or_provision_user(333)


async def run(name: str, params: dict | None = None, user: User | None = None):
    cmd = registry.get_registry().get(name)
    p = cmd.params_model.model_validate(params or {})
    ctx = CommandContext(user=user or system_user(), settings=get_settings(), task_id=None, reply_chat_id=111)
    return await run_handler(cmd, ctx, p)


def test_registered_commands_have_examples_keywords(sys_registry):
    names = {c.name for c in sys_registry.all()}
    assert NAMES <= names
    for c in sys_registry.all():
        assert c.module == "core"
        assert 2 <= len(c.examples) <= 4 and c.keywords
    assert sys_registry.get("system.module_disable").destructive
    assert sys_registry.get("system.settings_set").permission == "system.manage"


async def test_status_report(owner):
    now = utcnow()
    execute("INSERT INTO workers(name, pid, status, started_at, heartbeat_at, restarts, info_json) "
            "VALUES ('core', 1, 'running', ?, ?, 0, '{\"state\":\"ok\"}')", (now, now))
    execute("INSERT INTO workers(name, pid, status, started_at, heartbeat_at, restarts, info_json) "
            "VALUES ('market', 2, 'running', ?, '2020-01-01T00:00:00+00:00', 3, '{\"state\":\"unreachable\"}')",
            (now,))
    taskq.enqueue("x.y", "core", {})
    set_setting("backup.last", {"at": "2026-12-08T01:00:00+00:00", "path": "x.db"})
    res = await run("system.status", user=owner)
    assert "core" in res.text and "market" in res.text and "unreachable" in res.text
    assert "⚠️ market" in res.text                       # stale heartbeat flagged
    assert "08:00 WIB" in res.text                       # backup time shown in WIB
    assert "AI*: nonaktif" in res.text
    d = res.data
    assert d["tasks"] == {"queued": 1} and d["ai_enabled"] is False
    assert {"cpu_pct", "ram_pct"} <= set(d["resources"])
    assert any(w["name"] == "market" and w["restarts"] == 3 for w in d["workers"])


async def test_tasks_listing():
    a = taskq.enqueue("signals.list", "core", {})
    b = taskq.enqueue("paper.stats", "paper", {})
    taskq.fail(b, "boom", retry=False)
    res = await run("system.tasks", {"limit": 5})
    assert f"#{a}" in res.text and f"#{b}" in res.text and "boom" in res.text
    res = await run("system.tasks", {"status": "failed"})
    assert [t["id"] for t in res.data] == [b]


async def test_module_disable_needs_confirmation_and_enable(owner):
    out = enqueue_command(owner, "system.module_disable", {"module": "telegram bot"}, reply_chat_id=111)
    assert out.status == "awaiting_confirmation"
    assert "kanal perintah Telegram" in out.message      # critical-module warning in the prompt
    task = taskq.get_task(out.task_id)
    assert task.payload == {"module": "telegram_bot"}
    res = await run("system.module_disable", task.payload, owner)
    assert not module_enabled("telegram_bot") and "⚠️" in res.text
    assert query_one("SELECT * FROM audit_logs WHERE action='system.module_disable'")["outcome"] == "success"
    res = await run("system.module_enable", {"module": "telegram_bot"}, owner)
    assert module_enabled("telegram_bot") and res.data["changed"]
    res = await run("system.module_enable", {"module": "whatsapp"}, owner)
    assert not module_enabled("whatsapp") and "belum diimplementasikan" in res.text


async def test_module_unknown_and_permission(owner):
    out = enqueue_command(owner, "system.module_enable", {"module": "nuklir"})
    assert out.status == "invalid" and "tidak dikenal" in out.message
    viewer = _viewer()
    out = enqueue_command(viewer, "system.module_enable", {"module": "market"})
    assert out.status == "denied"
    out = enqueue_command(viewer, "system.status", {})
    assert out.status == "queued"


async def test_settings_set_type_checked(owner):
    ok = enqueue_command(owner, "system.settings_set", {"key": "paper.auto_open", "value": "false"})
    assert ok.status == "queued"
    payload = taskq.get_task(ok.task_id).payload
    assert payload == {"key": "paper.auto_open", "value": False}
    res = await run("system.settings_set", payload, owner)
    assert get_setting("paper.auto_open") is False and "false" in res.text
    assert query_one("SELECT * FROM audit_logs WHERE action='system.settings_set'")["outcome"] == "success"

    assert enqueue_command(owner, "system.settings_set", {"key": "quota.ai_calls", "value": 1}).status == "invalid"
    assert enqueue_command(owner, "system.settings_set", {"key": "paper.max_open_trades", "value": "abc"}).status == "invalid"
    assert enqueue_command(owner, "system.settings_set", {"key": "paper.max_open_trades", "value": True}).status == "invalid"
    assert enqueue_command(owner, "system.settings_set", {"key": "telegram.spam_threshold", "value": 3}).status == "invalid"
    assert enqueue_command(owner, "system.settings_set", {"key": "schedule.message_retention_days", "value": 0}).status == "invalid"
    out = enqueue_command(owner, "system.settings_set", {"key": "telegram.spam_threshold", "value": "0,7"})
    assert out.status == "queued" and taskq.get_task(out.task_id).payload["value"] == 0.7
    out = enqueue_command(owner, "system.settings_set", {"key": "paper.max_open_trades", "value": "5"})
    assert taskq.get_task(out.task_id).payload["value"] == 5
    viewer = _viewer()
    assert enqueue_command(viewer, "system.settings_set", {"key": "paper.auto_open", "value": True}).status == "denied"


async def test_settings_get():
    set_setting("paper.max_open_trades", 3)
    res = await run("system.settings_get", {"key": "paper"})
    assert res.data == {"paper.auto_open": True, "paper.max_open_trades": 3, "paper.trade_expiry_hours": 72,
                        "paper.notify": True, "paper.max_leverage": 10}
    assert "(diubah)" in res.text
    res = await run("system.settings_get", {})
    assert len(res.data) >= 10
    res = await run("system.settings_get", {"key": "nope"})
    assert "tidak dikenal" in res.text


async def test_logs_and_whoami(owner):
    activity("market", "fetch", "Bybit tidak terjangkau", level="error")
    activity("signals", "parse", "format aneh", level="warning")
    res = await run("system.logs", {})
    assert "Bybit tidak terjangkau" in res.text and "format aneh" not in res.text
    res = await run("system.logs", {"level": "warning"})
    assert "format aneh" in res.text
    res = await run("system.whoami", user=owner)
    assert "owner" in res.text and "111" in res.text and res.data["permissions"] == ["*"]


async def test_help_command(owner):
    res = await run("system.help", {"area": "sistem"}, owner)
    assert "/system.status" in res.text


async def test_end_to_end_via_worker(owner):
    """handler-style dispatch -> task queue -> a core worker executes -> result lands in the outbox."""
    out = enqueue_command(owner, "system.whoami", {}, reply_chat_id=111)

    class CoreLike(Worker):
        name = "core"

    w = CoreLike()
    task = taskq.claim_next("core", w.worker_id)
    assert task.id == out.task_id
    await w.execute_task(task)
    assert query_one("SELECT status FROM tasks WHERE id=?", (task.id,))["status"] == "done"
    n = query_one("SELECT * FROM notifications ORDER BY id DESC")
    assert n["chat_id"] == 111 and "owner" in n["text"]


def test_wib_formatting():
    assert fmt_wib("2026-12-08T17:30:00+00:00") == "09-12-2026 00:30 WIB"
    assert fmt_wib(None) == "-"
    assert WIB is not None


def test_coerce_setting_unit():
    assert sc.coerce_setting("paper.auto_open", "ya") is True
    assert sc.coerce_setting("schedule.backup_hour_local", 4.0) == 4
    with pytest.raises(ValueError):
        sc.coerce_setting("schedule.backup_hour_local", 24)
    with pytest.raises(ValueError):
        sc.coerce_setting("nope", 1)
