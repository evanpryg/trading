from starlight_agent.core import tasks as taskq
from starlight_agent.core.permissions import get_or_provision_user, has_permission
from starlight_agent.core.ratelimit import TokenBucket, daily_quota
from starlight_agent.core.settings_store import get_setting, module_enabled, set_module_enabled, set_setting
from starlight_agent.db import migrate, query, query_one


def test_migrate_idempotent():
    assert migrate() == []
    names = {r["name"] for r in query("SELECT name FROM sqlite_master WHERE type='table'")}
    for t in ["users", "modules", "tasks", "activity_logs", "telegram_chats", "telegram_messages",
              "monitored_groups", "trading_signals", "market_snapshots", "paper_trades",
              "paper_trade_results", "system_settings", "audit_logs", "confirmations", "notifications", "workers"]:
        assert t in names
    assert module_enabled("core") and not module_enabled("whatsapp")


def test_task_claim_is_exclusive_and_retries():
    tid = taskq.enqueue("x.y", "core", {"a": 1}, max_attempts=2)
    t = taskq.claim_next("core", "w1")
    assert t and t.id == tid and t.payload == {"a": 1}
    assert taskq.claim_next("core", "w2") is None
    assert taskq.fail(tid, "boom") == "queued"          # attempt 1 of 2 -> retry later
    row = query_one("SELECT status, run_after FROM tasks WHERE id=?", (tid,))
    assert row["status"] == "queued" and row["run_after"]
    assert taskq.claim_next("core", "w1") is None       # backoff not elapsed


def test_confirmation_flow():
    user = get_or_provision_user(111, "me", "Me")
    tid = taskq.enqueue("telegram.delete_chats", "telegram_user", {}, requested_by=user.id, needs_confirmation=True)
    assert taskq.claim_next("telegram_user", "w") is None
    token = taskq.create_confirmation(tid, user.id, "delete", "hapus 3 chat")
    ok, _ = taskq.decide_confirmation(token, 999, True)
    assert not ok                                        # someone else's token
    ok, _ = taskq.decide_confirmation(token, user.id, True)
    assert ok
    assert taskq.claim_next("telegram_user", "w").id == tid
    ok, _ = taskq.decide_confirmation(token, user.id, True)
    assert not ok                                        # single use


def test_unknown_telegram_user_denied_and_owner_has_all():
    assert get_or_provision_user(222) is None
    owner = get_or_provision_user(111)
    assert owner.role == "owner" and has_permission(owner, "telegram.delete")


def test_settings_and_modules():
    assert get_setting("telegram.inactive_days") == 60
    set_setting("telegram.inactive_days", 30)
    assert get_setting("telegram.inactive_days") == 30
    set_module_enabled("market", False)
    assert not module_enabled("market")


def test_rate_limits():
    b = TokenBucket(rate_per_minute=2, burst=2)
    assert b.allow("u") and b.allow("u") and not b.allow("u")
    assert daily_quota("t", 2) and daily_quota("t", 2) and not daily_quota("t", 2)
