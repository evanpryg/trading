"""Monitored-group messages -> telegram_messages (pure mapping + DB writes, no Telethon import).

Contract with the signals worker:
  * new message           -> row inserted with signal_checked=0
  * edited (text changed) -> text/edit_date updated, signal_checked=0 (re-parse, same row)
  * deleted               -> is_deleted=1, deleted_at set (row kept; signal kept)
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable

from ...db import execute, query_one, to_iso, transaction, utcnow
from .chats import display_name

CHANNEL_ID_FLOOR = -1000000000000   # marked ids <= this are channels/supergroups (-100xxxxxxxxxx)


@dataclass
class MessageRecord:
    chat_id: int
    message_id: int
    date: str
    text: str | None
    sender_id: int | None = None
    sender_name: str | None = None
    edit_date: str | None = None


def is_channel_id(chat_id: int) -> bool:
    return chat_id <= CHANNEL_ID_FLOOR


def is_monitored(chat_id: int | None) -> bool:
    if chat_id is None:
        return False
    return query_one("SELECT 1 FROM monitored_groups WHERE chat_id=? AND enabled=1", (chat_id,)) is not None


def _iso(v: Any) -> str | None:
    if v is None:
        return None
    if isinstance(v, datetime):
        return to_iso(v)
    return str(v)


def record_from_message(chat_id: int, msg: Any, sender: Any = None) -> MessageRecord:
    """Build a record from a Telethon Message (duck-typed: id, date, message, edit_date, sender_id,
    post_author). ``sender`` is the resolved sender entity if available."""
    sender_name = display_name(sender) if sender is not None else None
    if not sender_name:
        sender_name = getattr(msg, "post_author", None) or None
    return MessageRecord(
        chat_id=int(chat_id),
        message_id=int(msg.id),
        date=_iso(getattr(msg, "date", None)) or utcnow(),
        text=getattr(msg, "message", None),
        sender_id=getattr(msg, "sender_id", None),
        sender_name=(sender_name or None) and sender_name[:200],
        edit_date=_iso(getattr(msg, "edit_date", None)),
    )


def save_new(rec: MessageRecord) -> int:
    """Insert a new message (idempotent). A re-delivered message with different text counts as an edit."""
    existing = query_one("SELECT id, text FROM telegram_messages WHERE chat_id=? AND message_id=?",
                         (rec.chat_id, rec.message_id))
    if existing is not None:
        if (existing["text"] or "") != (rec.text or ""):
            return save_edit(rec)
        return int(existing["id"])
    cur = execute(
        "INSERT INTO telegram_messages(chat_id, message_id, sender_id, sender_name, date, text, edit_date, "
        "signal_checked, created_at) VALUES (?,?,?,?,?,?,?,0,?) ON CONFLICT(chat_id, message_id) DO NOTHING",
        (rec.chat_id, rec.message_id, rec.sender_id, rec.sender_name, rec.date, rec.text, rec.edit_date, utcnow()),
    )
    if cur.lastrowid and cur.rowcount:
        return int(cur.lastrowid)
    row = query_one("SELECT id FROM telegram_messages WHERE chat_id=? AND message_id=?", (rec.chat_id, rec.message_id))
    return int(row["id"]) if row else 0


def save_edit(rec: MessageRecord) -> int:
    """Apply an edit. Text change resets signal_checked so the signals worker re-parses the same row."""
    edit_date = rec.edit_date or utcnow()
    row = query_one("SELECT id, text FROM telegram_messages WHERE chat_id=? AND message_id=?",
                    (rec.chat_id, rec.message_id))
    if row is None:
        cur = execute(
            "INSERT INTO telegram_messages(chat_id, message_id, sender_id, sender_name, date, text, edit_date, "
            "signal_checked, created_at) VALUES (?,?,?,?,?,?,?,0,?)",
            (rec.chat_id, rec.message_id, rec.sender_id, rec.sender_name, rec.date, rec.text, edit_date, utcnow()),
        )
        return int(cur.lastrowid)
    if (row["text"] or "") == (rec.text or ""):
        execute("UPDATE telegram_messages SET edit_date=? WHERE id=?", (edit_date, row["id"]))
    else:
        execute("UPDATE telegram_messages SET text=?, edit_date=?, signal_checked=0 WHERE id=?",
                (rec.text, edit_date, row["id"]))
    return int(row["id"])


def mark_deleted(chat_id: int | None, message_ids: Iterable[int]) -> int:
    """Mark messages deleted. Without chat_id (basic groups / private chats), a message id is only
    marked when it identifies exactly one stored non-channel message (ids there are account-wide)."""
    ids = [int(m) for m in message_ids]
    if not ids:
        return 0
    now = utcnow()
    n = 0
    with transaction() as conn:
        if chat_id is not None:
            for mid in ids:
                cur = conn.execute("UPDATE telegram_messages SET is_deleted=1, deleted_at=? WHERE chat_id=? AND "
                                   "message_id=? AND is_deleted=0", (now, chat_id, mid))
                n += cur.rowcount
            return n
        for mid in ids:
            rows = conn.execute("SELECT id FROM telegram_messages WHERE message_id=? AND chat_id > ?",
                                (mid, CHANNEL_ID_FLOOR)).fetchall()
            if len(rows) == 1:
                cur = conn.execute("UPDATE telegram_messages SET is_deleted=1, deleted_at=? WHERE id=? AND "
                                   "is_deleted=0", (now, rows[0]["id"]))
                n += cur.rowcount
    return n

