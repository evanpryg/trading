"""Runtime settings (system_settings table) and module enable/disable switches."""
from __future__ import annotations

from typing import Any

from ..db import dumps, execute, loads, query, query_one, utcnow

# Defaults for runtime-tunable settings (editable from the dashboard / Telegram).
DEFAULTS: dict[str, Any] = {
    "schedule.backup_hour_local": 3,            # daily DB backup at 03:xx local time
    "schedule.signal_expiry_hours": 24,         # signal without fill after N hours -> expired
    "schedule.message_retention_days": 90,      # telegram_messages older than N days are purged (non-signal)
    "schedule.chat_sync_minutes": 30,           # telegram dialog sync interval
    "telegram.inactive_days": 60,               # chat considered inactive after N days
    "telegram.spam_threshold": 0.6,             # spam_score >= threshold -> candidate
    "signals.duplicate_window_minutes": 120,
    "signals.conflict_window_minutes": 240,
    "signals.min_confidence": 0.5,
    "paper.auto_open": True,
    "paper.max_open_trades": 10,
    "paper.trade_expiry_hours": 72,
    "paper.notify": True,
    "paper.max_leverage": 10,
    "lab.forward_days": 14,                     # forward-test window of the Strategy Lab
    "lab.refresh_hours": 6,                     # re-fetch site bars when older than N hours
    "lab.digest_hour_local": 7,                 # daily signal digest after this WIB hour
    "lab.notify_top": 3,                        # digest follows the N most consistent strategies
    "robot.alerts": True,
    "ratelimit.commands_per_minute": 20,
}


def get_setting(key: str, default: Any = None) -> Any:
    row = query_one("SELECT value_json FROM system_settings WHERE key=?", (key,))
    if row is None:
        return DEFAULTS.get(key, default) if default is None else default
    return loads(row["value_json"], DEFAULTS.get(key, default))


def set_setting(key: str, value: Any, by: str = "system") -> None:
    execute(
        "INSERT INTO system_settings(key, value_json, updated_at, updated_by) VALUES (?,?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at, "
        "updated_by=excluded.updated_by",
        (key, dumps(value), utcnow(), by),
    )


def all_settings() -> dict[str, Any]:
    out = dict(DEFAULTS)
    for r in query("SELECT key, value_json FROM system_settings"):
        out[r["key"]] = loads(r["value_json"])
    return out


def module_enabled(name: str) -> bool:
    row = query_one("SELECT enabled FROM modules WHERE name=?", (name,))
    return bool(row and row["enabled"])


def set_module_enabled(name: str, enabled: bool, by: str = "system") -> bool:
    cur = execute("UPDATE modules SET enabled=?, updated_at=?, updated_by=? WHERE name=?",
                  (1 if enabled else 0, utcnow(), by, name))
    return cur.rowcount > 0
