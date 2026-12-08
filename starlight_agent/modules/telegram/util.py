"""Small helpers shared by the telegram module (time display, text shaping, Telethon error sniffing).

Nothing here imports Telethon, so pure logic stays testable without it.
"""
from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone, tzinfo

from ...db import parse_iso, to_iso

MAX_MSG = 3900


def wib() -> tzinfo:
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo("Asia/Jakarta")
    except Exception:  # tzdata missing on Windows
        return timezone(timedelta(hours=7), "WIB")


def fmt_wib(iso: str | None, with_date: bool = True) -> str:
    dt = parse_iso(iso) if isinstance(iso, str) else iso
    if dt is None:
        return "-"
    local = dt.astimezone(wib())
    return local.strftime("%d-%m-%Y %H:%M WIB" if with_date else "%H:%M WIB")


def wib_day_bounds(d: date) -> tuple[str, str]:
    """UTC ISO bounds [start, end) of a calendar day in WIB."""
    start = datetime.combine(d, time.min, tzinfo=wib())
    return to_iso(start), to_iso(start + timedelta(days=1))


def parse_user_date(s: str) -> date | None:
    """Accept 'YYYY-MM-DD', 'DD-MM-YYYY', 'DD/MM/YYYY', 'DD/MM' (current year)."""
    s = s.strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    m = re.fullmatch(r"(\d{1,2})[/-](\d{1,2})", s)
    if m:
        try:
            return date(datetime.now(wib()).year, int(m.group(2)), int(m.group(1)))
        except ValueError:
            return None
    return None


def ago_days(iso: str | None, now: datetime | None = None) -> int | None:
    dt = parse_iso(iso)
    if dt is None:
        return None
    now = now or datetime.now(timezone.utc)
    return max(0, (now - dt).days)


def short(text: str | None, n: int = 60) -> str:
    t = " ".join((text or "").split())
    return t if len(t) <= n else t[: n - 1] + "…"


def chunk_text(text: str, size: int = MAX_MSG) -> list[str]:
    """Split on line boundaries where possible."""
    if len(text) <= size:
        return [text]
    out, buf = [], ""
    for line in text.splitlines(keepends=True):
        while len(line) > size:
            if buf:
                out.append(buf)
                buf = ""
            out.append(line[:size])
            line = line[size:]
        if len(buf) + len(line) > size:
            out.append(buf)
            buf = ""
        buf += line
    if buf:
        out.append(buf)
    return out


_SINGLE_STAR = re.compile(r"(?<![*\w])\*(?!\*)([^*\n]+?)(?<!\*)\*(?![*\w])")


def to_telethon_md(text: str) -> str:
    """Our texts use Telegram-classic *bold*; Telethon's markdown wants **bold**."""
    return _SINGLE_STAR.sub(r"**\1**", text)


def flood_seconds(exc: BaseException) -> int | None:
    """Seconds to wait if exc is a Telegram FloodWait (Telethon FloodWaitError & friends)."""
    if "FloodWait" in type(exc).__name__ or "FloodPremiumWait" in type(exc).__name__:
        try:
            return int(getattr(exc, "seconds", 0) or 0)
        except (TypeError, ValueError):
            return 0
    return None


def is_connection_error(exc: BaseException) -> bool:
    import asyncio

    return isinstance(exc, (ConnectionError, OSError, asyncio.TimeoutError)) and flood_seconds(exc) is None
