"""Interactive first login of the Telegram user-client (CLI only, never inside a worker).

    python -m starlight_agent telegram-login

Asks for the phone (or uses TELEGRAM_PHONE), the login code and, if enabled, the 2FA password
(hidden input). Creates data/telegram/user.session. Nothing typed here is logged or stored
except by Telethon inside the session file.
"""
from __future__ import annotations

import asyncio
import getpass
import logging

from ...config import get_settings
from .client import USER_SESSION, make_client, session_path

log = logging.getLogger("telegram.login")


async def _login() -> int:
    settings = get_settings()
    if not settings.telegram_api_id or not settings.telegram_api_hash:
        print("TELEGRAM_API_ID / TELEGRAM_API_HASH belum diisi di .env (ambil dari https://my.telegram.org).")
        return 2
    client = make_client(USER_SESSION, settings, receive_updates=False)
    try:
        await client.connect()
        if await client.is_user_authorized():
            me = await client.get_me()
            print(f"Sudah login sebagai {getattr(me, 'first_name', '') or ''} (id {me.id}). Tidak ada yang diubah.")
            return 0

        def ask_phone() -> str:
            if settings.telegram_phone:
                print(f"Memakai nomor dari TELEGRAM_PHONE: {settings.telegram_phone[:4]}****")
                return settings.telegram_phone
            return input("Nomor telepon Telegram (format +62...): ").strip()

        def ask_code() -> str:
            return input("Kode login dari Telegram: ").strip()

        def ask_password() -> str:
            return getpass.getpass("Password verifikasi 2 langkah (tidak ditampilkan): ")

        await client.start(phone=ask_phone, code_callback=ask_code, password=ask_password, max_attempts=3)
        me = await client.get_me()
        print(f"Login berhasil sebagai {getattr(me, 'first_name', '') or ''} (id {me.id}).")
        print(f"Sesi disimpan di {session_path(USER_SESSION, settings)} - JANGAN dibagikan ke siapa pun.")
        print("Worker telegram_user akan memakai sesi ini otomatis (restart supervisor bila sedang berjalan).")
        return 0
    except (KeyboardInterrupt, EOFError):
        print("\nDibatalkan.")
        return 1
    except Exception as e:  # noqa: BLE001
        print(f"Login gagal: {type(e).__name__}: {str(e)[:200]}")
        log.error("telegram login failed: %s", type(e).__name__)
        return 1
    finally:
        try:
            await client.disconnect()
        except Exception:  # noqa: BLE001
            pass


def interactive_login() -> int:
    return asyncio.run(_login())
