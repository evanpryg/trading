"""Telegram chat inventory: dialog -> ChatInfo mapping, categorisation, DB sync and queries.

Mapping/categorisation are pure; DB helpers use the shared SQLite. ``sync_dialogs`` takes any
object with an async ``iter_dialogs`` (a Telethon client or a test fake).
"""
from __future__ import annotations

import asyncio
import difflib
import logging
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from ...core.settings_store import get_setting, set_setting
from ...db import dumps, execute, loads, parse_iso, query, query_one, to_iso, transaction, utcnow
from .spam import score_chat

log = logging.getLogger("telegram.chats")

CHAT_TYPES = ("user", "bot", "group", "supergroup", "channel")
GROUP_TYPES = ("group", "supergroup", "channel")
CATEGORY_LABELS = {
    "personal": "Pribadi",
    "bot": "Bot",
    "group": "Grup",
    "channel": "Channel",
    "spam_candidate": "Kandidat spam",
    "inactive": "Tidak aktif",
}
TYPE_LABELS = {"user": "pribadi", "bot": "bot", "group": "grup", "supergroup": "grup", "channel": "channel"}


@dataclass
class ChatInfo:
    chat_id: int
    type: str
    title: str = ""
    username: str | None = None
    is_contact: bool = False
    unread_count: int = 0
    last_message_at: str | None = None
    last_message_preview: str | None = None
    last_message_out: bool = False
    is_scam: bool = False
    is_fake: bool = False
    is_verified: bool = False
    is_deleted_account: bool = False
    is_self: bool = False
    is_monitored: bool = False


# --------------------------------------------------------------------------- mapping (pure)

def entity_type(entity: Any) -> str | None:
    """Telethon entity class -> our chat type. Duck-typed by class name (no telethon import)."""
    cls = type(entity).__name__
    if cls in ("User", "UserEmpty"):
        return "bot" if getattr(entity, "bot", False) else "user"
    if cls in ("Chat", "ChatForbidden", "ChatEmpty"):
        return "group"
    if cls in ("Channel", "ChannelForbidden"):
        return "supergroup" if getattr(entity, "megagroup", False) or getattr(entity, "gigagroup", False) else "channel"
    return None


def display_name(entity: Any) -> str:
    if entity is None:
        return ""
    title = getattr(entity, "title", None)
    if title:
        return str(title)
    parts = [getattr(entity, "first_name", None) or "", getattr(entity, "last_name", None) or ""]
    name = " ".join(p for p in parts if p).strip()
    if name:
        return name
    uname = getattr(entity, "username", None)
    return f"@{uname}" if uname else ""


def dialog_to_chatinfo(dialog: Any) -> ChatInfo | None:
    ent = getattr(dialog, "entity", None)
    ctype = entity_type(ent)
    if ctype is None:
        return None
    msg = getattr(dialog, "message", None)
    date = getattr(msg, "date", None) if msg is not None else None
    if isinstance(date, datetime):
        last_at = to_iso(date)
    else:
        last_at = None
    text = getattr(msg, "message", None) if msg is not None else None
    return ChatInfo(
        chat_id=int(dialog.id),
        type=ctype,
        title=(getattr(dialog, "name", None) or display_name(ent) or "")[:200],
        username=getattr(ent, "username", None),
        is_contact=bool(getattr(ent, "contact", False)),
        unread_count=int(getattr(dialog, "unread_count", 0) or 0),
        last_message_at=last_at,
        last_message_preview=(text or "")[:300] or None,
        last_message_out=bool(getattr(msg, "out", False)) if msg is not None else False,
        is_scam=bool(getattr(ent, "scam", False)),
        is_fake=bool(getattr(ent, "fake", False)),
        is_verified=bool(getattr(ent, "verified", False)),
        is_deleted_account=bool(getattr(ent, "deleted", False)),
        is_self=bool(getattr(ent, "is_self", False)),
    )


