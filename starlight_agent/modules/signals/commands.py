"""Signal commands: list / detail / analyze / stats (read-only, run in 'core') and reparse ('signals')."""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field, field_validator

from ...orchestrator.registry import CommandContext, CommandRegistry, CommandResult
from . import analytics as an
from .models import STATUSES

STATUS_ALIASES = {
    "valid": "valid", "sah": "valid", "invalid": "invalid", "tidak valid": "invalid", "gagal": "invalid",
    "duplikat": "duplicate", "duplicate": "duplicate", "dobel": "duplicate", "konflik": "conflicting",
    "conflict": "conflicting", "conflicting": "conflicting", "bentrok": "conflicting", "expired": "expired",
    "kedaluwarsa": "expired", "kadaluarsa": "expired", "aktif": "active", "active": "active", "closed": "closed",
    "selesai": "closed", "ditutup": "closed", "baru": "new", "new": "new",
}

STATUS_LABEL = {"new": "baru", "valid": "valid", "invalid": "invalid", "duplicate": "duplikat",
                "conflicting": "konflik", "expired": "expired", "active": "aktif", "closed": "selesai"}


class ListParams(BaseModel):
    period: str | None = Field(None, description="'hari ini', 'kemarin', 'minggu ini', 'bulan ini', '7 hari', "
                                                 "'24 jam', 'semua'")
    date_from: str | None = Field(None, description="tanggal awal WIB, YYYY-MM-DD atau DD/MM/YYYY")
    date_to: str | None = Field(None, description="tanggal akhir WIB (inklusif)")
    group: str | None = Field(None, description="chat id grup atau potongan nama grup")
    pair: str | None = Field(None, description="pair/aset, mis. BTC atau BTCUSDT")
    status: str | None = Field(None, description="valid/invalid/duplikat/konflik/expired/aktif/selesai")
    limit: int = Field(20, ge=1, le=100)


class DetailParams(BaseModel):
    id: int = Field(..., ge=1, description="id sinyal")


class AnalyzeParams(BaseModel):
    pair: str = Field(..., description="pair/aset, mis. BTC atau BTCUSDT")
    groups: list[str] = Field(default_factory=list, description="nama grup (potongan) atau chat id; kosong = semua")
    period: str | None = Field("7 hari", description="periode, mis. 'hari ini', '7 hari', 'bulan ini'")

    @field_validator("groups", mode="before")
    @classmethod
    def _split(cls, v: Any) -> Any:
        if isinstance(v, str):
            return [p.strip() for p in v.replace(";", ",").split(",") if p.strip()]
        if isinstance(v, (int, float)):
            return [str(int(v))]
        if isinstance(v, list):
            return [str(x) for x in v]
        return v


class StatsParams(BaseModel):
    period: str | None = Field("30 hari", description="periode, mis. 'minggu ini', '30 hari', 'semua'")
    group: str | None = Field(None, description="chat id atau potongan nama grup")
    pair: str | None = None


class ReparseParams(BaseModel):
    id: int = Field(..., ge=1, description="id sinyal yang di-parse ulang")


# ----------------------------------------------------------------------------- formatting


def _levels(d: dict[str, Any]) -> str:
    lo, hi = d.get("entry_low"), d.get("entry_high")
    if lo is None and hi is None:
        entry = "market"
    elif lo == hi or hi is None or lo is None:
        entry = an.fmt_price(lo if lo is not None else hi)
    else:
        entry = f"{an.fmt_price(lo)}-{an.fmt_price(hi)}"
    tps = "/".join(an.fmt_price(t) for t in d.get("take_profits", [])[:4]) or "-"
    if len(d.get("take_profits", [])) > 4:
        tps += "/…"
    return f"E {entry} | SL {an.fmt_price(d.get('stop_loss'))} | TP {tps}"


def _line(d: dict[str, Any]) -> str:
    title = (d.get("source_title") or str(d.get("source_chat_id")))[:24]
    return (f"#{d['id']} {an.to_wib(d['received_at'])} *{d['pair']}* {d['direction'].upper()} "
            f"[{STATUS_LABEL.get(d['status'], d['status'])}]\n   {_levels(d)} · {title}")


def _resolve_groups(tokens: list[str]) -> tuple[list[int], list[str]]:
    ids: list[int] = []
    missing: list[str] = []
    for t in tokens:
        found = an.find_group_ids(t)
        if not found:
            missing.append(t)
        for i in found:
            if i not in ids:
                ids.append(i)
    return ids, missing


