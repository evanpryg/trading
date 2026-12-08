"""SignalsWorker (name 'signals').

Every ~3 s: process unchecked telegram_messages of enabled monitored groups (parse_signals=1) in
batches. Every few minutes: expire stale 'valid' signals and annotate signals whose source message
was deleted. Also executes module='signals' tasks (signals.reparse) via the base Worker.
"""
from __future__ import annotations

import time

from ...core.activity import activity
from ...workers.base import Worker
from .engine import expire_signals, process_pending, sweep_deleted_sources

BATCH_SIZE = 100
HOUSEKEEPING_SEC = 300


class SignalsWorker(Worker):
    name = "signals"
    tick_interval = 3.0

    def __init__(self, settings=None):
        super().__init__(settings)
        self.ai = None
        self._last_housekeeping = 0.0
        self.totals = {"processed": 0, "signals": 0, "updates": 0, "errors": 0, "expired": 0}

    async def setup(self) -> None:
        if self.settings.ai_signal_parsing and self.settings.ai_enabled:
            from ...ai.claude import AIClient   # lazy: the SDK is only loaded when AI parsing is on
            self.ai = AIClient(self.settings)
            self.resources["ai"] = self.ai
        self.info.update(state="ok", ai_fallback=bool(self.ai))

    async def tick(self) -> None:
        stats = await process_pending(BATCH_SIZE, ai=self.ai, settings=self.settings)
        for k, v in stats.items():
            self.totals[k] = self.totals.get(k, 0) + v
        if time.monotonic() - self._last_housekeeping >= HOUSEKEEPING_SEC:
            self._last_housekeeping = time.monotonic()
            self.totals["expired"] += expire_signals()
            deleted = sweep_deleted_sources()
            if deleted:
                activity("signals", "source_deleted", f"{deleted} sinyal: pesan sumber dihapus")
        self.info.update(totals=self.totals, last_batch=stats)
