"""Telethon client factory + configuration checks.

Two independent sessions live in settings.telegram_session_dir (data/telegram/):
  * bot.session  - the command bot (bot token login, non-interactive)
  * user.session - the user-client (created once by `python -m starlight_agent telegram-login`)

Session files are credentials: never log their content/path contents and never send them anywhere.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

from ...config import Settings, get_settings

BOT_SESSION = "bot"
USER_SESSION = "user"
LOGIN_HINT = "jalankan: python -m starlight_agent telegram-login"


def session_path(kind: str, settings: Settings | None = None) -> Path:
    settings = settings or get_settings()
    return settings.telegram_session_dir / f"{kind}.session"


def _api_missing(settings: Settings) -> str | None:
    if not settings.telegram_api_id or not settings.telegram_api_hash:
        return "TELEGRAM_API_ID / TELEGRAM_API_HASH belum diisi di .env"
    return None


def bot_configured(settings: Settings | None = None) -> str | None:
    settings = settings or get_settings()
    reason = _api_missing(settings)
    if reason:
        return reason
    if not settings.telegram_bot_token or ":" not in settings.telegram_bot_token:
        return "TELEGRAM_BOT_TOKEN belum diisi di .env (dari @BotFather)"
    if not settings.telegram_owner_ids:
        return "TELEGRAM_OWNER_IDS belum diisi di .env (ID numerik Telegram pemilik)"
    return None


def session_has_auth_key(path: Path) -> bool:
    """True if a Telethon SQLite session file holds an auth key (cheap, offline check).

    Authorisation itself is verified after connecting (is_user_authorized)."""
    if not path.is_file() or path.stat().st_size == 0:
        return False
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        try:
            row = conn.execute("SELECT auth_key FROM sessions LIMIT 1").fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return False
    return bool(row and row[0])


def user_configured(settings: Settings | None = None) -> str | None:
    settings = settings or get_settings()
    reason = _api_missing(settings)
    if reason:
        return reason
    if not session_has_auth_key(session_path(USER_SESSION, settings)):
        return f"Sesi user Telegram belum ada - {LOGIN_HINT}"
    return None


def make_client(kind: str, settings: Settings | None = None, *, receive_updates: bool = True):
    """Create (not connect) a TelethonClient for 'bot' or 'user'."""
    from telethon import TelegramClient  # lazy: pure modules never import telethon

    settings = settings or get_settings()
    settings.telegram_session_dir.mkdir(parents=True, exist_ok=True)
    return TelegramClient(
        str(session_path(kind, settings)),
        settings.telegram_api_id,
        settings.telegram_api_hash,
        device_model="Starlight Agent",
        system_version="Windows",
        app_version="starlight-agent",
        flood_sleep_threshold=60,      # Telethon sleeps automatically on FloodWait <= 60s
        connection_retries=10,
        retry_delay=5,
        auto_reconnect=True,
        receive_updates=receive_updates,
        entity_cache_limit=5000,
    )


def bot_id_from_token(token: str) -> int | None:
    head = token.split(":", 1)[0]
    return int(head) if head.isdigit() else None
