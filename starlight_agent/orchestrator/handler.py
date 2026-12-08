"""Entry points used by the Telegram bot worker (contract #1).

    handle_incoming(telegram_user_id, chat_id, text, username=None, display_name=None) -> str | None
    handle_callback(telegram_user_id, chat_id, data) -> str | None

Both return an immediate short reply (ack, help, confirmation prompt, denial) or None. Long results
arrive later through the notifications outbox (the worker that runs the task calls core.notify).
They never raise: any internal error becomes a short Indonesian error message.
"""
from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import parse_qsl

from ..config import get_settings
from ..core import tasks as taskq
from ..core.activity import activity, audit
from ..core.notify import notify
from ..core.permissions import User, get_or_provision_user
from ..core.ratelimit import TokenBucket
from ..core.settings_store import get_setting
from .dispatch import DispatchOutcome, enqueue_command
from .intent import Intent, parse_intent, strip_wake_words
from .registry import get_registry

log = logging.getLogger("handler")

MAX_LOGGED_TEXT = 200
HELP_INLINE_MAX = 3800

_CONFIRM_RE = re.compile(r"^\s*(ya|yes|y|ok|oke|confirm|konfirmasi|setuju|lanjut|jalankan)\s*[:#]?\s*(\d{6})\s*[.!]?\s*$", re.I)
_REJECT_RE = re.compile(r"^\s*(batal|batalkan|tidak|gak|nggak|no|cancel|tolak|reject|jangan)\s*[:#]?\s*(\d{6})\s*[.!]?\s*$", re.I)
_HELP_RE = re.compile(r"^\s*/?(start|help|bantuan|menu|panduan)(?:@\w+)?(?:\s+(\w+))?\s*[?.!]*\s*$", re.I)

_bucket: TokenBucket | None = None
_bucket_rate: float | None = None
_stranger_bucket = TokenBucket(rate_per_minute=3, burst=3)
_ai_client = None


def get_ai_client():
    """AI client for intent parsing, or None when AI is disabled (tests monkeypatch this)."""
    global _ai_client
    settings = get_settings()
    if not settings.ai_enabled:
        return None
    if _ai_client is None or _ai_client.settings is not settings:
        from ..ai.claude import AIClient

        _ai_client = AIClient(settings)   # reused: keeps one HTTP connection pool
    return _ai_client


def _user_bucket() -> TokenBucket:
    global _bucket, _bucket_rate
    try:
        rate = float(get_setting("ratelimit.commands_per_minute") or 20)
    except (TypeError, ValueError):
        rate = 20.0
    rate = max(1.0, rate)
    if _bucket is None or _bucket_rate != rate:
        _bucket, _bucket_rate = TokenBucket(rate_per_minute=rate), rate
    return _bucket


def reset_rate_limits() -> None:
    global _bucket, _bucket_rate, _stranger_bucket
    _bucket, _bucket_rate = None, None
    _stranger_bucket = TokenBucket(rate_per_minute=3, burst=3)


def _short(text: str) -> str:
    text = (text or "").replace("\n", " ").strip()
    return text if len(text) <= MAX_LOGGED_TEXT else text[:MAX_LOGGED_TEXT] + "…"


def _log(user: User | None, actor: str, action: str, text: str, data: dict[str, Any] | None = None,
         level: str = "info") -> None:
    activity("core", action, _short(text), level=level, actor=user.actor if user else actor, data=data)


def _unauthorized(telegram_user_id: int, username: str | None, what: str) -> str | None:
    actor = f"tg:{telegram_user_id}"
    if not _stranger_bucket.allow(actor):
        return None  # don't let strangers flood the DB / chat
    audit(actor, "telegram.access", "denied", target=what, details={"username": username})
    activity("core", "unauthorized", f"Akses ditolak untuk Telegram ID {telegram_user_id}", level="warning",
             actor=actor)
    return (f"⛔ Maaf, Anda tidak diizinkan memakai Starlight.\n"
            f"ID Telegram Anda: {telegram_user_id}\n"
            f"Jika ini akun Anda sendiri, tambahkan ID ini ke TELEGRAM_OWNER_IDS.")


def _help(user: User, chat_id: int, area: str | None) -> str:
    from ..modules.system.helptext import build_help

    text = build_help(get_registry(), user, area)
    if len(text) <= HELP_INLINE_MAX:
        return text
    notify(text, chat_id=chat_id)
    return "📖 Daftar perintah lengkap saya kirim dalam beberapa pesan."


def _decide(user: User, token: str, approve: bool) -> str:
    ok, msg = taskq.decide_confirmation(token, user.id, approve)
    audit(user.actor, "confirmation.confirm" if approve else "confirmation.reject",
          "success" if ok else "failure", target=token)
    if ok:
        row = None
        try:
            from ..db import query_one

            row = query_one("SELECT c.task_id, c.summary FROM confirmations c WHERE c.token=?", (token,))
        except Exception:
            pass
        suffix = f" (task #{row['task_id']})" if row else ""
        return ("✅ " if approve else "✖ ") + msg + suffix
    return "⚠️ " + msg


