"""/help text built from the command registry (filtered by the user's permissions)."""
from __future__ import annotations

import re

from ...core.permissions import User, role_permissions
from ...orchestrator.registry import Command, CommandRegistry

AREA_TITLES = {
    "system": "⚙️ Sistem",
    "telegram": "💬 Telegram",
    "signals": "📡 Sinyal trading",
    "market": "📈 Data pasar",
    "paper": "🧪 Paper trading (simulasi)",
    "robot": "🤖 Robot toko (read-only)",
    "monitor": "🩺 Monitor",
    "lab": "🧬 Strategy Lab (simulasi strategi)",
}
AREA_ORDER = ["lab", "telegram", "signals", "market", "paper", "robot", "monitor", "system"]

AREA_ALIASES = {
    "sistem": "system", "sinyal": "signals", "signal": "signals", "pasar": "market", "simulasi": "paper",
    "paper trading": "paper", "tele": "telegram", "tg": "telegram", "toko": "robot",
}


def _allowed(user: User | None, cmd: Command, perms: set[str] | None) -> bool:
    if user is None or perms is None:
        return True
    if "*" in perms or cmd.permission in perms:
        return True
    return f"{cmd.permission.split('.', 1)[0]}.*" in perms


def normalize_area(area: str | None) -> str | None:
    if not area:
        return None
    a = area.strip().lower().lstrip("/")
    return AREA_ALIASES.get(a, a)


def _short(summary: str) -> str:
    """Overview line: drop parenthetical asides ('(maks 50, perlu konfirmasi)') to keep /help compact."""
    return re.sub(r"\s*\([^)]*\)", "", summary).strip()


def build_help(registry: CommandRegistry, user: User | None = None, area: str | None = None) -> str:
    perms = None
    if user is not None:
        perms = {"*"} if user.id == 0 else role_permissions(user.role)
    area = normalize_area(area)
    groups: dict[str, list[Command]] = {}
    for c in registry.all():
        if not _allowed(user, c, perms):
            continue
        groups.setdefault(c.name.split(".", 1)[0], []).append(c)
    if area and area not in groups:
        known = ", ".join(sorted(groups)) or "-"
        return f"Area '{area}' tidak ada. Area yang tersedia: {known}."
    order = [a for a in AREA_ORDER if a in groups] + sorted(a for a in groups if a not in AREA_ORDER)
    if area:
        order = [area]
    lines = ["*Starlight — perintah*",
             "Tulis bebas (mis. «sinyal hari ini», «statistik sinyal per grup») atau pakai /nama.perintah."]
    if not groups:
        lines.append("\nBelum ada perintah yang bisa Anda pakai.")
    for a in order:
        lines.append("")
        lines.append(f"*{AREA_TITLES.get(a, a.title())}*")
        for c in sorted(groups[a], key=lambda c: c.name):
            mark = " ⚠️" if c.destructive else ""
            if area:
                lines.append(f"• /{c.name}{mark} — {c.summary}")
                if c.examples:
                    lines.append(f"   contoh: «{c.examples[0]}»")
            else:
                lines.append(f"• /{c.name}{mark} — {_short(c.summary)}")
    lines.append("")
    lines.append("⚠️ = minta konfirmasi dulu (balas YA <kode> atau tekan tombol). "
                 "/help <area> untuk detail + contoh satu area.")
    return "\n".join(lines)