def _norm_pair(raw: str | None) -> str | None:
    if not raw:
        return None
    from .parser import normalize_pair
    return normalize_pair(raw)


# ----------------------------------------------------------------------------- handlers


def cmd_list(ctx: CommandContext, p: ListParams) -> CommandResult:
    since, until, label = an.resolve_period(p.period, p.date_from, p.date_to)
    chat_ids: list[int] | None = None
    if p.group:
        chat_ids, _ = _resolve_groups([p.group])
        if not chat_ids:
            return CommandResult(text=f"Grup '{p.group}' tidak ditemukan.", data={"signals": [], "total": 0})
    pair = _norm_pair(p.pair)
    if p.pair and not pair:
        return CommandResult(text=f"Pair '{p.pair}' tidak dikenali.", data={"signals": [], "total": 0})
    status = None
    if p.status:
        status = STATUS_ALIASES.get(p.status.strip().lower(), p.status.strip().lower())
        if status not in STATUSES:
            return CommandResult(text=f"Status '{p.status}' tidak dikenal. Pilihan: valid, invalid, duplikat, "
                                      "konflik, expired, aktif, selesai.", data={"signals": [], "total": 0})
    rows, total = an.list_signals(since=since, until=until, chat_ids=chat_ids, pair=pair, status=status,
                                  limit=p.limit)
    filt = [label]
    if pair:
        filt.append(pair)
    if p.group:
        filt.append(f"grup '{p.group}'")
    if status:
        filt.append(STATUS_LABEL.get(status, status))
    head = f"📡 *Sinyal* ({', '.join(filt)}): {total} sinyal"
    if not rows:
        return CommandResult(text=f"{head}\nTidak ada sinyal.", data={"signals": [], "total": 0})
    body = "\n".join(_line(d) for d in rows)
    more = f"\n… dan {total - len(rows)} lagi (pakai filter/limit)." if total > len(rows) else ""
    text = f"{head}\n{body}{more}\nWaktu dalam WIB. Detail: 'detail sinyal <id>'.\n{an.DISCLAIMER}"
    data = {"total": total, "signals": [{k: d[k] for k in ("id", "received_at", "pair", "direction", "status",
                                                           "entry_low", "entry_high", "stop_loss", "take_profits",
                                                           "leverage", "confidence", "source_chat_id",
                                                           "source_title")} for d in rows]}
    return CommandResult(text=text, data=data)


def cmd_detail(ctx: CommandContext, p: DetailParams) -> CommandResult:
    d = an.signal_detail(p.id)
    if d is None:
        return CommandResult(text=f"Sinyal #{p.id} tidak ditemukan.", data=None)
    lines = [
        f"📄 *Sinyal #{d['id']}* {d['pair']} {d['direction'].upper()} [{STATUS_LABEL.get(d['status'], d['status'])}]",
        f"Sumber: {d.get('source_title') or d['source_chat_id']} · {an.to_wib(d['received_at'], '%d/%m/%Y %H:%M')} WIB"
        + (f" · {d['sender_name']}" if d.get("sender_name") else ""),
        _levels(d),
    ]
    if d.get("leverage"):
        lines.append(f"Leverage: {d['leverage']:g}x")
    if d.get("sl_pct") is not None:
        rr = f", R:R TP1 {d['rr_tp1']:.2f}" if d.get("rr_tp1") is not None else ""
        lines.append(f"Jarak SL {d['sl_pct']:.2f}%"
                     + (f", TP1 {d['tp1_pct']:.2f}%" if d.get("tp1_pct") is not None else "") + rr)
    lines.append(f"Parser: {d['parser']} · kepastian parser {d['confidence']:.2f} (bukan kualitas trade)")
    if d.get("duplicate_of"):
        src = d.get("duplicate_source") or {}
        lines.append(f"Duplikat dari #{d['duplicate_of']} ({src.get('source_title') or src.get('source_chat_id', '?')})")
    if d.get("conflicts"):
        lines.append("Konflik dengan: " + ", ".join(f"#{i}" for i in d["conflicts"]))
    if d.get("errors"):
        lines.append("Error validasi: " + "; ".join(d["errors"][:5]))
    if d.get("notes"):
        lines.append("Catatan: " + "; ".join(d["notes"][:5]))
    if d.get("expires_at") and d["status"] == "valid":
        lines.append(f"Kedaluwarsa: {an.to_wib(d['expires_at'])} WIB")
    if d["paper_trades"]:
        for t in d["paper_trades"][:3]:
            res = (f"{t['exit_reason']} PnL {t['net_pnl']:+.2f}" if t.get("exit_reason") else
                   f"unrealized {float(t.get('unrealized_pnl') or 0):+.2f}")
            lines.append(f"Paper #{t['id']} ({t['mode']}): {t['status']}, {res}")
    else:
        lines.append("Paper trade: belum ada")
    raw = (d.get("raw_text") or "").strip()
    if raw:
        lines.append("Teks asli:\n" + (raw[:600] + ("…" if len(raw) > 600 else "")))
    lines.append(an.DISCLAIMER)
    data = {k: v for k, v in d.items() if k not in ("raw_text",)}
    return CommandResult(text="\n".join(lines), data=data)


