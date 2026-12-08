"""System commands (executed by the 'core' worker): help, status, tasks, modules, settings, logs, whoami."""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from ...core.activity import activity, audit
from ...core.permissions import role_permissions
from ...core.settings_store import DEFAULTS, all_settings, get_setting, module_enabled, set_module_enabled, set_setting
from ...db import MODULES, loads, query, query_one
from ...orchestrator.registry import CommandContext, CommandRegistry, CommandResult, NoParams
from .helptext import build_help
from .timeutil import age_seconds, fmt_wib, human_age

log = logging.getLogger("system")

HEARTBEAT_STALE_SEC = 60
# modules whose worker is not implemented in this phase - enabling them would only mislead
NOT_IMPLEMENTED = {"whatsapp"}
CRITICAL_MODULES = {
    "core": "Core menjalankan semua task & jadwal. Jika dimatikan, perintah lain (termasuk mengaktifkan modul "
            "lagi lewat Telegram) TIDAK akan dieksekusi sampai diaktifkan dari dashboard.",
    "telegram_bot": "Ini kanal perintah Telegram Anda. Jika dimatikan, bot tidak akan menjawab lagi; aktifkan "
                    "kembali hanya lewat dashboard lokal.",
}

_MODULE_ALIASES = {
    "telegram bot": "telegram_bot", "bot": "telegram_bot", "bot telegram": "telegram_bot",
    "telegram user": "telegram_user", "userbot": "telegram_user", "user bot": "telegram_user",
    "sinyal": "signals", "signal": "signals", "pasar": "market", "dasbor": "dashboard",
    "paper trading": "paper", "simulasi": "paper", "orchestrator": "core", "wa": "whatsapp",
}

# Safe bounds for numeric runtime settings (min, max). Anything not listed: ints >= 1, floats >= 0.
SETTING_BOUNDS: dict[str, tuple[float, float]] = {
    "schedule.backup_hour_local": (0, 23),
    "schedule.signal_expiry_hours": (1, 24 * 30),
    "schedule.message_retention_days": (7, 3650),
    "schedule.chat_sync_minutes": (5, 24 * 60),
    "telegram.inactive_days": (1, 3650),
    "telegram.spam_threshold": (0, 1),
    "signals.duplicate_window_minutes": (1, 7 * 24 * 60),
    "signals.conflict_window_minutes": (1, 7 * 24 * 60),
    "signals.min_confidence": (0, 1),
    "paper.max_open_trades": (0, 500),
    "paper.trade_expiry_hours": (1, 24 * 90),
    "ratelimit.commands_per_minute": (1, 600),
}

_TRUE = {"true", "1", "ya", "yes", "on", "aktif", "nyala", "y"}
_FALSE = {"false", "0", "tidak", "no", "off", "nonaktif", "mati", "n"}


def normalize_module(name: str) -> str:
    n = re.sub(r"\s+", " ", str(name).strip().lower().replace("-", "_"))
    n = _MODULE_ALIASES.get(n, n)
    return n.replace(" ", "_")


def coerce_setting(key: str, value: Any) -> Any:
    """Coerce/validate a value against the type of DEFAULTS[key]. Raises ValueError with an Indonesian message."""
    if key not in DEFAULTS:
        raise ValueError(f"setting '{key}' tidak dikenal")
    default = DEFAULTS[key]
    if isinstance(default, bool):
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)) and value in (0, 1):
            return bool(value)
        if isinstance(value, str) and value.strip().lower() in _TRUE | _FALSE:
            return value.strip().lower() in _TRUE
        raise ValueError(f"'{key}' harus true/false")
    if isinstance(default, int):
        if isinstance(value, bool):
            raise ValueError(f"'{key}' harus bilangan bulat")
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        elif isinstance(value, str) and re.fullmatch(r"\s*-?\d+\s*", value):
            value = int(value)
        if not isinstance(value, int):
            raise ValueError(f"'{key}' harus bilangan bulat")
        lo, hi = SETTING_BOUNDS.get(key, (1, 10**6))
        if not lo <= value <= hi:
            raise ValueError(f"'{key}' harus antara {int(lo)} dan {int(hi)}")
        return value
    if isinstance(default, float):
        if isinstance(value, bool):
            raise ValueError(f"'{key}' harus angka")
        if isinstance(value, str):
            try:
                value = float(value.strip().replace(",", "."))
            except ValueError:
                raise ValueError(f"'{key}' harus angka") from None
        if not isinstance(value, (int, float)) or value != value:  # NaN check
            raise ValueError(f"'{key}' harus angka")
        value = float(value)
        lo, hi = SETTING_BOUNDS.get(key, (0, 10**6))
        if not lo <= value <= hi:
            raise ValueError(f"'{key}' harus antara {lo:g} dan {hi:g}")
        return value
    if isinstance(default, str):
        return str(value)[:500]
    raise ValueError(f"tipe setting '{key}' tidak didukung")