def categorise(chat: ChatInfo, *, now: datetime | None = None, inactive_days: int = 60,
               spam_threshold: float = 0.6, spam_ignored: bool = False) -> tuple[str, float, list[str]]:
    """Return (category, spam_score, spam_reasons)."""
    now = now or datetime.now(timezone.utc)
    verdict = score_chat(chat)
    if not chat.is_monitored and not spam_ignored and verdict.is_candidate(spam_threshold):
        return "spam_candidate", verdict.score, verdict.reasons
    last = parse_iso(chat.last_message_at)
    if not chat.is_monitored and not chat.is_self and (
            chat.is_deleted_account or last is None or now - last > timedelta(days=inactive_days)):
        return "inactive", verdict.score, verdict.reasons
    base = {"user": "personal", "bot": "bot", "group": "group", "supergroup": "group", "channel": "channel"}
    return base.get(chat.type, "personal"), verdict.score, verdict.reasons


# --------------------------------------------------------------------------- DB

def monitored_ids() -> set[int]:
    return {r["chat_id"] for r in query("SELECT chat_id FROM monitored_groups WHERE enabled=1")}


def upsert_chats(chats: list[ChatInfo], *, now: datetime | None = None, full_sync: bool = False,
                 sync_started: str | None = None) -> dict[str, int]:
    """Write chats to telegram_chats with categories. With full_sync, chats not seen in this sync
    are marked deleted (they disappeared from the account's dialog list)."""
    now = now or datetime.now(timezone.utc)
    inactive_days = int(get_setting("telegram.inactive_days") or 60)
    threshold = float(get_setting("telegram.spam_threshold") or 0.6)
    monitored = monitored_ids()
    ignored = {r["chat_id"] for r in query("SELECT chat_id FROM telegram_chats WHERE spam_ignored=1")}
    stamp = utcnow()
    counts: dict[str, int] = {}
    with transaction() as conn:
        for c in chats:
            c.is_monitored = c.chat_id in monitored
            cat, score, reasons = categorise(c, now=now, inactive_days=inactive_days, spam_threshold=threshold,
                                             spam_ignored=c.chat_id in ignored)
            counts[cat] = counts.get(cat, 0) + 1
            conn.execute(
                """
                INSERT INTO telegram_chats(chat_id, type, title, username, is_contact, unread_count,
                    last_message_at, last_message_preview, last_message_out, category, spam_score, spam_reasons,
                    is_monitored, is_deleted, deleted_at, first_seen_at, last_synced_at, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,0,NULL,?,?,?)
                ON CONFLICT(chat_id) DO UPDATE SET type=excluded.type, title=excluded.title,
                    username=excluded.username, is_contact=excluded.is_contact, unread_count=excluded.unread_count,
                    last_message_at=excluded.last_message_at, last_message_preview=excluded.last_message_preview,
                    last_message_out=excluded.last_message_out, category=excluded.category,
                    spam_score=excluded.spam_score, spam_reasons=excluded.spam_reasons,
                    is_monitored=excluded.is_monitored, is_deleted=0, deleted_at=NULL,
                    last_synced_at=excluded.last_synced_at, updated_at=excluded.updated_at
                """,
                (c.chat_id, c.type, c.title, c.username, int(c.is_contact), c.unread_count, c.last_message_at,
                 c.last_message_preview, int(c.last_message_out), cat, score, dumps(reasons), int(c.is_monitored),
                 stamp, stamp, stamp),
            )
            if c.is_monitored and c.title:
                conn.execute("UPDATE monitored_groups SET title=? WHERE chat_id=?", (c.title, c.chat_id))
        if full_sync and sync_started:
            # Gone = not in this full dialog list. Compared by id, not by timestamp: two syncs inside one
            # clock tick (Windows ~15 ms) would otherwise look identical.
            seen = {c.chat_id for c in chats}
            gone = [r["chat_id"] for r in conn.execute("SELECT chat_id FROM telegram_chats WHERE is_deleted=0")
                    if r["chat_id"] not in seen]
            conn.executemany("UPDATE telegram_chats SET is_deleted=1, deleted_at=?, updated_at=? WHERE chat_id=?",
                             [(stamp, stamp, cid) for cid in gone])
            counts["_gone"] = len(gone)
    return counts


_sync_lock: asyncio.Lock | None = None


def sync_lock() -> asyncio.Lock:
    """One dialog sync at a time per process (periodic tick vs. telegram.sync command)."""
    global _sync_lock
    if _sync_lock is None:
        _sync_lock = asyncio.Lock()
    return _sync_lock


