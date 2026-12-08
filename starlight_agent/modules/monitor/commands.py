"""Commands: robot.status, system.health (read-only), system.backup - all run in the 'core' worker."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ...core.settings_store import get_setting, set_setting
from ...db import loads, parse_iso, query
from ...orchestrator.registry import CommandContext, CommandRegistry, CommandResult, NoParams
from .robot import collect_robot_status, fmt_wib
from .system import collect_system_stats, format_stats

FRESH_SEC = 300  # monitor checks every 60 s; older data means the monitor worker is not running

STATE_LABEL = {
    "ok": "✅ normal",
    "quiet": "🟡 sepi (tidak ada aktivitas log)",
    "stuck": "⚠️ tampak macet",
    "down": "🚨 mati",
    "not_installed": "❔ folder robot tidak ditemukan",
}


def _age_sec(ts: str | None) -> float | None:
    dt = parse_iso(ts) if ts else None
    return (datetime.now(timezone.utc) - dt).total_seconds() if dt else None


def format_robot(st: dict[str, Any], note: str = "") -> str:
    logi = st.get("log") or {}
    lines = [f"🤖 *Robot toko*: {STATE_LABEL.get(st.get('state'), st.get('state'))}", st.get("summary", "")]
    procs = st.get("processes") or []
    lines.append("Proses: " + (f"hidup (pid {procs[0]['pid']})" if procs else "tidak ditemukan"))
    if logi.get("exists"):
        last = parse_iso(logi.get("last_line_at"))
        age = logi.get("age_min")
        lines.append(f"Log terakhir: {fmt_wib(last, with_date=True)}"
                     + (f" ({age:.0f} menit lalu)" if age is not None else ""))
        lines.append(f"Error {logi.get('window_min', 15)} menit terakhir: {logi.get('errors_recent', 0)}"
                     f" (Chrome tidak menjawab: {logi.get('chrome_unresponsive_recent', 0)})")
        if logi.get("last_line"):
            lines.append(f"Baris terakhir: {logi['last_line'][:120]}")
    elif logi.get("exists") is False:
        lines.append("robot.log tidak ditemukan")
    cdp = st.get("cdp")
    if cdp is not None:
        lines.append("Chrome robot (CDP): " + ("menjawab" if cdp.get("ok") else "tidak menjawab"))
    lines.append(f"Dicek: {fmt_wib(parse_iso(st.get('checked_at')))}")
    if note:
        lines.append(note)
    return "\n".join(x for x in lines if x)


async def robot_status(ctx: CommandContext, p: NoParams) -> CommandResult:
    st = get_setting("robot.status")
    age = _age_sec(st.get("checked_at")) if isinstance(st, dict) else None
    note = ""
    if not isinstance(st, dict) or age is None or age > FRESH_SEC:
        st = await asyncio.to_thread(collect_robot_status, ctx.settings)
        set_setting("robot.status", st, by="core")
        note = "ℹ️ Dicek langsung (worker monitor tidak aktif/terlambat)."
    return CommandResult(text=format_robot(st, note), data=st)


def _workers_line() -> str:
    rows = query("SELECT name, status, info_json FROM workers ORDER BY name")
    if not rows:
        return "Worker: belum ada data"
    bad = [f"{r['name']}={r['status']}" for r in rows if r["status"] not in ("running", "disabled", "stopped")]
    nc = [r["name"] for r in rows if (loads(r["info_json"], {}) or {}).get("state") == "not_configured"]
    run = sum(1 for r in rows if r["status"] == "running")
    txt = f"Worker berjalan: {run}/{len(rows)}"
    if bad:
        txt += " | bermasalah: " + ", ".join(bad)
    if nc:
        txt += " | belum dikonfigurasi: " + ", ".join(nc)
    return txt


async def system_health(ctx: CommandContext, p: NoParams) -> CommandResult:
    stats = await asyncio.to_thread(collect_system_stats, ctx.settings, 0.5)
    hb = get_setting("supervisor.heartbeat")
    hb_age = _age_sec(hb.get("ts")) if isinstance(hb, dict) else None
    sup = ("Supervisor: aktif" if hb_age is not None and hb_age < 30
           else "Supervisor: ⚠️ tidak terdeteksi" + (f" (heartbeat {hb_age / 60:.0f} menit lalu)" if hb_age else ""))
    bk = get_setting("backup.last")
    bk_txt = f"Backup terakhir: {fmt_wib(parse_iso(bk.get('ts')), with_date=True)}" if isinstance(bk, dict) else \
        "Backup terakhir: belum ada"
    text = "🖥️ *Kesehatan sistem*\n" + format_stats(stats) + "\n" + sup + "\n" + _workers_line() + "\n" + bk_txt
    return CommandResult(text=text, data={"stats": stats, "supervisor_heartbeat_age_sec": hb_age})


async def system_backup(ctx: CommandContext, p: NoParams) -> CommandResult:
    from ...core.backup import backup_now

    path = await asyncio.to_thread(backup_now)
    info = get_setting("backup.last") or {}
    size_kb = int(info.get("size", 0)) // 1024
    return CommandResult(text=f"💾 Backup database selesai: {Path(path).name} ({size_kb} KB). "
                              f"Disimpan 14 backup terbaru.", data=info)


def register(reg: CommandRegistry) -> None:
    reg.command(
        "robot.status", module="core", permission="robot.read",
        summary="Status robot toko Starlight existing (proses, log, error Chrome) - read-only",
        examples=["robot toko jalan nggak?", "cek status robot", "robotnya macet ya?", "gimana kondisi robot starlight"],
        keywords=["robot", "robot toko", "robot starlight", "macet", "chrome", "robot status", "shop robot"],
    )(robot_status)
    reg.command(
        "system.health", module="core", permission="system.read",
        summary="Kesehatan laptop: CPU, RAM, disk, baterai, supervisor & worker",
        examples=["cek kesehatan laptop", "cpu dan ram sekarang berapa?", "baterai laptop berapa persen",
                  "disk masih cukup?"],
        keywords=["kesehatan", "cpu", "ram", "memori", "disk", "baterai", "battery", "health", "laptop", "storage"],
    )(system_health)
    reg.command(
        "system.backup", module="core", permission="system.manage",
        summary="Backup database sekarang (online, aman saat sistem berjalan)",
        examples=["backup database sekarang", "tolong backup data", "buat cadangan database"],
        keywords=["backup", "cadangan", "cadangkan", "backup database", "backup db"],
    )(system_backup)
