"""Private-chat hygiene: find chats with deleted accounts and chats that never had a real message.

Read-only against Telegram (iter_dialogs + a few messages per private chat). Results are stored on
telegram_chats.personal_status; deletion is NOT done here - cleanup goes through telegram.delete_chats
and its confirmation gate.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from ...db import execute, query, utcnow
from .util import flood_seconds

log = logging.getLogger("telegram.personal")

TELEGRAM_SERVICE_ID = 777000      # official "Telegram" account (login codes) - never a candidate
HISTORY_PROBE = 21                # messages fetched per chat; more than this that are all service = unknown
STATUSES = ("deleted_account", "no_interaction", "interaction")
STATUS_LABELS = {"deleted_account": "akun terhapus", "no_interaction": "tanpa interaksi"}
MAX_FLOOD_WAIT = 120


def is_service_message(msg: Any) -> bool:
    """Service messages ("X joined Telegram", call notices, pins...) carry an .action."""
    return getattr(msg, "action", None) is not None


def classify(entity: Any, messages: list[Any], probe: int = HISTORY_PROBE) -> str:
    """deleted_account | no_interaction | interaction (pure)."""
    if getattr(entity, "deleted", False):
        return "deleted_account"
    real = [m for m in messages if not is_service_message(m)]
    if real:
        return "interaction"
    if len(messages) >= probe:          # long history of only service messages: don't guess
        return "interaction"
    return "no_interaction"


def is_excluded(entity: Any, chat_id: int) -> bool:
    return bool(getattr(entity, "is_self", False) or getattr(entity, "bot", False)
                or chat_id == TELEGRAM_SERVICE_ID or abs(chat_id) == TELEGRAM_SERVICE_ID)


async def _history(client: Any, entity: Any, probe: int) -> list[Any]:
    for attempt in range(2):
        try:
            return [m async for m in client.iter_messages(entity, limit=probe)]
        except Exception as e:  # noqa: BLE001
            wait = flood_seconds(e)
            if wait is not None and wait <= MAX_FLOOD_WAIT and attempt == 0:
                log.warning("FloodWait %ss on history probe - sleeping", wait)
                await asyncio.sleep(wait + 1)
                continue
            raise
    return []


async def scan_personal(client: Any, *, pause: float = 0.4, probe: int = HISTORY_PROBE) -> dict[str, Any]:
    """Classify every private chat. Returns counts and per-status lists [{chat_id, title}]."""
    monitored = {r["chat_id"] for r in query("SELECT chat_id FROM telegram_chats WHERE is_monitored=1")}
    found: dict[str, list[dict]] = {s: [] for s in STATUSES}
    errors: list[dict] = []
    checked = 0
    async for dialog in client.iter_dialogs(ignore_migrated=True):
        ent = getattr(dialog, "entity", None)
        if type(ent).__name__ not in ("User", "UserEmpty"):
            continue
        cid = int(dialog.id)
        if is_excluded(ent, cid) or cid in monitored:
            continue
        title = (getattr(dialog, "name", None) or "").strip() or "Deleted Account"
        try:
            msgs = [] if getattr(ent, "deleted", False) else await _history(client, ent, probe)
        except Exception as e:  # noqa: BLE001
            errors.append({"chat_id": cid, "title": title, "error": f"{type(e).__name__}: {str(e)[:100]}"})
            continue
        status = classify(ent, msgs, probe)
        checked += 1
        found[status].append({"chat_id": cid, "title": title, "contact": bool(getattr(ent, "contact", False))})
        now = utcnow()
        execute("UPDATE telegram_chats SET personal_status=?, personal_checked_at=? WHERE chat_id=?",
                (status, now, cid))
        if pause > 0:
            await asyncio.sleep(pause)
    return {"checked": checked, "counts": {s: len(v) for s, v in found.items()},
            "deleted_account": found["deleted_account"], "no_interaction": found["no_interaction"],
            "errors": errors, "scanned_at": utcnow()}


def candidates(kinds: tuple[str, ...], *, limit: int, exclude: set[int] | None = None) -> list[dict]:
    """Cleanup candidates from the last scan (still present, not monitored)."""
    kinds = tuple(k for k in kinds if k in STATUS_LABELS)
    if not kinds:
        return []
    marks = ",".join("?" * len(kinds))
    rows = query(f"SELECT chat_id, title, personal_status, is_contact FROM telegram_chats "
                 f"WHERE is_deleted=0 AND is_monitored=0 AND type='user' AND personal_status IN ({marks}) "
                 f"ORDER BY personal_status, title", kinds)
    ex = exclude or set()
    out = [dict(r) for r in rows if r["chat_id"] not in ex and r["chat_id"] != TELEGRAM_SERVICE_ID]
    return out[:limit]


def count_candidates(kinds: tuple[str, ...]) -> int:
    return len(candidates(kinds, limit=10_000))
