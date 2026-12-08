"""Search over stored monitored-group messages (telegram_messages).

Filters: keyword (all words must appear), date range (WIB calendar days or last N days), sender
(name substring or numeric id), chat (id or title substring), crypto asset.

Asset matching: 'BTC' matches BTC, btc, #BTC, $BTC, BTCUSDT, BTC/USDT, BTC-USDT, BTC.P, BTCUSDT.P
but not BTCDOM or WBTC. Tickers that are also ordinary words (ONE, OP, NEAR, LINK, ...) only match
bare when written in upper case, or in any case with a #/$ prefix or a quote suffix.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any

from ...db import query, to_iso
from .util import parse_user_date, wib_day_bounds

QUOTES = ("USDT", "USDC", "BUSD", "FDUSD", "USD", "IDR", "BTC", "ETH", "PERP")
# tickers that collide with common English/Indonesian words
AMBIGUOUS = {
    "ONE", "OP", "NEAR", "LINK", "DOT", "SAND", "GAS", "COMP", "MASK", "ID", "SUN", "APE", "CAKE", "GMT",
    "ATOM", "BAND", "CELO", "COTI", "DASH", "EOS", "FLOW", "GALA", "GLM", "HOT", "ICP", "IOTA", "JOE", "KEY",
    "LOOM", "MANA", "MOVE", "NOT", "OM", "ONT", "PEOPLE", "POND", "RAY", "RARE", "REN", "ROSE", "SAFE",
    "STORJ", "SUPER", "TIA", "TON", "TRU", "TURBO", "UNI", "USUAL", "WIN", "XAI", "ZRO", "AI", "ME", "IO",
    "PORTAL", "ACE", "ALT", "BOME", "DOGS", "HOOK", "JUP", "MAGIC", "MEME", "PIXEL", "SAGA", "SCR", "STRK",
    "BAN", "BANANA", "CAT", "DOG", "GOAT", "MOODENG", "NEIRO", "PNUT", "SUI", "AR", "C98", "API3", "CHESS",
    "SIGN", "AVAIL", "PUMP", "HYPE", "BIO", "VANA", "MOVR", "KAS", "BAT", "TAO", "JTO", "LIT",
}

_QUOTE_RX = "|".join(sorted(QUOTES, key=len, reverse=True))


def normalise_asset(asset: str) -> str:
    """'#btc' -> 'BTC', 'BTCUSDT' -> 'BTC', 'btc/usdt' -> 'BTC', 'BTCUSDT.P' -> 'BTC'."""
    a = asset.strip().upper().lstrip("#$")
    a = re.sub(r"\.P$", "", a)
    m = re.fullmatch(rf"([A-Z0-9]{{2,15}}?)[/\-_ ]?(?:{_QUOTE_RX})", a)
    if m and m.group(1):
        return m.group(1)
    return re.sub(r"[^A-Z0-9]", "", a)


def asset_pattern(asset: str) -> re.Pattern[str]:
    base = re.escape(normalise_asset(asset))
    suffix = rf"(?:[/\-_ ]?(?:{_QUOTE_RX}))?(?:\.P)?"
    # boundaries: not preceded/followed by an alnum (so WBTC / BTCDOM do not match)
    return re.compile(rf"(?<![A-Za-z0-9])(?P<pre>[#$])?{base}(?P<suf>{suffix})(?![A-Za-z0-9])", re.IGNORECASE)


def text_mentions_asset(text: str | None, asset: str) -> bool:
    if not text:
        return False
    base = normalise_asset(asset)
    if not base:
        return False
    for m in asset_pattern(base).finditer(text):
        token = m.group(0)
        if m.group("pre") or m.group("suf"):
            return True
        if base not in AMBIGUOUS:
            return True
        if token.upper() == token:   # ambiguous ticker: bare form must be written in caps
            return True
    return False


@dataclass
class SearchQuery:
    keyword: str | None = None
    asset: str | None = None
    sender: str | None = None
    chat: str | None = None
    date_from: str | None = None     # user date (WIB) e.g. 2026-12-01 or 01-12-2026
    date_to: str | None = None       # inclusive
    days: int | None = None          # last N days (alternative to date_from)
    limit: int = 20
    errors: list[str] = field(default_factory=list)

    def bounds(self, now: datetime | None = None) -> tuple[str | None, str | None]:
        now = now or datetime.now(timezone.utc)
        lo = hi = None
        if self.days:
            lo = to_iso(now - timedelta(days=self.days))
        if self.date_from:
            d = parse_user_date(self.date_from)
            if d is None:
                self.errors.append(f"tanggal awal '{self.date_from}' tidak dikenali")
            else:
                lo = wib_day_bounds(d)[0]
        if self.date_to:
            d = parse_user_date(self.date_to)
            if d is None:
                self.errors.append(f"tanggal akhir '{self.date_to}' tidak dikenali")
            else:
                hi = wib_day_bounds(d)[1]
        return lo, hi


def search_messages(q: SearchQuery, *, now: datetime | None = None, scan_cap: int = 5000) -> list[dict[str, Any]]:
    """Return matching messages, newest first, joined with chat titles."""
    lo, hi = q.bounds(now)
    sql = ("SELECT m.id, m.chat_id, m.message_id, m.sender_id, m.sender_name, m.date, m.text, m.edit_date, "
           "m.is_deleted, m.has_signal, COALESCE(c.title, g.title) AS chat_title "
           "FROM telegram_messages m LEFT JOIN telegram_chats c ON c.chat_id=m.chat_id "
           "LEFT JOIN monitored_groups g ON g.chat_id=m.chat_id WHERE m.text IS NOT NULL AND m.text != ''")
    params: list[Any] = []
    if lo:
        sql += " AND m.date >= ?"
        params.append(lo)
    if hi:
        sql += " AND m.date < ?"
        params.append(hi)
    words = [w for w in (q.keyword or "").split() if w]
    for w in words:
        sql += " AND m.text LIKE ? ESCAPE '\\'"
        params.append("%" + w.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
    if q.sender:
        s = q.sender.strip().lstrip("@")
        if s.lstrip("-").isdigit():
            sql += " AND m.sender_id = ?"
            params.append(int(s))
        else:
            sql += " AND m.sender_name LIKE ?"
            params.append(f"%{s}%")
    if q.chat:
        c = q.chat.strip()
        if c.lstrip("-").isdigit():
            cid = int(c)
            sql += " AND (m.chat_id = ? OR m.chat_id = ?)"
            params.extend([cid, int(f"-100{cid}") if cid > 0 else cid])
        else:
            sql += " AND (c.title LIKE ? OR g.title LIKE ?)"
            params.extend([f"%{c}%", f"%{c}%"])
    base = normalise_asset(q.asset) if q.asset else None
    if base:
        sql += " AND m.text LIKE ?"
        params.append(f"%{base}%")   # SQLite LIKE is ASCII case-insensitive; exact check below
    sql += " ORDER BY m.date DESC LIMIT ?"
    params.append(scan_cap if base else max(1, q.limit))
    out = []
    for r in query(sql, tuple(params)):
        if base and not text_mentions_asset(r["text"], base):
            continue
        out.append(dict(r))
        if len(out) >= q.limit:
            break
    return out
