"""Persistent task queue on SQLite.

A task is a unit of work owned by exactly one module (worker). Workers claim tasks atomically
with UPDATE ... RETURNING, so two processes can never run the same task. Destructive tasks are
created in status 'awaiting_confirmation' and only become 'queued' after an explicit confirmation.
"""
from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from ..db import dumps, execute, get_conn, loads, query, query_one, to_iso, transaction, utcnow

TERMINAL = {"done", "failed", "cancelled"}


@dataclass
class Task:
    id: int
    kind: str
    module: str
    payload: dict[str, Any]
    status: str
    attempts: int
    max_attempts: int
    requested_by: int | None
    reply_chat_id: int | None

    @classmethod
    def from_row(cls, r) -> "Task":
        return cls(
            id=r["id"], kind=r["kind"], module=r["module"], payload=loads(r["payload_json"], {}) or {},
            status=r["status"], attempts=r["attempts"], max_attempts=r["max_attempts"],
            requested_by=r["requested_by"], reply_chat_id=r["reply_chat_id"],
        )


def enqueue(kind: str, module: str, payload: dict[str, Any] | None = None, *, requested_by: int | None = None,
            reply_chat_id: int | None = None, priority: int = 0, max_attempts: int = 3,
            needs_confirmation: bool = False, run_after: datetime | None = None) -> int:
    now = utcnow()
    cur = execute(
        "INSERT INTO tasks(kind, module, payload_json, status, priority, max_attempts, run_after, requested_by, "
        "reply_chat_id, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (kind, module, dumps(payload or {}), "awaiting_confirmation" if needs_confirmation else "queued",
         priority, max_attempts, to_iso(run_after) if run_after else None, requested_by, reply_chat_id, now, now),
    )
    return int(cur.lastrowid)


def claim_next(module: str, worker_id: str) -> Task | None:
    now = utcnow()
    row = get_conn().execute(
        """
        UPDATE tasks SET status='running', locked_by=?, locked_at=?, attempts=attempts+1, updated_at=?
        WHERE id = (
            SELECT id FROM tasks
            WHERE module=? AND status='queued' AND (run_after IS NULL OR run_after <= ?)
            ORDER BY priority DESC, id LIMIT 1
        ) AND status='queued'
        RETURNING *
        """,
        (worker_id, now, now, module, now),
    ).fetchone()
    return Task.from_row(row) if row else None


def complete(task_id: int, result: Any = None) -> None:
    execute("UPDATE tasks SET status='done', result_json=?, error=NULL, updated_at=? WHERE id=?",
            (dumps(result), utcnow(), task_id))


def fail(task_id: int, error: str, *, retry: bool = True) -> str:
    """Mark failure; re-queue with backoff if attempts remain. Returns the new status."""
    row = query_one("SELECT attempts, max_attempts FROM tasks WHERE id=?", (task_id,))
    if row is None:
        return "failed"
    if retry and row["attempts"] < row["max_attempts"]:
        delay = min(300, 5 * 2 ** (row["attempts"] - 1))
        execute("UPDATE tasks SET status='queued', error=?, run_after=?, locked_by=NULL, updated_at=? WHERE id=?",
                (error[:2000], to_iso(datetime.now(timezone.utc) + timedelta(seconds=delay)), utcnow(), task_id))
        return "queued"
    execute("UPDATE tasks SET status='failed', error=?, updated_at=? WHERE id=?", (error[:2000], utcnow(), task_id))
    return "failed"


def cancel(task_id: int) -> bool:
    cur = execute("UPDATE tasks SET status='cancelled', updated_at=? WHERE id=? AND status IN "
                  "('awaiting_confirmation','queued')", (utcnow(), task_id))
    return cur.rowcount > 0


def get_task(task_id: int) -> Task | None:
    row = query_one("SELECT * FROM tasks WHERE id=?", (task_id,))
    return Task.from_row(row) if row else None


