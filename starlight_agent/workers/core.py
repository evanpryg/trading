"""Core worker (name 'core'): executes module='core' tasks and runs periodic housekeeping.

Every tick (30 s):
* expire pending confirmations
* daily DB backup at schedule.backup_hour_local (WIB), once per local day ('backup.last')
* hourly retention purge: non-signal telegram_messages older than schedule.message_retention_days,
  activity_logs older than 90 days, sent notifications older than 30 days
* enqueue 'telegram.sync' (module telegram_user) every schedule.chat_sync_minutes, if that command
  exists and none is queued/running
* signals.engine.expire_signals() when the signals module provides it
Each job is isolated: one failing job never stops the others.
"""
from __future__ import annotations

import asyncio
import inspect
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from ..core import tasks as taskq
from ..core.activity import activity
from ..core.settings_store import get_setting, module_enabled, set_setting
from ..db import execute, parse_iso, query_one, to_iso
from .base import Worker

log = logging.getLogger("core")

ACTIVITY_RETENTION_DAYS = 90
NOTIFICATION_RETENTION_DAYS = 30
RETENTION_EVERY = timedelta(hours=1)
BATCH = 2000
SYNC_COMMAND = "telegram.sync"


def _wib(now: datetime) -> datetime:
    from ..modules.monitor.robot import to_wib

    return to_wib(now)


# ------------------------------------------------------------------------------- jobs

def maybe_backup(now: datetime | None = None) -> str | None:
    """Run the daily backup once per WIB day, at/after the configured hour. Returns path or None."""
    now = now or datetime.now(timezone.utc)
    local = _wib(now)
    try:
        hour = int(get_setting("schedule.backup_hour_local"))
    except (TypeError, ValueError):
        hour = 3
    if local.hour < hour:
        return None
    last = get_setting("backup.last")
    if isinstance(last, dict) and last.get("local_date") == local.date().isoformat():
        return None
    from ..core.backup import backup_now

    return backup_now()


def _purge(table: str, where: str, params: tuple) -> int:
    total = 0
    while True:
        cur = execute(f"DELETE FROM {table} WHERE id IN (SELECT id FROM {table} WHERE {where} LIMIT {BATCH})", params)
        total += max(cur.rowcount, 0)
        if cur.rowcount < BATCH:
            return total


def purge_retention(now: datetime | None = None) -> dict[str, int]:
    now = now or datetime.now(timezone.utc)
    try:
        days = int(get_setting("schedule.message_retention_days"))
    except (TypeError, ValueError):
        days = 90
    out = {"telegram_messages": 0}
    if days > 0:
        out["telegram_messages"] = _purge("telegram_messages", "date < ? AND has_signal = 0",
                                          (to_iso(now - timedelta(days=days)),))
    out["activity_logs"] = _purge("activity_logs", "ts < ?",
                                  (to_iso(now - timedelta(days=ACTIVITY_RETENTION_DAYS)),))
    out["notifications"] = _purge("notifications", "status = 'sent' AND sent_at < ?",
                                  (to_iso(now - timedelta(days=NOTIFICATION_RETENTION_DAYS)),))
    if any(out.values()):
        activity("core", "retention", "Pembersihan data lama: " + ", ".join(f"{k}={v}" for k, v in out.items()),
                 data=out)
    return out


def maybe_purge(now: datetime | None = None) -> dict[str, int] | None:
    now = now or datetime.now(timezone.utc)
    last = get_setting("retention.last")
    last_dt = parse_iso(last) if isinstance(last, str) else None
    if last_dt is not None and now - last_dt < RETENTION_EVERY:
        return None
    res = purge_retention(now)
    set_setting("retention.last", to_iso(now), by="core")
    return res


def maybe_enqueue_chat_sync(now: datetime | None = None) -> int | None:
    """Queue a periodic telegram.sync for the telegram_user worker. Returns the task id or None."""
    from ..orchestrator.registry import get_registry

    now = now or datetime.now(timezone.utc)
    cmd = get_registry().get(SYNC_COMMAND)
    if cmd is None or cmd.module != "telegram_user" or not module_enabled("telegram_user"):
        return None
    try:
        minutes = int(get_setting("schedule.chat_sync_minutes"))
    except (TypeError, ValueError):
        return None
    if minutes <= 0:
        return None
    if query_one("SELECT 1 FROM tasks WHERE kind=? AND status IN ('queued','running','awaiting_confirmation') "
                 "LIMIT 1", (SYNC_COMMAND,)):
        return None
    row = query_one("SELECT MAX(created_at) AS t FROM tasks WHERE kind=?", (SYNC_COMMAND,))
    last = parse_iso(row["t"]) if row and row["t"] else None
    if last is not None and now - last < timedelta(minutes=minutes):
        return None
    try:
        raw = {"silent": True} if "silent" in cmd.params_model.model_fields else {}
        payload = cmd.params_model.model_validate(raw).model_dump(mode="json")
    except Exception:
        log.warning("%s needs parameters - periodic sync skipped", SYNC_COMMAND)
        return None
    tid = taskq.enqueue(SYNC_COMMAND, cmd.module, payload, priority=-1, max_attempts=1,
                        needs_confirmation=cmd.destructive)
    log.info("queued periodic %s (task %s)", SYNC_COMMAND, tid)
    return tid


async def maybe_expire_signals() -> Any:
    try:
        from ..modules.signals import engine  # noqa: PLC0415
        fn = getattr(engine, "expire_signals")
    except (ImportError, AttributeError):
        return None
    out = fn()
    if inspect.isawaitable(out):
        out = await out
    return out


def _sync_jobs(now: datetime) -> dict[str, Any]:
    results: dict[str, Any] = {}
    for name, fn in (("confirmations", lambda: taskq.expire_confirmations()),
                     ("chat_sync", lambda: maybe_enqueue_chat_sync(now)),
                     ("retention", lambda: maybe_purge(now)),
                     ("backup", lambda: maybe_backup(now))):
        try:
            results[name] = fn()
        except Exception as e:
            log.exception("core job %s failed", name)
            results[name] = f"error: {type(e).__name__}: {e}"[:200]
            if name == "backup":
                activity("core", "backup", f"Backup gagal: {e}", level="error")
    return results


async def run_periodic(now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    results = await asyncio.to_thread(_sync_jobs, now)
    try:
        results["signal_expiry"] = await maybe_expire_signals()
    except Exception as e:
        log.exception("expire_signals failed")
        results["signal_expiry"] = f"error: {type(e).__name__}: {e}"[:200]
    return results


class CoreWorker(Worker):
    name = "core"
    tick_interval = 30.0
    consumes_tasks = True

    async def tick(self) -> None:
        res = await run_periodic()
        errors = {k: v for k, v in res.items() if isinstance(v, str) and v.startswith("error")}
        self.info["last_jobs"] = {k: (v if isinstance(v, (int, str, type(None))) else "ok") for k, v in res.items()}
        self.info["state"] = "degraded" if errors else "ok"
