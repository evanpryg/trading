"""Outbox for user-facing messages. Any worker enqueues; telegram_bot delivers."""
from __future__ import annotations

from typing import Any

from ..db import dumps, execute, utcnow

MAX_LEN = 3900  # Telegram limit is 4096


def notify(text: str, *, chat_id: int | None = None, buttons: list[list[dict[str, Any]]] | None = None) -> int:
    """Queue a message. chat_id=None sends to every owner. Long texts are split."""
    parts = [text[i:i + MAX_LEN] for i in range(0, len(text), MAX_LEN)] or [""]
    last_id = 0
    for idx, part in enumerate(parts):
        cur = execute(
            "INSERT INTO notifications(channel, chat_id, text, buttons_json, created_at) VALUES ('telegram',?,?,?,?)",
            (chat_id, part, dumps(buttons) if buttons and idx == len(parts) - 1 else None, utcnow()),
        )
        last_id = cur.lastrowid
    return last_id
