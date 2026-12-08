"""Rate limiting.

* TokenBucket: in-process limiter (per user command rate, per-API politeness).
* daily_quota: cross-process daily counter persisted in system_settings (e.g. AI calls/day).
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timezone

from ..db import transaction, utcnow, dumps, loads


class TokenBucket:
    def __init__(self, rate_per_minute: float, burst: int | None = None):
        self.capacity = float(burst or max(1, int(rate_per_minute)))
        self.rate = rate_per_minute / 60.0
        self._tokens: dict[str, float] = {}
        self._stamp: dict[str, float] = {}
        self._lock = threading.Lock()

    def allow(self, key: str = "_", cost: float = 1.0) -> bool:
        with self._lock:
            now = time.monotonic()
            tokens = self._tokens.get(key, self.capacity)
            tokens = min(self.capacity, tokens + (now - self._stamp.get(key, now)) * self.rate)
            self._stamp[key] = now
            if tokens >= cost:
                self._tokens[key] = tokens - cost
                return True
            self._tokens[key] = tokens
            return False


def daily_quota(name: str, limit: int) -> bool:
    """Consume one unit of a named daily quota. Returns False when exhausted (UTC day)."""
    key = f"quota.{name}"
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    with transaction() as conn:
        row = conn.execute("SELECT value_json FROM system_settings WHERE key=?", (key,)).fetchone()
        state = loads(row["value_json"], {}) if row else {}
        if state.get("day") != today:
            state = {"day": today, "used": 0}
        if state["used"] >= limit:
            return False
        state["used"] += 1
        conn.execute("INSERT INTO system_settings(key, value_json, updated_at, updated_by) VALUES (?,?,?, 'quota') "
                     "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at",
                     (key, dumps(state), utcnow()))
    return True
