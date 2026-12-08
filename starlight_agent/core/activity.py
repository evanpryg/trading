"""Activity log (what the system did) and audit log (who was allowed/denied to do what)."""
from __future__ import annotations

import logging
from typing import Any

from ..db import dumps, execute, utcnow

log = logging.getLogger("activity")


def activity(module: str, action: str, message: str, *, level: str = "info", actor: str | None = None,
             data: Any = None) -> None:
    try:
        execute(
            "INSERT INTO activity_logs(ts, level, module, action, message, actor, data_json) VALUES (?,?,?,?,?,?,?)",
            (utcnow(), level, module, action, message[:2000], actor, dumps(data) if data is not None else None),
        )
    except Exception:  # logging must never crash a worker
        log.exception("failed to write activity log")


def audit(actor: str, action: str, outcome: str, *, target: str | None = None, details: Any = None) -> None:
    try:
        execute(
            "INSERT INTO audit_logs(ts, actor, action, target, outcome, details_json) VALUES (?,?,?,?,?,?)",
            (utcnow(), actor, action, target, outcome, dumps(details) if details is not None else None),
        )
    except Exception:
        log.exception("failed to write audit log")
