"""Signal engine: turns telegram_messages rows into trading_signals rows.

process_message(msg)  parse (regex, optional AI fallback) -> validate -> confidence -> duplicate /
                      conflict detection -> insert or update (UNIQUE source_chat_id, message_id)
                      -> mark the message signal_checked=1, has_signal.
expire_signals(now)   'valid' signals older than schedule.signal_expiry_hours without a paper trade
                      -> 'expired'.
sweep_deleted_sources() signals whose Telegram source message was deleted keep their data but get
                      a note in validation_errors.

Signals are unverified claims from Telegram groups - never advice. Nothing here trades.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from ...config import Settings, get_settings
from ...core.activity import activity
from ...core.settings_store import get_setting
from ...db import dumps, get_conn, loads, parse_iso, query, query_one, to_iso, transaction, utcnow
from .ai_extract import ai_enabled, ai_extract
from .models import KIND_OTHER, KIND_SIGNAL, KIND_UPDATE, NOTE_PREFIX, ParsedSignal, split_errors
from .parser import is_update, looks_like_signal, parse_signal
from .validator import reference_price, validate_with_market

log = logging.getLogger("signals.engine")

DUP_ENTRY_TOLERANCE = 0.003            # same pair+direction with entry mid within 0.3 % -> duplicate
LOCKED_STATUSES = ("active", "closed")  # paper trade already uses the signal: do not rewrite it
NOTE_SOURCE_DELETED = "pesan sumber dihapus di Telegram"
NOTE_EDITED_LOCKED = "pesan sumber diedit setelah paper trade dibuka (level tidak diubah)"
ERR_EDITED_NOT_SIGNAL = "source_edited: pesan sumber diedit dan tidak lagi berisi sinyal"


# ----------------------------------------------------------------------------- helpers

def _round_sig(x: float | None) -> str:
    if x is None:
        return "-"
    return f"{float(f'{x:.5g}'):g}"


def fingerprint(sig: ParsedSignal) -> str:
    tp1 = sig.take_profits[0] if sig.take_profits else None
    return f"{sig.pair}|{sig.direction}|{_round_sig(sig.entry_mid)}|{_round_sig(sig.stop_loss)}|{_round_sig(tp1)}"


def _mid(lo: float | None, hi: float | None) -> float | None:
    if lo is None and hi is None:
        return None
    lo = hi if lo is None else lo
    hi = lo if hi is None else hi
    return (lo + hi) / 2.0


def _now(now: datetime | None) -> datetime:
    return now or datetime.now(timezone.utc)


def _add_note(items: list[str], note: str) -> list[str]:
    entry = NOTE_PREFIX + note
    return items if entry in items else [*items, entry]


def _source_title(chat_id: int, given: str | None = None) -> str | None:
    if given:
        return given
    row = query_one("SELECT title FROM monitored_groups WHERE chat_id=?", (chat_id,))
    if row and row["title"]:
        return row["title"]
    row = query_one("SELECT title FROM telegram_chats WHERE chat_id=?", (chat_id,))
    return row["title"] if row and row["title"] else None


def _source_deleted(chat_id: int, message_id: int) -> bool:
    row = query_one("SELECT is_deleted FROM telegram_messages WHERE chat_id=? AND message_id=?", (chat_id, message_id))
    return bool(row and row["is_deleted"])


def _mark_checked(msg: Mapping[str, Any], has_signal: bool) -> bool:
    """Set signal_checked=1 only if the message did not change meanwhile (edit race)."""
    cur = get_conn().execute(
        "UPDATE telegram_messages SET signal_checked=1, has_signal=? WHERE chat_id=? AND message_id=? "
        "AND text IS ? AND COALESCE(edit_date,'')=COALESCE(?,'') AND is_deleted=?",
        (1 if has_signal else 0, msg["chat_id"], msg["message_id"], msg.get("text"), msg.get("edit_date"),
         1 if msg.get("is_deleted") else 0),
    )
    return cur.rowcount > 0


# ----------------------------------------------------------------------------- duplicate / conflict

def _candidates(conn, pair: str, direction: str, own_id: int | None, since: datetime, until: datetime,
                exclude_status: tuple[str, ...]):
    marks = ",".join("?" * len(exclude_status))
    rows = conn.execute(
        f"SELECT id, received_at, fingerprint, entry_low, entry_high, status, duplicate_of, conflicts_with, "
        f"source_chat_id FROM trading_signals WHERE pair=? AND direction=? AND id != ? AND received_at >= ? "
        f"AND status NOT IN ({marks})",
        (pair, direction, own_id or -1, to_iso(since - timedelta(days=1)), *exclude_status),
    ).fetchall()
    out = []
    for r in rows:
        t = parse_iso(r["received_at"])
        if t is None or t < since or t > until:
            continue
        if own_id is not None and t == until and r["id"] > own_id:
            continue       # same timestamp: the lower id is the original
        out.append((t, r["id"], r))
    out.sort(key=lambda x: (x[0], x[1]))
    return out


def find_duplicate(conn, sig: ParsedSignal, fp: str, received: datetime, own_id: int | None) -> int | None:
    window = float(get_setting("signals.duplicate_window_minutes") or 120)
    mid = sig.entry_mid
    for _, rid, r in _candidates(conn, sig.pair, sig.direction, own_id, received - timedelta(minutes=window),
                                 received, ("invalid",)):
        rmid = _mid(r["entry_low"], r["entry_high"])
        same = r["fingerprint"] == fp or (
            mid is not None and rmid is not None and mid > 0 and abs(rmid - mid) / mid <= DUP_ENTRY_TOLERANCE)
        if same:
            return int(r["duplicate_of"] or rid)
    return None


def find_conflicts(conn, sig: ParsedSignal, received: datetime, own_id: int | None) -> list[int]:
    window = float(get_setting("signals.conflict_window_minutes") or 240)
    opposite = "short" if sig.direction == "long" else "long"
    return [rid for _, rid, _r in _candidates(conn, sig.pair, opposite, own_id, received - timedelta(minutes=window),
                                              received, ("invalid", "duplicate"))]


# ----------------------------------------------------------------------------- store

def store_signal(sig: ParsedSignal, *, chat_id: int, message_id: int, received_at: str | datetime,
                 sender_id: int | None = None, sender_name: str | None = None, source_title: str | None = None,
                 now: datetime | None = None) -> dict[str, Any]:
    """Validate + classify + upsert one parsed signal. Returns {id, status, errors, notes, created}."""
    now_dt = _now(now)
    received = parse_iso(received_at) if isinstance(received_at, str) else received_at
    if received is None:
        received = now_dt
    if received.tzinfo is None:
        received = received.replace(tzinfo=timezone.utc)
    received_iso = to_iso(received)

    # market entry -> use the market price at signal time when we know it
    notes = list(sig.notes)
    if sig.market_entry and sig.entry_low is None:
        ref = reference_price(sig.pair, received)
        if ref is not None:
            sig = sig.model_copy(update={"entry_low": ref, "entry_high": ref})
            notes.append("entry market memakai harga pasar saat sinyal")

    errors, vnotes = validate_with_market(sig, received)
    notes.extend(vnotes)
    min_conf = float(get_setting("signals.min_confidence") or 0)
    if sig.confidence < min_conf:
        errors.append(f"confidence: kepastian parser {sig.confidence:.2f} di bawah minimum {min_conf:.2f}")
    if _source_deleted(chat_id, message_id):
        notes.append(NOTE_SOURCE_DELETED)

    fp = fingerprint(sig)
    title = _source_title(chat_id, source_title)
    expiry_h = float(get_setting("schedule.signal_expiry_hours") or 24)
    expires_at = to_iso(received + timedelta(hours=expiry_h))
    now_iso = to_iso(now_dt)

    with transaction() as conn:
        existing = conn.execute("SELECT * FROM trading_signals WHERE source_chat_id=? AND message_id=?",
                                (chat_id, message_id)).fetchone()
        own_id = existing["id"] if existing else None
        if existing is not None and existing["status"] in LOCKED_STATUSES:
            items = _add_note(loads(existing["validation_errors"], []) or [], NOTE_EDITED_LOCKED)
            conn.execute("UPDATE trading_signals SET validation_errors=?, updated_at=? WHERE id=?",
                         (dumps(items), now_iso, own_id))
            return {"id": own_id, "status": existing["status"], "errors": [], "notes": [NOTE_EDITED_LOCKED],
                    "created": False}

        duplicate_of = None
        conflicts: list[int] = []
        if errors:
            status = "invalid"
        else:
            duplicate_of = find_duplicate(conn, sig, fp, received, own_id)
            if duplicate_of is not None:
                status = "duplicate"
            else:
                conflicts = find_conflicts(conn, sig, received, own_id)
                status = "conflicting" if conflicts else "valid"
        if status == "valid" and received + timedelta(hours=expiry_h) <= now_dt:
            status = "expired"

        items = [*errors, *[NOTE_PREFIX + n for n in dict.fromkeys(notes)]]
        values = dict(
            source_title=title, sender_id=sender_id, sender_name=sender_name, received_at=received_iso,
            pair=sig.pair, direction=sig.direction, entry_low=sig.entry_low, entry_high=sig.entry_high,
            stop_loss=sig.stop_loss, take_profits_json=dumps(sig.take_profits), leverage=sig.leverage,
            confidence=sig.confidence, status=status, validation_errors=dumps(items) if items else None,
            parser=sig.parser, raw_text=sig.raw or "", fingerprint=fp, duplicate_of=duplicate_of,
            conflicts_with=dumps(conflicts) if conflicts else None, expires_at=expires_at, updated_at=now_iso,
        )
        if existing is None:
            cols = ["source_chat_id", "message_id", *values.keys(), "created_at"]
            cur = conn.execute(
                f"INSERT INTO trading_signals({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                (chat_id, message_id, *values.values(), now_iso))
            sid = int(cur.lastrowid)
        else:
            sid = int(own_id)
            conn.execute(f"UPDATE trading_signals SET {','.join(f'{k}=?' for k in values)} WHERE id=?",
                         (*values.values(), sid))
        # link the older conflicting signals back (their status is kept)
        for cid in conflicts:
            row = conn.execute("SELECT conflicts_with FROM trading_signals WHERE id=?", (cid,)).fetchone()
            ids = loads(row["conflicts_with"], []) if row else []
            if sid not in ids:
                ids.append(sid)
                conn.execute("UPDATE trading_signals SET conflicts_with=?, updated_at=? WHERE id=?",
                             (dumps(ids), now_iso, cid))
    return {"id": sid, "status": status, "errors": errors, "notes": list(dict.fromkeys(notes)),
            "created": existing is None, "duplicate_of": duplicate_of, "conflicts_with": conflicts}


def _invalidate_edited(existing, now_iso: str) -> None:
    if existing["status"] in LOCKED_STATUSES:
        items = _add_note(loads(existing["validation_errors"], []) or [], NOTE_EDITED_LOCKED)
        status = existing["status"]
    else:
        items = loads(existing["validation_errors"], []) or []
        if ERR_EDITED_NOT_SIGNAL not in items:
            items = [ERR_EDITED_NOT_SIGNAL, *items]
        status = "invalid"
    get_conn().execute("UPDATE trading_signals SET status=?, validation_errors=?, updated_at=? WHERE id=?",
                       (status, dumps(items), now_iso, existing["id"]))


def mark_source_deleted(signal_id: int) -> bool:
    row = query_one("SELECT validation_errors FROM trading_signals WHERE id=?", (signal_id,))
    if row is None:
        return False
    items = loads(row["validation_errors"], []) or []
    new = _add_note(items, NOTE_SOURCE_DELETED)
    if new is items:
        return False
    get_conn().execute("UPDATE trading_signals SET validation_errors=?, updated_at=? WHERE id=?",
                       (dumps(new), utcnow(), signal_id))
    return True


def sweep_deleted_sources() -> int:
    rows = query(
        "SELECT s.id FROM trading_signals s JOIN telegram_messages m ON m.chat_id=s.source_chat_id "
        "AND m.message_id=s.message_id WHERE m.is_deleted=1 AND (s.validation_errors IS NULL OR "
        "s.validation_errors NOT LIKE ?)", (f"%{NOTE_SOURCE_DELETED}%",))
    return sum(1 for r in rows if mark_source_deleted(r["id"]))


# ----------------------------------------------------------------------------- message pipeline

async def parse_text(text: str, *, ai=None, settings: Settings | None = None) -> tuple[str, ParsedSignal | None]:
    """(kind, parsed). Regex first; AI only for signal-like text the regex could not parse."""
    parsed = parse_signal(text)
    if parsed is not None:
        return KIND_SIGNAL, parsed
    if is_update(text):
        return KIND_UPDATE, None
    settings = settings or get_settings()
    if looks_like_signal(text) and ai_enabled(settings, ai):
        parsed = await ai_extract(text, client=ai, settings=settings)
        if parsed is not None:
            return KIND_SIGNAL, parsed
    return KIND_OTHER, None


async def process_message(msg: Mapping[str, Any], *, ai=None, settings: Settings | None = None,
                          now: datetime | None = None, mark_checked: bool = True) -> dict[str, Any]:
    """Process one telegram_messages row (or an equivalent mapping). Idempotent per (chat, message)."""
    m = dict(msg)
    chat_id, message_id = int(m["chat_id"]), int(m["message_id"])
    text = m.get("text") or ""
    now_iso = to_iso(_now(now))
    existing = query_one("SELECT * FROM trading_signals WHERE source_chat_id=? AND message_id=?",
                         (chat_id, message_id))

    if m.get("is_deleted"):
        if existing is not None:
            mark_source_deleted(existing["id"])
        if mark_checked:
            _mark_checked(m, existing is not None)
        return {"kind": "deleted", "signal_id": existing["id"] if existing else None}

    kind, parsed = await parse_text(text, ai=ai, settings=settings)
    if parsed is None:
        if existing is not None:
            _invalidate_edited(existing, now_iso)
            activity("signals", "edited", f"Sinyal #{existing['id']} tidak lagi valid setelah pesan diedit")
        if mark_checked:
            _mark_checked(m, False)
        return {"kind": kind, "signal_id": existing["id"] if existing else None}

    res = store_signal(parsed, chat_id=chat_id, message_id=message_id, received_at=m.get("date") or now_iso,
                       sender_id=m.get("sender_id"), sender_name=m.get("sender_name"),
                       source_title=m.get("source_title") or m.get("group_title"), now=now)
    if mark_checked:
        _mark_checked(m, True)
    verb = "dibuat" if res["created"] else "diperbarui"
    activity("signals", "signal", f"Sinyal #{res['id']} {parsed.pair} {parsed.direction.upper()} {verb}: "
                                  f"{res['status']} ({parsed.parser}, conf {parsed.confidence:.2f})",
             data={"signal_id": res["id"], "chat_id": chat_id, "message_id": message_id})
    return {"kind": KIND_SIGNAL, "signal_id": res["id"], "status": res["status"], "created": res["created"],
            "errors": res["errors"]}


def unchecked_messages(limit: int = 100) -> list[dict[str, Any]]:
    rows = query(
        "SELECT m.*, g.title AS group_title FROM telegram_messages m JOIN monitored_groups g ON g.chat_id=m.chat_id "
        "WHERE m.signal_checked=0 AND g.enabled=1 AND g.parse_signals=1 ORDER BY m.id LIMIT ?", (limit,))
    return [dict(r) for r in rows]


async def process_pending(limit: int = 100, *, ai=None, settings: Settings | None = None,
                          now: datetime | None = None) -> dict[str, int]:
    stats = {"processed": 0, "signals": 0, "updates": 0, "errors": 0}
    for m in unchecked_messages(limit):
        try:
            res = await process_message(m, ai=ai, settings=settings, now=now)
        except Exception:
            log.exception("processing message %s/%s failed", m.get("chat_id"), m.get("message_id"))
            stats["errors"] += 1
            # do not block the queue on a poison message
            get_conn().execute("UPDATE telegram_messages SET signal_checked=1 WHERE id=?", (m["id"],))
            continue
        stats["processed"] += 1
        if res.get("kind") == KIND_SIGNAL:
            stats["signals"] += 1
        elif res.get("kind") == KIND_UPDATE:
            stats["updates"] += 1
    return stats


async def reparse_signal(signal_id: int, *, ai=None, settings: Settings | None = None,
                         now: datetime | None = None) -> dict[str, Any] | None:
    """Re-run the pipeline for a stored signal using the current message text (or the stored raw)."""
    sig = query_one("SELECT * FROM trading_signals WHERE id=?", (signal_id,))
    if sig is None:
        return None
    msg = query_one("SELECT * FROM telegram_messages WHERE chat_id=? AND message_id=?",
                    (sig["source_chat_id"], sig["message_id"]))
    text = msg["text"] if msg is not None and msg["text"] and not msg["is_deleted"] else sig["raw_text"]
    m = {"chat_id": sig["source_chat_id"], "message_id": sig["message_id"], "text": text,
         "date": sig["received_at"], "sender_id": sig["sender_id"], "sender_name": sig["sender_name"],
         "source_title": sig["source_title"], "is_deleted": 0}
    return await process_message(m, ai=ai, settings=settings, now=now, mark_checked=False)


# ----------------------------------------------------------------------------- expiry

def expire_signals(now: datetime | None = None) -> int:
    """'valid' signals older than schedule.signal_expiry_hours with no paper trade -> 'expired'."""
    now_dt = _now(now)
    hours = float(get_setting("schedule.signal_expiry_hours") or 24)
    cutoff = now_dt - timedelta(hours=hours)
    rows = query("SELECT s.id, s.received_at FROM trading_signals s WHERE s.status='valid' AND NOT EXISTS "
                 "(SELECT 1 FROM paper_trades p WHERE p.signal_id=s.id)")
    ids = [r["id"] for r in rows if (parse_iso(r["received_at"]) or now_dt) <= cutoff]
    n = 0
    now_iso = to_iso(now_dt)
    for i in range(0, len(ids), 200):
        chunk = ids[i:i + 200]
        cur = get_conn().execute(
            f"UPDATE trading_signals SET status='expired', updated_at=? WHERE status='valid' AND id IN "
            f"({','.join('?' * len(chunk))})", (now_iso, *chunk))
        n += cur.rowcount
    if n:
        activity("signals", "expire", f"{n} sinyal kedaluwarsa (> {hours:g} jam tanpa paper trade)")
    return n


__all__ = ["process_message", "process_pending", "store_signal", "expire_signals", "sweep_deleted_sources",
           "reparse_signal", "fingerprint", "mark_source_deleted", "parse_text", "split_errors"]