def cmd_analyze(ctx: CommandContext, p: AnalyzeParams) -> CommandResult:
    pair = _norm_pair(p.pair)
    if not pair:
        return CommandResult(text=f"Pair '{p.pair}' tidak dikenali.", data=None)
    chat_ids, missing = _resolve_groups(p.groups)
    if p.groups and not chat_ids:
        return CommandResult(text="Grup tidak ditemukan: " + ", ".join(missing), data=None)
    since, until, label = an.resolve_period(p.period)
    res = an.analyze_pair(pair, chat_ids=chat_ids or None, since=since, until=until)
    lines = [f"🔎 *Analisis sinyal {pair}* ({label})"]
    if missing:
        lines.append("Grup tidak ditemukan: " + ", ".join(missing))
    if res["total"] == 0:
        lines.append("Belum ada sinyal untuk pair ini pada periode tersebut.")
        lines.append(an.DISCLAIMER)
        return CommandResult(text="\n".join(lines), data=res)
    lines.append(f"Total {res['total']} sinyal ({res['usable']} lolos validasi): {res['long']} long / {res['short']} short")
    for g in res["groups"]:
        if g["total"] == 0:
            lines.append(f"• {g['title']}: tidak ada sinyal")
            continue
        parts = [f"{g['total']} sinyal ({g['long']}L/{g['short']}S" + (f", {g['invalid']} invalid" if g["invalid"] else "") + ")"]
        if g["avg_sl_pct"] is not None:
            parts.append(f"SL rata2 {g['avg_sl_pct']:.2f}%")
        if g["avg_tp1_pct"] is not None:
            parts.append(f"TP1 {g['avg_tp1_pct']:.2f}%")
        if g["avg_rr_tp1"] is not None:
            rr = f"R:R {g['avg_rr_tp1']:.2f}"
            if g["avg_rr_tp_last"] is not None and g["avg_rr_tp_last"] != g["avg_rr_tp1"]:
                rr += f" (TP akhir {g['avg_rr_tp_last']:.2f})"
            parts.append(rr)
        lines.append(f"• *{g['title']}*: " + ", ".join(parts) + f"; {an.fmt_paper(g['paper'])}")
        if g["latest"]:
            lt = g["latest"]
            lines.append(f"   terakhir: {lt['direction'].upper()} {an.to_wib(lt['received_at'])} WIB, "
                         f"{_levels(lt)}")
    win = f"{res['window_minutes']:g} menit"
    if res["agreements"] or res["conflicts"]:
        lines.append(f"Arah antar grup (jeda ≤ {win}): {res['agreements']} searah, {res['conflicts']} berlawanan")
    else:
        lines.append(f"Tidak ada sinyal antar grup yang berdekatan (≤ {win}) untuk dibandingkan.")
    if not res["has_paper"]:
        lines.append("Belum ada hasil paper trading untuk sinyal ini.")
    lines.append(an.DISCLAIMER)
    return CommandResult(text="\n".join(lines), data=res)


