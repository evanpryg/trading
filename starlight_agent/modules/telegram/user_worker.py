"""telegram_user worker: the Telethon user-client.

* Requires api id/hash and an authorised data/telegram/user.session created by
  `python -m starlight_agent telegram-login`. Never prompts interactively.
* Stores new/edited/deleted messages of enabled monitored groups in telegram_messages.
* Periodic dialog sync (schedule.chat_sync_minutes) -> telegram_chats.
* Executes module='telegram_user' tasks (sync, delete_chats, backfill) with the client in
  ctx.resources['client'].
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from ...core.activity import activity
from ...core.settings_store import get_setting
from ...db import parse_iso
from ...workers.base import Worker
from . import chats as chatsmod
from . import messages as msgs
from .client import LOGIN_HINT, USER_SESSION, make_client, user_configured

log = logging.getLogger("telegram_user")

def sync_due(last_sync_iso: str | None, interval_minutes: int, now: datetime | None = None) -> bool:
    last = parse_iso(last_sync_iso)
    if last is None:
        return True
    now = now or datetime.now(timezone.utc)
    return now - last >= timedelta(minutes=max(1, int(interval_minutes)))


async def handle_new_message(chat_id: int | None, msg: Any, sender: Any = None) -> int | None:
    """Store a new message if its chat is monitored. Returns the row id or None."""
    if chat_id is None or not msgs.is_monitored(chat_id):
        return None
    return msgs.save_new(msgs.record_from_message(chat_id, msg, sender))


async def handle_edited_message(chat_id: int | None, msg: Any, sender: Any = None) -> int | None:
    if chat_id is None or not msgs.is_monitored(chat_id):
        return None
    return msgs.save_edit(msgs.record_from_message(chat_id, msg, sender))


async def handle_deleted(chat_id: int | None, message_ids: list[int]) -> int:
    if chat_id is not None:
        if not msgs.is_monitored(chat_id):
            return 0
        return msgs.mark_deleted(chat_id, message_ids)
    return msgs.mark_deleted(None, message_ids)


async def _sender_of(event: Any) -> Any:
    try:
        return await asyncio.wait_for(event.get_sender(), timeout=10)
    except Exception:  # noqa: BLE001 - sender name is optional
        return None


class TelegramUserWorker(Worker):
    name = "telegram_user"
    consumes_tasks = True
    tick_interval = 60.0

    def __init__(self, settings=None):
        super().__init__(settings)
        self.client: Any = None
        self.counts = {"new": 0, "edited": 0, "deleted": 0}

    def configured(self) -> str | None:
        return user_configured(self.settings)

    async def setup(self) -> None:
        from telethon import events

        client = make_client(USER_SESSION, self.settings)
        await client.connect()
        if not await client.is_user_authorized():
            await client.disconnect()
            # stay up (heartbeat only) instead of crash-looping; tasks wait in the queue
            self.consumes_tasks = False
            self.tick_interval = 0
            self.info.update({"state": "not_authorized", "reason": f"Sesi user tidak valid - {LOGIN_HINT}"})
            activity(self.name, "not_authorized", f"Sesi Telegram user tidak valid - {LOGIN_HINT}", level="warning")
            return
        me = await client.get_me()
        self.client = client
        self.resources["client"] = client
        self.resources["me_id"] = getattr(me, "id", None)
        client.add_event_handler(self._on_new, events.NewMessage())
        client.add_event_handler(self._on_edit, events.MessageEdited())
        client.add_event_handler(self._on_deleted, events.MessageDeleted())
        self.info.update({"state": "ok"})
        log.info("user-client connected")

    def extra_loops(self) -> list:
        return [self._run_client()] if self.client is not None else []

    async def teardown(self) -> None:
        if self.client is not None:
            try:
                await self.client.disconnect()
            except Exception:  # noqa: BLE001
                log.debug("disconnect failed", exc_info=True)

    async def _run_client(self) -> None:
        await self.client.run_until_disconnected()
        if not self.stop_event.is_set():
            raise ConnectionError("Telegram user-client connection lost")

    async def tick(self) -> None:
        if self.client is None:
            return
        interval = int(get_setting("schedule.chat_sync_minutes") or 30)
        if not sync_due(chatsmod.last_sync_at(), interval):
            return
        lock = chatsmod.sync_lock()
        if lock.locked():
            return
        async with lock:
            summary = await chatsmod.sync_dialogs(self.client)
        self.info["last_sync"] = {k: summary[k] for k in ("dialogs", "stored", "synced_at")}
        log.info("dialog sync: %s dialogs", summary["dialogs"])

    # ------------------------------------------------------------------ events
    async def _on_new(self, event: Any) -> None:
        try:
            if not msgs.is_monitored(event.chat_id):
                return
            if await handle_new_message(event.chat_id, event.message, await _sender_of(event)):
                self.counts["new"] += 1
                self.info["messages"] = dict(self.counts)
        except Exception:  # noqa: BLE001
            log.exception("new-message handler failed")

    async def _on_edit(self, event: Any) -> None:
        try:
            if not msgs.is_monitored(event.chat_id):
                return
            if await handle_edited_message(event.chat_id, event.message, await _sender_of(event)):
                self.counts["edited"] += 1
                self.info["messages"] = dict(self.counts)
        except Exception:  # noqa: BLE001
            log.exception("edit handler failed")

    async def _on_deleted(self, event: Any) -> None:
        try:
            n = await handle_deleted(getattr(event, "chat_id", None), list(event.deleted_ids or []))
            if n:
                self.counts["deleted"] += n
                self.info["messages"] = dict(self.counts)
        except Exception:  # noqa: BLE001
            log.exception("delete handler failed")
