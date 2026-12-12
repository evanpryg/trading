"""SQLite access shared by every worker process.

WAL mode + busy_timeout lets several worker processes read/write concurrently at this scale.
Every process opens its own connection (sqlite3 connections are not shared across processes).
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from importlib import resources
from pathlib import Path
from typing import Any, Iterator

from .config import get_settings

_local = threading.local()


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def to_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    dt = datetime.fromisoformat(s)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)


def loads(s: str | None, default: Any = None) -> Any:
    if s is None or s == "":
        return default
    try:
        return json.loads(s)
    except (TypeError, ValueError):
        return default


def connect(path: Path | str | None = None) -> sqlite3.Connection:
    path = Path(path or get_settings().db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def get_conn() -> sqlite3.Connection:
    """Per-thread cached connection to the configured database."""
    conn = getattr(_local, "conn", None)
    path = str(get_settings().db_path)
    if conn is None or getattr(_local, "path", None) != path:
        conn = connect(path)
        _local.conn, _local.path = conn, path
    return conn


def reset_conn() -> None:
    conn = getattr(_local, "conn", None)
    if conn is not None:
        conn.close()
    _local.conn = None
    _local.path = None


@contextmanager
def transaction(conn: sqlite3.Connection | None = None, immediate: bool = True) -> Iterator[sqlite3.Connection]:
    conn = conn or get_conn()
    conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def query(sql: str, params: tuple | dict = (), conn: sqlite3.Connection | None = None) -> list[sqlite3.Row]:
    return (conn or get_conn()).execute(sql, params).fetchall()


def query_one(sql: str, params: tuple | dict = (), conn: sqlite3.Connection | None = None) -> sqlite3.Row | None:
    return (conn or get_conn()).execute(sql, params).fetchone()


def execute(sql: str, params: tuple | dict = (), conn: sqlite3.Connection | None = None) -> sqlite3.Cursor:
    return (conn or get_conn()).execute(sql, params)


def row_to_dict(row: sqlite3.Row | None) -> dict | None:
    return dict(row) if row is not None else None


# ---------------------------------------------------------------- migrations

def _migration_files() -> list[tuple[str, str]]:
    pkg = resources.files("starlight_agent") / "migrations"
    files = sorted((p.name, p.read_text(encoding="utf-8")) for p in pkg.iterdir() if p.name.endswith(".sql"))
    return files


def migrate(conn: sqlite3.Connection | None = None) -> list[str]:
    """Apply pending migrations in order. Idempotent. Returns names applied."""
    conn = conn or get_conn()
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations (name TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    done = {r[0] for r in conn.execute("SELECT name FROM schema_migrations")}
    applied = []
    for name, sql in _migration_files():
        if name in done:
            continue
        conn.execute("BEGIN IMMEDIATE")
        try:
            # executescript would COMMIT implicitly; run statements one by one inside our txn
            for stmt in _split_sql(sql):
                conn.execute(stmt)
            conn.execute("INSERT INTO schema_migrations(name, applied_at) VALUES (?, ?)", (name, utcnow()))
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
        applied.append(name)
    _seed_modules(conn)
    return applied


def _split_sql(sql: str) -> list[str]:
    stmts, buf = [], []
    for line in sql.splitlines():
        stripped = line.strip()
        if stripped.startswith("--") or not stripped:
            continue
        buf.append(line)
        # allow a trailing "-- comment" after the terminating semicolon
        code = re.sub(r"\s*--[^']*$", "", stripped)
        if code.endswith(";") and sqlite3.complete_statement("\n".join(buf)):
            stmts.append("\n".join(buf))
            buf = []
    if buf and "".join(buf).strip():
        stmts.append("\n".join(buf))
    return stmts


MODULES: dict[str, str] = {
    "core": "Orchestrator: menjalankan task, jadwal, backup",
    "telegram_bot": "Kanal perintah Telegram (bot) + pengiriman laporan",
    "telegram_user": "Telegram user-client: manajemen chat, monitor grup, pencarian",
    "signals": "Parser, validasi, duplikat, konflik & kedaluwarsa sinyal trading",
    "market": "Data pasar read-only (Bybit V5 publik, tanpa API key)",
    "paper": "Paper trading lokal (simulasi, tanpa dana sungguhan)",
    "monitor": "Monitor sistem & robot Starlight existing (read-only)",
    "dashboard": "Dashboard web lokal 127.0.0.1",
    "lab": "Strategy Lab: simulasi strategi trading dari data purbayasadewa.id (tanpa order sungguhan)",
    "whatsapp": "WhatsApp worker (belum diimplementasikan - phase terpisah)",
}

DEFAULT_DISABLED = {"whatsapp"}


def _seed_modules(conn: sqlite3.Connection) -> None:
    now = utcnow()
    for name, desc in MODULES.items():
        conn.execute(
            "INSERT INTO modules(name, enabled, description, updated_at) VALUES (?,?,?,?) "
            "ON CONFLICT(name) DO UPDATE SET description=excluded.description",
            (name, 0 if name in DEFAULT_DISABLED else 1, desc, now),
        )
