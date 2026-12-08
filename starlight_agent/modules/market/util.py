"""Small shared helpers for the market + paper modules (time display, number formatting, symbols)."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone, tzinfo

from ...db import parse_iso


def _wib() -> tzinfo:
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo("Asia/Jakarta")
    except Exception:  # tzdata missing on Windows -> Indonesia has no DST, fixed UTC+7 is exact
        return timezone(timedelta(hours=7), "WIB")


WIB = _wib()


def now_ms() -> int:
    return int(datetime.now(timezone.utc).timestamp() * 1000)


def ms_to_iso(ms: int | None) -> str | None:
    if ms is None:
        return None
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat()


def iso_to_ms(s: str | None) -> int | None:
    dt = parse_iso(s)
    return int(dt.timestamp() * 1000) if dt else None


def fmt_wib(value: str | datetime | int | None, with_date: bool = True) -> str:
    """UTC ISO / datetime / epoch-ms -> 'dd/mm HH:MM WIB'."""
    if value is None or value == "":
        return "-"
    if isinstance(value, int):
        dt = datetime.fromtimestamp(value / 1000, tz=timezone.utc)
    elif isinstance(value, str):
        dt = parse_iso(value)
        if dt is None:
            return "-"
    else:
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    local = dt.astimezone(WIB)
    return local.strftime("%d/%m %H:%M WIB" if with_date else "%H:%M WIB")


def fmt_price(x: float | None) -> str:
    if x is None:
        return "-"
    ax = abs(x)
    if ax >= 1000:
        return f"{x:,.2f}"
    if ax >= 1:
        return f"{x:,.4f}".rstrip("0").rstrip(".")
    if ax == 0:
        return "0"
    return f"{x:.8f}".rstrip("0").rstrip(".")


def fmt_big(x: float | None) -> str:
    if x is None:
        return "-"
    ax = abs(x)
    for div, suf in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if ax >= div:
            return f"{x / div:,.2f}{suf}"
    return f"{x:,.2f}"


def fmt_pct(x: float | None, digits: int = 2, signed: bool = True) -> str:
    if x is None:
        return "-"
    return f"{x:+.{digits}f}%" if signed else f"{x:.{digits}f}%"


def fmt_usd(x: float | None) -> str:
    if x is None:
        return "-"
    return f"{'-' if x < 0 else ''}${abs(x):,.2f}"


_SYM_RE = re.compile(r"[^A-Z0-9]")
_QUOTES = ("USDT", "USDC", "USD", "PERP")


def normalize_symbol(s: str) -> str:
    """'btc' -> 'BTCUSDT', 'eth/usdt' -> 'ETHUSDT', 'SOLUSDT' -> 'SOLUSDT'."""
    s = _SYM_RE.sub("", (s or "").upper())
    if not s:
        return s
    if s.endswith("PERP"):
        s = s[:-4]
        if not s.endswith("USDT"):
            s += "USDT"
        return s
    if not any(s.endswith(q) for q in _QUOTES):
        s += "USDT"
    return s