def requeue_stale(module: str, older_than_sec: int = 600) -> int:
    """Tasks left 'running' by a crashed worker go back to the queue (or fail if out of attempts)."""
    cutoff = to_iso(datetime.now(timezone.utc) - timedelta(seconds=older_than_sec))
    with transaction() as conn:
        conn.execute("UPDATE tasks SET status='failed', error='worker crashed (no attempts left)', updated_at=? "
                     "WHERE module=? AND status='running' AND locked_at < ? AND attempts >= max_attempts",
                     (utcnow(), module, cutoff))
        cur = conn.execute("UPDATE tasks SET status='queued', locked_by=NULL, updated_at=? "
                           "WHERE module=? AND status='running' AND locked_at < ?", (utcnow(), module, cutoff))
    return cur.rowcount


def active_count() -> int:
    row = query_one("SELECT COUNT(*) AS n FROM tasks WHERE status IN ('queued','running','awaiting_confirmation')")
    return int(row["n"]) if row else 0


def recent(limit: int = 50) -> list[dict]:
    return [dict(r) for r in query("SELECT * FROM tasks ORDER BY id DESC LIMIT ?", (limit,))]


# ------------------------------------------------------------------ confirmations

CONFIRM_TTL_MIN = 10


def create_confirmation(task_id: int, user_id: int | None, action: str, summary: str) -> str:
    token = f"{secrets.randbelow(900000) + 100000}"  # 6 digits, typed back by the user
    expires = to_iso(datetime.now(timezone.utc) + timedelta(minutes=CONFIRM_TTL_MIN))
    execute("INSERT INTO confirmations(token, task_id, user_id, action, summary, expires_at, created_at) "
            "VALUES (?,?,?,?,?,?,?)", (token, task_id, user_id, action, summary, expires, utcnow()))
    return token


def decide_confirmation(token: str, user_id: int | None, approve: bool) -> tuple[bool, str]:
    """Approve/reject a pending confirmation. Only the user who requested it (or an owner via
    user_id=None from the dashboard) may decide. Returns (ok, message)."""
    with transaction() as conn:
        row = conn.execute("SELECT * FROM confirmations WHERE token=?", (token,)).fetchone()
        if row is None:
            return False, "Kode konfirmasi tidak dikenal."
        if row["status"] != "pending":
            return False, f"Kode ini sudah {row['status']}."
        if user_id is not None and row["user_id"] is not None and row["user_id"] != user_id:
            return False, "Kode ini milik pengguna lain."
        if datetime.fromisoformat(row["expires_at"]) < datetime.now(timezone.utc):
            conn.execute("UPDATE confirmations SET status='expired', decided_at=? WHERE id=?", (utcnow(), row["id"]))
            conn.execute("UPDATE tasks SET status='cancelled', updated_at=? WHERE id=? AND status='awaiting_confirmation'",
                         (utcnow(), row["task_id"]))
            return False, "Kode konfirmasi sudah kedaluwarsa. Ulangi perintahnya."
        new_status = "confirmed" if approve else "rejected"
        conn.execute("UPDATE confirmations SET status=?, decided_at=? WHERE id=?", (new_status, utcnow(), row["id"]))
        conn.execute("UPDATE tasks SET status=?, updated_at=? WHERE id=? AND status='awaiting_confirmation'",
                     ("queued" if approve else "cancelled", utcnow(), row["task_id"]))
    return True, ("Dikonfirmasi, sedang dijalankan." if approve else "Dibatalkan.")


def expire_confirmations() -> int:
    now = utcnow()
    with transaction() as conn:
        rows = conn.execute("SELECT id, task_id FROM confirmations WHERE status='pending' AND expires_at < ?",
                            (now,)).fetchall()
        for r in rows:
            conn.execute("UPDATE confirmations SET status='expired', decided_at=? WHERE id=?", (now, r["id"]))
            conn.execute("UPDATE tasks SET status='cancelled', updated_at=? WHERE id=? AND status='awaiting_confirmation'",
                         (now, r["task_id"]))
    return len(rows)
