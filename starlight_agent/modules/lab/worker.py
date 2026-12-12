"""Lab worker (name 'lab'): refreshes the site's daily bars, records strategy signal flips, sends one digest a day and
the final report when the forward-test window ends. Read-only towards the world: it only GETs public chart pages."""
from __future__ import annotations

import time

from ...core.settings_store import get_setting
from ...db import utcnow
from ...workers.base import Worker
from . import data as D
from . import service as S


class LabWorker(Worker):
    name = "lab"
    consumes_tasks = True
    tick_interval = 900.0          # cheap checks every 15 min; real work is gated by age / date below

    def __init__(self, settings=None):
        super().__init__(settings)
        self.info = {"state": "starting"}
        self._next_fetch_mono = 0.0

    async def tick(self) -> None:
        try:
            S.ensure_forward_window()
            age = D.last_refresh_age_hours()
            every = float(get_setting("lab.refresh_hours") or 6)
            if (age is None or age >= every) and time.monotonic() >= self._next_fetch_mono:
                res = await S.refresh_and_record()
                self.info.update(last_fetch_at=utcnow(), assets_ok=res["ok"], assets_failed=len(res["failed"]),
                                 new_signals=res["new_signals"])
                if res["ok"] == 0:
                    self._next_fetch_mono = time.monotonic() + 1800     # back off when the site is unreachable
                    self.info.update(state="degraded", error="situs tidak terjangkau / format berubah")
                    return
            hist = await S.ensure_history()
            if hist:
                self.info.update(history=hist)
            sent = S.send_daily_digest()
            final = S.maybe_final_report()
            self.info.update(state="ok", last_digest=get_setting("lab.last_digest"), last_check_at=utcnow())
            self.info.pop("error", None)
            if sent or final:
                self.log.info("lab messages sent (digest=%s final=%s)", sent, final)
        except Exception as e:             # never crash-loop the worker
            self.log.exception("lab tick failed")
            self.info.update(state="degraded", error=f"{type(e).__name__}: {e}"[:300])