async def sync_dialogs(client: Any, *, max_dialogs: int = 5000, page_size: int = 100,
                       page_pause: float = 1.0) -> dict[str, Any]:
    """Fetch the account's dialogs politely and store them. Returns a summary dict."""
    started = utcnow()
    chats: list[ChatInfo] = []
    n = 0
    truncated = False
    async for dialog in client.iter_dialogs(ignore_migrated=True):
        n += 1
        info = dialog_to_chatinfo(dialog)
        if info is not None:
            chats.append(info)
        if n >= max_dialogs:
            truncated = True
            break
        if n % page_size == 0 and page_pause > 0:
            await asyncio.sleep(page_pause)   # Telethon fetches the next page lazily: pause between pages
    counts = upsert_chats(chats, full_sync=not truncated, sync_started=started)
    set_setting("telegram.last_sync_at", utcnow(), by="telegram_user")
    return {"dialogs": n, "stored": len(chats), "truncated": truncated, "categories": counts,
            "synced_at": utcnow()}


def last_sync_at() -> str | None:
    v = get_setting("telegram.last_sync_at")
    return v if isinstance(v, str) else None


def recategorise_all(now: datetime | None = None) -> dict[str, int]:
    """Re-run categorisation on stored chats (e.g. after a threshold change or monitor change)."""
    rows = query("SELECT * FROM telegram_chats WHERE is_deleted=0")
    infos = [row_to_chatinfo(r) for r in rows]
    if not infos:
        return {}
    now = now or datetime.now(timezone.utc)
    inactive_days = int(get_setting("telegram.inactive_days") or 60)
    threshold = float(get_setting("telegram.spam_threshold") or 0.6)
    monitored = monitored_ids()
    counts: dict[str, int] = {}
    with transaction() as conn:
        for c, r in zip(infos, rows):
            c.is_monitored = c.chat_id in monitored
            cat, score, reasons = categorise(c, now=now, inactive_days=inactive_days, spam_threshold=threshold,
                                             spam_ignored=bool(r["spam_ignored"]))
            counts[cat] = counts.get(cat, 0) + 1
            conn.execute("UPDATE telegram_chats SET category=?, spam_score=?, spam_reasons=?, is_monitored=? "
                         "WHERE chat_id=?", (cat, score, dumps(reasons), int(c.is_monitored), c.chat_id))
    return counts


def row_to_chatinfo(r) -> ChatInfo:
    return ChatInfo(
        chat_id=r["chat_id"], type=r["type"], title=r["title"] or "", username=r["username"],
        is_contact=bool(r["is_contact"]), unread_count=r["unread_count"] or 0,
        last_message_at=r["last_message_at"], last_message_preview=r["last_message_preview"],
        last_message_out=bool(r["last_message_out"]), is_monitored=bool(r["is_monitored"]),
    )


def chat_row(chat_id: int) -> dict | None:
    r = query_one("SELECT * FROM telegram_chats WHERE chat_id=?", (chat_id,))
    if r is None:
        return None
    d = dict(r)
    d["spam_reasons"] = loads(d.get("spam_reasons"), []) or []
    return d


def chats_summary() -> dict[str, Any]:
    rows = query("SELECT category, type, COUNT(*) AS n, SUM(unread_count) AS unread FROM telegram_chats "
                 "WHERE is_deleted=0 GROUP BY category, type")
    by_cat: dict[str, int] = {}
    by_type: dict[str, int] = {}
    unread = 0
    for r in rows:
        by_cat[r["category"] or "unknown"] = by_cat.get(r["category"] or "unknown", 0) + r["n"]
        by_type[r["type"]] = by_type.get(r["type"], 0) + r["n"]
        unread += int(r["unread"] or 0)
    total = sum(by_cat.values())
    monitored = query_one("SELECT COUNT(*) AS n FROM monitored_groups WHERE enabled=1")["n"]
    return {"total": total, "by_category": by_cat, "by_type": by_type, "unread": unread,
            "monitored": monitored, "last_sync_at": last_sync_at()}


def spam_candidates(*, min_score: float | None = None, limit: int = 20) -> list[dict]:
    threshold = float(min_score if min_score is not None else (get_setting("telegram.spam_threshold") or 0.6))
    rows = query(
        "SELECT chat_id, type, title, username, spam_score, spam_reasons, unread_count, last_message_at "
        "FROM telegram_chats WHERE is_deleted=0 AND is_monitored=0 AND spam_ignored=0 AND spam_score >= ? "
        "ORDER BY spam_score DESC, unread_count DESC LIMIT ?", (threshold, limit))
    out = []
    for r in rows:
        d = dict(r)
        d["spam_reasons"] = loads(d["spam_reasons"], []) or []
        out.append(d)
    return out


