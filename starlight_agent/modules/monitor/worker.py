"""Monitor worker: every 60 s checks the existing shop robot (read-only) and the laptop itself,
stores the results in system_settings ('robot.status', 'system.stats') and alerts the owners."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any

from ...core.activity import activity
from ...core.notify import notify
from ...core.settings_store import get_setting, set_setting
from ...workers.base import Worker
from .alerts import AlertManager, AlertSpec
from .robot import collect_robot_status
from .system import LOW_DISK_GB, collect_system_stats, low_disks, on_battery


def build_alert_specs(robot: dict[str, Any], stats: dict[str, Any]) -> list[AlertSpec]:
    rstate = robot.get("state")
    specs = [
        AlertSpec("robot_down", rstate == "down",
                  "🚨 *Robot toko mati*: proses node robot.mjs tidak ditemukan. Cek laptop / jalankan ulang robot.",
                  "✅ Robot toko berjalan lagi.", min_count=2),
        AlertSpec("robot_stuck", rstate == "stuck",
                  f"⚠️ *Robot toko tampak macet*: {robot.get('summary', '')}",
                  "✅ Robot toko tidak lagi menunjukkan error beruntun.", min_count=1),
    ]
    bat = stats.get("battery") or {}
    specs.append(AlertSpec("on_battery", on_battery(stats),
                           f"🔋 Laptop berjalan dengan *baterai* ({bat.get('percent', '?')}%). Colok charger.",
                           "🔌 Charger terpasang lagi.", min_count=2))
    low = low_disks(stats)
    specs.append(AlertSpec("low_disk", bool(low),
                           "💾 *Disk hampir penuh*: " + ", ".join(f"{d['path']} sisa {d['free_gb']} GB" for d in low)
                           + f" (batas {LOW_DISK_GB:.0f} GB).",
                           "💾 Ruang disk sudah cukup lagi.", min_count=1))
    return specs


class MonitorWorker(Worker):
    name = "monitor"
    tick_interval = 60.0
    consumes_tasks = True

    async def setup(self) -> None:
        import psutil

        psutil.cpu_percent(interval=None)  # prime: the first reading is always 0.0
        self.alerts = AlertManager()
        self._last_state: str | None = None
        self._cpu_primed = False

    def check_once(self, now: datetime | None = None) -> dict[str, Any]:
        now = now or datetime.now(timezone.utc)
        robot = collect_robot_status(self.settings, now)
        # the first reading right after priming would be 0.0 -> sample 0.5 s once
        stats = collect_system_stats(self.settings, None if self._cpu_primed else 0.5)
        self._cpu_primed = True
        set_setting("robot.status", robot, by="monitor")
        set_setting("system.stats", stats, by="monitor")
        if robot["state"] != self._last_state:
            if self._last_state is not None:
                activity("monitor", "robot_state", f"Robot toko: {self._last_state} -> {robot['state']} "
                         f"({robot['summary']})", level="warning" if robot["state"] in ("down", "stuck") else "info")
            self._last_state = robot["state"]
        sent: list[str] = []
        if get_setting("robot.alerts"):
            sent = self.alerts.evaluate(build_alert_specs(robot, stats), now)
            if sent:
                notify("\n\n".join(sent))
        self.info.update({"state": robot["state"], "robot": robot["summary"][:120],
                          "cpu": stats.get("cpu_percent"), "alerts_sent": len(sent)})
        return {"robot": robot, "stats": stats, "sent": sent}

    async def tick(self) -> None:
        await asyncio.to_thread(self.check_once)
