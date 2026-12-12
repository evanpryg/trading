"""Worker name -> class path. The supervisor launches `python -m starlight_agent worker <name>`."""
from __future__ import annotations

import importlib

WORKERS: dict[str, str] = {
    "core": "starlight_agent.workers.core:CoreWorker",
    "telegram_bot": "starlight_agent.modules.telegram.bot_worker:TelegramBotWorker",
    "telegram_user": "starlight_agent.modules.telegram.user_worker:TelegramUserWorker",
    "signals": "starlight_agent.modules.signals.worker:SignalsWorker",
    "market": "starlight_agent.modules.market.worker:MarketWorker",
    "paper": "starlight_agent.modules.paper.worker:PaperWorker",
    "monitor": "starlight_agent.modules.monitor.worker:MonitorWorker",
    "dashboard": "starlight_agent.dashboard.worker:DashboardWorker",
    "lab": "starlight_agent.modules.lab.worker:LabWorker",
    # "whatsapp": intentionally absent - separate phase, separate phone number (see docs)
}

# Workers that hold long-lived network connections; restarted after the laptop resumes from sleep.
NETWORK_WORKERS = {"telegram_bot", "telegram_user", "market", "lab"}


def load_worker_class(name: str):
    path = WORKERS[name]
    mod_name, cls_name = path.split(":")
    return getattr(importlib.import_module(mod_name), cls_name)