def _outcome_reply(user: User, chat_id: int, command: str, outcome: DispatchOutcome) -> str:
    cmd = get_registry().get(command)
    summary = cmd.summary if cmd else command
    if outcome.status == "queued":
        return f"⏳ Siap, sedang diproses: {summary} (task #{outcome.task_id})"
    if outcome.status == "awaiting_confirmation":
        buttons = [[{"text": "✅ Ya, jalankan", "data": f"confirm:{outcome.token}"},
                    {"text": "✖ Batal", "data": f"reject:{outcome.token}"}]]
        notify(outcome.message, chat_id=chat_id, buttons=buttons)
        return (f"⚠️ Perlu konfirmasi untuk: {summary}.\n"
                f"Tekan tombol di pesan berikut, atau balas *YA {outcome.token}* / *BATAL {outcome.token}*.")
    if outcome.status == "denied":
        return "⛔ " + outcome.message
    return "⚠️ " + outcome.message


def _run_command(user: User, chat_id: int, command: str, params: dict[str, Any], text: str,
                 intent: Intent | None = None) -> str:
    outcome = enqueue_command(user, command, params, reply_chat_id=chat_id)
    _log(user, user.actor, "command", text,
         data={"command": command, "outcome": outcome.status, "task_id": outcome.task_id,
               "source": intent.source if intent else "callback",
               "confidence": intent.confidence if intent else 1.0})
    return _outcome_reply(user, chat_id, command, outcome)


async def handle_incoming(telegram_user_id: int, chat_id: int, text: str, username: str | None = None,
                          display_name: str | None = None) -> str | None:
    try:
        return await _handle_incoming(telegram_user_id, chat_id, text or "", username, display_name)
    except Exception:
        log.exception("handle_incoming failed")
        try:
            activity("core", "handler_error", "Gagal memproses pesan masuk", level="error",
                     actor=f"tg:{telegram_user_id}")
        except Exception:
            pass
        return "❌ Maaf, terjadi kesalahan internal. Coba lagi sebentar lagi."


async def _handle_incoming(telegram_user_id: int, chat_id: int, text: str, username: str | None,
                           display_name: str | None) -> str | None:
    user = get_or_provision_user(telegram_user_id, username, display_name)
    if user is None:
        return _unauthorized(telegram_user_id, username, "message")
    if not _user_bucket().allow(user.actor):
        audit(user.actor, "ratelimit", "denied", target="message")
        _log(user, user.actor, "rate_limited", text, level="warning")
        return "⏳ Terlalu banyak perintah dalam waktu singkat. Tunggu sebentar lalu coba lagi."

    cleaned = strip_wake_words(text)

    m = _CONFIRM_RE.match(cleaned) or _REJECT_RE.match(cleaned)
    if m:
        approve = bool(_CONFIRM_RE.match(cleaned))
        reply = _decide(user, m.group(2), approve)
        _log(user, user.actor, "confirmation", f"{'YA' if approve else 'BATAL'} {m.group(2)}")
        return reply

    hm = _HELP_RE.match(cleaned)
    if hm:
        _log(user, user.actor, "help", cleaned)
        return _help(user, chat_id, hm.group(2))

    intent = await parse_intent(cleaned, get_registry(), get_ai_client())
    if intent.reply:
        _log(user, user.actor, "chat", text, data={"source": intent.source})
        return intent.reply
    if intent.command:
        return _run_command(user, chat_id, intent.command, intent.params, text, intent)
    _log(user, user.actor, "clarification", text, data={"source": intent.source, "confidence": intent.confidence})
    return "🤔 " + (intent.clarification or "Maaf, saya tidak mengerti. Ketik /help untuk daftar perintah.")


async def handle_callback(telegram_user_id: int, chat_id: int, data: str) -> str | None:
    try:
        return await _handle_callback(telegram_user_id, chat_id, data or "")
    except Exception:
        log.exception("handle_callback failed")
        return "❌ Maaf, terjadi kesalahan internal."


async def _handle_callback(telegram_user_id: int, chat_id: int, data: str) -> str | None:
    user = get_or_provision_user(telegram_user_id)
    if user is None:
        return _unauthorized(telegram_user_id, None, "callback")
    if not _user_bucket().allow(user.actor):
        audit(user.actor, "ratelimit", "denied", target="callback")
        return "⏳ Terlalu banyak permintaan. Tunggu sebentar."
    kind, _, arg = data.partition(":")
    kind = kind.strip().lower()
    arg = arg.strip()
    if kind in ("confirm", "reject") and re.fullmatch(r"\d{6}", arg):
        reply = _decide(user, arg, kind == "confirm")
        _log(user, user.actor, "confirmation", f"callback {kind} {arg}")
        return reply
    if kind == "cmd" and arg:
        name, _, query = arg.partition("?")
        params: dict[str, Any] = dict(parse_qsl(query)) if query else {}
        name = name.strip()
        cmd = get_registry().get(name)
        if cmd is None:  # hidden follow-up commands are allowed: buttons are produced by our own workers
            return "⚠️ Perintah pada tombol ini tidak dikenal."
        return _run_command(user, chat_id, name, params, f"[tombol] {name}")
    _log(user, user.actor, "callback_unknown", f"callback {kind}", level="warning")
    return "⚠️ Tombol ini tidak dikenal atau sudah kedaluwarsa."
