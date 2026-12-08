"""Notifications outbox delivery (rows written by core.notify, delivered by the telegram_bot worker).

* chat_id NULL -> every TELEGRAM_OWNER_IDS id; per-recipient progress is kept in delivered_to so a
  retry never re-sends to owners who already got the message.
* Transient network errors do not consume attempts (the bot is simply offline); other errors do,
  with exponential backoff, and the row becomes 'failed' after MAX_ATTEMPTS.
* FloodWait is handled by the sender (sleep + retry); if it still bubbles up, the row is postponed.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

from ...db import dumps, execute, loads, query, to_iso, utcnow
from .util import flood_seconds, is_connection_error

log = logging.getLogger("telegram.outbox")

MAX_ATTEMPTS = 5
SendFn = Callable[[int, str, Any], Awaitable[Any]]


def _backoff(attempts: int) -> timedelta:
    return timedelta(seconds=min(300, 5 * 2 ** max(0, attempts - 1)))


async def deliver_pending(send: SendFn, owner_ids: tuple[int, ...] | list[int], *, batch: int = 20,
                          max_attempts: int = MAX_ATTEMPTS, now: datetime | None = None) -> dict[str, int]:
    """Deliver due pending notifications. ``send(chat_id, text, buttons)`` raises on failure."""
    now = now or datetime.now(timezone.utc)
    stats = {"sent": 0, "failed": 0, "retry": 0, "postponed": 0}
    rows = query("SELECT * FROM notifications WHERE status='pending' AND channel='telegram' AND "
                 "(next_attempt_at IS NULL OR next_attempt_at <= ?) ORDER BY id LIMIT ?", (to_iso(now), batch))
    for row in rows:
        buttons = loads(row["buttons_json"], None)
        delivered: list[int] = [int(x) for x in (loads(row["delivered_to"], []) or [])]
        targets = [row["chat_id"]] if row["chat_id"] is not None else list(dict.fromkeys(owner_ids))
        if not targets:
            execute("UPDATE notifications SET status='failed', error=? WHERE id=?",
                    ("tidak ada TELEGRAM_OWNER_IDS untuk broadcast", row["id"]))
            stats["failed"] += 1
            continue
        error: BaseException | None = None
        for target in targets:
            if target in delivered:
                continue
            try:
                await send(int(target), row["text"], buttons)
            except Exception as e:  # noqa: BLE001 - every failure is recorded on the row
                error = e
                break
            delivered.append(int(target))
            execute("UPDATE notifications SET delivered_to=? WHERE id=?", (dumps(delivered), row["id"]))
        if error is None:
            execute("UPDATE notifications SET status='sent', sent_at=?, error=NULL WHERE id=?", (utcnow(), row["id"]))
            stats["sent"] += 1
            continue
        msg = f"{type(error).__name__}: {error}"[:500]
        wait = flood_seconds(error)
        if wait is not None or is_connection_error(error):
            # not the message's fault: postpone without burning an attempt, stop this batch
            delay = timedelta(seconds=(wait or 10) + 1)
            execute("UPDATE notifications SET next_attempt_at=?, error=? WHERE id=?",
                    (to_iso(now + delay), msg, row["id"]))
            stats["postponed"] += 1
            log.warning("outbox delivery postponed (%s)", type(error).__name__)
            break
        attempts = int(row["attempts"]) + 1
        if attempts >= max_attempts:
            execute("UPDATE notifications SET status='failed', attempts=?, error=? WHERE id=?",
                    (attempts, msg, row["id"]))
            stats["failed"] += 1
            log.error("notification %s failed permanently: %s", row["id"], msg)
        else:
            execute("UPDATE notifications SET attempts=?, error=?, next_attempt_at=? WHERE id=?",
                    (attempts, msg, to_iso(now + _backoff(attempts)), row["id"]))
            stats["retry"] += 1
    return stats


def build_buttons(buttons: Any):
    """[[{"text","data"}|{"text","url"}]] -> Telethon Button rows (None if no valid button)."""
    if not buttons:
        return None
    from telethon import Button

    rows = []
    for line in buttons:
        if isinstance(line, dict):
            line = [line]
        out = []
        for b in line or []:
            if not isinstance(b, dict) or not b.get("text"):
                continue
            if b.get("url"):
                out.append(Button.url(str(b["text"])[:64], str(b["url"])))
                continue
            data = str(b.get("data") or b["text"]).encode("utf-8")
            if len(data) > 64:   # Telegram hard limit for callback data
                log.warning("button data too long (%d bytes) - skipped", len(data))
                continue
            out.append(Button.inline(str(b["text"])[:64], data))
        if out:
            rows.append(out)
    return rows or None
