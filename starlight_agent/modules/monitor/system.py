"""Laptop health: CPU, RAM, disk, battery (psutil only, cheap enough to call every minute)."""
from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ...config import Settings
from ...db import to_iso

LOW_DISK_GB = 2.0


def disk_targets(settings: Settings) -> list[str]:
    if os.name == "nt":
        targets = ["C:\\"]
        drive = Path(settings.data_dir).resolve().drive
        if drive:
            targets.append(drive.upper() + "\\")
    else:
        targets = ["/", str(Path(settings.data_dir).resolve().anchor or "/")]
    seen, out = set(), []
    for t in targets:
        if t.upper() not in seen:
            seen.add(t.upper())
            out.append(t)
    return out


def collect_system_stats(settings: Settings, cpu_interval: float | None = None) -> dict[str, Any]:
    import psutil

    vm = psutil.virtual_memory()
    disks = []
    for path in disk_targets(settings):
        try:
            du = psutil.disk_usage(path)
        except OSError:
            continue
        disks.append({"path": path, "total_gb": round(du.total / 1e9, 1), "free_gb": round(du.free / 1e9, 2),
                      "percent": du.percent})
    battery = None
    try:
        b = psutil.sensors_battery()
    except Exception:
        b = None
    if b is not None:
        battery = {"percent": round(b.percent), "plugged": bool(b.power_plugged)}
    try:
        boot = to_iso(datetime.fromtimestamp(psutil.boot_time(), timezone.utc))
    except Exception:
        boot = None
    return {
        "checked_at": to_iso(datetime.now(timezone.utc)),
        "cpu_percent": psutil.cpu_percent(interval=cpu_interval),
        "memory": {"total_mb": vm.total // 2**20, "used_mb": (vm.total - vm.available) // 2**20,
                   "available_mb": vm.available // 2**20, "percent": vm.percent},
        "disks": disks,
        "battery": battery,
        "boot_at": boot,
    }


def low_disks(stats: dict[str, Any], limit_gb: float = LOW_DISK_GB) -> list[dict]:
    return [d for d in stats.get("disks", []) if d.get("free_gb", 1e9) < limit_gb]


def on_battery(stats: dict[str, Any]) -> bool:
    b = stats.get("battery")
    return bool(b) and not b.get("plugged", True)


def format_stats(stats: dict[str, Any]) -> str:
    mem = stats.get("memory") or {}
    lines = [f"CPU: {stats.get('cpu_percent')}%",
             f"RAM: {mem.get('percent')}% terpakai (sisa {mem.get('available_mb')} MB dari {mem.get('total_mb')} MB)"]
    for d in stats.get("disks", []):
        warn = " ⚠️" if d.get("free_gb", 1e9) < LOW_DISK_GB else ""
        lines.append(f"Disk {d['path']} bebas {d['free_gb']} GB dari {d['total_gb']} GB{warn}")
    b = stats.get("battery")
    if b:
        lines.append(f"Baterai: {b['percent']}% " + ("(charger terpasang)" if b["plugged"] else "(⚠️ TIDAK dicas)"))
    else:
        lines.append("Baterai: tidak terdeteksi")
    return "\n".join(lines)
