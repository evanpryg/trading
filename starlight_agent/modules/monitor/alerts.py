"""Alert de-duplication: the same alert at most once per repeat window, recovery message on clear.

State is persisted in system_settings 'monitor.alerts' so a monitor restart does not re-alert.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from ...core.settings_store import get_setting, set_setting
from ...db import parse_iso, to_iso

STATE_KEY = "monitor.alerts"
REPEAT_MINUTES = 30


@dataclass
class AlertSpec:
    key: str
    active: bool
    message: str
    recovery: str
    min_count: int = 1        # consecutive checks the condition must hold before alerting


class AlertManager:
    def __init__(self, repeat_minutes: int = REPEAT_MINUTES):
        self.repeat = timedelta(minutes=repeat_minutes)

    def _load(self) -> dict[str, Any]:
        st = get_setting(STATE_KEY)
        return st if isinstance(st, dict) else {}

    def evaluate(self, specs: list[AlertSpec], now: datetime) -> list[str]:
        """Return the messages to send now and persist the new state."""
        state = self._load()
        out: list[str] = []
        for spec in specs:
            st = state.get(spec.key) or {"count": 0, "alerting": False, "last_sent": None}
            if spec.active:
                st["count"] = int(st.get("count", 0)) + 1
                if st["count"] >= spec.min_count:
                    last = parse_iso(st.get("last_sent"))
                    if not st.get("alerting") or last is None or now - last >= self.repeat:
                        out.append(spec.message)
                        st["last_sent"] = to_iso(now)
                        st.setdefault("since", to_iso(now))
                    st["alerting"] = True
            else:
                if st.get("alerting"):
                    out.append(spec.recovery)
                st = {"count": 0, "alerting": False, "last_sent": None}
            state[spec.key] = st
        set_setting(STATE_KEY, state, by="monitor")
        return out