def cmd_stats(ctx: CommandContext, p: StatsParams) -> CommandResult:
    since, until, label = an.resolve_period(p.period)
    chat_ids = None
    if p.group:
        chat_ids, _ = _resolve_groups([p.group])
        if not chat_ids:
            return CommandResult(text=f"Grup '{p.group}' tidak ditemukan.", data={"groups": []})
    pair = _norm_pair(p.pair) if p.pair else None
    stats = an.group_stats(since=since, until=until, chat_ids=chat_ids, pair=pair)
    counts = an.status_counts(since=since, until=until, chat_ids=chat_ids, pair=pair)
    head = f"📊 *Statistik sinyal per grup* ({label}{', ' + pair if pair else ''})"
    if not stats:
        return CommandResult(text=f"{head}\nBelum ada sinyal.", data={"groups": [], "status_counts": counts})
    lines = [head]
    for g in stats[:25]:
        vr = "-" if g["valid_ratio"] is None else f"{g['valid_ratio'] * 100:.0f}%"
        dup = f"{g['duplicates']} duplikat" + (f" ({g['cross_group_duplicates']} lintas grup)"
                                               if g["cross_group_duplicates"] else "")
        lines.append(f"• *{g['title']}*: {g['total']} sinyal, lolos validasi {vr}, {dup}, "
                     f"{g['in_conflict']} konflik; {an.fmt_paper(g['paper'])}")
    total = sum(counts.values())
    lines.append("Status: " + ", ".join(f"{STATUS_LABEL.get(k, k)} {v}" for k, v in sorted(counts.items())) +
                 f" (total {total})")
    lines.append(an.DISCLAIMER)
    return CommandResult(text="\n".join(lines), data={"groups": stats, "status_counts": counts})


async def cmd_reparse(ctx: CommandContext, p: ReparseParams) -> CommandResult:
    from .engine import reparse_signal
    res = await reparse_signal(p.id, ai=ctx.resources.get("ai"), settings=ctx.settings)
    if res is None:
        return CommandResult(text=f"Sinyal #{p.id} tidak ditemukan.", data=None)
    if res.get("kind") != "signal":
        return CommandResult(text=f"Sinyal #{p.id} di-parse ulang: teks tidak lagi terbaca sebagai sinyal "
                                  f"(ditandai invalid).", data=res)
    errs = res.get("errors") or []
    text = f"🔁 Sinyal #{p.id} di-parse ulang → status *{STATUS_LABEL.get(res['status'], res['status'])}*"
    if errs:
        text += "\nError: " + "; ".join(errs[:4])
    return CommandResult(text=text, data=res)


def register(reg: CommandRegistry) -> None:
    reg.command(
        "signals.list", module="core", permission="signals.read",
        summary="Daftar sinyal trading dari grup Telegram (filter tanggal, grup, pair, status)",
        params=ListParams,
        examples=["tampilkan sinyal hari ini", "sinyal BTC minggu ini dari grup Alpha",
                  "daftar sinyal yang konflik", "list sinyal ETH 7 hari terakhir"],
        keywords=["sinyal", "signal", "signals", "daftar sinyal", "list sinyal", "list signals", "sinyal hari ini"],
    )(cmd_list)
    reg.command(
        "signals.detail", module="core", permission="signals.read",
        summary="Detail satu sinyal (level, validasi, duplikat/konflik, paper trade)",
        params=DetailParams,
        examples=["detail sinyal 12", "lihat sinyal #45", "info sinyal nomor 7"],
        keywords=["detail sinyal", "signal detail", "info sinyal", "lihat sinyal"],
    )(cmd_detail)
    reg.command(
        "signals.analyze", module="core", permission="signals.read",
        summary="Bandingkan sinyal antar grup untuk satu pair (arah, konflik, jarak SL/TP, R:R, hasil paper)",
        params=AnalyzeParams,
        examples=["analisa sinyal BTC dari grup Alpha dan Beta", "bandingkan sinyal ETH minggu ini",
                  "analisis sinyal SOL 30 hari", "grup mana yang paling akurat untuk BTC?"],
        keywords=["analisa sinyal", "analisis sinyal", "bandingkan sinyal", "analyze signals", "compare signals",
                  "akurasi grup"],
    )(cmd_analyze)
    reg.command(
        "signals.stats", module="core", permission="signals.read",
        summary="Statistik sinyal per grup: jumlah, rasio valid, duplikat, konflik, win rate paper",
        params=StatsParams,
        examples=["statistik sinyal per grup", "stat sinyal bulan ini", "performa grup sinyal 30 hari",
                  "rekap sinyal minggu ini"],
        keywords=["statistik sinyal", "stat sinyal", "signal stats", "performa grup", "rekap sinyal",
                  "win rate grup"],
    )(cmd_stats)
    reg.command(
        "signals.reparse", module="signals", permission="signals.manage",
        summary="Parse ulang satu sinyal (setelah parser diperbarui atau pesan diedit)",
        params=ReparseParams,
        examples=["parse ulang sinyal 12", "reparse sinyal #30", "proses ulang sinyal 8"],
        keywords=["parse ulang", "reparse", "proses ulang sinyal", "re-parse signal"],
    )(cmd_reparse)
