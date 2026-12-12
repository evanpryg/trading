"""Telegram commands (area 'telegram').

Read-only DB reports run in 'core'. Anything that needs the live user-client (sync, delete,
backfill) runs in 'telegram_user'. Deleting/leaving chats is destructive and always goes through the
confirmation gate (orchestrator.dispatch) - cleanup_spam only *requests* a delete_chats task.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from ...core.activity import activity, audit
from ...core.settings_store import get_setting
from ...db import execute, parse_iso, query, query_one, to_iso, utcnow
from ...orchestrator.registry import CommandContext, CommandRegistry, CommandResult, NoParams
from . import chats as chatsmod
from . import personal as personalmod
from .chats import CATEGORY_LABELS, GROUP_TYPES, TYPE_LABELS
from .client import LOGIN_HINT
from .messages import record_from_message, save_new
from .search import SearchQuery, normalise_asset, search_messages
from .util import ago_days, flood_seconds, fmt_wib, is_connection_error, short

log = logging.getLogger("telegram.commands")

MAX_DELETE = 50
DELETE_PAUSE = 1.5          # seconds between delete/leave calls (Telegram politeness)
MAX_FLOOD_WAIT = 120
SCHEDULED_SYNC_MIN_GAP = timedelta(minutes=2)


# ============================================================================ params

class SpamScanParams(BaseModel):
    limit: int = Field(15, ge=1, le=50, description="jumlah kandidat yang ditampilkan")
    min_score: float | None = Field(None, ge=0, le=1, description="ambang skor (default setting telegram.spam_threshold)")


class InactiveParams(BaseModel):
    days: int | None = Field(None, ge=1, le=3650, description="tidak aktif lebih dari N hari (default setting)")
    type: Literal["all", "personal", "group", "channel", "bot"] = "all"
    limit: int = Field(20, ge=1, le=50)


class FindChatParams(BaseModel):
    query: str = Field(..., min_length=1, max_length=100, description="nama/judul/username chat")


class SyncParams(BaseModel):
    silent: bool = Field(False, description="jangan kirim ringkasan (untuk sinkronisasi terjadwal)")


class DeleteChatsParams(BaseModel):
    chat_ids: list[int] = Field(..., min_length=1, max_length=MAX_DELETE,
                                description="ID chat (lihat hasil scan spam / cari chat), maks 50")

    @field_validator("chat_ids")
    @classmethod
    def _dedupe(cls, v: list[int]) -> list[int]:
        return list(dict.fromkeys(v))


class CleanupSpamParams(BaseModel):
    limit: int = Field(20, ge=1, le=MAX_DELETE)
    min_score: float | None = Field(None, ge=0, le=1)
    exclude_ids: list[int] = Field(default_factory=list, description="ID chat yang tidak ikut dihapus")


class PersonalScanParams(BaseModel):
    pass


class CleanupPersonalParams(BaseModel):
    kind: Literal["semua", "akun_terhapus", "tanpa_interaksi"] = Field(
        "semua", description="'akun_terhapus' (Deleted Account), 'tanpa_interaksi' (belum pernah ada pesan), "
                             "atau 'semua'")
    limit: int = Field(MAX_DELETE, ge=1, le=MAX_DELETE)
    exclude_ids: list[int] = Field(default_factory=list, description="ID chat yang tidak ikut dihapus")


_PERSONAL_KINDS = {"semua": ("deleted_account", "no_interaction"),
                   "akun_terhapus": ("deleted_account",), "tanpa_interaksi": ("no_interaction",)}


class ChatRefParams(BaseModel):
    chat: str = Field(..., min_length=1, max_length=120, description="ID chat atau judul grup/channel")

    @field_validator("chat", mode="before")
    @classmethod
    def _to_str(cls, v: Any) -> str:
        return str(v).strip()


class MonitorAddParams(ChatRefParams):
    parse_signals: bool = Field(True, description="parse sinyal trading dari grup ini")


class SearchParams(BaseModel):
    keyword: str | None = Field(None, max_length=200, description="kata kunci (semua kata harus ada)")
    asset: str | None = Field(None, max_length=30, description="aset kripto, mis. BTC (cocok BTCUSDT, #BTC, $BTC)")
    sender: str | None = Field(None, max_length=100, description="nama atau ID pengirim")
    chat: str | None = Field(None, max_length=120, description="ID atau judul grup")
    date_from: str | None = Field(None, max_length=20, description="tanggal awal (WIB), mis. 2026-12-01")
    date_to: str | None = Field(None, max_length=20, description="tanggal akhir (WIB, inklusif)")
    days: int | None = Field(None, ge=1, le=365, description="N hari terakhir")
    limit: int = Field(15, ge=1, le=50)


class BackfillParams(ChatRefParams):
    limit: int = Field(100, ge=1, le=1000, description="jumlah pesan terakhir yang diambil")
    parse_signals: bool = Field(False, description="kirim pesan lama ke parser sinyal (default tidak)")


# ============================================================================ helpers

def _require_client(ctx: CommandContext) -> Any:
    client = ctx.resources.get("client")
    if client is None:
        raise RuntimeError(f"User-client Telegram belum terhubung ({LOGIN_HINT})")
    return client


def _chat_label(row: dict | None, chat_id: int) -> str:
    if not row or not row.get("title"):
        return f"chat {chat_id}"
    return short(row["title"], 40)


def _fmt_reasons(reasons: list[str]) -> str:
    return "; ".join(reasons[:3]) if reasons else "-"


def _no_data_follow_up(text: str) -> CommandResult:
    return CommandResult(text=text + "\nSinkronisasi daftar chat dijalankan; hasilnya dikirim setelah selesai.",
                         data={"empty": True}, follow_up={"command": "telegram.sync", "params": {}})


def _has_chats() -> bool:
    return query_one("SELECT 1 FROM telegram_chats LIMIT 1") is not None


def _sync_text(summary: dict[str, Any]) -> str:
    cats = summary.get("categories", {})
    lines = [f"🔄 *Sinkronisasi chat selesai* - {summary.get('stored', 0)} chat."]
    for key, label in CATEGORY_LABELS.items():
        if cats.get(key):
            lines.append(f"• {label}: {cats[key]}")
    if cats.get("_gone"):
        lines.append(f"• Hilang dari akun sejak sinkronisasi lalu: {cats['_gone']}")
    if summary.get("truncated"):
        lines.append("(daftar dipotong pada batas maksimum dialog)")
    if cats.get("spam_candidate"):
        lines.append("Ketik *scan spam* untuk melihat kandidat spam.")
    return "\n".join(lines)


def delete_confirm_text(p: DeleteChatsParams) -> str:
    lines = [f"Hapus/keluar dari {len(p.chat_ids)} chat Telegram:"]
    leaves = 0
    for cid in p.chat_ids:
        row = chatsmod.chat_row(cid)
        ctype = (row or {}).get("type")
        if ctype in GROUP_TYPES:
            leaves += 1
            action = "KELUAR dari " + TYPE_LABELS[ctype]
        elif ctype in ("user", "bot"):
            action = "hapus riwayat (hanya di akun Anda)"
        else:
            action = "hapus/keluar (chat belum tersinkron)"
        mon = " [DIPANTAU]" if (row or {}).get("is_monitored") else ""
        lines.append(f"- {_chat_label(row, cid)} (id {cid}) → {action}{mon}")
    if leaves:
        lines.append(f"Catatan: untuk {leaves} grup/channel, akun Anda akan KELUAR (leave) - "
                     f"bergabung lagi butuh undangan/link.")
    return "\n".join(lines)


# ============================================================================ handlers: reports (core)

def h_chats_summary(ctx: CommandContext, p: NoParams) -> CommandResult:
    if not _has_chats():
        return _no_data_follow_up("Belum ada data chat Telegram.")
    s = chatsmod.chats_summary()
    lines = [f"📊 *Ringkasan chat Telegram* ({s['total']} chat, {s['unread']} belum dibaca)"]
    for key, label in CATEGORY_LABELS.items():
        if s["by_category"].get(key):
            lines.append(f"• {label}: {s['by_category'][key]}")
    lines.append(f"• Grup dipantau: {s['monitored']}")
    lines.append(f"Sinkronisasi terakhir: {fmt_wib(s['last_sync_at'])}")
    return CommandResult(text="\n".join(lines), data=s)


def h_spam_scan(ctx: CommandContext, p: SpamScanParams) -> CommandResult:
    if not _has_chats():
        return _no_data_follow_up("Belum ada data chat untuk dipindai.")
    cands = chatsmod.spam_candidates(min_score=p.min_score, limit=p.limit)
    threshold = p.min_score if p.min_score is not None else float(get_setting("telegram.spam_threshold") or 0.6)
    if not cands:
        return CommandResult(text=f"✅ Tidak ada kandidat spam (ambang skor {threshold:.2f}).",
                             data={"candidates": [], "threshold": threshold})
    lines = [f"🚩 *{len(cands)} kandidat spam* (skor ≥ {threshold:.2f}):"]
    for i, c in enumerate(cands, 1):
        lines.append(f"{i}. {short(c['title'] or '-', 40)} [{TYPE_LABELS.get(c['type'], c['type'])}] "
                     f"id {c['chat_id']} - skor {c['spam_score']:.2f}\n   {_fmt_reasons(c['spam_reasons'])}")
    lines.append("\nTidak ada yang dihapus otomatis. Ketik *bersihkan spam* untuk meminta penghapusan "
                 "(perlu konfirmasi), atau *bukan spam <id>* untuk mengecualikan.")
    return CommandResult(text="\n".join(lines), data={"candidates": cands, "threshold": threshold},
                         buttons=[[{"text": "🧹 Bersihkan spam", "data": "cmd:telegram.cleanup_spam"}]])


_INACTIVE_TYPES = {"all": None, "personal": ("user",), "group": ("group", "supergroup"), "channel": ("channel",),
                   "bot": ("bot",)}


def h_inactive(ctx: CommandContext, p: InactiveParams) -> CommandResult:
    if not _has_chats():
        return _no_data_follow_up("Belum ada data chat.")
    days = p.days or int(get_setting("telegram.inactive_days") or 60)
    rows = chatsmod.inactive_chats(days, limit=p.limit, types=_INACTIVE_TYPES[p.type])
    total = chatsmod.count_inactive(days)
    if not rows:
        return CommandResult(text=f"Tidak ada chat yang tidak aktif lebih dari {days} hari.",
                             data={"days": days, "chats": []})
    lines = [f"💤 *Chat tidak aktif > {days} hari*: {total} chat (menampilkan {len(rows)})"]
    for i, r in enumerate(rows, 1):
        age = ago_days(r["last_message_at"])
        when = f"{age} hari lalu" if age is not None else "tanpa pesan"
        lines.append(f"{i}. {short(r['title'] or '-', 40)} [{TYPE_LABELS.get(r['type'], r['type'])}] "
                     f"id {r['chat_id']} - {when}")
    return CommandResult(text="\n".join(lines), data={"days": days, "total": total, "chats": rows})


def h_find_chat(ctx: CommandContext, p: FindChatParams) -> CommandResult:
    if not _has_chats():
        return _no_data_follow_up("Belum ada data chat.")
    rows = chatsmod.find_chats(p.query, limit=10)
    if not rows:
        return CommandResult(text=f"Tidak ada chat yang cocok dengan '{p.query}'.", data={"chats": []})
    lines = [f"🔎 Chat cocok dengan '{short(p.query, 30)}':"]
    for i, r in enumerate(rows, 1):
        tag = " [dipantau]" if r["is_monitored"] else ""
        lines.append(f"{i}. {short(r['title'] or '-', 40)} [{TYPE_LABELS.get(r['type'], r['type'])}] "
                     f"id {r['chat_id']}{tag} - terakhir {fmt_wib(r['last_message_at'])}")
    return CommandResult(text="\n".join(lines), data={"chats": rows})


def h_cleanup_spam(ctx: CommandContext, p: CleanupSpamParams) -> CommandResult:
    from ...orchestrator.dispatch import enqueue_command  # late import (avoid cycle)

    if not _has_chats():
        return _no_data_follow_up("Belum ada data chat untuk dibersihkan.")
    excluded = set(p.exclude_ids)
    cands = [c for c in chatsmod.spam_candidates(min_score=p.min_score, limit=p.limit + len(excluded))
             if c["chat_id"] not in excluded][: p.limit]
    if not cands:
        return CommandResult(text="✅ Tidak ada kandidat spam untuk dibersihkan.", data={"chat_ids": []})
    ids = [c["chat_id"] for c in cands]
    out = enqueue_command(ctx.user, "telegram.delete_chats", {"chat_ids": ids}, reply_chat_id=ctx.reply_chat_id)
    data = {"chat_ids": ids, "status": out.status, "task_id": out.task_id}
    if out.status != "awaiting_confirmation":
        return CommandResult(text=out.message or "Permintaan tidak dapat diproses.", data=data)
    buttons = [[{"text": "✅ Ya, jalankan", "data": f"confirm:{out.token}"},
                {"text": "❌ Batal", "data": f"reject:{out.token}"}]]
    return CommandResult(text=out.message, data=data, buttons=buttons)


def h_cleanup_personal(ctx: CommandContext, p: CleanupPersonalParams) -> CommandResult:
    from ...orchestrator.dispatch import enqueue_command  # late import (avoid cycle)

    kinds = _PERSONAL_KINDS[p.kind]
    scanned = query_one("SELECT 1 FROM telegram_chats WHERE personal_status IS NOT NULL LIMIT 1")
    if not scanned:
        return CommandResult(text="Chat pribadi belum dipindai. Pemindaian dijalankan dulu; setelah hasilnya "
                                  "keluar, ketik *bersihkan chat pribadi* lagi.",
                             data={"empty": True}, follow_up={"command": "telegram.personal_scan", "params": {}})
    cands = personalmod.candidates(kinds, limit=p.limit, exclude=set(p.exclude_ids))
    if not cands:
        return CommandResult(text="✅ Tidak ada chat pribadi akun terhapus / tanpa interaksi untuk dihapus.",
                             data={"chat_ids": []})
    total = personalmod.count_candidates(kinds) - len(set(p.exclude_ids))
    ids = [c["chat_id"] for c in cands]
    out = enqueue_command(ctx.user, "telegram.delete_chats", {"chat_ids": ids}, reply_chat_id=ctx.reply_chat_id)
    rest = max(0, total - len(ids))
    note = (f"\n(Batch ini {len(ids)} chat. Masih ada {rest} lagi - ketik *bersihkan chat pribadi* "
            f"lagi setelah selesai.)" if rest else "")
    data = {"chat_ids": ids, "status": out.status, "task_id": out.task_id, "remaining": rest}
    if out.status != "awaiting_confirmation":
        return CommandResult(text=(out.message or "Permintaan tidak dapat diproses.") + note, data=data)
    buttons = [[{"text": "✅ Ya, jalankan", "data": f"confirm:{out.token}"},
                {"text": "❌ Batal", "data": f"reject:{out.token}"}]]
    return CommandResult(text=out.message + note, data=data, buttons=buttons)


def h_spam_ignore(ctx: CommandContext, p: ChatRefParams) -> CommandResult:
    row, alts = chatsmod.resolve_chat(p.chat)
    if row is None or row.get("_unknown"):
        return CommandResult(text=_not_found_text(p.chat, alts), data={"ok": False})
    execute("UPDATE telegram_chats SET spam_ignored=1, category=CASE WHEN category='spam_candidate' THEN NULL "
            "ELSE category END, updated_at=? WHERE chat_id=?", (utcnow(), row["chat_id"]))
    chatsmod.recategorise_all()
    audit(ctx.user.actor, "telegram.spam_ignore", "success", target=str(row["chat_id"]))
    return CommandResult(text=f"👍 {_chat_label(row, row['chat_id'])} tidak akan dianggap spam lagi.",
                         data={"ok": True, "chat_id": row["chat_id"]})


def _not_found_text(ref: str, alts: list[dict]) -> str:
    if alts:
        lines = [f"'{short(ref, 40)}' cocok dengan beberapa chat, sebutkan ID-nya:"]
        lines += [f"- {short(a['title'] or '-', 40)} (id {a['chat_id']})" for a in alts[:6]]
        return "\n".join(lines)
    return f"Chat '{short(ref, 40)}' tidak ditemukan. Coba *sinkronkan chat* dulu atau pakai ID chat."


def h_monitor_add(ctx: CommandContext, p: MonitorAddParams) -> CommandResult:
    row, alts = chatsmod.resolve_chat(p.chat, types=GROUP_TYPES)
    if row is None:
        if not alts and not _has_chats():
            return _no_data_follow_up("Belum ada data chat untuk mencari grup itu.")
        return CommandResult(text=_not_found_text(p.chat, alts), data={"ok": False, "alternatives": alts})
    cid = int(row["chat_id"])
    title = row.get("title")
    existing = query_one("SELECT enabled FROM monitored_groups WHERE chat_id=?", (cid,))
    if existing is not None and existing["enabled"]:
        execute("UPDATE monitored_groups SET parse_signals=? WHERE chat_id=?", (int(p.parse_signals), cid))
        return CommandResult(text=f"{_chat_label(row, cid)} sudah dipantau.", data={"ok": True, "chat_id": cid})
    execute(
        "INSERT INTO monitored_groups(chat_id, title, enabled, parse_signals, added_by, added_at) "
        "VALUES (?,?,1,?,?,?) ON CONFLICT(chat_id) DO UPDATE SET enabled=1, parse_signals=excluded.parse_signals, "
        "title=COALESCE(excluded.title, monitored_groups.title)",
        (cid, title, int(p.parse_signals), ctx.user.actor, utcnow()))
    execute("UPDATE telegram_chats SET is_monitored=1, updated_at=? WHERE chat_id=?", (utcnow(), cid))
    chatsmod.recategorise_all()
    audit(ctx.user.actor, "telegram.monitor_add", "success", target=str(cid),
          details={"parse_signals": p.parse_signals})
    activity("telegram_user", "monitor_add", f"Grup {title or cid} mulai dipantau", actor=ctx.user.actor)
    note = "" if not row.get("_unknown") else "\n(Chat belum ada di data sinkronisasi; judul terisi setelah sinkronisasi.)"
    sig = "dengan" if p.parse_signals else "tanpa"
    return CommandResult(text=f"👁️ Mulai memantau *{_chat_label(row, cid)}* (id {cid}) {sig} parsing sinyal.{note}",
                         data={"ok": True, "chat_id": cid, "title": title})


def h_monitor_remove(ctx: CommandContext, p: ChatRefParams) -> CommandResult:
    ref = p.chat
    cid: int | None = None
    if ref.lstrip("-").isdigit():
        for c in (int(ref), int(f"-100{ref}") if not ref.startswith("-") else None):
            if c is not None and query_one("SELECT 1 FROM monitored_groups WHERE chat_id=? AND enabled=1", (c,)):
                cid = c
                break
    else:
        groups = query("SELECT chat_id, title FROM monitored_groups WHERE enabled=1")
        needle = ref.casefold()
        hits = [g for g in groups if g["title"] and needle in g["title"].casefold()]
        exact = [g for g in hits if g["title"].casefold() == needle]
        pick = exact if len(exact) == 1 else hits
        if len(pick) == 1:
            cid = pick[0]["chat_id"]
        elif len(pick) > 1:
            return CommandResult(text=_not_found_text(ref, [dict(g) for g in pick]), data={"ok": False})
    if cid is None:
        return CommandResult(text=f"'{short(ref, 40)}' tidak ada di daftar grup yang dipantau.", data={"ok": False})
    row = query_one("SELECT title FROM monitored_groups WHERE chat_id=?", (cid,))
    execute("UPDATE monitored_groups SET enabled=0 WHERE chat_id=?", (cid,))
    execute("UPDATE telegram_chats SET is_monitored=0, updated_at=? WHERE chat_id=?", (utcnow(), cid))
    chatsmod.recategorise_all()
    audit(ctx.user.actor, "telegram.monitor_remove", "success", target=str(cid))
    activity("telegram_user", "monitor_remove", f"Grup {row['title'] or cid} berhenti dipantau", actor=ctx.user.actor)
    return CommandResult(text=f"Berhenti memantau {short(row['title'] or str(cid), 40)} (id {cid}). "
                              f"Pesan yang sudah tersimpan tetap ada.", data={"ok": True, "chat_id": cid})


def h_monitor_list(ctx: CommandContext, p: NoParams) -> CommandResult:
    rows = [dict(r) for r in query(
        "SELECT g.chat_id, COALESCE(g.title, c.title) AS title, g.parse_signals, g.added_at, "
        "(SELECT MAX(date) FROM telegram_messages m WHERE m.chat_id=g.chat_id) AS last_message_at "
        "FROM monitored_groups g LEFT JOIN telegram_chats c ON c.chat_id=g.chat_id WHERE g.enabled=1 "
        "ORDER BY title")]
    if not rows:
        return CommandResult(text="Belum ada grup yang dipantau. Contoh: *pantau grup Crypto Signals*.",
                             data={"groups": []})
    lines = [f"👁️ *{len(rows)} grup dipantau*:"]
    for i, r in enumerate(rows, 1):
        sig = "sinyal ✓" if r["parse_signals"] else "sinyal ✗"
        lines.append(f"{i}. {short(r['title'] or '-', 40)} (id {r['chat_id']}) - {sig}, "
                     f"pesan terakhir {fmt_wib(r['last_message_at'])}")
    return CommandResult(text="\n".join(lines), data={"groups": rows})


def h_search_messages(ctx: CommandContext, p: SearchParams) -> CommandResult:
    if not any([p.keyword, p.asset, p.sender, p.chat, p.date_from, p.date_to, p.days]):
        return CommandResult(text="Sebutkan kata kunci, aset (mis. BTC), pengirim, grup atau tanggal untuk dicari.",
                             data={"messages": []})
    q = SearchQuery(keyword=p.keyword, asset=p.asset, sender=p.sender, chat=p.chat, date_from=p.date_from,
                    date_to=p.date_to, days=p.days, limit=p.limit)
    rows = search_messages(q)
    filt = []
    if p.keyword:
        filt.append(f"'{short(p.keyword, 30)}'")
    if p.asset:
        filt.append(f"aset {normalise_asset(p.asset)}")
    if p.sender:
        filt.append(f"pengirim {short(p.sender, 20)}")
    if p.chat:
        filt.append(f"grup {short(p.chat, 20)}")
    if p.days:
        filt.append(f"{p.days} hari terakhir")
    if p.date_from or p.date_to:
        filt.append(f"tanggal {p.date_from or '…'} s/d {p.date_to or '…'}")
    warn = ("\n⚠️ " + "; ".join(q.errors)) if q.errors else ""
    if not rows:
        return CommandResult(text=f"Tidak ada pesan yang cocok ({', '.join(filt)}).{warn}",
                             data={"messages": [], "errors": q.errors})
    lines = [f"🔍 {len(rows)} pesan ({', '.join(filt)}):"]
    for r in rows:
        deleted = " [dihapus]" if r["is_deleted"] else ""
        lines.append(f"• {fmt_wib(r['date'])} - {short(r['chat_title'] or str(r['chat_id']), 25)} - "
                     f"{short(r['sender_name'] or '?', 20)}: {short(r['text'], 140)}{deleted}")
    return CommandResult(text="\n".join(lines) + warn, data={"messages": rows, "errors": q.errors})


def h_group_stats(ctx: CommandContext, p: NoParams) -> CommandResult:
    now = datetime.now(timezone.utc)
    d1, d7 = to_iso(now - timedelta(days=1)), to_iso(now - timedelta(days=7))
    rows = [dict(r) for r in query(
        """
        SELECT g.chat_id, COALESCE(g.title, c.title) AS title, g.parse_signals,
               COALESCE(SUM(CASE WHEN m.date >= ? THEN 1 ELSE 0 END), 0) AS msgs_24h,
               COALESCE(SUM(CASE WHEN m.date >= ? THEN 1 ELSE 0 END), 0) AS msgs_7d,
               COUNT(m.id) AS msgs_total, MAX(m.date) AS last_message_at,
               (SELECT COUNT(*) FROM trading_signals s WHERE s.source_chat_id=g.chat_id AND s.received_at >= ?)
                   AS signals_7d
        FROM monitored_groups g
        LEFT JOIN telegram_messages m ON m.chat_id = g.chat_id
        LEFT JOIN telegram_chats c ON c.chat_id = g.chat_id
        WHERE g.enabled = 1
        GROUP BY g.chat_id ORDER BY msgs_7d DESC, title
        """, (d1, d7, d7))]
    if not rows:
        return CommandResult(text="Belum ada grup yang dipantau.", data={"groups": []})
    lines = ["📈 *Statistik grup dipantau* (24 jam / 7 hari / sinyal 7 hari):"]
    for r in rows:
        lines.append(f"• {short(r['title'] or str(r['chat_id']), 35)}: {r['msgs_24h']} / {r['msgs_7d']} pesan, "
                     f"{r['signals_7d']} sinyal - terakhir {fmt_wib(r['last_message_at'])}")
    return CommandResult(text="\n".join(lines), data={"groups": rows})


# ============================================================================ handlers: live client (telegram_user)

async def h_sync(ctx: CommandContext, p: SyncParams) -> CommandResult:
    client = _require_client(ctx)
    scheduled = ctx.user.id == 0 and ctx.reply_chat_id is None
    last = chatsmod.last_sync_at()
    if scheduled and last:
        last_dt = parse_iso(last)
        if last_dt and datetime.now(timezone.utc) - last_dt < SCHEDULED_SYNC_MIN_GAP:
            return CommandResult(text="", data={"skipped": "recent", "last_sync_at": last})
    async with chatsmod.sync_lock():
        summary = await chatsmod.sync_dialogs(client)
    activity("telegram_user", "sync", f"Sinkronisasi {summary['stored']} chat", actor=ctx.user.actor)
    silent = p.silent or scheduled
    return CommandResult(text="" if silent else _sync_text(summary), data=summary)


def _personal_scan_text(res: dict[str, Any]) -> str:
    c = res["counts"]
    lines = [f"🔎 *Pindai chat pribadi selesai* - {res['checked']} chat diperiksa.",
             f"• Akun terhapus: {c['deleted_account']}",
             f"• Tanpa interaksi (belum pernah ada pesan): {c['no_interaction']}",
             f"• Ada percakapan (tidak disentuh): {c['interaction']}"]
    for key, head in (("deleted_account", "Akun terhapus"), ("no_interaction", "Tanpa interaksi")):
        items = res[key]
        if items:
            lines.append(f"\n*{head}:*")
            for it in items[:40]:
                tag = " (kontak)" if it.get("contact") else ""
                lines.append(f"- {short(it['title'], 40)}{tag} - id {it['chat_id']}")
            if len(items) > 40:
                lines.append(f"... dan {len(items) - 40} lagi")
    if res["errors"]:
        lines.append(f"\n{len(res['errors'])} chat gagal diperiksa (dilewati).")
    if c["deleted_account"] or c["no_interaction"]:
        lines.append("\nKetik *bersihkan chat pribadi* untuk menghapusnya (maks 50 per batch, perlu konfirmasi). "
                     "Yang dihapus hanya riwayat chat di akun Anda; kontak tidak ikut terhapus.")
    return "\n".join(lines)


async def h_personal_scan(ctx: CommandContext, p: PersonalScanParams) -> CommandResult:
    client = _require_client(ctx)
    res = await personalmod.scan_personal(client)
    activity("telegram_user", "personal_scan",
             f"{res['checked']} chat pribadi: {res['counts']['deleted_account']} akun terhapus, "
             f"{res['counts']['no_interaction']} tanpa interaksi", actor=ctx.user.actor)
    return CommandResult(text=_personal_scan_text(res), data=res)


async def _delete_one(client: Any, chat_id: int) -> None:
    for attempt in range(2):
        try:
            entity = await client.get_input_entity(chat_id)
            await client.delete_dialog(entity)
            return
        except Exception as e:  # noqa: BLE001
            wait = flood_seconds(e)
            if wait is not None and wait <= MAX_FLOOD_WAIT and attempt == 0:
                log.warning("FloodWait %ss on delete_dialog - sleeping", wait)
                await asyncio.sleep(wait + 1)
                continue
            raise


async def h_delete_chats(ctx: CommandContext, p: DeleteChatsParams) -> CommandResult:
    client = _require_client(ctx)
    ids = p.chat_ids[:MAX_DELETE]
    done: list[dict] = []
    failed: list[dict] = []
    skipped: list[int] = []
    conn_errors = 0
    for i, cid in enumerate(ids):
        row = chatsmod.chat_row(cid)
        if row and row.get("is_deleted"):
            skipped.append(cid)
            continue
        label = _chat_label(row, cid)
        try:
            await _delete_one(client, cid)
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {str(e)[:120]}"
            failed.append({"chat_id": cid, "title": label, "error": err})
            audit(ctx.user.actor, "telegram.delete_chats", "failure", target=str(cid), details={"error": err})
            if is_connection_error(e):
                conn_errors += 1
            wait = flood_seconds(e)
            if wait is not None and wait > MAX_FLOOD_WAIT:
                for rest in ids[i + 1:]:   # Telegram asks us to stop for a long time: stop here
                    failed.append({"chat_id": rest, "title": _chat_label(chatsmod.chat_row(rest), rest),
                                   "error": f"dihentikan (FloodWait {wait}s)"})
                break
            continue
        now = utcnow()
        execute("UPDATE telegram_chats SET is_deleted=1, deleted_at=?, is_monitored=0, updated_at=? WHERE chat_id=?",
                (now, now, cid))
        execute("UPDATE monitored_groups SET enabled=0 WHERE chat_id=?", (cid,))
        audit(ctx.user.actor, "telegram.delete_chats", "success", target=str(cid),
              details={"title": label, "type": (row or {}).get("type")})
        done.append({"chat_id": cid, "title": label, "type": (row or {}).get("type")})
        if i < len(ids) - 1 and DELETE_PAUSE > 0:
            await asyncio.sleep(DELETE_PAUSE)
    data = {"done": done, "failed": failed, "skipped": skipped}
    if failed and not done and conn_errors == len(failed):
        raise ConnectionError("Telegram tidak terhubung; penghapusan akan dicoba ulang")
    activity("telegram_user", "delete_chats", f"{len(done)} chat dihapus/ditinggalkan, {len(failed)} gagal",
             actor=ctx.user.actor, data={"done": [d["chat_id"] for d in done], "failed": [f["chat_id"] for f in failed]})
    lines = [f"🗑️ *Selesai*: {len(done)} chat dihapus/ditinggalkan, {len(failed)} gagal"
             + (f", {len(skipped)} sudah dihapus sebelumnya" if skipped else "") + "."]
    for d in done[:20]:
        verb = "keluar" if d["type"] in GROUP_TYPES else "dihapus"
        lines.append(f"✓ {d['title']} ({verb})")
    for f in failed[:20]:
        lines.append(f"✗ {f['title']} - {f['error']}")
    return CommandResult(text="\n".join(lines), data=data)


async def h_backfill(ctx: CommandContext, p: BackfillParams) -> CommandResult:
    client = _require_client(ctx)
    row, alts = chatsmod.resolve_chat(p.chat, types=GROUP_TYPES)
    if row is None:
        return CommandResult(text=_not_found_text(p.chat, alts), data={"ok": False})
    cid = int(row["chat_id"])
    if not query_one("SELECT 1 FROM monitored_groups WHERE chat_id=? AND enabled=1", (cid,)):
        return CommandResult(text=f"{_chat_label(row, cid)} belum dipantau. Tambahkan dulu: *pantau grup {cid}*.",
                             data={"ok": False})
    new = 0
    async for msg in client.iter_messages(cid, limit=p.limit, wait_time=1):
        rec = record_from_message(cid, msg, getattr(msg, "sender", None))
        if not rec.text:
            continue
        existed = query_one("SELECT 1 FROM telegram_messages WHERE chat_id=? AND message_id=?", (cid, rec.message_id))
        rid = save_new(rec)
        if existed is None:
            new += 1
            if not p.parse_signals:
                execute("UPDATE telegram_messages SET signal_checked=1 WHERE id=?", (rid,))
    audit(ctx.user.actor, "telegram.backfill", "success", target=str(cid), details={"new": new})
    note = "" if p.parse_signals else " (tidak diparse sebagai sinyal)"
    return CommandResult(text=f"📥 {new} pesan lama dari {_chat_label(row, cid)} disimpan{note}.",
                         data={"ok": True, "chat_id": cid, "new": new})


# ============================================================================ registration

def register(reg: CommandRegistry) -> None:
    reg.command(
        "telegram.chats_summary", hidden=True, module="core", permission="telegram.read",
        summary="Ringkasan jumlah chat Telegram per kategori",
        examples=["ringkasan chat telegram", "berapa jumlah chat saya", "rekap chat telegram per kategori"],
        keywords=["ringkasan chat", "jumlah chat", "rekap chat", "chat summary", "chats summary", "kategori chat"],
    )(h_chats_summary)
    reg.command(
        "telegram.spam_scan", hidden=True, module="core", permission="telegram.read", params=SpamScanParams,
        summary="Daftar kandidat chat spam (skor + alasan), tanpa menghapus",
        examples=["scan spam telegram", "cek chat spam", "ada chat spam apa saja?", "tampilkan 20 kandidat spam"],
        keywords=["spam", "scan spam", "cek spam", "chat spam", "spam scan", "junk"],
    )(h_spam_scan)
    reg.command(
        "telegram.inactive", hidden=True, module="core", permission="telegram.read", params=InactiveParams,
        summary="Daftar chat yang tidak aktif lebih dari N hari",
        examples=["chat yang tidak aktif", "grup yang sudah 90 hari tidak aktif", "chat sepi lebih dari 30 hari"],
        keywords=["tidak aktif", "nonaktif", "inactive", "sepi", "mati", "lama tidak"],
    )(h_inactive)
    reg.command(
        "telegram.find_chat", hidden=True, module="core", permission="telegram.read", params=FindChatParams,
        summary="Cari chat/grup/channel berdasarkan nama",
        examples=["cari chat bernama Crypto", "cari grup Binance Indonesia", "temukan chat Budi"],
        keywords=["cari chat", "cari grup", "temukan chat", "find chat", "search chat", "cari channel"],
    )(h_find_chat)
    reg.command(
        "telegram.sync", hidden=True, module="telegram_user", permission="telegram.read", params=SyncParams,
        summary="Sinkronkan daftar chat Telegram (kategori + skor spam)",
        examples=["sinkronkan chat telegram", "update daftar chat", "refresh chat telegram"],
        keywords=["sinkron", "sync", "refresh chat", "update chat", "perbarui chat"],
    )(h_sync)
    reg.command(
        "telegram.delete_chats", hidden=True, module="telegram_user", permission="telegram.delete", params=DeleteChatsParams,
        destructive=True, confirm_text=delete_confirm_text,
        summary="Hapus chat / keluar dari grup-channel berdasarkan ID (maks 50, perlu konfirmasi)",
        examples=["hapus chat 12345 dan 67890", "keluar dari grup -1001234567890", "hapus chat id 555"],
        keywords=["hapus chat", "delete chat", "keluar grup", "leave group", "keluar dari"],
    )(h_delete_chats)
    reg.command(
        "telegram.cleanup_spam", hidden=True, module="core", permission="telegram.delete", params=CleanupSpamParams,
        summary="Minta penghapusan semua kandidat spam (tetap perlu konfirmasi YA)",
        examples=["bersihkan spam", "hapus semua chat spam", "bersihkan chat spam kecuali 12345"],
        keywords=["bersihkan spam", "hapus spam", "cleanup spam", "clean spam", "buang spam"],
    )(h_cleanup_spam)
    reg.command(
        "telegram.personal_scan", hidden=True, module="telegram_user", permission="telegram.read", params=PersonalScanParams,
        summary="Pindai chat pribadi: akun terhapus (Deleted Account) dan chat tanpa interaksi, tanpa menghapus",
        examples=["pindai chat pribadi", "cari chat deleted account", "chat pribadi yang belum pernah ada interaksi",
                  "kontak yang baru bergabung telegram tapi tidak pernah chat"],
        keywords=["chat pribadi", "deleted account", "akun terhapus", "tanpa interaksi", "belum pernah chat",
                  "baru bergabung", "pindai pribadi", "scan pribadi"],
    )(h_personal_scan)
    reg.command(
        "telegram.cleanup_personal", hidden=True, module="core", permission="telegram.delete", params=CleanupPersonalParams,
        summary="Minta penghapusan chat pribadi akun terhapus / tanpa interaksi hasil pindai (perlu konfirmasi YA)",
        examples=["bersihkan chat pribadi", "hapus chat deleted account", "hapus chat pribadi tanpa interaksi",
                  "hapus semua chat akun terhapus"],
        keywords=["bersihkan chat pribadi", "hapus chat pribadi", "hapus deleted account", "hapus akun terhapus",
                  "bersihkan pribadi", "hapus tanpa interaksi"],
    )(h_cleanup_personal)
    reg.command(
        "telegram.spam_ignore", hidden=True, module="core", permission="telegram.manage", params=ChatRefParams,
        summary="Tandai chat sebagai bukan spam",
        examples=["bukan spam 12345", "chat Toko Budi bukan spam", "abaikan spam untuk grup Arisan"],
        keywords=["bukan spam", "not spam", "abaikan spam", "whitelist"],
    )(h_spam_ignore)
    reg.command(
        "telegram.monitor_add", module="core", permission="telegram.manage", params=MonitorAddParams,
        summary="Mulai memantau grup/channel (simpan pesan + parsing sinyal)",
        examples=["pantau grup Crypto Signals", "monitor grup -1001234567890", "tambahkan channel Whale Alert ke monitor"],
        keywords=["pantau", "monitor grup", "tambah monitor", "monitor add", "awasi grup"],
    )(h_monitor_add)
    reg.command(
        "telegram.monitor_remove", module="core", permission="telegram.manage", params=ChatRefParams,
        summary="Berhenti memantau grup/channel",
        examples=["stop pantau grup Crypto Signals", "hapus grup -1001234567890 dari monitor", "jangan pantau grup X lagi"],
        keywords=["stop pantau", "berhenti pantau", "unmonitor", "monitor remove", "hapus dari monitor"],
    )(h_monitor_remove)
    reg.command(
        "telegram.monitor_list", module="core", permission="telegram.read",
        summary="Daftar grup/channel yang dipantau",
        examples=["grup apa saja yang dipantau", "daftar grup monitor", "list monitor"],
        keywords=["daftar pantau", "grup dipantau", "monitor list", "list monitor", "daftar monitor"],
    )(h_monitor_list)
    reg.command(
        "telegram.search_messages", module="core", permission="telegram.read", params=SearchParams,
        summary="Cari pesan grup dipantau (kata kunci, aset kripto, pengirim, grup, tanggal)",
        examples=["cari pesan tentang BTC 3 hari terakhir", "cari pesan 'long ETH' di grup Crypto Signals",
                  "pesan dari Budi tanggal 2026-12-01", "cari $SOL minggu ini"],
        keywords=["cari pesan", "search message", "pesan tentang", "cari kata", "find message"],
    )(h_search_messages)
    reg.command(
        "telegram.group_stats", module="core", permission="telegram.read",
        summary="Statistik pesan & sinyal per grup dipantau (24 jam / 7 hari)",
        examples=["statistik grup", "grup mana yang paling ramai", "berapa pesan di grup hari ini"],
        keywords=["statistik grup", "group stats", "aktivitas grup", "grup ramai", "jumlah pesan"],
    )(h_group_stats)
    reg.command(
        "telegram.backfill", module="telegram_user", permission="telegram.manage", params=BackfillParams,
        summary="Ambil pesan lama dari grup yang dipantau (default tidak diparse sebagai sinyal)",
        examples=["ambil 200 pesan lama grup Crypto Signals", "backfill grup -1001234567890"],
        keywords=["backfill", "pesan lama", "ambil riwayat", "history grup"],
    )(h_backfill)