# ----------------------------------------------------------------------------- params

class HelpParams(BaseModel):
    area: str | None = Field(None, description="telegram | signals | market | paper | robot | system")


class TasksParams(BaseModel):
    limit: int = Field(10, ge=1, le=50)
    status: Literal["awaiting_confirmation", "queued", "running", "done", "failed", "cancelled"] | None = None


class ModuleParams(BaseModel):
    module: str = Field(description="nama modul: " + ", ".join(MODULES))

    @field_validator("module")
    @classmethod
    def _known(cls, v: str) -> str:
        n = normalize_module(v)
        if n not in MODULES:
            raise ValueError(f"modul '{v}' tidak dikenal (pilihan: {', '.join(MODULES)})")
        return n


class SettingsGetParams(BaseModel):
    key: str | None = Field(None, description="kunci setting atau prefix (mis. 'paper'); kosong = semua")


class SettingsSetParams(BaseModel):
    key: str = Field(description="kunci setting, mis. paper.auto_open")
    value: bool | int | float | str

    @model_validator(mode="after")
    def _check(self) -> "SettingsSetParams":
        self.key = self.key.strip().lower()
        if self.key not in DEFAULTS:
            raise ValueError(f"setting '{self.key}' tidak dikenal; yang boleh diubah: {', '.join(sorted(DEFAULTS))}")
        self.value = coerce_setting(self.key, self.value)
        return self


class LogsParams(BaseModel):
    limit: int = Field(10, ge=1, le=50)
    level: Literal["error", "warning"] = "error"


# ----------------------------------------------------------------------------- handlers

def _fmt_value(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v)


def cmd_help(ctx: CommandContext, p: HelpParams) -> CommandResult:
    from ...orchestrator.registry import get_registry

    return CommandResult(text=build_help(get_registry(), ctx.user, p.area))


def _worker_icon(status: str, age: float | None, state: str | None = None) -> str:
    if status in ("crashed", "crashloop"):
        return "❌"
    if status in ("stopped", "disabled"):
        return "⏸"
    if status in ("running", "starting") and (age is None or age > HEARTBEAT_STALE_SEC):
        return "⚠️"
    if state and state not in ("ok", "starting"):   # running, but not_configured / unreachable / degraded
        return "⚠️"
    return "✅"


