"""Display helpers: users see Asia/Jakarta (WIB) time; storage stays UTC ISO.

tzdata is not installed on this Windows venv, so ZoneInfo('Asia/Jakarta') may be missing -> fall back
to a fixed UTC+7 offset (Indonesia has no DST, so this is exact).
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone, tzinfo

from ...db import parse_iso


def _load_wib() -> tzinfo:
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo("Asia/Jakarta")
    except Exception:  # ZoneInfoNotFoundError / missing tzdata
        return timezone(timedelta(hours=7), "WIB")


WIB: tzinfo = _load_wib()


def now_wib() -> datetime:
    return datetime.now(timezone.utc).astimezone(WIB)


def today_wib() -> date:
    return now_wib().date()


def fmt_wib(iso: str | None, with_date: bool = True) -> str:
    """'2026-12-08T01:02:03+00:00' -> '08-12-2026 08:02 WIB' (or '-' if empty/invalid)."""
    try:
        dt = parse_iso(iso)
    except (TypeError, ValueError):
        return "-"
    if dt is None:
        return "-"
    local = dt.astimezone(WIB)
    return local.strftime("%d-%m-%Y %H:%M WIB" if with_date else "%H:%M WIB")


def age_seconds(iso: str | None, now: datetime | None = None) -> float | None:
    try:
        dt = parse_iso(iso)
    except (TypeError, ValueError):
        return None
    if dt is None:
        return None
    return ((now or datetime.now(timezone.utc)) - dt).total_seconds()


def human_age(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    s = max(0, int(seconds))
    if s < 60:
        return f"{s} dtk"
    if s < 3600:
        return f"{s // 60} mnt"
    if s < 86400:
        return f"{s // 3600} jam {s % 3600 // 60} mnt"
    return f"{s // 86400} hari"