def inactive_chats(days: int, *, limit: int = 30, types: tuple[str, ...] | None = None) -> list[dict]:
    cutoff = to_iso(datetime.now(timezone.utc) - timedelta(days=days))
    sql = ("SELECT chat_id, type, title, username, last_message_at, unread_count FROM telegram_chats "
           "WHERE is_deleted=0 AND is_monitored=0 AND (last_message_at IS NULL OR last_message_at < ?)")
    params: list[Any] = [cutoff]
    if types:
        sql += f" AND type IN ({','.join('?' * len(types))})"
        params.extend(types)
    sql += " ORDER BY last_message_at IS NOT NULL, last_message_at ASC LIMIT ?"
    params.append(limit)
    return [dict(r) for r in query(sql, tuple(params))]


def count_inactive(days: int) -> int:
    cutoff = to_iso(datetime.now(timezone.utc) - timedelta(days=days))
    return query_one("SELECT COUNT(*) AS n FROM telegram_chats WHERE is_deleted=0 AND is_monitored=0 AND "
                     "(last_message_at IS NULL OR last_message_at < ?)", (cutoff,))["n"]


def _norm(s: str) -> str:
    return " ".join("".join(ch for ch in s.casefold() if ch.isalnum() or ch.isspace()).split())


def find_chats(name: str, *, limit: int = 10, types: tuple[str, ...] | None = None,
               include_deleted: bool = False) -> list[dict]:
    """Fuzzy title/username search. Exact > prefix > substring > similarity."""
    q = _norm(name.lstrip("@"))
    if not q:
        return []
    sql = "SELECT chat_id, type, title, username, category, is_monitored, last_message_at, spam_score " \
          "FROM telegram_chats WHERE 1=1"
    params: list[Any] = []
    if not include_deleted:
        sql += " AND is_deleted=0"
    if types:
        sql += f" AND type IN ({','.join('?' * len(types))})"
        params.extend(types)
    scored = []
    for r in query(sql, tuple(params)):
        title = _norm(r["title"] or "")
        uname = _norm(r["username"] or "")
        if q in (title, uname):
            s = 1.0
        elif title.startswith(q) or uname.startswith(q):
            s = 0.9
        elif q in title or (uname and q in uname):
            s = 0.8
        else:
            s = max(difflib.SequenceMatcher(None, q, title).ratio() if title else 0.0,
                    difflib.SequenceMatcher(None, q, uname).ratio() if uname else 0.0)
            if s < 0.6:
                continue
            s *= 0.75
        d = dict(r)
        d["match"] = round(s, 3)
        scored.append(d)
    scored.sort(key=lambda d: (-d["match"], d["title"] or ""))
    return scored[:limit]


def resolve_chat(ref: str, *, types: tuple[str, ...] | None = None) -> tuple[dict | None, list[dict]]:
    """Resolve a user reference (numeric id or title) to one chat.

    Returns (chat, alternatives). chat is None when not found or ambiguous (alternatives non-empty)."""
    ref = ref.strip()
    if ref.lstrip("-").isdigit():
        cid = int(ref)
        wrong_type = False
        for candidate in (cid, int(f"-100{cid}") if cid > 0 else None):
            if candidate is None:
                continue
            row = chat_row(candidate)
            if row is None:
                continue
            if not types or row["type"] in types:
                return row, []
            wrong_type = True
        if wrong_type:
            return None, []
        return {"chat_id": cid, "type": None, "title": None, "_unknown": True}, []
    matches = find_chats(ref, limit=6, types=types)
    if not matches:
        return None, []
    top = matches[0]
    if top["match"] >= 1.0 and (len(matches) == 1 or matches[1]["match"] < 1.0):
        return chat_row(top["chat_id"]), []
    strong = [m for m in matches if m["match"] >= 0.8]
    if len(strong) == 1:
        return chat_row(strong[0]["chat_id"]), []
    if len(matches) == 1 and top["match"] >= 0.6:
        return chat_row(top["chat_id"]), []
    return None, matches


def chatinfo_dict(c: ChatInfo) -> dict:
    return asdict(c)