def _resources(data_dir: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    try:
        import psutil

        out["cpu_pct"] = psutil.cpu_percent(interval=0.3)
        vm = psutil.virtual_memory()
        out["ram_pct"] = vm.percent
        out["ram_free_mb"] = round(vm.available / 1048576)
        try:
            du = psutil.disk_usage(data_dir)
            out["disk_free_gb"] = round(du.free / 1073741824, 1)
            out["disk_pct"] = du.percent
        except OSError:
            pass
        out["proc_rss_mb"] = round(psutil.Process().memory_info().rss / 1048576)
    except Exception as e:  # psutil missing/denied: status must still work
        out["error"] = type(e).__name__
    return out


def _last_backup() -> str | None:
    v = get_setting("backup.last")
    if isinstance(v, dict):
        return v.get("at") or v.get("ts") or v.get("time") or v.get("created_at")
    if isinstance(v, str):
        return v
    return None


async def cmd_status(ctx: CommandContext, p: NoParams) -> CommandResult:
    workers = [dict(r) for r in query("SELECT name, pid, status, heartbeat_at, restarts, last_error, info_json "
                                      "FROM workers ORDER BY name")]
    seen = set()
    wlines = []
    for w in workers:
        seen.add(w["name"])
        age = age_seconds(w["heartbeat_at"])
        w["heartbeat_age_sec"] = round(age) if age is not None else None
        info = loads(w.pop("info_json"), {}) or {}
        w["state"] = info.get("state")
        extra = f", {info['state']}" if info.get("state") and info.get("state") != "ok" else ""
        restarts = f", restart {w['restarts']}x" if w["restarts"] else ""
        wlines.append(f"{_worker_icon(w['status'], age, info.get('state'))} {w['name']}: {w['status']}{extra}, hb {human_age(age)}{restarts}")
    mods = {r["name"]: bool(r["enabled"]) for r in query("SELECT name, enabled FROM modules")}
    for name, enabled in sorted(mods.items()):
        if name not in seen and enabled and name not in NOT_IMPLEMENTED:
            wlines.append(f"⚪ {name}: belum pernah berjalan")
    disabled = sorted(n for n, e in mods.items() if not e)

    counts = {r["status"]: r["n"] for r in query("SELECT status, COUNT(*) AS n FROM tasks GROUP BY status")}
    pend_conf = query_one("SELECT COUNT(*) AS n FROM confirmations WHERE status='pending'")["n"]
    pend_notif = query_one("SELECT COUNT(*) AS n FROM notifications WHERE status='pending'")["n"]
    res = await asyncio.to_thread(_resources, str(ctx.settings.data_dir if ctx.settings.data_dir.exists()
                                                  else ctx.settings.data_dir.anchor or "."))
    quota = loads((query_one("SELECT value_json FROM system_settings WHERE key='quota.ai_calls'") or
                   {"value_json": None})["value_json"], {}) or {}
    ai_used = quota.get("used", 0) if quota.get("day") else 0
    last_backup = _last_backup()

    lines = ["*Status Starlight*", ""]
    lines.append("*Worker*")
    lines.extend(wlines or ["(belum ada worker yang terdaftar)"])
    if disabled:
        lines.append(f"Modul nonaktif: {', '.join(disabled)}")
    lines.append("")
    lines.append("*Task*: " + (", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "kosong"))
    if pend_conf:
        lines.append(f"Menunggu konfirmasi: {pend_conf}")
    if pend_notif:
        lines.append(f"Notifikasi antre: {pend_notif}")
    lines.append("")
    if "cpu_pct" in res:
        disk = f", disk bebas {res['disk_free_gb']} GB" if "disk_free_gb" in res else ""
        lines.append(f"*Sistem*: CPU {res['cpu_pct']:.0f}%, RAM {res['ram_pct']:.0f}% "
                     f"(bebas {res['ram_free_mb']} MB){disk}")
    else:
        lines.append("*Sistem*: info CPU/RAM tidak tersedia")
    ai_on = ctx.settings.ai_enabled
    lines.append(f"*AI*: {'aktif' if ai_on else 'nonaktif (parser deterministik)'}"
                 + (f", {ai_used}/{ctx.settings.ai_max_calls_per_day} panggilan hari ini" if ai_on else ""))
    lines.append(f"*Backup terakhir*: {fmt_wib(last_backup) if last_backup else 'belum ada'}")
    data = {"workers": workers, "disabled_modules": disabled, "tasks": counts, "pending_confirmations": pend_conf,
            "pending_notifications": pend_notif, "resources": res, "ai_enabled": ai_on, "ai_calls_today": ai_used,
            "last_backup": last_backup}
    return CommandResult(text="\n".join(lines), data=data)


def cmd_tasks(ctx: CommandContext, p: TasksParams) -> CommandResult:
    if p.status:
        rows = query("SELECT id, kind, module, status, attempts, error, created_at, updated_at FROM tasks "
                     "WHERE status=? ORDER BY id DESC LIMIT ?", (p.status, p.limit))
    else:
        rows = query("SELECT id, kind, module, status, attempts, error, created_at, updated_at FROM tasks "
                     "ORDER BY id DESC LIMIT ?", (p.limit,))
    items = [dict(r) for r in rows]
    if not items:
        return CommandResult(text="Belum ada task" + (f" berstatus {p.status}." if p.status else "."), data=[])
    icons = {"done": "✅", "failed": "❌", "running": "⏳", "queued": "🕒", "awaiting_confirmation": "⚠️",
             "cancelled": "✖"}
    lines = [f"*{len(items)} task terakhir*" + (f" ({p.status})" if p.status else "")]
    for t in items:
        line = f"{icons.get(t['status'], '•')} #{t['id']} {t['kind']} — {t['status']}, {human_age(age_seconds(t['updated_at']))} lalu"
        if t["status"] == "failed" and t["error"]:
            line += f"\n   {t['error'][:120]}"
        lines.append(line)
    return CommandResult(text="\n".join(lines), data=items)


def cmd_module_enable(ctx: CommandContext, p: ModuleParams) -> CommandResult:
    if p.module in NOT_IMPLEMENTED:
        return CommandResult(text=f"Modul {p.module} belum diimplementasikan (fase terpisah), jadi tidak diaktifkan.",
                             data={"module": p.module, "enabled": False})
    was = module_enabled(p.module)
    set_module_enabled(p.module, True, by=ctx.user.actor)
    audit(ctx.user.actor, "system.module_enable", "success", target=p.module)
    activity("core", "module_enable", f"Modul {p.module} diaktifkan", actor=ctx.user.actor)
    msg = (f"Modul *{p.module}* sudah aktif." if was else
           f"✅ Modul *{p.module}* diaktifkan. Supervisor akan menjalankan worker-nya.")
    return CommandResult(text=msg, data={"module": p.module, "enabled": True, "changed": not was})


def cmd_module_disable(ctx: CommandContext, p: ModuleParams) -> CommandResult:
    was = module_enabled(p.module)
    set_module_enabled(p.module, False, by=ctx.user.actor)
    audit(ctx.user.actor, "system.module_disable", "success", target=p.module)
    activity("core", "module_disable", f"Modul {p.module} dinonaktifkan", level="warning", actor=ctx.user.actor)
    if not was:
        msg = f"Modul *{p.module}* memang sudah nonaktif."
    else:
        msg = f"⏸ Modul *{p.module}* dinonaktifkan; worker-nya akan berhenti dengan rapi."
        if p.module in CRITICAL_MODULES:
            msg += "\n⚠️ " + CRITICAL_MODULES[p.module]
    return CommandResult(text=msg, data={"module": p.module, "enabled": False, "changed": was})


def _disable_confirm(p: ModuleParams) -> str:
    base = f"Menonaktifkan modul {p.module}."
    if p.module in CRITICAL_MODULES:
        base += " " + CRITICAL_MODULES[p.module]
    return base


def cmd_settings_get(ctx: CommandContext, p: SettingsGetParams) -> CommandResult:
    current = all_settings()
    overridden = {r["key"] for r in query("SELECT key FROM system_settings")}
    keys = sorted(DEFAULTS)
    if p.key:
        k = p.key.strip().lower()
        if k in DEFAULTS:
            keys = [k]
        else:
            keys = [x for x in keys if x.startswith(k.rstrip(".") + ".")]
            if not keys:
                return CommandResult(text=f"Setting '{p.key}' tidak dikenal. Contoh kunci: "
                                          + ", ".join(sorted(DEFAULTS)[:6]) + " ...", data={})
    data = {k: current.get(k, DEFAULTS[k]) for k in keys}
    lines = ["*Pengaturan*"]
    for k in keys:
        mark = " (diubah)" if k in overridden and current.get(k) != DEFAULTS[k] else ""
        lines.append(f"• {k} = {_fmt_value(data[k])}{mark}")
    lines.append("\nUbah dengan: /system.settings_set key=<kunci> value=<nilai>")
    return CommandResult(text="\n".join(lines), data=data)


def cmd_settings_set(ctx: CommandContext, p: SettingsSetParams) -> CommandResult:
    old = get_setting(p.key)
    set_setting(p.key, p.value, by=ctx.user.actor)
    audit(ctx.user.actor, "system.settings_set", "success", target=p.key, details={"old": old, "new": p.value})
    activity("core", "settings_set", f"Setting {p.key}: {_fmt_value(old)} -> {_fmt_value(p.value)}",
             actor=ctx.user.actor)
    return CommandResult(text=f"✅ {p.key}: {_fmt_value(old)} → *{_fmt_value(p.value)}*",
                         data={"key": p.key, "old": old, "new": p.value})


def cmd_logs(ctx: CommandContext, p: LogsParams) -> CommandResult:
    levels = ("error",) if p.level == "error" else ("warning", "error")
    marks = ",".join("?" * len(levels))
    rows = [dict(r) for r in query(f"SELECT ts, level, module, action, message FROM activity_logs "
                                   f"WHERE level IN ({marks}) ORDER BY id DESC LIMIT ?", (*levels, p.limit))]
    if not rows:
        return CommandResult(text="Tidak ada log " + ("error" if p.level == "error" else "warning/error")
                                  + " 👍", data=[])
    lines = [f"*{len(rows)} log {p.level} terakhir*"]
    for r in rows:
        icon = "❌" if r["level"] == "error" else "⚠️"
        lines.append(f"{icon} {fmt_wib(r['ts'])} [{r['module']}] {r['action']}: {r['message'][:200]}")
    return CommandResult(text="\n".join(lines), data=rows)


def cmd_whoami(ctx: CommandContext, p: NoParams) -> CommandResult:
    u = ctx.user
    perms = ["*"] if u.id == 0 else sorted(role_permissions(u.role))
    tg = u.telegram_user_id if u.telegram_user_id is not None else "-"
    text = (f"*Anda*: {u.display_name or '-'}\nID Telegram: {tg}\nPeran: {u.role}\n"
            f"Izin: {', '.join(perms) if perms != ['*'] else 'semua (*)'}")
    return CommandResult(text=text, data={"user_id": u.id, "telegram_user_id": u.telegram_user_id,
                                          "role": u.role, "permissions": perms})


# ----------------------------------------------------------------------------- registration

def register(reg: CommandRegistry) -> None:
    reg.command(
        "system.help", module="core", permission="system.read",
        summary="Daftar perintah yang tersedia", params=HelpParams,
        examples=["bantuan", "apa saja yang bisa kamu lakukan?", "daftar perintah sinyal"],
        keywords=["bantuan", "help", "menu", "daftar perintah", "perintah apa saja", "bisa apa", "panduan"],
    )(cmd_help)
    reg.command(
        "system.status", module="core", permission="system.read",
        summary="Status sistem: worker, task, CPU/RAM, disk, AI, backup",
        examples=["status sistem", "bagaimana kondisi starlight sekarang?", "cek kesehatan sistem"],
        keywords=["status", "status sistem", "kesehatan", "kondisi sistem", "health", "uptime", "worker",
                  "cpu", "ram", "memori", "disk"],
    )(cmd_status)
    reg.command(
        "system.tasks", module="core", permission="system.read",
        summary="Daftar task terbaru dan statusnya", params=TasksParams,
        examples=["tampilkan task terakhir", "task apa saja yang gagal?", "lihat 20 antrian task"],
        keywords=["task", "antrian", "antrean", "queue", "pekerjaan", "task gagal", "riwayat task"],
    )(cmd_tasks)
    reg.command(
        "system.module_enable", module="core", permission="system.manage",
        summary="Aktifkan modul/worker", params=ModuleParams,
        examples=["aktifkan modul market", "nyalakan modul paper", "enable module signals"],
        keywords=["aktifkan modul", "nyalakan modul", "hidupkan modul", "enable module", "modul aktif"],
    )(cmd_module_enable)
    reg.command(
        "system.module_disable", module="core", permission="system.manage",
        summary="Nonaktifkan modul/worker", params=ModuleParams, destructive=True, confirm_text=_disable_confirm,
        examples=["matikan modul market", "nonaktifkan modul paper", "disable module signals"],
        keywords=["matikan modul", "nonaktifkan modul", "disable module", "stop modul", "hentikan modul"],
    )(cmd_module_disable)
    reg.command(
        "system.settings_get", module="core", permission="system.read",
        summary="Lihat pengaturan runtime", params=SettingsGetParams,
        examples=["lihat pengaturan", "tampilkan setting paper", "apa nilai paper.auto_open?"],
        keywords=["pengaturan", "setting", "settings", "konfigurasi", "lihat setting", "nilai setting"],
    )(cmd_settings_get)
    reg.command(
        "system.settings_set", module="core", permission="system.manage",
        summary="Ubah satu pengaturan runtime", params=SettingsSetParams,
        examples=["ubah paper.max_open_trades jadi 5", "set paper.auto_open ke false",
                  "ganti ratelimit.commands_per_minute menjadi 30"],
        keywords=["ubah setting", "ganti setting", "set setting", "ubah pengaturan", "ganti", "ubah", "set"],
    )(cmd_settings_set)
    reg.command(
        "system.logs", module="core", permission="system.read",
        summary="Log error/peringatan terbaru", params=LogsParams,
        examples=["tampilkan log error", "ada error apa saja?", "lihat 20 log warning terakhir"],
        keywords=["log", "error", "galat", "masalah", "warning", "peringatan", "log error"],
    )(cmd_logs)
    reg.command(
        "system.whoami", module="core", permission="system.read",
        summary="Info akun & izin Anda",
        examples=["siapa saya?", "apa peran saya", "whoami"],
        keywords=["whoami", "siapa saya", "akun saya", "peran saya", "izin saya", "role"],
    )(cmd_whoami)
