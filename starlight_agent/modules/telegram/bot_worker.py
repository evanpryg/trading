"""telegram_bot worker: the ONLY command channel + delivery of the notifications outbox.

* Private chats only; ignores its own messages and messages from other bots.
* Every message/callback is routed to orchestrator.handler.handle_incoming / handle_callback
  (imported lazily so tests can substitute the module). The immediate reply is sent back.
* Outbox loop every ~2s delivers pending notifications (see outbox.py).
* Does not consume tasks.
"""
from __future__ import annotations

import asyncio
import importlib
import logging
from typing import Any

from ...workers.base import Worker
from .client import BOT_SESSION, bot_configured, bot_id_from_token, make_client
from .outbox import build_buttons, deliver_pending
from .util import chunk_text, flood_seconds, to_telethon_md

log = logging.getLogger("telegram_bot")

HANDLER_MODULE = "starlight_agent.orchestrator.handler"
MAX_FLOOD_SLEEP = 300


def _handler_module():
    return importlib.import_module(HANDLER_MODULE)


async def route_message(*, sender_id: int | None, chat_id: int, text: str, is_private: bool, is_bot: bool,
                        is_self: bool, username: str | None = None, display_name: str | None = None) -> str | None:
    """Filter + forward an incoming message to the orchestrator. Returns the reply text or None."""
    if not is_private or is_bot or is_self or sender_id is None:
        return None
    text = (text or "").strip()
    if not text:
        return None
    h = _handler_module()
    return await h.handle_incoming(sender_id, chat_id, text, username=username, display_name=display_name)


async def route_callback(*, sender_id: int | None, chat_id: int, data: bytes | str | None,
                         is_private: bool) -> str | None:
    if not is_private or sender_id is None or not data:
        return None
    if isinstance(data, bytes):
        data = data.decode("utf-8", errors="replace")
    h = _handler_module()
    return await h.handle_callback(sender_id, chat_id, data)


class TelethonSender:
    """Send text (+ inline buttons) with FloodWait handling and a plain-text fallback."""

    def __init__(self, client: Any, sleep=asyncio.sleep):
        self.client = client
        self._sleep = sleep

    async def send(self, chat_id: int, text: str, buttons: Any = None) -> None:
        parts = chunk_text(text or "-")
        for i, part in enumerate(parts):
            btns = build_buttons(buttons) if i == len(parts) - 1 else None
            await self._send_one(chat_id, part, btns)

    async def _send_one(self, chat_id: int, text: str, buttons: Any) -> None:
        parse_mode: str | None = "md"
        for attempt in range(3):
            try:
                await self.client.send_message(chat_id, to_telethon_md(text) if parse_mode else text,
                                               buttons=buttons, parse_mode=parse_mode, link_preview=False)
                return
            except Exception as e:  # noqa: BLE001
                wait = flood_seconds(e)
                if wait is not None and wait <= MAX_FLOOD_SLEEP and attempt < 2:
                    log.warning("FloodWait %ss while sending - sleeping", wait)
                    await self._sleep(wait + 1)
                    continue
                if wait is None and parse_mode and _is_entity_error(e):
                    parse_mode = None   # markdown produced invalid entities: send as plain text
                    continue
                raise


def _is_entity_error(e: BaseException) -> bool:
    name = type(e).__name__
    return "Entit" in name or "MessageEmpty" in name or "Markdown" in name


class TelegramBotWorker(Worker):
    name = "telegram_bot"
    consumes_tasks = False
    tick_interval = 0
    outbox_interval = 2.0

    def __init__(self, settings=None):
        super().__init__(settings)
        self.client: Any = None
        self.sender: TelethonSender | None = None
        self.bot_id: int | None = None
        self.stats = {"in": 0, "sent": 0, "failed": 0}

    def configured(self) -> str | None:
        return bot_configured(self.settings)

    async def setup(self) -> None:
        from telethon import events

        client = make_client(BOT_SESSION, self.settings)
        await client.connect()
        token = self.settings.telegram_bot_token
        if await client.is_user_authorized():
            me = await client.get_me()
            if me is None or not getattr(me, "bot", False) or me.id != bot_id_from_token(token):
                log.warning("bot session belongs to another account/token - signing in again")
                await client.log_out()
                client = make_client(BOT_SESSION, self.settings)
                await client.connect()
        await client.start(bot_token=token)
        me = await client.get_me()
        self.bot_id = me.id
        self.client = client
        self.sender = TelethonSender(client)
        self.resources["bot_client"] = client
        client.add_event_handler(self._on_message, events.NewMessage(incoming=True))
        client.add_event_handler(self._on_callback, events.CallbackQuery())
        self.info.update({"state": "ok", "bot_username": getattr(me, "username", None)})
        log.info("bot connected as @%s", getattr(me, "username", "?"))

    def extra_loops(self) -> list:
        return [self._run_client(), self._outbox_loop()]

    async def teardown(self) -> None:
        if self.client is not None:
            try:
                await self.client.disconnect()
            except Exception:  # noqa: BLE001
                log.debug("disconnect failed", exc_info=True)

    # ------------------------------------------------------------------ loops
    async def _run_client(self) -> None:
        await self.client.run_until_disconnected()
        if not self.stop_event.is_set():
            raise ConnectionError("Telegram bot connection lost")

    async def _outbox_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                await self.deliver_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.exception("outbox loop error")
                self.info["last_outbox_error"] = f"{type(e).__name__}: {e}"[:300]
            await self._sleep(self.outbox_interval)

    async def deliver_once(self) -> dict[str, int]:
        if self.sender is None:
            return {}
        stats = await deliver_pending(self.sender.send, self.settings.telegram_owner_ids)
        self.stats["sent"] += stats.get("sent", 0)
        self.stats["failed"] += stats.get("failed", 0)
        self.info["outbox"] = dict(self.stats)
        return stats

    # ------------------------------------------------------------------ events
    async def _reply(self, chat_id: int, text: str) -> None:
        if not text or self.sender is None:
            return
        try:
            await self.sender.send(chat_id, text)
        except Exception as e:  # noqa: BLE001 - a failed reply must not kill the handler
            log.warning("reply to %s failed: %s", chat_id, type(e).__name__)

    async def _on_message(self, event: Any) -> None:
        try:
            if event.out or not event.is_private:
                return
            sender = await event.get_sender()
            is_bot = bool(getattr(sender, "bot", False))
            sender_id = getattr(sender, "id", None) or event.sender_id
            name = " ".join(p for p in (getattr(sender, "first_name", None), getattr(sender, "last_name", None)) if p)
            self.stats["in"] += 1
            reply = await route_message(
                sender_id=sender_id, chat_id=event.chat_id, text=event.raw_text or "", is_private=True,
                is_bot=is_bot, is_self=sender_id == self.bot_id, username=getattr(sender, "username", None),
                display_name=name or None)
            if reply:
                await self._reply(event.chat_id, reply)
        except Exception:  # noqa: BLE001
            log.exception("message handler failed")
            await self._reply(event.chat_id, "Maaf, terjadi kesalahan internal. Coba lagi sebentar lagi.")

    async def _on_callback(self, event: Any) -> None:
        try:
            if not event.is_private:
                await event.answer()
                return
            reply = await route_callback(sender_id=event.sender_id, chat_id=event.chat_id, data=event.data,
                                         is_private=True)
            try:
                await event.answer()
            except Exception:  # noqa: BLE001 - answering is cosmetic (removes the spinner)
                pass
            if reply:
                await self._reply(event.chat_id, reply)
        except Exception:  # noqa: BLE001
            log.exception("callback handler failed")
